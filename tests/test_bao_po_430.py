from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import sys
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import Plain
from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType, PlatformMetadata
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.message import load_messages
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.astr_agent_runtime.context import AstrAgentContext
from astrbot.core.astr_agent_runtime.history import save_agent_history
from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
from astrbot.core.config import AstrBotConfig
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.cron.manager import CronJobManager
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.provider.entities import ProviderMeta
from astrbot.core.skills.skill_manager import SkillManager
from astrbot.core.star.star_manager import PluginManager
from astrbot.core.star.tool_execution import call_local_llm_tool
from astrbot.core.utils.active_event_registry import active_event_registry
from astrbot.core.utils.session_lock import session_lock_manager


PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _load_plugin_module():
    module_name = "astrbot_plugin_bao_po_test_main"
    sys.modules.pop(module_name, None)
    spec = importlib.util.spec_from_file_location(module_name, PLUGIN_ROOT / "main.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        spec.loader.exec_module(module)
    return module, caught


def _make_event(
    text: str,
    *,
    platform_id: str = "aiocqhttp",
    session_id: str = "group_1001",
    sender_id: str = "2002",
) -> AstrMessageEvent:
    msg = AstrBotMessage()
    msg.type = MessageType.GROUP_MESSAGE
    msg.self_id = "999999"
    msg.session_id = session_id
    msg.group_id = session_id
    msg.message_id = "msg_1"
    msg.sender = MessageMember(user_id=sender_id, nickname="Tester")
    msg.message = [Plain(text)]
    msg.message_str = text
    meta = PlatformMetadata(name="aiocqhttp", description="test", id=platform_id)
    return AstrMessageEvent(
        message_str=text,
        message_obj=msg,
        platform_meta=meta,
        session_id=session_id,
    )


class _InMemorySP:
    def __init__(self):
        self.store: dict[tuple[str, str, str], object] = {}

    async def session_get(self, umo: str, key: str, default=None):
        return self.store.get(("umo", umo, key), default)

    async def session_put(self, umo: str, key: str, value):
        self.store[("umo", umo, key)] = value

    async def session_remove(self, umo: str, key: str):
        self.store.pop(("umo", umo, key), None)

    def get(self, key: str, default=None, *, scope: str = "global", scope_id: str = "global"):
        return self.store.get((scope, scope_id, key), default)

    def put(self, key: str, value, *, scope: str = "global", scope_id: str = "global"):
        self.store[(scope, scope_id, key)] = value

    def remove(self, key: str, *, scope: str = "global", scope_id: str = "global"):
        self.store.pop((scope, scope_id, key), None)

    def get_all(self, scope: str = "global", scope_id: str = "global"):
        prefix = (scope, scope_id)
        return {k: v for (s, sid, k), v in self.store.items() if (s, sid) == prefix}

    def range_get(self, scope: str, scope_id: str):
        prefix = (scope, scope_id)
        return [
            SimpleNamespace(key=k, value={"val": v})
            for (s, sid, k), v in self.store.items()
            if (s, sid) == prefix
        ]


def test_import_no_deprecation_warning_and_metadata_valid(tmp_path: Path):
    module, caught = _load_plugin_module()
    dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert dep_warnings == [], f"Unexpected DeprecationWarning: {dep_warnings}"
    assert hasattr(module, "BaoPoPlugin")

    meta = PluginManager._load_plugin_metadata(str(PLUGIN_ROOT))
    assert meta is not None
    assert meta.name == "astrbot_plugin_bao_po"
    assert meta.version == "v0.2.2"
    assert meta.astrbot_version == ">=4.30.0,<5"
    assert meta.links.get("repository") == "https://github.com/zzz27578/astrbot_plugin_baopo"

    schema_path = PLUGIN_ROOT / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    expected_keys = {
        "enable_cutover",
        "enable_llm_tool",
        "require_explicit_confirmation",
        "use_current_provider_for_summary",
        "fallback_summary_provider_id",
        "enable_tool_policy_prompt",
        "tool_policy_prompt",
        "install_context_cutover_skill",
        "delete_old_conversation",
        "enable_scheduled_cutover",
        "scheduled_time",
        "scheduled_timezone",
        "scheduled_session",
        "scheduled_note",
    }
    assert set(schema.keys()) == expected_keys

    cfg = AstrBotConfig(config_path=str(tmp_path / "bao_po_config.json"), schema=schema)
    assert cfg["enable_cutover"] is True
    assert cfg["delete_old_conversation"] is True
    assert cfg["scheduled_time"] == "03:00"
    assert cfg["scheduled_timezone"] == "Asia/Shanghai"


def test_sl_command_real_430_event_sourced_conversation_cutover(tmp_path: Path):
    module, _ = _load_plugin_module()
    mem_sp = _InMemorySP()

    async def _run():
        db = SQLiteDatabase(str(tmp_path / "conv_430.db"))
        await db.initialize()
        try:
            with patch("astrbot.core.conversation_mgr.sp", mem_sp):
                conv_mgr = ConversationManager(db)
                event = _make_event("/sl 记得继续排查接口超时")
                other_event = _make_event("并发中的旧消息")
                umo = event.unified_msg_origin

                old_cid = await conv_mgr.new_conversation(
                    umo,
                    event.get_platform_id(),
                    persona_id="persona_mo",
                    content=[
                        {"role": "user", "content": "帮我看看网关 504 报错"},
                        {"role": "assistant", "content": "已定位到 upstream 超时配置。"},
                    ],
                    title="旧会话",
                )

                llm_calls: list[dict] = []

                async def fake_get_provider_id(target_umo: str) -> str:
                    assert target_umo == umo
                    return "prov_primary"

                async def fake_llm_generate(**kwargs):
                    llm_calls.append(kwargs)
                    return SimpleNamespace(completion_text="前情提要：正在排查网关 504 超时，需继续检查 upstream。")

                ctx = SimpleNamespace(
                    conversation_manager=conv_mgr,
                    get_current_chat_provider_id=fake_get_provider_id,
                    llm_generate=fake_llm_generate,
                )
                plugin = module.BaoPoPlugin(
                    ctx,
                    {
                        "enable_cutover": True,
                        "use_current_provider_for_summary": True,
                        "delete_old_conversation": True,
                    },
                )

                active_event_registry.register(event)
                active_event_registry.register(other_event)
                try:
                    results = [res async for res in plugin.sl_command(event)]
                finally:
                    active_event_registry.unregister(event)
                    active_event_registry.unregister(other_event)

                assert len(results) == 1
                assert "爆破完成" in results[0].get_plain_text()
                assert other_event.is_stopped() is True
                assert event.is_stopped() is False

                assert len(llm_calls) == 1
                assert llm_calls[0]["chat_provider_id"] == "prov_primary"
                assert "网关 504 报错" in llm_calls[0]["prompt"]
                assert "记得继续排查接口超时" in llm_calls[0]["prompt"]

                new_cid = await conv_mgr.get_curr_conversation_id(umo)
                assert new_cid is not None and new_cid != old_cid
                assert await conv_mgr.get_conversation(umo, old_cid) is None

                new_conv = await conv_mgr.get_conversation(umo, new_cid)
                assert new_conv is not None
                assert new_conv.persona_id == "persona_mo"
                assert new_conv.title.startswith("爆破接续 ")

                stored_history = json.loads(new_conv.history)
                assert len(stored_history) == 1
                assert stored_history[0]["role"] == "system"
                assert "正在排查网关 504 超时" in stored_history[0]["content"]

                # Verify AstrBot 4.30 event store projection + ToolLoopAgentRunner load_messages + follow-up turn
                snapshot = await db.conversation_store.read(new_cid)
                assert snapshot is not None
                assert snapshot.messages == stored_history
                loaded_msgs = load_messages(snapshot.messages)
                assert len(loaded_msgs) == 1
                assert loaded_msgs[0].role == "system"

                await conv_mgr.add_message_pair(
                    new_cid,
                    {"role": "user", "content": "继续刚才的排查"},
                    {"role": "assistant", "content": "好的，我们继续看 upstream 超时参数。"},
                )
                after_turn = await conv_mgr.get_conversation(umo, new_cid)
                after_history = json.loads(after_turn.history)
                assert [m["role"] for m in after_history] == ["system", "user", "assistant"]
        finally:
            await db.engine.dispose()

    asyncio.run(_run())


def test_tool_confirmation_context_wrapper_and_fallback_summary(tmp_path: Path):
    module, _ = _load_plugin_module()
    mem_sp = _InMemorySP()

    async def _run():
        db = SQLiteDatabase(str(tmp_path / "tool_430.db"))
        await db.initialize()
        try:
            with patch("astrbot.core.conversation_mgr.sp", mem_sp):
                conv_mgr = ConversationManager(db)
                vague_event = _make_event("感觉上下文有点乱了")

                attempted_providers: list[str] = []

                async def fake_get_provider_id(_umo: str) -> str:
                    return "prov_broken"

                async def fake_llm_generate(**kwargs):
                    attempted_providers.append(kwargs["chat_provider_id"])
                    if kwargs["chat_provider_id"] == "prov_broken":
                        raise RuntimeError("primary timeout")
                    return SimpleNamespace(completion_text="备用模型总结：保留当前任务。")

                ctx = SimpleNamespace(
                    conversation_manager=conv_mgr,
                    get_current_chat_provider_id=fake_get_provider_id,
                    llm_generate=fake_llm_generate,
                )
                plugin = module.BaoPoPlugin(
                    ctx,
                    {
                        "enable_cutover": True,
                        "enable_llm_tool": True,
                        "require_explicit_confirmation": True,
                        "use_current_provider_for_summary": True,
                        "fallback_summary_provider_id": "prov_backup",
                        "delete_old_conversation": False,
                    },
                )

                # Unconfirmed vague message must refuse and ask for confirmation
                refused = await plugin.perform_memory_transfer(
                    vague_event, diary_summary="草稿", user_confirmed=False
                )
                assert "需要用户明确确认" in refused

                # Negative phrasing must refuse even when not explicitly confirmed
                neg_event = _make_event("先不要爆破")
                refused_neg = await plugin.perform_memory_transfer(
                    neg_event, diary_summary="草稿", user_confirmed=False
                )
                assert "需要用户明确确认" in refused_neg

                # ContextWrapper wrapping AstrAgentContext with explicit user request succeeds
                explicit_event = _make_event("帮我立刻爆破上下文")
                old_cid = await conv_mgr.new_conversation(
                    explicit_event.unified_msg_origin,
                    explicit_event.get_platform_id(),
                    content=[{"role": "user", "content": "保留这条记忆"}],
                )
                real_ctx = object.__new__(Context)
                real_ctx.conversation_manager = conv_mgr
                real_ctx.get_current_chat_provider_id = fake_get_provider_id
                real_ctx.llm_generate = fake_llm_generate

                wrapped = ContextWrapper(
                    context=AstrAgentContext(context=real_ctx, event=explicit_event)
                )
                ok_msg = await plugin.perform_memory_transfer(
                    wrapped, diary_summary="补充摘要", user_confirmed=False
                )
                assert "爆破完成" in ok_msg
                assert attempted_providers == ["prov_broken", "prov_backup"]

                # Also verify via AstrBot 4.30 real call_local_llm_tool decorator_handler contract
                event_via_exec = _make_event("立刻爆破一下")
                wrapped_exec = ContextWrapper(
                    context=AstrAgentContext(context=real_ctx, event=event_via_exec)
                )
                tool_outputs = [
                    out
                    async for out in call_local_llm_tool(
                        context=wrapped_exec,
                        handler=plugin.perform_memory_transfer,
                        method_name="decorator_handler",
                        diary_summary="工具链摘要",
                        user_confirmed=True,
                    )
                ]
                assert any("爆破完成" in str(item) for item in tool_outputs)

                # delete_old_conversation=False keeps old conversation intact
                new_cid = await conv_mgr.get_curr_conversation_id(explicit_event.unified_msg_origin)
                assert new_cid != old_cid
                assert await conv_mgr.get_conversation(explicit_event.unified_msg_origin, old_cid) is not None
                new_conv = await conv_mgr.get_conversation(explicit_event.unified_msg_origin, new_cid)
                parsed_history = json.loads(new_conv.history)
                assert parsed_history[0]["role"] == "system"
                assert "备用模型总结" in parsed_history[0]["content"]
        finally:
            await db.engine.dispose()

    asyncio.run(_run())


def test_on_llm_request_injects_policy():
    module, _ = _load_plugin_module()
    plugin = module.BaoPoPlugin(
        SimpleNamespace(),
        {
            "enable_cutover": True,
            "enable_llm_tool": True,
            "enable_tool_policy_prompt": True,
            "tool_policy_prompt": "仅在用户明确要求时调用。",
        },
    )
    req = ProviderRequest(prompt="你好", system_prompt="Base prompt.")
    asyncio.run(plugin.inject_cutover_policy(_make_event("你好"), req))
    assert "Base prompt." in req.system_prompt
    assert "仅在用户明确要求时调用。" in req.system_prompt


def test_skill_sync_uses_native_430_plugin_skill_without_duplicating(tmp_path: Path):
    module, _ = _load_plugin_module()
    mem_sp = _InMemorySP()

    skills_root = tmp_path / "skills"
    plugins_root = tmp_path / "plugins"
    plugin_skill_dst = plugins_root / "astrbot_plugin_bao_po" / "skills" / "context-cutover"
    plugin_skill_dst.mkdir(parents=True, exist_ok=True)
    (plugin_skill_dst / "SKILL.md").write_text(
        (PLUGIN_ROOT / "skills" / "context-cutover" / "SKILL.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    real_mgr = SkillManager(skills_root=str(skills_root), plugins_root=str(plugins_root))

    with (
        patch("astrbot.core.skills.skill_manager.sp", mem_sp),
        patch("astrbot.core.skills.skill_manager.SkillManager", return_value=real_mgr),
    ):
        plugin = module.BaoPoPlugin(SimpleNamespace(), {"install_context_cutover_skill": True})
        plugin._sync_skill_installation()

        # Must NOT copy duplicate files into local skills_root
        assert not (skills_root / "context-cutover").exists()
        listed = real_mgr.list_skills(include_same_names=True)
        assert len(listed) == 1
        assert listed[0].name == "context-cutover"
        assert listed[0].source_type == "plugin"
        assert listed[0].active is True

        # Disabling config must toggle the native plugin skill off
        plugin.config["install_context_cutover_skill"] = False
        plugin._sync_skill_installation()
        listed_after = real_mgr.list_skills(include_same_names=True)
        assert len(listed_after) == 1
        assert listed_after[0].active is False


def test_cron_manager_signatures_and_sync_lifecycle():
    module, _ = _load_plugin_module()

    # Verify real AstrBot 4.30 CronJobManager signatures match what plugin calls
    add_sig = inspect.signature(CronJobManager.add_active_job)
    for param in ("name", "cron_expression", "timezone", "payload", "description", "enabled", "persistent"):
        assert param in add_sig.parameters
    assert "job_type" in inspect.signature(CronJobManager.list_jobs).parameters
    assert "job_id" in inspect.signature(CronJobManager.update_job).parameters
    assert "job_id" in inspect.signature(CronJobManager.delete_job).parameters

    class _FakeCronMgr:
        def __init__(self):
            self.jobs = []
            self.seq = 0

        async def list_jobs(self, job_type: str | None = None):
            assert job_type == "active_agent"
            return list(self.jobs)

        async def add_active_job(self, **kwargs):
            self.seq += 1
            job = SimpleNamespace(job_id=f"job_{self.seq}", **kwargs)
            self.jobs.append(job)
            return job

        async def update_job(self, job_id: str, **kwargs):
            for job in self.jobs:
                if job.job_id == job_id:
                    for k, v in kwargs.items():
                        setattr(job, k, v)
                    return job
            return None

        async def delete_job(self, job_id: str):
            self.jobs = [j for j in self.jobs if j.job_id != job_id]

    async def _run():
        cron_mgr = _FakeCronMgr()
        cfg = {
            "enable_scheduled_cutover": True,
            "scheduled_session": "aiocqhttp:GroupMessage:1001",
            "scheduled_time": "03:30",
            "scheduled_timezone": "Asia/Shanghai",
            "scheduled_note": "晚安爆破",
        }
        plugin = module.BaoPoPlugin(SimpleNamespace(cron_manager=cron_mgr), cfg)
        await plugin._sync_scheduled_cutover()
        assert len(cron_mgr.jobs) == 1
        assert cron_mgr.jobs[0].cron_expression == "30 3 * * *"
        assert cron_mgr.jobs[0].payload["session"] == "aiocqhttp:GroupMessage:1001"

        # Update time
        cfg["scheduled_time"] = "04:15"
        await plugin._sync_scheduled_cutover()
        assert len(cron_mgr.jobs) == 1
        assert cron_mgr.jobs[0].cron_expression == "15 4 * * *"

        # Disable removes job
        cfg["enable_scheduled_cutover"] = False
        await plugin._sync_scheduled_cutover()
        assert cron_mgr.jobs == []

    asyncio.run(_run())


def test_tool_cutover_real_430_tool_loop_with_event_writer_and_deferred_delete(tmp_path: Path):
    """Reproduces the 2026-12-03 00:37:27 ConversationPersistenceError incident end-to-end.

    When perform_memory_transfer runs inside ToolLoopAgentRunner with an active
    AstrBot 4.30 ConversationEventWriter bound to old_cid and delete_old_conversation=True,
    old_cid MUST remain alive until tool result persistence, final assistant reply,
    save_agent_history, and writer.finish_turn() complete, and MUST be deleted immediately after.
    """
    module, _ = _load_plugin_module()
    mem_sp = _InMemorySP()

    class _FakeProvider:
        def __init__(self):
            self.provider_config = {"id": "fake_prov", "type": "openai_chat_completion"}
            self.calls: list[dict] = []

        def meta(self) -> ProviderMeta:
            return ProviderMeta(id="fake_prov", model="fake-model", type="openai_chat_completion")

        def get_model(self) -> str:
            return "fake-model"

        def get_supported_modalities(self):
            return ["text"]

        async def text_chat(self, **kwargs) -> LLMResponse:
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                return LLMResponse(
                    role="tool",
                    tools_call_name=["perform_memory_transfer"],
                    tools_call_args=[
                        {
                            "diary_summary": "用户要求再次执行爆破换房，保留接口超时排查进度与明日日程提醒。",
                            "user_confirmed": True,
                        }
                    ],
                    tools_call_ids=["call_baopo_1"],
                )
            # Second step in the same turn must see the tool result and produce a clean closing reply.
            return LLMResponse(role="assistant", completion_text="换房完成了，我们可以在新会话里继续。")

    async def _run():
        db = SQLiteDatabase(str(tmp_path / "tool_loop_430.db"))
        await db.initialize()
        try:
            with patch("astrbot.core.conversation_mgr.sp", mem_sp):
                conv_mgr = ConversationManager(db)
                event = _make_event("那再爆破一次吧")
                umo = event.unified_msg_origin

                old_cid = await conv_mgr.new_conversation(
                    umo,
                    event.get_platform_id(),
                    persona_id="persona_default",
                    content=[
                        {"role": "user", "content": "明天 09:00 有会议提醒，顺便继续排查网关超时"},
                        {"role": "assistant", "content": "好的，已记下明天 09:00 提醒和排查进度。"},
                    ],
                    title="爆破接续 2026-12-03 00:28",
                )

                async def fake_get_provider_id(_umo: str) -> str:
                    return "prov_primary"

                async def fake_llm_generate(**kwargs):
                    return SimpleNamespace(
                        completion_text="前情提要：明天 09:00 会议提醒与网关超时排查进度待继续。"
                    )

                real_ctx = object.__new__(Context)
                real_ctx.conversation_manager = conv_mgr
                real_ctx.get_current_chat_provider_id = fake_get_provider_id
                real_ctx.llm_generate = fake_llm_generate

                plugin = module.BaoPoPlugin(
                    real_ctx,
                    {
                        "enable_cutover": True,
                        "enable_llm_tool": True,
                        "require_explicit_confirmation": True,
                        "use_current_provider_for_summary": True,
                        "delete_old_conversation": True,
                    },
                )

                tool = FunctionTool(
                    name="perform_memory_transfer",
                    description="执行上下文爆破换房",
                    parameters={
                        "type": "object",
                        "properties": {
                            "diary_summary": {"type": "string"},
                            "user_confirmed": {"type": "boolean"},
                        },
                    },
                    handler=plugin.perform_memory_transfer,
                    handler_module_path="astrbot_plugin_bao_po.main",
                )
                tool_set = ToolSet([tool])
                provider = _FakeProvider()

                # Run Turn 1 inside real session_lock_manager + ConversationEventWriter + ToolLoopAgentRunner
                async with session_lock_manager.acquire_lock(umo):
                    loaded = await db.conversation_store.read_for_execution(old_cid)
                    assert loaded is not None
                    conv_read, snapshot = loaded
                    writer = await conv_mgr.create_event_writer(
                        old_cid,
                        unified_msg_origin=umo,
                        snapshot=snapshot,
                        link_display=False,
                    )
                    await writer.start_turn({"kind": "agent", "umo": umo})

                    req = ProviderRequest(
                        prompt="那再爆破一次吧",
                        system_prompt="你是一个助手。",
                        contexts=list(conv_read.content or []),
                        func_tool=tool_set,
                        conversation=conv_mgr.to_legacy_conversation(conv_read),
                    )
                    runner = ToolLoopAgentRunner()
                    await runner.reset(
                        provider=provider,
                        request=req,
                        run_context=ContextWrapper(
                            context=AstrAgentContext(context=real_ctx, event=event),
                            tool_call_timeout=30,
                        ),
                        tool_executor=FunctionToolExecutor(),
                        agent_hooks=BaseAgentRunHooks(),
                        conversation_event_sink=writer.consume,
                        streaming=False,
                    )
                    async for _ in runner.step_until_done(5):
                        pass

                    final_resp = runner.get_final_llm_resp()
                    assert final_resp is not None
                    assert final_resp.completion_text == "换房完成了，我们可以在新会话里继续。"

                    # Before turn finishes and lock releases, old_cid must still exist and accept persistence!
                    assert await conv_mgr.get_conversation(umo, old_cid) is not None

                    saved = await save_agent_history(
                        req=req,
                        llm_response=final_resp,
                        all_messages=runner.run_context.messages,
                        runner_stats=runner.stats,
                        writer=writer,
                        commit=lambda h, t: conv_mgr.update_conversation(umo, old_cid, history=h, token_usage=t),
                    )
                    assert saved is True
                    await writer.finish_turn("completed")

                # Wait for deferred cleanup task scheduled by perform_memory_transfer
                assert plugin._cleanup_tasks, "Expected deferred cleanup task to be scheduled"
                await asyncio.gather(*list(plugin._cleanup_tasks))

                # Old conversation must now be deleted; new conversation must be active with summary
                assert await conv_mgr.get_conversation(umo, old_cid) is None
                new_cid = await conv_mgr.get_curr_conversation_id(umo)
                assert new_cid is not None and new_cid != old_cid
                new_conv = await conv_mgr.get_conversation(umo, new_cid)
                assert new_conv is not None
                assert new_conv.persona_id == "persona_default"
                new_history = json.loads(new_conv.history)
                assert len(new_history) == 1
                assert new_history[0]["role"] == "system"
                assert "09:00 会议提醒" in new_history[0]["content"]

                # Follow-up turn on new_cid works cleanly
                await conv_mgr.add_message_pair(
                    new_cid,
                    {"role": "user", "content": "继续刚才的话题"},
                    {"role": "assistant", "content": "好的，已记住明天 09:00 会议提醒。"},
                )
                after = await conv_mgr.get_conversation(umo, new_cid)
                assert [m["role"] for m in json.loads(after.history)] == ["system", "user", "assistant"]
        finally:
            await db.engine.dispose()

    asyncio.run(_run())


def test_tool_cutover_waits_for_active_agent_turn_and_sl_defers_when_turn_active(tmp_path: Path):
    """Verifies active AgentTurn discovery and deferred deletion for both tool and concurrent /sl."""
    module, _ = _load_plugin_module()
    mem_sp = _InMemorySP()

    class _FakeTurn:
        def __init__(self, cid: str, event: AstrMessageEvent):
            self.session = SimpleNamespace(id=cid, active_turn=self)
            self.input = SimpleNamespace(event=event)
            self._fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        @property
        def done(self) -> bool:
            return self._fut.done()

        async def result(self) -> str:
            return await self._fut

        def finish(self) -> None:
            self.session.active_turn = None
            if not self._fut.done():
                self._fut.set_result("completed")

    async def _run():
        db = SQLiteDatabase(str(tmp_path / "active_turn_430.db"))
        await db.initialize()
        try:
            with patch("astrbot.core.conversation_mgr.sp", mem_sp):
                conv_mgr = ConversationManager(db)
                event = _make_event("直接爆破")
                umo = event.unified_msg_origin
                old_cid = await conv_mgr.new_conversation(
                    umo,
                    event.get_platform_id(),
                    content=[{"role": "user", "content": "旧话题"}],
                )

                fake_turn = _FakeTurn(old_cid, event)
                fake_runtime = SimpleNamespace(
                    active_turn=lambda target_umo: fake_turn if target_umo == umo and not fake_turn.done else None,
                    _sessions={("main", old_cid): fake_turn.session},
                )
                ctx = SimpleNamespace(
                    conversation_manager=conv_mgr,
                    agent=SimpleNamespace(_runtimes={"astrbot": fake_runtime}),
                )
                plugin = module.BaoPoPlugin(
                    ctx,
                    {
                        "enable_cutover": True,
                        "enable_llm_tool": True,
                        "use_current_provider_for_summary": False,
                        "delete_old_conversation": True,
                    },
                )

                res = await plugin.perform_memory_transfer(
                    event, diary_summary="带入新对话的前情提要", user_confirmed=True
                )
                assert "爆破完成" in res
                assert "自动清理" in res

                # Give background task a chance to start awaiting fake_turn.result()
                await asyncio.sleep(0.02)
                assert await conv_mgr.get_conversation(umo, old_cid) is not None

                # Once active turn settles, old_cid is deleted immediately without touching new_cid
                fake_turn.finish()
                await asyncio.gather(*list(plugin._cleanup_tasks))
                assert await conv_mgr.get_conversation(umo, old_cid) is None

                new_cid = await conv_mgr.get_curr_conversation_id(umo)
                assert new_cid is not None and new_cid != old_cid

                # Now simulate concurrent /sl while a turn is active on new_cid
                sl_event = _make_event("/sl")
                turn_on_new = _FakeTurn(new_cid, _make_event("正在聊着"))
                fake_runtime.active_turn = (
                    lambda target_umo: turn_on_new if target_umo == umo and not turn_on_new.done else None
                )
                fake_runtime._sessions = {("main", new_cid): turn_on_new.session}

                sl_results = [r async for r in plugin.sl_command(sl_event)]
                assert len(sl_results) == 1
                assert "爆破完成" in sl_results[0].get_plain_text()
                await asyncio.sleep(0.02)
                assert await conv_mgr.get_conversation(umo, new_cid) is not None

                turn_on_new.finish()
                await asyncio.gather(*list(plugin._cleanup_tasks))
                assert await conv_mgr.get_conversation(umo, new_cid) is None
        finally:
            await db.engine.dispose()

    asyncio.run(_run())


def test_history_to_text_filters_430_think_rag_reminders_and_long_tool_outputs():
    module, _ = _load_plugin_module()
    long_tool_output = "HEAD_MARKER_" + ("X" * 1500) + "_TAIL_MARKER"
    history = [
        {
            "role": "system",
            "content": (
                f"{module.HANDOVER_HEADER}\n"
                "旧备忘正文内容\n\n"
                f"{module.HANDOVER_FOOTER}"
            ),
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "那就晚安喽"},
                {
                    "type": "text",
                    "text": (
                        "<system_reminder>User ID: 2950506809, Nickname: 白熊不知道\n"
                        "Current datetime: 2026-12-03 00:39 (CST), Weekday: Thursday</system_reminder>"
                    ),
                },
                {
                    "type": "text",
                    "text": "<RAG-Faiss-Memory>陈年召回记忆内容不应进入总结</RAG-Faiss-Memory>",
                    "_no_save": True,
                },
            ],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "think", "think": "内部思考过程不应泄漏", "encrypted": None},
                {"type": "text", "text": "快去睡觉吧"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
            ],
        },
        {
            "role": "tool",
            "content": long_tool_output,
        },
    ]

    rendered = module._history_to_text(history)

    assert "旧备忘正文内容" in rendered
    assert module.HANDOVER_HEADER not in rendered
    assert module.HANDOVER_FOOTER not in rendered
    assert "那就晚安喽" in rendered
    assert "[2026-12-03 00:39 (CST), Weekday: Thursday]" in rendered
    assert "User ID:" not in rendered
    assert "陈年召回记忆内容" not in rendered
    assert "RAG-Faiss-Memory" not in rendered
    assert "内部思考过程" not in rendered
    assert "Assistant: think" not in rendered
    assert "快去睡觉吧" in rendered
    assert "[图片]" in rendered
    assert "HEAD_MARKER_" in rendered
    assert "_TAIL_MARKER" in rendered
    assert "已省略" in rendered
    assert len(rendered) < 1200


def test_plugin_skill_contains_strict_anti_self_trigger_guardrails():
    skill_text = (PLUGIN_ROOT / "skills" / "context-cutover" / "SKILL.md").read_text(encoding="utf-8")
    assert "绝不允许私自或自行调用" in skill_text
    assert "严格禁令" in skill_text
    assert "未获明确执行指令绝不调用" in skill_text
