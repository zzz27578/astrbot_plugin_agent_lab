"""Context engine for Agent Lab v1.1.0.

Core design guarantees:
1. 100% prefix cache stability: immutable static system prompt only; all mutable
   task/project/step/guidance state lives in user-turn wake messages.
2. Compact 5 control tool schemas (< 2.6 KB JSON) for clean per-task cloning.
3. One-shot ingress tool output truncation with disk pointer (never mutate history mid-cycle).
4. Single-snapshot incremental wake context (`last_wake_snapshot.json`: full / delta / minimal).
5. Archive-first handoff compaction (`ContextCompactor` + `StageContextManager`).
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Callable

from .models import CredentialMeta, Profile, TaskMeta, new_id, now_iso
from .permissions import execution_roots
from .store import AgentLabStore

try:
    from astrbot.core.agent.message import Message as AstrMessage
except Exception:  # pragma: no cover - optional outside AstrBot runtime
    AstrMessage = None  # type: ignore[assignment,misc]

logger = logging.getLogger("astrbot_plugin_agent_lab.context_engine")

WAKE_PREFIX = "[Agent Lab 任务输入"
MINIMAL_WAKE_PREFIX = "[继续]"
HANDOFF_MARKER = "[Agent Lab 阶段交接记录]"
RECEIPT_MARKER = "[Agent Lab 已完成操作事实]"

_CORE_PROTOCOL_LINES = (
    "【Agent Lab 核心协议】\n"
    "1. 两阶段工作区约束：planning 阶段仅只读调研并调用 `task_plan` 提交计划；获批后在 executing 阶段严格按 `authorized_roots` 推进，越界或高危操作通过 `task_approve` 或 `task_plan.scope_roots` 申请。\n"
    "2. 任务控制工具：`task_plan`（立项/修订）、`task_progress`（报进度）、`task_ask`（向用户提问）、`task_approve`（请示审批）、`task_finish`（交付结束）。\n"
    "3. 硬安全底线：严禁读取、输出或泄露敏感凭证（仅通过环境变量使用），严禁对大目录执行全匹配盲扫或绕过权限守卫。"
)

DEFAULT_GUIDANCE_PROMPT = (
    "【协作引导】\n"
    "- 小改动或已在 Git 版本控制下的修改，**不要额外手工创建备份副本**，也无需往计划里硬塞备份步骤；\n"
    "- 面向用户的立项说明、审批请示与最终交付用自然简明的中文沟通，说清目标、改动与验证结果即可；\n"
    "- 多个只读文件/检索查询尽量合并并行调用，大文件优先按 `offset`/`limit` 分段读取，减少无效往返。"
)

TASK_CONTROL_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "task_plan": {
        "description": "提交或更新任务计划与步骤（planning阶段必须调用）。",
        "parameters": {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "任务目标"},
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "title": {"type": "string"},
                            "instruction": {"type": "string"},
                            "stage": {"type": "string"},
                        },
                        "required": ["title"],
                    },
                },
                "completion_conditions": {"type": "array", "items": {"type": "string"}},
                "constraints": {"type": "array", "items": {"type": "string"}},
                "scope_roots": {"type": "array", "items": {"type": "string"}},
                "summary": {"type": "string"},
                "message": {"type": "string", "description": "可选：发给用户的简明立项说明"},
            },
            "required": ["steps"],
        },
    },
    "task_progress": {
        "description": "汇报当前步骤状态与阶段进度。",
        "parameters": {
            "type": "object",
            "properties": {
                "step_id": {"type": "string", "description": "当前步骤 ID"},
                "status": {
                    "type": "string",
                    "enum": ["running", "done", "skipped", "failed"],
                    "description": "当前步骤状态",
                },
                "summary": {"type": "string", "description": "步骤进展或结果简述"},
                "next_step_id": {
                    "type": "string",
                    "description": "仅当当前步骤已 done/skipped 时传入下一步 ID",
                },
                "message": {"type": "string", "description": "可选：同步给用户的简明进度说明"},
            },
            "required": ["step_id", "status"],
        },
    },
    "task_ask": {
        "description": "向用户提出关键问题并暂停等待回答。",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "options": {"type": "array", "items": {"type": "string"}},
                "context": {"type": "string", "description": "提问背景或补充说明"},
            },
            "required": ["question"],
        },
    },
    "task_approve": {
        "description": "为高危或越界操作申请用户审批。",
        "parameters": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "操作摘要（简明说明要做什么及影响范围）"},
                "reason": {"type": "string", "description": "申请审批的原因"},
                "tool_name": {"type": "string", "description": "待执行的工具名（可选）"},
                "arguments": {"type": "object", "description": "待执行工具的参数（可选）"},
                "message": {"type": "string", "description": "可选：发给用户的简明审批请示"},
            },
            "required": ["summary", "reason"],
        },
    },
    "task_finish": {
        "description": "提交最终交付总结并结束任务。",
        "parameters": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "最终交付总结（说明改动、结果与验证）"},
                "message": {"type": "string", "description": "可选：发给用户的最终交付说明"},
            },
            "required": ["summary"],
        },
    },
}

_THINKING_KEYS = frozenset(
    {
        "reasoning",
        "reasoning_content",
        "reasoning_signature",
        "thought_signature",
        "thinking",
        "signature",
        "encrypted",
        "encrypted_content",
        "provider_specific_fields",
        "response_metadata",
    }
)
_THINKING_BLOCK_TYPES = frozenset({"thinking", "reasoning", "redacted_thinking"})
_WRITE_CODE_APPROVAL_TOKENS = (
    "write",
    "edit",
    "patch",
    "replace",
    "create",
    "delete",
    "remove",
    "append",
    "save",
    "modify",
    "insert",
    "rename",
    "move",
    "mkdir",
    "exec",
    "shell",
    "bash",
    "cmd",
    "powershell",
    "python",
    "run_command",
    "run_shell",
    "code",
    "approve",
    "apply",
)
_SUCCEEDED_STATUSES = frozenset({"completed", "succeeded", "success", "ok", "done", "approved"})
_FAILED_STATUSES = frozenset({"failed", "error", "rejected", "cancelled", "denied", "timeout"})


class HandoffError(RuntimeError):
    """Raised when message history structural invariants or handoff preconditions fail."""


# ── Static Prefix Prompt ─────────────────────────────────────────────────────

def build_static_system_prompt(
    persona_text: str,
    profile: Profile,
    host_skills_text: str = "",
) -> str:
    """Assemble 100% immutable static system prompt for prefix cache stability.

    NEVER includes mutable per-task or per-project fields (`project_summary`,
    `project_task_prompt`, `steps`, `guidance`, or `task_id`).
    """
    guidance_text = (
        str(getattr(profile, "editable_guidance_prompt", "") or "").strip()
        or DEFAULT_GUIDANCE_PROMPT
    )
    sections: list[str] = []
    seen: set[str] = set()
    for part in (
        persona_text,
        _CORE_PROTOCOL_LINES,
        guidance_text,
        getattr(profile, "system_prompt", "") or "",
        getattr(profile, "task_prompt", "") or "",
        host_skills_text,
    ):
        cleaned = re.sub(r"\n{3,}", "\n\n", str(part or "").strip())
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            sections.append(cleaned)
    return "\n\n".join(sections)


# ── One-Shot Ingress Tool Output Cap ─────────────────────────────────────────

def truncate_tool_output(
    raw_text: str,
    *,
    cap_bytes: int = 12_288,
    saved_path: str = "",
) -> str:
    """Truncate oversized tool output once at ingress with a concise disk pointer."""
    text = str(raw_text or "")
    encoded = text.encode("utf-8")
    total_bytes = len(encoded)
    if total_bytes <= cap_bytes:
        return text

    target_path = saved_path or "未提供路径"
    reserve = len(f"\n\n[已截断: 显示前 {total_bytes} / 共 {total_bytes} 字节，完整输出见 {target_path}]".encode("utf-8"))
    head_budget = max(1, cap_bytes - reserve) if cap_bytes > reserve + 64 else max(1, int(cap_bytes * 0.85))

    head_raw = encoded[:head_budget].decode("utf-8", errors="ignore")
    last_nl = head_raw.rfind("\n")
    head_text = (head_raw[:last_nl] if last_nl > 0 else head_raw).rstrip("\n")

    shown_bytes = len(head_text.encode("utf-8"))
    pointer = f"[已截断: 显示前 {shown_bytes} / 共 {total_bytes} 字节，完整输出见 {target_path}]"
    return f"{head_text}\n\n{pointer}" if head_text else pointer


# ── Message & Token Helpers ──────────────────────────────────────────────────

def _msg_to_dict(msg: Any) -> dict[str, Any]:
    if isinstance(msg, dict):
        return copy.deepcopy(msg)
    if hasattr(msg, "model_dump"):
        return copy.deepcopy(msg.model_dump())
    out: dict[str, Any] = {
        "role": getattr(msg, "role", "user"),
        "content": getattr(msg, "content", ""),
    }
    tc = getattr(msg, "tool_calls", None)
    if tc is not None:
        out["tool_calls"] = [
            item.model_dump() if hasattr(item, "model_dump") else copy.deepcopy(item)
            for item in tc
        ]
    tc_id = getattr(msg, "tool_call_id", None)
    if tc_id is not None:
        out["tool_call_id"] = tc_id
    return out


def _dict_to_astr_message(msg: dict[str, Any]) -> Any:
    if AstrMessage is None:
        return msg
    return AstrMessage.model_validate(msg)


def _extract_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, dict):
                if "text" in part:
                    chunks.append(str(part.get("text") or ""))
                elif "content" in part:
                    chunks.append(str(part.get("content") or ""))
            elif hasattr(part, "text"):
                chunks.append(str(getattr(part, "text") or ""))
        return "\n".join(c for c in chunks if c)
    return str(content)


def estimate_tokens(obj: Any) -> int:
    """Lightweight token estimator (~1 token per 2 CJK chars or 4 ASCII chars)."""
    if obj is None:
        return 0
    if isinstance(obj, str):
        text = obj
    elif isinstance(obj, (dict, list)):
        text = json.dumps(obj, ensure_ascii=False, default=str)
    elif hasattr(obj, "model_dump"):
        text = json.dumps(obj.model_dump(), ensure_ascii=False, default=str)
    else:
        text = str(obj)
    if not text:
        return 0
    utf8_len = len(text.encode("utf-8", errors="ignore"))
    char_len = len(text)
    return max(1, (utf8_len + char_len + 7) // 8)


# ── Single-Snapshot Incremental Wake Message ─────────────────────────────────

def _norm_path_key(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return os.path.normcase(str(Path(text).resolve(strict=False)))
    except (OSError, ValueError, RuntimeError):
        return os.path.normcase(os.path.normpath(text))


def prepare_wake_message(
    store: AgentLabStore,
    task: TaskMeta,
    contexts: list[dict[str, Any]],
    *,
    project_summary: str = "",
    project_task_prompt: str = "",
    authorized_creds: list[CredentialMeta] | None = None,
    approved_receipts: list[dict[str, Any]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build full, delta, or minimal wake context using a single `last_wake_snapshot.json`."""
    authorized_roots = execution_roots(task)
    auth_root_keys = {_norm_path_key(r) for r in authorized_roots if _norm_path_key(r)}
    exec_cwd_key = _norm_path_key(task.execution_cwd)
    sw_key = _norm_path_key(task.session_workspace_root)
    session_ws = (
        task.session_workspace_root
        if (
            task.session_workspace_root
            and sw_key
            and sw_key != exec_cwd_key
            and sw_key not in auth_root_keys
        )
        else ""
    )
    candidate_roots = [
        r
        for r in (task.scope_roots or [])
        if str(r or "").strip() and _norm_path_key(r) not in auth_root_keys
    ]
    cred_meta_list = [
        {
            "id": c.credential_id,
            "label": c.label,
            "env_var": c.env_var,
            "note": c.note,
        }
        for c in (authorized_creds or [])
    ]
    compact_steps = [
        {
            "id": s.id,
            "title": s.title,
            "status": s.status,
            **({"stage": s.stage} if s.stage else {}),
        }
        for s in task.steps
    ]
    steer_items = list(getattr(task, "pending_steer", None) or task.guidance or [])
    pending_questions = [
        {"question_id": q.question_id, "question": q.question, "options": list(q.options)}
        for q in task.questions
        if q.status == "pending"
    ]
    answered_questions = [
        {"question_id": q.question_id, "question": q.question, "answer": q.answer}
        for q in task.questions
        if q.status == "answered"
    ]

    raw_snapshot: dict[str, Any] = {
        "task_id": task.task_id,
        "phase": task.phase,
        "goal": task.goal,
        "execution_cwd": task.execution_cwd,
        "authorized_roots": authorized_roots,
        "permission_mode": task.execution_settings.mode,
    }
    optional_fields: dict[str, Any] = {
        "current_step_id": task.current_step_id,
        "plan_version": task.version,
        "approved_version": task.approved_version,
        "input_revision": task.input_revision,
        "brief": task.brief,
        "completion_conditions": list(task.completion_conditions),
        "steps": compact_steps,
        "constraints": list(task.constraints),
        "pending_steer": steer_items,
        "session_workspace_root": session_ws,
        "project_task_prompt": project_task_prompt,
        "project_summary": project_summary,
        "available_credentials": cred_meta_list,
        "pending_questions": pending_questions,
        "answered_questions": answered_questions,
    }
    for k, v in optional_fields.items():
        if v:
            raw_snapshot[k] = v
    if task.phase == "planning" and candidate_roots:
        raw_snapshot["candidate_scope_roots"] = candidate_roots

    snapshot: dict[str, Any] = store.redact_secrets(raw_snapshot)

    task_dir = store.task_dir(task.umo, task.task_id)
    task_dir.mkdir(parents=True, exist_ok=True)
    snap_path = task_dir / "last_wake_snapshot.json"

    has_prior_wake = False
    for item in reversed(contexts or []):
        text = _extract_text(_msg_to_dict(item).get("content"))
        is_wake = (WAKE_PREFIX in text) or text.startswith(MINIMAL_WAKE_PREFIX)
        if HANDOFF_MARKER in text and not is_wake:
            break
        if is_wake:
            has_prior_wake = True
            break
        if HANDOFF_MARKER in text:
            break

    previous: dict[str, Any] | None = None
    if has_prior_wake and snap_path.is_file():
        loaded = store._read_json(snap_path, None)
        if isinstance(loaded, dict):
            previous = loaded

    store._write_json(snap_path, snapshot)
    receipts = store.redact_secrets(list(approved_receipts)) if approved_receipts else []

    if previous is None:
        full_payload = dict(snapshot)
        if receipts:
            full_payload["approved_receipts"] = receipts
        msg = f"{WAKE_PREFIX}]\n{json.dumps(full_payload, ensure_ascii=False)}"
        return msg, {
            "mode": "full",
            "chars": len(msg),
            "estimated_tokens": estimate_tokens(msg),
            "changed_keys": sorted(snapshot.keys()),
        }

    changed_keys = sorted(k for k in snapshot if snapshot.get(k) != previous.get(k))
    if not changed_keys and not receipts:
        step_label = task.current_step_id or "无"
        msg = f"{MINIMAL_WAKE_PREFIX} 当前步骤: {step_label} | 阶段: {task.phase}"
        return msg, {
            "mode": "minimal",
            "chars": len(msg),
            "estimated_tokens": estimate_tokens(msg),
            "changed_keys": [],
        }

    changes = {k: snapshot[k] for k in changed_keys}
    delta_payload: dict[str, Any] = {"changes": changes}
    if receipts:
        delta_payload["approved_receipts"] = receipts
    msg = f"{WAKE_PREFIX}]\n{json.dumps(delta_payload, ensure_ascii=False)}"
    return msg, {
        "mode": "delta",
        "chars": len(msg),
        "estimated_tokens": estimate_tokens(msg),
        "changed_keys": changed_keys,
    }


# ── History Structural Grouping & Sanitization ───────────────────────────────

def _tool_call_id(tc: Any) -> str:
    if isinstance(tc, dict):
        return str(tc.get("id") or "").strip()
    return str(getattr(tc, "id", "") or "").strip()


def _tool_call_name_and_args(tc: Any) -> tuple[str, str]:
    if isinstance(tc, dict):
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = str(fn.get("name") or tc.get("name") or "")
        args = fn.get("arguments") if "arguments" in fn else tc.get("arguments", "")
    else:
        fn = getattr(tc, "function", None)
        name = str(getattr(fn, "name", "") or getattr(tc, "name", "") or "")
        args = getattr(fn, "arguments", getattr(tc, "arguments", ""))
    args_str = args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False)
    return name, args_str


def message_groups(history: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group non-tool messages with following tool results, validating 1:1 tool_call IDs."""
    groups: list[list[dict[str, Any]]] = []
    idx = 0
    total = len(history)
    while idx < total:
        msg = _msg_to_dict(history[idx])
        role = str(msg.get("role") or "")
        if role == "tool":
            raise HandoffError(f"Orphaned tool message at index {idx} (tool_call_id={msg.get('tool_call_id')!r})")

        tool_calls = msg.get("tool_calls") or []
        expected_ids: list[str] = []
        if role == "assistant" and tool_calls:
            for tc in tool_calls:
                cid = _tool_call_id(tc)
                if not cid:
                    raise HandoffError(f"Assistant tool_call missing id at index {idx}")
                expected_ids.append(cid)

        group = [msg]
        idx += 1
        actual_ids: list[str] = []
        while idx < total:
            nxt = _msg_to_dict(history[idx])
            if str(nxt.get("role") or "") != "tool":
                break
            if role != "assistant" or not expected_ids:
                raise HandoffError(
                    f"Tool message at index {idx} has no matching assistant tool_calls"
                )
            tid = str(nxt.get("tool_call_id") or "").strip()
            if not tid:
                raise HandoffError(f"Tool message at index {idx} missing tool_call_id")
            actual_ids.append(tid)
            group.append(nxt)
            idx += 1

        if expected_ids:
            if (
                len(expected_ids) != len(actual_ids)
                or len(set(expected_ids)) != len(expected_ids)
                or set(expected_ids) != set(actual_ids)
            ):
                raise HandoffError(
                    f"Mismatched tool_calls and tool_call_ids: expected={expected_ids}, actual={actual_ids}"
                )

        groups.append(group)
    return groups


def _strip_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if str(k) in _THINKING_KEYS:
                continue
            if k == "content" and isinstance(v, list):
                kept_blocks: list[Any] = []
                for block in v:
                    if isinstance(block, dict):
                        btype = str(block.get("type") or "").lower()
                        if btype in _THINKING_BLOCK_TYPES or block.get("thought") is True:
                            continue
                    kept_blocks.append(_strip_obj(block))
                cleaned[k] = kept_blocks
            else:
                cleaned[k] = _strip_obj(v)
        return cleaned
    if isinstance(obj, list):
        return [_strip_obj(item) for item in obj]
    return copy.deepcopy(obj)


def strip_thinking_metadata(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deep-copy messages and strip thinking/reasoning metadata for summarizer input."""
    return [_strip_obj(_msg_to_dict(m)) for m in messages]


def _is_write_code_or_approval(tool_name: str, j_entry: dict[str, Any]) -> bool:
    lname = tool_name.lower()
    if any(tok in lname for tok in _WRITE_CODE_APPROVAL_TOKENS):
        return True
    kind = str(j_entry.get("category") or j_entry.get("action_type") or j_entry.get("risk") or "").lower()
    return kind in {"write", "code", "approval", "work", "high"}


def _journal_succeeded(j_entry: dict[str, Any] | None) -> bool:
    if not j_entry:
        return False
    status = str(j_entry.get("status") or "").strip().lower()
    if status in _FAILED_STATUSES:
        return False
    if status in _SUCCEEDED_STATUSES:
        return True
    return bool(j_entry.get("ok") is True or j_entry.get("success") is True)


def fold_large_receipts(
    history: list[dict[str, Any]],
    journal: list[dict[str, Any]],
    archive_path: Path,
    storage_root: Path,
    *,
    threshold_chars: int = 8192,
) -> list[dict[str, Any]]:
    """Replace oversized completed write/code/approval tool groups with compact receipts."""
    resolved_archive = Path(archive_path).resolve()
    resolved_root = Path(storage_root).resolve()
    if not resolved_archive.is_file():
        raise HandoffError(f"Archive file does not exist: {archive_path}")
    try:
        rel_archive = str(resolved_archive.relative_to(resolved_root)).replace("\\", "/")
    except ValueError as exc:
        raise HandoffError(f"Archive path {archive_path} is outside storage root {storage_root}") from exc

    journal_by_id: dict[str, dict[str, Any]] = {}
    for row in journal or []:
        if isinstance(row, dict) and row.get("call_id"):
            journal_by_id[str(row["call_id"])] = row

    groups = message_groups(history)
    result: list[dict[str, Any]] = []
    for group in groups:
        head = group[0]
        tool_calls = head.get("tool_calls") or []
        if head.get("role") != "assistant" or not tool_calls or len(group) <= 1:
            result.extend(group)
            continue

        total_args_chars = 0
        call_summaries: list[dict[str, Any]] = []
        eligible = True
        for tc in tool_calls:
            cid = _tool_call_id(tc)
            tname, args_str = _tool_call_name_and_args(tc)
            total_args_chars += len(args_str)
            j_entry = journal_by_id.get(cid)
            if not _journal_succeeded(j_entry) or not _is_write_code_or_approval(tname, j_entry or {}):
                eligible = False
                break
            summary_txt = str(
                (j_entry or {}).get("summary")
                or (j_entry or {}).get("result_summary")
                or ""
            )[:240]
            call_summaries.append(
                {
                    "call_id": cid,
                    "tool": tname,
                    "status": "completed",
                    "args_chars": len(args_str),
                    "summary": summary_txt,
                }
            )

        if not eligible or total_args_chars < threshold_chars:
            result.extend(group)
            continue

        receipt_payload = {
            "archive": rel_archive,
            "calls": call_summaries,
        }
        receipt_msg = {
            "role": "user",
            "content": f"{RECEIPT_MARKER}\n{json.dumps(receipt_payload, ensure_ascii=False)}",
        }
        orig_len = len(json.dumps(group, ensure_ascii=False, default=str))
        new_len = len(json.dumps([receipt_msg], ensure_ascii=False, default=str))
        if new_len < orig_len:
            result.append(receipt_msg)
        else:
            result.extend(group)
    return result


def _is_tool_or_receipt_group(group: list[dict[str, Any]]) -> bool:
    if len(group) > 1:
        return True
    text = _extract_text(group[0].get("content"))
    return RECEIPT_MARKER in text


def recent_window(
    groups: list[list[dict[str, Any]]],
    token_budget: int,
    count_tokens: Callable[[Any], int] = estimate_tokens,
    *,
    fits: Callable[[list[dict[str, Any]]], bool] | None = None,
) -> list[dict[str, Any]]:
    """Select newest complete atomic groups within token_budget, stopping at HANDOFF_MARKER."""
    eligible_newest_first: list[list[dict[str, Any]]] = []
    for group in reversed(groups):
        if any(HANDOFF_MARKER in _extract_text(m.get("content")) for m in group):
            break
        eligible_newest_first.append(group)

    if not eligible_newest_first or token_budget <= 0:
        return []

    def _ok(msgs: list[dict[str, Any]]) -> bool:
        if count_tokens(msgs) > token_budget:
            return False
        if fits is not None and not fits(msgs):
            return False
        return True

    selected_newest_first: list[list[dict[str, Any]]] = []
    kept_flat: list[dict[str, Any]] = []
    has_tool_or_receipt = False

    for idx, group in enumerate(eligible_newest_first):
        candidate = [*group, *kept_flat]
        if _ok(candidate):
            selected_newest_first.append(group)
            kept_flat = candidate
            if _is_tool_or_receipt_group(group):
                has_tool_or_receipt = True
            continue

        # If nothing kept yet (e.g. newest message alone > budget), still try newest tool/receipt group
        if not kept_flat:
            continue

        # Already have non-tool content; try prioritizing newest tool/receipt group once if missing
        if not has_tool_or_receipt:
            for older_group in eligible_newest_first[idx + 1 :]:
                if _is_tool_or_receipt_group(older_group):
                    cand_with_tool = [*older_group, *kept_flat]
                    if _ok(cand_with_tool):
                        selected_newest_first.append(older_group)
                        kept_flat = cand_with_tool
                        has_tool_or_receipt = True
                    break
        break

    # Fallback: if contiguous scan found nothing (e.g. newest group exceeded budget),
    # check if the newest tool/receipt group fits by itself.
    if not kept_flat:
        for group in eligible_newest_first:
            if _is_tool_or_receipt_group(group) and _ok(group):
                return list(group)

    out: list[dict[str, Any]] = []
    for group in reversed(selected_newest_first):
        out.extend(group)
    return out


# ── Archive-First Handoff Compactor ──────────────────────────────────────────

def _fallback_summary(task: TaskMeta, folded: list[dict[str, Any]], archive_rel: str, reason: str) -> str:
    done_steps = [f"- {s.id}: {s.title} ({s.status})" for s in task.steps[-8:]]
    tail_snippets: list[str] = []
    for m in folded[-6:]:
        txt = _extract_text(m.get("content")).strip()
        if txt:
            tail_snippets.append(f"[{m.get('role')}]: {txt[:260]}")
    lines = [
        f"阶段交接（{reason}），完整历史归档于 `{archive_rel}`。",
        f"目标: {task.goal}",
        f"当前阶段: {task.phase} | 当前步骤: {task.current_step_id or '无'}",
    ]
    if done_steps:
        lines.append("步骤状态:\n" + "\n".join(done_steps))
    if tail_snippets:
        lines.append("近期记录:\n" + "\n".join(tail_snippets))
    return "\n\n".join(lines)


class ContextCompactor:
    """Archive-first context compactor guaranteeing post-compaction size < token_limit."""

    async def compact(
        self,
        store: AgentLabStore,
        task: TaskMeta,
        history: list[dict[str, Any]],
        provider: Any,
        reason: str,
        *,
        token_limit: int,
        count_tokens: Callable[[Any], int] | None = None,
    ) -> list[dict[str, Any]]:
        tok_fn = count_tokens or estimate_tokens
        norm_history = [_msg_to_dict(m) for m in history]
        non_system = [m for m in norm_history if str(m.get("role") or "") != "system"]

        # 1. Validate message_groups on non-system messages before any reduction
        message_groups(non_system)

        # 2. Archive full verbatim history BEFORE reduction
        handoff_id = new_id("hoff")
        handoffs_dir = store.task_handoffs_dir(task.umo, task.task_id)
        handoffs_dir.mkdir(parents=True, exist_ok=True)
        archive_path = handoffs_dir / f"{handoff_id}.json"
        store._write_json(
            archive_path,
            {
                "handoff_id": handoff_id,
                "task_id": task.task_id,
                "reason": reason,
                "created_at": now_iso(),
                "message_count": len(norm_history),
                "messages": store.redact_secrets(norm_history),
            },
        )
        try:
            archive_rel = str(archive_path.resolve().relative_to(store.root.resolve())).replace("\\", "/")
        except ValueError:
            archive_rel = str(archive_path)

        # 3. Fold large completed receipts & strip thinking metadata for summarizer input
        journal = store.latest_journal_by_call(task.umo, task.task_id)
        folded = fold_large_receipts(non_system, journal, archive_path, store.root)
        summary_input = store.redact_secrets(strip_thinking_metadata(folded))

        # 4. Call provider.text_chat with 30s timeout and redact secrets
        summary_cap = int(task.execution_settings.continuity.summary_chars or 5000)
        raw_summary = ""
        if provider is not None and hasattr(provider, "text_chat"):
            sys_inst = (
                "你是任务交接摘要器。请基于历史对话输出简洁、客观的阶段交接摘要，"
                "必须涵盖：已完成事项与已验证结论、关键文件/产物路径、当前步骤与阻塞点、下一步计划及约束。"
                f"禁止编造事实或输出任何密钥。字数严格控制在 {summary_cap} 字符以内。"
            )
            serialized_hist = json.dumps(summary_input, ensure_ascii=False, default=str)
            if len(serialized_hist) > 120_000:
                serialized_hist = (
                    serialized_hist[:30_000]
                    + "\n...[中间历史已归档至 "
                    + archive_rel
                    + "]...\n"
                    + serialized_hist[-85_000:]
                )
            prompt_text = (
                f"交接原因: {reason}\n"
                f"任务目标: {task.goal}\n"
                f"当前阶段: {task.phase} | 当前步骤: {task.current_step_id}\n"
                f"归档路径: {archive_rel}\n\n"
                f"对话历史:\n{serialized_hist}"
            )
            try:
                res = await asyncio.wait_for(
                    provider.text_chat(
                        prompt=prompt_text,
                        system_prompt=sys_inst,
                        contexts=[],
                        _agent_lab_handoff=True,
                    ),
                    timeout=30,
                )
                if isinstance(res, str):
                    raw_summary = res
                else:
                    raw_summary = getattr(res, "completion_text", None) or getattr(res, "text", None) or ""
                    if not raw_summary and res is not None:
                        raw_summary = str(res)
            except Exception as exc:
                logger.warning("Handoff summarizer failed (%s), using fallback summary", exc)
                raw_summary = ""

        if not str(raw_summary).strip():
            raw_summary = _fallback_summary(task, folded, archive_rel, reason)

        clean_summary = str(store.redact_secrets(str(raw_summary))).strip()
        if len(clean_summary) > summary_cap:
            clean_summary = clean_summary[:summary_cap].rstrip()

        def _make_handoff_msg(summary_body: str) -> dict[str, Any]:
            header = f"{HANDOFF_MARKER}\n归档文件: {archive_rel}\n原因: {reason}"
            body = f"{header}\n\n{summary_body}" if summary_body else header
            return {"role": "user", "content": body}

        # 5. Select recent window & guarantee total < token_limit (prevent immediate re-handoff loop)
        recent_budget = max(1000, token_limit // 4) if token_limit >= 2000 else max(64, token_limit // 4)
        folded_groups = message_groups(folded)
        recent = recent_window(folded_groups, token_budget=recent_budget, count_tokens=tok_fn)

        handoff_msg = _make_handoff_msg(clean_summary)
        recent_grp_list = message_groups(recent) if recent else []

        while recent_grp_list and tok_fn([handoff_msg, *recent]) >= token_limit:
            recent_grp_list.pop(0)
            recent = [m for grp in recent_grp_list for m in grp]

        if tok_fn([handoff_msg, *recent]) >= token_limit and clean_summary:
            lo, hi = 0, len(clean_summary)
            best = ""
            while lo <= hi:
                mid = (lo + hi) // 2
                cand = _make_handoff_msg(clean_summary[:mid])
                if tok_fn([cand, *recent]) < token_limit:
                    best = clean_summary[:mid]
                    lo = mid + 1
                else:
                    hi = mid - 1
            clean_summary = best.rstrip()
            handoff_msg = _make_handoff_msg(clean_summary)

        # 6. Update usage & continuity state and persist
        compacted = [handoff_msg, *recent]
        task.usage.handoff_count += 1
        task.usage.last_handoff_chars = len(handoff_msg["content"])
        task.usage.last_handoff_tokens = tok_fn(compacted)
        cstate = dict(task.continuity_state or {})
        cstate.update(
            {
                "last_handoff_id": handoff_id,
                "last_handoff_at": now_iso(),
                "last_handoff_reason": reason,
                "last_archive_path": archive_rel,
                "pending_reason": "",
            }
        )
        task.continuity_state = cstate
        store.save_task(task)
        store.append_event(
            task.umo,
            task.task_id,
            "handoff",
            {
                "handoff_id": handoff_id,
                "reason": reason,
                "archive_path": archive_rel,
                "handoff_chars": task.usage.last_handoff_chars,
                "handoff_tokens": task.usage.last_handoff_tokens,
            },
        )
        return compacted


# ── Stage-Aware Context Manager Wrapper ──────────────────────────────────────

class StageContextManager:
    """Wraps AstrBot runner's context manager to enforce stage & token-limit handoffs."""

    def __init__(
        self,
        store: AgentLabStore,
        task: TaskMeta,
        provider: Any = None,
        *,
        inner: Any = None,
        compactor: ContextCompactor | None = None,
        static_system_prompt: str = "",
        tool_schemas: Any = None,
        prompt_tokens: int | None = None,
        provider_max_ctx: int = 0,
        native_max_ctx: int = 0,
    ) -> None:
        self.store = store
        self.task = task
        self.umo = task.umo
        self.task_id = task.task_id
        self.provider = provider
        self.inner = inner
        self.compactor = compactor or ContextCompactor()
        self.continuity = task.execution_settings.continuity
        self.static_system_prompt = static_system_prompt
        self.tool_schemas = tool_schemas
        if prompt_tokens is not None:
            self.prompt_tokens = int(prompt_tokens)
        else:
            self.prompt_tokens = estimate_tokens(static_system_prompt) + estimate_tokens(tool_schemas)

        if provider_max_ctx > 0:
            self.provider_max_ctx = int(provider_max_ctx)
        else:
            pcfg = getattr(provider, "provider_config", None) if provider is not None else None
            self.provider_max_ctx = int((pcfg or {}).get("max_context_tokens") or 0) if isinstance(pcfg, dict) else 0

        if native_max_ctx > 0:
            self.native_max_ctx = int(native_max_ctx)
        else:
            icfg = getattr(inner, "config", None) if inner is not None else None
            self.native_max_ctx = int(getattr(icfg, "max_context_tokens", 0) or 0)

    def __getattr__(self, name: str) -> Any:
        inner = self.__dict__.get("inner")
        if inner is not None:
            return getattr(inner, name)
        raise AttributeError(f"{type(self).__name__} object has no attribute {name!r}")

    def count_tokens(self, messages: list[Any], trusted_token_usage: int = 0) -> int:
        native_counter = getattr(self.inner, "token_counter", None) if self.inner is not None else None
        base: int | None = None
        if native_counter is not None and hasattr(native_counter, "count_tokens"):
            try:
                if AstrMessage is not None:
                    msg_objs = [
                        _dict_to_astr_message(m) if isinstance(m, dict) else m
                        for m in messages
                    ]
                else:
                    msg_objs = list(messages)
                base = int(native_counter.count_tokens(msg_objs, trusted_token_usage))
            except Exception:
                base = None
        if base is None:
            if trusted_token_usage and trusted_token_usage > 0:
                base = int(trusted_token_usage)
            else:
                base = estimate_tokens([_msg_to_dict(m) for m in messages])
        return base + self.prompt_tokens

    def _effective_limit(self, task: TaskMeta) -> int:
        continuity = task.execution_settings.continuity
        candidates = [continuity.context_tokens]
        if self.provider_max_ctx > 0:
            candidates.append(self.provider_max_ctx)
        if self.native_max_ctx > 0:
            candidates.append(self.native_max_ctx)
        capacity = min(candidates)
        return max(1, (capacity * continuity.context_percent) // 100)

    async def process(self, messages: list[Any], trusted_token_usage: int = 0) -> list[Any]:
        reloaded = self.store.load_task(self.umo, self.task_id)
        task = reloaded or self.task
        self.task = task
        self.continuity = task.execution_settings.continuity

        limit = self._effective_limit(task)
        tokens = self.count_tokens(messages, trusted_token_usage=trusted_token_usage)
        prev_estimated = int(task.usage.last_estimated_tokens or 0)
        new_estimated = max(prev_estimated, tokens)
        task.usage.last_estimated_tokens = new_estimated

        cstate = dict(task.continuity_state or {})
        pending_reason = str(cstate.get("pending_reason") or "").strip()
        min_handoff_ratio = float(getattr(self.continuity, "min_handoff_ratio", 0.6) or 0.6)
        stage_pending = pending_reason in {"stage_changed", "stage_completed"}

        if tokens >= limit:
            reason = pending_reason if stage_pending else "token_limit"
        elif stage_pending and tokens >= int(limit * min_handoff_ratio):
            reason = pending_reason
        else:
            dirty = new_estimated != prev_estimated
            if stage_pending:
                cstate["pending_reason"] = ""
                task.continuity_state = cstate
                dirty = True
            if dirty:
                self.store.save_task(task)
            return messages

        had_message_objs = any(not isinstance(m, dict) and hasattr(m, "model_dump") for m in messages)
        dict_msgs = [_msg_to_dict(m) for m in messages]
        system_msgs = [m for m in dict_msgs if str(m.get("role") or "") == "system"]

        compacted = await self.compactor.compact(
            self.store,
            task,
            dict_msgs,
            self.provider,
            reason,
            token_limit=limit,
            count_tokens=lambda ms: self.count_tokens(ms, trusted_token_usage=0),
        )
        merged = [*system_msgs, *compacted]
        if had_message_objs and AstrMessage is not None:
            return [_dict_to_astr_message(m) for m in merged]
        return merged


__all__ = [
    "ContextCompactor",
    "DEFAULT_GUIDANCE_PROMPT",
    "HANDOFF_MARKER",
    "HandoffError",
    "MINIMAL_WAKE_PREFIX",
    "RECEIPT_MARKER",
    "StageContextManager",
    "TASK_CONTROL_TOOL_SCHEMAS",
    "WAKE_PREFIX",
    "build_static_system_prompt",
    "estimate_tokens",
    "fold_large_receipts",
    "message_groups",
    "prepare_wake_message",
    "recent_window",
    "strip_thinking_metadata",
    "truncate_tool_output",
]
