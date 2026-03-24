import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot, Dispatcher, F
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
BTN_STATUS = "Показать накопление"
BTN_CLEAR_DEPOSIT = "Удалить депозит"
BTN_START = "Помощь"
BTN_CHANGE = "Базовый процент"
BTN_LIMIT = "Лимит повышения"
USER_PERCENT_CHANGE_LIMIT_PER_DAY = 5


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
    waiting_for_amount = State()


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


def parse_decimal(text: str, field_name: str) -> Decimal:
    """Parses decimal with support for comma as decimal separator."""
    try:
        value = Decimal(text.replace(",", ".").strip())
    except (InvalidOperation, AttributeError) as error:
        raise ValueError(f"{field_name} must be a valid number.") from error
    return value


def ensure_data_file(config: Config) -> None:
    """Creates the JSON storage file on first launch."""
    if DATA_FILE.exists():
        return

    save_data(
        {
            "annual_percent": str(config.default_annual_percent),
            "max_increase_percent": str(config.default_max_increase_percent),
            "user_percents": {},
            "user_percent_change_limits": {},
            "user_deposits": {},
            "pending_clear_requests": {},
            "pending_deposit_requests": {},
            "pending_extra_attempt_requests": {},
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
    max_increase_raw = str(
        data.get("max_increase_percent", config.default_max_increase_percent)
    )
    user_percents_raw = data.get("user_percents", {})
    user_percent_change_limits_raw = data.get("user_percent_change_limits", {})
    user_deposits_raw = data.get("user_deposits", {})
    pending_clear_requests_raw = data.get("pending_clear_requests", {})
    pending_deposit_requests_raw = data.get("pending_deposit_requests", {})
    pending_extra_attempt_requests_raw = data.get("pending_extra_attempt_requests", {})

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
            if not isinstance(deposit, dict):
                continue
            amount_raw = deposit.get("amount")
            start_date_raw = deposit.get("start_date")
            note_date_raw = deposit.get("note_date", start_date_raw)
            try:
                amount = parse_positive_decimal(str(amount_raw), "deposit_amount")
                start_date = parse_start_datetime(start_date_raw, config)
                note_date = parse_start_datetime(note_date_raw, config)
                repaired_user_deposits[str(int(user_id))] = {
                    "amount": str(amount),
                    "start_date": start_date.isoformat(timespec="minutes"),
                    "note_date": note_date.isoformat(timespec="minutes"),
                }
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
            if value is True:
                try:
                    repaired_pending_clear_requests[str(int(user_id))] = True
                except (ValueError, TypeError):
                    continue

    repaired_pending_deposit_requests = {}
    if isinstance(pending_deposit_requests_raw, dict):
        for user_id, request_data in pending_deposit_requests_raw.items():
            if not isinstance(request_data, dict):
                continue
            amount_raw = request_data.get("amount")
            start_date_raw = request_data.get("start_date")
            try:
                amount = parse_positive_decimal(str(amount_raw), "pending_deposit_amount")
                start_date = parse_start_datetime(start_date_raw, config)
                repaired_pending_deposit_requests[str(int(user_id))] = {
                    "amount": str(amount),
                    "start_date": start_date.isoformat(timespec="minutes"),
                }
            except (ValueError, TypeError):
                continue

    repaired_pending_extra_attempt_requests = {}
    if isinstance(pending_extra_attempt_requests_raw, dict):
        for user_id, value in pending_extra_attempt_requests_raw.items():
            if value is True:
                try:
                    repaired_pending_extra_attempt_requests[str(int(user_id))] = True
                except (ValueError, TypeError):
                    continue

    normalized_data = {
        "annual_percent": str(annual_percent),
        "max_increase_percent": str(max_increase_percent),
        "user_percents": repaired_user_percents,
        "user_percent_change_limits": repaired_user_percent_change_limits,
        "user_deposits": repaired_user_deposits,
        "pending_clear_requests": repaired_pending_clear_requests,
        "pending_deposit_requests": repaired_pending_deposit_requests,
        "pending_extra_attempt_requests": repaired_pending_extra_attempt_requests,
    }
    save_data(normalized_data)
    return normalized_data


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


def grant_user_extra_percent_attempt(user_id: int, config: Config) -> int:
    """Grants one extra percent change attempt for today and returns remaining changes."""
    today, count, bonus = get_user_percent_change_info(user_id, config)
    new_bonus = bonus + 1
    save_user_percent_change_info(user_id, today, count, new_bonus, config)
    return max(USER_PERCENT_CHANGE_LIMIT_PER_DAY + new_bonus - count, 0)


def has_pending_extra_attempt_request(user_id: int, config: Config) -> bool:
    """Checks whether the user already has a pending request for extra attempts."""
    data = load_data(config)
    return data["pending_extra_attempt_requests"].get(str(user_id)) is True


def save_pending_extra_attempt_request(user_id: int, config: Config) -> None:
    """Stores a pending request for an extra percent change attempt."""
    data = load_data(config)
    data["pending_extra_attempt_requests"][str(user_id)] = True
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
    """Returns the user's saved deposit if it exists."""
    data = load_data(config)
    return data["user_deposits"].get(str(user_id))


def save_user_deposit(
    user_id: int,
    amount: Decimal,
    start_date: datetime,
    note_date: datetime,
    config: Config,
) -> None:
    """Stores the user's deposit amount, approval start time and note date."""
    data = load_data(config)
    data["user_deposits"][str(user_id)] = {
        "amount": str(amount),
        "start_date": start_date.isoformat(timespec="minutes"),
        "note_date": note_date.isoformat(timespec="minutes"),
    }
    save_data(data)


def delete_user_deposit(user_id: int, config: Config) -> None:
    """Deletes the user's saved deposit."""
    data = load_data(config)
    data["user_deposits"].pop(str(user_id), None)
    save_data(data)


def has_pending_clear_request(user_id: int, config: Config) -> bool:
    """Checks whether the user already has a pending clear request."""
    data = load_data(config)
    return data["pending_clear_requests"].get(str(user_id)) is True


def save_pending_clear_request(user_id: int, config: Config) -> None:
    """Stores a pending clear request for the user."""
    data = load_data(config)
    data["pending_clear_requests"][str(user_id)] = True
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


def save_pending_deposit_request(
    user_id: int,
    amount: Decimal,
    start_date: datetime,
    config: Config,
) -> None:
    """Stores a pending deposit request for the user."""
    data = load_data(config)
    data["pending_deposit_requests"][str(user_id)] = {
        "amount": str(amount),
        "start_date": start_date.isoformat(timespec="minutes"),
    }
    save_data(data)


def delete_pending_deposit_request(user_id: int, config: Config) -> None:
    """Deletes the user's pending deposit request."""
    data = load_data(config)
    data["pending_deposit_requests"].pop(str(user_id), None)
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
    keyboard = [
        [KeyboardButton(text=BTN_MY_PERCENT), KeyboardButton(text=BTN_DEPOSIT)],
        [KeyboardButton(text=BTN_STATUS), KeyboardButton(text=BTN_CLEAR_DEPOSIT)],
        [KeyboardButton(text=BTN_START)],
    ]

    if is_user_admin:
        keyboard.insert(2, [KeyboardButton(text=BTN_CHANGE), KeyboardButton(text=BTN_LIMIT)])

    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True,
        input_field_placeholder="Выберите кнопку или введите число",
    )


def build_clear_request_keyboard(user_id: int) -> InlineKeyboardMarkup:
    """Builds admin approval buttons for deposit deletion."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Одобрить удаление",
                    callback_data=f"approve_clear:{user_id}",
                ),
                InlineKeyboardButton(
                    text="Отклонить",
                    callback_data=f"reject_clear:{user_id}",
                ),
            ]
        ]
    )


def build_deposit_request_keyboard(user_id: int) -> InlineKeyboardMarkup:
    """Builds admin approval buttons for deposit save requests."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Одобрить депозит",
                    callback_data=f"approve_deposit:{user_id}",
                ),
                InlineKeyboardButton(
                    text="Отклонить",
                    callback_data=f"reject_deposit:{user_id}",
                ),
            ]
        ]
    )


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
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Дать +1 попытку",
                    callback_data=f"approve_extra_attempt:{user_id}",
                ),
                InlineKeyboardButton(
                    text="Отклонить",
                    callback_data=f"reject_extra_attempt:{user_id}",
                ),
            ]
        ]
    )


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
    if is_user_admin:
        admin_only_text = (
            f"\nЛимит повышения: +{normalize_number(current_limit)}%\n"
            f"Допустимый диапазон для пользователя: 0.0000% - {normalize_number(max_user_percent)}%"
        )

    await message.answer(
        "Я считаю доход по сумме банка в час по годовому проценту.\n\n"
        "Формула:\n"
        "доход в час = сумма * (годовой процент / 100) / 365 / 24\n\n"
        "Что можно делать:\n"
        "- кнопка Сохранить депозит или команда /deposit сохраняет вашу сумму, а дату/время бот поставит сам\n"
        "- команда /status показывает, сколько уже накопилось на текущий момент\n"
        "- команда /cleardeposit удаляет сохраненную сумму\n"
        "- команда /mypercent задает ваш личный процент для расчета\n"
        "- команда /change доступна только администратору и меняет базовый годовой процент\n"
        "- команда /limit доступна только администратору и меняет лимит повышения\n\n"
        f"Базовый годовой процент: {normalize_number(current_base_percent)}%\n"
        f"Ваш текущий процент: {normalize_number(current_user_percent)}%\n"
        f"{admin_only_text}\n"
        f"Часовой пояс расчета: {config.timezone}",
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
    await message.answer(
        "Введите новый годовой процент числом.\n"
        "Пример: 24 или 24.5",
        reply_markup=build_main_keyboard(True),
    )


async def update_percent(
    message: Message,
    state: FSMContext,
    raw_percent: str,
    config: Config,
) -> None:
    """Validates and saves a new base annual percent."""
    try:
        new_percent = parse_positive_or_zero_decimal(raw_percent, "percent")
    except ValueError:
        await message.answer(
            "Неверный процент. Введите число больше или равное 0.\n"
            "Пример: 24 или 24.5",
            reply_markup=build_main_keyboard(True),
        )
        return

    save_annual_percent(new_percent, config)
    await state.clear()
    await message.answer(
        f"Базовый годовой процент обновлен: {normalize_number(new_percent)}%",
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
    await message.answer(
        "Введите, на сколько процентов пользователь может повысить ставку.\n"
        "Пример: 5 или 5.5",
        reply_markup=build_main_keyboard(True),
    )


async def update_limit(
    message: Message,
    state: FSMContext,
    raw_limit: str,
    config: Config,
) -> None:
    """Validates and saves max increase allowed for users."""
    try:
        new_limit = parse_positive_or_zero_decimal(raw_limit, "limit")
    except ValueError:
        await message.answer(
            "Неверный лимит. Введите число больше или равное 0.\n"
            "Пример: 5 или 5.5",
            reply_markup=build_main_keyboard(True),
        )
        return

    save_max_increase_percent(new_limit, config)
    await state.clear()
    max_allowed_percent = load_annual_percent(config) + new_limit
    await message.answer(
        "Лимит повышения обновлен.\n"
        f"Пользователь может выбрать процент от 0.0000% до {normalize_number(max_allowed_percent)}%",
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

    await state.set_state(ChangeUserPercentState.waiting_for_percent)
    await message.answer(
        "Введите ваш годовой процент.\n"
        f"{range_text}"
        f"Изменений на сегодня осталось: {changes_left}/{USER_PERCENT_CHANGE_LIMIT_PER_DAY}",
        reply_markup=build_main_keyboard(
            is_user_admin
        ),
    )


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
            "Лимит изменений личного процента на сегодня исчерпан.\n"
            f"Можно менять не более {USER_PERCENT_CHANGE_LIMIT_PER_DAY} раз в день.",
            reply_markup=build_extra_attempt_request_keyboard(),
        )
        await message.answer(
            "Если нужна еще одна попытка сегодня, отправьте запрос администратору кнопкой выше.",
            reply_markup=build_main_keyboard(
                message.from_user is not None and is_admin(message.from_user.id, config)
            ),
        )
        return

    try:
        new_percent = parse_positive_or_zero_decimal(raw_percent, "user_percent")
    except ValueError:
        await message.answer(
            "Неверный процент. Введите число больше или равное 0.",
            reply_markup=build_main_keyboard(
                message.from_user is not None and is_admin(message.from_user.id, config)
            ),
        )
        return

    min_percent, max_percent = get_user_percent_limits(config)
    if new_percent < min_percent or new_percent > max_percent:
        await message.answer(
            "Процент вне допустимого диапазона.\n"
            f"Можно установить от {normalize_number(min_percent)}% до {normalize_number(max_percent)}%",
            reply_markup=build_main_keyboard(
                message.from_user is not None and is_admin(message.from_user.id, config)
            ),
        )
        return

    save_user_percent(message.from_user.id, new_percent, config)
    changes_left = register_user_percent_change(message.from_user.id, config)
    await state.clear()
    await message.answer(
        f"Ваш личный процент сохранен: {normalize_number(new_percent)}%\n"
        f"Осталось изменений на сегодня: {changes_left}/{USER_PERCENT_CHANGE_LIMIT_PER_DAY}",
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
    """Handles /deposit via arguments or a short dialog."""
    if command.args:
        parts = command.args.split()
        if len(parts) != 1:
            await message.answer(
                "Неверный формат.\nИспользуйте: /deposit сумма"
            )
            return

        await save_deposit_from_values(message, state, parts[0], config)
        return

    await state.set_state(CreateDepositState.waiting_for_amount)
    await message.answer(
        "Введите сумму, которую вы отдали.\nПример: 100000",
        reply_markup=build_main_keyboard(
            message.from_user is not None and is_admin(message.from_user.id, config)
        ),
    )


async def save_deposit_from_values(
    message: Message,
    state: FSMContext,
    raw_amount: str,
    config: Config,
) -> None:
    """Validates and saves a deposit."""
    if message.from_user is None:
        await message.answer("Не удалось определить пользователя.")
        return

    try:
        amount = parse_positive_decimal(raw_amount, "deposit_amount")
    except ValueError:
        await message.answer("Неверная сумма. Введите положительное число.")
        return

    note_date = get_now(config)

    user_id = message.from_user.id
    is_user_admin = is_admin(user_id, config)

    if is_user_admin:
        approved_at = get_now(config)
        save_user_deposit(user_id, amount, approved_at, note_date, config)
        delete_pending_deposit_request(user_id, config)
        await state.clear()
        await message.answer(
            "Сумма сохранена.\n"
            f"Сумма банка: {normalize_number(amount)}\n"
            f"Дата заметки: {note_date.strftime('%Y-%m-%d %H:%M')}\n"
            f"Старт расчета: {approved_at.strftime('%Y-%m-%d %H:%M')}",
            reply_markup=build_main_keyboard(True),
        )
        return

    save_pending_deposit_request(user_id, amount, note_date, config)
    admin_text = (
        "Пользователь запросил сохранение депозита.\n"
        f"User ID: {user_id}"
    )
    if message.from_user.username:
        admin_text += f"\nUsername: @{message.from_user.username}"
    admin_text += (
        f"\nСумма: {normalize_number(amount)}"
        f"\nДата заметки: {note_date.strftime('%Y-%m-%d %H:%M')}"
    )

    try:
        await message.bot.send_message(
            chat_id=config.admin_id,
            text=admin_text,
            reply_markup=build_deposit_request_keyboard(user_id),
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
        "Запрос на сохранение депозита отправлен администратору. "
        "Депозит появится в боте только после подтверждения.",
        reply_markup=build_main_keyboard(False),
    )


async def deposit_amount_state_handler(
    message: Message,
    state: FSMContext,
    config: Config,
) -> None:
    """Stores deposit amount during dialog."""
    try:
        amount = parse_positive_decimal(message.text or "", "deposit_amount")
    except ValueError:
        await message.answer(
            "Неверная сумма. Введите положительное число, например: 100000"
        )
        return

    await state.update_data(deposit_amount=str(amount))
    await save_deposit_from_values(message, state, str(amount), config)


async def deposit_amount_invalid_state_handler(message: Message) -> None:
    """Explains that only a numeric amount is expected during deposit creation."""
    await message.answer(
        "Сейчас нужно ввести только сумму депозита числом.\n"
        "Пример: 100000"
    )


async def status_handler(message: Message, config: Config) -> None:
    """Shows accrued income for the user's saved deposit."""
    if message.from_user is None:
        await message.answer("Не удалось определить пользователя.")
        return

    user_id = message.from_user.id
    deposit = get_user_deposit(user_id, config)
    if deposit is None:
        pending_request = get_pending_deposit_request(user_id, config)
        if pending_request is not None:
            pending_amount = Decimal(pending_request["amount"])
            pending_note_date = parse_start_datetime(pending_request["start_date"], config)
            await message.answer(
                "Депозит еще не подтвержден администратором.\n"
                f"Сумма заявки: {normalize_number(pending_amount)}\n"
                f"Дата заметки: {pending_note_date.strftime('%Y-%m-%d %H:%M')}",
                reply_markup=build_main_keyboard(
                    message.from_user is not None and is_admin(message.from_user.id, config)
                ),
            )
            return

        await message.answer(
            "У вас пока нет сохраненной суммы.\n"
            "Используйте кнопку `Сохранить депозит` или команду /deposit сумма",
            reply_markup=build_main_keyboard(
                message.from_user is not None and is_admin(message.from_user.id, config)
            ),
        )
        return

    amount = Decimal(deposit["amount"])
    start_date = parse_start_datetime(deposit["start_date"], config)
    note_date = parse_start_datetime(deposit.get("note_date", deposit["start_date"]), config)
    annual_percent = get_user_percent(message.from_user.id, config)
    today = get_now(config)
    elapsed_days, accrued_income = calculate_accrued_income(
        amount,
        annual_percent,
        start_date,
        today,
    )
    daily_income = calculate_hourly_income(amount, annual_percent)
    total_amount = (amount + accrued_income).quantize(
        Decimal("0.0001"),
        rounding=ROUND_HALF_UP,
    )

    await message.answer(
        "Текущее накопление:\n"
        f"Сумма депозита: {normalize_number(amount)}\n"
        f"Ваш процент: {normalize_number(annual_percent)}%\n"
        f"Дата заметки: {note_date.strftime('%Y-%m-%d %H:%M')}\n"
        f"Старт расчета: {start_date.strftime('%Y-%m-%d %H:%M')}\n"
        f"Прошло часов: {elapsed_days}\n"
        f"Доход в час: {normalize_number(daily_income)}\n"
        f"Накопилось на {today.strftime('%Y-%m-%d %H:%M')}: {normalize_number(accrued_income)}\n"
        f"Итого депозит + накопление: {normalize_number(total_amount)}",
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

    if get_user_deposit(user_id, config) is None:
        await message.answer(
            "У вас нет сохраненной суммы для удаления.",
            reply_markup=build_main_keyboard(is_user_admin),
        )
        return

    if is_user_admin:
        delete_user_deposit(user_id, config)
        delete_pending_clear_request(user_id, config)
        await message.answer(
            "Сохраненная сумма удалена.",
            reply_markup=build_main_keyboard(True),
        )
        return

    if has_pending_clear_request(user_id, config):
        await message.answer(
            "Запрос на удаление уже отправлен администратору.",
            reply_markup=build_main_keyboard(False),
        )
        return

    save_pending_clear_request(user_id, config)
    admin_text = (
        "Пользователь запросил удаление сохраненной суммы.\n"
        f"User ID: {user_id}"
    )
    if message.from_user.username:
        admin_text += f"\nUsername: @{message.from_user.username}"

    try:
        await message.bot.send_message(
            chat_id=config.admin_id,
            text=admin_text,
            reply_markup=build_clear_request_keyboard(user_id),
        )
    except Exception:
        delete_pending_clear_request(user_id, config)
        await message.answer(
            "Не удалось отправить запрос администратору. Попробуйте позже.",
            reply_markup=build_main_keyboard(False),
        )
        return

    await message.answer(
        "Запрос на удаление отправлен администратору. Депозит будет удален только после подтверждения.",
        reply_markup=build_main_keyboard(False),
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

    action, _, raw_user_id = callback.data.partition(":")
    try:
        user_id = int(raw_user_id)
    except ValueError:
        await callback.answer("Некорректный user_id.", show_alert=True)
        return

    if not has_pending_clear_request(user_id, config):
        await callback.answer("Запрос уже обработан.")
        if callback.message is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        return

    if action == "approve_clear":
        delete_user_deposit(user_id, config)
        delete_pending_clear_request(user_id, config)
        await callback.answer("Удаление подтверждено.")
        if callback.message is not None:
            await callback.message.edit_text(
                callback.message.text + "\n\nСтатус: удаление одобрено."
            )
        try:
            await callback.bot.send_message(
                chat_id=user_id,
                text="Администратор одобрил удаление. Ваш сохраненный депозит удален.",
                reply_markup=build_main_keyboard(False),
            )
        except Exception:
            pass
        return

    if action == "reject_clear":
        delete_pending_clear_request(user_id, config)
        await callback.answer("Запрос отклонен.")
        if callback.message is not None:
            await callback.message.edit_text(
                callback.message.text + "\n\nСтатус: удаление отклонено."
            )
        try:
            await callback.bot.send_message(
                chat_id=user_id,
                text="Администратор отклонил удаление. Ваш депозит сохранен.",
                reply_markup=build_main_keyboard(False),
            )
        except Exception:
            pass
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


async def deposit_request_callback_handler(
    callback: CallbackQuery,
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

    if action == "approve_deposit":
        amount = Decimal(request_data["amount"])
        note_date = parse_start_datetime(request_data["start_date"], config)
        approved_at = get_now(config)
        save_user_deposit(user_id, amount, approved_at, note_date, config)
        delete_pending_deposit_request(user_id, config)
        await callback.answer("Депозит подтвержден.")
        if callback.message is not None:
            await callback.message.edit_text(
                callback.message.text + "\n\nСтатус: депозит одобрен."
            )
        try:
            await callback.bot.send_message(
                chat_id=user_id,
                text=(
                    "Администратор одобрил депозит.\n"
                    f"Сумма: {normalize_number(amount)}\n"
                    f"Дата заметки: {note_date.strftime('%Y-%m-%d %H:%M')}\n"
                    f"Старт расчета: {approved_at.strftime('%Y-%m-%d %H:%M')}"
                ),
                reply_markup=build_main_keyboard(False),
            )
        except Exception:
            pass
        return

    if action == "reject_deposit":
        delete_pending_deposit_request(user_id, config)
        await callback.answer("Запрос отклонен.")
        if callback.message is not None:
            await callback.message.edit_text(
                callback.message.text + "\n\nСтатус: депозит отклонен."
            )
        try:
            await callback.bot.send_message(
                chat_id=user_id,
                text="Администратор отклонил сохранение депозита.",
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
        "Пользователь запросил дополнительную попытку изменения процента.\n"
        f"User ID: {user_id}"
    )
    if callback.from_user.username:
        admin_text += f"\nUsername: @{callback.from_user.username}"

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

    await callback.answer("Запрос отправлен администратору.")
    if callback.message is not None:
        await callback.message.edit_reply_markup(reply_markup=None)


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

    action, _, raw_user_id = callback.data.partition(":")
    try:
        user_id = int(raw_user_id)
    except ValueError:
        await callback.answer("Некорректный user_id.", show_alert=True)
        return

    if not has_pending_extra_attempt_request(user_id, config):
        await callback.answer("Запрос уже обработан.")
        if callback.message is not None:
            await callback.message.edit_reply_markup(reply_markup=None)
        return

    if action == "approve_extra_attempt":
        left_after_grant = grant_user_extra_percent_attempt(user_id, config)
        delete_pending_extra_attempt_request(user_id, config)
        await callback.answer("Дополнительная попытка выдана.")
        if callback.message is not None:
            await callback.message.edit_text(
                callback.message.text + "\n\nСтатус: дополнительная попытка одобрена."
            )
        try:
            await callback.bot.send_message(
                chat_id=user_id,
                text=(
                    "Администратор одобрил дополнительную попытку изменения процента.\n"
                    f"Доступно попыток на сегодня: {left_after_grant}"
                ),
                reply_markup=build_main_keyboard(False),
            )
        except Exception:
            pass
        return

    if action == "reject_extra_attempt":
        delete_pending_extra_attempt_request(user_id, config)
        await callback.answer("Запрос отклонен.")
        if callback.message is not None:
            await callback.message.edit_text(
                callback.message.text + "\n\nСтатус: дополнительная попытка отклонена."
            )
        try:
            await callback.bot.send_message(
                chat_id=user_id,
                text="Администратор отклонил запрос на дополнительную попытку.",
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
        "Используйте кнопки бота. Например, чтобы внести сумму, нажмите `Сохранить депозит`.",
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
    async def start_wrapper(message: Message) -> None:
        await start_handler(message, config)

    async def change_wrapper(
        message: Message,
        state: FSMContext,
        command: CommandObject,
    ) -> None:
        await change_handler(message, state, command, config)

    async def limit_wrapper(
        message: Message,
        state: FSMContext,
        command: CommandObject,
    ) -> None:
        await limit_handler(message, state, command, config)

    async def mypercent_wrapper(
        message: Message,
        state: FSMContext,
        command: CommandObject,
    ) -> None:
        await mypercent_handler(message, state, command, config)

    async def deposit_wrapper(
        message: Message,
        state: FSMContext,
        command: CommandObject,
    ) -> None:
        await deposit_handler(message, state, command, config)

    async def status_wrapper(message: Message) -> None:
        await status_handler(message, config)

    async def cleardeposit_wrapper(message: Message) -> None:
        await cleardeposit_handler(message, config)

    async def clear_request_callback_wrapper(callback: CallbackQuery) -> None:
        await clear_request_callback_handler(callback, config)

    async def deposit_request_callback_wrapper(callback: CallbackQuery) -> None:
        await deposit_request_callback_handler(callback, config)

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

    async def deposit_amount_invalid_wrapper(message: Message) -> None:
        await deposit_amount_invalid_state_handler(message)

    async def text_wrapper(message: Message) -> None:
        await text_amount_handler(message, config)

    async def text_button_wrapper(message: Message, state: FSMContext) -> None:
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
        deposit_wrapper,
        Command("deposit"),
    )
    dispatcher.message.register(
        status_wrapper,
        Command("status"),
    )
    dispatcher.message.register(
        cleardeposit_wrapper,
        Command("cleardeposit"),
    )
    dispatcher.callback_query.register(
        clear_request_callback_wrapper,
        F.data.startswith("approve_clear:") | F.data.startswith("reject_clear:"),
    )
    dispatcher.callback_query.register(
        deposit_request_callback_wrapper,
        F.data.startswith("approve_deposit:") | F.data.startswith("reject_deposit:"),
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
        text_button_wrapper,
        F.text.in_(
            [
                BTN_MY_PERCENT,
                BTN_DEPOSIT,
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
    register_handlers(dispatcher, config)

    await dispatcher.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
