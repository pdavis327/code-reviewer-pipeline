"""GitHub webhook listener that dispatches opencode review Jobs.

Handles ``pull_request`` (and optionally ``push``) events, verifies the GitHub
HMAC signature, and asks the orchestrator to launch one ephemeral review Job per
PR revision.
"""
import logging
import os
import uuid

from fastapi import FastAPI, Header, HTTPException, Request

from src import github_utils
from src.orchestrator import JobOrchestrator

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("listener")

app = FastAPI(title="opencode-code-reviewer", version="1.0.0")
orchestrator = JobOrchestrator()

NAMESPACE = os.getenv("K8S_NAMESPACE", "code-reviewer")
WORKER_IMAGE = os.getenv("WORKER_IMAGE", "code-reviewer-worker:latest")
APP_CONFIGMAP = os.getenv("APP_CONFIGMAP", "code-reviewer-config")
APP_SECRET = os.getenv("APP_SECRET", "code-reviewer-secrets")
SERVICE_ACCOUNT = os.getenv("SERVICE_ACCOUNT", "code-reviewer")
WEBHOOK_SECRET = os.getenv("GITHUB_WEBHOOK_SECRET", "")
HANDLE_PUSH = os.getenv("HANDLE_PUSH_EVENTS", "false").lower() == "true"


@app.get("/health")
async def health_check():
    return {"status": "healthy"}


@app.get("/ready")
async def ready_check():
    return {"status": "ready"}


def _dispatch(repo_url: str, repository: str, head_sha: str, base_sha: str | None,
              pr_number: str | None, pr_title: str) -> str:
    suffix = (pr_number or head_sha[:7]) + "-" + uuid.uuid4().hex[:6]
    job_name = f"opencode-review-{suffix}".lower()
    pr_env = {
        "REPO_URL": repo_url,
        "GITHUB_REPOSITORY": repository,
        "HEAD_SHA": head_sha,
        "PR_TITLE": pr_title,
    }
    if base_sha:
        pr_env["BASE_SHA"] = base_sha
    if pr_number:
        pr_env["PR_NUMBER"] = pr_number

    orchestrator.create_review_job(
        name=job_name,
        namespace=NAMESPACE,
        worker_image=WORKER_IMAGE,
        config_map_name=APP_CONFIGMAP,
        secret_name=APP_SECRET,
        service_account=SERVICE_ACCOUNT,
        pr_env=pr_env,
    )
    return job_name


@app.post("/webhook/github")
async def github_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str | None = Header(default=None),
):
    raw = await request.body()
    if not github_utils.verify_signature(WEBHOOK_SECRET, raw, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    payload = await request.json()

    if x_github_event == "pull_request":
        action = payload.get("action")
        if action not in {"opened", "reopened", "synchronize"}:
            return {"status": "ignored", "reason": f"pull_request action '{action}'"}

        pr = payload.get("pull_request", {})
        try:
            job = _dispatch(
                repo_url=payload["repository"]["clone_url"],
                repository=payload["repository"]["full_name"],
                head_sha=pr["head"]["sha"],
                base_sha=pr["base"]["sha"],
                pr_number=str(payload["number"]),
                pr_title=pr.get("title", ""),
            )
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=f"Missing field: {exc}")
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to dispatch review job.")
            raise HTTPException(status_code=500, detail=str(exc))
        return {"status": "accepted", "job_name": job}

    if x_github_event == "push" and HANDLE_PUSH:
        repo = payload.get("repository", {})
        head_sha = payload.get("after")
        if not repo.get("clone_url") or not head_sha:
            raise HTTPException(status_code=400, detail="Invalid push payload")
        job = _dispatch(
            repo_url=repo["clone_url"],
            repository=repo.get("full_name", ""),
            head_sha=head_sha,
            base_sha=payload.get("before"),
            pr_number=None,
            pr_title=repo.get("full_name", ""),
        )
        return {"status": "accepted", "job_name": job}

    return {"status": "ignored", "reason": f"event '{x_github_event}'"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8080)
