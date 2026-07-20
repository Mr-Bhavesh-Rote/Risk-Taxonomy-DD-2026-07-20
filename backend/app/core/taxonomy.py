"""Risk taxonomy for v3.0 screening (DS-6031).

Single source of truth for all 15 risk categories — imported by prompts.py,
contracts.py, and synthesizer.py. No layer defines its own category list.
"""
from __future__ import annotations

__all__ = ["RISK_TAXONOMY", "RISK_CATEGORY_KEYS", "RISK_CATEGORY_LABELS", "get_taxonomy_for_prompt"]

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
            "insider trading", "accounting irregularity", "financial manipulation",
            "securities violation", "offshore tax evasion", "shell company fraud",
        ],
    },
    "licensing_issues": {
        "label": "Licensing Issues",
        "keywords": [
            "license revocation", "export license violation", "operating license",
            "permit denial", "license suspension", "regulatory permit", "business license",
            "mining license", "mining concession", "extraction permit", "chemical export license",
            "permit violation", "license cancellation", "operating permit expired",
            "concession expiry", "concession renewal denied",
        ],
    },
    "aml": {
        "label": "AML Issues",
        "keywords": [
            "anti-money laundering", "AML violation", "SAR filing", "suspicious activity",
            "FinCEN", "FATF", "correspondent banking", "KYC failure", "AML breach",
            "money laundering risk", "financial crime compliance", "proceeds of crime",
            "sanctions evasion", "Iran sanctions evasion", "AML fine",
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
            "cross-border enforcement", "arms export control", "Wassenaar Arrangement",
            "occupied territories export", "Israel export restriction",
            "phosphate export ban", "potash export restriction", "chemical weapons convention",
            "dual-use chemical", "military end-use", "re-export violation",
        ],
    },
    "institutional_credibility": {
        "label": "Institutional Credibility / Public Trust",
        "keywords": [
            "reputational damage", "consumer boycott", "brand scandal", "public trust",
            "corporate governance", "accounting irregularity", "audit failure",
            "credibility issue", "pension fund exclusion", "ESG exclusion",
            "investor divestment", "responsible investment exclusion", "EIB exclusion",
            "BDS boycott", "institutional investor divestment", "ethics violation",
            "corporate misconduct", "governance failure", "director disqualification",
        ],
    },
    "sectoral_risk": {
        "label": "Sectoral Risk",
        "keywords": [
            "sector-specific regulation", "industry risk", "market restriction",
            "sector ban", "industry enforcement", "sector exclusion",
            "Dead Sea concession", "mining concession 2030", "potash industry regulation",
            "phosphate mining restriction", "chemical industry ban", "extraction quota",
            "mineral extraction license", "Dead Sea level", "evaporation pond regulation",
            "potash cartel", "phosphate export quota", "fertilizer sector risk",
        ],
        "conditional_note": (
            "Apply only when the subject operates in a regulated or restricted sector. "
            "Skip if not applicable."
        ),
    },
    "defense_surveillance": {
        "label": "Defense / Surveillance / Aerospace / Government Sector",
        "keywords": [
            "military contract", "defense contractor", "FPDS", "USASpending",
            "weapons", "surveillance technology", "aerospace", "government sector",
            "dual-use technology",
        ],
        "inherent_risk": True,  # always render in report regardless of findings
    },
}

# Convenience exports
RISK_CATEGORY_KEYS: list[str] = list(RISK_TAXONOMY.keys())
RISK_CATEGORY_LABELS: list[str] = [v["label"] for v in RISK_TAXONOMY.values()]


def get_taxonomy_for_prompt() -> str:
    """Returns a formatted taxonomy string for injection into LLM prompts.

    Includes category key (for Finding.category assignment), display label,
    special flags, and keyword list so agents know both what string to assign
    and what terms to search for.
    """
    lines = []
    for key, meta in RISK_TAXONOMY.items():
        kws = ", ".join(meta["keywords"])
        flags: list[str] = []
        if meta.get("inherent_risk"):
            flags.append("flag as inherent risk irrespective of adverse coverage")
        if meta.get("conditional_note"):
            flags.append(meta["conditional_note"])
        flag_str = f" [{'; '.join(flags)}]" if flags else ""
        lines.append(
            f"  - {meta['label']} (key: `{key}`){flag_str}\n    Keywords: {kws}"
        )
    return "\n".join(lines)
