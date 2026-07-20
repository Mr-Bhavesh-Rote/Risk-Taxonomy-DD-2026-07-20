# TDI 3.0 Agent Swarm — Business Architecture Overview

> **Audience**: Business stakeholders, analysts, product owners, and compliance teams.
> This document explains what the platform does, how it works, and how its AI agents
> collaborate to produce a due-diligence report — without technical implementation detail.

---

## Table of Contents

1. [What Is TDI 3.0?](#1-what-is-tdi-30)
2. [How the Platform Works — at a Glance](#2-how-the-platform-works--at-a-glance)
3. [Run Lifecycle — From Request to Report](#3-run-lifecycle--from-request-to-report)
4. [Two Ways to Plan a Research Swarm](#4-two-ways-to-plan-a-research-swarm)
5. [The Research Swarm in Action](#5-the-research-swarm-in-action)
6. [How the Report Is Built, Checked, and Finalised](#6-how-the-report-is-built-checked-and-finalised)
7. [Agent Roles and Responsibilities](#7-agent-roles-and-responsibilities)
8. [Standard vs AI-Tailored — Side-by-Side](#8-standard-vs-ai-tailored--side-by-side)
9. [Business Summary](#9-business-summary)

---

## 1. What Is TDI 3.0?

TDI 3.0 is an **AI-powered due-diligence report builder**. It takes a subject — a company
or an individual — and a plain-English research task, then automatically deploys a swarm of
specialised AI research agents to investigate that subject across multiple risk domains.

Within minutes, the platform produces a **structured, cited, quality-verified report**
covering sanctions exposure, adverse conduct, media coverage, ownership structure, and
politically exposed persons (PEPs).

### What makes it different

- **Parallel research**: Multiple agents investigate different risk dimensions simultaneously.
- **Automatic citation**: Every claim in the report is linked to a source.
- **Built-in quality checks**: The platform scores its own output for faithfulness and
  completeness before releasing the report.
- **Two planning modes**: Fixed template agents for standard cases; AI-generated custom agent
  swarms for complex or bespoke investigations.

---

## 2. How the Platform Works — at a Glance

```mermaid
flowchart LR
    A([Analyst submits\nsubject + task]) --> B[Platform plans\na research swarm]
    B --> C[AI agents research\nin parallel]
    C --> D[Findings are\naggregated & cited]
    D --> E[Report is written\nby AI writer]
    E --> F[Report is verified\nfor accuracy]
    F --> G[Quality gate\nchecks completeness]
    G --> H([Final report\ndelivered to analyst])
```

- The analyst provides only the **subject name** and a **plain-English task** (e.g.
  *"Assess sanctions exposure and ownership risk for Magnifica Air1 LLC"*).
- The platform handles all research, writing, citation, verification, and quality checking
  automatically.
- The analyst receives a finished, source-cited report — not raw search results.

---

## 3. Run Lifecycle — From Request to Report

A **Run** is one complete end-to-end investigation of a subject.

```mermaid
flowchart TD
    REQ([Analyst submits request]) --> PLAN

    PLAN{Which planning\nmode?}

    PLAN -->|Standard| QUEUE[Research starts\nimmediately]
    PLAN -->|AI-Tailored| AIPLAN[Platform generates\ncustom agent plan]
    AIPLAN --> REVIEW[Analyst reviews\nand approves the plan]
    REVIEW --> QUEUE

    QUEUE --> RESEARCH[Agent swarm\nresearches in parallel]
    RESEARCH --> WRITE[AI writer drafts\nthe report]
    WRITE --> VERIFY[Verifier checks\neach claim vs source]

    VERIFY --> REVISE{Claims accurate\nenough?}
    REVISE -->|No — revise| WRITE
    REVISE -->|Yes| GATE[Quality gate\nruns four checks]

    GATE --> RESULT{All checks\npassed?}
    RESULT -->|Yes| DONE([Report delivered\nStatus: Done])
    RESULT -->|No| NEEDSREVIEW([Report flagged\nfor human review])
```

- **Standard mode** starts research immediately — no waiting for plan approval.
- **AI-Tailored mode** generates a bespoke agent plan first, then the analyst approves it
  before the swarm begins work.
- If the AI writer produces claims that don't hold up against their sources, the report is
  automatically revised (up to twice) before final delivery.
- The quality gate is the last checkpoint — if the report falls short on completeness or
  source coverage, it is flagged for a human reviewer rather than auto-released.

---

## 4. Two Ways to Plan a Research Swarm

### Standard (Template) Mode

The platform uses a fixed set of five proven research agents, loaded from a pre-configured
template. These agents cover every major due-diligence domain without any AI planning step.

> **Best for**: Routine company or individual investigations where a standard risk profile
> is sufficient.

### AI-Tailored Mode

The platform calls an orchestrator AI to read the analyst's task description and design a
custom agent swarm — selecting which domains to focus on, how many agents to deploy, and
what specialised tools each agent should use. The analyst reviews and approves this plan
before research begins.

> **Best for**: Complex or high-stakes investigations where the task is specific (e.g.
> *"Focus exclusively on Kazakhgate and Russian secondary-sanctions exposure"*), requiring
> a non-standard research strategy.

```mermaid
flowchart TD
    TASK([Analyst's task]) --> CHOICE{Planning mode}

    CHOICE -->|Standard| FIXED["Fixed 5-agent template\nAll five risk domains covered\nNo AI planning step needed"]
    CHOICE -->|AI-Tailored| AIPLAN["Orchestrator AI reads the task\nBuilds a custom swarm\nMay add specialist agents\nor focus on fewer domains"]

    AIPLAN --> APPROVAL["Analyst reviews &\napproves the swarm"]
    APPROVAL --> SAME

    FIXED --> SAME(["Identical research workflow\nfrom this point onward"])
```

- **Both modes run the same downstream workflow** — the only difference is how the agent
  swarm is assembled.
- In AI-Tailored mode, the orchestrator AI may create task-specific agents (e.g.
  *"Kazakhgate Specialist"*, *"Russian Supply-Chain Analyst"*) alongside the standard ones.
- A built-in safety net ensures that even in AI-Tailored mode, all five core risk domains
  are always covered — the platform automatically adds any missing standard agent.

---

## 5. The Research Swarm in Action

Research happens in two sequential phases to ensure that later agents benefit from what
earlier agents discovered.

```mermaid
flowchart TD
    START([Swarm begins]) --> PH1

    PH1[/"PHASE 1 — Overview Agent\nRuns alone first\nMaps the subject's corporate structure,\nownership chain, and key persons"/]

    PH1 --> EXTRACT["Entity Extractor\nCollects discovered names:\nparent companies, UBOs, founders,\nlinked entities — passes them to Phase 2"]

    EXTRACT --> PH2

    subgraph PH2["PHASE 2 — Adverse Research  (all agents run in parallel)"]
        SA[Sanctions & Legal\nResearcher]
        AC[Adverse Conduct\nResearcher]
        ME[Adverse Media &\nESG Researcher]
        PR[PEP & Ownership\nRisk Researcher]
        EX["...Additional AI-tailored\nagents (if applicable)"]
    end

    PH2 --> AGG["Aggregator\nCombines all findings,\nremoves duplicates,\nassigns source numbers [1][2][3]…"]
```

- **Phase 1 runs alone** so that the ownership map (parent companies, beneficial owners,
  key individuals) is available to every Phase 2 agent before they begin.
- **Phase 2 agents work in parallel**, each investigating their own risk domain
  simultaneously — cutting total research time significantly.
- Each Phase 2 agent is given the ownership context from Phase 1, so they automatically
  follow up on related companies and individuals discovered earlier.
- Every agent uses a **chain-search rule**: when they discover a new entity name, they
  immediately search for it too — preventing gaps from connected but undiscovered parties.

---

## 6. How the Report Is Built, Checked, and Finalised

After all agents complete their research, the platform moves through four post-research
stages before delivering the report.

```mermaid
flowchart TD
    AGG([Aggregated findings\nfrom all agents]) --> SYN

    SYN[/"AI WRITER — Synthesiser\nDrafts structured report sections:\n• Company Overview\n• Ownership & Structure\n• Risk Issues\n• PEP Status\n• Adverse Media\nEvery factual sentence is cited [n]"/]

    SYN --> VER

    VER[/"VERIFIER\nChecks each cited claim against\nthe actual source text.\nScores faithfulness and citation coverage."/]

    VER --> REVLOOP{Claims hold up\nagainst sources?}
    REVLOOP -->|No — flag & revise| SYN
    REVLOOP -->|Yes| QG

    QG[/"QUALITY GATE — Four checks:\n① Faithfulness score ≥ threshold\n② Citation coverage ≥ threshold\n③ Minimum number of findings\n④ All risk domains covered"/]

    QG --> OUT{All four\nchecks passed?}
    OUT -->|Yes| FINAL(["✅ Final report released\nStatus: Done"])
    OUT -->|No| FLAG(["⚠️ Report flagged\nStatus: Needs Review\n(human analyst reviews)"])
```

### What each stage does

| Stage | What it does | Business value |
|-------|-------------|----------------|
| **AI Writer (Synthesiser)** | Drafts every report section from the aggregated findings. Attaches a numbered source citation to every factual sentence. | Consistent, structured output every time. No manual writing needed. |
| **Verifier** | Reads each cited claim side-by-side with the actual source text and scores whether the claim is genuinely supported. | Catches hallucinations and unsupported assertions before the report leaves the platform. |
| **Revision loop** | If faithfulness falls below the threshold, the writer is automatically asked to revise the flagged sections (max 2 rounds). | Self-correcting quality without human intervention. |
| **Quality Gate** | Runs four automated pass/fail checks on the finished report. | Provides a single, auditable quality verdict before release. |

---

## 7. Agent Roles and Responsibilities

### Standard agents (always present)

These five agents form the core research swarm for any company or individual investigation.

```mermaid
flowchart LR
    subgraph Phase1["Phase 1"]
        OV["🏢 Overview &\nOwnership Agent\nMaps corporate structure,\nUBOs, shareholders,\nstate ties"]
    end

    subgraph Phase2["Phase 2  (parallel)"]
        SL["⚖️ Sanctions &\nLegal Agent\nOFAC · BIS · UN · EU\nPACER court records\nAML · regulatory actions"]
        AC["🚨 Adverse Conduct\nAgent\nCorruption · fraud\nHuman rights\nFederal procurement\nOCCRP investigations"]
        ME["📰 Adverse Media &\nESG Agent\nMedia controversies\nEnvironmental violations\nWorkplace safety\nReputational risk"]
        PR["🔍 PEP & Ownership\nRisk Agent\nPolitically exposed persons\nState-owned entity ties\nOwnership risk structures"]
    end

    Phase1 --> Phase2
```

| Agent | Domain | What it investigates |
|-------|--------|---------------------|
| **Overview & Ownership** | Ownership | Corporate structure, parent companies, ultimate beneficial owners, shareholders, state connections |
| **Sanctions & Legal** | Legal / regulatory | OFAC, BIS, UN, EU sanctions lists; US federal court records; AML; regulatory enforcement actions |
| **Adverse Conduct** | Conduct / integrity | Corruption, bribery, fraud, FCPA violations, human-rights concerns, weapons/dual-use products, federal contracting history |
| **Adverse Media & ESG** | Reputation / ESG | Negative media coverage, environmental violations (EPA), workplace safety violations (OSHA), reputational controversies |
| **PEP & Ownership Risk** | PEP / governance | Politically exposed persons, government or state-owned entity ties, high-risk ownership structures |

### Specialist agents (AI-Tailored mode only)

In AI-Tailored mode the orchestrator AI may create additional agents tailored to the
specific task. Examples:

| Example specialist agent | When created |
|--------------------------|-------------|
| *"Kazakhgate & Secondary Sanctions Specialist"* | Task focuses on specific OFAC secondary exposure |
| *"Russian Supply-Chain Analyst"* | Task focuses on Russian business relationships |
| *"Weapons / Military Supply-Chain Analyst"* | Task includes weapons proliferation concerns |

Specialist agents sit alongside the standard five — they do not replace them.

### Post-research agents (always run)

| Role | Job |
|------|-----|
| **Aggregator** | Collects all findings from every agent, removes duplicates, assigns numbered source citations, groups findings by severity |
| **AI Writer (Synthesiser)** | Drafts the full report from aggregated findings; every claim is cited |
| **Verifier** | Checks every cited claim against its source; scores faithfulness and coverage |
| **Quality Gate** | Runs four automated checks; determines whether the report is released or flagged |
| **Renderer** | Packages the final verified report for delivery and export (PDF / DOCX) |

---

## 8. Standard vs AI-Tailored — Side-by-Side

| Question | Standard Mode | AI-Tailored Mode |
|----------|--------------|-----------------|
| Who builds the research plan? | Fixed template (pre-configured) | Orchestrator AI, based on the analyst's task |
| How many agents? | Always 5 | AI decides — typically 5 to 10 |
| Agent names | Fixed canonical names | Task-specific names chosen by the AI |
| Can the analyst review the plan? | No (not needed) | Yes — mandatory approval before research starts |
| Can the analyst edit the plan? | N/A | Yes — agents and goals can be adjusted |
| Research and report quality | Comprehensive baseline for all cases | Deeper on the focal area, still full baseline coverage |
| Speed | Faster (no planning step) | Slightly slower (planning + approval step) |
| Best used for | Routine investigations | Complex, bespoke, or high-stakes cases |
| Research workflow after planning | Identical | Identical |
| Five core risk domains always covered? | Yes | Yes (guaranteed by safety net) |

---

## 9. Business Summary

### What TDI 3.0 replaces

A traditional due-diligence investigation requires an analyst to manually search dozens of
databases, news sources, court records, and regulatory lists — then write up findings,
attach citations, and check accuracy. This typically takes days.

### What TDI 3.0 delivers

TDI 3.0 compresses that process to **minutes**, with a swarm of specialised AI agents
working in parallel across all major risk domains, producing a cited and verified report
automatically.

### The guarantees built into every report

- **Every factual claim cites a source** — no unsupported assertions.
- **Every citation is checked** against the actual source text by a dedicated verifier agent.
- **Every report passes four quality checks** before it is released — or it is flagged for
  human review.
- **No risk domain is ever skipped** — even in AI-Tailored mode, the platform ensures all
  five core domains are always investigated.

### The two modes in plain language

> **Standard mode**: *"Run the standard due-diligence playbook on this subject."*
> Five proven agents. Full coverage. Immediate start. Consistent, auditable results.

> **AI-Tailored mode**: *"I have a specific angle — design a custom investigation for this task."*
> The AI reads your task, builds a bespoke agent team, and you approve it before the
> swarm begins work.

### Who reviews the output

The platform is designed to **augment** analysts, not replace them.

- For routine investigations: the analyst reviews the finished, quality-gated report.
- For complex cases: the analyst also reviews and approves the AI-generated research plan
  before work begins.
- If the quality gate flags a report: a human analyst reviews it before it is released.

---

*TDI 3.0 Agent Swarm — Business Architecture Overview*
*Document based on direct inspection of the implemented codebase.*
