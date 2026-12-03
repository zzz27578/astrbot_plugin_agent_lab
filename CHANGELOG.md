# Changelog

All notable changes to **Agent Lab** (`astrbot_plugin_agent_lab`) will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.2.1] - 2026-12-04

### Fixed
- **AstrBot Marketplace Logging Compliance**:
  - Replaced all Python stdlib `import logging` + `logging.getLogger(...)` usage in `main.py`, `agent_lab/bridge.py`, `agent_lab/engine.py`, `agent_lab/context_engine.py`, and `agent_lab/webui_api.py` with `from astrbot.api import logger`, aligning with AstrBot's plugin marketplace guidelines and per-plugin log level routing.
  - Added a minimal stdlib-free `astrbot.api.logger` fallback shim in `scripts/preview_webui.py` to keep zero-AstrBot local WebUI preview working.
  - Updated logging assertions in `tests/test_s1_daily_isolation.py` and `tests/test_s8_v101_crash_and_planning_fixes.py` to capture module `logger` calls directly instead of relying on `logging`/`caplog`.

## [1.2.0] - 2026-12-02

### Changed
- **AstrBot 4.30.0 Pure Adaptation**:
  - Updated `agent_lab/bridge.py` to import `FunctionToolExecutor` directly from `astrbot.core.astr_agent_runtime.tool_executor`, `AstrAgentContext` from `astrbot.core.astr_agent_runtime.context`, and `workspace_root_for_context` from `astrbot.core.astr_agent_runtime.tools.computer_tools.util`, removing all legacy pre-4.30 module paths.
  - Updated `_AstrFunctionToolExecutor._get_runtime_computer_tools(runtime, booter)` call to match AstrBot 4.30.0's two-argument signature (eliminating silent `TypeError` degradation when collecting runtime computer tools).
  - Updated `_safe_local_grep` to enforce AstrBot 4.30.0's role-keyed `computer_use_local_permissions` policy (`filesystem_scope`: `none` / `workspace` / `host`).
  - Removed deprecated `@register(...)` decorator in `main.py` in favor of pure `metadata.yaml` + `class AgentLabPlugin(Star)`, eliminating AstrBot 4.30.0 `DeprecationWarning`.
  - Updated `metadata.yaml` with `astrbot_version: ">=4.30.0,<5"`, `category: agent`, and `links`.
  - Updated `tests/test_s2_permissions_security.py` to `astrbot.core.astr_agent_runtime.tools.computer_tools.util` and added AstrBot 4.30.0 runtime bridge regression coverage.

## [1.1.1] - 2026-12-02

### Removed
- **Compact Persona Truncation (`compact_persona`)**: Removed the `compact_persona` profile field, the 300-character persona truncation path in `format_persona_prompt`, backend API handling (`webui_api.py` / `bridge.py`), and the WebUI toggle (`#prof-compact-persona`). Background isolated tasks now always preserve the source Bot's full persona inside the immutable KV-cached static system prompt prefix to maintain consistent Bot identity.
- Legacy `profiles.json` files containing `"compact_persona"` remain safely loadable (unknown key ignored) and are cleaned up on next save.

## [1.1.0] - 2026-12-01

### Added
- **Workspace-First Resolution & Root Deduplication**:
  - Prioritize explicit `execution_cwd` override and `project.workspace_dir` over session fallback (`session_workspace_root`) in `TaskEngine` and `agent_lab_start_task`.
  - Automatically sync `project.workspace_dir` into `execution_settings.roots` via `_sync_workspace_dir_roots`, and eliminate duplicate `scope_roots` approval prompts when paths are already authorized.
  - Added `/dev/null` (`nul`) harmless device path whitelist, safe read-only shell command allowance in `standard` mode, glob static-prefix boundary validation, and normalized argument matching in `matches_approved_call`.
- **Accurate Usage Metering, Cache Telemetry & Deduplicated Logging**:
  - Track `cached_tokens`, `input_uncached_tokens`, `tool_calls_ok`, `tool_calls_failed`, `tool_calls_blocked`, and `tool_calls_control` across `UsageTotals`, `MeteredProvider`, and `TaskEngine.finish_task`.
  - Deduplicate `events.jsonl` journal records by `call_id` during reconciliation, record `review_blocked` and `control` categories accurately, and detect tool traceback/error output even when `is_error` is unset.
  - Display project-level and per-task token rollups with cache hit percentage in WebUI (`usage_rollup` & `classic-view.js`).
- **Context Slimming & KV Cache Protection**:
  - Added Profile controls `core_tools_only` (default `true`), `compact_persona` (default `true`), `include_host_skills` (default `false`), `editable_guidance_prompt`, and `ContinuityConfig.min_handoff_ratio` (default `0.6`).
  - Added large file read auto-degrade (returns first 150 lines with `offset`/`limit` guidance on size overflow), actionable `astrbot_file_edit_tool` mismatch hints, and paragraph-boundary summary truncation (`_truncate_boundary`).
  - Added transient LLM error retry (`_is_transient_llm_error`) and complete message group sanitization (`_sanitize_complete_groups`).
- **Low-Friction Approval Workflows**:
  - Added three-tier `approval_policy` (`lightweight` / `standard` / `strict`) on Profiles; `lightweight` auto-approves plans and refreshes `_turn_fences` in-place so the same turn continues executing immediately with an identical toolset name list.
  - Added `tool_batch` one-shot multi-operation approval (1–20 operations) with factual `approved_receipts`.
- **WebUI Management & Preview**:
  - Added `delete_task`, `delete_project` (cleaning ended fences and active task pointers), and `preview_system_prompt` actions across `AgentLabStore`, `TaskEngine`, `WebUIController`, and `pages/agent-lab/`.

### Changed
- **Single-Snapshot Wake Context**: Replaced SHA-256 wake diffing with a single `last_wake_snapshot.json` (`full` / `delta` / `minimal` wake modes), omitting redundant fields (`session_workspace_root`, outside `candidate_scope_roots` in `executing`, empty `current_step_id`, and zero counters).
- **Tighter Ingress & Slimmer Payloads**: Lowered default `ingress_cap_bytes` to `12_288` (12 KiB), skipped disk spill for tiny tool outputs (`< 1024` bytes), and slimmed `task_progress` / `task_finish` return payloads.
- **Post-Simulation Optimizations**: Prevented `task_progress(status="running")` from triggering premature stage handoffs; updated `_CORE_PROTOCOL_LINES` and `DEFAULT_GUIDANCE_PROMPT` to discourage manual backup copies on small/Git-tracked edits and encourage parallel read-only calls.

### Removed
- **Overly Rigid & Defensive Checks**:
  - Removed SHA-256 output hashing in `ProgressGuard` (replaced with lightweight length + head/tail fingerprint) and relaxed `OVERLAP_WARN_AT`.
  - Removed overly strict `DeliveryVerifier` rules requiring modified filenames in final summaries and mandatory separate post-write read/command verification when steps are `done`/`completed`/`skipped`.
  - Removed SHA-256 wake diffing complexity in `context_engine.py`.

## [1.0.1] - 2026-11-30

### Added
- **Bounded Search & Grep OOM Protection**: Hard-rejected degenerate search patterns and dangerous system-root scans; added bounded streaming `_rg_local_grep` and pure-Python `_python_local_grep` fallback when `rg` is unavailable.
- **Planning Read-Only Autonomy & Scope Control**: Added `scope_roots` and `brief` parameters to `agent_lab_start_task` / `start_task`; allowed safe cross-directory read-only exploration during `planning` while keeping writes strictly gated until approval.
- **Crash Recovery & Reconciliation**: Reconciled post-crash token usage from `events.jsonl`, marked dangling `started` calls as `unknown`, and added UTF-8 BOM tolerant JSON reading plus private-message failure warnings.
- **Regression Suite**: Added 17 regression tests (`tests/test_s8_v101_crash_and_planning_fixes.py`).

### Fixed
- Rejected unknown explicit `profile_id` values with clear error messages listing available profiles instead of silently falling back to `full_autonomous`.

## [1.0.0] - 2026-11-29

### Added
- **Hidden Isolated Long-Task Toolbox**: Zero daily-chat skill pollution (idle state exposes only `agent_lab_start_task` + minimal prompt hint; active control tools appear dynamically and retract on completion) with automatic legacy `v0.4.x` `agent-mode` global skill deactivation.
- **Two-Phase Lifecycle & Single-Source-of-Truth Storage**: `planning` → `executing` state machine backed by compact `meta.json` (`< 5 KB`), O(1) append-only `events.jsonl`, and immutable terminal fences (`ended/<task_id>.json`).
- **Profile System, Permissions & Encrypted Vault**: Profile-centric tool/plugin/budget/continuity management, path & AST/shell permission guards with one-shot parameter-bound approvals, and Fernet-encrypted credential vault with multi-encoding secret redaction.
- **Cache-Friendly Context Engine & Guards**: Static system prompt prefix, archive-first handoff compaction (`ContextCompactor` / `StageContextManager`), `ProgressGuard`, and `DeliveryVerifier`.
- **Dual-Entry Classic WebUI**: Unified `WebUIController` and optional token-protected `StandaloneWebUIServer` shared with AstrBot Dashboard (`pages/agent-lab/`), plus `scripts/preview_webui.py`.
