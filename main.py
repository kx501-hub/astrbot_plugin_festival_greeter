from __future__ import annotations

import asyncio
import random
import shutil
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools, register

from .holidays import HolidayCalendar, HolidayOccurrence
from .message_builder import build_prompt, extract_text_from_response
from .state_store import DeliveryStateStore
from .page_api import FestivalPageAPI


DEFAULT_TIMEZONE = "Asia/Shanghai"
DEFAULT_TRIGGER = time(hour=8, minute=0)
DEFAULT_PLATFORM = "aiocqhttp"
DEFAULT_MESSAGE_TYPE = "GroupMessage"
DATA_SUBDIR = "festival_greeter"
PRUNE_INTERVAL = timedelta(days=7)
RETENTION_WINDOW = timedelta(days=400)


@register("festival-greeter", "xiaox", "节日问候推送插件", "0.1.0")
class FestivalGreetingPlugin(Star):
    def __init__(self, context: Context, config: Dict | None = None) -> None:
        super().__init__(context)
        self._config_source = config
        self._config = dict(config or {})
        self._stop_event: Optional[asyncio.Event] = None
        self._schedule_changed = asyncio.Event()
        self._scheduler_task: Optional[asyncio.Task] = None
        self._prune_task: Optional[asyncio.Task] = None
        self._delivery_targets: List[str] = []
        self._load_settings()
        self._load_calendar()
        self._state_store = DeliveryStateStore(self._resolve_state_path())
        self._sync_delivery_targets()
        self._page_api = FestivalPageAPI(self)

    def _load_settings(self) -> None:
        tz_name = (
            str(self._config.get("timezone", DEFAULT_TIMEZONE)).strip()
            or DEFAULT_TIMEZONE
        )
        try:
            self._timezone = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning("未找到时区 %s，回退至 %s", tz_name, DEFAULT_TIMEZONE)
            self._timezone = ZoneInfo(DEFAULT_TIMEZONE)

        trigger_raw = str(self._config.get("trigger_time", "08:00")).strip()
        self._trigger_time = self._parse_trigger_time(trigger_raw)

        configured_mode = self._config.get("group_filter_mode", "whitelist")
        mode = str(configured_mode).lower()
        if mode not in {"whitelist", "blacklist"}:
            logger.warning("无效或旧版群名单模式 %s，采用 whitelist", mode)
            mode = "whitelist"
            self._config["group_filter_mode"] = mode
            if self._config_source is not None:
                self._config_source["group_filter_mode"] = mode
                save_config = getattr(self._config_source, "save_config", None)
                if callable(save_config):
                    try:
                        save_config()
                    except (OSError, TypeError, ValueError) as exc:
                        logger.warning("保存群名单模式迁移结果失败: %s", exc)
        self._group_filter_mode = mode
        self._group_filter_entries = [
            str(item).strip()
            for item in self._config.get("group_filter_list", [])
            if str(item).strip()
        ]

        repeat_mode = (
            str(self._config.get("holiday_repeat_mode", "first-day")).strip().lower()
        )
        if repeat_mode not in {"first-day", "every-day"}:
            logger.warning("无效的节日推送策略 %s，采用 first-day", repeat_mode)
            repeat_mode = "first-day"
        self._holiday_repeat_mode = repeat_mode

        self._llm_provider_id = (
            str(self._config.get("llm_provider_id", "")).strip() or None
        )
        self._persona_id = (
            str(self._config.get("persona_id") or "default").strip() or "default"
        )
        self._max_retries = max(0, int(self._config.get("max_generation_retries", 1)))
        self._allow_manual_trigger = bool(
            self._config.get("allow_manual_trigger", True)
        )
        self._fallback_messages = [
            str(item).strip()
            for item in self._config.get("fallback_messages", [])
            if str(item).strip()
        ]

    def _load_calendar(self) -> None:
        custom_defs = self._config.get("custom_holidays")
        if (
            isinstance(custom_defs, list)
            and custom_defs
            and all(isinstance(item, str) for item in custom_defs)
            and len(custom_defs) % 2 == 0
        ):
            migrated = []
            for date_token, name in zip(custom_defs[::2], custom_defs[1::2]):
                if (
                    len(date_token) != 4
                    or not date_token.isascii()
                    or not date_token.isdigit()
                    or not name.strip()
                ):
                    migrated = []
                    break
                month, day = int(date_token[:2]), int(date_token[2:])
                try:
                    date(2000, month, day)
                except ValueError:
                    migrated = []
                    break
                migrated.append(
                    {
                        "__template_key": "holiday",
                        "name": name,
                        "target_session": "",
                        "month": month,
                        "day": day,
                        "length_days": 1,
                        "aliases": [],
                        "description": "",
                    }
                )
            if migrated:
                custom_defs = migrated
                self._config["custom_holidays"] = migrated
                if self._config_source is not None:
                    self._config_source["custom_holidays"] = migrated
                    save_config = getattr(self._config_source, "save_config", None)
                    if callable(save_config):
                        try:
                            save_config()
                            logger.info("已将旧版自定义节日配置迁移为逐条配置")
                        except (OSError, TypeError, ValueError) as exc:
                            logger.warning("保存自定义节日迁移结果失败: %s", exc)
        self._calendar = HolidayCalendar.from_config(
            custom_defs, self._config.get("birthdays")
        )

    def _sync_delivery_targets(self) -> None:
        if not hasattr(self, "_state_store") or self._state_store is None:
            return
        if not hasattr(self._state_store, "list_groups"):
            return
        recorded_groups = [
            *self._state_store.list_known_groups(),
            *self._state_store.list_groups(),
        ]
        for group_id in recorded_groups:
            session = self._normalize_session(group_id)
            if session and session not in self._delivery_targets:
                self._delivery_targets.append(session)

    def _parse_trigger_time(self, raw: str) -> time:
        try:
            hour_str, minute_str = raw.split(":", 1)
            hour = max(0, min(23, int(hour_str)))
            minute = max(0, min(59, int(minute_str)))
            return time(hour=hour, minute=minute)
        except Exception:
            logger.warning(
                "触发时间 %s 无效，使用默认 %s", raw, DEFAULT_TRIGGER.strftime("%H:%M")
            )
            return DEFAULT_TRIGGER

    async def initialize(self):
        self._stop_event = asyncio.Event()
        await self._state_store.prune_before(self._now() - RETENTION_WINDOW)
        if self._group_filter_mode == "blacklist":
            await self._refresh_known_groups()
        self._scheduler_task = asyncio.create_task(self._scheduler_loop())
        self._prune_task = asyncio.create_task(self._prune_loop())
        active_targets = self._get_unbound_targets()
        logger.info("节日祝福调度器已启动，目标群数量：%s", len(active_targets))

    async def terminate(self):
        if self._stop_event:
            self._stop_event.set()
        for task in (self._scheduler_task, self._prune_task):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._scheduler_task = None
        self._prune_task = None
        self._stop_event = None
        logger.info("节日祝福调度器已停止")

    async def _scheduler_loop(self) -> None:
        while self._stop_event and not self._stop_event.is_set():
            self._schedule_changed.clear()
            now = self._now()
            next_run = self._next_trigger(now)
            wait_seconds = max(0.0, next_run.timestamp() - now.timestamp())
            logger.debug("距离下次节日检查还有 %.1f 秒", wait_seconds)
            try:
                await asyncio.wait_for(
                    self._schedule_changed.wait(), timeout=wait_seconds
                )
                continue
            except asyncio.TimeoutError:
                if self._schedule_changed.is_set() or self._stop_event.is_set():
                    continue
            except asyncio.CancelledError:
                return
            await self._handle_tick(next_run)

    async def _prune_loop(self) -> None:
        while self._stop_event and not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=PRUNE_INTERVAL.total_seconds()
                )
                break
            except asyncio.TimeoutError:
                cutoff = self._now() - RETENTION_WINDOW
                await self._state_store.prune_before(cutoff)
            except asyncio.CancelledError:
                return

    def _next_trigger(self, now: datetime) -> datetime:
        candidate = datetime.combine(
            now.date(), self._trigger_time, tzinfo=self._timezone
        )
        if candidate <= now:
            candidate = datetime.combine(
                now.date() + timedelta(days=1),
                self._trigger_time,
                tzinfo=self._timezone,
            )
        return candidate

    async def _handle_tick(self, scheduled_time: datetime) -> None:
        if self._group_filter_mode == "blacklist":
            await self._refresh_known_groups()
        holidays = self._calendar.get_holidays_for(scheduled_time.date())
        if not holidays:
            logger.debug("%s 无节日，跳过推送", scheduled_time.date())
            return

        if self._holiday_repeat_mode == "first-day":
            holidays = [item for item in holidays if item.is_first_day]
            if not holidays:
                logger.debug(
                    "%s 非节日首日，配置为仅首日推送，跳过", scheduled_time.date()
                )
                return

        sessions = self._get_unbound_targets()
        for holiday in holidays:
            if holiday.definition.delivery_type == "private":
                targets = [holiday.definition.target_session]
            elif holiday.definition.target_session:
                targets = self._apply_group_filter([holiday.definition.target_session])
            else:
                targets = sessions
            await self._deliver_holiday(holiday, targets)

    async def _deliver_holiday(
        self, holiday: HolidayOccurrence, sessions: Sequence[str]
    ) -> None:
        for session in sessions:
            group_id = self._extract_group_id(session)
            now = self._now()
            if not await self._state_store.should_send(
                group_id, holiday.key, now, self._cooldown_window_hours()
            ):
                continue
            message = await self._generate_message(holiday, session)
            if not message:
                logger.warning(
                    "节日 %s 生成祝福失败，跳过群 %s", holiday.definition.name, group_id
                )
                continue
            if await self._send_message(session, message, holiday):
                await self._state_store.mark_sent(group_id, holiday.key, now)

    async def _send_message(
        self,
        session: str,
        message: str,
        holiday: HolidayOccurrence | None = None,
    ) -> bool:
        chain = MessageChain()
        if (
            holiday
            and holiday.definition.greeting_type == "生日"
            and holiday.definition.delivery_type == "group"
            and holiday.definition.recipient != "全群"
            and holiday.definition.mention_member
            and holiday.definition.member_id
        ):
            chain.at(
                holiday.definition.recipient or holiday.definition.member_id,
                holiday.definition.member_id,
            ).message(" ")
        chain.message(message)
        try:
            success = await self.context.send_message(session, chain)
            if not success:
                logger.warning("主动消息发送失败，session=%s", session)
            else:
                logger.info("已向 %s 发送节日祝福", session)
            return bool(success)
        except Exception as exc:
            logger.error("发送节日祝福失败: %s", exc)
            return False

    async def _generate_message(self, holiday: HolidayOccurrence, session: str) -> str:
        """Generate a greeting using the persona selected in plugin settings.

        Args:
            holiday: Holiday occurrence to celebrate.
            session: Full unified message origin of the target session.

        Returns:
            Generated greeting, or the fallback text if generation fails.
        """
        provider = await self._resolve_provider(session)
        group_id = self._extract_group_id(session)
        prompt_context = (
            f"目标群 ID: {group_id}"
            if holiday.definition.delivery_type == "group"
            else None
        )
        prompt = build_prompt(holiday, prompt_context)
        last_error: Optional[Exception] = None

        if provider:
            try:
                persona = self.context.persona_manager.get_persona_v3_by_id(
                    self._persona_id
                )
                if persona is None:
                    raise ValueError(f"Greeting persona not found: {self._persona_id}")
                system_prompt = persona.get("prompt", "")
                contexts = persona.get("_begin_dialogs_processed", [])
            except Exception as exc:
                logger.exception(
                    "Failed to resolve greeting persona for %s: %s", session, exc
                )
                return self._build_fallback(holiday)
            for attempt in range(self._max_retries + 1):
                try:
                    response = await provider.text_chat(
                        prompt=prompt,
                        contexts=deepcopy(contexts),
                        system_prompt=system_prompt,
                    )
                    text = extract_text_from_response(response)
                    if text:
                        return text
                except Exception as exc:  # pragma: no cover - 调用依赖外部环境
                    last_error = exc
                    logger.warning(
                        "调用 LLM 生成节日祝福失败 (attempt %s/%s): %s",
                        attempt + 1,
                        self._max_retries + 1,
                        exc,
                    )
        else:
            logger.warning("未找到可用的 LLM Provider，使用兜底文案")

        if last_error:
            logger.error("节日祝福生成失败，使用兜底文案: %s", last_error)
        return self._build_fallback(holiday)

    async def _resolve_provider(self, session: str):
        try:
            if self._llm_provider_id:
                provider = self.context.get_provider_by_id(self._llm_provider_id)
                if provider:
                    return provider
                logger.warning("未找到指定的 Provider %s", self._llm_provider_id)
            return await self.context.get_using_provider_async(umo=session)
        except (
            AttributeError,
            LookupError,
            RuntimeError,
            ValueError,
        ) as exc:  # pragma: no cover
            logger.warning("获取 Provider 失败: %s", exc)
        return None

    def _build_fallback(self, holiday: HolidayOccurrence) -> str:
        if self._fallback_messages:
            template = random.choice(self._fallback_messages)
            return template.format(
                holiday=holiday.definition.name,
                date=holiday.current_date.strftime("%m月%d日"),
                year=holiday.current_date.year,
            )
        if holiday.definition.greeting_type == "生日":
            prefix = (
                f"{holiday.definition.recipient}，"
                if holiday.definition.recipient
                else ""
            )
            return f"{prefix}生日快乐！愿你新的一岁平安顺遂，心愿成真。"
        return (
            f"{holiday.definition.name}快乐！愿每位小伙伴都能与家人朋友共享温暖时光，"
            "心愿成真，未来可期。"
        )

    def _normalize_session(self, item) -> Optional[str]:
        text = str(item).strip()
        if not text:
            return None
        if ":" in text:
            return text
        return f"{DEFAULT_PLATFORM}:{DEFAULT_MESSAGE_TYPE}:{text}"

    def _apply_group_filter(
        self,
        sessions: Sequence[str],
        *,
        mode: str | None = None,
        entries: Sequence[str] | None = None,
    ) -> List[str]:
        if entries is None:
            entries = self._group_filter_entries
        filter_set = {self._normalize_filter_entry(item) for item in entries}
        filter_set.discard("")
        result: List[str] = []
        if (mode or self._group_filter_mode) == "whitelist":
            for session in sessions:
                gid = self._extract_group_id(session)
                if session in filter_set or gid in filter_set:
                    result.append(session)
        else:  # blacklist
            for session in sessions:
                gid = self._extract_group_id(session)
                if session in filter_set or gid in filter_set:
                    continue
                result.append(session)
        return result

    def _get_unbound_targets(
        self, *, mode: str | None = None, entries: Sequence[str] | None = None
    ) -> List[str]:
        """Resolve targets for built-in and unbound custom holidays."""
        if entries is None:
            entries = self._group_filter_entries
        if (mode or self._group_filter_mode) == "whitelist":
            candidates = [
                session
                for item in entries
                if (session := self._normalize_session(item))
            ]
        else:
            candidates = self._delivery_targets
        targets = self._apply_group_filter(candidates, mode=mode, entries=entries)
        return list(dict.fromkeys(targets))

    async def _refresh_known_groups(self) -> bool:
        """Discover OneBot groups and retain groups observed on other platforms."""
        platforms = getattr(self.context.platform_manager, "platform_insts", [])
        discovered = []
        refreshed = True
        for platform in platforms:
            metadata = platform.meta()
            if metadata.name != "aiocqhttp":
                continue
            try:
                groups = await platform.get_client().call_action("get_group_list")
            except Exception as exc:  # noqa: BLE001
                refreshed = False
                logger.warning("获取 OneBot 群列表失败，使用已发现群列表: %s", exc)
                continue
            if not isinstance(groups, list):
                refreshed = False
                continue
            for group in groups:
                group_id = group.get("group_id") if isinstance(group, dict) else None
                if group_id is None:
                    continue
                session = f"{metadata.id}:GroupMessage:{group_id}"
                if session not in self._delivery_targets:
                    self._delivery_targets.append(session)
                discovered.append(session)
        await self._state_store.add_known_groups(discovered)
        return refreshed

    def _normalize_filter_entry(self, item: str) -> str:
        text = str(item).strip()
        if not text:
            return ""
        if ":" in text:
            return text
        return text

    def _extract_group_id(self, session: str) -> str:
        parts = session.split(":")
        return parts[-1] if parts else session

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def remember_group(self, event: AstrMessageEvent) -> None:
        """Remember active groups so blacklist mode works on every platform."""
        session = self._normalize_session(event.unified_msg_origin)
        if session and session not in self._delivery_targets:
            self._delivery_targets.append(session)
            await self._state_store.add_known_group(session)

    def _resolve_state_path(self) -> Path:
        data_dir = StarTools.get_data_dir()
        state_path = data_dir / "deliveries.json"
        legacy_path = Path("data") / DATA_SUBDIR / "deliveries.json"
        if not state_path.exists() and legacy_path.is_file():
            try:
                shutil.copy2(legacy_path, state_path)
            except OSError as exc:
                logger.warning(
                    "Failed to migrate legacy festival delivery records: %s", exc
                )
        return state_path

    def _cooldown_window_hours(self) -> int:
        if self._holiday_repeat_mode == "every-day":
            return 0
        return 24

    def _now(self) -> datetime:
        return datetime.now(self._timezone)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("festival-send")
    async def manual_send(self, event: AstrMessageEvent, session_id: str = ""):
        """Send today's greetings to the current or specified session.

        Args:
            event: Command event from a bot administrator.
            session_id: Optional full unified session ID.
        """
        if not self._allow_manual_trigger:
            yield event.plain_result("插件未启用手动触发功能，请联系管理员修改配置。")
            return
        session = session_id.strip() or event.unified_msg_origin
        parts = session.split(":", 2)
        if (
            len(parts) != 3
            or not parts[0]
            or parts[1] not in {"GroupMessage", "FriendMessage"}
            or not parts[2]
        ):
            yield event.plain_result(
                "请提供完整会话 ID，例如 bot_instance:GroupMessage:123456。"
            )
            return
        today = self._now().date()
        is_private_session = parts[1] == "FriendMessage"
        holidays = self._calendar.get_holidays_for(today, session)
        if is_private_session:
            holidays = [
                holiday
                for holiday in holidays
                if holiday.definition.delivery_type == "private"
            ]
        if not holidays:
            yield event.plain_result("今天没有适用于目标会话的节日或生日，稍后再试吧。")
            return
        successes = 0
        failures: List[str] = []
        for holiday in holidays:
            gid = self._extract_group_id(session)
            now = self._now()
            if not await self._state_store.should_send(
                gid, holiday.key, now, self._cooldown_window_hours()
            ):
                yield event.plain_result(
                    f"{holiday.definition.name} 的祝福今天已经发送过啦。"
                )
                continue
            message = await self._generate_message(holiday, session)
            if not message:
                failures.append(holiday.definition.name)
                continue
            if await self._send_message(session, message, holiday):
                successes += 1
                await self._state_store.mark_sent(gid, holiday.key, now)
            else:
                failures.append(holiday.definition.name)
        if successes:
            detail = f"已向 {session} 发送 {successes} 条祝福。"
            if failures:
                detail += " 未成功的节日：" + ", ".join(failures)
            yield event.plain_result(detail)
        elif failures:
            yield event.plain_result("发送失败，相关节日：" + ", ".join(failures))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("festival-debug")
    async def debug_send(self, event: AstrMessageEvent):
        """Ignore cooldown and send today's greetings for debugging."""

        session = event.unified_msg_origin
        if not session:
            yield event.plain_result("无法识别当前会话，调试指令终止。")
            return

        today = self._now().date()
        holidays = self._calendar.get_holidays_for(today, session)
        if ":FriendMessage:" in session:
            holidays = [
                holiday
                for holiday in holidays
                if holiday.definition.delivery_type == "private"
            ]
        if not holidays:
            yield event.plain_result(
                "今天没有适用于当前会话的节日或生日，无需调试发送。"
            )
            return

        target_session = self._normalize_session(session) or session

        successes = 0
        failures: List[str] = []

        for holiday in holidays:
            message = await self._generate_message(holiday, target_session)
            if not message:
                failures.append(holiday.definition.name)
                continue
            sent = await self._send_message(target_session, message, holiday)
            if sent:
                successes += 1
            else:
                failures.append(holiday.definition.name)

        if successes:
            detail = f"已向当前会话发送 {successes} 条节日祝福（调试模式未记录冷却）。"
            if failures:
                detail += " 未成功的节日：" + ", ".join(failures)
            yield event.plain_result(detail)
        else:
            if failures:
                yield event.plain_result(
                    "调试发送失败，相关节日：" + ", ".join(failures)
                )
            else:
                yield event.plain_result("调试发送未产生任何祝福，请检查配置。")
