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


def post_pr_review(
    api_url: str,
    repository: str,
    pr_number: int,
    token: str,
    suggestions: list[dict],
    timeout: float = 30.0,
) -> int:
    """Post a GitHub PR review containing inline fix suggestions.

    Each item in ``suggestions`` must have:
      - ``path``       (str)  file path relative to repo root
      - ``line``       (int)  line number in the file (as it appears in the diff)
      - ``suggestion`` (str)  replacement code (no leading/trailing newlines)
      - ``comment``    (str)  one-sentence explanation

    Items with missing or obviously invalid fields are skipped so a single bad
    suggestion can't prevent the rest from being posted.  Returns the number of
    comments successfully included in the review.
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    url = f"{api_url.rstrip('/')}/repos/{repository}/pulls/{pr_number}/reviews"

    comments = []
    for s in suggestions:
        path = s.get("path", "").strip()
        line = s.get("line")
        code = s.get("suggestion", "").strip()
        note = s.get("comment", "").strip()
        start_line = s.get("start_line")

        if not path or not line or not code:
            logger.debug("Skipping suggestion with missing fields: %s", s)
            continue

        body = f"```suggestion\n{code}\n```"
        if note:
            body = f"{note}\n\n" + body

        entry = {"path": path, "line": int(line), "body": body, "side": "RIGHT"}
        if start_line and int(start_line) != int(line):
            entry["start_line"] = int(start_line)
            entry["start_side"] = "RIGHT"
        comments.append(entry)

    if not comments:
        logger.info("No valid suggestions to post as inline review.")
        return 0

    payload = {
        "body": f"opencode found {len(comments)} inline fix suggestion(s).",
        "event": "COMMENT",
        "comments": comments,
    }

    with httpx.Client(timeout=timeout) as client:
        resp = client.post(url, headers=headers, json=payload)

    resp.raise_for_status()
    logger.info(
        "Posted PR review with %d suggestion(s) to %s PR #%s.",
        len(comments), repository, pr_number,
    )
    return len(comments)
