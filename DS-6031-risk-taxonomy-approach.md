# DS-6031 | v3.0 Risk Taxonomy — Prompt Modification & Keyword Definition
**Jira:** DS-6031 | **Priority:** High | **Epic:** v3.0 Coverage (DS-6027)
**Author:** Engineering Team | **Date:** 16 July 2026 | **Status:** Approach — Pending Implementation

---

## Summary

Modify the v3 screening prompt to screen against a consolidated 15-category risk taxonomy and define per-category keywords used to surface relevant results. This replaces the current fragmented approach where research priorities, aggregator buckets, and synthesizer sections each use different, inconsistent category lists.

---

## Problem — Current State

The risk taxonomy is currently fragmented across 4 separate locations with no single source of truth and no schema enforcement:

| Location | File | Current Category Count | Enforced? |
|---|---|---|---|
| Research priorities (P1–P8) | `backend/app/core/prompts.py:33–51` | 8 | No |
| Aggregator bucketing instruction | `backend/app/core/prompts.py:383–396` | ~10 (free text) | No |
| Synthesizer report subsections | `backend/workflow/nodes/synthesizer.py:29–37` | 7 (hardcoded) | No |
| Finding schema `category` field | `backend/app/schemas/contracts.py:118` | `Optional[str]` — any value | No |

This means agents can assign any category string, the aggregator uses a different grouping, and the final report renders a third set of sections — causing misalignment between what is researched, how it is bucketed, and how it is reported.

---

## Solution — Single Source of Truth Taxonomy

Define the 15 categories and their keyword sets once in a new `taxonomy.py` constants file and import it into all 4 layers. No layer defines its own category list.

---

## 15-Category Risk Taxonomy with Keywords

| # | Category Key | Display Label | Keywords |
|---|---|---|---|
| 1 | `litigation` | Litigation | lawsuit, class action, settlement, judgment, court ruling, plaintiff, defendant, damages, injunction, arbitration |
| 2 | `sanctions_watchlists` | Sanctions / Watchlists | OFAC SDN, OFAC Non-SDN, UN sanctions, EU sanctions, OFSI, BIS entity list, denied party, debarment, blocked person, watchlist |
| 3 | `pep_screening` | PEP Screening | politically exposed person, PEP, government official, state-owned, beneficial owner, UBO, politically connected, public official, minister, parliamentarian |
| 4 | `regulatory_action` | Regulatory Action | SEC enforcement, CFTC action, FTC investigation, FDA warning letter, regulatory fine, consent decree, cease and desist, regulatory penalty, agency order |
| 5 | `legal_enforcement` | Legal Enforcement | DOJ indictment, criminal charge, FBI investigation, grand jury, FCPA violation, DOJ enforcement, prosecution, criminal conviction, federal enforcement |
| 6 | `adverse_media` | Reputational / Adverse Media | fraud allegation, scandal, misconduct, controversy, whistleblower, cover-up, investigative journalism, reputational harm, negative press |
| 7 | `financial_crimes` | Financial Crimes | money laundering, wire fraud, securities fraud, Ponzi scheme, embezzlement, tax evasion, financial fraud, asset misappropriation, insider trading |
| 8 | `licensing_issues` | Licensing Issues | license revocation, export license violation, operating license, permit denial, license suspension, regulatory permit, business license |
| 9 | `aml` | AML Issues | anti-money laundering, AML violation, SAR filing, suspicious activity, FinCEN, FATF, correspondent banking, KYC failure, AML breach |
| 10 | `esg_corruption` | ESG and Corruption | bribery, corruption, kickback, FCPA, OCCRP, ICIJ, offshore leaks, governance failure, conflict of interest, tax haven, shell company |
| 11 | `operational_controversies` | Operational Controversies / Safety Incidents | workplace accident, safety violation, OSHA citation, product recall, factory incident, labor abuse, supply chain exploitation, forced labor, health and safety breach |
| 12 | `cross_border_risk` | Cross-border / International Fallout | export control, dual-use, BIS, ITAR, EAR, international sanction, foreign asset control, trade restriction, cross-border enforcement |
| 13 | `institutional_credibility` | Institutional Credibility / Public Trust | reputational damage, consumer boycott, brand scandal, public trust, corporate governance, accounting irregularity, audit failure, credibility issue |
| 14 | `sectoral_risk` | Sectoral Risk | sector-specific regulation, industry risk, market restriction, sector ban, industry enforcement, sector exclusion (applied only when directly relevant to the subject) |
| 15 | `defense_surveillance` | Defense / Surveillance / Aerospace / Government Sector | military contract, defense contractor, FPDS, USASpending, weapons, surveillance technology, aerospace, government sector, dual-use technology (flagged as inherent risk irrespective of adverse coverage) |

> **Disclaimer:** Findings are based on publicly available media coverage and news reporting, not primary court/regulatory records. Absence of a finding does not confirm absence of underlying activity.

---

## Implementation Plan

### Files to Create

#### `backend/app/core/taxonomy.py` — New file (single source of truth)

```python
"""
Risk taxonomy for v3.0 screening.
Single source of truth — imported by prompts.py, contracts.py, and synthesizer.py.
DS-6031
"""

RISK_TAXONOMY: dict[str, dict] = {
    "litigation": {
        "label": "Litigation",
        "keywords": [
            "lawsuit", "class action", "settlement", "judgment", "court ruling",
            "plaintiff", "defendant", "damages", "injunction", "arbitration",
        ],
    },
    "sanctions_watchlists": {
        "label": "Sanctions / Watchlists",
        "keywords": [
            "OFAC SDN", "OFAC Non-SDN", "UN sanctions", "EU sanctions", "OFSI",
            "BIS entity list", "denied party", "debarment", "blocked person", "watchlist",
        ],
    },
    "pep_screening": {
        "label": "PEP Screening",
        "keywords": [
            "politically exposed person", "PEP", "government official", "state-owned",
            "beneficial owner", "UBO", "politically connected", "public official",
            "minister", "parliamentarian",
        ],
    },
    "regulatory_action": {
        "label": "Regulatory Action",
        "keywords": [
            "SEC enforcement", "CFTC action", "FTC investigation", "FDA warning letter",
            "regulatory fine", "consent decree", "cease and desist", "regulatory penalty",
            "agency order",
        ],
    },
    "legal_enforcement": {
        "label": "Legal Enforcement",
        "keywords": [
            "DOJ indictment", "criminal charge", "FBI investigation", "grand jury",
            "FCPA violation", "DOJ enforcement", "prosecution", "criminal conviction",
            "federal enforcement",
        ],
    },
    "adverse_media": {
        "label": "Reputational / Adverse Media",
        "keywords": [
            "fraud allegation", "scandal", "misconduct", "controversy", "whistleblower",
            "cover-up", "investigative journalism", "reputational harm", "negative press",
        ],
    },
    "financial_crimes": {
        "label": "Financial Crimes",
        "keywords": [
            "money laundering", "wire fraud", "securities fraud", "Ponzi scheme",
            "embezzlement", "tax evasion", "financial fraud", "asset misappropriation",
            "insider trading",
        ],
    },
    "licensing_issues": {
        "label": "Licensing Issues",
        "keywords": [
            "license revocation", "export license violation", "operating license",
            "permit denial", "license suspension", "regulatory permit", "business license",
        ],
    },
    "aml": {
        "label": "AML Issues",
        "keywords": [
            "anti-money laundering", "AML violation", "SAR filing", "suspicious activity",
            "FinCEN", "FATF", "correspondent banking", "KYC failure", "AML breach",
        ],
    },
    "esg_corruption": {
        "label": "ESG and Corruption",
        "keywords": [
            "bribery", "corruption", "kickback", "FCPA", "OCCRP", "ICIJ",
            "offshore leaks", "governance failure", "conflict of interest",
            "tax haven", "shell company",
        ],
    },
    "operational_controversies": {
        "label": "Operational Controversies / Safety Incidents",
        "keywords": [
            "workplace accident", "safety violation", "OSHA citation", "product recall",
            "factory incident", "labor abuse", "supply chain exploitation",
            "forced labor", "health and safety breach",
        ],
    },
    "cross_border_risk": {
        "label": "Cross-border / International Fallout",
        "keywords": [
            "export control", "dual-use", "BIS", "ITAR", "EAR",
            "international sanction", "foreign asset control", "trade restriction",
            "cross-border enforcement",
        ],
    },
    "institutional_credibility": {
        "label": "Institutional Credibility / Public Trust",
        "keywords": [
            "reputational damage", "consumer boycott", "brand scandal", "public trust",
            "corporate governance", "accounting irregularity", "audit failure",
            "credibility issue",
        ],
    },
    "sectoral_risk": {
        "label": "Sectoral Risk",
        "keywords": [
            "sector-specific regulation", "industry risk", "market restriction",
            "sector ban", "industry enforcement", "sector exclusion",
        ],
    },
    "defense_surveillance": {
        "label": "Defense / Surveillance / Aerospace / Government Sector",
        "keywords": [
            "military contract", "defense contractor", "FPDS", "USASpending",
            "weapons", "surveillance technology", "aerospace", "government sector",
            "dual-use technology",
        ],
        "inherent_risk": True,  # flagged regardless of adverse coverage
    },
}

# Convenience exports
RISK_CATEGORY_KEYS: list[str] = list(RISK_TAXONOMY.keys())
RISK_CATEGORY_LABELS: list[str] = [v["label"] for v in RISK_TAXONOMY.values()]

def get_taxonomy_for_prompt() -> str:
    """Returns a formatted string for injection into LLM prompts."""
    lines = []
    for key, meta in RISK_TAXONOMY.items():
        kws = ", ".join(meta["keywords"])
        note = " [flag as inherent risk irrespective of adverse coverage]" if meta.get("inherent_risk") else ""
        lines.append(f"  - {meta['label']}{note}\n    Keywords: {kws}")
    return "\n".join(lines)
```

---

### Files to Modify

#### 1. `backend/app/core/prompts.py`

**Lines 33–51 — Replace P1–P8 research priorities block:**

```python
# OLD (remove)
RESEARCH PRIORITIES — investigate ALL that apply to your domain:
P1 SANCTIONS & EXPORT CONTROLS: ...
P2 WEAPONS & MILITARY SUPPLY CHAIN: ...
...
P8 OWNERSHIP & PEP: ...

# NEW (replace with)
RISK TAXONOMY — categorize ALL findings under one of these 15 categories.
For each category, use the associated keywords to guide your searches:

{taxonomy}
```

The `{taxonomy}` placeholder is populated at prompt build time by calling `get_taxonomy_for_prompt()` from `taxonomy.py`.

**Lines 383–396 — Replace hardcoded bucketing string in `build_aggregator_prompt()`:**

```python
# OLD
if subject_type == "company":
    bucketing = (
        "Bucket DEROGATORY/ADVERSE findings into: Sanctions/Export Controls/AML, "
        "Legal & Litigation, ..."
    )

# NEW
from app.core.taxonomy import RISK_CATEGORY_LABELS
if subject_type == "company":
    label_list = "\n".join(f"  - {lbl}" for lbl in RISK_CATEGORY_LABELS)
    bucketing = (
        "Bucket DEROGATORY/ADVERSE findings into EXACTLY ONE of these 15 categories:\n"
        + label_list
    )
```

---

#### 2. `backend/app/schemas/contracts.py`

**Line 118 — Enforce category enum on Finding:**

```python
# OLD
category: Optional[str] = None

# NEW
from typing import Literal
from app.core.taxonomy import RISK_CATEGORY_KEYS
RiskCategory = Literal[tuple(RISK_CATEGORY_KEYS)]  # type: ignore[valid-type]
category: Optional[RiskCategory] = None
```

This means any agent-assigned category outside the 15 defined keys will fail Pydantic validation, forcing alignment.

---

#### 3. `backend/workflow/nodes/synthesizer.py`

**Lines 29–37 — Replace hardcoded `COMPANY_RISK_SUBCATEGORIES`:**

```python
# OLD
COMPANY_RISK_SUBCATEGORIES = [
    "Sanctions / Export Controls / AML",
    "Weapons, Military Supply Chain and Dual-Use Products",
    "Legal and Litigation",
    "Corruption, Bribery and FCPA",
    "Human Rights, Labor and Occupied Territory Operations",
    "Environmental Harm and Regulatory Violations",
    "Reputational and Adverse Media",
]

# NEW
from app.core.taxonomy import RISK_CATEGORY_LABELS
COMPANY_RISK_SUBCATEGORIES = RISK_CATEGORY_LABELS  # 15 categories, imported
```

The synthesizer renders each non-empty category as a subsection. Empty categories (no findings) are skipped.

---

## What Does NOT Change

| Component | Reason |
|---|---|
| 5 research agent domains (`sanctions_legal`, `adverse_conduct`, etc.) | These are execution/routing domains, not output categories. They stay. |
| Quality gate and verifier logic | No taxonomy dependency. |
| Aggregator deduplication logic | Only the bucketing prompt changes, not the dedup algorithm. |
| All other `Finding` schema fields | Only `category` is updated. |
| Tool definitions and YAML agent configs | Keywords are now in `taxonomy.py`; YAML goals remain as broad domain descriptions. |

---

## Acceptance Criteria

| Criteria | Implementation |
|---|---|
| Prompt returns OSINT searches categorized under one of the 15 risk findings | `RESEARCH_AGENT_SYSTEM` instructs agents to assign exactly one of the 15 category keys; `Finding.category` Pydantic enum validates it at parse time |
| Taxonomy and keyword documentation stored in Confluence | This document + `taxonomy.py` serve as the source. Export keyword table to Confluence page under v3.0 Coverage. |

---

## Blocks

- **DS-6032** — v3.0 Risk Taxonomy | UI Rendering: depends on this ticket delivering the finalised 15-category label list. UI rendering of category labels should consume `RISK_CATEGORY_LABELS` from `taxonomy.py` (or an API endpoint that exposes it) rather than hardcoding them.

---

## Notes

- `defense_surveillance` carries an `inherent_risk: True` flag. The synthesizer should render this category even when findings are neutral or absent, noting inherent sector exposure.
- `sectoral_risk` applies only when directly relevant to the subject's industry. The research prompt should instruct agents to assess and skip if not applicable.
- The `get_taxonomy_for_prompt()` helper formats the taxonomy for LLM injection. If prompt length becomes a concern, a condensed version (labels + top 3 keywords each) can be used instead.
