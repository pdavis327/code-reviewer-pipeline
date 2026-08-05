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


def _normalize_path(path: str) -> str:
    """Strip common model mistakes from a file path (leading slash, a|/b| prefixes)."""
    path = path.strip().lstrip("/")
    if path.startswith("a/") or path.startswith("b/"):
        path = path[2:]
    # Absolute workdir paths from the clone, e.g. /tmp/review_xxx/repo/services/foo.py
    for marker in ("/repo/", "/workspace/", "/app/"):
        if marker in f"/{path}":
            path = f"/{path}".split(marker, 1)[1]
            break
    return path


def _build_review_comments(suggestions: list[dict]) -> list[dict]:
    """Convert model suggestion dicts into GitHub review-comment payloads.

    Skips entries with missing/invalid fields so one bad suggestion can't poison
    the whole batch. GitHub requires ``start_line <= line`` for multi-line
    comments; inverted ranges are dropped down to a single-line comment.
    """
    comments = []
    for s in suggestions:
        path = _normalize_path(s.get("path", ""))
        line = s.get("line")
        code = s.get("suggestion", "").strip()
        note = s.get("comment", "").strip()
        start_line = s.get("start_line")

        if not path or line is None or not code:
            logger.warning("Skipping suggestion with missing fields: %s", s)
            continue

        try:
            line_n = int(line)
        except (TypeError, ValueError):
            logger.warning("Skipping suggestion with non-integer line: %s", s)
            continue

        if line_n < 1:
            logger.warning("Skipping suggestion with invalid line %s: %s", line_n, s)
            continue

        body = f"```suggestion\n{code}\n```"
        if note:
            body = f"{note}\n\n" + body

        entry: dict = {"path": path, "line": line_n, "body": body, "side": "RIGHT"}
        if start_line is not None:
            try:
                start_n = int(start_line)
            except (TypeError, ValueError):
                start_n = None
            # GitHub requires start_line < line for a multi-line range.
            if start_n is not None and 1 <= start_n < line_n:
                entry["start_line"] = start_n
                entry["start_side"] = "RIGHT"
            elif start_n is not None and start_n != line_n:
                logger.warning(
                    "Dropping invalid start_line=%s (line=%s) for %s — posting as single-line.",
                    start_n, line_n, path,
                )
        comments.append(entry)
    return comments


def _post_review(
    client: httpx.Client,
    url: str,
    headers: dict,
    comments: list[dict],
    summary: str,
) -> httpx.Response:
    payload = {"body": summary, "event": "COMMENT", "comments": comments}
    return client.post(url, headers=headers, json=payload)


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

    Posts all comments in one review first. If GitHub rejects the batch (common
    when one comment has a line outside the diff), falls back to posting each
    suggestion as its own review so valid ones still land. Returns the number of
    comments successfully posted.
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    url = f"{api_url.rstrip('/')}/repos/{repository}/pulls/{pr_number}/reviews"

    comments = _build_review_comments(suggestions)
    if not comments:
        logger.info("No valid suggestions to post as inline review.")
        return 0

    with httpx.Client(timeout=timeout) as client:
        resp = _post_review(
            client, url, headers, comments,
            f"opencode found {len(comments)} inline fix suggestion(s).",
        )
        if resp.is_success:
            logger.info(
                "Posted PR review with %d suggestion(s) to %s PR #%s.",
                len(comments), repository, pr_number,
            )
            return len(comments)

        logger.warning(
            "Batch review failed (%s): %s — retrying suggestions individually.",
            resp.status_code, resp.text,
        )

        posted = 0
        for i, comment in enumerate(comments, start=1):
            one = _post_review(
                client, url, headers, [comment],
                f"opencode inline fix suggestion ({i}/{len(comments)}).",
            )
            if one.is_success:
                posted += 1
                logger.info(
                    "Posted individual suggestion %d/%d on %s:%s.",
                    i, len(comments), comment["path"], comment["line"],
                )
            else:
                logger.warning(
                    "Skipping suggestion %d/%d on %s:%s — GitHub %s: %s",
                    i, len(comments), comment["path"], comment.get("line"),
                    one.status_code, one.text,
                )

    logger.info(
        "Posted %d/%d inline suggestion(s) to %s PR #%s.",
        posted, len(comments), repository, pr_number,
    )
    return posted
