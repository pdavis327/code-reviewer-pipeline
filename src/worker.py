"""opencode worker: clone a PR, review the diff with opencode, post the result.

This runs as an ephemeral Kubernetes Job (one per PR revision). The design goal
is a *robust output contract*: the worker - not the agent - owns cloning,
diffing and publishing. opencode is invoked purely to produce review text, which
keeps the pipeline deterministic around a non-deterministic core.

All configuration comes from environment variables so the same image works for
a real GitHub PR or a fully offline "demo mode" (no token => print to stdout).
"""
import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from src import github_utils

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("worker")

REVIEW_PROMPT = """You are an expert code reviewer. Review ONLY the changes in the \
attached diff for the pull request below. The full repository is available in your \
working directory for context - read related files when it helps you reason about \
the change.

Focus on, in priority order:
1. Bugs and logic errors that could break at runtime.
2. Security vulnerabilities (injection, secrets, authz, unsafe deserialization, etc.).
3. Error handling and edge cases.
4. Performance issues that matter at scale.
5. Maintainability and clarity.

Output a concise GitHub-flavored Markdown review with these sections:
- **Summary** - one paragraph on what the PR does.
- **Findings** - a bulleted list. Prefix each with severity [BLOCKER]/[MAJOR]/[MINOR]/[NIT] \
and reference the file and line where possible. If there are no issues in a category, say so.
- **Verdict** - one of: Approve, Approve with comments, or Request changes.

Be specific and actionable. Do not invent issues to fill space."""


def run(cmd: list[str], cwd: str | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    logger.info("$ %s", " ".join(cmd))
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)


def write_opencode_config(home: Path) -> None:
    """Generate an opencode config pointing at the in-cluster (KServe) model.

    Building this at runtime (rather than baking it into the image or a
    ConfigMap) lets the model id be a JSON object key, which config templating
    can't express, and keeps the secret API key out of any stored manifest.
    """
    base_url = os.environ["LLM_BASE_URL"]
    model_id = os.environ["LLM_MODEL_ID"]
    api_key = os.environ.get("LLM_API_KEY", "sk-no-key-required")
    provider = os.environ.get("LLM_PROVIDER_ID", "openshift-ai")

    config = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            provider: {
                "npm": "@ai-sdk/openai-compatible",
                "name": "OpenShift AI (KServe)",
                "options": {"baseURL": base_url, "apiKey": api_key},
                "models": {model_id: {"name": model_id, "tools": True}},
            }
        },
        "model": f"{provider}/{model_id}",
        "small_model": f"{provider}/{model_id}",
    }

    cfg_dir = home / ".config" / "opencode"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "opencode.json").write_text(json.dumps(config, indent=2))
    logger.info("Wrote opencode config for provider '%s' model '%s'.", provider, model_id)
    return f"{provider}/{model_id}"


def clone_and_diff(repo_url: str, head_sha: str, base_sha: str | None, workdir: Path) -> tuple[Path, str]:
    repo_dir = workdir / "repo"
    token = os.environ.get("GITHUB_TOKEN")

    # Inject the token into the clone URL for private repos without persisting it.
    clone_url = repo_url
    if token and repo_url.startswith("https://"):
        clone_url = repo_url.replace("https://", f"https://x-access-token:{token}@", 1)

    res = run(["git", "clone", "--quiet", clone_url, str(repo_dir)], timeout=300)
    if res.returncode != 0:
        raise RuntimeError(f"git clone failed: {res.stderr}")

    run(["git", "checkout", "--quiet", head_sha], cwd=str(repo_dir), timeout=120)

    if base_sha:
        run(["git", "fetch", "--quiet", "origin", base_sha], cwd=str(repo_dir), timeout=120)
        diff_range = f"{base_sha}...{head_sha}"
    else:
        # No base provided (e.g. push event) - diff against the previous commit.
        diff_range = f"{head_sha}~1...{head_sha}"

    diff = run(["git", "diff", diff_range], cwd=str(repo_dir), timeout=120)
    if diff.returncode != 0:
        # Fall back to showing just the head commit if the range is invalid.
        diff = run(["git", "show", head_sha], cwd=str(repo_dir), timeout=120)

    diff_path = workdir / "pr.diff"
    diff_path.write_text(diff.stdout)
    logger.info("Computed diff (%d bytes) for range %s.", len(diff.stdout), diff_range)
    return repo_dir, str(diff_path)


def review_with_opencode(repo_dir: Path, diff_path: str, model: str) -> str:
    pr_context = (
        f"Repository: {os.environ.get('GITHUB_REPOSITORY', 'unknown')}\n"
        f"PR #{os.environ.get('PR_NUMBER', 'n/a')}: {os.environ.get('PR_TITLE', '')}\n"
    )
    # Inline the diff into the prompt rather than using opencode's --file flag,
    # which is variadic and would swallow the prompt as another file argument.
    diff_text = Path(diff_path).read_text()
    prompt = (
        f"{REVIEW_PROMPT}\n\n---\n{pr_context}\n"
        f"Unified diff to review:\n\n```diff\n{diff_text}\n```\n"
    )
    timeout = int(os.environ.get("OPENCODE_TIMEOUT", "900"))

    cmd = [
        "opencode", "run",
        "--agent", "plan",       # read-only agent: it can read the repo but never edit.
        "--model", model,
        prompt,
    ]
    res = run(cmd, cwd=str(repo_dir), timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"opencode failed (exit {res.returncode}):\n{res.stderr}\n{res.stdout}")

    review = res.stdout.strip()
    if not review:
        raise RuntimeError(f"opencode produced no output. stderr:\n{res.stderr}")
    return review


def publish(review: str) -> None:
    token = os.environ.get("GITHUB_TOKEN")
    repository = os.environ.get("GITHUB_REPOSITORY")
    pr_number = os.environ.get("PR_NUMBER")
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com")

    header = "## Automated Review by opencode on OpenShift AI\n\n"
    body = header + review

    # Demo mode: with no token/PR we just print the review so the pipeline is
    # fully runnable offline in front of a customer.
    if not (token and repository and pr_number):
        logger.warning("GitHub publishing not configured - printing review (demo mode).")
        print("\n" + "=" * 80 + "\n" + body + "\n" + "=" * 80 + "\n")
        out = Path("/outputs/report.md")
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(body)
        except OSError:
            pass
        return

    github_utils.upsert_pr_comment(api_url, repository, int(pr_number), token, body)


def main() -> int:
    repo_url = os.environ.get("REPO_URL")
    head_sha = os.environ.get("HEAD_SHA")
    base_sha = os.environ.get("BASE_SHA")
    if not repo_url or not head_sha:
        logger.error("REPO_URL and HEAD_SHA are required.")
        return 2

    home = Path(os.environ.get("HOME", "/tmp"))
    try:
        model = write_opencode_config(home)
        with tempfile.TemporaryDirectory(prefix="review_") as tmp:
            workdir = Path(tmp)
            repo_dir, diff_path = clone_and_diff(repo_url, head_sha, base_sha, workdir)
            review = review_with_opencode(repo_dir, diff_path, model)
            publish(review)
    except Exception as exc:  # noqa: BLE001 - top-level guard for a batch Job
        logger.exception("Review failed: %s", exc)
        return 1
    logger.info("Review complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
