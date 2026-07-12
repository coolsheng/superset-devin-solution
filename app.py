"""
Devin Issue Remediation Orchestrator
====================================

Thin event-driven FastAPI service that uses the Devin API as the core primitive
to remediate GitHub issues (focus: breaking-change dependency upgrades).

Design choices (kept intentionally simple for a demo-ready build):
- Trigger paths: POST /trigger (manual, label-gated) + POST /webhook (GitHub label events).
- Per-issue visibility: Devin is instructed to comment on the original GitHub issue.
- System observability: lightweight JSON state file + /tasks + /report.
- Extensibility: optional repo + team params; team/repo stored and taggable on sessions.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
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
DEFAULT_TEAM = os.getenv("DEFAULT_TEAM", "") or None
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
# Optional. When set, POST /webhook verifies X-Hub-Signature-256.
GITHUB_WEBHOOK_SECRET = os.getenv("GITHUB_WEBHOOK_SECRET", "")
# Issues must carry this label before /trigger will start a Devin session.
# Webhook fires when this label is applied (issues.labeled).
REMEDIATE_LABEL = os.getenv("REMEDIATE_LABEL", "Devin:remediate")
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

    issue_number: Optional[int] = Field(
        None,
        ge=1,
        description=(
            "GitHub issue number to remediate. If omitted, uses the first open issue "
            f"with the `{REMEDIATE_LABEL}` label."
        ),
    )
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
        description="Optional title override (otherwise fetched from GitHub).",
    )
    issue_body: Optional[str] = Field(
        None,
        description="Optional body override (otherwise fetched from GitHub).",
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

    return f"""You are a senior staff engineer maintaining Apache Superset. You have been given a GitHub issue to remediate autonomously as part of an automated workflow.

## Context
- Repository: `{repo}`
- Issue: #{issue_number} — {title}
{team_line}

## Issue
{body}

## Goal
Resolve the issue with a minimal, complete, and correct fix. If it's a major dependency change, check for breaking changes to the codebase.

## How to approach this
- Start by using **DeepWiki** and existing indexed knowledge to understand the relevant parts of the codebase quickly.
- Focus on understanding the impact of the change before editing.
- Make the smallest set of changes that fully resolves the issue.
- Verify your changes (run tests, linters, or type checks where relevant) and fix any issues you introduce.
- Work on a new branch. Never push directly to the default branch.
- PR your resulting fix against Master branch

## Communication
- Post updates on the **original issue** (#{issue_number}) at key moments: after exploration, if you hit blockers, and when finished.
- When done, leave a clear final comment on the issue that includes: what changed, verification steps, risks/follow-ups, time taken to fully implement and the PR link.
- Also add a brief comment on the **Pull Request** summarizing the fix.

## Guardrails (Important)
- Stay strictly in scope of the reported issue. Do not perform unrelated refactors or dependency upgrades.
- If you cannot fully resolve the issue, clearly document what you attempted and what remains.
- Leave the PR in a state ready for human review.

Work autonomously and professionally. Focus on delivering a high-quality, minimal fix.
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
# GitHub helpers (issue fetch + label gate)
# ---------------------------------------------------------------------------


def _normalize_repo(repo: str) -> str:
    """Accept owner/name or a github.com URL; return owner/name."""
    repo = repo.strip().rstrip("/")
    for prefix in (
        "https://github.com/",
        "http://github.com/",
        "github.com/",
    ):
        if repo.lower().startswith(prefix):
            repo = repo[len(prefix) :]
            break
    if repo.endswith(".git"):
        repo = repo[: -len(".git")]
    return repo


def _github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "superset-devin-orchestrator",
    }
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    return headers


def _issue_label_names(issue: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for label in issue.get("labels") or []:
        if isinstance(label, dict) and label.get("name"):
            names.add(str(label["name"]))
        elif isinstance(label, str):
            names.add(label)
    return names


def _require_remediate_label(issue: dict[str, Any], *, repo: str, issue_number: int) -> None:
    labels = _issue_label_names(issue)
    if REMEDIATE_LABEL not in labels:
        raise HTTPException(
            status_code=400,
            detail={
                "error": f"Issue does not have the {REMEDIATE_LABEL} label",
                "repo": repo,
                "issue_number": issue_number,
                "required_label": REMEDIATE_LABEL,
                "labels": sorted(labels),
            },
        )


async def fetch_github_issue(repo: str, issue_number: int) -> dict[str, Any]:
    """Fetch issue from GitHub. Works unauthenticated for public repos (rate-limited)."""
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


async def get_issues_with_label(
    repo: str,
    label: str,
    *,
    state: str = "open",
) -> list[dict[str, Any]]:
    """List issues with a given label. Excludes pull requests."""
    url = f"https://api.github.com/repos/{repo}/issues"
    params = {"state": state, "labels": label, "per_page": 50}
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
        return [i for i in resp.json() if "pull_request" not in i]


async def find_first_issue_with_label(repo: str, label: str) -> dict[str, Any]:
    """Return the first open issue with the remediable label."""
    issues = await get_issues_with_label(repo, label, state="open")
    if not issues:
        raise HTTPException(
            status_code=404,
            detail=f"No open issues with label {label!r} in {repo}",
        )
    return issues[0]


# ---------------------------------------------------------------------------
# GitHub webhook helpers
# ---------------------------------------------------------------------------


def _verify_github_signature(body: bytes, signature_header: str | None) -> None:
    """
    Verify X-Hub-Signature-256 when GITHUB_WEBHOOK_SECRET is configured.
    No-op when secret is unset (convenient for local SMEE.io testing).
    """
    if not GITHUB_WEBHOOK_SECRET:
        return
    if not signature_header or not signature_header.startswith("sha256="):
        raise HTTPException(status_code=401, detail="Missing or invalid X-Hub-Signature-256")
    expected = hmac.new(
        GITHUB_WEBHOOK_SECRET.encode("utf-8"),
        body,
        hashlib.sha256,
    ).hexdigest()
    received = signature_header.removeprefix("sha256=")
    if not hmac.compare_digest(expected, received):
        raise HTTPException(status_code=401, detail="Webhook signature mismatch")


def _should_trigger_from_label_event(payload: dict[str, Any]) -> tuple[bool, str]:
    """
    Fire only when the remediable label is applied to a real issue.

    GitHub delivers this as X-GitHub-Event: issues, action: labeled.
    """
    action = payload.get("action")
    issue = payload.get("issue") or {}

    if "pull_request" in issue:
        return False, "ignored: pull_request"

    if action != "labeled":
        return False, f"ignored: action={action} (want labeled)"

    label_name = (payload.get("label") or {}).get("name") or ""
    if label_name != REMEDIATE_LABEL:
        return False, f"ignored: label={label_name!r} (want {REMEDIATE_LABEL!r})"

    return True, f"accepted: labeled {REMEDIATE_LABEL}"


# ---------------------------------------------------------------------------
# Core remediation flow
# ---------------------------------------------------------------------------


async def trigger_remediation(
    *,
    issue_number: int | None = None,
    repo: str | None = None,
    team: str | None = None,
    issue_title: str | None = None,
    issue_body: str | None = None,
    gh_issue: dict[str, Any] | None = None,
    require_label: bool = True,
) -> TaskRecord:
    """
    Resolve the target issue, enforce the remediable label, create a Devin session.

    If issue_number is omitted, auto-selects the first open issue with REMEDIATE_LABEL.
    """
    repo = _normalize_repo(repo or DEFAULT_REPO)
    if "/" not in repo or repo.count("/") != 1:
        raise HTTPException(
            status_code=400,
            detail="repo must be in owner/name format (or a github.com URL)",
        )

    if gh_issue is None:
        if issue_number is not None:
            gh_issue = await fetch_github_issue(repo, issue_number)
        else:
            # Bonus: auto-find the first open issue with the remediable label.
            gh_issue = await find_first_issue_with_label(repo, REMEDIATE_LABEL)
            issue_number = int(gh_issue["number"])
    else:
        issue_number = int(issue_number or gh_issue["number"])

    if "pull_request" in gh_issue:
        raise HTTPException(
            status_code=400,
            detail=f"{repo}#{issue_number} is a pull request, not an issue",
        )

    if require_label:
        _require_remediate_label(gh_issue, repo=repo, issue_number=issue_number)

    issue_title = issue_title or gh_issue.get("title")
    issue_body = issue_body if issue_body is not None else gh_issue.get("body")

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
        "default_repo": _normalize_repo(DEFAULT_REPO),
        "remediate_label": REMEDIATE_LABEL,
        "devin_configured": bool(DEVIN_API_KEY and DEVIN_ORG_ID),
        "github_token_configured": bool(GITHUB_TOKEN),
        "webhook_secret_configured": bool(GITHUB_WEBHOOK_SECRET),
        "state_file": str(STATE_FILE),
        "mode": DEVIN_MODE
    }


@app.post("/trigger", response_model=TaskRecord)
async def trigger(body: TriggerRequest) -> TaskRecord:
    """
    Manual entry point: start a Devin session for one issue that has the remediable label.

    - With issue_number: fetch that issue; reject if it lacks REMEDIATE_LABEL.
    - Without issue_number: auto-pick the first open issue labeled REMEDIATE_LABEL.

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


@app.post("/webhook")
async def github_webhook(
    request: Request,
    x_github_event: Optional[str] = Header(None, alias="X-GitHub-Event"),
    x_hub_signature_256: Optional[str] = Header(None, alias="X-Hub-Signature-256"),
    x_github_delivery: Optional[str] = Header(None, alias="X-GitHub-Delivery"),
) -> dict[str, Any]:
    """
    GitHub webhook receiver for label-change events.

    Configure a repo webhook with event type **Issues**. This handler starts a
    Devin session when action is ``labeled`` and the new label is REMEDIATE_LABEL
    (default ``Devin:remediate``).

    Signature verification runs only when GITHUB_WEBHOOK_SECRET is set.
    """
    body = await request.body()
    _verify_github_signature(body, x_hub_signature_256)

    event = (x_github_event or "").strip()
    delivery = x_github_delivery or "unknown"

    if event == "ping":
        logger.info("GitHub webhook ping delivery=%s", delivery)
        return {"ok": True, "event": "ping", "delivery": delivery}

    if event != "issues":
        logger.info("Ignoring GitHub event=%s delivery=%s", event, delivery)
        return {
            "ok": True,
            "event": event,
            "action": None,
            "handled": False,
            "reason": "unsupported event",
            "delivery": delivery,
        }

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

    action = payload.get("action")
    should, reason = _should_trigger_from_label_event(payload)
    logger.info(
        "GitHub issues webhook delivery=%s action=%s should_trigger=%s reason=%s",
        delivery,
        action,
        should,
        reason,
    )
    if not should:
        return {
            "ok": True,
            "event": event,
            "action": action,
            "handled": False,
            "reason": reason,
            "delivery": delivery,
        }

    issue = payload.get("issue") or {}
    repo_full = (payload.get("repository") or {}).get("full_name")
    if not repo_full:
        raise HTTPException(status_code=400, detail="Missing repository.full_name in payload")
    issue_number = issue.get("number")
    if not issue_number:
        raise HTTPException(status_code=400, detail="Missing issue.number in payload")

    # Avoid duplicate sessions on redelivery or re-label noise.
    existing = find_task(repo_full, int(issue_number))
    if existing and existing.session_id and existing.status not in {"error"}:
        logger.info(
            "Skipping webhook trigger for %s#%s — already tracked session_id=%s status=%s",
            repo_full,
            issue_number,
            existing.session_id,
            existing.status,
        )
        return {
            "ok": True,
            "event": event,
            "action": action,
            "handled": False,
            "reason": "already tracked",
            "delivery": delivery,
            "task": existing.model_dump(),
        }

    task = await trigger_remediation(
        issue_number=int(issue_number),
        repo=repo_full,
        team=DEFAULT_TEAM,
        gh_issue=issue,
    )
    return {
        "ok": True,
        "event": event,
        "action": action,
        "handled": True,
        "reason": reason,
        "delivery": delivery,
        "task": task.model_dump(),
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
