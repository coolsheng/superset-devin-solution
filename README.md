# Devin Issue Remediation Orchestrator

Local demo service: label a GitHub issue (or call `/trigger`) → orchestrator starts a **Devin** session → Devin explores the repo, fixes the issue, opens a PR, and comments on the issue.

**Demo focus:** one breaking-change dependency upgrade on a forked Superset repo.

```mermaid
flowchart LR
    subgraph Triggers
        OP["Operator<br/>POST /trigger"]
        GH_L["GitHub Issues<br/>label: Devin:remediate"]
        SMEE["SMEE proxy<br/>local only"]
    end

    subgraph Orchestrator
        API["FastAPI<br/>app.py"]
        STATE[("state.json")]
        UI["/ · /tasks · /report"]
    end

    subgraph External
        GH["GitHub API<br/>fetch issue + labels"]
        DEVIN["Devin API v3<br/>create session"]
        WORK["GitHub issue + PR<br/>comments · fix · PR"]
    end

    OP --> API
    GH_L --> SMEE --> API
    GH_L -.->|public host| API
    API -->|"label gate"| GH
    API -->|"session + tags"| DEVIN
    API --> STATE --> UI
    DEVIN --> WORK
```

---

## Prerequisites

| Need | Notes |
|------|--------|
| **Devin** | API key (`DEVIN_API_KEY`, often `cog_…`), org id (`DEVIN_ORG_ID`, `org-…`), and Devin connected to your GitHub fork (so it can comment + open PRs) |
| **Docker** + Compose | Recommended path below. Or Python 3.11+ (see [Without Docker](#without-docker)) |
| **Target repo** | Fork with at least one open issue (e.g. a dependency upgrade) |
| **Label** | Create label **`Devin:remediate`** on that repo and apply it to the issue you want remediated |
| **Node / npx** | Only if you demo the GitHub **label → webhook** path via SMEE |

Optional: `GITHUB_TOKEN` if the fork is private or you hit GitHub rate limits.

---

## 1. Configure

```bash
cp .env.example .env
```

Edit `.env` and set at least:

```bash
DEVIN_API_KEY=cog_...
DEVIN_ORG_ID=org-...
DEFAULT_REPO=https://github.com/coolsheng/superset-devin-tes
```

Leave `GITHUB_WEBHOOK_SECRET` unset for local SMEE testing.

---

## 2. Start the orchestrator

```bash
docker compose up --build -d

# sanity check
curl -s http://localhost:8000/health | jq
open http://localhost:8000/          # simple status dashboard
```

OpenAPI docs: [http://localhost:8000/docs](http://localhost:8000/docs)

State lives in Docker volume `orchestrator-state` (`/data/state.json` in the container).

---

## 3. Run the demo

**Issue must already have the `Devin:remediate` label.** Without it, `/trigger` returns `400`.

### Option A — Manual trigger (fastest for a live demo)

```bash
curl -s -X POST http://localhost:8000/trigger \
  -H 'Content-Type: application/json' \
  -d '{
    "issue_number": 1,
    "repo": "your-org/superset-fork",
    "team": "platform"
  }' | jq
```

Or omit `issue_number` — the service picks the first open labeled issue on `DEFAULT_REPO`:

```bash
curl -s -X POST http://localhost:8000/trigger \
  -H 'Content-Type: application/json' \
  -d '{"team": "platform"}' | jq
```

### Option B — GitHub label + webhook (SMEE)

GitHub cannot reach `localhost`. [SMEE](https://smee.io) tunnels deliveries to your machine.

1. Keep the orchestrator running on port **8000**.
2. Create a channel at [https://smee.io/new](https://smee.io/new), then start the proxy with that URL:

```bash
SMEE_URL=https://smee.io/<your-channel> ./scripts/smee-proxy.sh
```

3. On the target repo: **Settings → Webhooks → Add webhook**

| Field | Value |
|-------|--------|
| Payload URL | the SMEE channel URL printed by the script |
| Content type | `application/json` |
| Secret | leave blank (unless you set `GITHUB_WEBHOOK_SECRET`) |
| Events | **Issues** only |
| Active | checked |

4. Apply label **`Devin:remediate`** on an issue. That is the only label action that starts a session.

Keep **both** the orchestrator and `./scripts/smee-proxy.sh` running while you demo. Ctrl+C stops the proxy.

---

## 4. What success looks like

From the `/trigger` (or webhook) response, open `session_url` in the browser.

You should also see:

| Where | What |
|-------|------|
| **Devin session** | Agent exploring → fixing → opening a PR |
| **GitHub issue** | Progress comments + final summary with PR link |
| **Dashboard** | [http://localhost:8000/](http://localhost:8000/) |
| **Task list** | `curl -s 'http://localhost:8000/tasks?refresh=true' \| jq` |

`?refresh=true` pulls the latest status from Devin (there is no background poller).

---

## Environment variables

| Variable | Required | Description |
|----------|----------|-------------|
| `DEVIN_API_KEY` | **Yes** | Service user bearer token |
| `DEVIN_ORG_ID` | **Yes** | Organization id (`org-…`) |
| `DEFAULT_REPO` | Recommended | Default `owner/name` when `/trigger` omits `repo` |
| `DEFAULT_TEAM` | No | Team tag for webhook-triggered sessions |
| `DEVIN_MODE` | No | `normal` (default), `fast`, etc. |
| `GITHUB_TOKEN` | No | Private repos / higher rate limits |
| `GITHUB_WEBHOOK_SECRET` | No | HMAC for real GitHub deliveries; leave unset for SMEE |
| `REMEDIATE_LABEL` | No | Default `Devin:remediate` |
| `STATE_FILE` | No | Docker default: `/data/state.json` |
| `LOG_LEVEL` | No | Default `INFO` |

---

## Without Docker

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# fill in DEVIN_API_KEY, DEVIN_ORG_ID, DEFAULT_REPO

set -a && source .env && set +a
mkdir -p data
export STATE_FILE=./data/state.json

uvicorn app:app --host 0.0.0.0 --port 8000 --reload
```

Then use the same trigger / SMEE steps as above.

---

## Troubleshooting

| Symptom | Likely cause |
|---------|----------------|
| `/trigger` → `400` about label | Issue missing **`Devin:remediate`** |
| Session created but no PR / comments | Devin not connected to the GitHub fork |
| Wrong / empty issue | `DEFAULT_REPO` must be `owner/name`, not a full URL |
| Webhook does nothing | Event not `issues` + `labeled` + exact label name; or SMEE/proxy not running |
| Stale dashboard status | Call `/tasks?refresh=true` or reload after a refresh |

---

## TODOs

* Add authentication and authorisation for the orchestrator API
* Add rate limiting for the orchestrator API if to be used in production
* Add more comprehensive logging and monitoring
* Add errorhandling for more robust implementation

## License

See [LICENSE](./LICENSE).
