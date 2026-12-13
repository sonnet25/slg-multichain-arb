import os
import sqlite3
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional
from backend.config import settings

_DB_LOCK = threading.Lock()


def _resolve_db_path() -> str:
    path = settings.DB_PATH or "/tmp/slg_arb.db"
    parent = os.path.dirname(path) or "."
    if os.path.isdir(parent) and os.access(parent, os.W_OK):
        return path
    tmp_dir = tempfile.gettempdir()
    if os.path.isdir(tmp_dir) and os.access(tmp_dir, os.W_OK):
        return os.path.join(tmp_dir, os.path.basename(path))
    return os.path.join(os.getcwd(), os.path.basename(path))


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_resolve_db_path(), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db() -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS scanned_routes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_id TEXT NOT NULL, pair TEXT NOT NULL,
                    source_chain TEXT NOT NULL, target_chain TEXT NOT NULL,
                    source_dex TEXT NOT NULL, bridge_portal TEXT NOT NULL,
                    target_dex TEXT NOT NULL, route_path TEXT NOT NULL,
                    investment_usd REAL NOT NULL, gross_spread_pct REAL NOT NULL,
                    swap_fee_usd REAL NOT NULL, bridge_fee_usd REAL NOT NULL,
                    gas_fee_usd REAL NOT NULL, slippage_usd REAL NOT NULL,
                    total_fees_usd REAL NOT NULL, net_profit_usd REAL NOT NULL,
                    net_profit_pct REAL NOT NULL, source_liq_usd REAL NOT NULL,
                    target_liq_usd REAL NOT NULL, liquidity_ok INTEGER NOT NULL,
                    verdict TEXT NOT NULL, reason TEXT, created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS signals (
                    id TEXT PRIMARY KEY, pair TEXT NOT NULL,
                    token_symbol TEXT NOT NULL, source_chain TEXT NOT NULL,
                    target_chain TEXT NOT NULL, source_dex TEXT NOT NULL,
                    bridge_portal TEXT NOT NULL, target_dex TEXT NOT NULL,
                    route_path TEXT NOT NULL, investment_usd REAL NOT NULL,
                    gross_spread_pct REAL NOT NULL, swap_fee_usd REAL NOT NULL,
                    bridge_fee_usd REAL NOT NULL, gas_fee_usd REAL NOT NULL,
                    slippage_usd REAL NOT NULL, total_fees_usd REAL NOT NULL,
                    net_profit_usd REAL NOT NULL, net_profit_pct REAL NOT NULL,
                    source_liq_usd REAL NOT NULL, bridge_liq_status TEXT NOT NULL,
                    target_liq_usd REAL NOT NULL, liquidity_status TEXT NOT NULL,
                    groq_verdict TEXT NOT NULL, tx_preview_json TEXT,
                    status TEXT NOT NULL, tg_msg_id INTEGER,
                    invalidation_reason TEXT, execution_note TEXT,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS invalidation_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    signal_id TEXT NOT NULL, pair TEXT NOT NULL,
                    route_path TEXT NOT NULL, reason TEXT NOT NULL,
                    net_profit_pct REAL NOT NULL, created_at REAL NOT NULL
                );
                """
            )
            conn.execute("""
                CREATE TABLE IF NOT EXISTS pending_closes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    signal_id TEXT NOT NULL, dst_chain_key TEXT NOT NULL,
                    token_symbol TEXT NOT NULL, token_addr TEXT NOT NULL,
                    pre_balance_raw TEXT NOT NULL, owner TEXT NOT NULL,
                    status TEXT NOT NULL, tx_hash TEXT, note TEXT,
                    created_at REAL NOT NULL, expires_at REAL NOT NULL
                )
            """)
            conn.commit()
        finally:
            conn.close()


def insert_scanned_routes(routes: List[Dict[str, Any]]) -> None:
    if not routes:
        return
    now = time.time()
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.executemany(
                """
                INSERT INTO scanned_routes (
                    cycle_id, pair, source_chain, target_chain, source_dex,
                    bridge_portal, target_dex, route_path, investment_usd,
                    gross_spread_pct, swap_fee_usd, bridge_fee_usd, gas_fee_usd,
                    slippage_usd, total_fees_usd, net_profit_usd, net_profit_pct,
                    source_liq_usd, target_liq_usd, liquidity_ok, verdict, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r["cycle_id"], r["pair"], r["source_chain"], r["target_chain"],
                        r["source_dex"], r["bridge_portal"], r["target_dex"], r["route_path"],
                        r["investment_usd"], r["gross_spread_pct"], r["swap_fee_usd"],
                        r["bridge_fee_usd"], r["gas_fee_usd"], r["slippage_usd"],
                        r["total_fees_usd"], r["net_profit_usd"], r["net_profit_pct"],
                        r["source_liq_usd"], r["target_liq_usd"], 1 if r["liquidity_ok"] else 0,
                        r["verdict"], r.get("reason", ""), now,
                    )
                    for r in routes
                ],
            )
            conn.execute("DELETE FROM scanned_routes WHERE id NOT IN (SELECT id FROM scanned_routes ORDER BY id DESC LIMIT 200)")
            conn.commit()
        finally:
            conn.close()


def get_recent_opportunities(limit: int = 40) -> List[Dict[str, Any]]:
    with _DB_LOCK:
        conn = _connect()
        try:
            rows = conn.execute("SELECT * FROM scanned_routes ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def upsert_signal(sig: Dict[str, Any]) -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO signals (
                    id, pair, token_symbol, source_chain, target_chain, source_dex,
                    bridge_portal, target_dex, route_path, investment_usd, gross_spread_pct,
                    swap_fee_usd, bridge_fee_usd, gas_fee_usd, slippage_usd, total_fees_usd,
                    net_profit_usd, net_profit_pct, source_liq_usd, bridge_liq_status,
                    target_liq_usd, liquidity_status, groq_verdict, tx_preview_json,
                    status, tg_msg_id, invalidation_reason, execution_note,
                    created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    tg_msg_id=COALESCE(excluded.tg_msg_id, signals.tg_msg_id),
                    invalidation_reason=excluded.invalidation_reason,
                    execution_note=excluded.execution_note,
                    updated_at=excluded.updated_at
                """,
                (
                    sig["id"], sig["pair"], sig["token_symbol"], sig["source_chain"],
                    sig["target_chain"], sig["source_dex"], sig["bridge_portal"],
                    sig["target_dex"], sig["route_path"], sig["investment_usd"],
                    sig["gross_spread_pct"], sig["swap_fee_usd"], sig["bridge_fee_usd"],
                    sig["gas_fee_usd"], sig["slippage_usd"], sig["total_fees_usd"],
                    sig["net_profit_usd"], sig["net_profit_pct"], sig["source_liq_usd"],
                    sig["bridge_liq_status"], sig["target_liq_usd"], sig["liquidity_status"],
                    sig["groq_verdict"], sig.get("tx_preview_json", ""), sig["status"],
                    sig.get("tg_msg_id"), sig.get("invalidation_reason"),
                    sig.get("execution_note"), sig["created_at"], sig["updated_at"],
                    sig["expires_at"],
                ),
            )
            conn.commit()
        finally:
            conn.close()


def get_signal(signal_id: str) -> Optional[Dict[str, Any]]:
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM signals WHERE id = ?", (signal_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def get_signals(limit: int = 40, status: Optional[str] = None) -> List[Dict[str, Any]]:
    with _DB_LOCK:
        conn = _connect()
        try:
            if status:
                rows = conn.execute(
                    "SELECT * FROM signals WHERE status = ? ORDER BY created_at DESC LIMIT ?", (status, limit)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM signals ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def has_active_pending_for_route(pair: str, source_chain: str, target_chain: str) -> bool:
    with _DB_LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT id FROM signals WHERE status = 'PENDING_APPROVAL' AND pair = ? AND source_chain = ? AND target_chain = ? LIMIT 1",
                (pair, source_chain, target_chain),
            ).fetchone()
            return row is not None
        finally:
            conn.close()


def update_signal_status(
    signal_id: str,
    status: str,
    tg_msg_id: Optional[int] = None,
    invalidation_reason: Optional[str] = None,
    execution_note: Optional[str] = None,
) -> None:
    now = time.time()
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                UPDATE signals
                SET status = ?, tg_msg_id = COALESCE(?, tg_msg_id),
                    invalidation_reason = COALESCE(?, invalidation_reason),
                    execution_note = COALESCE(?, execution_note), updated_at = ?
                WHERE id = ?
                """,
                (status, tg_msg_id, invalidation_reason, execution_note, now, signal_id),
            )
            conn.commit()
        finally:
            conn.close()


def log_invalidation(signal_id: str, pair: str, route_path: str, reason: str, net_profit_pct: float) -> None:
    now = time.time()
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO invalidation_logs (signal_id, pair, route_path, reason, net_profit_pct, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (signal_id, pair, route_path, reason, net_profit_pct, now),
            )
            conn.commit()
        finally:
            conn.close()


def get_invalidation_logs(limit: int = 25) -> List[Dict[str, Any]]:
    with _DB_LOCK:
        conn = _connect()
        try:
            rows = conn.execute("SELECT * FROM invalidation_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def add_pending_close(signal_id: str, dst_chain_key: str, token_symbol: str, token_addr: str, pre_bal: str, owner: str) -> None:
    now = time.time()
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO pending_closes (signal_id, dst_chain_key, token_symbol, token_addr, pre_balance_raw, owner, status, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, 'WAITING_ARRIVAL', ?, ?)",
                (signal_id, dst_chain_key, token_symbol, token_addr, pre_bal, owner, now, now + 1800),
            )
            conn.commit()
        finally:
            conn.close()


def get_pending_closes() -> List[Dict[str, Any]]:
    with _DB_LOCK:
        conn = _connect()
        try:
            rows = conn.execute("SELECT * FROM pending_closes WHERE status = 'WAITING_ARRIVAL' ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def update_pending_close(close_id: int, status: str, tx_hash: Optional[str] = None, note: Optional[str] = None) -> None:
    with _DB_LOCK:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE pending_closes SET status = ?, tx_hash = COALESCE(?, tx_hash), note = COALESCE(?, note) WHERE id = ?",
                (status, tx_hash, note, close_id),
            )
            conn.commit()
        finally:
            conn.close()
