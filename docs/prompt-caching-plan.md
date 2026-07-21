# Prompt Caching — What It Is, How It Works, and Where We Can Use It

**For:** Bhavesh / Sarthak  
**Date:** 2026-07-21  
**Status:** Plan only — NOT implemented yet

---

## 1. What Is Prompt Caching? (Simple Explanation)

Every time you call Claude, you send a "prompt" — the instructions that tell it what to do. In our case, these instructions can be thousands of words long.

**The problem:** Right now, every single time we call Claude, we re-send those entire instructions from scratch. Claude reads them, charges us for them, and then discards them after it replies.

**Prompt caching** lets us tell Anthropic: *"Save this part of the prompt on your servers for 5 minutes. The next time I send it, don't charge me full price — I already paid for it."*

Think of it like paying for a movie:
- **Without caching** = buying the same DVD 15 times every run
- **With caching** = buying it once, then watching it 14 more times for free

---

## 2. How Does It Work Technically?

You add a special flag called `cache_control` to your prompt:

```python
# BEFORE (how we send it now — full price every time):
SystemMessage(content="You are a compliance researcher... [1,292 tokens of instructions]")

# AFTER (with caching — first send costs slightly more, all repeats cost 90% less):
SystemMessage(content=[{
    "type": "text",
    "text": "You are a compliance researcher... [1,292 tokens of instructions]",
    "cache_control": {"type": "ephemeral"}   # ← this is the ONLY change
}])
```

Anthropic stores that block on their servers for **5 minutes**. Any call within 5 minutes that sends the same block hits the cache and costs **10% of normal price** instead of 100%.

### Pricing (Sonnet 4.6):
| Type | Price per 1M tokens |
|------|---------------------|
| Normal input (what we pay now) | $3.00 |
| Cache write (first time in 5 min) | $3.75 (+25%) |
| Cache read (all repeats) | $0.30 (−90%) |

The slightly higher write cost pays for itself after just **1 repeat read**.

---

## 3. Where Does Our Code Send Prompts Repeatedly?

Here is exactly what happens inside one KazMunayGas report run:

### Phase 1: Overview Agent (1 agent)
```
[START] System prompt sent (1,292 tokens) ← TURN 1
[TOOL]  Result added to conversation
[LLM]   System prompt sent AGAIN (1,292 tokens) ← TURN 2
[TOOL]  Result added
[LLM]   System prompt sent AGAIN (1,292 tokens) ← TURN 3
... repeats ~6 times for overview agent
```

### Phase 2: 6 Research Agents (run in parallel)
Each agent does the same: ~15 LLM calls × 1,292 tokens system prompt = **~19,380 tokens just for system prompt per agent**.

With 6 agents running simultaneously, that's **~116,280 tokens** of repeated system prompt in Phase 2 alone.

### Total picture per run:
```
Research agents:    7 agents × 15 turns × 1,292 tokens = 135,660 tokens
Synthesizer:        1 call   × 1 turn   × 2,982 tokens =   2,982 tokens
Verifier:           3 calls  × 1 turn   ×   386 tokens =   1,158 tokens
Planner:            1 call   × 1 turn   ×   867 tokens =     867 tokens
─────────────────────────────────────────────────────────────────────
TOTAL SYSTEM PROMPT TOKENS PER RUN:                      140,667 tokens
```

### Cost comparison:
```
WITHOUT caching:  140,667 tokens × $3.00/M = $0.42 per run
WITH caching:     ~9,047 tokens × $3.75/M (writes) + ~131,620 × $0.30/M (reads) = $0.08 per run
─────────────────────────────────────────────────────────────────────
SAVING: $0.34 per run (~80% reduction on the system-prompt portion)
```

This is about **10% of our total $3.30/run cost** — not transformative, but meaningful at scale.

---

## 4. Where Exactly in Our Codebase Do We Add It?

### Location 1: `backend/workflow/nodes/research.py` — Line 190
**This is the biggest win.**

The research agent runs a tool-calling loop. Every iteration calls `llm.invoke(transcript)`. The `transcript` always starts with `SystemMessage(content=system_prompt)`. That same system prompt gets sent 15 times per agent.

```python
# CURRENT CODE (line 190):
transcript: List[Any] = [SystemMessage(content=system_prompt)]

# WITH CACHING:
transcript: List[Any] = [SystemMessage(content=[{
    "type": "text",
    "text": system_prompt,
    "cache_control": {"type": "ephemeral"}
}])]
```

**Risk to report quality: ZERO.** The system prompt content doesn't change — only how it's delivered to the API.

---

### Location 2: `backend/workflow/llm.py` — Line 84 (`invoke_json` function)
Used by synthesizer, verifier, aggregator, and planner. Each calls `invoke_json()` with a `system_prompt` string.

```python
# CURRENT CODE (line 84):
messages = [SystemMessage(content=system_prompt), HumanMessage(content=user_content)]

# WITH CACHING:
messages = [
    SystemMessage(content=[{
        "type": "text",
        "text": system_prompt,
        "cache_control": {"type": "ephemeral"}
    }]),
    HumanMessage(content=user_content)
]
```

**Risk to report quality: ZERO.** Same content, different packaging.

---

### Location 3: `backend/workflow/models.py` — `make_chat_model()` 
*(Optional — enable via LangChain flag)*

LangChain's `ChatAnthropic` has a built-in `model_kwargs` that can enable automatic caching. This is less precise but zero-code:

```python
# CURRENT:
return ChatAnthropic(model=model_id, max_tokens=max_tokens, ...)

# WITH AUTO CACHING:
return ChatAnthropic(model=model_id, max_tokens=max_tokens, ..., 
                     model_kwargs={"betas": ["prompt-caching-2024-07-31"]})
```

However, automatic caching is less controlled — Anthropic decides what to cache. The manual approach (Locations 1 & 2) is more predictable.

---

## 5. What Would NOT Benefit from Caching

### The HumanMessages (tool results):
Every LLM turn, we append new tool results to the conversation:
```python
transcript.append(HumanMessage(content="TOOL_RESULT " + json.dumps(obs)))
```
These are **different every turn** — different search results, different scraped content. Caching doesn't help here. This is the majority of input tokens in a long research session.

### The synthesizer's aggregated findings:
The user content passed to synthesizer contains all the research findings (which differ per run). Can't be cached.

### The verifier's claim batches:
Each batch contains the actual claims from the report (different per run). Can't be cached.

---

## 6. Will This Affect Report Quality?

**No.** Here is why:

Prompt caching is **100% transparent to the model**. Claude processes cached content identically to non-cached content — the model sees the same bytes, the only difference is that Anthropic doesn't re-process them through the neural network from scratch (they resume from a saved intermediate state called a "KV cache").

The output Claude produces is deterministic on the same inputs regardless of whether the cache was hit.

There is one important rule: **the cached content must be identical** (same text, same position in the conversation). In our case, the system prompts are always generated from the same templates, so this is guaranteed.

---

## 7. The 5-Minute TTL Consideration

The cache expires after 5 minutes of not being accessed (refreshed on each access). For a single run, this is fine — our runs complete in 13–25 minutes but each individual agent only takes ~5 minutes. 

However, the cache is per-API-key (shared across all concurrent runs). So if two KMG reports are running simultaneously, they share the cache — even better savings.

---

## 8. Summary Table

| Location | File | Current Behaviour | With Caching | Risk |
|---|---|---|---|---|
| Research loop | `research.py:190` | Re-sends 1,292-token system prompt ~105 times/run | Sends once, reads cache 98 times | None |
| `invoke_json` | `llm.py:84` | Re-sends system prompt each call | Caches on first call | None |
| `make_chat_model` | `models.py:64` | No caching configured | Enable via flag | None |

**Estimated saving per run: ~$0.34 (10% of $3.30 total)**  
**At 100 runs/month: ~$34/month saved**  
**Implementation effort: ~30 minutes, 2 file changes**

---

## 9. Recommendation

Implement at **Locations 1 and 2 only** (research loop + `invoke_json`). These are 2 targeted, low-risk changes. Skip the `make_chat_model` auto-flag — it's less predictable.

The change is purely mechanical (wrapping a string in a JSON content block) and has **zero effect on report logic, quality, or agent behaviour**.

Ready to implement whenever you give the go-ahead.
