import os
import re
import sqlite3
import tempfile
import unittest
from unittest import mock

import pandas as pd

import app as signage


class SignageAppTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        signage.DB_PATH = os.path.join(self.temp_dir.name, 'signage.db')
        signage.VIDEOS_DIR = os.path.join(self.temp_dir.name, 'videos')
        os.makedirs(signage.VIDEOS_DIR)
        signage._display_manager = None
        with signage._chart_cache_lock:
            signage._chart_cache.clear()
        with signage._playback_lock:
            signage._playback['state'] = 'playing'
            signage._playback['current_video'] = None
            signage._playback['skip_counter'] = 0
        signage.init_db()
        self.client = signage.app.test_client()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_new_install_starts_in_playing_state(self):
        response = self.client.get('/api/status')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['state'], 'playing')

    def test_new_install_auto_launches_display(self):
        response = self.client.get('/api/settings')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['auto_launch_display'], 'true')
        self.assertEqual(response.get_json()['media_muted'], 'true')

    def test_sqlite_uses_wal_journal_mode(self):
        conn = signage.get_db()
        try:
            mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(mode.lower(), 'wal')

    def test_media_route_supports_byte_ranges(self):
        media_path = os.path.join(signage.VIDEOS_DIR, 'sample.mp4')
        with open(media_path, 'wb') as media_file:
            media_file.write(b'0123456789')

        response = self.client.get(
            '/videos/sample.mp4',
            headers={'Range': 'bytes=2-5'},
        )

        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.data, b'2345')
        self.assertEqual(response.headers['Content-Range'], 'bytes 2-5/10')
        response.close()

    def test_media_route_rejects_traversal_and_non_media_files(self):
        with open(os.path.join(signage.VIDEOS_DIR, 'notes.txt'), 'w', encoding='utf-8') as f:
            f.write('secret')
        self.assertEqual(self.client.get('/videos/%2e%2e/app.py').status_code, 404)
        self.assertEqual(self.client.get('/videos/notes.txt').status_code, 404)

    def test_playlist_add_rejects_path_traversal_and_symlinks(self):
        outside_mp4 = os.path.join(self.temp_dir.name, 'outside.mp4')
        with open(outside_mp4, 'wb') as f:
            f.write(b'fake')
        link_path = os.path.join(signage.VIDEOS_DIR, 'escape.mp4')
        os.symlink(outside_mp4, link_path)

        for bad in ('../outside.mp4', outside_mp4, 'sub/video.mp4', 'sub\\video.mp4', 'escape.mp4', 'notes.txt'):
            resp = self.client.post('/api/playlist/add', json={'filename': bad})
            self.assertEqual(resp.status_code, 404, f'Expected 404 for {bad!r}')

    def test_settings_validation_rejects_invalid_values(self):
        bad_payloads = [
            {},
            {'currency': 'GBP'},
            {'ticker_mode': 'blink'},
            {'ticker_enabled': 'maybe'},
            {'update_interval': '0'},
            {'update_interval': '61'},
            {'update_interval': 'abc'},
            {'update_interval': 3.9},
            {'chart_frequency': '0'},
            {'chart_duration': '2'},
            {'image_duration': '999'},
            {'display_monitor': '-1'},
            {'chart_metals': 'not-json'},
            {'chart_metals': '{"BAD":["5d"]}'},
            {'chart_metals': '{"GC=F":["99y"]}'},
        ]
        for payload in bad_payloads:
            resp = self.client.post('/api/settings', json=payload)
            self.assertEqual(resp.status_code, 400, f'Expected 400 for {payload!r}')

    def test_non_dict_json_payloads_return_400_not_500(self):
        for route in ('/api/playlist/add', '/api/playlist/remove', '/api/playlist/reorder', '/api/launch-display'):
            resp = self.client.post(route, json=['not', 'a', 'dict'])
            self.assertEqual(resp.status_code, 400, f'Expected 400 on {route}')

    def test_settings_validation_accepts_valid_strings_bools_and_empty_charts(self):
        resp = self.client.post('/api/settings', json={
            'ticker_enabled': False,
            'ticker_mode': 'marquee',
            'currency': 'EUR',
            'update_interval': '5',
            'chart_metals': {},
            'chart_frequency': 4,
            'chart_duration': '20',
            'image_duration': '15',
            'media_muted': True,
            'auto_launch_display': 'false',
            'display_monitor': '0',
            'unknown_legacy_key': 'ignored',
        })
        self.assertEqual(resp.status_code, 200)

        saved = self.client.get('/api/settings').get_json()
        self.assertEqual(saved['ticker_enabled'], 'false')
        self.assertEqual(saved['currency'], 'EUR')
        self.assertEqual(saved['chart_metals'], '{}')
        self.assertEqual(saved['update_interval'], '5')

    def test_control_report_clears_current_video_on_null(self):
        resp1 = self.client.post('/api/control/report', json={'current_video': 'promo.mp4'})
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(self.client.get('/api/status').get_json()['current_video'], 'promo.mp4')

        resp2 = self.client.post('/api/control/report', json={'current_video': None})
        self.assertEqual(resp2.status_code, 200)
        self.assertIsNone(self.client.get('/api/status').get_json()['current_video'])

        resp3 = self.client.post('/api/control/report', json={'current_video': 12345})
        self.assertEqual(resp3.status_code, 400)

    def test_v1_eur_zero_rows_migrated_to_null_and_per_metal_latest_query(self):
        # Simulate a v1.x database containing an older Palladium row and a 0.00 EUR Gold row
        conn = sqlite3.connect(signage.DB_PATH)
        conn.execute(
            '''INSERT INTO prices
               (metal, price_usd, price_cad, price_eur, change_usd, change_dollar, change_eur, change_percent, fetched_at)
               VALUES ('PA=F', 950.0, 1300.0, 880.0, 10.0, 13.7, 9.2, 1.06, '2026-12-15 05:00:00')'''
        )
        conn.execute(
            '''INSERT INTO prices
               (metal, price_usd, price_cad, price_eur, change_usd, change_dollar, change_eur, change_percent, fetched_at)
               VALUES ('GC=F', 2650.0, 3600.0, 0.0, 15.0, 20.5, 0.0, 0.57, '2026-12-15T06:00:00Z')'''
        )
        conn.commit()
        conn.close()

        # Re-run init_db() to execute idempotent v1.x upgrade
        signage.init_db()

        data = self.client.get('/api/prices').get_json()
        prices = data['prices']
        self.assertEqual([p['metal'] for p in prices], ['GC=F', 'PA=F'])
        self.assertIsNone(prices[0]['price_eur'])
        self.assertIsNone(prices[0]['change_eur'])
        self.assertAlmostEqual(prices[1]['price_eur'], 880.0)

    def test_chart_data_uses_historical_per_timestamp_fx_and_no_eur_zero(self):
        # Non-matching COMEX vs FX timestamps (classic union-index trap)
        idx = pd.to_datetime([
            '2026-12-01 00:00:00',
            '2026-12-01 05:00:00',
            '2026-12-02 00:00:00',
            '2026-12-02 05:00:00',
        ])
        df = pd.DataFrame({
            ('GC=F', 'Close'): [float('nan'), 2000.0, float('nan'), 2000.0],
            ('CADUSD=X', 'Close'): [0.80, float('nan'), 0.50, float('nan')],  # 1.25 CAD/USD then 2.00 CAD/USD
            ('EURUSD=X', 'Close'): [float('nan'), float('nan'), float('nan'), float('nan')],
        }, index=idx)
        df.columns = pd.MultiIndex.from_tuples(df.columns)

        with mock.patch.object(signage.yf, 'download', return_value=df), \
                mock.patch.object(signage, 'get_last_known_eur_rate', return_value=None):
            resp = self.client.get('/api/chart-data/GC=F?period=1y')

        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        # Day 1: 2000 * 1.25 = 2500.0; Day 2: 2000 * 2.00 = 4000.0 (proves historical alignment, not flat last FX!)
        self.assertEqual(body['prices_cad'], [2500.0, 4000.0])
        self.assertEqual(body['prices_usd'], [2000.0, 2000.0])
        self.assertIsNone(body['prices_eur'])

    def test_load_app_version_prefers_bundle_dir_over_base_dir(self):
        bundle = os.path.join(self.temp_dir.name, 'bundle')
        base = os.path.join(self.temp_dir.name, 'base')
        os.makedirs(bundle)
        os.makedirs(base)
        with open(os.path.join(bundle, 'VERSION'), 'w', encoding='utf-8') as f:
            f.write('2.0.0\n')
        with open(os.path.join(base, 'VERSION'), 'w', encoding='utf-8') as f:
            f.write('1.4.5\n')

        self.assertEqual(signage.load_app_version(bundle_dir=bundle, base_dir=base), '2.0.0')
        os.remove(os.path.join(bundle, 'VERSION'))
        self.assertEqual(signage.load_app_version(bundle_dir=bundle, base_dir=base), '1.4.5')
        os.remove(os.path.join(base, 'VERSION'))
        self.assertEqual(signage.load_app_version(bundle_dir=bundle, base_dir=base), '0.0.0')

    def test_templates_are_offline_vendored_with_cache_busting(self):
        for route in ('/admin', '/display'):
            resp = self.client.get(route)
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)

            # No external CDN links in <link> or <script> tags
            self.assertNotRegex(html, r'<(?:link|script)[^>]*(?:href|src)=["\']https?://')

            # Every local /static/ asset must carry ?v=<APP_VERSION> and exist on disk
            urls = re.findall(r'(?:href|src)=["\'](/static/[^"\']+)["\']', html)
            self.assertTrue(urls, f'No /static/ assets found in {route}')
            for url in urls:
                self.assertIn(f'?v={signage.APP_VERSION}', url, f'Missing ?v= cache-buster on {url}')
                rel_path = url.split('?', 1)[0].lstrip('/')
                abs_path = os.path.join(signage.BUNDLE_DIR, rel_path)
                self.assertTrue(os.path.isfile(abs_path), f'Vendored/static asset missing: {abs_path}')

        # Verify Bootstrap Icons font files referenced by CSS exist locally
        fonts_dir = os.path.join(signage.BUNDLE_DIR, 'static', 'vendor', 'bootstrap-icons', 'fonts')
        self.assertTrue(os.path.isfile(os.path.join(fonts_dir, 'bootstrap-icons.woff2')))
        self.assertTrue(os.path.isfile(os.path.join(fonts_dir, 'bootstrap-icons.woff')))


class DisplayPositionTests(unittest.TestCase):
    """An unverifiable position must never be used."""

    MONITORS = [
        {'index': 0, 'name': 'Primary', 'device_name': r'\\.\DISPLAY1', 'width': 2560, 'height': 1440, 'x': 0, 'y': 0, 'is_primary': True},
        {'index': 1, 'name': 'Showroom', 'device_name': r'\\.\DISPLAY2', 'width': 1920, 'height': 1080, 'x': 2560, 'y': 0, 'is_primary': False},
    ]

    def test_selected_monitor_geometry_is_used(self):
        with mock.patch.object(signage, '_get_monitor_list', return_value=self.MONITORS):
            self.assertEqual(signage.resolve_display_position(1), (2560, 0, 1920, 1080))

    def test_monitor_left_of_primary_keeps_negative_offset(self):
        monitors = [
            {'index': 0, 'name': 'Primary', 'device_name': r'\\.\DISPLAY1', 'width': 1920, 'height': 1080, 'x': 0, 'y': 0, 'is_primary': True},
            {'index': 1, 'name': 'Left', 'device_name': r'\\.\DISPLAY2', 'width': 1920, 'height': 1080, 'x': -1920, 'y': 0, 'is_primary': False},
        ]
        with mock.patch.object(signage, '_get_monitor_list', return_value=monitors):
            self.assertEqual(signage.resolve_display_position(1), (-1920, 0, 1920, 1080))

    def test_stale_monitor_index_falls_back_to_a_real_monitor(self):
        with mock.patch.object(signage, '_get_monitor_list', return_value=self.MONITORS):
            x, y, _w, _h = signage.resolve_display_position(5)
        self.assertEqual((x, y), (0, 0))

    def test_undetectable_monitors_use_the_primary_not_a_guess(self):
        with mock.patch.object(signage, '_get_monitor_list', return_value=None):
            self.assertEqual(signage.resolve_display_position(1), (0, 0, None, None))

    def test_resolved_position_always_lands_on_a_detected_monitor(self):
        with mock.patch.object(signage, '_get_monitor_list', return_value=self.MONITORS):
            for idx in (-1, 0, 1, 2, 99):
                x, y, _w, _h = signage.resolve_display_position(idx)
                on_screen = any(
                    m['x'] <= x < m['x'] + m['width'] and
                    m['y'] <= y < m['y'] + m['height']
                    for m in self.MONITORS
                )
                self.assertTrue(on_screen, f'index {idx} resolved off-screen to {x},{y}')


if __name__ == '__main__':
    unittest.main()
