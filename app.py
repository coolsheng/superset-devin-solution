"""
Devin Issue Remediation Orchestrator
====================================

Thin event-driven FastAPI service that uses the Devin API as the core primitive
to remediate GitHub issues (focus: breaking-change dependency upgrades).

Design choices (kept intentionally simple for a demo-ready build):
- Trigger-first flow: POST /trigger creates a Devin session; no webhooks required.
- Per-issue visibility: Devin is instructed to comment on the original GitHub issue.
- System observability: lightweight JSON state file + /tasks + /report.
- Extensibility: optional repo + team params; team/repo stored and taggable on sessions.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEVIN_API_KEY = os.getenv("DEVIN_API_KEY", "")
DEVIN_ORG_ID = os.getenv("DEVIN_ORG_ID", "")
DEVIN_API_BASE = os.getenv("DEVIN_API_BASE", "https://api.devin.ai").rstrip("/")
DEFAULT_REPO = os.getenv("DEFAULT_REPO", "apache/superset")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
STATE_FILE = Path(os.getenv("STATE_FILE", "/data/state.json"))
DEVIN_MODE = os.getenv("DEVIN_MODE", "normal")  # normal | fast | lite | ultra | fusion

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("orchestrator")

# Serialize all state.json read/write operations.
_state_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class TriggerRequest(BaseModel):
    """Body for POST /trigger."""

    issue_number: int = Field(..., ge=1, description="GitHub issue number to remediate")
    repo: Optional[str] = Field(
        None,
        description="owner/name of the repo. Defaults to DEFAULT_REPO env var.",
        examples=["your-org/superset"],
    )
    team: Optional[str] = Field(
        None,
        description="Optional team identifier for rollout tracking / session tags.",
        examples=["platform", "data-eng"],
    )
    issue_title: Optional[str] = Field(
        None,
        description="Optional title override (otherwise fetched from GitHub if token set).",
    )
    issue_body: Optional[str] = Field(
        None,
        description="Optional body override (otherwise fetched from GitHub if token set).",
    )


class TaskRecord(BaseModel):
    """One processed issue tracked by the orchestrator."""

    issue_number: int
    repo: str
    team: Optional[str] = None
    session_id: Optional[str] = None
    session_url: Optional[str] = None
    status: str = "pending"  # pending | created | running | finished | error | ...
    status_detail: Optional[str] = None
    pull_requests: list[dict[str, Any]] = Field(default_factory=list)
    error: Optional[str] = None
    created_at: str
    updated_at: str
    tags: list[str] = Field(default_factory=list)
    prompt_preview: Optional[str] = None


class StateStore(BaseModel):
    tasks: list[TaskRecord] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# State helpers
# ---------------------------------------------------------------------------


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_state_dir() -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)


def load_state() -> StateStore:
    with _state_lock:
        if not STATE_FILE.exists():
            return StateStore()
        try:
            raw = STATE_FILE.read_text(encoding="utf-8")
            if not raw.strip():
                return StateStore()
            return StateStore.model_validate_json(raw)
        except Exception as exc:  # noqa: BLE001 — recover gracefully for demo
            logger.warning("Failed to load state file %s: %s", STATE_FILE, exc)
            return StateStore()


def save_state(state: StateStore) -> None:
    with _state_lock:
        _ensure_state_dir()
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(state.model_dump(), indent=2, default=str),
            encoding="utf-8",
        )
        tmp.replace(STATE_FILE)


def upsert_task(task: TaskRecord) -> TaskRecord:
    state = load_state()
    # Key tasks by (repo, issue_number) so re-triggers update the same record.
    replaced = False
    for i, existing in enumerate(state.tasks):
        if existing.repo == task.repo and existing.issue_number == task.issue_number:
            state.tasks[i] = task
            replaced = True
            break
    if not replaced:
        state.tasks.append(task)
    save_state(state)
    return task


def find_task(repo: str, issue_number: int) -> Optional[TaskRecord]:
    state = load_state()
    for task in state.tasks:
        if task.repo == repo and task.issue_number == issue_number:
            return task
    return None


# ---------------------------------------------------------------------------
# Devin API client
# ---------------------------------------------------------------------------


def _require_devin_config() -> None:
    missing = []
    if not DEVIN_API_KEY:
        missing.append("DEVIN_API_KEY")
    if not DEVIN_ORG_ID:
        missing.append("DEVIN_ORG_ID")
    if missing:
        raise HTTPException(
            status_code=500,
            detail=f"Missing required env vars: {', '.join(missing)}",
        )


def _devin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {DEVIN_API_KEY}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def build_devin_prompt(
    *,
    repo: str,
    issue_number: int,
    issue_title: str | None,
    issue_body: str | None,
    team: str | None,
) -> str:
    """
    Craft a prompt that makes Devin the engineer, not just a code-gen tool.

    Critical instructions:
    - Treat as breaking-change / dependency upgrade work when applicable
    - Explore impact, make minimal complete fixes
    - Comment progress + final summary on the original GitHub issue
    - Open a PR linked to the issue
    """
    title = issue_title or f"Issue #{issue_number}"
    body = (issue_body or "").strip() or "(No issue body provided — fetch details from GitHub.)"
    team_line = f"- Team context: `{team}`\n" if team else ""

    return f"""You are remediating a GitHub issue in a forked Apache Superset repository.
This is an automated orchestration run — complete the engineering work end-to-end.

## Target
- Repository: `{repo}`
- Issue: #{issue_number}
- Title: {title}
{team_line}
## Issue description
{body}

## Your mission
Treat this primarily as a **breaking-change dependency upgrade / remediation** task
(or the specific engineering problem described in the issue). You own the full fix:

1. **Explore** the codebase to understand blast radius, call sites, config, and tests.
2. **Make minimal but complete fixes** — prefer the smallest change set that fully resolves the issue.
3. **Run relevant tests / checks** where feasible; fix what you break.
4. **Open a pull request** against the default branch of `{repo}`, linked to issue #{issue_number}
   (e.g. "Fixes #{issue_number}" / "Closes #{issue_number}" in the PR body).
5. **Comment on the original GitHub issue** (#{issue_number}) throughout:
   - Early: short plan / approach after exploration
   - Mid: notable findings or blockers
   - Final: summary of changes, test status, and **PR link**

## Commenting requirement (important)
Always post updates on the **original issue** (#{issue_number}) in `{repo}` using the
GitHub integration. Do not only describe work in the session chat.

## Final issue comment should include
- What you changed and why
- Risks / follow-ups
- PR URL
- Pass/fail notes for tests you ran

Work autonomously. Prefer correctness over cleverness. When done, leave the PR ready for human review.
"""


async def create_devin_session(
    *,
    prompt: str,
    repo: str,
    team: str | None,
    issue_number: int,
    title: str | None = None,
) -> dict[str, Any]:
    """Create a Devin v3 organization session."""
    _require_devin_config()

    tags = [
        f"issue:{issue_number}",
        f"repo:{repo}",
        "orchestrator:superset-devin-solution",
    ]
    if team:
        tags.append(f"team:{team}")

    payload: dict[str, Any] = {
        "prompt": prompt,
        "repos": [repo],
        "tags": tags,
        "title": title or f"Remediate {repo}#{issue_number}",
        "resumable": True,
    }
    if DEVIN_MODE:
        payload["devin_mode"] = DEVIN_MODE

    url = f"{DEVIN_API_BASE}/v3/organizations/{DEVIN_ORG_ID}/sessions"
    logger.info("Creating Devin session for %s#%s tags=%s", repo, issue_number, tags)

    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(url, headers=_devin_headers(), json=payload)
        if resp.status_code >= 400:
            logger.error("Devin API error %s: %s", resp.status_code, resp.text)
            raise HTTPException(
                status_code=502,
                detail={
                    "message": "Failed to create Devin session",
                    "status_code": resp.status_code,
                    "body": _safe_json(resp),
                },
            )
        return resp.json()


async def get_devin_session(session_id: str) -> dict[str, Any]:
    """Fetch a single session (best-effort status refresh for demo observability)."""
    _require_devin_config()
    url = f"{DEVIN_API_BASE}/v3/organizations/{DEVIN_ORG_ID}/sessions/{session_id}"
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(url, headers=_devin_headers())
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=502,
                detail={
                    "message": f"Failed to fetch Devin session {session_id}",
                    "status_code": resp.status_code,
                    "body": _safe_json(resp),
                },
            )
        return resp.json()


def _safe_json(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except Exception:  # noqa: BLE001
        return resp.text


# ---------------------------------------------------------------------------
# Optional GitHub helpers (issue metadata + /poll label scan)
# ---------------------------------------------------------------------------


def _github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "superset-devin-orchestrator",
    }
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    return headers


async def fetch_github_issue(repo: str, issue_number: int) -> dict[str, Any]:
    """Fetch issue title/body from GitHub. Works unauthenticated for public repos (rate-limited)."""
    url = f"https://api.github.com/repos/{repo}/issues/{issue_number}"
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(url, headers=_github_headers())
        if resp.status_code == 404:
            raise HTTPException(status_code=404, detail=f"Issue {repo}#{issue_number} not found")
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=502,
                detail={
                    "message": "Failed to fetch GitHub issue",
                    "status_code": resp.status_code,
                    "body": _safe_json(resp),
                },
            )
        return resp.json()


async def list_open_issues_with_label(repo: str, label: str) -> list[dict[str, Any]]:
    if not GITHUB_TOKEN:
        raise HTTPException(
            status_code=400,
            detail="GITHUB_TOKEN is required for /poll (label scan).",
        )
    url = f"https://api.github.com/repos/{repo}/issues"
    params = {"state": "open", "labels": label, "per_page": 50}
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(url, headers=_github_headers(), params=params)
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=502,
                detail={
                    "message": "Failed to list GitHub issues",
                    "status_code": resp.status_code,
                    "body": _safe_json(resp),
                },
            )
        # Exclude PRs (GitHub issues API returns PRs as issues with pull_request key).
        return [i for i in resp.json() if "pull_request" not in i]


# ---------------------------------------------------------------------------
# Core remediation flow
# ---------------------------------------------------------------------------


async def trigger_remediation(
    *,
    issue_number: int,
    repo: str | None = None,
    team: str | None = None,
    issue_title: str | None = None,
    issue_body: str | None = None,
) -> TaskRecord:
    repo = (repo or DEFAULT_REPO).strip()
    if "/" not in repo:
        raise HTTPException(
            status_code=400,
            detail="repo must be in owner/name format",
        )

    # Enrich from GitHub when title/body not provided.
    if not issue_title or not issue_body:
        try:
            gh_issue = await fetch_github_issue(repo, issue_number)
            issue_title = issue_title or gh_issue.get("title")
            issue_body = issue_body or gh_issue.get("body")
        except HTTPException as exc:
            # Non-fatal if caller supplied enough context; fatal if we have nothing.
            if not issue_title and not issue_body:
                raise exc
            logger.warning("Could not fetch issue metadata: %s", exc.detail)

    now = _utcnow()
    task = TaskRecord(
        issue_number=issue_number,
        repo=repo,
        team=team,
        status="pending",
        created_at=now,
        updated_at=now,
        tags=[],
    )
    upsert_task(task)

    prompt = build_devin_prompt(
        repo=repo,
        issue_number=issue_number,
        issue_title=issue_title,
        issue_body=issue_body,
        team=team,
    )
    task.prompt_preview = prompt[:500] + ("…" if len(prompt) > 500 else "")

    try:
        session = await create_devin_session(
            prompt=prompt,
            repo=repo,
            team=team,
            issue_number=issue_number,
            title=f"[{team or 'ops'}] {repo}#{issue_number}: {issue_title or 'remediation'}",
        )
    except HTTPException as exc:
        task.status = "error"
        task.error = str(exc.detail)
        task.updated_at = _utcnow()
        upsert_task(task)
        raise

    task.session_id = session.get("session_id")
    task.session_url = session.get("url")
    task.status = session.get("status") or "created"
    task.status_detail = session.get("status_detail")
    task.tags = session.get("tags") or []
    task.pull_requests = session.get("pull_requests") or []
    task.updated_at = _utcnow()
    upsert_task(task)
    logger.info(
        "Session created session_id=%s url=%s",
        task.session_id,
        task.session_url,
    )
    return task


async def refresh_task_from_devin(task: TaskRecord) -> TaskRecord:
    """Best-effort session status sync for dashboard / report demos."""
    if not task.session_id:
        return task
    try:
        session = await get_devin_session(task.session_id)
    except HTTPException as exc:
        logger.warning("Status refresh failed for %s: %s", task.session_id, exc.detail)
        return task

    task.status = session.get("status") or task.status
    task.status_detail = session.get("status_detail")
    task.session_url = session.get("url") or task.session_url
    task.pull_requests = session.get("pull_requests") or task.pull_requests
    task.tags = session.get("tags") or task.tags
    task.updated_at = _utcnow()
    upsert_task(task)
    return task


def build_report(tasks: list[TaskRecord]) -> dict[str, Any]:
    """Leadership-friendly summary; structure supports team/repo rollouts."""
    total = len(tasks)
    by_status: dict[str, int] = {}
    by_team: dict[str, int] = {}
    by_repo: dict[str, int] = {}
    with_prs = 0
    active = 0
    errors = 0
    finished = 0

    active_statuses = {"new", "claimed", "running", "resuming", "created", "pending"}
    finished_statuses = {"exit", "finished"}

    for t in tasks:
        by_status[t.status] = by_status.get(t.status, 0) + 1
        team_key = t.team or "unassigned"
        by_team[team_key] = by_team.get(team_key, 0) + 1
        by_repo[t.repo] = by_repo.get(t.repo, 0) + 1
        if t.pull_requests:
            with_prs += 1
        if t.status in active_statuses or t.status_detail in {"working", "waiting_for_user", "waiting_for_approval"}:
            active += 1
        if t.status == "error" or t.status_detail == "error":
            errors += 1
        if t.status in finished_statuses or t.status_detail == "finished":
            finished += 1

    return {
        "generated_at": _utcnow(),
        "summary": {
            "total_processed": total,
            "active": active,
            "finished_signals": finished,
            "error_signals": errors,
            "with_pull_requests": with_prs,
            # "success" for demo purposes: finished or has a PR attached
            "success_signals": finished + with_prs,
        },
        "by_status": by_status,
        "by_team": by_team,
        "by_repo": by_repo,
        "tasks": [t.model_dump() for t in tasks],
        "notes": [
            "success_signals combines finished sessions and sessions with PR URLs — refine with Devin metrics APIs later.",
            "Group by team/repo for controlled multi-team Devin rollouts.",
        ],
    }


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _ensure_state_dir()
    if not STATE_FILE.exists():
        save_state(StateStore())
    logger.info(
        "Orchestrator ready state_file=%s default_repo=%s org_configured=%s",
        STATE_FILE,
        DEFAULT_REPO,
        bool(DEVIN_ORG_ID and DEVIN_API_KEY),
    )
    yield


app = FastAPI(
    title="Devin Issue Remediation Orchestrator",
    description=(
        "Thin orchestrator that triggers Devin sessions to remediate GitHub issues "
        "(demo focus: breaking-change dependency upgrades in Apache Superset forks)."
    ),
    version="0.1.0",
    lifespan=lifespan,
)

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "default_repo": DEFAULT_REPO,
        "devin_configured": bool(DEVIN_API_KEY and DEVIN_ORG_ID),
        "github_token_configured": bool(GITHUB_TOKEN),
        "state_file": str(STATE_FILE),
    }


@app.post("/trigger", response_model=TaskRecord)
async def trigger(body: TriggerRequest) -> TaskRecord:
    """
    Main entry point: start a Devin session for a single issue.

    Demo usage:
      curl -X POST localhost:8000/trigger \\
        -H 'Content-Type: application/json' \\
        -d '{"issue_number": 1, "repo": "you/superset-fork", "team": "platform"}'
    """
    return await trigger_remediation(
        issue_number=body.issue_number,
        repo=body.repo,
        team=body.team,
        issue_title=body.issue_title,
        issue_body=body.issue_body,
    )


@app.post("/poll")
async def poll(
    repo: Optional[str] = Query(None, description="owner/name; defaults to DEFAULT_REPO"),
    label: str = Query("DEVIN_FIX", description="GitHub label that marks issues for remediation"),
    team: Optional[str] = Query(None, description="Optional team tag applied to triggered sessions"),
    skip_existing: bool = Query(True, description="Skip issues already present in state"),
) -> dict[str, Any]:
    """
    Nice-to-have: scan open issues with a label and trigger remediations.

    Requires GITHUB_TOKEN. Primary demo path remains POST /trigger.
    """
    target_repo = (repo or DEFAULT_REPO).strip()
    issues = await list_open_issues_with_label(target_repo, label)
    triggered: list[TaskRecord] = []
    skipped: list[int] = []

    for issue in issues:
        number = issue["number"]
        if skip_existing and find_task(target_repo, number):
            skipped.append(number)
            continue
        task = await trigger_remediation(
            issue_number=number,
            repo=target_repo,
            team=team,
            issue_title=issue.get("title"),
            issue_body=issue.get("body"),
        )
        triggered.append(task)

    return {
        "repo": target_repo,
        "label": label,
        "found": len(issues),
        "triggered": [t.model_dump() for t in triggered],
        "skipped": skipped,
    }


@app.get("/tasks")
async def tasks(
    refresh: bool = Query(
        False,
        description="If true, best-effort refresh each task's status from Devin API",
    ),
) -> dict[str, Any]:
    state = load_state()
    records = state.tasks
    if refresh and records:
        refreshed: list[TaskRecord] = []
        for t in records:
            refreshed.append(await refresh_task_from_devin(t))
        records = refreshed
    return {
        "count": len(records),
        "tasks": [t.model_dump() for t in records],
    }


@app.get("/report")
async def report(
    refresh: bool = Query(False, description="Refresh session statuses before summarizing"),
) -> dict[str, Any]:
    state = load_state()
    records = state.tasks
    if refresh and records:
        records = [await refresh_task_from_devin(t) for t in records]
    return build_report(records)


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request) -> HTMLResponse:
    """Simple HTML dashboard for Loom demos."""
    state = load_state()
    report_data = build_report(state.tasks)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "report": report_data,
            "tasks": state.tasks,
            "default_repo": DEFAULT_REPO,
            "devin_configured": bool(DEVIN_API_KEY and DEVIN_ORG_ID),
        },
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000")),
        reload=os.getenv("RELOAD", "false").lower() == "true",
    )
