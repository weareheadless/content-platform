# -*- coding: utf-8 -*-
"""Write/read helpers for the MCP market-data tables (REAI-side jobs).

Direct sqlite access so the legacy venv jobs do not need the MCP package on
their import path. Mirrors the schemas defined in /MCP/mcp_server/db.py.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone

MCP_DB = os.getenv("MCP_CATALOG_DB", "/MCP/data/mcp_catalog.db")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(MCP_DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def insert_market_trend(city_name: str, payload: dict, *,
                        timestamp: int | None = None,
                        snapshot_date: str | None = None) -> None:
    with _conn() as conn:
        conn.execute(
            """INSERT INTO market_trends
               (city_name, snapshot_date, timestamp, payload_json, created_at)
               VALUES (?,?,?,?,?)""",
            (city_name, snapshot_date, timestamp,
             json.dumps(payload, ensure_ascii=False, sort_keys=True), _now()),
        )


def latest_market_trend(city_name: str, *, min_ts: int, max_ts: int) -> dict | None:
    row = _conn().execute(
        """SELECT payload_json FROM market_trends
           WHERE city_name=? AND timestamp BETWEEN ? AND ?
           ORDER BY timestamp DESC LIMIT 1""",
        (city_name, min_ts, max_ts),
    ).fetchone()
    if not row:
        return None
    try:
        return json.loads(row["payload_json"])
    except (TypeError, ValueError):
        return None


def upsert_city_brief(city_name: str, payload: dict) -> None:
    with _conn() as conn:
        conn.execute(
            """INSERT INTO city_briefs(city_name, payload_json, updated_at)
               VALUES (?,?,?)
               ON CONFLICT(city_name) DO UPDATE SET
                 payload_json=excluded.payload_json, updated_at=excluded.updated_at""",
            (city_name, json.dumps(payload, ensure_ascii=False, sort_keys=True), _now()),
        )


def record_development_market_stats(dev_slug: str, captured_at: str, *,
                                    price_pps: float | None = None,
                                    benchmark_pps: float | None = None,
                                    benchmark_scope: str | None = None,
                                    delta_pct: float | None = None,
                                    category: str | None = None) -> None:
    with _conn() as conn:
        conn.execute(
            """INSERT INTO development_market_stats
               (dev_slug, captured_at, price_pps, benchmark_pps,
                benchmark_scope, delta_pct, category, created_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(dev_slug, captured_at) DO UPDATE SET
                 price_pps=COALESCE(excluded.price_pps, development_market_stats.price_pps),
                 benchmark_pps=COALESCE(excluded.benchmark_pps, development_market_stats.benchmark_pps),
                 benchmark_scope=COALESCE(excluded.benchmark_scope, development_market_stats.benchmark_scope),
                 delta_pct=COALESCE(excluded.delta_pct, development_market_stats.delta_pct),
                 category=COALESCE(excluded.category, development_market_stats.category)""",
            (dev_slug, captured_at, price_pps, benchmark_pps,
             benchmark_scope, delta_pct, category, _now()),
        )


def insert_market_snapshots(rows: list[dict]) -> int:
    if not rows:
        return 0
    now = _now()
    params = [
        (row["scope"], row["scope_key"], row["unit_type"], row.get("currency", "USD"),
         row["captured_at"], row.get("median_pps"), row.get("mean_pps"),
         row.get("min_pps"), row.get("max_pps"), int(row.get("observations") or 0),
         row.get("source") or "computed", now)
        for row in rows
    ]
    conn = _conn()
    with conn:
        before = conn.total_changes
        conn.executemany(
            """INSERT OR IGNORE INTO market_snapshots
               (scope, scope_key, unit_type, currency, captured_at, median_pps,
                mean_pps, min_pps, max_pps, observations, source, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            params,
        )
        return conn.total_changes - before
