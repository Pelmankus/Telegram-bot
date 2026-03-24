# Telegram bot for daily income calculation

## What the bot does

The bot receives an amount of money and calculates the hourly income using this formula:

```text
hourly income = amount * (annual percent / 100) / 365 / 24
```

It also supports the `/change` command to update the annual percent. Only the configured administrator can do that.
The administrator can also set how much higher than the base percent a user may go, while users may always lower their own percent down to 0.
The bot can also save the user's amount and start date/time, then calculate accrued income using the current real time.

## Requirements

- Python 3.10+
- Telegram bot token
- Telegram ID of the administrator

## Installation

1. Create and activate a virtual environment:

```powershell
python -m venv .venv
.venv\Scripts\activate
```

2. Install dependencies:

```powershell
pip install -r requirements.txt
```

3. Create the `.env` file from the example:

```powershell
copy .env.example .env
```

4. Open `.env` and set:

- `BOT_TOKEN` - your Telegram bot token
- `ADMIN_ID` - your Telegram user ID
- `DEFAULT_ANNUAL_PERCENT` - starting annual percent
- `DEFAULT_MAX_INCREASE_PERCENT` - how many percentage points above the base users may choose
- `TIMEZONE` - timezone used for current date calculations, for example `Europe/Vienna`

## Run

```powershell
python bot.py
```

## How it works

- `/start` explains what the bot does
- a plain number message is treated as the bank amount
- `/change 25` changes the base annual percent immediately
- `/change` without an argument starts a short dialog to enter a new base percent
- `/limit 5` changes how much above the base percent users may go
- `/mypercent 12` sets the user's personal annual percent within the allowed range
- `/deposit 100000 2026-03-23 14:30` saves the amount and start date/time
- `/status` shows how much income has accrued by today
- `/cleardeposit` removes the saved amount and date
- the current annual percent is stored in `data.json`, so it survives restarts

## Input validation

The bot handles:

- non-numeric input
- negative amount
- invalid percent
- forbidden access to `/change` for non-admin users
