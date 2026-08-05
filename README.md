# Deep Due-Diligence — Multi-Agent Research & Report Platform

A full-stack platform that runs **deep multi-agent due-diligence research** on **companies**
and **individuals** using Claude models, and produces **cited reports** with verified
`[n]` hyperlinked citations.

Every run produces **two artifacts**, both stored as JSON, viewable in the UI, and
exportable to **PDF** and **Word**:

- **RAW report** — complete per-agent visibility (every research agent's full output + every source).
- **FINAL report** — a consolidated, sectioned, citation-verified deliverable.

The pipeline is orchestrated with **LangGraph** (orchestrator–worker pattern), observed in
**Langfuse**, persisted in **PostgreSQL**, and the Claude model is **configurable from the
UI** at run level and per role/agent (default `claude-sonnet-4-6`).

Job scheduling uses a **Postgres-native slot queue** (no Redis/RQ required) — an async
background loop inside the FastAPI process claims slots with `FOR UPDATE SKIP LOCKED`,
heartbeats every 15 s, and auto-requeues stuck jobs.

> **Setup & run instructions live in [SETUP.md](SETUP.md).** This file is the architecture
> and reference guide.

---

## Table of contents

- [Highlights](#highlights)
- [Architecture](#architecture)
- [Agent orchestration (the pipeline)](#agent-orchestration-the-pipeline)
- [The five pipeline nodes](#the-five-pipeline-nodes)
- [Tech stack](#tech-stack)
- [Repository layout](#repository-layout)
- [Quick start](#quick-start)
- [Configuration (`.env`)](#configuration-env)
- [Workflow config (YAML)](#workflow-config-yaml)
- [Model selection](#model-selection)
- [Citations & verification](#citations--verification)
- [Parallel runs & Postgres queue](#parallel-runs--postgres-queue)
- [Resumability & liveness](#resumability--liveness)
- [API reference](#api-reference)
- [Observability (Langfuse)](#observability-langfuse)
- [Compliance & ethics](#compliance--ethics)
- [Acceptance criteria](#acceptance-criteria)

---

## Highlights

| Capability | Detail |
|---|---|
| Two subject types | **Company** and **Individual**, each with its own required report sections. |
| Orchestrator–worker swarm | A planner fans out a parallel swarm of research agents, then aggregate → write → verify → render. |
| Verified citations | Every FINAL claim is grounded by an LLM-as-judge verifier against stored source text; coverage + faithfulness scored. |
| RAW + FINAL artifacts | Stored as JSONB; rendered to markdown; exportable to PDF/Word with clickable `[n]` links. |
| UI model selection | Global default + per-role overrides + per-agent overrides, fed by a server-driven catalog. |
| Live progress | SSE stream drives a live swarm view (per-agent pending → running → completed) with spinners. |
| Resumable | Postgres checkpointer; a failed/interrupted run resumes from its last completed node. |
| Postgres slot queue | `queue_slots` table (N rows = N max concurrent jobs); `FOR UPDATE SKIP LOCKED` for safe concurrent claiming; heartbeat + exponential-backoff retry; no Redis/RQ needed. |
| Observed | One Langfuse trace per run, nested spans per node/agent/tool, eval scores, prompt registry. |
| Web Unlocker | Bright Data `mcp_unlocker2` zone fetches bot-blocked URLs (403, 401, 429) via residential IPs + headless Chrome; cached snippets stored in `sources.content`. |

---

## Architecture

```mermaid
flowchart TB
  subgraph Client["Frontend — React + TS + Redux (Vite, MUI)"]
    UI["Model selector · New Run · Dashboard<br/>Swarm view (SSE) · Report viewer · Export"]
  end

  subgraph API["Backend — FastAPI"]
    REST["REST + SSE · JWT/RBAC · rate limit"]
    QUEUE["queue_loop (async, in-process)"]
  end

  subgraph Workers["Postgres queue_loop (async · inside FastAPI process)"]
    RUN["LangGraph runner<br/>StateGraph · Postgres checkpointer · heartbeat"]
    SLOTS["queue_slots table<br/>FOR UPDATE SKIP LOCKED · N slots = N concurrent"]
  end

  DB[("PostgreSQL<br/>runs · queue_slots · workflow_plans · run_agents<br/>findings · sources · reports(JSONB) · exports")]
  REDIS[("Redis (optional)<br/>SSE pub/sub")]
  LF["Langfuse<br/>traces · eval scores · prompt registry"]
  ANTH["Anthropic Claude API"]
  BD["Bright Data Web Unlocker<br/>mcp_unlocker2 zone"]

  UI -->|HTTPS| REST
  REST -->|create run → status queued| DB
  SLOTS -->|claim run| RUN
  REST <-->|read/write| DB
  REST <-->|SSE events| REDIS
  RUN -->|persist runs/agents/findings/sources/reports| DB
  RUN -->|progress events| REDIS
  RUN -->|LLM calls| ANTH
  RUN -->|search / scrape bot-blocked URLs| BD
  RUN -. traced .-> LF
  UI -. trace deep-link .-> LF
```

---

## Agent orchestration (the pipeline)

A single **planner** owns the plan and delegates to a parallel **research swarm**; an
**aggregator** consolidates; a **synthesizer** writes; a **verifier** grounds every claim
(looping back to the writer on failures); a **renderer** assembles both reports.

```mermaid
flowchart TB
  START([run created]) --> PLAN["planner<br/>load YAML template or generate plan<br/>(Opus 4.8)"]

  PLAN -->|Send fan-out| R1["research_agent #1<br/>company_profile"]
  PLAN -->|Send fan-out| R2["research_agent #2<br/>ownership & governance"]
  PLAN -->|Send fan-out| R3["research_agent #3<br/>financials"]
  PLAN -->|Send fan-out| R4["research_agent #N<br/>legal · reputation · …"]

  R1 --> AGG
  R2 --> AGG
  R3 --> AGG
  R4 --> AGG

  subgraph SWARM["parallel research swarm (tiered model, e.g. Sonnet 4.6)"]
    R1
    R2
    R3
    R4
  end

  R1 -. web_search · scrape_url .-> TOOLS[("Tool layer<br/>search · scrape · read_file · code_exec")]

  AGG["aggregator<br/>build global citation registry · dedupe<br/>resolve source ids · bucket by risk/profile"]
  AGG --> SYN["synthesizer / writer<br/>draft FINAL sections with [n] (Opus 4.8)"]
  SYN --> VER{"verifier<br/>LLM-as-judge: does each [n] support its claim?<br/>coverage + faithfulness scores (Opus 4.8)"}
  VER -->|unsupported claims & revisions remain| SYN
  VER -->|ok / budget exhausted| REN["renderer<br/>assemble RAW + FINAL JSON"]
  REN --> DONE([persist to Postgres · push eval scores])
```

The revise loop (`verifier ⇄ synthesizer`) is bounded by `MAX_REVISIONS`. The whole graph
is bounded by `RECURSION_LIMIT` super-steps.

**Mapping to the workflow definitions:** `plan.agents[]` (with `depends_on`) is the
orchestrator's decomposition. Agents whose tools include `web_search`/`scraper` become the
parallel swarm. The `risk_aggregator` agent maps to the aggregator node; `report_synthesizer`
maps to the writer; citation enforcement maps to the verifier.

---

## The five pipeline nodes

| Node | Role | Model (default) |
|---|---|---|
| **planner** | Resolve the run into a `WorkflowPlan` — load the subject-type YAML template, or generate one. Emits the research swarm. | Opus 4.8 |
| **research_agent** (×N, parallel) | Each runs a tool loop (search → scrape → extract) up to `max_iterations`, returning a narrative + structured findings with source URLs. | Sonnet 4.6 |
| **aggregator** | Build the global citation registry (dedupe by canonical URL, assign stable `[n]` ids), resolve findings → source ids, dedupe, bucket by risk (company) / profile (individual). | Opus 4.8 |
| **synthesizer** | Draft the required FINAL sections from the findings + full raw narratives + numbered source list, citing `[n]` for every sourced statement. | Opus 4.8 |
| **verifier** | LLM-as-judge: for each cited claim, check the cited source text supports it. Compute coverage + faithfulness, flag failures, loop back to the writer if budget remains. | Opus 4.8 |
| **renderer** | Assemble the RAW report (per-agent narratives + sources) and FINAL report (verified sections + scores + hyperlinked citations). | — |

---

## Tech stack

| Layer | Choice |
|---|---|
| Frontend | React 18 + TypeScript, Vite, Redux Toolkit + RTK Query, React Router, MUI |
| Backend | FastAPI (Python 3.11+), Pydantic v2, async endpoints, Uvicorn/Gunicorn |
| Orchestration | LangGraph (`StateGraph`, `Send` fan-out, Postgres checkpointer), `langchain-anthropic` |
| LLM | Anthropic Claude API (default `claude-sonnet-4-6`) |
| Observability | Langfuse v3 (`langfuse.langchain.CallbackHandler`, prompt registry, eval scores) |
| Jobs | Postgres slot queue (`queue_slots` table + `runs` table; `FOR UPDATE SKIP LOCKED`; async loop inside FastAPI; no Redis/RQ required) |
| DB | PostgreSQL 15+, SQLAlchemy 2.0 + Alembic, JSONB for report payloads |
| Realtime | Server-Sent Events (Redis pub/sub) |
| Export | PDF via WeasyPrint, Word via `python-docx` |
| Auth | JWT bearer + minimal RBAC (admin/analyst/viewer) |

---

## Repository layout

```
deep-dd/
├── backend/
│   ├── app/
│   │   ├── main.py                 # FastAPI app (CORS, rate limit, fail-fast startup; queue_loop wired into lifespan)
│   │   ├── api/                    # auth, runs, models, uploads
│   │   ├── background/
│   │   │   └── queue_loop.py       # Postgres slot queue: claim/heartbeat/release/retry logic
│   │   ├── core/                   # config, prompts, security, events, storage, observability, ratelimit
│   │   ├── db/
│   │   │   ├── models.py           # ORM models (Run, QueueSlot, Source, …)
│   │   │   ├── session.py          # async + sync session factories
│   │   │   └── alembic/versions/   # 0001_initial · 0002_planning_mode · 0003_queue_slots
│   │   └── schemas/                # Pydantic data contracts
│   ├── workflow/
│   │   ├── graph.py                # StateGraph wiring + Send fan-out
│   │   ├── state.py                # reducer-merged graph state
│   │   ├── runner.py               # executor: checkpointer, trace, heartbeat, persistence
│   │   ├── config_loader.py        # YAML/JSON → WorkflowPlan (validates cycles/tools)
│   │   ├── citations.py            # global citation registry
│   │   ├── models.py               # model resolution + catalog
│   │   ├── llm.py                  # LLM JSON invocation + cost accounting
│   │   ├── tools.py                # web_search · scrape_url (Bright Data) · read_file · code_executor
│   │   └── nodes/                  # planner, research, aggregator, synthesizer, verifier, renderer
│   ├── exporters/                  # html, pdf (WeasyPrint), docx (python-docx)
│   ├── worker.py                   # shim: execute_run() wrapper; enqueue_run() is a no-op (queue handles it)
│   ├── cli.py                      # headless run (no API/DB/UI needed)
│   ├── tests/                      # pytest unit tests
│   ├── alembic.ini · requirements.txt · .env.example
├── frontend/
│   ├── src/ (app/store.ts, api/, features/{runForm,runStream,viewer}/, components/, routes/)
│   ├── package.json · vite.config.ts · .env.example
├── config/                         # agents/tasks YAML for company + individual
├── scripts/setup/                  # setup-all · setup-fresh · run-local · stop-local · verify-all
├── docker-compose.yml
├── README.md  (this file)
└── SETUP.md
```

---

## Quick start

See **[SETUP.md](SETUP.md)** for full details. The short version (local dev):

```bash
cd deep-dd
scripts/setup/setup-all.sh      # install backend venv + frontend deps
scripts/setup/setup-fresh.sh    # create .env files, bring up DB, run migrations
# add ANTHROPIC_API_KEY, BRIGHT_DATA_API_TOKEN to backend/.env
scripts/setup/run-local.sh      # start API + worker pool + frontend
scripts/setup/verify-all.sh     # confirm UI/API/DB/Redis/env
```

API → http://localhost:8000 (docs at `/docs`) · Frontend → http://localhost:5173

Headless (no API/DB/UI):

```bash
cd backend && python cli.py --subject "Anunta Technology Management Services Limited" --type company
```

---

## Configuration (`.env`)

All settings are read from a single `.env` file via typed `pydantic-settings`
([`app/core/config.py`](backend/app/core/config.py)); the server **fails fast** on missing
required keys. Secrets never reach the client. `.env`/`.env-dev` are git-ignored; commit
`.env.example` (placeholders only). The frontend only sees `VITE_`-prefixed vars.

| Group | Key | Purpose |
|---|---|---|
| LLM | `ANTHROPIC_API_KEY` *(required)* | Claude API key |
|  | `DEFAULT_MODEL` / `RESEARCH_MODEL` / `VERIFIER_MODEL` | system defaults per role |
| Observability | `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` / `LANGFUSE_HOST` | tracing (optional) |
| Search/tools | `BRIGHT_DATA_API_TOKEN` | Bright Data API key (Web Unlocker + SERP) |
|  | `BRIGHT_DATA_UNLOCKER_ZONE` | zone name for Web Unlocker (default `mcp_unlocker2`) |
|  | `BRIGHT_DATA_SERP_ZONE` | zone name for SERP searches (default `tdi_serp`) |
|  | `REQUEST_TIMEOUT_SECONDS` | HTTP scrape timeout |
|  | `LLM_TIMEOUT_SECONDS` / `LLM_MAX_RETRIES` | Anthropic call timeout + retries |
| Content depth | `SEARCH_MAX_RESULTS` | results per web_search |
|  | `SEARCH_DEPTH` | `basic` (fast) or `advanced` (deeper) |
|  | `SEARCH_INCLUDE_RAW_CONTENT` | store full page text for the verifier |
|  | `SCRAPE_MAX_CHARS` | per-page text cap |
|  | `RESEARCH_MAX_TOKENS` / `SYNTHESIZER_MAX_TOKENS` / `AGGREGATOR_MAX_TOKENS` / `VERIFIER_MAX_TOKENS` | per-stage output budgets (raise for richer/longer reports) |
|  | `VERIFIER_SOURCE_CHARS` | source text shown to the verifier per claim |
| DB/jobs | `DATABASE_URL` *(required)* | PostgreSQL (asyncpg URL) |
|  | `REDIS_URL` | Redis for SSE pub/sub (optional; queue no longer needs it) |
|  | `QUEUE_ENABLED` | `true`/`false` — enable/disable the background queue loop |
|  | `QUEUE_MAX_CONCURRENT` | max parallel runs (number of `queue_slots` rows, default `3`) |
|  | `QUEUE_LOOP_INTERVAL_S` | tick interval in seconds (default `30`) |
|  | `QUEUE_JOB_TIMEOUT_S` | heartbeat stale threshold before auto-requeue (default `3600`) |
|  | `QUEUE_MAX_ATTEMPTS` | max retries before a run is marked `failed` (default `2`) |
| Workflow tuning | `MAX_REVISIONS` | verifier→writer revise loop cap |
|  | `MAX_SUBAGENTS` | research swarm size cap |
|  | `RECURSION_LIMIT` | LangGraph super-step guard (keep ≥ ~10; default **50**) |
|  | `RUN_BUDGET_USD` | soft per-run cost ceiling (warn) |
| Auth | `JWT_SECRET` *(required)* / `JWT_EXPIRY_MINUTES` / `CORS_ALLOWED_ORIGINS` | auth + CORS |
| Storage | `EXPORT_STORAGE_URI` | `file://…` or `s3://…` for exports |
| Frontend | `VITE_API_BASE_URL` | API base URL (non-secret) |

> ⚠️ `RECURSION_LIMIT` is a safety guard, **not** a research-depth knob. The graph needs
> ~6–10 super-steps; values below that abort runs mid-flight. Keep it at **50**.

---

## Workflow config (YAML)

Agent role/goal/tools and the task DAG are externalized under [`config/`](config/) as
CrewAI-style pairs — `agents.<type>.yaml` + `tasks.<type>.yaml` — one pair per subject type.
A single loader ([`workflow/config_loader.py`](backend/workflow/config_loader.py)) normalizes
them into the runtime `WorkflowPlan`, validating unknown agent references, dependency
cycles, and unknown tool names (fail-fast). Legacy `.json` plan exports import on the same
path. Plans can also be **generated** by the orchestrator (when no template exists) or
**edited from the UI** (`GET/PUT /api/runs/{id}/plan`) — all produce the same normalized plan.

```yaml
# config/agents.company.yaml (excerpt)
company_profile_researcher:
  role: Company Profile Analyst
  goal: Gather business model, services, footprint, employee count, founding history…
  tools: [web_search, scraper]
  max_iterations: 10
  model: claude-sonnet-4-6     # optional per-agent override
```

---

## Model selection

Resolution precedence (highest first), in [`workflow/models.py`](backend/workflow/models.py):

```
per-agent override (plan.agents[].model)
  → per-role default (model_config.role_overrides[role])
    → run-level global default (model_config.global_default)
      → system default (claude-sonnet-4-6)
```

The catalog is **server-driven** (`GET /api/models`) so models can be added without a UI
deploy. The UI's ModelSelector sets the global default and per-role overrides; advanced
users can edit per-agent models in the plan.

---

## Citations & verification

- A **global citation registry** dedupes sources by canonical URL and assigns stable
  integer ids `[1], [2], …` in order of first appearance across all agents.
- Every factual statement in the FINAL report ends with one or more `[n]` markers that
  render as **hyperlinks to the source URL**.
- The **verifier** runs an LLM-as-judge faithfulness check per cited claim against the
  stored source text, computes a **citation coverage** and **faithfulness** score (both
  pushed to Langfuse as eval scores), and flags unsupported claims.
- Unsupported claims trigger a revise loop, or are dropped / labelled `[unverified]` /
  `[estimate]` — never silently asserted. Net-worth/financial figures must be sourced or
  labelled estimates with the basis stated.

---

## Parallel runs & Postgres queue

Runs are scheduled by a **Postgres-native slot queue** — no separate worker process or
Redis queue required. An async background loop (`app/background/queue_loop.py`) starts
inside the FastAPI process at startup and drives all job scheduling.

### How it works

```
queue_slots table  (N rows = N max concurrent jobs, seeded at startup)
       │
       ▼  FOR UPDATE SKIP LOCKED  (safe across multiple server processes)
  claim slot + claim oldest "queued" run → status = "planning"
       │
       ▼  asyncio.to_thread (LangGraph is synchronous)
  execute_run(run_id)  — full research pipeline
       │
  heartbeat every 15 s (queue_slots + runs tables)
       │
  release slot on finish/fail
```

| Setting | Default | Effect |
|---|---|---|
| `QUEUE_MAX_CONCURRENT` | `3` | rows in `queue_slots` = max parallel runs |
| `QUEUE_LOOP_INTERVAL_S` | `30` | polling interval between ticks |
| `QUEUE_JOB_TIMEOUT_S` | `3600` | stale heartbeat threshold before auto-requeue |
| `QUEUE_MAX_ATTEMPTS` | `2` | retries with `2^n` second backoff before `failed` |

**Migration 0003** (`alembic/versions/0003_queue_slots.py`) adds the `queue_slots` table
and `locked_by / locked_at / heartbeat_at / attempts` columns to `runs`.

Within a single run, the research swarm branches execute in parallel via LangGraph Pregel.
More concurrency multiplies token spend and pressure on Anthropic rate limits.

---

## Resumability & liveness

- **Postgres checkpointer** snapshots state per super-step. A failed/interrupted run can be
  **resumed** (`POST /api/runs/{id}/resume`) and continues from its last completed node —
  research already done is not repeated.
- A **heartbeat** beacon (refreshed every 15 s in `queue_loop.py` directly in Postgres) lets
  the UI distinguish "alive but on a slow call" from "worker died". A run whose
  `heartbeat_at` is stale beyond `QUEUE_JOB_TIMEOUT_S` is automatically requeued by the
  next tick of the queue loop.
- The **live swarm view** (SSE) shows every research agent as a card transitioning
  pending → running → completed, plus pipeline-stage chips and a Langfuse trace deep-link.

---

## API reference

All run-creating endpoints enqueue a background job and return immediately. Auth is JWT
bearer (`POST /api/auth/register` / `login`).

```
POST   /api/runs                       create run; returns {run_id, status:"queued"}
GET    /api/runs                       paginated list (filters: subject_type, status)
GET    /api/runs/{id}                  run metadata + status + verification + liveness
GET    /api/runs/{id}/stream           SSE: planner/agent/tool/verifier progress (token via ?token=)
GET    /api/runs/{id}/plan             resolved WorkflowPlan
PUT    /api/runs/{id}/plan             edit plan before execution
POST   /api/runs/{id}/cancel           cancel a running job
POST   /api/runs/{id}/resume           re-enqueue a failed/cancelled run (resumes from checkpoint)
POST   /api/runs/{id}/review           mark reviewed (human-approval gate before export)
GET    /api/runs/{id}/raw              RAW report JSON
GET    /api/runs/{id}/final            FINAL report JSON
GET    /api/runs/{id}/export?format=pdf|docx&report=raw|final   file download (auth header)
GET    /api/runs/{id}/trace            Langfuse trace deep-link
GET    /api/models                     model catalog
POST   /api/uploads                    upload supporting docs
GET    /health                         liveness
```

---

## Observability (Langfuse)

One trace per run (forced to a deterministic id derived from the run id), with nested spans
per node/agent/tool via the LangChain `CallbackHandler`. Verifier scores
(`citation_coverage`, `faithfulness`) are pushed as eval scores. Prompt templates are
registered in the Langfuse prompt registry and refreshed when the local templates change.
The Run Detail screen surfaces the project-scoped trace deep-link. Langfuse is optional —
everything is a safe no-op when keys are absent.

---

## Compliance & ethics

Research uses **public sources only**; every claim is cited; estimates and unverified items
are labelled. Reports carry a standing disclaimer that they are **decision-support, not a
background-check product**, and must be human-reviewed before informing any decision. Human
gates: plan approval before expensive research, and a "mark reviewed" action before export.
For individuals, unverified derogatory claims are avoided (defamation risk).

---

## Acceptance criteria

| # | Requirement | Where |
|---|---|---|
| 1 | React+TS+Redux UI, live progress + reports | `frontend/src` |
| 2 | FastAPI + LangGraph + SSE + Langfuse | `backend/app`, `backend/workflow`, `app/core/observability.py` |
| 3 | PostgreSQL persistence | `app/db`, `app/db/alembic` |
| 4 | RAW+FINAL as JSON (`reports.report_json`) | `workflow/runner.py`, `app/db/models.py` |
| 5 | Viewable + PDF/Word export with `[n]` links | `components/ReportViewer`, `exporters/` |
| 6 | UI model selection (run + role/agent) | `components/ModelSelector`, `workflow/models.py` |
| 7 | Verified citations | `workflow/nodes/verifier.py`, `workflow/citations.py` |
| 8 | RAW + FINAL formats, both subject types | `workflow/nodes/{renderer,synthesizer}.py` |
| 9 | `.env` typed settings, fail-fast, git-ignored | `app/core/config.py`, `.gitignore` |
| 10 | YAML config + single prompt template | `config/`, `workflow/config_loader.py`, `app/core/prompts.py` |
| 11 | Postgres slot queue replacing Redis/RQ | `app/background/queue_loop.py`, `app/db/alembic/versions/0003_queue_slots.py` |
| 12 | Bright Data Web Unlocker for bot-blocked URLs | `workflow/tools.py`, `BRIGHT_DATA_UNLOCKER_ZONE=mcp_unlocker2` |
