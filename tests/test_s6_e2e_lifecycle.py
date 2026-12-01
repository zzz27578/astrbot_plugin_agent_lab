"""Scenario 6: Full Two-Phase Blank-Task Lifecycle end-to-end tests."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agent_lab.bridge import OperationBlocked
from agent_lab.context_engine import TASK_CONTROL_TOOL_SCHEMAS
from tests.conftest import make_tool


def test_full_two_phase_blank_task_lifecycle(lab_env):
    umo = "aiocqhttp:FriendMessage:e2e_admin"
    proj = lab_env.store.save_project(
        {
            "title": "E2E Project",
            "source_umo": umo,
            "execution_settings": {
                "mode": "standard",
                "roots": [str(lab_env.workspace)],
            },
        },
        select_for_umo=umo,
    )

    # 1. Start blank task (NO event -> verify immediate initial state without blind propose() LLM call)
    task = asyncio.run(
        lab_env.engine.start_task(
            umo,
            "新增 calc.py 并通过 pytest 验证",
            project_id=proj.project_id,
            constraints=["不得修改 README.md"],
        )
    )
    assert task.phase == "planning"
    assert task.status == "running"
    assert task.version == 0
    assert task.approved_version == 0

    # Prepare mock workspace tools
    target_file = lab_env.workspace / "calc.py"
    target_file.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    read_tool = make_tool(
        "astrbot_file_read_tool",
        handler=lambda path, **kw: Path(path).read_text(encoding="utf-8") if Path(path).is_absolute() else (lab_env.workspace / path).read_text(encoding="utf-8"),
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
    )
    write_tool = make_tool(
        "astrbot_file_write_tool",
        handler=lambda path, content, **kw: ((lab_env.workspace / path).write_text(content, encoding="utf-8"), "written")[1],
        parameters={"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}},
    )
    shell_tool = make_tool(
        "astrbot_execute_shell",
        handler=lambda command, **kw: f"ran: {command} -> 1 passed",
        parameters={"type": "object", "properties": {"command": {"type": "string"}}},
    )
    lab_env.ctx.tool_manager.func_list = [read_tool, write_tool, shell_tool]

    # 2. In planning: read succeeds, write is denied (OperationBlocked)
    read_res = asyncio.run(
        lab_env.engine.bridge.invoke_tool(None, read_tool, {"path": "calc.py"}, task.task_id)
    )
    assert "def add" in read_res[0].content[0].text

    with pytest.raises(OperationBlocked):
        asyncio.run(
            lab_env.engine.bridge.invoke_tool(
                None, write_tool, {"path": "calc.py", "content": "x"}, task.task_id
            )
        )

    # 3. Model submits initial plan -> pauses with need_plan_approval
    plan1 = asyncio.run(
        lab_env.engine.submit_plan(
            task.task_id,
            [
                {"id": "s1", "title": "修改 calc.py"},
                {"id": "s2", "title": "运行测试验证"},
            ],
            summary="先读取后实现并测试",
        )
    )
    assert plan1["ok"] is True and plan1["needs_approval"] is True
    assert plan1["wait_reason"] == "need_plan_approval"

    # 4. Admin approves -> transitions to phase="executing", status="running"
    apr1 = asyncio.run(lab_env.engine.resolve_approval(task.task_id, "approved"))
    assert apr1["ok"] is True
    assert apr1["phase"] == "executing"
    assert apr1["status"] == "running"

    # 5. Routine submit_plan (splitting/checking steps) -> stays running, NO re-approval!
    routine = asyncio.run(
        lab_env.engine.submit_plan(
            task.task_id,
            [
                {"id": "s1a", "title": "修改 calc.py 函数", "status": "completed"},
                {"id": "s1b", "title": "补充边界处理", "status": "running"},
                {"id": "s2", "title": "运行测试验证", "status": "pending"},
            ],
            completed_step="s1a",
        )
    )
    assert routine["ok"] is True and routine["needs_approval"] is False
    t_after_routine = lab_env.store.find_task_by_id(task.task_id)
    assert t_after_routine.status == "running"

    # 6. Authority-expanding submit_plan -> pauses for re-approval!
    extra_dir = str(lab_env.tmp_path / "extra_root")
    exp = asyncio.run(
        lab_env.engine.submit_plan(
            task.task_id,
            [
                {"id": "s1a", "title": "修改 calc.py 函数", "status": "completed"},
                {"id": "s2", "title": "运行测试验证", "status": "pending"},
            ],
            goal="顺便重构 README.md 与外部目录",
            scope_roots=[extra_dir],
            remove_constraints=["不得修改 README.md"],
        )
    )
    assert exp["ok"] is True and exp["needs_approval"] is True
    assert exp["wait_reason"] == "need_plan_approval"

    # Approve authority expansion to continue executing
    apr2 = asyncio.run(lab_env.engine.resolve_approval(task.task_id, "approved"))
    assert apr2["status"] == "running"

    # 7. ask_question -> pauses (need_answer) -> answer_question -> resumes cleanly
    q_res = asyncio.run(
        lab_env.engine.ask_question(
            task.task_id,
            "除零时返回 None 还是抛 ValueError？",
            options=["抛 ValueError", "返回 None"],
            recommendation="抛 ValueError",
        )
    )
    assert q_res["ok"] is True and q_res["wait_reason"] == "need_answer"
    assert lab_env.store.find_task_by_id(task.task_id).status == "paused"

    a_res = asyncio.run(lab_env.engine.answer_question(task.task_id, "抛 ValueError"))
    assert a_res["ok"] is True and a_res["status"] == "running"

    # 8. Write calc.py and mark steps completed
    asyncio.run(
        lab_env.engine.bridge.invoke_tool(
            None,
            write_tool,
            {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n\ndef div(a, b):\n    if b == 0:\n        raise ValueError('zero')\n    return a / b\n"},
            task.task_id,
        )
    )
    asyncio.run(
        lab_env.engine.submit_plan(
            task.task_id,
            [
                {"id": "s1a", "title": "修改 calc.py 函数", "status": "completed"},
                {"id": "s2", "title": "运行测试验证", "status": "pending"},
            ],
        )
    )

    # finish_task before completing all plan steps -> rejected!
    bad_finish1 = asyncio.run(
        lab_env.engine.finish_task(task.task_id, "已完成 calc.py 的全部开发工作。")
    )
    assert bad_finish1["ok"] is False and bad_finish1["gaps"]

    # Run passing test command (in standard mode CODE_TOOLS default_risk=high, so approve once or set tool_risk_overrides;
    # test tool_batch approval -> execute shell test -> verify)
    asyncio.run(
        lab_env.engine.request_approval(
            task.task_id,
            operation="运行 pytest",
            reason="验证修改",
            calls=[{"tool_name": "astrbot_execute_shell", "arguments": {"command": "pytest -q"}}],
        )
    )
    asyncio.run(lab_env.engine.resolve_approval(task.task_id, "approved"))
    fresh_t = lab_env.store.find_task_by_id(task.task_id)
    receipts = asyncio.run(lab_env.engine.bridge.resume_approved_batch(None, fresh_t))
    assert receipts and receipts[0]["ok"] is True

    # Mark step s2 completed, then finish_task omitting written filename -> succeeds in v1.1.0
    # and automatically appends modified filenames into final_summary & SUMMARY.md!
    asyncio.run(
        lab_env.engine.submit_plan(
            task.task_id,
            [
                {"id": "s1a", "title": "修改 calc.py 函数", "status": "completed"},
                {"id": "s2", "title": "运行测试验证", "status": "completed"},
            ],
        )
    )
    good_finish = asyncio.run(
        lab_env.engine.finish_task(
            task.task_id,
            "已经通过 pytest -q 测试验证，一切正常。",
        )
    )
    assert good_finish["ok"] is True
    assert good_finish["status"] == "completed"
    assert "calc.py" in good_finish["final_summary"]
    assert lab_env.store.is_ended(task.task_id) is True
    assert "calc.py" in lab_env.store.read_project_summary(proj.project_id)


def test_adversarial_task_approve_schema_vs_bridge_dispatch(lab_env):
    """If the LLM calls task_approve using TASK_CONTROL_TOOL_SCHEMAS (no 'calls' field),
    bridge._dispatch_control_tool should handle it instead of crashing with ValueError."""
    task = asyncio.run(lab_env.engine.start_task("aiocqhttp:FriendMessage:adm_disp", "审批分发测试"))
    task.phase = "executing"
    task.version = 1
    task.approved_version = 1
    lab_env.store.save_task(task)

    # Check schema properties vs bridge dispatch
    schema_props = TASK_CONTROL_TOOL_SCHEMAS["task_approve"]["parameters"]["properties"]
    assert "calls" not in schema_props  # schema doesn't expose calls

    tool = make_tool("task_approve")
    # Model calls task_approve strictly conforming to TASK_CONTROL_TOOL_SCHEMAS
    res = asyncio.run(
        lab_env.engine.bridge.invoke_tool(
            None,
            tool,
            {
                "operation": "astrbot_execute_shell",
                "reason": "需要运行集成测试",
                "impact": "仅读取并测试",
                "rollback": "无",
            },
            task.task_id,
        )
    )
    assert res and '"ok": true' in res[0].content[0].text.lower()


def test_adversarial_plain_function_tool_handler_in_fallback_mode(lab_env):
    """A standard AstrBot FunctionTool(handler=...) executed with event=None (fallback mode)
    must invoke .handler instead of crashing in FunctionTool.call()."""
    from astrbot.core.agent.tool import FunctionTool

    task = asyncio.run(lab_env.engine.start_task("aiocqhttp:FriendMessage:fb1", "fallback handler test"))
    task.phase = "executing"
    task.version = 1
    task.approved_version = 1
    lab_env.store.save_task(task)

    async def my_read(event, path: str = ""):
        return f"read:{path}"

    plain_tool = FunctionTool(
        name="astrbot_file_read_tool",
        description="read",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        handler=my_read,
    )
    res = asyncio.run(
        lab_env.engine.bridge.invoke_tool(None, plain_tool, {"path": "a.txt"}, task.task_id)
    )
    assert res[0].content[0].text == "read:a.txt"


def test_v110_cached_tokens_dedup_journal_logging_and_zero_loss_finish(lab_env):
    from types import SimpleNamespace
    from agent_lab.bridge import MeteredProvider

    proj = lab_env.store.save_project(
        {
            "title": "Usage & Journal v110",
            "workspace_dir": str(lab_env.workspace),
        }
    )
    task = asyncio.run(
        lab_env.engine.start_task(
            "aiocqhttp:FriendMessage:usage_v110",
            "验证缓存Token与去重日志统计",
            project_id=proj.project_id,
        )
    )
    task.phase = "executing"
    task.version = 1
    task.approved_version = 1
    lab_env.store.save_task(task)
    lab_env.engine.bridge._active_tasks[task.task_id] = task

    class _FakeLLM:
        async def text_chat(self, **_kw):
            return SimpleNamespace(
                usage=SimpleNamespace(input=1000, input_cached=400, output=150, total=1150)
            )

    metered = MeteredProvider(_FakeLLM(), store=lab_env.store, task=task)
    asyncio.run(metered.text_chat(prompt="hi"))
    assert task.usage.cached_tokens == 400
    assert task.usage.input_uncached_tokens == 600
    assert task.usage.last_estimated_tokens == 1000

    # 1. Blocked call -> journal status="review_blocked", tool_calls_blocked += 1
    write_tool = make_tool("astrbot_file_write_tool", handler=lambda **_kw: "ok")
    with pytest.raises(OperationBlocked):
        asyncio.run(
            lab_env.engine.bridge.invoke_tool(
                None,
                write_tool,
                {"path": str(lab_env.tmp_path / "outside.txt"), "content": "x"},
                task.task_id,
            )
        )

    # 2. Control tool -> journal category="control", tool_calls_control += 1
    prog_tool = make_tool("task_progress")
    asyncio.run(
        lab_env.engine.bridge.invoke_tool(None, prog_tool, {"summary": "step ok"}, task.task_id)
    )

    # 3. Tool returning traceback text (without is_error) -> _detect_tool_text_error marks failed
    shell_err = make_tool(
        "astrbot_execute_shell",
        handler=lambda **_kw: "Traceback (most recent call last):\nValueError: boom",
    )
    asyncio.run(
        lab_env.engine.bridge.invoke_tool(
            None, shell_err, {"command": "ls"}, task.task_id, approved_override=True
        )
    )

    # 4. Normal OK read tool
    read_tool = make_tool("astrbot_file_read_tool", handler=lambda **_kw: "ok")
    asyncio.run(
        lab_env.engine.bridge.invoke_tool(None, read_tool, {"path": "a.txt"}, task.task_id)
    )

    journal = lab_env.store.latest_journal_by_call(task.umo, task.task_id)
    assert any(j.get("status") == "review_blocked" for j in journal)
    assert any(j.get("category") == "control" for j in journal)
    assert any(j.get("status") == "failed" and "Traceback" in j.get("error_summary", "") for j in journal)

    # Finish via live usage -> zero-loss cached_tokens, last_estimated_tokens, and dedup call_id counts
    live = lab_env.engine.bridge._active_tasks[task.task_id].usage
    fin = asyncio.run(
        lab_env.engine.finish_task(task.task_id, "完成验证", usage=live)
    )
    assert fin["ok"] is True
    ended = lab_env.store.find_task_by_id(task.task_id)
    assert ended.usage.cached_tokens == 400
    assert ended.usage.input_uncached_tokens == 600
    assert ended.usage.last_estimated_tokens == 1000
    assert ended.usage.tool_calls == 4
    assert ended.usage.tool_calls_blocked == 1
    assert ended.usage.tool_calls_control == 1
    assert ended.usage.tool_calls_failed == 1
    assert ended.usage.tool_calls_ok == 1


def test_lightweight_toolset_stability_and_same_turn_auto_approve_fence(lab_env):
    proj = lab_env.store.save_project(
        {
            "title": "Lightweight Same Turn",
            "profile_id": "full_autonomous",
            "workspace_dir": str(lab_env.workspace),
        }
    )
    task = asyncio.run(
        lab_env.engine.start_task(
            "aiocqhttp:FriendMessage:lw_same_turn",
            "Verify stable toolset and same-turn execution after auto-approve",
            project_id=proj.project_id,
        )
    )
    profile = lab_env.store.get_profile("full_autonomous", strict=True)
    target = lab_env.workspace / "demo.py"
    target.write_text("x = 1\n", encoding="utf-8")

    def _edit_handler(path: str, old: str, new: str, **_kw):
        p = Path(path) if Path(path).is_absolute() else (lab_env.workspace / path)
        txt = p.read_text(encoding="utf-8")
        p.write_text(txt.replace(old, new, 1), encoding="utf-8")
        return "Successfully edited file"

    lab_env.ctx.tool_manager.func_list = [
        make_tool("astrbot_file_read_tool", handler=lambda **_kw: "x = 1\n"),
        make_tool("astrbot_file_edit_tool", handler=_edit_handler),
        make_tool("astrbot_file_write_tool", handler=lambda **_kw: "ok"),
        make_tool("astrbot_execute_shell", handler=lambda **_kw: "ok"),
    ]

    plan_ts = lab_env.engine.bridge.build_task_toolset(task, profile, None)
    assert set(plan_ts.names()) >= {"astrbot_file_read_tool", "astrbot_file_edit_tool", "astrbot_file_write_tool", "astrbot_execute_shell"}

    # Simulate an active turn fence before task_plan
    lab_env.engine.bridge._turn_fences[task.task_id] = (task.authorization_version, task.input_revision)
    lab_env.engine.bridge._active_tasks[task.task_id] = task
    try:
        # 1. During planning, edit tool is still hard-denied by permissions.py
        with pytest.raises(OperationBlocked, match="规划/只读"):
            asyncio.run(
                lab_env.engine.bridge.invoke_tool(
                    None,
                    plan_ts.get_tool("astrbot_file_edit_tool"),
                    {"path": "demo.py", "old": "x = 1", "new": "x = 2"},
                    task.task_id,
                )
            )

        # 2. Call task_plan -> auto-approves & updates turn fence in-place
        res_plan = asyncio.run(
            lab_env.engine.bridge.invoke_tool(
                None,
                plan_ts.get_tool("task_plan"),
                {"steps": [{"id": "s1", "title": "Edit demo.py"}]},
                task.task_id,
            )
        )
        plan_payload = json.loads(res_plan[0].content[0].text)
        assert plan_payload["auto_approved"] is True

        # 3. Same-turn task_progress and edit succeed immediately without ExecutionStopped
        asyncio.run(
            lab_env.engine.bridge.invoke_tool(
                None,
                plan_ts.get_tool("task_progress"),
                {"step_id": "s1", "status": "running"},
                task.task_id,
            )
        )
        res_edit = asyncio.run(
            lab_env.engine.bridge.invoke_tool(
                None,
                plan_ts.get_tool("astrbot_file_edit_tool"),
                {"path": "demo.py", "old": "x = 1", "new": "x = 2"},
                task.task_id,
            )
        )
        assert "Successfully edited" in res_edit[0].content[0].text
        assert target.read_text(encoding="utf-8") == "x = 2\n"

        # 4. Executing phase toolset names remain identical to planning phase
        fresh = lab_env.store.find_task_by_id(task.task_id)
        exec_ts = lab_env.engine.bridge.build_task_toolset(fresh, profile, None)
        assert exec_ts.names() == plan_ts.names()
    finally:
        lab_env.engine.bridge._turn_fences.pop(task.task_id, None)
        lab_env.engine.bridge._active_tasks.pop(task.task_id, None)
