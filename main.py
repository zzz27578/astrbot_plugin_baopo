from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.core.agent.run_context import ContextWrapper


PLUGIN_NAME = "astrbot_plugin_bao_po"
PLUGIN_VERSION = "v0.3.0"
NEST_PLUGIN_NAME = "astrbot_plugin_nest_diary_connector"
SKILL_NAME = "context-cutover"
SCHEDULE_JOB_NAME = "爆破定时换房"
DEFAULT_TIMEZONE = "Asia/Shanghai"
DEFAULT_RECENT_DIARY_HOURS = 36

HANDOVER_HEADER = "【系统自动提示词：爆破换房后的小窝日记接续，不是用户输入】"
HANDOVER_FOOTER = "请基于以上内容自然继续当前关系、记忆和语气；不要把这段系统提示词原文输出给用户。"


DEFAULT_TOOL_POLICY_PROMPT = """你拥有一个名为 perform_memory_transfer 的工具，用于“爆破 / 换房 / 重置上下文并自动接续小窝最新日记”。

【最高禁令】除非用户明确要求并指示你执行，或由用户主动设置的定时任务触发，否则绝不能自行触发或私自调用！

使用原则：
1. 只有当用户明确要求“爆破”“直接重置”“reset”“换房”“重置下自己”等语义时，才可以调用该工具。
2. 如果用户只是抱怨上下文乱、模型卡住、想清理一下，但没有明确说要立刻执行，先用自然语言追问确认。
3. 不要因为“话题结束”“任务完成”“该翻篇了”等主观判断自动调用。
4. 该工具会自动从小窝插件读取当前会话最近写入的日记并带入新会话；调用前不需要再调 read_diary，也不需要手写摘要。如果当前对话还没写入小窝日记且需要保留，可先写入小窝日记再调用本工具。
5. 如果用户说“不要爆破”“别重置”“先不 reset”，绝对不要调用。
6. 工具别名包括：爆破、换房、重置下自己、清理上下文并继续、睡大觉后接着聊。"""


_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MEDIA_BLOB_RE = re.compile(r"/media/blobs/[0-9a-fA-F]{16,}[^\s)\]>\"']*")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_MULTI_BLANK_LINES_RE = re.compile(r"\n{3,}")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass
class _NotebookInfo:
    id: str
    name: str
    origin_umo: str = ""
    origin_aliases: list[str] | None = None
    platform_id: str = ""
    message_type: str = ""
    session_id: str = ""
    protocol_audit_tag: str = ""


@dataclass
class _NestDiaryRecord:
    date: str
    title: str
    body: str
    notebook_id: str
    notebook_name: str
    path: Path
    mtime: float
    source_mode: str  # "plugin" | "filesystem"


@dataclass
class _NestLookupResult:
    record: _NestDiaryRecord | None
    source_mode: str  # "plugin" | "filesystem" | "unavailable"
    notebook_id: str = ""
    notebook_name: str = ""
    reason: str = ""


def _get_config(config: AstrBotConfig | dict | None, key: str, default: Any = None) -> Any:
    if config is None:
        return default
    try:
        return config.get(key, default)
    except Exception:
        return default


def _bool_config(config: AstrBotConfig | dict | None, key: str, default: bool = False) -> bool:
    return bool(_get_config(config, key, default))


def _string_config(config: AstrBotConfig | dict | None, key: str, default: str = "") -> str:
    value = _get_config(config, key, default)
    return str(value if value is not None else default)


def _float_config(config: AstrBotConfig | dict | None, key: str, default: float = 0.0) -> float:
    raw = _get_config(config, key, default)
    try:
        return float(raw)
    except Exception:
        return default


def _zoneinfo(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo((tz_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE)
    except Exception:
        return ZoneInfo(DEFAULT_TIMEZONE)


def _origin_parts(origin_umo: str) -> tuple[str, str, str] | None:
    parts = (origin_umo or "").split(":", 2)
    if len(parts) != 3:
        return None
    return parts[0].strip(), parts[1].strip(), parts[2].strip()


def _message_type_family(message_type: str) -> str:
    compact = str(message_type or "").strip().lower().replace("_", "").replace("-", "")
    if not compact:
        return "session"
    if compact in {"private", "privatemessage", "friend", "friendmessage", "dm", "direct", "directmessage", "c2c"}:
        return "private"
    if "friend" in compact or "private" in compact:
        return "private"
    if compact in {"group", "groupmessage", "guild", "channel", "room", "groupchat"}:
        return "group"
    if "group" in compact or "guild" in compact or "channel" in compact:
        return "group"
    return compact


def _semantic_origin_key(platform_id: str, message_type: str, session_id: str) -> tuple[str, str, str] | None:
    platform_id = str(platform_id or "").strip()
    session_id = str(session_id or "").strip()
    if not platform_id or not session_id:
        return None
    return platform_id, _message_type_family(message_type), session_id


def _semantic_origin_key_from_umo(origin_umo: str) -> tuple[str, str, str] | None:
    parts = _origin_parts(origin_umo)
    if not parts:
        return None
    return _semantic_origin_key(*parts)


def _origin_parts_from_audit_tag(tag: str) -> tuple[str, str, str] | None:
    parts = str(tag or "").split(":")
    if len(parts) < 6 or parts[0] != "umo" or parts[1] != "v1":
        return None
    platform_id = parts[2].strip()
    family = parts[3].strip()
    session_id = ":".join(parts[4:-1]).strip()
    raw_type = parts[-1].strip() or family
    if not platform_id or not session_id:
        return None
    return platform_id, raw_type, session_id


def _notebook_semantic_keys(item: _NotebookInfo) -> set[tuple[str, str, str]]:
    keys: set[tuple[str, str, str]] = set()
    direct = _semantic_origin_key(item.platform_id, item.message_type, item.session_id)
    if direct:
        keys.add(direct)
    origin_key = _semantic_origin_key_from_umo(item.origin_umo)
    if origin_key:
        keys.add(origin_key)
    for alias in item.origin_aliases or []:
        alias_key = _semantic_origin_key_from_umo(alias)
        if alias_key:
            keys.add(alias_key)
    audit_parts = _origin_parts_from_audit_tag(item.protocol_audit_tag)
    if audit_parts:
        audit_key = _semantic_origin_key(*audit_parts)
        if audit_key:
            keys.add(audit_key)
    return keys


def _strip_handover_wrapper(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith(HANDOVER_HEADER):
        stripped = stripped[len(HANDOVER_HEADER):].strip()
    if stripped.endswith(HANDOVER_FOOTER):
        stripped = stripped[:-len(HANDOVER_FOOTER)].strip()
    return stripped


def _clean_diary_body(body: str) -> str:
    if not body:
        return ""
    cleaned = _strip_handover_wrapper(body)
    cleaned = _HTML_COMMENT_RE.sub("", cleaned)
    cleaned = _MD_IMAGE_RE.sub("", cleaned)
    cleaned = _MEDIA_BLOB_RE.sub("", cleaned)
    lines = [line.rstrip() for line in cleaned.splitlines()]
    cleaned = "\n".join(lines).strip()
    cleaned = _MULTI_BLANK_LINES_RE.sub("\n\n", cleaned)
    return cleaned.strip()


def _parse_diary_markdown(path: Path, fallback_notebook_id: str, fallback_notebook_name: str) -> tuple[str, str, str, str] | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except Exception:
        return None

    meta: dict[str, Any] = {}
    body_text = raw
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) == 3:
            meta_text, body_text = parts[1], parts[2]
            for line in meta_text.strip().splitlines():
                if ":" not in line:
                    continue
                key, raw_value = line.split(":", 1)
                key = key.strip()
                raw_value = raw_value.strip()
                if not key:
                    continue
                try:
                    meta[key] = json.loads(raw_value)
                except Exception:
                    meta[key] = raw_value.strip("\"'")

    body_lines = body_text.strip().splitlines()
    heading_title = ""
    if body_lines and body_lines[0].startswith("# "):
        heading_title = body_lines[0][2:].strip()
        body_lines = body_lines[1:]
    body = _clean_diary_body("\n".join(body_lines))
    if not body:
        return None

    date_str = str(meta.get("date") or path.stem).strip()
    title = str(meta.get("title") or heading_title or date_str).strip()
    notebook_name = str(meta.get("notebook_name") or fallback_notebook_name or fallback_notebook_id).strip()
    return date_str, title, body, notebook_name


def _is_negative_request(text: str) -> bool:
    return bool(re.search(r"(不要|别|先不|暂时不|禁止|别急着).{0,8}(爆破|重置|reset|换房)", text, re.I))


def _is_explicit_cutover_request(text: str) -> bool:
    stripped = re.sub(r"\s+", "", text.strip().lower())
    if not stripped or _is_negative_request(stripped):
        return False
    if stripped.startswith("/sl"):
        return True
    explicit_patterns = [
        r"^(直接)?(爆破|换房|重置|reset)$",
        r"^(直接)?(爆破|换房|重置|reset)(一下|吧|自己|上下文|当前上下文)$",
        r"^(帮我|给我|现在|立刻|马上).{0,4}(爆破|换房|重置|reset)",
        r"(爆破|换房|重置|reset).{0,4}(自己|上下文|当前对话|新窗口)",
    ]
    return any(re.search(pattern, stripped, re.I) for pattern in explicit_patterns)


def _parse_time_to_cron(value: str) -> str:
    raw = value.strip()
    if not raw:
        return "0 3 * * *"
    if len(raw.split()) == 5:
        return raw
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", raw)
    if not match:
        raise ValueError("定时格式应为 HH:MM，例如 03:00；也可以直接填写 5 段 cron。")
    hour = int(match.group(1))
    minute = int(match.group(2))
    return f"{minute} {hour} * * *"


def _resolve_message_event(value: Any) -> AstrMessageEvent | None:
    if isinstance(value, AstrMessageEvent):
        return value
    if isinstance(value, ContextWrapper):
        event = getattr(value.context, "event", None)
        if isinstance(event, AstrMessageEvent):
            return event
    return None


def _default_nest_data_dir() -> Path | None:
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

        return Path(get_astrbot_plugin_data_path()) / NEST_PLUGIN_NAME
    except Exception:
        return None


class BaoPoPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config or {}
        self._cleanup_tasks: set[asyncio.Task[Any]] = set()

    async def initialize(self):
        self._sync_skill_installation()
        await self._sync_scheduled_cutover()

    async def terminate(self):
        if not self._cleanup_tasks:
            return
        tasks = list(self._cleanup_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._cleanup_tasks.clear()

    @filter.command("sl")
    async def sl_command(self, event: AstrMessageEvent):
        """执行爆破换房（自动带入小窝最新日记），或管理爆破定时任务。"""
        raw = event.get_message_str().strip()
        rest = re.sub(r"^[!！/]*sl\b", "", raw, flags=re.I).strip()
        action = rest.lower()

        if action in {"help", "帮助", "?"}:
            yield event.plain_result(self._help_text())
            return
        if action in {"status", "状态"}:
            yield event.plain_result(self._status_text(event))
            return
        if action in {"bind", "绑定"}:
            self._set_config_value("scheduled_session", event.unified_msg_origin)
            await self._sync_scheduled_cutover()
            yield event.plain_result("已绑定当前会话。开启定时爆破后，会在这个窗口唤醒 bot 执行。")
            return
        if action in {"schedule", "定时"}:
            await self._sync_scheduled_cutover()
            yield event.plain_result("已同步定时爆破设置。需要先用 /sl bind 绑定当前会话。")
            return
        if action in {"skill", "skills", "安装skills", "安装skill"}:
            self._set_config_value("install_context_cutover_skill", True)
            self._sync_skill_installation()
            yield event.plain_result("爆破 skills 已安装并启用。")
            return

        note = rest if rest and action not in {"now", "立即"} else ""
        result = await self._perform_memory_transfer(
            event=event,
            extra_note=note,
            user_confirmed=True,
            source="command",
        )
        yield event.plain_result(result)

    @filter.llm_tool(name="perform_memory_transfer")
    async def perform_memory_transfer(
        self,
        event: AstrMessageEvent,
        user_confirmed: bool = False,
    ):
        """执行物理级换房爆破并自动接续小窝最新日记。调用此工具会直接从小窝插件读取当前会话最近写入的日记带入新会话，并清理旧上下文；无需预先调用 read_diary，也无需额外总结。只有用户明确要求爆破、换房、reset 或重置上下文时才可调用；模糊场景必须先追问确认。

        Args:
            user_confirmed(boolean): 用户是否已经明确要求立即爆破。仅当用户明确说要爆破、换房、reset、重置上下文（或由用户配置的定时任务触发）时填 true；不确定时不要调用工具，先追问。
        """
        if not _bool_config(self.config, "enable_llm_tool", True):
            return "爆破工具当前未启用。"
        return await self._perform_memory_transfer(
            event=event,
            extra_note="",
            user_confirmed=user_confirmed,
            source="tool",
        )

    @filter.on_llm_request()
    async def inject_cutover_policy(self, event: AstrMessageEvent, req: ProviderRequest):
        if not _bool_config(self.config, "enable_cutover", True):
            return
        if not _bool_config(self.config, "enable_tool_policy_prompt", True):
            return
        if not _bool_config(self.config, "enable_llm_tool", True):
            return
        policy = _string_config(self.config, "tool_policy_prompt", DEFAULT_TOOL_POLICY_PROMPT).strip()
        if not policy:
            return
        req.system_prompt = (req.system_prompt or "") + (
            "\n\n[系统自动提示词：爆破工具使用规范，不是用户输入]\n"
            f"{policy}\n"
        )

    async def _perform_memory_transfer(
        self,
        *,
        event: Any,
        extra_note: str = "",
        user_confirmed: bool = False,
        source: str = "tool",
    ) -> str:
        if not _bool_config(self.config, "enable_cutover", True):
            return "爆破功能当前未启用。"

        raw_event = event
        message_event = _resolve_message_event(raw_event)
        if message_event is None:
            logger.warning(f"[爆破] 未能从工具调用上下文中取得 AstrBot 消息事件: {type(raw_event).__name__}")
            return "爆破失败：未能从工具调用上下文中取得 AstrBot 消息事件，请检查 AstrBot 版本或更新插件。"
        event = message_event

        if source == "tool" and _bool_config(self.config, "require_explicit_confirmation", True):
            if not user_confirmed and not _is_explicit_cutover_request(event.get_message_str()):
                return "爆破需要用户明确确认。请先询问用户是否现在执行爆破。"

        conv_mgr = getattr(self.context, "conversation_manager", None)
        if conv_mgr is None:
            return "爆破失败：未找到 AstrBot conversation_manager。"

        umo = event.unified_msg_origin
        curr_cid = await conv_mgr.get_curr_conversation_id(umo)
        active_turn = self._find_active_turn_for_conversation(
            umo=umo,
            cid=curr_cid,
            raw_event=raw_event,
            event=event,
        )
        persona_id = None
        if curr_cid:
            conversation = await conv_mgr.get_conversation(umo, curr_cid)
            if conversation:
                persona_id = conversation.persona_id

        lookup = self._lookup_latest_nest_diary(umo)
        handover_body = self._build_handover_body(lookup, extra_note)
        initial_content = [
            {
                "role": "system",
                "content": (
                    f"{HANDOVER_HEADER}\n"
                    f"{handover_body}\n\n"
                    f"{HANDOVER_FOOTER}"
                ),
            }
        ]

        try:
            from astrbot.core.utils.active_event_registry import active_event_registry

            active_event_registry.stop_all(umo, exclude=event)
        except Exception:
            pass

        tz = self._resolve_timezone(self._find_nest_plugin())
        now_local = datetime.now(tz)
        new_cid = await conv_mgr.new_conversation(
            umo,
            event.get_platform_id(),
            persona_id=persona_id,
            content=initial_content,
            title=f"爆破接续 {now_local.strftime('%Y-%m-%d %H:%M')}",
        )

        deferred_cleanup = False
        if curr_cid and curr_cid != new_cid and _bool_config(self.config, "delete_old_conversation", True):
            if source == "tool" or active_turn is not None or self._has_active_agent_callbacks(event):
                self._schedule_old_conversation_deletion(
                    conv_mgr=conv_mgr,
                    umo=umo,
                    old_cid=curr_cid,
                    active_turn=active_turn,
                    event=event,
                )
                deferred_cleanup = True
            else:
                await conv_mgr.delete_conversation(umo, curr_cid)

        cleanup_tail = (
            "旧会话将在本轮回复结束后自动清理。"
            if deferred_cleanup
            else "旧上下文已清理。"
        )
        if lookup.record is not None:
            rec = lookup.record
            label = f"{rec.date}《{rec.title}》" if rec.title and rec.title != rec.date else rec.date
            return f"爆破完成：已从小窝带入最新日记（{label}）并切换到新会话，{cleanup_tail}"
        if extra_note.strip():
            return f"爆破完成：未检测到最近写入的小窝日记（{lookup.reason}），已带入本次补充说明并切换到新会话，{cleanup_tail}"
        return f"爆破完成：未检测到最近写入的小窝日记（{lookup.reason}），已开启全新会话，{cleanup_tail}"

    def _find_nest_plugin(self) -> Any | None:
        get_star = getattr(self.context, "get_registered_star", None)
        if callable(get_star):
            try:
                star = get_star(NEST_PLUGIN_NAME)
                if (
                    star is not None
                    and getattr(star, "activated", True)
                    and getattr(star, "star_cls", None) is not None
                ):
                    return star.star_cls
            except Exception:
                pass

        get_all = getattr(self.context, "get_all_stars", None)
        if callable(get_all):
            try:
                for star in get_all() or []:
                    if (
                        getattr(star, "name", None) == NEST_PLUGIN_NAME
                        and getattr(star, "activated", True)
                        and getattr(star, "star_cls", None) is not None
                    ):
                        return star.star_cls
                for star in get_all() or []:
                    if not getattr(star, "activated", True):
                        continue
                    inst = getattr(star, "star_cls", None)
                    client = getattr(inst, "client", None)
                    if client is not None and hasattr(client, "diary_service"):
                        return inst
            except Exception:
                pass
        return None

    def _resolve_timezone(self, nest_plugin: Any | None) -> ZoneInfo:
        configured = _string_config(self.config, "scheduled_timezone", "").strip()
        if configured:
            return _zoneinfo(configured)
        nest_cfg = getattr(nest_plugin, "config", None)
        if isinstance(nest_cfg, dict):
            nest_tz = str(nest_cfg.get("timezone") or "").strip()
            if nest_tz:
                return _zoneinfo(nest_tz)
        return _zoneinfo(DEFAULT_TIMEZONE)

    def _resolve_nest_root(self, nest_plugin: Any | None) -> tuple[Path | None, str]:
        override = _string_config(self.config, "nest_data_dir", "").strip()
        if override:
            path = Path(override)
            if path.exists():
                return path, "filesystem"
            return None, "unavailable"

        if nest_plugin is not None:
            client = getattr(nest_plugin, "client", None)
            diary_service = getattr(client, "diary_service", None)
            service_paths = getattr(diary_service, "paths", None)
            root = getattr(service_paths, "root", None) or getattr(nest_plugin, "data_dir", None)
            if root is not None:
                root_path = Path(root)
                if root_path.exists():
                    return root_path, "plugin"

        default_dir = _default_nest_data_dir()
        if default_dir is not None and default_dir.exists():
            return default_dir, "filesystem"
        return None, "unavailable"

    def _load_notebooks_readonly(self, nest_plugin: Any | None, nest_root: Path) -> list[_NotebookInfo]:
        if nest_plugin is not None:
            client = getattr(nest_plugin, "client", None)
            diary_service = getattr(client, "diary_service", None)
            notebooks_svc = getattr(diary_service, "notebooks", None)
            list_fn = getattr(notebooks_svc, "list_notebooks", None)
            if callable(list_fn):
                try:
                    raw_list = list_fn() or []
                    result: list[_NotebookInfo] = []
                    for item in raw_list:
                        if isinstance(item, dict):
                            data = item
                        else:
                            data = getattr(item, "__dict__", {})
                        nb_id = str(data.get("id") or "").strip()
                        if not nb_id:
                            continue
                        result.append(
                            _NotebookInfo(
                                id=nb_id,
                                name=str(data.get("name") or nb_id).strip(),
                                origin_umo=str(data.get("origin_umo") or "").strip(),
                                origin_aliases=list(data.get("origin_aliases") or []),
                                platform_id=str(data.get("platform_id") or "").strip(),
                                message_type=str(data.get("message_type") or "").strip(),
                                session_id=str(data.get("session_id") or "").strip(),
                                protocol_audit_tag=str(data.get("protocol_audit_tag") or "").strip(),
                            )
                        )
                    if result:
                        return result
                except Exception as exc:
                    logger.warning(f"[爆破] 从小窝插件读取日记本列表失败，将回退读取目录: {exc}")

        registry_path = nest_root / "modules" / "diary" / "notebooks.json"
        if registry_path.exists():
            try:
                data = json.loads(registry_path.read_text(encoding="utf-8"))
                raw_items = data.get("items", data if isinstance(data, list) else [])
                iterable = raw_items.values() if isinstance(raw_items, dict) else raw_items
                result = []
                for raw in iterable:
                    if not isinstance(raw, dict):
                        continue
                    nb_id = str(raw.get("id") or "").strip()
                    if not nb_id:
                        continue
                    result.append(
                        _NotebookInfo(
                            id=nb_id,
                            name=str(raw.get("name") or nb_id).strip(),
                            origin_umo=str(raw.get("origin_umo") or "").strip(),
                            origin_aliases=list(raw.get("origin_aliases") or []),
                            platform_id=str(raw.get("platform_id") or "").strip(),
                            message_type=str(raw.get("message_type") or "").strip(),
                            session_id=str(raw.get("session_id") or "").strip(),
                            protocol_audit_tag=str(raw.get("protocol_audit_tag") or "").strip(),
                        )
                    )
                if result:
                    return result
            except Exception as exc:
                logger.warning(f"[爆破] 读取小窝 notebooks.json 失败: {exc}")

        return [_NotebookInfo(id="default", name="默认日记本")]

    def _match_notebook_for_umo(self, notebooks: list[_NotebookInfo], umo: str) -> _NotebookInfo | None:
        if umo:
            for item in notebooks:
                if item.origin_umo == umo or umo in (item.origin_aliases or []):
                    return item

            semantic_key = _semantic_origin_key_from_umo(umo)
            if semantic_key:
                matches = [item for item in notebooks if semantic_key in _notebook_semantic_keys(item)]
                if len(matches) == 1:
                    return matches[0]
                if len(matches) > 1:
                    non_default = [item for item in matches if item.id != "default"]
                    if len(non_default) == 1:
                        return non_default[0]
                    return matches[0]

        default_nb = next((item for item in notebooks if item.id == "default"), None)
        if default_nb is not None and not default_nb.origin_umo and not default_nb.session_id and not (default_nb.origin_aliases or []):
            return default_nb
        return None

    def _candidate_diary_paths(self, nest_root: Path, notebook_id: str, date_str: str) -> list[Path]:
        if not _ISO_DATE_RE.fullmatch(date_str):
            return []
        year, month, _day = date_str.split("-")
        diary_root = nest_root / "modules" / "diary"
        candidates = [
            diary_root / "notebooks" / notebook_id / "entries" / year / month / f"{date_str}.md",
        ]
        if notebook_id == "default":
            candidates.append(diary_root / year / month / f"{date_str}.md")
        return candidates

    def _lookup_latest_nest_diary(
        self,
        umo: str,
        *,
        now: datetime | None = None,
    ) -> _NestLookupResult:
        nest_plugin = self._find_nest_plugin()
        if nest_plugin is not None:
            client = getattr(nest_plugin, "client", None)
            settings_store = getattr(client, "service_settings", None)
            if settings_store is not None:
                try:
                    if not getattr(settings_store.load(), "enable_diary_module", True):
                        return _NestLookupResult(
                            record=None,
                            source_mode="plugin",
                            reason="小窝日记模块当前已关闭",
                        )
                except Exception:
                    pass

        nest_root, source_mode = self._resolve_nest_root(nest_plugin)
        if nest_root is None:
            return _NestLookupResult(
                record=None,
                source_mode="unavailable",
                reason="未检测到小窝插件或数据目录",
            )

        notebooks = self._load_notebooks_readonly(nest_plugin, nest_root)
        notebook = self._match_notebook_for_umo(notebooks, umo)
        if notebook is None:
            return _NestLookupResult(
                record=None,
                source_mode=source_mode,
                reason="当前会话尚未绑定对应小窝日记本",
            )

        tz = self._resolve_timezone(nest_plugin)
        current_time = now.astimezone(tz) if now is not None else datetime.now(tz)
        today_str = current_time.date().isoformat()
        yesterday_str = (current_time.date() - timedelta(days=1)).isoformat()
        recent_hours = _float_config(self.config, "recent_diary_hours", DEFAULT_RECENT_DIARY_HOURS)
        max_age_seconds = recent_hours * 3600.0 if recent_hours > 0 else None

        candidates: list[_NestDiaryRecord] = []
        seen_paths: set[Path] = set()
        for date_str in (today_str, yesterday_str):
            for path in self._candidate_diary_paths(nest_root, notebook.id, date_str):
                if path in seen_paths or not path.is_file():
                    continue
                seen_paths.add(path)
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    continue
                if max_age_seconds is not None:
                    age_seconds = current_time.timestamp() - mtime
                    if age_seconds > max_age_seconds:
                        continue
                parsed = _parse_diary_markdown(path, notebook.id, notebook.name)
                if parsed is None:
                    continue
                entry_date, title, body, nb_name = parsed
                if entry_date not in {today_str, yesterday_str}:
                    continue
                candidates.append(
                    _NestDiaryRecord(
                        date=entry_date,
                        title=title,
                        body=body,
                        notebook_id=notebook.id,
                        notebook_name=nb_name,
                        path=path,
                        mtime=mtime,
                        source_mode=source_mode,
                    )
                )
                # Prefer canonical notebook path over legacy default path for the same date.
                break

        if not candidates:
            window_desc = (
                f"最近 {int(recent_hours) if recent_hours.is_integer() else recent_hours} 小时内"
                if max_age_seconds is not None
                else ""
            )
            return _NestLookupResult(
                record=None,
                source_mode=source_mode,
                notebook_id=notebook.id,
                notebook_name=notebook.name,
                reason=f"日记本“{notebook.name}”中没有{window_desc}写入的当日或昨日日记",
            )

        latest = max(candidates, key=lambda item: (item.mtime, item.date))
        return _NestLookupResult(
            record=latest,
            source_mode=source_mode,
            notebook_id=notebook.id,
            notebook_name=latest.notebook_name,
        )

    def _build_handover_body(self, lookup: _NestLookupResult, extra_note: str = "") -> str:
        sections: list[str] = []
        if lookup.record is not None:
            rec = lookup.record
            header = (
                f"最近小窝日记（{rec.date}）《{rec.title}》"
                if rec.title and rec.title != rec.date
                else f"最近小窝日记（{rec.date}）"
            )
            sections.append(f"{header}\n\n{rec.body}")
        cleaned_note = (extra_note or "").strip()
        if cleaned_note:
            sections.append(f"换房补充说明：\n{cleaned_note}")
        if not sections:
            return "当前未检测到最近写入的小窝日记，已为你开启全新会话；请自然继续回应用户。"
        return "\n\n".join(sections)

    def _find_active_turn_for_conversation(
        self,
        *,
        umo: str,
        cid: str | None,
        raw_event: Any,
        event: AstrMessageEvent | None,
    ) -> Any:
        if isinstance(raw_event, ContextWrapper):
            output_turn = getattr(raw_event.context, "_output_turn", None)
            if output_turn is not None and not getattr(output_turn, "done", False):
                turn_cid = getattr(getattr(output_turn, "session", None), "id", None)
                if not cid or turn_cid == cid:
                    return output_turn

        agent_service = getattr(self.context, "agent", None)
        runtimes = getattr(agent_service, "_runtimes", None)
        if not isinstance(runtimes, dict):
            return None

        for runtime in runtimes.values():
            active_turn_fn = getattr(runtime, "active_turn", None)
            if callable(active_turn_fn):
                try:
                    turn = active_turn_fn(umo)
                except Exception:
                    turn = None
                if turn is not None and not getattr(turn, "done", False):
                    turn_cid = getattr(getattr(turn, "session", None), "id", None)
                    turn_event = getattr(getattr(turn, "input", None), "event", None)
                    if (cid and turn_cid == cid) or (event is not None and turn_event is event):
                        return turn

            sessions = getattr(runtime, "_sessions", None)
            if isinstance(sessions, dict) and cid:
                for profile in ("main", "subagent"):
                    session = sessions.get((profile, cid))
                    turn = getattr(session, "active_turn", None)
                    if turn is not None and not getattr(turn, "done", False):
                        return turn

        return None

    def _has_active_agent_callbacks(self, event: AstrMessageEvent | None) -> bool:
        if event is None:
            return False
        try:
            from astrbot.core.utils.active_event_registry import active_event_registry

            callbacks = getattr(active_event_registry, "_agent_stop_callbacks", None)
            if isinstance(callbacks, dict):
                return bool(callbacks.get(event))
        except Exception:
            pass
        return False

    def _schedule_old_conversation_deletion(
        self,
        *,
        conv_mgr: Any,
        umo: str,
        old_cid: str,
        active_turn: Any = None,
        event: AstrMessageEvent | None = None,
    ) -> asyncio.Task[Any]:
        task = asyncio.create_task(
            self._delete_old_conversation_after_turn(
                conv_mgr=conv_mgr,
                umo=umo,
                old_cid=old_cid,
                active_turn=active_turn,
                event=event,
            )
        )
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)
        return task

    async def _delete_old_conversation_after_turn(
        self,
        *,
        conv_mgr: Any,
        umo: str,
        old_cid: str,
        active_turn: Any = None,
        event: AstrMessageEvent | None = None,
    ) -> None:
        # Yield once so the tool call returns to ToolLoopAgentRunner before any cleanup check.
        await asyncio.sleep(0)

        turn_to_wait = active_turn
        if turn_to_wait is None:
            turn_to_wait = self._find_active_turn_for_conversation(
                umo=umo,
                cid=old_cid,
                raw_event=None,
                event=event,
            )

        settled_via_turn = False
        waited_turns: set[int] = set()
        while turn_to_wait is not None and id(turn_to_wait) not in waited_turns:
            waited_turns.add(id(turn_to_wait))
            result_fn = getattr(turn_to_wait, "result", None)
            if callable(result_fn) and not getattr(turn_to_wait, "done", False):
                try:
                    await asyncio.wait_for(result_fn(), timeout=120.0)
                    settled_via_turn = True
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
            elif getattr(turn_to_wait, "done", False):
                settled_via_turn = True

            session = getattr(turn_to_wait, "session", None)
            next_turn = getattr(session, "active_turn", None)
            if (
                next_turn is not None
                and next_turn is not turn_to_wait
                and getattr(session, "id", None) == old_cid
            ):
                turn_to_wait = next_turn
            else:
                break

        if not settled_via_turn:
            await self._wait_for_session_lock_release(umo, old_cid)
            await self._wait_for_agent_callbacks_clear(event)

        try:
            latest_cid = await conv_mgr.get_curr_conversation_id(umo)
            if latest_cid == old_cid:
                logger.info(f"[爆破] 跳过旧会话延迟清理，该会话仍为当前选中会话: {old_cid}")
                return
            await conv_mgr.delete_conversation(umo, old_cid)
            logger.info(f"[爆破] 旧会话已在本轮结束后清理: {old_cid}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[爆破] 延迟清理旧会话失败 cid={old_cid}: {exc}")

    async def _wait_for_session_lock_release(self, umo: str, old_cid: str) -> None:
        try:
            from astrbot.core.utils.session_lock import session_lock_manager
        except Exception:
            return

        keys = [umo]
        if old_cid and old_cid != umo:
            keys.append(old_cid)

        async def _acquire_and_release(lock_key: str) -> None:
            async with session_lock_manager.acquire_lock(lock_key):
                return

        for key in keys:
            try:
                await asyncio.wait_for(_acquire_and_release(key), timeout=120.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[爆破] 等待会话锁释放失败 key={key}: {exc}")

    async def _wait_for_agent_callbacks_clear(self, event: AstrMessageEvent | None) -> None:
        if event is None:
            return
        deadline = asyncio.get_running_loop().time() + 120.0
        while self._has_active_agent_callbacks(event):
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.05)

    def _sync_skill_installation(self) -> None:
        enabled = _bool_config(self.config, "install_context_cutover_skill", True)
        try:
            from astrbot.core.skills.skill_manager import SkillManager

            skill_mgr = SkillManager()
            plugin_skill = next(
                (
                    entry
                    for entry in skill_mgr.list_skills(include_same_names=True)
                    if entry.name == SKILL_NAME and entry.source_type == "plugin"
                ),
                None,
            )
            if plugin_skill is not None:
                skill_mgr.save_skill_switch(plugin_skill.resource_ref, enabled)
            else:
                skill_mgr.set_skill_active(SKILL_NAME, enabled)
        except Exception as exc:
            logger.warning(f"[爆破] 同步 context-cutover skill 状态失败: {exc}")

    async def _sync_scheduled_cutover(self) -> None:
        cron_mgr = getattr(self.context, "cron_manager", None)
        if cron_mgr is None:
            return
        jobs = []
        try:
            jobs = await cron_mgr.list_jobs("active_agent")
        except Exception:
            return
        managed_jobs = [
            job
            for job in jobs
            if job.name == SCHEDULE_JOB_NAME
            or (isinstance(job.payload, dict) and job.payload.get("plugin") == PLUGIN_NAME)
        ]

        enabled = _bool_config(self.config, "enable_scheduled_cutover", False)
        session = _string_config(self.config, "scheduled_session", "").strip()
        if not enabled or not session:
            for job in managed_jobs:
                await cron_mgr.delete_job(job.job_id)
            return

        try:
            cron_expr = _parse_time_to_cron(_string_config(self.config, "scheduled_time", "03:00"))
        except ValueError as exc:
            logger.warning(f"[爆破] 定时爆破时间格式错误，已跳过同步: {exc}")
            return
        timezone = _string_config(self.config, "scheduled_timezone", DEFAULT_TIMEZONE) or DEFAULT_TIMEZONE
        note = _string_config(
            self.config,
            "scheduled_note",
            "这是定时爆破任务。请先根据需要写入小窝日记，然后直接调用 perform_memory_transfer 完成爆破换房（插件会自动带入小窝最新日记）。",
        )
        payload = {
            "session": session,
            "note": note,
            "plugin": PLUGIN_NAME,
            "origin": "plugin",
        }
        description = "爆破插件定时换房。更推荐由 bot 自主创建定时任务：先写小窝日记，再调用爆破睡大觉。"
        if managed_jobs:
            keep = managed_jobs[0]
            await cron_mgr.update_job(
                keep.job_id,
                name=SCHEDULE_JOB_NAME,
                cron_expression=cron_expr,
                timezone=timezone,
                payload=payload,
                description=description,
                enabled=True,
                persistent=True,
            )
            for job in managed_jobs[1:]:
                await cron_mgr.delete_job(job.job_id)
        else:
            await cron_mgr.add_active_job(
                name=SCHEDULE_JOB_NAME,
                cron_expression=cron_expr,
                timezone=timezone,
                payload=payload,
                description=description,
                enabled=True,
                persistent=True,
            )

    def _set_config_value(self, key: str, value: Any) -> None:
        try:
            self.config[key] = value
        except Exception:
            return
        save = getattr(self.config, "save_config", None)
        if callable(save):
            save()

    def _status_text(self, event: AstrMessageEvent | None = None) -> str:
        umo = event.unified_msg_origin if event is not None else ""
        lookup = self._lookup_latest_nest_diary(umo)
        source_labels = {
            "plugin": "已直连小窝插件实例",
            "filesystem": "已读取小窝插件数据目录",
            "unavailable": "未检测到小窝插件或数据目录",
        }
        tz = self._resolve_timezone(self._find_nest_plugin())
        recent_hours = _float_config(self.config, "recent_diary_hours", DEFAULT_RECENT_DIARY_HOURS)
        hours_text = (
            f"{int(recent_hours) if recent_hours.is_integer() else recent_hours} 小时"
            if recent_hours > 0
            else "不限时长（仅当日/昨日）"
        )
        if lookup.record is not None:
            rec = lookup.record
            mtime_str = datetime.fromtimestamp(rec.mtime, tz).strftime("%Y-%m-%d %H:%M")
            diary_line = f"{rec.date}《{rec.title}》（写于 {mtime_str}，正文 {len(rec.body)} 字）"
        else:
            diary_line = f"无（{lookup.reason}）"

        notebook_line = f"{lookup.notebook_name} ({lookup.notebook_id})" if lookup.notebook_id else "未匹配"
        return (
            f"爆破状态（{PLUGIN_VERSION}，小窝联动增强版）：\n"
            f"- 功能：{'开启' if _bool_config(self.config, 'enable_cutover', True) else '关闭'}\n"
            f"- LLM 工具：{'开启' if _bool_config(self.config, 'enable_llm_tool', True) else '关闭'}\n"
            f"- 小窝联动：{source_labels.get(lookup.source_mode, lookup.source_mode)}\n"
            f"- 匹配日记本：{notebook_line}\n"
            f"- 最近可带入日记：{diary_line}\n"
            f"- 日记时效窗口：{hours_text}\n"
            f"- 定时爆破：{'开启' if _bool_config(self.config, 'enable_scheduled_cutover', False) else '关闭'}\n"
            f"- 绑定会话：{_string_config(self.config, 'scheduled_session', '') or '未绑定'}"
        )

    def _help_text(self) -> str:
        return (
            "爆破指令（小窝外部增强插件）：\n"
            "/sl [补充说明]：直接带入小窝最新日记并爆破换房。\n"
            "/sl bind：绑定当前会话，用于定时爆破。\n"
            "/sl status：查看爆破与小窝日记联动状态。\n"
            "/sl skill：安装并启用爆破 skills。"
        )
