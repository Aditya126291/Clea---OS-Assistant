# Local `qwen3.5:4b` TaskPlanner Audit & Benchmark Report

**Branch:** `feat/antigravity-harness-and-hardening`  
**Hardware / Runtime:** RTX 3050 6 GB VRAM, Ollama `0.40.24` (`llamacpp` runner), `OLLAMA_CONTEXT_LENGTH=16384`  
**Local Model:** `qwen3.5:4b` (`d8b0f5e9760c`, 4.2B Q4_K_M + 333.5M CLIP vision projector, `3.4 GB` VRAM @ `100% GPU`, `16384` ctx, `reasoning_effort="none"`, `temperature=0.1`)

---

## 1. Executive Summary

Clea's `TaskPlanner` + `OpenAICompatProvider` stack is already well-adapted for local Ollama execution, keeping `qwen3.5:4b` comfortably at **`3.4 GB` / `100% GPU` / `16384` context** (zero CPU spill) with **`18.65%` peak context utilization** (`3,056 / 16,384` tokens) across multi-step desktop, browser, timer, and visual-escalation tasks.

During this audit we identified and fixed **7 concrete compatibility bugs and prompt/schema inefficiencies** in `src/clea/providers/openai_compat.py` and `src/clea/core/task_planner.py`—most notably a false-positive URL regex bug where web TLDs like `.com` (`https://www.youtube.com`) falsely attached 3 file/git tools on every browser goal, busting Ollama's KV-cache prefix and adding **+550 prompt tokens** per hop. After fixes, live local `qwen3.5:4b` evaluation achieved:

- **6/6 scenarios passed**, **10/10 (100.0%) valid tool calls**, **0 malformed JSON arguments**
- **Average hop latency:** `977.6 ms` (`p50 = 993.9 ms`, down **-19.4%** from `1,213.5 ms` pre-fix)
- **True streaming TTFT (text):** `689.8 ms` at **`47.7 tok/s`** decode throughput
- **Peak prompt tokens:** `3,056` (`18.65%` of `16,384` ctx; `13,328` tokens of headroom)
- **Cold-start load latency (unloaded VRAM -> 100% GPU):** `16.8 s` (validating the `45.0 s` local HTTP timeout)

---

## 2. Current Cloud vs. Local LLM Split

| Subsystem | File / Symbol | Default Backend (No Env Override) | Supports Local `openai_compat` Today? | Cloud Token Spend Pattern |
|---|---|---|---|---|
| **Text Chat Loop** | `src/clea/core/agent.py` (`AgentLoop`) via `src/clea/core/daemon.py` (`build_daemon`) | **Gemini** (`gemini-3.8-flash`) | Not by default (`build_daemon` always constructs `GeminiProvider()` unless injected) | **High:** Sends all 30 tool schemas (~5,491 est. tok) + 4,900-char system prompt (~1,225 est. tok) + memory on *every* chat turn, even for 1-step OS commands |
| **Multi-Step Desktop / MCP Planner** | `src/clea/core/task_planner.py` (`TaskPlanner`) via `src/clea/config.py` (`load_planner_config`) | **Gemini** unless `CLEA_PLANNER_PROVIDER=openai_compat` or `CLEA_PLANNER_BASE_URL` is set | **Yes** (`OpenAICompatProvider`, compact prompt + schema compaction + dynamic routing) | **$0** when `CLEA_PLANNER_BASE_URL=http://127.0.0.1:11434/v1` and `CLEA_PLANNER_REASONING_EFFORT=none` |
| **Voice Live Audio** | `src/clea/surfaces/voice/backends/gemini_live.py` (`GeminiLiveBackend`) | **Gemini Live** (`gemini-4-live`) | Cloud-only realtime audio; delegates multi-step tasks via `run_desktop_task` -> `TaskPlanner` | **Moderate:** 13 voice tool declarations (9,017 chars / ~2,254 est. tok) + live audio tokens |
| **Memory Consolidation** | `src/clea/memory/consolidation.py` (`ConsolidationManager`) via `resolve_consolidation_provider` | **Gemini** (inherits `agent.provider`) | **Yes** when `CLEA_CONSOLIDATION_USE_PLANNER=1` or `CLEA_CONSOLIDATION_PROVIDER=openai_compat` | **$0** once opted in; otherwise cloud JSON-schema call per session |
| **Working Memory & Tier 3 Fact Bank** | `src/clea/memory/working.py` (`WorkingMemoryManager`), `src/clea/memory/facts.py` (`FactBankReconciler`) | **Gemini** (shares `resolved_consolidation_provider`) | **Yes** (inherits consolidation provider + scaled `>= 45s` cold-load timeout) | **$0** when consolidation routes to Ollama |
| **Semantic Memory Embeddings** | `src/clea/memory/retrieval.py` (`_embed_via_gemini` / `_embed_via_ollama`) | **Gemini** (`embed_content`) | **Yes** when `CLEA_EMBEDDING_PROVIDER=ollama` + Ollama embed model (e.g. `nomic-embed-text`) | Small per-query/per-fact embedding calls if left on Gemini |
| **Tier 3b Visual Grounding** | `src/clea/tools/visual_grounding.py` (`GeminiVisionGrounderBackend`) | **Gemini** (`CLEA_VISION_GROUND_MODEL` / `gemini-3.8-flash`, `thinking_budget=0`) | Cloud-only today (`genai.Client` hardcoded) | Ephemeral 1-shot image + JSON `box_2d` call only when Tier 0–3a fail (icons/unlabeled canvas) |

---

## 3. Measured Prompt & Tool-Schema Token Overhead

Measured directly against Clea's full daemon tool registry (30 registered tools across `builtin`, `memory`, `file`, `timer`, `system_control`, `clipboard`, `windows_os`, `vision`) and verified against Ollama's exact `usage.prompt_tokens` counter:

### Surface-Level Fixed Overhead (Before Conversation History)

| Surface / Mode | System Prompt | Tools Exposed | Tool Schema JSON | Est. Fixed Tokens (~4 c/tok) | Live Ollama `prompt_tokens` (Turn 1) |
|---|---:|---:|---:|---:|---:|
| `AgentLoop` (Gemini Chat, all tools) | 4,900 c (~1,225 t) | 30 | 21,966 c (~5,491 t) | **~6,716 t** (+ memory) | N/A (Gemini) |
| `GeminiLiveBackend` (Voice) | Dynamic voice prompt | 13 (cap 14) | 9,017 c (~2,254 t) | **~2,254 t** (tools only) | N/A (Gemini Live) |
| `TaskPlanner` (Cloud / Full) | 2,584 c (~646 t) | 17 (+ <=12 MCP) | 13,647 c (~3,411 t) | **~4,057 t** | N/A (Gemini) |
| `TaskPlanner` Local — URL goal (**pre-fix**) | 1,516 c (~379 t) | 12 (false file match) | 9,077 c (~2,269 t) | ~2,648 t | **3,214 t** |
| `TaskPlanner` Local — URL / Desktop goal (**post-fix**) | 1,516 c (~379 t) | **9 core** | **6,987 c (~1,746 t)** | **~2,125 t** | **2,664 t** (-550 t / -17.1%) |
| `TaskPlanner` Local — Timer goal | 1,516 c (~379 t) | 11 | 7,956 c (~1,989 t) | ~2,368 t | **3,056 t** |
| `TaskPlanner` Local — File + Clipboard goal | 1,516 c (~379 t) | 15 | 10,531 c (~2,632 t) | ~3,011 t | — |

> **Tokenizer note:** Ollama's Qwen3.5 tool-call Jinja/renderer template adds ~500–550 wrapper tokens on top of raw UTF-8 `chars / 4` JSON estimates (`2,125` raw est. vs. `2,664` actual `prompt_tokens` on 9 core tools).

### Per-Tool Compacted Schema Breakdown (Local 9-Tool Core)

| Tool | Uncompacted JSON | Compacted JSON (Post-Fix) | Share of 9-Tool Core |
|---|---:|---:|---:|
| `ui_batch` | 1,504 c (376 t) | 1,342 c (335 t) | **19.2%** |
| `gui_action` | 1,498 c (374 t) | 1,336 c (334 t) | **19.1%** |
| `ui_act` | 851 c (212 t) | 809 c (202 t) | 11.6% |
| `locate_visual_target` | 853 c (213 t) | 759 c (189 t) | 10.9% |
| `ui_snapshot` | 731 c (182 t) | 652 c (163 t) | 9.3% |
| `system_control` | 929 c (232 t) | 633 c (158 t) | 9.1% |
| `manage_window` | 719 c (179 t) | 557 c (139 t) | 8.0% |
| `open_or_focus_app` | 557 c (139 t) | 508 c (127 t) | 7.3% |
| `open_url` | 614 c (153 t) | 399 c (99 t) | 5.7% |
| **Total (9 core tools)** | **8,256 c (2,064 t)** | **6,987 c (1,746 t)** | **100%** |

`ui_batch` + `gui_action` alone represent **38.3%** (`2,678 / 6,987` chars) of the entire local core tool schema payload because `ui_batch` embeds a nested 16-property item schema and `gui_action` exposes 10 parameters overlapping with `ui_act`.

---

## 4. Compatibility Audit & Fixes Applied

All changes were kept strictly minimal and backward-compatible across `src/clea/providers/openai_compat.py` and `src/clea/core/task_planner.py`:

### `src/clea/providers/openai_compat.py`
1. **Safe content-fallback tool-call recovery (`_extract_fallback_tool_calls_from_content`):** When `tools` are provided and Ollama's parser returns empty `message.tool_calls` while leaking raw tool calls into `message.content`, `OpenAICompatProvider` now safely recovers:
   - Qwen/Hermes `<tool_call>{"name": ..., "arguments": ...}</tool_call>` blocks
   - Qwen3.5 XML `<tool_call><function=NAME><parameter=KEY>VAL</parameter></function></tool_call>` blocks (with typed JSON coercion for booleans/numbers/arrays)
   - Whole-message bare or markdown-fenced JSON tool call objects/arrays (`name` + `arguments`/`parameters`)
   - **Strict allowlist guard:** Only tool names declared in the request's `tools` list are accepted; when `tools` is empty (e.g., structured JSON consolidation) or native `tool_calls` are present, fallback extraction never runs. Matched tool markup is stripped from `text_delta` so raw XML/JSON never leaks into spoken summaries.
2. **Expanded reasoning-tag stripping (`_strip_inline_think_blocks`):** Now strips `<think>`, `<thinking>`, and `<thought>` blocks (complete, orphan closing, and unclosed tags), and runs before argument JSON extraction so braces inside leaked reasoning blocks cannot corrupt JSON slicing.
3. **Hardened malformed-JSON argument parsing (`_parse_tool_call_arguments`):**
   - Added `json.JSONDecoder().raw_decode` balanced-prefix recovery for extra trailing braces (e.g., `{"ref": "b1", "action": "click"}}`), a common small-model typo.
   - **Fixed silent argument-drop bug:** Previously, Step 2 (`first_brace..last_brace`) silently truncated broken continuations like `'{"ref": "b1"}, "action": "click"'` to `{'ref': 'b1'}` instead of returning `_argument_parse_error`. Now any trailing remainder starting with `,` is rejected so `TaskPlanner` Guard 0 prompts a clean retry.
4. **Dangling parenthetical fix in `_shorten_prose`:** Eliminated ugly mid-abbreviation truncations like `"...key name for 'press' (e.g...."` by trimming unmatched trailing `(` fragments during schema compaction.
5. **Per-provider compacted tool-schema cache (`_get_openai_tools_cached`):** Mirrors `GeminiProvider._get_gemini_tools_cached` so multi-turn planner runs avoid re-compacting JSON schemas on every hop.

### `src/clea/core/task_planner.py`
6. **Fixed URL/web-TLD false positives in `_select_registry_allowlist_for_goal`:** Added `_URL_OR_DOMAIN_RE` stripping before `_FILE_EXT_OR_PATH_RE` so goals like `"Open https://www.youtube.com"` or `"Go to github.com"` no longer falsely attach `_FILE_TOOL_GROUP` (saving **550 prompt tokens** per URL hop and preserving Ollama's KV-cache prefix across desktop/browser tasks). Real local paths (`C:\Users\...\notes.txt`) and file extensions (`README.md`) still attach file tools normally.
7. **Preserved critical tool instructions under compact schema truncation + local ergonomics:**
   - Tightened sanitized `gui_action` and `locate_visual_target` descriptions in `_sanitize_tool_definition_for_planner` to fit inside the 150-char compact cap—preventing `click_at is forbidden` and `action='click'` from being chopped off! In live testing, preserving `action='click'` directly eliminated a wasted `ui_snapshot` hop in visual escalation (`4 steps -> 3 steps`, `-2.49 s`).
   - Added `_normalize_grounded_tool_args` to normalize `@b1` / ` e2 ` ref quirks emitted by local models into canonical `b1` / `e2` refs while still rejecting invalid refs.
   - Added actionable `hint` listing available tool names in `_execute_tool_call` when a local model hallucinates a disallowed tool name.
   - Added per-hop `task_planner_call` token-usage & latency `logger.info` telemetry in `_run_loop`.

---

## 5. Retry, Anti-Loop & Compaction Guards Audit

Clea's local planner guardrails are strong and verified by `tests/test_openai_compat_planner.py`, `tests/test_task_planner_split.py`, and `tests/test_planner_local_compat.py` (**62/62 passed**):

- **Guard 0 (Malformed JSON Args):** `_argument_parse_error` blocks handler execution (including inside parallel read-only prefetch) and feeds back `malformed_tool_call_arguments` so the model self-corrects without crashing.
- **Guard 1 (Strict Grounding):** Strips raw coordinate params (`x`, `y`, `click_at`) from `gui_action`/`ui_batch`, rejects ungrounded clicks and ungrounded `type_text`, and normalizes `@ref` quirks.
- **Guard 2 (Consecutive No-Op & Snapshot Spin Breakers):**
  - Blocks repeating failing/no-op `(tool, target)` after `max_consecutive_noops=2`.
  - Detects alternating `ui_act <-> ui_snapshot` unchanged-state cycles (even when `ui_act` returns `ok=True`), injecting `escalation_required: "locate_visual_target"` and aborting cleanly within `<= 5` steps instead of spinning to `max_steps=12`.
  - Allows legitimate `include_ocr: False -> True` upgrades with new elements while escalating on downgrades/duplicates (`Turn 2` escalate -> `Turn 3` soft-block -> `Turn 4` hard abort).
- **Context Compaction (`_compact_history_for_small_context` & snapshot superseding):**
  - Strips `elements_by_ref`, geometry/bounds, `href`, and redundant `placeholder == name` from `ui_snapshot` payloads; caps at 35 elements.
  - Supersedes older successful `ui_snapshot` payloads immediately while preserving failed `ok=False` snapshots and the latest live snapshot.
  - Protects all parallel tool outputs from the latest turn and folds oldest completed turn pairs into `[Completed earlier steps]` on `messages[0]` while keeping strict `assistant -> tool` `tool_call_id` pairing.
- **Timeout & Cold-Load Protection:** `OpenAICompatProvider` defaults to `timeout_s=45.0` (safely above the measured `16.8 s` cold-load latency on RTX 3050), and `build_daemon` propagates this timeout to `WorkingMemoryManager` and `FactBankReconciler`. Note: `ollama ps` showed `UNTIL: About a minute from now` (short unload TTL); setting `OLLAMA_KEEP_ALIVE=30m` eliminates recurring 16.8 s cold reloads during active desktop sessions.

---

## 6. Live Local Benchmark (`scripts/eval_local_planner.py`) & `ollama ps`

Executed via `uv run --no-sync python scripts/eval_local_planner.py` against local Ollama `http://127.0.0.1:11434/v1` with 100% mocked dry-run OS handlers (zero live desktop mutations, zero `%LOCALAPPDATA%\clea` or `.env` writes).

### Before vs. After Our Fixes (Same Machine & Model)

| Metric | Pre-Fix Run | Post-Fix Run | Change |
|---|---:|---:|---:|
| Scenarios Passed | 6 / 6 | **6 / 6** | 100% |
| Valid Tool-Call Rate | 11 / 11 (100.0%) | **10 / 10 (100.0%)** | 100% (1 fewer wasted hop) |
| Core URL Prompt Tools | 12 tools | **9 tools** | **-3 tools (-25.0%)** |
| Core URL Prompt Tokens | 3,214 tok | **2,664 tok** | **-550 tok (-17.1%)** |
| Avg Hop Latency | 1,213.5 ms (n=17) | **977.6 ms (n=16)** | **-235.9 ms (-19.4%)** |
| Median (p50) Hop Latency | 1,094.1 ms | **993.9 ms** | **-100.2 ms (-9.2%)** |
| Peak Prompt Tokens / 16K Ctx | 3,473 (21.2%) | **3,056 (18.65%)** | **-417 tok** |

### Streaming TTFT Probes (Post-Fix, Warm GPU)

| Probe | TTFT | Total Latency | Prompt Tokens | Completion Tokens | Decode Speed | Notes |
|---|---:|---:|---:|---:|---:|---|
| `text_stream` (no tools) | `689.8 ms` | `1,591.1 ms` | `466` | `43` | **`47.7 tok/s`** | True token-by-token SSE streaming |
| `tool_stream` (9 core tools) | `1,960.3 ms` | `1,982.8 ms` | `2,664` | `29` | `buffered` | Ollama buffers full `tool_calls` JSON before emitting 1 SSE chunk (`first_tool=open_url`) |
| Cold-load probe (unloaded VRAM) | `16,808.5 ms` | `16,828.4 ms` | `3,214` | `29` | `buffered` | One-time model load into 6 GB VRAM |

### Per-Scenario Results (Post-Fix)

| Scenario | Pass | Steps | Tools | Total Latency | Peak Prompt Tok | Comp Tok Sum | Valid TC | Tool Sequence |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| `direct_url_open` | PASS | 1 | 9 | 1,216.4 ms | 2,740 | 38 | 1/1 | `['open_url']` |
| `system_volume_control` | PASS | 1 | 9 | 1,694.3 ms | 2,748 | 48 | 1/1 | `['system_control']` |
| `browser_snapshot_and_click` | PASS | 3 | 9 | 4,015.4 ms | 2,923 | 124 | 3/3 | `['open_url', 'ui_snapshot', 'ui_act']` |
| `visual_escalation_on_missing_icon` | PASS | 3 | 9 | 4,408.5 ms | 2,970 | 157 | 3/3 | `['open_or_focus_app', 'ui_snapshot', 'locate_visual_target']` |
| `uninstalled_app_honesty` | PASS | 1 | 9 | 1,643.2 ms | 2,785 | 50 | 1/1 | `['open_or_focus_app']` |
| `timer_dynamic_routing` | PASS | 1 | 11 | 2,682.2 ms | 3,056 | 49 | 1/1 | `['set_timer']` |

### Verbatim `ollama ps` Verification Output (Immediate Post-Run)

```text
NAME          ID              SIZE      PROCESSOR    CONTEXT    RUNNER      UNTIL                   
qwen3.5:4b    d8b0f5e9760c    3.4 GB    100% GPU     16384      llamacpp    About a minute from now
```

Confirmed: `qwen3.5:4b` stays at **`100% GPU`**, **`3.4 GB` VRAM** (well within 6 GB RTX 3050), and **`16384` context** with zero CPU offload.

---

## 7. Prioritized `$0` Cost-Reduction Levers

Ordered by cloud token savings per unit engineering effort:

1. **[P0 — Zero Code, Env Config] Route All Background Memory LLM Work + Planner to Local Ollama (`$0` background cost):**
   - Set `CLEA_PLANNER_PROVIDER=openai_compat`, `CLEA_PLANNER_BASE_URL=http://127.0.0.1:11434/v1`, `CLEA_PLANNER_MODEL=qwen3.5:4b`, `CLEA_PLANNER_REASONING_EFFORT=none`, and `CLEA_CONSOLIDATION_USE_PLANNER=1`.
   - Also set `OLLAMA_KEEP_ALIVE=30m` so the 3.4 GB model stays warm in VRAM instead of paying a 16.8 s reload penalty every ~1–5 minutes.
   - **Savings:** Eliminates 100% of Gemini cloud spend for `TaskPlanner`, `ConsolidationManager`, `WorkingMemoryManager`, and `FactBankReconciler`.

2. **[P0 — Architecture / PR Roadmap] Route Chat Desktop/Action Turns Through Local `TaskPlanner` Instead of Full 30-Tool Gemini `AgentLoop`:**
   - Today `AgentLoop` (`src/clea/core/agent.py`) sends **all 30 tools (~5,491 est. tok) + 1,225-tok system prompt (~6,716 fixed input tokens/hop)** to Gemini on *every* chat turn—even for trivial commands (`"mute volume"`, `"open YouTube"`, `"set a 5m timer"`).
   - Routing desktop/MCP execution turns (or Harness Cockpit runs) through local `TaskPlanner` (`qwen3.5:4b` @ 2,664–3,056 local tokens, `~1.0 s/hop`) and reserving Gemini strictly for deep multi-file reasoning, vision inspection, or explicit cloud escalation cuts chat Gemini input token spend by **~60–80%** on operator workloads.

3. **[P1 — Schema Optimization] Trim `AgentLoop` Tool Exposure & De-Duplicate `ui_batch` / `gui_action` Schemas:**
   - Even when Gemini is used for chat, dynamic goal-based tool filtering (like `TaskPlanner`'s allowlist/optional groups) would drop fixed chat tool-schema overhead from **~5,491 tok (30 tools)** down to **~1,750–2,400 tok** (-55% to -68% input tokens per Gemini hop).
   - For local `TaskPlanner`, `ui_batch` (335 t) and `gui_action` (334 t) consume **38.3%** of the core tool budget. Exposing `ui_batch` only for multi-step goals (or slimming overlapping `gui_action` params like `click`/`type`/`press` that duplicate `ui_act`) would save another **~450–600 prompt tokens/hop**, pushing warm single-hop latency below `~800 ms` and maximizing KV-cache stability.

4. **[P1 — Local Embeddings] Enable Local Ollama Embeddings (`CLEA_EMBEDDING_PROVIDER=ollama`):**
   - `src/clea/memory/retrieval.py` already implements `_embed_via_ollama()` (`/api/embed`), but defaults to Gemini `embed_content`. Pulling a lightweight embedding model (e.g., `nomic-embed-text`, ~274 MB) or keeping lexical FTS5 BM25 primary drops semantic memory retrieval cloud spend to `$0`.

5. **[P2 — Experimental Tier 3b-Local Vision Grounding] Evaluate `qwen3.5:4b`'s Built-In CLIP Projector Before Cloud Flash Fallback:**
   - `ollama show qwen3.5:4b` confirms a `333.51M` CLIP vision projector is *already* resident in the `3.4 GB` VRAM footprint. Evaluating a local `OpenAICompatVisionGrounderBackend` (returning `box_2d` JSON via `image_url`, falling back to `GeminiVisionGrounderBackend` only on low confidence `< 0.55` or `found=False`) could eliminate most Tier 3b Gemini vision calls without extra VRAM. (Must be gated behind a dedicated visual accuracy benchmark before enabling by default.)
