import os
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock

import pandas as pd

from utils import price_fetcher
from utils.db import init_db


def _make_multiindex_df(index, columns_map):
    df = pd.DataFrame(columns_map, index=index)
    df.columns = pd.MultiIndex.from_tuples(df.columns)
    return df


class PriceFetcherTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, 'signage.db')
        init_db(self.db_path)
        with price_fetcher._state_lock:
            price_fetcher._consecutive_failures = 0
            price_fetcher._last_error = None
            price_fetcher._last_known_usd_eur = None

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_real_daily_change_uses_previous_trading_day_close_not_2d_first_bar(self):
        # Intraday 2d window starts yesterday morning at 2500, closes yesterday at 2600, today is 2650.
        # Old buggy code compared 2650 vs 2500 (+150); real daily change vs previous close is +50!
        intraday_idx = pd.to_datetime([
            '2026-12-14 14:00:00+00:00',
            '2026-12-15 15:00:00+00:00',
        ])
        intraday_df = _make_multiindex_df(intraday_idx, {
            ('GC=F', 'Close'): [2500.0, 2650.0],
            ('CADUSD=X', 'Close'): [0.74, 0.75],
            ('EURUSD=X', 'Close'): [1.08, 1.10],
        })

        daily_idx = pd.to_datetime([
            '2026-12-11',
            '2026-12-14',
            '2026-12-15',
        ])
        daily_df = _make_multiindex_df(daily_idx, {
            ('GC=F', 'Close'): [2550.0, 2600.0, 2650.0],
            ('CADUSD=X', 'Close'): [0.74, 0.74, 0.75],
            ('EURUSD=X', 'Close'): [1.08, 1.08, 1.10],
        })

        with mock.patch.object(price_fetcher.yf, 'download', side_effect=[intraday_df, daily_df]):
            results = price_fetcher.fetch_and_store(self.db_path)

        self.assertIsNotNone(results)
        self.assertEqual(len(results), 1)
        gold = results[0]
        self.assertEqual(gold['metal'], 'GC=F')
        self.assertEqual(gold['price_usd'], 2650.0)
        self.assertEqual(gold['change_usd'], 50.0)
        self.assertAlmostEqual(gold['change_percent'], round(50.0 / 2600.0 * 100.0, 2))
        self.assertAlmostEqual(gold['price_eur'], round(2650.0 / 1.10, 2))

        # Stored fetched_at must be ISO-8601 UTC ('T...Z')
        conn = sqlite3.connect(self.db_path)
        fetched_at = conn.execute('SELECT fetched_at FROM prices').fetchone()[0]
        conn.close()
        self.assertRegex(fetched_at, r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')

    def test_evening_session_after_6pm_et_compares_against_todays_settle(self):
        # Monday 2026-12-14 19:30 ET (= Tue 00:30 UTC): Globex reopened at 18:00 ET and Yahoo
        # dates this session as Tuesday. Previous close must be Monday's settle (2600),
        # not Friday's (2550), so the change is +40, not +90.
        intraday_idx = pd.to_datetime([
            '2026-12-14 20:00:00+00:00',   # Mon 15:00 ET, regular session
            '2026-12-15 00:30:00+00:00',   # Mon 19:30 ET, evening session (Tuesday's bar)
        ])
        intraday_df = _make_multiindex_df(intraday_idx, {
            ('GC=F', 'Close'): [2598.0, 2640.0],
            ('CADUSD=X', 'Close'): [0.74, 0.74],
            ('EURUSD=X', 'Close'): [1.08, 1.08],
        })
        daily_idx = pd.to_datetime(['2026-12-11', '2026-12-14', '2026-12-15'])
        daily_df = _make_multiindex_df(daily_idx, {
            ('GC=F', 'Close'): [2550.0, 2600.0, 2640.0],
            ('CADUSD=X', 'Close'): [0.74, 0.74, 0.74],
            ('EURUSD=X', 'Close'): [1.08, 1.08, 1.08],
        })

        with mock.patch.object(price_fetcher.yf, 'download', side_effect=[intraday_df, daily_df]):
            results = price_fetcher.fetch_and_store(self.db_path)

        self.assertIsNotNone(results)
        self.assertEqual(results[0]['change_usd'], 40.0)

    def test_market_date_rolls_at_6pm_eastern_only_for_intraday_timestamps(self):
        md = price_fetcher._to_market_date
        self.assertEqual(str(md(pd.Timestamp('2026-12-14 21:59:00+00:00'))), '2026-12-14')  # 16:59 ET
        self.assertEqual(str(md(pd.Timestamp('2026-12-14 23:00:00+00:00'))), '2026-12-15')  # 18:00 ET
        self.assertEqual(str(md(pd.Timestamp('2026-12-13 23:30:00+00:00'))), '2026-12-14')  # Sun 18:30 ET -> Mon
        self.assertEqual(str(md(pd.Timestamp('2026-12-14'))), '2026-12-14')  # naive daily bar unchanged

    def test_weekend_empty_intraday_falls_back_to_daily_bars_for_metals_and_fx(self):
        empty_df = pd.DataFrame()
        daily_idx = pd.to_datetime(['2026-12-11', '2026-12-12'])
        daily_df = _make_multiindex_df(daily_idx, {
            ('GC=F', 'Close'): [2600.0, 2626.0],
            ('SI=F', 'Close'): [30.0, 31.5],
            ('CADUSD=X', 'Close'): [0.75, 0.75],
            ('EURUSD=X', 'Close'): [1.10, 1.10],
        })

        with mock.patch.object(price_fetcher.yf, 'download', side_effect=[empty_df, daily_df]):
            results = price_fetcher.fetch_and_store(self.db_path)

        self.assertIsNotNone(results)
        self.assertEqual([r['metal'] for r in results], ['GC=F', 'SI=F'])
        self.assertEqual(results[0]['change_usd'], 26.0)
        self.assertEqual(results[0]['change_percent'], 1.0)
        self.assertEqual(results[1]['change_usd'], 1.5)

    def test_eur_missing_uses_last_known_good_rate_or_stores_null_never_zero(self):
        daily_idx = pd.to_datetime(['2026-12-14', '2026-12-15'])
        daily_no_eur = _make_multiindex_df(daily_idx, {
            ('GC=F', 'Close'): [2600.0, 2650.0],
            ('CADUSD=X', 'Close'): [0.75, 0.75],
        })

        # First fetch: no EUR anywhere -> stores NULL, NOT 0.00
        with mock.patch.object(price_fetcher.yf, 'download', side_effect=[pd.DataFrame(), daily_no_eur]):
            res1 = price_fetcher.fetch_and_store(self.db_path)
        self.assertIsNone(res1[0]['price_eur'])
        self.assertIsNone(res1[0]['change_eur'])

        # Seed a known good EUR row in DB (simulating earlier success before restart)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            '''INSERT INTO prices
               (metal, price_usd, price_cad, price_eur, change_usd, change_dollar, change_eur, change_percent, fetched_at)
               VALUES ('GC=F', 2000.0, 2700.0, 1800.0, 10.0, 13.5, 9.0, 0.5, '2026-12-15T01:00:00Z')'''
        )
        conn.commit()
        conn.close()

        # Second fetch without EURUSD=X -> falls back to DB rate 1800/2000 = 0.90
        with mock.patch.object(price_fetcher.yf, 'download', side_effect=[pd.DataFrame(), daily_no_eur]):
            res2 = price_fetcher.fetch_and_store(self.db_path)
        self.assertAlmostEqual(res2[0]['price_eur'], round(2650.0 * 0.90, 2))
        self.assertAlmostEqual(res2[0]['change_eur'], round(50.0 * 0.90, 2))

    def test_prune_normalizes_mixed_timestamps_and_preserves_latest_row_per_metal(self):
        conn = sqlite3.connect(self.db_path)
        # Old Palladium row (> 3 days old, space format) — only row for PA=F -> MUST BE KEPT
        conn.execute(
            '''INSERT INTO prices
               (metal, price_usd, price_cad, price_eur, change_usd, change_dollar, change_eur, change_percent, fetched_at)
               VALUES ('PA=F', 900.0, 1200.0, 810.0, 5.0, 6.7, 4.5, 0.55, '2020-01-01 12:00:00')'''
        )
        # Old Gold row (> 3 days old, ISO format) — superseded by new GC=F row -> MUST BE PRUNED
        conn.execute(
            '''INSERT INTO prices
               (metal, price_usd, price_cad, price_eur, change_usd, change_dollar, change_eur, change_percent, fetched_at)
               VALUES ('GC=F', 1500.0, 2000.0, 1350.0, 1.0, 1.3, 0.9, 0.07, '2020-01-01T12:00:00Z')'''
        )
        conn.commit()
        conn.close()

        daily_idx = pd.to_datetime(['2026-12-14', '2026-12-15'])
        daily_df = _make_multiindex_df(daily_idx, {
            ('GC=F', 'Close'): [2600.0, 2650.0],
            ('CADUSD=X', 'Close'): [0.75, 0.75],
            ('EURUSD=X', 'Close'): [1.10, 1.10],
        })
        with mock.patch.object(price_fetcher.yf, 'download', side_effect=[pd.DataFrame(), daily_df]):
            price_fetcher.fetch_and_store(self.db_path)

        conn = sqlite3.connect(self.db_path)
        rows = conn.execute('SELECT metal, price_usd FROM prices ORDER BY metal, id').fetchall()
        conn.close()
        self.assertEqual(rows, [('GC=F', 2650.0), ('PA=F', 900.0)])

    def test_yfinance_lock_serializes_concurrent_downloads(self):
        active = 0
        overlap = False
        guard = threading.Lock()

        def slow_download(*_args, **_kwargs):
            nonlocal active, overlap
            with guard:
                active += 1
                if active > 1:
                    overlap = True
            time.sleep(0.05)
            with guard:
                active -= 1
            return pd.DataFrame()

        with mock.patch.object(price_fetcher.yf, 'download', side_effect=slow_download):
            t1 = threading.Thread(target=price_fetcher.fetch_and_store, args=(self.db_path,))
            t2 = threading.Thread(target=price_fetcher.fetch_and_store, args=(self.db_path,))
            t1.start()
            t2.start()
            t1.join()
            t2.join()

        self.assertFalse(overlap, 'yfinance.download calls overlapped without holding yfinance_lock')

    def test_extract_close_and_align_fx_handle_numpy_dtypes_and_duplicate_timestamps(self):
        import numpy as np

        idx = pd.to_datetime(['2026-12-14 00:00', '2026-12-14 00:00', '2026-12-15 00:00'])
        df = _make_multiindex_df(idx, {
            ('GC=F', 'Close'): np.array([2600, 2610, 2650], dtype=np.int64),
            ('CADUSD=X', 'Close'): np.array([0.80, 0.75, 0.50], dtype=np.float32),
        })

        metal = price_fetcher.extract_close_series(df, 'GC=F')
        fx = price_fetcher.extract_close_series(df, 'CADUSD=X')
        self.assertIsNotNone(metal)
        self.assertIsNotNone(fx)
        self.assertEqual(len(metal), 3)

        target_idx = pd.to_datetime(['2026-12-14 05:00', '2026-12-15 05:00'])
        aligned = price_fetcher.align_fx_rates(fx, target_idx)
        self.assertIsNotNone(aligned)
        self.assertAlmostEqual(float(aligned.iloc[0]), 1.0 / 0.75, places=4)
        self.assertAlmostEqual(float(aligned.iloc[1]), 1.0 / 0.50, places=4)


if __name__ == '__main__':
    unittest.main()
