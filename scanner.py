import argparse
import json
import os
import yfinance as yf
import pandas as pd
import requests
import resource
import sqlite3
import time
from dotenv import load_dotenv

os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")

import matplotlib
matplotlib.use('Agg') # UI 없이 이미지 저장용
import mplfinance as mpf
import matplotlib.pyplot as plt
from datetime import datetime
from io import StringIO
import database_setup

BASE_DIR = database_setup.BASE_DIR
DB_PATH = database_setup.DB_PATH
CHART_DIR = BASE_DIR / 'charts'
YF_CACHE_DIR = BASE_DIR / 'runtime' / 'yfinance_cache'

CHART_DIR.mkdir(exist_ok=True)
YF_CACHE_DIR.mkdir(parents=True, exist_ok=True)
yf.set_tz_cache_location(str(YF_CACHE_DIR))
load_dotenv(BASE_DIR / ".env")

SP500_UNIVERSE = "S&P500"
RUSSELL2000_UNIVERSE = "Russell2000"
SP500_MIN_AVG_WEEKLY_VOLUME = int(os.getenv("SP500_MIN_AVG_WEEKLY_VOLUME", "2500000"))
RUSSELL_MIN_AVG_WEEKLY_VOLUME = int(os.getenv("RUSSELL_MIN_AVG_WEEKLY_VOLUME", "1000000"))
SP500_TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "57"))
SP500_STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "14"))
RUSSELL_TAKE_PROFIT_PCT = float(os.getenv("RUSSELL_TAKE_PROFIT_PCT", "80"))
RUSSELL_STOP_LOSS_PCT = float(os.getenv("RUSSELL_STOP_LOSS_PCT", "18"))
SP500_MAX_HOLD_DAYS = int(os.getenv("MAX_HOLD_DAYS", "168"))
RUSSELL_MAX_HOLD_DAYS = int(os.getenv("RUSSELL_MAX_HOLD_DAYS", str(SP500_MAX_HOLD_DAYS)))
RELATIVE_STRENGTH_WEEKS = int(os.getenv("RELATIVE_STRENGTH_WEEKS", "26"))
MAX_RELATIVE_STRENGTH_CANDIDATES = int(os.getenv("MAX_RELATIVE_STRENGTH_CANDIDATES", "10"))

IWM_HOLDINGS_URL = (
    "https://www.ishares.com/ch/professionelle-anleger/de/produkte/239710/"
    "ishares-russell-2000-etf/1495092304805.ajax"
    "?fileType=csv&fileName=IWM_holdings&dataType=fund"
)

def get_sp500_tickers():
    try:
        url = 'https://en.wikipedia.org/wiki/List_of_S%26P_500_companies'
        headers = {'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36'}
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        table = pd.read_html(StringIO(resp.text))[0]
        return [t.replace('.', '-') for t in table['Symbol'].tolist()]
    except Exception as e:
        print(f"S&P 500 크롤링 실패: {e}")
        return []

def get_russell2000_tickers():
    try:
        headers = {'User-Agent': 'Mozilla/5.0'}
        resp = requests.get(IWM_HOLDINGS_URL, headers=headers, timeout=30)
        resp.raise_for_status()
        lines = resp.text.lstrip("\ufeff").splitlines()

        header_idx = None
        for idx, line in enumerate(lines):
            if line.startswith("Ticker,") or line.startswith("Emittententicker,"):
                header_idx = idx
                break
        if header_idx is None:
            raise RuntimeError("IWM holdings CSV header not found")

        table = pd.read_csv(StringIO("\n".join(lines[header_idx:])))
        ticker_col = "Ticker" if "Ticker" in table.columns else "Emittententicker"
        asset_col = "Asset Class" if "Asset Class" in table.columns else "Anlageklasse"
        if asset_col in table.columns:
            table = table[table[asset_col].astype(str).str.lower().isin(["equity", "aktien"])]

        tickers = []
        for raw in table[ticker_col].dropna().astype(str):
            ticker = raw.strip().replace(".", "-").upper()
            if not ticker or ticker == "-" or " " in ticker:
                continue
            if ticker.endswith("=") or ticker in {"USD", "CASH"}:
                continue
            tickers.append(ticker)
        return sorted(set(tickers))
    except Exception as e:
        print(f"Russell 2000 목록 수집 실패: {e}")
        return []

def calculate_ichimoku(df):
    high_9 = df['High'].rolling(9).max()
    low_9 = df['Low'].rolling(9).min()
    tenkan = (high_9 + low_9) / 2
    
    high_26 = df['High'].rolling(26).max()
    low_26 = df['Low'].rolling(26).min()
    kijun = (high_26 + low_26) / 2
    
    span_a_projected = (tenkan + kijun) / 2
    span_a = span_a_projected.shift(26)
    
    high_52 = df['High'].rolling(52).max()
    low_52 = df['Low'].rolling(52).min()
    span_b_projected = (high_52 + low_52) / 2
    span_b = span_b_projected.shift(26)
    
    df['cloud_top'] = pd.concat([span_a, span_b], axis=1).max(axis=1)
    df['cloud_bottom'] = pd.concat([span_a, span_b], axis=1).min(axis=1)
    df['span_a'] = span_a
    df['span_b'] = span_b
    df['span_a_projected'] = span_a_projected
    df['span_b_projected'] = span_b_projected
    return df

def draw_cloud(ax, x_values, span_a, span_b):
    span_a = pd.Series(span_a, dtype=float)
    span_b = pd.Series(span_b, dtype=float)
    valid = span_a.notna() & span_b.notna()
    if not valid.any():
        return
    bullish = valid & (span_a >= span_b)
    bearish = valid & (span_a < span_b)
    ax.plot(x_values, span_a.values, color='#2ca02c', linewidth=0.8, alpha=0.75)
    ax.plot(x_values, span_b.values, color='#d62728', linewidth=0.8, alpha=0.75)
    ax.fill_between(
        x_values,
        span_a.values,
        span_b.values,
        where=bullish.values,
        color='#2ca02c',
        alpha=0.18,
        interpolate=True,
    )
    ax.fill_between(
        x_values,
        span_a.values,
        span_b.values,
        where=bearish.values,
        color='#d62728',
        alpha=0.18,
        interpolate=True,
    )

def generate_chart(ticker, df):
    # 최근 100주 데이터만 시각화
    plot_df = df.tail(100).copy()
    chart_path = CHART_DIR / f"{ticker}_{datetime.now().strftime('%Y%m%d')}.png"

    fig, axes = mpf.plot(
        plot_df,
        type='candle',
        style='yahoo',
        title=f"{ticker} Weekly Ichimoku",
        returnfig=True,
        ylabel='Price',
    )
    ax = axes[0]
    historical_x = list(range(len(plot_df)))
    draw_cloud(ax, historical_x, plot_df['span_a'], plot_df['span_b'])

    future_span_a = df['span_a_projected'].tail(26).reset_index(drop=True)
    future_span_b = df['span_b_projected'].tail(26).reset_index(drop=True)
    future_x = list(range(len(plot_df), len(plot_df) + len(future_span_a)))
    draw_cloud(ax, future_x, future_span_a, future_span_b)
    ax.set_xlim(-1, len(plot_df) + len(future_span_a))
    fig.savefig(chart_path, bbox_inches='tight', pad_inches=0.04)
    plt.close(fig)
    
    return str(chart_path)

def check_revenue_growth(ticker):
    try:
        stock = yf.Ticker(ticker)
        income_stmt = stock.quarterly_income_stmt
        if income_stmt.empty or 'Total Revenue' not in income_stmt.index:
            return False, 0.0
        
        revenues = income_stmt.loc['Total Revenue'].dropna().sort_index(ascending=False)
        if len(revenues) < 5:
            return False, 0.0

        recent_quarter = revenues.iloc[0]
        year_ago_quarter = revenues.iloc[4]
        if year_ago_quarter == 0:
            return False, 0.0

        growth_pct = ((recent_quarter / year_ago_quarter) - 1.0) * 100
        return growth_pct >= 0, growth_pct
    except Exception as e:
        print(f"매출 검증 실패 ({ticker}): {e}")
        return False, 0.0

def get_company_info(ticker):
    try:
        stock = yf.Ticker(ticker)
        info = stock.info
        return {
            'sector': info.get('sector', 'Unknown'),
            'industry': info.get('industry', 'Unknown'),
            'marketCap': info.get('marketCap', 0),
            'trailingPE': info.get('trailingPE', 0.0),
            'fiftyTwoWeekHigh': info.get('fiftyTwoWeekHigh', 0.0),
            'fiftyTwoWeekLow': info.get('fiftyTwoWeekLow', 0.0)
        }
    except:
        return {}

def normalize_weekly_data(df):
    if df.empty:
        return df
    if isinstance(df.columns, pd.MultiIndex):
        required = ['Close', 'High', 'Low', 'Volume']
        first_try = df.droplevel(1, axis=1)
        if set(required).issubset(first_try.columns):
            df = first_try
        else:
            df = df.droplevel(0, axis=1)
    required = ['Close', 'High', 'Low', 'Volume']
    if not set(required).issubset(df.columns):
        return pd.DataFrame()
    return df.dropna(subset=required)

def download_benchmark_weekly(ticker):
    data = yf.download(
        ticker,
        period="2y",
        interval="1wk",
        progress=False,
        auto_adjust=False,
    )
    return normalize_weekly_data(data)

def weekly_return_pct(df, weeks=RELATIVE_STRENGTH_WEEKS):
    if df.empty or len(df) <= weeks:
        return None
    base = float(df['Close'].iloc[-weeks - 1])
    current = float(df['Close'].iloc[-1])
    if base <= 0:
        return None
    return ((current / base) - 1.0) * 100

def relative_strength_26w(df, benchmark_df):
    stock_ret = weekly_return_pct(df)
    benchmark_ret = weekly_return_pct(benchmark_df)
    if stock_ret is None or benchmark_ret is None:
        return None
    return stock_ret - benchmark_ret

def download_weekly_data(tickers, chunk_size=100):
    downloaded = {}
    chunks = [tickers[i:i + chunk_size] for i in range(0, len(tickers), chunk_size)]
    for idx, chunk in enumerate(chunks, start=1):
        print(f"  -> 데이터 다운로드 {idx}/{len(chunks)} ({len(chunk)}개)")
        data = yf.download(
            chunk,
            period="2y",
            interval="1wk",
            group_by='ticker',
            threads=8,
            progress=False,
            auto_adjust=False,
        )
        for ticker in chunk:
            try:
                raw = data.copy() if len(chunk) == 1 else data[ticker].copy()
                df = normalize_weekly_data(raw)
                if not df.empty:
                    downloaded[ticker] = df
            except Exception:
                continue
        time.sleep(1)
    return downloaded

def clear_scan_results(universe=None):
    conn = sqlite3.connect(DB_PATH)
    if universe:
        conn.execute("DELETE FROM scan_results WHERE universe = ?", (universe,))
    else:
        conn.execute("DELETE FROM scan_results")
    conn.commit()
    conn.close()

def scan_universe(
    tickers,
    universe,
    min_avg_weekly_volume,
    take_profit_pct,
    stop_loss_pct,
    max_hold_days,
    benchmark_ticker,
):
    if not tickers:
        print(f"[{universe}] 티커 목록이 비어있습니다.")
        return []

    print(f"[{universe}] {len(tickers)}개 종목 스캔 시작")
    data = download_weekly_data(tickers)
    benchmark_df = download_benchmark_weekly(benchmark_ticker)
    candidates = []
    results = []
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    for ticker in tickers:
        try:
            df = data.get(ticker, pd.DataFrame()).copy()
            if df.empty or len(df) < 80:
                continue

            avg_vol = df['Volume'].rolling(20).mean()
            if pd.isna(avg_vol.iloc[-1]) or avg_vol.iloc[-1] < min_avg_weekly_volume:
                continue

            df = calculate_ichimoku(df)
            close = float(df['Close'].iloc[-1])
            prev_close = float(df['Close'].iloc[-2])
            cloud_top = float(df['cloud_top'].iloc[-1])
            prev_cloud_top = float(df['cloud_top'].iloc[-2])

            if pd.isna(cloud_top) or pd.isna(prev_cloud_top):
                continue

            if prev_close <= prev_cloud_top and close > cloud_top:
                print(f"[{universe}] 돌파 포착: {ticker}")
                rs26 = relative_strength_26w(df, benchmark_df)
                if rs26 is None:
                    print(f"  -> 상대강도 계산 실패로 제외")
                    continue
                candidates.append({
                    'ticker': ticker,
                    'close': close,
                    'df': df,
                    'relative_strength_26w': rs26,
                })

        except Exception as e:
            print(f"[{universe}] 처리 실패 {ticker}: {e}")
            continue

    candidates.sort(key=lambda item: item['relative_strength_26w'], reverse=True)
    print(
        f"[{universe}] 상대강도 상위 {MAX_RELATIVE_STRENGTH_CANDIDATES}/{len(candidates)}개 사용 "
        f"(기준 {benchmark_ticker})"
    )

    for candidate in candidates:
        if len(results) >= MAX_RELATIVE_STRENGTH_CANDIDATES:
            break
        ticker = candidate['ticker']
        close = candidate['close']
        df = candidate['df']
        rs26 = candidate['relative_strength_26w']
        try:
            print(f"[{universe}] 후보 확정: {ticker} RS26 {rs26:+.2f}%")
            is_growth, growth_pct = check_revenue_growth(ticker)
            if not is_growth:
                print(f"  -> 매출 역성장(또는 데이터 부족)으로 제외: {growth_pct:.2f}%")
                continue

            info = get_company_info(ticker)
            low52 = info.get('fiftyTwoWeekLow', 0)
            high52 = info.get('fiftyTwoWeekHigh', 0)
            pos_pct = 0.0
            if high52 > low52:
                pos_pct = ((close - low52) / (high52 - low52)) * 100
            pos_str = f"52주 최저~최고의 {pos_pct:.1f}% 지점"

            market_cap = info.get('marketCap', 0)
            market_cap_str = f"${market_cap / 1_000_000_000:.1f}B" if market_cap else "N/A"
            chart_path = generate_chart(ticker, df)

            scan_item = {
                'ticker': ticker,
                'close': close,
                'sector': info.get('sector', 'Unknown'),
                'industry': info.get('industry', 'Unknown'),
                'market_cap': market_cap_str,
                'pe': info.get('trailingPE', 0.0),
                'rev_growth': growth_pct,
                'pos_52w': pos_str,
                'chart_path': chart_path,
                'universe': universe,
                'take_profit_pct': take_profit_pct,
                'stop_loss_pct': stop_loss_pct,
                'relative_strength_26w': rs26,
                'benchmark_ticker': benchmark_ticker,
                'max_hold_days': max_hold_days,
            }
            results.append(scan_item)

            cursor.execute('''
                INSERT OR REPLACE INTO scan_results (
                    ticker, scan_date, close_price, sector, industry, market_cap,
                    pe_ratio, rev_growth_yoy, fifty_two_week_pos, universe,
                    take_profit_pct, stop_loss_pct, relative_strength_26w,
                    benchmark_ticker, max_hold_days
                )
                VALUES (?, date('now'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                ticker, close, info.get('sector', 'Unknown'), info.get('industry', 'Unknown'),
                market_cap_str, info.get('trailingPE', 0.0), growth_pct, pos_str,
                universe, take_profit_pct, stop_loss_pct, rs26, benchmark_ticker, max_hold_days,
            ))

        except Exception as e:
            print(f"[{universe}] 처리 실패 {ticker}: {e}")
            continue

    conn.commit()
    conn.close()
    print(f"[{universe}] 스캔 완료. 총 {len(results)}개 종목 발굴.")
    return results

def run_weekly_scan():
    print(f"[{datetime.now()}] S&P500 주간 스캔 시작")
    database_setup.initialize_db(verbose=False)
    clear_scan_results(SP500_UNIVERSE)
    results = scan_universe(
        get_sp500_tickers(),
        SP500_UNIVERSE,
        SP500_MIN_AVG_WEEKLY_VOLUME,
        SP500_TAKE_PROFIT_PCT,
        SP500_STOP_LOSS_PCT,
        SP500_MAX_HOLD_DAYS,
        "SPY",
    )
    print(f"[{datetime.now()}] S&P500 주간 스캔 완료. 총 {len(results)}개 종목 발굴.")
    return results

def run_combined_weekly_scan():
    print(f"[{datetime.now()}] 통합 주간 스캔 시작")
    database_setup.initialize_db(verbose=False)
    clear_scan_results()

    sp500_tickers = get_sp500_tickers()
    sp500_set = set(sp500_tickers)
    results = scan_universe(
        sp500_tickers,
        SP500_UNIVERSE,
        SP500_MIN_AVG_WEEKLY_VOLUME,
        SP500_TAKE_PROFIT_PCT,
        SP500_STOP_LOSS_PCT,
        SP500_MAX_HOLD_DAYS,
        "SPY",
    )

    russell_tickers = [ticker for ticker in get_russell2000_tickers() if ticker not in sp500_set]
    results.extend(scan_universe(
        russell_tickers,
        RUSSELL2000_UNIVERSE,
        RUSSELL_MIN_AVG_WEEKLY_VOLUME,
        RUSSELL_TAKE_PROFIT_PCT,
        RUSSELL_STOP_LOSS_PCT,
        RUSSELL_MAX_HOLD_DAYS,
        "IWM",
    ))

    print(f"[{datetime.now()}] 통합 주간 스캔 완료. 총 {len(results)}개 종목 발굴.")
    return results

def generate_ticker_chart(ticker):
    ticker = ticker.upper()
    data = yf.download(
        ticker,
        period="2y",
        interval="1wk",
        progress=False,
        auto_adjust=False,
    )
    df = normalize_weekly_data(data)
    if df.empty or len(df) < 80:
        return {
            "ticker": ticker,
            "chart_path": None,
            "error": "차트를 만들 데이터가 부족합니다.",
        }

    df = calculate_ichimoku(df)
    return {
        "ticker": ticker,
        "chart_path": generate_chart(ticker, df),
        "error": None,
    }

def raise_open_file_limit():
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(max(soft, 16384), hard), hard))

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output")
    parser.add_argument("--sp500-output")
    parser.add_argument("--chart")
    parser.add_argument("--chart-output")
    args = parser.parse_args()
    raise_open_file_limit()
    if args.chart:
        chart_result = generate_ticker_chart(args.chart)
        if not args.chart_output:
            raise ValueError("--chart-output is required with --chart")
        with open(args.chart_output, "w", encoding="utf-8") as f:
            json.dump(chart_result, f, ensure_ascii=False)
    elif args.sp500_output:
        scan_results = run_weekly_scan()
        with open(args.sp500_output, "w", encoding="utf-8") as f:
            json.dump(scan_results, f, ensure_ascii=False)
    else:
        scan_results = run_combined_weekly_scan()
    if args.output and not args.chart and not args.sp500_output:
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(scan_results, f, ensure_ascii=False)
