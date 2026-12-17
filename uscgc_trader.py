# uscgc gold trader

import os
import sqlite3
import time
from datetime import datetime, time as dt_time, timezone

from dotenv import load_dotenv
import numpy as np
import pandas as pd
from trading_ig import IGService

import models.indicators as indicators
import models.prices as prices
import models.setup as setup
import models.trade_executor as trade_executor
import models.trades as trades
import models.user as user

load_dotenv()

# Constants
EPIC = 'CS.D.USCGC.TODAY.IP'
DB_PATH = 'btbot.db'
TIMEFRAME = '5MINUTE'
BAR_SECONDS = 5 * 60

BUY_SIZE = '0.05'
SELL_SIZE = '0.05'
FIXED_STOP = 12       # points
BREAK_EVEN_GAIN = 8   # points before moving stop to entry
TRAIL_DISTANCE = 6    # points behind favorable price once at/past break-even
COOLDOWN_SECONDS = 30 * 60
MAX_BARS_IN_TRADE = 20

# Time windows for trading (UTC)
TRADING_WINDOWS = [
    (dt_time(8, 30), dt_time(16, 0)),  # US open
    (dt_time(18, 0), dt_time(20, 0)),  # Post-settlement drift
]

usr = user.User()
price = prices.Prices()
ind = indicators.Indicators()
te = trade_executor.TradeExecutor()
trades_model = trades.Trades()

# DB setup
setup.create_trades_table()
setup.create_trading_check_table()
setup.update_trades_table()


def to_utc_datetime(val) -> datetime:
    """Normalize a pandas Timestamp, datetime, or ISO string to timezone-aware UTC."""
    ts = pd.Timestamp(val)
    if ts.tzinfo is None:
        ts = ts.tz_localize(timezone.utc)
    else:
        ts = ts.tz_convert(timezone.utc)
    return ts.to_pydatetime()


def is_within_trading_windows(ts) -> bool:
    """Check if given timestamp is within allowed UTC trading windows."""
    utc_dt = to_utc_datetime(ts)
    t = utc_dt.time()
    return any(start <= t < end for start, end in TRADING_WINDOWS)


def get_last_trade_record(epic: str):
    """Fetch the most recent trade record (trade_date, dealId) for an epic."""
    with sqlite3.connect(DB_PATH) as db:
        c = db.cursor()
        c.execute(
            """
            SELECT trade_date, dealId
            FROM trade_data
            WHERE epic = ?
            ORDER BY datetime(trade_date) DESC
            LIMIT 1
            """,
            (epic,),
        )
        return c.fetchone()


def last_trade_time(epic: str):
    row = get_last_trade_record(epic)
    if not row or not row[0]:
        return None
    return to_utc_datetime(row[0])


def estimate_bars_held(open_pos: dict, latest_bar_time: datetime) -> int:
    """Estimate elapsed 5-minute bars since trade entry from trade_data."""
    row = get_last_trade_record(EPIC)
    if not row or not row[0]:
        return 0

    entry_dt = to_utc_datetime(row[0])
    elapsed_seconds = max(0.0, (latest_bar_time - entry_dt).total_seconds())
    return int(elapsed_seconds // BAR_SECONDS)


def candle_has_long_lower_wick(row) -> bool:
    """Detect if candle has a long lower wick relative to body."""
    body = abs(row['close'] - row['open'])
    lower_wick = (
        row['open'] - row['low']
        if row['close'] >= row['open']
        else row['close'] - row['low']
    )
    return lower_wick > 1.5 * body and lower_wick > 0.5


def candle_has_long_upper_wick(row) -> bool:
    """Detect if candle has a long upper wick relative to body."""
    body = abs(row['close'] - row['open'])
    upper_wick = (
        row['high'] - row['close']
        if row['close'] >= row['open']
        else row['high'] - row['open']
    )
    return upper_wick > 1.5 * body and upper_wick > 0.5


def create_ig_session() -> IGService:
    ig_service = usr.login_ig(
        IGService,
        os.getenv('IDENTIFIER'),
        os.getenv('PASSWORD'),
        os.getenv('API_KEY'),
        acc_type=os.getenv('ACC_TYPE'),
    )
    ig_service.create_session()
    return ig_service


def record_trade(trade: dict, rsi_val):
    required_keys = ('epic', 'date', 'direction', 'dealId', 'dealStatus', 'level', 'size')
    if not isinstance(trade, dict) or not all(k in trade for k in required_keys):
        print(f"[GOLD TRADER] Unexpected trade response, skipping DB insert: {trade}")
        return

    trade_dt_utc = to_utc_datetime(trade['date']).isoformat()
    with sqlite3.connect(DB_PATH) as db:
        c = db.cursor()
        c.execute(
            """
            INSERT INTO trade_data
            (epic, trade_date, trade_type, dealId, dealStatus, price, stake, rsi, pnl)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trade['epic'],
                trade_dt_utc,
                trade['direction'],
                trade['dealId'],
                trade['dealStatus'],
                trade['level'],
                trade['size'],
                float(rsi_val) if pd.notna(rsi_val) else None,
                0,
            ),
        )
        db.commit()


def update_stop_if_needed(ig_service: IGService, open_pos: dict, current_price: float):
    """Move stop to break-even at +BREAK_EVEN_GAIN, then trail by TRAIL_DISTANCE."""
    direction = open_pos.get('direction')
    entry = open_pos.get('level')
    stop = open_pos.get('stopLevel')
    deal_id = open_pos.get('dealId')
    df_recent = price.load_ohlc(EPIC, TIMEFRAME, records=100)
    latest_bar = df_recent.iloc[-1]
    latest_bar_time = to_utc_datetime(latest_bar['date'])
    bars_held = estimate_bars_held(open_pos, latest_bar_time)

    if direction not in ('BUY', 'SELL') or entry is None or not deal_id:
        return

    entry = float(entry)
    current_price = float(current_price)
    current_stop = float(stop) if stop is not None else None
    new_stop = None

    if direction == 'BUY':
        profit_pts = current_price - entry
        if profit_pts >= BREAK_EVEN_GAIN:
            # Break-even floor, then trail behind current price once past break-even
            desired_stop = max(entry, current_price - 1+(1/0.025*bars_held)*TRAIL_DISTANCE)
            if current_stop is None or desired_stop > current_stop:
                new_stop = desired_stop

    elif direction == 'SELL':
        profit_pts = entry - current_price
        if profit_pts >= BREAK_EVEN_GAIN:
            # Break-even ceiling, then trail above current price once past break-even
            desired_stop = min(entry, current_price + TRAIL_DISTANCE)
            if current_stop is None or desired_stop < current_stop:
                new_stop = desired_stop

    if new_stop is not None:
        ig_service.update_open_position(
            limit_level=None,
            stop_level=round(new_stop, 2),
            deal_id=deal_id,
        )


def manage_open_position(ig_service: IGService, open_pos: dict):
    df_recent = price.load_ohlc(EPIC, TIMEFRAME, records=100)
    if df_recent is None or df_recent.empty:
        return

    df_recent = df_recent.copy()
    df_recent['date'] = pd.to_datetime(df_recent['date'])
    df_recent = df_recent.sort_values(by='date', ascending=True)

    latest_bar = df_recent.iloc[-1]
    current_price = latest_bar['close']
    latest_bar_time = to_utc_datetime(latest_bar['date'])

    update_stop_if_needed(ig_service, open_pos, current_price)

    bars_held = estimate_bars_held(open_pos, latest_bar_time)
    if bars_held >= MAX_BARS_IN_TRADE:
        te.close_trade(ig_service, open_pos['dealId'])


def process_epic(ig_service: IGService, positions: list):
    open_pos = next((p for p in positions if p.get('epic') == EPIC), None)

    if open_pos is not None:
        manage_open_position(ig_service, open_pos)
        return

    now_utc = datetime.now(timezone.utc)
    lt = last_trade_time(EPIC)

    df = price.load_ohlc(EPIC, TIMEFRAME)
    if df is None or df.empty:
        return

    df = df.copy()
    df['date'] = pd.to_datetime(df['date'])
    df = df.sort_values(by='date', ascending=True)

    # Calculate indicators
    df = ind.calculate_rsi(df, 14)
    df = ind.add_bollinger_bands(df, 20, 2)
    df = ind.add_atr(df, 14)

    last = df.iloc[-1]
    if pd.isna(last.get('rsi')) or pd.isna(last.get('bb_lower')) or pd.isna(last.get('bb_upper')):
        return

    atr = last['atr'] if 'atr' in last and pd.notna(last['atr']) else None
    if atr is not None and (atr > 15 or atr < 3):
        return

    in_window = is_within_trading_windows(last['date'])
    can_trade = lt is None or (now_utc - lt).total_seconds() > COOLDOWN_SECONDS

    buy_signal = (
        last['rsi'] < 30
        and last['close'] < last['bb_lower']
        and candle_has_long_lower_wick(last)
    )
    sell_signal = (
        last['rsi'] > 70
        and last['close'] > last['bb_upper']
        and candle_has_long_upper_wick(last)
    )

    if in_window and can_trade and (buy_signal or sell_signal):
        direction = 'BUY' if buy_signal else 'SELL'
        size = BUY_SIZE if direction == 'BUY' else SELL_SIZE

        trade = te.open_trade(
            ig_service,
            EPIC,
            expiry='DFB',
            direction=direction,
            size=size,
            order_type='MARKET',
            currency_code='GBP',
            guaranteed_stop=False,
            force_open=True,
            stop_distance=FIXED_STOP,
        )
        record_trade(trade, last['rsi'])


def is_session_error(err: Exception) -> bool:
    msg = str(err).lower()
    return any(
        token in msg
        for token in (
            'client-token',
            'security-token',
            'session',
            'oauth',
            '401',
            'unauthenticated',
            'token expired',
        )
    )


def main_loop():
    ig_service = create_ig_session()

    while True:
        try:
            positions = ig_service.fetch_open_positions()
            pos_list = (
                positions.to_dict(orient='records')
                if hasattr(positions, 'to_dict')
                else (positions or [])
            )

            process_epic(ig_service, pos_list)
            time.sleep(30)

        except Exception as e:
            print(f"[GOLD TRADER] Error: {e}")
            if is_session_error(e):
                try:
                    ig_service = create_ig_session()
                    print("[GOLD TRADER] Re-authenticated IG session.")
                except Exception as auth_err:
                    print(f"[GOLD TRADER] Session refresh failed: {auth_err}")
            time.sleep(10)


if __name__ == '__main__':
    main_loop()