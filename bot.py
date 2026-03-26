import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv


DATA_FILE = Path("data.json")
BTN_MY_PERCENT = "Мой процент"
BTN_DEPOSIT = "Сохранить депозит"
BTN_STATUS = "Показать накопления"
BTN_CLEAR_DEPOSIT = "Удалить депозит"
BTN_PERCENT_HISTORY = "История %"
BTN_START = "Помощь"
BTN_CHANGE = "Базовый процент"
BTN_LIMIT = "% ↑"
BTN_CREDITS = "Мои кредиты"
BTN_DEPOSIT_REQUESTS = "Заявки на депозит"
BTN_DEPOSIT_REQUEST_HISTORY = "История заявок"
BTN_EDIT_CREDIT = "Изменить кредит"
USER_PERCENT_CHANGE_LIMIT_PER_DAY = 5
MAX_ANNUAL_PERCENT = Decimal("1000")


@dataclass
class Config:
    bot_token: str
    admin_id: int
    default_annual_percent: Decimal
    default_max_increase_percent: Decimal
    timezone: str


class ChangePercentState(StatesGroup):
    waiting_for_percent = State()


class ChangeLimitState(StatesGroup):
    waiting_for_limit = State()


class ChangeUserPercentState(StatesGroup):
    waiting_for_percent = State()


class CreateDepositState(StatesGroup):
    waiting_for_type = State()
    waiting_for_amount = State()
    waiting_for_fixed_days = State()
    waiting_for_fixed_hours = State()
    waiting_for_fixed_percent = State()
    waiting_for_fixed_coin = State()


class EditCreditState(StatesGroup):
    waiting_for_user_id = State()
    waiting_for_amount = State()


class EditFixedRateOfferState(StatesGroup):
    waiting_for_percent = State()


class PercentHistoryState(StatesGroup):
    waiting_for_days = State()


class SingleActiveRequestMiddleware(BaseMiddleware):
    """Rejects concurrent updates from the same user while one is still processing."""

    def __init__(self) -> None:
        self._active_users: set[int] = set()
        self._last_notice_at: dict[int, float] = {}
        self._notice_cooldown_seconds = 1.0

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is None:
            return await handler(event, data)

        user_id = user.id
        if user_id in self._active_users:
            await self._notify_busy(event, user_id)
            return None

        self._active_users.add(user_id)
        try:
            return await handler(event, data)
        finally:
            self._active_users.discard(user_id)

    async def _notify_busy(self, event, user_id: int) -> None:
        now = monotonic()
        last_notice_at = self._last_notice_at.get(user_id, 0.0)
        if now - last_notice_at < self._notice_cooldown_seconds:
            return

        self._last_notice_at[user_id] = now
        busy_text = "⏳ Дождитесь завершения предыдущего запроса. ⏳"

        if isinstance(event, CallbackQuery):
            await event.answer(busy_text, show_alert=False)
            return

        if isinstance(event, Message):
            await event.answer(busy_text)


def load_config() -> Config:
    """Reads bot settings from environment variables."""
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    admin_id_raw = os.getenv("ADMIN_ID", "").strip()
    default_percent_raw = os.getenv("DEFAULT_ANNUAL_PERCENT", "24").strip()
    default_limit_raw = os.getenv("DEFAULT_MAX_INCREASE_PERCENT", "0").strip()
    timezone = os.getenv("TIMEZONE", "Europe/Vienna").strip() or "Europe/Vienna"

    if not bot_token:
        raise ValueError("BOT_TOKEN is not set.")

    if not admin_id_raw:
        raise ValueError("ADMIN_ID is not set.")

    try:
        admin_id = int(admin_id_raw)
    except ValueError as error:
        raise ValueError("ADMIN_ID must be an integer.") from error

    default_annual_percent = parse_positive_or_zero_decimal(
        default_percent_raw,
        field_name="DEFAULT_ANNUAL_PERCENT",
    )
    default_max_increase_percent = parse_positive_or_zero_decimal(
        default_limit_raw,
        field_name="DEFAULT_MAX_INCREASE_PERCENT",
    )

    return Config(
        bot_token=bot_token,
        admin_id=admin_id,
        default_annual_percent=default_annual_percent,
        default_max_increase_percent=default_max_increase_percent,
        timezone=timezone,
    )


def normalize_number(value: Decimal) -> str:
    """Formats Decimal with 4 digits after the decimal point."""
    normalized = value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return format(normalized, "f")


def parse_positive_decimal(text: str, field_name: str) -> Decimal:
    """Parses a positive decimal number from user input."""
    value = parse_decimal(text, field_name)
    if value <= 0:
        raise ValueError(f"{field_name} must be greater than zero.")
    return value


def parse_positive_or_zero_decimal(text: str, field_name: str) -> Decimal:
    """Parses a decimal number that can be zero or positive."""
    value = parse_decimal(text, field_name)
    if value < 0:
        raise ValueError(f"{field_name} must not be negative.")
    return value


def validate_percent_cap(value: Decimal, field_name: str) -> Decimal:
    """Ensures that a percent-based value does not exceed the global cap."""
    if value > MAX_ANNUAL_PERCENT:
        raise ValueError(f"{field_name} must be less than or equal to {MAX_ANNUAL_PERCENT}.")
    return value


def parse_decimal(text: str, field_name: str) -> Decimal:
    """Parses decimal with support for comma as decimal separator."""
    try:
        value = Decimal(text.replace(",", ".").strip())
    except (InvalidOperation, AttributeError) as error:
        raise ValueError(f"{field_name} must be a valid number.") from error
    return value


def parse_non_negative_int(text: str, field_name: str) -> int:
    """Parses a non-negative integer."""
    try:
        value = int(str(text).strip())
    except (TypeError, ValueError) as error:
        raise ValueError(f"{field_name} must be an integer.") from error
    if value < 0:
        raise ValueError(f"{field_name} must not be negative.")
    return value


def normalize_coin(text: str) -> str:
    """Normalizes coin ticker text."""
    raw_text = str(text).strip().upper()
    return raw_text or "USDT"


def ensure_data_file(config: Config) -> None:
    """Creates the JSON storage file on first launch."""
    if DATA_FILE.exists():
        return

    save_data(
        {
            "annual_percent": str(config.default_annual_percent),
            "annual_percent_history": [],
            "max_increase_percent": str(config.default_max_increase_percent),
            "deposit_request_history": [],
            "user_percents": {},
            "user_percent_change_limits": {},
            "user_deposits": {},
            "pending_clear_requests": {},
            "pending_deposit_requests": {},
            "pending_extra_attempt_requests": {},
            "pending_fixed_rate_offers": {},
        }
    )


def load_data(config: Config) -> dict:
    """Loads bot data from JSON storage and repairs old structure if needed."""
    ensure_data_file(config)

    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        data = {}

    if not isinstance(data, dict):
        data = {}

    annual_percent_raw = str(data.get("annual_percent", config.default_annual_percent))
    annual_percent_history_raw = data.get("annual_percent_history", [])
    deposit_request_history_raw = data.get("deposit_request_history", [])
    max_increase_raw = str(
        data.get("max_increase_percent", config.default_max_increase_percent)
    )
    user_percents_raw = data.get("user_percents", {})
    user_percent_change_limits_raw = data.get("user_percent_change_limits", {})
    user_deposits_raw = data.get("user_deposits", {})
    pending_clear_requests_raw = data.get("pending_clear_requests", {})
    pending_deposit_requests_raw = data.get("pending_deposit_requests", {})
    pending_extra_attempt_requests_raw = data.get("pending_extra_attempt_requests", {})
    pending_fixed_rate_offers_raw = data.get("pending_fixed_rate_offers", {})

    try:
        annual_percent = parse_positive_or_zero_decimal(
            annual_percent_raw,
            "annual_percent",
        )
    except ValueError:
        annual_percent = config.default_annual_percent

    try:
        max_increase_percent = parse_positive_or_zero_decimal(
            max_increase_raw,
            "max_increase_percent",
        )
    except ValueError:
        max_increase_percent = config.default_max_increase_percent

    repaired_user_percents = {}
    if isinstance(user_percents_raw, dict):
        for user_id, raw_percent in user_percents_raw.items():
            try:
                repaired_user_percents[str(int(user_id))] = str(
                    parse_positive_or_zero_decimal(str(raw_percent), "user_percent")
                )
            except (ValueError, TypeError):
                continue

    repaired_user_deposits = {}
    if isinstance(user_deposits_raw, dict):
        for user_id, deposit in user_deposits_raw.items():
            try:
                normalized_items = normalize_deposit_collection(
                    deposit,
                    config,
                )
                if normalized_items:
                    repaired_user_deposits[str(int(user_id))] = normalized_items
            except (ValueError, TypeError):
                continue

    repaired_user_percent_change_limits = {}
    if isinstance(user_percent_change_limits_raw, dict):
        for user_id, limit_data in user_percent_change_limits_raw.items():
            if not isinstance(limit_data, dict):
                continue
            date_raw = limit_data.get("date")
            count_raw = limit_data.get("count")
            bonus_raw = limit_data.get("bonus", 0)
            try:
                normalized_user_id = str(int(user_id))
                normalized_date = datetime.strptime(str(date_raw), "%Y-%m-%d").date().isoformat()
                normalized_count = int(count_raw)
                normalized_bonus = int(bonus_raw)
                if normalized_count < 0 or normalized_bonus < 0:
                    continue
                repaired_user_percent_change_limits[normalized_user_id] = {
                    "date": normalized_date,
                    "count": normalized_count,
                    "bonus": normalized_bonus,
                }
            except (ValueError, TypeError):
                continue

    repaired_pending_clear_requests = {}
    if isinstance(pending_clear_requests_raw, dict):
        for user_id, value in pending_clear_requests_raw.items():
            try:
                normalized_user_id = str(int(user_id))
            except (ValueError, TypeError):
                continue
            if value is True:
                repaired_pending_clear_requests[normalized_user_id] = {"deposit_id": ""}
                continue
            if not isinstance(value, dict):
                continue
            deposit_id = str(value.get("deposit_id", "")).strip()
            if not deposit_id:
                continue
            repaired_pending_clear_requests[normalized_user_id] = {"deposit_id": deposit_id}

    repaired_pending_deposit_requests = {}
    if isinstance(pending_deposit_requests_raw, dict):
        for user_id, request_data in pending_deposit_requests_raw.items():
            if not isinstance(request_data, dict):
                continue
            try:
                repaired_pending_deposit_requests[str(int(user_id))] = normalize_deposit_record(
                    request_data,
                    config,
                    is_pending=True,
                )
            except (ValueError, TypeError):
                continue

    repaired_pending_extra_attempt_requests = {}
    if isinstance(pending_extra_attempt_requests_raw, dict):
        for user_id, value in pending_extra_attempt_requests_raw.items():
            try:
                normalized_user_id = str(int(user_id))
            except (ValueError, TypeError):
                continue
            if value is True:
                repaired_pending_extra_attempt_requests[normalized_user_id] = {"requested_at": get_now(config).isoformat(timespec="minutes")}
                continue
            if not isinstance(value, dict):
                continue
            repaired_pending_extra_attempt_requests[normalized_user_id] = {
                "requested_at": str(value.get("requested_at", get_now(config).isoformat(timespec="minutes"))),
            }

    repaired_pending_fixed_rate_offers = {}
    if isinstance(pending_fixed_rate_offers_raw, dict):
        for user_id, offer_data in pending_fixed_rate_offers_raw.items():
            if not isinstance(offer_data, dict):
                continue
            try:
                normalized_user_id = str(int(user_id))
                fixed_percent = validate_percent_cap(
                    parse_positive_or_zero_decimal(str(offer_data.get("fixed_percent")), "fixed_percent"),
                    "fixed_percent",
                )
                repaired_pending_fixed_rate_offers[normalized_user_id] = {
                    "fixed_percent": str(fixed_percent),
                }
            except (ValueError, TypeError):
                continue

    repaired_annual_percent_history = []
    if isinstance(annual_percent_history_raw, list):
        for raw_item in annual_percent_history_raw:
            if not isinstance(raw_item, dict):
                continue
            changed_at_raw = raw_item.get("changed_at")
            percent_raw = raw_item.get("percent")
            try:
                changed_at = parse_start_datetime(changed_at_raw, config)
                percent = validate_percent_cap(
                    parse_positive_or_zero_decimal(str(percent_raw), "history_percent"),
                    "history_percent",
                )
            except (ValueError, TypeError):
                continue
            repaired_annual_percent_history.append(
                {
                    "changed_at": changed_at.isoformat(timespec="minutes"),
                    "percent": str(percent),
                }
            )

    repaired_deposit_request_history = []
    if isinstance(deposit_request_history_raw, list):
        for raw_item in deposit_request_history_raw:
            if not isinstance(raw_item, dict):
                continue
            try:
                user_id = str(int(raw_item.get("user_id")))
                request_id = str(raw_item.get("request_id", "")).strip()
                status = str(raw_item.get("status", "")).strip() or "pending"
                deposit_type = str(raw_item.get("type", "flexible")).strip().lower()
                amount = parse_positive_decimal(str(raw_item.get("amount")), "history_amount")
                requested_at = parse_start_datetime(raw_item.get("requested_at"), config)
                normalized_item = {
                    "request_id": request_id,
                    "user_id": user_id,
                    "status": status,
                    "type": deposit_type,
                    "amount": str(amount),
                    "requested_at": requested_at.isoformat(timespec="minutes"),
                }
                processed_at_raw = raw_item.get("processed_at")
                if processed_at_raw is not None:
                    processed_at = parse_start_datetime(processed_at_raw, config)
                    normalized_item["processed_at"] = processed_at.isoformat(timespec="minutes")
                if deposit_type == "fixed":
                    normalized_item["fixed_percent"] = str(
                        validate_percent_cap(
                            parse_positive_or_zero_decimal(
                                str(raw_item.get("fixed_percent")),
                                "fixed_percent",
                            ),
                            "fixed_percent",
                        )
                    )
                    normalized_item["fixed_days"] = parse_non_negative_int(
                        raw_item.get("fixed_days"),
                        "fixed_days",
                    )
                    normalized_item["fixed_hours"] = parse_non_negative_int(
                        raw_item.get("fixed_hours"),
                        "fixed_hours",
                    )
                    normalized_item["coin"] = normalize_coin(raw_item.get("coin", "USDT"))
                repaired_deposit_request_history.append(normalized_item)
            except (ValueError, TypeError):
                continue

    normalized_data = {
        "annual_percent": str(annual_percent),
        "annual_percent_history": repaired_annual_percent_history,
        "max_increase_percent": str(max_increase_percent),
        "deposit_request_history": repaired_deposit_request_history,
        "user_percents": repaired_user_percents,
        "user_percent_change_limits": repaired_user_percent_change_limits,
        "user_deposits": repaired_user_deposits,
        "pending_clear_requests": repaired_pending_clear_requests,
        "pending_deposit_requests": repaired_pending_deposit_requests,
        "pending_extra_attempt_requests": repaired_pending_extra_attempt_requests,
        "pending_fixed_rate_offers": repaired_pending_fixed_rate_offers,
    }
    save_data(normalized_data)
    return normalized_data


def get_known_user_ids(config: Config) -> set[int]:
    """Collects all known user IDs from persisted bot data."""
    data = load_data(config)
    known_user_ids: set[int] = set()
    user_id_maps = [
        data.get("user_percents", {}),
        data.get("user_percent_change_limits", {}),
        data.get("user_deposits", {}),
        data.get("pending_clear_requests", {}),
        data.get("pending_deposit_requests", {}),
        data.get("pending_extra_attempt_requests", {}),
        data.get("pending_fixed_rate_offers", {}),
    ]

    for user_map in user_id_maps:
        if not isinstance(user_map, dict):
            continue
        for user_id in user_map.keys():
            try:
                known_user_ids.add(int(user_id))
            except (TypeError, ValueError):
                continue

    return known_user_ids


def normalize_deposit_record(raw_record: dict, config: Config, is_pending: bool = False) -> dict:
    """Normalizes flexible and fixed deposit records for JSON storage."""
    deposit_type = str(raw_record.get("type", "flexible")).strip().lower()
    if deposit_type not in {"flexible", "fixed"}:
        raise ValueError("Unsupported deposit type.")

    amount = parse_positive_decimal(str(raw_record.get("amount")), "deposit_amount")
    start_date_raw = raw_record.get("start_date")
    note_date_raw = raw_record.get("note_date", start_date_raw)
    note_date = parse_start_datetime(note_date_raw, config)

    normalized = {
        "deposit_id": str(raw_record.get("deposit_id", "")).strip(),
        "request_id": str(raw_record.get("request_id", "")).strip(),
        "type": deposit_type,
        "amount": str(amount),
        "note_date": note_date.isoformat(timespec="minutes"),
        "owner_username": str(raw_record.get("owner_username", "")).strip().lstrip("@"),
        "owner_full_name": str(raw_record.get("owner_full_name", "")).strip(),
    }

    if start_date_raw is not None:
        start_date = parse_start_datetime(start_date_raw, config)
        normalized["start_date"] = start_date.isoformat(timespec="minutes")

    if is_pending and "start_date" not in normalized:
        normalized["start_date"] = note_date.isoformat(timespec="minutes")

    if deposit_type == "fixed":
        fixed_percent = validate_percent_cap(
            parse_positive_or_zero_decimal(str(raw_record.get("fixed_percent")), "fixed_percent"),
            "fixed_percent",
        )
        fixed_days = parse_non_negative_int(raw_record.get("fixed_days"), "fixed_days")
        fixed_hours = parse_non_negative_int(raw_record.get("fixed_hours"), "fixed_hours")
        if fixed_hours > 23:
            raise ValueError("fixed_hours must be less than or equal to 23.")
        if fixed_days == 0 and fixed_hours == 0:
            raise ValueError("Fixed duration must be greater than zero.")
        normalized["fixed_percent"] = str(fixed_percent)
        normalized["fixed_days"] = fixed_days
        normalized["fixed_hours"] = fixed_hours
        normalized["coin"] = normalize_coin(raw_record.get("coin", "usdt"))

    return normalized


def normalize_deposit_collection(raw_value: object, config: Config) -> list[dict]:
    """Normalizes one or many confirmed deposits for a user."""
    raw_items = raw_value if isinstance(raw_value, list) else [raw_value]
    normalized_items: list[dict] = []
    next_id = 1
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        normalized_item = normalize_deposit_record(raw_item, config)
        deposit_id = normalized_item.get("deposit_id") or str(next_id)
        normalized_item["deposit_id"] = deposit_id
        normalized_items.append(normalized_item)
        next_id += 1
    return normalized_items


def build_flexible_deposit_record(amount: Decimal, note_date: datetime, start_date: datetime) -> dict:
    """Builds a flexible deposit record."""
    return {
        "type": "flexible",
        "amount": str(amount),
        "note_date": note_date.isoformat(timespec="minutes"),
        "start_date": start_date.isoformat(timespec="minutes"),
    }


def build_fixed_deposit_record(
    amount: Decimal,
    note_date: datetime,
    start_date: datetime,
    fixed_days: int,
    fixed_hours: int,
    fixed_percent: Decimal,
    coin: str,
) -> dict:
    """Builds a fixed deposit record."""
    return {
        "type": "fixed",
        "amount": str(amount),
        "note_date": note_date.isoformat(timespec="minutes"),
        "start_date": start_date.isoformat(timespec="minutes"),
        "fixed_days": fixed_days,
        "fixed_hours": fixed_hours,
        "fixed_percent": str(fixed_percent),
        "coin": normalize_coin(coin),
    }


def get_deposit_percent(deposit: dict, user_id: int, config: Config) -> Decimal:
    """Returns active percent for a deposit depending on its type."""
    if deposit.get("type") == "fixed":
        return Decimal(str(deposit["fixed_percent"]))
    return get_user_percent(user_id, config)


def get_deposit_coin(deposit: dict) -> str:
    """Returns coin for a deposit, defaulting to usdt."""
    return normalize_coin(deposit.get("coin", "USDT"))


def get_deposit_elapsed_hours(deposit: dict, now: datetime) -> int:
    """Returns elapsed billable hours for a deposit."""
    start_date = datetime.fromisoformat(str(deposit["start_date"]))
    elapsed_hours = max(int((now - start_date).total_seconds() // 3600), 0)
    if deposit.get("type") == "fixed":
        total_hours = int(deposit.get("fixed_days", 0)) * 24 + int(deposit.get("fixed_hours", 0))
        return min(elapsed_hours, total_hours)
    return elapsed_hours


def save_data(data: dict) -> None:
    """Persists bot data to JSON storage."""
    DATA_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_annual_percent(config: Config) -> Decimal:
    """Loads current base annual percent."""
    data = load_data(config)
    return Decimal(data["annual_percent"])


def save_annual_percent(percent: Decimal, config: Config) -> None:
    """Saves current base annual percent."""
    data = load_data(config)
    data["annual_percent"] = str(percent)
    save_data(data)


def get_annual_percent_history(config: Config) -> list[dict]:
    """Returns saved annual percent change history."""
    data = load_data(config)
    history_items = data.get("annual_percent_history", [])
    if not isinstance(history_items, list):
        return []
    return history_items


def append_annual_percent_history(percent: Decimal, config: Config, changed_at: datetime | None = None) -> None:
    """Appends one annual percent change event to history."""
    data = load_data(config)
    timestamp = (changed_at or get_now(config)).isoformat(timespec="minutes")
    history_items = data.get("annual_percent_history", [])
    if not isinstance(history_items, list):
        history_items = []
    history_items.append(
        {
            "changed_at": timestamp,
            "percent": str(percent),
        }
    )
    data["annual_percent_history"] = history_items[-200:]
    save_data(data)


def append_deposit_request_history(
    user_id: int,
    request_data: dict,
    status: str,
    config: Config,
    processed_at: datetime | None = None,
) -> str:
    """Appends one deposit request event to history and returns its request id."""
    data = load_data(config)
    history_items = data.get("deposit_request_history", [])
    if not isinstance(history_items, list):
        history_items = []

    request_id = str(request_data.get("request_id", "")).strip() or (
        f"{user_id}-{int(get_now(config).timestamp())}"
    )
    history_item = {
        "request_id": request_id,
        "user_id": str(user_id),
        "status": status,
        "type": str(request_data.get("type", "flexible")),
        "amount": str(request_data.get("amount")),
        "requested_at": str(
            request_data.get("note_date", get_now(config).isoformat(timespec="minutes"))
        ),
    }
    if request_data.get("type") == "fixed":
        history_item["fixed_percent"] = str(request_data.get("fixed_percent"))
        history_item["fixed_days"] = int(request_data.get("fixed_days", 0))
        history_item["fixed_hours"] = int(request_data.get("fixed_hours", 0))
        history_item["coin"] = normalize_coin(request_data.get("coin", "USDT"))
    if processed_at is not None:
        history_item["processed_at"] = processed_at.isoformat(timespec="minutes")

    history_items.append(history_item)
    data["deposit_request_history"] = history_items[-300:]
    save_data(data)
    return request_id


def update_deposit_request_history_status(
    request_id: str,
    status: str,
    config: Config,
    processed_at: datetime | None = None,
) -> None:
    """Updates one deposit request history item with final status."""
    if not request_id:
        return

    data = load_data(config)
    history_items = data.get("deposit_request_history", [])
    if not isinstance(history_items, list):
        return

    for item in reversed(history_items):
        if str(item.get("request_id")) != request_id:
            continue
        item["status"] = status
        if processed_at is not None:
            item["processed_at"] = processed_at.isoformat(timespec="minutes")
        break

    data["deposit_request_history"] = history_items
    save_data(data)


def get_deposit_request_history(config: Config) -> list[dict]:
    """Returns deposit request history items."""
    data = load_data(config)
    history_items = data.get("deposit_request_history", [])
    if not isinstance(history_items, list):
        return []
    return history_items


def load_max_increase_percent(config: Config) -> Decimal:
    """Loads the maximum increase allowed for users."""
    data = load_data(config)
    return Decimal(data["max_increase_percent"])


def save_max_increase_percent(percent: Decimal, config: Config) -> None:
    """Saves the maximum increase allowed for users."""
    data = load_data(config)
    data["max_increase_percent"] = str(percent)
    save_data(data)


def get_user_percent(user_id: int, config: Config) -> Decimal:
    """Returns the user's chosen percent, or the base percent if none is set."""
    data = load_data(config)
    raw_percent = data["user_percents"].get(str(user_id))
    max_allowed = Decimal(data["annual_percent"]) + Decimal(data["max_increase_percent"])

    if raw_percent is None:
        return Decimal(data["annual_percent"])

    user_percent = Decimal(raw_percent)
    if user_percent > max_allowed:
        user_percent = max_allowed
        save_user_percent(user_id, user_percent, config)
    return user_percent


def save_user_percent(user_id: int, percent: Decimal, config: Config) -> None:
    """Stores the user's chosen percent."""
    data = load_data(config)
    data["user_percents"][str(user_id)] = str(percent)
    save_data(data)


def get_user_percent_change_info(user_id: int, config: Config) -> tuple[str, int, int]:
    """Returns the saved date, count and bonus of today's percent changes for the user."""
    data = load_data(config)
    today = get_now(config).date().isoformat()
    change_info = data["user_percent_change_limits"].get(str(user_id))
    if not isinstance(change_info, dict):
        return today, 0, 0

    saved_date = str(change_info.get("date", today))
    try:
        saved_count = int(change_info.get("count", 0))
        saved_bonus = int(change_info.get("bonus", 0))
    except (TypeError, ValueError):
        saved_count = 0
        saved_bonus = 0

    if saved_date != today:
        return today, 0, 0
    return today, max(saved_count, 0), max(saved_bonus, 0)


def save_user_percent_change_info(
    user_id: int,
    date_text: str,
    count: int,
    bonus: int,
    config: Config,
) -> None:
    """Stores the user's daily percent change counter."""
    data = load_data(config)
    data["user_percent_change_limits"][str(user_id)] = {
        "date": date_text,
        "count": count,
        "bonus": bonus,
    }
    save_data(data)


def get_user_percent_changes_left(user_id: int, config: Config) -> int:
    """Returns how many percent changes the user still has today."""
    _, count, bonus = get_user_percent_change_info(user_id, config)
    return max(USER_PERCENT_CHANGE_LIMIT_PER_DAY + bonus - count, 0)


def can_change_user_percent_today(user_id: int, config: Config) -> bool:
    """Checks whether the user still may change personal percent today."""
    return get_user_percent_changes_left(user_id, config) > 0


def register_user_percent_change(user_id: int, config: Config) -> int:
    """Increments the user's daily percent change counter and returns remaining changes."""
    today, count, bonus = get_user_percent_change_info(user_id, config)
    new_count = count + 1
    save_user_percent_change_info(user_id, today, new_count, bonus, config)
    return max(USER_PERCENT_CHANGE_LIMIT_PER_DAY + bonus - new_count, 0)


def grant_user_extra_percent_attempts(user_id: int, attempts: int, config: Config) -> int:
    """Grants extra percent change attempts for today and returns remaining changes."""
    today, count, bonus = get_user_percent_change_info(user_id, config)
    new_bonus = bonus + max(int(attempts), 0)
    save_user_percent_change_info(user_id, today, count, new_bonus, config)
    return max(USER_PERCENT_CHANGE_LIMIT_PER_DAY + new_bonus - count, 0)


def has_pending_extra_attempt_request(user_id: int, config: Config) -> bool:
    """Checks whether the user already has a pending request for extra attempts."""
    data = load_data(config)
    return str(user_id) in data["pending_extra_attempt_requests"]


def save_pending_extra_attempt_request(user_id: int, config: Config) -> None:
    """Stores a pending request for an extra percent change attempt."""
    data = load_data(config)
    data["pending_extra_attempt_requests"][str(user_id)] = {
        "requested_at": get_now(config).isoformat(timespec="minutes"),
    }
    save_data(data)


def delete_pending_extra_attempt_request(user_id: int, config: Config) -> None:
    """Deletes the user's pending request for an extra percent change attempt."""
    data = load_data(config)
    data["pending_extra_attempt_requests"].pop(str(user_id), None)
    save_data(data)


def get_user_percent_limits(config: Config) -> tuple[Decimal, Decimal]:
    """Returns the allowed percent range for users."""
    base_percent = load_annual_percent(config)
    max_increase = load_max_increase_percent(config)
    return Decimal("0"), base_percent + max_increase


def parse_date(text: str) -> datetime.date:
    """Parses a date in YYYY-MM-DD format."""
    try:
        return datetime.strptime(str(text).strip(), "%Y-%m-%d").date()
    except ValueError as error:
        raise ValueError("date must be in YYYY-MM-DD format.") from error


def get_timezone(config: Config):
    """Returns configured timezone or local timezone fallback."""
    try:
        return ZoneInfo(config.timezone)
    except ZoneInfoNotFoundError:
        return datetime.now().astimezone().tzinfo


def parse_start_datetime(text: str, config: Config) -> datetime:
    """Parses start datetime from ISO format or YYYY-MM-DD / YYYY-MM-DD HH:MM."""
    raw_text = str(text).strip()
    timezone = get_timezone(config)

    try:
        parsed = datetime.fromisoformat(raw_text)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone)
        return parsed.astimezone(timezone)
    except ValueError:
        pass

    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(raw_text, fmt)
            return parsed.replace(tzinfo=timezone)
        except ValueError:
            continue

    raise ValueError("datetime must be in YYYY-MM-DD or YYYY-MM-DD HH:MM format.")


def get_now(config: Config) -> datetime:
    """Returns current time in configured timezone."""
    return datetime.now(get_timezone(config))


def get_user_deposit(user_id: int, config: Config) -> dict | None:
    """Returns the user's latest saved deposit if it exists."""
    data = load_data(config)
    user_deposits = data["user_deposits"].get(str(user_id), [])
    if not isinstance(user_deposits, list) or not user_deposits:
        return None
    return user_deposits[-1]


def get_user_deposit_by_id(user_id: int, deposit_id: str, config: Config) -> dict | None:
    """Returns a specific confirmed deposit by deposit ID."""
    for deposit in get_user_deposits(user_id, config):
        if str(deposit.get("deposit_id")) == str(deposit_id):
            return deposit
    return None


def get_user_deposits(user_id: int, config: Config) -> list[dict]:
    """Returns all confirmed deposits for a user."""
    data = load_data(config)
    user_deposits = data["user_deposits"].get(str(user_id), [])
    if not isinstance(user_deposits, list):
        return []
    return user_deposits


def build_user_display_name(user_id: int, deposit: dict | None = None) -> str:
    """Builds a readable user label from saved deposit metadata."""
    if isinstance(deposit, dict):
        username = str(deposit.get("owner_username", "")).strip().lstrip("@")
        full_name = str(deposit.get("owner_full_name", "")).strip()
        if username:
            return f"@{username}"
        if full_name:
            return full_name
    return f"User {user_id}"


def get_credit_user_choices(config: Config) -> list[tuple[int, str, int]]:
    """Returns users that have confirmed deposits with readable labels."""
    data = load_data(config)
    user_deposits = data.get("user_deposits", {})
    choices: list[tuple[int, str, int]] = []
    if not isinstance(user_deposits, dict):
        return choices

    for raw_user_id, deposits in user_deposits.items():
        if not isinstance(deposits, list) or not deposits:
            continue
        try:
            user_id = int(raw_user_id)
        except (TypeError, ValueError):
            continue
        label = build_user_display_name(user_id, deposits[0])
        choices.append((user_id, label, len(deposits)))

    choices.sort(key=lambda item: (item[1].lower(), item[0]))
    return choices


def save_user_deposit(user_id: int, deposit_record: dict, config: Config) -> None:
    """Stores or updates a normalized confirmed deposit record."""
    data = load_data(config)
    normalized_record = normalize_deposit_record(deposit_record, config)
    user_key = str(user_id)
    existing_items = data["user_deposits"].get(user_key, [])
    if not isinstance(existing_items, list):
        existing_items = []

    deposit_id = normalized_record.get("deposit_id") or str(len(existing_items) + 1)
    normalized_record["deposit_id"] = deposit_id

    updated = False
    for index, existing_item in enumerate(existing_items):
        if str(existing_item.get("deposit_id")) == deposit_id:
            existing_items[index] = normalized_record
            updated = True
            break

    if not updated:
        existing_items.append(normalized_record)

    data["user_deposits"][user_key] = existing_items
    save_data(data)


def delete_user_deposit_by_id(user_id: int, deposit_id: str, config: Config) -> bool:
    """Deletes one user's deposit by ID."""
    data = load_data(config)
    user_key = str(user_id)
    existing_items = data["user_deposits"].get(user_key, [])
    if not isinstance(existing_items, list):
        return False

    updated_items = [
        item for item in existing_items if str(item.get("deposit_id")) != str(deposit_id)
    ]
    if len(updated_items) == len(existing_items):
        return False

    if updated_items:
        data["user_deposits"][user_key] = updated_items
    else:
        data["user_deposits"].pop(user_key, None)
    save_data(data)
    return True


def delete_user_deposit(user_id: int, config: Config) -> None:
    """Deletes all user's saved deposits."""
    data = load_data(config)
    data["user_deposits"].pop(str(user_id), None)
    save_data(data)


def has_pending_clear_request(user_id: int, config: Config) -> bool:
    """Checks whether the user already has a pending clear request."""
    data = load_data(config)
    return str(user_id) in data["pending_clear_requests"]


def get_pending_clear_request(user_id: int, config: Config) -> dict | None:
    """Returns pending clear request info."""
    data = load_data(config)
    pending_request = data["pending_clear_requests"].get(str(user_id))
    if not isinstance(pending_request, dict):
        return None
    return pending_request


def save_pending_clear_request(user_id: int, deposit_id: str, config: Config) -> None:
    """Stores a pending clear request for the user."""
    data = load_data(config)
    data["pending_clear_requests"][str(user_id)] = {"deposit_id": str(deposit_id)}
    save_data(data)


def delete_pending_clear_request(user_id: int, config: Config) -> None:
    """Deletes the user's pending clear request."""
    data = load_data(config)
    data["pending_clear_requests"].pop(str(user_id), None)
    save_data(data)


def get_pending_deposit_request(user_id: int, config: Config) -> dict | None:
    """Returns the user's pending deposit request if it exists."""
    data = load_data(config)
    return data["pending_deposit_requests"].get(str(user_id))


def save_pending_deposit_request(user_id: int, deposit_record: dict, config: Config) -> None:
    """Stores a pending deposit request for the user."""
    normalized_request = normalize_deposit_record(
        deposit_record,
        config,
        is_pending=True,
    )
    request_id = append_deposit_request_history(
        user_id,
        normalized_request,
        status="pending",
        config=config,
    )
    data = load_data(config)
    normalized_request["request_id"] = request_id
    data["pending_deposit_requests"][str(user_id)] = normalized_request
    save_data(data)


def delete_pending_deposit_request(user_id: int, config: Config) -> None:
    """Deletes the user's pending deposit request."""
    data = load_data(config)
    data["pending_deposit_requests"].pop(str(user_id), None)
    save_data(data)


def get_pending_fixed_rate_offer(user_id: int, config: Config) -> dict | None:
    """Returns pending fixed rate offer for a user if it exists."""
    data = load_data(config)
    return data["pending_fixed_rate_offers"].get(str(user_id))


def save_pending_fixed_rate_offer(user_id: int, fixed_percent: Decimal, config: Config) -> None:
    """Stores pending fixed rate offer for a user."""
    data = load_data(config)
    data["pending_fixed_rate_offers"][str(user_id)] = {
        "fixed_percent": str(fixed_percent),
    }
    save_data(data)


def delete_pending_fixed_rate_offer(user_id: int, config: Config) -> None:
    """Deletes pending fixed rate offer for a user."""
    data = load_data(config)
    data["pending_fixed_rate_offers"].pop(str(user_id), None)
    save_data(data)


def calculate_accrued_income(
    amount: Decimal,
    annual_percent: Decimal,
    start_date: datetime,
    today: datetime,
) -> tuple[int, Decimal]:
    """Calculates accrued income from start datetime to current time in full hours."""
    elapsed_hours = max(int((today - start_date).total_seconds() // 3600), 0)
    hourly_income = calculate_hourly_income(amount, annual_percent)
    accrued_income = (hourly_income * Decimal(elapsed_hours)).quantize(
        Decimal("0.0001"),
        rounding=ROUND_HALF_UP,
    )
    return elapsed_hours, accrued_income


def calculate_daily_income(amount: Decimal, annual_percent: Decimal) -> Decimal:
    """Calculates daily income using the annual percent."""
    return (amount * (annual_percent / Decimal("100")) / Decimal("365")).quantize(
        Decimal("0.0001"),
        rounding=ROUND_HALF_UP,
    )


def calculate_hourly_income(amount: Decimal, annual_percent: Decimal) -> Decimal:
    """Calculates hourly income using the annual percent."""
    return (amount * (annual_percent / Decimal("100")) / Decimal("365") / Decimal("24")).quantize(
        Decimal("0.0001"),
        rounding=ROUND_HALF_UP,
    )


def is_admin(user_id: int, config: Config) -> bool:
    """Checks whether the current user is the configured administrator."""
    return user_id == config.admin_id


def build_result_text(amount: Decimal, annual_percent: Decimal) -> str:
    """Builds a user-friendly calculation result."""
    hourly_income = calculate_hourly_income(amount, annual_percent)
    return (
        "Результат расчета:\n"
        f"Сумма банка: {normalize_number(amount)}\n"
        f"Годовой процент: {normalize_number(annual_percent)}%\n"
        f"Доход в час: {normalize_number(hourly_income)}"
    )


def build_main_keyboard(is_user_admin: bool) -> ReplyKeyboardMarkup:
    """Builds a persistent keyboard with the main bot actions."""
    if is_user_admin:
        keyboard = [
            [KeyboardButton(text=BTN_EDIT_CREDIT), KeyboardButton(text=BTN_CREDITS)],
            [KeyboardButton(text=BTN_DEPOSIT_REQUESTS), KeyboardButton(text=BTN_DEPOSIT_REQUEST_HISTORY)],
            [KeyboardButton(text=BTN_STATUS), KeyboardButton(text=BTN_CLEAR_DEPOSIT)],
            [KeyboardButton(text=BTN_CHANGE), KeyboardButton(text=BTN_LIMIT)],
            [KeyboardButton(text=BTN_START)],
        ]
    else:
        keyboard = [
            [KeyboardButton(text=BTN_MY_PERCENT), KeyboardButton(text=BTN_DEPOSIT)],
            [KeyboardButton(text=BTN_STATUS), KeyboardButton(text=BTN_CLEAR_DEPOSIT)],
            [KeyboardButton(text=BTN_PERCENT_HISTORY)],
            [KeyboardButton(text=BTN_START)],
        ]

    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True,
        input_field_placeholder="Выберите кнопку или введите число",
    )


def build_clear_request_keyboard(user_id: int, deposit_id: str) -> InlineKeyboardMarkup:
    """Builds admin approval buttons for deposit deletion."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Одобрить удаление",
                    callback_data=f"approve_clear:{user_id}:{deposit_id}",
                ),
                InlineKeyboardButton(
                    text="Отклонить",
                    callback_data=f"reject_clear:{user_id}:{deposit_id}",
                ),
            ]
        ]
    )


def build_clear_deposit_selection_keyboard(user_id: int, config: Config) -> InlineKeyboardMarkup:
    """Builds user buttons for selecting one deposit to delete."""
    rows: list[list[InlineKeyboardButton]] = []
    for deposit in get_user_deposits(user_id, config):
        deposit_id = str(deposit.get("deposit_id", "-"))
        amount = normalize_number(Decimal(str(deposit.get("amount", "0"))))
        deposit_type = "Фикс" if deposit.get("type") == "fixed" else "Гибк"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"#{deposit_id} | {deposit_type} | {amount}"[:64],
                    callback_data=f"select_clear_deposit:{deposit_id}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_deposit_request_keyboard(user_id: int, deposit_type: str) -> InlineKeyboardMarkup:
    """Builds admin approval buttons for deposit save requests."""
    row = [
        InlineKeyboardButton(
            text="Одобрить депозит",
            callback_data=f"approve_deposit:{user_id}",
        ),
        InlineKeyboardButton(
            text="Отклонить",
            callback_data=f"reject_deposit:{user_id}",
        ),
    ]
    if deposit_type == "fixed":
        row.append(
            InlineKeyboardButton(
                text="Изменить ставку",
                callback_data=f"edit_fixed_rate:{user_id}",
            )
        )
    return InlineKeyboardMarkup(inline_keyboard=[row])


def build_extra_attempt_request_keyboard() -> InlineKeyboardMarkup:
    """Builds user button to request one extra percent change attempt."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Запросить еще попытку",
                    callback_data="request_extra_attempt",
                )
            ]
        ]
    )


def build_admin_extra_attempt_keyboard(user_id: int) -> InlineKeyboardMarkup:
    """Builds admin approval buttons for an extra percent change attempt."""
    rows = [
        [
            InlineKeyboardButton(text="1", callback_data=f"approve_extra_attempt:{user_id}:1"),
            InlineKeyboardButton(text="2", callback_data=f"approve_extra_attempt:{user_id}:2"),
            InlineKeyboardButton(text="3", callback_data=f"approve_extra_attempt:{user_id}:3"),
        ],
        [
            InlineKeyboardButton(text="4", callback_data=f"approve_extra_attempt:{user_id}:4"),
            InlineKeyboardButton(text="5", callback_data=f"approve_extra_attempt:{user_id}:5"),
            InlineKeyboardButton(text="6", callback_data=f"approve_extra_attempt:{user_id}:6"),
        ],
        [
            InlineKeyboardButton(text="7", callback_data=f"approve_extra_attempt:{user_id}:7"),
            InlineKeyboardButton(text="8", callback_data=f"approve_extra_attempt:{user_id}:8"),
            InlineKeyboardButton(text="9", callback_data=f"approve_extra_attempt:{user_id}:9"),
        ],
        [
            InlineKeyboardButton(
                text="Отклонить",
                callback_data=f"reject_extra_attempt:{user_id}:0",
            )
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_deposit_type_keyboard() -> InlineKeyboardMarkup:
    """Builds deposit type selection keyboard."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Гибкая ставка", callback_data="deposit_type:flexible"),
                InlineKeyboardButton(text="Фиксированная ставка", callback_data="deposit_type:fixed"),
            ]
        ]
    )


def build_fixed_rate_offer_keyboard(user_id: int) -> InlineKeyboardMarkup:
    """Builds user approval buttons for a changed fixed rate."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Согласиться",
                    callback_data=f"accept_fixed_rate:{user_id}",
                ),
                InlineKeyboardButton(
                    text="Отказаться",
                    callback_data=f"reject_fixed_rate:{user_id}",
                ),
            ]
        ]
    )


def build_percent_history_keyboard() -> InlineKeyboardMarkup:
    """Builds options for annual percent history lookup."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Последнее изменение",
                    callback_data="percent_history:last",
                )
            ],
            [
                InlineKeyboardButton(
                    text="За N дней",
                    callback_data="percent_history:days",
                )
            ],
        ]
    )


async def append_callback_status(callback: CallbackQuery, status_text: str) -> None:
    """Appends a status line to callback message text when possible."""
    if callback.message is None:
        return

    original_text = getattr(callback.message, "text", None) or getattr(
        callback.message,
        "caption",
        None,
    )

    try:
        if original_text:
            await callback.message.edit_text(f"{original_text}\n\n{status_text}")
        else:
            await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass


async def prompt_change_percent(message: Message, config: Config) -> None:
    """Prompts admin for a new base annual percent."""
    await message.answer(
        f"🛠️ Текущий базовый процент: {normalize_number(load_annual_percent(config))}%\n"
        "Введите новый годовой процент числом.\n"
        "Пример: 24 или 24.5",
        reply_markup=build_main_keyboard(True),
    )


async def prompt_change_limit(message: Message, config: Config) -> None:
    """Prompts admin for a new increase limit."""
    await message.answer(
        f"🛠️ Текущий лимит повышения: +{normalize_number(load_max_increase_percent(config))}%\n"
        "Введите, на сколько процентов пользователь может повысить ставку.\n"
        "Пример: 5 или 5.5",
        reply_markup=build_main_keyboard(True),
    )


async def prompt_user_percent(message: Message, config: Config) -> None:
    """Prompts user for personal annual percent."""
    min_percent, max_percent = get_user_percent_limits(config)
    changes_left = (
        get_user_percent_changes_left(message.from_user.id, config)
        if message.from_user is not None
        else USER_PERCENT_CHANGE_LIMIT_PER_DAY
    )
    is_user_admin = message.from_user is not None and is_admin(message.from_user.id, config)
    range_text = ""
    if is_user_admin:
        range_text = (
            f"Допустимый диапазон: {normalize_number(min_percent)}% - {normalize_number(max_percent)}%\n"
        )

    await message.answer(
        f"📈 Ваш текущий процент: {normalize_number(get_user_percent(message.from_user.id, config))}%\n"
        "Введите ваш годовой процент.\n"
        f"{range_text}"
        f"🔄 Изменений на сегодня осталось: {changes_left}/{USER_PERCENT_CHANGE_LIMIT_PER_DAY}",
        reply_markup=build_main_keyboard(is_user_admin),
    )


async def restart_deposit_dialog(message: Message, state: FSMContext, prefix_text: str, config: Config) -> None:
    """Restarts deposit creation from the first step after invalid input."""
    await state.clear()
    await state.set_state(CreateDepositState.waiting_for_type)
    await message.answer(
        f"{prefix_text}\n\n💰 Выберите тип ставки для нового депозита.",
        reply_markup=build_deposit_type_keyboard(),
    )
    await message.answer(
        "➡️ После выбора бот начнет пошаговый ввод.",
        reply_markup=build_main_keyboard(
            message.from_user is not None and is_admin(message.from_user.id, config)
        ),
    )


async def restart_edit_credit_dialog(message: Message, state: FSMContext, prefix_text: str) -> None:
    """Restarts admin credit edit dialog from the first step."""
    await state.clear()
    await message.answer(
        f"{prefix_text}\n\n🛠️ Введите User ID пользователя, чей кредит нужно изменить.",
        reply_markup=build_main_keyboard(True),
    )


async def restart_edit_credit_dialog(message: Message, state: FSMContext, prefix_text: str) -> None:
    """Restarts admin credit edit dialog from the first step."""
    await state.clear()
    await message.answer(
        f"{prefix_text}\n\n🛠️ Нажмите кнопку \"Изменить кредит\" и заново выберите пользователя.",
        reply_markup=build_main_keyboard(True),
    )


async def restart_active_dialog_for_new_request(
    message: Message,
    state: FSMContext,
    config: Config,
) -> bool:
    """Cancels the currently active dialog when the user sends a new command or button."""
    current_state = await state.get_state()
    if not current_state:
        return False

    await state.clear()
    await message.answer(
        "❌ Текущий диалог сброшен из-за нового запроса. Нажмите нужную кнопку заново. ❌",
        reply_markup=build_main_keyboard(
            message.from_user is not None and is_admin(message.from_user.id, config)
        ),
    )
    return True


def build_percent_history_text(history_items: list[dict], config: Config, title: str) -> str:
    """Builds a text block for annual percent history output."""
    lines = [title]
    for item in history_items:
        changed_at = parse_start_datetime(item["changed_at"], config)
        percent = Decimal(str(item["percent"]))
        lines.append(
            "\n".join(
                [
                    f"Процент: {normalize_number(percent)}%",
                    f"Изменен: {changed_at.strftime('%Y-%m-%d %H:%M')}",
                ]
            )
        )
    return "\n\n\n".join(lines)


async def credits_handler(message: Message, config: Config) -> None:
    """Shows admin a list of confirmed user deposits."""
    if message.from_user is None or not is_admin(message.from_user.id, config):
        await message.answer("Доступ запрещен.")
        return

    data = load_data(config)
    user_deposits = data.get("user_deposits", {})
    if not user_deposits:
        await message.answer(
            "Подтвержденных депозитов пока нет.",
            reply_markup=build_main_keyboard(True),
        )
        return

    lines = ["📋 Мои кредиты:"]
    for user_id, deposits in sorted(user_deposits.items(), key=lambda item: item[0]):
        if not isinstance(deposits, list):
            continue
        for deposit in deposits:
            amount = Decimal(deposit["amount"])
            annual_percent = get_deposit_percent(deposit, int(user_id), config)
            note_date = parse_start_datetime(deposit.get("note_date", deposit["start_date"]), config)
            start_date = parse_start_datetime(deposit["start_date"], config)
            deposit_type = "Фиксированная" if deposit.get("type") == "fixed" else "Гибкая"
            line_items = [
                f"Пользователь: {build_user_display_name(int(user_id), deposit)}",
                f"User ID: {user_id}",
                f"Депозит ID: {deposit.get('deposit_id', '-')}",
                f"Тип: {deposit_type}",
                f"Сумма: {normalize_number(amount)}",
                f"Процент: {normalize_number(annual_percent)}%",
                f"Монета: {get_deposit_coin(deposit)}",
            ]
            if deposit.get("type") == "fixed":
                line_items.append(
                    f"Срок: {deposit.get('fixed_days', 0)} дн. {deposit.get('fixed_hours', 0)} ч."
                )
            line_items.extend(
                [
                    f"Дата заметки: {note_date.strftime('%Y-%m-%d %H:%M')}",
                    f"Старт расчета: {start_date.strftime('%Y-%m-%d %H:%M')}",
                ]
            )
            lines.append("\n".join(line_items))

    await message.answer(
        "\n\n\n\n".join(lines),
        reply_markup=build_main_keyboard(True),
    )


def build_edit_credit_users_keyboard(config: Config) -> InlineKeyboardMarkup:
    """Builds buttons for choosing a user whose deposit should be edited."""
    rows: list[list[InlineKeyboardButton]] = []
    for user_id, label, deposit_count in get_credit_user_choices(config):
        button_text = f"{label} ({deposit_count})"
        if len(button_text) > 64:
            button_text = button_text[:61] + "..."
        rows.append(
            [
                InlineKeyboardButton(
                    text=button_text,
                    callback_data=f"edit_credit_user:{user_id}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows or [[InlineKeyboardButton(text="Нет депозитов", callback_data="edit_credit_none")]])


def build_edit_credit_deposits_keyboard(user_id: int, config: Config) -> InlineKeyboardMarkup:
    """Builds buttons for choosing a specific deposit of a user."""
    rows: list[list[InlineKeyboardButton]] = []
    for deposit in get_user_deposits(user_id, config):
        deposit_id = str(deposit.get("deposit_id", "-"))
        amount = normalize_number(Decimal(str(deposit.get("amount", "0"))))
        deposit_type = "Фикс" if deposit.get("type") == "fixed" else "Гибк"
        button_text = f"#{deposit_id} | {deposit_type} | {amount}"
        rows.append(
            [
                InlineKeyboardButton(
                    text=button_text[:64],
                    callback_data=f"edit_credit_deposit:{user_id}:{deposit_id}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows or [[InlineKeyboardButton(text="Нет депозитов", callback_data="edit_credit_none")]])


def build_pending_deposit_request_text(user_id: str, request_data: dict, config: Config) -> str:
    """Builds admin-friendly text for a pending deposit request."""
    amount = Decimal(request_data["amount"])
    note_date = parse_start_datetime(
        request_data.get("note_date", request_data["start_date"]),
        config,
    )
    deposit_type = "Фиксированная" if request_data.get("type") == "fixed" else "Гибкая"
    percent = get_deposit_percent(request_data, int(user_id), config)
    lines = [
        "📩 Заявка на депозит",
        f"User ID: {user_id}",
        f"Request ID: {request_data.get('request_id', '-')}",
        f"Тип: {deposit_type}",
        f"Сумма: {normalize_number(amount)}",
        f"Процент: {normalize_number(percent)}%",
        f"Дата заметки: {note_date.strftime('%Y-%m-%d %H:%M')}",
    ]

    if request_data.get("type") == "fixed":
        lines.append(
            f"Срок: {request_data.get('fixed_days', 0)} дн. {request_data.get('fixed_hours', 0)} ч."
        )
        lines.append(f"Монета: {get_deposit_coin(request_data)}")
        pending_offer = get_pending_fixed_rate_offer(int(user_id), config)
        if pending_offer is not None:
            lines.append(
                f"⏳ Ожидает ответ пользователя по ставке: "
                f"{normalize_number(Decimal(str(pending_offer['fixed_percent'])))}%"
            )

    return "\n".join(lines)


async def deposit_requests_handler(message: Message, config: Config) -> None:
    """Shows admin all active pending deposit requests."""
    if message.from_user is None or not is_admin(message.from_user.id, config):
        await message.answer("❌ Доступ запрещен.")
        return

    data = load_data(config)
    pending_requests = data.get("pending_deposit_requests", {})
    if not pending_requests:
        await message.answer(
            "ℹ️ Активных заявок на депозит пока нет.",
            reply_markup=build_main_keyboard(True),
        )
        return

    await message.answer(
        f"📋 Активные заявки на депозит: {len(pending_requests)}",
        reply_markup=build_main_keyboard(True),
    )

    for user_id, request_data in sorted(pending_requests.items(), key=lambda item: item[0]):
        if not isinstance(request_data, dict):
            continue
        await message.answer(
            build_pending_deposit_request_text(user_id, request_data, config),
            reply_markup=build_deposit_request_keyboard(
                int(user_id),
                str(request_data.get("type", "flexible")),
            ),
        )


async def deposit_request_history_handler(message: Message, config: Config) -> None:
    """Shows admin processed and pending deposit request history."""
    if message.from_user is None or not is_admin(message.from_user.id, config):
        await message.answer("❌ Доступ запрещен.")
        return

    history_items = get_deposit_request_history(config)
    if not history_items:
        await message.answer(
            "ℹ️ История заявок на депозит пока пуста.",
            reply_markup=build_main_keyboard(True),
        )
        return

    lines = ["📚 История заявок на депозит:"]
    status_map = {
        "pending": "Ожидает",
        "approved": "Одобрена",
        "rejected": "Отклонена",
    }
    for item in reversed(history_items[-50:]):
        requested_at = parse_start_datetime(item["requested_at"], config)
        status_text = status_map.get(str(item.get("status")), str(item.get("status")))
        deposit_type = "Фиксированная" if item.get("type") == "fixed" else "Гибкая"
        block = [
            f"User ID: {item.get('user_id')}",
            f"Request ID: {item.get('request_id', '-')}",
            f"Статус: {status_text}",
            f"Тип: {deposit_type}",
            f"Сумма: {normalize_number(Decimal(str(item.get('amount', '0'))))}",
            f"Запрошена: {requested_at.strftime('%Y-%m-%d %H:%M')}",
        ]
        if item.get("type") == "fixed":
            block.append(
                f"Ставка: {normalize_number(Decimal(str(item.get('fixed_percent', '0'))))}%"
            )
            block.append(
                f"Срок: {item.get('fixed_days', 0)} дн. {item.get('fixed_hours', 0)} ч."
            )
            block.append(f"Монета: {normalize_coin(item.get('coin', 'USDT'))}")
        processed_at = item.get("processed_at")
        if processed_at is not None:
            processed_dt = parse_start_datetime(processed_at, config)
            block.append(f"Обработана: {processed_dt.strftime('%Y-%m-%d %H:%M')}")
        lines.append("\n".join(block))

    await message.answer(
        "\n\n\n".join(lines),
        reply_markup=build_main_keyboard(True),
    )


async def percent_history_handler(message: Message, state: FSMContext, config: Config) -> None:
    """Starts annual percent history dialog for a user."""
    await state.clear()
    await message.answer(
        "📈 История изменения годового процента.\n"
        "Выберите, что показать:",
        reply_markup=build_percent_history_keyboard(),
    )
    await message.answer(
        "ℹ️ Можно посмотреть последнее изменение или историю за выбранное количество дней.",
        reply_markup=build_main_keyboard(
            message.from_user is not None and is_admin(message.from_user.id, config)
        ),
    )


async def percent_history_callback_handler(
    callback: CallbackQuery,
    state: FSMContext,
    config: Config,
) -> None:
    """Handles annual percent history option selection."""
    if callback.data is None:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    _, _, action = callback.data.partition(":")
    history_items = get_annual_percent_history(config)
    if callback.message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return

    if action == "last":
        await state.clear()
        await callback.answer("Показываю последнее изменение.")
        if not history_items:
            await callback.message.answer(
                "ℹ️ История изменений годового процента пока пуста.",
                reply_markup=build_main_keyboard(
                    callback.from_user is not None and is_admin(callback.from_user.id, config)
                ),
            )
            return

        await callback.message.answer(
            build_percent_history_text(
                [history_items[-1]],
                config,
                "📈 Последнее изменение годового процента:",
            ),
            reply_markup=build_main_keyboard(
                callback.from_user is not None and is_admin(callback.from_user.id, config)
            ),
        )
        return

    if action == "days":
        await state.set_state(PercentHistoryState.waiting_for_days)
        await callback.answer("Введите количество дней.")
        await callback.message.answer(
            "📅 Введите количество дней, за которое показать историю.\n"
            "Пример: 7",
            reply_markup=build_main_keyboard(
                callback.from_user is not None and is_admin(callback.from_user.id, config)
            ),
        )
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


async def percent_history_days_state_handler(
    message: Message,
    state: FSMContext,
    config: Config,
) -> None:
    """Shows annual percent history for a selected number of days."""
    try:
        days = parse_non_negative_int(message.text or "", "history_days")
        if days <= 0:
            raise ValueError("history_days")
    except ValueError:
        await state.set_state(PercentHistoryState.waiting_for_days)
        await message.answer(
            "❌ Неверное количество дней.\n"
            "📅 Введите положительное целое число.\n"
            "Пример: 7",
            reply_markup=build_main_keyboard(
                message.from_user is not None and is_admin(message.from_user.id, config)
            ),
        )
        return

    await state.clear()
    threshold = get_now(config)
    history_items = []
    for item in get_annual_percent_history(config):
        changed_at = parse_start_datetime(item["changed_at"], config)
        if (threshold - changed_at).total_seconds() <= days * 86400:
            history_items.append(item)

    if not history_items:
        await message.answer(
            f"ℹ️ За последние {days} дн. изменений годового процента не было.",
            reply_markup=build_main_keyboard(
                message.from_user is not None and is_admin(message.from_user.id, config)
            ),
        )
        return

    await message.answer(
        build_percent_history_text(
            history_items,
            config,
            f"📈 История изменения годового процента за последние {days} дн.:",
        ),
        reply_markup=build_main_keyboard(
            message.from_user is not None and is_admin(message.from_user.id, config)
        ),
    )


async def edit_credit_handler(
    message: Message,
    state: FSMContext,
    command: CommandObject,
    config: Config,
) -> None:
    """Handles admin credit amount editing."""
    if message.from_user is None or not is_admin(message.from_user.id, config):
        await message.answer("Доступ запрещен.")
        return

    if command.args:
        parts = command.args.split()
        if len(parts) != 2:
            await message.answer(
                "Неверный формат.\nИспользуйте: /editcredit USER_ID сумма",
                reply_markup=build_main_keyboard(True),
            )
            return
        await update_credit_amount(message, state, parts[0], parts[1], config)
        return

    choices = get_credit_user_choices(config)
    if not choices:
        await message.answer(
            "ℹ️ Подтвержденных депозитов для изменения пока нет. ℹ️",
            reply_markup=build_main_keyboard(True),
        )
        return

    await state.clear()
    await message.answer(
        "🛠️ Выберите пользователя, чей депозит нужно изменить:",
        reply_markup=build_edit_credit_users_keyboard(config),
    )


async def update_credit_amount(
    message: Message,
    state: FSMContext,
    raw_user_id: str,
    raw_amount: str,
    config: Config,
) -> None:
    """Updates amount for an existing confirmed credit."""
    try:
        user_id = int(str(raw_user_id).strip())
    except ValueError:
        await restart_edit_credit_dialog(message, state, "❌ Неверный User ID.")
        return

    try:
        new_amount = parse_positive_decimal(raw_amount, "credit_amount")
    except ValueError:
        await restart_edit_credit_dialog(message, state, "❌ Неверная сумма.")
        return

    state_data = await state.get_data()
    selected_deposit_id = state_data.get("edit_credit_deposit_id")
    deposit = (
        get_user_deposit_by_id(user_id, str(selected_deposit_id), config)
        if selected_deposit_id is not None
        else get_user_deposit(user_id, config)
    )
    if deposit is None:
        await restart_edit_credit_dialog(
            message,
            state,
            "❌ Подтвержденный депозит не найден.",
        )
        return

    updated_deposit = dict(deposit)
    updated_deposit["amount"] = str(new_amount)
    save_user_deposit(user_id, updated_deposit, config)
    await state.clear()
    deposit_id = updated_deposit.get("deposit_id", "-")
    await message.answer(
        f"✅ Депозит #{deposit_id} пользователя {user_id} обновлен.\n"
        f"Новая сумма: {normalize_number(new_amount)} ✅",
        reply_markup=build_main_keyboard(True),
    )
    try:
        await message.bot.send_message(
            chat_id=user_id,
            text=(
                f"✅ Администратор обновил сумму вашего депозита #{deposit_id}.\n"
                f"Новая сумма: {normalize_number(new_amount)} ✅"
            ),
            reply_markup=build_main_keyboard(False),
        )
    except Exception:
        pass


async def edit_credit_user_id_state_handler(
    message: Message,
    state: FSMContext,
) -> None:
    """Stores target user ID before admin enters a new credit amount."""
    await restart_edit_credit_dialog(
        message,
        state,
        "❌ Этот сценарий теперь работает через кнопки.",
    )


async def edit_credit_amount_state_handler(
    message: Message,
    state: FSMContext,
    config: Config,
) -> None:
    """Receives a new amount for admin credit editing."""
    data = await state.get_data()
    raw_user_id = data.get("edit_credit_user_id")
    if raw_user_id is None:
        await restart_edit_credit_dialog(message, state, "❌ Диалог был прерван.")
        return

    await update_credit_amount(message, state, raw_user_id, message.text or "", config)


async def edit_credit_callback_handler(
    callback: CallbackQuery,
    state: FSMContext,
    config: Config,
) -> None:
    """Handles admin inline selection of a user and a specific deposit to edit."""
    if callback.from_user.id != config.admin_id:
        await callback.answer("Доступ запрещен.", show_alert=True)
        return

    if callback.data is None:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    if callback.data == "edit_credit_none":
        await callback.answer("Подтвержденных депозитов нет.", show_alert=True)
        return

    if callback.data.startswith("edit_credit_user:"):
        raw_user_id = callback.data.split(":", maxsplit=1)[1]
        try:
            user_id = int(raw_user_id)
        except ValueError:
            await callback.answer("Некорректный User ID.", show_alert=True)
            return

        deposits = get_user_deposits(user_id, config)
        if not deposits:
            await callback.answer("У пользователя нет депозитов.", show_alert=True)
            if callback.message is not None:
                await callback.message.edit_reply_markup(reply_markup=None)
            return

        await state.clear()
        await callback.answer("Пользователь выбран.")
        if callback.message is not None:
            selected_user_name = build_user_display_name(user_id, deposits[0])
            await callback.message.answer(
                f"🛠️ Выберите депозит пользователя {selected_user_name}:",
                reply_markup=build_edit_credit_deposits_keyboard(user_id, config),
            )
        return

    if callback.data.startswith("edit_credit_deposit:"):
        _, raw_user_id, raw_deposit_id = callback.data.split(":", maxsplit=2)
        try:
            user_id = int(raw_user_id)
        except ValueError:
            await callback.answer("Некорректный User ID.", show_alert=True)
            return

        deposit = get_user_deposit_by_id(user_id, raw_deposit_id, config)
        if deposit is None:
            await callback.answer("Депозит не найден.", show_alert=True)
            if callback.message is not None:
                await callback.message.edit_reply_markup(reply_markup=None)
            return

        await state.clear()
        await state.update_data(
            edit_credit_user_id=str(user_id),
            edit_credit_deposit_id=str(raw_deposit_id),
        )
        await state.set_state(EditCreditState.waiting_for_amount)
        await callback.answer("Депозит выбран.")
        if callback.message is not None:
            await callback.message.answer(
                "🛠️ Введите новую сумму для выбранного депозита.\n"
                f"Текущая сумма: {normalize_number(Decimal(str(deposit['amount'])))}",
                reply_markup=build_main_keyboard(True),
            )
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


async def start_handler(message: Message, config: Config) -> None:
    """Explains what the bot does and how to use it."""
    current_base_percent = load_annual_percent(config)
    current_limit = load_max_increase_percent(config)
    current_user_percent = (
        get_user_percent(message.from_user.id, config)
        if message.from_user is not None
        else current_base_percent
    )
    _, max_user_percent = get_user_percent_limits(config)

    is_user_admin = message.from_user is not None and is_admin(message.from_user.id, config)
    admin_only_text = ""
    user_percent_text = f"Ваш текущий процент: {normalize_number(current_user_percent)}%\n"
    if is_user_admin:
        admin_only_text = (
            f"\nЛимит повышения: +{normalize_number(current_limit)}%\n"
            f"Допустимый диапазон для пользователя: 0.0000% - {normalize_number(max_user_percent)}%"
        )
        user_percent_text = ""

    await message.answer(
        "ℹ️ Я считаю доход по сумме банка в час по годовому проценту.\n\n"
        "🧮 Формула:\n"
        "доход в час = сумма * (годовой процент / 100) / 365 / 24\n\n"
        "📌 Что можно делать:\n"
        "- 💰 кнопка Сохранить депозит или команда /deposit предложит гибкую или фиксированную ставку\n"
        "- 📊 команда /status показывает, сколько уже накопилось на текущий момент\n"
        "- 🕘 кнопка История % покажет изменения базового годового процента\n"
        "- 🗑️ команда /cleardeposit удаляет сохраненную сумму\n"
        "- 📈 команда /mypercent задает ваш личный процент для расчета\n"
        "- 🛠️ команда /change доступна только администратору и меняет базовый годовой процент\n"
        "- 🛠️ команда /limit доступна только администратору и меняет лимит повышения\n\n"
        f"💼 Базовый годовой процент: {normalize_number(current_base_percent)}%\n"
        f"{user_percent_text}"
        f"{admin_only_text}\n"
        f"🕒 Часовой пояс расчета: {config.timezone}",
        reply_markup=build_main_keyboard(is_user_admin),
    )


async def change_handler(
    message: Message,
    state: FSMContext,
    command: CommandObject,
    config: Config,
) -> None:
    """Handles /change for admin: via argument or via FSM dialog."""
    if message.from_user is None or not is_admin(message.from_user.id, config):
        await message.answer("Доступ запрещен. Изменять процент может только администратор.")
        return

    if command.args:
        await update_percent(message, state, command.args, config)
        return

    await state.set_state(ChangePercentState.waiting_for_percent)
    await prompt_change_percent(message, config)


async def update_percent(
    message: Message,
    state: FSMContext,
    raw_percent: str,
    config: Config,
) -> None:
    """Validates and saves a new base annual percent."""
    try:
        new_percent = validate_percent_cap(
            parse_positive_or_zero_decimal(raw_percent, "percent"),
            "percent",
        )
    except ValueError:
        await state.set_state(ChangePercentState.waiting_for_percent)
        await message.answer(
            "❌ Неверный процент.\n"
            "Введите число от 0 до 1000. ❌",
            reply_markup=build_main_keyboard(True),
        )
        await prompt_change_percent(message, config)
        return

    save_annual_percent(new_percent, config)
    append_annual_percent_history(new_percent, config)
    await state.clear()
    notified_users = 0
    for user_id in get_known_user_ids(config):
        if user_id == config.admin_id:
            continue
        try:
            await message.bot.send_message(
                chat_id=user_id,
                text=(
                    "Администратор изменил базовый годовой процент.\n"
                    f"Новый базовый процент: {normalize_number(new_percent)}%"
                ),
                reply_markup=build_main_keyboard(False),
            )
            notified_users += 1
        except Exception:
            continue

    await message.answer(
        f"✅ Базовый годовой процент обновлен: {normalize_number(new_percent)}%\n"
        f"📩 Уведомления отправлены: {notified_users} ✅",
        reply_markup=build_main_keyboard(True),
    )


async def limit_handler(
    message: Message,
    state: FSMContext,
    command: CommandObject,
    config: Config,
) -> None:
    """Handles /limit for admin: via argument or via FSM dialog."""
    if message.from_user is None or not is_admin(message.from_user.id, config):
        await message.answer("Доступ запрещен. Изменять лимит может только администратор.")
        return

    if command.args:
        await update_limit(message, state, command.args, config)
        return

    await state.set_state(ChangeLimitState.waiting_for_limit)
    await prompt_change_limit(message, config)


async def update_limit(
    message: Message,
    state: FSMContext,
    raw_limit: str,
    config: Config,
) -> None:
    """Validates and saves max increase allowed for users."""
    try:
        new_limit = parse_positive_or_zero_decimal(raw_limit, "limit")
        if load_annual_percent(config) + new_limit > MAX_ANNUAL_PERCENT:
            raise ValueError("limit exceeds cap")
    except ValueError:
        await state.set_state(ChangeLimitState.waiting_for_limit)
        await message.answer(
            "❌ Неверный лимит.\n"
            "Введите число так, чтобы итоговый максимум не превышал 1000%. ❌",
            reply_markup=build_main_keyboard(True),
        )
        await prompt_change_limit(message, config)
        return

    save_max_increase_percent(new_limit, config)
    await state.clear()
    max_allowed_percent = load_annual_percent(config) + new_limit
    await message.answer(
        "✅ Лимит повышения обновлен.\n"
        f"📈 Пользователь может выбрать процент от 0.0000% до {normalize_number(max_allowed_percent)}% ✅",
        reply_markup=build_main_keyboard(True),
    )


async def change_limit_state_handler(
    message: Message,
    state: FSMContext,
    config: Config,
) -> None:
    """Receives a new limit while admin is in limit change state."""
    if message.from_user is None or not is_admin(message.from_user.id, config):
        await state.clear()
        await message.answer("Доступ запрещен. Изменять лимит может только администратор.")
        return

    await update_limit(message, state, message.text or "", config)


async def mypercent_handler(
    message: Message,
    state: FSMContext,
    command: CommandObject,
    config: Config,
) -> None:
    """Handles /mypercent for users: via argument or via FSM dialog."""
    if command.args:
        await update_user_percent(message, state, command.args, config)
        return

    await state.set_state(ChangeUserPercentState.waiting_for_percent)
    await prompt_user_percent(message, config)


async def update_user_percent(
    message: Message,
    state: FSMContext,
    raw_percent: str,
    config: Config,
) -> None:
    """Validates and saves a user's personal percent."""
    if message.from_user is None:
        await message.answer("Не удалось определить пользователя.")
        return

    if not can_change_user_percent_today(message.from_user.id, config):
        await state.clear()
        if has_pending_extra_attempt_request(message.from_user.id, config):
            await message.answer(
                "Лимит изменений личного процента на сегодня исчерпан.\n"
                "Запрос на дополнительную попытку уже отправлен администратору.",
                reply_markup=build_main_keyboard(
                    message.from_user is not None and is_admin(message.from_user.id, config)
                ),
            )
            return

        await message.answer(
            "⚠️ Лимит изменений личного процента на сегодня исчерпан.\n"
            f"Можно менять не более {USER_PERCENT_CHANGE_LIMIT_PER_DAY} раз в день.",
            reply_markup=build_extra_attempt_request_keyboard(),
        )
        await message.answer(
            "📩 Если нужна еще одна попытка сегодня, отправьте запрос администратору кнопкой выше.",
            reply_markup=build_main_keyboard(
                message.from_user is not None and is_admin(message.from_user.id, config)
            ),
        )
        return

    try:
        new_percent = validate_percent_cap(
            parse_positive_or_zero_decimal(raw_percent, "user_percent"),
            "user_percent",
        )
    except ValueError:
        await state.set_state(ChangeUserPercentState.waiting_for_percent)
        await message.answer(
            "❌ Неверный процент. ❌",
            reply_markup=build_main_keyboard(
                message.from_user is not None and is_admin(message.from_user.id, config)
            ),
        )
        await prompt_user_percent(message, config)
        return

    min_percent, max_percent = get_user_percent_limits(config)
    if new_percent < min_percent or new_percent > max_percent:
        await state.set_state(ChangeUserPercentState.waiting_for_percent)
        await message.answer(
            "❌ Процент вне допустимого диапазона. ❌",
            reply_markup=build_main_keyboard(
                message.from_user is not None and is_admin(message.from_user.id, config)
            ),
        )
        await prompt_user_percent(message, config)
        return

    save_user_percent(message.from_user.id, new_percent, config)
    changes_left = register_user_percent_change(message.from_user.id, config)
    await state.clear()
    await message.answer(
        f"✅ Ваш личный процент сохранен: {normalize_number(new_percent)}%\n"
        f"🔄 Осталось изменений на сегодня: {changes_left}/{USER_PERCENT_CHANGE_LIMIT_PER_DAY} ✅",
        reply_markup=build_main_keyboard(
            message.from_user is not None and is_admin(message.from_user.id, config)
        ),
    )


async def change_user_percent_state_handler(
    message: Message,
    state: FSMContext,
    config: Config,
) -> None:
    """Receives a new user percent while user is in change state."""
    await update_user_percent(message, state, message.text or "", config)


async def deposit_handler(
    message: Message,
    state: FSMContext,
    command: CommandObject,
    config: Config,
) -> None:
    """Handles /deposit via type selection and step-by-step dialog."""
    if command.args:
        parts = command.args.split()
        if len(parts) != 1:
            await message.answer(
            '❌ Неверный формат.\nИспользуйте кнопку "Сохранить депозит". ❌'
            )
            return

        await state.update_data(deposit_type="flexible")
        await save_flexible_deposit(message, state, parts[0], config)
        return

    await state.set_state(CreateDepositState.waiting_for_type)
    await message.answer(
        "💰 Выберите тип ставки для нового депозита.",
        reply_markup=build_deposit_type_keyboard(),
    )
    await message.answer(
        "➡️ После выбора бот начнет пошаговый ввод.",
        reply_markup=build_main_keyboard(
            message.from_user is not None and is_admin(message.from_user.id, config)
        ),
    )


async def save_deposit_record(message: Message, state: FSMContext, deposit_record: dict, config: Config) -> None:
    """Validates and saves a deposit record."""
    if message.from_user is None:
        await message.answer("Не удалось определить пользователя.")
        return

    user_id = message.from_user.id
    is_user_admin = is_admin(user_id, config)
    enriched_record = dict(deposit_record)
    enriched_record["owner_username"] = (message.from_user.username or "").strip()
    enriched_record["owner_full_name"] = (message.from_user.full_name or "").strip()
    amount = Decimal(str(enriched_record["amount"]))
    note_date = parse_start_datetime(enriched_record["note_date"], config)
    deposit_type = "Фиксированная" if enriched_record.get("type") == "fixed" else "Гибкая"
    extra_lines = []
    if enriched_record.get("type") == "fixed":
        extra_lines.append(f"Ставка: {normalize_number(Decimal(enriched_record['fixed_percent']))}%")
        extra_lines.append(
            f"Срок: {enriched_record.get('fixed_days', 0)} дн. {enriched_record.get('fixed_hours', 0)} ч."
        )
        extra_lines.append(f"Монета: {get_deposit_coin(enriched_record)}")

    if is_user_admin:
        approved_at = get_now(config)
        approved_record = dict(enriched_record)
        approved_record["start_date"] = approved_at.isoformat(timespec="minutes")
        save_user_deposit(user_id, approved_record, config)
        delete_pending_deposit_request(user_id, config)
        await state.clear()
        extra_text = f"{chr(10).join(extra_lines)}\n" if extra_lines else ""
        await message.answer(
            "✅ Депозит сохранен.\n"
            f"Тип: {deposit_type}\n"
            f"Сумма банка: {normalize_number(amount)}\n"
            f"{extra_text}"
            f"Дата заметки: {note_date.strftime('%Y-%m-%d %H:%M')}\n"
            f"Старт расчета: {approved_at.strftime('%Y-%m-%d %H:%M')} ✅",
            reply_markup=build_main_keyboard(True),
        )
        return

    save_pending_deposit_request(user_id, enriched_record, config)
    admin_text = (
        "Пользователь запросил сохранение депозита.\n"
        f"User ID: {user_id}"
    )
    if message.from_user.username:
        admin_text += f"\nUsername: @{message.from_user.username}"
    admin_text += f"\nТип: {deposit_type}\nСумма: {normalize_number(amount)}"
    if extra_lines:
        admin_text += f"\n{chr(10).join(extra_lines)}"
    admin_text += f"\nДата заметки: {note_date.strftime('%Y-%m-%d %H:%M')}"

    try:
        await message.bot.send_message(
            chat_id=config.admin_id,
            text=admin_text,
            reply_markup=build_deposit_request_keyboard(user_id, str(enriched_record.get("type", "flexible"))),
        )
    except Exception:
        delete_pending_deposit_request(user_id, config)
        await message.answer(
            "Не удалось отправить запрос администратору. Попробуйте позже.",
            reply_markup=build_main_keyboard(False),
        )
        return

    await state.clear()
    await message.answer(
        "📩 Запрос на сохранение депозита отправлен администратору. "
        "Депозит появится в боте только после подтверждения. 📩",
        reply_markup=build_main_keyboard(False),
    )


async def save_flexible_deposit(
    message: Message,
    state: FSMContext,
    raw_amount: str,
    config: Config,
) -> None:
    """Validates and saves a flexible deposit."""
    try:
        amount = parse_positive_decimal(raw_amount, "deposit_amount")
    except ValueError:
        await restart_deposit_dialog(message, state, "❌ Неверная сумма.", config)
        return

    note_date = get_now(config)
    deposit_record = build_flexible_deposit_record(amount, note_date, note_date)
    await save_deposit_record(message, state, deposit_record, config)


async def deposit_amount_state_handler(
    message: Message,
    state: FSMContext,
    config: Config,
) -> None:
    """Stores deposit amount during dialog."""
    data = await state.get_data()
    deposit_type = data.get("deposit_type", "flexible")
    try:
        amount = parse_positive_decimal(message.text or "", "deposit_amount")
    except ValueError:
        await restart_deposit_dialog(message, state, "❌ Неверная сумма.", config)
        return

    if deposit_type == "fixed":
        await state.update_data(fixed_amount=str(amount))
        await state.set_state(CreateDepositState.waiting_for_fixed_days)
        await message.answer("Введите количество полных дней.")
        return

    await state.update_data(deposit_amount=str(amount))
    await save_flexible_deposit(message, state, str(amount), config)


async def deposit_amount_invalid_state_handler(
    message: Message,
    state: FSMContext,
    config: Config,
) -> None:
    """Explains that only a numeric amount is expected during deposit creation."""
    await restart_deposit_dialog(message, state, "❌ Нужно ввести сумму числом.", config)


async def deposit_type_callback_handler(
    callback: CallbackQuery,
    state: FSMContext,
    config: Config,
) -> None:
    """Handles deposit type selection."""
    if callback.data is None:
        await callback.answer("Некорректный выбор.", show_alert=True)
        return

    _, _, deposit_type = callback.data.partition(":")
    if deposit_type not in {"flexible", "fixed"}:
        await callback.answer("Некорректный тип депозита.", show_alert=True)
        return

    await state.update_data(deposit_type=deposit_type)
    await state.set_state(CreateDepositState.waiting_for_amount)
    await callback.answer("Тип депозита выбран.")
    if callback.message is None:
        return

    await callback.message.edit_reply_markup(reply_markup=None)

    if deposit_type == "fixed":
        await callback.message.answer("Введите сумму фиксированного депозита.")
        return

    await callback.message.answer("Введите сумму гибкого депозита.")


async def fixed_days_state_handler(message: Message, state: FSMContext, config: Config) -> None:
    """Stores fixed deposit full days."""
    try:
        fixed_days = parse_non_negative_int(message.text or "", "fixed_days")
    except ValueError:
        await restart_deposit_dialog(message, state, "❌ Неверное количество дней.", config)
        return

    await state.update_data(fixed_days=fixed_days)
    await state.set_state(CreateDepositState.waiting_for_fixed_hours)
    await message.answer("Введите количество часов к этим дням.")


async def fixed_hours_state_handler(message: Message, state: FSMContext, config: Config) -> None:
    """Stores fixed deposit extra hours."""
    try:
        fixed_hours = parse_non_negative_int(message.text or "", "fixed_hours")
        if fixed_hours > 23:
            raise ValueError("fixed_hours")
    except ValueError:
        await restart_deposit_dialog(message, state, "❌ Неверное количество часов.", config)
        return

    data = await state.get_data()
    if int(data.get("fixed_days", 0)) == 0 and fixed_hours == 0:
        await restart_deposit_dialog(
            message,
            state,
            "❌ Срок фиксированного депозита не может быть нулевым.",
            config=config,
        )
        return

    await state.update_data(fixed_hours=fixed_hours)
    await state.set_state(CreateDepositState.waiting_for_fixed_percent)
    await message.answer("Введите процентную ставку для фиксированного депозита.")


async def fixed_percent_state_handler(message: Message, state: FSMContext, config: Config) -> None:
    """Stores fixed deposit rate."""
    try:
        fixed_percent = validate_percent_cap(
            parse_positive_or_zero_decimal(message.text or "", "fixed_percent"),
            "fixed_percent",
        )
    except ValueError:
        await restart_deposit_dialog(message, state, "❌ Неверная ставка.", config)
        return

    await state.update_data(fixed_percent=str(fixed_percent))
    await state.set_state(CreateDepositState.waiting_for_fixed_coin)
    await message.answer(
        "🪙 Введите монету строчно. По умолчанию используется USDT.\n"
        "Пример: USDT"
    )


async def fixed_coin_state_handler(
    message: Message,
    state: FSMContext,
    config: Config,
) -> None:
    """Stores fixed deposit coin and saves deposit request."""
    data = await state.get_data()
    try:
        amount = Decimal(str(data["fixed_amount"]))
        fixed_days = int(data["fixed_days"])
        fixed_hours = int(data["fixed_hours"])
        fixed_percent = Decimal(str(data["fixed_percent"]))
    except (KeyError, ValueError, InvalidOperation):
        await restart_deposit_dialog(message, state, "❌ Диалог был прерван.", config)
        return

    note_date = get_now(config)
    coin = normalize_coin(message.text or "usdt")
    deposit_record = build_fixed_deposit_record(
        amount,
        note_date,
        note_date,
        fixed_days,
        fixed_hours,
        fixed_percent,
        coin,
    )
    await save_deposit_record(message, state, deposit_record, config)


async def status_handler(message: Message, config: Config) -> None:
    """Shows accrued income for all user's saved deposits."""
    if message.from_user is None:
        await message.answer("Не удалось определить пользователя.")
        return

    user_id = message.from_user.id
    deposits = get_user_deposits(user_id, config)
    if not deposits:
        pending_request = get_pending_deposit_request(user_id, config)
        if pending_request is not None:
            pending_amount = Decimal(pending_request["amount"])
            pending_note_date = parse_start_datetime(
                pending_request.get("note_date", pending_request["start_date"]),
                config,
            )
            pending_type = "Фиксированная" if pending_request.get("type") == "fixed" else "Гибкая"
            pending_percent = get_deposit_percent(pending_request, user_id, config)
            pending_extra = ""
            if pending_request.get("type") == "fixed":
                pending_extra = (
                    f"\nСрок: {pending_request.get('fixed_days', 0)} дн. {pending_request.get('fixed_hours', 0)} ч."
                    f"\nМонета: {get_deposit_coin(pending_request)}"
                )
            await message.answer(
                "⏳ Депозит еще не подтвержден администратором.\n"
                f"Тип: {pending_type}\n"
                f"Сумма заявки: {normalize_number(pending_amount)}\n"
                f"Процент: {normalize_number(pending_percent)}%"
                f"{pending_extra}\n"
                f"Дата заметки: {pending_note_date.strftime('%Y-%m-%d %H:%M')}",
                reply_markup=build_main_keyboard(
                    message.from_user is not None and is_admin(message.from_user.id, config)
                ),
            )
            return

        await message.answer(
            "ℹ️ У вас пока нет сохраненной суммы.\n"
            'Используйте кнопку "Сохранить депозит" или команду /deposit сумма ℹ️',
            reply_markup=build_main_keyboard(
                message.from_user is not None and is_admin(message.from_user.id, config)
            ),
        )
        return

    today = get_now(config)
    lines = ["📊 Текущие накопления:"]
    for deposit in deposits:
        amount = Decimal(deposit["amount"])
        start_date = parse_start_datetime(deposit["start_date"], config)
        note_date = parse_start_datetime(deposit.get("note_date", deposit["start_date"]), config)
        annual_percent = get_deposit_percent(deposit, message.from_user.id, config)
        elapsed_hours = get_deposit_elapsed_hours(deposit, today)
        hourly_income = calculate_hourly_income(amount, annual_percent)
        accrued_income = (hourly_income * Decimal(elapsed_hours)).quantize(
            Decimal("0.0001"),
            rounding=ROUND_HALF_UP,
        )
        total_amount = (amount + accrued_income).quantize(
            Decimal("0.0001"),
            rounding=ROUND_HALF_UP,
        )
        deposit_type = "Фиксированная" if deposit.get("type") == "fixed" else "Гибкая"
        extra_lines = [f"Монета: {get_deposit_coin(deposit)}"]
        if deposit.get("type") == "fixed":
            extra_lines.append(
                f"Срок: {deposit.get('fixed_days', 0)} дн. {deposit.get('fixed_hours', 0)} ч."
            )

        lines.append(
            "\n".join(
                [
                    f"Депозит ID: {deposit.get('deposit_id', '-')}",
                    f"Тип депозита: {deposit_type}",
                    f"Сумма депозита: {normalize_number(amount)}",
                    f"Ваш процент: {normalize_number(annual_percent)}%",
                    *extra_lines,
                    f"Дата заметки: {note_date.strftime('%Y-%m-%d %H:%M')}",
                    f"Старт расчета: {start_date.strftime('%Y-%m-%d %H:%M')}",
                    f"Прошло часов: {elapsed_hours}",
                    f"Доход в час: {normalize_number(hourly_income)}",
                    f"Накопилось на {today.strftime('%Y-%m-%d %H:%M')}: {normalize_number(accrued_income)}",
                    f"Итого депозит + накопления: {normalize_number(total_amount)}",
                ]
            )
        )

    await message.answer(
        "\n\n\n\n".join(lines),
        reply_markup=build_main_keyboard(
            message.from_user is not None and is_admin(message.from_user.id, config)
        ),
    )


async def cleardeposit_handler(message: Message, config: Config) -> None:
    """Requests admin approval before deleting the user's saved deposit."""
    if message.from_user is None:
        await message.answer("Не удалось определить пользователя.")
        return

    user_id = message.from_user.id
    is_user_admin = is_admin(user_id, config)

    deposits = get_user_deposits(user_id, config)
    if not deposits:
        await message.answer(
            "У вас нет сохраненной суммы для удаления.",
            reply_markup=build_main_keyboard(is_user_admin),
        )
        return

    if has_pending_clear_request(user_id, config):
        await message.answer(
            "Запрос на удаление уже отправлен администратору.",
            reply_markup=build_main_keyboard(False),
        )
        return

    await message.answer(
        "🗑️ Выберите депозит, который хотите удалить:",
        reply_markup=build_clear_deposit_selection_keyboard(user_id, config),
    )


async def clear_deposit_selection_callback_handler(
    callback: CallbackQuery,
    config: Config,
) -> None:
    """Handles user selection of a specific deposit for deletion."""
    if callback.data is None:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    user_id = callback.from_user.id
    _, _, deposit_id = callback.data.partition(":")
    deposit = get_user_deposit_by_id(user_id, deposit_id, config)
    if deposit is None:
        await callback.answer("Депозит не найден.", show_alert=True)
        if callback.message is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        return

    if has_pending_clear_request(user_id, config):
        await callback.answer("Запрос на удаление уже отправлен администратору.", show_alert=True)
        if callback.message is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        return

    if is_admin(user_id, config):
        delete_user_deposit_by_id(user_id, deposit_id, config)
        delete_pending_clear_request(user_id, config)
        await callback.answer("✅ Депозит удален.")
        if callback.message is not None:
            await callback.message.edit_text(
                f"✅ Депозит #{deposit_id} удален. ✅"
            )
        return

    save_pending_clear_request(user_id, deposit_id, config)
    admin_text = (
        "Пользователь запросил удаление депозита.\n"
        f"User ID: {user_id}\n"
        f"Депозит ID: {deposit_id}\n"
        f"Сумма: {normalize_number(Decimal(str(deposit['amount'])))}"
    )
    if callback.from_user.username:
        admin_text += f"\nUsername: @{callback.from_user.username}"

    try:
        await callback.bot.send_message(
            chat_id=config.admin_id,
            text=admin_text,
            reply_markup=build_clear_request_keyboard(user_id, deposit_id),
        )
    except Exception:
        delete_pending_clear_request(user_id, config)
        await callback.answer("Не удалось отправить запрос администратору.", show_alert=True)
        return

    await callback.answer("📩 Запрос отправлен администратору.")
    if callback.message is not None:
        await callback.message.edit_text(
            f"📩 Запрос на удаление депозита #{deposit_id} отправлен администратору. 📩"
        )


async def clear_request_callback_handler(
    callback: CallbackQuery,
    config: Config,
) -> None:
    """Handles admin approval or rejection of deposit deletion requests."""
    if callback.from_user.id != config.admin_id:
        await callback.answer("Доступ запрещен.", show_alert=True)
        return

    if callback.data is None:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    parts = callback.data.split(":")
    if len(parts) < 3:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    action = parts[0]
    raw_user_id = parts[1]
    deposit_id = parts[2]
    try:
        user_id = int(raw_user_id)
    except ValueError:
        await callback.answer("Некорректный user_id.", show_alert=True)
        return

    pending_request = get_pending_clear_request(user_id, config)
    if pending_request is None:
        await callback.answer("Запрос уже обработан.")
        if callback.message is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        return

    pending_deposit_id = str(pending_request.get("deposit_id", ""))
    if pending_deposit_id and pending_deposit_id != deposit_id:
        await callback.answer("Запрос уже обработан.", show_alert=True)
        if callback.message is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        return

    if action == "approve_clear":
        deposit = get_user_deposit_by_id(user_id, deposit_id, config)
        if deposit is None:
            delete_pending_clear_request(user_id, config)
            await callback.answer("Депозит уже удален.", show_alert=True)
            if callback.message is not None:
                await callback.message.edit_reply_markup(reply_markup=None)
            return
        delete_user_deposit_by_id(user_id, deposit_id, config)
        delete_pending_clear_request(user_id, config)
        await callback.answer("✅ Удаление подтверждено.")
        if callback.message is not None:
            await callback.message.edit_text(
                callback.message.text + "\n\nСтатус: удаление одобрено."
            )
        try:
            await callback.bot.send_message(
                chat_id=user_id,
                text=f"✅ Администратор одобрил удаление депозита #{deposit_id}. Ваш депозит удален. ✅",
                reply_markup=build_main_keyboard(False),
            )
        except Exception:
            pass
        return

    if action == "reject_clear":
        delete_pending_clear_request(user_id, config)
        await callback.answer("❌ Запрос отклонен.")
        if callback.message is not None:
            await callback.message.edit_text(
                callback.message.text + "\n\nСтатус: удаление отклонено."
            )
        try:
            await callback.bot.send_message(
                chat_id=user_id,
                text=f"ℹ️ Администратор отклонил удаление депозита #{deposit_id}. Ваш депозит сохранен. ℹ️",
                reply_markup=build_main_keyboard(False),
            )
        except Exception:
            pass
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


async def deposit_request_callback_handler(
    callback: CallbackQuery,
    state: FSMContext,
    config: Config,
) -> None:
    """Handles admin approval or rejection of deposit save requests."""
    if callback.from_user.id != config.admin_id:
        await callback.answer("Доступ запрещен.", show_alert=True)
        return

    if callback.data is None:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    action, _, raw_user_id = callback.data.partition(":")
    try:
        user_id = int(raw_user_id)
    except ValueError:
        await callback.answer("Некорректный user_id.", show_alert=True)
        return

    request_data = get_pending_deposit_request(user_id, config)
    if request_data is None:
        await callback.answer("Запрос уже обработан.")
        if callback.message is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        return

    if action == "edit_fixed_rate":
        if request_data.get("type") != "fixed":
            await callback.answer("Изменение ставки доступно только для фиксированного депозита.", show_alert=True)
            return
        await state.update_data(edit_fixed_rate_user_id=str(user_id))
        await state.set_state(EditFixedRateOfferState.waiting_for_percent)
        await callback.answer("Введите новую ставку для пользователя.")
        if callback.message is not None:
            await callback.message.answer(
            f"Введите новую фиксированную ставку для User ID {user_id}.",
            reply_markup=build_main_keyboard(True),
            )
        return

    if action == "approve_deposit":
        if get_pending_fixed_rate_offer(user_id, config) is not None:
            await callback.answer(
                "Ожидается ответ пользователя по предложенной новой ставке.",
                show_alert=True,
            )
            return
        amount = Decimal(request_data["amount"])
        note_date = parse_start_datetime(request_data["note_date"], config)
        approved_at = get_now(config)
        approved_deposit = dict(request_data)
        approved_deposit["start_date"] = approved_at.isoformat(timespec="minutes")
        approved_deposit["note_date"] = note_date.isoformat(timespec="minutes")
        save_user_deposit(user_id, approved_deposit, config)
        update_deposit_request_history_status(
            str(request_data.get("request_id", "")),
            "approved",
            config,
            processed_at=approved_at,
        )
        delete_pending_deposit_request(user_id, config)
        delete_pending_fixed_rate_offer(user_id, config)
        await callback.answer("✅ Депозит подтвержден.")
        if callback.message is not None:
            await callback.message.edit_text(
                callback.message.text + "\n\nСтатус: депозит одобрен."
            )
        deposit_type = "Фиксированная" if request_data.get("type") == "fixed" else "Гибкая"
        extra_lines = []
        if request_data.get("type") == "fixed":
            extra_lines.append(f"Ставка: {normalize_number(Decimal(request_data['fixed_percent']))}%")
            extra_lines.append(
                f"Срок: {request_data.get('fixed_days', 0)} дн. {request_data.get('fixed_hours', 0)} ч."
            )
            extra_lines.append(f"Монета: {get_deposit_coin(request_data)}")
        extra_text = f"{chr(10).join(extra_lines)}\n" if extra_lines else ""
        try:
            await callback.bot.send_message(
                chat_id=user_id,
                text=(
                    "✅ Администратор одобрил депозит.\n"
                    f"Тип: {deposit_type}\n"
                    f"Сумма: {normalize_number(amount)}\n"
                    f"{extra_text}"
                    f"Дата заметки: {note_date.strftime('%Y-%m-%d %H:%M')}\n"
                    f"Старт расчета: {approved_at.strftime('%Y-%m-%d %H:%M')}"
                ),
                reply_markup=build_main_keyboard(False),
            )
        except Exception:
            pass
        return

    if action == "reject_deposit":
        rejected_at = get_now(config)
        update_deposit_request_history_status(
            str(request_data.get("request_id", "")),
            "rejected",
            config,
            processed_at=rejected_at,
        )
        delete_pending_deposit_request(user_id, config)
        delete_pending_fixed_rate_offer(user_id, config)
        await callback.answer("❌ Запрос отклонен.")
        if callback.message is not None:
            await callback.message.edit_text(
                callback.message.text + "\n\nСтатус: депозит отклонен."
            )
        try:
            await callback.bot.send_message(
                chat_id=user_id,
                text="❌ Администратор отклонил сохранение депозита.",
                reply_markup=build_main_keyboard(False),
            )
        except Exception:
            pass
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


async def request_extra_attempt_callback_handler(
    callback: CallbackQuery,
    config: Config,
) -> None:
    """Handles a user's request to ask admin for one extra percent change attempt."""
    user_id = callback.from_user.id
    if can_change_user_percent_today(user_id, config):
        await callback.answer("У вас еще есть доступные попытки.", show_alert=True)
        return

    if has_pending_extra_attempt_request(user_id, config):
        await callback.answer("Запрос уже отправлен администратору.", show_alert=True)
        return

    save_pending_extra_attempt_request(user_id, config)
    admin_text = (
        "Пользователь запросил дополнительные попытки изменения процента.\n"
        f"User ID: {user_id}"
    )
    if callback.from_user.username:
        admin_text += f"\nUsername: @{callback.from_user.username}"
    admin_text += "\nВыберите, сколько попыток выдать кнопкой ниже."

    try:
        await callback.bot.send_message(
            chat_id=config.admin_id,
            text=admin_text,
            reply_markup=build_admin_extra_attempt_keyboard(user_id),
        )
    except Exception:
        delete_pending_extra_attempt_request(user_id, config)
        await callback.answer("Не удалось отправить запрос администратору.", show_alert=True)
        return

    await callback.answer("📩 Запрос отправлен администратору.")
    if callback.message is not None:
        await callback.message.edit_reply_markup(reply_markup=None)


async def edit_fixed_rate_offer_state_handler(
    message: Message,
    state: FSMContext,
    config: Config,
) -> None:
    """Receives a new proposed fixed rate from admin and sends it to the user."""
    data = await state.get_data()
    raw_user_id = data.get("edit_fixed_rate_user_id")
    if raw_user_id is None:
        await state.clear()
        await state.set_state(EditFixedRateOfferState.waiting_for_percent)
        await message.answer(
            "❌ Диалог был прерван.\n"
            "🛠️ Введите новую фиксированную ставку для пользователя числом.",
            reply_markup=build_main_keyboard(True),
        )
        return

    try:
        user_id = int(str(raw_user_id))
        new_fixed_percent = validate_percent_cap(
            parse_positive_or_zero_decimal(message.text or "", "fixed_percent"),
            "fixed_percent",
        )
    except (ValueError, TypeError):
        await state.set_state(EditFixedRateOfferState.waiting_for_percent)
        await message.answer(
            "❌ Неверная ставка.\n"
            "🛠️ Введите новую фиксированную ставку числом.",
            reply_markup=build_main_keyboard(True),
        )
        return

    request_data = get_pending_deposit_request(user_id, config)
    if request_data is None or request_data.get("type") != "fixed":
        await state.set_state(EditFixedRateOfferState.waiting_for_percent)
        await message.answer(
            "❌ Фиксированная заявка для этого пользователя не найдена.\n"
            "🛠️ Введите другой User ID через заявку или попробуйте позже.",
            reply_markup=build_main_keyboard(True),
        )
        return

    save_pending_fixed_rate_offer(user_id, new_fixed_percent, config)
    await state.clear()
    try:
        await message.bot.send_message(
            chat_id=user_id,
            text=(
                "📩 Администратор предлагает изменить ставку по вашему фиксированному депозиту.\n"
                f"Новая ставка: {normalize_number(new_fixed_percent)}%\n"
                "Примите или отклоните это изменение."
            ),
            reply_markup=build_fixed_rate_offer_keyboard(user_id),
        )
    except Exception:
        delete_pending_fixed_rate_offer(user_id, config)
        await message.answer(
            "Не удалось отправить предложение пользователю.",
            reply_markup=build_main_keyboard(True),
        )
        return

    await message.answer(
        f"📩 Предложение новой ставки {normalize_number(new_fixed_percent)}% отправлено пользователю {user_id}.",
        reply_markup=build_main_keyboard(True),
    )


async def fixed_rate_offer_callback_handler(
    callback: CallbackQuery,
    config: Config,
) -> None:
    """Handles user accept/reject for a proposed fixed rate."""
    if callback.data is None:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    action, _, raw_user_id = callback.data.partition(":")
    try:
        user_id = int(raw_user_id)
    except ValueError:
        await callback.answer("Некорректный user_id.", show_alert=True)
        return

    if callback.from_user.id != user_id:
        await callback.answer("Это предложение адресовано не вам.", show_alert=True)
        return

    pending_offer = get_pending_fixed_rate_offer(user_id, config)
    request_data = get_pending_deposit_request(user_id, config)
    if pending_offer is None or request_data is None or request_data.get("type") != "fixed":
        await callback.answer("Предложение уже неактуально.", show_alert=True)
        if callback.message is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        return

    new_fixed_percent = Decimal(str(pending_offer["fixed_percent"]))

    if action == "accept_fixed_rate":
        request_data["fixed_percent"] = str(new_fixed_percent)
        save_pending_deposit_request(user_id, request_data, config)
        delete_pending_fixed_rate_offer(user_id, config)
        await callback.answer("✅ Новая ставка принята.")
        await append_callback_status(callback, "Статус: пользователь согласился.")
        try:
            await callback.bot.send_message(
                chat_id=config.admin_id,
                text=(
                    "✅ Пользователь согласился на новую ставку по фиксированному депозиту.\n"
                    f"User ID: {user_id}\n"
                    f"Новая ставка: {normalize_number(new_fixed_percent)}%"
                ),
                reply_markup=build_main_keyboard(True),
            )
        except Exception:
            pass
        return

    if action == "reject_fixed_rate":
        delete_pending_fixed_rate_offer(user_id, config)
        await callback.answer("❌ Ставка отклонена.")
        await append_callback_status(callback, "Статус: пользователь отказался.")
        try:
            await callback.bot.send_message(
                chat_id=config.admin_id,
                text=(
                    "❌ Пользователь отказался от новой ставки по фиксированному депозиту.\n"
                    f"User ID: {user_id}"
                ),
                reply_markup=build_main_keyboard(True),
            )
        except Exception:
            pass
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


async def admin_extra_attempt_callback_handler(
    callback: CallbackQuery,
    config: Config,
) -> None:
    """Handles admin approval or rejection of extra percent change attempts."""
    if callback.from_user.id != config.admin_id:
        await callback.answer("Доступ запрещен.", show_alert=True)
        return

    if callback.data is None:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    parts = callback.data.split(":")
    if len(parts) < 3:
        await callback.answer("Некорректный запрос.", show_alert=True)
        return

    action = parts[0]
    raw_user_id = parts[1]
    raw_attempts = parts[2]
    try:
        user_id = int(raw_user_id)
        attempts = int(raw_attempts)
    except ValueError:
        await callback.answer("Некорректный user_id.", show_alert=True)
        return

    if not has_pending_extra_attempt_request(user_id, config):
        await callback.answer("Запрос уже обработан.")
        if callback.message is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        return

    if action == "approve_extra_attempt":
        if attempts < 1 or attempts > 9:
            await callback.answer("Некорректное количество попыток.", show_alert=True)
            return
        left_after_grant = grant_user_extra_percent_attempts(user_id, attempts, config)
        delete_pending_extra_attempt_request(user_id, config)
        await callback.answer("✅ Дополнительные попытки выданы.")
        if callback.message is not None:
            await callback.message.edit_text(
                callback.message.text + f"\n\nСтатус: выдано попыток: {attempts}."
            )
        try:
            await callback.bot.send_message(
                chat_id=user_id,
                text=(
                    "✅ Администратор одобрил дополнительные попытки изменения процента.\n"
                    f"Добавлено попыток: {attempts}\n"
                    f"Доступно попыток на сегодня: {left_after_grant} ✅"
                ),
                reply_markup=build_main_keyboard(False),
            )
        except Exception:
            pass
        return

    if action == "reject_extra_attempt":
        delete_pending_extra_attempt_request(user_id, config)
        await callback.answer("❌ Запрос отклонен.")
        if callback.message is not None:
            await callback.message.edit_text(
                callback.message.text + "\n\nСтатус: дополнительная попытка отклонена."
            )
        try:
            await callback.bot.send_message(
                chat_id=user_id,
                text="❌ Администратор отклонил запрос на дополнительную попытку.",
                reply_markup=build_main_keyboard(False),
            )
        except Exception:
            pass
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


async def change_percent_state_handler(
    message: Message,
    state: FSMContext,
    config: Config,
) -> None:
    """Receives a new percent while admin is in change state."""
    if message.from_user is None or not is_admin(message.from_user.id, config):
        await state.clear()
        await message.answer("Доступ запрещен. Изменять процент может только администратор.")
        return

    await update_percent(message, state, message.text or "", config)


async def text_amount_handler(message: Message, config: Config) -> None:
    """Rejects free-form text outside explicit commands and dialogs."""
    is_user_admin = message.from_user is not None and is_admin(message.from_user.id, config)
    await message.answer(
        "Некорректный ввод.\n"
        'Используйте кнопки бота. Например, чтобы внести сумму, нажмите "Сохранить депозит".',
        reply_markup=build_main_keyboard(is_user_admin),
    )


async def text_button_handler(message: Message, state: FSMContext, config: Config) -> None:
    """Handles presses on the human-readable reply keyboard buttons."""
    text = (message.text or "").strip()

    if text == BTN_START:
        await start_handler(message, config)
        return

    if text == BTN_MY_PERCENT:
        await mypercent_handler(message, state, CommandObject(prefix="/", command="mypercent"), config)
        return

    if text == BTN_DEPOSIT:
        await deposit_handler(message, state, CommandObject(prefix="/", command="deposit"), config)
        return

    if text == BTN_PERCENT_HISTORY:
        await percent_history_handler(message, state, config)
        return

    if text == BTN_EDIT_CREDIT:
        await edit_credit_handler(message, state, CommandObject(prefix="/", command="editcredit"), config)
        return

    if text == BTN_CREDITS:
        await credits_handler(message, config)
        return

    if text == BTN_DEPOSIT_REQUESTS:
        await deposit_requests_handler(message, config)
        return

    if text == BTN_DEPOSIT_REQUEST_HISTORY:
        await deposit_request_history_handler(message, config)
        return

    if text == BTN_STATUS:
        await status_handler(message, config)
        return

    if text == BTN_CLEAR_DEPOSIT:
        await cleardeposit_handler(message, config)
        return

    if text == BTN_CHANGE:
        await change_handler(message, state, CommandObject(prefix="/", command="change"), config)
        return

    if text == BTN_LIMIT:
        await limit_handler(message, state, CommandObject(prefix="/", command="limit"), config)
        return


def register_handlers(dispatcher: Dispatcher, config: Config) -> None:
    """Registers all bot handlers."""
    async def start_wrapper(message: Message, state: FSMContext) -> None:
        if await restart_active_dialog_for_new_request(message, state, config):
            return
        await start_handler(message, config)

    async def change_wrapper(
        message: Message,
        state: FSMContext,
        command: CommandObject,
    ) -> None:
        if await restart_active_dialog_for_new_request(message, state, config):
            return
        await change_handler(message, state, command, config)

    async def limit_wrapper(
        message: Message,
        state: FSMContext,
        command: CommandObject,
    ) -> None:
        if await restart_active_dialog_for_new_request(message, state, config):
            return
        await limit_handler(message, state, command, config)

    async def mypercent_wrapper(
        message: Message,
        state: FSMContext,
        command: CommandObject,
    ) -> None:
        if await restart_active_dialog_for_new_request(message, state, config):
            return
        await mypercent_handler(message, state, command, config)

    async def percent_history_wrapper(message: Message, state: FSMContext) -> None:
        if await restart_active_dialog_for_new_request(message, state, config):
            return
        await percent_history_handler(message, state, config)

    async def deposit_wrapper(
        message: Message,
        state: FSMContext,
        command: CommandObject,
    ) -> None:
        if await restart_active_dialog_for_new_request(message, state, config):
            return
        await deposit_handler(message, state, command, config)

    async def edit_credit_wrapper(
        message: Message,
        state: FSMContext,
        command: CommandObject,
    ) -> None:
        if await restart_active_dialog_for_new_request(message, state, config):
            return
        await edit_credit_handler(message, state, command, config)

    async def status_wrapper(message: Message, state: FSMContext) -> None:
        if await restart_active_dialog_for_new_request(message, state, config):
            return
        await status_handler(message, config)

    async def credits_wrapper(message: Message, state: FSMContext) -> None:
        if await restart_active_dialog_for_new_request(message, state, config):
            return
        await credits_handler(message, config)

    async def deposit_requests_wrapper(message: Message, state: FSMContext) -> None:
        if await restart_active_dialog_for_new_request(message, state, config):
            return
        await deposit_requests_handler(message, config)

    async def deposit_request_history_wrapper(message: Message, state: FSMContext) -> None:
        if await restart_active_dialog_for_new_request(message, state, config):
            return
        await deposit_request_history_handler(message, config)

    async def cleardeposit_wrapper(message: Message, state: FSMContext) -> None:
        if await restart_active_dialog_for_new_request(message, state, config):
            return
        await cleardeposit_handler(message, config)

    async def clear_request_callback_wrapper(callback: CallbackQuery) -> None:
        await clear_request_callback_handler(callback, config)

    async def clear_deposit_selection_callback_wrapper(callback: CallbackQuery) -> None:
        await clear_deposit_selection_callback_handler(callback, config)

    async def deposit_request_callback_wrapper(callback: CallbackQuery, state: FSMContext) -> None:
        await deposit_request_callback_handler(callback, state, config)

    async def edit_credit_callback_wrapper(callback: CallbackQuery, state: FSMContext) -> None:
        await edit_credit_callback_handler(callback, state, config)

    async def deposit_type_callback_wrapper(callback: CallbackQuery, state: FSMContext) -> None:
        await deposit_type_callback_handler(callback, state, config)

    async def percent_history_callback_wrapper(callback: CallbackQuery, state: FSMContext) -> None:
        await percent_history_callback_handler(callback, state, config)

    async def fixed_rate_offer_callback_wrapper(callback: CallbackQuery) -> None:
        await fixed_rate_offer_callback_handler(callback, config)

    async def request_extra_attempt_callback_wrapper(callback: CallbackQuery) -> None:
        await request_extra_attempt_callback_handler(callback, config)

    async def admin_extra_attempt_callback_wrapper(callback: CallbackQuery) -> None:
        await admin_extra_attempt_callback_handler(callback, config)

    async def change_state_wrapper(message: Message, state: FSMContext) -> None:
        await change_percent_state_handler(message, state, config)

    async def limit_state_wrapper(message: Message, state: FSMContext) -> None:
        await change_limit_state_handler(message, state, config)

    async def user_percent_state_wrapper(message: Message, state: FSMContext) -> None:
        await change_user_percent_state_handler(message, state, config)

    async def deposit_amount_wrapper(message: Message, state: FSMContext) -> None:
        await deposit_amount_state_handler(message, state, config)

    async def deposit_amount_invalid_wrapper(message: Message, state: FSMContext) -> None:
        await deposit_amount_invalid_state_handler(message, state, config)

    async def fixed_days_wrapper(message: Message, state: FSMContext) -> None:
        await fixed_days_state_handler(message, state, config)

    async def fixed_hours_wrapper(message: Message, state: FSMContext) -> None:
        await fixed_hours_state_handler(message, state, config)

    async def fixed_percent_wrapper(message: Message, state: FSMContext) -> None:
        await fixed_percent_state_handler(message, state, config)

    async def percent_history_days_wrapper(message: Message, state: FSMContext) -> None:
        await percent_history_days_state_handler(message, state, config)

    async def fixed_coin_wrapper(message: Message, state: FSMContext) -> None:
        await fixed_coin_state_handler(message, state, config)

    async def edit_fixed_rate_offer_wrapper(message: Message, state: FSMContext) -> None:
        await edit_fixed_rate_offer_state_handler(message, state, config)

    async def edit_credit_user_id_wrapper(message: Message, state: FSMContext) -> None:
        await edit_credit_user_id_state_handler(message, state)

    async def edit_credit_amount_wrapper(message: Message, state: FSMContext) -> None:
        await edit_credit_amount_state_handler(message, state, config)

    async def text_wrapper(message: Message) -> None:
        await text_amount_handler(message, config)

    async def text_button_wrapper(message: Message, state: FSMContext) -> None:
        if await restart_active_dialog_for_new_request(message, state, config):
            return
        await text_button_handler(message, state, config)

    dispatcher.message.register(
        start_wrapper,
        Command("start"),
    )
    dispatcher.message.register(
        change_wrapper,
        Command("change"),
    )
    dispatcher.message.register(
        limit_wrapper,
        Command("limit"),
    )
    dispatcher.message.register(
        mypercent_wrapper,
        Command("mypercent"),
    )
    dispatcher.message.register(
        percent_history_wrapper,
        Command("percenthistory"),
    )
    dispatcher.message.register(
        deposit_wrapper,
        Command("deposit"),
    )
    dispatcher.message.register(
        edit_credit_wrapper,
        Command("editcredit"),
    )
    dispatcher.message.register(
        status_wrapper,
        Command("status"),
    )
    dispatcher.message.register(
        credits_wrapper,
        Command("credits"),
    )
    dispatcher.message.register(
        deposit_requests_wrapper,
        Command("depositrequests"),
    )
    dispatcher.message.register(
        deposit_request_history_wrapper,
        Command("depositrequesthistory"),
    )
    dispatcher.message.register(
        cleardeposit_wrapper,
        Command("cleardeposit"),
    )
    dispatcher.callback_query.register(
        clear_deposit_selection_callback_wrapper,
        F.data.startswith("select_clear_deposit:"),
    )
    dispatcher.callback_query.register(
        clear_request_callback_wrapper,
        F.data.startswith("approve_clear:") | F.data.startswith("reject_clear:"),
    )
    dispatcher.callback_query.register(
        deposit_request_callback_wrapper,
        F.data.startswith("approve_deposit:")
        | F.data.startswith("reject_deposit:")
        | F.data.startswith("edit_fixed_rate:"),
    )
    dispatcher.callback_query.register(
        edit_credit_callback_wrapper,
        F.data.startswith("edit_credit_user:")
        | F.data.startswith("edit_credit_deposit:")
        | (F.data == "edit_credit_none"),
    )
    dispatcher.callback_query.register(
        deposit_type_callback_wrapper,
        F.data.startswith("deposit_type:"),
    )
    dispatcher.callback_query.register(
        percent_history_callback_wrapper,
        F.data.startswith("percent_history:"),
    )
    dispatcher.callback_query.register(
        fixed_rate_offer_callback_wrapper,
        F.data.startswith("accept_fixed_rate:") | F.data.startswith("reject_fixed_rate:"),
    )
    dispatcher.callback_query.register(
        request_extra_attempt_callback_wrapper,
        F.data == "request_extra_attempt",
    )
    dispatcher.callback_query.register(
        admin_extra_attempt_callback_wrapper,
        F.data.startswith("approve_extra_attempt:") | F.data.startswith("reject_extra_attempt:"),
    )
    dispatcher.message.register(
        change_state_wrapper,
        ChangePercentState.waiting_for_percent,
    )
    dispatcher.message.register(
        limit_state_wrapper,
        ChangeLimitState.waiting_for_limit,
    )
    dispatcher.message.register(
        user_percent_state_wrapper,
        ChangeUserPercentState.waiting_for_percent,
    )
    dispatcher.message.register(
        deposit_amount_wrapper,
        CreateDepositState.waiting_for_amount,
        F.text.regexp(r"^\s*[-+]?\d+(?:[.,]\d+)?\s*$"),
    )
    dispatcher.message.register(
        deposit_amount_invalid_wrapper,
        CreateDepositState.waiting_for_amount,
    )
    dispatcher.message.register(
        fixed_days_wrapper,
        CreateDepositState.waiting_for_fixed_days,
    )
    dispatcher.message.register(
        fixed_hours_wrapper,
        CreateDepositState.waiting_for_fixed_hours,
    )
    dispatcher.message.register(
        fixed_percent_wrapper,
        CreateDepositState.waiting_for_fixed_percent,
    )
    dispatcher.message.register(
        percent_history_days_wrapper,
        PercentHistoryState.waiting_for_days,
    )
    dispatcher.message.register(
        fixed_coin_wrapper,
        CreateDepositState.waiting_for_fixed_coin,
    )
    dispatcher.message.register(
        edit_fixed_rate_offer_wrapper,
        EditFixedRateOfferState.waiting_for_percent,
    )
    dispatcher.message.register(
        edit_credit_user_id_wrapper,
        EditCreditState.waiting_for_user_id,
    )
    dispatcher.message.register(
        edit_credit_amount_wrapper,
        EditCreditState.waiting_for_amount,
    )
    dispatcher.message.register(
        text_button_wrapper,
        F.text.in_(
            [
                BTN_MY_PERCENT,
                BTN_DEPOSIT,
                BTN_PERCENT_HISTORY,
                BTN_EDIT_CREDIT,
                BTN_CREDITS,
                BTN_DEPOSIT_REQUESTS,
                BTN_DEPOSIT_REQUEST_HISTORY,
                BTN_STATUS,
                BTN_CLEAR_DEPOSIT,
                BTN_START,
                BTN_CHANGE,
                BTN_LIMIT,
            ]
        ),
    )
    dispatcher.message.register(
        text_wrapper,
        F.text,
    )


async def main() -> None:
    """Starts the bot polling."""
    logging.basicConfig(level=logging.INFO)
    load_dotenv()

    config = load_config()
    ensure_data_file(config)
    load_data(config)

    bot = Bot(token=config.bot_token)
    dispatcher = Dispatcher(storage=MemoryStorage())
    single_request_middleware = SingleActiveRequestMiddleware()
    dispatcher.message.outer_middleware(single_request_middleware)
    dispatcher.callback_query.outer_middleware(single_request_middleware)
    register_handlers(dispatcher, config)

    await dispatcher.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
