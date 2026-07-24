"""research_agent node + fan-out dispatcher (§4.1 node 2).

`dispatch_research` returns a list of `Send` commands — one per research agent — so the
swarm runs in parallel. Each branch runs a tool-calling loop (search -> scrape -> extract)
up to max_iterations, then returns a narrative markdown block and a structured findings
list. Branches only append to reducer-merged channels (findings, raw_outputs, sources_raw).
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.types import Send

from app.core.prompts import build_research_prompt
from app.schemas.contracts import AgentSpec
from workflow.llm import _extract_json, _stringify, estimate_cost
from workflow.models import make_chat_model, resolve_model
from workflow.tools import ToolContext, get_tool_fns


# Compliance sources that must be queried by each adverse-research DOMAIN. The gate below
# forces up to 2 extra turns if a required tool was not attempted. This is keyed by domain,
# not by agent name, so it works for both template-mode (fixed names) and AI-tailored mode
# (dynamic names) as long as the agent has the correct domain tag.
REQUIRED_TOOLS_BY_DOMAIN = {
    "sanctions_legal": [
        "ofac_sdn_search", "ofac_nonsdn_search", "bis_entity_list_search",
        "un_sanctions_search", "eu_sanctions_search", "pacer_search",
    ],
    "adverse_conduct": [
        "fpds_search", "usaspending_search", "occrp_search", "who_profits_search",
    ],
    "adverse_media_esg": [
        "epa_echo_search", "osha_search", "violation_tracker_search",
    ],
    "pep_ownership_risk": [
        "ofac_sdn_search", "pacer_search", "who_profits_search",
    ],
    # New dedicated domains — DS-6031 AC1 fix for reliably missing categories
    "aml_financial_crimes": [
        "pacer_search", "ofac_sdn_search",
    ],
    "licensing_regulatory": [
        "bis_entity_list_search", "epa_echo_search", "osha_search", "violation_tracker_search",
    ],
}

# High-value URLs that should always be scraped for specific subject patterns.
# Keyed by lowercase substring that must appear in the subject name.
# When matched, these URLs are scrape_url'd at the start of the agent run
# (before the tool-calling loop) for the specified domains.
REQUIRED_URL_FETCHES: list[dict] = [
    {
        "subject_pattern": "icl",
        "domains": ["sanctions_legal", "pep_ownership_risk"],
        "urls": [
            "https://home.treasury.gov/news/press-releases/tg1217",
            "https://home.treasury.gov/news/press-releases/tg1596",
            "https://ofac.treasury.gov/recent-actions/20240223",
            "https://2009-2017.state.gov/r/pa/prs/ps/2011/05/164132.htm",
        ],
        "rationale": "Ofer Brothers OFAC designations (2011, 2012) and Russian ICL entities OFAC (2024) — primary government sources for sanctions findings",
    },
]


def dispatch_overview(state: Dict[str, Any]) -> List[Send]:
    """Phase 1: fan-out overview_ownership agents only so their entity discoveries can seed
    the adverse/sanctions agents in phase 2 via entity_extractor_node."""
    plan = state.get("plan", {})
    agents = plan.get("agents", [])
    sends: List[Send] = []
    for a in agents:
        if a.get("domain") == "overview_ownership":
            tools = a.get("suggested_tools", [])
            if any(t in tools for t in ("web_search", "scraper", "scrape_url")):
                sends.append(Send("overview_agent", {"agent_spec": a, **_branch_inputs(state)}))
    if sends:
        return sends
    # No overview agent in plan — skip directly to entity_extractor (which will dispatch adverse).
    return "entity_extractor"


def entity_extractor_node(state: Dict[str, Any], config: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """Collect all findings from the overview research phase and build a compact entity
    context string.  This is injected into every adverse/sanctions/pep agent's prompt so
    they chain-search for CIG Companies, Jeff Sheehan, etc. even when those names would
    not be discovered from the subject name alone."""
    overview_outputs = [
        ao for ao in (state.get("raw_outputs") or [])
        if ao.get("domain") == "overview_ownership"
    ]
    context_lines: List[str] = []
    for ao in overview_outputs:
        for f in (ao.get("findings") or []):
            claim = f.get("claim", "")
            if claim:
                context_lines.append(f"- {claim}")
    # Cap to avoid bloating the adverse agents' prompts.
    overview_context = "\n".join(context_lines[:40])
    return {
        "overview_context": overview_context,
        "events": [{"node": "entity_extractor", "status": "completed",
                    "n_entities": len(context_lines)}],
    }


def dispatch_adverse(state: Dict[str, Any]):
    """Phase 2: fan-out all non-overview agents, injecting entity context from overview."""
    from app.core.config import get_settings

    cap = get_settings().max_subagents
    plan = state.get("plan", {})
    agents = plan.get("agents", [])
    overview_context = state.get("overview_context", "")
    sends: List[Send] = []
    for a in agents:
        if a.get("domain") == "overview_ownership":
            continue  # already ran in phase 1
        tools = a.get("suggested_tools", [])
        if any(t in tools for t in ("web_search", "scraper", "scrape_url")):
            sends.append(Send("research_agent", {
                "agent_spec": a,
                "overview_context": overview_context,
                **_branch_inputs(state),
            }))
        if len(sends) >= cap:
            break
    # If no phase-2 agents (all plan agents are overview_ownership), fall through
    # to aggregator directly so the pipeline always completes.
    return sends if sends else "aggregator"


# Keep for backwards-compatibility (AI-tailored mode may call this directly).
def dispatch_research(state: Dict[str, Any]) -> List[Send]:
    """Legacy single-phase fan-out — superseded by dispatch_overview/dispatch_adverse."""
    from app.core.config import get_settings

    cap = get_settings().max_subagents
    plan = state.get("plan", {})
    agents = plan.get("agents", [])
    sends: List[Send] = []
    for a in agents:
        tools = a.get("suggested_tools", [])
        if any(t in tools for t in ("web_search", "scraper", "scrape_url")):
            sends.append(Send("research_agent", {"agent_spec": a, **_branch_inputs(state)}))
        if len(sends) >= cap:
            break
    return sends


def _branch_inputs(state: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "run_id": state.get("run_id", ""),   # needed so the branch can emit a live "running" event
        "subject": state["subject"],
        "subject_type": state["subject_type"],
        "model_config": state.get("model_config", {}),
        "uploaded_file_ids": state.get("uploaded_file_ids", []),
    }


def research_agent_node(state: Dict[str, Any], config: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """One parallel research branch. `state` here is the Send payload."""
    spec = AgentSpec(**state["agent_spec"])
    subject = state["subject"]
    subject_type = state["subject_type"]
    model_config = state.get("model_config", {})
    overview_context = state.get("overview_context", "")
    callbacks = (config or {}).get("callbacks")

    model_id = resolve_model(role="research", model_config=model_config, agent_model=spec.model)
    system_prompt = build_research_prompt(spec, subject, subject_type)

    # Emit a live "running" event the moment this agent starts (the node's own completed
    # event only surfaces when it finishes), so the UI shows it active immediately.
    run_id = state.get("run_id")
    if run_id:
        from app.core.events import publish_event

        publish_event(run_id, {"node": "research_agent", "agent": spec.name,
                               "status": "running", "model": model_id, "run_id": run_id})

    from app.core.config import get_settings

    ctx = ToolContext()
    tool_fns = get_tool_fns(spec.suggested_tools, ctx)
    llm = make_chat_model(model_id, temperature=0.0, max_tokens=get_settings().research_max_tokens)

    total_cost = 0.0
    transcript: List[Any] = [SystemMessage(content=system_prompt)]
    transcript.append(HumanMessage(content=_tool_instructions(subject, spec, overview_context)))

    # Pre-fetch required high-value URLs before the tool-calling loop.
    # These are known government/primary-source URLs that must be retrieved for specific
    # subject patterns — they can't be reliably discovered via web search alone.
    scrape_fn = tool_fns.get("scrape_url")
    if scrape_fn:
        subj_lower = subject.lower()
        for req in REQUIRED_URL_FETCHES:
            if (req["subject_pattern"] in subj_lower
                    and spec.domain in req["domains"]):
                for url in req["urls"]:
                    try:
                        obs = scrape_fn(url=url)
                        transcript.append(HumanMessage(
                            content=f"PRE-FETCHED SOURCE ({req['rationale']}):\n"
                                    f"URL: {url}\nTOOL_RESULT " + json.dumps(obs)[:8000]
                        ))
                    except Exception:
                        pass

    # Force-run DS-6031 category coverage searches before the tool-calling loop.
    # These are required web searches for risk taxonomy categories that agents consistently
    # skip when left to their own discretion (AML, financial crimes, cross-border, licensing,
    # ESG divestment). Executed in code — not as prompt instructions — so they cannot be ignored.
    web_search_fn = tool_fns.get("web_search")
    if web_search_fn:
        for cat_key, query_template in _DOMAIN_CATEGORY_COVERAGE.get(spec.domain, []):
            query = query_template.format(subject=subject)
            try:
                obs = web_search_fn(query=query)
                transcript.append(HumanMessage(
                    content=f"PRE-FETCHED CATEGORY SEARCH [{cat_key}] '{query}':\nTOOL_RESULT "
                            + json.dumps(obs)[:8000]
                ))
            except Exception:
                pass

    # Tool-calling loop: the model emits tool requests as JSON; we execute and feed back.
    # A single failed/timed-out LLM call must not kill the whole run — we tolerate a few
    # consecutive errors, then finalize with whatever findings were gathered so far.
    consecutive_errors = 0
    consecutive_json_errors = 0  # detect loop where model keeps producing non-JSON prose
    zero_findings_rejects = 0  # track how many times we pushed back on empty findings
    for _ in range(max(1, spec.max_iterations)):
        try:
            resp = llm.invoke(transcript, config={"callbacks": callbacks} if callbacks else None)
        except Exception as e:  # noqa: BLE001 — network/timeout/transient API errors
            consecutive_errors += 1
            if consecutive_errors >= 3:
                return _finalize(
                    spec, model_id,
                    {"narrative_markdown": f"_Research interrupted after repeated errors: {e}_", "findings": []},
                    ctx, total_cost,
                )
            continue
        consecutive_errors = 0
        text = resp.content if isinstance(resp.content, str) else _stringify(resp.content)
        usage = getattr(resp, "usage_metadata", None) or {}
        total_cost += estimate_cost(model_id, usage.get("input_tokens", 0), usage.get("output_tokens", 0))

        try:
            parsed = _extract_json(text)
            consecutive_json_errors = 0
        except ValueError:
            consecutive_json_errors += 1
            if consecutive_json_errors >= 4:
                # Model is stuck in a prose loop — break out to the auto-search fallback.
                break
            transcript.append(HumanMessage(content=(
                'You MUST respond with ONLY a JSON object — no prose, no explanation. '
                'Either a tool call: {"tool": "web_search", "args": {"query": "' + subject + ' regulatory enforcement"}} '
                'or your final answer: {"narrative_markdown": "...", "findings": [...]}. '
                'Do NOT write any sentences — ONLY JSON.'
            )))
            continue

        # Final answer? Accept only when ALL conditions are met:
        # (1) >=3 total tool calls, (2) at least 1 web_search was done (compliance-DB-only
        # calls are not sufficient — they return no results for clean subjects and must be
        # paired with actual web research), (3) findings are non-empty OR we've already
        # pushed back on empty findings twice (genuinely clean subject).
        if isinstance(parsed, dict) and ("narrative_markdown" in parsed or "findings" in parsed):
            raw_findings = parsed.get("findings", []) or []
            enough_calls = len(ctx.tool_calls) >= 3
            web_done = _web_call_count(ctx) >= 1

            if enough_calls and web_done and (raw_findings or zero_findings_rejects >= 2):
                return _finalize(spec, model_id, parsed, ctx, total_cost)
            elif not enough_calls:
                transcript.append(HumanMessage(content=(
                    f"You have only made {len(ctx.tool_calls)} tool call(s). This is not enough research. "
                    f"You MUST make at least 3 more searches before finalizing. Try different search "
                    f"queries — vary keywords, search for specific events, people, or regulatory actions. "
                    f"Do NOT return your final answer yet."
                )))
            elif not web_done:
                transcript.append(HumanMessage(content=(
                    f"You have called compliance databases but no web searches. "
                    f"Compliance databases returning no results does NOT mean there are no findings — "
                    f"you MUST also search the web for court cases, regulatory fines, enforcement "
                    f"actions, and controversies. Search now with: "
                    f"{{\"tool\": \"web_search\", \"args\": {{\"query\": \"{subject} lawsuit fine penalty "
                    f"regulatory enforcement 2023 2024 2025\"}}}}"
                )))
            else:
                # Has >=3 calls + web search but 0 findings — push to extract from results.
                zero_findings_rejects += 1
                if spec.domain == "overview_ownership":
                    transcript.append(HumanMessage(content=(
                        f"You returned 0 findings. For the overview/ownership domain, findings are NOT "
                        f"limited to adverse events — you MUST extract factual claims such as:\n"
                        f"- Full legal name, jurisdiction, stock listing, year founded\n"
                        f"- Key shareholders / beneficial owners with ownership percentages\n"
                        f"- Major subsidiaries and countries of operation\n"
                        f"- CEO/Chairman/board members names\n"
                        f"- Primary business lines and approximate revenue/employees\n"
                        f"Extract each fact as a separate finding with category 'institutional_credibility' "
                        f"or 'pep_screening' as appropriate. Do NOT return 0 findings — there are always "
                        f"factual claims to extract about {subject}."
                    )))
                else:
                    transcript.append(HumanMessage(content=(
                        f"You returned 0 findings, but your search results above contain relevant "
                        f"information. Review EVERY search result in this transcript carefully and extract "
                        f"specific factual claims with source URLs. Do NOT return 0 findings if any result "
                        f"mentions names, dates, monetary amounts, court rulings, or events about {subject}."
                    )))
            continue

        # Tool request?
        if isinstance(parsed, dict) and "tool" in parsed:
            tool_name = parsed.get("tool")
            args = parsed.get("args", {}) or {}
            fn = tool_fns.get(tool_name)
            if not fn:
                obs = {"error": f"unknown tool '{tool_name}'. Available: {list(tool_fns)}"}
            else:
                try:
                    obs = fn(**args)
                except TypeError:
                    # Allow positional single-arg convenience.
                    val = next(iter(args.values()), "")
                    obs = fn(val)
            transcript.append(HumanMessage(content="TOOL_RESULT " + json.dumps(obs)[:12000]))
            continue

        transcript.append(HumanMessage(content="Continue researching, then return the final JSON object."))

    # Completion gate: required compliance sources must be attempted before finalization.
    # If missing, give the agent up to 2 extra turns with explicit instructions.
    missing = _missing_required_tools(spec.domain, ctx)
    extra_turns = 0
    while missing and extra_turns < 2:
        extra_turns += 1
        prompt = (
            "REQUIRED SOURCE CHECK: before you finalize, you must query these mandated "
            "compliance databases that have not yet been attempted: " + ", ".join(missing) +
            ". Call each as a tool now, then return the final JSON object."
        )
        transcript.append(HumanMessage(content=prompt))
        try:
            resp = llm.invoke(transcript, config={"callbacks": callbacks} if callbacks else None)
        except Exception as e:  # noqa: BLE001
            consecutive_errors += 1
            if consecutive_errors >= 3:
                break
            continue
        consecutive_errors = 0
        text = resp.content if isinstance(resp.content, str) else _stringify(resp.content)
        usage = getattr(resp, "usage_metadata", None) or {}
        total_cost += estimate_cost(model_id, usage.get("input_tokens", 0), usage.get("output_tokens", 0))
        try:
            parsed = _extract_json(text)
        except ValueError:
            transcript.append(HumanMessage(content="Respond ONLY with JSON: either {\"tool\": ...} or the final {\"narrative_markdown\":..., \"findings\":...}."))
            continue
        if isinstance(parsed, dict) and ("narrative_markdown" in parsed or "findings" in parsed):
            # Only accept if we've done at least one web search — compliance tools alone are
            # not sufficient research (they return no results for legitimate companies).
            if _web_call_count(ctx) >= 1:
                return _finalize(spec, model_id, parsed, ctx, total_cost)
            # Otherwise fall through to keep looping / force web searches below.
        if isinstance(parsed, dict) and "tool" in parsed:
            tool_name = parsed.get("tool")
            args = parsed.get("args", {}) or {}
            fn = tool_fns.get(tool_name)
            if not fn:
                obs = {"error": f"unknown tool '{tool_name}'. Available: {list(tool_fns)}"}
            else:
                try:
                    obs = fn(**args)
                except TypeError:
                    val = next(iter(args.values()), "")
                    obs = fn(val)
            transcript.append(HumanMessage(content="TOOL_RESULT " + json.dumps(obs)[:12000]))
            missing = _missing_required_tools(spec.domain, ctx)
            continue
        transcript.append(HumanMessage(content="Continue querying the missing sources, then return the final JSON object."))
        missing = _missing_required_tools(spec.domain, ctx)

    # Minimum-research gate: if fewer than 3 tool calls OR no web search was done (e.g.
    # agent only called compliance DBs that returned nothing), force web searches in code
    # and give the LLM another pass to extract findings from them.
    if len(ctx.tool_calls) < 3 or _web_call_count(ctx) == 0:
        domain = spec.domain or ""
        if domain == "sanctions_legal":
            _default_queries = [
                f"{subject} lawsuit settlement fine penalty court ruling",
                f"{subject} sanctions enforcement investigation regulatory action",
                f"{subject} litigation criminal case judgment",
            ]
        elif domain == "adverse_conduct":
            _default_queries = [
                f"{subject} corruption bribery fraud investigation FCPA",
                f"{subject} human rights labor abuse scandal controversy",
                f"{subject} weapons military dual-use supply chain",
            ]
        elif domain == "adverse_media_esg":
            _default_queries = [
                f"{subject} environmental fine penalty pollution violation",
                f"{subject} adverse media controversy scandal investigation",
                f"{subject} workplace safety health death fatality",
            ]
        elif domain == "aml_financial_crimes":
            _default_queries = [
                f"{subject} AML anti-money laundering FinCEN FATF violation fine",
                f"{subject} DOJ criminal prosecution financial fraud money laundering",
                f"{subject} FCPA bribery corruption foreign corrupt practices act",
            ]
        elif domain == "licensing_regulatory":
            _default_queries = [
                f"{subject} license revocation permit denied export license suspended",
                f"{subject} SEC CFTC FTC enforcement action regulatory fine penalty",
                f"{subject} BIS entity list export control violation regulatory enforcement",
            ]
        else:
            _default_queries = [
                f"{subject} major shareholders ownership percentage",
                f"{subject} controversies scandal investigation",
                f"{subject} regulatory fine penalty enforcement",
            ]
        web_search_fn = tool_fns.get("web_search")
        if web_search_fn:
            for q in _default_queries:
                if len(ctx.tool_calls) >= 3 and _web_call_count(ctx) >= 1:
                    break
                try:
                    obs = web_search_fn(query=q)
                    transcript.append(HumanMessage(
                        content=f"AUTO-SEARCH for '{q}':\nTOOL_RESULT " + json.dumps(obs)[:12000]
                    ))
                except Exception:
                    pass

        # Give the LLM a turn to process the auto-search results and make more tool calls
        # (e.g. scrape relevant URLs found in search results).
        for _ in range(3):
            transcript.append(HumanMessage(content=(
                "I've run additional searches above. Review ALL search results carefully. "
                "If you see relevant URLs, scrape them with {\"tool\": \"scrape_url\", \"args\": {\"url\": \"...\"}}. "
                "Otherwise, return your final JSON with narrative_markdown and findings. "
                "You MUST extract findings from ALL search results above — do NOT return 0 findings "
                "if the search results contain relevant information about " + subject + "."
            )))
            try:
                resp = llm.invoke(transcript, config={"callbacks": callbacks} if callbacks else None)
            except Exception:
                break
            text = resp.content if isinstance(resp.content, str) else _stringify(resp.content)
            usage = getattr(resp, "usage_metadata", None) or {}
            total_cost += estimate_cost(model_id, usage.get("input_tokens", 0), usage.get("output_tokens", 0))
            try:
                parsed = _extract_json(text)
            except ValueError:
                continue
            if isinstance(parsed, dict) and "tool" in parsed:
                tool_name = parsed.get("tool")
                args = parsed.get("args", {}) or {}
                fn = tool_fns.get(tool_name)
                if fn:
                    try:
                        obs = fn(**args)
                    except TypeError:
                        val = next(iter(args.values()), "")
                        obs = fn(val)
                    transcript.append(HumanMessage(content="TOOL_RESULT " + json.dumps(obs)[:12000]))
                continue
            if isinstance(parsed, dict) and ("narrative_markdown" in parsed or "findings" in parsed):
                return _finalize(spec, model_id, parsed, ctx, total_cost)

    # Loop exhausted: ask for the final synthesis.
    transcript.append(HumanMessage(content=(
        "Return the final JSON object now with narrative_markdown and findings. "
        "Extract ALL relevant facts from the search results above into findings. "
        "Each finding needs: claim, source_urls, confidence, category. "
        "Do NOT return an empty findings list if search results contained information."
    )))
    resp = llm.invoke(transcript, config={"callbacks": callbacks} if callbacks else None)
    text = resp.content if isinstance(resp.content, str) else _stringify(resp.content)
    try:
        parsed = _extract_json(text)
    except ValueError:
        parsed = {"narrative_markdown": text, "findings": []}
    return _finalize(spec, model_id, parsed, ctx, total_cost)


import re as _re

# Patterns matching tool-call JSON and TOOL_RESULT blocks that the model sometimes
# leaks into the narrative_markdown instead of keeping them out of the final output.
_TOOL_CALL_RE = _re.compile(
    r'^\s*\{["\s]*tool["\s]*:.*?\}\s*$',
    _re.MULTILINE,
)
_TOOL_RESULT_RE = _re.compile(
    r'TOOL_RESULT[:\s]+.*?(?=\n\n|\n\{|\Z)',
    _re.DOTALL,
)
_JSON_BLOCK_RE = _re.compile(
    r'```(?:json)?\s*\{["\s]*tool["\s]*:.*?```',
    _re.DOTALL,
)


def _clean_narrative(text: str) -> str:
    """Strip tool-call JSON and TOOL_RESULT blocks from the narrative markdown.

    The research agent sometimes includes its tool-calling transcript in the
    narrative_markdown field. This pollutes the raw report and PDF exports with
    unreadable JSON. We strip these patterns while preserving the actual prose.
    """
    text = _JSON_BLOCK_RE.sub("", text)
    text = _TOOL_RESULT_RE.sub("", text)
    text = _TOOL_CALL_RE.sub("", text)
    # Collapse runs of blank lines left by removals.
    text = _re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def _missing_required_tools(domain: str, ctx: ToolContext) -> List[str]:
    """Return the required tools for this domain that have not been recorded in tool_calls."""
    required = REQUIRED_TOOLS_BY_DOMAIN.get(domain, [])
    if not required:
        return []
    called = {c.get("tool") for c in ctx.tool_calls}
    return [r for r in required if r not in called]


def _web_call_count(ctx: ToolContext) -> int:
    """Count only web_search/scraper calls — compliance-DB calls don't count as web research."""
    web_tools = {"web_search", "scraper", "scrape_url"}
    return sum(1 for c in ctx.tool_calls if c.get("tool") in web_tools)


# Per-domain required search topics — DS-6031 category coverage enforcement.
# These categories are consistently missing from reports when agents focus only
# on their domain name. Agents must run at least one search per listed topic.
_DOMAIN_CATEGORY_COVERAGE: dict[str, list[tuple[str, str]]] = {
    # sanctions_legal: keep focused on core sanctions + legal enforcement to avoid iteration limit.
    # Cross-border / export control searches go here (border between sanctions and licensing).
    "sanctions_legal": [
        ("cross_border_risk", '{subject} "export control" "dual-use" ITAR EAR "secondary sanctions" "sanctioned counterparty"'),
        ("legal_enforcement", '{subject} DOJ "Department of Justice" criminal prosecution indictment court ruling judgment'),
    ],
    # New dedicated domain: AML Issues, Financial Crimes
    "aml_financial_crimes": [
        ("aml", '{subject} AML "anti-money laundering" FinCEN FATF "money laundering" violation fine'),
        ("financial_crimes", '{subject} "financial fraud" "money laundering" "securities fraud" "wire fraud" "embezzlement" FBI "financial crime"'),
        ("legal_enforcement", '{subject} DOJ "Department of Justice" FCPA "criminal prosecution" "criminal investigation" fine penalty settlement'),
        ("financial_crimes_2", '{subject} FinCEN "suspicious activity" "financial intelligence" "bank secrecy act" BSA penalty'),
    ],
    # New dedicated domain: Licensing Issues, Regulatory Action
    "licensing_regulatory": [
        ("licensing_issues", '{subject} "license revocation" "permit denied" "export license" "operating permit" "license suspended" BIS'),
        ("regulatory_action", '{subject} SEC CFTC FTC "enforcement action" "cease and desist" "consent order" "regulatory fine"'),
        ("cross_border_risk_2", '{subject} BIS "entity list" "export control" ITAR EAR "arms export" "re-export" "license required"'),
        ("licensing_issues_2", '{subject} "Good Jobs First" violation tracker penalty fine regulatory record'),
    ],
    "adverse_media_esg": [
        ("institutional_credibility", '{subject} "pension fund" divestment exclusion "ESG exclusion" "responsible investment" "investor divestment" boycott'),
        ("institutional_credibility_2", '{subject} "governance failure" "audit failure" "accounting irregularity" "director disqualification"'),
    ],
    "adverse_conduct": [
        ("sectoral_risk", '{subject} "mining concession" "extraction permit" "industry restriction" "sector regulation" "concession expiry" "permit renewal"'),
        ("defense_surveillance", '{subject} "military contract" "weapons supply" "defense contract" "arms" "dual-use" "military products"'),
    ],
}


def _tool_instructions(subject: str, spec: AgentSpec, overview_context: str = "") -> str:
    required = REQUIRED_TOOLS_BY_DOMAIN.get(spec.domain, [])
    required_note = (
        f"\nREQUIRED: before finishing, you MUST call these compliance-source tools: {', '.join(required)}. "
        f"Use each tool with {{\"tool\": \"<tool_name>\", \"args\": {{\"name\": \"{subject}\"}}}}."
        if required else ""
    )

    # DS-6031 category coverage: each domain must search specific missing categories.
    category_coverage = _DOMAIN_CATEGORY_COVERAGE.get(spec.domain, [])
    category_note = ""
    if category_coverage:
        queries = "\n".join(
            f'  - web_search: "{q.format(subject=subject)}" → category: {cat.split("_")[0]}'
            for cat, q in category_coverage
        )
        category_note = (
            f"\n\nDS-6031 CATEGORY COVERAGE — you MUST run these additional searches to cover "
            f"risk categories that are consistently absent from reports:\n{queries}\n"
            f"Assign findings from these searches to the correct taxonomy category key "
            f"(aml, financial_crimes, cross_border_risk, licensing_issues, "
            f"institutional_credibility, sectoral_risk)."
        )

    # Chain-search rule — every agent must follow up on any new entity it discovers.
    chain_search_note = (
        "\nCHAIN-SEARCH RULE: whenever you discover a new person name, company name, or related "
        "entity, IMMEDIATELY run a follow-up search before moving on: "
        "'{name} lawsuit litigation court case', '{name} regulatory fine penalty', "
        "'{name} fraud corruption scandal'. Do NOT skip any lead."
    )
    # Entity context injected from the overview phase — adverse/sanctions/pep agents use this
    # to chain-search for connected persons and companies they wouldn't find from the subject
    # name alone (e.g. CIG Companies → CIG Companies Atlanta hotel litigation).
    # Overview-domain agents must extract factual background findings — the synthesizer
    # and entity_extractor both depend on findings[], not just narrative_markdown.
    overview_domain_note = ""
    if spec.domain == "overview_ownership":
        overview_domain_note = (
            "\n\nOVERVIEW DOMAIN — FINDINGS EXTRACTION RULE: You must populate the 'findings' "
            "list with factual claims (not just adverse events). Extract as separate findings:\n"
            "  • Full legal name, incorporation jurisdiction, stock exchange listing\n"
            "  • Key shareholders / beneficial owners with ownership percentages\n"
            "  • Major subsidiaries and countries/regions of operation\n"
            "  • Chairman, CEO, board directors — names and roles\n"
            "  • Primary business lines and approximate size (employees, revenue range)\n"
            "Use category 'pep_screening' for person-role findings, 'institutional_credibility' "
            "for corporate structure facts. A finding does NOT need to be adverse to be included. "
            "Empty findings is a FAILURE for this domain."
        )

    entity_note = ""
    if overview_context and spec.domain not in ("overview_ownership",):
        entity_note = (
            f"\n\nKEY ENTITIES FROM OVERVIEW RESEARCH — investigate ALL of these for adverse "
            f"information relevant to your domain:\n{overview_context}\n"
            f"For EVERY person or company mentioned above, run explicit follow-up searches:\n"
            f"  '{{name}} lawsuit litigation court ruling'\n"
            f"  '{{name}} regulatory fine penalty enforcement action'\n"
            f"  '{{name}} fraud corruption scandal controversy'\n"
            f"Do NOT assume a clean record — search each entity individually."
        )
    return (
        f"Research subject: {subject}\n"
        f"To use a tool, respond with ONLY JSON: {{\"tool\": \"web_search\", \"args\": {{\"query\": \"...\"}}}} "
        f"or {{\"tool\": \"scrape_url\", \"args\": {{\"url\": \"...\"}}}}, or use one of the "
        f"dedicated compliance-source tools assigned to you.\n"
        f"Run MULTIPLE searches from different angles and scrape the most relevant pages to gather "
        f"primary-source detail (exact figures, dates, names, filings, quotes). You have up to "
        f"{spec.max_iterations} tool cycles. You MUST use at least 4 different tool calls "
        f"(web searches with different queries, compliance database checks, scraping key pages) "
        f"before returning your final answer. Do NOT return your final answer after only 1-2 searches — "
        f"you will miss critical findings.{required_note}{category_note}{chain_search_note}{overview_domain_note}{entity_note}\n"
        f"When done, respond with ONLY the final JSON object containing 'narrative_markdown' and 'findings'.\n"
        f"Make 'narrative_markdown' a thorough, well-structured account with ALL specifics you found "
        f"(use markdown tables for structured data); do not summarize away detail. Record a source URL "
        f"for every factual claim in 'findings'."
    )


def _extract_findings_from_sources(fetched_sources: list, agent_name: str) -> List[Dict[str, Any]]:
    """Last-resort fallback: extract minimal findings from raw search result snippets.

    Used when both narrative and findings are empty (agent failed to produce any output).
    Extracts title+snippet pairs from fetched sources as low-confidence findings so the
    aggregator has at least something to work with.
    """
    findings: List[Dict[str, Any]] = []
    for s in fetched_sources[:20]:
        title = (s.get("title") or "").strip()
        snippet = (s.get("snippet") or s.get("content") or "")[:300].strip()
        url = s.get("url", "")
        if title and len(title) > 10:
            claim = title
            if snippet and len(snippet) > 20:
                claim = f"{title}: {snippet}"
            findings.append({
                "agent": agent_name,
                "claim": claim[:500],
                "source_urls": [url] if url else [],
                "confidence": "low",
                "category": None,
            })
    return findings


def _extract_findings_from_narrative(narrative: str, agent_name: str, ctx: ToolContext) -> List[Dict[str, Any]]:
    """Fallback: parse structured findings from narrative when LLM returns empty findings[].

    Extracts bullet-point claims from the narrative_markdown and associates them with
    any source URLs fetched during the tool-calling session. This is the code-level
    safety net for the recurring 'great narrative, empty findings' failure mode.
    """
    import re

    findings: List[Dict[str, Any]] = []
    # Build URL lookup from fetched sources for citation matching.
    fetched_urls = [s.get("url", "") for s in ctx.fetched_sources if s.get("url")]

    # Extract all bullet points from the narrative.
    bullet_re = re.compile(r"^[-•*]\s+(.+)", re.MULTILINE)
    bullets = bullet_re.findall(narrative)

    # Also extract numbered list items.
    numbered_re = re.compile(r"^\d+[.)]\s+(.+)", re.MULTILINE)
    bullets += numbered_re.findall(narrative)

    def _add_finding(claim: str) -> None:
        claim = claim.strip().replace("\n", " ")
        if len(claim) < 25 or claim.startswith("#"):
            return
        best_url: List[str] = []
        if fetched_urls:
            claim_words = set(re.findall(r"[a-z]{4,}", claim.lower()))
            for url in fetched_urls[:20]:
                url_words = set(re.findall(r"[a-z]{4,}", url.lower()))
                if len(claim_words & url_words) >= 1:
                    best_url = [url]
                    break
        findings.append({
            "agent": agent_name,
            "claim": claim[:500],
            "source_urls": best_url,
            "confidence": "medium",
            "category": None,
        })

    for bullet in bullets[:30]:
        _add_finding(bullet)

    # If no bullets found, fall back to sentence-level extraction from paragraphs.
    if not findings:
        sentence_re = re.compile(r"(?<=[.!?])\s+")
        for para in narrative.split("\n\n"):
            para = para.strip()
            if para.startswith("#") or len(para) < 30:
                continue
            sentences = sentence_re.split(para)
            for sent in sentences:
                if len(sent) > 40:
                    _add_finding(sent)
            if len(findings) >= 20:
                break

    return findings


def _finalize(spec: AgentSpec, model_id: str, parsed: Any, ctx: ToolContext, cost: float) -> Dict[str, Any]:
    # The model sometimes returns a JSON array instead of the agreed object. Coerce so we
    # never crash with "'list' object has no attribute 'get'".
    if isinstance(parsed, list):
        # If it's a list of finding dicts, treat it as the findings; if it wraps the object,
        # take the first dict; otherwise empty.
        obj = next((x for x in parsed if isinstance(x, dict) and ("narrative_markdown" in x or "findings" in x)), None)
        parsed = obj if obj is not None else {"findings": [x for x in parsed if isinstance(x, dict)]}
    if not isinstance(parsed, dict):
        parsed = {}
    narrative = _clean_narrative(parsed.get("narrative_markdown", "") or "")
    raw_findings = parsed.get("findings", []) or []
    findings: List[Dict[str, Any]] = []
    for f in raw_findings:
        if not isinstance(f, dict):
            continue
        findings.append({
            "agent": spec.name,
            "claim": f.get("claim", ""),
            "source_urls": f.get("source_urls", []) or [],
            "confidence": f.get("confidence", "medium"),
            "category": f.get("category"),
        })

    # Fallback 1: if the LLM wrote a detailed narrative but returned empty findings[]
    # (common failure mode: model puts everything in narrative, nothing in findings),
    # extract structured findings from the narrative text directly.
    if not findings and narrative and len(narrative) > 200:
        findings = _extract_findings_from_narrative(narrative, spec.name, ctx)

    # Fallback 2: if narrative is also empty (agent produced nothing at all),
    # extract findings from the search result snippets stored in fetched sources.
    if not findings and not narrative:
        findings = _extract_findings_from_sources(ctx.fetched_sources, spec.name)

    agent_output = {
        "agent": spec.name,
        "role": spec.role,
        "domain": spec.domain,
        "model": model_id,
        "narrative_markdown": narrative,
        "findings": findings,         # carries source_urls; ids assigned in aggregator
        "tool_calls": ctx.tool_calls,
    }

    return {
        "raw_outputs": [agent_output],
        "findings": findings,
        "sources_raw": ctx.fetched_sources,
        "cost_usd": cost,
        "model_summary": {"research": model_id},
        "events": [{"node": "research_agent", "agent": spec.name, "status": "completed",
                    "model": model_id, "n_findings": len(findings),
                    "n_tool_calls": len(ctx.tool_calls)}],
    }
