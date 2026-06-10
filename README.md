# Personal Paper Bot

Telegram private bot for a Korea Investment & Securities paper account.

It scans S&P 500/Russell 2000 weekly Ichimoku breakouts, ranks candidates by relative strength, shows charts, checks a KIS paper account, places manual confirmed paper orders, and monitors take-profit/stop-loss/max-hold exits.

## Safety Defaults

- Bot accepts only `TELEGRAM_PERSONAL_OWNER_USER_ID` in a private chat.
- Orders are disabled unless `KIS_PAPER_ORDER_ENABLED=true`.
- `.env`, `journal.db`, token cache, charts, logs, and PID files are ignored.
- This repo should contain reusable code only, not personal credentials or runtime state.

## Setup

```bash
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

Fill `.env`, then initialize the local DB:

```bash
./.venv/bin/python database_setup.py
```

## Run

```bash
./.venv/bin/python personal_telegram_bot.py
```

Useful commands in Telegram:

- `/start`
- `/scan`
- `/chart AAPL`
- `/status`
- `/buy AAPL`
- `/sell AAPL`
- `/diag`
- `/diag_order_probe`
- `/diag_resv_probe`

## Diagnostics First

Run `/diag` before enabling orders. Keep:

```env
KIS_PAPER_ORDER_ENABLED=false
```

Set it to `true` only after account, quote, balance, and order permission checks pass.
