from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import os
import sys
import warnings
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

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
CST = ZoneInfo("Asia/Shanghai")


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
    message_type: MessageType = MessageType.GROUP_MESSAGE,
) -> AstrMessageEvent:
    msg = AstrBotMessage()
    msg.type = message_type
    msg.self_id = "999999"
    msg.session_id = session_id
    if message_type == MessageType.GROUP_MESSAGE:
        msg.group_id = session_id
    msg.message_id = "msg_1"
    msg.sender = MessageMember(user_id=sender_id, nickname="Tester")
    msg.message = [Plain(text)]
    msg.message_str = text
    meta = PlatformMetadata(name=platform_id, description="test", id=platform_id)
    return AstrMessageEvent(
        message_str=text,
        message_obj=msg,
        platform_meta=meta,
        session_id=session_id,
    )


def _write_nest_diary_file(
    nest_root: Path,
    *,
    date_str: str,
    title: str,
    body: str,
    notebook_id: str = "default",
    notebook_name: str = "小莫日记本",
    origin_umo: str = "",
    mtime_dt: datetime | None = None,
    legacy: bool = False,
) -> Path:
    year, month, _day = date_str.split("-")
    if legacy:
        path = nest_root / "modules" / "diary" / year / month / f"{date_str}.md"
    else:
        path = nest_root / "modules" / "diary" / "notebooks" / notebook_id / "entries" / year / month / f"{date_str}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    frontmatter = {
        "date": date_str,
        "notebook_id": notebook_id,
        "notebook_name": notebook_name,
        "origin_umo": origin_umo,
        "title": title,
        "mood": ["安心"],
        "tags": ["日常"],
        "people": ["老爸"],
        "media_refs": ["/media/blobs/abcdef1234567890abcdef1234567890.png"],
        "importance": 3,
        "source": "bot",
        "revision": 1,
    }
    lines = ["---"]
    for k, v in frontmatter.items():
        lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
    lines.extend(["---", "", f"# {title}", "", body.rstrip(), ""])
    path.write_text("\n".join(lines), encoding="utf-8")
    if mtime_dt is not None:
        ts = mtime_dt.timestamp()
        os.utime(path, (ts, ts))
    return path


def _write_nest_notebooks(nest_root: Path, items: list[dict]) -> Path:
    reg = nest_root / "modules" / "diary" / "notebooks.json"
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=2), encoding="utf-8")
    return reg


def _make_fake_nest_plugin(nest_root: Path, notebooks: list[dict], *, diary_enabled: bool = True):
    nb_objs = [SimpleNamespace(**item) for item in notebooks]
    return SimpleNamespace(
        data_dir=nest_root,
        config={"timezone": "Asia/Shanghai"},
        client=SimpleNamespace(
            diary_service=SimpleNamespace(
                paths=SimpleNamespace(root=nest_root),
                notebooks=SimpleNamespace(list_notebooks=lambda: list(nb_objs)),
            ),
            service_settings=SimpleNamespace(
                load=lambda: SimpleNamespace(enable_diary_module=diary_enabled),
            ),
        ),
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

    # Verify perform_memory_transfer no longer asks LLM for diary_summary
    sig = inspect.signature(module.BaoPoPlugin.perform_memory_transfer)
    assert list(sig.parameters.keys()) == ["self", "event", "user_confirmed"]

    meta = PluginManager._load_plugin_metadata(str(PLUGIN_ROOT))
    assert meta is not None
    assert meta.name == "astrbot_plugin_bao_po"
    assert meta.version == "v0.3.0"
    assert meta.astrbot_version == ">=4.30.0,<5"
    assert meta.links.get("repository") == "https://github.com/zzz27578/astrbot_plugin_baopo"

    schema_path = PLUGIN_ROOT / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    expected_keys = {
        "enable_cutover",
        "enable_llm_tool",
        "require_explicit_confirmation",
        "recent_diary_hours",
        "nest_data_dir",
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
    assert "use_current_provider_for_summary" not in schema
    assert "fallback_summary_provider_id" not in schema

    cfg = AstrBotConfig(config_path=str(tmp_path / "bao_po_config.json"), schema=schema)
    assert cfg["enable_cutover"] is True
    assert cfg["recent_diary_hours"] == 36
    assert cfg["nest_data_dir"] == ""
    assert cfg["delete_old_conversation"] is True
    assert cfg["scheduled_time"] == "03:00"
    assert cfg["scheduled_timezone"] == "Asia/Shanghai"


def test_sl_command_direct_nest_plugin_linkage_and_zero_llm_calls(tmp_path: Path):
    module, _ = _load_plugin_module()
    mem_sp = _InMemorySP()

    async def _run():
        db = SQLiteDatabase(str(tmp_path / "conv_430.db"))
        await db.initialize()
        try:
            with patch("astrbot.core.conversation_mgr.sp", mem_sp):
                conv_mgr = ConversationManager(db)
                event = _make_event(
                    "/sl 记得明天上午九点提醒彩排",
                    platform_id="小墨",
                    session_id="2950506809",
                    sender_id="2950506809",
                    message_type=MessageType.FRIEND_MESSAGE,
                )
                other_event = _make_event(
                    "并发中的旧消息",
                    platform_id="小墨",
                    session_id="2950506809",
                    sender_id="2950506809",
                    message_type=MessageType.FRIEND_MESSAGE,
                )
                umo = event.unified_msg_origin

                nest_root = tmp_path / "nest_data"
                today_str = datetime.now(CST).date().isoformat()
                _write_nest_diary_file(
                    nest_root,
                    date_str=today_str,
                    title="投篮补考过关与双端加固",
                    body=(
                        "今天上午投篮补考顺利过关，下午做了物理实验。\n"
                        "![配图](/media/blobs/0123456789abcdef0123456789abcdef.png)\n"
                        "附带路径 /media/blobs/fedcba9876543210fedcba9876543210.jpg 不应残留。\n"
                        "明天上午九点有手语操彩排。"
                    ),
                    notebook_id="default",
                    notebook_name="小莫日记本",
                    origin_umo=umo,
                )
                nest_plugin = _make_fake_nest_plugin(
                    nest_root,
                    [
                        {
                            "id": "default",
                            "name": "小莫日记本",
                            "origin_umo": umo,
                            "origin_aliases": [],
                            "platform_id": "小墨",
                            "message_type": "FriendMessage",
                            "session_id": "2950506809",
                            "protocol_audit_tag": "",
                        }
                    ],
                )

                old_cid = await conv_mgr.new_conversation(
                    umo,
                    event.get_platform_id(),
                    persona_id="persona_mo",
                    content=[
                        {"role": "user", "content": "旧对话里的一堆杂七杂八"},
                        {"role": "assistant", "content": "收到"},
                    ],
                    title="旧会话",
                )

                async def forbid_llm_generate(**_kwargs):
                    raise AssertionError("llm_generate must NEVER be called in v0.3.0")

                ctx = SimpleNamespace(
                    conversation_manager=conv_mgr,
                    llm_generate=forbid_llm_generate,
                    get_registered_star=lambda name: SimpleNamespace(name=name, star_cls=nest_plugin)
                    if name == module.NEST_PLUGIN_NAME
                    else None,
                )
                plugin = module.BaoPoPlugin(
                    ctx,
                    {
                        "enable_cutover": True,
                        "delete_old_conversation": True,
                        "recent_diary_hours": 36,
                    },
                )

                # /sl status should report Nest plugin linkage and matched diary
                status_event = _make_event(
                    "/sl status",
                    platform_id="小墨",
                    session_id="2950506809",
                    sender_id="2950506809",
                    message_type=MessageType.FRIEND_MESSAGE,
                )
                status_results = [r async for r in plugin.sl_command(status_event)]
                status_txt = status_results[0].get_plain_text()
                assert "已直连小窝插件实例" in status_txt
                assert "小莫日记本" in status_txt
                assert "投篮补考过关与双端加固" in status_txt

                active_event_registry.register(event)
                active_event_registry.register(other_event)
                try:
                    results = [res async for res in plugin.sl_command(event)]
                finally:
                    active_event_registry.unregister(event)
                    active_event_registry.unregister(other_event)

                assert len(results) == 1
                reply_txt = results[0].get_plain_text()
                assert "爆破完成" in reply_txt
                assert "投篮补考过关与双端加固" in reply_txt
                assert other_event.is_stopped() is True
                assert event.is_stopped() is False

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
                injected = stored_history[0]["content"]
                assert f"最近小窝日记（{today_str}）《投篮补考过关与双端加固》" in injected
                assert "今天上午投篮补考顺利过关" in injected
                assert "明天上午九点有手语操彩排。" in injected
                assert "记得明天上午九点提醒彩排" in injected
                # Frontmatter & media blob hashes must NOT be present
                assert "notebook_id:" not in injected
                assert "media_refs" not in injected
                assert "/media/blobs/" not in injected
                assert "![配图]" not in injected

                # Verify AstrBot 4.30 event store projection + load_messages + follow-up turn
                snapshot = await db.conversation_store.read(new_cid)
                assert snapshot is not None
                assert snapshot.messages == stored_history
                loaded_msgs = load_messages(snapshot.messages)
                assert len(loaded_msgs) == 1
                assert loaded_msgs[0].role == "system"

                await conv_mgr.add_message_pair(
                    new_cid,
                    {"role": "user", "content": "早安"},
                    {"role": "assistant", "content": "早呀，别忘了上午九点手语操彩排。"},
                )
                after_turn = await conv_mgr.get_conversation(umo, new_cid)
                assert [m["role"] for m in json.loads(after_turn.history)] == ["system", "user", "assistant"]
        finally:
            await db.engine.dispose()

    asyncio.run(_run())


def test_midnight_date_alignment_recency_single_entry_and_session_isolation(tmp_path: Path):
    module, _ = _load_plugin_module()
    nest_root = tmp_path / "nest_data"
    user_umo = "小墨:FriendMessage:2950506809"
    group_umo = "小墨:GroupMessage:888888"

    _write_nest_notebooks(
        nest_root,
        [
            {
                "id": "default",
                "name": "小莫日记本",
                "origin_umo": user_umo,
                "origin_aliases": ["小墨:private:2950506809"],
                "platform_id": "小墨",
                "message_type": "FriendMessage",
                "session_id": "2950506809",
                "protocol_audit_tag": "umo:v1:小墨:private:2950506809:FriendMessage",
            }
        ],
    )

    now_midnight = datetime(2026, 12, 3, 0, 5, 0, tzinfo=CST)

    # 1. Yesterday's diary just written at 00:00:32 CST
    _write_nest_diary_file(
        nest_root,
        date_str="2026-12-02",
        title="十二月二日日记",
        body="这是昨晚刚写好的十二月二日正文。",
        notebook_id="default",
        origin_umo=user_umo,
        mtime_dt=datetime(2026, 12, 3, 0, 0, 32, tzinfo=CST),
    )
    # 2. Month-old diary edited in WebUI 1 minute ago (newer mtime, MUST be ignored by date alignment!)
    _write_nest_diary_file(
        nest_root,
        date_str="2026-11-15",
        title="陈年旧日记",
        body="陈年旧账绝不能被误抓进来。",
        notebook_id="default",
        origin_umo=user_umo,
        mtime_dt=datetime(2026, 12, 3, 0, 4, 0, tzinfo=CST),
    )
    # 3. Snapshot file with today's date (MUST be ignored!)
    snap = nest_root / "modules" / "diary" / "snapshots" / "default" / "2026" / "12" / "2026-12-03" / "snap.md"
    snap.parent.mkdir(parents=True, exist_ok=True)
    snap.write_text("# 快照不应被读到", encoding="utf-8")

    # Test filesystem fallback via nest_data_dir (no registered Nest plugin)
    plugin = module.BaoPoPlugin(
        SimpleNamespace(),
        {"nest_data_dir": str(nest_root), "recent_diary_hours": 36, "scheduled_timezone": "Asia/Shanghai"},
    )

    # Midnight 00:05 -> picks 2026-12-02 (yesterday), ignores 2026-11-15!
    res_midnight = plugin._lookup_latest_nest_diary(user_umo, now=now_midnight)
    assert res_midnight.source_mode == "filesystem"
    assert res_midnight.record is not None
    assert res_midnight.record.date == "2026-12-02"
    assert "十二月二日正文" in res_midnight.record.body
    assert "陈年旧账" not in res_midnight.record.body

    # Alias UMO also matches the same notebook cleanly
    res_alias = plugin._lookup_latest_nest_diary("小墨:private:2950506809", now=now_midnight)
    assert res_alias.record is not None and res_alias.record.date == "2026-12-02"

    # Another group UMO MUST NOT read user's bound default notebook!
    res_group = plugin._lookup_latest_nest_diary(group_umo, now=now_midnight)
    assert res_group.record is None
    assert "尚未绑定" in res_group.reason

    # When today's diary (2026-12-03) is written later that day, ONLY 2026-12-03 is picked (single entry!)
    now_evening = datetime(2026, 12, 3, 21, 0, 0, tzinfo=CST)
    _write_nest_diary_file(
        nest_root,
        date_str="2026-12-03",
        title="十二月三日新日记",
        body="今天的新内容，只带这一篇。",
        notebook_id="default",
        origin_umo=user_umo,
        mtime_dt=datetime(2026, 12, 3, 20, 58, 0, tzinfo=CST),
    )
    res_evening = plugin._lookup_latest_nest_diary(user_umo, now=now_evening)
    assert res_evening.record is not None
    assert res_evening.record.date == "2026-12-03"
    assert "今天的新内容" in res_evening.record.body
    assert "十二月二日正文" not in res_evening.record.body

    # When mtime is older than recent_diary_hours (e.g., 2h window at 23:30), returns None
    plugin_tight = module.BaoPoPlugin(
        SimpleNamespace(),
        {"nest_data_dir": str(nest_root), "recent_diary_hours": 1, "scheduled_timezone": "Asia/Shanghai"},
    )
    res_stale = plugin_tight._lookup_latest_nest_diary(user_umo, now=datetime(2026, 12, 3, 23, 30, 0, tzinfo=CST))
    assert res_stale.record is None

    # Unbound default notebook fallback works for fresh Nest installs
    fresh_root = tmp_path / "fresh_nest"
    _write_nest_notebooks(fresh_root, [{"id": "default", "name": "默认日记本", "origin_umo": ""}])
    _write_nest_diary_file(
        fresh_root,
        date_str="2026-12-03",
        title="未绑定默认日记",
        body="默认日记本正文。",
        notebook_id="default",
        mtime_dt=datetime(2026, 12, 3, 20, 59, 0, tzinfo=CST),
    )
    plugin_fresh = module.BaoPoPlugin(
        SimpleNamespace(),
        {"nest_data_dir": str(fresh_root), "recent_diary_hours": 36, "scheduled_timezone": "Asia/Shanghai"},
    )
    res_fresh = plugin_fresh._lookup_latest_nest_diary("any_plat:FriendMessage:12345", now=now_evening)
    assert res_fresh.record is not None
    assert res_fresh.record.title == "未绑定默认日记"


def test_tool_confirmation_context_wrapper_and_no_diary_fallback(tmp_path: Path):
    module, _ = _load_plugin_module()
    mem_sp = _InMemorySP()

    async def _run():
        db = SQLiteDatabase(str(tmp_path / "tool_430.db"))
        await db.initialize()
        try:
            with patch("astrbot.core.conversation_mgr.sp", mem_sp):
                conv_mgr = ConversationManager(db)
                vague_event = _make_event("感觉上下文有点乱了")

                ctx = SimpleNamespace(conversation_manager=conv_mgr)
                plugin = module.BaoPoPlugin(
                    ctx,
                    {
                        "enable_cutover": True,
                        "enable_llm_tool": True,
                        "require_explicit_confirmation": True,
                        "delete_old_conversation": False,
                        "nest_data_dir": str(tmp_path / "missing_nest"),
                    },
                )

                # Unconfirmed vague message must refuse
                refused = await plugin.perform_memory_transfer(vague_event, user_confirmed=False)
                assert "需要用户明确确认" in refused

                # Negative phrasing must refuse
                neg_event = _make_event("先不要爆破")
                refused_neg = await plugin.perform_memory_transfer(neg_event, user_confirmed=False)
                assert "需要用户明确确认" in refused_neg

                # ContextWrapper wrapping AstrAgentContext with explicit request succeeds cleanly even without diary
                explicit_event = _make_event("帮我立刻爆破上下文")
                old_cid = await conv_mgr.new_conversation(
                    explicit_event.unified_msg_origin,
                    explicit_event.get_platform_id(),
                    content=[{"role": "user", "content": "旧内容"}],
                )
                real_ctx = object.__new__(Context)
                real_ctx.conversation_manager = conv_mgr

                wrapped = ContextWrapper(
                    context=AstrAgentContext(context=real_ctx, event=explicit_event)
                )
                ok_msg = await plugin.perform_memory_transfer(wrapped, user_confirmed=False)
                assert "爆破完成" in ok_msg
                assert "未检测到最近写入的小窝日记" in ok_msg

                # Verify via AstrBot 4.30 real call_local_llm_tool decorator_handler contract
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
                assert "未检测到最近写入的小窝日记" in parsed_history[0]["content"]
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

        assert not (skills_root / "context-cutover").exists()
        listed = real_mgr.list_skills(include_same_names=True)
        assert len(listed) == 1
        assert listed[0].name == "context-cutover"
        assert listed[0].source_type == "plugin"
        assert listed[0].active is True

        plugin.config["install_context_cutover_skill"] = False
        plugin._sync_skill_installation()
        listed_after = real_mgr.list_skills(include_same_names=True)
        assert len(listed_after) == 1
        assert listed_after[0].active is False


def test_cron_manager_signatures_and_sync_lifecycle():
    module, _ = _load_plugin_module()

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

        cfg["scheduled_time"] = "04:15"
        await plugin._sync_scheduled_cutover()
        assert len(cron_mgr.jobs) == 1
        assert cron_mgr.jobs[0].cron_expression == "15 4 * * *"

        cfg["enable_scheduled_cutover"] = False
        await plugin._sync_scheduled_cutover()
        assert cron_mgr.jobs == []

    asyncio.run(_run())


def test_tool_cutover_real_430_tool_loop_with_event_writer_and_deferred_delete(tmp_path: Path):
    """End-to-end AstrBot 4.30 ToolLoopAgentRunner + ConversationEventWriter + Nest diary handover."""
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
                    tools_call_args=[{"user_confirmed": True}],
                    tools_call_ids=["call_baopo_1"],
                )
            return LLMResponse(role="assistant", completion_text="换房完成了，已经带着小窝最新日记进新房间。")

    async def _run():
        db = SQLiteDatabase(str(tmp_path / "tool_loop_430.db"))
        await db.initialize()
        try:
            with patch("astrbot.core.conversation_mgr.sp", mem_sp):
                conv_mgr = ConversationManager(db)
                event = _make_event("那再爆破一次吧")
                umo = event.unified_msg_origin

                nest_root = tmp_path / "nest_data"
                yesterday_str = (datetime.now(CST).date() - timedelta(days=1)).isoformat()
                _write_nest_diary_file(
                    nest_root,
                    date_str=yesterday_str,
                    title="零点刚归档的小窝日记",
                    body="明天 09:00 有会议提醒，记得提醒老爸别迟到。",
                    notebook_id="nb_test",
                    notebook_name="测试日记本",
                    origin_umo=umo,
                )
                nest_plugin = _make_fake_nest_plugin(
                    nest_root,
                    [{"id": "nb_test", "name": "测试日记本", "origin_umo": umo}],
                )

                old_cid = await conv_mgr.new_conversation(
                    umo,
                    event.get_platform_id(),
                    persona_id="persona_default",
                    content=[
                        {"role": "user", "content": "刚写完小窝日记"},
                        {"role": "assistant", "content": "好的，准备换房。"},
                    ],
                    title="旧会话",
                )

                real_ctx = object.__new__(Context)
                real_ctx.conversation_manager = conv_mgr
                real_ctx.get_registered_star = (
                    lambda name: SimpleNamespace(name=name, star_cls=nest_plugin)
                    if name == module.NEST_PLUGIN_NAME
                    else None
                )

                plugin = module.BaoPoPlugin(
                    real_ctx,
                    {
                        "enable_cutover": True,
                        "enable_llm_tool": True,
                        "require_explicit_confirmation": True,
                        "delete_old_conversation": True,
                    },
                )

                tool = FunctionTool(
                    name="perform_memory_transfer",
                    description="执行上下文爆破换房并自动带入小窝最新日记",
                    parameters={
                        "type": "object",
                        "properties": {
                            "user_confirmed": {"type": "boolean"},
                        },
                    },
                    handler=plugin.perform_memory_transfer,
                    handler_module_path="astrbot_plugin_bao_po.main",
                )
                tool_set = ToolSet([tool])
                provider = _FakeProvider()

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
                    assert "换房完成了" in final_resp.completion_text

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

                assert plugin._cleanup_tasks, "Expected deferred cleanup task to be scheduled"
                await asyncio.gather(*list(plugin._cleanup_tasks))

                assert await conv_mgr.get_conversation(umo, old_cid) is None
                new_cid = await conv_mgr.get_curr_conversation_id(umo)
                assert new_cid is not None and new_cid != old_cid
                new_conv = await conv_mgr.get_conversation(umo, new_cid)
                assert new_conv is not None
                assert new_conv.persona_id == "persona_default"
                new_history = json.loads(new_conv.history)
                assert len(new_history) == 1
                assert new_history[0]["role"] == "system"
                assert "零点刚归档的小窝日记" in new_history[0]["content"]
                assert "09:00 有会议提醒" in new_history[0]["content"]

                await conv_mgr.add_message_pair(
                    new_cid,
                    {"role": "user", "content": "继续刚才的话题"},
                    {"role": "assistant", "content": "好的，明天 09:00 会议提醒我记着呢。"},
                )
                after = await conv_mgr.get_conversation(umo, new_cid)
                assert [m["role"] for m in json.loads(after.history)] == ["system", "user", "assistant"]
        finally:
            await db.engine.dispose()

    asyncio.run(_run())


def test_tool_cutover_waits_for_active_agent_turn_and_sl_defers_when_turn_active(tmp_path: Path):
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
                        "delete_old_conversation": True,
                        "nest_data_dir": str(tmp_path / "empty_nest"),
                    },
                )

                res = await plugin.perform_memory_transfer(event, user_confirmed=True)
                assert "爆破完成" in res
                assert "自动清理" in res

                await asyncio.sleep(0.02)
                assert await conv_mgr.get_conversation(umo, old_cid) is not None

                fake_turn.finish()
                await asyncio.gather(*list(plugin._cleanup_tasks))
                assert await conv_mgr.get_conversation(umo, old_cid) is None

                new_cid = await conv_mgr.get_curr_conversation_id(umo)
                assert new_cid is not None and new_cid != old_cid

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


def test_plugin_skill_and_readme_reflect_nest_enhancement_and_guardrails():
    skill_text = (PLUGIN_ROOT / "skills" / "context-cutover" / "SKILL.md").read_text(encoding="utf-8")
    readme_text = (PLUGIN_ROOT / "README.md").read_text(encoding="utf-8")

    # Strict anti-self-trigger safety rules intact
    assert "仅在用户明确指示" in skill_text
    assert "绝不允许私自或自行调用" in skill_text
    assert "严格禁令" in skill_text
    assert "绝不能自行触发" in skill_text
    # No redundant read_diary or manual diary_summary
    assert "diary_summary" not in skill_text
    assert "不要再额外调用 `read_diary`" in skill_text
    # README positions plugin as Nest external enhancement
    assert "外部增强插件" in readme_text
    assert "astrbot_plugin_nest_diary_connector" in readme_text
