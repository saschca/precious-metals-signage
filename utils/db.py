"""SQLite connection management (WAL mode) and schema initialization."""

import contextlib
import logging
import sqlite3

logger = logging.getLogger('signage')

DB_TIMEOUT_SECONDS = 15.0
DB_BUSY_TIMEOUT_MS = 15000

DEFAULT_SETTINGS = {
    'ticker_enabled': 'true',
    'ticker_mode': 'static',
    'update_interval': '1',
    'chart_metals': '{"GC=F":["5d"],"SI=F":["5d"],"PL=F":["5d"],"PA=F":["5d"]}',
    'chart_frequency': '3',
    'chart_duration': '15',
    'currency': 'CAD',
    'image_duration': '10',
    'media_muted': 'true',
    'auto_launch_display': 'true',
    'display_monitor': '1',
}


def get_db_connection(db_path):
    """Open a SQLite connection configured for concurrent access (WAL + busy timeout)."""
    conn = sqlite3.connect(db_path, timeout=DB_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    conn.execute(f'PRAGMA busy_timeout={DB_BUSY_TIMEOUT_MS}')
    return conn


@contextlib.contextmanager
def db_session(db_path):
    """Context manager yielding a WAL-configured SQLite connection that always closes."""
    conn = get_db_connection(db_path)
    try:
        yield conn
    finally:
        conn.close()


def init_db(db_path):
    """Create tables if needed and apply idempotent v1.x -> v2.0 upgrades."""
    with db_session(db_path) as conn:
        cursor = conn.cursor()

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS playlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                display_order INTEGER NOT NULL,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                enabled BOOLEAN DEFAULT 1
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS prices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                metal TEXT NOT NULL,
                price_usd REAL NOT NULL,
                price_cad REAL NOT NULL,
                price_eur REAL,
                change_usd REAL,
                change_dollar REAL,
                change_eur REAL,
                change_percent REAL,
                fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        # Backward-compatible migration for older v1.x databases missing newer columns.
        for col_def in (
            'price_eur REAL',
            'change_usd REAL',
            'change_eur REAL',
        ):
            try:
                cursor.execute(f'ALTER TABLE prices ADD COLUMN {col_def}')
            except sqlite3.OperationalError:
                pass  # column already exists

        # Clean up legacy v1.x EUR 0.00 fallback rows so they never display as €0.00.
        cursor.execute('''
            UPDATE prices
            SET price_eur = NULL, change_eur = NULL
            WHERE price_eur IS NOT NULL AND price_eur <= 0
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        ''')

        for key, value in DEFAULT_SETTINGS.items():
            cursor.execute(
                'INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)',
                (key, value),
            )

        conn.commit()
    logger.info('Database initialized (WAL mode)')
