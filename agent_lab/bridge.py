"""AstrBot bridge for Agent Lab v1.2.0.

Handles:
- Isolated per-task toolset construction (never mutating global ToolManager tools)
- Tool execution with terminal/active/fence checks, one-shot approval matching,
  credential env injection (never logged), secret redaction, truncation, and O(1) JSONL journaling
- Approved tool_batch one-shot execution & factual receipts
- Strictly static system prompt + incremental wake message + MeteredProvider + ToolLoopAgentRunner
"""
from __future__ import annotations

import asyncio
import base64
import copy
import inspect
import json
import logging
import os
import re
import shlex
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .context_engine import (
    TASK_CONTROL_TOOL_SCHEMAS,
    ContextCompactor,
    HandoffError,
    StageContextManager,
    build_static_system_prompt,
    estimate_tokens,
    prepare_wake_message,
    truncate_tool_output,
)
from .guards import (
    format_host_skills_prompt,
    format_persona_prompt,
    resolve_source_persona,
)
from .models import Profile, TaskMeta, UsageTotals, new_id, now_iso
from .permissions import (
    CODE_TOOLS,
    CONTROL_TOOL_NAMES,
    DAILY_TOOL_NAMES,
    READ_TOOLS,
    WRITE_TOOLS,
    _PYTHON_TOOLS,
    _SHELL_TOOLS,
    _check_search_resource_safety,
    _is_sensitive_path,
    assess_call,
    execution_roots,
    is_sensitive_path,
    matches_approved_call,
    read_only_call,
)


logger = logging.getLogger("astrbot_plugin_agent_lab.bridge")


class ExecutionStopped(RuntimeError):
    """Raised when task execution is stopped, ended, or superseded by a fence change."""


class OperationBlocked(RuntimeError):
    """Raised when a tool call is denied or requires explicit approval."""


class BudgetExceeded(RuntimeError):
    """Raised when token or step budget is exhausted."""


# ── Optional AstrBot runtime imports with clean test fallbacks ───────────────

try:
    from mcp.types import CallToolResult as _MCPCallToolResult
    from mcp.types import TextContent as _MCPTextContent
except Exception:  # pragma: no cover - fallback in minimal test envs
    _MCPCallToolResult = None
    _MCPTextContent = None

try:
    from astrbot.core.agent.hooks import BaseAgentRunHooks as _AstrBaseAgentRunHooks
    from astrbot.core.agent.run_context import ContextWrapper as _AstrContextWrapper
    from astrbot.core.agent.runners.tool_loop_agent_runner import (
        ToolLoopAgentRunner as _AstrToolLoopAgentRunner,
    )
    from astrbot.core.agent.tool import FunctionTool as _AstrFunctionTool
    from astrbot.core.agent.tool import ToolSet as _AstrToolSet
    from astrbot.core.agent.tool_executor import (
        BaseFunctionToolExecutor as _AstrBaseFunctionToolExecutor,
    )
    from astrbot.core.astr_agent_runtime.context import (
        AstrAgentContext as _AstrAgentContext,
    )
    from astrbot.core.astr_agent_runtime.tool_executor import (
        FunctionToolExecutor as _AstrFunctionToolExecutor,
    )
    from astrbot.core.message.message_event_result import (
        MessageChain as _AstrMessageChain,
    )
    from astrbot.core.provider.entities import ProviderRequest as _AstrProviderRequest
except Exception:  # pragma: no cover - fallback in minimal test envs
    _AstrBaseAgentRunHooks = object
    _AstrContextWrapper = None
    _AstrToolLoopAgentRunner = None
    _AstrFunctionTool = None
    _AstrToolSet = None
    _AstrBaseFunctionToolExecutor = object
    _AstrAgentContext = None
    _AstrFunctionToolExecutor = None
    _AstrMessageChain = None
    _AstrProviderRequest = None


@dataclass
class _CompatFunctionTool:
    name: str
    description: str = ""
    parameters: dict[str, Any] = field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    handler: Any = None
    active: bool = True
    is_background_task: bool = False

    async def run(self, *args: Any, **kwargs: Any) -> Any:
        if callable(self.handler):
            res = self.handler(*args, **kwargs)
            if inspect.isawaitable(res):
                return await res
            return res
        raise NotImplementedError(f"Tool {self.name} has no handler")


@dataclass
class _CompatToolSet:
    tools: list[Any] = field(default_factory=list)

    def empty(self) -> bool:
        return len(self.tools) == 0

    def add_tool(self, tool: Any) -> None:
        for i, existing in enumerate(self.tools):
            if getattr(existing, "name", "") == getattr(tool, "name", ""):
                self.tools[i] = tool
                return
        self.tools.append(tool)

    def remove_tool(self, name: str) -> None:
        self.tools = [t for t in self.tools if getattr(t, "name", "") != name]

    def get_tool(self, name: str) -> Any | None:
        for t in self.tools:
            if getattr(t, "name", "") == name:
                return t
        return None

    def names(self) -> list[str]:
        return [getattr(t, "name", "") for t in self.tools if getattr(t, "name", "")]

    def __iter__(self):
        return iter(self.tools)

    def __len__(self) -> int:
        return len(self.tools)


def _make_tool_result(text: str, *, is_error: bool = False) -> Any:
    if _MCPCallToolResult is not None and _MCPTextContent is not None:
        return _MCPCallToolResult(
            content=[_MCPTextContent(type="text", text=text)],
            isError=is_error,
        )
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


def _extract_result_text(result: Any) -> tuple[str, bool]:
    if result is None:
        return "", False
    if isinstance(result, str):
        return result, False
    if isinstance(result, list):
        parts: list[str] = []
        is_err = False
        for item in result:
            t, e = _extract_result_text(item)
            if t:
                parts.append(t)
            is_err = is_err or e
        return "\n".join(parts), is_err
    is_err = bool(getattr(result, "isError", False))
    content = getattr(result, "content", None)
    if isinstance(result, dict):
        is_err = bool(result.get("isError", False))
        content = result.get("content", result)
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                if item.get("text") is not None:
                    parts.append(str(item["text"]))
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
            elif hasattr(item, "text") and getattr(item, "text") is not None:
                parts.append(str(getattr(item, "text")))
            else:
                parts.append(str(item))
        return "\n".join(parts), is_err
    if isinstance(result, dict):
        return json.dumps(result, ensure_ascii=False), is_err
    return str(result), is_err


def _clone_tool(tool: Any) -> Any:
    """Shallow-copy a tool object so global ToolManager entries are never mutated."""
    try:
        return copy.copy(tool)
    except Exception:
        return _CompatFunctionTool(
            name=str(getattr(tool, "name", "")),
            description=str(getattr(tool, "description", "")),
            parameters=copy.deepcopy(
                getattr(tool, "parameters", None)
                or {"type": "object", "properties": {}}
            ),
            handler=getattr(tool, "handler", None),
            active=bool(getattr(tool, "active", True)),
            is_background_task=bool(getattr(tool, "is_background_task", False)),
        )


def _tool_plugin_id(tool: Any, context: Any = None) -> str:
    for attr in ("star_name", "plugin_name", "module_name"):
        val = getattr(tool, attr, None)
        if val:
            return str(val).strip()
    mod_path = str(getattr(tool, "handler_module_path", "") or "")
    if not mod_path and getattr(tool, "handler", None) is not None:
        mod_path = str(getattr(tool.handler, "__module__", "") or "")
    if mod_path and context is not None and hasattr(context, "get_all_stars"):
        try:
            for star in context.get_all_stars() or []:
                sname = str(getattr(star, "name", "") or "")
                smod = str(getattr(star, "module_path", "") or "")
                if sname and (
                    (smod and smod in mod_path)
                    or f".{sname}." in mod_path
                    or mod_path.endswith(f".{sname}")
                ):
                    return sname
        except Exception:
            pass
    return mod_path


def _is_safe_planning_tool(tool: Any, profile: Profile) -> bool:
    name = str(getattr(tool, "name", "") or "")
    if not name:
        return False
    if name in WRITE_TOOLS or name in CODE_TOOLS:
        return name in READ_TOOLS
    if name in READ_TOOLS:
        return True
    override = profile.tool_risk_overrides.get(name, "")
    if override in {"work", "high"}:
        return False
    if override == "safe":
        return True
    lower = name.lower()
    mutating_hints = (
        "write",
        "edit",
        "delete",
        "remove",
        "create",
        "update",
        "exec",
        "shell",
        "python",
        "run",
        "send",
        "post",
        "upload",
        "click",
        "type",
        "install",
        "modify",
        "patch",
    )
    return not any(h in lower for h in mutating_hints)


_CORE_TOOL_PREFIXES = (
    "astrbot_file_",
    "astrbot_grep",
    "astrbot_list_",
    "astrbot_find_",
    "astrbot_execute_",
    "file_",
    "read_file",
    "write_file",
    "edit_file",
    "grep",
    "glob",
    "list_dir",
    "shell",
    "python",
    "bash",
    "run_command",
)

_RETRY_BACKOFF_SECONDS = (1.0, 2.0)
_TRANSIENT_HTTP_STATUSES = frozenset({429, 502, 503, 504})
_NON_RETRYABLE_HTTP_STATUSES = frozenset({400, 401, 403, 404, 422})
_TOOL_ERROR_PREFIX_RE = re.compile(
    r"^(?:Error reading file:|Error editing file:|Error writing file:|Command completed with exit code [1-9]\d*)",
    re.MULTILINE,
)
_TOOL_ERROR_JSON_RE = re.compile(r'"status"\s*:\s*"failed"')
_TOOL_ERROR_BODY_RE = re.compile(
    r"(?:Traceback \(most recent call last\):|ModuleNotFoundError:|FileNotFoundError:|\[Errno |FAILED \()",
)


def _is_core_engineering_tool(tool_name: str) -> bool:
    name = str(tool_name or "").strip()
    if not name:
        return False
    if name in READ_TOOLS or name in WRITE_TOOLS or name in CODE_TOOLS:
        return True
    return name.lower().startswith(_CORE_TOOL_PREFIXES)


def _first_line_summary(text: str, limit: int = 200) -> str:
    for line in str(text or "").splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:limit]
    return str(text or "").strip()[:limit]


def _detect_tool_text_error(text: str) -> tuple[bool, str]:
    """Detect non-isError failure strings emitted by AstrBot computer tools."""
    raw = str(text or "").strip()
    if not raw:
        return False, ""
    if _TOOL_ERROR_PREFIX_RE.search(raw) or _TOOL_ERROR_JSON_RE.search(raw):
        return True, _first_line_summary(raw, 200)
    match = _TOOL_ERROR_BODY_RE.search(raw)
    if match:
        # Prefer the line containing the matched error marker if it's more specific.
        for line in raw.splitlines():
            if match.group(0) in line:
                return True, line.strip()[:200]
        return True, _first_line_summary(raw, 200)
    return False, ""


def _is_transient_llm_error(exc: BaseException) -> bool:
    """Return True only for transient upstream network/timeout/rate-limit/5xx errors."""
    if isinstance(exc, (BudgetExceeded, ExecutionStopped, OperationBlocked, asyncio.CancelledError)):
        return False
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is not None:
        try:
            code = int(status)
        except (TypeError, ValueError):
            code = 0
        if code in _NON_RETRYABLE_HTTP_STATUSES:
            return False
        if code in _TRANSIENT_HTTP_STATUSES:
            return True

    if isinstance(exc, (ConnectionError, TimeoutError, asyncio.TimeoutError)):
        return True

    cls_name = type(exc).__name__.lower()
    if any(
        tok in cls_name
        for tok in (
            "apiconnectionerror",
            "apitimeouterror",
            "ratelimiterror",
            "serviceunavailableerror",
            "internalservererror",
            "connecterror",
            "readtimeout",
            "writetimeout",
            "pooltimeout",
            "remoteprotocolerror",
            "serverdisconnectederror",
        )
    ):
        return True

    msg = str(exc or "").lower()
    if any(tok in msg for tok in ("400", "401", "403", "invalid_api_key", "unauthorized", "forbidden")):
        return False
    return any(
        tok in msg
        for tok in (
            "429",
            "502",
            "503",
            "504",
            "rate limit",
            "too many requests",
            "bad gateway",
            "service unavailable",
            "gateway timeout",
            "timed out",
            "connection reset",
            "connection aborted",
            "connection refused",
        )
    )


def _merge_usage_totals(dst: UsageTotals, src: UsageTotals) -> bool:
    """Merge newer/larger counters and non-zero gauges from src into dst."""
    changed = False
    for f in (
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cached_tokens",
        "input_uncached_tokens",
        "llm_calls",
        "unreported_calls",
        "tool_calls",
        "tool_calls_ok",
        "tool_calls_failed",
        "tool_calls_blocked",
        "tool_calls_control",
        "ticks_used",
        "handoff_count",
    ):
        cur = int(getattr(dst, f) or 0)
        incoming = int(getattr(src, f) or 0)
        if incoming > cur:
            setattr(dst, f, incoming)
            changed = True
    for g in (
        "last_context_chars",
        "last_estimated_tokens",
        "last_handoff_chars",
        "last_handoff_tokens",
    ):
        cur = int(getattr(dst, g) or 0)
        incoming = int(getattr(src, g) or 0)
        if incoming > 0 and incoming != cur:
            setattr(dst, g, incoming)
            changed = True
    return changed


def _sanitize_complete_groups(messages: list[Any]) -> list[dict[str, Any]]:
    """Convert runner messages to dicts and drop trailing incomplete tool-call groups."""
    serialized: list[dict[str, Any]] = []
    for msg in messages:
        if isinstance(msg, dict):
            d = copy.deepcopy(msg)
        elif hasattr(msg, "model_dump"):
            d = msg.model_dump()
        elif hasattr(msg, "to_dict"):
            d = msg.to_dict()
        else:
            continue
        if d.get("role") == "system":
            continue
        serialized.append(d)

    # Walk from end and ensure no dangling assistant tool_calls without matching tool replies.
    while serialized:
        last = serialized[-1]
        if last.get("role") == "assistant" and last.get("tool_calls"):
            serialized.pop()
            continue
        break

    # Verify any open assistant tool_calls group has all expected tool_call_id responses.
    pending_ids: list[str] = []
    group_start = -1
    for idx, msg in enumerate(serialized):
        role = msg.get("role")
        if role == "assistant" and msg.get("tool_calls"):
            pending_ids = []
            group_start = idx
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("id"):
                    pending_ids.append(str(tc["id"]))
        elif role == "tool" and pending_ids:
            tc_id = str(msg.get("tool_call_id") or "")
            if tc_id in pending_ids:
                pending_ids.remove(tc_id)
            if not pending_ids:
                group_start = -1
        elif pending_ids and role != "tool":
            # Incomplete group followed by another message -> truncate from group_start
            serialized = serialized[:group_start]
            pending_ids = []
            break
    if pending_ids and group_start >= 0:
        serialized = serialized[:group_start]
    return serialized


# ── MeteredProvider ──────────────────────────────────────────────────────────

class MeteredProvider:
    """Proxy around an AstrBot Provider enforcing token budgets & logging usage."""

    def __init__(
        self,
        provider: Any,
        *,
        store: Any,
        task: TaskMeta,
        max_total_tokens: int = 0,
        max_tokens_per_tick: int = 0,
    ) -> None:
        self._provider = provider
        self._store = store
        self._task = task
        self._max_total_tokens = int(max_total_tokens or 0)
        self._max_tokens_per_tick = int(max_tokens_per_tick or 0)
        self._tick_tokens = 0
        self.provider_config = getattr(provider, "provider_config", {}) or {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._provider, name)

    def _check_budget_before(self) -> None:
        if self._store.is_ended(self._task.task_id):
            raise ExecutionStopped("任务已结束。")
        if self._max_total_tokens > 0 and self._task.usage.total_tokens >= self._max_total_tokens:
            raise BudgetExceeded(
                f"已达到任务总 Token 上限 ({self._task.usage.total_tokens}/{self._max_total_tokens})。"
            )
        if self._max_tokens_per_tick > 0 and self._tick_tokens >= self._max_tokens_per_tick:
            raise BudgetExceeded(
                f"已达到单轮 Token 上限 ({self._tick_tokens}/{self._max_tokens_per_tick})。"
            )

    def _record_response_usage(self, resp: Any) -> None:
        if resp is None or getattr(resp, "is_chunk", False):
            return
        usage = getattr(resp, "usage", None)
        self._task.usage.llm_calls += 1
        if usage is None:
            self._task.usage.unreported_calls += 1
            prompt_toks = 0
            cached_toks = 0
            uncached_toks = 0
            comp_toks = 0
            total_toks = 0
        else:
            cached_toks = max(0, int(getattr(usage, "input_cached", 0) or 0))
            input_other = max(0, int(getattr(usage, "input_other", 0) or 0))
            prompt_toks = int(getattr(usage, "input", 0) or (input_other + cached_toks))
            uncached_toks = max(0, prompt_toks - cached_toks)
            comp_toks = int(getattr(usage, "output", 0) or 0)
            total_toks = int(getattr(usage, "total", 0) or (prompt_toks + comp_toks))
            self._task.usage.prompt_tokens += prompt_toks
            self._task.usage.cached_tokens += cached_toks
            self._task.usage.input_uncached_tokens += uncached_toks
            self._task.usage.completion_tokens += comp_toks
            self._task.usage.total_tokens += total_toks
            self._tick_tokens += total_toks
            if prompt_toks > 0:
                self._task.usage.last_estimated_tokens = prompt_toks

        self._store.append_event(
            self._task.umo,
            self._task.task_id,
            "usage",
            {
                "prompt_tokens": prompt_toks,
                "cached_tokens": cached_toks,
                "input_uncached_tokens": uncached_toks,
                "completion_tokens": comp_toks,
                "total_tokens": total_toks,
                "tick_tokens": self._tick_tokens,
                "cumulative_tokens": self._task.usage.total_tokens,
                "reported": usage is not None,
            },
        )
        if self._max_total_tokens > 0 and self._task.usage.total_tokens >= self._max_total_tokens:
            raise BudgetExceeded(
                f"已达到任务总 Token 上限 ({self._task.usage.total_tokens}/{self._max_total_tokens})。"
            )
        if self._max_tokens_per_tick > 0 and self._tick_tokens >= self._max_tokens_per_tick:
            raise BudgetExceeded(
                f"已达到单轮 Token 上限 ({self._tick_tokens}/{self._max_tokens_per_tick})。"
            )

    async def text_chat(self, *args: Any, **kwargs: Any) -> Any:
        self._check_budget_before()
        last_exc: Exception | None = None
        for attempt in range(len(_RETRY_BACKOFF_SECONDS) + 1):
            if attempt > 0:
                if self._store.is_ended(self._task.task_id):
                    raise ExecutionStopped("任务已结束。")
                await asyncio.sleep(_RETRY_BACKOFF_SECONDS[attempt - 1])
            try:
                resp = await self._provider.text_chat(*args, **kwargs)
                self._record_response_usage(resp)
                return resp
            except Exception as exc:
                last_exc = exc
                if attempt >= len(_RETRY_BACKOFF_SECONDS) or not _is_transient_llm_error(exc):
                    raise
                logger.warning(
                    "[AgentLab] Transient LLM error (attempt %d/%d, task=%s): %r",
                    attempt + 1,
                    len(_RETRY_BACKOFF_SECONDS) + 1,
                    self._task.task_id,
                    exc,
                )
        assert last_exc is not None
        raise last_exc

    async def text_chat_stream(self, *args: Any, **kwargs: Any):
        self._check_budget_before()
        for attempt in range(len(_RETRY_BACKOFF_SECONDS) + 1):
            if attempt > 0:
                if self._store.is_ended(self._task.task_id):
                    raise ExecutionStopped("任务已结束。")
                await asyncio.sleep(_RETRY_BACKOFF_SECONDS[attempt - 1])
            yielded_any = False
            try:
                async for chunk in self._provider.text_chat_stream(*args, **kwargs):
                    yielded_any = True
                    self._record_response_usage(chunk)
                    yield chunk
                return
            except Exception as exc:
                if yielded_any or attempt >= len(_RETRY_BACKOFF_SECONDS) or not _is_transient_llm_error(exc):
                    raise
                logger.warning(
                    "[AgentLab] Transient LLM stream error (attempt %d/%d, task=%s): %r",
                    attempt + 1,
                    len(_RETRY_BACKOFF_SECONDS) + 1,
                    self._task.task_id,
                    exc,
                )


# ── Custom Runner Executor & Hooks ───────────────────────────────────────────

class _TaskToolExecutor(_AstrBaseFunctionToolExecutor):  # type: ignore[misc]
    def __init__(self, bridge: AstrBotBridge, task_id: str, runner: Any = None) -> None:
        self.bridge = bridge
        self.task_id = task_id
        self.runner = runner

    async def execute(self, tool: Any, run_context: Any, **tool_args: Any):
        event = getattr(getattr(run_context, "context", None), "event", None)
        try:
            results = await self.bridge.invoke_tool(
                event, tool, dict(tool_args), self.task_id
            )
            for item in results:
                yield item
        except OperationBlocked as exc:
            yield _make_tool_result(str(exc), is_error=True)
        except (ExecutionStopped, BudgetExceeded) as exc:
            if self.runner is not None and hasattr(self.runner, "request_stop"):
                self.runner.request_stop()
            yield _make_tool_result(str(exc), is_error=True)


class _TaskAgentHooks(_AstrBaseAgentRunHooks):  # type: ignore[misc]
    def __init__(self, bridge: AstrBotBridge, task_id: str, runner: Any = None) -> None:
        self.bridge = bridge
        self.task_id = task_id
        self.runner = runner

    async def on_tool_end(
        self,
        run_context: Any,
        tool: Any,
        tool_args: dict[str, Any] | None,
        tool_result: Any,
    ) -> None:
        if self.bridge.engine.store.is_ended(self.task_id):
            if self.runner is not None and hasattr(self.runner, "request_stop"):
                self.runner.request_stop()
            return
        task = self.bridge.engine.store.find_task_by_id(self.task_id)
        if not task or task.status != "running":
            if self.runner is not None and hasattr(self.runner, "request_stop"):
                self.runner.request_stop()


# ── AstrBotBridge ────────────────────────────────────────────────────────────

def _grep_sensitive_path(path: Path) -> bool:
    try:
        return is_sensitive_path(str(path)) or is_sensitive_path(str(path.resolve()))
    except (OSError, ValueError, RuntimeError):
        return True


def _python_local_grep(arguments: dict[str, Any], target: Path) -> tuple[str, bool]:
    """Search local text incrementally with bounded traversal, output, and time."""
    import fnmatch
    import os
    import re
    from collections import deque

    excluded = {"node_modules", ".git", "site-packages", "__pycache__", ".venv", "venv"}
    max_bytes = 256 * 1024 - 100  # Reserve room for the truncation notice.
    deadline = time.monotonic() + 15.0
    try:
        limit = max(1, min(int(arguments.get("result_limit") or 100), 200))
        context = arguments.get("-C")
        if context is not None:
            before = after = max(0, int(context))
        else:
            before = max(0, int(arguments.get("-B") or 0))
            after = max(0, int(arguments.get("-A") or 0))
    except (TypeError, ValueError, OverflowError):
        return "Invalid result_limit or context count for local grep.", True
    # Context larger than the output budget cannot form a useful complete group.
    if before > 2000 or after > 2000:
        return "Local grep context is too large; use -A/-B/-C values at most 2000.", True
    pattern = str(arguments.get("pattern") or "")
    if not pattern or not pattern.strip():
        return "Local grep requires a specific nonempty pattern.", True
    # Python's regex engine cannot interrupt one match. Reject backreferences and
    # repeated groups with internal repetition/alternation before entering it.
    syntax = re.sub(r"\\.", "L", re.sub(r"\[(?:\\.|[^\]\\])*\]", "L", pattern))
    repetitions = re.findall(r"[*+]|(?<!\()\?|\{\d", syntax)
    if len(pattern) > 4096 or len(repetitions) > 1 or re.search(r"\\[1-9]|\(\?P=", pattern) or re.search(
        r"\([^()]*(?:[*+]|\{\d|\|)[^()]*\)(?:[*+?]|\{)", syntax
    ) or re.search(r"(?:[*+]\??){2}|\)(?:[*+?]|\{)", syntax):
        return "Pattern is unsafe for the bounded Python grep fallback; simplify it or install rg.", True
    try:
        flags = re.IGNORECASE if arguments.get("case_insensitive") or arguments.get("ignore_case") else 0
        regex = re.compile(pattern, flags)
    except (re.error, OverflowError) as exc:
        return f"Invalid grep pattern: {exc}", True

    glob = str(arguments.get("glob") or "").strip().replace("\\", "/")
    globs = [glob] if glob else []
    # Expand common rg brace globs, keeping expansion bounded.
    while any("{" in item and "}" in item for item in globs):
        expanded: list[str] = []
        changed = False
        for item in globs:
            match = re.search(r"\{([^{}]+)\}", item)
            if match and "," in match.group(1):
                expanded.extend(item[:match.start()] + option + item[match.end():] for option in match.group(1).split(","))
                changed = True
            else:
                expanded.append(item)
        globs = expanded
        if len(globs) > 64:
            return "Glob expansion is too large for local grep.", True
        if not changed:
            break

    def matches_glob(path: Path) -> bool:
        if not globs:
            return True
        try:
            rel = path.relative_to(target).as_posix() if target.is_dir() else path.name
        except ValueError:
            rel = path.name
        for item in globs:
            negate = item.startswith("!")
            candidate = item[1:] if negate else item
            matched = fnmatch.fnmatchcase(rel, candidate) or (
                "/" not in candidate and fnmatch.fnmatchcase(path.name, candidate)
            ) or (candidate.startswith("**/") and fnmatch.fnmatchcase(rel, candidate[3:]))
            if matched != negate:
                return True
        return False

    output: list[str] = []
    output_bytes = 0
    groups = 0
    scanned_files = 0
    truncated = False
    errors: list[str] = []
    has_context = bool(before or after)

    def commit_group(lines: list[str]) -> bool:
        nonlocal output_bytes, groups, truncated
        if not lines:
            return True
        text = "\n".join(lines)
        separator = "\n--\n" if output and has_context else ("\n" if output else "")
        size = len((separator + text).encode("utf-8"))
        if output_bytes + size > max_bytes:
            truncated = True
            return False
        output.append(separator + text)
        output_bytes += size
        groups += 1
        if groups >= limit:
            truncated = True
            return False
        return True

    def search_file(path: Path) -> bool:
        nonlocal scanned_files, truncated
        if time.monotonic() >= deadline or scanned_files >= 2000:
            truncated = True
            return False
        scanned_files += 1
        if _grep_sensitive_path(path):
            return True
        if not matches_glob(path):
            return True
        try:
            if path.stat().st_size > 2 * 1024 * 1024:
                return True
            with path.open("rb") as stream:
                # Check the entire bounded file for NUL before publishing matches.
                while True:
                    if time.monotonic() >= deadline:
                        truncated = True
                        return False
                    chunk = stream.read(64 * 1024)
                    if not chunk:
                        break
                    if b"\x00" in chunk:
                        return True
                stream.seek(0)
                history: deque[tuple[int, str]] = deque(maxlen=before)
                pending: list[str] = []
                pending_bytes = 0
                pending_end = 0
                last_added = 0
                for number, raw in enumerate(stream, 1):
                    if time.monotonic() >= deadline:
                        truncated = True
                        return False
                    text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    matched = False
                    # Bound one regex invocation; overlapping windows keep literal
                    # matches near window edges visible without a multi-MiB match.
                    for offset in range(0, max(1, len(text)), 1000):
                        if time.monotonic() >= deadline:
                            truncated = True
                            return False
                        start = max(0, offset - 1000)
                        end = min(len(text), offset + 1000)
                        prefix = text[start - 1:start] if start else ""
                        suffix = text[end:end + 1]
                        window = prefix + text[start:end] + suffix
                        match = regex.search(window, len(prefix))
                        # Preserve real line anchors and word boundaries at cuts.
                        if match and match.end() <= len(prefix) + end - start:
                            matched = True
                            break
                    shown = text[:1000]
                    if not has_context:
                        if matched and not commit_group([f"{path}:{number}:{shown}"]):
                            return False
                        continue
                    # Seeing a line after the current group's tail confirms that
                    # the previous group is complete before any result cutoff.
                    if pending and number > pending_end + before + 1:
                        if not commit_group(pending):
                            return False
                        pending = []
                        pending_bytes = 0
                        last_added = 0
                    if matched:
                        for old_number, old_text in history:
                            if old_number > last_added:
                                line = f"{path}-{old_number}-{old_text}"
                                pending.append(line)
                                pending_bytes += len(line.encode("utf-8")) + 1
                                last_added = old_number
                        pending_end = max(pending_end, number + after)
                    if matched or (pending and number <= pending_end):
                        line = f"{path}{':' if matched else '-'}{number}{':' if matched else '-'}{shown}"
                        pending.append(line)
                        pending_bytes += len(line.encode("utf-8")) + 1
                        last_added = number
                        if pending_bytes + output_bytes > max_bytes:
                            truncated = True
                            return False
                    history.append((number, shown))
                if pending and not commit_group(pending):
                    return False
        except (OSError, ValueError) as exc:
            if len(errors) < 3:
                errors.append(f"{path}: {exc}")
        return True

    try:
        if target.is_file():
            search_file(target)
        elif target.is_dir():
            stack = [target]
            while stack and not truncated:
                current = stack.pop()
                if current.name.lower() in excluded or _grep_sensitive_path(current):
                    continue
                try:
                    with os.scandir(current) as entries:
                        for entry in entries:
                            if time.monotonic() >= deadline:
                                truncated = True
                                break
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                if entry.name.lower() not in excluded:
                                    stack.append(Path(entry.path))
                                    if len(stack) > 2000:
                                        truncated = True
                                        break
                            elif entry.is_file(follow_symlinks=False):
                                if not search_file(Path(entry.path)):
                                    break
                except OSError as exc:
                    if len(errors) < 3:
                        errors.append(f"{current}: {exc}")
        else:
            return f"Grep target does not exist: {target}", True
    except OSError as exc:
        return f"Local grep failed: {exc}", True

    result = "".join(output)
    if truncated:
        result += ("\n" if result else "") + f"[Truncated to first {groups} result groups.]"
    elif not result:
        if errors:
            return "Local grep could not read the target: " + "; ".join(errors), True
        result = "No matches found."
    return result, False


async def _rg_local_grep(
    executable: str, arguments: dict[str, Any], target: Path
) -> tuple[str, bool]:
    """Run rg with bounded streaming output and confirmed subprocess cleanup."""
    try:
        limit = max(1, min(int(arguments.get("result_limit") or 100), 200))
        if arguments.get("-C") is not None:
            before = after = max(0, int(arguments["-C"]))
        else:
            before = max(0, int(arguments.get("-B") or 0))
            after = max(0, int(arguments.get("-A") or 0))
    except (TypeError, ValueError, OverflowError):
        return "Invalid result_limit or context count for local grep.", True
    if before > 2000 or after > 2000:
        return "Local grep context is too large; use -A/-B/-C values at most 2000.", True
    if _grep_sensitive_path(target):
        return "No matches found.", False
    command = [
        executable, "--no-config", "--json", "--color=never", "-n", "--with-filename",
        "--line-buffered", "--max-columns=1000", "--max-columns-preview", "--max-filesize=2M",
    ]
    glob = str(arguments.get("glob") or "").strip()
    if glob:
        command.extend(["-g", glob])
    # Put exclusions last so an explicit inclusion cannot re-enable noisy trees.
    if target.is_dir():
        for name in ("node_modules", ".git", "site-packages", "__pycache__", ".venv", "venv"):
            command.append(f"--glob=!**/{name}/**")
    # Always append sensitive exclusions after caller globs. Result paths are
    # checked again below, including explicit file arguments and resolved links.
    for pattern in (
        ".env*", ".ssh/**", ".aws/**", ".git-credentials", ".npmrc", ".pypirc",
        "secrets.key", "*.key", "*.pem", "*.p12", "*.pfx",
        "*credential*", "*secret*", "id_rsa*", "id_ecdsa*", "id_ed25519*",
    ):
        command.append(f"--glob=!**/{pattern}")
    if arguments.get("-C") is not None:
        command.extend(["-C", str(before)])
    else:
        if before:
            command.extend(["-B", str(before)])
        if after:
            command.extend(["-A", str(after)])
    if arguments.get("case_insensitive") or arguments.get("ignore_case"):
        command.append("-i")
    command.extend(["-e", str(arguments.get("pattern") or ""), "--", str(target)])
    proc = await asyncio.create_subprocess_exec(
        *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    assert proc.stdout is not None and proc.stderr is not None
    stdout = proc.stdout
    stderr = proc.stderr
    max_output_bytes = 256 * 1024
    data_budget = max_output_bytes - 100  # Reserve room for the truncation marker.
    stderr_data = bytearray()
    output: list[str] = []
    pending: list[str] = []
    pending_bytes = 0
    output_bytes = 0
    received_bytes = 0
    groups = 0
    pending_path = ""
    pending_number = 0
    killed_early = False
    has_context = bool(before or after)

    async def drain_stderr() -> None:
        while True:
            chunk = await stderr.read(4096)
            if not chunk:
                return
            remaining = 16 * 1024 - len(stderr_data)
            if remaining > 0:
                stderr_data.extend(chunk[:remaining])

    async def stop_process() -> None:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        # Draining stdout also prevents Process.wait() deadlocks on full pipes.
        async def drain_stdout() -> None:
            while await stdout.read(8192):
                pass
        await asyncio.gather(proc.wait(), drain_stdout())

    def commit_group(lines: list[str]) -> bool:
        nonlocal output_bytes, groups
        if not lines:
            return True
        separator = "\n--\n" if output and has_context else ("\n" if output else "")
        text = separator + "\n".join(lines)
        size = len(text.encode("utf-8"))
        if output_bytes + size > data_budget:
            return False
        output.append(text)
        output_bytes += size
        groups += 1
        return groups < limit

    def consume_line(raw: bytes) -> bool:
        nonlocal pending, pending_bytes, pending_path, pending_number
        text = raw.decode("utf-8", errors="replace").rstrip("\r")
        try:
            record = json.loads(text)
        except (ValueError, RecursionError):
            record = None
        if isinstance(record, dict):
            kind = record.get("type")
            if kind == "end":
                complete = commit_group(pending)
                pending = []
                pending_bytes = 0
                pending_path = ""
                pending_number = 0
                return complete
            if kind not in {"match", "context"}:
                return True
            data = record.get("data") or {}
            try:
                path_data = data["path"]
                raw_path = (path_data["text"] if "text" in path_data
                            else os.fsdecode(base64.b64decode(path_data["bytes"], validate=True)))
                lines = data["lines"]
                content = (lines["text"] if "text" in lines else
                           base64.b64decode(lines["bytes"], validate=True).decode("utf-8", errors="replace"))
                number = int(data["line_number"])
            except (KeyError, TypeError, ValueError, OverflowError):
                return True
            if has_context and pending and (raw_path != pending_path or number > pending_number + 1):
                if not commit_group(pending):
                    return False
                pending = []
                pending_bytes = 0
            separator = ":" if kind == "match" else "-"
            text = f"{raw_path}{separator}{number}{separator}{content.rstrip(chr(10) + chr(13))[:1000]}"
        elif text == "--" and has_context:
            raw_path = ""
            number = 0
        else:
            # Compatibility with line-oriented test/host producers. Real rg uses
            # JSON so colons, hyphens and newlines in names cannot forge a path.
            match = re.match(r"^(.*?)([:-])\d+\2", text)
            if not match:
                return True
            raw_path = match.group(1)
            number = 0
        if raw_path:
            reported = Path(raw_path)
            if not reported.is_absolute():
                reported = (target if target.is_dir() else target.parent) / reported
            if _grep_sensitive_path(reported):
                return True
            pending_path, pending_number = raw_path, number
        if not has_context:
            return commit_group([text]) if text else True
        if text == "--":
            complete = commit_group(pending)
            pending = []
            pending_bytes = 0
            return complete
        pending.append(text)
        pending_bytes += len(text.encode("utf-8")) + 1
        return pending_bytes + output_bytes <= data_budget

    async def read_output() -> None:
        nonlocal received_bytes, killed_early, pending, pending_bytes
        line_buffer = bytearray()
        # Chunk reads avoid StreamReader.readline/readuntil LimitOverrunError
        # entirely, including abnormal lines longer than the stream limit.
        while True:
            chunk = await stdout.read(8192)
            if not chunk:
                if line_buffer and not consume_line(bytes(line_buffer)):
                    killed_early = True
                if has_context and pending:
                    if not commit_group(pending):
                        killed_early = True
                    pending = []
                break
            received_bytes += len(chunk)
            for part_index, part in enumerate(chunk.split(b"\n")):
                if part_index:
                    if not consume_line(bytes(line_buffer)):
                        killed_early = True
                        await stop_process()
                        return
                    line_buffer.clear()
                # Bound one malformed output line even without rg column limits.
                if len(line_buffer) < 8192:
                    line_buffer.extend(part[:8192 - len(line_buffer)])
            if received_bytes >= data_budget:
                killed_early = True
                # Discard the incomplete context group rather than publish half.
                pending = []
                pending_bytes = 0
                await stop_process()
                return
        await proc.wait()

    stderr_task = asyncio.create_task(drain_stderr())
    try:
        await asyncio.wait_for(read_output(), timeout=15.0)
    except asyncio.TimeoutError:
        await stop_process()
        await stderr_task
        return "Local grep timed out after 15 seconds; the read-only subprocess was terminated.", True
    except BaseException:
        await stop_process()
        await stderr_task
        raise
    else:
        await stderr_task
    if killed_early:
        text = "".join(output)
        return text + ("\n" if text else "") + f"[Truncated to first {groups} result groups.]", False
    if proc.returncode == 1:
        return "No matches found.", False
    if proc.returncode != 0:
        detail = stderr_data.decode("utf-8", errors="replace").strip()
        return f"Local grep failed (exit {proc.returncode}): {detail or 'rg reported an error.'}", True
    return "".join(output) or "No matches found.", False


class AstrBotBridge:
    """Bridges Agent Lab TaskEngine with AstrBot providers, tools, workspaces, and messaging."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.compactor = ContextCompactor()
        self._last_progress_sent: dict[str, float] = {}
        self._turn_fences: dict[str, tuple[int, int]] = {}
        self._active_runners: dict[str, Any] = {}
        self._active_tasks: dict[str, TaskMeta] = {}

    # ── Outbound Messaging ───────────────────────────────────────────────────

    async def send_dm(
        self,
        umo: str,
        text: str,
        *,
        kind: str = "status",
        task_id: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        store = self.engine.store
        clean_text = str(store.redact_secrets(text or "")).strip()
        if not clean_text:
            return {"delivery": "skipped", "reason": "empty", "text": "", "kind": kind}

        if kind == "progress" and not force:
            prefs = store.get_preferences().get("progress", {})
            umo_pref = prefs.get(umo) if isinstance(prefs.get(umo), dict) else {}
            enabled = umo_pref.get("enabled", prefs.get("enabled", True))
            if enabled is False:
                return {"delivery": "throttled", "reason": "disabled", "text": clean_text, "kind": kind}
            raw_interval = (
                umo_pref.get("min_interval_seconds")
                or umo_pref.get("interval_seconds")
                or prefs.get("min_interval_seconds")
                or prefs.get("interval_seconds")
                or prefs.get("throttle_seconds")
                or 0
            )
            try:
                interval = float(raw_interval)
            except (TypeError, ValueError):
                interval = 0.0
            if interval > 0:
                last_ts = self._last_progress_sent.get(umo, 0.0)
                if (time.monotonic() - last_ts) < interval:
                    return {
                        "delivery": "throttled",
                        "reason": "interval",
                        "text": clean_text,
                        "kind": kind,
                    }

        delivery = "recorded"
        ctx = self.engine.context
        if ctx is not None and hasattr(ctx, "send_message"):
            try:
                if _AstrMessageChain is not None:
                    chain = _AstrMessageChain().message(clean_text)
                else:
                    chain = clean_text
                sent = await ctx.send_message(umo, chain)
                delivery = "sent" if sent else "unconfirmed"
                if delivery == "unconfirmed":
                    logger.warning(
                        "[AgentLab] send_dm unconfirmed (returned=%r, umo=%s, task_id=%s, kind=%s)",
                        sent, umo, task_id, kind,
                    )
            except Exception as exc:
                delivery = "unconfirmed"
                logger.warning(
                    "[AgentLab] send_dm exception (umo=%s, task_id=%s, kind=%s): %r",
                    umo, task_id, kind, exc,
                )

        if kind == "progress" and delivery == "sent":
            self._last_progress_sent[umo] = time.monotonic()

        if task_id:
            store.append_event(
                umo,
                task_id,
                "message",
                {
                    "direction": "outbound",
                    "msg_kind": kind,
                    "delivery": delivery,
                    "text": clean_text,
                },
                allow_terminal=True,
            )
        return {"delivery": delivery, "text": clean_text, "kind": kind}

    # ── Trusted Workspace Resolution ─────────────────────────────────────────

    async def refresh_workspace(self, event: Any, task: TaskMeta) -> TaskMeta:
        ctx = self.engine.context
        if ctx is None or not hasattr(ctx, "get_config"):
            return task
        try:
            cfg = ctx.get_config(umo=task.umo) or {}
        except Exception:
            return task
        runtime = str((cfg.get("provider_settings") or {}).get("computer_use_runtime", "none"))
        if runtime != "local":
            return task

        try:
            from astrbot.core.astr_agent_runtime.tools.computer_tools.util import (
                workspace_root_for_context,
            )
        except Exception:
            return task

        if event is None:
            event = SimpleNamespace(unified_msg_origin=task.umo)
        ctx_wrapper: Any = None
        if _AstrContextWrapper is not None and _AstrAgentContext is not None:
            try:
                ctx_wrapper = _AstrContextWrapper(
                    context=_AstrAgentContext(context=ctx, event=event)
                )
            except Exception:
                ctx_wrapper = None
        if ctx_wrapper is None:
            ctx_wrapper = SimpleNamespace(
                context=SimpleNamespace(context=ctx, event=event)
            )

        try:
            resolved_path = await workspace_root_for_context(ctx_wrapper)
            host_ws = str(Path(resolved_path).resolve(strict=False))
        except Exception:
            return task

        changed = task.session_workspace_root != host_ws
        task.session_workspace_root = host_ws

        if not task.execution_cwd:
            configured_roots = [
                str(r).strip()
                for r in (
                    list(task.authorized_scope_roots or [])
                    + list(task.execution_settings.roots if task.execution_settings else [])
                )
                if str(r).strip()
            ]
            if configured_roots:
                task.execution_cwd = str(Path(configured_roots[0]).resolve(strict=False))
                changed = True
            elif not any(str(r).strip() for r in (task.scope_roots or [])):
                task.execution_cwd = host_ws
                changed = True

        if changed:
            self.engine.store.save_task(task)
        return task

    # ── Isolated Task Toolset Builder ────────────────────────────────────────

    def _collect_host_tools(self, task: TaskMeta, event: Any) -> list[Any]:
        ctx = self.engine.context
        if ctx is None:
            return []
        tool_mgr = None
        if hasattr(ctx, "get_llm_tool_manager"):
            tool_mgr = ctx.get_llm_tool_manager()
        elif hasattr(ctx, "provider_manager"):
            tool_mgr = getattr(ctx.provider_manager, "llm_tools", None)
        if tool_mgr is None:
            return []

        candidates: list[Any] = []
        if hasattr(tool_mgr, "get_full_tool_set"):
            full_set = tool_mgr.get_full_tool_set()
            candidates.extend(list(full_set))
        elif hasattr(tool_mgr, "func_list"):
            candidates.extend(list(tool_mgr.func_list))

        if hasattr(ctx, "get_config") and _AstrFunctionToolExecutor is not None:
            try:
                cfg = ctx.get_config(umo=task.umo) or {}
                psettings = cfg.get("provider_settings", {}) or {}
                runtime = str(psettings.get("computer_use_runtime", "none"))
                booter = (psettings.get("sandbox") or {}).get("booter")
                if runtime in {"local", "sandbox"}:
                    rt_tools = _AstrFunctionToolExecutor._get_runtime_computer_tools(
                        runtime, booter
                    )
                    candidates.extend(rt_tools.values())
            except Exception as exc:
                logger.warning("[AgentLab] Failed to collect runtime computer tools: %s", exc)
        return candidates

    def _build_control_tool(self, name: str, schema: dict[str, Any]) -> Any:
        desc = str(schema.get("description") or f"Agent Lab control tool: {name}")
        params = copy.deepcopy(
            schema.get("parameters") or {"type": "object", "properties": {}}
        )
        if _AstrFunctionTool is not None:
            return _AstrFunctionTool(
                name=name,
                description=desc,
                parameters=params,
                handler=None,
                active=True,
            )
        return _CompatFunctionTool(
            name=name,
            description=desc,
            parameters=params,
            handler=None,
            active=True,
        )

    def build_task_toolset(self, task: TaskMeta, profile: Profile, event: Any) -> Any:
        profile = self.engine.require_task_profile(task)
        toolset: Any = _AstrToolSet() if _AstrToolSet is not None else _CompatToolSet()

        # 1. Add the 5 compact control tools bound to TASK_CONTROL_TOOL_SCHEMAS
        for cname in CONTROL_TOOL_NAMES:
            schema = TASK_CONTROL_TOOL_SCHEMAS.get(
                cname,
                {"name": cname, "description": cname, "parameters": {"type": "object", "properties": {}}},
            )
            toolset.add_tool(self._build_control_tool(cname, schema))

        # 2. Add cloned host/plugin tools with strict filtering
        blacklist = {str(x).strip() for x in (profile.plugin_blacklist or []) if str(x).strip()}
        disabled = {str(x).strip() for x in (profile.disabled_tools or []) if str(x).strip()}
        enabled = {str(x).strip() for x in (profile.enabled_tools or []) if str(x).strip()}
        core_tools_only = bool(getattr(profile, "core_tools_only", True))
        approval_policy = str(getattr(profile, "approval_policy", "standard") or "standard").strip().lower()
        keep_stable_lightweight = (
            approval_policy == "lightweight"
            and profile.permission_mode != "readonly"
            and task.execution_settings.mode != "readonly"
        )
        readonly_mode = task.execution_settings.mode == "readonly" or (
            task.phase == "planning" and not keep_stable_lightweight
        )

        for raw_tool in self._collect_host_tools(task, event):
            tname = str(getattr(raw_tool, "name", "") or "").strip()
            if not tname or not getattr(raw_tool, "active", True):
                continue
            if tname in CONTROL_TOOL_NAMES or tname in DAILY_TOOL_NAMES:
                continue
            if tname.startswith("agent_lab_"):
                continue
            if tname in disabled:
                continue
            if core_tools_only:
                if not (_is_core_engineering_tool(tname) or tname in enabled):
                    continue
            elif enabled and tname not in enabled:
                continue
            if blacklist:
                plug = _tool_plugin_id(raw_tool, self.engine.context)
                if plug and (
                    plug in blacklist
                    or any(
                        b == plug or f".{b}." in plug or plug.endswith(f".{b}")
                        for b in blacklist
                    )
                ):
                    continue
            if readonly_mode and not _is_safe_planning_tool(raw_tool, profile):
                continue
            toolset.add_tool(_clone_tool(raw_tool))

        return toolset

    # ── Control Tool Dispatch ────────────────────────────────────────────────

    async def _dispatch_control_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        task: TaskMeta,
        event: Any,
    ) -> dict[str, Any]:
        store = self.engine.store
        args = dict(arguments or {})
        call_id = new_id("call")
        safe_args = store.redact_secrets(args)
        active_task = self._active_tasks.get(task.task_id)

        def _log_control(ok: bool, err: str = "") -> None:
            payload: dict[str, Any] = {
                "call_id": call_id,
                "tool": tool_name,
                "args": safe_args,
                "category": "control",
                "status": "completed" if ok else "failed",
                "step_id": task.current_step_id,
                "plan_version": task.version,
            }
            if not ok and err:
                payload["error_summary"] = err[:200]
            store.append_event(
                task.umo,
                task.task_id,
                "journal",
                payload,
                allow_terminal=(tool_name == "task_finish"),
            )

        def _bump_control_usage(*, persist: bool = True) -> None:
            if active_task is not None:
                active_task.usage.tool_calls += 1
                active_task.usage.tool_calls_control += 1
            if persist and not store.is_ended(task.task_id):
                fresh = store.find_task_by_id(task.task_id)
                if fresh and not fresh.is_terminal():
                    fresh.usage.tool_calls += 1
                    fresh.usage.tool_calls_control += 1
                    if active_task is not None:
                        _merge_usage_totals(fresh.usage, active_task.usage)
                    store.save_task(fresh)

        try:
            if tool_name == "task_plan":
                res = await self.engine.submit_plan(
                    task.task_id,
                    args.get("steps") or [],
                    goal=str(args.get("goal") or ""),
                    completion_conditions=args.get("completion_conditions"),
                    scope_roots=args.get("scope_roots"),
                    remove_constraints=args.get("remove_constraints"),
                    constraints=args.get("constraints"),
                    summary=str(args.get("summary") or ""),
                    completed_step=str(args.get("completed_step") or ""),
                    message=str(args.get("message") or ""),
                    event=event,
                )
                if isinstance(res, dict) and res.get("auto_approved"):
                    fresh_plan = store.find_task_by_id(task.task_id)
                    if (
                        fresh_plan is not None
                        and not store.is_ended(task.task_id)
                        and fresh_plan.status == "running"
                    ):
                        fence = self._turn_fences.get(task.task_id)
                        if fence is not None and fresh_plan.input_revision == fence[1]:
                            self._turn_fences[task.task_id] = (
                                fresh_plan.authorization_version,
                                fence[1],
                            )
                        task = fresh_plan
                        if active_task is not None:
                            active_task.phase = fresh_plan.phase
                            active_task.version = fresh_plan.version
                            active_task.approved_version = fresh_plan.approved_version
                            active_task.authorization_version = fresh_plan.authorization_version
                            active_task.authorized_scope_roots = list(fresh_plan.authorized_scope_roots)
                            active_task.scope_roots = list(fresh_plan.scope_roots)
            elif tool_name == "task_ask":
                res = await self.engine.ask_question(
                    task.task_id,
                    question=str(args.get("question") or ""),
                    options=args.get("options"),
                    recommendation=str(args.get("recommendation") or args.get("context") or ""),
                    event=event,
                )
            elif tool_name == "task_approve":
                operation = str(args.get("operation") or args.get("summary") or "").strip()
                raw_calls = args.get("calls")
                if raw_calls is None and args.get("operations_json") is not None:
                    ops_raw = args.get("operations_json")
                    if isinstance(ops_raw, str):
                        try:
                            raw_calls = json.loads(ops_raw)
                        except json.JSONDecodeError:
                            raw_calls = None
                    elif isinstance(ops_raw, list):
                        raw_calls = ops_raw
                if isinstance(raw_calls, list) and len(raw_calls) > 0:
                    calls = raw_calls
                elif args.get("tool_name"):
                    calls = [
                        {
                            "tool_name": str(args.get("tool_name") or "").strip(),
                            "arguments": dict(args.get("arguments") or {})
                            if isinstance(args.get("arguments"), dict)
                            else {},
                        }
                    ]
                else:
                    calls = [
                        {
                            "tool_name": "manual_operation",
                            "arguments": {"operation": operation or "manual_confirmation"},
                        }
                    ]
                res = await self.engine.request_approval(
                    task.task_id,
                    operation=operation,
                    reason=str(args.get("reason") or ""),
                    impact=str(args.get("impact") or ""),
                    rollback=str(args.get("rollback") or ""),
                    calls=calls,
                    message=str(args.get("message") or ""),
                    event=event,
                )
            elif tool_name == "task_finish":
                _bump_control_usage(persist=False)
                summary = str(args.get("final_summary") or args.get("summary") or "")
                res = await self.engine.finish_task(
                    task.task_id,
                    summary,
                    message=str(args.get("message") or ""),
                    usage=active_task.usage if active_task is not None else None,
                    event=event,
                )
                ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
                err = ""
                if not ok and isinstance(res, dict):
                    gaps = res.get("gaps") or []
                    err = str(res.get("error") or ("; ".join(str(g) for g in gaps) if gaps else ""))
                _log_control(ok, err)
                if not ok:
                    _bump_control_usage(persist=True)
                    return res
                return {"ok": True, "ended": True, "status": "completed"}
            elif tool_name in {"task_read_result", "task_read_output", "task_tool_result"}:
                cid = str(args.get("call_id") or "")
                rel = str(args.get("rel_path") or "")
                if not rel and cid:
                    path = store.task_tool_results_dir(task.umo, task.task_id) / f"{cid}.txt"
                    rel = str(path.relative_to(store.root)).replace("\\", "/")
                max_bytes = int(args.get("max_bytes") or 24_576)
                res = store.read_task_record_preview(rel, max_bytes=max_bytes)
            elif tool_name in {"task_progress", "task_update", "task_step", "task_note", "task_report"}:
                summary = str(args.get("summary") or args.get("current_summary") or "").strip()
                step_id = str(args.get("step_id") or args.get("current_step_id") or "").strip()
                next_step_id = str(args.get("next_step_id") or "").strip()
                step_status = str(args.get("status") or "").strip().lower()
                mapped_status = "completed" if step_status == "done" else step_status
                msg = str(args.get("message") or "").strip()

                prev_stage = ""
                stage_lookup_id = step_id or task.current_step_id
                for st in task.steps:
                    if st.id == stage_lookup_id:
                        prev_stage = st.stage
                        break

                if summary:
                    task.current_summary = summary[:2000]
                if step_id:
                    task.current_step_id = step_id
                    for st in task.steps:
                        if st.id == step_id:
                            if mapped_status in {"pending", "running", "completed", "skipped", "failed"}:
                                st.status = mapped_status
                            elif st.status == "pending":
                                st.status = "running"
                            if summary:
                                st.summary = summary[:500]

                step_finished = step_status in {"done", "completed", "skipped"}
                if step_finished and next_step_id and next_step_id != step_id:
                    task.current_step_id = next_step_id
                    for st in task.steps:
                        if st.id == next_step_id:
                            if st.status == "pending":
                                st.status = "running"
                            if prev_stage and st.stage and st.stage != prev_stage:
                                cstate = dict(task.continuity_state or {})
                                cstate["pending_reason"] = "stage_changed"
                                task.continuity_state = cstate
                            break
                elif step_finished and prev_stage:
                    stage_open = any(
                        st.stage == prev_stage and st.status not in {"completed", "skipped"}
                        for st in task.steps
                    )
                    if not stage_open:
                        cstate = dict(task.continuity_state or {})
                        cstate["pending_reason"] = "stage_completed"
                        task.continuity_state = cstate

                task.usage.tool_calls += 1
                task.usage.tool_calls_control += 1
                if active_task is not None:
                    active_task.usage.tool_calls += 1
                    active_task.usage.tool_calls_control += 1
                    _merge_usage_totals(task.usage, active_task.usage)
                    active_task.continuity_state = dict(task.continuity_state or {})

                store.save_task(task)
                if msg:
                    await self.send_dm(task.umo, msg, kind="progress", task_id=task.task_id)
                res = {
                    "ok": True,
                    "current_step_id": task.current_step_id,
                }
                _log_control(True)
                return res
            else:
                detail = self.engine.task_detail(task.task_id)
                res = {
                    "ok": True,
                    "meta": detail.get("meta"),
                    "unknown_calls": detail.get("unknown_calls"),
                }
        except Exception as exc:
            _log_control(False, str(exc))
            _bump_control_usage(persist=(tool_name != "task_finish"))
            raise

        ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
        err = str(res.get("error") or "") if isinstance(res, dict) and not ok else ""
        _log_control(ok, err)
        _bump_control_usage(persist=True)
        return res

    # ── Tool Invocation Pipeline ─────────────────────────────────────────────

    def _check_fence(self, task_id: str) -> TaskMeta:
        store = self.engine.store
        if store.is_ended(task_id):
            raise ExecutionStopped("任务已结束。")
        task = store.find_task_by_id(task_id)
        if not task or task.is_terminal():
            raise ExecutionStopped("任务不存在或已终止。")
        active = store.load_active_task(task.umo)
        if active is not None and active.task_id != task.task_id:
            raise ExecutionStopped("当前会话已切换到其他任务。")
        if task.status != "running":
            raise ExecutionStopped(f"任务当前非运行状态: {task.status} ({task.wait_reason})")
        expected = self._turn_fences.get(task_id)
        if expected is not None and (task.authorization_version, task.input_revision) != expected:
            raise ExecutionStopped("任务授权版本或输入状态已更新，当前轮次需重新对齐。")
        return task

    def _consume_approved_match(
        self, task: TaskMeta, tool_name: str, arguments: dict[str, Any]
    ) -> bool:
        matched = matches_approved_call(task, tool_name, arguments)
        if not isinstance(matched, tuple) or len(matched) != 2:
            return False

        apr_id, call_idx = matched
        for appr in task.approvals:
            if appr.approval_id == apr_id and 0 <= call_idx < len(appr.calls):
                appr.calls[call_idx]["execution_status"] = "consumed"
                appr.calls[call_idx]["status"] = "consumed"
                if all(
                    c.get("execution_status", c.get("status", "pending")) not in {"", "pending", None}
                    for c in appr.calls
                ):
                    appr.status = "consumed"
                self.engine.store.save_task(task)
                return True
        return False

    def _active_base_cwd(self, task: TaskMeta) -> str:
        if task.execution_cwd:
            return task.execution_cwd
        roots = execution_roots(task)
        if roots:
            return roots[0]
        return task.session_workspace_root or ""

    @staticmethod
    def _tool_accepts_param(
        tool: Any, param_name: str, *, allow_var_kw: bool = False
    ) -> bool:
        props = (getattr(tool, "parameters", None) or {}).get("properties") or {}
        if isinstance(props, dict) and param_name in props:
            return True
        fn = getattr(tool, "handler", None) or getattr(tool, "call", None) or getattr(tool, "run", None)
        if callable(fn):
            try:
                sig = inspect.signature(fn)
                if param_name in sig.parameters:
                    return True
                if allow_var_kw and any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                ):
                    return True
            except (TypeError, ValueError):
                return False
        return False

    def _align_tool_args_cwd(
        self,
        tool: Any,
        tool_name: str,
        exec_args: dict[str, Any],
        task: TaskMeta,
        base_cwd: str,
    ) -> None:
        if not base_cwd:
            return
        if self._tool_accepts_param(tool, "cwd", allow_var_kw=False):
            if not str(exec_args.get("cwd") or "").strip():
                exec_args["cwd"] = base_cwd
            return

        host_ws = task.session_workspace_root or ""
        local_runtime = False
        ctx = self.engine.context
        if ctx is not None and hasattr(ctx, "get_config"):
            try:
                cfg = ctx.get_config(umo=task.umo) or {}
                local_runtime = str((cfg.get("provider_settings") or {}).get("computer_use_runtime", "none")) == "local"
            except Exception:
                local_runtime = False

        differs_from_host = bool(host_ws) and (
            os.path.normcase(os.path.abspath(base_cwd)) != os.path.normcase(os.path.abspath(host_ws))
        )
        if not differs_from_host and not (local_runtime and not host_ws):
            return

        if tool_name in _SHELL_TOOLS and isinstance(exec_args.get("command"), str):
            cmd = exec_args["command"]
            stripped = cmd.lstrip()
            if not stripped.lower().startswith(("cd ", "set-location ", "pushd ")):
                if sys.platform == "win32":
                    escaped = base_cwd.replace("'", "''")
                    exec_args["command"] = f"Set-Location -LiteralPath '{escaped}' -ErrorAction Stop; {cmd}"
                else:
                    exec_args["command"] = f"cd {shlex.quote(base_cwd)} && {cmd}"
        elif tool_name in _PYTHON_TOOLS and isinstance(exec_args.get("code"), str):
            exec_args["code"] = f"import os as _al_os; _al_os.chdir({base_cwd!r})\n{exec_args['code']}"
        elif tool_name in READ_TOOLS | WRITE_TOOLS:
            for key in ("path", "file_path", "directory"):
                val = exec_args.get(key)
                if isinstance(val, str) and val.strip():
                    p = Path(val.strip())
                    if not p.is_absolute():
                        exec_args[key] = str((Path(base_cwd) / p).resolve(strict=False))

    @staticmethod
    def _auto_degrade_large_file_read(
        tool_name: str,
        args: dict[str, Any],
        raw_text: str,
        base_cwd: str,
    ) -> str | None:
        if tool_name not in {"astrbot_file_read_tool", "file_read", "read_file"}:
            return None
        if any(args.get(k) is not None for k in ("offset", "limit", "start_line", "end_line")):
            return None
        lower = str(raw_text or "").lower()
        if "output exceeds 131072 bytes" not in lower and not (
            "error reading file:" in lower and "exceeds" in lower and "bytes" in lower
        ):
            return None

        raw_path = str(args.get("path") or args.get("file_path") or "").strip()
        if not raw_path or is_sensitive_path(raw_path) or _is_sensitive_path(raw_path):
            return None
        p = Path(raw_path)
        if not p.is_absolute():
            if not base_cwd:
                return None
            p = Path(base_cwd) / p
        try:
            target = p.resolve()
        except (OSError, ValueError, RuntimeError):
            return None
        if _is_sensitive_path(str(target)) or is_sensitive_path(str(target)):
            return None
        if not target.is_file():
            return None

        try:
            total_bytes = target.stat().st_size
            head_lines: list[str] = []
            total_lines = 0
            with target.open("r", encoding="utf-8", errors="replace") as fh:
                for idx, line in enumerate(fh, 1):
                    total_lines = idx
                    if idx <= 150:
                        head_lines.append(line)
        except OSError:
            return None

        snippet = "".join(head_lines).rstrip("\r\n")
        footer = (
            f"[文件过大(共 {total_bytes} 字节 / {total_lines} 行)，已自动返回前 150 行；"
            "请用 offset=150, limit=150 分段读取]"
        )
        return f"{snippet}\n\n{footer}" if snippet else footer

    async def _safe_local_grep(
        self, arguments: dict[str, Any], task: TaskMeta, event: Any = None
    ) -> tuple[str, bool] | None:
        """Replace only the host local grep; other runtimes keep their tools."""
        import shutil

        ctx = self.engine.context
        if ctx is None or not hasattr(ctx, "get_config"):
            return None
        config = ctx.get_config(umo=task.umo) or {}
        settings = config.get("provider_settings") or {}
        if str(settings.get("computer_use_runtime", "none")) != "local":
            return None
        if str(arguments.get("cwd") or "").strip():
            return "astrbot_grep_tool 不支持 cwd 参数，请直接传目标路径", True
        base_raw = self._active_base_cwd(task)
        if not base_raw:
            return "Local grep has no task execution directory or session workspace.", True
        try:
            base = Path(base_raw).resolve()
            raw_cwd = str(arguments.get("cwd") or "").strip()
            if raw_cwd:
                cwd_path = Path(raw_cwd)
                base = (cwd_path if cwd_path.is_absolute() else (base / cwd_path)).resolve()
            target = Path(str(arguments.get("path") or base))
            if not target.is_absolute():
                target = base / target
            target = target.resolve()
            local_perms = settings.get("computer_use_local_permissions")
            role = (
                "admin"
                if (event is None or getattr(event, "role", "admin") == "admin")
                else "member"
            )
            if isinstance(local_perms, dict):
                role_policy = local_perms.get(role)
                fs_scope = str(
                    (role_policy.get("filesystem_scope") if isinstance(role_policy, dict) else None)
                    or ("host" if role == "admin" else "workspace")
                )
            else:
                fs_scope = "host" if role == "admin" else "workspace"
            if fs_scope == "none":
                return "Local filesystem access is disabled by host policy.", True
            if fs_scope == "workspace":
                allowed_roots = [Path(r).resolve() for r in execution_roots(task)]
                if task.session_workspace_root:
                    ws = Path(task.session_workspace_root).resolve()
                    if ws not in allowed_roots:
                        allowed_roots.append(ws)
                if not allowed_roots:
                    return "Local grep workspace restriction requires a session workspace.", True
                if not any(target == r or target.is_relative_to(r) for r in allowed_roots):
                    return f"Local grep target is outside the host workspace: {target}", True
            if not target.exists():
                return f"Grep target does not exist: {target}", True
        except (OSError, ValueError, RuntimeError) as exc:
            return f"Invalid local grep path: {exc}", True
        executable = shutil.which("rg")
        if executable:
            return await _rg_local_grep(executable, arguments, target)
        return await asyncio.to_thread(_python_local_grep, arguments, target)

    async def _execute_raw_tool(
        self,
        tool: Any,
        event: Any,
        exec_args: dict[str, Any],
        timeout: float,
    ) -> Any:
        ctx = self.engine.context
        if event is None:
            event = SimpleNamespace(unified_msg_origin="")

        ctx_wrapper = None
        if (
            _AstrFunctionToolExecutor is not None
            and ctx is not None
            and _AstrContextWrapper is not None
            and _AstrAgentContext is not None
        ):
            try:
                ctx_wrapper = _AstrContextWrapper(
                    context=_AstrAgentContext(context=ctx, event=event),
                    tool_call_timeout=max(1, int(timeout)),
                )
            except Exception:
                ctx_wrapper = None

        if ctx_wrapper is not None:
            async def _run_astr() -> Any:
                last_res: Any = None
                async for item in _AstrFunctionToolExecutor.execute(tool, ctx_wrapper, **exec_args):
                    if item is not None:
                        last_res = item
                return last_res

            return await asyncio.wait_for(_run_astr(), timeout=timeout)

        # Fallback for unit tests / lightweight mock tools
        async def _run_fallback() -> Any:
            if hasattr(tool, "run") and callable(tool.run):
                res = tool.run(**exec_args)
                return await res if inspect.isawaitable(res) else res
            handler = getattr(tool, "handler", None)
            if callable(handler):
                try:
                    sig = inspect.signature(handler)
                    accepts_event = "event" in sig.parameters
                except (TypeError, ValueError):
                    accepts_event = False
                res = handler(event, **exec_args) if accepts_event else handler(**exec_args)
                if inspect.isasyncgen(res):
                    chunks = [str(c) async for c in res if c is not None]
                    return "\n".join(chunks)
                return await res if inspect.isawaitable(res) else res
            if hasattr(tool, "call") and callable(tool.call):
                res = tool.call(SimpleNamespace(context=SimpleNamespace(context=ctx, event=event), tool_call_timeout=int(timeout)), **exec_args)
                return await res if inspect.isawaitable(res) else res
            raise RuntimeError(f"Tool {getattr(tool, 'name', tool)} is not executable")

        return await asyncio.wait_for(_run_fallback(), timeout=timeout)

    async def _require_task_profile(self, task: TaskMeta) -> Profile:
        try:
            return self.engine.require_task_profile(task)
        except OperationBlocked:
            await self.send_dm(
                task.umo,
                "⏸️ 任务绑定方案已不存在，已暂停执行，请在 WebUI 为项目重新绑定有效方案后再恢复。",
                kind="alert", task_id=task.task_id, force=True,
            )
            raise

    async def invoke_tool(
        self,
        event: Any,
        tool: Any,
        arguments: dict[str, Any],
        task_id: str,
        *,
        approved_override: bool = False,
    ) -> list[Any]:
        store = self.engine.store
        task = self._check_fence(task_id)
        tool_name = str(getattr(tool, "name", "") or "")
        args = dict(arguments or {})
        profile = await self._require_task_profile(task)

        # 1. Dispatch 5 compact control tools directly via TaskEngine
        if tool_name in CONTROL_TOOL_NAMES:
            result = await self._dispatch_control_tool(tool_name, args, task, event)
            clean_payload = store.redact_secrets(result)
            return [_make_tool_result(json.dumps(clean_payload, ensure_ascii=False))]

        # 2. Block further mutations if un-reconciled started/unknown journal calls exist
        is_ro_call = read_only_call(tool_name, args)
        if not is_ro_call:
            journal = store.latest_journal_by_call(task.umo, task.task_id)
            unresolved = [j for j in journal if j.get("status") in {"started", "unknown"}]
            if unresolved:
                cids = ", ".join(str(j.get("call_id")) for j in unresolved[:5])
                raise OperationBlocked(
                    f"存在未对账的工具调用 ({cids})，已暂停后续变更操作；请先等待管理员对账确认后再继续。"
                )

        # 3. Resolve project and authorized credential env map
        project = store.get_project(task.project_id)
        proj_creds = (
            project.execution_settings.authorized_credentials
            if project
            else task.execution_settings.authorized_credentials
        )
        auth_env = store.build_authorized_env(
            task.project_id, profile.authorized_credentials, proj_creds
        )

        safe_args = store.redact_secrets(args)
        active_task = self._active_tasks.get(task.task_id)

        def _record_blocked(status: str, reason_text: str) -> None:
            store.append_event(
                task.umo,
                task.task_id,
                "journal",
                {
                    "call_id": new_id("call"),
                    "tool": tool_name,
                    "args": safe_args,
                    "status": status,
                    "step_id": task.current_step_id,
                    "plan_version": task.version,
                    "error_summary": str(reason_text or "")[:200],
                },
            )
            if active_task is not None:
                active_task.usage.tool_calls += 1
                active_task.usage.tool_calls_blocked += 1
            if not store.is_ended(task.task_id):
                fresh_b = store.find_task_by_id(task.task_id) or task
                if not fresh_b.is_terminal():
                    fresh_b.usage.tool_calls += 1
                    fresh_b.usage.tool_calls_blocked += 1
                    store.save_task(fresh_b)

        # 4. Hard guards run before consuming any one-shot authorization.
        resource_reason = _check_search_resource_safety(tool_name, args, task)
        if resource_reason:
            _record_blocked("denied", resource_reason)
            raise OperationBlocked(f"[DENY] `{tool_name}` 参数受限：{resource_reason}")

        if not approved_override and self._consume_approved_match(task, tool_name, args):
            approved_override = True

        if not approved_override:
            default_risk = (
                "safe" if tool_name in READ_TOOLS else ("high" if tool_name in CODE_TOOLS else "work")
            )
            tool_risk = profile.tool_risk_overrides.get(tool_name, default_risk)
            decision, reason, outside_paths = assess_call(
                tool_name,
                args,
                task,
                profile=profile,
                risk=tool_risk,
                authorized_env_vars=list(auth_env.keys()),
                storage_root=store.root,
            )
            decision = str(decision or "allow").lower()
            if decision == "deny":
                msg_reason = reason or "超出当前权限范围"
                _record_blocked("denied", msg_reason)
                raise OperationBlocked(
                    f"[DENY] `{tool_name}` 被拒绝：{msg_reason}（请调整参数或方案）。"
                )
            if decision == "review":
                msg_reason = reason or "需要审批"
                _record_blocked("review_blocked", msg_reason)
                sensitive_reason = any(
                    token in msg_reason.lower()
                    for token in ("敏感", "凭证", "密钥", "credential", "secret")
                )
                readonly_boundary = (
                    bool(outside_paths)
                    and (tool_name in READ_TOOLS or is_ro_call)
                    and not sensitive_reason
                )
                if readonly_boundary:
                    raise OperationBlocked(
                        f"[REVIEW] `{tool_name}` 越界（authorized_roots={execution_roots(task)}，"
                        f"outside_paths={outside_paths}）；请调用 `task_approve` 审批或更新 `task_plan.scope_roots`。"
                    )
                raise OperationBlocked(
                    f"[REVIEW] `{tool_name}` 需要审批：{msg_reason}；请调用 `task_approve` 说明操作与影响。"
                )

        # 5. Append "started" journal line with redacted args (NEVER log auth_env)
        call_id = new_id("call")
        store.append_event(
            task.umo,
            task.task_id,
            "journal",
            {
                "call_id": call_id,
                "tool": tool_name,
                "args": safe_args,
                "status": "started",
                "step_id": task.current_step_id,
                "plan_version": task.version,
                "approved_override": approved_override,
            },
        )

        # 6. Align cwd and inject authorized env ONLY into a fresh copy of exec_args
        base_cwd = self._active_base_cwd(task)
        exec_args = copy.deepcopy(args)
        self._align_tool_args_cwd(tool, tool_name, exec_args, task, base_cwd)
        if tool_name in CODE_TOOLS and auth_env and self._tool_accepts_param(tool, "env", allow_var_kw=True):
            existing_env = exec_args.get("env")
            merged_env = dict(existing_env) if isinstance(existing_env, dict) else {}
            merged_env.update(auth_env)
            exec_args["env"] = merged_env

        timeout = float(self.engine.config.get("tool_call_timeout_seconds", 180) or 180)
        is_err = False
        error_summary_override = ""
        raw_text = ""

        def _handle_timeout(detail_msg: str, cause: Exception) -> None:
            nonlocal is_err, error_summary_override, raw_text
            if is_ro_call:
                is_err = True
                error_summary_override = "timeout"
                raw_text = f"工具 `{tool_name}` 执行超时（{timeout}s），只读操作未产生副作用，请缩小范围或重试。"
                return
            store.append_event(
                task.umo,
                task.task_id,
                "journal",
                {
                    "call_id": call_id,
                    "tool": tool_name,
                    "status": "unknown",
                    "error": detail_msg,
                },
            )
            fresh_t = store.find_task_by_id(task.task_id) or task
            if not store.is_ended(task.task_id):
                fresh_t.status = "paused"
                fresh_t.wait_reason = "unknown_call"
                store.save_task(fresh_t)
                return
            raise ExecutionStopped(f"工具 `{tool_name}` 超时，已标记为 unknown 并暂停任务。") from cause

        try:
            local_result = (
                await self._safe_local_grep(exec_args, task, event)
                if tool_name == "astrbot_grep_tool"
                else None
            )
            if local_result is not None:
                raw_text, is_err = local_result
            else:
                raw_res = await self._execute_raw_tool(tool, event, exec_args, timeout)
                raw_text, is_err = _extract_result_text(raw_res)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            _handle_timeout(f"timeout after {timeout}s: {exc}", exc)
            if not is_ro_call:
                if not store.is_ended(task.task_id):
                    await self.send_dm(
                        task.umo,
                        f"⚠️ 工具 `{tool_name}` (`{call_id}`) 执行超时，结果状态未知，任务已暂停等待对账。",
                        kind="alert",
                        task_id=task.task_id,
                        force=True,
                    )
                raise ExecutionStopped(f"工具 `{tool_name}` 超时，已标记为 unknown 并暂停任务。") from exc
        except Exception as exc:
            msg = str(exc)
            if "execution timeout after" in msg.lower():
                _handle_timeout(msg, exc)
                if not is_ro_call:
                    if not store.is_ended(task.task_id):
                        await self.send_dm(
                            task.umo,
                            f"⚠️ 工具 `{tool_name}` (`{call_id}`) 执行超时，结果状态未知，任务已暂停等待对账。",
                            kind="alert",
                            task_id=task.task_id,
                            force=True,
                        )
                    raise ExecutionStopped(f"工具 `{tool_name}` 超时，已标记为 unknown 并暂停任务。") from exc
            else:
                is_err = True
                raw_text = f"工具 `{tool_name}` 执行失败: {msg}"

        # 6b. Large file read (>131KB) auto-degrade when caller omitted offset/limit
        degraded = self._auto_degrade_large_file_read(tool_name, args, raw_text, base_cwd)
        if degraded is not None:
            raw_text = degraded
            is_err = False
            error_summary_override = ""

        # 6c. Combine native isError with text error detection
        detected_err, detected_summary = _detect_tool_text_error(raw_text)
        if tool_name == "astrbot_grep_tool":
            detected_err, detected_summary = False, ""
        elif tool_name == "astrbot_file_read_tool" and detected_err:
            head = str(raw_text or "").lstrip()
            if not head.startswith(("Error reading file:", "Error:", "[Errno ", "FileNotFoundError:")):
                detected_err, detected_summary = False, ""
        is_err = bool(is_err or detected_err)
        if (
            tool_name in {"astrbot_file_edit_tool", "file_edit", "edit_file"}
            and "old string not found in file" in str(raw_text or "").lower()
        ):
            is_err = True
            raw_text = (
                str(raw_text or "").rstrip()
                + "\n[提示] 未匹配到目标文本，请先用 offset/limit 重读对应行段核对精确缩进与换行后再编辑。"
            )

        # 7. Redact secrets, persist non-tiny output, truncate for model ingress
        clean_text = str(store.redact_secrets(raw_text or ""))
        output_bytes = len(clean_text.encode("utf-8"))
        cap_bytes = task.execution_settings.continuity.ingress_cap_bytes
        if output_bytes >= 1024 or output_bytes > cap_bytes:
            saved_path = store.save_tool_result(task.umo, task.task_id, call_id, clean_text)
            saved_path_str = str(saved_path)
            result_rel_path = str(saved_path.relative_to(store.root)).replace("\\", "/")
        else:
            saved_path_str = ""
            result_rel_path = ""
        final_text = truncate_tool_output(
            clean_text, cap_bytes=cap_bytes, saved_path=saved_path_str
        )

        # 8. O(1) append completed/failed journal line & update usage + ProgressGuard
        journal_payload: dict[str, Any] = {
            "call_id": call_id,
            "tool": tool_name,
            "status": "failed" if is_err else "completed",
            "output_bytes": output_bytes,
            "result_path": result_rel_path,
        }
        if is_err:
            journal_payload["error_summary"] = (
                error_summary_override or detected_summary or _first_line_summary(clean_text, 200)
            )[:200]
        store.append_event(task.umo, task.task_id, "journal", journal_payload)

        if active_task is not None:
            active_task.usage.tool_calls += 1
            if is_err:
                active_task.usage.tool_calls_failed += 1
            else:
                active_task.usage.tool_calls_ok += 1

        if not store.is_ended(task.task_id):
            fresh = store.find_task_by_id(task.task_id) or task
            fresh.usage.tool_calls += 1
            if is_err:
                fresh.usage.tool_calls_failed += 1
            else:
                fresh.usage.tool_calls_ok += 1

            guard_obs = self.engine.progress_guard.observe_tool(
                fresh, tool_name, safe_args, ok=not is_err, output=clean_text
            )
            g_action = str(guard_obs.get("action") or "ok").lower()
            g_msg = str(guard_obs.get("message") or "")
            if g_action == "warn" and g_msg:
                final_text = f"{final_text}\n\n[ProgressGuard 警告] {g_msg}"
            elif g_action == "pause":
                fresh.status = "paused"
                fresh.wait_reason = "guard_paused"
                store.save_task(fresh)
                await self.send_dm(
                    fresh.umo,
                    f"⏸️ 任务已由进度保护暂停：{g_msg or '检测到连续无效或重复操作'}",
                    kind="alert",
                    task_id=fresh.task_id,
                    force=True,
                )
                return [_make_tool_result(final_text, is_error=is_err)]

            store.save_task(fresh)

        return [_make_tool_result(final_text, is_error=is_err)]

    # ── Approved Batch One-Shot Execution ────────────────────────────────────

    async def resume_approved_batch(self, event: Any, task: TaskMeta) -> list[dict[str, Any]]:
        store = self.engine.store
        receipts: list[dict[str, Any]] = []
        pending_batches = [
            a
            for a in task.approvals
            if a.approval_type == "tool_batch" and a.status == "approved"
        ]
        if not pending_batches:
            return receipts

        profile = await self._require_task_profile(task)
        toolset = self.build_task_toolset(task, profile, event)
        consumed_targets: list[tuple[str, int]] = []

        for appr in pending_batches:
            for call_idx, call_spec in enumerate(appr.calls):
                if call_spec.get("execution_status", call_spec.get("status", "pending")) not in {"", "pending", None}:
                    continue
                tname = str(call_spec.get("tool_name") or call_spec.get("tool") or call_spec.get("name") or "")
                targs = dict(call_spec.get("arguments") or call_spec.get("args") or {})
                tool = toolset.get_tool(tname) if hasattr(toolset, "get_tool") else None
                if tool is None and self.engine.context is not None:
                    for cand in self._collect_host_tools(task, event):
                        if getattr(cand, "name", "") == tname:
                            tool = _clone_tool(cand)
                            break

                if tool is None:
                    consumed_targets.append((appr.approval_id, call_idx))
                    receipts.append(
                        {
                            "approval_id": appr.approval_id,
                            "tool_name": tname,
                            "arguments": store.redact_secrets(targs),
                            "ok": False,
                            "receipt": f"未找到已批准的工具 `{tname}`。",
                        }
                    )
                    continue

                try:
                    res = await self.invoke_tool(
                        event, tool, targs, task.task_id, approved_override=True
                    )
                    text, is_err = _extract_result_text(res)
                    consumed_targets.append((appr.approval_id, call_idx))
                    receipts.append(
                        {
                            "approval_id": appr.approval_id,
                            "tool_name": tname,
                            "arguments": store.redact_secrets(targs),
                            "ok": not is_err,
                            "receipt": text[:1200],
                        }
                    )
                except ExecutionStopped as exc:
                    consumed_targets.append((appr.approval_id, call_idx))
                    receipts.append(
                        {
                            "approval_id": appr.approval_id,
                            "tool_name": tname,
                            "arguments": store.redact_secrets(targs),
                            "ok": False,
                            "receipt": str(exc),
                        }
                    )
                    break
                except Exception as exc:
                    consumed_targets.append((appr.approval_id, call_idx))
                    receipts.append(
                        {
                            "approval_id": appr.approval_id,
                            "tool_name": tname,
                            "arguments": store.redact_secrets(targs),
                            "ok": False,
                            "receipt": f"执行失败: {exc}",
                        }
                    )

        if consumed_targets and not store.is_ended(task.task_id):
            fresh = store.load_task(task.umo, task.task_id) or store.find_task_by_id(task.task_id) or task
            if not store.is_ended(task.task_id):
                for appr_id, call_idx in consumed_targets:
                    for f_appr in fresh.approvals:
                        if f_appr.approval_id == appr_id:
                            if 0 <= call_idx < len(f_appr.calls):
                                f_appr.calls[call_idx]["execution_status"] = "consumed"
                                f_appr.calls[call_idx]["status"] = "consumed"
                            if all(
                                c.get("execution_status", c.get("status", "pending")) not in {"", "pending", None}
                                for c in f_appr.calls
                            ):
                                f_appr.status = "consumed"
                                f_appr.resolved_at = f_appr.resolved_at or now_iso()
                            break
                store.save_task(fresh)
        return receipts

    # ── Isolated Conversation Helper ─────────────────────────────────────────

    async def _load_isolated_conversation(
        self, conv_mgr: Any, task: TaskMeta, cid: str
    ) -> tuple[Any, list[dict[str, Any]]]:
        if conv_mgr is None:
            return SimpleNamespace(cid=cid, history="[]", token_usage=0), []

        conv = None
        if hasattr(conv_mgr, "get_conversation"):
            try:
                conv = await conv_mgr.get_conversation(
                    task.umo, cid, create_if_not_exists=False
                )
            except TypeError:
                conv = await conv_mgr.get_conversation(task.umo, cid)

        if conv is None and hasattr(conv_mgr, "db") and hasattr(conv_mgr.db, "create_conversation"):
            platform_id = task.umo.split(":", 1)[0] if ":" in task.umo else "agent_lab"
            try:
                await conv_mgr.db.create_conversation(
                    user_id=task.umo,
                    platform_id=platform_id,
                    content=[],
                    title=f"[AgentLab] {task.goal[:40]}",
                    cid=cid,
                )
                conv = await conv_mgr.get_conversation(
                    task.umo, cid, create_if_not_exists=False
                )
            except Exception:
                conv = None

        if conv is None:
            conv = SimpleNamespace(cid=cid, history="[]", token_usage=0)

        raw_hist = getattr(conv, "history", "[]")
        if isinstance(raw_hist, list):
            contexts = list(raw_hist)
        else:
            try:
                parsed = json.loads(raw_hist or "[]")
                contexts = parsed if isinstance(parsed, list) else []
            except Exception:
                contexts = []
        return conv, contexts

    # ── Single Agent Turn Execution ──────────────────────────────────────────

    async def run_task_turn(self, event: Any, task: TaskMeta) -> dict[str, Any]:
        store = self.engine.store
        ctx = self.engine.context
        if store.is_ended(task.task_id) or task.status != "running":
            return {"ok": False, "reason": "not_running"}
        profile = await self._require_task_profile(task)

        turn_event = copy.copy(event) if event is not None else SimpleNamespace(unified_msg_origin=task.umo)
        try:
            setattr(turn_event, "agent_lab_runtime", task.task_id)
        except Exception:
            pass
        if hasattr(turn_event, "extras") and isinstance(turn_event.extras, dict):
            turn_event.extras["agent_lab_runtime"] = task.task_id

        # 1. Refresh workspace & execute any newly approved batch once
        task = await self.refresh_workspace(turn_event, task)
        receipts = await self.resume_approved_batch(turn_event, task)
        task = store.find_task_by_id(task.task_id) or task
        if store.is_ended(task.task_id) or task.status != "running":
            return {"ok": False, "reason": task.wait_reason or task.status}

        # 2. Resolve provider, persona, skills, and isolated conversation
        if ctx is None:
            raise RuntimeError("AstrBot context is required to run task turn.")

        provider_id = await ctx.get_current_chat_provider_id(task.umo)
        provider = ctx.get_provider_by_id(provider_id)
        if provider is None and hasattr(ctx, "provider_manager"):
            pm = ctx.provider_manager
            if hasattr(pm, "get_provider_by_id"):
                maybe = pm.get_provider_by_id(provider_id)
                provider = await maybe if inspect.isawaitable(maybe) else maybe
        if provider is None:
            raise RuntimeError(f"Provider {provider_id} not found")

        cfg = ctx.get_config(umo=task.umo) if hasattr(ctx, "get_config") else {}
        provider_settings = (cfg or {}).get("provider_settings", {}) if isinstance(cfg, dict) else {}
        persona_res = resolve_source_persona(ctx, task.umo, provider_settings)
        persona = await persona_res if inspect.isawaitable(persona_res) else persona_res
        persona_prompt = format_persona_prompt(persona)

        if bool(getattr(profile, "include_host_skills", False)):
            skills_res = format_host_skills_prompt(ctx, cfg, persona)
            host_skills = await skills_res if inspect.isawaitable(skills_res) else skills_res
        else:
            host_skills = ""

        cid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"agent-lab:{task.task_id}"))
        conv_mgr = getattr(ctx, "conversation_manager", None)
        conv, contexts = await self._load_isolated_conversation(conv_mgr, task, cid)

        project = store.get_project(task.project_id)
        proj_creds = (
            project.execution_settings.authorized_credentials
            if project
            else task.execution_settings.authorized_credentials
        )
        authorized_creds = store.resolve_authorized_credentials(
            task.project_id, profile.authorized_credentials, proj_creds
        )

        # 3. Strictly static system prompt + incremental wake message
        system_prompt = build_static_system_prompt(persona_prompt, profile, host_skills)
        wake_msg, wake_metric = prepare_wake_message(
            store,
            task,
            contexts,
            project_summary=store.task_summary_for_project(task.project_id),
            project_task_prompt=project.execution_settings.task_prompt if project else "",
            authorized_creds=authorized_creds,
            approved_receipts=receipts,
        )

        if isinstance(wake_metric, dict):
            task.usage.last_context_chars = int(
                wake_metric.get("chars", wake_metric.get("context_chars", task.usage.last_context_chars)) or 0
            )
            task.usage.last_estimated_tokens = int(
                wake_metric.get("estimated_tokens", estimate_tokens(wake_msg)) or 0
            )
        else:
            task.usage.last_estimated_tokens = estimate_tokens(wake_msg)

        metered_provider = MeteredProvider(
            provider,
            store=store,
            task=task,
            max_total_tokens=task.execution_settings.budget.max_total_tokens,
            max_tokens_per_tick=task.execution_settings.budget.max_tokens_per_tick,
        )

        toolset = self.build_task_toolset(task, profile, turn_event)
        if _AstrToolLoopAgentRunner is None or _AstrProviderRequest is None:
            raise RuntimeError("AstrBot ToolLoopAgentRunner is unavailable in this environment.")

        runner = _AstrToolLoopAgentRunner()
        tool_executor = _TaskToolExecutor(self, task.task_id, runner=runner)
        agent_hooks = _TaskAgentHooks(self, task.task_id, runner=runner)
        request = _AstrProviderRequest(
            prompt=wake_msg,
            contexts=contexts,
            system_prompt=system_prompt,
            func_tool=toolset,
            conversation=conv,
            session_id=cid,
        )
        timeout_val = max(
            1, int(self.engine.config.get("tool_call_timeout_seconds", 180) or 180)
        )
        if _AstrContextWrapper is not None and _AstrAgentContext is not None:
            try:
                run_context: Any = _AstrContextWrapper(
                    context=_AstrAgentContext(context=ctx, event=turn_event),
                    tool_call_timeout=timeout_val,
                )
            except Exception:
                run_context = SimpleNamespace(
                    context=SimpleNamespace(context=ctx, event=turn_event),
                    tool_call_timeout=timeout_val,
                    messages=[],
                )
        else:
            run_context = SimpleNamespace(
                context=SimpleNamespace(context=ctx, event=turn_event),
                tool_call_timeout=timeout_val,
                messages=[],
            )

        self._turn_fences[task.task_id] = (
            task.authorization_version,
            task.input_revision,
        )
        self._active_runners[task.task_id] = runner
        self._active_tasks[task.task_id] = task

        try:
            await runner.reset(
                provider=metered_provider,
                request=request,
                run_context=run_context,
                tool_executor=tool_executor,
                agent_hooks=agent_hooks,
                streaming=False,
            )

            # Wrap runner.request_context_manager in StageContextManager
            inner_mgr = getattr(runner, "request_context_manager", None)
            tool_schemas_dump = [
                {
                    "name": getattr(t, "name", ""),
                    "description": getattr(t, "description", ""),
                    "parameters": getattr(t, "parameters", {}),
                }
                for t in toolset
            ]
            runner.request_context_manager = StageContextManager(
                store,
                task,
                metered_provider,
                inner=inner_mgr,
                compactor=self.compactor,
                static_system_prompt=system_prompt,
                tool_schemas=tool_schemas_dump,
            )

            max_steps = int(task.execution_settings.budget.native_steps or 24)
            async for _ in runner.step_until_done(max_steps):
                if store.is_ended(task.task_id):
                    runner.request_stop()
                    break

            final_resp = runner.get_final_llm_resp()
            final_text = str(getattr(final_resp, "completion_text", "") or "").strip()
            return {
                "ok": True,
                "completion_text": str(store.redact_secrets(final_text)),
                "usage": task.usage.to_dict(),
            }
        except HandoffError as exc:
            fresh = store.find_task_by_id(task.task_id) or task
            if not store.is_ended(task.task_id):
                fresh.status = "paused"
                fresh.wait_reason = "handoff_error"
                store.save_task(fresh)
                await self.send_dm(
                    fresh.umo,
                    f"⚠️ 上下文交接压缩失败，任务已暂停：{exc}",
                    kind="alert",
                    task_id=fresh.task_id,
                    force=True,
                )
            return {"ok": False, "reason": "handoff_error", "error": str(exc)}
        finally:
            self._turn_fences.pop(task.task_id, None)
            self._active_runners.pop(task.task_id, None)
            self._active_tasks.pop(task.task_id, None)

            if not store.is_ended(task.task_id):
                # Persist only complete tool-call groups back to isolated task conversation
                if conv_mgr is not None and hasattr(conv_mgr, "update_conversation"):
                    msgs = getattr(getattr(runner, "run_context", None), "messages", []) or []
                    safe_history = store.redact_secrets(_sanitize_complete_groups(msgs))
                    try:
                        await conv_mgr.update_conversation(
                            task.umo,
                            cid,
                            history=safe_history,
                            token_usage=task.usage.last_estimated_tokens or None,
                        )
                    except Exception:
                        pass

                fresh = store.find_task_by_id(task.task_id)
                if fresh and not fresh.is_terminal():
                    _merge_usage_totals(fresh.usage, task.usage)
                    store.save_task(fresh)
            else:
                fresh = store.find_task_by_id(task.task_id)
                if fresh and _merge_usage_totals(fresh.usage, task.usage):
                    store.save_task(fresh, active=False, allow_terminal=True)
