import atexit
import ctypes
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from logging.handlers import RotatingFileHandler

# Acquire the Windows mutex before importing large third-party packages. This
# prevents repeated launches from piling up while PyInstaller/yfinance loads.
_instance_mutex = None


def acquire_instance_mutex():
    global _instance_mutex
    if os.name != 'nt':
        return True

    from ctypes import wintypes

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.CreateMutexW(None, False, 'Local\\PreciousMetalsSignage')
    if not handle:
        return False
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return False

    _instance_mutex = (kernel32, handle)

    def release_mutex():
        if _instance_mutex:
            _instance_mutex[0].CloseHandle(_instance_mutex[1])

    atexit.register(release_mutex)
    return True


if __name__ == '__main__' and not acquire_instance_mutex():
    sys.exit(0)

from apscheduler.schedulers.background import BackgroundScheduler
from flask import (
    Flask,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from waitress import create_server
import yfinance as yf

from utils.db import db_session, get_db_connection, init_db as db_init
from utils.display_manager import DisplayManager, FAILED, HEADLESS, MOVED, SHOWN
from utils.monitors import (
    enable_dpi_awareness,
    get_monitor_list,
    resolve_display_position as _resolve_monitor_position,
)
from utils.price_fetcher import (
    METAL_ORDER,
    align_fx_rates,
    extract_close_series,
    fetch_and_store,
    get_failure_status,
    get_last_known_eur_rate,
    yfinance_lock,
)
from utils.tray import SignageTray

# Determine base directory (handles PyInstaller bundle)
# BASE_DIR   = where the .exe lives (writable: db, config, videos, logs, webview-data)
# BUNDLE_DIR = where bundled assets live (templates, static, VERSION)
if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
    BUNDLE_DIR = sys._MEIPASS
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    BUNDLE_DIR = BASE_DIR

DB_PATH = os.path.join(BASE_DIR, 'signage.db')
CONFIG_PATH = os.path.join(BASE_DIR, 'config.json')
VIDEOS_DIR = os.path.join(BASE_DIR, 'videos')
LOG_PATH = os.path.join(BASE_DIR, 'signage.log')
WEBVIEW_STORAGE_DIR = os.path.join(BASE_DIR, 'webview-data')

VIDEO_EXTS = {'.mp4', '.webm', '.mov'}
IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
MEDIA_EXTS = VIDEO_EXTS | IMAGE_EXTS

METAL_NAMES = {'GC=F': 'Gold', 'SI=F': 'Silver', 'PL=F': 'Platinum', 'PA=F': 'Palladium'}

CHART_PERIODS = {
    '5d': {'interval': '1h', 'label': '1 Week'},
    '1mo': {'interval': '1h', 'label': '1 Month'},
    '1y': {'interval': '1d', 'label': '1 Year'},
    '10y': {'interval': '1d', 'label': '10 Years'},
}
VALID_CURRENCIES = {'CAD', 'USD', 'EUR'}
VALID_TICKER_MODES = {'static', 'marquee'}


def load_app_version(bundle_dir=None, base_dir=None):
    """Read VERSION from BUNDLE_DIR first (exact bundled .exe version), then BASE_DIR."""
    b_dir = BUNDLE_DIR if bundle_dir is None else bundle_dir
    w_dir = BASE_DIR if base_dir is None else base_dir
    for directory in (b_dir, w_dir):
        if not directory:
            continue
        candidate = os.path.join(directory, 'VERSION')
        if os.path.isfile(candidate):
            try:
                with open(candidate, 'r', encoding='utf-8') as f:
                    ver = f.read().strip()
                if ver:
                    return ver
            except OSError:
                pass
    return '0.0.0'


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
handler = RotatingFileHandler(LOG_PATH, maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf-8')
handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))
logger = logging.getLogger('signage')
logger.setLevel(logging.INFO)
logger.addHandler(handler)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception as e:
            logger.warning('Failed to load config.json, using defaults: %s', e)
    return {}


def get_flask_port(cfg=None):
    cfg = config if cfg is None else cfg
    raw = cfg.get('flask_port', 5000)
    try:
        port = int(raw)
        if 1 <= port <= 65535:
            return port
    except (TypeError, ValueError):
        pass
    logger.warning('Invalid flask_port %r in config.json; using default 5000', raw)
    return 5000


config = load_config()

# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------
def get_db():
    return get_db_connection(DB_PATH)


def init_db():
    db_init(DB_PATH)


def get_saved_monitor_index():
    try:
        with db_session(DB_PATH) as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = 'display_monitor'").fetchone()
        return int(row['value']) if row else 1
    except Exception:
        return 1


def save_monitor_index(monitor_idx):
    with db_session(DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('display_monitor', ?)",
            (str(int(monitor_idx)),),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------
def validate_media_filename(filename, videos_dir=None):
    """Validate that filename is a flat media file inside videos_dir (no traversal).

    Returns the resolved real filepath on success, or None if invalid/missing.
    """
    if not isinstance(filename, str) or not filename or '\x00' in filename:
        return None
    if '/' in filename or '\\' in filename or os.path.basename(filename) != filename:
        return None
    if filename in ('.', '..'):
        return None

    ext = os.path.splitext(filename)[1].lower()
    if ext not in MEDIA_EXTS:
        return None

    base = os.path.realpath(VIDEOS_DIR if videos_dir is None else videos_dir)
    candidate = os.path.realpath(os.path.join(base, filename))
    try:
        if os.path.commonpath([base, candidate]) != base:
            return None
    except ValueError:
        return None

    if not os.path.isfile(candidate):
        return None
    return candidate


def _parse_bool_setting(value):
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ('true', 'false'):
            return low
    raise ValueError('must be "true" or "false"')


def _parse_int_setting(value, min_val, max_val):
    if isinstance(value, (bool, float)):
        raise ValueError(f'must be an integer between {min_val} and {max_val}')
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError(f'must be an integer between {min_val} and {max_val}')
    if not (min_val <= parsed <= max_val):
        raise ValueError(f'must be between {min_val} and {max_val}')
    return str(parsed)


def _parse_chart_metals_setting(value):
    if isinstance(value, str):
        try:
            obj = json.loads(value)
        except json.JSONDecodeError:
            raise ValueError('must be valid JSON object')
    elif isinstance(value, dict):
        obj = value
    else:
        raise ValueError('must be a JSON object')

    if not isinstance(obj, dict):
        raise ValueError('must be a JSON object')

    normalized = {}
    for sym, periods in obj.items():
        if sym not in METAL_NAMES:
            raise ValueError(f'unknown metal symbol: {sym}')
        if not isinstance(periods, list):
            raise ValueError(f'periods for {sym} must be a list')
        clean_periods = []
        for p in periods:
            if not isinstance(p, str) or p not in CHART_PERIODS:
                raise ValueError(f'invalid chart period: {p}')
            if p not in clean_periods:
                clean_periods.append(p)
        if clean_periods:
            normalized[sym] = clean_periods

    return json.dumps(normalized, separators=(',', ':'))


def validate_settings_payload(data):
    """Validate known settings keys; returns (validated_dict, error_message_or_None)."""
    if not isinstance(data, dict) or not data:
        return None, 'no data'

    validators = {
        'ticker_enabled': _parse_bool_setting,
        'media_muted': _parse_bool_setting,
        'auto_launch_display': _parse_bool_setting,
        'ticker_mode': lambda v: v if isinstance(v, str) and v in VALID_TICKER_MODES else (_ for _ in ()).throw(ValueError('must be "static" or "marquee"')),
        'currency': lambda v: v if isinstance(v, str) and v in VALID_CURRENCIES else (_ for _ in ()).throw(ValueError('must be CAD, USD, or EUR')),
        'update_interval': lambda v: _parse_int_setting(v, 1, 60),
        'chart_frequency': lambda v: _parse_int_setting(v, 1, 10),
        'chart_duration': lambda v: _parse_int_setting(v, 5, 60),
        'image_duration': lambda v: _parse_int_setting(v, 5, 60),
        'display_monitor': lambda v: _parse_int_setting(v, 0, 32),
        'chart_metals': _parse_chart_metals_setting,
    }

    validated = {}
    for key, value in data.items():
        if key not in validators:
            continue
        try:
            validated[key] = validators[key](value)
        except ValueError as exc:
            return None, f'invalid {key}: {exc}'

    if not validated:
        return None, 'no valid settings keys provided'

    return validated, None


# ---------------------------------------------------------------------------
# Flask app & Display Manager
# ---------------------------------------------------------------------------
app = Flask(
    __name__,
    template_folder=os.path.join(BUNDLE_DIR, 'templates'),
    static_folder=os.path.join(BUNDLE_DIR, 'static'),
)

APP_VERSION = load_app_version()


@app.context_processor
def inject_app_version():
    return {'app_version': APP_VERSION}


os.makedirs(VIDEOS_DIR, exist_ok=True)

_display_manager = None


def get_display_manager():
    global _display_manager
    if _display_manager is None:
        _display_manager = DisplayManager(
            port=get_flask_port(),
            storage_dir=WEBVIEW_STORAGE_DIR,
            get_monitor_idx_fn=get_saved_monitor_index,
            get_monitors_fn=lambda: _get_monitor_list(),
        )
    return _display_manager


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route('/')
def index():
    return redirect(url_for('display'))


@app.route('/display')
def display():
    return render_template('display.html')


@app.route('/admin')
def admin():
    return render_template('admin.html')


# --- API: Health -----------------------------------------------------------
@app.route('/api/health')
def api_health():
    return jsonify({'status': 'ok', 'version': APP_VERSION})


# --- API: Playlist ---------------------------------------------------------
@app.route('/api/playlist')
def api_playlist():
    with db_session(DB_PATH) as conn:
        rows = conn.execute(
            'SELECT id, filename, display_order, enabled FROM playlist ORDER BY display_order'
        ).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        ext = os.path.splitext(d['filename'])[1].lower()
        d['type'] = 'image' if ext in IMAGE_EXTS else 'video'
        d['exists'] = validate_media_filename(d['filename']) is not None
        result.append(d)
    return jsonify(result)


@app.route('/api/playlist/add', methods=['POST'])
def api_playlist_add():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'invalid payload'}), 400
    filename = data.get('filename')
    if not filename or not isinstance(filename, str):
        return jsonify({'error': 'filename is required'}), 400

    if validate_media_filename(filename) is None:
        return jsonify({'error': 'file not found in videos folder'}), 404

    with db_session(DB_PATH) as conn:
        exists = conn.execute('SELECT id FROM playlist WHERE filename = ?', (filename,)).fetchone()
        if exists:
            return jsonify({'error': 'already in playlist'}), 409

        row = conn.execute('SELECT COALESCE(MAX(display_order), 0) + 1 AS next_order FROM playlist').fetchone()
        next_order = row['next_order']

        cursor = conn.execute(
            'INSERT INTO playlist (filename, display_order) VALUES (?, ?)',
            (filename, next_order),
        )
        conn.commit()
        new_id = cursor.lastrowid

    logger.info('Added to playlist: %s (order=%s)', filename, next_order)
    return jsonify({'id': new_id, 'filename': filename, 'display_order': next_order}), 201


@app.route('/api/playlist/add-all', methods=['POST'])
def api_playlist_add_all():
    all_files = []
    for f in sorted(os.listdir(VIDEOS_DIR)):
        if validate_media_filename(f) is not None:
            all_files.append(f)

    with db_session(DB_PATH) as conn:
        existing = {row['filename'] for row in conn.execute('SELECT filename FROM playlist').fetchall()}
        row = conn.execute('SELECT COALESCE(MAX(display_order), 0) AS max_order FROM playlist').fetchone()
        next_order = row['max_order'] + 1

        added = []
        for filename in all_files:
            if filename not in existing:
                conn.execute(
                    'INSERT INTO playlist (filename, display_order) VALUES (?, ?)',
                    (filename, next_order),
                )
                added.append(filename)
                next_order += 1

        conn.commit()

    logger.info('Bulk added %s media file(s) to playlist', len(added))
    return jsonify({'added': added, 'count': len(added)}), 201


@app.route('/api/playlist/remove', methods=['POST'])
def api_playlist_remove():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'invalid payload'}), 400
    raw_id = data.get('id')
    if raw_id is None or isinstance(raw_id, (bool, float)):
        return jsonify({'error': 'id is required'}), 400
    try:
        item_id = int(raw_id)
    except (TypeError, ValueError):
        return jsonify({'error': 'id must be an integer'}), 400

    with db_session(DB_PATH) as conn:
        row = conn.execute('SELECT filename FROM playlist WHERE id = ?', (item_id,)).fetchone()
        if not row:
            return jsonify({'error': 'playlist item not found'}), 404

        filename = row['filename']
        conn.execute('DELETE FROM playlist WHERE id = ?', (item_id,))

        rows = conn.execute('SELECT id FROM playlist ORDER BY display_order').fetchall()
        for i, r in enumerate(rows, start=1):
            conn.execute('UPDATE playlist SET display_order = ? WHERE id = ?', (i, r['id']))

        conn.commit()

    logger.info('Removed from playlist: %s (id=%s)', filename, item_id)
    return jsonify({'removed': item_id})


@app.route('/api/playlist/reorder', methods=['POST'])
def api_playlist_reorder():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'invalid payload'}), 400
    order = data.get('order')
    if not order or not isinstance(order, list):
        return jsonify({'error': 'order must be a JSON array of playlist IDs'}), 400

    clean_ids = []
    for item_id in order:
        if isinstance(item_id, (bool, float)):
            return jsonify({'error': 'order entries must be integers'}), 400
        try:
            clean_ids.append(int(item_id))
        except (TypeError, ValueError):
            return jsonify({'error': 'order entries must be integers'}), 400

    with db_session(DB_PATH) as conn:
        for i, item_id in enumerate(clean_ids, start=1):
            conn.execute('UPDATE playlist SET display_order = ? WHERE id = ?', (i, item_id))
        conn.commit()

    logger.info('Playlist reordered: %s', clean_ids)
    return jsonify({'reordered': clean_ids})


# --- API: Videos -----------------------------------------------------------
@app.route('/api/videos')
def api_videos():
    os.makedirs(VIDEOS_DIR, exist_ok=True)
    files = []
    for f in sorted(os.listdir(VIDEOS_DIR)):
        filepath = validate_media_filename(f)
        if filepath is not None:
            ext = os.path.splitext(f)[1].lower()
            try:
                files.append({
                    'filename': f,
                    'size': os.path.getsize(filepath),
                    'type': 'image' if ext in IMAGE_EXTS else 'video',
                })
            except OSError:
                pass
    return jsonify(files)


# --- API: Prices -----------------------------------------------------------
@app.route('/api/prices')
def api_prices():
    with db_session(DB_PATH) as conn:
        rows = conn.execute(
            '''SELECT p.metal, p.price_usd, p.price_cad, p.price_eur,
                      p.change_usd, p.change_dollar, p.change_eur, p.change_percent, p.fetched_at
               FROM prices p
               INNER JOIN (
                   SELECT metal, MAX(id) AS max_id
                   FROM prices
                   GROUP BY metal
               ) latest ON p.id = latest.max_id'''
        ).fetchall()

    failures, last_err = get_failure_status()
    order_rank = {sym: idx for idx, sym in enumerate(METAL_ORDER)}
    prices = []
    for r in sorted(rows, key=lambda row: order_rank.get(row['metal'], 999)):
        d = dict(r)
        d['name'] = METAL_NAMES.get(d['metal'], d['metal'])
        # Never expose fake EUR 0.00 from legacy/failed rows
        if d.get('price_eur') is not None and d['price_eur'] <= 0:
            d['price_eur'] = None
            d['change_eur'] = None
        prices.append(d)

    return jsonify({
        'prices': prices,
        'failures': failures,
        'last_error': last_err,
    })


@app.route('/api/prices/refresh', methods=['POST'])
def api_prices_refresh():
    result = fetch_and_store(DB_PATH)
    if result:
        return jsonify({'status': 'ok', 'prices': result})
    failures, last_err = get_failure_status()
    return jsonify({'status': 'error', 'error': last_err, 'failures': failures}), 502


# --- API: Chart data -------------------------------------------------------
_chart_cache = {}  # "symbol:period" -> {'data': ..., 'time': float}
_chart_cache_lock = threading.Lock()
CHART_CACHE_TTL = 900  # 15 minutes


@app.route('/api/chart-data/<symbol>')
def api_chart_data(symbol):
    if symbol not in METAL_NAMES:
        return jsonify({'error': 'invalid symbol'}), 400

    period = request.args.get('period', '5d')
    if period not in CHART_PERIODS:
        return jsonify({'error': 'invalid period'}), 400

    pconf = CHART_PERIODS[period]
    interval = pconf['interval']
    cache_key = f'{symbol}:{period}'

    with _chart_cache_lock:
        cached = _chart_cache.get(cache_key)
        if cached and time.time() - cached['time'] < CHART_CACHE_TTL:
            return jsonify(cached['data'])

    try:
        tickers = [symbol, 'CADUSD=X', 'EURUSD=X']
        with yfinance_lock:
            data = yf.download(
                tickers,
                period=period,
                interval=interval,
                group_by='ticker',
                progress=False,
                threads=False,
                timeout=10,
            )

        if data is None or data.empty:
            raise ValueError('yfinance returned empty data')

        metal_col = extract_close_series(data, symbol)
        if metal_col is None or metal_col.empty:
            raise ValueError(f'No data for {symbol}')

        cad_close = extract_close_series(data, 'CADUSD=X')
        cad_rates = align_fx_rates(cad_close, metal_col.index)
        if cad_rates is None:
            raise ValueError('No FX data for CADUSD=X')

        eur_close = extract_close_series(data, 'EURUSD=X')
        eur_rates = align_fx_rates(eur_close, metal_col.index)

        if interval == '1h':
            labels = [t.strftime('%b %d %H:%M') for t in metal_col.index]
        elif period == '10y':
            labels = [t.strftime('%b %Y') for t in metal_col.index]
        else:
            labels = [t.strftime('%b %d') for t in metal_col.index]

        raw_usd = [float(p) for p in metal_col]
        prices_cad = [round(p * float(r), 2) for p, r in zip(raw_usd, cad_rates)]

        if eur_rates is not None:
            prices_eur = [round(p * float(r), 2) for p, r in zip(raw_usd, eur_rates)]
        else:
            fallback_eur = get_last_known_eur_rate(DB_PATH)
            if fallback_eur is not None:
                prices_eur = [round(p * fallback_eur, 2) for p in raw_usd]
            else:
                prices_eur = None

        result = {
            'symbol': symbol,
            'name': METAL_NAMES[symbol],
            'period': period,
            'period_label': pconf['label'],
            'labels': labels,
            'prices_usd': [round(p, 2) for p in raw_usd],
            'prices_cad': prices_cad,
            'prices_eur': prices_eur,
        }

        with _chart_cache_lock:
            _chart_cache[cache_key] = {'data': result, 'time': time.time()}

        logger.info('Chart data fetched for %s period=%s (%s points)', symbol, period, len(labels))
        return jsonify(result)

    except Exception as e:
        logger.error('Chart data fetch failed for %s period=%s: %s', symbol, period, e)
        with _chart_cache_lock:
            if cached:
                return jsonify(cached['data'])
        return jsonify({'error': str(e)}), 502


# --- API: Monitors ---------------------------------------------------------
def _get_monitor_list():
    """Return list of monitor dicts, or None if monitor detection is unavailable."""
    return get_monitor_list()


def resolve_display_position(monitor_idx):
    """Return (x, y, width, height) for the selected monitor, never off-screen."""
    return _resolve_monitor_position(monitor_idx, monitors=_get_monitor_list())


@app.route('/api/monitors')
def api_monitors():
    monitors = _get_monitor_list()
    if monitors is None:
        return jsonify({'error': 'monitor detection not available'}), 500
    return jsonify(monitors)


@app.route('/api/monitors/identify', methods=['POST'])
def api_monitors_identify():
    monitors = _get_monitor_list()
    if monitors is None:
        return jsonify({'error': 'monitor detection not available'}), 500

    count = get_display_manager().identify_monitors(monitors=monitors)
    return jsonify({'status': 'ok', 'count': count})


# --- API: Settings ---------------------------------------------------------
@app.route('/api/settings', methods=['GET'])
def api_settings_get():
    with db_session(DB_PATH) as conn:
        rows = conn.execute('SELECT key, value FROM settings').fetchall()
    return jsonify({r['key']: r['value'] for r in rows})


@app.route('/api/settings', methods=['POST'])
def api_settings_update():
    data = request.get_json(silent=True)
    validated, err = validate_settings_payload(data)
    if err:
        return jsonify({'error': err}), 400

    old_monitor = get_saved_monitor_index() if 'display_monitor' in validated else None

    with db_session(DB_PATH) as conn:
        for key, value in validated.items():
            conn.execute(
                'INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)',
                (key, value),
            )
        conn.commit()

    if 'update_interval' in validated:
        start_scheduler()

    if 'display_monitor' in validated:
        new_monitor = int(validated['display_monitor'])
        dm = get_display_manager()
        if new_monitor != old_monitor:
            dm.move_if_visible(monitor_idx=new_monitor)
        dm._notify_state_change()

    logger.info('Settings updated: %s', list(validated.keys()))
    return jsonify({'status': 'ok'})


# --- API: Launch / Show / Move display -------------------------------------
@app.route('/api/launch-display', methods=['POST'])
def api_launch_display():
    raw_body = request.get_json(silent=True)
    if raw_body is not None and not isinstance(raw_body, dict):
        return jsonify({'error': 'invalid payload'}), 400
    data = raw_body or {}
    monitor_idx = None
    if 'monitor' in data and data['monitor'] is not None:
        try:
            monitor_idx = int(_parse_int_setting(data['monitor'], 0, 32))
            save_monitor_index(monitor_idx)
        except ValueError as exc:
            return jsonify({'error': f'invalid monitor: {exc}'}), 400

    dm = get_display_manager()
    result, (x, y) = dm.show_on_monitor(monitor_idx=monitor_idx)
    if result == FAILED:
        return jsonify({'error': 'failed to show or position display window'}), 500
    if monitor_idx is not None:
        dm._notify_state_change()
    return jsonify({'status': 'ok', 'result': result, 'x': x, 'y': y})


# --- API: Status & Control -------------------------------------------------
_start_time = time.time()

_playback = {
    'state': 'playing',  # playing | paused | stopped
    'current_video': None,
    'skip_counter': 0,
}
_playback_lock = threading.Lock()


@app.route('/api/status')
def api_status():
    with _playback_lock:
        state = dict(_playback)
    state['uptime'] = int(time.time() - _start_time)
    state['version'] = APP_VERSION
    return jsonify(state)


@app.route('/api/control/play', methods=['POST'])
def api_control_play():
    with _playback_lock:
        _playback['state'] = 'playing'
    logger.info('Playback: play')
    return jsonify({'state': 'playing'})


@app.route('/api/control/pause', methods=['POST'])
def api_control_pause():
    with _playback_lock:
        if _playback['state'] == 'paused':
            _playback['state'] = 'playing'
        else:
            _playback['state'] = 'paused'
        new_state = _playback['state']
    logger.info('Playback: %s', new_state)
    return jsonify({'state': new_state})


@app.route('/api/control/stop', methods=['POST'])
def api_control_stop():
    with _playback_lock:
        _playback['state'] = 'stopped'
        _playback['current_video'] = None
    logger.info('Playback: stop')
    return jsonify({'state': 'stopped'})


@app.route('/api/control/skip', methods=['POST'])
def api_control_skip():
    with _playback_lock:
        _playback['skip_counter'] += 1
        _playback['state'] = 'playing'
        counter = _playback['skip_counter']
    logger.info('Playback: skip (%s)', counter)
    return jsonify({'state': 'playing', 'skip_counter': counter})


@app.route('/api/control/report', methods=['POST'])
def api_control_report():
    """Called by display page to report what it's currently showing (or null to clear)."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'invalid payload'}), 400
    if 'current_video' in data:
        val = data['current_video']
        if val is not None and (not isinstance(val, str) or len(val) > 255):
            return jsonify({'error': 'invalid current_video'}), 400
        with _playback_lock:
            _playback['current_video'] = val
    return jsonify({'ok': True})


# --- API: Logs -------------------------------------------------------------
@app.route('/api/logs')
def api_logs():
    if os.path.exists(LOG_PATH):
        with open(LOG_PATH, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
        return jsonify([line.rstrip() for line in lines[-50:]])
    return jsonify([])


# --- Media file serving ----------------------------------------------------
@app.route('/videos/<path:filename>')
def serve_video(filename):
    if validate_media_filename(filename) is None:
        abort(404)
    return send_from_directory(
        VIDEOS_DIR,
        filename,
        conditional=True,
        max_age=0,
    )


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------
scheduler = BackgroundScheduler(daemon=True)


def _scheduled_fetch():
    fetch_and_store(DB_PATH)


def start_scheduler():
    """Start or reschedule the price-fetch scheduler using the settings table."""
    with db_session(DB_PATH) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = 'update_interval'").fetchone()
    try:
        interval = max(1, min(60, int(row['value']))) if row else 1
    except (TypeError, ValueError):
        interval = 1

    if scheduler.get_job('price_fetch'):
        scheduler.remove_job('price_fetch')

    scheduler.add_job(
        _scheduled_fetch,
        'interval',
        minutes=interval,
        id='price_fetch',
        replace_existing=True,
    )
    if not scheduler.running:
        scheduler.start()
        atexit.register(lambda: scheduler.running and scheduler.shutdown(wait=False))

    logger.info('Price scheduler started (every %s min)', interval)


# ---------------------------------------------------------------------------
# Startup & shutdown helpers
# ---------------------------------------------------------------------------
def is_port_in_use(port):
    """Check if a port is already bound by another process."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        try:
            s.connect(('127.0.0.1', port))
            return True
        except (ConnectionRefusedError, OSError):
            return False


def wait_for_server_ready(port, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_port_in_use(port):
            return True
        time.sleep(0.2)
    return False


def fetch_prices_on_startup():
    logger.info('Fetching initial prices in background')
    result = fetch_and_store(DB_PATH)
    if result:
        logger.info('Initial prices loaded')
    else:
        logger.warning('Initial price fetch failed; scheduled retry will continue')


def _get_auto_launch_setting():
    try:
        with db_session(DB_PATH) as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = 'auto_launch_display'").fetchone()
        return row is None or row['value'] != 'false'
    except Exception:
        return True


def run_application(headless=False):
    port = get_flask_port()

    if is_port_in_use(port):
        logger.error('Port %s is already in use; refusing to start', port)
        sys.exit(0)

    if os.name == 'nt':
        enable_dpi_awareness()

    init_db()
    start_scheduler()
    threading.Thread(target=fetch_prices_on_startup, name='initial-price-fetch', daemon=True).start()

    server = create_server(app, host='0.0.0.0', port=port, threads=6)
    server_thread = threading.Thread(target=server.run, name='waitress-server', daemon=True)
    server_thread.start()

    if not wait_for_server_ready(port, timeout=30.0):
        logger.error('HTTP server failed to start on port %s', port)
        server.close()
        sys.exit(1)

    logger.info('Starting Precious Metals Signage v%s on port %s', APP_VERSION, port)
    print(f'Precious Metals Digital Signage v{APP_VERSION}')
    print(f'  Admin:   http://localhost:{port}/admin')
    print(f'  Display: http://localhost:{port}/display')

    shutdown_event = threading.Event()
    dm = get_display_manager()
    tray_ref = [None]

    def _shutdown_all():
        if shutdown_event.is_set():
            return
        shutdown_event.set()
        logger.info('Shutting down Precious Metals Signage')
        dm.shutdown()
        if tray_ref[0] is not None:
            tray_ref[0].stop()
        if scheduler.running:
            try:
                scheduler.shutdown(wait=False)
            except Exception:
                pass
        try:
            server.close()
        except Exception:
            pass

    def _handle_signal(_signum, _frame):
        _shutdown_all()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except Exception:
            pass

    def _tray_move_monitor(idx):
        save_monitor_index(idx)
        dm.show_on_monitor(monitor_idx=idx)

    def _tray_toggle_display():
        if dm.is_visible:
            dm.hide()
        else:
            dm.show_on_monitor()

    tray = SignageTray(
        port=port,
        get_monitors_fn=_get_monitor_list,
        get_active_monitor_fn=get_saved_monitor_index,
        on_move_monitor_fn=_tray_move_monitor,
        on_toggle_display_fn=_tray_toggle_display,
        is_display_visible_fn=lambda: dm.is_visible,
        on_identify_fn=lambda: dm.identify_monitors(),
        on_quit_fn=_shutdown_all,
    )
    tray_ref[0] = tray
    dm.set_on_state_change(tray.refresh_menu)

    if not headless and os.name == 'nt':
        tray.start()
        auto_launch = _get_auto_launch_setting()
        gui_ran = dm.run_gui_loop(auto_launch=auto_launch)
        if gui_ran and not shutdown_event.is_set():
            # GUI loop exited cleanly (e.g. tray Quit destroyed window)
            _shutdown_all()
            return

    # Headless mode (Linux/dev, --headless flag, or WebView2 runtime fallback on Windows)
    try:
        while not shutdown_event.is_set() and server_thread.is_alive():
            shutdown_event.wait(timeout=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        _shutdown_all()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == '__main__':
    headless_flag = '--headless' in sys.argv[1:]
    run_application(headless=headless_flag)
