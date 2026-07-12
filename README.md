# Devin Issue Remediation Orchestrator

Thin **event-driven orchestrator** that uses the **Devin API as the core engineering primitive** to remediate GitHub issues in a forked Apache Superset repository.

**Demo focus:** one **breaking-change dependency upgrade** issue
**Orchestrator role:** trigger sessions, tag them for team/repo rollouts, and expose lightweight system state.


---

## Architecture (intentionally thin)

| Layer | Approach |
|-------|----------|
| **Engineering work** | Devin session (explore → fix → PR → issue comments) |
| **Trigger** | `POST /webhook` (label applied) + `POST /trigger` (manual, label-gated) |
| **Per-issue visibility** | Devin comments on the original GitHub issue |
| **System observability** | JSON state file + `/tasks` + `/report` + simple HTML `/` |
| **Extensibility** | `repo` + `team` params; sessions tagged for multi-team rollouts |

**Out of scope for this build:** complex dashboards, Devin metrics/audit APIs.

```mermaid
flowchart LR
    subgraph Triggers
        OP["Operator / Demo script"]
        GHev["GitHub Issues event<br/>action: labeled"]
    end

    subgraph Control plane
        API["FastAPI Orchestrator"]
        STATE[("state.json")]
        OBS["/tasks · /report · /"]
    end

    subgraph External
        GH["GitHub API<br/>issues + labels"]
        DEVIN["Devin API v3"]
        GHwork["GitHub issue + PR"]
    end

    OP -->|"POST /trigger"| API
    GHev -->|"POST /webhook"| API
    API -->|"fetch issue · check<br/>Devin:remediate label"| GH
    API -->|"create session<br/>+ tags"| DEVIN
    API --> STATE
    STATE --> OBS
    DEVIN -->|"explore → fix → PR<br/>+ issue comments"| GHwork
```

---

## Prerequisites

1. **Devin access** with API enabled  
   - Service user API key (`DEVIN_API_KEY`, often `cog_…`)  
   - Organization ID (`DEVIN_ORG_ID`, `org-…`)  
   - Devin connected to the **target GitHub fork** (so it can comment + open PRs)
2. **Docker** + Docker Compose (recommended), *or* Python 3.11+
3. A **forked Superset repo** with at least one remediation issue (e.g. dependency upgrade)

Optional:

- `GITHUB_TOKEN` — helps GitHub rate limits / private repos when fetching issues
- `GITHUB_WEBHOOK_SECRET` — HMAC verification for real GitHub deliveries
- Label **`Devin:remediate`** on issues you want Devin to pick up (`REMEDIATE_LABEL`)

---

## Quick start (Docker)

```bash
# 1. Configure env
cp .env.example .env
# Edit .env — set DEVIN_API_KEY, DEVIN_ORG_ID, DEFAULT_REPO

# 2. Build & run
docker compose up --build -d

# 3. Health check
curl -s http://localhost:8000/health | jq

# 4. Open dashboard
open http://localhost:8000/
```

State is persisted on the Docker volume `orchestrator-state` (`/data/state.json` in the container).

---

## Local run (without Docker)

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# export vars from .env, or use a tool that loads it

mkdir -p data
export STATE_FILE=./data/state.json
export DEVIN_API_KEY=...
export DEVIN_ORG_ID=...
export DEFAULT_REPO=your-org/superset-fork

uvicorn app:app --host 0.0.0.0 --port 8000 --reload
```

---

## API

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/webhook` | **Event entry.** GitHub Issues webhook when `Devin:remediate` is applied. |
| `POST` | `/trigger` | **Manual entry.** Create a Devin session for one labeled issue. |
| `GET`  | `/tasks` | List tracked tasks. `?refresh=true` syncs status from Devin. |
| `GET`  | `/report` | Leadership summary (totals, active, success signals, by team/repo). |
| `GET`  | `/` | Simple HTML dashboard. |
| `GET`  | `/health` | Liveness + config flags. |

Interactive docs: [http://localhost:8000/docs](http://localhost:8000/docs)

### Label gate

`/trigger` only starts a session if the issue already has **`Devin:remediate`** (override with `REMEDIATE_LABEL`).

`/webhook` starts a session when GitHub delivers `issues` + `action: labeled` for that same label.

If `/trigger` is called without the label, it returns `400` with:

```json
{"error": "Issue does not have the Devin:remediate label", "...": "..."}
```

### GitHub webhook (`POST /webhook`)

Point a GitHub repo webhook at the orchestrator (directly if public, or via SMEE for local dev).

| Field | Value |
|-------|--------|
| Payload URL | `https://<host>/webhook` **or** your SMEE channel URL |
| Content type | `application/json` |
| Secret | optional; set `GITHUB_WEBHOOK_SECRET` to match |
| Events | **Issues** only |

**When a session is created:**

- `issues.labeled` and the new label is exactly `Devin:remediate` (`REMEDIATE_LABEL`)
- Other issue actions (`opened`, `edited`, other labels, etc.) are acknowledged but **ignored**
- PRs are ignored
- Already-tracked issues with an active session are skipped

GitHub cannot filter webhooks by label name — subscribe to **Issues**, and the orchestrator filters for `Devin:remediate`.

#### Local dev with SMEE.io

GitHub cannot reach `localhost`. [SMEE](https://smee.io) tunnels webhook deliveries to your machine.

1. **Create a channel** at [https://smee.io](https://smee.io) (or reuse an existing one).
2. **Start the orchestrator** (Docker or local uvicorn on port 8000).
3. **Start the SMEE proxy** (requires Node.js / `npx`):

```bash
./scripts/smee-proxy.sh
```

Default channel and target (override with env vars if needed):

```bash
# Defaults baked into the script — change SMEE_URL if you use another channel
SMEE_URL=https://smee.io/xxx
TARGET=http://localhost:8000/webhook

# One-liner equivalent:
npx --yes smee-client --url https://smee.io/xxx --target http://localhost:8000/webhook
```

4. **Configure the GitHub webhook** on the target repo (**Settings → Webhooks → Add webhook**):

| Field | Value |
|-------|--------|
| Payload URL | `https://smee.io/xxx` (your channel URL) |
| Content type | `application/json` |
| Secret | leave blank unless `GITHUB_WEBHOOK_SECRET` is set |
| Events | **Let me select individual events** → **Issues** |
| Active | checked |

5. **Test:** GitHub sends a `ping` on save (SMEE + orchestrator should show it). Then apply label **`Devin:remediate`** on an issue — that is the only label that starts a Devin session.

Keep both the orchestrator and `./scripts/smee-proxy.sh` running while testing. Stop with Ctrl+C when done.

Smoke-test the receiver without GitHub/SMEE:

```bash
curl -s -X POST http://localhost:8000/webhook \
  -H 'Content-Type: application/json' \
  -H 'X-GitHub-Event: issues' \
  -H 'X-GitHub-Delivery: local-test-1' \
  -d '{
    "action": "labeled",
    "label": {"name": "Devin:remediate"},
    "issue": {
      "number": 1,
      "title": "Upgrade dependency X (breaking)",
      "body": "Bump major version and fix call sites.",
      "labels": [{"name": "Devin:remediate"}]
    },
    "repository": {"full_name": "your-org/superset-fork"}
  }' | jq
```

### Manual trigger (`POST /trigger`)

```bash
# Explicit issue (must already have label Devin:remediate)
curl -s -X POST http://localhost:8000/trigger \
  -H 'Content-Type: application/json' \
  -d '{
    "issue_number": 1,
    "repo": "your-org/superset-fork",
    "team": "platform"
  }' | jq

# Or omit issue_number — auto-picks the first open labeled issue on DEFAULT_REPO
curl -s -X POST http://localhost:8000/trigger \
  -H 'Content-Type: application/json' \
  -d '{"team": "platform"}' | jq
```

Response (shape):

```json
{
  "issue_number": 1,
  "repo": "your-org/superset-fork",
  "team": "platform",
  "session_id": "devin-…",
  "session_url": "https://app.devin.ai/sessions/…",
  "status": "running",
  "tags": ["issue:1", "repo:your-org/superset-fork", "team:platform", "..."],
  "created_at": "…",
  "updated_at": "…"
}
```

Optional body fields:

- `issue_title` / `issue_body` — override GitHub fetch (useful for private repos without a token)

### Observability

```bash
curl -s 'http://localhost:8000/tasks?refresh=true' | jq
curl -s 'http://localhost:8000/report?refresh=true' | jq
```

---

## Demo script (Loom / VP narrative)

### Story beats

1. **What** — Breaking dependency upgrades in complex monorepos (Superset) are high-context, iterative, and hard to script.
2. **How** — Label or manual trigger hits the orchestrator; Devin explores, patches, opens a PR, and comments on the issue.
3. **Why Devin** — Context-heavy engineering work is the product; the orchestrator is a reliable control plane.
4. **When next** — Team-scoped tags + Devin metrics/audit APIs for controlled multi-team rollout measurement.

---

## Environment variables

| Variable | Required | Description |
|----------|----------|-------------|
| `DEVIN_API_KEY` | **Yes** | Service user bearer token |
| `DEVIN_ORG_ID` | **Yes** | Organization id (`org-…`) |
| `DEFAULT_REPO` | Recommended | Default `owner/name` for `/trigger` |
| `DEFAULT_TEAM` | No | Team tag for webhook-triggered sessions |
| `DEVIN_API_BASE` | No | Default `https://api.devin.ai` |
| `DEVIN_MODE` | No | `normal` (default), `fast`, etc. |
| `GITHUB_TOKEN` | No | PAT for private repos / higher rate limits |
| `GITHUB_WEBHOOK_SECRET` | No | HMAC secret for `X-Hub-Signature-256` |
| `REMEDIATE_LABEL` | No | Label gate / webhook target (default `Devin:remediate`) |
| `STATE_FILE` | No | Path to JSON state (Docker: `/data/state.json`) |
| `LOG_LEVEL` | No | Default `INFO` |

---

## Devin prompt strategy

On each `/trigger`, the orchestrator builds a prompt that instructs Devin to:

1. Treat the work as a **breaking-change dependency upgrade** (or the issue’s actual type).
2. **Explore** impact across the codebase.
3. Make **minimal but complete** fixes.
4. **Comment progress** on the original GitHub issue.
5. Open a **PR linked to the issue**.
6. Post a **final summary** on the issue (including PR URL).

Sessions are created with:

- `repos: [owner/name]`
- tags: `issue:{n}`, `repo:{owner/name}`, `team:{team}` (if provided), `orchestrator:superset-devin-solution`

---

## Project layout

```
.
├── app.py                 # FastAPI app, Devin client, state, endpoints
├── scripts/
│   └── smee-proxy.sh      # Local SMEE.io → localhost:8000/webhook
├── templates/
│   └── dashboard.html     # Simple Loom dashboard
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
├── .env.example
└── README.md
```

---

## Notes & limitations

- **No background worker** — status stays current if you pass `?refresh=true` or re-open the dashboard after a refresh call.
- **Success signals** in `/report` are intentionally lightweight (finished sessions + PRs). Prefer Devin’s metrics APIs for production KPIs.
- **GitHub access for Devin** must be configured in Devin itself; the orchestrator does not push code.
- Re-triggering the same `(repo, issue_number)` via `/trigger` **updates** the existing state record; webhooks skip active sessions.

---

## License

See [LICENSE](./LICENSE).
