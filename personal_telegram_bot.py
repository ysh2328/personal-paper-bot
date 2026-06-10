import asyncio
import datetime
import html
import json
import os
import re
import subprocess
import sys
import uuid
from contextlib import ExitStack
from urllib.parse import quote
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import database_setup
import kis_paper_broker as trader


load_dotenv(database_setup.BASE_DIR / ".env")

TOKEN = os.getenv("TELEGRAM_PERSONAL_BOT_TOKEN")
OWNER_USER_ID = int(
    os.getenv("TELEGRAM_PERSONAL_OWNER_USER_ID")
    or os.getenv("TELEGRAM_OWNER_USER_ID", "0")
    or 0
)

KST = ZoneInfo("Asia/Seoul")
RUNTIME_DIR = database_setup.BASE_DIR / "runtime"
RUNTIME_DIR.mkdir(exist_ok=True)

BUY_BUTTON = "매수"
SELL_BUTTON = "매도"
STATUS_BUTTON = "내 계좌"
CHART_BUTTON = "차트"
SCAN_BUTTON = "스캔"
DIAG_BUTTON = "진단"
CANCEL_BUTTON = "취소"


def menu_buttons():
    return ReplyKeyboardMarkup(
        [[BUY_BUTTON, SELL_BUTTON], [STATUS_BUTTON, CHART_BUTTON], [SCAN_BUTTON, DIAG_BUTTON], [CANCEL_BUTTON]],
        resize_keyboard=True,
    )


def confirmation_buttons(token):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("확인", callback_data=f"personal:confirm:{token}"),
        InlineKeyboardButton("취소", callback_data=f"personal:cancel:{token}"),
    ]])


def scan_confirmation_buttons():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("확인", callback_data="personal:scan-confirm"),
        InlineKeyboardButton("취소", callback_data="personal:scan-cancel"),
    ]])


def is_private_owner(update: Update):
    return bool(
        OWNER_USER_ID
        and update.effective_user
        and update.effective_user.id == OWNER_USER_ID
        and update.effective_chat
        and update.effective_chat.type == "private"
    )


async def require_private_owner(update: Update):
    if is_private_owner(update):
        return True
    if update.effective_chat and update.effective_chat.type == "private" and update.message:
        await update.message.reply_text("사용할 수 없습니다.")
    return False


def normalize_ticker(raw_ticker):
    ticker = raw_ticker.strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", ticker):
        return None
    return ticker


def create_pending_action(context: ContextTypes.DEFAULT_TYPE, action, ticker, order):
    token = uuid.uuid4().hex[:12]
    context.bot_data.setdefault("pending_actions", {})[token] = {
        "action": action,
        "ticker": ticker,
        "order": order,
        "created_at": datetime.datetime.now(datetime.timezone.utc).timestamp(),
    }
    return token


def format_status(status, positions):
    if not status or status.get("error"):
        return status.get("error", "한투 모의계좌 정보를 읽지 못했습니다.")

    lines = [
        "[한투 모의계좌]",
        f"총액 ${status['total_equity']:,.2f} | {status['total_pnl_pct']:+.2f}%",
        f"현금 ${status['current_cash']:,.2f}",
    ]
    reserved_order_value = status.get("reserved_order_value", 0.0)
    if reserved_order_value:
        lines.append(f"주문묶임 ${reserved_order_value:,.2f}")
    lines.extend(["", f"[보유 종목] {len(positions)}개"])
    if not positions:
        lines.append("없음")
    for position in positions:
        lines.append(
            f"{position['ticker']} {position['quantity']}주 | "
            f"평단 ${position['entry_price']:.2f} | "
            f"현재 ${position['current_price']:.2f} | "
            f"평가 ${position['value']:,.2f} | "
            f"{position['pnl_pct']:+.2f}%"
        )
    open_orders = status.get("open_orders") or []
    lines.extend(["", f"[미체결 주문] {len(open_orders)}개"])
    if not open_orders:
        lines.append("없음")
    for order in open_orders:
        price = order.get("price", 0.0)
        value = order.get("value", 0.0)
        side_label = order.get("side_label") or "주문"
        price_text = f" @ ${price:.2f}" if price else ""
        value_text = f" | ${value:,.2f}" if value else ""
        lines.append(f"{order['ticker']} {side_label} {order['quantity']}주{price_text}{value_text}")
    return "\n".join(lines)


def format_diagnostics(payload):
    account = payload.get("account", "")
    masked_account = account[:2] + "****" + account[-5:] if len(account) >= 7 else account
    status = payload.get("status") or {}
    positions = payload.get("positions") or []
    buying_power = payload.get("buying_power") or {}
    order_probe = payload.get("order_probe")
    reservation_probe = payload.get("reservation_order_probe")

    lines = [
        "[KIS OpenAPI 진단]",
        f"계좌 {masked_account}",
        (
            f"세션 {payload.get('trading_session_label') or payload.get('trading_session', '-')} | "
            f"거래가능 {payload.get('market_open')} | "
            f"수동주문 {payload.get('manual_order_session_label') or payload.get('manual_order_session', '-')} | "
            f"정규장 {payload.get('regular_market_open')} | "
            f"예약가능 {payload.get('reservation_order_open')} | "
            f"주문설정 {payload.get('order_enabled')} | "
            f"주간API {payload.get('daytime_order_enabled')}"
        ),
        f"현금 ${status.get('current_cash', 0):,.2f} | 총액 ${status.get('total_equity', 0):,.2f}",
        f"보유 {len(positions)}개 | AAPL 매수가능 ${buying_power.get('cash', 0):,.2f} / {buying_power.get('max_quantity', 0)}주",
        "",
        "[잔고/미체결]",
    ]
    for exchange in ("NASD", "NYSE", "AMEX"):
        balance = (payload.get("balances") or {}).get(exchange) or {}
        orders = (payload.get("open_orders") or {}).get(exchange) or {}
        lines.append(
            f"{exchange}: 잔고 {balance.get('position_count', 0)} | "
            f"미체결 {orders.get('order_count', 0)} | {balance.get('msg_cd', '-')}"
        )

    if order_probe:
        lines.extend([
            "",
            "[주문 Probe]",
            " ".join(value for value in [order_probe.get("msg_cd"), order_probe.get("msg1")] if value),
        ])
    else:
        lines.extend([
            "",
            "일반주문 probe 안 함. /diag_order_probe 는 프리/정규/애프터에 AAPL 1주 $1 지정가 테스트.",
        ])
    if reservation_probe:
        lines.extend([
            "",
            "[예약주문 Probe]",
            " ".join(value for value in [reservation_probe.get("msg_cd"), reservation_probe.get("msg1")] if value),
        ])
    else:
        lines.append("/diag_resv_probe 는 예약주문시간에 AAPL 1주 $1 예약주문 테스트.")
    return "\n".join(lines)


def format_scan_results(results):
    by_universe = {}
    for item in results:
        by_universe.setdefault(item.get("universe", "S&P500"), []).append(item)

    lines = [f"[통합 스캔 결과] {len(results)}개"]
    if not results:
        lines.append("없음")
    for universe in ("S&P500", "Russell2000"):
        items = by_universe.get(universe, [])
        if not items:
            continue
        lines.append("")
        lines.append(f"[{universe}] {len(items)}개")
        for item in sorted(items, key=lambda value: -(value.get("relative_strength_26w") or 0)):
            industry = item.get("industry")
            sector = item.get("sector")
            company_type = None
            if industry and industry != "Unknown" and len(industry) <= 28:
                company_type = industry
            elif sector and sector != "Unknown" and len(sector) <= 20:
                company_type = sector
            middle = f" | {html.escape(company_type)}" if company_type else ""
            lines.append(f'<a href="{chart_link(item["ticker"])}">{item["ticker"]}</a>{middle} | ${item["close"]:.2f}')
    return "\n".join(lines)


def chart_link(ticker):
    return f"https://finance.yahoo.com/quote/{quote(ticker)}/chart/"


async def send_scan_charts(update: Update, results):
    message = update.effective_message
    chart_items = [
        item for item in sorted(results, key=lambda value: -(value.get("relative_strength_26w") or 0))
        if item.get("chart_path") and os.path.exists(item["chart_path"])
    ]
    for start in range(0, len(chart_items), 10):
        batch = chart_items[start:start + 10]
        if len(batch) == 1:
            item = batch[0]
            with open(item["chart_path"], "rb") as photo:
                await message.reply_photo(
                    photo=photo,
                    caption=f'<a href="{chart_link(item["ticker"])}">{item["ticker"]}</a> 주봉 일목균형표',
                    parse_mode="HTML",
                )
            continue

        with ExitStack() as stack:
            media = [
                InputMediaPhoto(
                    media=stack.enter_context(open(item["chart_path"], "rb")),
                    caption=f'<a href="{chart_link(item["ticker"])}">{item["ticker"]}</a> 주봉',
                    parse_mode="HTML",
                )
                for item in batch
            ]
            await message.reply_media_group(media=media)


async def send_status(update: Update):
    loop = asyncio.get_running_loop()
    status, positions = await loop.run_in_executor(None, trader.get_portfolio_status)
    await update.message.reply_text(format_status(status, positions), reply_markup=menu_buttons())


async def send_diagnostics(update: Update, include_order_probe=False, include_reservation_probe=False):
    loop = asyncio.get_running_loop()
    payload = await loop.run_in_executor(
        None,
        trader.build_diagnostics,
        include_order_probe,
        "AAPL",
        1.0,
        include_reservation_probe,
    )
    await update.message.reply_text(format_diagnostics(payload), reply_markup=menu_buttons())


async def send_chart(update: Update, ticker):
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            None,
            run_json_worker,
            "scanner.py",
            "--chart",
            ticker,
            "--chart-output",
        )
    except Exception as exc:
        print(f"chart generation failed: {exc}")
        await update.message.reply_text("차트를 만들지 못했습니다.", reply_markup=menu_buttons())
        return

    if result.get("error") or not result.get("chart_path"):
        await update.message.reply_text(
            result.get("error") or "차트를 만들지 못했습니다.",
            reply_markup=menu_buttons(),
        )
        return

    with open(result["chart_path"], "rb") as photo:
        await update.message.reply_photo(
            photo=photo,
            caption=f'<a href="{chart_link(ticker)}">{ticker}</a> 주봉 일목균형표',
            parse_mode="HTML",
            reply_markup=menu_buttons(),
        )


async def run_personal_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if context.bot_data.get("scan_running"):
        await message.reply_text("이미 스캔 중입니다.", reply_markup=menu_buttons())
        return

    context.bot_data["scan_running"] = True
    await message.reply_text(
        "통합 스캔 시작. S&P500 + Russell2000, 몇 분 걸립니다.",
        reply_markup=menu_buttons(),
    )
    loop = asyncio.get_running_loop()
    try:
        results = await loop.run_in_executor(
            None,
            run_json_worker,
            "scanner.py",
            "--output",
        )
    except Exception as exc:
        print(f"personal scan failed: {exc}")
        await message.reply_text("스캔 실패. 잠시 뒤 다시 누르세요.", reply_markup=menu_buttons())
        return
    finally:
        context.bot_data["scan_running"] = False

    await message.reply_text(
        format_scan_results(results),
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=menu_buttons(),
    )
    await send_scan_charts(update, results)
    if results:
        await message.reply_text("주봉 차트 전송 완료.", reply_markup=menu_buttons())


async def request_personal_scan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if context.bot_data.get("scan_running"):
        await message.reply_text("이미 스캔 중입니다.", reply_markup=menu_buttons())
        return
    await message.reply_text(
        "통합 스캔을 시작할까요?\nS&P500 + Russell2000, 몇 분 걸립니다.",
        reply_markup=scan_confirmation_buttons(),
    )


async def begin_buy(update: Update, context: ContextTypes.DEFAULT_TYPE, raw_ticker):
    ticker = normalize_ticker(raw_ticker)
    if not ticker:
        await update.message.reply_text("티커를 다시 입력하세요. 예: app")
        return

    loop = asyncio.get_running_loop()
    ok, result = await loop.run_in_executor(None, trader.preview_buy, ticker)
    if not ok:
        await update.message.reply_text(result, reply_markup=menu_buttons())
        return

    token = create_pending_action(context, "buy", ticker, result)
    await update.message.reply_text(
        "[모의매수 확인]\n"
        f"{ticker} ({result.get('universe', 'S&P500')}) {result['quantity']}주\n"
        f"가격 ${result['price']:.2f}\n"
        f"합계 ${result['amount']:,.2f}\n"
        f"전략 +{result.get('take_profit_pct', 57):.0f}%/-{result.get('stop_loss_pct', 14):.0f}\n"
        f"최대 보유 {result.get('max_hold_days', 168)}일",
        reply_markup=confirmation_buttons(token),
    )


async def begin_sell(update: Update, context: ContextTypes.DEFAULT_TYPE, raw_ticker):
    ticker = normalize_ticker(raw_ticker)
    if not ticker:
        await update.message.reply_text("티커를 다시 입력하세요. 예: app")
        return

    ok, result = trader.preview_sell(ticker)
    if not ok:
        await update.message.reply_text(result, reply_markup=menu_buttons())
        return

    token = create_pending_action(context, "sell", ticker, result)
    await update.message.reply_text(
        "[모의매도 확인]\n"
        f"{ticker} {result['quantity']}주 전량 매도",
        reply_markup=confirmation_buttons(token),
    )


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_private_owner(update):
        return
    context.user_data.pop("awaiting_ticker", None)
    await update.message.reply_text(
        "[한투 모의매매]\n실제 돈은 움직이지 않음.",
        reply_markup=menu_buttons(),
    )


async def buy_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_private_owner(update):
        return
    if context.args:
        await begin_buy(update, context, context.args[0])
        return
    context.user_data["awaiting_ticker"] = "buy"
    await update.message.reply_text("살 티커 입력. 예: app", reply_markup=menu_buttons())


async def sell_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_private_owner(update):
        return
    if context.args:
        await begin_sell(update, context, context.args[0])
        return
    context.user_data["awaiting_ticker"] = "sell"
    await update.message.reply_text("팔 티커 입력. 예: app", reply_markup=menu_buttons())


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_private_owner(update):
        return
    await send_status(update)


async def diag_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_private_owner(update):
        return
    await send_diagnostics(update, include_order_probe=False)


async def diag_order_probe_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_private_owner(update):
        return
    await update.message.reply_text("AAPL 1주 $1 일반주문 probe. 프리/정규/애프터가 아니면 호출 안 함.")
    await send_diagnostics(update, include_order_probe=True)


async def diag_resv_probe_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_private_owner(update):
        return
    await update.message.reply_text("AAPL 1주 $1 예약주문 probe. 예약주문시간 아니면 호출 안 함.")
    await send_diagnostics(update, include_reservation_probe=True)


async def chart_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_private_owner(update):
        return
    if context.args:
        ticker = normalize_ticker(context.args[0])
        if not ticker:
            await update.message.reply_text("티커를 다시 입력하세요. 예: app")
            return
        await send_chart(update, ticker)
        return
    context.user_data["awaiting_ticker"] = "chart"
    await update.message.reply_text("차트 볼 티커 입력. 예: app", reply_markup=menu_buttons())


async def scan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_private_owner(update):
        return
    context.user_data.pop("awaiting_ticker", None)
    await request_personal_scan(update, context)


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_private_owner(update):
        return

    text = update.message.text.strip()
    if text == BUY_BUTTON:
        context.user_data["awaiting_ticker"] = "buy"
        await update.message.reply_text("살 티커 입력. 예: app", reply_markup=menu_buttons())
        return
    if text == SELL_BUTTON:
        context.user_data["awaiting_ticker"] = "sell"
        await update.message.reply_text("팔 티커 입력. 예: app", reply_markup=menu_buttons())
        return
    if text == STATUS_BUTTON:
        context.user_data.pop("awaiting_ticker", None)
        await send_status(update)
        return
    if text == CHART_BUTTON:
        context.user_data["awaiting_ticker"] = "chart"
        await update.message.reply_text("차트 볼 티커 입력. 예: app", reply_markup=menu_buttons())
        return
    if text == SCAN_BUTTON:
        context.user_data.pop("awaiting_ticker", None)
        await request_personal_scan(update, context)
        return
    if text == DIAG_BUTTON:
        context.user_data.pop("awaiting_ticker", None)
        await send_diagnostics(update, include_order_probe=False)
        return
    if text == CANCEL_BUTTON:
        context.user_data.pop("awaiting_ticker", None)
        await update.message.reply_text("취소됨.", reply_markup=ReplyKeyboardRemove())
        return

    action = context.user_data.pop("awaiting_ticker", None)
    if action == "buy":
        await begin_buy(update, context, text)
    elif action == "sell":
        await begin_sell(update, context, text)
    elif action == "chart":
        ticker = normalize_ticker(text)
        if not ticker:
            await update.message.reply_text("티커를 다시 입력하세요. 예: app")
            return
        await send_chart(update, ticker)
    else:
        await update.message.reply_text("아래 버튼을 누르세요.", reply_markup=menu_buttons())


async def action_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_private_owner(update):
        await query.answer("사용할 수 없습니다.", show_alert=True)
        return

    if query.data == "personal:scan-cancel":
        await query.answer()
        await query.edit_message_text("스캔 취소됨.")
        return
    if query.data == "personal:scan-confirm":
        if context.bot_data.get("scan_running"):
            await query.answer("이미 스캔 중입니다.", show_alert=True)
            return
        await query.answer()
        await query.edit_message_text("통합 스캔 시작.")
        await run_personal_scan(update, context)
        return

    _, decision, token = query.data.split(":", 2)
    pending = context.bot_data.setdefault("pending_actions", {}).pop(token, None)
    if not pending:
        await query.answer("이미 처리됐거나 시간이 지났습니다.", show_alert=True)
        return

    age = datetime.datetime.now(datetime.timezone.utc).timestamp() - pending["created_at"]
    if decision == "cancel" or age > 600:
        await query.answer()
        await query.edit_message_text("취소됨.")
        return

    loop = asyncio.get_running_loop()
    if pending["action"] == "buy":
        ok, message = await loop.run_in_executor(None, trader.buy, pending["order"])
    else:
        ok, message = await loop.run_in_executor(None, trader.sell, pending["order"])
    await query.answer()
    await query.edit_message_text(message)


def run_json_worker(script_name, *args):
    output_path = RUNTIME_DIR / f"{script_name}-{uuid.uuid4().hex}.json"
    try:
        subprocess.run(
            [sys.executable, str(database_setup.BASE_DIR / script_name), *args, str(output_path)],
            cwd=database_setup.BASE_DIR,
            check=True,
        )
        with output_path.open(encoding="utf-8") as f:
            return json.load(f)
    finally:
        output_path.unlink(missing_ok=True)


async def daily_job(context: ContextTypes.DEFAULT_TYPE):
    loop = asyncio.get_running_loop()
    try:
        payload = await loop.run_in_executor(
            None,
            run_json_worker,
            "kis_paper_broker.py",
            "--daily-report-output",
        )
    except Exception as exc:
        print(f"personal daily report failed: {exc}")
        await context.bot.send_message(
            chat_id=OWNER_USER_ID,
            text="[개인 모의계좌]\n자동 확인 실패. 다음 보고에서 다시 확인.",
        )
        return

    for alert in payload["alerts"]:
        await context.bot.send_message(chat_id=OWNER_USER_ID, text=alert)
    await context.bot.send_message(
        chat_id=OWNER_USER_ID,
        text=format_status(payload["status"], payload["positions"]),
    )


async def risk_job(context: ContextTypes.DEFAULT_TYPE):
    loop = asyncio.get_running_loop()
    alerts = await loop.run_in_executor(None, trader.check_positions)
    for alert in alerts:
        await context.bot.send_message(chat_id=OWNER_USER_ID, text=alert)


def main():
    database_setup.initialize_db()
    if not TOKEN or not OWNER_USER_ID:
        print("TELEGRAM_PERSONAL_BOT_TOKEN and TELEGRAM_PERSONAL_OWNER_USER_ID required.")
        return

    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("buy", buy_cmd))
    app.add_handler(CommandHandler("sell", sell_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("diag", diag_cmd))
    app.add_handler(CommandHandler("diag_order_probe", diag_order_probe_cmd))
    app.add_handler(CommandHandler("diag_resv_probe", diag_resv_probe_cmd))
    app.add_handler(CommandHandler("chart", chart_cmd))
    app.add_handler(CommandHandler("scan", scan_cmd))
    app.add_handler(CallbackQueryHandler(action_callback, pattern=r"^personal:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))

    jq = app.job_queue
    if jq is None:
        print("JobQueue missing. Install python-telegram-bot[job-queue].")
        return
    jq.run_daily(daily_job, time=datetime.time(hour=8, minute=10, tzinfo=KST), days=(2, 3, 4, 5, 6))
    jq.run_repeating(risk_job, interval=300, first=30)

    print("Personal paper bot running. Ctrl+C to stop.")
    app.run_polling()


if __name__ == "__main__":
    main()
