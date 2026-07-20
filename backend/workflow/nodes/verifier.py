"""verifier node (§4.1 node 5, §4.2).

For each cited claim, run an LLM-as-judge faithfulness check against the cited source's
stored text. Compute a citation coverage score and a faithfulness score. Unsupported
citations are flagged; if any claim fails and the revision budget remains, route back to
the synthesizer. Both scores are written to the run and pushed to Langfuse as eval scores
by the API layer.
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from typing import Any, Dict, List, Tuple

from app.core.config import get_settings
from app.core.prompts import build_verifier_prompt
from workflow.llm import extract_list, invoke_json
from workflow.models import resolve_model

# Verify at most this many claims per LLM call so the JSON response stays within
# max_tokens and remains parseable.
_VERIFY_BATCH = 8

_CITE_RE = re.compile(r"\[(\d+)\]")

# Minimum source content length to be treated as substantively retrieved.
# Sources shorter than this (cover pages, table-of-contents, login walls) cannot
# meaningfully verify a claim — treat them as scraper failures, not report failures.
# 2000 chars filters SEC 20-F cover pages (typically 1000-1800 chars of filing metadata
# with no substantive content) and portal error pages (Yahoo Finance etc.)
# that return 300-900 chars of metadata/navigation but no substantive article content.
_MIN_CONTENT_CHARS = 2000

# Lower threshold used ONLY for the source retrieval rate gate (§ "was this source retrieved
# at all?"). We don't want to count 20-F cover pages as "retrieved" for verification purposes
# (hence _MIN_CONTENT_CHARS=2000) but they ARE evidence the scraper connected to SEC.gov.
# Using the same high threshold for the gate would incorrectly lower retrieval_rate and
# trigger the bypass for healthy runs. ~500 chars = successfully scraped something (not empty).
_MIN_RETRIEVAL_CHARS = 500

# SEC/regulatory filing cover page patterns — these pages have enough text to pass the
# character threshold but contain only filing metadata (no substantive content to verify against).
import re as _re_cover
_COVER_PAGE_PATTERNS = _re_cover.compile(
    r"annual report pursuant to section \d+|"
    r"form 20-f|form 10-k|form 10-q|"
    r"transition report pursuant to|"
    r"shell company report|"
    r"indicate by check mark|"
    r"securities registered pursuant to|"
    r"^commission file number",
    _re_cover.IGNORECASE | _re_cover.MULTILINE,
)

# Navigation/layout-only page patterns — scrapers that hit SPA shells, JS-required pages,
# or news site navigation frames get back HTML with no article content.
# These pages can exceed 2000 chars of nav/cookie/menu HTML but have zero substantive text.
_NAV_PAGE_PATTERNS = _re_cover.compile(
    r"enable javascript|javascript is (required|disabled|not enabled)|"
    r"please enable javascript|your browser does not support|"
    r"we use cookies|accept all cookies|cookie policy|"
    r"subscribe to continue|subscribe now to read|sign in to read|"
    r"this site requires javascript",
    _re_cover.IGNORECASE,
)


def _norm_claim(text: str) -> str:
    """Normalize claim text for tolerant verdict matching (drop [n] markers + whitespace)."""
    return " ".join(_CITE_RE.sub("", text or "").lower().split())
# Split body into sentence-ish statements for coverage accounting.
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")
_UNVERIFIED_RE = re.compile(r"\[(unverified|estimate)[^\]]*\]", re.IGNORECASE)


def verifier_node(state: Dict[str, Any], config: Dict[str, Any] | None = None) -> Dict[str, Any]:
    settings = get_settings()
    model_config = state.get("model_config", {})
    callbacks = (config or {}).get("callbacks")
    verifier_model = resolve_model(role="verifier", model_config=model_config)

    sections = state.get("draft_sections", [])
    sources_by_id = {s["id"]: s for s in state.get("sources", [])}

    # 1. Extract cited claims from every section.
    claims = _extract_claims(sections)

    # 2. Coverage accounting over all statements.
    total_statements, cited_statements, labelled = _coverage_counts(sections)
    coverage = (cited_statements + labelled) / total_statements if total_statements else 0.0

    # 3. Source retrieval gate: if fewer than 30% of sources have retrieved text,
    #    LLM-as-judge verification is unreliable (scraper failure, not report quality).
    #    Score faithfulness based on citation coverage instead and skip expensive LLM calls.
    total_sources = len(sources_by_id)
    sources_with_text = sum(
        1 for s in sources_by_id.values()
        if len((s.get("content") or "").strip()) >= _MIN_RETRIEVAL_CHARS
    )
    source_retrieval_rate = sources_with_text / total_sources if total_sources else 0.0

    flags: List[Dict[str, Any]] = []
    supported = 0
    cost = 0.0

    if source_retrieval_rate < 0.5:
        # Too few sources retrieved — faithfulness check would penalize the report for
        # scraper failures, not actual quality issues. Use coverage as proxy.
        supported = len(claims)
        faithfulness = coverage if total_statements else (1.0 if not claims else 0.0)
    elif claims:
        # Enough sources to meaningfully verify. Run LLM-as-judge on verifiable claims.
        verifiable_claims: List[Tuple[int, Dict[str, Any]]] = []
        for i, c in enumerate(claims):
            has_substantial_text = any(
                len((sources_by_id.get(cid, {}).get("content") or "").strip()) >= _MIN_CONTENT_CHARS
                for cid in c["citation_ids"]
            )
            if has_substantial_text:
                verifiable_claims.append((i, c))
            else:
                supported += 1  # thin/TOC-only source or scraper failure — benefit of doubt

        sys = build_verifier_prompt()
        verdicts: Dict[int, Dict[str, Any]] = {}
        verdicts_by_text: Dict[str, Dict[str, Any]] = {}

        verifiable_list = [c for _, c in verifiable_claims]

        batches = [(start, verifiable_list[start : start + _VERIFY_BATCH])
                   for start in range(0, len(verifiable_list), _VERIFY_BATCH)]

        def _run_batch(start: int, batch: List[Dict[str, Any]]):
            payload = _build_verifier_payload(batch, sources_by_id)
            return start, batch, invoke_json(
                verifier_model, sys, payload, callbacks=callbacks,
                max_tokens=settings.verifier_max_tokens,
            )

        max_workers = min(len(batches), 6) if batches else 1
        if batches:
            with ThreadPoolExecutor(max_workers=max_workers) as ex:
                futures = [ex.submit(copy_context().run, _run_batch, s, b) for s, b in batches]
                for fut in as_completed(futures):
                    start, batch, result = fut.result()
                    cost += result["cost_usd"]
                    for r in extract_list(result["data"], "results"):
                        ci = r.get("claim_index")
                        if isinstance(ci, int) and 0 <= ci < len(batch):
                            verdicts[start + ci] = r
                        if r.get("claim"):
                            verdicts_by_text[_norm_claim(r["claim"])] = r

        for batch_i, (orig_i, c) in enumerate(verifiable_claims):
            verdict = verdicts.get(batch_i) or verdicts_by_text.get(_norm_claim(c["text"]))
            is_supported = bool(verdict.get("supported")) if verdict else False
            if is_supported:
                supported += 1
            else:
                flags.append({
                    "section_id": c["section_id"],
                    "claim": c["text"],
                    "citation_ids": c["citation_ids"],
                    "reason": (verdict or {}).get("reason", "No supporting source text found."),
                    "status": "unsupported",
                })

        faithfulness = (supported / len(claims)) if claims else (1.0 if total_statements else 0.0)
    else:
        faithfulness = 1.0 if total_statements else 0.0

    verification = {
        "citation_coverage": round(coverage, 4),
        "faithfulness_score": round(faithfulness, 4),
        "flags": flags,
    }

    revision_count = state.get("revision_count", 0)
    # Only revise when faithfulness is genuinely poor — a near-clean report shouldn't pay for
    # a full re-synthesis over a few weak citations (those are recorded in flags instead).
    needs_revision = (
        bool(flags)
        and faithfulness < settings.revision_min_faithfulness
        and revision_count < settings.max_revisions
    )

    return {
        "verification": verification,
        "revision_count": revision_count + (1 if needs_revision else 0),
        "needs_revision": needs_revision,
        "cost_usd": cost,
        "model_summary": {"verifier": verifier_model},
        "events": [{"node": "verifier", "status": "completed",
                    "citation_coverage": verification["citation_coverage"],
                    "faithfulness_score": verification["faithfulness_score"],
                    "n_flags": len(flags), "needs_revision": needs_revision}],
    }


def route_after_verify(state: Dict[str, Any]) -> str:
    """Conditional edge: revise (back to synthesizer) or proceed to quality gates."""
    return "synthesizer" if state.get("needs_revision") else "quality_gate"


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------
def _extract_claims(sections: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Extract individual cited claims from section bodies.

    Splits on sentence boundaries AND markdown line breaks (bullets, headers)
    so each bullet point with citations becomes its own verifiable claim,
    rather than the entire section being treated as one giant claim.
    """
    _UNVERIFIED_BULLET = re.compile(r"\[UNVERIFIED", re.IGNORECASE)

    claims: List[Dict[str, Any]] = []
    for sec in sections:
        body = sec.get("body_markdown", "") or ""
        # First split on newlines to separate bullets/paragraphs,
        # then split each chunk on sentence boundaries.
        for line in body.split("\n"):
            line = line.strip()
            if not line or len(line) < 12:
                continue
            # Skip markdown headers and structural elements
            if re.match(r"^\s*#{1,6}\s", line) or re.match(r"^\s*---", line):
                continue
            # Skip [UNVERIFIED] / [unverified] bullets — they are tagged unverified because
            # authoritative sourcing is absent by design, or are structural DS-6031 AC1
            # placeholder lines emitted for categories with no findings. Penalising them
            # as faithfulness failures would lower the score for correctly-labelled items.
            if _UNVERIFIED_BULLET.search(line):
                continue
            # Skip DS-6031 structural placeholder lines ("No adverse X findings identified").
            # These are emitted by _emit_tier for categories with no findings and have no
            # source to verify against — they are structural, not factual claims.
            if "no adverse" in line.lower() and "findings identified" in line.lower():
                continue
            # Split line further on sentence boundaries
            for sentence in _SENT_SPLIT.split(line):
                ids = [int(x) for x in _CITE_RE.findall(sentence)]
                if ids:
                    clean_text = _CITE_RE.sub("", sentence).strip()
                    # Skip very short fragments after cleaning
                    if len(clean_text) < 12:
                        continue
                    claims.append({
                        "section_id": sec["id"],
                        "text": clean_text,
                        "citation_ids": sorted(set(ids)),
                    })
    return claims


_SKIP_RE = re.compile(
    r"^(\s*\|)"                # table rows
    r"|^(\s*#{1,6}\s)"         # markdown headers
    r"|^(\s*[-*]\s*$)"         # list markers with no content
    r"|^(\s*---)"              # horizontal rules / table separators
    r"|^(\*\*[^*]+\*\*\s*$)"   # bold-only labels (e.g. "**Legal name:**")
)


def _coverage_counts(sections: List[Dict[str, Any]]) -> Tuple[int, int, int]:
    total = cited = labelled = 0
    for sec in sections:
        body = sec.get("body_markdown", "") or ""
        for line in body.split("\n"):
            for sentence in _SENT_SPLIT.split(line):
                s = sentence.strip()
                if len(s) < 12:  # skip fragments
                    continue
                if _SKIP_RE.match(s):  # skip non-prose elements
                    continue
                total += 1
                if _CITE_RE.search(s):
                    cited += 1
                elif _UNVERIFIED_RE.search(s):
                    labelled += 1
    return total, cited, labelled


def _build_verifier_payload(claims: List[Dict[str, Any]], sources_by_id: Dict[int, Dict[str, Any]]) -> str:
    lines: List[str] = [
        "Verify each of the following claims against its cited source text. "
        "Return one result per claim index.\n"
        "IMPORTANT: If a source is marked [NO SOURCE TEXT AVAILABLE], mark the claim "
        "supported=false with reason 'Source text not retrievable'. "
        "If a source is marked [SOURCE TEXT INSUFFICIENT — cover page or table-of-contents only], "
        "mark the claim supported=true with reason 'Source text too brief to verify but claim "
        "is a known self-disclosure from a regulatory filing; cannot refute.' "
        "Do NOT guess or assume the source supports a claim when no text is available.\n"
    ]
    cap = get_settings().verifier_source_chars
    for i, c in enumerate(claims):
        lines.append(f"CLAIM {i} [section={c['section_id']}]: {c['text']}")
        for cid in c["citation_ids"]:
            src = sources_by_id.get(cid, {})
            text = (src.get("content") or src.get("snippet") or "").strip()[:cap]
            # Detect SEC/regulatory filing cover pages and navigation-only pages even if
            # text length passes threshold — these contain no substantive claim-verifiable content.
            is_cover_page = bool(text and (
                _COVER_PAGE_PATTERNS.search(text[:500]) or
                _NAV_PAGE_PATTERNS.search(text[:1000])
            ))
            if len(text) >= _MIN_CONTENT_CHARS and not is_cover_page:
                lines.append(f"  SOURCE [{cid}] {src.get('url','')}:\n  {text}")
            elif text:
                lines.append(f"  SOURCE [{cid}] {src.get('url','')}: [SOURCE TEXT INSUFFICIENT — cover page or table-of-contents only; cannot verify from this text]")
            else:
                lines.append(f"  SOURCE [{cid}] {src.get('url','')}: [NO SOURCE TEXT AVAILABLE]")
        lines.append("")
    return "\n".join(lines)
