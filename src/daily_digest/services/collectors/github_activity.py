"""GitHub activity collector using the GitHub REST API v3."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import httpx

GITHUB_API_BASE = "https://api.github.com"


@dataclass(frozen=True, slots=True)
class GitHubActivityItem:
    """Single summarized GitHub event."""

    event_type: str
    repo: str
    summary: str
    url: str | None = None
    created_at: str | None = None


@dataclass(frozen=True, slots=True)
class GitHubActivityReport:
    """Aggregated GitHub activity report."""

    username: str
    configured: bool = True
    items: list[GitHubActivityItem] = field(default_factory=list)
    commit_count: int = 0
    pr_count: int = 0
    issue_count: int = 0
    release_count: int = 0
    unread_notifications: int | None = None


def _summarize_event(event: dict) -> tuple[GitHubActivityItem | None, dict[str, int]]:
    event_type = str(event.get("type", ""))
    repo_info = event.get("repo") or {}
    repo = str(repo_info.get("name", "unknown/repo"))
    payload = event.get("payload") or {}
    created_at = event.get("created_at")
    counts = {"commits": 0, "prs": 0, "issues": 0, "releases": 0}

    if event_type == "PushEvent":
        commits = payload.get("commits") or []
        size = int(payload.get("size") or len(commits) or 1)
        counts["commits"] = size
        branch = str(payload.get("ref", "")).removeprefix("refs/heads/")
        latest_msg = ""
        if commits:
            latest_msg = str(commits[-1].get("message", "")).splitlines()[0].strip()
        branch_part = f" ({branch})" if branch else ""
        msg_part = f": {latest_msg}" if latest_msg else ""
        return (
            GitHubActivityItem(
                event_type=event_type,
                repo=repo,
                summary=f"Pushed {size} commit(s){branch_part}{msg_part}",
                url=f"https://github.com/{repo}",
                created_at=created_at,
            ),
            counts,
        )

    if event_type == "PullRequestEvent":
        counts["prs"] = 1
        action = str(payload.get("action", "updated"))
        pr = payload.get("pull_request") or {}
        number = pr.get("number") or payload.get("number")
        title = str(pr.get("title", "")).strip()
        url = pr.get("html_url") or f"https://github.com/{repo}/pulls"
        label = f"PR #{number}" if number else "PR"
        title_part = f" — {title}" if title else ""
        return (
            GitHubActivityItem(
                event_type=event_type,
                repo=repo,
                summary=f"{action.capitalize()} {label}{title_part}",
                url=url,
                created_at=created_at,
            ),
            counts,
        )

    if event_type == "IssuesEvent":
        counts["issues"] = 1
        action = str(payload.get("action", "updated"))
        issue = payload.get("issue") or {}
        number = issue.get("number")
        title = str(issue.get("title", "")).strip()
        url = issue.get("html_url") or f"https://github.com/{repo}/issues"
        label = f"issue #{number}" if number else "issue"
        title_part = f" — {title}" if title else ""
        return (
            GitHubActivityItem(
                event_type=event_type,
                repo=repo,
                summary=f"{action.capitalize()} {label}{title_part}",
                url=url,
                created_at=created_at,
            ),
            counts,
        )

    if event_type == "ReleaseEvent":
        counts["releases"] = 1
        release = payload.get("release") or {}
        tag = str(release.get("tag_name") or release.get("name") or "release")
        url = release.get("html_url") or f"https://github.com/{repo}/releases"
        return (
            GitHubActivityItem(
                event_type=event_type,
                repo=repo,
                summary=f"Published release {tag}",
                url=url,
                created_at=created_at,
            ),
            counts,
        )

    if event_type == "PullRequestReviewEvent":
        pr = payload.get("pull_request") or {}
        number = pr.get("number")
        state = str((payload.get("review") or {}).get("state", "reviewed"))
        url = pr.get("html_url") or f"https://github.com/{repo}/pulls"
        return (
            GitHubActivityItem(
                event_type=event_type,
                repo=repo,
                summary=f"Review ({state}) on PR #{number}" if number else f"Reviewed PR ({state})",
                url=url,
                created_at=created_at,
            ),
            counts,
        )

    if event_type == "IssueCommentEvent":
        issue = payload.get("issue") or {}
        number = issue.get("number")
        url = issue.get("html_url") or f"https://github.com/{repo}/issues"
        return (
            GitHubActivityItem(
                event_type=event_type,
                repo=repo,
                summary=f"Commented on #{number}" if number else "Commented on issue/PR",
                url=url,
                created_at=created_at,
            ),
            counts,
        )

    if event_type == "CreateEvent":
        ref_type = str(payload.get("ref_type", "branch"))
        ref = str(payload.get("ref") or "")
        detail = f"{ref_type} {ref}".strip()
        return (
            GitHubActivityItem(
                event_type=event_type,
                repo=repo,
                summary=f"Created {detail}",
                url=f"https://github.com/{repo}",
                created_at=created_at,
            ),
            counts,
        )

    if event_type == "ForkEvent":
        return (
            GitHubActivityItem(
                event_type=event_type,
                repo=repo,
                summary="Forked repository",
                url=f"https://github.com/{repo}",
                created_at=created_at,
            ),
            counts,
        )

    if event_type == "WatchEvent":
        return (
            GitHubActivityItem(
                event_type=event_type,
                repo=repo,
                summary="Starred repository",
                url=f"https://github.com/{repo}",
                created_at=created_at,
            ),
            counts,
        )

    return None, counts


async def collect_github_activity(
    *,
    username: str,
    token: str | None = None,
    max_events: int = 8,
    timeout: float = 10.0,
    client: httpx.AsyncClient | None = None,
) -> GitHubActivityReport:
    """Fetch and summarize recent GitHub events (and notifications when token is set)."""
    clean_user = username.strip()
    if not clean_user:
        return GitHubActivityReport(username="", configured=False)

    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "telegram-daily-digest-bot/0.1",
    }
    if token and token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        events_coro = http.get(
            f"{GITHUB_API_BASE}/users/{clean_user}/events",
            params={"per_page": min(max(max_events * 2, 15), 50)},
            headers=headers,
        )
        if token and token.strip():
            notif_coro = http.get(
                f"{GITHUB_API_BASE}/notifications",
                params={"participating": "true", "per_page": 50},
                headers=headers,
            )
            events_resp, notif_resp = await asyncio.gather(
                events_coro, notif_coro, return_exceptions=True
            )
        else:
            events_resp = await events_coro
            notif_resp = None
    finally:
        if owns_client:
            await http.aclose()

    if isinstance(events_resp, BaseException):
        raise events_resp
    events_resp.raise_for_status()
    raw_events = events_resp.json()
    if not isinstance(raw_events, list):
        raw_events = []

    unread_notifications: int | None = None
    if (
        notif_resp is not None
        and not isinstance(notif_resp, BaseException)
        and notif_resp.status_code == 200
    ):
        notif_payload = notif_resp.json()
        if isinstance(notif_payload, list):
            unread_notifications = len(notif_payload)

    items: list[GitHubActivityItem] = []
    commit_count = 0
    pr_count = 0
    issue_count = 0
    release_count = 0

    for event in raw_events:
        if not isinstance(event, dict):
            continue
        item, counts = _summarize_event(event)
        commit_count += counts["commits"]
        pr_count += counts["prs"]
        issue_count += counts["issues"]
        release_count += counts["releases"]
        if item is not None and len(items) < max_events:
            items.append(item)

    return GitHubActivityReport(
        username=clean_user,
        configured=True,
        items=items,
        commit_count=commit_count,
        pr_count=pr_count,
        issue_count=issue_count,
        release_count=release_count,
        unread_notifications=unread_notifications,
    )
