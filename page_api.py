"""Shared greeting settings and calendar management inside AstrBot Pages."""

import asyncio
from copy import deepcopy
from datetime import date, datetime, timedelta
import hashlib
import json
import re
from string import Formatter
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from .holidays import HolidayCalendar
from .message_builder import build_prompt


SETTING_KEYS = (
    "trigger_time",
    "timezone",
    "holiday_repeat_mode",
    "group_filter_mode",
    "group_filter_list",
    "persona_id",
    "llm_provider_id",
    "max_generation_retries",
    "fallback_messages",
    "allow_manual_trigger",
)


def revision(document):
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def validate_document(body):
    if not isinstance(body, dict):
        raise ValueError("配置必须是对象")
    holidays, birthdays = body.get("custom_holidays"), body.get("birthdays")
    if not isinstance(holidays, list) or not isinstance(birthdays, list):
        raise ValueError("节日和生日必须是列表")
    if len(holidays) > 1000 or len(birthdays) > 500:
        raise ValueError("最多配置 500 个节日或生日")
    if all(isinstance(item, str) for item in holidays):
        if len(holidays) % 2:
            raise ValueError("旧格式节日必须按日期、名称配对")
        for token, name in zip(holidays[::2], holidays[1::2]):
            if (
                len(token) != 4
                or not token.isascii()
                or not token.isdigit()
                or not name.strip()
            ):
                raise ValueError("节日日期使用 MMDD，名称不能为空")
            date(2000, int(token[:2]), int(token[2:]))
    else:
        if len(holidays) > 500:
            raise ValueError("最多配置 500 个节日")
        for item in holidays:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("name"), str)
                or not item["name"].strip()
            ):
                raise ValueError("节日必须包含名称，不能混合新旧格式")
            _validate_date(item, "solar")
            length = item.get("length_days", 1)
            if type(length) is not int or not 1 <= length <= 366:
                raise ValueError("节日持续天数必须为 1–366")
            if not isinstance(item.get("aliases", []), list) or any(
                not isinstance(x, str) for x in item.get("aliases", [])
            ):
                raise ValueError("节日别名必须是文本列表")
            if not isinstance(item.get("description", ""), str):
                raise ValueError("节日说明必须是文本")
            session = item.get("target_session", "")
            if not isinstance(session, str):
                raise ValueError("节日目标群会话 ID 必须是文本")
            if session.strip():
                parts = session.strip().split(":", 2)
                if (
                    len(parts) != 3
                    or not parts[0]
                    or parts[1] != "GroupMessage"
                    or not parts[2]
                ):
                    raise ValueError(
                        "节日目标群需填写完整会话 ID，例如 bot:GroupMessage:123456"
                    )
    for item in birthdays:
        if not isinstance(item, dict):
            raise ValueError("生日必须是对象")
        if not isinstance(item.get("recipient", ""), str):
            raise ValueError("生日称呼必须是文本")
        if not isinstance(item.get("mention_member", False), bool):
            raise ValueError("@ 寿星开关必须为布尔值")
        member_id = item.get("member_id", "")
        if not isinstance(member_id, str):
            raise ValueError("成员 ID 必须是文本")
        if not member_id.strip():
            raise ValueError("请填写成员 ID")
        delivery_type = item.get("delivery_type", "group")
        if delivery_type not in {"group", "private"}:
            raise ValueError("发送方式必须为 group 或 private")
        if delivery_type == "private":
            platform_id = item.get("platform_id", "")
            if (
                not isinstance(platform_id, str)
                or not platform_id.strip()
                or ":" in platform_id
            ):
                raise ValueError("私聊祝福需填写平台实例 ID，例如 qq_bot")
        else:
            session = item.get("target_session")
            parts = session.strip().split(":", 2) if isinstance(session, str) else []
            if (
                len(parts) != 3
                or not parts[0]
                or parts[1] != "GroupMessage"
                or not parts[2]
            ):
                raise ValueError(
                    "群聊祝福需填写完整目标群会话 ID，例如 qq_bot:GroupMessage:123456"
                )
        calendar = item.get("calendar", "solar")
        _validate_date(item, calendar)
        if not isinstance(item.get("leap_month", False), bool):
            raise ValueError("闰月选项必须为布尔值")
        if not isinstance(item.get("extra_info", ""), str):
            raise ValueError("附加信息必须是文本")
    return {
        "custom_holidays": deepcopy(holidays),
        "birthdays": deepcopy(birthdays),
        **_validate_settings(body),
    }


def _validate_settings(body: dict) -> dict:
    document = {}
    for key in SETTING_KEYS:
        # Clients that only edit calendar entries leave the other settings intact.
        if key not in body:
            continue
        value = body[key]
        if key in ("group_filter_list", "fallback_messages"):
            if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
                raise ValueError("群名单和备用文案需要逐条填写")
            value = [v.strip() for v in value if v.strip()]
        elif key == "max_generation_retries":
            if type(value) is not int or value < 0:
                raise ValueError("生成失败重试次数必须是非负整数")
        elif key == "allow_manual_trigger":
            if not isinstance(value, bool):
                raise ValueError("请确认是否允许手动发送")
        elif isinstance(value, str):
            value = value.strip()
        else:
            raise ValueError("发送时间、时区、名单模式、推送策略、人格和模型需要使用文本")
        document[key] = value
    if "timezone" in document:
        try:
            ZoneInfo(document["timezone"])
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("请填写有效时区，例如 Asia/Shanghai") from exc
    if "trigger_time" in document and not re.fullmatch(
        r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", document["trigger_time"]
    ):
        raise ValueError("请使用 24 小时制填写每日发送时间，例如 08:00")
    if document.get("group_filter_mode", "whitelist") not in ("whitelist", "blacklist"):
        raise ValueError("请选择白名单或黑名单")
    if document.get("holiday_repeat_mode", "first-day") not in (
        "first-day",
        "every-day",
    ):
        raise ValueError("请选择多日节日的发送频率")
    if document.get("persona_id") == "":
        raise ValueError("请选择祝福人格")
    for index, entry in enumerate(document.get("group_filter_list", []), 1):
        if ":" in entry and not re.fullmatch(r"[^:]+:GroupMessage:.+", entry):
            raise ValueError(f"群名单第 {index} 项请填写群号或完整群会话 ID")
    if "group_filter_list" in document:
        document["group_filter_list"] = list(
            dict.fromkeys(document["group_filter_list"])
        )
    for index, message in enumerate(document.get("fallback_messages", []), 1):
        try:
            for _, field, spec, conversion in Formatter().parse(message):
                if field is not None and (
                    field not in ("holiday", "date", "year") or spec or conversion
                ):
                    raise ValueError("Unsupported template field")
        except ValueError as exc:
            raise ValueError(
                f"第 {index} 条备用文案的占位符无效，请使用 {{holiday}}、{{date}} 或 {{year}}"
            ) from exc
    return document


def _validate_date(item, calendar):
    month, day = item.get("month"), item.get("day")
    if type(month) is not int or type(day) is not int:
        raise ValueError("月份和日期必须是整数")
    if calendar == "solar":
        date(2000, month, day)  # February 29 is a valid recurring birthday.
    elif calendar == "lunar":
        if not 1 <= month <= 12 or not 1 <= day <= 30:
            raise ValueError("农历月份为 1–12，日期为 1–30")
    else:
        raise ValueError("历法必须为 solar 或 lunar")


class FestivalPageAPI:
    def __init__(self, plugin):
        self.plugin = plugin
        for route, handler, method in (
            ("settings", self.settings, "GET"),
            ("settings/save", self.save, "POST"),
            ("groups/refresh", self.refresh_groups, "POST"),
            ("preview", self.preview, "POST"),
            ("history", self.history, "GET"),
        ):
            plugin.context.register_web_api(
                f"/astrbot_plugin_festival_greeter/{route}",
                handler,
                [method],
                f"Festival Greeter {route}",
            )

    def document(self):
        """Return an isolated copy of the settings editable in the panel."""
        source = self.plugin._config_source
        config = source if source is not None else self.plugin._config
        document = {key: config[key] for key in SETTING_KEYS if key in config}
        document["custom_holidays"] = config.get("custom_holidays", [])
        document["birthdays"] = config.get("birthdays", [])
        return deepcopy(document)

    async def settings(self):
        """Return the shared plugin settings and available selector values.

        Returns:
            The editable configuration, its revision and non-secret option IDs.
        """
        document = self.document()
        context = self.plugin.context
        personas = [p["name"] for p in context.persona_manager.personas_v3]
        providers = []
        for provider in context.get_all_providers():
            try:
                providers.append(provider.meta().id)
            except (AttributeError, KeyError, ValueError):
                logger.warning("Skipping a provider with unavailable metadata")
        platforms = [p.meta() for p in context.platform_manager.platform_insts]
        return json_response(
            {
                **document,
                "revision": revision(document),
                "timezone": str(self.plugin._timezone),
                "trigger_time": self.plugin._trigger_time.strftime("%H:%M"),
                "today": self.plugin._now().date().isoformat(),
                "persona": self.plugin._persona_id,
                "persona_id": self.plugin._persona_id,
                "llm_provider_id": self.plugin._llm_provider_id or "",
                "group_filter_mode": self.plugin._group_filter_mode,
                "group_filter_list": self.plugin._group_filter_entries,
                "holiday_repeat_mode": self.plugin._holiday_repeat_mode,
                "max_generation_retries": self.plugin._max_retries,
                "allow_manual_trigger": self.plugin._allow_manual_trigger,
                "fallback_messages": self.plugin._fallback_messages,
                "personas": list(dict.fromkeys(["default", *personas])),
                "providers": providers,
                "platforms": [p.id for p in platforms],
                "can_discover_groups": any(p.name == "aiocqhttp" for p in platforms),
                "known_groups": list(self.plugin._delivery_targets),
                "targets": self.plugin._get_unbound_targets(),
            }
        )

    async def refresh_groups(self):
        """Refresh OneBot group suggestions on explicit request.

        Returns:
            Known group sessions, including cached ones if discovery failed.
        """
        try:
            refreshed = await asyncio.wait_for(
                self.plugin._refresh_known_groups(), timeout=10
            )
        except asyncio.TimeoutError:
            refreshed = False
        return json_response(
            {
                "refreshed": refreshed,
                "known_groups": list(self.plugin._delivery_targets),
            }
        )

    async def save(self):
        """Validate and persist one revision before applying it to the scheduler.

        Returns:
            The updated revision and active targets, or an error with no changes.
        """
        try:
            body = await request.json(default=None)
            document = validate_document(body)
            if body.get("revision") != revision(self.document()):
                return error_response(
                    "配置已在其他页面修改，请重新载入后再保存", status_code=409
                )
            calendar = HolidayCalendar.from_config(
                document["custom_holidays"], document["birthdays"]
            )
        except (ValueError, TypeError) as exc:
            return error_response(str(exc), status_code=400)
        source = self.plugin._config_source
        if not callable(getattr(source, "save_config", None)):
            return error_response("当前运行环境不支持保存插件配置", status_code=503)
        previous = deepcopy(dict(source))
        try:
            source.update(document)
            source.save_config()
        except Exception:
            source.clear()
            source.update(previous)
            logger.exception("Failed to save greeting settings")
            return error_response(
                "保存失败，原配置已保留，请查看后台日志", status_code=500
            )
        self.plugin._config.update(document)
        self.plugin._calendar = calendar
        if any(key in document for key in SETTING_KEYS):
            previous_schedule = (self.plugin._timezone, self.plugin._trigger_time)
            self.plugin._load_settings()
            if previous_schedule != (self.plugin._timezone, self.plugin._trigger_time):
                self.plugin._schedule_changed.set()
        return json_response(
            {
                "saved": True,
                "revision": revision(self.document()),
                "today": self.plugin._now().date().isoformat(),
                "known_groups": list(self.plugin._delivery_targets),
                "targets": self.plugin._get_unbound_targets(),
            }
        )

    async def preview(self):
        """Preview the draft using the same delivery rules as the scheduler.

        Returns:
            A bounded list of occurrences, targets and sample prompts, or an
            error response if the draft or date range is invalid.
        """
        try:
            body = await request.json(default=None)
            if not isinstance(body, dict):
                raise ValueError("预览请求必须是对象")
            document = validate_document(body.get("settings", self.document()))
            if "start" in body:
                start = date.fromisoformat(body["start"])
            elif "timezone" in document:
                start = datetime.now(ZoneInfo(document["timezone"])).date()
            else:
                start = self.plugin._now().date()
            days = body.get("days", 30)
            if type(days) is not int or not 1 <= days <= 366:
                raise ValueError("预览范围为 1–366 天")
            calendar = HolidayCalendar.from_config(
                document["custom_holidays"], document["birthdays"]
            )
            rules = {}
            if "group_filter_mode" in document:
                rules["mode"] = document["group_filter_mode"]
            if "group_filter_list" in document:
                rules["entries"] = document["group_filter_list"]
            repeat_mode = document.get(
                "holiday_repeat_mode", self.plugin._holiday_repeat_mode
            )
            default_targets = self.plugin._get_unbound_targets(**rules)
            rows = []
            for offset in range(days):
                for occurrence in calendar.get_holidays_for(
                    start + timedelta(days=offset)
                ):
                    if repeat_mode == "first-day" and not occurrence.is_first_day:
                        continue
                    definition = occurrence.definition
                    group_context = None
                    if definition.delivery_type == "private":
                        targets = [definition.target_session]
                    else:
                        targets = (
                            self.plugin._apply_group_filter(
                                [definition.target_session], **rules
                            )
                            if definition.target_session
                            else default_targets
                        )
                        if targets:
                            group_id = self.plugin._extract_group_id(targets[0])
                            group_context = f"目标群 ID: {group_id}"
                    rows.append(
                        {
                            **occurrence.to_payload(),
                            "type": definition.greeting_type,
                            "recipient": definition.recipient,
                            "targets": targets,
                            "target_session": definition.target_session,
                            "prompt": build_prompt(occurrence, group_context),
                        }
                    )
                    if len(rows) >= 2000:
                        return json_response({"items": rows, "truncated": True})
            return json_response({"items": rows, "truncated": False})
        except (ValueError, TypeError, OverflowError) as exc:
            return error_response(str(exc), status_code=400)

    async def history(self):
        """Resolve record labels without modifying the stored delivery history.

        Returns:
            Recent deliveries with names from matching calendar entries. Old
            records without a match retain their original target and key.
        """
        records = await self.plugin._state_store.recent_deliveries()
        definitions = {item.slug: item for item in self.plugin._calendar.list_all()}
        for record in records:
            # Keys end with a hyphen and an ISO date. The slug can contain hyphens.
            definition = definitions.get(record["key"][:-11])
            if definition:
                record["name"] = definition.name
                record["delivery_type"] = definition.delivery_type
            record["type"] = (
                "生日" if record["key"].startswith("birthday-") else "节日"
            )
        return json_response(records)
