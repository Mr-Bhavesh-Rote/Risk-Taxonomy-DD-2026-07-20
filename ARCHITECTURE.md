# Deep-DD: Agent Architecture & Flow Reference

> **Source of truth**: This document was derived directly from the codebase. It describes
> implemented behaviour, not intended design.  
> **Last updated**: 2026-07-15

---

## Table of Contents

1. [System Overview](#1-system-overview)
2. [High-Level System Architecture](#2-high-level-system-architecture)
3. [Run Lifecycle & Entry Points](#3-run-lifecycle--entry-points)
4. [Planning Modes — Standard vs AI-Tailored](#4-planning-modes--standard-vs-ai-tailored)
5. [Full Agentic Workflow Diagram](#5-full-agentic-workflow-diagram)
6. [Two-Phase Research Dispatch](#6-two-phase-research-dispatch)
7. [Research Agent Tool-Calling Loop](#7-research-agent-tool-calling-loop)
8. [Workflow Node Reference Table](#8-workflow-node-reference-table)
9. [Standard Agent Roster — Company](#9-standard-agent-roster--company)
10. [Standard Agent Roster — Individual](#10-standard-agent-roster--individual)
11. [AI-Tailored / Generated Agents](#11-ai-tailored--generated-agents)
12. [Compliance Tool Registry](#12-compliance-tool-registry)
13. [State Schema (GraphState)](#13-state-schema-graphstate)
14. [Verifier & Revision Loop](#14-verifier--revision-loop)
15. [Quality Gate Phases](#15-quality-gate-phases)
16. [Database Schema](#16-database-schema)
17. [API Endpoints](#17-api-endpoints)
18. [Frontend Architecture](#18-frontend-architecture)
19. [Observability & Reliability](#19-observability--reliability)
20. [LLM Call Patterns & Model Resolution](#20-llm-call-patterns--model-resolution)
21. [Key Files Reference](#21-key-files-reference)

---

## 1. System Overview

**Deep-DD** is an LLM-powered due-diligence report platform. Given a subject (company or
individual) and a free-text task, it automatically:

1. **Plans** a swarm of specialised research agents (deterministically from YAML, or adaptively
   via an orchestrator LLM).
2. **Executes** the swarm in two phases — a sequential Overview phase followed by parallel
   domain-specific Adverse research — each agent running an autonomous tool-calling loop.
3. **Aggregates** all raw findings into a deduplicated, citation-registered, quality-enriched
   corpus.
4. **Synthesises** the corpus into structured report sections with inline `[n]` citations.
5. **Verifies** each cited claim against retrieved source text (LLM-as-judge faithfulness scoring).
6. **Passes through a Quality Gate** (four automated checks) before final rendering.
7. **Renders** and **persists** both a raw research dump and a cleaned final report, streamed
   live to the frontend via SSE.

**Key architectural principle**: Standard mode and AI-tailored mode produce _identical_ downstream
graphs. They differ only in how the `planner` node assembles the agent swarm.

---

## 2. High-Level System Architecture

```mermaid
graph TB
    subgraph UI["Frontend — React + Redux"]
        NR[NewRun form]
        DB[Dashboard]
        RD[RunDetail / SwarmView]
        RV[ReportViewer]
    end

    subgraph API["Backend API — FastAPI"]
        R["/api/runs (CRUD)"]
        P["/api/runs/{id}/plan (edit/approve)"]
        S["/api/runs/{id}/stream (SSE)"]
        RP["/api/runs/{id}/report"]
        EX["/api/exports/{id}"]
    end

    subgraph Worker["Worker / Execution Layer"]
        RNR[runner.py — execute_run]
        CK[PostgresSaver checkpointer]
        HB[Redis heartbeat daemon]
    end

    subgraph Graph["LangGraph Workflow — graph.py"]
        PLN[planner]
        OVA[overview_agent ×1]
        EXT[entity_extractor]
        RSA[research_agent ×N parallel]
        AGG[aggregator]
        SYN[synthesizer]
        VER[verifier]
        QG[quality_gate]
        RND[renderer]
    end

    subgraph Storage["Storage & Streaming"]
        PG[(PostgreSQL\nRun · RunAgent\nSourceRow · FindingRow\nReport · Export)]
        RD2[(Redis\npub/sub SSE events\nheartbeat TTL)]
        S3[(S3 / GCS\nexport files)]
    end

    subgraph External["External Tools & Data Sources"]
        TAV[Tavily web_search]
        SCR[HTTP scraper\ntrafilatura + BS4]
        subgraph Compliance["Compliance DBs"]
            OFAC[OFAC SDN / Non-SDN]
            BIS[BIS Entity List]
            UN[UN Sanctions]
            EU[EU Sanctions]
            PACER[PACER federal courts]
            FPDS[FPDS procurement]
            USA[USASpending]
            OCCRP[OCCRP ALEPH]
            WP[Who Profits]
            EPA[EPA ECHO]
            OSHA[OSHA]
            VT[Violation Tracker]
        end
        LLM[Anthropic Claude API\nOpus 4 · Sonnet 4.6 · Haiku 4.5]
        LF[Langfuse\ntracing + eval scoring]
    end

    UI --> API
    API --> Worker
    Worker --> Graph
    Graph --> Storage
    Worker --> Storage
    Graph --> External
    API --> Storage
    API --> RD2
    UI -- SSE --> RD2
```

---

## 3. Run Lifecycle & Entry Points

### 3.1 Creation flow

```mermaid
sequenceDiagram
    actor User
    participant UI as Frontend
    participant API as POST /api/runs
    participant DB as PostgreSQL
    participant Q as Worker Queue
    participant W as Worker (runner.py)

    User->>UI: Fill NewRun form
    UI->>API: POST /api/runs {subject, task, planning_mode, model_config}
    API->>DB: INSERT Run (status=queued or awaiting_plan)

    alt planning_mode = "ai"
        API->>API: _generate_ai_plan() — call orchestrator LLM
        API->>DB: INSERT WorkflowPlanRow (is_generated=True)
        API->>DB: UPDATE Run (status=awaiting_plan)
        API-->>UI: {run_id, status=awaiting_plan}
        UI->>User: Show plan approval dialog
        User->>UI: Review & approve swarm
        UI->>API: POST /api/runs/{id}/approve-plan
        API->>DB: UPDATE WorkflowPlanRow (approved=True)
        API->>Q: enqueue_run(run_id)
    else planning_mode = "template" OR plan_override
        API->>API: Load YAML template / normalize override
        API->>DB: INSERT WorkflowPlanRow (is_generated=False)
        API->>Q: enqueue_run(run_id)
        API-->>UI: {run_id, status=queued}
    end

    Q->>W: execute_run(run_id)
    W->>DB: Read Run + WorkflowPlanRow
    W->>W: Build LangGraph, attach PostgresSaver checkpointer
    W->>W: Start Redis heartbeat daemon (8 s interval, 30 s TTL)
    W->>W: graph.stream() — execute all nodes
    W->>DB: Upsert RunAgent, SourceRow, FindingRow, Report rows
    W-->>UI: SSE events via Redis pub/sub
```

### 3.2 Run status transitions

```
queued
  └─ planning
        └─ researching
              └─ synthesizing
                    └─ verifying
                          ├─ done           (quality gates pass)
                          ├─ needs_review   (quality gate fail — human approval needed)
                          ├─ failed         (unhandled error)
                          └─ cancelled      (user action)

Special: awaiting_plan  (AI mode, pre-approval)
```

### 3.3 Entry point variants

| Entry | File | Notes |
|-------|------|-------|
| Web UI | `frontend/src/routes/NewRun.tsx` | Full form + model selector + plan edit |
| REST API | `backend/app/api/runs.py` | JSON request; returns run_id |
| CLI | `backend/cli.py` | `create-run --subject ... --task ...` |
| Python SDK | `backend/workflow/graph.py` | `build_graph().invoke(initial_state(...))` |

---

## 4. Planning Modes — Standard vs AI-Tailored

```mermaid
flowchart TD
    REQ([API Request]) --> CHECK{planning_mode?}

    CHECK -->|template| YAML[Load config/agents.{type}.yaml\nconfig/tasks.{type}.yaml]
    CHECK -->|ai| LLM_PLAN[Call orchestrator LLM\nDecompose task → custom agent swarm]
    CHECK -->|plan_override set| OVERRIDE[Normalise UI-edited plan\nSkip generation entirely]

    YAML --> NORM[Normalise WorkflowPlan\nis_generated=False]
    LLM_PLAN --> ENSURE[_ensure_domain_coverage\nInject defaults for missing required domains]
    OVERRIDE --> NORM2[Normalise WorkflowPlan]

    ENSURE --> APPROVE{Requires\napproval?}
    APPROVE -->|Yes — ai mode| GATE[status=awaiting_plan\nUI shows approval dialog]
    GATE -->|Analyst approves| ENQ[Enqueue worker job]
    APPROVE -->|No| ENQ

    NORM --> ENQ
    NORM2 --> ENQ

    ENQ --> GRAPH([LangGraph execution — identical for all paths])
```

### Comparison table

| Aspect | Standard (Template) | AI-Tailored | Override |
|--------|---------------------|-------------|----------|
| Agent count | Fixed 5 from YAML | LLM decides (1–MAX_SUBAGENTS) | As edited |
| Agent names | Canonical names | LLM-generated, task-specific | As edited |
| Domain coverage | All 5 domains always | LLM focuses; `_ensure_domain_coverage` fills gaps | As provided |
| Agent goals | From `agents.company.yaml` | LLM-written, task-specific | As provided |
| Tool selection | From YAML | LLM-selected per agent | As provided |
| Approval gate | No | Yes (analyst reviews before enqueueing) | No |
| Cost | Predictable | Higher (extra LLM planning call) | None (plan already built) |
| Reproducibility | Deterministic | Varies per LLM call | Deterministic |

---

## 5. Full Agentic Workflow Diagram

```mermaid
flowchart TD
    START([START]) --> PLN

    PLN[/"PLANNER\nLoad YAML template\nOR call orchestrator LLM\n→ state.plan"/]

    PLN --> DOVW{dispatch_overview:\nplan has overview_ownership\nagents?}

    DOVW -->|Yes| OVA[/"OVERVIEW_AGENT\n(Phase 1 — sequential)\noverview_ownership_researcher\ntool-calling loop"/]
    DOVW -->|No| EXT

    OVA --> EXT[/"ENTITY_EXTRACTOR\nCollect Phase 1 findings\n→ state.overview_context"/]

    EXT --> DADV["dispatch_adverse:\nfan out all non-overview agents\ninject overview_context"]

    DADV --> RA1[/"RESEARCH_AGENT\nsanctions_legal"/]
    DADV --> RA2[/"RESEARCH_AGENT\nadverse_conduct"/]
    DADV --> RA3[/"RESEARCH_AGENT\nadverse_media_esg"/]
    DADV --> RA4[/"RESEARCH_AGENT\npep_ownership_risk"/]
    DADV --> RAN[/"RESEARCH_AGENT\n... (AI-tailored extras)"/]

    RA1 & RA2 & RA3 & RA4 & RAN --> AGG

    AGG[/"AGGREGATOR\nBuild citation registry [n]\nDeduplicate findings\nLLM bucket by category+severity\nFact classification\nCircular dep detection"/]

    AGG --> SYN

    SYN[/"SYNTHESIZER\nDraft each report section\nwith inline [n] citations\nHallucination defense\nCoverage pre-check"/]

    SYN --> VER

    VER[/"VERIFIER\nLLM-as-judge faithfulness scoring\nclaim-by-claim against source text\ncitation_coverage + faithfulness_score"/]

    VER --> ROUTE{route_after_verify:\nfaithfulness < threshold\nAND revision_count < max?}

    ROUTE -->|Yes — needs revision| SYN
    ROUTE -->|No| QG

    QG[/"QUALITY GATE\nPhase 1: Source tier classification\nPhase 2: Fact type classification\nPhase 3: Circular dep detection\nPhase 4: Automated pass/fail gates"/]

    QG --> RND

    RND[/"RENDERER\nAssemble raw_report\nAssemble final_report\nStrip orphaned citations\nFilter Wikipedia sources"/]

    RND --> PERS[/"PERSIST\nRunAgent · SourceRow · FindingRow · Report\n→ PostgreSQL"/]

    PERS --> STATUS{quality_gates\nstatus?}

    STATUS -->|pass| DONE([status = done])
    STATUS -->|fail| REVIEW([status = needs_review])
```

---

## 6. Two-Phase Research Dispatch

```
dispatch_overview()
  │
  ├─ Plan contains domain=overview_ownership agent?
  │    YES → Send("overview_agent", payload)
  │           Runs alone (sequential)
  └─    NO  → Route directly to "entity_extractor"

entity_extractor_node()
  │  Filter raw_outputs where domain="overview_ownership"
  │  Collect up to 40 finding.claim strings
  │  Join as bullet list → state.overview_context
  │
  │  Example:
  │    KEY ENTITIES FROM OVERVIEW RESEARCH:
  │    - Charles Carey is founder and CEO of Magnifica Air1 LLC
  │    - CIG Companies LLC is the parent company (100% owner)
  │    - Jeff Sheehan is UBO via Sheehan Partners & Trust
  │    - N321LC FAA N-Number reserved under "MAGNIFICA AIR LLC"

dispatch_adverse()
  │  Skip agents with domain=overview_ownership (already ran)
  │  For each remaining agent: Send("research_agent", {overview_context, agent_spec, ...})
  └─ Cap at MAX_SUBAGENTS (parallel fan-out)
```

The **chain-search rule** (enforced in research prompts) requires agents to immediately
follow up on every newly-discovered entity name. The `overview_context` seed ensures Phase 2
agents know company parents, UBOs, and related persons before they begin.

---

## 7. Research Agent Tool-Calling Loop

```mermaid
flowchart TD
    INIT([Agent starts:\nagent_spec, subject, overview_context]) --> LOOP

    LOOP[/"Main tool-calling loop\n(max_iterations)"/]

    LOOP --> LLM_RESP{LLM response type?}

    LLM_RESP -->|Tool call JSON| EXEC[Execute tool\nAppend TOOL_RESULT to transcript]
    EXEC --> LOOP

    LLM_RESP -->|Final answer\nnarrative_markdown + findings| GATE{Acceptance gate:\n≥3 total calls?\n≥1 web_search?\nfindings>0 OR zero_rejects≥2?}

    GATE -->|PASS| COMPGATE

    GATE -->|FAIL| PUSH["Targeted pushback message:\n'You must use web_search at least once'\nOR 'You must provide findings'"]
    PUSH --> LOOP

    LLM_RESP -->|Unparseable| RETRY["'Respond ONLY with JSON'"]
    RETRY --> LOOP

    COMPGATE{Compliance gate:\nAll required domain tools called?}
    COMPGATE -->|Yes| DONE_LOOP
    COMPGATE -->|No — up to 2 extra turns| FORCE_COMP["Force missing compliance DB calls\ne.g. ofac_sdn_search, pacer_search"]
    FORCE_COMP --> COMPGATE

    DONE_LOOP{total_calls < 3\nOR web_search_calls == 0?}
    DONE_LOOP -->|Yes — forced fallback| FORCED["Auto-execute domain-specific queries\n(code-level, not LLM)\n3-turn LLM processing loop\nFinal forced synthesis"]
    DONE_LOOP -->|No| FINALIZE

    FORCED --> FINALIZE

    FINALIZE[/_finalize\nReturn raw_outputs, findings, sources_raw, cost_usd/]
```

### Required compliance tools by domain

| Domain | Required tools |
|--------|---------------|
| `sanctions_legal` | `ofac_sdn_search`, `ofac_nonsdn_search`, `bis_entity_list_search`, `un_sanctions_search`, `eu_sanctions_search`, `pacer_search` |
| `adverse_conduct` | `fpds_search`, `usaspending_search`, `occrp_search`, `who_profits_search` |
| `adverse_media_esg` | `epa_echo_search`, `osha_search`, `violation_tracker_search` |
| `pep_ownership_risk` | `ofac_sdn_search`, `pacer_search`, `who_profits_search` |
| `overview_ownership` | `web_search` (min 1) |

### Finding schema

```json
{
  "agent": "sanctions_legal_researcher",
  "claim": "CIG Companies LLC named in 2021 breach-of-contract settlement",
  "source_urls": ["https://example.com/lawsuit"],
  "confidence": "high",
  "category": "Legal and Litigation"
}
```

---

## 8. Workflow Node Reference Table

| Node | File | Role | Domain / Responsibility | Inputs | Outputs | Phase |
|------|------|------|-------------------------|--------|---------|-------|
| **planner** | `workflow/nodes/planner.py` | Plan assembly | Orchestration | subject, subject_type, task, planning_mode, plan_override, model_config | `state.plan`, cost_usd, events | Before research |
| **overview_agent** | `workflow/nodes/research.py` | Phase 1 research | overview_ownership | agent_spec, subject, model_config | raw_outputs, findings, sources_raw, cost_usd | Phase 1 |
| **entity_extractor** | `workflow/nodes/research.py` | Entity context builder | Data bridging | state.raw_outputs (overview domain) | `state.overview_context` | Between phases |
| **research_agent** | `workflow/nodes/research.py` | Domain-specific research (parallel) | All non-overview domains | agent_spec, subject, overview_context, model_config | raw_outputs, findings, sources_raw, cost_usd | Phase 2 |
| **aggregator** | `workflow/nodes/aggregator.py` | Dedup + citation registry + enrichment | Data aggregation | sources_raw, findings, model_config | aggregated_findings, sources, buckets | Post-research |
| **synthesizer** | `workflow/nodes/synthesizer.py` | Section drafting | Report writing | aggregated_findings, sources, model_config | draft_sections, cost_usd | Post-aggregation |
| **verifier** | `workflow/nodes/verifier.py` | Faithfulness scoring | Quality assurance | draft_sections, sources, model_config | verification{}, needs_revision, revision_count | Post-synthesis |
| **quality_gate** | `workflow/nodes/quality_gate.py` | Four-phase quality assessment | Quality assurance | aggregated_findings, sources, verification | quality_assessment{} | Post-verification |
| **renderer** | `workflow/nodes/renderer.py` | Final report assembly | Output formatting | draft_sections, sources, quality_assessment | raw_report{}, final_report{}, events | Final node |

---

## 9. Standard Agent Roster — Company

Defined in `config/agents.company.yaml`. Always exactly 5 agents for template mode.

| Agent Name | Role | Domain | Goal | Tools | Max Iter |
|-----------|------|--------|------|-------|----------|
| `overview_ownership_researcher` | Subject Overview & Ownership Analyst | `overview_ownership` | Establish corporate structure, UBO, ownership %, shareholders, state ties | `web_search`, `scrape_url` | 10 |
| `sanctions_legal_researcher` | Sanctions, Legal & Regulatory Analyst | `sanctions_legal` | Hunt sanctions, AML, litigation, regulatory enforcement (OFAC, BIS, UN, EU, PACER) | `web_search`, `scrape_url`, `ofac_sdn_search`, `ofac_nonsdn_search`, `bis_entity_list_search`, `un_sanctions_search`, `eu_sanctions_search`, `pacer_search` | 10 |
| `adverse_conduct_researcher` | Adverse Conduct & Human-Rights Analyst | `adverse_conduct` | Corruption, bribery, fraud, human-rights, dual-use / weapons products | `web_search`, `scrape_url`, `fpds_search`, `usaspending_search`, `occrp_search`, `who_profits_search` | 10 |
| `adverse_media_esg_researcher` | Adverse Media & Environmental Analyst | `adverse_media_esg` | Adverse media, reputational controversies, environmental harm, ESG | `web_search`, `scrape_url`, `epa_echo_search`, `osha_search`, `violation_tracker_search` | 10 |
| `pep_ownership_risk_researcher` | PEP & Ownership Risk Analyst | `pep_ownership_risk` | PEP check, state-owned ties, ownership risk structures | `web_search`, `scrape_url`, `ofac_sdn_search`, `pacer_search`, `who_profits_search` | 10 |

**Phase assignment**:
- `overview_ownership_researcher` → Phase 1 (sequential, seeds entity context)
- All others → Phase 2 (parallel)

---

## 10. Standard Agent Roster — Individual

Defined in `config/agents.individual.yaml`. Parallel structure to company; domains shift
to focus on personal history, assets, litigation, and PEP status.

> Refer to `config/agents.individual.yaml` for the authoritative field values.
> Domain names follow the same five-domain convention (`overview_ownership`,
> `sanctions_legal`, `adverse_conduct`, `adverse_media_esg`, `pep_ownership_risk`).

---

## 11. AI-Tailored / Generated Agents

Generated at run time by the orchestrator LLM (`planner` node, AI mode).

### Generation contract

The planner LLM receives:
- `subject`, `subject_type`, `task` (free-text decomposition target)
- `max_agents` cap (`min(max_research_agents, MAX_SUBAGENTS)`)

It returns a `WorkflowPlan` JSON:

```json
{
  "agents": [
    {
      "name": "kazakhgate_researcher",
      "role": "Kazakhgate & Secondary Sanctions Analyst",
      "domain": "sanctions_legal",
      "goal": "Investigate Kazakhgate revelations and Russian secondary sanctions exposure...",
      "suggested_tools": ["web_search", "scrape_url", "occrp_search", "pacer_search"],
      "max_iterations": 8
    },
    {
      "name": "secondary_sanctions_researcher",
      "domain": "sanctions_legal",
      "goal": "Focus on secondary sanctions from Russian business relationships...",
      "suggested_tools": ["web_search", "scrape_url", "ofac_sdn_search", "who_profits_search"],
      "max_iterations": 6
    }
  ],
  "summary": "Custom swarm focused on KazMunayGas Kazakhgate and OFAC secondary exposure."
}
```

### Domain coverage guarantee

After LLM generation, `_ensure_domain_coverage()` checks which of the five required domains
are missing and injects default agents from `config/agents.company.yaml` to fill any gaps.
This prevents a purely task-focused swarm from omitting, for example, `adverse_media_esg`.

### Shared downstream

Once the plan is assembled (regardless of mode), the graph executes identically:
`dispatch_overview → entity_extractor → dispatch_adverse → aggregator → synthesizer → verifier → quality_gate → renderer`

### Approval gate (AI mode only)

```
POST /api/runs            → {status: "awaiting_plan"}
                                    ↓
                         UI shows agent review dialog
                         Analyst can edit agent list/goals
                                    ↓
POST /api/runs/{id}/approve-plan  → status: "queued" → worker enqueued
```

If the analyst edits the plan in the UI, that constitutes a `plan_override`; the override
path normalises it and enqueues directly without further LLM involvement.

---

## 12. Compliance Tool Registry

All compliance DB searches are implemented as `site:` prefixed web_search calls followed
by a `scrape_url` to extract main text. This means all tools ultimately route through
Tavily + HTTP scraper — there is no private API integration to these databases.

| Tool | Domain(s) | Target Database | Search Method |
|------|-----------|-----------------|---------------|
| `web_search` | all | General web (Tavily, advanced depth, 8 results, full content) | Tavily API |
| `scrape_url` | all | Any URL (trafilatura + BeautifulSoup, 50 k char cap, PDF support) | HTTP |
| `ofac_sdn_search` | sanctions_legal, pep_ownership_risk | OFAC SDN List | `site:treasury.gov` |
| `ofac_nonsdn_search` | sanctions_legal | OFAC Non-SDN Lists | `site:treasury.gov` |
| `bis_entity_list_search` | sanctions_legal | BIS Entity List | `site:commerce.gov` |
| `un_sanctions_search` | sanctions_legal | UN Consolidated Sanctions | `site:un.org` |
| `eu_sanctions_search` | sanctions_legal | EU Sanctions Map | `site:sanctionsmap.eu` |
| `pacer_search` | sanctions_legal, pep_ownership_risk | US Federal Courts (PACER) | `site:pacer.uscourts.gov` |
| `fpds_search` | adverse_conduct | Federal Procurement Data System | `site:fpds.gov` |
| `usaspending_search` | adverse_conduct | USASpending.gov Federal Awards | `site:usaspending.gov` |
| `occrp_search` | adverse_conduct | OCCRP ALEPH investigative db | `site:occrp.org` |
| `who_profits_search` | adverse_conduct, pep_ownership_risk | Who Profits (occupation/settlements) | `site:whoprofits.org` |
| `epa_echo_search` | adverse_media_esg | EPA ECHO Enforcement | `site:echo.epa.gov` |
| `osha_search` | adverse_media_esg | OSHA Violations | `site:osha.gov` |
| `violation_tracker_search` | adverse_media_esg | Good Jobs First Violation Tracker | `site:goodjobsfirst.org` |

All tool implementations live in `backend/workflow/tools.py`.

---

## 13. State Schema (GraphState)

Defined in `backend/workflow/state.py`. Uses LangGraph reducer channels for parallel-write
safety.

```
GraphState
  ├─ INPUTS (set once, never mutated)
  │    run_id, subject, subject_type, task
  │    model_config, plan_override, uploaded_file_ids
  │    planning_mode, max_research_agents
  │
  ├─ PLANNER OUTPUT (single write)
  │    plan: dict
  │
  ├─ ENTITY EXTRACTOR (single write)
  │    overview_context: str   ← injected into adverse agent prompts
  │
  ├─ RESEARCH SWARM (operator.add — append-only, parallel-safe)
  │    raw_outputs: list[dict]    ← one dict per agent
  │    findings: list[dict]       ← raw findings with source_urls
  │    sources_raw: list[dict]    ← {url, title, publisher, content, retrieved_at}
  │
  ├─ AGGREGATOR OUTPUT (single write)
  │    aggregated_findings: list[dict]   ← deduped, enriched
  │    sources: list[dict]               ← global registry with [n] ids
  │    buckets: list[dict]               ← severity/category groupings
  │
  ├─ SYNTHESIZER / VERIFIER (single write per node)
  │    draft_sections: list[dict]
  │    verification: dict   ← {citation_coverage, faithfulness_score, flags[]}
  │    revision_count: int
  │    needs_revision: bool
  │
  ├─ QUALITY GATE (single write)
  │    quality_assessment: dict
  │        ├─ source_assessment: list
  │        ├─ finding_segmentation: {core, analysis, unverified, advocacy}
  │        ├─ circular_dependency_summary: dict
  │        └─ quality_gates: {faithfulness, citation_coverage, min_findings,
  │                           source_diversity, quality_score, status}
  │
  ├─ FINAL ARTIFACTS (single write)
  │    raw_report: dict
  │    final_report: dict
  │
  └─ BOOKKEEPING (reducer-merged)
       model_summary: dict    ← _merge_dicts  {orchestrator, research, writer, verifier, aggregator}
       cost_usd: float        ← operator.add
       events: list           ← operator.add  (streamed to Redis → SSE)
```

---

## 14. Verifier & Revision Loop

```mermaid
flowchart TD
    SYN_OUT[draft_sections from Synthesizer] --> VER_IN

    VER_IN[/"VERIFIER\n1. Extract all claim lines with [n] citations\n2. Batch claims by 8/call → LLM-as-judge\n3. Source text supplied per claim\n4. Skip LLM if <50% sources have text"/]

    VER_IN --> SCORE["Compute scores:\nfaithfulness_score = supported / total_claims\ncitation_coverage = cited_statements / total_statements"]

    SCORE --> FLAGS["Build flags[]: unsupported claims\nwith section_id, claim, citation_ids, reason"]

    FLAGS --> ROUTE{faithfulness < revision_min\nAND revision_count < max_revisions\nAND len(flags) > 0?}

    ROUTE -->|Yes| REVISE[/"SYNTHESIZER (revision pass)\nReceives flags[] as feedback\nRe-drafts flagged sections only\nrevision_count += 1"/]

    REVISE --> VER_IN

    ROUTE -->|No| CONTINUE[Proceed to QUALITY_GATE]
```

**Thresholds** (from `backend/app/core/config.py`):
- `revision_min_faithfulness` — default `0.85`
- `max_revisions` — default `2`

**Verification batching**: 8 claims per LLM call. Each call provides source text for all
cited sources (truncated to 50 k chars total). If `[NO SOURCE TEXT AVAILABLE]`, the verifier
marks that claim as unverifiable.

---

## 15. Quality Gate Phases

Implemented in `backend/workflow/nodes/quality_gate.py` and `backend/workflow/quality/`.

### Phase 1 — Source tier classification

| Tier | Label | Examples |
|------|-------|---------|
| 1 | Government / Regulatory | treasury.gov, sec.gov, pacer.uscourts.gov, commerce.gov |
| 2 | Major news / wire services | Reuters, AP, Bloomberg, NYT |
| 3 | NGO / investigative | HRW, Amnesty, OCCRP |
| 4 | Advocacy | Who Profits, advocacy orgs |

### Phase 2 — Fact type classification

| Type | Definition |
|------|-----------|
| `fact` | Empirical claim (date, name, amount, event) |
| `analysis` | Interpretation or pattern inference |
| `interpretation` | Abstract inference without direct evidence |
| `advocacy` | Normative claim ("should be investigated") |

### Phase 3 — Circular dependency detection

Flags findings whose supporting sources themselves cite earlier findings, creating a self-
referencing loop. Severity levels: `none`, `low`, `medium`, `high`. Recommended action
per finding: `include`, `flag`, or `exclude`.

### Phase 4 — Automated quality gates

| Gate | Check | Threshold |
|------|-------|-----------|
| faithfulness | `verification.faithfulness_score ≥ threshold` | 0.80 |
| citation_coverage | `verification.citation_coverage ≥ threshold` | 0.70 |
| min_findings | `len(aggregated_findings) ≥ threshold` | 5 |
| source_diversity | Required domains covered in sources | All 5 domains |

**Aggregate quality score**: 0–100. Run status set to `done` if `status=pass`, else
`needs_review` (human review required before report is released).

---

## 16. Database Schema

Defined in `backend/app/db/models.py` (SQLAlchemy ORM, PostgreSQL + JSONB).

### Run

| Column | Type | Notes |
|--------|------|-------|
| id | UUID PK | |
| subject | String | |
| subject_type | String | company / individual |
| task | Text | Free-text research task |
| status | String | See §3.2 for all states |
| planning_mode | String | template / ai |
| max_research_agents | Integer? | Cap on AI swarm size |
| model_config_json | JSONB | {global_default, role_overrides} |
| cost_usd | Float | Approximate, soft budget guard |
| langfuse_trace_id | String? | Observability link |
| created_at / finished_at | DateTime | |
| created_by | UUID FK → users | |
| reviewed | Boolean | Human approval gate |

### WorkflowPlanRow

| Column | Type | Notes |
|--------|------|-------|
| id | UUID PK | |
| run_id | UUID FK → Run | |
| plan | JSONB | Full WorkflowPlan |
| is_generated | Boolean | True = AI-tailored |
| approved | Boolean | AI mode approval flag |

### RunAgent

One row per agent per run.

| Column | Type | Notes |
|--------|------|-------|
| id | UUID PK | |
| run_id | UUID FK | |
| name / role / domain | String | From agent_spec |
| model | String | Resolved model ID |
| status | String | pending / running / done / failed |
| max_iterations | Integer | |
| narrative_markdown | Text | Agent's written narrative |
| findings | JSONB | Raw findings list |
| tool_calls | JSONB | [{tool, input, output_summary}] |

### SourceRow

| Column | Type | Notes |
|--------|------|-------|
| id | UUID PK | |
| run_id | UUID FK | |
| citation_id | Integer | Global [n] id |
| url | Text | |
| title / publisher / snippet | Text | |
| content | Text | Full scraped text |
| content_hash | String | For dedup |
| retrieved_at | DateTime | |
| Unique | (run_id, citation_id) | |

### FindingRow

| Column | Type | |
|--------|------|-|
| id | UUID PK | |
| run_id | UUID FK | |
| agent | String | |
| claim | Text | |
| source_ids | ARRAY[Integer] | [n] ids |
| confidence | String | high / medium / low |
| category | String | |

### Report

| Column | Type | |
|--------|------|-|
| id | UUID PK | |
| run_id | UUID FK | |
| kind | String | raw / final |
| report_json | JSONB | Full report object |
| report_markdown | Text | Rendered markdown |
| verification | JSONB | Faithfulness + flags |

### Export

| Column | Type | |
|--------|------|-|
| id | UUID PK | |
| run_id | UUID FK | |
| kind / format | String | pdf / docx |
| storage_uri | String | S3 / GCS path |
| created_at | DateTime | |

---

## 17. API Endpoints

Defined in `backend/app/api/runs.py` and `backend/app/api/auth.py`.

### Run lifecycle

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/api/runs` | Create run; enqueue (template) or await approval (ai) |
| `GET` | `/api/runs` | List runs (paginated, filterable by status) |
| `GET` | `/api/runs/{run_id}` | Get run detail + coverage + verification summary |
| `POST` | `/api/runs/{run_id}/cancel` | Cancel running job |
| `POST` | `/api/runs/{run_id}/resume` | Resume from last Postgres checkpoint |
| `GET` | `/api/runs/{run_id}/stream` | SSE stream of progress events |

### Plan management

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/api/runs/{run_id}/plan` | Fetch plan for approval dialog |
| `PUT` | `/api/runs/{run_id}/plan` | Edit plan (analyst hand-tunes agents) |
| `POST` | `/api/runs/{run_id}/approve-plan` | Approve AI-tailored plan → enqueue worker |

### Reports & exports

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/api/runs/{run_id}/report` | Fetch `final_report` JSON |
| `POST` | `/api/runs/{run_id}/export` | Trigger PDF / DOCX export (async) |
| `GET` | `/api/exports/{export_id}` | Download exported file |

### Auth & utilities

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/api/auth/login` | JWT token (email + password) |
| `POST` | `/api/auth/refresh` | Refresh token |
| `POST` | `/api/auth/logout` | Revoke token |
| `POST` | `/api/runs/refine-task` | Expand plain-English task → structured prompt (1 LLM call) |
| `GET` | `/api/models` | Model catalog (server-driven) |

---

## 18. Frontend Architecture

### Tech stack

| Layer | Library |
|-------|---------|
| UI framework | React 18 + TypeScript |
| Build | Vite |
| State | Redux Toolkit (slices + async thunks) |
| HTTP | Axios |
| Streaming | EventSource / SSE |
| Markdown rendering | markdown-it |
| Styling | Tailwind CSS |

### Routes

| Path | Component | Purpose |
|------|-----------|---------|
| `/` | `Dashboard.tsx` | List runs — status, coverage badges |
| `/runs/new` | `NewRun.tsx` | Create run form: subject, task, model selector, optional plan edit |
| `/runs/{id}` | `RunDetail.tsx` | Live SSE progress: agent cards (SwarmView), revision tracking |
| `/runs/{id}/report` | `ReportViewerPage.tsx` | Final report: section nav, citation links, quality badges |
| `/login` | `Login.tsx` | JWT login |

### Redux slices

| Slice | Responsibilities |
|-------|----------------|
| `runFormSlice` | Form state: subject, task, model_config, plan editing UI |
| `runStreamSlice` | SSE event stream: live agent progress, status updates, cost ticker |
| `viewerSlice` | Report viewer: section selection, citation modal state |

### Key components

| Component | File | Purpose |
|-----------|------|---------|
| `ReportViewer` | `components/ReportViewer/` | Markdown render + inline `[n]` citation links |
| `SwarmView` | `components/SwarmView/` | Agent progress cards (pending → running → done) |
| `ModelSelector` | `components/ModelSelector/` | Per-role model override UI |
| `CitationLink` | `components/CitationLink/` | Click `[n]` → modal with source title, snippet, URL |

---

## 19. Observability & Reliability

### Tracing — Langfuse

- One Langfuse trace per run (`run_id` as trace ID)
- Every LLM call pushed as a span with token counts + cost estimate
- Faithfulness and citation coverage scores pushed as eval results at run completion
- Langfuse trace URL stored in `Run.langfuse_trace_id`

Implemented in `backend/app/core/observability.py`.

### Streaming — Redis pub/sub

- Worker publishes events to a `run:{run_id}` Redis channel after each node completes
- API SSE endpoint (`/api/runs/{id}/stream`) consumes the channel and forwards to frontend
- Event types: `status_update`, `agent_started`, `agent_completed`, `cost_update`, `error`

Implemented in `backend/app/core/events.py`.

### Checkpointing — PostgresSaver

- LangGraph `PostgresSaver` writes state snapshot after every node
- If worker dies mid-run, next `execute_run` call detects existing checkpoint and resumes
- Pending nodes in the checkpoint are re-dispatched; completed nodes are not re-executed

### Heartbeat

- Redis heartbeat daemon starts in a background thread at run start
- Publishes every 8 s with a 30 s TTL key `heartbeat:{run_id}`
- Frontend or monitoring can detect stalled runs (TTL expiry = stalled)
- On worker failure the heartbeat daemon is not cleanly stopped — TTL naturally expires

### Retry & budget guardrails

| Guardrail | Behaviour |
|-----------|-----------|
| LLM retries | 2 retries with exponential backoff (2^attempt seconds) on transient errors |
| Tool tolerance | Up to 3 consecutive tool errors before agent finalises with partial findings |
| Network timeout | 30 s (configurable) |
| Revision loop | Max 2 revisions (verifier → synthesizer) before proceeding |
| Budget guard | Soft per-run `RUN_BUDGET_USD`; abort if `cost_usd` exceeds it |

---

## 20. LLM Call Patterns & Model Resolution

### Models in use

| Model ID | Speed / Cost tier | Default role(s) |
|----------|-------------------|----------------|
| `claude-opus-4-8` | Slow / high cost | orchestrator (planner AI), writer (synthesizer), verifier |
| `claude-sonnet-4-6` | Balanced | research agents, aggregator (bucketing) |
| `claude-haiku-4-5-20251001` | Fast / cheap | research agents (configurable override) |
| `claude-fable-5` | Frontier | writer, orchestrator (if selected) |

### Model resolution precedence

1. Per-agent override in `plan.agents[].model`
2. Per-role override in `model_config.role_overrides[role]`
3. Run-level global default in `model_config.global_default`
4. System default in `settings.default_model`
5. Role-aware fallback (e.g., research → `claude-sonnet-4-6`, verifier → `claude-opus-4-8`)

Implemented in `backend/workflow/models.py`.

### Prompt roles

| Role | Prompt location | Pattern |
|------|----------------|---------|
| Orchestrator (planner, AI mode) | `core/prompts.py:ORCHESTRATOR_SYSTEM` | JSON response: `{agents[], summary}` |
| Research agent | `core/prompts.py:RESEARCH_SYSTEM` | Tool-calling loop → `{narrative_markdown, findings[]}` |
| Synthesizer | `core/prompts.py:SYNTHESIZER_SYSTEM` | Section drafting → `{sections[{id, title, body_markdown, citations[]}]}` |
| Verifier | `core/prompts.py:VERIFIER_SYSTEM` | Claim batches → `{results[{claim_index, supported, reason}]}` |
| Aggregator | `core/prompts.py:AGGREGATOR_SYSTEM` | Finding bucketing → `{buckets[{category, severity, finding_indexes[]}]}` |

### Cost estimation

Approximate USD / 1 M tokens:

| Model | Input | Output |
|-------|-------|--------|
| claude-opus-4-8 | $15 | $75 |
| claude-sonnet-4-6 | $3 | $15 |
| claude-haiku-4-5-20251001 | $0.80 | $4 |

Cumulative `cost_usd` is tracked in `GraphState` and stored per Run. Soft budget abort
if `cost_usd > RUN_BUDGET_USD`.

---

## 21. Key Files Reference

| File | Purpose |
|------|---------|
| `backend/workflow/graph.py` | LangGraph `StateGraph` assembly: nodes, edges, dispatch logic, conditional routing |
| `backend/workflow/runner.py` | Run executor: checkpoint loop, event streaming, Postgres persistence, heartbeat |
| `backend/workflow/state.py` | `GraphState` schema with reducer-merged channels |
| `backend/workflow/nodes/planner.py` | Plan generation (YAML template or LLM), `_ensure_domain_coverage` |
| `backend/workflow/nodes/research.py` | Agent tool-calling loop, `dispatch_overview`, `dispatch_adverse`, `entity_extractor_node` |
| `backend/workflow/nodes/aggregator.py` | Citation registry, finding dedup, LLM bucketing, quality enrichment |
| `backend/workflow/nodes/synthesizer.py` | Section drafting, hallucination defense, revision loop, prior findings injection |
| `backend/workflow/nodes/verifier.py` | Faithfulness scoring, `route_after_verify` conditional edge |
| `backend/workflow/nodes/quality_gate.py` | Four-phase quality assessment |
| `backend/workflow/nodes/renderer.py` | Final report assembly, citation cleanup, Wikipedia filter |
| `backend/workflow/tools.py` | Tool definitions: `web_search`, `scrape_url`, all compliance DB wrappers |
| `backend/workflow/llm.py` | LLM invocation helpers: JSON parsing, cost estimation, retries |
| `backend/workflow/models.py` | Model resolution (role → model precedence chain) |
| `backend/workflow/config_loader.py` | YAML/JSON plan loader + normalisation |
| `backend/workflow/citations.py` | Citation registry: URL → `[n]` deduplication |
| `backend/workflow/quality/source_tiers.py` | Source tier 1–4 classification |
| `backend/workflow/quality/fact_classifier.py` | Fact/analysis/interpretation/advocacy classification |
| `backend/workflow/quality/circular_deps.py` | Circular reference detection |
| `backend/workflow/quality/gates.py` | Four automated pass/fail gate checks |
| `backend/app/api/runs.py` | FastAPI run lifecycle endpoints; `_generate_ai_plan`; plan approval |
| `backend/app/db/models.py` | SQLAlchemy ORM: Run, RunAgent, SourceRow, FindingRow, Report, Export |
| `backend/app/core/config.py` | Settings: API keys, model defaults, budgets, thresholds |
| `backend/app/core/prompts.py` | All prompt templates (orchestrator, research, synthesizer, verifier, aggregator) |
| `backend/app/core/events.py` | Redis pub/sub: event publishing + SSE consumer |
| `backend/app/core/observability.py` | Langfuse integration: tracing, eval scoring, trace URL resolution |
| `config/agents.company.yaml` | Template agent definitions for company subject type |
| `config/agents.individual.yaml` | Template agent definitions for individual subject type |
| `config/tasks.company.yaml` | Task DAG with `depends_on` edges |
| `config/prior_findings/` | YAML files: mandatory manual findings injected into matching reports |
| `frontend/src/routes/NewRun.tsx` | Create run form |
| `frontend/src/routes/RunDetail.tsx` | SSE progress stream + agent cards |
| `frontend/src/routes/ReportViewerPage.tsx` | Report viewer with citation navigation |
| `frontend/src/components/SwarmView/` | Agent progress card UI |
| `frontend/src/components/ReportViewer/` | Markdown rendering + citation modal |

---

*Document generated from direct codebase inspection. Diagrams use Mermaid syntax and render
in GitHub, VS Code, and most Markdown viewers.*
