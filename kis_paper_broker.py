import argparse
import datetime
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

import database_setup


BASE_DIR = database_setup.BASE_DIR
DB_PATH = database_setup.DB_PATH
RUNTIME_DIR = BASE_DIR / "runtime"
TOKEN_CACHE = RUNTIME_DIR / "kis_paper_token.json"

load_dotenv(BASE_DIR / ".env")

BASE_URL = "https://openapivts.koreainvestment.com:29443"
APP_KEY = os.getenv("KIS_PAPER_APP_KEY", "").strip()
APP_SECRET = os.getenv("KIS_PAPER_APP_SECRET", "").strip()
ACCOUNT_NO = os.getenv("KIS_PAPER_ACCOUNT_NO", "").strip()
ACCOUNT_PRODUCT_CODE = os.getenv("KIS_PAPER_ACCOUNT_PRODUCT_CODE", "01").strip()
ORDER_ENABLED = os.getenv("KIS_PAPER_ORDER_ENABLED", "false").lower() == "true"
DAYTIME_ORDER_ENABLED = os.getenv("KIS_PAPER_DAYTIME_ORDER_ENABLED", "false").lower() == "true"

TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "57"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "14"))
RUSSELL_TAKE_PROFIT_PCT = float(os.getenv("RUSSELL_TAKE_PROFIT_PCT", "80"))
RUSSELL_STOP_LOSS_PCT = float(os.getenv("RUSSELL_STOP_LOSS_PCT", "18"))
MAX_HOLD_DAYS = int(os.getenv("MAX_HOLD_DAYS", "168"))
RUSSELL_MAX_HOLD_DAYS = int(os.getenv("RUSSELL_MAX_HOLD_DAYS", str(MAX_HOLD_DAYS)))
SCAN_CANDIDATE_DAYS = int(os.getenv("SCAN_CANDIDATE_DAYS", "14"))
POSITION_SIZE_PCT = float(os.getenv("PERSONAL_POSITION_SIZE_PCT", "10"))
MAX_OPEN_POSITIONS = int(os.getenv("PERSONAL_MAX_OPEN_POSITIONS", "10"))

SP500_UNIVERSE = "S&P500"
RUSSELL_UNIVERSE = "Russell2000"

QUOTE_EXCHANGES = {
    "NAS": "NASD",
    "NYS": "NYSE",
    "AMS": "AMEX",
}
ALLOWED_ORDER_EXCHANGES = set(QUOTE_EXCHANGES.values())
US_ORDER_EXCHANGES = ("NASD", "NYSE", "AMEX")
KST = ZoneInfo("Asia/Seoul")
EASTERN = ZoneInfo("America/New_York")
STANDARD_ORDER_SESSIONS = {"premarket", "regular", "aftermarket", "aftermarket_extended"}
ACTIVE_ORDER_SESSIONS = STANDARD_ORDER_SESSIONS | ({"daytime"} if DAYTIME_ORDER_ENABLED else set())
SESSION_LABELS = {
    "daytime": "주간거래",
    "premarket": "프리마켓",
    "regular": "정규장",
    "aftermarket": "애프터마켓",
    "aftermarket_extended": "애프터마켓 연장",
    "reservation": "예약주문",
    "closed": "거래불가",
}

_request_lock = threading.Lock()
_last_request_at = 0.0
_quote_cache = {}


class BrokerError(RuntimeError):
    pass


def _require_config():
    missing = [
        name for name, value in (
            ("KIS_PAPER_APP_KEY", APP_KEY),
            ("KIS_PAPER_APP_SECRET", APP_SECRET),
            ("KIS_PAPER_ACCOUNT_NO", ACCOUNT_NO),
            ("KIS_PAPER_ACCOUNT_PRODUCT_CODE", ACCOUNT_PRODUCT_CODE),
        )
        if not value
    ]
    if missing:
        raise BrokerError(f"한투 모의계좌 설정이 비었습니다: {', '.join(missing)}")


def _rate_limit():
    global _last_request_at
    with _request_lock:
        wait = 1.1 - (time.monotonic() - _last_request_at)
        if wait > 0:
            time.sleep(wait)
        _last_request_at = time.monotonic()


def _read_cached_token():
    try:
        payload = json.loads(TOKEN_CACHE.read_text(encoding="utf-8"))
        expires_at = datetime.datetime.strptime(payload["expires_at"], "%Y-%m-%d %H:%M:%S")
        if expires_at > datetime.datetime.now() + datetime.timedelta(minutes=5):
            return payload["access_token"]
    except Exception:
        return None
    return None


def _save_token(payload):
    RUNTIME_DIR.mkdir(exist_ok=True)
    TOKEN_CACHE.write_text(
        json.dumps({
            "access_token": payload["access_token"],
            "expires_at": payload["access_token_token_expired"],
        }),
        encoding="utf-8",
    )
    TOKEN_CACHE.chmod(0o600)


def _get_token(force_refresh=False):
    _require_config()
    if not force_refresh:
        token = _read_cached_token()
        if token:
            return token

    _rate_limit()
    response = requests.post(
        f"{BASE_URL}/oauth2/tokenP",
        headers={
            "Content-Type": "application/json",
            "Accept": "text/plain",
            "charset": "UTF-8",
            "User-Agent": "quant-telegram-bot",
        },
        json={
            "grant_type": "client_credentials",
            "appkey": APP_KEY,
            "appsecret": APP_SECRET,
        },
        timeout=20,
    )
    if response.status_code != 200:
        raise BrokerError("한투 로그인에 실패했습니다.")
    payload = response.json()
    if not payload.get("access_token"):
        raise BrokerError("한투 로그인 토큰을 받지 못했습니다.")
    _save_token(payload)
    return payload["access_token"]


def _make_hashkey(data):
    _require_config()
    _rate_limit()
    response = requests.post(
        f"{BASE_URL}/uapi/hashkey",
        headers={
            "Content-Type": "application/json",
            "Accept": "text/plain",
            "charset": "UTF-8",
            "appkey": APP_KEY,
            "appsecret": APP_SECRET,
            "User-Agent": "quant-telegram-bot",
        },
        json=data,
        timeout=20,
    )
    try:
        payload = response.json()
    except Exception as exc:
        raise BrokerError("한투 hashkey 응답을 읽지 못했습니다.") from exc
    hashkey = payload.get("HASH") or payload.get("hash")
    if not hashkey:
        raise BrokerError("한투 hashkey를 받지 못했습니다.")
    return hashkey


def _request(method, path, tr_id, *, params=None, data=None, retry_auth=True, rate_retries=2):
    token = _get_token()
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/plain",
        "charset": "UTF-8",
        "authorization": f"Bearer {token}",
        "appkey": APP_KEY,
        "appsecret": APP_SECRET,
        "tr_id": tr_id,
        "custtype": "P",
        "tr_cont": "",
        "User-Agent": "quant-telegram-bot",
    }
    if method.upper() == "POST" and data is not None:
        headers["hashkey"] = _make_hashkey(data)

    _rate_limit()
    response = requests.request(
        method,
        f"{BASE_URL}{path}",
        headers=headers,
        params=params,
        data=json.dumps(data) if data is not None else None,
        timeout=20,
    )
    try:
        payload = response.json()
    except Exception as exc:
        raise BrokerError("한투 응답을 읽지 못했습니다.") from exc

    if payload.get("msg_cd") == "EGW00201" and rate_retries > 0:
        time.sleep(1.5)
        return _request(
            method,
            path,
            tr_id,
            params=params,
            data=data,
            retry_auth=retry_auth,
            rate_retries=rate_retries - 1,
        )

    if response.status_code == 401 and retry_auth:
        TOKEN_CACHE.unlink(missing_ok=True)
        _get_token(force_refresh=True)
        return _request(method, path, tr_id, params=params, data=data, retry_auth=False, rate_retries=rate_retries)

    if payload.get("rt_cd") != "0":
        message = payload.get("msg1") or "알 수 없는 오류"
        if "모의투자 주문이 불가한 계좌" in message:
            message = (
                f"{message.strip()}\n"
                "앱 주문 가능과 OpenAPI 주문 권한은 별도입니다. "
                f"KIS Developers에서 {ACCOUNT_NO}-{ACCOUNT_PRODUCT_CODE} "
                "모의계좌의 해외주식 주문 권한/서비스 신청을 확인하세요."
            )
        raise BrokerError(f"한투 오류: {message.strip()}")
    return payload


def _raw_api_call(method, path, tr_id, *, params=None, data=None, include_hash=True):
    token = _get_token()
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/plain",
        "charset": "UTF-8",
        "authorization": f"Bearer {token}",
        "appkey": APP_KEY,
        "appsecret": APP_SECRET,
        "tr_id": tr_id,
        "custtype": "P",
        "tr_cont": "",
        "User-Agent": "quant-telegram-bot",
    }
    if include_hash and method.upper() == "POST" and data is not None:
        headers["hashkey"] = _make_hashkey(data)

    _rate_limit()
    response = requests.request(
        method,
        f"{BASE_URL}{path}",
        headers=headers,
        params=params,
        data=json.dumps(data) if data is not None else None,
        timeout=20,
    )
    try:
        payload = response.json()
    except Exception:
        payload = {"raw": response.text}
    return {
        "http_status": response.status_code,
        "rt_cd": payload.get("rt_cd"),
        "msg_cd": payload.get("msg_cd"),
        "msg1": payload.get("msg1"),
        "payload": payload,
    }


def _as_list(value):
    if not value:
        return []
    return value if isinstance(value, list) else [value]


def _to_float(value, default=0.0):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return default


def _to_int(value, default=0):
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return default


def _format_price(price):
    return f"{float(price):.2f}"


def _ensure_personal_signal_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS personal_signal_meta (
            ticker TEXT PRIMARY KEY,
            universe TEXT,
            take_profit_pct REAL,
            stop_loss_pct REAL,
            max_hold_days INTEGER,
            buy_date TEXT,
            scan_date TEXT,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    existing = {row[1] for row in conn.execute("PRAGMA table_info(personal_signal_meta)").fetchall()}
    if "max_hold_days" not in existing:
        conn.execute("ALTER TABLE personal_signal_meta ADD COLUMN max_hold_days INTEGER")
    if "buy_date" not in existing:
        conn.execute("ALTER TABLE personal_signal_meta ADD COLUMN buy_date TEXT")


def _default_strategy(universe):
    if universe == RUSSELL_UNIVERSE:
        return RUSSELL_TAKE_PROFIT_PCT, RUSSELL_STOP_LOSS_PCT, RUSSELL_MAX_HOLD_DAYS
    return TAKE_PROFIT_PCT, STOP_LOSS_PCT, MAX_HOLD_DAYS


def _get_entry_context(ticker):
    conn = sqlite3.connect(DB_PATH)
    _ensure_personal_signal_table(conn)
    row = conn.execute(
        """
        SELECT close_price, scan_date, universe, take_profit_pct, stop_loss_pct, max_hold_days
        FROM scan_results
        WHERE ticker = ? AND scan_date >= date('now', ?)
        ORDER BY scan_date DESC
        LIMIT 1
        """,
        (ticker, f"-{SCAN_CANDIDATE_DAYS} day"),
    ).fetchone()
    if not row:
        row = conn.execute(
            """
            SELECT entry_price, entry_date, universe, take_profit_pct, stop_loss_pct, max_hold_days
            FROM signal_positions
            WHERE ticker = ? AND entry_date >= date('now', ?)
            ORDER BY entry_date DESC
            LIMIT 1
            """,
            (ticker, f"-{SCAN_CANDIDATE_DAYS} day"),
        ).fetchone()
    conn.close()
    if not row:
        return None
    universe = row[2] or SP500_UNIVERSE
    default_tp, default_sl, default_max_hold = _default_strategy(universe)
    return {
        "scan_price": row[0],
        "scan_date": row[1],
        "universe": universe,
        "take_profit_pct": _to_float(row[3], default_tp),
        "stop_loss_pct": _to_float(row[4], default_sl),
        "max_hold_days": _to_int(row[5], default_max_hold),
    }


def _save_personal_signal_meta(order):
    conn = sqlite3.connect(DB_PATH)
    try:
        _ensure_personal_signal_table(conn)
        universe = order.get("universe") or SP500_UNIVERSE
        default_tp, default_sl, default_max_hold = _default_strategy(universe)
        conn.execute(
            """
            INSERT OR REPLACE INTO personal_signal_meta (
                ticker, universe, take_profit_pct, stop_loss_pct,
                max_hold_days, buy_date, scan_date, updated_at
            )
            VALUES (?, ?, ?, ?, ?, date('now'), ?, CURRENT_TIMESTAMP)
            """,
            (
                str(order.get("ticker", "")).upper(),
                universe,
                _to_float(order.get("take_profit_pct"), default_tp),
                _to_float(order.get("stop_loss_pct"), default_sl),
                _to_int(order.get("max_hold_days"), default_max_hold),
                order.get("scan_date"),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _get_personal_strategy(ticker):
    conn = sqlite3.connect(DB_PATH)
    try:
        _ensure_personal_signal_table(conn)
        row = conn.execute(
            """
            SELECT universe, take_profit_pct, stop_loss_pct, max_hold_days, buy_date
            FROM personal_signal_meta
            WHERE ticker = ?
            """,
            (ticker,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return SP500_UNIVERSE, TAKE_PROFIT_PCT, STOP_LOSS_PCT, MAX_HOLD_DAYS, None
    universe = row[0] or SP500_UNIVERSE
    default_tp, default_sl, default_max_hold = _default_strategy(universe)
    return (
        universe,
        _to_float(row[1], default_tp),
        _to_float(row[2], default_sl),
        _to_int(row[3], default_max_hold),
        row[4],
    )


def get_quote(ticker):
    ticker = ticker.upper()
    cached = _quote_cache.get(ticker)
    if cached and time.monotonic() - cached["cached_at"] < 30:
        return cached

    for quote_exchange, order_exchange in QUOTE_EXCHANGES.items():
        payload = _request(
            "GET",
            "/uapi/overseas-price/v1/quotations/price",
            "HHDFS00000300",
            params={"AUTH": "", "EXCD": quote_exchange, "SYMB": ticker},
        )
        output = payload.get("output") or {}
        price = _to_float(output.get("last"))
        if output.get("rsym") and price > 0:
            quote = {
                "ticker": ticker,
                "price": price,
                "exchange": order_exchange,
                "quote_exchange": quote_exchange,
                "cached_at": time.monotonic(),
            }
            _quote_cache[ticker] = quote
            return quote
    raise BrokerError(f"{ticker} 한투 현재가를 찾지 못했습니다.")


def _get_balance_payload(exchange="NASD"):
    return _request(
        "GET",
        "/uapi/overseas-stock/v1/trading/inquire-balance",
        "VTTS3012R",
        params={
            "CANO": ACCOUNT_NO,
            "ACNT_PRDT_CD": ACCOUNT_PRODUCT_CODE,
            "OVRS_EXCG_CD": exchange,
            "TR_CRCY_CD": "USD",
            "CTX_AREA_FK200": "",
            "CTX_AREA_NK200": "",
        },
    )


def get_holdings():
    holdings = []
    summary = {}
    for exchange in US_ORDER_EXCHANGES:
        payload = _get_balance_payload(exchange)
        if not summary:
            summary = payload.get("output2") or {}
        for row in _as_list(payload.get("output1")):
            ticker = (row.get("ovrs_pdno") or "").strip().upper()
            quantity = _to_int(row.get("ovrs_cblc_qty"))
            if not ticker or quantity <= 0:
                continue
            entry_price = _to_float(row.get("pchs_avg_pric"))
            current_price = _to_float(row.get("now_pric2"), entry_price)
            value = _to_float(row.get("ovrs_stck_evlu_amt"), current_price * quantity)
            holdings.append({
                "ticker": ticker,
                "name": (row.get("ovrs_item_name") or "").strip(),
                "quantity": quantity,
                "available_quantity": _to_int(row.get("ord_psbl_qty"), quantity),
                "entry_price": entry_price,
                "current_price": current_price,
                "value": value,
                "pnl_pct": _to_float(row.get("evlu_pfls_rt")),
                "exchange": (row.get("ovrs_excg_cd") or exchange).strip(),
            })
    deduped = {}
    for holding in holdings:
        deduped[holding["ticker"]] = holding
    return list(deduped.values()), summary


def _open_order_from_row(row, exchange):
    ticker = (row.get("pdno") or row.get("ovrs_pdno") or "").strip().upper()
    quantity = _to_int(row.get("nccs_qty") or row.get("ft_ord_qty") or row.get("ord_qty"))
    price = _to_float(
        row.get("ft_ord_unpr3")
        or row.get("ovrs_ord_unpr")
        or row.get("ord_unpr")
        or row.get("ft_ccld_unpr3")
    )
    side_code = (row.get("sll_buy_dvsn_cd") or "").strip()
    side_name = (row.get("sll_buy_dvsn_cd_name") or row.get("sll_buy_dvsn_name") or "").strip()
    if side_code == "02" or "매수" in side_name:
        side = "buy"
        side_label = "매수"
    elif side_code == "01" or "매도" in side_name:
        side = "sell"
        side_label = "매도"
    else:
        side = ""
        side_label = side_name or "주문"
    return {
        "ticker": ticker,
        "name": (row.get("prdt_name") or row.get("ovrs_item_name") or "").strip(),
        "quantity": quantity,
        "price": price,
        "value": price * quantity if price > 0 and quantity > 0 else 0.0,
        "order_no": (row.get("odno") or row.get("ODNO") or "").strip(),
        "exchange": (row.get("ovrs_excg_cd") or exchange or "").strip(),
        "side": side,
        "side_label": side_label,
    }


def _dedupe_orders(orders):
    deduped = {}
    for order in orders:
        if not order["ticker"] or order["quantity"] <= 0:
            continue
        key = order["order_no"] or (
            order["ticker"],
            order["exchange"],
            order["side"],
            order["quantity"],
            order["price"],
        )
        deduped[key] = order
    return list(deduped.values())


def get_recent_unfilled_orders(days=14):
    end = datetime.datetime.now(tz=KST)
    start = end - datetime.timedelta(days=days)
    payload = _request(
        "GET",
        "/uapi/overseas-stock/v1/trading/inquire-ccnl",
        "VTTS3035R",
        params={
            "CANO": ACCOUNT_NO,
            "ACNT_PRDT_CD": ACCOUNT_PRODUCT_CODE,
            "PDNO": "",
            "ORD_STRT_DT": start.strftime("%Y%m%d"),
            "ORD_END_DT": end.strftime("%Y%m%d"),
            "SLL_BUY_DVSN": "00",
            "CCLD_NCCS_DVSN": "00",
            "OVRS_EXCG_CD": "",
            "SORT_SQN": "DS",
            "ORD_DT": "",
            "ORD_GNO_BRNO": "",
            "ODNO": "",
            "CTX_AREA_NK200": "",
            "CTX_AREA_FK200": "",
        },
    )
    orders = []
    for row in _as_list(payload.get("output")):
        if _to_int(row.get("nccs_qty")) > 0:
            orders.append(_open_order_from_row(row, row.get("ovrs_excg_cd") or ""))
    return _dedupe_orders(orders)


def get_open_orders():
    orders = []
    for exchange in US_ORDER_EXCHANGES:
        payload = _request(
            "GET",
            "/uapi/overseas-stock/v1/trading/inquire-nccs",
            "VTTS3018R",
            params={
                "CANO": ACCOUNT_NO,
                "ACNT_PRDT_CD": ACCOUNT_PRODUCT_CODE,
                "OVRS_EXCG_CD": exchange,
                "SORT_SQN": "DS",
                "CTX_AREA_FK200": "",
                "CTX_AREA_NK200": "",
            },
        )
        for row in _as_list(payload.get("output")):
            orders.append(_open_order_from_row(row, exchange))
    try:
        orders.extend(get_recent_unfilled_orders())
    except BrokerError:
        pass
    return _dedupe_orders(orders)


def get_buying_power(ticker, exchange, price):
    payload = _request(
        "GET",
        "/uapi/overseas-stock/v1/trading/inquire-psamount",
        "VTTS3007R",
        params={
            "CANO": ACCOUNT_NO,
            "ACNT_PRDT_CD": ACCOUNT_PRODUCT_CODE,
            "OVRS_EXCG_CD": exchange,
            "OVRS_ORD_UNPR": _format_price(price),
            "ITEM_CD": ticker,
        },
    )
    output = payload.get("output") or {}
    return {
        "cash": _to_float(output.get("ovrs_ord_psbl_amt")),
        "max_quantity": _to_int(output.get("ovrs_max_ord_psbl_qty") or output.get("ord_psbl_qty")),
    }


def build_order_body(order, side):
    ticker = str(order.get("ticker", "")).upper()
    exchange = str(order.get("exchange", "")).upper()
    quantity = _to_int(order.get("quantity"))
    price = _to_float(order.get("price"))
    return {
        "CANO": ACCOUNT_NO,
        "ACNT_PRDT_CD": ACCOUNT_PRODUCT_CODE,
        "OVRS_EXCG_CD": exchange,
        "PDNO": ticker,
        "ORD_QTY": str(quantity),
        "OVRS_ORD_UNPR": _format_price(price),
        "CTAC_TLNO": "",
        "MGCO_APTM_ODNO": "",
        "SLL_TYPE": "" if side == "buy" else "00",
        "ORD_SVR_DVSN_CD": "0",
        "ORD_DVSN": "00",
    }


def build_daytime_order_body(order):
    ticker = str(order.get("ticker", "")).upper()
    exchange = str(order.get("exchange", "")).upper()
    quantity = _to_int(order.get("quantity"))
    price = _to_float(order.get("price"))
    return {
        "CANO": ACCOUNT_NO,
        "ACNT_PRDT_CD": ACCOUNT_PRODUCT_CODE,
        "OVRS_EXCG_CD": exchange,
        "PDNO": ticker,
        "ORD_QTY": str(quantity),
        "OVRS_ORD_UNPR": _format_price(price),
        "CTAC_TLNO": "",
        "MGCO_APTM_ODNO": "",
        "ORD_SVR_DVSN_CD": "0",
        "ORD_DVSN": "00",
    }


def preview_buy(ticker):
    ticker = ticker.upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", ticker):
        return False, "티커 형식이 잘못됐습니다."
    entry_context = _get_entry_context(ticker)
    if not entry_context:
        return False, f"{ticker}는 최근 S&P500/Russell2000 추천 종목이 아닙니다."

    try:
        holdings, _ = get_holdings()
        open_orders = get_open_orders()
        if any(item["ticker"] == ticker for item in holdings):
            return False, f"이미 보유 중인 종목입니다: {ticker}"
        if any(item["ticker"] == ticker for item in open_orders):
            return False, f"이미 주문 대기 중인 종목입니다: {ticker}"
        if len(holdings) + len(open_orders) >= MAX_OPEN_POSITIONS:
            return False, f"최대 {MAX_OPEN_POSITIONS}개까지 보유할 수 있습니다."

        quote = get_quote(ticker)
        buying_power = get_buying_power(ticker, quote["exchange"], quote["price"])
        total_equity = buying_power["cash"] + sum(item["value"] for item in holdings)
        invest_amount = total_equity * POSITION_SIZE_PCT / 100
        quantity = min(
            int(invest_amount // quote["price"]),
            buying_power["max_quantity"],
        )
        if buying_power["cash"] <= 0 or buying_power["max_quantity"] <= 0:
            return False, "한투 모의계좌의 해외주식 매수 가능 금액이 0원입니다."
        if quantity <= 0:
            return False, f"10% 비중으로는 {ticker} 1주를 살 수 없습니다."
        return True, {
            "ticker": ticker,
            "exchange": quote["exchange"],
            "price": quote["price"],
            "quantity": quantity,
            "amount": quantity * quote["price"],
            "universe": entry_context["universe"],
            "take_profit_pct": entry_context["take_profit_pct"],
            "stop_loss_pct": entry_context["stop_loss_pct"],
            "max_hold_days": entry_context["max_hold_days"],
            "scan_date": entry_context["scan_date"],
        }
    except BrokerError as exc:
        return False, str(exc)


def preview_sell(ticker):
    ticker = ticker.upper()
    try:
        holdings, _ = get_holdings()
        holding = next((item for item in holdings if item["ticker"] == ticker), None)
        if not holding:
            return False, f"한투 모의계좌에 보유 중이지 않습니다: {ticker}"
        if holding["available_quantity"] <= 0:
            return False, f"{ticker} 주문 가능한 수량이 없습니다."
        quote = get_quote(ticker)
        return True, {
            "ticker": ticker,
            "exchange": quote["exchange"],
            "price": quote["price"],
            "quantity": holding["available_quantity"],
            "entry_price": holding["entry_price"],
        }
    except BrokerError as exc:
        return False, str(exc)


def _place_order(order, side):
    if not ORDER_ENABLED:
        return False, "한투 모의주문이 잠겨 있습니다."
    session = get_us_trading_session()
    order_session = get_manual_order_session()
    if order_session == "closed":
        return False, f"미국주식 거래 가능 시간이 아닙니다. {us_trading_hours_label()}"

    ticker = str(order.get("ticker", "")).upper()
    exchange = str(order.get("exchange", "")).upper()
    quantity = _to_int(order.get("quantity"))
    price = _to_float(order.get("price"))
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", ticker):
        return False, "티커 형식이 잘못됐습니다."
    if exchange not in ALLOWED_ORDER_EXCHANGES or quantity <= 0 or price <= 0:
        return False, "주문 내용이 잘못됐습니다."

    try:
        if order_session == "daytime":
            payload = _request(
                "POST",
                "/uapi/overseas-stock/v1/trading/daytime-order",
                "TTTS6036U" if side == "buy" else "TTTS6037U",
                data=build_daytime_order_body(order),
            )
        elif order_session == "reservation":
            payload = _request(
                "POST",
                "/uapi/overseas-stock/v1/trading/order-resv",
                "VTTT3014U" if side == "buy" else "VTTT3016U",
                data=build_reservation_order_body(order),
            )
        else:
            payload = _request(
                "POST",
                "/uapi/overseas-stock/v1/trading/order",
                "VTTT1002U" if side == "buy" else "VTTT1006U",
                data=build_order_body(order, side),
            )
    except BrokerError as exc:
        return False, str(exc)

    output = payload.get("output") or {}
    order_no = (
        output.get("ODNO")
        or output.get("odno")
        or output.get("OVRS_RSVN_ODNO")
        or output.get("ovrs_rsvn_odno")
        or "확인 필요"
    )
    label = "매수" if side == "buy" else "매도"
    if side == "buy":
        _save_personal_signal_meta(order)
    if order_session == "daytime":
        title = "한투 모의주간주문 접수"
        note = "미국 주간거래 지정가 주문입니다. 체결 여부는 내 계좌에서 확인하세요."
    elif order_session == "reservation":
        title = "한투 모의예약주문 접수"
        if session == "daytime" and not DAYTIME_ORDER_ENABLED:
            note = "모의 주간주문 API가 공식 모의 샘플에 없어 예약주문으로 접수했습니다. 체결 여부는 내 계좌에서 확인하세요."
        else:
            note = "정규장 시작 시 전송되는 지정가 예약주문입니다. 체결 여부는 내 계좌에서 확인하세요."
    else:
        title = "한투 모의주문 접수"
        note = f"{SESSION_LABELS.get(order_session, order_session)} 지정가 주문입니다. 체결 여부는 내 계좌에서 확인하세요."
    return True, (
        f"[{title}]\n"
        f"{label}: {ticker} {quantity}주 @ ${price:.2f}\n"
        f"주문번호: {order_no}\n"
        f"{note}"
    )


def buy(order):
    return _place_order(order, "buy")


def sell(order):
    return _place_order(order, "sell")


def get_portfolio_status():
    try:
        holdings, summary = get_holdings()
        aapl_quote = get_quote("AAPL")
        buying_power = get_buying_power("AAPL", aapl_quote["exchange"], aapl_quote["price"])
        open_orders = get_open_orders()
    except BrokerError as exc:
        return {"error": str(exc)}, []

    cash = buying_power["cash"]
    reserved_order_value = sum(
        item.get("value", 0.0)
        for item in open_orders
        if item.get("side") == "buy"
    )
    total_equity = cash + sum(item["value"] for item in holdings) + reserved_order_value
    return {
        "current_cash": cash,
        "total_equity": total_equity,
        "total_pnl_pct": _to_float(summary.get("tot_pftrt")),
        "reserved_order_value": reserved_order_value,
        "open_orders": open_orders,
    }, holdings


def build_reservation_order_body(order):
    ticker = str(order.get("ticker", "")).upper()
    exchange = str(order.get("exchange", "")).upper()
    quantity = _to_int(order.get("quantity"))
    price = _to_float(order.get("price"))
    return {
        "CANO": ACCOUNT_NO,
        "ACNT_PRDT_CD": ACCOUNT_PRODUCT_CODE,
        "PDNO": ticker,
        "OVRS_EXCG_CD": exchange,
        "FT_ORD_QTY": str(quantity),
        "FT_ORD_UNPR3": _format_price(price),
        "ORD_SVR_DVSN_CD": "0",
        "ORD_DVSN": "00",
    }


def build_diagnostics(include_order_probe=False, probe_ticker="AAPL", probe_price=1.0, include_reservation_probe=False):
    regular_market_open = is_us_regular_market_open()
    trading_session = get_us_trading_session()
    manual_order_session = get_manual_order_session()
    trade_order_open = trading_session in ACTIVE_ORDER_SESSIONS
    reservation_open = is_us_reservation_order_open()
    diagnostics = {
        "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "base_url": BASE_URL,
        "account": f"{ACCOUNT_NO}-{ACCOUNT_PRODUCT_CODE}",
        "order_enabled": ORDER_ENABLED,
        "daytime_order_enabled": DAYTIME_ORDER_ENABLED,
        "market_open": trade_order_open,
        "manual_order_open": manual_order_session != "closed",
        "manual_order_session": manual_order_session,
        "manual_order_session_label": SESSION_LABELS.get(manual_order_session, manual_order_session),
        "regular_market_open": regular_market_open,
        "trading_session": trading_session,
        "trading_session_label": SESSION_LABELS.get(trading_session, trading_session),
        "trading_hours": us_trading_hours_label(),
        "reservation_order_open": reservation_open,
        "balances": {},
        "open_orders": {},
        "status": None,
        "positions": None,
        "buying_power": None,
        "order_probe": None,
        "reservation_order_probe": None,
    }

    try:
        for exchange in US_ORDER_EXCHANGES:
            payload = _get_balance_payload(exchange)
            diagnostics["balances"][exchange] = {
                "msg_cd": payload.get("msg_cd"),
                "msg1": payload.get("msg1"),
                "position_count": len(_as_list(payload.get("output1"))),
                "summary": payload.get("output2") or {},
            }
    except Exception as exc:
        diagnostics["balances_error"] = f"{type(exc).__name__}: {exc}"

    try:
        for exchange in US_ORDER_EXCHANGES:
            payload = _request(
                "GET",
                "/uapi/overseas-stock/v1/trading/inquire-nccs",
                "VTTS3018R",
                params={
                    "CANO": ACCOUNT_NO,
                    "ACNT_PRDT_CD": ACCOUNT_PRODUCT_CODE,
                    "OVRS_EXCG_CD": exchange,
                    "SORT_SQN": "DS",
                    "CTX_AREA_FK200": "",
                    "CTX_AREA_NK200": "",
                },
            )
            diagnostics["open_orders"][exchange] = {
                "msg_cd": payload.get("msg_cd"),
                "msg1": payload.get("msg1"),
                "order_count": len(_as_list(payload.get("output"))),
            }
    except Exception as exc:
        diagnostics["open_orders_error"] = f"{type(exc).__name__}: {exc}"

    try:
        status, positions = get_portfolio_status()
        diagnostics["status"] = status
        diagnostics["positions"] = positions
    except Exception as exc:
        diagnostics["status_error"] = f"{type(exc).__name__}: {exc}"

    try:
        quote = get_quote(probe_ticker)
        diagnostics["probe_quote"] = {
            key: value for key, value in quote.items()
            if key != "cached_at"
        }
        diagnostics["buying_power"] = get_buying_power(probe_ticker, quote["exchange"], quote["price"])
        order = {
            "ticker": probe_ticker,
            "exchange": quote["exchange"],
            "price": probe_price,
            "quantity": 1,
        }
        if include_order_probe:
            if trading_session in STANDARD_ORDER_SESSIONS:
                diagnostics["order_probe"] = _raw_api_call(
                    "POST",
                    "/uapi/overseas-stock/v1/trading/order",
                    "VTTT1002U",
                    data=build_order_body(order, "buy"),
                    include_hash=False,
                )
            else:
                diagnostics["order_probe"] = {
                    "skipped": True,
                    "msg1": f"{SESSION_LABELS.get(trading_session, trading_session)} 세션에서는 일반주문 probe를 실행하지 않습니다.",
                }
        if include_reservation_probe:
            if reservation_open:
                diagnostics["reservation_order_probe"] = _raw_api_call(
                    "POST",
                    "/uapi/overseas-stock/v1/trading/order-resv",
                    "VTTT3014U",
                    data=build_reservation_order_body(order),
                    include_hash=False,
                )
            else:
                diagnostics["reservation_order_probe"] = {
                    "skipped": True,
                    "msg1": "미국 예약주문 접수시간 아님. 예약주문 probe 안 함.",
                }
    except Exception as exc:
        diagnostics["probe_error"] = f"{type(exc).__name__}: {exc}"

    return diagnostics


def _normalize_now(now=None):
    if now is None:
        return datetime.datetime.now(tz=KST)
    if now.tzinfo is None:
        return now.replace(tzinfo=KST)
    return now


def _is_us_dst(now=None):
    return bool(_normalize_now(now).astimezone(EASTERN).dst())


def is_us_regular_market_open(now=None):
    local = _normalize_now(now).astimezone(EASTERN)
    return local.weekday() < 5 and datetime.time(9, 30) <= local.time() < datetime.time(16, 0)


def is_us_daytime_market_open(now=None):
    local = _normalize_now(now).astimezone(KST)
    end_time = datetime.time(17, 0) if _is_us_dst(now) else datetime.time(18, 0)
    return local.weekday() < 5 and datetime.time(10, 0) <= local.time() < end_time


def is_us_premarket_open(now=None):
    now = _normalize_now(now)
    local = now.astimezone(KST)
    ny_now = now.astimezone(EASTERN)
    start_time = datetime.time(17, 0) if _is_us_dst(now) else datetime.time(18, 0)
    end_time = datetime.time(22, 30) if _is_us_dst(now) else datetime.time(23, 30)
    return ny_now.weekday() < 5 and start_time <= local.time() < end_time


def is_us_aftermarket_open(now=None):
    now = _normalize_now(now)
    local = now.astimezone(KST)
    ny_now = now.astimezone(EASTERN)
    start_time = datetime.time(5, 0) if _is_us_dst(now) else datetime.time(6, 0)
    return ny_now.weekday() < 5 and start_time <= local.time() < datetime.time(7, 0)


def is_us_aftermarket_extended_open(now=None):
    now = _normalize_now(now)
    local = now.astimezone(KST)
    ny_now = now.astimezone(EASTERN)
    return ny_now.weekday() < 5 and datetime.time(7, 0) <= local.time() < datetime.time(9, 0)


def is_us_reservation_order_open(now=None):
    local = _normalize_now(now).astimezone(KST)
    end_time = datetime.time(22, 20) if _is_us_dst(now) else datetime.time(23, 20)
    settlement_start = datetime.time(16, 30)
    settlement_end = datetime.time(16, 45)
    if local.weekday() >= 5:
        return False
    if settlement_start <= local.time() < settlement_end:
        return False
    return datetime.time(10, 0) <= local.time() <= end_time


def get_us_trading_session(now=None):
    if is_us_daytime_market_open(now):
        return "daytime"
    if is_us_premarket_open(now):
        return "premarket"
    if is_us_regular_market_open(now):
        return "regular"
    if is_us_aftermarket_open(now):
        return "aftermarket"
    if is_us_aftermarket_extended_open(now):
        return "aftermarket_extended"
    if is_us_reservation_order_open(now):
        return "reservation"
    return "closed"


def get_manual_order_session(now=None):
    session = get_us_trading_session(now)
    if session == "daytime" and not DAYTIME_ORDER_ENABLED:
        if is_us_reservation_order_open(now):
            return "reservation"
        return "closed"
    return session


def is_us_trade_order_open(now=None):
    return get_us_trading_session(now) in ACTIVE_ORDER_SESSIONS


def us_trading_hours_label(now=None):
    if _is_us_dst(now):
        return "서머타임 기준 KST 주간 10:00~17:00, 프리 17:00~22:30, 정규 22:30~05:00, 애프터 05:00~09:00, 예약 10:00~22:20입니다."
    return "표준시간 기준 KST 주간 10:00~18:00, 프리 18:00~23:30, 정규 23:30~06:00, 애프터 06:00~09:00, 예약 10:00~23:20입니다."


def check_positions():
    if not is_us_trade_order_open():
        return []
    try:
        holdings, _ = get_holdings()
        open_tickers = {item["ticker"] for item in get_open_orders()}
    except BrokerError as exc:
        return [f"[자동매도 확인 실패]\n{exc}"]

    alerts = []
    for holding in holdings:
        ticker = holding["ticker"]
        if ticker in open_tickers or holding["entry_price"] <= 0:
            continue
        try:
            quote = get_quote(ticker)
        except BrokerError:
            continue
        pnl_pct = (quote["price"] / holding["entry_price"] - 1) * 100
        _, take_profit_pct, stop_loss_pct, max_hold_days, buy_date = _get_personal_strategy(ticker)
        should_sell = pnl_pct <= -stop_loss_pct or pnl_pct >= take_profit_pct
        if not should_sell and max_hold_days and buy_date:
            try:
                entry_dt = datetime.date.fromisoformat(buy_date)
                should_sell = (datetime.datetime.now(tz=KST).date() - entry_dt).days >= max_hold_days
            except ValueError:
                should_sell = False
        if should_sell:
            order = {
                "ticker": ticker,
                "exchange": quote["exchange"],
                "price": quote["price"],
                "quantity": holding["available_quantity"],
            }
            success, message = sell(order)
            if success:
                alerts.append(f"[자동매도]\n{message}")
            else:
                alerts.append(f"[자동매도 실패] {ticker}\n{message}")
    return alerts


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--daily-report-output")
    parser.add_argument("--diagnose-output")
    parser.add_argument("--include-order-probe", action="store_true")
    parser.add_argument("--include-reservation-probe", action="store_true")
    parser.add_argument("--probe-ticker", default="AAPL")
    parser.add_argument("--probe-price", type=float, default=1.0)
    args = parser.parse_args()
    if args.daily_report_output:
        status, positions = get_portfolio_status()
        with open(args.daily_report_output, "w", encoding="utf-8") as f:
            json.dump({
                "alerts": [],
                "status": status,
                "positions": positions,
            }, f, ensure_ascii=False)
    elif args.diagnose_output:
        payload = build_diagnostics(
            include_order_probe=args.include_order_probe,
            probe_ticker=args.probe_ticker.upper(),
            probe_price=args.probe_price,
            include_reservation_probe=args.include_reservation_probe,
        )
        with open(args.diagnose_output, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
