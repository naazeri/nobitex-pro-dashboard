from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Iterator, List, Dict, Any, Optional, Tuple

from nob.time_utils import now_irst, irst_date_bounds_to_utc_iso

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_DB_PATH = DATA_DIR / "portfolio.db"

_initialized_dbs: set[Path] = set()
_init_db_lock = threading.Lock()
_SQLITE_IN_CHUNK_SIZE = 500

EXCLUDED_CASHFLOW_STATUSES = {
    "canceled",
    "cancelled",
    "rejected",
    "failed",
    "expired",
    "unconfirmed",
}
_EXCLUDED_CASHFLOW_STATUSES = EXCLUDED_CASHFLOW_STATUSES

EXCLUDED_MARKETS = {
    "USDT-RLS",
    "RLS-USDT",
    "USDT-IRT",
    "IRT-USDT",
    "DAI-RLS",
    "RLS-DAI",
    "DAI-IRT",
    "IRT-DAI",
    "DAI-USDT",
    "USDT-DAI",
    "USDC-RLS",
    "RLS-USDC",
    "USDC-IRT",
    "IRT-USDC",
    "USDC-USDT",
    "USDT-USDC",
    "USDC-DAI",
    "DAI-USDC",
}


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def _chunked(seq: List[Any], size: int = _SQLITE_IN_CHUNK_SIZE) -> Iterator[List[Any]]:
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_journal_tags(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    try:
        parsed = json.loads(raw or "[]")
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    except Exception:
        return []


@contextmanager
def get_db_connection(db_path: Optional[Path] = None) -> Iterator[sqlite3.Connection]:
    """Context manager yielding a SQLite connection and always closing it on exit."""
    if db_path is None:
        db_path = DEFAULT_DB_PATH
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Optional[Path] = None, force: bool = False):
    """Initialize SQLite tables and indexes (idempotent, guarded once per DB path)."""
    resolved = (db_path or DEFAULT_DB_PATH).resolve()
    if not force and resolved in _initialized_dbs and resolved.exists():
        return
    with _init_db_lock:
        if not force and resolved in _initialized_dbs and resolved.exists():
            return
        _init_db_schema(db_path)
        _initialized_dbs.add(resolved)


def _init_db_schema(db_path: Optional[Path] = None):
    """Execute SQLite DDL and additive schema migrations."""
    target_path = db_path or DEFAULT_DB_PATH
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with get_db_connection(target_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY,
                order_id INTEGER,
                market TEXT NOT NULL,
                src_currency TEXT,
                dst_currency TEXT,
                type TEXT NOT NULL,
                price REAL NOT NULL,
                amount REAL NOT NULL,
                total REAL NOT NULL,
                fee REAL NOT NULL,
                timestamp TEXT NOT NULL,
                trade_type TEXT DEFAULT 'Spot',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # Migration: ensure trade_type column exists
        cursor.execute("PRAGMA table_info(trades);")
        trade_cols = [c["name"] for c in cursor.fetchall()]
        if "trade_type" not in trade_cols:
            cursor.execute("ALTER TABLE trades ADD COLUMN trade_type TEXT DEFAULT 'Spot';")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_trades_market ON trades(market);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_trades_timestamp ON trades(timestamp);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_trades_type ON trades(type);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_trades_trade_type ON trades(trade_type);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_trades_order_id ON trades(order_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_trades_trade_type_ts ON trades(trade_type, timestamp, id);")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY,
                trade_type TEXT NOT NULL,
                market TEXT,
                type TEXT,
                execution TEXT,
                price REAL,
                amount REAL,
                total_price REAL,
                matched_amount REAL,
                unmatched_amount REAL,
                leverage REAL,
                status TEXT,
                created_at TEXT,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_trade_type ON orders(trade_type);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_status_created ON orders(status, created_at DESC);")
        try:
            cursor.execute("ALTER TABLE orders ADD COLUMN unmatched_amount REAL DEFAULT 0;")
        except sqlite3.OperationalError:
            pass

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT
            );
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS wallet_snapshots (
                currency TEXT NOT NULL,
                wallet_type TEXT NOT NULL DEFAULT 'spot',
                balance REAL NOT NULL,
                active_balance REAL NOT NULL,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (currency, wallet_type)
            );
        """)

        # Additive migration: upgrade legacy wallet_snapshots(currency PK) to composite (currency, wallet_type)
        cursor.execute("PRAGMA table_info(wallet_snapshots);")
        ws_cols = [c["name"] for c in cursor.fetchall()]
        if "wallet_type" not in ws_cols:
            cursor.execute("""
                CREATE TABLE wallet_snapshots_new (
                    currency TEXT NOT NULL,
                    wallet_type TEXT NOT NULL DEFAULT 'spot',
                    balance REAL NOT NULL,
                    active_balance REAL NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (currency, wallet_type)
                );
            """)
            cursor.execute("""
                INSERT INTO wallet_snapshots_new (currency, wallet_type, balance, active_balance, updated_at)
                SELECT currency, 'spot', balance, active_balance, updated_at FROM wallet_snapshots;
            """)
            cursor.execute("DROP TABLE wallet_snapshots;")
            cursor.execute("ALTER TABLE wallet_snapshots_new RENAME TO wallet_snapshots;")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS market_prices (
                market TEXT PRIMARY KEY,
                latest REAL NOT NULL,
                day_change REAL,
                day_high REAL,
                day_low REAL,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS positions (
                id INTEGER PRIMARY KEY,
                status TEXT NOT NULL,
                side TEXT NOT NULL,
                src_currency TEXT NOT NULL,
                dst_currency TEXT NOT NULL,
                margin_type TEXT,
                leverage REAL NOT NULL,
                collateral REAL,
                entry_price REAL,
                exit_price REAL,
                liquidation_price REAL,
                mark_price REAL,
                pnl REAL,
                pnl_percent REAL,
                pool_pnl_share REAL,
                extension_fee REAL DEFAULT 0,
                opened_at TEXT,
                closed_at TEXT,
                created_at TEXT,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_positions_status_opened ON positions(status, opened_at DESC);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_positions_status_closed ON positions(status, closed_at DESC);")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS btc_daily_history (
                date TEXT PRIMARY KEY,
                close_price REAL NOT NULL,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS trade_journal (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_type TEXT NOT NULL,
                target_id INTEGER NOT NULL,
                trade_id INTEGER,
                position_id INTEGER,
                notes TEXT DEFAULT '',
                tags TEXT DEFAULT '[]',
                rating INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(entry_type, target_id)
            );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_journal_target ON trade_journal(entry_type, target_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_journal_trade ON trade_journal(trade_id);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_journal_pos ON trade_journal(position_id);")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS chart_drawings (
                symbol TEXT PRIMARY KEY,
                overlays TEXT DEFAULT '[]',
                indicators TEXT DEFAULT '[]',
                timeframe TEXT DEFAULT '1D',
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS cashflows (
                id TEXT PRIMARY KEY,
                flow_type TEXT NOT NULL,
                currency TEXT NOT NULL,
                amount REAL NOT NULL,
                tx_hash TEXT,
                status TEXT,
                timestamp TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_cashflows_timestamp ON cashflows(timestamp);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_cashflows_currency ON cashflows(currency);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_cashflows_type ON cashflows(flow_type);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_cashflows_type_ts ON cashflows(flow_type, timestamp);")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS daily_equity_snapshots (
                date TEXT PRIMARY KEY,
                total_equity_usdt REAL NOT NULL,
                net_cashflow_usdt REAL DEFAULT 0.0,
                source TEXT DEFAULT 'computed',
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # Schema migrations
        try:
            cursor.execute("ALTER TABLE positions ADD COLUMN extension_fee REAL DEFAULT 0")
        except sqlite3.OperationalError:
            pass
        try:
            cursor.execute("ALTER TABLE positions ADD COLUMN extension_fee_per_period REAL DEFAULT 0")
        except sqlite3.OperationalError:
            pass

        conn.commit()


def _upsert_orders_on_cursor(
    cursor: sqlite3.Cursor, orders: List[Dict[str, Any]], now_str: str
) -> int:
    """Upsert orders using an existing SQLite cursor and batch-backfill Margin trades."""
    count = 0
    margin_order_ids: List[int] = []
    for o in orders:
        order_id = o.get("id")
        if not order_id:
            continue
        trade_type = o.get("tradeType", "Spot")
        market = str(o.get("market", "")).upper()
        order_type = str(o.get("type", "")).lower()
        execution = o.get("execution", "")

        price = _safe_float(o.get("price"))
        amount = _safe_float(o.get("amount"))
        total_price = _safe_float(o.get("totalPrice") or o.get("totalOrderPrice"))
        if total_price == 0.0 and price > 0 and amount > 0:
            total_price = price * amount
        matched_amount = _safe_float(o.get("matchedAmount"))
        unmatched_amount = _safe_float(
            o.get("unmatchedAmount"), max(0.0, amount - matched_amount)
        )
        leverage = _safe_float(o.get("leverage"), 1.0)
        status = o.get("status", "")
        created_at = o.get("created_at")

        cursor.execute(
            """
            INSERT OR REPLACE INTO orders (
                id, trade_type, market, type, execution, price,
                amount, total_price, matched_amount, unmatched_amount, leverage, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_id,
                trade_type,
                market,
                order_type,
                execution,
                price,
                amount,
                total_price,
                matched_amount,
                unmatched_amount,
                leverage,
                status,
                created_at,
                now_str,
            ),
        )
        if str(trade_type).strip().lower() == "margin":
            try:
                margin_order_ids.append(int(order_id))
            except (ValueError, TypeError):
                pass
        count += 1

    if margin_order_ids:
        for batch in _chunked(list(dict.fromkeys(margin_order_ids))):
            placeholders = ",".join("?" for _ in batch)
            cursor.execute(
                f"UPDATE trades SET trade_type = 'Margin' "
                f"WHERE order_id IN ({placeholders}) "
                f"AND (trade_type IS NULL OR trade_type != 'Margin')",
                batch,
            )
    return count


def upsert_orders(orders: List[Dict[str, Any]], db_path: Optional[Path] = None) -> int:
    """Insert or replace orders into database."""
    if not orders:
        return 0
    init_db(db_path)
    now_str = now_irst().isoformat()
    with get_db_connection(db_path) as conn:
        return _upsert_orders_on_cursor(conn.cursor(), orders, now_str)


def get_open_orders(trade_type: Optional[str] = None, db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Retrieve active/open orders from database with optional trade_type filter ('Spot' | 'Margin')."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        query = "SELECT * FROM orders WHERE status IN ('Active', 'New', 'Inactive')"
        params = []
        if trade_type:
            query += " AND trade_type = ?"
            params.append(trade_type)
        query += " ORDER BY created_at DESC"
        cursor.execute(query, params)
        return [dict(row) for row in cursor.fetchall()]


def reconcile_open_orders(live_orders: List[Dict[str, Any]], db_path: Optional[Path] = None) -> int:
    """
    Atomically reconcile local SQLite open orders against the live snapshot from Nobitex.
    Upserts all live open orders and marks any locally Active/New/Inactive orders
    absent from the live snapshot as 'Closed' inside a single transaction.
    Returns the number of stale open orders marked as Closed.
    """
    init_db(db_path)
    live_ids: List[int] = []
    for o in live_orders:
        oid = o.get("id")
        if oid is not None:
            try:
                live_ids.append(int(oid))
            except (ValueError, TypeError):
                continue

    now_str = now_irst().isoformat()
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        if live_orders:
            _upsert_orders_on_cursor(cursor, live_orders, now_str)

        if live_ids:
            unique_ids = list(dict.fromkeys(live_ids))
            if len(unique_ids) <= _SQLITE_IN_CHUNK_SIZE:
                placeholders = ",".join("?" for _ in unique_ids)
                cursor.execute(
                    f"UPDATE orders SET status = 'Closed', updated_at = ? "
                    f"WHERE status IN ('Active', 'New', 'Inactive') AND id NOT IN ({placeholders})",
                    [now_str] + unique_ids,
                )
                closed_count = cursor.rowcount
            else:
                cursor.execute("CREATE TEMP TABLE IF NOT EXISTS _live_open_ids (id INTEGER PRIMARY KEY)")
                cursor.execute("DELETE FROM _live_open_ids")
                cursor.executemany(
                    "INSERT OR IGNORE INTO _live_open_ids (id) VALUES (?)",
                    [(oid,) for oid in unique_ids],
                )
                cursor.execute(
                    "UPDATE orders SET status = 'Closed', updated_at = ? "
                    "WHERE status IN ('Active', 'New', 'Inactive') "
                    "AND id NOT IN (SELECT id FROM _live_open_ids)",
                    (now_str,),
                )
                closed_count = cursor.rowcount
                cursor.execute("DROP TABLE IF EXISTS _live_open_ids")
        else:
            cursor.execute(
                "UPDATE orders SET status = 'Closed', updated_at = ? "
                "WHERE status IN ('Active', 'New', 'Inactive')",
                (now_str,),
            )
            closed_count = cursor.rowcount
    return closed_count


def update_order_status(order_id: int, status: str, db_path: Optional[Path] = None) -> bool:
    """Update order status (e.g. to 'Canceled') in database."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        now_str = now_irst().isoformat()
        cursor.execute(
            "UPDATE orders SET status = ?, updated_at = ? WHERE id = ?",
            (status, now_str, order_id),
        )
        return cursor.rowcount > 0


def get_max_trade_id(db_path: Optional[Path] = None) -> Optional[int]:
    """Return the highest trade ID currently stored in SQLite, or None if empty."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        row = conn.execute("SELECT MAX(id) FROM trades").fetchone()
        return int(row[0]) if row and row[0] is not None else None


def get_unlinked_trade_order_ids(limit: int = 100, db_path: Optional[Path] = None) -> List[int]:
    """Return distinct trade.order_id values not yet present in orders table."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT t.order_id
            FROM trades t
            LEFT JOIN orders o ON t.order_id = o.id
            WHERE t.order_id IS NOT NULL AND o.id IS NULL
            ORDER BY t.order_id DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [int(r[0]) for r in rows if r[0] is not None]


def reconcile_trade_types_from_orders(db_path: Optional[Path] = None) -> int:
    """Backfill trades.trade_type from linked orders.trade_type when mismatched."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE trades
            SET trade_type = (SELECT o.trade_type FROM orders o WHERE o.id = trades.order_id)
            WHERE order_id IN (SELECT id FROM orders)
              AND LOWER(COALESCE(trade_type, '')) != LOWER(COALESCE((SELECT o.trade_type FROM orders o WHERE o.id = trades.order_id), ''))
            """
        )
        updated = cursor.rowcount
        conn.commit()
        return updated


def get_known_closed_position_ids(db_path: Optional[Path] = None) -> set[int]:
    """Return IDs of all non-Open (closed/liquidated/expired) positions stored in SQLite."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        rows = conn.execute("SELECT id FROM positions WHERE status != 'Open'").fetchall()
        return {int(row[0]) for row in rows if row[0] is not None}


def get_active_position_ids(db_path: Optional[Path] = None) -> set[int]:
    """Return IDs of all currently Open positions stored in SQLite."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        rows = conn.execute("SELECT id FROM positions WHERE status = 'Open'").fetchall()
        return {int(row[0]) for row in rows if row[0] is not None}


def record_last_sync(db_path: Optional[Path] = None) -> str:
    """Persist current IRST timestamp as metadata['last_sync']."""
    init_db(db_path)
    now_str = now_irst().isoformat()
    with get_db_connection(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES ('last_sync', ?)",
            (now_str,),
        )
        conn.commit()
    return now_str


def set_metadata_json(key: str, data: Any, db_path: Optional[Path] = None) -> str:
    """Store a JSON-serializable payload with an IRST updated_at timestamp in metadata table."""
    init_db(db_path)
    now_str = now_irst().isoformat()
    payload = json.dumps({"updated_at": now_str, "data": data}, ensure_ascii=False)
    with get_db_connection(db_path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
            (key, payload),
        )
        conn.commit()
    return now_str


def get_metadata_cache(
    key: str,
    ttl_seconds: float = 43200.0,
    db_path: Optional[Path] = None,
) -> Tuple[Optional[Any], bool]:
    """
    Retrieve cached JSON metadata as (data, is_stale).
    Returns (None, True) if missing/corrupt. Always returns cached data even when stale
    so offline-first callers degrade gracefully.
    """
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
    if not row or not row[0]:
        return None, True
    try:
        parsed = json.loads(row[0])
        if not isinstance(parsed, dict) or "data" not in parsed:
            return parsed, True
        data = parsed.get("data")
        updated_str = parsed.get("updated_at")
        if not updated_str:
            return data, True
        dt = datetime.fromisoformat(str(updated_str))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (now_irst() - dt).total_seconds()
        return data, age >= ttl_seconds
    except Exception:
        return None, True


def get_metadata_json(key: str, db_path: Optional[Path] = None) -> Optional[Any]:
    """Return cached JSON metadata data payload (or None if not cached)."""
    data, _ = get_metadata_cache(key, db_path=db_path)
    return data


def upsert_trades(
    trades: List[Dict[str, Any]],
    order_type_map: Optional[Dict[int, str]] = None,
    db_path: Optional[Path] = None,
) -> int:
    """Insert or replace trades into database. Returns count of upserted records."""
    if not trades:
        return 0

    init_db(db_path)
    count = 0

    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()

        if order_type_map is None:
            order_type_map = {}
            incoming_oids = list(
                dict.fromkeys(
                    t.get("orderId") for t in trades if t.get("orderId") is not None
                )
            )
            for batch in _chunked(incoming_oids):
                placeholders = ",".join("?" for _ in batch)
                cursor.execute(
                    f"SELECT id, trade_type FROM orders WHERE id IN ({placeholders})",
                    batch,
                )
                for row in cursor.fetchall():
                    order_type_map[row["id"]] = row["trade_type"]

        for t in trades:
            trade_id = t.get("id")
            if not trade_id:
                continue

            order_id = t.get("orderId")
            market = str(t.get("market", "")).upper()
            src_curr = t.get("srcCurrency", "")
            dst_curr = t.get("dstCurrency", "")
            side = str(t.get("type", "")).lower()
            exec_trade_type = order_type_map.get(order_id, "Spot")

            try:
                price = float(t.get("price", 0.0))
            except (ValueError, TypeError):
                price = 0.0

            try:
                amount = float(t.get("amount", 0.0))
            except (ValueError, TypeError):
                amount = 0.0

            try:
                total = float(t.get("total", 0.0))
            except (ValueError, TypeError):
                total = 0.0

            try:
                fee = float(t.get("fee", 0.0))
            except (ValueError, TypeError):
                fee = 0.0

            timestamp = str(t.get("timestamp", ""))

            cursor.execute(
                """
                INSERT INTO trades (
                    id, order_id, market, src_currency, dst_currency,
                    type, price, amount, total, fee, timestamp, trade_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    order_id = excluded.order_id,
                    market = excluded.market,
                    src_currency = excluded.src_currency,
                    dst_currency = excluded.dst_currency,
                    type = excluded.type,
                    price = excluded.price,
                    amount = excluded.amount,
                    total = excluded.total,
                    fee = excluded.fee,
                    timestamp = excluded.timestamp,
                    trade_type = CASE
                        WHEN excluded.trade_type = 'Margin' THEN 'Margin'
                        ELSE COALESCE(trades.trade_type, excluded.trade_type)
                    END
                """,
                (
                    trade_id,
                    order_id,
                    market,
                    src_curr,
                    dst_curr,
                    side,
                    price,
                    amount,
                    total,
                    fee,
                    timestamp,
                    exec_trade_type,
                ),
            )
            count += 1

        # Record last sync time
        now_str = now_irst().isoformat()
        cursor.execute(
            "INSERT OR REPLACE INTO metadata (key, value) VALUES ('last_sync', ?)",
            (now_str,),
        )
        conn.commit()

    return count


def _build_trades_where_clause(
    exclude_fiat_stable: bool = True,
    trade_type: Optional[str] = None,
    execution_type: Optional[str] = None,
    market: Optional[str] = None,
    symbol: Optional[str] = None,
    search: Optional[str] = None,
    tag: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> Tuple[str, List[Any]]:
    """Build parameterized WHERE clause for trades queries."""
    conditions: List[str] = []
    params: List[Any] = []

    if exclude_fiat_stable:
        placeholders = ",".join("?" for _ in EXCLUDED_MARKETS)
        conditions.append(f"market NOT IN ({placeholders})")
        params.extend(list(EXCLUDED_MARKETS))

    if trade_type:
        conditions.append("type = ?")
        params.append(trade_type.lower())

    if execution_type:
        et_lower = execution_type.strip().lower()
        if et_lower == "spot":
            conditions.append("trade_type = 'Spot'")
        elif et_lower == "margin":
            conditions.append("trade_type = 'Margin'")

    if market and market != "ALL":
        conditions.append("market = ?")
        params.append(market.upper())
    elif symbol and symbol.strip():
        escaped_sym = _escape_like(symbol.strip().upper())
        conditions.append("market LIKE ? ESCAPE '\\'")
        params.append(f"{escaped_sym}-%")

    if search and search.strip():
        s = f"%{_escape_like(search.strip().lower())}%"
        conditions.append(
            "(CAST(id AS TEXT) LIKE ? ESCAPE '\\' "
            "OR CAST(order_id AS TEXT) LIKE ? ESCAPE '\\' "
            "OR LOWER(market) LIKE ? ESCAPE '\\')"
        )
        params.extend([s, s, s])

    if tag and tag.strip():
        tag_val = f'%"{_escape_like(tag.strip())}"%'
        conditions.append(
            "EXISTS (SELECT 1 FROM trade_journal tj "
            "WHERE tj.entry_type = 'trade' AND tj.target_id = trades.id "
            "AND tj.tags LIKE ? ESCAPE '\\')"
        )
        params.append(tag_val)

    utc_from, utc_to = irst_date_bounds_to_utc_iso(from_date, to_date)
    if utc_from:
        conditions.append("timestamp >= ?")
        params.append(utc_from)

    if utc_to:
        conditions.append("timestamp <= ?")
        params.append(utc_to)

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    return where_clause, params


def _fetch_journal_map(
    cursor: sqlite3.Cursor, entry_type: str, target_ids: List[int]
) -> Dict[int, Dict[str, Any]]:
    """Fetch trade_journal entries for a list of IDs in chunked IN batches."""
    journal_map: Dict[int, Dict[str, Any]] = {}
    if not target_ids:
        return journal_map
    for batch in _chunked(list(dict.fromkeys(target_ids))):
        placeholders = ",".join("?" for _ in batch)
        cursor.execute(
            f"SELECT target_id, notes, tags, rating, updated_at "
            f"FROM trade_journal WHERE entry_type = ? AND target_id IN ({placeholders})",
            [entry_type] + batch,
        )
        for jrow in cursor.fetchall():
            jd = dict(jrow)
            jd["tags"] = _parse_journal_tags(jd.get("tags"))
            journal_map[jd["target_id"]] = jd
    return journal_map


def get_trades(
    exclude_fiat_stable: bool = True,
    trade_type: Optional[str] = None,
    execution_type: Optional[str] = None,
    market: Optional[str] = None,
    symbol: Optional[str] = None,
    search: Optional[str] = None,
    tag: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
    sort_by: str = "timestamp",
    sort_desc: bool = True,
    db_path: Optional[Path] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Retrieve trades matching filters with pagination and total count.
    """
    init_db(db_path)

    where_clause, params = _build_trades_where_clause(
        exclude_fiat_stable=exclude_fiat_stable,
        trade_type=trade_type,
        execution_type=execution_type,
        market=market,
        symbol=symbol,
        search=search,
        tag=tag,
        from_date=from_date,
        to_date=to_date,
    )

    # Validate sort columns to avoid SQL injection (supports multi-column sort)
    valid_sort_cols = {
        "id",
        "order_id",
        "market",
        "type",
        "price",
        "amount",
        "net_amount",
        "total",
        "fee",
        "timestamp",
        "trade_type",
    }
    order_parts = []

    if sort_by:
        for part in str(sort_by).split(","):
            part = part.strip()
            if not part:
                continue
            if ":" in part:
                col_name, dir_name = part.split(":", 1)
                col_name = col_name.strip().lower()
                direction = "DESC" if dir_name.strip().lower() == "desc" else "ASC"
            else:
                col_name = part.lower()
                direction = "DESC" if sort_desc else "ASC"

            if col_name == "net_amount":
                order_parts.append(f"(CASE WHEN LOWER(type) = 'buy' THEN (amount - fee) ELSE 0 END) {direction}")
            elif col_name in valid_sort_cols:
                order_parts.append(f"{col_name} {direction}")

    if not order_parts:
        order_parts.append("timestamp DESC")

    order_clause = f"ORDER BY {', '.join(order_parts)}"

    safe_page_size = max(1, int(page_size))
    offset = (max(1, int(page)) - 1) * safe_page_size

    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()

        # Count query
        count_sql = f"SELECT COUNT(*) FROM trades {where_clause}"
        cursor.execute(count_sql, params)
        total_count = cursor.fetchone()[0]

        # Data query with computed net_amount (amount - fee for buys)
        data_sql = f"""
            SELECT *,
                   CASE WHEN LOWER(type) = 'buy' THEN ROUND(MAX(0.0, amount - fee), 8) ELSE NULL END AS net_amount
            FROM trades {where_clause} {order_clause} LIMIT ? OFFSET ?
        """
        cursor.execute(data_sql, params + [safe_page_size, offset])
        rows = [dict(row) for row in cursor.fetchall()]

        # Attach journal entry to each trade if present (chunked IN)
        trade_ids = [r["id"] for r in rows]
        if trade_ids:
            journal_map = _fetch_journal_map(cursor, "trade", trade_ids)
            for r in rows:
                r["journal"] = journal_map.get(r["id"])

    return rows, total_count


def iter_trades_for_export(
    exclude_fiat_stable: bool = True,
    trade_type: Optional[str] = None,
    execution_type: Optional[str] = None,
    market: Optional[str] = None,
    symbol: Optional[str] = None,
    search: Optional[str] = None,
    tag: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    batch_size: int = 500,
    db_path: Optional[Path] = None,
) -> Iterator[List[Dict[str, Any]]]:
    """Yield matching trades in bounded batches for streaming CSV export (no journal N+1)."""
    init_db(db_path)
    where_clause, params = _build_trades_where_clause(
        exclude_fiat_stable=exclude_fiat_stable,
        trade_type=trade_type,
        execution_type=execution_type,
        market=market,
        symbol=symbol,
        search=search,
        tag=tag,
        from_date=from_date,
        to_date=to_date,
    )
    safe_batch = max(1, min(int(batch_size), 2000))
    offset = 0
    while True:
        with get_db_connection(db_path) as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"""
                SELECT id, order_id, timestamp, market, trade_type, type,
                       price, amount,
                       CASE WHEN LOWER(type) = 'buy' THEN ROUND(MAX(0.0, amount - fee), 8) ELSE NULL END AS net_amount,
                       total, fee, src_currency, dst_currency
                FROM trades {where_clause}
                ORDER BY timestamp DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                params + [safe_batch, offset],
            )
            batch = [dict(row) for row in cursor.fetchall()]
        if not batch:
            break
        yield batch
        if len(batch) < safe_batch:
            break
        offset += len(batch)


def get_distinct_markets(db_path: Optional[Path] = None) -> List[str]:
    """Get list of all distinct markets currently recorded in database."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT DISTINCT market FROM trades ORDER BY market ASC")
        return [row[0] for row in cursor.fetchall()]


def get_stats(db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Get aggregate statistics for the dashboard cards in a single trades pass."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        placeholders = ",".join("?" for _ in EXCLUDED_MARKETS)
        cursor.execute(
            f"""
            SELECT
                COUNT(*) AS total_trades,
                COALESCE(SUM(CASE WHEN market NOT IN ({placeholders}) THEN 1 ELSE 0 END), 0) AS crypto_trades,
                COALESCE(SUM(CASE WHEN type = 'buy' THEN 1 ELSE 0 END), 0) AS buy_trades,
                COALESCE(SUM(CASE WHEN type = 'sell' THEN 1 ELSE 0 END), 0) AS sell_trades,
                COUNT(DISTINCT market) AS active_markets,
                MAX(timestamp) AS latest_trade_time
            FROM trades
            """,
            list(EXCLUDED_MARKETS),
        )
        agg = cursor.fetchone()
        total_trades = int(agg["total_trades"] or 0)
        crypto_trades = int(agg["crypto_trades"] or 0)
        buy_trades = int(agg["buy_trades"] or 0)
        sell_trades = int(agg["sell_trades"] or 0)
        active_markets = int(agg["active_markets"] or 0)
        latest_trade_time = agg["latest_trade_time"]

        row = cursor.execute("SELECT value FROM metadata WHERE key = 'last_sync'").fetchone()
        last_sync = row[0] if row else None

    return {
        "total_trades": total_trades,
        "crypto_trades": crypto_trades,
        "fiat_stable_trades": total_trades - crypto_trades,
        "buy_trades": buy_trades,
        "sell_trades": sell_trades,
        "active_markets_count": active_markets,
        "last_sync": last_sync,
        "latest_trade_time": latest_trade_time,
    }


def upsert_wallet_snapshots(
    wallets: List[Dict[str, Any]],
    wallet_type: str = "spot",
    db_path: Optional[Path] = None,
) -> int:
    """Store wallet balances in SQLite segmented by wallet_type ('spot' | 'margin')."""
    if not wallets:
        return 0
    init_db(db_path)
    count = 0
    now_str = now_irst().isoformat()
    default_wtype = (wallet_type or "spot").strip().lower()
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        for w in wallets:
            curr = str(w.get("currency", "")).upper()
            if not curr:
                continue
            wtype = str(w.get("type") or w.get("wallet_type") or default_wtype).strip().lower()
            if wtype not in ("spot", "margin"):
                wtype = default_wtype
            try:
                bal = float(w.get("balance", 0.0))
                active_bal = float(w.get("activeBalance", w.get("active_balance", bal)))
            except (ValueError, TypeError):
                bal = 0.0
                active_bal = 0.0
            cursor.execute(
                """
                INSERT OR REPLACE INTO wallet_snapshots (currency, wallet_type, balance, active_balance, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (curr, wtype, bal, active_bal, now_str),
            )
            count += 1
        conn.commit()
    return count


def get_wallet_snapshots(
    wallet_type: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Retrieve saved wallet balances (optionally filtered by wallet_type='spot'|'margin')."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        if wallet_type:
            cursor.execute(
                "SELECT currency, wallet_type, balance, active_balance, updated_at FROM wallet_snapshots WHERE wallet_type = ?",
                (wallet_type.strip().lower(),),
            )
        else:
            cursor.execute(
                "SELECT currency, wallet_type, balance, active_balance, updated_at FROM wallet_snapshots"
            )
        return [dict(row) for row in cursor.fetchall()]


def upsert_market_prices(prices: Dict[str, Any], db_path: Optional[Path] = None) -> int:
    """Store market prices in SQLite."""
    if not prices:
        return 0
    init_db(db_path)
    count = 0
    now_str = now_irst().isoformat()
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        for market, data in prices.items():
            if not isinstance(data, dict):
                continue
            try:
                latest = float(data.get("latest", 0.0))
                day_change = float(data.get("dayChange", 0.0))
                day_high = float(data.get("dayHigh", 0.0))
                day_low = float(data.get("dayLow", 0.0))
            except (ValueError, TypeError):
                continue
            cursor.execute(
                """
                INSERT OR REPLACE INTO market_prices (market, latest, day_change, day_high, day_low, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (market.lower(), latest, day_change, day_high, day_low, now_str),
            )
            count += 1
        conn.commit()
    return count


def get_market_prices(db_path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Retrieve stored market prices as a dictionary."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT market, latest, day_change, day_high, day_low, updated_at FROM market_prices")
        prices = {}
        for row in cursor.fetchall():
            m = row["market"].lower()
            prices[m] = {
                "latest": row["latest"],
                "dayChange": row["day_change"],
                "dayHigh": row["day_high"],
                "dayLow": row["day_low"],
                "updated_at": row["updated_at"],
            }
        return prices


def get_stablecoin_arbitrage_trades(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Spot trades on stablecoin markets (USDC/DAI vs USDT/RLS, plus USDT-RLS) in chronological order."""
    init_db(db_path)
    markets = ["USDC-USDT", "USDC-RLS", "DAI-USDT", "DAI-RLS", "USDT-RLS"]
    placeholders = ",".join("?" for _ in markets)
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"""
            SELECT id, market, type, price, amount, total, fee, timestamp
            FROM trades
            WHERE trade_type = 'Spot' AND UPPER(market) IN ({placeholders})
            ORDER BY timestamp ASC, id ASC
            """,
            markets,
        )
        return [dict(r) for r in cursor.fetchall()]


def get_all_crypto_trades_chronological(
    since_date: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    trade_type: Optional[str] = "Spot",
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Retrieve all non-fiat-stable trades ordered chronologically for PnL calculation."""
    init_db(db_path)
    placeholders = ",".join("?" for _ in EXCLUDED_MARKETS)
    conditions = [f"market NOT IN ({placeholders})"]
    params: List[Any] = list(EXCLUDED_MARKETS)

    if trade_type:
        conditions.append("trade_type = ?")
        params.append(trade_type)

    effective_from = from_date or since_date
    utc_from, utc_to = irst_date_bounds_to_utc_iso(effective_from, to_date)
    if utc_from:
        conditions.append("timestamp >= ?")
        params.append(utc_from)

    if utc_to:
        conditions.append("timestamp <= ?")
        params.append(utc_to)

    sql = f"""
        SELECT *,
               CASE WHEN LOWER(type) = 'buy' THEN ROUND(MAX(0.0, amount - fee), 8) ELSE NULL END AS net_amount
        FROM trades
        WHERE {' AND '.join(conditions)}
        ORDER BY timestamp ASC, id ASC
    """
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(sql, params)
        return [dict(row) for row in cursor.fetchall()]


def get_margin_trades(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Retrieve all margin trades from database."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM trades WHERE trade_type = 'Margin' ORDER BY timestamp ASC")
        return [dict(row) for row in cursor.fetchall()]


def upsert_positions(positions: List[Dict[str, Any]], db_path: Optional[Path] = None) -> int:
    """Store or update margin/leverage positions in SQLite."""
    if not positions:
        return 0
    init_db(db_path)
    count = 0
    now_str = now_irst().isoformat()
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        for p in positions:
            pos_id = p.get("id")
            if not pos_id:
                continue

            status = str(p.get("status", "")).strip()
            side = str(p.get("side", "")).strip().lower()
            src_curr = str(p.get("srcCurrency", "")).strip().upper()
            dst_curr = str(p.get("dstCurrency", "")).strip().upper()
            margin_type = str(p.get("marginType", ""))

            leverage = _safe_float(p.get("leverage"), 1.0)
            collateral = _safe_float(p.get("collateral"), 0.0)
            entry_price = _safe_float(p.get("entryPrice"), 0.0)
            exit_price = _safe_float(p.get("exitPrice"), 0.0)
            liq_price = _safe_float(p.get("liquidationPrice"), 0.0)
            mark_price = _safe_float(p.get("markPrice"), 0.0)
            pnl = _safe_float(p.get("PNL", p.get("unrealizedPNL")), 0.0)
            pnl_pct = _safe_float(p.get("PNLPercent", p.get("unrealizedPNLPercent")), 0.0)
            pool_share = _safe_float(p.get("poolPNLShare"), 0.0)
            extension_fee = _safe_float(p.get("extensionFee", p.get("extension_fee")), 0.0)
            explicit_per_period = _safe_float(p.get("extension_fee_per_period"), 0.0)
            extension_fee_per_period = (
                extension_fee
                if (status == "Open" and extension_fee > 0)
                else explicit_per_period
            )

            opened_at = p.get("openedAt")
            closed_at = p.get("closedAt")
            created_at = p.get("createdAt")

            cursor.execute(
                """
                INSERT INTO positions (
                    id, status, side, src_currency, dst_currency, margin_type,
                    leverage, collateral, entry_price, exit_price, liquidation_price,
                    mark_price, pnl, pnl_percent, pool_pnl_share, extension_fee,
                    extension_fee_per_period, opened_at, closed_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status = excluded.status,
                    side = excluded.side,
                    src_currency = excluded.src_currency,
                    dst_currency = excluded.dst_currency,
                    margin_type = excluded.margin_type,
                    leverage = excluded.leverage,
                    collateral = excluded.collateral,
                    entry_price = excluded.entry_price,
                    exit_price = excluded.exit_price,
                    liquidation_price = excluded.liquidation_price,
                    mark_price = excluded.mark_price,
                    pnl = excluded.pnl,
                    pnl_percent = excluded.pnl_percent,
                    pool_pnl_share = excluded.pool_pnl_share,
                    extension_fee = excluded.extension_fee,
                    extension_fee_per_period = CASE
                        WHEN excluded.extension_fee_per_period > 0 THEN excluded.extension_fee_per_period
                        ELSE COALESCE(positions.extension_fee_per_period, 0)
                    END,
                    opened_at = excluded.opened_at,
                    closed_at = excluded.closed_at,
                    created_at = excluded.created_at,
                    updated_at = excluded.updated_at
                """,
                (
                    pos_id,
                    status,
                    side,
                    src_curr,
                    dst_curr,
                    margin_type,
                    leverage,
                    collateral,
                    entry_price,
                    exit_price,
                    liq_price,
                    mark_price,
                    pnl,
                    pnl_pct,
                    pool_share,
                    extension_fee,
                    extension_fee_per_period,
                    opened_at,
                    closed_at,
                    created_at,
                    now_str,
                ),
            )
            count += 1
    return count


def get_positions(
    status: Optional[str] = None, db_path: Optional[Path] = None
) -> List[Dict[str, Any]]:
    """Retrieve positions from SQLite. status can be 'active' (Open) or 'past' (Closed/Liquidated)."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        if status == "active" or status == "Open":
            cursor.execute(
                "SELECT * FROM positions WHERE status = 'Open' ORDER BY opened_at DESC"
            )
        elif status == "past":
            cursor.execute(
                "SELECT * FROM positions WHERE status != 'Open' ORDER BY closed_at DESC, opened_at DESC"
            )
        else:
            cursor.execute("SELECT * FROM positions ORDER BY opened_at DESC")
        rows = [dict(row) for row in cursor.fetchall()]

        pos_ids = [r["id"] for r in rows]
        if pos_ids:
            journal_map = _fetch_journal_map(cursor, "position", pos_ids)
            for r in rows:
                r["journal"] = journal_map.get(r["id"])

        return rows


def upsert_btc_daily_history(
    records: List[Dict[str, Any]], db_path: Optional[Path] = None
) -> int:
    """Insert or replace BTC daily close prices into database."""
    if not records:
        return 0
    init_db(db_path)
    count = 0
    now_str = now_irst().isoformat()
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        for r in records:
            date_str = str(r.get("date", ""))
            try:
                close_price = float(r.get("close_price", 0.0))
            except (ValueError, TypeError):
                continue
            if not date_str or close_price <= 0:
                continue
            cursor.execute(
                """
                INSERT INTO btc_daily_history (date, close_price, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(date) DO UPDATE SET
                    close_price=excluded.close_price,
                    updated_at=excluded.updated_at
                """,
                (date_str, close_price, now_str),
            )
            count += 1
        conn.commit()
    return count


def get_btc_daily_history(
    since_date: Optional[str] = None,
    until_date: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, float]:
    """Retrieve cached BTC daily close prices mapped as { 'YYYY-MM-DD': close_price }."""
    init_db(db_path)
    query = "SELECT date, close_price FROM btc_daily_history WHERE 1=1"
    params = []
    if since_date:
        query += " AND date >= ?"
        params.append(since_date)
    if until_date:
        query += " AND date <= ?"
        params.append(until_date)
    query += " ORDER BY date ASC"

    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(query, params)
        return {row["date"]: float(row["close_price"]) for row in cursor.fetchall()}


def upsert_journal_entry(
    entry_type: str,
    target_id: int,
    notes: str = "",
    tags: Optional[List[str]] = None,
    rating: int = 0,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Insert or update a journal entry for a trade or position."""
    init_db(db_path)
    if tags is None:
        tags = []
    tags_json = json.dumps(tags, ensure_ascii=False)
    now_str = now_irst().isoformat()
    trade_id = target_id if entry_type == "trade" else None
    position_id = target_id if entry_type == "position" else None

    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO trade_journal (entry_type, target_id, trade_id, position_id, notes, tags, rating, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entry_type, target_id) DO UPDATE SET
                notes = excluded.notes,
                tags = excluded.tags,
                rating = excluded.rating,
                trade_id = excluded.trade_id,
                position_id = excluded.position_id,
                updated_at = excluded.updated_at
            """,
            (entry_type, target_id, trade_id, position_id, notes, tags_json, rating, now_str, now_str),
        )
        conn.commit()

        cursor.execute(
            "SELECT * FROM trade_journal WHERE entry_type = ? AND target_id = ?",
            (entry_type, target_id),
        )
        row = cursor.fetchone()
        if row:
            res = dict(row)
            try:
                res["tags"] = json.loads(res.get("tags") or "[]")
            except Exception:
                res["tags"] = []
            return res
        return {}


def get_journal_entry(
    entry_type: str, target_id: int, db_path: Optional[Path] = None
) -> Optional[Dict[str, Any]]:
    """Retrieve a single journal entry for a trade or position."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM trade_journal WHERE entry_type = ? AND target_id = ?",
            (entry_type, target_id),
        )
        row = cursor.fetchone()
        if not row:
            return None
        res = dict(row)
        try:
            res["tags"] = json.loads(res.get("tags") or "[]")
        except Exception:
            res["tags"] = []
        return res


def get_all_journal_entries(
    entry_type: Optional[str] = None, db_path: Optional[Path] = None
) -> List[Dict[str, Any]]:
    """Retrieve all journal entries, optionally filtered by entry_type."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        if entry_type:
            cursor.execute(
                "SELECT * FROM trade_journal WHERE entry_type = ? ORDER BY updated_at DESC",
                (entry_type,),
            )
        else:
            cursor.execute("SELECT * FROM trade_journal ORDER BY updated_at DESC")
        entries = []
        for row in cursor.fetchall():
            d = dict(row)
            try:
                d["tags"] = json.loads(d.get("tags") or "[]")
            except Exception:
                d["tags"] = []
            entries.append(d)
        return entries


def delete_journal_entry(
    entry_type: str, target_id: int, db_path: Optional[Path] = None
) -> bool:
    """Delete a journal entry."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM trade_journal WHERE entry_type = ? AND target_id = ?",
            (entry_type, target_id),
        )
        conn.commit()
        return cursor.rowcount > 0


def get_journal_tags_summary(db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Aggregate tags usage across all journal entries."""
    entries = get_all_journal_entries(db_path=db_path)
    tag_counts: Dict[str, int] = {}
    for e in entries:
        for t in e.get("tags", []):
            if t:
                tag_counts[t] = tag_counts.get(t, 0) + 1

    summary = [{"tag": k, "count": v} for k, v in tag_counts.items()]
    summary.sort(key=lambda x: x["count"], reverse=True)
    return summary


def get_chart_state(symbol: str, db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Retrieve saved overlays, indicators, and timeframe for a symbol."""
    init_db(db_path)
    clean_symbol = symbol.strip().upper()
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT symbol, overlays, indicators, timeframe, updated_at FROM chart_drawings WHERE symbol = ?",
            (clean_symbol,),
        )
        row = cursor.fetchone()
        if not row:
            return {
                "symbol": clean_symbol,
                "overlays": [],
                "indicators": ["VOL"],
                "timeframe": "1D",
                "updated_at": None,
            }

        try:
            overlays = json.loads(row["overlays"] or "[]")
        except Exception:
            overlays = []
        try:
            indicators = json.loads(row["indicators"] or "[]")
        except Exception:
            indicators = ["VOL"]

        return {
            "symbol": row["symbol"],
            "overlays": overlays,
            "indicators": indicators,
            "timeframe": row["timeframe"] or "1D",
            "updated_at": row["updated_at"],
        }


def save_chart_state(
    symbol: str,
    overlays: Optional[List[Dict[str, Any]]] = None,
    indicators: Optional[List[str]] = None,
    timeframe: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> bool:
    """Save or update chart overlays, active indicators, and timeframe for a symbol."""
    init_db(db_path)
    clean_symbol = symbol.strip().upper()
    overlays_json = json.dumps(overlays or [])
    indicators_json = json.dumps(indicators or ["VOL"])
    tf = timeframe or "1D"
    now_str = now_irst().isoformat()

    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO chart_drawings (symbol, overlays, indicators, timeframe, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                overlays = excluded.overlays,
                indicators = excluded.indicators,
                timeframe = excluded.timeframe,
                updated_at = excluded.updated_at
            """,
            (clean_symbol, overlays_json, indicators_json, tf, now_str),
        )
        conn.commit()
        return True


def upsert_cashflows(
    records: List[Dict[str, Any]],
    flow_type: str,
    db_path: Optional[Path] = None,
) -> int:
    """
    Insert or update deposit/withdrawal cashflow records in SQLite.
    IDs are namespaced as '{flow_type}:{raw_id}' so deposit & withdraw IDs never collide.
    """
    if not records:
        return 0
    ftype = (flow_type or "").strip().lower()
    if ftype not in ("deposit", "withdraw"):
        raise ValueError("flow_type must be 'deposit' or 'withdraw'")

    init_db(db_path)
    count = 0
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        for r in records:
            if not isinstance(r, dict):
                continue
            tx_obj = r.get("transaction") if isinstance(r.get("transaction"), dict) else {}
            wallet_obj = r.get("wallet") if isinstance(r.get("wallet"), dict) else {}

            raw_id = r.get("id") or tx_obj.get("id") or r.get("txHash") or r.get("hash")
            if raw_id is None:
                continue
            raw_id_str = str(raw_id).strip()
            cf_id = raw_id_str if raw_id_str.startswith(f"{ftype}:") else f"{ftype}:{raw_id_str}"

            curr = str(r.get("currency") or wallet_obj.get("currency") or "").strip().upper()
            if not curr:
                # Nobitex bank card/cobank/directDebit deposit endpoints don't return top-level currency, defaulting to RLS
                if "depositType" in r or "userBankAccount" in r or "userBankCard" in r:
                    curr = "RLS"
                else:
                    continue

            try:
                amount = abs(float(r.get("amount", tx_obj.get("amount", 0.0))))
            except (ValueError, TypeError):
                continue
            if amount <= 0:
                continue

            tx_hash = str(r.get("txHash") or r.get("hash") or r.get("blockchainUrl") or "").strip()
            raw_status = r.get("status") or r.get("state")
            if raw_status is None and "confirmed" in r:
                raw_status = "confirmed" if r.get("confirmed") else "unconfirmed"
            status = str(raw_status or "confirmed").strip()

            ts = str(
                r.get("createdAt")
                or r.get("created_at")
                or tx_obj.get("created_at")
                or r.get("date")
                or r.get("timestamp")
                or now_irst().isoformat()
            ).strip()

            cursor.execute(
                """
                INSERT INTO cashflows (id, flow_type, currency, amount, tx_hash, status, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    currency = excluded.currency,
                    amount = excluded.amount,
                    tx_hash = excluded.tx_hash,
                    status = excluded.status,
                    timestamp = excluded.timestamp
                """,
                (cf_id, ftype, curr, amount, tx_hash, status, ts),
            )
            count += 1
        conn.commit()
    return count


def get_cashflows(
    flow_type: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    confirmed_only: bool = True,
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Retrieve stored deposit/withdrawal cashflows ordered chronologically."""
    init_db(db_path)
    conditions: List[str] = []
    params: List[Any] = []

    if flow_type:
        conditions.append("flow_type = ?")
        params.append(flow_type.strip().lower())

    utc_from, utc_to = irst_date_bounds_to_utc_iso(from_date, to_date)
    if utc_from:
        conditions.append("timestamp >= ?")
        params.append(utc_from)
    if utc_to:
        conditions.append("timestamp <= ?")
        params.append(utc_to)

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    sql = f"SELECT * FROM cashflows {where_clause} ORDER BY timestamp ASC"

    with get_db_connection(db_path) as conn:
        rows = [dict(row) for row in conn.execute(sql, params).fetchall()]

    if confirmed_only:
        rows = [
            r for r in rows
            if str(r.get("status") or "").strip().lower() not in _EXCLUDED_CASHFLOW_STATUSES
        ]
    return rows


def upsert_daily_equity_snapshots(
    records: List[Dict[str, Any]],
    db_path: Optional[Path] = None,
) -> int:
    """Insert or update daily equity snapshots in SQLite."""
    if not records:
        return 0
    init_db(db_path)
    count = 0
    now_str = now_irst().isoformat()
    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        for r in records:
            d_str = str(r.get("date") or "").strip()[:10]
            if not d_str:
                continue
            try:
                eq = float(r.get("total_equity_usdt", 0.0))
                cf = float(r.get("net_cashflow_usdt", 0.0))
            except (ValueError, TypeError):
                continue
            source = str(r.get("source") or "computed").strip()
            cursor.execute(
                """
                INSERT INTO daily_equity_snapshots (date, total_equity_usdt, net_cashflow_usdt, source, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(date) DO UPDATE SET
                    total_equity_usdt = excluded.total_equity_usdt,
                    net_cashflow_usdt = excluded.net_cashflow_usdt,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (d_str, eq, cf, source, now_str),
            )
            count += 1
        conn.commit()
    return count


def get_daily_equity_snapshots(
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Dict[str, Any]]:
    """Retrieve stored daily equity snapshots keyed by YYYY-MM-DD."""
    init_db(db_path)
    conditions: List[str] = []
    params: List[Any] = []
    if from_date:
        conditions.append("date >= ?")
        params.append(from_date[:10])
    if to_date:
        conditions.append("date <= ?")
        params.append(to_date[:10])
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    sql = f"SELECT * FROM daily_equity_snapshots {where_clause} ORDER BY date ASC"
    with get_db_connection(db_path) as conn:
        return {row["date"]: dict(row) for row in conn.execute(sql, params).fetchall()}




