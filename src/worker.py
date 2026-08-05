"""opencode worker: clone a PR, review the diff with opencode, post the result.

This runs as an ephemeral Kubernetes Job (one per PR revision). The design goal
is a *robust output contract*: the worker — not the agent — owns cloning,
diffing and publishing. opencode is invoked purely to produce review text, which
keeps the pipeline deterministic around a non-deterministic core.

The review persona and standards live in ``skills/code-review-agent.md``.
That file is copied into the cloned repo as ``AGENTS.md`` before opencode runs,
so any agent harness that respects the AGENTS.md convention picks it up
automatically. Swapping opencode for another harness is a one-line change.

All configuration comes from environment variables so the same image works for
a real GitHub PR or a fully offline "demo mode" (no token => print to stdout).
"""
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from src import github_utils

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("worker")

# Path to the portable skill file, relative to the package root.
SKILLS_DIR = Path(__file__).parent.parent / "skills"
REVIEW_SKILL = SKILLS_DIR / "code-review-agent.md"

SUGGESTION_PROMPT = """\
You previously reviewed a pull request. Now output ONLY a JSON array of
inline fix suggestions for the findings you reported.

Rules:
- Each item must be a JSON object with these exact keys:
    "path"       : file path relative to the repo root  (string)
    "line"       : the line number in the file to replace (integer, from the diff)
    "suggestion" : the corrected replacement code for that line (string, no trailing newline)
    "comment"    : one-sentence explanation (string)
- Only include suggestions where you are certain of the exact file path and
  line number as shown in the diff. Do not guess.
- If a fix spans multiple lines add "start_line" (integer) for the first line.
- If you have no confident suggestions output an empty array: []
- Output ONLY the JSON array. No prose, no markdown fences, no other text.

Diff to generate suggestions for:

```diff
{diff_text}
```
"""


def _redact_cmd(cmd: list[str]) -> str:
    """Redact credentials embedded in command args (e.g. git clone URLs)."""
    text = " ".join(cmd)
    text = re.sub(r"x-access-token:[^@\s]+@", "x-access-token:***@", text)
    text = re.sub(r"(github_pat_|ghp_|gho_|ghu_|ghs_)[A-Za-z0-9_]+", r"\1***", text)
    return text


def run(cmd: list[str], cwd: str | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    logger.info("$ %s", _redact_cmd(cmd))
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)


def write_opencode_config(home: Path) -> str:
    """Generate an opencode config pointing at the in-cluster (KServe) model."""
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


def install_skill(repo_dir: Path) -> None:
    """Copy the portable skill file into the cloned repo as AGENTS.md.

    Any agent harness that respects the AGENTS.md convention (opencode, Claude
    Code, Codex CLI, etc.) will pick this up automatically as its system
    instructions for the session.
    """
    if REVIEW_SKILL.exists():
        dest = repo_dir / "AGENTS.md"
        shutil.copy(REVIEW_SKILL, dest)
        logger.info("Installed skill as %s", dest)
    else:
        logger.warning("Skill file not found at %s — falling back to inline prompt.", REVIEW_SKILL)


def clone_and_diff(repo_url: str, head_sha: str, base_sha: str | None, workdir: Path) -> tuple[Path, str]:
    repo_dir = workdir / "repo"
    token = os.environ.get("GITHUB_TOKEN")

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
        diff_range = f"{head_sha}~1...{head_sha}"

    diff = run(["git", "diff", diff_range], cwd=str(repo_dir), timeout=120)
    if diff.returncode != 0:
        diff = run(["git", "show", head_sha], cwd=str(repo_dir), timeout=120)

    diff_path = workdir / "pr.diff"
    diff_path.write_text(diff.stdout)
    logger.info("Computed diff (%d bytes) for range %s.", len(diff.stdout), diff_range)
    return repo_dir, str(diff_path)


def review_with_opencode(repo_dir: Path, diff_path: str, model: str) -> str:
    """Pass 1: narrative review using the portable skill file as AGENTS.md."""
    install_skill(repo_dir)

    pr_context = (
        f"Repository: {os.environ.get('GITHUB_REPOSITORY', 'unknown')}\n"
        f"PR #{os.environ.get('PR_NUMBER', 'n/a')}: {os.environ.get('PR_TITLE', '')}\n"
    )
    diff_text = Path(diff_path).read_text()

    # The skill file (AGENTS.md) carries the full persona and output format.
    # The prompt here is intentionally minimal — just the data to review.
    prompt = (
        f"Review this pull request diff.\n\n"
        f"---\n{pr_context}\n"
        f"Unified diff:\n\n```diff\n{diff_text}\n```\n"
    )
    timeout = int(os.environ.get("OPENCODE_TIMEOUT", "900"))

    cmd = [
        "opencode", "run",
        "--agent", "plan",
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


def generate_suggestions(repo_dir: Path, diff_path: str, model: str) -> list[dict]:
    """Pass 2: ask opencode for structured JSON fix suggestions.

    This is best-effort — if the model returns unparseable output or reports
    no confident suggestions, we return an empty list rather than failing.
    """
    diff_text = Path(diff_path).read_text()
    prompt = SUGGESTION_PROMPT.format(diff_text=diff_text)
    timeout = int(os.environ.get("OPENCODE_TIMEOUT", "900"))

    cmd = [
        "opencode", "run",
        "--agent", "plan",
        "--model", model,
        prompt,
    ]
    res = run(cmd, cwd=str(repo_dir), timeout=timeout)
    if res.returncode != 0:
        logger.warning("Suggestion pass failed (exit %d) — skipping.", res.returncode)
        return []

    return _parse_suggestions(res.stdout)


def _parse_suggestions(output: str) -> list[dict]:
    """Extract a JSON array from model output, tolerating markdown wrapping."""
    # Strip markdown fences if present (```json ... ```)
    cleaned = re.sub(r"```(?:json)?\s*", "", output).replace("```", "").strip()
    # Try to find the first [...] block
    match = re.search(r"\[.*\]", cleaned, re.DOTALL)
    if match:
        try:
            data = json.loads(match.group())
            if isinstance(data, list):
                logger.info("Parsed %d suggestion(s) from model output.", len(data))
                return data
        except json.JSONDecodeError as exc:
            logger.warning("Could not parse suggestions JSON: %s", exc)
    else:
        logger.warning("No JSON array found in suggestions output.")
    return []


def publish(review: str, suggestions: list[dict]) -> None:
    token = os.environ.get("GITHUB_TOKEN")
    repository = os.environ.get("GITHUB_REPOSITORY")
    pr_number = os.environ.get("PR_NUMBER")
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com")

    header = "## Automated Review by opencode on OpenShift AI\n\n"
    body = header + review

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

    # Post the narrative summary comment (idempotent — updates existing).
    github_utils.upsert_pr_comment(api_url, repository, int(pr_number), token, body)

    # Post inline fix suggestions as a PR review (best-effort).
    if suggestions:
        logger.info(
            "Suggestion targets: %s",
            ", ".join(f"{s.get('path')}:{s.get('line')}" for s in suggestions),
        )
        try:
            count = github_utils.post_pr_review(
                api_url, repository, int(pr_number), token, suggestions,
            )
            logger.info("Posted %d inline suggestion(s).", count)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Inline suggestions failed (non-fatal): %s", exc)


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
            suggestions = generate_suggestions(repo_dir, diff_path, model)
            publish(review, suggestions)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Review failed: %s", exc)
        return 1
    logger.info("Review complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
