import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = str(BASE_DIR / 'journal.db')

def ensure_columns(cursor, table, columns):
    cursor.execute(f"PRAGMA table_info({table})")
    existing = {row[1] for row in cursor.fetchall()}
    for name, definition in columns.items():
        if name not in existing:
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

def initialize_db(verbose=True):
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    # 포트폴리오 (계좌) 상태 관리
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS portfolio (
            id INTEGER PRIMARY KEY,
            initial_capital REAL,
            current_cash REAL
        )
    ''')

    # 최초 실행 시 초기 자본 10만불 세팅
    cursor.execute('SELECT COUNT(*) FROM portfolio')
    if cursor.fetchone()[0] == 0:
        cursor.execute('''
            INSERT INTO portfolio (id, initial_capital, current_cash)
            VALUES (1, 100000.0, 100000.0)
        ''')

    # 현재 보유 포지션
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS positions (
            ticker TEXT PRIMARY KEY,
            entry_date TEXT,
            entry_price REAL,
            quantity INTEGER,
            max_high REAL,
            invested_amount REAL,
            sector TEXT,
            vix_at_entry REAL,
            industry TEXT,
            market_cap TEXT,
            pe_ratio REAL,
            rev_growth_yoy REAL,
            fifty_two_week_pos TEXT,
            scan_price REAL
        )
    ''')
    ensure_columns(cursor, 'positions', {
        'sector': 'TEXT',
        'vix_at_entry': 'REAL',
        'industry': 'TEXT',
        'market_cap': 'TEXT',
        'pe_ratio': 'REAL',
        'rev_growth_yoy': 'REAL',
        'fifty_two_week_pos': 'TEXT',
        'scan_price': 'REAL',
    })

    # 매매 완료 내역 (복기용)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS trade_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT,
            entry_date TEXT,
            exit_date TEXT,
            entry_price REAL,
            exit_price REAL,
            profit_pct REAL,
            mfe_pct REAL,
            result TEXT,
            vix_at_entry REAL,
            sector TEXT,
            industry TEXT,
            market_cap TEXT,
            pe_ratio REAL,
            rev_growth_yoy REAL,
            fifty_two_week_pos TEXT,
            scan_price REAL
        )
    ''')
    ensure_columns(cursor, 'trade_history', {
        'industry': 'TEXT',
        'market_cap': 'TEXT',
        'pe_ratio': 'REAL',
        'rev_growth_yoy': 'REAL',
        'fifty_two_week_pos': 'TEXT',
        'scan_price': 'REAL',
    })
    
    # 스캔 결과 임시 저장소 (매수 대기용)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS scan_results (
            ticker TEXT PRIMARY KEY,
            scan_date TEXT,
            close_price REAL,
            sector TEXT,
            industry TEXT,
            market_cap TEXT,
            pe_ratio REAL,
            rev_growth_yoy REAL,
            fifty_two_week_pos TEXT,
            universe TEXT DEFAULT 'S&P500',
            take_profit_pct REAL DEFAULT 57,
            stop_loss_pct REAL DEFAULT 14,
            relative_strength_26w REAL,
            benchmark_ticker TEXT,
            max_hold_days INTEGER
        )
    ''')
    ensure_columns(cursor, 'scan_results', {
        'universe': "TEXT DEFAULT 'S&P500'",
        'take_profit_pct': 'REAL DEFAULT 57',
        'stop_loss_pct': 'REAL DEFAULT 14',
        'relative_strength_26w': 'REAL',
        'benchmark_ticker': 'TEXT',
        'max_hold_days': 'INTEGER',
    })

    # 리딩방 모드: 금액 없이 "추천 후 샀다고 가정"한 현재 신호
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS signal_positions (
            ticker TEXT PRIMARY KEY,
            entry_date TEXT,
            entry_price REAL,
            max_high REAL,
            sector TEXT,
            industry TEXT,
            market_cap TEXT,
            pe_ratio REAL,
            rev_growth_yoy REAL,
            fifty_two_week_pos TEXT,
            chart_path TEXT,
            universe TEXT DEFAULT 'S&P500',
            take_profit_pct REAL DEFAULT 57,
            stop_loss_pct REAL DEFAULT 14,
            relative_strength_26w REAL,
            benchmark_ticker TEXT,
            max_hold_days INTEGER
        )
    ''')
    ensure_columns(cursor, 'signal_positions', {
        'universe': "TEXT DEFAULT 'S&P500'",
        'take_profit_pct': 'REAL DEFAULT 57',
        'stop_loss_pct': 'REAL DEFAULT 14',
        'relative_strength_26w': 'REAL',
        'benchmark_ticker': 'TEXT',
        'max_hold_days': 'INTEGER',
    })

    # 리딩방 모드: 종료된 추천 기록
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS signal_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT,
            entry_date TEXT,
            exit_date TEXT,
            entry_price REAL,
            exit_price REAL,
            profit_pct REAL,
            mfe_pct REAL,
            result TEXT,
            sector TEXT,
            industry TEXT,
            market_cap TEXT,
            pe_ratio REAL,
            rev_growth_yoy REAL,
            fifty_two_week_pos TEXT,
            universe TEXT DEFAULT 'S&P500',
            take_profit_pct REAL DEFAULT 57,
            stop_loss_pct REAL DEFAULT 14,
            relative_strength_26w REAL,
            benchmark_ticker TEXT,
            max_hold_days INTEGER
        )
    ''')
    ensure_columns(cursor, 'signal_history', {
        'universe': "TEXT DEFAULT 'S&P500'",
        'take_profit_pct': 'REAL DEFAULT 57',
        'stop_loss_pct': 'REAL DEFAULT 14',
        'relative_strength_26w': 'REAL',
        'benchmark_ticker': 'TEXT',
        'max_hold_days': 'INTEGER',
    })

    conn.commit()
    conn.close()
    if verbose:
        print("✅ 데이터베이스 초기화 완료 (Paper Trading DB)")

if __name__ == '__main__':
    initialize_db()
