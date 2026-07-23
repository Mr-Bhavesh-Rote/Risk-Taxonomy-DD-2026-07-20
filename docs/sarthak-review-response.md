# Code Review Response — Sarthak's Taxonomy Architecture Findings

**Reviewer:** Sarthak Mallick  
**Responder:** Bhavesh Rote  
**Date:** 2026-07-21  
**Branch:** `feature/ds6031-taxonomy-agent-updates`  
**Status:** All 5 findings confirmed. Fix priority assigned.

---

## Overall Verdict

Sarthak's review is accurate. All 5 findings are confirmed against our actual deployed code. The taxonomy work (DS-6031) is functionally correct — reports pass, categories are covered — but the implementation has real structural debt that will cause maintenance pain as we scale.

---

## Finding 1 — HIGH: MAX_SUBAGENTS Default Breaks Standard Mode

### What Sarthak said
> `dispatch_adverse()` stops after `MAX_SUBAGENTS`. Default is 1. So standard mode may only run `sanctions_legal_researcher` after overview unless env overrides this.

### What our code actually shows

```
backend/app/core/config.py:71
    max_subagents: int = Field(default=1, alias="MAX_SUBAGENTS")

backend/.env:41
    MAX_SUBAGENTS=6
```

### Verdict: Correct — and partially already patched

The `.env` file already sets `MAX_SUBAGENTS=6`, so our deployed Docker environment runs all 6 phase-2 agents correctly. **However**, the config default is still `1`. Anyone who:
- Clones the repo fresh
- Runs without `.env`
- Deploys to a new server without copying `.env`

...will silently get a 1-agent run. No error, no warning — just a report that looks complete but has 1/7th the research coverage. This is a silent failure mode.

### The exact broken behaviour

With `MAX_SUBAGENTS=1`, `dispatch_adverse()` at `research.py:129` breaks after the first agent:

```python
for a in agents:
    ...
    sends.append(Send("research_agent", {...}))
    if len(sends) >= cap:   # cap=1 → breaks after first agent
        break
return sends
```

So only `sanctions_legal_researcher` runs. The agents `adverse_conduct_researcher`, `adverse_media_esg_researcher`, `pep_ownership_risk_researcher`, `aml_financial_crimes_researcher`, and `licensing_regulatory_researcher` are silently skipped.

### Fix required

```python
# config.py line 71 — change:
max_subagents: int = Field(default=1, alias="MAX_SUBAGENTS")

# to:
max_subagents: int = Field(default=6, alias="MAX_SUBAGENTS")
```

**Effort:** 1 line. **Priority: URGENT.**

---

## Finding 2 — MEDIUM-HIGH: Taxonomy Intent Duplicated in 5 Places

### What Sarthak said
> The same taxonomy intent is repeated in `RESEARCH_AGENT_SYSTEM`, YAML agent goals, `_DOMAIN_CATEGORY_COVERAGE`, `SYNTHESIZER_SYSTEM`, and `_restructure_risk_findings_by_taxonomy()`.

### What our code actually shows

The 15-category taxonomy exists in **5 separate places**:

| File | What it contains | Line |
|---|---|---|
| `app/core/taxonomy.py` | Keys, labels, keywords — intended source of truth | 1 |
| `app/core/prompts.py` → `RESEARCH_AGENT_SYSTEM` | Full 15-category list with search keywords | ~24 |
| `config/agents.company.yaml` | Agent goals repeat taxonomy-specific search requirements | all |
| `workflow/nodes/research.py` → `_DOMAIN_CATEGORY_COVERAGE` | Hard-coded per-domain search queries per category | 549 |
| `workflow/nodes/synthesizer.py` → `_restructure_risk_findings_by_taxonomy()` | Keyword alias map re-maps categories at render time | 2068 |

### Why this matters

If we rename a category (e.g., "AML Issues" → "Anti-Money Laundering"), we must update it in all 5 places. Currently nothing enforces sync between them. A change to `taxonomy.py` has **zero effect** on `prompts.py`, `research.py`, or `synthesizer.py`.

We verified this by checking occurrence counts:

```
taxonomy.py           → 5 mentions of "aml/sanctions/litigation"
prompts.py            → 10 mentions
agents.company.yaml   → 22 mentions
research.py           → 22 mentions
synthesizer.py        → 56 mentions
```

### What the clean design looks like

```
taxonomy.py  ─→  single source of truth
     ↓
prompts.py   ─→  reads taxonomy.py at build time (no hardcoded categories)
research.py  ─→  reads taxonomy.py for _DOMAIN_CATEGORY_COVERAGE
synthesizer  ─→  reads taxonomy.py for keyword matching
```

### Fix required

Medium refactor — not urgent, but should be scheduled before the next major taxonomy change. When we add a 16th category, we currently have to update 5 files.

---

## Finding 3 — MEDIUM: Double Enforcement of Category Coverage Searches

### What Sarthak said
> `_DOMAIN_CATEGORY_COVERAGE` force-runs specific searches before the LLM loop, while `_tool_instructions()` also tells the model to run the same coverage searches. That is double enforcement.

### What our code actually shows

In `research.py`, before the LLM tool-calling loop, two things happen:

**Step 1 — Code runs the searches (line 218):**
```python
for cat_key, query_template in _DOMAIN_CATEGORY_COVERAGE.get(spec.domain, []):
    query = query_template.format(subject=subject)
    obs = web_search_fn(query=query)
    transcript.append(HumanMessage(content=f"PRE-FETCHED CATEGORY SEARCH [{cat_key}]..."))
```

**Step 2 — Prompt ALSO tells the LLM to run those searches (line 590–640):**
```python
def _tool_instructions(subject, spec, overview_context):
    category_coverage = _DOMAIN_CATEGORY_COVERAGE.get(spec.domain, [])
    # ... builds a note like "You MUST also search for: [same queries]"
```

So the agent's transcript contains:
1. Results from searches already run by code
2. Instructions telling it to run those same searches

The agent sometimes tries to run them again (wasting tool calls), or gets confused by seeing results it didn't request.

### Why this was added

This was a patch when agents kept missing DS-6031 taxonomy categories. Running in code ensures coverage even if the LLM decides to skip. The prompt instruction was meant to reinforce it. Both were added separately without removing the other.

### Fix required

Remove the `_DOMAIN_CATEGORY_COVERAGE` reference from `_tool_instructions()`. Keep only the code-level enforcement (the pre-fetch). The agent sees the results — it doesn't also need to be told to search for the same things.

**Effort:** ~10 lines removed. Low risk.

---

## Finding 4 — MEDIUM: Category Key vs Label Inconsistency

### What Sarthak said
> Research prompt asks agents to emit category keys like `aml`; schema defines `RiskCategory` from keys; aggregator normalizes to labels like `AML Issues`; writer prompt requires exact labels.

### What our code actually shows

The data flows through 4 different representations:

```
[Research Agent]
  outputs → category: "aml"  (key, as instructed by prompt)
       ↓
[contracts.py:15]
  RiskCategory = Enum("RiskCategory", {k: k for k in RISK_TAXONOMY})
  Finding.category validated against enum keys ✓
       ↓
[aggregator.py:25 — _normalize_category()]
  "aml" → looks up in _LABEL_LOWER_TO_LABEL dict
  returns "AML Issues"  (label)
       ↓
[synthesizer prompt — prompts.py:272]
  expects exact labels: "AML Issues", "Sanctions / Watchlists", etc.
```

This chain works **only** because `_normalize_category()` bridges the gap via string matching. If that function misses a key (e.g., agent returns "AML" or "Anti-Money Laundering" instead of "aml"), the finding's category becomes `None` and is silently miscategorized or dropped. There is no validation error — it fails silently.

### Proof the bridge is fragile

```python
# aggregator.py:25
def _normalize_category(raw: str | None) -> str | None:
    if not raw:
        return None
    normalized = _LABEL_LOWER_TO_LABEL.get(raw.lower())
    if normalized:
        return normalized
    # ... falls through to keyword matching
    # ... if nothing matches, returns None  ← silent drop
```

### Fix required

Validate and normalize the category at the `Finding` model level in `contracts.py` so mismatches raise a validation error at ingestion, not silently disappear at render time. Store the canonical label (not key) in the DB from the start.

**Effort:** ~20 lines. Medium risk (touches schema).

---

## Finding 5 — MEDIUM: Synthesizer Has Too Much Classification Repair Logic

### What Sarthak said
> `_restructure_risk_findings_by_taxonomy()` is doing deterministic grouping, keyword fallback, extra keyword aliases, defense-category correction, reported-section placeholders, and confirmed-section fallback. Taxonomy classification is happening too late.

### What our code actually shows

`synthesizer.py` is **2,828 lines** with **42 functions**. `_restructure_risk_findings_by_taxonomy()` (line 2068) alone handles:

1. Exact taxonomy heading matching (Method 1)
2. Keyword fallback matching (Method 2)
3. Keyword alias map — maps 30+ non-standard compound labels to canonical categories
4. Defense/Surveillance category override correction
5. Confirmed / Reported / Unverified tier sorting
6. Placeholder injection for 15 mandatory categories with no findings
7. CONFIRMED section fallback when LLM produces no confirmed bullets

### Why this is a problem

By the time a finding reaches the synthesizer, it should already know:
- Which of the 15 categories it belongs to (canonical key)
- Which tier it is (CONFIRMED / REPORTED / UNVERIFIED)

Instead, the synthesizer receives partially-classified markdown text and re-classifies it using regex keyword matching. This means:

- Classification happens at **render time** (too late to catch errors)
- The regex aliases in synthesizer can drift from the taxonomy in taxonomy.py
- Any bug in `_restructure_risk_findings_by_taxonomy()` affects **every report**
- The function is 300+ lines and very hard to test in isolation

### What the clean design looks like

```
Research Agent → emits Finding(category="aml", tier="REPORTED", ...)
     ↓
Aggregator     → normalizes, deduplicates, stores Finding with canonical category+tier
     ↓
Synthesizer    → just renders: group by category, sort by tier, format markdown
                 NO keyword matching, NO alias maps, NO classification logic
```

### Fix required

Large refactor — move tier assignment and category classification into the aggregator. Not urgent given current working state, but should be addressed before synthesizer.py grows further.

---

## Summary Table

| # | Finding | Severity | Confirmed? | Our Status | Fix Effort |
|---|---|---|---|---|---|
| 1 | `MAX_SUBAGENTS` default=1 breaks standard mode | HIGH | ✅ Yes | Env patched, code default wrong | 1 line — **do now** |
| 2 | Taxonomy duplicated in 5 places | MED-HIGH | ✅ Yes | Not fixed | Medium refactor |
| 3 | Double enforcement of category searches | MED | ✅ Yes | Not fixed | 10 lines removed |
| 4 | Key vs label inconsistency — silent drops | MED | ✅ Yes | Not fixed | 20 lines |
| 5 | Synthesizer does classification at render time | MED | ✅ Yes | Not fixed | Large refactor |

---

## Recommended Action Plan

### Sprint 1 — Immediate (this week)
- **Fix #1**: `config.py` default=1 → default=6
- **Fix #3**: Remove `_DOMAIN_CATEGORY_COVERAGE` from `_tool_instructions()` — keep code-level pre-fetch only

### Sprint 2 — Next sprint
- **Fix #4**: Normalize category key→label at `Finding` model level; add validation error on unknown category

### Sprint 3 — Technical debt sprint
- **Fix #2**: Drive all taxonomy definitions from `taxonomy.py` — remove hardcoded categories from `prompts.py` and `research.py`
- **Fix #5**: Move classification logic from synthesizer into aggregator

---

## Note on Report Quality During This Work

All 5 issues are **structural/architectural** — they describe how the code is organized, not whether it produces correct output. The current reports pass DS-6031 AC1 (all 15 categories, faithfulness ≥ 0.85) because the patches work. These fixes are about making the code maintainable and the failures detectable, not about fixing broken output.

The only fix that changes runtime behavior is **Fix #1** (changing the default). All others are pure refactors with no change to report content.
