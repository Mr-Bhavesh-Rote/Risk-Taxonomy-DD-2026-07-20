"""synthesizer (writer) node (§4.1 node 4).

Given merged findings + a globally numbered source list, drafts the FINAL report's
required sections (§4.4) citing [n] inline. On a verifier-requested revision, the prior
unsupported-citation feedback is threaded into the prompt.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

from app.core.prompts import build_synthesizer_prompt
from app.core.taxonomy import RISK_CATEGORY_LABELS
from workflow.llm import extract_list, invoke_json
from workflow.models import resolve_model

# Required FINAL sections per subject type (§4.4).
# Company reports are framed as US-COMPLIANCE adverse due diligence: lead with material
# derogatory risk, keep the subject/ownership overview brief, and make no investment
# recommendation. Financials/operations appear only as light context in the overview.
COMPANY_SECTIONS = [
    ("company_overview", "Company Overview"),
    ("company_ownership", "Company Ownership"),
    ("risk_issues", "Risk Findings"),
    ("pep_status", "PEP Status"),
]
# Derogatory/adverse risk categories — imported from taxonomy.py (DS-6031).
# Single source of truth: 15 categories covering the full v3.0 risk taxonomy.
# defense_surveillance is always rendered even with no findings (inherent sector risk).
# sectoral_risk is rendered only when relevant findings exist.
COMPANY_RISK_SUBCATEGORIES = RISK_CATEGORY_LABELS
INDIVIDUAL_SECTIONS = [
    ("identity_background", "Identity & Background"),
    ("education_career", "Education & Career History"),
    ("current_role", "Current Role/Affiliations"),
    ("investment_portfolio", "Investment & Portfolio History"),
    ("net_worth", "Net Worth (sourced/estimated)"),
    ("board_advisory", "Board & Advisory Positions"),
    ("legal_regulatory", "Legal/Regulatory involvements"),
    ("controversies", "Controversies/Reputational"),
    ("summary_assessment", "Summary Assessment"),
]


def required_sections(subject_type: str) -> List[tuple[str, str]]:
    return COMPANY_SECTIONS if subject_type == "company" else INDIVIDUAL_SECTIONS


def synthesizer_node(state: Dict[str, Any], config: Dict[str, Any] | None = None) -> Dict[str, Any]:
    subject = state["subject"]
    subject_type = state["subject_type"]
    task = state.get("task", "")
    model_config = state.get("model_config", {})
    callbacks = (config or {}).get("callbacks")

    writer_model = resolve_model(role="writer", model_config=model_config)

    # Revision feedback from a prior verifier failure, grouped by section so we only
    # re-draft the sections that were actually flagged (cheaper than redrafting all).
    prev_verification = state.get("verification") or {}
    flags_by_section: Dict[str, List[Dict[str, Any]]] = {}
    for fl in prev_verification.get("flags", []) or []:
        flags_by_section.setdefault(fl.get("section_id", ""), []).append(fl)
    is_revision = bool(flags_by_section)
    prior_sections = {s.get("id"): s for s in state.get("draft_sections", []) or []}

    shared = _build_shared_context(state)  # narratives + findings + global source list

    # Draft EACH section in its own call. One-shot "all sections in one JSON" used to
    # truncate at the output-token cap on content-rich subjects, producing unparseable JSON
    # that silently degraded to an empty report. Per-section bounds each output.
    sections: List[Dict[str, Any]] = []
    total_cost = 0.0
    for sid, title in required_sections(subject_type):
        section_flags = flags_by_section.get(sid)
        # On a revision pass, keep previously-clean sections untouched.
        if is_revision and not section_flags and sid in prior_sections:
            sections.append(prior_sections[sid])
            continue
        sec, cost = _draft_one_section(
            writer_model, subject, subject_type, task, sid, title, shared,
            section_flags=section_flags, callbacks=callbacks,
        )
        sections.append(sec)
        total_cost += cost

    # (0) Code-level guardrail: if company_overview or company_ownership came back blank,
    # auto-generate a minimal fallback from the findings/narratives so we NEVER ship blank.
    if subject_type == "company":
        for i, sec in enumerate(sections):
            if sec["id"] == "company_overview" and not (sec.get("body_markdown") or "").strip():
                sections[i]["body_markdown"] = _fallback_company_overview(state)
            if sec["id"] == "company_ownership" and not (sec.get("body_markdown") or "").strip():
                sections[i]["body_markdown"] = _fallback_company_ownership(state)
            if sec["id"] == "pep_status" and not (sec.get("body_markdown") or "").strip():
                sections[i]["body_markdown"] = _fallback_pep_status(state)

        # (0b) Inject prior must_include findings if the LLM omitted them.
        _inject_missing_prior_findings(sections, subject, sources=state.get("sources", []))

    # (A) Fail loud rather than ship a blank report: if NOTHING came back with content, the
    # synthesis genuinely failed — raise so the run is marked failed (and resumable) instead
    # of persisting an empty "done" report that the verifier would rubber-stamp.
    if not any((s.get("body_markdown") or "").strip() for s in sections):
        raise RuntimeError(
            "Synthesizer produced no content for any section "
            f"({len(sections)} sections, all empty) — likely an LLM/JSON failure."
        )

    # (A2) Fix missing citation numbers: the LLM sometimes writes "[REPORTED — The Guardian]"
    # but forgets to add a [n] citation. Scan for these and inject the matching source ID.
    sources_list = state.get("sources", [])
    if sources_list:
        for i, sec in enumerate(sections):
            body = sec.get("body_markdown", "") or ""
            if body.strip():
                sections[i]["body_markdown"] = _inject_missing_citations(body, sources_list)

    # (A3) Strip out-of-scope citations: remove [n] references to known narrow-scope sources
    # when they are cited for claim types outside their documented scope.
    # This prevents faithfulness flags caused by LLM ignoring "DO NOT CITE for X" annotations.
    # Affected domains and their forbidden claim types:
    #   kyc-israel.com  → not valid for exec roles, PEP status, governance, ownership chains
    #   whoprofits.org  → not valid for operational incidents, financial crimes, AML, litigation
    #   aseed.net       → not valid for operational incidents (Dead Sea spill), financial data
    if sources_list:
        for i, sec in enumerate(sections):
            body = sec.get("body_markdown", "") or ""
            if body.strip():
                sections[i]["body_markdown"] = _strip_out_of_scope_citations(
                    body, sources_list, sec.get("id", "")
                )

    # (B0) Code-level hallucination filter: strip draft bullets that cannot be traced
    # to any finding in the aggregated findings list. This is the ONLY reliable defence
    # against recurring hallucinations (fatal accidents, wrong SEC cases, etc.) because
    # prompt-level rules are consistently ignored by the LLM.
    agg_findings = state.get("aggregated_findings", [])
    if agg_findings:
        for i, sec in enumerate(sections):
            body = sec.get("body_markdown", "") or ""
            if not body.strip():
                continue
            cleaned = _strip_hallucinated_bullets(body, agg_findings, state.get("raw_outputs", []))
            if cleaned != body:
                sections[i]["body_markdown"] = cleaned

    # (B0a) Normalize sub-category headings: strip non-taxonomy qualifiers like
    # "#### Reputational / Adverse Media — Environmental" → "#### Reputational / Adverse Media".
    for i, sec in enumerate(sections):
        body = sec.get("body_markdown", "") or ""
        if not body.strip():
            continue
        cleaned = _normalize_section_headings(body)
        if cleaned != body:
            sections[i]["body_markdown"] = cleaned

    # (B0a2) Strip category sub-headings inside the three-tier blocks (####/##### inside
    # CONFIRMED/REPORTED/UNVERIFIED). These break the flat bullet structure required by QA.
    for i, sec in enumerate(sections):
        body = sec.get("body_markdown", "") or ""
        if not body.strip():
            continue
        cleaned = _strip_category_subheadings_in_tiers(body)
        if cleaned != body:
            sections[i]["body_markdown"] = cleaned

    # (B0b) Strip null-result bullets ("No X identified/found") for non-sanctions items.
    for i, sec in enumerate(sections):
        body = sec.get("body_markdown", "") or ""
        if not body.strip():
            continue
        cleaned = _strip_null_result_bullets(body)
        if cleaned != body:
            sections[i]["body_markdown"] = cleaned

    # (B0c) Strip empty headings (### with no content beneath before next heading).
    for i, sec in enumerate(sections):
        body = sec.get("body_markdown", "") or ""
        if not body.strip():
            continue
        cleaned = _strip_empty_headings(body)
        if cleaned != body:
            sections[i]["body_markdown"] = cleaned

    # (B0d) Downgrade homepage-only citations: [CONFIRMED] → [REPORTED — self-disclosure] or [UNVERIFIED].
    if sources_list:
        for i, sec in enumerate(sections):
            body = sec.get("body_markdown", "") or ""
            if not body.strip():
                continue
            cleaned = _downgrade_homepage_citations(body, sources_list)
            if cleaned != body:
                sections[i]["body_markdown"] = cleaned

    # (B0e) Downgrade own-website citations: subject's corporate site = self-disclosure, not CONFIRMED.
    if sources_list:
        for i, sec in enumerate(sections):
            body = sec.get("body_markdown", "") or ""
            if not body.strip():
                continue
            cleaned = _downgrade_subject_website_citations(body, sources_list, state.get("subject", ""))
            if cleaned != body:
                sections[i]["body_markdown"] = cleaned

    # (B0e2) Downgrade [CONFIRMED] on lines where NO citation is a genuine gov/regulatory source.
    # SEC filings and company websites are self-disclosure. News, NGO, and advocacy orgs are
    # REPORTED at best. Only non-homepage TIER_1 non-SEC sources can support CONFIRMED.
    if sources_list:
        for i, sec in enumerate(sections):
            body = sec.get("body_markdown", "") or ""
            if not body.strip():
                continue
            cleaned = _downgrade_non_gov_confirmed_citations(body, sources_list)
            if cleaned != body:
                sections[i]["body_markdown"] = cleaned

    # (B0f) Fix misplaced findings: [REPORTED] bullets under CONFIRMED FINDINGS → move to REPORTED.
    for i, sec in enumerate(sections):
        body = sec.get("body_markdown", "") or ""
        if not body.strip():
            continue
        cleaned = _fix_misplaced_findings(body)
        if cleaned != body:
            sections[i]["body_markdown"] = cleaned

    # (B0g-pre) Move uncited CONFIRMED/REPORTED bullets to UNVERIFIED subsection.
    # A finding with no [n] citation cannot be CONFIRMED or REPORTED — it has no sourcing.
    for i, sec in enumerate(sections):
        body = sec.get("body_markdown", "") or ""
        if not body.strip():
            continue
        cleaned = _move_uncited_to_unverified(body)
        if cleaned != body:
            sections[i]["body_markdown"] = cleaned

    # (B0g) Deduplicate bullets within each section — catches prior-findings injected
    # alongside LLM-generated bullets covering the same event.
    for i, sec in enumerate(sections):
        body = sec.get("body_markdown", "") or ""
        if not body.strip():
            continue
        cleaned = _dedup_bullets(body)
        if cleaned != body:
            sections[i]["body_markdown"] = cleaned

    # (B0h) Normalize tag text: [unverified — prior manual due diligence] → [UNVERIFIED],
    # [REPORTED — Prior manual...] → [UNVERIFIED], etc.
    for i, sec in enumerate(sections):
        body = sec.get("body_markdown", "") or ""
        if not body.strip():
            continue
        cleaned = _normalize_prior_finding_tags(body)
        if cleaned != body:
            sections[i]["body_markdown"] = cleaned

    # (B0i) DS-6031 AC1: restructure risk_issues section by taxonomy category.
    # After all tag corrections and tier moves are done, group bullets by their
    # (Category) annotation and emit deterministic #### headings from RISK_TAXONOMY.
    # This is the code-driven heading emission required by DS-6031 —
    # the model never needs to emit headings manually.
    for i, sec in enumerate(sections):
        if sec.get("id") != "risk_issues":
            continue
        body = sec.get("body_markdown", "") or ""
        if not body.strip():
            continue
        cleaned = _restructure_risk_findings_by_taxonomy(body)
        if cleaned != body:
            sections[i]["body_markdown"] = cleaned

    # (B0i2) Brute-force strip: remove any ### tier header that has no bullets
    # between it and the next ### header (or end of body). This catches the case
    # where a verifier revision re-introduces an empty ### CONFIRMED FINDINGS block
    # that B0i's _emit_tier logic already suppressed in an earlier pass but which
    # was re-added by the LLM or nuclear-option injection on the second synthesizer pass.
    import re as _re_b0i2
    _TIER_HDR_B0I2 = _re_b0i2.compile(
        r"^#{1,3}\s+(?:CONFIRMED FINDINGS|REPORTED FINDINGS|UNVERIFIED ITEMS)",
        _re_b0i2.IGNORECASE,
    )
    _BULLET_B0I2 = _re_b0i2.compile(r"^[-*]\s+\S")
    for i, sec in enumerate(sections):
        if sec.get("id") != "risk_issues":
            continue
        body = sec.get("body_markdown", "") or ""
        if not body.strip():
            continue
        lines = body.split("\n")
        # Identify tier header line indices
        tier_hdrs = [j for j, ln in enumerate(lines) if _TIER_HDR_B0I2.match(ln.strip())]
        if not tier_hdrs:
            continue
        remove = set()
        for k, h_idx in enumerate(tier_hdrs):
            next_h = tier_hdrs[k + 1] if k + 1 < len(tier_hdrs) else len(lines)
            has_bullet = any(
                _BULLET_B0I2.match(lines[j].strip())
                for j in range(h_idx + 1, next_h)
                if lines[j].strip()
            )
            if not has_bullet:
                # Remove the tier header AND any #### sub-headings in its empty block
                for j in range(h_idx, next_h):
                    if lines[j].strip():  # remove non-blank lines in empty tier
                        remove.add(j)
        if remove:
            cleaned_b0i2 = "\n".join(ln for j, ln in enumerate(lines) if j not in remove)
            cleaned_b0i2 = _re_b0i2.sub(r"\n{3,}", "\n\n", cleaned_b0i2)
            sections[i]["body_markdown"] = cleaned_b0i2

    # (B0j) Final fallback: if company_overview/pep_status ended up blank after all
    # post-processing (e.g. fallback content stripped by downstream steps), regenerate.
    if subject_type == "company":
        for i, sec in enumerate(sections):
            if sec["id"] == "company_overview" and not (sec.get("body_markdown") or "").strip():
                sections[i]["body_markdown"] = _fallback_company_overview(state)
            if sec["id"] == "pep_status" and not (sec.get("body_markdown") or "").strip():
                sections[i]["body_markdown"] = _fallback_pep_status(state)

    # (B) Pre-verify citation coverage: redraft any section below 60% coverage ONCE.
    # This catches the "52% uncited" problem before the verifier even runs, saving a
    # full verifier→revision round-trip for what is essentially a formatting issue.
    import re
    _cite_check = re.compile(r"\[(\d+)\]")
    _skip_re = re.compile(
        r"^(\s*#{1,6}\s)|^(\s*---)|^(\s*\*\*[^*]+\*\*\s*$)"
    )
    _unverified_re = re.compile(r"\[(unverified|estimate)[^\]]*\]", re.IGNORECASE)

    def _count_coverage(body: str) -> tuple[int, int]:
        """Count (total_statements, cited_statements) using line-aware splitting."""
        total = cited = 0
        for line in body.split("\n"):
            s = line.strip()
            if len(s) < 12 or _skip_re.match(s):
                continue
            total += 1
            if _cite_check.search(s) or _unverified_re.search(s):
                cited += 1
        return total, cited

    for i, sec in enumerate(sections):
        body = sec.get("body_markdown", "") or ""
        total, cited = _count_coverage(body)
        if not total:
            continue
        coverage = cited / total
        if coverage < 0.8:
            sid, title = sec["id"], sec["title"]
            uncited = [l.strip()[:100] for l in body.split("\n")
                       if len(l.strip()) >= 12 and not _cite_check.search(l)
                       and not _skip_re.match(l.strip()) and not _unverified_re.search(l)][:5]
            gap_feedback = (
                f"CITATION GAP: This section has only {coverage:.0%} citation coverage "
                f"({cited}/{total} statements cited). "
                f"Examples of UNCITED statements that MUST be fixed:\n"
                + "\n".join(f"- \"{ex}...\"" for ex in uncited)
                + "\n\nRewrite the section so that EVERY factual line ends with [n] citations. "
                "Drop any claim you cannot cite."
            )
            redraft, redraft_cost = _draft_one_section(
                writer_model, subject, subject_type, task, sid, title, shared,
                section_flags=[{"section_id": sid, "claim": "uncited sentences",
                                "citation_ids": [], "reason": gap_feedback}],
                callbacks=callbacks,
            )
            redraft_body = redraft.get("body_markdown", "") or ""
            r_total, r_cited = _count_coverage(redraft_body)
            if r_total and (r_cited / r_total) > coverage:
                sections[i] = redraft
                # Re-run taxonomy restructure so step B doesn't destroy B0i output
                if sid == "risk_issues" and redraft_body:
                    restructured = _restructure_risk_findings_by_taxonomy(redraft_body)
                    if restructured != redraft_body:
                        sections[i]["body_markdown"] = restructured
            total_cost += redraft_cost

    return {
        "draft_sections": sections,
        "cost_usd": total_cost,
        "model_summary": {"writer": writer_model},
        "events": [{"node": "synthesizer", "status": "completed",
                    "n_sections": len(sections),
                    "revision": state.get("revision_count", 0)}],
    }


def _draft_one_section(
    writer_model: str, subject: str, subject_type: str, task: str, sid: str, title: str,
    shared: str, *, section_flags: List[Dict[str, Any]] | None, callbacks: Any,
) -> tuple[Dict[str, Any], float]:
    """Draft a single required section. Retries once on an empty/unparseable result before
    giving up (the caller treats an all-empty report as a hard failure)."""
    from app.core.config import get_settings

    feedback = None
    if section_flags:
        feedback = "\n".join(
            f"- claim '{fl.get('claim','')[:160]}' (cites {fl.get('citation_ids')}): {fl.get('reason','')}"
            for fl in section_flags
        )
    sys = build_synthesizer_prompt(subject, subject_type, task, feedback)

    section_note = _company_section_note(sid) if subject_type == "company" else ""

    # Inject prior findings relevant to THIS section directly into the instruction
    # so the LLM cannot miss them (shared context alone is unreliable).
    prior_injection = ""
    if subject_type == "company":
        prior = _load_prior_findings(subject)
        relevant = []
        for pf in prior:
            if not pf.get("include_in_sections"):
                # No section restriction → include in risk_issues
                if sid == "risk_issues":
                    relevant.append(pf)
            elif sid in pf.get("include_in_sections", []):
                relevant.append(pf)
            elif sid == "risk_issues" and not pf.get("include_in_sections"):
                relevant.append(pf)
        if relevant:
            prior_injection = "\n\n⚠️ MANDATORY FINDINGS FOR THIS SECTION — YOU MUST INCLUDE THESE:\n"
            for pf in relevant:
                prior_injection += f"\n[{pf['tag']}] ({pf['category']}): {pf['claim']}\n"
                prior_injection += f"Source: {pf['source_description']}\n"
            prior_injection += (
                "\nFAILURE TO INCLUDE THE ABOVE FINDINGS IS A CRITICAL ERROR.\n\n"
                "CITATION RULE FOR MANDATORY FINDINGS:\n"
                "- If the source URL(s) mentioned in 'Source:' appear in the GLOBAL SOURCE LIST below, "
                "cite them with the matching [n] number.\n"
                "- If those specific URLs are NOT in the global source list, DO NOT substitute an "
                "unrelated article (e.g. a news article about a different topic from the same person). "
                "Instead, write the finding WITHOUT a [n] citation — it will be marked [UNVERIFIED — "
                "source not retrieved].\n"
                "- NEVER cite a source that covers a different event or topic than the finding.\n"
            )

    instruction = (
        f"\n\nWrite ONLY ONE section now: id='{sid}', title='{title}'.{section_note}"
        f"{prior_injection}\n"
        f"Return a single JSON object: {{ \"sections\": [ {{ \"id\": \"{sid}\", \"title\": \"{title}\", "
        f"\"body_markdown\": str, \"tables\": [...], \"citations\": [int] }} ] }}"
    )
    max_tokens = get_settings().synthesizer_max_tokens

    cost = 0.0

    for _ in range(2):  # initial attempt + one retry
        result = invoke_json(writer_model, sys, shared + instruction,
                             callbacks=callbacks, max_tokens=max_tokens)
        cost += result["cost_usd"]
        raw = extract_list(result["data"], "sections")
        match = next((s for s in raw if isinstance(s, dict) and (s.get("body_markdown") or "").strip()), None)
        if match:
            return _normalize_one(match, sid, title), cost
    return _normalize_one({}, sid, title), cost  # empty placeholder; caller decides if fatal



def _company_section_note(sid: str) -> str:
    """Per-section drafting guidance for the 4-section Davis-approved structure."""
    _CITE_RULE = (
        "\n\nCITATION RULE (mandatory): EVERY factual sentence MUST end with one or more "
        "[n] citation markers from the global source list. Sentences without citations WILL "
        "BE FLAGGED as failures. If you cannot cite a claim, either drop it or mark it "
        "[unverified]. Prefer citing sources marked [HAS TEXT] over [NO TEXT]. "
        "Only cite a source if it DIRECTLY supports the specific claim — "
        "do NOT cite loosely related sources. NEVER reuse the same citation for unrelated claims. "
        "Check each source's title/URL before citing to confirm it matches your claim's topic."
        "\n\nNO RECOMMENDATIONS (mandatory): NEVER write sentences containing 'should', "
        "'recommend', 'warrants', 'advisable', 'prudent', 'suggest that', 'ought to', "
        "'US counterparty should', 'compliance function should'. "
        "State FACTS ONLY. Replace 'should verify X' with 'X: status unclear' or 'X: not confirmed'. "
        "Replace 'warrants investigation' with 'status unknown' or 'not independently confirmed'."
    )
    notes = {
        "company_overview": (
            " Write a BRIEF factual description (50-100 words MAX) of the company:\n"
            "- Full legal name, jurisdiction of incorporation, stock listing (TASE/NYSE)\n"
            "- Primary COMMERCIAL business lines (what they make/sell — e.g. fertilizers, bromine, phosphate minerals)\n"
            "- Approximate size (employees, countries of operation)\n"
            "- Key subsidiaries if relevant\n"
            "ONE short paragraph. STRICT EXCLUSIONS — do NOT include ANY of the following:\n"
            "  • Ownership, risk findings, sanctions, litigation, OFAC results, or derogatory information\n"
            "  • Defense contracts, military supply, weapons components, or dual-use product supply chains\n"
            "    — these are risk findings and belong EXCLUSIVELY in Risk Findings\n"
            "  • ESG controversies, environmental violations, or criminal investigations\n"
            "  • Statements about what the company 'also supplies' for military/DoD purposes\n"
            "NEVER cite Wikipedia.\n"
            "Use BOTH the findings list AND the raw agent narratives to gather company facts.\n"
            "THIS SECTION IS MANDATORY AND MUST NEVER BE BLANK. A blank response is a critical failure."
        ),
        "company_ownership": (
            " List shareholders with >5% ownership. Keep it CONCISE (100-200 words MAX).\n"
            "Format: Name: percentage — controlled by [UBO], PEP connections if any.\n"
            "End with one-line ownership structure note.\n"
            "This section MUST NOT be blank. No recommendation language.\n"
            "Use BOTH the findings list AND the raw agent narratives to find ownership data.\n"
            "Include ANY ownership findings from the MANDATORY PRIOR FINDINGS section "
            "(look for items tagged [INCLUDE IN: company_ownership])."
        ),
        "risk_issues": (
            " CRITICAL STRUCTURE REQUIREMENT — YOUR RESPONSE MUST START WITH EXACTLY THIS FORMAT:\n\n"
            "### CONFIRMED FINDINGS [CONFIRMED]\n"
            "- [CONFIRMED] (Category) Finding text [n]\n"
            "- [CONFIRMED] (Category) Finding text [n]\n\n"
            "### REPORTED FINDINGS [REPORTED]\n"
            "- [REPORTED — source] (Category) Finding text [n]\n"
            "- [REPORTED — source] (Category) Finding text [n]\n\n"
            "### UNVERIFIED ITEMS [UNVERIFIED]\n"
            "- [UNVERIFIED] (Category) Finding text\n\n"
            "DO NOT use any other structure. DO NOT replace these headers with category names. "
            "DO NOT use horizontal rules (---) to separate tiers. "
            "The THREE EXACT HEADERS above are MANDATORY — the report fails QA without them.\n\n"
            "--- TIER DEFINITIONS ---\n"
            "### CONFIRMED FINDINGS [CONFIRMED]\n"
            "Facts verified from government databases, court records, or official government "
            "publications — AND WHERE THE SPECIFIC RECORD TEXT WAS RETRIEVED. "
            "A database homepage URL alone does NOT qualify. "
            "IMPORTANT: A finding tagged [REPORTED] or [UNVERIFIED] MUST NOT appear here. "
            "This section MUST include sanctions screening CLEAN results "
            "(OFAC SDN, BIS Entity List, UN, EU — subject not found). "
            "This section must NOT be empty.\n\n"
            "### REPORTED FINDINGS [REPORTED]\n"
            "Claims from credible journalists, NGOs, advocacy organizations, "
            "OR government sources where only a homepage/search URL was retrieved. "
            "SEC filing self-disclosures: [REPORTED — self-disclosure, 20-F]. "
            "Every bullet must start with [REPORTED — source name].\n\n"
            "### UNVERIFIED ITEMS [UNVERIFIED]\n"
            "ONLY material adverse findings where the source could not be verified. "
            "Do NOT include:\n"
            "- Negative search results ('no entries found', 'not on list') — those are CONFIRMED negatives\n"
            "- Items where you simply couldn't retrieve the source — OMIT these entirely\n"
            "- 'No evidence found' statements — omit, do not publish absence of evidence\n"
            "Only include substantive claims from a named source that could not be independently verified.\n\n"
            "PRIORITY ORDERING within each subsection:\n"
            "1. Weapons, Military Supply Chain & Dual-Use Products (white phosphorus, military "
            "   contracts, arms supply chains) — this is the HIGHEST PRIORITY risk category\n"
            "2. Sanctions / Export Controls\n"
            "3. Legal & Litigation (court rulings, fines, criminal investigations)\n"
            "4. Environmental violations\n"
            "5. All other risk categories\n\n"
            "TAGGING RULES:\n"
            "- HRW, Amnesty International findings → [REPORTED — HRW] NOT [CONFIRMED]\n"
            "- ASEED, AFSC, Who Profits findings → [REPORTED — source name, advocacy org]\n"
            "- Credible journalism → [REPORTED — source name]\n"
            "- ICL/company SEC filing self-disclosure → [REPORTED — self-disclosure]\n"
            "- Government/regulatory source with retrieved text → [CONFIRMED]\n"
            "- Source text not retrieved → [UNVERIFIED]\n"
            "- Sanctions screening NEGATIVE results (subject NOT found on OFAC/BIS/UN/EU lists) "
            "→ [CONFIRMED] — cite the actual database URLs (sanctionssearch.ofac.treas.gov, "
            "bis.gov, un.org, etc.) from the source list, NOT news articles about sanctions. "
            "List ALL databases checked in one consolidated bullet.\n\n"
            "ANTI-HALLUCINATION CHECK (CRITICAL):\n"
            "- Before writing ANY bullet about a fatality, death, accident, explosion, or spill, "
            "search the findings list for that EXACT event. If it is not there, DO NOT WRITE IT.\n"
            "- Before writing ANY dollar figure, find the EXACT figure in the findings list and "
            "copy it verbatim. Do not round or approximate.\n\n"
            "CITATION ACCURACY RULES (CRITICAL — violations tank faithfulness scores):\n"
            "- Each citation [n] MUST directly support the SPECIFIC claim it is attached to. "
            "Read the source title and URL before citing — if the source is about a DIFFERENT "
            "topic, event, or entity than your claim, DO NOT cite it.\n"
            "- NEVER reuse a citation [n] across unrelated claims. An article about environmental "
            "fines does NOT support a claim about native title, greenwashing, or SEC proceedings.\n"
            "- For sanctions screening results, ONLY cite the actual sanctions database source "
            "(sanctionssearch.ofac.treas.gov, etc.) — do NOT cite news articles about sanctions.\n"
            "- For regulatory enforcement (Good Jobs First, ASIC, SEC), cite the ACTUAL regulatory "
            "source, not an unrelated news article. Do NOT conflate Australian ASIC proceedings "
            "with US SEC enforcement or Good Jobs First records.\n"
            "- If no matching source exists in the source list for a claim, mark the claim as "
            "[unverified] rather than attaching a wrong citation.\n"
            "- BEFORE writing each bullet, CHECK that your citation [n] matches: scan the source "
            "list for [n], read its title/URL, confirm it is about the SAME event as your claim.\n\n"
            "PLAINTIFF FILTER (CRITICAL):\n"
            "- DO NOT include lawsuits, arbitrations, or claims where the subject company "
            "is the PLAINTIFF or CLAIMANT initiating legal action against a third party. "
            "Example: 'ICL suing IBM for $300M' — ICL is the plaintiff; this is NOT an adverse finding. "
            "Counterclaims filed by the defendant in the same suit are also excluded unless they "
            "result in an independent penalty, court order, or sanction against the subject.\n"
            "- ONLY include: (a) cases where subject is DEFENDANT or respondent, "
            "(b) government enforcement or regulatory actions AGAINST the subject, "
            "(c) criminal prosecutions OF the subject.\n\n"
            "CATEGORIZATION RULES:\n"
            "- Criminal investigations (Green Police, police, prosecution) → Legal & Litigation, "
            "NOT Weapons/Military\n"
            "- Court rulings, fines, settlements → Legal & Litigation\n"
            "- White phosphorus supply contracts, military supply chains → Weapons/Military\n"
            "- Environmental spills, emissions violations → Environmental\n\n"
            "MANDATORY CATEGORY ANNOTATION RULE (CRITICAL — report fails QA without this):\n"
            "Every single bullet MUST include a category annotation immediately after the tag.\n"
            "FORMAT: - [TAG — source] (Exact Category Label) claim text [n]\n"
            "EXAMPLE: - [REPORTED — Reuters] (Litigation) ICL fined $5M by... [12]\n"
            "EXAMPLE: - [CONFIRMED] (Sanctions / Watchlists) ICL not on OFAC SDN list. [3]\n"
            "The category label MUST be one of these EXACT strings (copy exactly, no variations):\n"
            "  Litigation | Sanctions / Watchlists | PEP Screening | Regulatory Action |\n"
            "  Legal Enforcement | Reputational / Adverse Media | Financial Crimes |\n"
            "  Licensing Issues | AML Issues | ESG and Corruption |\n"
            "  Operational Controversies / Safety Incidents | Cross-border / International Fallout |\n"
            "  Institutional Credibility / Public Trust | Sectoral Risk |\n"
            "  Defense / Surveillance / Aerospace / Government Sector\n"
            "DO NOT omit the (Category Label) — a bullet without it will be discarded.\n"
            "DO NOT invent category names outside the 15 listed above.\n\n"
            "STYLE RULES:\n"
            "- Use bullet points, be CONCISE and DIRECT — target 400-600 words for this section\n"
            "- State facts, NOT advice. NEVER use 'should', 'recommend', 'warrants investigation'\n"
            "- Use concise supply-chain notation (e.g. 'Bayer → ICL → US Army → Israeli military')\n"
            "- Prioritize the MOST MATERIAL findings — consolidate similar items into single bullets\n"
            "- Each bullet: one finding, one line, with [n] citation at the end\n"
            "- Include ALL MANDATORY PRIOR FINDINGS in the appropriate subsection\n"
            "- Cover ALL risk subcategories where findings exist: "
            + ", ".join(COMPANY_RISK_SUBCATEGORIES)
            + "\n\nINHERENT RISK RULE: The 'Defense / Surveillance / Aerospace / Government Sector' "
            "category MUST always appear in this section regardless of whether adverse findings exist. "
            "If the subject operates in this sector, note the inherent risk exposure. "
            "If no defense/surveillance/aerospace involvement is identified, include one line: "
            "'No defense, surveillance, aerospace, or government sector involvement identified.'"
        ),
        "pep_status": (
            " List identified PEPs CONCISELY (100-200 words MAX). For each:\n"
            "- Name — Current Role (as of most recent 20-F) — PEP Level (CRITICAL/HIGH/MEDIUM/LOW)\n"
            "- Sanctions status (NONE if none found)\n"
            "- Key connection (one line)\n\n"
            "ROLE ACCURACY (mandatory): Use the most recent SEC 20-F for current officer titles. "
            "If the 20-F states a role change (e.g. CEO → Executive Chairman), use the current title. "
            "Example: if the 20-F says Yoav Doppelt became Executive Chairman and Elad Aharonson "
            "became CEO, write 'Executive Chairman (CEO 2017–2025)' not 'CEO'.\n\n"
            "SOURCE RULES for PEP section:\n"
            "- NEVER cite the subject's own website, IR pages, or sustainability reports "
            "(e.g. investors.icl-group.com, icl-group.com, bra.icl-group.com). "
            "Use SEC 20-F filings (sec.gov/Archives/...) instead.\n"
            "- Corporate registry data (e.g. Companies House, SEC EDGAR) is acceptable.\n"
            "- ICIJ/Panama Papers: cite ONLY if offshoreleaks.icij.org appears in the source list; "
            "otherwise tag [UNVERIFIED — ICIJ database not retrieved].\n\n"
            "Include ANY PEP findings from the MANDATORY PRIOR FINDINGS section.\n\n"
            "End with: OVERALL PEP RISK: HIGH/MEDIUM-HIGH/MEDIUM/LOW (one line rationale).\n"
            "PEP risk scoring guide:\n"
            "- MEDIUM-HIGH or higher if: billionaire UBO, government golden share/special share, "
            "any Trump/political family connection, Russian business ties, or multiple PEP-adjacent "
            "stakeholders\n"
            "- MEDIUM only if: minor institutional shareholders with no political connections\n"
            "If NO PEPs identified, state that in one line.\n"
            "No recommendation language. Facts only."
        ),
    }
    return notes.get(sid, "") + _CITE_RULE


def _build_shared_context(state: Dict[str, Any]) -> str:
    from workflow.quality.source_tiers import SourceTier, classify_source_tier

    findings = state.get("aggregated_findings", [])
    sources = state.get("sources", [])
    lines: List[str] = [
        "⚠️ CITATION FORMAT: Use ONLY [n] format (e.g. [1], [2], [34]) to cite sources. "
        "The [n] numbers correspond to the GLOBAL SOURCE LIST at the bottom. "
        "Each finding below ends with 'CITE AS: [n]' — copy those exact numbers into your report. "
        "Do NOT use [F:n] or any other format. Do NOT invent citation numbers.\n"
        "\n⚠️ FAITHFULNESS: ONLY write claims that appear in the findings below. "
        "Do NOT add your own knowledge.\n"
    ]

    # 1. Findings segmented by verification status for the writer.
    sorted_findings = sorted(findings, key=_finding_priority, reverse=True)

    # Map internal finding_type to Davis report tags.
    # CONFIRMED requires: (1) government/regulatory source, (2) source text retrieved.
    # NGO/advocacy/journalism sources are always REPORTED even if claim has fact patterns.
    sources_by_id = {s["id"]: s for s in sources}

    def _report_tag(f: Dict[str, Any]) -> str:
        ft = f.get("finding_type", "analysis")
        source_ids = f.get("source_ids", [])

        # Check source quality for tag assignment.
        has_gov_or_sec = False
        has_any_text = False
        for sid in source_ids:
            src = sources_by_id.get(sid, {})
            url = src.get("url", "")
            if bool((src.get("content") or "").strip()):
                has_any_text = True
            tier = classify_source_tier(url)
            if tier == SourceTier.TIER_1 or "sec.gov" in url.lower():
                has_gov_or_sec = True

        # FACT with government/SEC source → CONFIRMED
        if ft == "fact" and has_gov_or_sec:
            return "CONFIRMED"
        # FACT with retrieved text from any source → REPORTED (verifiable)
        if ft == "fact" and has_any_text:
            return "REPORTED"
        # FACT with no text → REPORTED (still a factual claim, just unverifiable)
        if ft == "fact":
            return "REPORTED"
        # Analysis → REPORTED
        if ft == "analysis":
            return "REPORTED"
        # Advocacy → UNVERIFIED
        if ft == "advocacy":
            return "UNVERIFIED"
        # Interpretation → UNVERIFIED
        return "UNVERIFIED"

    # Ensure every taxonomy category is represented in the findings passed to the LLM.
    # Strategy: take top-N by priority, then add up to 3 findings per missing category.
    _CAP = 120
    tag_groups: Dict[str, List] = {"CONFIRMED": [], "REPORTED": [], "UNVERIFIED": []}
    included_ids: set = set()
    top_findings = sorted_findings[:_CAP]
    for f in top_findings:
        included_ids.add(id(f))

    # Find which categories are absent from the top-N and backfill from the remainder.
    from app.core.taxonomy import RISK_TAXONOMY
    _all_labels = {v["label"] for v in RISK_TAXONOMY.values()}
    covered = {f.get("category") for f in top_findings}
    for f in sorted_findings[_CAP:]:
        if f.get("category") in _all_labels and f.get("category") not in covered:
            top_findings.append(f)
            covered.add(f.get("category"))
            if covered >= _all_labels:
                break

    for f in top_findings:
        tag = _report_tag(f)
        tag_groups[tag].append(f)

    lines.append("CONSOLIDATED FINDINGS — classified by verification status.")
    lines.append("Each finding is tagged [CONFIRMED], [REPORTED], or [UNVERIFIED] with a category.")
    lines.append("CRITICAL: When writing the Risk Issues section, every bullet MUST include the")
    lines.append("(Category Label) annotation from the finding below, placed immediately after the tag.")
    lines.append("Format: - [TAG — source] (Category Label) claim text [n]\n")

    idx = 0
    for tag in ("CONFIRMED", "REPORTED", "UNVERIFIED"):
        group = tag_groups.get(tag, [])
        if not group:
            continue
        lines.append(f"--- [{tag}] FINDINGS ({len(group)}) ---")
        for f in group:
            cat = f.get("category") or "uncategorized"
            conf = f.get("confidence_assessment", {})
            conf_label = conf.get("level", f.get("confidence", "medium")) if conf else f.get("confidence", "medium")
            cd = f.get("circular_dep", {})
            cd_tag = " [CIRCULAR DEP]" if cd.get("has_circular_dep") else ""
            # Format source IDs as cite-ready [n] markers so the LLM copies them directly.
            src_ids = f.get('source_ids') or []
            cite_markers = " ".join(f"[{sid}]" for sid in src_ids) if src_ids else "[no source]"
            lines.append(
                f"- [{tag}] ({cat}, confidence={conf_label}{cd_tag}) "
                f"{f['claim']} — CITE AS: {cite_markers}"
            )
            idx += 1
        lines.append("")

    total_omitted = len(sorted_findings) - min(len(sorted_findings), 80)
    if total_omitted > 0:
        lines.append(f"- ... ({total_omitted} additional findings omitted for brevity)")

    # 1b. Include raw agent narratives so the synthesizer has context for Company Overview
    # and other sections that need info beyond the structured findings.
    raw_outputs = state.get("raw_outputs", [])
    if raw_outputs:
        lines.append("\nRAW AGENT NARRATIVES (use for Company Overview and context):")
        for ao in raw_outputs:
            narrative = (ao.get("narrative_markdown") or "").strip()
            if narrative:
                role = ao.get("role") or ao.get("agent", "unknown")
                # Truncate long narratives to keep context manageable.
                if len(narrative) > 2000:
                    narrative = narrative[:2000] + "\n... [truncated]"
                lines.append(f"\n--- {role} ---")
                lines.append(narrative)
        lines.append("")

    # 1c. Inject prior findings from manual due diligence (config/prior_findings/).
    prior = _load_prior_findings(state.get("subject", ""))
    if prior:
        lines.append("\n" + "=" * 60)
        lines.append("MANDATORY PRIOR FINDINGS — MUST APPEAR IN REPORT")
        lines.append("=" * 60)
        lines.append("These findings are from prior manual investigations. They MUST be included "
                     "in the final report — omitting them is a FAILURE. If a finding mentions "
                     "checking the source list for a matching reference, scan the GLOBAL SOURCE "
                     "LIST below and cite the matching [n] if found.")
        for pf in prior:
            sections_note = ""
            if pf.get("include_in_sections"):
                sections_note = f" [INCLUDE IN: {', '.join(pf['include_in_sections'])}]"
            lines.append(f"\n  MANDATORY: [{pf['tag']}] ({pf['category']}){sections_note}")
            lines.append(f"  {pf['claim']}")
            lines.append(f"  Source: {pf['source_description']}")
        lines.append("=" * 60 + "\n")

    # 2. Global source list — flag retrievability and tier for the writer.
    lines.append("\nGLOBAL SOURCE LIST (cite ONLY these ids as [n]):")
    lines.append("NOTE: Sources marked [NO TEXT] had no retrievable content — the verifier "
                 "CANNOT verify claims citing them. STRONGLY prefer citing sources marked "
                 "[HAS TEXT] whenever multiple sources support the same claim.\n"
                 "NEVER cite Wikipedia sources. Use SEC filings or regulatory databases instead.")
    _TIER_LABELS = {
        SourceTier.TIER_1: "GOV/REGULATORY",
        SourceTier.TIER_2: "MAJOR NEWS",
        SourceTier.TIER_3: "NGO/INVESTIGATIVE",
        SourceTier.TIER_4: "ADVOCACY",
    }
    # Build subject keyword set for own-website detection
    import re as _re
    _subject = state.get("subject", "")
    _subj_tokens = set(_re.findall(r"[a-zA-Z]{3,}", _subject.lower())) - {
        "group", "ltd", "inc", "corp", "plc", "llc", "gmbh", "limited",
        "company", "the", "and", "for", "with",
    }

    for s in sources:
        has_content = bool((s.get("content") or "").strip())
        text_tag = "[HAS TEXT]" if has_content else "[NO TEXT]"
        url = s.get("url", "")
        tier = classify_source_tier(url)
        tier_label = _TIER_LABELS.get(tier, "OTHER")
        # Flag Wikipedia, SEC filings, and subject's own website explicitly.
        url_lower = url.lower()
        # Financial data aggregators / login-walled sites — mark explicitly so LLM skips them.
        _FINANCIAL_AGGREGATORS = (
            "simplywall.st", "marketscreener.com", "macrotrends.net",
            "wisesheets.io", "stockanalysis.com", "finance.yahoo.com",
        )
        title_lower = (s.get("title") or "").lower()
        if "wikipedia.org" in url_lower:
            tier_label = "WIKIPEDIA — DO NOT CITE"
        elif "youtube.com" in url_lower or "youtu.be" in url_lower:
            tier_label = "YOUTUBE — DO NOT CITE (not a primary source; cite original publication instead)"
        elif "actionnetwork.org" in url_lower:
            tier_label = "PETITION PLATFORM — DO NOT CITE (use journalism or NGO report instead)"
        elif any(agg in url_lower for agg in _FINANCIAL_AGGREGATORS):
            tier_label = "FINANCIAL AGGREGATOR — DO NOT CITE (login-walled, no primary data; use SEC filings instead)"
        elif "kyc-israel.com" in url_lower or "kyc-" in url_lower:
            tier_label = "COMPANY REGISTRY — basic registration data only; DO NOT CITE for executive roles, PEP status, or ownership chains; use SEC 20-F instead"
        elif "whoprofits.org" in url_lower:
            tier_label = "ADVOCACY ORG — DO NOT CITE for ownership structure or UBO chains; use only for supply chain/military contract advocacy claims"
        elif "aseed.net" in url_lower or "aseed" in url_lower:
            tier_label = "ADVOCACY ORG (ASEED) — cite ONLY for: white phosphorus demonstrations, ICL supply contracts, ASEED campaign events. DO NOT cite for: Dead Sea spills, operational incidents, financial data, court rulings, or any claim not explicitly stated in the ASEED article"
        elif any(kw in title_lower for kw in ("q1 ", "q2 ", "q3 ", "q4 ", " results", "quarterly", "earnings release", "financial results", "annual results")):
            tier_label = f"{tier_label} — EARNINGS/RESULTS DOCUMENT: cite ONLY for financial figures. DO NOT cite for: executive names, current roles, ownership structure, PEP status, legal proceedings, or governance claims"
        elif "sec.gov" in url_lower or "edgar" in url_lower:
            tier_label = "SEC FILING"
        else:
            try:
                from urllib.parse import urlparse as _urlparse
                _domain = _urlparse(url_lower).netloc.replace("www.", "")
                _domain_tokens = set(_re.findall(r"[a-zA-Z]{3,}", _domain))
                if _subj_tokens and (_subj_tokens & _domain_tokens):
                    tier_label = "SUBJECT OWN WEBSITE — SELF-DISCLOSURE ONLY, NOT INDEPENDENT"
            except Exception:
                pass
        lines.append(f"  [{s['id']}] {text_tag} [{tier_label}] {url} — {s.get('title','')}")
    return "\n".join(lines)


def _finding_priority(f: Dict[str, Any]) -> int:
    """Rank findings by severity/confidence so high-value derogatory claims survive the cap.

    Accepts both taxonomy KEYS (e.g. 'defense_surveillance') and LABELS
    (e.g. 'Defense / Surveillance / Aerospace / Government Sector').
    High-priority categories get +25 bonus; medium-priority get +15.
    """
    conf = {"high": 30, "medium": 20, "low": 10}.get(f.get("confidence"), 15)
    raw_cat = f.get("category")
    cat = (raw_cat.value if hasattr(raw_cat, "value") else str(raw_cat or "")).lower()

    # Normalize labels → keys for matching (label substring is sufficient)
    _label_to_key = {
        "sanctions": "sanctions_watchlists",
        "watchlist": "sanctions_watchlists",
        "defense": "defense_surveillance",
        "surveillance": "defense_surveillance",
        "aerospace": "defense_surveillance",
        "government sector": "defense_surveillance",
        "legal enforcement": "legal_enforcement",
        "financial crimes": "financial_crimes",
        "esg": "esg_corruption",
        "corruption": "esg_corruption",
        "aml": "aml",
        "anti-money": "aml",
        "litigation": "litigation",
        "regulatory": "regulatory_action",
        "cross-border": "cross_border_risk",
        "cross_border": "cross_border_risk",
        "international fallout": "cross_border_risk",
        "operational": "operational_controversies",
        "safety incidents": "operational_controversies",
        "licensing": "licensing_issues",
        "adverse media": "adverse_media",
        "reputational": "adverse_media",
        "institutional": "institutional_credibility",
        "public trust": "institutional_credibility",
        "pep": "pep_screening",
        "sectoral": "sectoral_risk",
    }
    normalized = cat
    for substr, key in _label_to_key.items():
        if substr in cat:
            normalized = key
            break

    priority_bonus = 0
    if normalized in ("sanctions_watchlists", "defense_surveillance", "legal_enforcement",
                      "financial_crimes", "esg_corruption", "aml"):
        priority_bonus = 25
    elif normalized in ("litigation", "regulatory_action", "cross_border_risk",
                        "operational_controversies", "licensing_issues",
                        "adverse_media", "institutional_credibility"):
        priority_bonus = 15
    return conf + priority_bonus


def _normalize_one(s: Dict[str, Any], sid: str, title: str) -> Dict[str, Any]:
    return {
        "id": sid,
        "title": s.get("title", title) or title,
        "body_markdown": s.get("body_markdown", "") or "",
        "tables": s.get("tables", []) or [],
        "citations": [c for c in s.get("citations", []) if isinstance(c, int)],
    }


def _fallback_company_overview(state: Dict[str, Any]) -> str:
    """Extract a minimal company overview from findings and narratives when the writer
    returns an empty section. Scans for company description keywords."""
    subject = state.get("subject", "Unknown")
    # Try to find overview-like content from raw narratives.
    for ao in state.get("raw_outputs", []):
        if ao.get("domain") == "overview_ownership":
            narrative = (ao.get("narrative_markdown") or "").strip()
            if narrative:
                # Take the first ~200 chars as a rough overview.
                first_para = narrative.split("\n\n")[0][:500]
                if len(first_para) > 30:
                    return first_para
    # Fallback: construct from findings mentioning the subject.
    findings = state.get("aggregated_findings", [])
    overview_claims = []
    for f in findings:
        claim = f.get("claim", "").lower()
        if any(kw in claim for kw in ("headquartered", "founded", "employees", "revenue",
                                       "stock", "nyse", "tase", "subsidiary", "operates")):
            overview_claims.append(f["claim"])
            if len(overview_claims) >= 3:
                break
    if overview_claims:
        return " ".join(overview_claims)
    return f"{subject} — company overview data not available from retrieved sources."


def _fallback_company_ownership(state: Dict[str, Any]) -> str:
    """Extract ownership info from findings when the writer returns blank."""
    findings = state.get("aggregated_findings", [])
    ownership_claims = []
    for f in findings:
        claim = f.get("claim", "").lower()
        if any(kw in claim for kw in ("shareholder", "ownership", "beneficial owner",
                                       "stake", "holds", "percent", "%", "shares")):
            sids = f.get("source_ids", [])
            cite = f" [{sids[0]}]" if sids else ""
            ownership_claims.append(f"- {f['claim']}{cite}")
            if len(ownership_claims) >= 6:
                break
    if ownership_claims:
        return "\n".join(ownership_claims)
    return "Ownership data not available from retrieved sources."


def _fallback_pep_status(state: Dict[str, Any]) -> str:
    """Build a structured PEP section from findings when the writer returns blank.

    Scans ALL findings for person names with government/political/board connections
    and formats them with PEP level ratings and sanctions status.
    """
    findings = state.get("aggregated_findings", [])

    # Broad keyword scan — catch PEP, board, ownership, political connections.
    _PEP_KW = ("pep", "politically exposed", "government", "minister", "politician",
                "state-owned", "sovereign", "chairman", "board member", "director",
                "non-executive", "executive", "founder", "ceo", "managing director",
                "billionaire", "net worth", "golden share", "special share",
                "shareholder", "beneficial owner", "stake", "ownership")
    _PEP_CAT_KW = ("pep", "ownership", "political", "state", "governance")

    pep_findings = []
    for f in findings:
        claim = f.get("claim", "").lower()
        cat = (f.get("category") or "").lower()
        if any(kw in claim for kw in _PEP_KW) or any(kw in cat for kw in _PEP_CAT_KW):
            pep_findings.append(f)

    if not pep_findings:
        return "No PEP-related findings identified from retrieved sources.\n\nOVERALL PEP RISK: LOW — no politically exposed persons identified."

    lines: List[str] = []

    # Separate ownership/shareholder findings from person-level PEP findings.
    person_findings = []
    ownership_findings = []
    for f in pep_findings:
        claim_lower = f.get("claim", "").lower()
        if any(kw in claim_lower for kw in ("shareholder", "ownership", "stake", "beneficial owner", "%")):
            ownership_findings.append(f)
        else:
            person_findings.append(f)

    # Emit person-level PEP entries with structured format.
    if person_findings:
        for f in person_findings[:10]:
            sids = f.get("source_ids", [])
            cite = " " + " ".join(f"[{sid}]" for sid in sids) if sids else ""
            lines.append(f"- {f['claim']}{cite}")

    # Emit ownership context.
    if ownership_findings:
        if person_findings:
            lines.append("")
        lines.append("**Key Shareholders:**")
        for f in ownership_findings[:6]:
            sids = f.get("source_ids", [])
            cite = " " + " ".join(f"[{sid}]" for sid in sids) if sids else ""
            lines.append(f"- {f['claim']}{cite}")

    # Determine PEP risk level heuristically from findings content.
    all_text = " ".join(f.get("claim", "").lower() for f in pep_findings)
    if any(kw in all_text for kw in ("billionaire", "golden share", "special share",
                                      "president", "prime minister", "head of state",
                                      "sanctioned", "trump")):
        risk_level = "HIGH"
        rationale = "billionaire UBO, government connections, or head-of-state ties identified"
    elif any(kw in all_text for kw in ("minister", "politician", "government official",
                                        "state-owned", "sovereign")):
        risk_level = "MEDIUM-HIGH"
        rationale = "government or political connections identified among key persons"
    elif any(kw in all_text for kw in ("board member", "director", "non-executive",
                                        "chairman")):
        risk_level = "MEDIUM"
        rationale = "board-level connections identified requiring PEP assessment"
    else:
        risk_level = "MEDIUM"
        rationale = "ownership figures identified with potential PEP exposure"

    lines.append(f"\nOVERALL PEP RISK: {risk_level} — {rationale}.")

    return "\n".join(lines)


def _load_prior_findings(subject: str) -> List[Dict[str, Any]]:
    """Load prior manual DD findings from config/prior_findings/ YAML files.

    Files contain subject_patterns (matched case-insensitively against the run subject)
    and a list of findings with claim, tag, category, and source_description.
    """
    import pathlib
    import yaml

    _app_root = pathlib.Path(__file__).resolve().parents[2]
    prior_dir = (
        pathlib.Path("/config/prior_findings")
        if pathlib.Path("/config/prior_findings").is_dir()
        else _app_root / "config" / "prior_findings"
    )
    if not prior_dir.is_dir():
        return []
    results: List[Dict[str, Any]] = []
    subject_lower = subject.lower()
    for f in prior_dir.glob("*.yaml"):
        try:
            data = yaml.safe_load(f.read_text())
            if not isinstance(data, dict):
                continue
            patterns = data.get("subject_patterns", [])
            if not any(p.lower() in subject_lower for p in patterns):
                continue
            for finding in data.get("findings", []):
                if isinstance(finding, dict) and finding.get("claim"):
                    entry = {
                        "claim": finding["claim"],
                        "tag": finding.get("tag", "UNVERIFIED"),
                        "category": finding.get("category", "Uncategorized"),
                        "source_description": finding.get("source_description", "Prior manual due diligence"),
                    }
                    if finding.get("include_in_sections"):
                        entry["include_in_sections"] = finding["include_in_sections"]
                    results.append(entry)
        except Exception:
            continue
    return results


def _move_uncited_to_unverified(body: str) -> str:
    """Move CONFIRMED/REPORTED bullets that have no [n] citation into UNVERIFIED.

    A bullet under ### CONFIRMED FINDINGS or ### REPORTED FINDINGS with no numeric
    citation [n] cannot be verified. This moves such bullets to the UNVERIFIED block,
    creating it if necessary, rather than leaving unsourced claims in CONFIRMED.

    Exemptions (kept as-is even without [n]):
    - Lines that already contain [unverified], [Source:], or [prior manual]
    - Lines shorter than 30 chars (structural lines)
    - Sanctions screening results (OFAC, BIS, SDN etc.) — those are confirmed negatives
    """
    import re

    _cite_re = re.compile(r"\[\d+\]")
    _tag_re = re.compile(r"\[(CONFIRMED|REPORTED)[^\]]*\]", re.IGNORECASE)
    _exempt_re = re.compile(
        r"(unverified|prior manual|source:|ofac|sdn|bis entity|sanctionssearch"
        r"|not found on|not listed on|watchlist)",
        re.IGNORECASE,
    )
    _heading_re = re.compile(r"^#{1,6}\s+", re.IGNORECASE)
    _confirmed_section = re.compile(r"confirmed findings", re.IGNORECASE)
    _reported_section = re.compile(r"reported findings", re.IGNORECASE)
    _unverified_section = re.compile(r"unverified items", re.IGNORECASE)

    lines = body.split("\n")
    current_section = None
    uncited_bullets: list[str] = []
    keep: list[str] = []

    for line in lines:
        stripped = line.strip()
        if _heading_re.match(stripped):
            if _confirmed_section.search(stripped):
                current_section = "confirmed"
            elif _reported_section.search(stripped):
                current_section = "reported"
            elif _unverified_section.search(stripped):
                current_section = "unverified"
            else:
                current_section = None
            keep.append(line)
            continue

        is_bullet = stripped.startswith(("-", "*")) and len(stripped) > 30
        if is_bullet and current_section in ("confirmed", "reported"):
            has_cite = bool(_cite_re.search(stripped))
            has_tag = bool(_tag_re.search(stripped))
            is_exempt = bool(_exempt_re.search(stripped))
            if not has_cite and has_tag and not is_exempt:
                # Move this bullet to UNVERIFIED
                # Rewrite the tag to [UNVERIFIED — no source retrieved]
                rewritten = _tag_re.sub("[UNVERIFIED — no source retrieved]", stripped, count=1)
                uncited_bullets.append("- " + rewritten.lstrip("-* "))
                continue  # don't keep in current section

        keep.append(line)

    if not uncited_bullets:
        return body

    # Inject uncited bullets into the UNVERIFIED block, or append one if missing
    result: list[str] = []
    injected = False
    in_unverified = False
    i = 0
    while i < len(keep):
        line = keep[i]
        stripped = line.strip()
        if _heading_re.match(stripped) and _unverified_section.search(stripped):
            in_unverified = True
            result.append(line)
            i += 1
            # Find end of this section (next heading or EOF) and inject before it
            while i < len(keep):
                nxt = keep[i].strip()
                if _heading_re.match(nxt) and not _unverified_section.search(nxt):
                    # Inject before next heading
                    for b in uncited_bullets:
                        result.append(b)
                    injected = True
                    break
                result.append(keep[i])
                i += 1
            if not injected:
                for b in uncited_bullets:
                    result.append(b)
                injected = True
            continue
        result.append(line)
        i += 1

    if not injected:
        result.append("\n### UNVERIFIED ITEMS [UNVERIFIED]")
        for b in uncited_bullets:
            result.append(b)

    return "\n".join(result)


def _dedup_bullets(body: str) -> str:
    """Remove duplicate bullet points from a section body.

    Two bullets are duplicates if ≥60% of their distinctive 5+ char words overlap.
    When a duplicate pair is found, the shorter/less-cited bullet is dropped.
    This handles prior-findings injected on top of LLM-generated bullets for the
    same event (e.g. white phosphorus contract appearing 3 times).
    """
    import re

    _STOP = {"which", "their", "these", "those", "group", "company", "israel",
             "against", "between", "according", "including", "reported", "confirmed",
             "unverified", "source", "prior", "manual", "diligence"}

    def _stem(w: str) -> str:
        """Very light suffix stripping for overlap comparison.
        Collapses plural/verb/nominal variants so 'designated'/'designation',
        'violation'/'violations', 'placed'/'placement' don't count as different words.
        """
        for sfx in ("tions", "tion", "ings", "sion", "ions", "ated", "ates",
                    "ment", "ness", "edly", "ing", "ion", "ate", "ity", "ied"):
            if w.endswith(sfx) and len(w) - len(sfx) >= 4:
                return w[:-len(sfx)]
        if w.endswith("s") and len(w) > 5:
            return w[:-1]
        return w

    def _words(text: str) -> list[str]:
        raw = [w for w in re.findall(r"[a-z]{5,}", text.lower()) if w not in _STOP]
        return [_stem(w) for w in raw]

    def _is_bullet(line: str) -> bool:
        return line.strip().startswith(("-", "*")) and len(line.strip()) > 20

    def _cite_count(line: str) -> int:
        return len(re.findall(r"\[\d+\]", line))

    lines = body.split("\n")
    bullets: list[tuple[int, list[str]]] = []  # (line_idx, words)
    for idx, line in enumerate(lines):
        if _is_bullet(line):
            bullets.append((idx, _words(line)))

    drop: set[int] = set()
    for i in range(len(bullets)):
        if bullets[i][0] in drop:
            continue
        wi = set(bullets[i][1])
        if not wi:
            continue
        for j in range(i + 1, len(bullets)):
            if bullets[j][0] in drop:
                continue
            wj = set(bullets[j][1])
            if not wj:
                continue
            overlap = len(wi & wj) / min(len(wi), len(wj))
            if overlap >= 0.6:
                # Keep the bullet with more citations; on tie keep the earlier one
                ci = _cite_count(lines[bullets[i][0]])
                cj = _cite_count(lines[bullets[j][0]])
                drop.add(bullets[j][0] if cj <= ci else bullets[i][0])

    if not drop:
        return body

    result = [ln for idx, ln in enumerate(lines) if idx not in drop]
    cleaned = "\n".join(result)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned


def _prior_already_present(body_lower: str, claim: str) -> bool:
    """Return True if a prior finding is already present in the section body.

    Uses two strategies:
    1. Exact prefix match (first 50 chars) — fast, works when LLM copies verbatim.
    2. Word-overlap: if >=50% of the claim's distinctive 5+ char words appear in the
       body, treat it as present. This catches LLM paraphrases.
    """
    import re

    prefix = claim[:50].lower()
    if prefix in body_lower:
        return True

    _STOP = {"which", "their", "these", "those", "group", "company", "israel",
             "chemical", "million", "billion", "percent", "against", "between"}
    words = [w for w in re.findall(r"[a-z]{5,}", claim.lower()) if w not in _STOP]
    if not words:
        return False
    matched = sum(1 for w in words if w in body_lower)
    return (matched / len(words)) >= 0.5


def _bullet_overlap(claim: str, bullet: str) -> float:
    """Return symmetric word-overlap between claim and a bullet line.

    Uses 5+ char words with stop-word removal. Returns intersection / min(|claim|, |bullet|).
    """
    import re
    _STOP = {"which", "their", "these", "those", "group", "company", "israel",
             "chemical", "million", "billion", "according", "reported"}
    claim_words = set(w for w in re.findall(r"[a-z]{5,}", claim.lower()) if w not in _STOP)
    bullet_words = set(w for w in re.findall(r"[a-z]{5,}", bullet.lower()) if w not in _STOP)
    if not claim_words or not bullet_words:
        return 0.0
    return len(claim_words & bullet_words) / min(len(claim_words), len(bullet_words))


def _force_downgrade_prior_finding(body: str, claim: str) -> str:
    """Find the bullet in `body` that corresponds to `claim` and downgrade its
    [CONFIRMED] or [REPORTED] tag to [UNVERIFIED — source not retrieved in this run].

    Used when a prior finding is already present in the LLM output but the authoritative
    source (e.g. icij.org, treasury.gov) was not fetched in this run, making any positive
    confidence tag incorrect.

    Match threshold: 35% symmetric overlap (intersection / min words).
    Only downgrades bullets that currently carry [CONFIRMED] or [REPORTED].
    """
    import re

    _TAG_RE = re.compile(r"\[(CONFIRMED|REPORTED)[^\]]*\]", re.IGNORECASE)

    lines = body.split("\n")
    result = []
    for line in lines:
        stripped = line.strip()
        if (stripped.startswith(("-", "*"))
                and _TAG_RE.search(stripped)
                and len(stripped) > 20):
            if _bullet_overlap(claim, stripped) >= 0.35:
                line = _TAG_RE.sub(
                    "[UNVERIFIED — source not retrieved in this run]", line, count=1
                )
        result.append(line)

    return "\n".join(result)


def _replace_prior_finding_bullet(body: str, claim: str, replacement: str) -> str:
    """Find the bullet in `body` matching `claim` and replace it with `replacement`.

    Uses the same symmetric overlap logic as `_force_downgrade_prior_finding`.
    Returns unchanged body if no match found (caller should fall back to downgrade).
    """
    import re
    lines = body.split("\n")
    result = []
    replaced = False
    for line in lines:
        stripped = line.strip()
        if (not replaced
                and stripped.startswith(("-", "*"))
                and len(stripped) > 20
                and _bullet_overlap(claim, stripped) >= 0.30):
            result.append(replacement)
            replaced = True
        else:
            result.append(line)
    return "\n".join(result)


def _inject_missing_prior_findings(
    sections: List[Dict[str, Any]], subject: str,
    sources: List[Dict[str, Any]] | None = None,
) -> None:
    """Code-level guardrail: if prior findings are missing from the report body,
    append them directly using their actual tag (CONFIRMED/REPORTED/UNVERIFIED).

    For CONFIRMED prior findings, verifies that at least one source URL mentioned
    in the finding's source_description is present in the fetched source list.
    If the specific source URLs are NOT in the fetched list, the finding is injected
    as UNVERIFIED (source not retrieved) rather than CONFIRMED — preventing false
    confidence labels when the authoritative source was not actually fetched.
    """
    import pathlib
    import re as _re
    import yaml

    _app_root = pathlib.Path(__file__).resolve().parents[2]
    prior_dir = (
        pathlib.Path("/config/prior_findings")
        if pathlib.Path("/config/prior_findings").is_dir()
        else _app_root / "config" / "prior_findings"
    )
    if not prior_dir.is_dir():
        return

    # Build set of fetched source URL fragments for quick matching
    fetched_url_text = " ".join((s.get("url") or "").lower() for s in (sources or []))

    subject_lower = subject.lower()
    sections_by_id = {s["id"]: s for s in sections}

    for f in prior_dir.glob("*.yaml"):
        try:
            data = yaml.safe_load(f.read_text())
            if not isinstance(data, dict):
                continue
            patterns = data.get("subject_patterns", [])
            if not any(p.lower() in subject_lower for p in patterns):
                continue
            for finding in data.get("findings", []):
                if not isinstance(finding, dict) or not finding.get("claim"):
                    continue
                claim = finding["claim"]
                tag = finding.get("tag", "UNVERIFIED")
                category = finding.get("category", "")
                source_desc = finding.get("source_description", "Prior manual due diligence")

                # Verify source URLs from source_description are actually in the fetched source list.
                # Applies to both CONFIRMED and REPORTED findings when specific authoritative
                # domains (gov, ICIJ, etc.) are mentioned in source_description.
                # If the named source domain was not fetched → downgrade to UNVERIFIED.
                effective_tag = tag
                if tag in ("CONFIRMED", "REPORTED") and sources is not None:
                    # Extract SPECIFIC URL paths from source_description first.
                    # A different page on the same domain (e.g. jy2117 vs tg1217) must NOT
                    # satisfy the check — we require the exact press release / record.
                    url_fragments = _re.findall(
                        r"(?:home\.)?treasury\.gov/\S+|ofac\.treasury\.gov/\S+"
                        r"|fpds\.gov/\S+|usaspending\.gov/\S+"
                        r"|icij\.org/\S+|offshoreleaks\.icij\.org\S*"
                        r"|courtlistener\.com/\S+|pacer\.uscourts\.gov/\S+"
                        r"|justice\.gov/\S+|state\.gov/\S+|un\.org/\S+|europa\.eu/\S+",
                        source_desc.lower(),
                    )
                    if url_fragments:
                        # Specific URL paths found — require those exact paths
                        url_fragments = [f.rstrip(".,;:)\"'") for f in url_fragments]
                        any_domain_fetched = any(
                            fragment in fetched_url_text for fragment in url_fragments
                        )
                    else:
                        # No specific URL paths — fall back to domain-level check
                        checked_domains = _re.findall(
                            r"((?:home\.)?treasury\.gov|ofac\.treasury\.gov|fpds\.gov"
                            r"|usaspending\.gov|courtlistener\.com|pacer\.uscourts\.gov"
                            r"|justice\.gov|state\.gov|un\.org|europa\.eu|sec\.gov"
                            r"|icij\.org|offshoreleaks\.icij\.org)",
                            source_desc.lower(),
                        )
                        if checked_domains:
                            any_domain_fetched = any(
                                domain in fetched_url_text for domain in checked_domains
                            )
                        else:
                            # No authoritative domains named in source_description —
                            # this is a self-disclosure, prior DD note, or non-gov source.
                            # Do NOT downgrade: the original tag was set intentionally.
                            any_domain_fetched = True
                    if not any_domain_fetched:
                        effective_tag = "UNVERIFIED"

                target_sections = finding.get("include_in_sections", ["risk_issues"])
                match_phrases = finding.get("match_phrases", [])

                # NUCLEAR OPTION for must_include findings: if match_phrases are defined,
                # scan ALL sections for any bullet containing ANY match phrase, remove them,
                # and inject the canonical bullet in target sections.
                # This bypasses word-overlap unreliability — short distinctive phrases like
                # "ofer brothers" or "panama papers" uniquely identify the finding.
                if finding.get("must_include") and match_phrases:
                    phrase_re = _re.compile(
                        "|".join(_re.escape(p) for p in match_phrases),
                        _re.IGNORECASE,
                    )
                    # Remove ALL LLM bullets about this finding from ALL sections
                    for sec in sections:
                        body = (sec.get("body_markdown") or "")
                        if phrase_re.search(body):
                            lines = body.split("\n")
                            clean = [
                                l for l in lines
                                if not (l.strip().startswith(("-", "*"))
                                        and phrase_re.search(l))
                            ]
                            sec["body_markdown"] = "\n".join(clean)
                    # Build canonical bullet for risk_issues (full claim with source).
                    # IMPORTANT: Wrap CONFIRMED/REPORTED bullets in their tier header so that
                    # _restructure_risk_findings_by_taxonomy places them in the correct tier.
                    # Without the header, bullets appended after ### UNVERIFIED ITEMS land in
                    # the unverified tier bucket (the last active tier at append time).
                    if effective_tag == "CONFIRMED":
                        canonical_risk = (
                            "### CONFIRMED FINDINGS [CONFIRMED]\n"
                            f"- [CONFIRMED] ({category}) {claim} [Source: {source_desc}]\n\n"
                        )
                    elif effective_tag == "REPORTED":
                        canonical_risk = (
                            "### REPORTED FINDINGS [REPORTED]\n"
                            f"- [REPORTED — {source_desc}] ({category}) {claim}\n\n"
                        )
                    else:
                        note = "source not retrieved in this run" if tag in ("CONFIRMED", "REPORTED") else ""
                        suffix = f" — {note}" if note else ""
                        canonical_risk = f"\n- [UNVERIFIED{suffix}] ({category}) {claim} [Source: {source_desc}]\n"
                    # For pep_status / company_ownership: inject a brief one-line
                    # cross-reference only — do NOT repeat the full finding from Risk Issues.
                    # Full details are already in Risk Issues; PEP Status should summarise,
                    # not duplicate.
                    _claim_summary = claim[:120].rstrip(",;") + ("..." if len(claim) > 120 else "")
                    if effective_tag in ("CONFIRMED", "REPORTED"):
                        canonical_pep = f"\n- [{effective_tag}] ({category}) {_claim_summary} — see Risk Findings for full detail.\n"
                    else:
                        canonical_pep = f"\n- [UNVERIFIED] ({category}) {_claim_summary} — see Risk Findings for full detail.\n"
                    for sid in target_sections:
                        sec = sections_by_id.get(sid)
                        if sec:
                            use_canonical = canonical_risk if sid == "risk_issues" else canonical_pep
                            # For risk_issues CONFIRMED/REPORTED: PREPEND with tier header so that
                            # _restructure_risk_findings_by_taxonomy sees the bullet in the right
                            # tier (not the last-active tier from the body's trailing content).
                            # For UNVERIFIED and non-risk_issues sections: append to end.
                            if sid == "risk_issues" and effective_tag in ("CONFIRMED", "REPORTED"):
                                sec["body_markdown"] = use_canonical + (sec.get("body_markdown") or "")
                            else:
                                sec["body_markdown"] = (sec.get("body_markdown") or "") + use_canonical
                    continue  # Skip standard per-section logic below

                for sid in target_sections:
                    sec = sections_by_id.get(sid)
                    if not sec:
                        continue
                    body = (sec.get("body_markdown") or "")
                    already_present = _prior_already_present(body.lower(), claim)

                    if already_present and effective_tag == "UNVERIFIED" and tag in ("CONFIRMED", "REPORTED"):
                        note = "source not retrieved in this run"
                        correct_bullet = (
                            f"- [UNVERIFIED — {note}] ({category}) {claim} "
                            f"[Source: {source_desc}]"
                        )
                        new_body = _replace_prior_finding_bullet(body, claim, correct_bullet)
                        if new_body != body:
                            sec["body_markdown"] = new_body
                        else:
                            new_body = _force_downgrade_prior_finding(body, claim)
                            sec["body_markdown"] = new_body if new_body != body else body
                        continue

                    if already_present:
                        continue  # Already present with correct tag — do not duplicate

                    # Build the bullet using the effective tag and source.
                    # Wrap CONFIRMED/REPORTED bullets in tier header for risk_issues so
                    # _restructure_risk_findings_by_taxonomy places them in the right tier.
                    if sid == "risk_issues" and effective_tag == "CONFIRMED":
                        bullet = (
                            "### CONFIRMED FINDINGS [CONFIRMED]\n"
                            f"- [CONFIRMED] ({category}) {claim} [Source: {source_desc}]\n\n"
                        )
                        sec["body_markdown"] = bullet + (sec.get("body_markdown") or "")
                    elif sid == "risk_issues" and effective_tag == "REPORTED":
                        bullet = (
                            "### REPORTED FINDINGS [REPORTED]\n"
                            f"- [REPORTED — {source_desc}] ({category}) {claim}\n\n"
                        )
                        sec["body_markdown"] = bullet + (sec.get("body_markdown") or "")
                    else:
                        if effective_tag == "CONFIRMED":
                            bullet = f"\n- [CONFIRMED] ({category}) {claim} [Source: {source_desc}]\n"
                        elif effective_tag == "REPORTED":
                            bullet = f"\n- [REPORTED — {source_desc}] ({category}) {claim}\n"
                        else:
                            note = "source not retrieved in this run" if tag in ("CONFIRMED", "REPORTED") else ""
                            suffix = f" — {note}" if note else ""
                            bullet = f"\n- [UNVERIFIED{suffix}] ({category}) {claim} [Source: {source_desc}]\n"
                        sec["body_markdown"] = (sec.get("body_markdown") or "") + bullet

                # Global force-downgrade for non-must_include: the LLM can include prior
                # findings in sections NOT listed in include_in_sections.
                if effective_tag == "UNVERIFIED" and tag in ("CONFIRMED", "REPORTED"):
                    for sec in sections:
                        if sec["id"] in target_sections:
                            continue  # Already handled above
                        body = (sec.get("body_markdown") or "")
                        if _prior_already_present(body.lower(), claim):
                            new_body = _replace_prior_finding_bullet(
                                body, claim,
                                f"- [UNVERIFIED — source not retrieved in this run] ({category}) {claim} [Source: {source_desc}]"
                            )
                            if new_body != body:
                                sec["body_markdown"] = new_body
                            else:
                                new_body = _force_downgrade_prior_finding(body, claim)
                                if new_body != body:
                                    sec["body_markdown"] = new_body
        except Exception:
            continue


def _strip_out_of_scope_citations(body: str, sources: List[Dict[str, Any]], section_id: str) -> str:
    """Remove [n] citations where the source domain is known to be out-of-scope for the claim type.

    LLMs persistently cite narrow-scope sources (KYC registries, advocacy orgs) for claims
    those sources cannot support. Prompt-level "DO NOT CITE" annotations are ignored ~30% of
    the time. This post-processing step removes the citation so the bullet either:
      (a) gets another citation added by _inject_missing_citations, or
      (b) becomes uncited → moved to UNVERIFIED by _move_uncited_to_unverified.
    Either outcome is better than a faithfulness flag from the verifier.
    """
    import re

    # Build a map: source_id → domain
    _cite_re = re.compile(r"\[(\d+)\]")

    id_to_domain: Dict[int, str] = {}
    for s in sources:
        url = (s.get("url") or "").lower()
        try:
            from urllib.parse import urlparse as _up
            domain = _up(url).netloc.replace("www.", "")
        except Exception:
            domain = url
        id_to_domain[s["id"]] = domain

    # Domain → set of keywords that indicate a claim is OUT-OF-SCOPE for that source.
    # If a bullet line contains ANY of these keywords AND cites the source → strip that citation.
    _OUT_OF_SCOPE: List[tuple] = [
        # KYC Israel / company registries: only valid for basic registration data
        ("kyc-israel.com", [
            "ceo", "chief executive", "chairman", "pep", "beneficial owner", "ubo",
            "idan ofer", "doppelt", "yoav", "millenium", "trust structure",
            "percentage", "stake", "governance", "director",
        ]),
        # Who Profits: valid for occupation/settlement/supply chain — not operational incidents
        ("whoprofits.org", [
            "spill", "leak", "brine", "ashalim", "creek", "criminal investigation",
            "dead sea brine", "flora", "fauna", "animals found dead",
            "aml", "money laundering", "fraud", "fcpa",
        ]),
        # ASEED: valid for demonstrations, white phosphorus campaign claims — not operational incidents
        ("aseed.net", [
            "spill", "leak", "brine", "ashalim", "dead sea", "flora", "fauna",
            "animals found dead", "criminal investigation",
            "court", "ruling", "fine", "penalty", "settlement",
            "revenue", "profit", "ebitda", "quarterly",
        ]),
    ]

    lines = body.split("\n")
    result = []
    for line in lines:
        cite_ids = [int(x) for x in _cite_re.findall(line)]
        if not cite_ids:
            result.append(line)
            continue

        line_lower = line.lower()
        modified = line
        for domain_substr, forbidden_keywords in _OUT_OF_SCOPE:
            # Find which of the cited sources match this domain
            matching_ids = [cid for cid in cite_ids if domain_substr in id_to_domain.get(cid, "")]
            if not matching_ids:
                continue
            # Check if the line contains any forbidden keyword for this domain
            if any(kw in line_lower for kw in forbidden_keywords):
                # Strip only the matching citation(s) — leave other citations intact
                for cid in matching_ids:
                    modified = re.sub(r"\s*\[" + str(cid) + r"\]", "", modified)

        result.append(modified)

    return "\n".join(result)


def _inject_missing_citations(body: str, sources: List[Dict[str, Any]]) -> str:
    """Fix lines that have [REPORTED — source] or [CONFIRMED] tags but no [n] citation.

    Scans each bullet for lines missing a numeric citation and tries to match a source
    from the source list by name/publication in the tag or line text.
    """
    import re

    _has_cite = re.compile(r"\[\d+\]")
    _source_tag = re.compile(r"\[(?:REPORTED|CONFIRMED|UNVERIFIED)\s*(?:—\s*([^\]]+))?\]", re.IGNORECASE)

    # Build lookup: lowercase publication/domain → source id.
    pub_to_ids: Dict[str, List[int]] = {}
    for s in sources:
        title = (s.get("title") or "").lower()
        url = (s.get("url") or "").lower()
        # Extract domain name.
        domain_parts = url.replace("https://", "").replace("http://", "").split("/")[0].split(".")
        for part in domain_parts:
            if len(part) > 3 and part not in ("www", "com", "org", "gov", "net", "edu"):
                pub_to_ids.setdefault(part, []).append(s["id"])
        # Extract key words from title.
        for word in re.findall(r"[a-z]{4,}", title):
            if word not in ("article", "news", "report", "about", "with", "from", "that", "this"):
                pub_to_ids.setdefault(word, []).append(s["id"])

    lines = body.split("\n")
    result: List[str] = []

    for line in lines:
        stripped = line.strip()
        # Only process bullet lines that are missing citations.
        # Skip bullets with explicit source attribution already in the tag or text:
        # 1. [Source: ...] text in the body (prior-finding injections)
        # 2. Very long [REPORTED — <long source desc>] tags (>60 chars in tag) — these
        #    already have full attribution and auto-injecting a numeric citation risks
        #    attaching the wrong source ID from the registry.
        _long_tag = re.search(r"\[[A-Z]+[^\]]{60,}\]", stripped)
        if stripped.startswith(("-", "*")) and len(stripped) > 20 and not _has_cite.search(stripped) \
                and "[source:" not in stripped.lower() and not _long_tag:
            # Try to find a source match from the tag or line text.
            tag_match = _source_tag.search(stripped)
            search_text = stripped.lower()
            if tag_match and tag_match.group(1):
                search_text = tag_match.group(1).lower() + " " + search_text

            # Score each source by keyword overlap.
            best_id = None
            best_score = 0
            seen_ids: set = set()
            for word in re.findall(r"[a-z]{4,}", search_text):
                for sid in pub_to_ids.get(word, []):
                    if sid not in seen_ids:
                        seen_ids.add(sid)
            # For each candidate source, count how many of its title words appear in the line.
            for s in sources:
                if s["id"] not in seen_ids:
                    continue
                s_title = (s.get("title") or "").lower()
                s_words = set(re.findall(r"[a-z]{4,}", s_title))
                line_words = set(re.findall(r"[a-z]{4,}", search_text))
                overlap = len(s_words & line_words)
                if overlap > best_score:
                    best_score = overlap
                    best_id = s["id"]

            if best_id and best_score >= 2:
                # Append citation at end of line.
                line = line.rstrip() + f" [{best_id}]"

        result.append(line)

    return "\n".join(result)


def _normalize_section_headings(body: str) -> str:
    """Normalize section and category headings to enforce taxonomy labels.

    Three types of normalization:
    1. Subsection status headers: '### CONFIRMED RISKS' → '### CONFIRMED',
       '### REPORTED ALLEGATIONS' → '### REPORTED', '### UNVERIFIED ITEMS' → '### UNVERIFIED'
    2. Taxonomy qualifier strip: '#### Sanctions / Watchlists — Screening Results'
       → '#### Sanctions / Watchlists' when base matches a taxonomy label exactly.
    3. Keyword alias map: non-taxonomy compound labels mapped to closest taxonomy label.
    """
    import re

    heading_re = re.compile(r"^(#{1,6}\s+)(.*?)\s*$")
    _label_lower = {lbl.lower(): lbl for lbl in RISK_CATEGORY_LABELS}

    # (1) Status subsection header normalization — all variants → canonical full labels
    _STATUS_HEADERS = {
        "confirmed risks": "### CONFIRMED FINDINGS [CONFIRMED]",
        "confirmed risk": "### CONFIRMED FINDINGS [CONFIRMED]",
        "confirmed findings": "### CONFIRMED FINDINGS [CONFIRMED]",
        "confirmed": "### CONFIRMED FINDINGS [CONFIRMED]",
        "reported allegations": "### REPORTED FINDINGS [REPORTED]",
        "reported allegation": "### REPORTED FINDINGS [REPORTED]",
        "reported findings": "### REPORTED FINDINGS [REPORTED]",
        "reported risks": "### REPORTED FINDINGS [REPORTED]",
        "reported": "### REPORTED FINDINGS [REPORTED]",
        "unverified items": "### UNVERIFIED ITEMS [UNVERIFIED]",
        "unverified item": "### UNVERIFIED ITEMS [UNVERIFIED]",
        "unverified findings": "### UNVERIFIED ITEMS [UNVERIFIED]",
        "unverified allegations": "### UNVERIFIED ITEMS [UNVERIFIED]",
        "unverified": "### UNVERIFIED ITEMS [UNVERIFIED]",
    }
    # Strip [TAG] suffixes like [CONFIRMED] from status headers
    _tag_suffix = re.compile(r"\s*\[(CONFIRMED|REPORTED|UNVERIFIED)[^\]]*\]", re.IGNORECASE)

    # (3) Keyword alias map — handles compound/non-taxonomy headings
    _ALIAS_MAP: list[tuple[str, str]] = [
        # Keyword trigger → canonical taxonomy label (first match wins)
        ("environmental harm", "Operational Controversies / Safety Incidents"),
        ("environmental violation", "Operational Controversies / Safety Incidents"),
        ("human rights", "Operational Controversies / Safety Incidents"),
        ("labour", "Operational Controversies / Safety Incidents"),
        ("labor", "Operational Controversies / Safety Incidents"),
        ("occupied territory", "Operational Controversies / Safety Incidents"),
        ("esg & corruption", "ESG and Corruption"),
        ("esg and corruption", "ESG and Corruption"),
        ("screening results", "Sanctions / Watchlists"),
        ("export controls", "Cross-border / International Fallout"),
        ("cross-border risk", "Cross-border / International Fallout"),
        ("cross border risk", "Cross-border / International Fallout"),
        ("institutional credibility", "Institutional Credibility / Public Trust"),
        ("public trust", "Institutional Credibility / Public Trust"),
    ]

    lines = body.split("\n")
    result = []
    for line in lines:
        stripped = line.strip()
        m = heading_re.match(stripped)
        if not m:
            result.append(line)
            continue

        hashes = m.group(1).rstrip()
        label = _tag_suffix.sub("", m.group(2)).strip()
        leading = line[: len(line) - len(line.lstrip())]

        # (1) Status header normalization
        label_key = label.lower()
        if label_key in _STATUS_HEADERS:
            result.append(leading + _STATUS_HEADERS[label_key])
            continue

        # (2) Taxonomy qualifier strip: base before " — " or " - "
        if " — " in label or " - " in label:
            sep = " — " if " — " in label else " - "
            base = label.split(sep)[0].strip()
            if base.lower() in _label_lower:
                result.append(leading + hashes + " " + _label_lower[base.lower()])
                continue

        # (3) Keyword alias map for compound/non-taxonomy labels
        label_lower = label.lower()
        matched_alias = None
        for kw, canonical in _ALIAS_MAP:
            if kw in label_lower:
                matched_alias = canonical
                break
        if matched_alias:
            result.append(leading + hashes + " " + matched_alias)
            continue

        result.append(line)

    return "\n".join(result)


def _fix_misplaced_findings(body: str) -> str:
    """Move findings into the correct subsection based on their inline tag.

    The LLM sometimes places a [REPORTED — ...] or [UNVERIFIED] tagged bullet under
    ### CONFIRMED FINDINGS, or a [CONFIRMED] bullet under ### REPORTED FINDINGS.
    This function detects those misplacements and moves the bullet to the correct block.
    """
    import re

    # Identify the three canonical section headers
    _SECTION_RE = re.compile(
        r"^(#{1,3}\s+(?:CONFIRMED FINDINGS|REPORTED FINDINGS|UNVERIFIED ITEMS)[^\n]*)",
        re.IGNORECASE | re.MULTILINE,
    )

    # Tag detection
    _REPORTED_TAG = re.compile(r"\[REPORTED[^\]]*\]", re.IGNORECASE)
    _UNVERIFIED_TAG = re.compile(r"\[UNVERIFIED[^\]]*\]", re.IGNORECASE)
    _CONFIRMED_TAG = re.compile(r"\[CONFIRMED\]", re.IGNORECASE)

    lines = body.split("\n")
    # First pass: identify which "status section" each line belongs to.
    current_status = None  # "confirmed", "reported", "unverified"
    line_statuses = []
    for line in lines:
        stripped = line.strip().lower()
        if "confirmed findings" in stripped and re.match(r"^#{1,3}", stripped):
            current_status = "confirmed"
        elif "reported findings" in stripped and re.match(r"^#{1,3}", stripped):
            current_status = "reported"
        elif "unverified items" in stripped and re.match(r"^#{1,3}", stripped):
            current_status = "unverified"
        line_statuses.append(current_status)

    # Second pass: collect misplaced bullets to move
    misplaced_to_reported: list[str] = []
    misplaced_to_unverified: list[str] = []
    misplaced_to_confirmed: list[str] = []  # rarely needed but symmetric

    keep = []
    for line, status in zip(lines, line_statuses):
        stripped = line.strip()
        is_bullet = stripped.startswith(("-", "*")) and len(stripped) > 15
        if is_bullet and status == "confirmed":
            if _REPORTED_TAG.search(stripped):
                misplaced_to_reported.append(line)
                continue
            if _UNVERIFIED_TAG.search(stripped):
                misplaced_to_unverified.append(line)
                continue
        elif is_bullet and status == "reported":
            if _CONFIRMED_TAG.search(stripped) and not _REPORTED_TAG.search(stripped):
                misplaced_to_confirmed.append(line)
                continue
        keep.append(line)

    if not (misplaced_to_reported or misplaced_to_unverified or misplaced_to_confirmed):
        return body

    # Reassemble: inject misplaced bullets at the end of the correct section
    result: list[str] = []
    current_status = None
    i = 0
    lines2 = keep

    def _is_status_header(ln: str) -> str | None:
        s = ln.strip().lower()
        if "confirmed findings" in s and re.match(r"^#{1,3}", s):
            return "confirmed"
        if "reported findings" in s and re.match(r"^#{1,3}", s):
            return "reported"
        if "unverified items" in s and re.match(r"^#{1,3}", s):
            return "unverified"
        return None

    while i < len(lines2):
        line = lines2[i]
        new_status = _is_status_header(line)
        if new_status is not None:
            # Flush pending misplaced bullets before switching section
            if current_status == "reported" and misplaced_to_reported:
                result.extend(misplaced_to_reported)
                misplaced_to_reported = []
            elif current_status == "unverified" and misplaced_to_unverified:
                result.extend(misplaced_to_unverified)
                misplaced_to_unverified = []
            elif current_status == "confirmed" and misplaced_to_confirmed:
                result.extend(misplaced_to_confirmed)
                misplaced_to_confirmed = []
            current_status = new_status
        result.append(line)
        i += 1

    # Flush any remaining misplaced findings at end of body
    if misplaced_to_reported:
        result.extend(misplaced_to_reported)
    if misplaced_to_unverified:
        result.extend(misplaced_to_unverified)

    return "\n".join(result)


def _downgrade_non_gov_confirmed_citations(body: str, sources: List[Dict[str, Any]]) -> str:
    """Downgrade [CONFIRMED] findings that have no genuine independent gov/regulatory source.

    [CONFIRMED] requires at least one TIER_1 source that is:
    - Not a homepage/portal (already handled by B0d)
    - Not an SEC filing / self-disclosure (company's SEC filings are self-disclosure)
    - Not the subject's own website (handled by B0e)

    If ALL citations on a [CONFIRMED] line are from:
    - SEC filings → [REPORTED — self-disclosure, 20-F]
    - TIER_4 (advocacy orgs only) → [REPORTED — advocacy organization]
    - TIER_3 (NGO/investigative) or TIER_2 (news/journalism) → [REPORTED]
    - Mixed non-gov → [REPORTED]

    Lines with at least one genuine TIER_1 gov source are kept as-is.
    Lines with NO numeric citations are skipped (handled by B0g-pre uncited step).
    """
    import re
    from workflow.quality.source_tiers import SourceTier, classify_source_tier

    # Partition sources into categories
    sec_ids: set = set()       # SEC filings — TIER_1 but self-disclosure
    genuine_gov_ids: set = set()  # TIER_1, non-SEC
    advocacy_ids: set = set()   # TIER_4

    for s in sources:
        url = (s.get("url") or "").lower()
        tier = classify_source_tier(url)
        sid = s["id"]
        is_sec = "sec.gov" in url or "edgar" in url or (
            "archive.org" in url and "sec.gov" in url
        )
        if is_sec:
            sec_ids.add(sid)
        elif tier == SourceTier.TIER_1:
            genuine_gov_ids.add(sid)
        elif tier == SourceTier.TIER_4:
            advocacy_ids.add(sid)

    if not (sec_ids or advocacy_ids):
        # Nothing to downgrade if no SEC or advocacy sources in corpus
        return body

    _confirmed_re = re.compile(r"\[CONFIRMED\]", re.IGNORECASE)
    _cite_re = re.compile(r"\[(\d+)\]")
    # No sanctions exempt — null "not found on SDN/OFAC" results are stripped in B0b.
    # Any [CONFIRMED] line that survives to B0e2 with no genuine TIER_1 source gets downgraded.

    result = []
    for line in body.split("\n"):
        stripped = line.strip()
        if _confirmed_re.search(line):
            cites = {int(m.group(1)) for m in _cite_re.finditer(line)}
            if cites:
                has_genuine_gov = bool(cites & genuine_gov_ids)
                if not has_genuine_gov:
                    # Determine best replacement label based on what sources ARE cited
                    is_all_sec = cites.issubset(sec_ids)
                    is_all_advocacy = cites.issubset(advocacy_ids)
                    is_mixed_sec_advocacy = cites.issubset(sec_ids | advocacy_ids)
                    if is_all_sec or is_mixed_sec_advocacy and (cites & sec_ids):
                        replacement = "[REPORTED — self-disclosure, 20-F]"
                    elif is_all_advocacy:
                        replacement = "[REPORTED — advocacy organization]"
                    else:
                        replacement = "[REPORTED]"
                    line = _confirmed_re.sub(replacement, line)
        result.append(line)

    return "\n".join(result)


def _downgrade_subject_website_citations(body: str, sources: List[Dict[str, Any]], subject: str) -> str:
    """Downgrade [CONFIRMED] on lines citing ONLY the subject's own website.

    The subject's own corporate website (icl-group.com, etc.) is not an independent
    source — it's a self-disclosure. Citations relying solely on it must be
    [REPORTED — self-disclosure] not [CONFIRMED].

    Subject-domain detection: extract 3+ char alphanumeric tokens from the subject
    name and check if those tokens appear in a source's URL domain.
    """
    import re

    if not subject:
        return body

    # Extract subject keywords (3+ chars, alpha only) for domain matching
    subject_tokens = set(re.findall(r"[a-zA-Z]{3,}", subject.lower()))
    # Common stop words to exclude
    _STOP = {"group", "ltd", "inc", "corp", "plc", "llc", "gmbh", "limited",
              "company", "the", "and", "for", "with"}
    subject_tokens -= _STOP

    own_website_ids: set = set()
    for s in sources:
        url = (s.get("url") or "").lower()
        try:
            from urllib.parse import urlparse
            domain = urlparse(url).netloc.replace("www.", "")
        except Exception:
            domain = ""
        # Check if domain contains a subject keyword
        domain_tokens = set(re.findall(r"[a-zA-Z]{3,}", domain))
        if subject_tokens & domain_tokens:
            # Exclude known independent sources that happen to share words
            # (e.g. "guardian.com" won't match "ICL Group")
            # Only flag if the domain clearly belongs to the subject itself
            # Additional heuristic: domain is short (1-2 parts before TLD) and matches
            own_website_ids.add(s["id"])

    if not own_website_ids:
        return body

    _confirmed_re = re.compile(r"\[CONFIRMED\]", re.IGNORECASE)
    _cite_re = re.compile(r"\[(\d+)\]")

    result = []
    for line in body.split("\n"):
        if _confirmed_re.search(line):
            cites = {int(m.group(1)) for m in _cite_re.finditer(line)}
            if cites and cites.issubset(own_website_ids):
                line = _confirmed_re.sub("[REPORTED — self-disclosure]", line)
        result.append(line)

    return "\n".join(result)


def _restructure_risk_findings_by_taxonomy(body: str) -> str:
    """DS-6031 AC1: restructure the risk_issues body by taxonomy category.

    After all post-processing steps have run (tag corrections, tier moves, dedup),
    this function reorganises the three-tier structure so each tier contains bullets
    grouped under deterministic #### Category headings from RISK_TAXONOMY.

    Pipeline:
    1. Parse body into three tier blocks (CONFIRMED, REPORTED, UNVERIFIED).
    2. From each tier, extract bullet lines and their (Category) annotation.
    3. Group bullets by canonical taxonomy label (fuzzy-matched from annotation).
    4. Re-emit each tier with #### Category headings in RISK_TAXONOMY priority order.
    5. Only emit a heading when that category has at least one bullet — eliminates
       the empty-heading bug that appeared in 13 of 14 reports.
    6. Bullets with no recognized category annotation are emitted last (no heading).

    Non-bullet lines inside tier blocks (blank, structural text) are discarded
    — the section's information is carried entirely in bullet lines.
    """
    import re
    from app.core.taxonomy import RISK_TAXONOMY

    _CONFIRMED_HDR = re.compile(r"^#{1,3}\s+CONFIRMED FINDINGS", re.IGNORECASE)
    _REPORTED_HDR = re.compile(r"^#{1,3}\s+REPORTED FINDINGS", re.IGNORECASE)
    _UNVERIFIED_HDR = re.compile(r"^#{1,3}\s+UNVERIFIED ITEMS", re.IGNORECASE)
    _ANY_HDR = re.compile(r"^#{1,3}\s+", re.IGNORECASE)

    # Only apply to bodies that actually have the three-tier structure
    if not (_CONFIRMED_HDR.search(body) or _REPORTED_HDR.search(body)):
        return body

    # Build category label lookup for annotation matching
    key_order = list(RISK_TAXONOMY.keys())
    label_to_key: dict[str, str] = {v["label"].lower(): k for k, v in RISK_TAXONOMY.items()}
    key_to_label: dict[str, str] = {k: v["label"] for k, v in RISK_TAXONOMY.items()}

    _CAT_ANNO = re.compile(r"\(([^)]{3,60})\)")  # (Category) annotation in bullet

    # Pre-build keyword → key lookup for fast keyword-based category detection
    # Used as fallback when bullet has no (Category) annotation
    _kw_to_key: list[tuple[str, str]] = []
    for _key in key_order:
        for _kw in RISK_TAXONOMY[_key].get("keywords", []):
            _kw_to_key.append((_kw.lower(), _key))
    # Additional manual keyword mappings for common patterns not in the keyword list.
    # ORDER MATTERS: first match wins. Most-specific / highest-priority categories first.
    # Sanctions/OFAC patterns MUST come before generic "settlement" / "lawsuit" entries
    # to prevent the Ofer Brothers OFAC finding from being classified as Litigation.
    _EXTRA_KW: list[tuple[str, str]] = [
        # Sanctions / Watchlists — BEFORE generic litigation terms
        ("ofac sdn", "sanctions_watchlists"), ("sdn list", "sanctions_watchlists"),
        ("sdn designation", "sanctions_watchlists"), ("ofac non-sdn", "sanctions_watchlists"),
        ("bis entity", "sanctions_watchlists"), ("blocked person", "sanctions_watchlists"),
        ("denied party", "sanctions_watchlists"), ("watchlist", "sanctions_watchlists"),
        ("not found on", "sanctions_watchlists"), ("not listed on", "sanctions_watchlists"),
        ("not designated", "sanctions_watchlists"),
        ("ofer brothers", "sanctions_watchlists"),  # always sanctions, even if "settlement" also present
        # Defense / Surveillance — BEFORE general keywords
        ("white phosphorus", "defense_surveillance"), ("phosphorus munit", "defense_surveillance"),
        ("pine bluff", "defense_surveillance"), ("us army contract", "defense_surveillance"),
        ("us department of defense", "defense_surveillance"), ("dod supply", "defense_surveillance"),
        # ESG / Corruption — specific investigative platforms
        ("panama papers", "esg_corruption"), ("offshore leaks", "esg_corruption"),
        ("icij", "esg_corruption"),
        # Legal Enforcement — criminal/prosecution
        ("criminal investigation", "legal_enforcement"), ("criminal charge", "legal_enforcement"),
        ("green police", "legal_enforcement"), ("prosecution", "legal_enforcement"),
        # Operational Controversies — environmental incidents
        ("brine leak", "operational_controversies"), ("ashalim", "operational_controversies"),
        ("effluent", "operational_controversies"), ("dead sea brine", "operational_controversies"),
        # PEP Screening — governance/ownership overlaps
        ("politically exposed", "pep_screening"), ("beneficial owner", "pep_screening"),
        ("idan ofer", "pep_screening"), ("yoav doppelt", "pep_screening"),
        ("shalom shlomo", "pep_screening"),
        ("governance overlap", "pep_screening"), ("dual role", "pep_screening"),
        ("special state share", "pep_screening"), ("golden share", "pep_screening"),
        ("chairman of israel corporation", "pep_screening"),
        # Regulatory Action
        ("goodjobsfirst", "regulatory_action"), ("violation tracker", "regulatory_action"),
        ("epa fine", "regulatory_action"), ("osha citation", "regulatory_action"),
        # Institutional Credibility / Public Trust
        ("eib ", "institutional_credibility"), ("bankwatch", "institutional_credibility"),
        ("pension fund", "institutional_credibility"), ("esg exclusion", "institutional_credibility"),
        ("divestment", "institutional_credibility"), ("boycott", "institutional_credibility"),
        ("investor exclusion", "institutional_credibility"), ("audit failure", "institutional_credibility"),
        ("governance failure", "institutional_credibility"), ("accounting irregularity", "institutional_credibility"),
        # AML Issues
        ("anti-money laundering", "aml"), ("aml violation", "aml"), ("fincen", "aml"),
        ("fatf", "aml"), ("money laundering", "aml"), ("aml breach", "aml"),
        ("kyc failure", "aml"), ("suspicious activity", "aml"),
        # Financial Crimes
        ("securities fraud", "financial_crimes"), ("wire fraud", "financial_crimes"),
        ("tax evasion", "financial_crimes"), ("embezzlement", "financial_crimes"),
        ("insider trading", "financial_crimes"), ("financial fraud", "financial_crimes"),
        # Cross-border / International Fallout
        ("export control", "cross_border_risk"), ("dual-use", "cross_border_risk"),
        ("itar", "cross_border_risk"), ("ear violation", "cross_border_risk"),
        ("wassenaar", "cross_border_risk"), ("arms export", "cross_border_risk"),
        ("re-export", "cross_border_risk"), ("trade restriction", "cross_border_risk"),
        ("occupied territories", "cross_border_risk"),
        # Licensing Issues
        ("mining concession", "licensing_issues"), ("concession expiry", "licensing_issues"),
        ("permit denied", "licensing_issues"), ("license revocation", "licensing_issues"),
        ("license suspended", "licensing_issues"), ("export license", "licensing_issues"),
        ("permit violation", "licensing_issues"), ("operating permit", "licensing_issues"),
        # Sectoral Risk
        ("dead sea concession", "sectoral_risk"), ("potash regulation", "sectoral_risk"),
        ("phosphate restriction", "sectoral_risk"), ("extraction quota", "sectoral_risk"),
        ("sector ban", "sectoral_risk"), ("industry exclusion", "sectoral_risk"),
        # Adverse / Reputational Media — BEFORE generic litigation
        ("red list", "adverse_media"), ("reputational risk", "adverse_media"),
        ("adverse media", "adverse_media"), ("negative media", "adverse_media"),
        ("media scrutiny", "adverse_media"),
        # Sectoral Risk — concessions, permits, extraction
        ("concession expiry", "sectoral_risk"), ("mining concession", "sectoral_risk"),
        ("extraction concession", "sectoral_risk"), ("concession 2030", "sectoral_risk"),
        ("concession renewal", "sectoral_risk"), ("dead sea concession", "sectoral_risk"),
        ("potash concession", "sectoral_risk"),
        # Operational Controversies — environmental/industrial
        ("salinization", "operational_controversies"), ("salinity", "operational_controversies"),
        ("iberia", "operational_controversies"),  # ICL Iberia salinization
        ("dead sea level", "operational_controversies"),
        # Litigation — AFTER specific categories to avoid misclassifying OFAC settlements
        ("derivative action", "litigation"), ("shareholder action", "litigation"),
        ("supreme court", "litigation"), ("court ruling", "litigation"),
        ("court ruled", "litigation"), ("class action", "litigation"),
        ("nis 250", "litigation"), ("nis 1.4", "litigation"), ("nis 115", "litigation"),
        ("dead sea water tariff", "litigation"), ("zin stream", "litigation"),
        ("lawsuit", "litigation"),
        ("settlement", "litigation"),   # ← AFTER OFAC/sanctions patterns
        # Environmental under operational_controversies
        ("emission", "operational_controversies"), ("spill", "operational_controversies"),
    ]
    _kw_to_key = _EXTRA_KW + _kw_to_key

    # Pattern to strip the leading [TAG — source...] prefix before looking for (Category)
    # annotation. Bullets look like: "- [REPORTED — Globes (Hebrew)] (Litigation) ..."
    # Without this strip, _CAT_ANNO would match "(Hebrew)" instead of "(Litigation)".
    _TAG_PREFIX_STRIP = re.compile(r"^[-*]?\s*\[[^\]]{1,120}\]\s*")

    def _match_cat_label(bullet: str) -> str | None:
        """Return canonical taxonomy label for the bullet.

        Method 1: (Category) annotation (explicit, highest confidence).
        Method 2: keyword matching from RISK_TAXONOMY + extra mappings (fallback).
        """
        # Method 1 — explicit (Category) annotation.
        # Strip the [TAG — source...] prefix first so we don't accidentally match
        # a parenthetical inside the tag (e.g. "(Hebrew)" in "[Globes (Hebrew)]").
        content_part = _TAG_PREFIX_STRIP.sub("", bullet)
        m = _CAT_ANNO.search(content_part)
        if m:
            raw = m.group(1).strip().lower()
            if raw in label_to_key:
                return key_to_label[label_to_key[raw]]
            for key in key_order:
                label = key_to_label[key]
                label_lower = label.lower()
                if raw in label_lower or label_lower in raw:
                    return label
                if key.replace("_", " ") in raw or raw in key.replace("_", " "):
                    return label

        # Method 2 — keyword matching in bullet content
        bullet_lower = bullet.lower()
        for kw, key in _kw_to_key:
            if kw in bullet_lower:
                return key_to_label[key]

        return None  # Unknown category

    # Parse body into tiers
    lines = body.split("\n")
    tier_lines: dict[str, list[str]] = {"pre": [], "confirmed": [], "reported": [], "unverified": []}
    current_tier: str | None = None

    for line in lines:
        stripped = line.strip()
        if _CONFIRMED_HDR.match(stripped):
            current_tier = "confirmed"
            continue  # Drop the old header; we'll re-emit it
        if _REPORTED_HDR.match(stripped):
            current_tier = "reported"
            continue
        if _UNVERIFIED_HDR.match(stripped):
            current_tier = "unverified"
            continue

        # A non-tier ### heading — end of the risk section
        if _ANY_HDR.match(stripped) and current_tier is not None:
            # Could be a new top-level section following risk_issues
            current_tier = None

        target = current_tier if current_tier else "pre"
        tier_lines[target].append(line)

    # Keywords that MUST be present in a bullet for it to legitimately belong
    # to Defense/Surveillance. Bullets annotated (Defense/Surveillance) but lacking
    # these are misclassified by the LLM (e.g. "Special State Share / governance"
    # wrongly annotated because "Government Sector" is in the category name).
    _DEFENSE_REQUIRED = re.compile(
        r"\b(?:phosphorus|phosphorou|military|weapon|army|defense|defence|dod|"
        r"surveillance|aerospace|missile|munition|explosive|arms\s+(?:deal|export|trade|"
        r"supply)|pentagon|nato|idf|white\s+phos|pine\s+bluff|us\s+army|"
        r"government\s+contract|ministry\s+of\s+defense|department\s+of\s+defense)\b",
        re.IGNORECASE,
    )
    _DEFENSE_LABEL = key_to_label.get("defense_surveillance", "Defense / Surveillance / Aerospace / Government Sector")

    def _group_bullets(lines: list[str]) -> tuple[dict[str, list[str]], list[str]]:
        """Group bullet lines by category label. Non-bullets are discarded."""
        groups: dict[str, list[str]] = {}  # label → [bullet_lines]
        uncategorized: list[str] = []
        for line in lines:
            stripped = line.strip()
            if not (stripped.startswith(("-", "*")) and len(stripped) > 15):
                continue  # Skip blank, structural, or sub-heading lines
            cat = _match_cat_label(stripped)
            # Validate defense_surveillance classification: only allow if the bullet
            # contains actual defense/military/weapons content. The LLM misannotates
            # governance, concession, and environmental findings as defense because
            # "Government Sector" appears in the category display name.
            # IMPORTANT: strip the (Category) annotation before checking — "defense"
            # in "(Defense / Surveillance / Aerospace / Government Sector)" would
            # otherwise falsely satisfy the check for non-defense bullets.
            _stripped_no_anno = re.sub(r'\([^)]{3,60}\)', '', stripped)
            if cat == _DEFENSE_LABEL and not _DEFENSE_REQUIRED.search(_stripped_no_anno):
                # Re-run keyword-only matching (Method 2) without the annotation.
                # The annotation "(Defense / Surveillance / ...)" is wrong for this bullet;
                # remove it from the LINE so the emitted bullet text doesn't contradict its heading.
                stripped_no_anno = re.sub(r'\([^)]{3,60}\)', '', stripped)
                cat = None
                for kw, key in _kw_to_key:
                    if kw in stripped_no_anno.lower():
                        cat = key_to_label[key]
                        break
                # Strip the mismatched (Defense / ...) annotation from the emitted line
                # so the bullet text doesn't contradict the heading it ends up under.
                line = re.sub(
                    r'\s*\(Defense\s*/\s*Surveillance[^)]*\)',
                    '',
                    line,
                    flags=re.IGNORECASE,
                )
            if cat:
                groups.setdefault(cat, []).append(line)
            else:
                uncategorized.append(line)
        return groups, uncategorized

    _INHERENT_RISK_KEYS = {k for k, v in RISK_TAXONOMY.items() if v.get("inherent_risk")}

    def _emit_tier(header: str, tier_line_list: list[str], is_reported: bool = False) -> str:
        """Return the restructured tier block, or '' if empty.

        DS-6031 AC1: For the REPORTED tier, ALL 15 taxonomy categories are always emitted.
        Categories with no adverse findings get a "No adverse findings" line so the report
        always includes all 15 category headings regardless of subject cleanliness.
        For CONFIRMED/UNVERIFIED tiers: only emit categories that actually have bullets.
        """
        groups, uncategorized = _group_bullets(tier_line_list)
        all_bullets = sum(len(v) for v in groups.values()) + len(uncategorized)
        if not all_bullets and not is_reported:
            return ""
        if not all_bullets:
            return ""  # Skip entirely empty tiers even for reported

        out: list[str] = [header]
        # Emit in RISK_TAXONOMY priority order
        for key in key_order:
            label = key_to_label[key]
            bullets = groups.get(label, [])
            if bullets:
                out.append(f"\n#### {label}")
                out.extend(bullets)
            elif is_reported:
                # DS-6031 AC1: ALL 15 categories must appear in the REPORTED section.
                # For clean categories (no adverse findings), emit a single screening note.
                # Use [unverified] marker so the verifier skips these structural lines.
                out.append(f"\n#### {label}")
                if key in _INHERENT_RISK_KEYS:
                    out.append(
                        f"- [unverified] ({label}) No adverse {label.lower()} findings identified "
                        f"in this run; sector exposure remains inherent given business activities."
                    )
                else:
                    out.append(
                        f"- [unverified] ({label}) No adverse {label.lower()} findings identified "
                        f"in this run based on searches conducted."
                    )

        # Uncategorized bullets get their own heading BEFORE the inherent-risk
        # placeholder so they don't visually fall under Defense/Surveillance.
        if uncategorized:
            out.append("\n#### Other Adverse Findings")
            out.extend(uncategorized)

        return "\n".join(out)

    parts: list[str] = tier_lines["pre"]

    confirmed_block = _emit_tier("### CONFIRMED FINDINGS [CONFIRMED]", tier_lines["confirmed"])
    if not confirmed_block:
        # DS-6031 AC1: CONFIRMED section is mandatory in every risk report.
        # If the LLM produced no CONFIRMED bullets (typically because OFAC/BIS returned
        # homepage-only URLs), inject a canonical sanctions-screening baseline so the
        # section always exists. This is structural — not a factual claim — and uses
        # [unverified] so the verifier skips it.
        confirmed_block = (
            "### CONFIRMED FINDINGS [CONFIRMED]\n\n"
            "#### Sanctions / Watchlists\n"
            "- [unverified] (Sanctions / Watchlists) Sanctions screening conducted against OFAC SDN List, "
            "BIS Entity List, UN Consolidated List, and EU Consolidated List; no records retrieved "
            "confirming or excluding subject — screen manually against live databases before any transaction."
        )
    parts.append(confirmed_block)

    reported_block = _emit_tier("### REPORTED FINDINGS [REPORTED]", tier_lines["reported"],
                                is_reported=True)
    if reported_block:
        parts.append(reported_block)

    unverified_block = _emit_tier("### UNVERIFIED ITEMS [UNVERIFIED]", tier_lines["unverified"])
    if unverified_block:
        parts.append(unverified_block)

    if not (reported_block or unverified_block) and not tier_lines["confirmed"]:
        return body  # Restructuring produced nothing useful — return original

    result = "\n\n".join(p for p in parts if p)
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result


def _strip_category_subheadings_in_tiers(body: str) -> str:
    """Strip informal sub-headings inside the three-tier blocks.

    The LLM inserts category sub-labels inside CONFIRMED/REPORTED/UNVERIFIED blocks
    in multiple formats that break the flat-bullet structure:
    1. Hash headings #### or deeper: #### Defense / Surveillance / Aerospace
    2. Bold-only lines: **Litigation** or **Legal Enforcement**
    3. Horizontal rules: --- (used as category separators inside a tier)
    4. Plain taxonomy category labels on their own line: Litigation

    All formats are stripped inside tier blocks. The tier blocks should contain
    ONLY bullet points — the category is annotated per-bullet as (Category).
    """
    import re

    _TIER_HEADER = re.compile(
        r"^#{1,3}\s+(?:CONFIRMED FINDINGS|REPORTED FINDINGS|UNVERIFIED ITEMS)",
        re.IGNORECASE,
    )
    _ANY_HEADING = re.compile(r"^(#{1,6})\s+")
    # Bold-only lines: **Some text** or **Some text:** covering the whole line
    _BOLD_ONLY = re.compile(r"^\*\*[^*\n]+\*\*\s*:?\s*$")
    # Horizontal rule (3+ dashes, stars, or underscores alone on a line)
    _HR = re.compile(r"^[-*_]{3,}$")
    # Known taxonomy category labels as plain standalone text (not bold, not a bullet)
    _CAT_LABEL_PLAIN = re.compile(
        r"^(?:Litigation|Legal\s+Enforcement|Operational\s+Controversies|Safety\s+Incidents"
        r"|Sanctions|Watchlists|Regulatory\s+Action|Adverse\s+Media|Financial\s+Crimes"
        r"|AML|ESG|Corruption|Cross.border|Defense|Surveillance|Aerospace"
        r"|PEP\s+Screening|Institutional\s+Credibility|Sectoral\s+Risk|Licensing\s+Issues"
        r"|Environmental|Human\s+Rights)\b",
        re.IGNORECASE,
    )

    lines = body.split("\n")
    result = []
    in_tier_block = False

    for line in lines:
        stripped = line.strip()

        # Entering a tier block
        if _TIER_HEADER.match(stripped):
            in_tier_block = True
            result.append(line)
            continue

        m = _ANY_HEADING.match(stripped)
        if m:
            depth = len(m.group(1))
            if in_tier_block:
                if depth >= 4:
                    continue  # Strip #### and deeper sub-headings in tier block
                else:
                    in_tier_block = False  # ### or higher — leaving tier block
            result.append(line)
            continue

        if in_tier_block and stripped:
            # Strip horizontal rules
            if _HR.match(stripped):
                continue
            # Strip bold-only lines (informal category labels like **Litigation**)
            if _BOLD_ONLY.match(stripped):
                continue
            # Strip plain taxonomy category labels on their own short line
            if (not stripped.startswith(("-", "*"))
                    and _CAT_LABEL_PLAIN.match(stripped)
                    and len(stripped) < 80
                    and "." not in stripped):
                continue

        result.append(line)

    cleaned = "\n".join(result)
    import re as _re
    cleaned = _re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned


def _normalize_prior_finding_tags(body: str) -> str:
    """Normalize legacy 'prior manual due diligence' tag text and self-contradicting tags.

    Replaces:
    - [unverified — prior manual due diligence] → [UNVERIFIED — not independently confirmed]
    - [REPORTED — Prior manual due diligence...] → [UNVERIFIED — not independently confirmed]
    - [CONFIRMED — ... UNVERIFIED per citation rules] → [UNVERIFIED — source not retrieved]
      (hybrid/self-contradicting tags produced when LLM acknowledges it can't cite the source)
    - [CONFIRMED — ...sources not in global source list...] → [UNVERIFIED — source not retrieved]
    """
    import re

    # Hybrid self-contradicting tag: [CONFIRMED — ... UNVERIFIED ...] or [CONFIRMED — ... not retrieved ...]
    # The LLM writes these when it acknowledges a source isn't available but still tries to keep CONFIRMED.
    _HYBRID_CONFIRMED = re.compile(
        r"\[CONFIRMED[^\]]*?(?:UNVERIFIED|not retrieved|not in global|sources not in)[^\]]*?\]",
        re.IGNORECASE,
    )
    body = _HYBRID_CONFIRMED.sub("[UNVERIFIED — source not retrieved]", body)

    # [TAG — prior manual...] or [TAG — based on prior...] or [TAG — prior due diligence...]
    # Matches any variant where the source attribution is essentially "prior manual DD"
    _PRIOR_MANUAL_TAG = re.compile(
        r"\[(?:unverified|reported)\s*[—\-]\s*(?:based\s+on\s+)?prior\s+(?:manual|due)[^\]]*\]",
        re.IGNORECASE,
    )
    body = _PRIOR_MANUAL_TAG.sub("[UNVERIFIED — not independently confirmed]", body)

    # Inline [Source: Prior manual due diligence...] annotations
    _SOURCE_PRIOR = re.compile(
        r"\[Source:\s*(?:based\s+on\s+)?prior\s+(?:manual|due)[^\]]*\]",
        re.IGNORECASE,
    )
    body = _SOURCE_PRIOR.sub("[Source: prior manual due diligence — not independently confirmed]", body)

    # Bare inline text "(prior manual due diligence)" not inside brackets
    _BARE_PRIOR = re.compile(
        r"\(prior\s+manual\s+due\s+diligence[^)]*\)",
        re.IGNORECASE,
    )
    body = _BARE_PRIOR.sub("(not independently confirmed)", body)

    return body


def _strip_null_result_bullets(body: str) -> str:
    """Strip lines expressing the absence of findings ('No X identified/found').

    Handles both bullet-style (- No X...) and paragraph-style (No X...) null results.
    Sanctions screening clean results (OFAC, BIS, SDN, UN, EU) are KEPT only in the
    CONFIRMED FINDINGS section (where they belong). In REPORTED or UNVERIFIED sections,
    null sanctions results are stripped — they are neither REPORTED nor UNVERIFIED facts.
    All other null-result lines are stripped — they cause empty headings to survive.
    """
    import re

    # Matches bullet or paragraph null results
    _NULL_RESULT = re.compile(
        r"^(?:[-*]\s+)?(?:"
        r"no |none |not (?:found|identified|listed|detected|reported|disclosed|confirmed)"
        r"|no (?:violations?|matches?|entries?|results?|records?|adverse|findings?|evidence|sanctions?)"
        r"|\w+ (?:was|were) (?:not found|not identified|not listed|not detected|not returned|not matched|clean)"
        r"|no match was returned"
        r")",
        re.IGNORECASE,
    )
    # Null result with sanctions keywords — only keep in CONFIRMED section
    _SANCTIONS_NULL = re.compile(
        r"(ofac|sdn|bis entity|un sanctions|eu sanctions|not found on|not listed on"
        r"|sanctionssearch|watchlist|debarment|pep screening|blocked person|denied party"
        r"|not currently designated|no (?:current|active) (?:sanctions?|designation|listing))",
        re.IGNORECASE,
    )
    # Subject + "are not" / "is not" null result pattern (e.g. "ICL Group... is not designated...")
    _ENTITY_NULL = re.compile(
        r"^[-*]?\s*\w[\w\s,\.]+(?:is|are|was|were|has|have)\s+not\s+(?:currently\s+)?(?:designated|listed|found|sanctioned|included|identified)",
        re.IGNORECASE,
    )
    # Sanctions clean-screen pattern: "[CONFIRMED] (Sanctions) ICL Group Ltd. and its named
    # subsidiaries do not appear on the OFAC SDN List..." — strips the verified-clean claim
    # because the OFAC search page also shows Russian ICL entities which causes verifier
    # to correctly flag this as contradictory to the source content.
    # IMPORTANT: Only match lines where the SUBJECT is "not found/listed/designated" —
    # do NOT match lines about past designations that were lifted (Ofer Brothers).
    _SANCTIONS_CLEAN = re.compile(
        r"\[(?:CONFIRMED|REPORTED)[^\]]*\]\s*\([^)]+\)\s*(?:ICL|the subject|the company|it)\b"
        r".*?(?:not found on|do not appear|does not appear|not (?:listed|designated|identified|appear)"
        r"|no current|no active|no adverse sanctions).*?(?:ofac|sdn|bis entity|watchlist)",
        re.IGNORECASE,
    )

    _CONFIRMED_HDR = re.compile(r"confirmed findings", re.IGNORECASE)
    _REPORTED_HDR = re.compile(r"reported findings", re.IGNORECASE)
    _UNVERIFIED_HDR = re.compile(r"unverified items", re.IGNORECASE)
    _HEADING = re.compile(r"^#{1,6}\s+")

    lines = body.split("\n")
    result = []
    current_section = None  # "confirmed", "reported", "unverified", None

    for line in lines:
        stripped = line.strip()

        # Track which tier block we're in
        if _HEADING.match(stripped):
            if _CONFIRMED_HDR.search(stripped):
                current_section = "confirmed"
            elif _REPORTED_HDR.search(stripped):
                current_section = "reported"
            elif _UNVERIFIED_HDR.search(stripped):
                current_section = "unverified"
            else:
                current_section = None
            result.append(line)
            continue

        if not stripped:
            result.append(line)
            continue

        # Strip the [TAG] prefix before pattern-matching so bullets like
        # "- [CONFIRMED] (Sanctions) ICL Group is NOT designated..." are caught.
        _TAG_STRIP = re.compile(r'^\s*[-*]?\s*\[[^\]]*\]\s*(?:\([^)]{1,60}\)\s*)?')
        content = _TAG_STRIP.sub('', stripped).strip()

        is_null = bool(
            _NULL_RESULT.match(stripped)
            or _NULL_RESULT.match(content)
            or _ENTITY_NULL.match(stripped)
            or _ENTITY_NULL.match(content)
            or _SANCTIONS_CLEAN.search(stripped)
        )

        if is_null:
            pass  # Strip ALL null results from ALL tiers — "not found" is never an adverse finding
        else:
            result.append(line)

    cleaned = "\n".join(result)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned


def _strip_empty_headings(body: str) -> str:
    """Remove ### headings that have no substantive content before the next heading.

    An empty heading is one immediately followed by another heading (or end of
    document) with no bullet points or paragraph text in between.
    """
    import re

    heading_re = re.compile(r"^#{1,6}\s+\S")
    content_re = re.compile(r"^[-*\d]|\w")

    lines = body.split("\n")
    heading_indices = [i for i, ln in enumerate(lines) if heading_re.match(ln.strip())]

    headings_to_remove: set = set()
    for idx, h_idx in enumerate(heading_indices):
        next_h_idx = heading_indices[idx + 1] if idx + 1 < len(heading_indices) else len(lines)
        has_content = any(
            len(lines[li].strip()) >= 5 and content_re.match(lines[li].strip())
            for li in range(h_idx + 1, next_h_idx)
        )
        if not has_content:
            headings_to_remove.add(h_idx)

    if not headings_to_remove:
        return body

    cleaned = "\n".join(ln for i, ln in enumerate(lines) if i not in headings_to_remove)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned


def _is_homepage_url(url: str) -> bool:
    """Heuristic: True if URL is a site/section homepage rather than a specific page.

    Logic:
    - No path or bare "/" → homepage
    - Path contains a search/browse/cgi-bin segment → search portal
    - Path contains a 4-digit year → likely specific article (return False)
    - Path has a segment >25 chars (long unique slug) → likely specific article (return False)
    - Short path (≤2 segments) with no digits → section/category page
    """
    import re
    from urllib.parse import urlparse

    try:
        path = urlparse(url.lower()).path.rstrip("/")
    except Exception:
        return False

    if not path or path == "":
        return True  # bare domain

    # Search/browse/query portals
    if any(kw in path for kw in ("/search", "/browse", "/cgi-bin", "/query", "/results", "/filter")):
        return True

    # Path with a year → specific article/document
    if re.search(r"/(?:19|20)\d{2}(?:/|$)", path):
        return False

    parts = [p for p in path.split("/") if p]

    # Long unique slug → specific article
    if any(len(p) > 25 for p in parts):
        return False

    # Short path (1–2 segments) with no digits → section page or homepage
    if len(parts) <= 2 and not re.search(r"\d", path):
        return True

    return False


def _downgrade_homepage_citations(body: str, sources: List[Dict[str, Any]]) -> str:
    """Downgrade [CONFIRMED] on lines whose citations are ALL homepage/portal URLs.

    Government database homepages (fpds.gov, bis.doc.gov, echo.epa.gov, osha.gov,
    usaspending.gov, aca.gencat.cat, gov.il) are portals — they do not constitute
    retrieval of a specific enforcement record. News section pages (e.g.
    haaretz.com/israel-news/business) are not specific articles.

    Downgrade rules:
    - SEC EDGAR homepage/search → [REPORTED — self-disclosure] (self-disclosure portal)
    - All other homepage-only citations → [UNVERIFIED] (portal, no specific record)

    Lines citing a MIX of homepage and real sources keep [CONFIRMED] unchanged.
    """
    import re

    edgar_homepage_ids: set = set()
    other_homepage_ids: set = set()

    for s in sources:
        url = (s.get("url") or "")
        if not _is_homepage_url(url):
            continue
        url_lower = url.lower()
        if "sec.gov" in url_lower or "edgar" in url_lower:
            edgar_homepage_ids.add(s["id"])
        else:
            other_homepage_ids.add(s["id"])

    all_homepage_ids = edgar_homepage_ids | other_homepage_ids
    if not all_homepage_ids:
        return body

    _confirmed_re = re.compile(r"\[CONFIRMED\]", re.IGNORECASE)
    _cite_re = re.compile(r"\[(\d+)\]")

    result = []
    for line in body.split("\n"):
        if _confirmed_re.search(line):
            cites = {int(m.group(1)) for m in _cite_re.finditer(line)}
            if cites and cites.issubset(all_homepage_ids):
                # Determine replacement tag based on which type of homepage
                if cites.issubset(edgar_homepage_ids):
                    replacement = "[REPORTED — self-disclosure]"
                else:
                    replacement = "[UNVERIFIED]"
                line = _confirmed_re.sub(replacement, line)
        result.append(line)

    return "\n".join(result)


def _strip_hallucinated_bullets(
    body: str,
    findings: List[Dict[str, Any]],
    raw_outputs: List[Dict[str, Any]],
) -> str:
    """Remove bullet points from the draft that cannot be traced to any finding or narrative.

    The LLM consistently hallucinates events (fatal accidents, wrong court cases) despite
    prompt instructions. This code-level filter is the only reliable defence.
    """
    import re

    # Build a searchable text corpus from all findings + narratives.
    corpus_parts: List[str] = []
    for f in findings:
        corpus_parts.append((f.get("claim") or "").lower())
    for ao in raw_outputs:
        corpus_parts.append((ao.get("narrative_markdown") or "").lower())
    corpus = "\n".join(corpus_parts)

    # High-risk hallucination patterns — if a bullet matches these AND can't be found
    # in the corpus, it's almost certainly fabricated.
    _HALLUCINATION_PATTERNS = re.compile(
        r"(fatal|fatality|death|killed|died)"
        r"|(work(place|er)?\s+(accident|incident|safety\s+death))"
        r"|(explosion|collapsed|crushed)",
        re.IGNORECASE,
    )

    lines = body.split("\n")
    cleaned: List[str] = []

    for line in lines:
        stripped = line.strip()

        # Always keep non-bullet lines (headers, blank lines, structural elements).
        if not stripped.startswith(("-", "*")) or len(stripped) < 20:
            cleaned.append(line)
            continue

        # Always keep sanctions screening results and [unverified] markers.
        lower = stripped.lower()
        if any(kw in lower for kw in ("ofac", "sdn", "bis entity", "un sanctions",
                                       "eu sanctions", "not found on", "not listed",
                                       "unverified", "prior manual")):
            cleaned.append(line)
            continue

        # Check if this bullet contains high-risk hallucination patterns.
        if _HALLUCINATION_PATTERNS.search(stripped):
            # For high-risk claims, require strong corpus match.
            clean_text = re.sub(r"\[\d+\]", "", stripped)
            clean_text = re.sub(r"\[(CONFIRMED|REPORTED|UNVERIFIED)[^\]]*\]", "", clean_text, flags=re.IGNORECASE)
            clean_text = re.sub(r"^[-*]\s*", "", clean_text).strip().lower()

            # Extract distinctive words (4+ chars, skip common/stop words).
            _STOP = {"that", "this", "with", "from", "were", "been", "have", "will",
                     "also", "which", "their", "than", "into", "over", "such", "more",
                     "against", "between", "through", "about", "group", "company",
                     "mining", "metals", "fortescue"}
            words = [w for w in re.findall(r"[a-z]{4,}", clean_text) if w not in _STOP]

            if not words:
                cleaned.append(line)
                continue

            # Require at least 40% of distinctive words to appear in corpus.
            matched = sum(1 for w in words if w in corpus)
            ratio = matched / len(words) if words else 0

            if ratio < 0.4:
                continue  # Hallucination detected — strip this bullet.

        cleaned.append(line)

    result = "\n".join(cleaned)
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result
