"""Helpers for talking to the GitHub REST API and validating webhooks.

Kept dependency-light (httpx + stdlib) so the same module can be imported by
both the listener (signature verification) and the worker (posting comments).
"""
import hashlib
import hmac
import logging

import httpx

logger = logging.getLogger(__name__)

# Marker so we can find and update our own comment instead of spamming the PR
# with a new comment on every push.
COMMENT_MARKER = "<!-- opencode-code-reviewer -->"


def verify_signature(secret: str, payload_body: bytes, signature_header: str | None) -> bool:
    """Validate a GitHub ``X-Hub-Signature-256`` header.

    Returns ``True`` when the HMAC-SHA256 of the raw body matches the header.
    If no secret is configured we fail open (useful for local demos), but log
    loudly so it is obvious the listener is unauthenticated.
    """
    if not secret:
        logger.warning("No webhook secret configured - skipping signature verification.")
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), payload_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def upsert_pr_comment(
    api_url: str,
    repository: str,
    pr_number: int,
    token: str,
    body: str,
    timeout: float = 30.0,
) -> None:
    """Create or update the review comment on a pull request.

    We tag our comment with ``COMMENT_MARKER`` and reuse it on subsequent runs so
    a PR that gets pushed to repeatedly ends up with a single, current review.
    """
    body = f"{body}\n\n{COMMENT_MARKER}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    base = f"{api_url.rstrip('/')}/repos/{repository}/issues/{pr_number}/comments"

    with httpx.Client(timeout=timeout) as client:
        existing_id = None
        resp = client.get(base, headers=headers, params={"per_page": 100})
        if resp.status_code == 200:
            for comment in resp.json():
                if COMMENT_MARKER in comment.get("body", ""):
                    existing_id = comment["id"]
                    break

        if existing_id is not None:
            update_url = f"{api_url.rstrip('/')}/repos/{repository}/issues/comments/{existing_id}"
            resp = client.patch(update_url, headers=headers, json={"body": body})
        else:
            resp = client.post(base, headers=headers, json={"body": body})

    resp.raise_for_status()
    logger.info("Posted review to %s PR #%s (status %s).", repository, pr_number, resp.status_code)
