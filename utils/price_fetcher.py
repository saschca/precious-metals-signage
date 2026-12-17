"""Price fetcher — thread-safe yfinance integration with previous-close daily change and FX fallbacks."""

import logging
import math
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd
import yfinance as yf

from utils.db import db_session

logger = logging.getLogger('signage')

METAL_TICKERS = {
    'Gold': 'GC=F',
    'Silver': 'SI=F',
    'Platinum': 'PL=F',
    'Palladium': 'PA=F',
}
METAL_ORDER = ['GC=F', 'SI=F', 'PL=F', 'PA=F']
FX_TICKERS = ['CADUSD=X', 'EURUSD=X']

# Shared lock serializing ALL yfinance downloads across price fetcher and chart routes.
# yfinance uses process-global shared state (_DFS) that corrupts under concurrent calls.
yfinance_lock = threading.Lock()

# Track consecutive failures and last known good EUR rate
_state_lock = threading.Lock()
_consecutive_failures = 0
_last_error = None
_last_known_usd_eur = None

try:
    _MARKET_TZ = ZoneInfo('America/New_York')
    _HAS_MARKET_TZ = True
except ZoneInfoNotFoundError:
    _MARKET_TZ = timezone.utc
    _HAS_MARKET_TZ = False

# COMEX/Globex metals futures reopen at 18:00 US/Eastern, and Yahoo dates that
# evening session as the NEXT trading day (the daily bar for day D opens at
# 18:00 ET on D-1). Intraday ticks at or after this hour belong to tomorrow's bar.
FUTURES_SESSION_ROLL_HOUR = 18


def get_failure_status():
    """Return (consecutive_failures, last_error_message)."""
    with _state_lock:
        return _consecutive_failures, _last_error


def _to_market_date(ts):
    """Normalize a pandas Timestamp / datetime to the COMEX trading date it belongs to.

    Timezone-aware intraday timestamps from 18:00 US/Eastern onward roll to the
    next calendar day, matching how Yahoo dates futures daily bars. Naive
    timestamps (Yahoo daily bars) are already trading dates.
    """
    if getattr(ts, 'tzinfo', None) is not None:
        local = ts.astimezone(_MARKET_TZ)
        trading_date = local.date()
        if _HAS_MARKET_TZ and local.hour >= FUTURES_SESSION_ROLL_HOUR:
            trading_date += timedelta(days=1)
        return trading_date
    return ts.date()


def extract_close_series(data, symbol):
    """Safely extract a positive, finite Close series for symbol from a yfinance DataFrame."""
    if data is None or getattr(data, 'empty', True):
        return None

    col = None
    columns = data.columns
    try:
        if getattr(columns, 'nlevels', 1) > 1:
            level0 = columns.get_level_values(0)
            if symbol in level0:
                sub = data[symbol]
                if 'Close' in sub.columns:
                    col = sub['Close']
        elif 'Close' in columns:
            col = data['Close']
    except Exception:
        return None

    if col is None:
        return None

    # Handle duplicate column names if yfinance returns a DataFrame slice
    if getattr(col, 'ndim', 1) > 1:
        col = col.iloc[:, 0]

    numeric = pd.to_numeric(col, errors='coerce')
    clean = numeric.dropna()
    if clean.empty:
        return None
    clean = clean[clean.map(lambda v: math.isfinite(float(v)) and float(v) > 0)]
    return clean if not clean.empty else None


def align_fx_rates(fx_close, target_index):
    """Align FX USD->target rates (1 / fx_close) to target_index via sorted union index.

    Returns a pandas Series aligned to target_index with finite positive values,
    or None if no valid FX data exists.
    """
    if fx_close is None or getattr(fx_close, 'empty', True):
        return None

    numeric = pd.to_numeric(fx_close, errors='coerce')
    clean = numeric.dropna()
    clean = clean[clean.map(lambda v: math.isfinite(float(v)) and float(v) > 0)]
    if clean.empty:
        return None

    rates = (1.0 / clean.astype(float))
    rates = rates[~rates.index.duplicated(keep='last')]
    union_idx = rates.index.union(target_index).sort_values()
    aligned = rates.reindex(union_idx).ffill().bfill().reindex(target_index)
    if aligned.isna().any():
        return None
    if not all(math.isfinite(float(v)) and float(v) > 0 for v in aligned):
        return None
    return aligned


def get_last_known_eur_rate(db_path):
    """Return last known positive USD->EUR rate from memory or SQLite, else None."""
    global _last_known_usd_eur
    with _state_lock:
        if _last_known_usd_eur and _last_known_usd_eur > 0:
            return _last_known_usd_eur

    if not db_path:
        return None
    try:
        with db_session(db_path) as conn:
            row = conn.execute(
                '''SELECT price_usd, price_eur
                   FROM prices
                   WHERE price_eur IS NOT NULL AND price_eur > 0 AND price_usd > 0
                   ORDER BY id DESC
                   LIMIT 1'''
            ).fetchone()
        if row:
            rate = float(row['price_eur']) / float(row['price_usd'])
            if math.isfinite(rate) and rate > 0:
                with _state_lock:
                    _last_known_usd_eur = rate
                return rate
    except Exception as e:
        logger.debug('Could not read fallback EUR rate from DB: %s', e)
    return None


def compute_previous_close(intraday_series, daily_series, latest_ts):
    """Determine previous trading day's close for daily change calculation.

    Uses the most recent daily bar whose market date is strictly earlier than
    latest_ts's market date. Falls back cleanly on weekends/holidays or when
    daily history is unavailable.
    """
    latest_date = _to_market_date(latest_ts) if latest_ts is not None else None

    if daily_series is not None and not daily_series.empty:
        if latest_date is not None:
            earlier = [
                float(val)
                for ts, val in daily_series.items()
                if _to_market_date(ts) < latest_date
            ]
            if earlier:
                return earlier[-1]

        if len(daily_series) >= 2:
            return float(daily_series.iloc[-2])
        return float(daily_series.iloc[0])

    if intraday_series is not None and not intraday_series.empty:
        if latest_date is not None:
            earlier = [
                float(val)
                for ts, val in intraday_series.items()
                if _to_market_date(ts) < latest_date
            ]
            if earlier:
                return earlier[-1]
        return float(intraday_series.iloc[0])

    return None


def _resolve_latest_fx_rate(intraday_data, daily_data, symbol):
    """Return 1 / latest_close for an FX ticker (e.g. CADUSD=X -> USD/CAD), checking intraday then daily."""
    for dataset in (intraday_data, daily_data):
        series = extract_close_series(dataset, symbol)
        if series is not None and not series.empty:
            val = float(series.iloc[-1])
            if math.isfinite(val) and val > 0:
                return 1.0 / val
    return None


def fetch_and_store(db_path):
    """Fetch all 4 metals + FX rates, compute real daily change vs. previous close, and store in DB.

    Returns list of price dicts on success, None on failure.
    """
    global _consecutive_failures, _last_error, _last_known_usd_eur

    all_tickers = list(METAL_TICKERS.values()) + FX_TICKERS

    try:
        with yfinance_lock:
            intraday_data = yf.download(
                all_tickers,
                period='2d',
                interval='1m',
                group_by='ticker',
                progress=False,
                threads=False,
                timeout=10,
            )
            daily_data = yf.download(
                all_tickers,
                period='5d',
                interval='1d',
                group_by='ticker',
                progress=False,
                threads=False,
                timeout=10,
            )

        intraday_empty = intraday_data is None or getattr(intraday_data, 'empty', True)
        daily_empty = daily_data is None or getattr(daily_data, 'empty', True)
        if intraday_empty and daily_empty:
            raise ValueError('yfinance returned empty data')

        # --- Extract FX rates (intraday -> daily fallback) ------------------
        usd_cad = _resolve_latest_fx_rate(intraday_data, daily_data, 'CADUSD=X')
        if usd_cad is None:
            raise ValueError('No FX data for CADUSD=X')

        usd_eur = _resolve_latest_fx_rate(intraday_data, daily_data, 'EURUSD=X')
        if usd_eur is not None:
            with _state_lock:
                _last_known_usd_eur = usd_eur
        else:
            usd_eur = get_last_known_eur_rate(db_path)
            if usd_eur is not None:
                logger.warning('EUR FX data unavailable — using last known good USD/EUR=%.4f', usd_eur)
            else:
                logger.warning('EUR FX data unavailable and no cached rate — storing NULL for EUR')

        # --- Extract metal prices & previous close --------------------------
        results = []
        for name, symbol in METAL_TICKERS.items():
            intraday_col = extract_close_series(intraday_data, symbol)
            daily_col = extract_close_series(daily_data, symbol)

            if intraday_col is not None and not intraday_col.empty:
                price_usd = float(intraday_col.iloc[-1])
                latest_ts = intraday_col.index[-1]
            elif daily_col is not None and not daily_col.empty:
                price_usd = float(daily_col.iloc[-1])
                latest_ts = daily_col.index[-1]
            else:
                logger.warning('No data for %s, skipping', symbol)
                continue

            prev_close = compute_previous_close(intraday_col, daily_col, latest_ts)
            if prev_close is None or prev_close <= 0:
                prev_close = price_usd

            change_usd = price_usd - prev_close
            change_pct = (change_usd / prev_close * 100.0) if prev_close > 0 else 0.0

            price_cad = price_usd * usd_cad
            change_cad = change_usd * usd_cad

            if usd_eur is not None:
                price_eur = round(price_usd * usd_eur, 2)
                change_eur = round(change_usd * usd_eur, 2)
            else:
                price_eur = None
                change_eur = None

            results.append({
                'metal': symbol,
                'name': name,
                'price_usd': round(price_usd, 2),
                'price_cad': round(price_cad, 2),
                'price_eur': price_eur,
                'change_usd': round(change_usd, 2),
                'change_dollar': round(change_cad, 2),
                'change_eur': change_eur,
                'change_percent': round(change_pct, 2),
            })

        if not results:
            raise ValueError('No metal prices could be extracted')

        # --- Store in DB (ISO-8601 UTC + safe per-metal prune) --------------
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        with db_session(db_path) as conn:
            for r in results:
                conn.execute(
                    '''INSERT INTO prices
                       (metal, price_usd, price_cad, price_eur,
                        change_usd, change_dollar, change_eur, change_percent, fetched_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    (
                        r['metal'],
                        r['price_usd'],
                        r['price_cad'],
                        r['price_eur'],
                        r['change_usd'],
                        r['change_dollar'],
                        r['change_eur'],
                        r['change_percent'],
                        now,
                    ),
                )

            # Prune rows older than 24h while normalizing mixed v1.x/v2.0 timestamps
            # and always preserving the latest row per metal so offline metals never vanish.
            conn.execute(
                '''DELETE FROM prices
                   WHERE datetime(fetched_at) < datetime('now', '-1 day')
                     AND id NOT IN (SELECT MAX(id) FROM prices GROUP BY metal)'''
            )
            conn.commit()

        with _state_lock:
            _consecutive_failures = 0
            _last_error = None

        eur_log = f'{usd_eur:.4f}' if usd_eur is not None else 'N/A'
        logger.info(
            'Prices updated: %s (USD/CAD=%.4f, USD/EUR=%s)',
            ', '.join(f"{r['name']}=${r['price_cad']:.2f}CAD" for r in results),
            usd_cad,
            eur_log,
        )
        return results

    except Exception as e:
        with _state_lock:
            _consecutive_failures += 1
            _last_error = str(e)
            fails = _consecutive_failures

        logger.error('Price fetch failed (%s consecutive): %s', fails, e)
        return None
