# Clea Antigravity Runtime & Dedicated Harness Cockpit UI Transition Plan

**Status:** Architecture & Execution Plan (Track 4)  
**Target Branch:** `feat/antigravity-harness-and-hardening` (grounded in `master` @ `22f6995`)  
**Hardware / Local Runtime Baseline:** Windows 11, RTX 3050 6 GB VRAM, Ollama (`llamacpp`), `qwen3.5:4b` (`3.4 GB` VRAM, `100% GPU`, `16384` context, `reasoning_effort="none"`, `temperature=0.1`)  
**Companion References:** [CLAUDE.md](../../CLAUDE.md), [AGENTS.md](../../AGENTS.md), [docs/architecture.md](../architecture.md), [docs/local-qwen-audit.md](../local-qwen-audit.md)

---

## Executive Summary

Clea has evolved from a Gemini-only chat assistant into a local-first Windows desktop operator with native Win32 COM UIA (`uia_com.py`), a zero-banner MV3 browser extension bridge (`extension_bridge.py` + `extension/`), WinRT OCR (`ocr_winrt.py`), SQLite WAL/FTS5 3-tier memory (`memory/database.py` + `store.py`), MCP client hosting (`mcp/host.py`), and a verified local `qwen3.5:4b` `TaskPlanner` running at **`100% GPU` (`3.4 GB` / `16,384` ctx, `977.6 ms` avg hop latency, `100%` valid tool-call rate)**.

However, two structural gaps limit Clea from operating as a true **Antigravity-grade agent harness**:

1. **Runtime fragmentation & unnecessary cloud spend:** `AgentLoop` (`src/clea/core/agent.py`, 2,143 lines) and `TaskPlanner` (`src/clea/core/task_planner.py`, 2,309 lines) duplicate grounding, anti-loop, state-diff, and compaction logic; `build_daemon()` still routes every chat turn to cloud Gemini with all **30 tool schemas (~6,716 estimated fixed input tokens/hop)**; and there is no append-only, cursor-replayable execution trajectory or composable lifecycle hook pipeline.
2. **UI surface conflation:** Multi-step desktop/browser/code execution is currently split awkwardly between linear conversational bubbles in `ChatView` (`ui/src/features/chat/ChatView.tsx`) and a flat status list in `ActivityView` (`ui/src/features/activity/ActivityView.tsx`). There is no dedicated execution cockpit (analogous to **Claude Code vs. Claude Chat**, or T3 Code's multi-pane workspace cockpit) for inspecting typed execution steps, live DOM/UIA/screen snapshots, file diffs, approval queues, permission modes, and command output.

This plan specifies a concrete, incremental **PR 1 → PR 4** transition that:
- Keeps Clea's battle-tested **hub-and-spoke localhost daemon** (`127.0.0.1:8765`), **`comtypes` UIA**, **MV3 `ExtensionBridge`** (`127.0.0.1:8766`), and **SQLite WAL/FTS5 memory store** by **wrapping, not rewriting** them;
- Establishes a **local-first `qwen3.5:4b` routing policy** with deterministic, cost-guarded cloud Gemini escalation;
- Introduces **declarative tool metadata, composable lifecycle hooks, 4-tier runtime permission modes, and an isolated append-only trajectory store (`harness.db`)** exposed through `src/clea/core/protocol.py` → `ui/src/protocol/generated.ts`;
- Ships a **dedicated `HarnessView` Cockpit UI** completely separate from `ChatView`, incorporating evidence-backed UI shell, event-coalescing, and reactivity patterns observed via static REA analysis of T3 Code (`v0.1.16`).

---

## 1. Current-State Architecture Map

### 1.1 System Topology (`master` @ `22f6995` + Track 2/3)

```text
+------------------------------------------+       ws://127.0.0.1:8765 (clea.v1 + session_token)
| Surfaces (Protocol-Only Clients)         |
| - CLI: src/clea/surfaces/cli/main.py     |----+
| - Voice: src/clea/surfaces/voice/        |    |
|   VoiceRunner + AudioManager +           |----+--> +----------------------------------------------+
|   WakeWordDetector + GeminiLiveBackend   |    |    | CleaDaemon (src/clea/core/daemon.py)         |
| - UI: ui/ (React 19 + Zustand + Vite 8)  |----+    | - InstanceLock + 256-bit token + Origin ACL  |
|   Web dev (5173) / Electron (clea-app://)|         | - SessionManager + AgentLoop (Chat, Gemini)  |
+------------------------------------------+         | - TaskPlanner (Stateless, Local Qwen/Gemini) |
                                                     | - ToolRegistry + AuditLogger (30 tools)      |
   ws://127.0.0.1:8766 (clea-ext.v1 + ext token)     | - McpClientHost + McpRouter (<=12 MCP tools) |
+------------------------------------------+         | - ConsolidationManager + TimerManager        |
| MV3 Browser Extension (extension/)       |<--------| - ClipboardService + ScreenVisionService     |
| background.js + popup.{html,js}          |         +----------------------------------------------+
+------------------------------------------+            |                 |                 |
         | (fallback on disconnect / restricted)        v                 v                 v
         v                                     +----------------+ +---------------+ +------------------+
   CDPBridge (DevToolsActivePort / :9222)      | OS Capabilities| | Local & Cloud | | %LOCALAPPDATA%\  |
                                               | - NativeUiaCom | | - Ollama      | |   clea\          |
                                               | - WinRT OCR    | |   :11434/v1   | | - memory.db (WAL)|
                                               | - Win32 Guards | |   qwen3.5:4b  | | - MEMORY.md      |
                                               | - VisualGround | | - Gemini      | | - episodes/      |
                                               +----------------+ |   3.8-flash   | | - transcripts/   |
                                                                  +---------------+ | - audit.jsonl    |
                                                                                    +------------------+
```

### 1.2 Verified File & Symbol Inventory

| Subsystem | Verified Repo Paths | Key Symbols & Current Responsibilities |
|---|---|---|
| **Daemon & Auth** | `src/clea/core/daemon.py`<br>`src/clea/core/auth.py`<br>`src/clea/core/sessions.py`<br>`src/clea/config.py` | `CleaDaemon`, `build_daemon`, `_Connection`, `_TurnState`, `_ASYNC_SERIALIZED_OS_METHODS`, `_CONCURRENT_READONLY_METHODS`; `InstanceLock`, `generate_token`, `write_token`, `allowed_origins_from_env`; `Session`, `SessionManager`; `load_planner_config`, `build_planner_provider`, `load_consolidation_config`, `resolve_consolidation_provider`, `PlannerBackendConfig`, `ConsolidationBackendConfig`. Binds strictly to `127.0.0.1:8765`. |
| **Chat Execution Loop** | `src/clea/core/agent.py`<br>`src/clea/core/circuit_breaker.py` | `AgentLoop` (`run_turn`, `_compact_working_memory`, `_finalize_successful_turn`, `_post_turn_memory_hooks`, `_is_parallel_safe_readonly_call`, `_capture_desktop_state`); `ActionCircuitBreaker`, `compute_state_diff`, `merge_tool_state_diff`, `should_escalate_view_unchanged`, `snapshot_progress_signature`, `is_custom_protocol_uri`. Runs up to `max_tool_rounds=8` with all 30 registered tools via `GeminiProvider`. |
| **TaskPlanner & MCP** | `src/clea/core/task_planner.py`<br>`src/clea/mcp/host.py`<br>`src/clea/mcp/router.py`<br>`src/clea/mcp/config.py` | `TaskPlanner` (`run_task`, `steer`, `cancel`, `cancel_all`, `build_tool_definitions`, `_run_loop`, `_execute_tool_call`), `_PLANNER_REGISTRY_ALLOWLIST`, `_PLANNER_CORE_DESKTOP_TOOLS`, `_select_registry_allowlist_for_goal`, `_sanitize_tool_definition_for_planner`, `_validate_grounded_tool_call`, `_compact_tool_result_for_context`, `_compact_history_for_small_context`. `McpClientHost` (`McpToolInfo`, `McpServerStatus`), `select_tools_for_goal` (`DEFAULT_MAX_MCP_TOOLS=12`), `McpServerConfig`. |
| **LLM Providers** | `src/clea/providers/base.py`<br>`src/clea/providers/openai_compat.py`<br>`src/clea/providers/gemini.py` | `LLMProvider`, `Message`, `ToolCall`, `TokenUsage`, `StreamChunk`; `OpenAICompatProvider` (`DEFAULT_OPENAI_COMPAT_BASE_URL="http://127.0.0.1:11434/v1"`, `DEFAULT_OPENAI_COMPAT_MODEL="qwen3.5:4b"`, `DEFAULT_OPENAI_COMPAT_TIMEOUT_S=45.0`, `compact_tool_schemas`, content-fallback tool recovery, `<think>` stripping, balanced JSON arg recovery); `GeminiProvider` (`DEFAULT_GEMINI_MODEL="gemini-3.8-flash"`, Google Interactions API streaming, `thought_signature` replay, retry backoff). |
| **Tool Registry, Guards & Harness** | `src/clea/tools/registry.py`<br>`src/clea/tools/guards.py`<br>`src/clea/tools/action_harness.py`<br>`src/clea/tools/view_fingerprint.py`<br>`src/clea/tools/__init__.py` | `ToolRegistry`, `ToolDefinition`, `RiskLevel` (`read_only`, `reversible`, `destructive`), `AuditLogger`, `requires_approval`, `PermissionDeniedError`; `FocusPreconditionBackend`, `Win32FocusPreconditionBackend`, `MediaVerificationBackend`, `WinRTMediaVerificationBackend`, `PreconditionGuard`, `PreconditionFailedError`, `ActionVerifier`, `VerificationOutcome`, `classify_action_verification`, `apply_verification_metadata`; `capture_desktop_state`; `WindowViewFingerprint`, `capture_window_view_fingerprint`, `cancellable_settle_wait`. |
| **OS, UIA, OCR & Visual Grounding Tools** | `src/clea/tools/uia_com.py`<br>`src/clea/tools/ocr_winrt.py`<br>`src/clea/tools/visual_grounding.py`<br>`src/clea/tools/windows_os.py`<br>`src/clea/tools/system_controls.py`<br>`src/clea/tools/clipboard.py`<br>`src/clea/tools/file_intel.py`<br>`src/clea/tools/timers.py`<br>`src/clea/tools/git_workspace.py`<br>`src/clea/tools/memory_tools.py`<br>`src/clea/tools/system_info.py` | `NativeUiaComEngine` (in-process `comtypes` MTA thread `clea-uia-com-mta`, 512-entry LRU, `CUIAutomation8` timeouts, `wake_lazy_accessibility_tree`); `OcrBackend`, `OcrResult`, `OcrLine`, `scale_ocr_box_to_physical`; `GeminiVisionGrounderBackend`, `VisionGrounderBackend`, `VisualGroundResult`; `register_windows_os_tools` (`open_or_focus_app`, `open_url`, `ui_snapshot`, `ui_act`, `ui_batch`, `click_ui_element`, `gui_action`, `inspect_ui_elements`, `locate_visual_target`); `register_system_control_tools` (`manage_window`, `inspect_window_layout`, `system_control`, `system_diagnostics`); `ClipboardService` + `register_clipboard_tools`; `register_file_tools` (`search_files`, `read_document`, `manage_file`); `TimerManager` + `register_timer_tools`; `inspect_git_workspace`; `register_memory_tools`; `register_builtin_tools`. |
| **Browser Automation Bridges** | `src/clea/tools/extension_bridge.py`<br>`src/clea/tools/cdp_bridge.py`<br>`extension/manifest.json`<br>`extension/background.js`<br>`extension/popup.html`<br>`extension/popup.js` | `ExtensionBridge` (`DEFAULT_EXT_BRIDGE_PORT=8766`, `EXT_PROTOCOL_NAME="clea-ext.v1"`, `EXT_TOKEN_SUBPROTOCOL_PREFIX="clea-ext.token."`, `extension_bridge.token`, `ExtensionTabInfo`, `CachedExtensionRef`, `ExtensionRestrictedPageError`); `CDPBridge` (`CDPTargetInfo`, `CachedCDPRef`, `get_default_cdp_bridge`, delegates to `ExtensionBridge` first then falls back to Chrome `DevToolsActivePort` / `:9222` when disconnected or on restricted pages). |
| **Vision Services (Distinct Classes)** | `src/clea/tools/vision.py`<br>`src/clea/surfaces/voice/screen.py` | **Important distinction:**<br>- `ScreenVisionService` (in `src/clea/tools/vision.py`, with `Win32ScreenVisionBackend`, `ArtifactStore`, `ScreenInspectionResult`, `register_vision_tools` → `inspect_screen`) powers daemon-side window/clipboard inspection & PrintWindow capture.<br>- `ScreenCaptureService` (in `src/clea/surfaces/voice/screen.py`, with `ScreenCaptureResult`, `is_window_blocked`, `encode_frame`, `encode_native_frame`) powers voice-side live screen capture (`look_at_screen` / `watch_screen`) with `ScreenBlocklistConfig`. |
| **3-Tier Memory & SQLite WAL/FTS5** | `src/clea/memory/store.py`<br>`src/clea/memory/database.py`<br>`src/clea/memory/consolidation.py`<br>`src/clea/memory/working.py`<br>`src/clea/memory/facts.py`<br>`src/clea/memory/retrieval.py`<br>`src/clea/memory/three_tier.py`<br>`src/clea/paths.py` | `MemoryStore` (`_daily_log_lock`, `_atomic_replace_file`, `.legacy_daily_logs_migrated`, `_allow_legacy_daily_log_fallback`, trash sidecars in `logs/transcripts_trash/`); `MemoryDatabase` (`threading.RLock`, `PRAGMA journal_mode=WAL`, `busy_timeout=5000`, `episodic_sessions` + `episodic_sessions_fts` FTS5 BM25, `memory_facts`, `wal_checkpoint(TRUNCATE)` on `close()`); `ConsolidationManager` (`ConsolidationOutput`, `ConsolidationOperation`); `WorkingMemoryManager` + `compact_superseded_ui_artifacts`; `FactBankReconciler`; `EmbeddingProvider` + `EmbeddingStore`; `ThreeTierMemoryBank` + `build_extractive_session_summary`; `default_data_dir`. |
| **CleaVoice Surface** | `src/clea/surfaces/voice/runner.py`<br>`src/clea/surfaces/voice/audio.py`<br>`src/clea/surfaces/voice/wake_word.py`<br>`src/clea/surfaces/voice/backends/base.py`<br>`src/clea/surfaces/voice/backends/gemini_live.py`<br>`src/clea/surfaces/voice/memory_hooks.py`<br>`src/clea/surfaces/voice/win32.py`<br>`src/clea/surfaces/voice/screen_indicator.py`<br>`src/clea/surfaces/cli/voice.py` | `VoiceRunner` (protocol-only WS client, `VoiceInstanceLock`), `AudioManager` (`negotiate_input_sample_rate`, `resample_to_16k_mono`, 1280-sample FIFO `AudioChunkBuffer`), `WakeWordDetector` (`openWakeWord` ONNX), `VoiceBackend` + `live_voice_tools` (13 tools, cap 14), `GeminiLiveBackend` (`gemini-4-live` full-duplex 16k/24k PCM), `Win32API` + `HotKeyManager` (`win32.py`), `ScreenIndicator` (`screen_indicator.py`). Delegates multi-step OS tasks over WS via `task.run` / `task.steer` / `task.cancel` to `CleaDaemon`'s `TaskPlanner`. |
| **Protocol, UI & Electron Shell** | `src/clea/core/protocol.py`<br>`scripts/gen_ts_types.py`<br>`ui/src/protocol/{generated.ts,types.ts,client.ts,connection.ts,store.ts}`<br>`ui/src/App.tsx`<br>`ui/src/features/*`<br>`ui/electron/{main.ts,preload.ts,paths.ts,tray-icon.ts}` | Discriminated Pydantic v2 frames (`RequestFrame`, `ResponseFrame`, `EventFrame`, `METHOD_RESULTS`, `UiView = Literal["chat", "voice", "activity", "memory", "settings"]`); `CleaClient` (backoff + jitter, `clea.v1` subprotocol), `useCleaStore` (2,099-line single Zustand store handling chat, conversations, tasks, memory, voice, settings, and `applyEvent`); Views: `ChatView`, `ActivityView`, `MemoryView`, `SettingsView`, `VoiceView`, `QuickAskWindow`, `Sidebar`, `CallOverlay`, `CommandPalette`, `ApprovalCard`, `ToolCallCard`. Electron shell serves `clea-app://app` with `contextIsolation: true`, `sandbox: true`, `nodeIntegration: false`, strict CSP, and `window.cleaDesktop` preload bridge. |

### 1.3 Prior Prototype Context (`feat/ade-step1-single-worker`, Read-Only Reference)

Inspecting `git show --stat feat/ade-step1-single-worker` (commit `96c389a6`, 22 files, `+5,834 / -290` lines) shows an earlier experimental single-worker Antigravity ADE prototype (`src/clea/ade/{models,store,supervisor,workspace,adapters/antigravity,adapters/base}.py`, `src/clea/tools/ade_tools.py`, and a 953-line `ui/src/features/workspace/WorkspaceView.tsx`).

- **What informs this plan:** The conceptual separation of a structured run/worker model (`WorkerSpec`, `NormalizedWorkerEvent`, `VerificationReport`), isolated git worktree execution, and a dedicated non-chat workspace surface.
- **Why this plan supersedes it (strictly grounded in `master` @ `22f6995`):** `feat/ade-step1-single-worker` predates `master`'s MV3 `ExtensionBridge`, local Ollama `qwen3.5:4b` `TaskPlanner`, SQLite WAL lifecycle hardening (`08603b8`, `80dddc5`, `7bd971d`), hardcodes `harness: Literal["antigravity_cli"]` + `model: "gemini-3.8-flash"`, and places a monolithic 953-line `WorkspaceView.tsx` on top of the monolithic `useCleaStore`. We do **not** merge that branch; instead we build the clean Antigravity runtime and `HarnessView` directly on `master` (`22f6995`) using the phased PR 1 → PR 4 roadmap below.

---

## 2. Local-First `qwen3.5:4b` Routing & Minimal Cloud Fallback

### 2.1 Measured Local Performance & Token Baseline

From Track 3's live evaluation (`docs/local-qwen-audit.md`, `scripts/eval_local_planner.py`, immediate post-run `ollama ps`):

| Metric | Measured Value (RTX 3050 6 GB) | Implication for Antigravity Runtime |
|---|---|---|
| Resident VRAM & Offload | **`3.4 GB` / `100% GPU` / `16384` ctx** (`llamacpp`) | `~2.6 GB` headroom remains for Windows compositor + Electron GPU process; never exceed `16384` ctx or swap to a larger local model. |
| Local `TaskPlanner` Fixed Overhead (9 core tools, compact) | **`2,664` live Ollama `prompt_tokens`** (`1,516c` sys + `6,987c` tools + ~540 Jinja template tokens) | Leaves **`13,720` tokens** of active trajectory headroom inside `16,384` ctx. |
| Peak Prompt Across 6-Scenario Eval Suite | **`3,056 / 16,384` (`18.65%` ctx)** | Multi-step browser/UIA/visual-escalation/timer tasks stay far below context saturation. |
| Warm Latency & Decode Speed | **`977.6 ms` avg hop** (`p50 = 993.9 ms`); **`689.8 ms` text TTFT @ `47.7 tok/s`** | Sub-second planning hops make local-first execution feel instantaneous. |
| Tool-Call Accuracy | **`6/6` scenarios passed**, **`10/10 (100%)` valid tool calls**, `0` malformed args | Reliable enough to serve as Clea's default Tier 0–3a execution planner. |
| Cold VRAM Reload Penalty | **`16.8 s`** when unloaded from idle VRAM | Set `OLLAMA_KEEP_ALIVE=30m` in desktop sessions and keep `timeout_s >= 45.0` in `OpenAICompatProvider`. |
| Cloud `AgentLoop` Current Fixed Overhead (30 tools) | **`~6,716` est. fixed input tokens/hop** (+ memory) | Highest immediate cloud waste: trivial OS actions in chat currently burn ~6.7K Gemini input tokens per hop. |

### 2.2 Local-First Routing Policy Matrix

Introduce a single deterministic `ModelRouter` (`src/clea/core/router.py`) used by both Chat and Harness execution:

| Workload Class | Default Route | Provider / Model | Cloud Fallback / Escalation |
|---|---|---|---|
| **1. Grounded Desktop, Browser, Window, File, Timer & MCP Execution** (Harness runs, voice `run_desktop_task`, action-oriented chat turns) | **Local** | `OpenAICompatProvider` → `qwen3.5:4b` (`127.0.0.1:11434/v1`, `reasoning_effort="none"`, `temp=0.1`) | Escalate to Gemini (`gemini-3.8-flash`) **only** on explicit escalation trigger (§2.4). |
| **2. Background Memory Consolidation, Working-Memory Compaction, Tier 3 Fact Reconciliation** | **Local** | Reuses local planner (`CLEA_CONSOLIDATION_USE_PLANNER=1`, `$0` cloud spend) | Optional Gemini fallback only if local Ollama is unreachable and user allows cloud consolidation. |
| **3. Harness Planning Mode (`interaction_mode="plan"`) for Small/Medium Tasks** | **Local** | `qwen3.5:4b` (read-only tool subset, bounded diff/file excerpts `<= 6K` tok) | Escalate to Gemini if workspace context exceeds `10,000` tokens or user toggles Cloud Planner. |
| **4. Conversational Chat (`ChatView`) — Simple Q&A / Quick Summaries** | **Configurable (`local_first` or `cloud_chat`)** | `qwen3.5:4b` (0 tools attached unless intent matches) or `gemini-3.8-flash` (with dynamic goal-scoped tool subset instead of all 30 tools) | User-selectable per-session or default policy; even in `cloud_chat` mode, dynamic tool routing trims fixed overhead by **~55–68%**. |
| **5. Multimodal Image Inspection & Tier 3b Visual Grounding (`v#`)** | **Cloud (Minimal Single-Shot)** | `GeminiVisionGrounderBackend` (`thinking_budget=0`, ephemeral PNG, never stored in history) or `GeminiProvider` for user-pasted images | Future P2 benchmark gate: evaluate `qwen3.5:4b`'s already-resident `333.5M` CLIP projector as Tier 3b-local before cloud fallback. |
| **6. Full-Duplex Live Voice Audio** | **Cloud Realtime** | `GeminiLiveBackend` (`gemini-4-live`, 13 tools) | Delegates all multi-step OS/MCP execution to local `TaskPlanner` via `run_desktop_task` (`$0` planning hops). |
| **7. Semantic Memory Recall Embeddings** | **Lexical FTS5 First + Local Ollama Optional** | SQLite FTS5 BM25 (`memory.db`) primary; `CLEA_EMBEDDING_PROVIDER=ollama` (`_embed_via_ollama` in `retrieval.py`) when semantic vectors enabled | Zero Gemini embedding calls unless explicitly configured. |

### 2.3 Hard 16K Context & 6 GB VRAM Token Budget

Every local `qwen3.5:4b` call enforces a deterministic token budget inside `OLLAMA_CONTEXT_LENGTH=16384`:

| Slot | Token Budget | Enforcement Mechanism |
|---|---:|---|
| System prompt + Qwen tool-call template wrapper | `<= 950` | `_COMPACT_PLANNER_SYSTEM_PROMPT` (`~380` raw tok) + ~540 Ollama Jinja wrapper tokens. |
| Active tool schemas (core + goal-matched optional + MCP) | `<= 2,800` | Compacted schemas + dynamic allowlist (`_select_registry_allowlist_for_goal`) + MCP cap (`<= 6` for local mode, `<= 12` for cloud) + follow-up slimming of `ui_batch`/`gui_action` (which currently take `38.3%` of core schemas). |
| Latest live `ui_snapshot` / DOM / OCR / diff artifact | `<= 2,200` | `_compact_snapshot_result_for_context` (cap 35 elements, strip geometry/URL bloat) + immediate superseding of prior snapshots. |
| Active trajectory window (recent 3–4 turns + `[Completed earlier steps]` fold + steering) | `<= 4,500` | `_compact_history_for_small_context` + artifact TTL (`WorkingMemoryManager`). |
| Reserve for model output / tool-call JSON | `<= 1,536` | Explicit `max_tokens` ceiling on local calls to prevent runaway generation. |
| **Hard Prompt Ceiling (Trigger Compaction / Escalation)** | **`12,288` (75% of 16,384)** | **Never exceed `12,288` prompt tokens** on local Ollama; if exceeded after aggressive compaction, either fold further or trigger cloud escalation (if allowed). |
| **VRAM Invariant** | **`<= 4.2 GB` Ollama (`100% GPU`)** | Strictly disallow local models >4B–5B Q4 or `num_ctx > 16384` on 6 GB GPUs; verified via `ollama ps` (`100% GPU`). |

### 2.4 Deterministic Cloud Escalation Triggers & Cost Guardrails

`ModelRouter` escalates a local run/hop to cloud Gemini **only** when one of these deterministic conditions holds (and `cloud_fallback_policy != "local_only"`):

1. **Multimodal / Vision Trigger:** Request carries user-attached image bytes, calls `inspect_screen(include_image=True)`, or escalates to Tier 3b `locate_visual_target` (`v#`) after Tier 0–3a (`MCP` → `b#` → `e#` → `o#`) fail.
2. **Context Overflow Trigger:** Post-compaction prompt still exceeds `12,288` tokens (e.g., large multi-file code diff or multi-document synthesis).
3. **Local Failure / Stagnation Trigger:** Local `qwen3.5:4b` hits `max_consecutive_noops=2`, emits `2` consecutive `malformed_tool_call_arguments` rejections, hits `finish_reason="length"` twice in one run, or Ollama is unreachable/down (`OpenAICompatError` connection refused).
4. **Explicit User Override:** User selects `Cloud (Gemini)` in the Harness Composer or passes an explicit cloud model flag.

**Cost Guardrails:**
- **Run-level & daily cloud token caps** (`CLEA_CLOUD_MAX_INPUT_TOKENS_PER_RUN`, `CLEA_CLOUD_DAILY_TOKEN_BUDGET`) enforced in `ModelRouter` before every cloud hop; reaching a soft cap surfaces a yellow badge in the Harness Inspector, and reaching a hard cap pauses the run for explicit user approval rather than silently burning API quota.
- **Zero-cloud `local_only` mode:** When enabled in Settings or Harness Composer, all cloud escalations fail closed with an actionable explanation instead of calling Gemini.
- **No silent multi-hop retries on Gemini:** Preserve `GeminiProvider`'s single-SDK-attempt (`HttpRetryOptions(attempts=1)`) + bounded first-event backoff (`max_retries=3` only before first token arrives).

---

## 3. Declarative Tools, Hooks, & Trajectory Architecture

### 3.1 Declarative Tool Contracts (`ToolDefinition` Evolution)

Today `ToolDefinition` (`src/clea/tools/registry.py`) carries only `name`, `description`, `input_schema`, `risk_level`, and `auto_approve`. Mutating-vs-readonly classification, parallel-safety, state-diff eligibility, and verification scopes are scattered across hardcoded frozensets in `agent.py` (`_READ_ONLY_TOOLS`, `_UI_INTERACTION_TOOLS`), `task_planner.py` (`_MUTATING_DESKTOP_TOOLS`, `_DETERMINISTIC_LOCAL_MUTATING_TOOLS`), `circuit_breaker.py` (`_STATE_DIFF_MUTATING_TOOLS`), and `guards.py` (`classify_action_verification`).

**Target Declarative Schema (`ToolPolicyMetadata` attached to `ToolDefinition`):**

```python
class ToolPolicyMetadata(BaseModel):
    category: Literal[
        "os", "browser", "uia", "vision", "file", "git", "clipboard", "memory", "timer", "mcp"
    ]
    capability_group: str = "core"  # "core" | "clipboard" | "file" | "timer" | "vision" | "mcp"
    effect: Literal["read_only", "workspace_write", "os_mutate", "destructive"] = "read_only"
    parallel_safe: bool = False  # Replaces duplicated _is_parallel_safe_* lists
    requires_state_diff: bool = False  # Replaces _STATE_DIFF_MUTATING_TOOLS
    requires_focus_guard: bool = False  # Enforces Win32FocusPreconditionBackend
    allows_raw_coords: bool = False  # False in TaskPlanner/Harness (enforces b#/e#/o#/v# refs)
    expected_verification_scope: VerificationScope = "dispatch_only"
    compact_description: str | None = None  # Guaranteed <=150-char description for local 16K models
    dynamic_effect_fn: str | None = (
        None  # Optional hook for multi-action tools (e.g. manage_window list vs close)
    )
```

- `to_mcp_tool()` continues emitting standard `{name, description, inputSchema}` with zero breaking changes for MCP or existing providers.
- All hardcoded tool-name sets in `agent.py`, `task_planner.py`, and `store.ts` (`FALLBACK_REVERSIBLE_OS_TOOLS`) become generated/queried from this single declarative registry.

### 3.2 Runtime Permission Modes & Interaction Modes

Informed by T3 Code's observed 2-tier Interaction Mode + 4-tier Runtime Permission Mode (`runtimeModeConfig` + `RuntimePolicyV2` + `acpMutationStaysInWorkspace`, REA `ev_8e759091...` & `ev_f1a2d766...`), Clea introduces an explicit policy evaluator (`src/clea/core/policy.py`, `RuntimePolicyEngine`) layered directly on top of `ToolRegistry`:

| Dimension | Modes | Enforcement in Clea |
|---|---|---|
| **Interaction Mode** | `plan` \| `execute` | In `plan` mode, only `effect == "read_only"` tools execute; mutating calls are blocked and converted into a structured `proposed_plan` timeline item for user review before switching to `execute`. |
| **Runtime Permission Mode** | 1. `supervised` (default for Harness)<br>2. `auto_workspace_edits`<br>3. `auto_safe`<br>4. `full_access` | - **`supervised`**: Every `workspace_write`, `os_mutate`, and `destructive` call requires explicit approval (`approval_requested`).<br>- **`auto_workspace_edits`**: File edits strictly inside the run's bound workspace/worktree root (checked via canonical `Path.resolve().is_relative_to(workspace_root)`, analogous to T3 Code's `acpMutationStaysInWorkspace`) auto-approve; OS mutations, outside-workspace writes, and `destructive` actions still require approval.<br>- **`auto_safe`**: Reversible desktop/browser/workspace tools auto-approve (matching current `TaskPlanner` non-destructive behavior); `destructive` tools ALWAYS require explicit two-click confirmation.<br>- **`full_access`**: Opt-in per-run mode auto-approving reversible + configured destructive workspace actions, while **never** bypassing hard safety invariants (`.env` / `%LOCALAPPDATA%\clea\*` protection, secret redaction, `AuditLogger`). |

### 3.3 Composable Lifecycle Hook Pipeline

Extract a shared async `HookPipeline` (`src/clea/core/hooks.py`) executed by both `AgentLoop` and the new `HarnessEngine` (wrapping `TaskPlanner`), eliminating duplicated guard code:

| Hook Stage | Built-In Hooks (Ordered) | Responsibility |
|---|---|---|
| `before_turn` | 1. `MemoryInjectionHook`<br>2. `ArtifactExpiryHook`<br>3. `ContextBudgetHook` | Injects capped `MEMORY.md` + episodes (Chat) or workspace/goal context (Harness), expires stale tool artifacts, enforces 12,288-token local ceiling via compaction, and selects local vs. cloud route via `ModelRouter`. |
| `before_tool_call` | 1. `ArgValidationHook`<br>2. `GroundingEnforcementHook`<br>3. `LaunchDedupeHook`<br>4. `CircuitBreakerHook`<br>5. `RuntimePolicyApprovalHook`<br>6. `FocusPreconditionHook`<br>7. `BeforeStateCaptureHook` | Rejects malformed JSON args (`_argument_parse_error`), strips/blocks raw coordinates, normalizes `@ref` → `ref`, prevents duplicate app/URL launches, enforces `ActionCircuitBreaker` + consecutive no-op / snapshot spin breakers, evaluates `RuntimePolicyEngine` & pauses for `approval.respond`, verifies foreground HWND preconditions, and captures lightweight `before_state`. |
| `after_tool_call` | 1. `AfterStateDiffHook`<br>2. `VerificationHonestyHook`<br>3. `EscalationHintHook`<br>4. `InterruptStopHook`<br>5. `SanitizedAuditHook`<br>6. `TrajectoryEmitHook` | Captures `after_state` & merges `state_diff`, computes `(verification_scope, goal_verified)` via `classify_action_verification`, injects `stale_ref` / `view_changed=false` → `locate_visual_target` hints, halts immediately on `user_interrupted` / `focus_lost`, logs redacted metadata to `audit.jsonl` (never raw secrets/typed passwords), and appends a typed trajectory event. |
| `on_compaction` | 1. `SnapshotSupersedeHook`<br>2. `SmallContextFoldHook` | Immediately supersedes older `ui_snapshot` payloads, drops older screenshot bytes, and folds oldest turn pairs into `[Completed earlier steps]` while preserving `tool_call_id` pairing and live snapshot refs. |
| `on_run_complete` | 1. `HonestOutcomeGateHook`<br>2. `CheckpointCaptureHook`<br>3. `EpisodicSummaryHook` | Guarantees `goal_verified=false` can never produce a false success summary; optionally captures a post-turn git checkpoint ref (PR 4); records concise run summary for episodic recall without polluting `MEMORY.md` with raw stdout. |

### 3.4 Append-Only Replayable Trajectories & Isolated Storage (`harness.db`)

Inspired by T3 Code's observed `EventStoreV2` (`orchestration_events` + SQLite projections + `CommandOutputHub` ephemeral stream, REA `ev_5b4d0130...` & `ev_f1a2d766...`), Clea adds an append-only trajectory store designed to **protect Clea's live `memory.db` from write contention**:

- **Dedicated SQLite WAL Database (`%LOCALAPPDATA%\clea\harness.db`):** Uses the exact same hardened connection lifecycle as `MemoryDatabase` (`threading.RLock`, `PRAGMA journal_mode=WAL`, `busy_timeout=5000`, `synchronous=NORMAL`, `PRAGMA wal_checkpoint(TRUNCATE)` on `close()`), while keeping high-frequency agent run events 100% isolated from `memory.db` (zero risk to user facts/episodes/FTS5 locks).
- **Schema (`src/clea/harness/store.py`):**
  - `harness_runs`: Fast projection table for sidebar/shell snapshots (`run_id`, `title`, `status`, `interaction_mode`, `permission_mode`, `workspace_path`, `branch_name`, `provider_route`, `goal`, `steps_taken`, `max_steps`, `goal_verified`, `verification_scope`, `input_tokens`, `output_tokens`, `cloud_tokens`, `latest_seq`, `created_at`, `updated_at`, `finished_at`).
  - `harness_events`: Append-only replay log (`run_id`, `seq` monotonically increasing per run, `event_id`, `item_id`, `event_type`, `occurred_at`, `payload_json`, `PRIMARY KEY (run_id, seq)`). Supports exact cursor-paged replay (`after_sequence`, `limit=200`) on WebSocket reconnect or upward timeline scroll.
  - `harness_checkpoints` (PR 4): Git ref snapshots (`run_id`, `turn_index`, `from_ref`, `to_ref`, `diff_stat`, `changed_files_json`, `created_at`).
- **Decoupled Ephemeral Stream (`CommandOutputHub` in `src/clea/harness/output_hub.py`):**
  - High-volume terminal/command/subprocess stdout streams live via an in-memory per-run ring buffer (capped at `256 KiB` / `2,048` lines) and emits ephemeral `harness.command_output` WS events.
  - Only a bounded, redacted tail (`<= 64 KiB`, line-aligned) is persisted into `harness_events` when the command finishes — preventing noisy build/test output from bloating `harness.db` WAL files.
- **Deterministic Replay:** Any past run can be reconstructed byte-for-byte into the Cockpit timeline by replaying `harness_events` in `(run_id, seq)` order, and exported as a sanitized JSONL trajectory bundle for offline evals (`scripts/eval_local_planner.py`).

### 3.5 Typed Protocol Extension (`src/clea/core/protocol.py` → `ui/src/protocol/generated.ts`)

All new frames obey Clea's strict `_Model` (`ConfigDict(extra="forbid")`), discriminated unions (`RequestFrame`, `EventFrame`), and `METHOD_RESULTS` registry, compiled via `uv run --no-sync python scripts/gen_ts_types.py` and verified with `--check`:

| Frame Kind | Method / Event Name | Purpose & Payload Highlights |
|---|---|---|
| **Type Update** | `UiView` | Extend to `Literal["chat", "harness", "voice", "activity", "memory", "settings"]`. |
| **Enums** | `HarnessInteractionMode`<br>`HarnessPermissionMode`<br>`HarnessItemKind` | `"plan" \| "execute"`; `"supervised" \| "auto_workspace_edits" \| "auto_safe" \| "full_access"`; `"user_goal" \| "plan" \| "reasoning" \| "tool_call" \| "browser_action" \| "uia_action" \| "visual_ground" \| "verification" \| "approval" \| "command" \| "file_diff" \| "checkpoint" \| "compaction" \| "steering" \| "summary"`. |
| **Request** | `harness.shell_snapshot` | Lightweight sidebar bootstrap: list of `HarnessRunSummary` records + `global_seq` (no full item payloads). |
| **Request** | `harness.run_snapshot` | Bounded active-run window: run metadata + last `N` (default `80`) timeline items + `snapshot_seq` + `has_older` + latest inspector artifacts (DOM/UIA/screen metadata, token budget, diff stat). |
| **Request** | `harness.run_history_page` | Cursor-paginated older items (`run_id`, `before_seq`, `limit=50`) loaded lazily on upward scroll. |
| **Request** | `harness.run_create` | Launch a new Harness run (`goal`, `workspace_path?`, `interaction_mode`, `permission_mode`, `model_route?: "auto" \| "local_only" \| "cloud"`, `source_chat_session_id?`, `max_steps`). |
| **Request** | `harness.run_steer`<br>`harness.run_cancel`<br>`harness.run_set_mode` | Mid-flight steering instruction queue, immediate cancellation (propagating `os.cancel_inflight`), and live `plan ↔ execute` / permission-mode switch. |
| **Request** | `harness.run_approve` | Resolve a run-scoped pending approval (`run_id`, `approval_id`, `decision: "allow" \| "deny"`, `scope?: "once" \| "session_workspace"`). |
| **Request** | `harness.checkpoint_diff`<br>`harness.checkpoint_rollback` | (PR 4) Fetch unified diff for a run checkpoint or roll back worktree to `from_ref` (explicitly `destructive` two-click confirmation). |
| **Event** | `harness.run_updated` | Run header/status/budget/route update (`run_id`, `seq`, `status`, `provider_route`, `steps_taken`, `token_budget`, `goal_verified`). |
| **Event** | `harness.item_delta` | Server-coalesced (~50 ms) streaming text/reasoning/plan delta (`run_id`, `seq`, `item_id`, `field`, `delta`). |
| **Event** | `harness.item_updated` | Queue-coalesced full/patched typed timeline item (`run_id`, `seq`, `item: HarnessTimelineItem`). |
| **Event** | `harness.command_output` | Ephemeral, non-WAL live terminal/command chunk (`run_id`, `item_id`, `stream: "stdout" \| "stderr"`, `chunk`, `truncated`). |
| **Event** | `harness.approval_requested`<br>`harness.approval_resolved` | Run-scoped approval lifecycle events (rendered in Cockpit inline banner & timeline without blocking other runs). |
| **Event** | `harness.checkpoint_captured` | (PR 4) Emitted when a turn captures a git checkpoint (`run_id`, `seq`, `checkpoint`). |

---

## 4. Dedicated Harness / Cockpit UI Architecture (Claude Chat vs. Claude Code Model)

### 4.1 Explicit Mode Split: `ChatView` vs. `HarnessView`

Multi-step agentic execution MUST NOT be crammed into `ChatView` (`ui/src/features/chat/ChatView.tsx`). Clea splits its desktop UI into two purposeful primary modes selectable from `Sidebar` (`ui/src/features/sidebar/Sidebar.tsx`), `CommandPalette` (`Ctrl+K`), and `ui.navigate`:

| Aspect | **Chat Mode (`ChatView`)** *(Claude Chat model)* | **Harness / Cockpit Mode (`HarnessView`)** *(Claude Code / T3 Code model)* |
|---|---|---|
| **Primary Mental Model** | Conversational thread (human ↔ assistant) + quick Q&A + voice companion log | Structured, inspectable execution run over desktop, browser, MCP, and git workspace |
| **Primary Artifact** | Streaming Markdown bubbles + minimal collapsed `ToolCallCard` chips | Typed **Execution Timeline** + **Inspector** (Diff, Live Screen/DOM/UIA Snapshot, Files, Token/Cost Budget) + **Command Drawer** |
| **Controls** | Simple message box + image paste | **Plan vs. Execute** toggle, **4-tier Permission Mode** selector, **Local Qwen vs. Cloud Gemini** route indicator/override, queued **Mid-Flight Steering**, inline **Approval Banner**, **Stop / Cancel** |
| **State Ownership** | `useCleaStore` (`ui/src/protocol/store.ts`) — conversations, messages, voice, memory | Dedicated normalized **`useHarnessStore`** (`ui/src/protocol/harnessStore.ts`) — `runsById`, `itemsByRunId`, `inspectorState`, `commandBuffers` |
| **Cross-Mode Handoff** | **"Promote to Harness"** button on complex requests or delegated tasks opens a linked run in `HarnessView` | **"Send Summary to Chat"** posts verified run outcome back into the linked chat thread without dumping raw logs |

### 4.2 T3 Code Static REA Evidence Ledger & Adoption Decisions

Static REA analysis of locally installed T3 Code (`v0.1.16`, commit `64fe9a63cd58`, never executed) produced six authenticated evidence artifacts. Below we strictly separate **Observed T3 Code Facts**, **Static Unknowns**, and **Clea Design Decisions**:

| REA Evidence ID | Observed T3 Code Fact (Static Analysis) | Clea Design Choice (Adopt / Adapt / Skip) |
|---|---|---|
| `ev_5b4d0130ccb120c881dd32325e94e2e2f3d6a5a2a313146f47c3841519b3dbb6`<br>`ev_f1a2d7665c8e5d87c3036954105b9b8203c612450155c4abb59816cc503b394f` | Multi-pane cockpit layout (`ChatView` + `ReadOnlyThreadTimeline` rendering 20+ typed item kinds + `RightPanelResizeHandle` hosting `DiffPanel` / `FileExplorerPane` / `ServerBrowserSurface` + bottom `ThreadTerminalDrawer`), organized by **Environments → Projects → Worktrees → Threads**. | **ADOPT & ADAPT:** Build Clea's dedicated `HarnessView` as a 3-pane + collapsible bottom drawer cockpit (**Runs/Workspaces Sidebar** \| **Typed Execution Timeline** \| **Resizable Inspector** + **Command/Log Drawer**), tailored to Clea's unique Desktop/Browser/UIA/MCP + Code workflows while keeping `ChatView` clean and separate. |
| `ev_8e759091fafed0d3b0b51866b0a581c9cd071cefbe20d69dec2ec28f1e647012` | `runtimeModeConfig` + `RuntimePolicyV2` + `acpMutationStaysInWorkspace`: 2-tier Interaction Mode (`default` vs `plan`), 4-tier Runtime Permission Mode (`approval-required` → `auto-accept-edits` → `auto` → `full-access`), inline composer approval banner, and mid-flight queued message steering (`steer`). | **ADOPT:** Map directly onto `RuntimePolicyEngine` + `ToolRegistry` (`supervised` → `auto_workspace_edits` → `auto_safe` → `full_access`), workspace boundary path check, inline Cockpit approval banner, and `TaskPlanner.steer()`. |
| `ev_5b4d0130...`<br>`ev_f1a2d766...` | Event-sourced SQLite WAL `EventStoreV2` (`orchestration_events` with monotonic `sequence`, `afterSequence` cursor replay), CQRS projections, tiered snapshots (`shellSnapshot` → `threadBoundedSnapshot` → `threadHistoryPage`), and decoupled in-memory `CommandOutputHub` (`64–256 KiB` capped tail). | **ADOPT IN PYTHON:** Implement `HarnessEventStore` in a dedicated `harness.db` WAL database (isolated from `memory.db`), expose tiered `harness.shell_snapshot` / `harness.run_snapshot` / `harness.run_history_page` RPCs over Clea's existing typed WebSocket protocol, and stream noisy stdout via an in-memory `CommandOutputHub` ring buffer. **SKIP** Effect-TS rewrite (Clea's backend is Python `asyncio` + Pydantic v2). |
| `ev_f1a2d766...`<br>`ev_8e759091...` | Multi-stage coalescing & client perf: `makeProviderTextDeltaCoalescer` (**50 ms** text/reasoning delta flush, **400 ms** plan flush), `ThreadLiveEventCoalescer` (collapses stale `item.updated` in WS queue), fine-grained subscriptions (`@effect-atom`), React 19 `useDeferredValue`/`startTransition`, virtualized timeline/diff viewports, and off-main-thread Worker pool (`DiffWorkerPoolProvider` + `worker-rpc` with `AbortSignal` & `key` superseding). | **ADOPT & ADAPT:** Implement 50 ms server-side delta coalescing + WS queue collapsing for `harness.item_updated` in `CleaDaemon`; use a **normalized Zustand store (`harnessStore.ts`) + atomic per-item selectors + `React.memo`** (avoiding `@effect-atom` migration); use React 19 `useDeferredValue`/`startTransition`, virtualized timeline/diff scrolling, and optional Web Worker diff/syntax tokenization in PR 4. |
| `ev_80532a09eefaf2b392e48db70b6a00eac676554ab01a7ad2bd679483bd3bc803`<br>`ev_d183477d6c4f6d07a8337710ce72b3edbe40dcc81fcfb3b5810ca715a8112b92`<br>`ev_d22786e889a319e5c4a02851f0f0bc6e055a9a16b93305d776e4d3f030a2dceb` | Electron shell uses `RunAsNode=enabled` fuse so `app.asar` spawns `server.asar` via `ELECTRON_RUN_AS_NODE=1` with V8 compile cache (`compileCache.cjs`), plus 4 `contextBridge` APIs (`165` members, `149` IPC channels). | **SKIP (Keep Clea's stricter posture):** Clea's backend is already the separate Python `CleaDaemon` (`127.0.0.1:8765`), and Clea's Electron shell (`ui/electron/main.ts` + `preload.ts`) already enforces `contextIsolation: true`, `sandbox: true`, `nodeIntegration: false`, `clea-app://app`, strict CSP, and a minimal 8-member `window.cleaDesktop` bridge. Do **not** expand Electron IPC surface or weaken Electron fuses. |

> **Static REA Unknowns / Limits:** As documented by `t3code-rea`, T3 Code was analyzed purely statically (never executed); actual runtime frame timings, dynamic IPC channel authorization completeness, and third-party `node_modules` internals are unverified at runtime. All performance targets for Clea are therefore validated independently via Clea's own benchmarks and Vitest/pytest suites.

### 4.3 `HarnessView` Cockpit Layout & Component Architecture

```text
+---------------------------------------------------------------------------------------------------+
| Top Bar: [Run Title & Status] [Workspace/Branch] [Route: Local qwen3.5:4b | 3.0K/16K] [Stop Run]  |
+--------------------+---------------------------------------------+--------------------------------+
| Left Rail (240px)  | Center Pane: Structured Execution Timeline  | Right Inspector (Resizable)    |
| - + New Run        | (Virtualized, cursor-paged upward load)     | Tabs:                          |
| - Active Runs      |                                             | [Diff] [Screen/DOM] [Context]  |
|   * Status badge   |  [Goal Card] "Open YouTube & play..."       |                                |
|   * Step 3/12      |  [Plan Card] (in plan mode, Approve button) | - Diff: unified/split file     |
|   * Verified icon  |  [Step Fold: Tier 1 Browser (2 actions)]    |   diffs + checkpoint selector  |
| - Workspaces       |    * open_url (b# · 180ms · verified)       | - Screen/DOM: latest           |
|   * Branch badge   |    * ui_snapshot (35 refs · mv3_extension)  |   ui_snapshot refs (b#/e#/o#), |
| - Recent Runs      |  [Tool Card: ui_act b12 -> view_changed=T]  |   window geometry, visual box  |
|   (compact shell   |  [Inline Approval Banner]                   | - Context: live token meter    |
|    snapshot)       |    Allow Once | Allow Workspace | Deny      |   (2.7K / 12.3K local cap),    |
|                    |  [Verification Summary: goal_verified=true] |   active tools, cloud $ meter  |
|                    +---------------------------------------------+                                |
|                    | Bottom Drawer (Collapsible): Command / Tool Output Ring Buffer (stdout/logs) |
|                    +---------------------------------------------+--------------------------------+
|                    | Harness Composer: [Plan|Exec] [4-Tier Perm] [Route: Auto|Local|Cloud] [Steer]|
+--------------------+------------------------------------------------------------------------------+
```

### 4.4 Frontend State & Streaming Performance Design (`ui/src/protocol/harnessStore.ts`)

1. **Store Isolation & Normalization:** Never store high-frequency `harness.item_delta` or `harness.command_output` chunks inside the existing 2,099-line `useCleaStore` (`ui/src/protocol/store.ts`). Create `ui/src/protocol/harnessStore.ts` with normalized maps:
   - `runsById: Record<string, HarnessRunRecord>` + `runOrder: string[]`
   - `itemIdsByRun: Record<string, string[]>` + `itemsById: Record<string, HarnessTimelineItem>`
   - `pendingApprovalsByRun: Record<string, HarnessApprovalItem[]>`
   - `commandChunksByItem: Record<string, string[]>` (capped ring buffer mirroring server limit)
   - `lastSeqByRun: Record<string, number>` (enables gap-free `after_sequence` resync on WS reconnect)
2. **Atomic Selector Discipline:** Every `TimelineItemRow` subscribes strictly via `useHarnessStore((s) => s.itemsById[itemId])` wrapped in `React.memo`. Streaming a token into `item_42` re-renders **only** `TimelineItemRow(item_42)` — zero re-renders of sibling steps, sidebar runs, or inspector tabs.
3. **Dual Coalescing Pipeline:**
   - **Daemon side (`src/clea/harness/coalescer.py`):** Buffers `harness.item_delta` per `(run_id, item_id)` with a **`50 ms`** flush interval (immediate flush on item/turn completion), and collapses redundant queued `harness.item_updated` frames per `(run_id, item_id)` when a WS client lags.
   - **Client side (`ui/src/protocol/harnessStore.ts`):** Batches incoming `harness.command_output` bursts via `requestAnimationFrame` before appending to the terminal drawer buffer; wraps Inspector tab switches and filter searches in React 19 `startTransition` / `useDeferredValue`.
4. **Bounded Memory & Virtualization:** Initial load fetches only `harness.shell_snapshot` (metadata) + `harness.run_snapshot` (latest 80 items). Older items load on upward scroll via `harness.run_history_page` with an explicit `idle | loading | error` state machine. Long timelines (>100 items) and large diffs virtualize viewport rows (`PR 4`), and diff/syntax highlighting offloads to a cancelable Web Worker (`worker-rpc` pattern with `AbortSignal` + superseding keys) when diff size exceeds 500 lines.

---

## 5. What to Wrap vs. What to Rewrite / Refactor

### 5.1 Wrap — Do NOT Rewrite

| Subsystem | Files | Why Wrapping Is Mandatory | Wrapper Interface |
|---|---|---|---|
| **Native COM UIA Engine** | `src/clea/tools/uia_com.py` (`NativeUiaComEngine`) | Battle-tested Windows COM MTA thread (`clea-uia-com-mta`), `CUIAutomation8` 1800 ms timeouts with fallback, Per-Monitor-V2 DPI pixel accuracy, 512-entry LRU with explicit COM `Release()`, and `WM_GETOBJECT` lazy-tree wakeup. Rewriting risks COM leaks, STA/MTA deadlocks, and 125% DPI drift. | Expose declarative `ToolPolicyMetadata` (`category="uia"`, `requires_focus_guard=True`) and surface snapshot summaries into `HarnessView`'s **Screen/DOM Inspector** tab. |
| **MV3 Browser Extension Bridge + CDP Fallback** | `extension/{manifest.json,background.js,popup.html,popup.js}`<br>`src/clea/tools/extension_bridge.py`<br>`src/clea/tools/cdp_bridge.py` | Zero-banner authenticated `127.0.0.1:8766` bridge (`clea-ext.v1`, 256-bit `extension_bridge.token`, constant-time HMAC, restricted-page detection, seamless `CDPBridge` fallback via `DevToolsActivePort`/`:9222`, unified `b1..bN` refs). Rewriting breaks Chrome/Edge security & zero-banner UX. | Wrap behind `BrowserCapabilityAdapter` emitting structured trajectory metadata (`transport: "mv3_extension" \| "cdp"`, `url`, `element_count`, `restricted_fallback`). |
| **SQLite WAL/FTS5 3-Tier Memory Store** | `src/clea/memory/database.py`<br>`src/clea/memory/store.py`<br>`src/clea/memory/consolidation.py` | Hardened `threading.RLock` + persistent WAL + `wal_checkpoint(TRUNCATE)` on close (`08603b8`), atomic `_daily_log_lock` + `_atomic_replace_file()`, trash undo sidecars (`<sid>.daily.json`), `.legacy_daily_logs_migrated` resurrection guard (`80dddc5`, `7bd971d`). Never touch its storage semantics or mix high-churn run logs into `memory.db`. | Wrap via `MemoryInjectionHook` and `EpisodicSummaryHook`; isolate high-frequency harness events in a **separate `harness.db` WAL** using the same proven `RLock` + `WAL` pattern. |
| **WinRT OCR, Guards, Vision & Voice** | `src/clea/tools/ocr_winrt.py`<br>`src/clea/tools/guards.py`<br>`src/clea/tools/vision.py`<br>`src/clea/surfaces/voice/` | Already cleanly abstracted behind Python `Protocol` / ABC interfaces (`OcrBackend`, `FocusPreconditionBackend`, `MediaVerificationBackend`, `ScreenVisionBackend`, `VoiceBackend`), with WASAPI native-rate negotiation and 1280-sample FIFO framing (`ADR 0007`). | Invoke existing backends unchanged inside `HookPipeline` (`FocusPreconditionHook`, `AfterStateDiffHook`, `VerificationHonestyHook`); wire `VoiceRunner` `run_desktop_task` to emit Harness run events so voice tasks appear live in `HarnessView`. |
| **Electron Hardened Shell & Typed Protocol Codegen** | `ui/electron/{main.ts,preload.ts,paths.ts}`<br>`scripts/gen_ts_types.py` | `contextIsolation: true`, `sandbox: true`, `clea-app://app`, strict CSP, and `--check` drift enforcement are already rock-solid. | Keep Electron preload untouched; add all new Harness capabilities strictly through `src/clea/core/protocol.py` → `scripts/gen_ts_types.py` → `ui/src/protocol/generated.ts`. |

### 5.2 Refactor / Replace Cleanly

| Subsystem | Current Pain Point | Clean Refactor Target |
|---|---|---|
| **Duplicated Guard & Loop Logic (`agent.py` + `task_planner.py`)** | Grounding, circuit breaking, launch dedupe, state-diffing, verification honesty, and compaction are duplicated across 4,450+ lines in two files. | Extract shared `HookPipeline` (`src/clea/core/hooks.py`), `RuntimePolicyEngine` (`src/clea/core/policy.py`), and `ModelRouter` (`src/clea/core/router.py`); both `AgentLoop` and `HarnessEngine`/`TaskPlanner` delegate to them. |
| **Monolithic `CleaDaemon` (`daemon.py`, 6,351 lines)** | Adding Harness RPCs, coalescing, and checkpoint handlers inline would push `daemon.py` past 7,500 lines. | Delegate new RPC groups to cohesive handler modules (`src/clea/harness/rpc.py`) mounted cleanly inside `CleaDaemon`'s dispatch table. |
| **All-30-Tool Chat Prompt in `AgentLoop`** | Every Gemini chat turn pays `~6,716` fixed input tokens/hop even for trivial commands or pure conversation. | Apply goal-scoped tool routing (matching `TaskPlanner`'s optional groups) + local-first routing via `ModelRouter`, and slim overlapping `ui_batch`/`gui_action` schema properties. |
| **Monolithic `ui/src/protocol/store.ts` (2,099 lines)** | Adding live streaming execution timelines, inspector artifacts, and command ring buffers into `useCleaStore` risks re-render storms and maintenance sprawl. | Create dedicated normalized `ui/src/protocol/harnessStore.ts` fed by `CleaClient`'s existing `onEvent` dispatcher for `harness.*` events, leaving `useCleaStore` untouched for Chat/Voice/Memory/Settings. |

---

## 6. Phased PR 1 → PR 4 Roadmap

Each PR is independently mergeable, keeps `ChatView`, `CleaVoice`, and `memory.db` 100% backward-compatible, and ships with deterministic mocked tests (zero live OS hooks, zero `.env` or `%LOCALAPPDATA%\clea` touches).

### PR 1: Declarative Tool Policy, Composable Hook Pipeline & Local-First `ModelRouter`

- **Goal:** Establish the unified backend policy, hook, and local-first routing foundation without changing the UI or breaking any existing RPCs.
- **Files to Create:**
  - `src/clea/core/policy.py` — `ToolPolicyMetadata`, `RuntimePermissionMode` (`supervised`, `auto_workspace_edits`, `auto_safe`, `full_access`), `InteractionMode` (`plan`, `execute`), `RuntimePolicyEngine` (with canonical `workspace_root` containment check).
  - `src/clea/core/hooks.py` — `HookContext`, `HookPipeline`, built-in pre/post/compaction/completion hooks unifying shared guards from `agent.py` & `task_planner.py`.
  - `src/clea/core/router.py` — `ModelRouter`, `RoutingDecision`, token-budget ceiling (`12,288 / 16,384` local), deterministic cloud escalation triggers, and per-run/daily cloud budget tracker.
  - `tests/test_runtime_policy_and_hooks.py` — deterministic unit tests for all 4 permission modes, workspace containment, `plan` mode mutation blocking, hook ordering, and `ModelRouter` local-first vs. escalation decisions.
- **Files to Modify:**
  - `src/clea/tools/registry.py` — add optional `policy: ToolPolicyMetadata | None = None` field to `ToolDefinition` (defaulting safely from `risk_level`; `to_mcp_tool()` unchanged).
  - `src/clea/tools/{windows_os,system_controls,clipboard,file_intel,timers,memory_tools,vision,system_info}.py` — attach declarative `ToolPolicyMetadata` (including `compact_description`, `parallel_safe`, `requires_state_diff`, `effect`).
  - `src/clea/core/agent.py` — adopt `HookPipeline`, `ModelRouter`, and dynamic goal-scoped tool selection (gated behind env flag `CLEA_CHAT_DYNAMIC_TOOLS=1` default-on after tests pass) to cut fixed Gemini input tokens on chat turns.
  - `src/clea/core/task_planner.py` — delegate policy/hook checks to `HookPipeline` & `RuntimePolicyEngine`; slim overlapping `ui_batch`/`gui_action` local schemas.
  - `src/clea/config.py` — add `CLEA_CLOUD_MAX_INPUT_TOKENS_PER_RUN`, `CLEA_CLOUD_DAILY_TOKEN_BUDGET`, `CLEA_ROUTING_MODE` (`local_first` | `local_only` | `cloud`).
- **Protocol Changes:** None (strictly internal backend refactor).
- **Risk & Rollback:** Low risk; `ToolPolicyMetadata` defaults preserve exact legacy `requires_approval()` behavior, and `CLEA_ROUTING_MODE=cloud` / `CLEA_CHAT_DYNAMIC_TOOLS=0` provide instant env rollback.
- **Acceptance Gates:**
  - `uv run --no-sync ruff check .` and `ruff format --check .` pass.
  - `uv run --no-sync pytest tests/test_runtime_policy_and_hooks.py tests/test_planner_local_compat.py tests/test_openai_compat_planner.py tests/test_task_planner_split.py -q` and full `uv run --no-sync pytest -q` pass.
  - `uv run --no-sync python scripts/eval_local_planner.py` achieves `6/6` pass, `100%` valid tool-call rate, `prompt_tokens <= 2,664` on URL goals, and `ollama ps` confirms `qwen3.5:4b` at `100% GPU` / `16384` ctx.

---

### PR 2: Append-Only Trajectory Store (`harness.db`), Coalesced Streaming & `harness.*` Protocol

- **Goal:** Add durable replayable Harness runs, isolated `harness.db` WAL storage, ephemeral `CommandOutputHub`, dual event coalescing, and typed `harness.*` WebSocket RPCs/events.
- **Files to Create:**
  - `src/clea/harness/__init__.py`
  - `src/clea/harness/store.py` — `HarnessEventStore` (`%LOCALAPPDATA%\clea\harness.db` WAL, `RLock`, `busy_timeout=5000`, `wal_checkpoint(TRUNCATE)` on close; `harness_runs` projection + `harness_events` append-only log with cursor pagination `after_sequence` / `before_seq`).
  - `src/clea/harness/output_hub.py` — `CommandOutputHub` in-memory per-run ring buffer (`256 KiB` / `2,048` lines) + `64 KiB` line-aligned persisted tail on command finish.
  - `src/clea/harness/coalescer.py` — `DeltaCoalescer` (`50 ms` text/reasoning flush, immediate terminal flush) and `LiveEventQueueCoalescer` (collapses stale queued `harness.item_updated` frames per `(run_id, item_id)`).
  - `src/clea/harness/engine.py` — `HarnessEngine` wrapping `TaskPlanner`, `HookPipeline`, `RuntimePolicyEngine`, `ModelRouter`, and `HarnessEventStore`; manages concurrent runs, per-run approval futures, `plan → execute` promotion, and mid-flight steering/cancel.
  - `src/clea/harness/rpc.py` — typed RPC handlers for all `harness.*` requests cleanly separated from `daemon.py`.
  - `tests/test_harness_store_and_coalescer.py` & `tests/test_harness_protocol_e2e.py` — WAL lifecycle/close checkpoint tests, `after_sequence` replay parity, coalescer timing/barrier tests, and mocked WS `harness.*` lifecycle tests using `port=0` and `tmp_path`.
- **Files to Modify:**
  - `src/clea/core/protocol.py` — add `"harness"` to `UiView`, add `HarnessInteractionMode`, `HarnessPermissionMode`, `HarnessItemKind`, `HarnessRunSummary`, `HarnessTimelineItem`, `harness.*` Request/Result/Event models, register in `METHOD_RESULTS` and `EventFrame`.
  - `src/clea/core/daemon.py` — instantiate `HarnessEventStore` + `HarnessEngine` on startup, close cleanly (with `wal_checkpoint(TRUNCATE)`) on `stop()`, reconcile orphaned `"running"` harness runs on startup, and dispatch `harness.*` methods to `src/clea/harness/rpc.py`.
  - `scripts/gen_ts_types.py` — export new `harness.*` models.
  - `ui/src/protocol/generated.ts` & `ui/src/protocol/types.ts` — regenerated via `uv run --no-sync python scripts/gen_ts_types.py` (never hand-edited).
- **Risk & Rollback:** Isolated in `src/clea/harness/` and separate `harness.db`; existing `memory.db`, `chat.*`, `voice.*`, and `task.*` RPCs are untouched. Rollback is a clean revert without migrating `memory.db`.
- **Acceptance Gates:**
  - `uv run --no-sync python scripts/gen_ts_types.py --check` passes.
  - `uv run --no-sync pytest tests/test_harness_store_and_coalescer.py tests/test_harness_protocol_e2e.py tests/test_protocol.py -q` and full `pytest -q` pass.
  - `pnpm.cmd --dir ui typecheck` and `pnpm.cmd --dir ui test` pass against regenerated types.

---

### PR 3: Dedicated `HarnessView` Cockpit UI & Normalized `useHarnessStore`

- **Goal:** Ship the separate **Harness / Cockpit** mode in `ui/` (Claude Code vs. Claude Chat separation), leaving `ChatView` lightweight and untouched for regular conversations.
- **Files to Create:**
  - `ui/src/protocol/harnessStore.ts` — normalized Zustand store (`runsById`, `itemsById`, `itemIdsByRun`, `pendingApprovalsByRun`, `commandChunksByItem`, `lastSeqByRun`), tiered `loadShellSnapshot` / `openRun` / `loadOlderHistory`, `rAF`-batched command output, and atomic selector hooks.
  - `ui/src/features/harness/HarnessView.tsx` — top-level 3-pane + collapsible bottom-drawer cockpit layout with resizable right inspector (`RightPanelResizeHandle`) and `startTransition` panel switches.
  - `ui/src/features/harness/RunsSidebar.tsx` — compact runs/workspaces/tasks rail powered by `harness.shell_snapshot` with status badges, verification icons, and `+ New Run`.
  - `ui/src/features/harness/ExecutionTimeline.tsx` + `TimelineItemRow.tsx` — memoized typed timeline renderer (`user_goal`, `plan`, `tool_call`, `browser_action`, `uia_action`, `visual_ground`, `verification`, `approval`, `step_fold`, `compaction`, `summary`) with upward cursor-paged history loading.
  - `ui/src/features/harness/InspectorPanel.tsx` — tabbed right inspector (**Diff**, **Screen / DOM & UIA Refs**, **Context & Token Budget** showing live `qwen3.5:4b` `16K` utilization & cloud spend meter).
  - `ui/src/features/harness/CommandOutputDrawer.tsx` — collapsible bottom drawer for ephemeral `harness.command_output` ring buffers.
  - `ui/src/features/harness/HarnessComposer.tsx` — control-oriented composer (`Plan | Execute` toggle, 4-tier Permission Mode selector, `Auto | Local Only | Cloud` route selector, queued mid-flight `Steer`, inline `ApprovalBanner` reusing two-click destructive confirmation semantics from `ApprovalCard.tsx`).
  - `ui/src/features/harness/HarnessView.test.tsx` & `ui/src/protocol/harnessStore.test.ts` — Vitest + Testing Library tests covering mode separation, atomic updates, approval resolution, steering, and `after_sequence` resync.
- **Files to Modify:**
  - `ui/src/App.tsx` — render `<HarnessView />` when `activeView === "harness"` (leaving `ChatView`, `ActivityView`, `MemoryView`, `SettingsView`, `VoiceView` intact).
  - `ui/src/features/sidebar/Sidebar.tsx` & `ui/src/features/command-palette/CommandPalette.tsx` — add `Harness` navigation item and command-palette shortcut (`Ctrl+K` → "Open Harness Cockpit").
  - `ui/src/protocol/store.ts` — forward `harness.*` events from `CleaClient` `onEvent` directly into `useHarnessStore.getState().applyHarnessEvent(event)` (single 3-line bridge; zero harness state stored in `useCleaStore`).
  - `ui/src/features/chat/ChatView.tsx` — add unobtrusive **"Open in Harness"** / **"Promote to Harness"** action for multi-step requests (does not embed cockpit chrome in `ChatView`).
- **Protocol Changes:** None (consumes PR 2's `harness.*` contract).
- **Risk & Rollback:** `HarnessView` is an additive view behind `activeView === "harness"`; `ChatView` and Electron preload (`ui/electron/preload.ts`) remain unchanged. Rebuild `ui/out/` and `ui/dist/` with `pnpm.cmd --dir ui build` before manual Electron inspection (never launch Electron HUD from agent shells).
- **Acceptance Gates:**
  - `pnpm.cmd --dir ui typecheck`, `pnpm.cmd --dir ui lint`, `pnpm.cmd --dir ui format:check`, `pnpm.cmd --dir ui test`, and `pnpm.cmd --dir ui build` all pass cleanly.
  - Verified render test confirms streaming `harness.item_delta` into item `N` does not trigger re-renders in `ChatView` or unrelated `TimelineItemRow` siblings.

---

### PR 4: Git Checkpoints, Worktree Isolation, Voice Live Handoff & Scale Hardening

- **Goal:** Complete the Antigravity operator loop with reversible git checkpoints, optional isolated worktree runs, seamless `CleaVoice` → `HarnessView` visibility, and large-run UI virtualization/worker offloading.
- **Files to Create:**
  - `src/clea/harness/checkpoints.py` — `CheckpointService` capturing lightweight git refs (`from_ref`..`to_ref`) per mutating workspace turn, computing bounded unified diffs (`harness.checkpoint_diff`), and supporting explicit two-click destructive rollback (`harness.checkpoint_rollback`).
  - `src/clea/harness/worktrees.py` — optional isolated Windows git worktree manager honoring Clea's NTFS junction discipline (`.venv` / `ui\node_modules` junctioned safely without corrupting master or leaking editable `.pth`).
  - `ui/src/features/harness/workers/diffWorker.ts` & `ui/src/features/harness/workers/workerRpc.ts` — typed off-main-thread diff/syntax tokenization worker (`AbortSignal` cancellation + `key` superseding, modeled on T3 Code's `worker-rpc`, REA `ev_8e759091...`) activated for large diffs (`> 500` lines).
  - `tests/test_harness_checkpoints_and_voice_handoff.py` — mocked git repo checkpoint/rollback tests + voice `run_desktop_task` → Harness live event visibility tests.
- **Files to Modify:**
  - `src/clea/core/protocol.py` & `scripts/gen_ts_types.py` → `ui/src/protocol/generated.ts` — add `harness.checkpoint_diff`, `harness.checkpoint_rollback`, and `harness.checkpoint_captured`.
  - `src/clea/harness/engine.py` & `src/clea/harness/rpc.py` — wire `CheckpointService` into `on_run_complete` hook; expose voice-originated `task.run` executions as live `HarnessRun` records so users can inspect, steer, or approve voice-delegated tasks in `HarnessView`.
  - `ui/src/features/harness/ExecutionTimeline.tsx` & `ui/src/features/harness/InspectorPanel.tsx` — add windowed virtualization for >100-item timelines and checkpoint diff/rollback controls in the **Diff** inspector tab.
  - `scripts/eval_local_planner.py` — add optional `--replay-trajectory <jsonl>` mode to benchmark local `qwen3.5:4b` against exported real Harness trajectories.
- **Risk & Rollback:** Checkpoints and worktrees are strictly opt-in per workspace run (`workspace_path` set); rollback requires explicit destructive confirmation and verifies clean/expected target ref before mutating git state.
- **Acceptance Gates:**
  - Full verification suite passes: `uv run --no-sync ruff check .`, `ruff format --check .`, `python scripts/gen_ts_types.py --check`, `uv run --no-sync pytest -q`, `pnpm.cmd --dir ui typecheck`, `lint`, `format:check`, `test`, `build`.
  - `uv run --no-sync python scripts/eval_local_planner.py` + `ollama ps` confirm `6/6` pass, `100% GPU`, `16384` ctx, `<= 4.2 GB` VRAM.
  - Zero modifications to `.env`, `%LOCALAPPDATA%\clea\*`, or live desktop state.

---

## 7. Non-Negotiable Invariants Preserved Throughout Transition

1. **Hub-and-Spoke Localhost Only:** `CleaDaemon` (`127.0.0.1:8765`), `ExtensionBridge` (`127.0.0.1:8766`), Ollama (`127.0.0.1:11434`), Vite (`127.0.0.1:5173`). Zero `0.0.0.0` listeners; surfaces remain protocol-only clients.
2. **Strictly Generalized Desktop Automation & Verification-First Honesty:** Zero app-specific hacks; never report success when `goal_verified` is `false`; stop immediately on `user_interrupted` or `focus_lost`; never log raw secrets, clipboard credentials, or typed passwords to `audit.jsonl` or `harness.db`.
3. **SQLite WAL Safety & Memory Isolation:** `memory.db` keeps its `RLock`, `WAL`, `wal_checkpoint(TRUNCATE)`, atomic daily-log pruning, undo sidecars, and `.legacy_daily_logs_migrated` guard; high-frequency harness runs write only to isolated `harness.db`; daemon restarts always wait `>= 2 s` between stop and start.
4. **6 GB VRAM / 16K Context Discipline:** `qwen3.5:4b` remains `100% GPU` (`3.4 GB` @ `16384` ctx, `reasoning_effort="none"`, `temp=0.1`); never exceed the `12,288`-token local prompt ceiling or pull larger local models that spill onto CPU/RAM.
5. **Electron & UI Build Hygiene:** Always regenerate `ui/src/protocol/generated.ts` via `scripts/gen_ts_types.py` (never hand-edit) and rebuild `ui/out/` + `ui/dist/` via `pnpm.cmd --dir ui build`; never launch Electron HUD from agent shells.
