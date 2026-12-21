from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator


APP_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = APP_ROOT / "data" / "erp.db"
SEED_DIR = APP_ROOT / "seed"
RESERVED_OPERATOR_NAMES = frozenset({"待分配", "未分配", "全部运营"})


class ClosingConnection(sqlite3.Connection):
    """Commit or roll back like sqlite3.Connection, then release the Windows file handle."""

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        try:
            return bool(super().__exit__(exc_type, exc, traceback))
        finally:
            self.close()


SCHEMA = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL CHECK(platform IN ('ozon','wb','kaspi')),
    name TEXT NOT NULL,
    settlement_currency TEXT NOT NULL,
    identity_expected TEXT,
    credential_ref TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    ads_supported INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(platform, name)
);

CREATE TABLE IF NOT EXISTS operators (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    color TEXT,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS skus (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    internal_sku TEXT NOT NULL,
    platform_sku TEXT NOT NULL,
    external_id TEXT,
    name TEXT NOT NULL,
    chinese_name TEXT,
    operator TEXT,
    managed INTEGER NOT NULL DEFAULT 1,
    effective_from TEXT,
    effective_to TEXT,
    weight_kg REAL,
    volume_m3 REAL,
    wb_subject_id INTEGER,
    wb_subject_name TEXT,
    fulfillment_model TEXT CHECK(fulfillment_model IN ('FBS','FBW')),
    note TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(account_id, platform_sku)
);

CREATE TABLE IF NOT EXISTS wb_commission_tariffs (
    subject_id INTEGER PRIMARY KEY,
    parent_id INTEGER,
    parent_name TEXT,
    subject_name TEXT NOT NULL,
    pickup_percent REAL,
    seller_delivery_percent REAL,
    express_percent REAL,
    fbs_percent REAL NOT NULL,
    fbw_percent REAL NOT NULL,
    booking_percent REAL,
    source_kind TEXT NOT NULL DEFAULT 'wb_api',
    source_date TEXT NOT NULL,
    source_note TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS wb_commission_reference_cn (
    id INTEGER PRIMARY KEY,
    source_hash TEXT NOT NULL,
    source_file TEXT NOT NULL,
    source_date TEXT NOT NULL,
    row_number INTEGER NOT NULL,
    parent_name_cn TEXT NOT NULL,
    subject_name_cn TEXT NOT NULL,
    pickup_percent REAL,
    seller_delivery_percent REAL,
    express_percent REAL,
    fbs_percent REAL NOT NULL,
    fbw_percent REAL NOT NULL,
    booking_percent REAL,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source_hash, row_number)
);

CREATE TABLE IF NOT EXISTS exchange_rates (
    id INTEGER PRIMARY KEY,
    base_currency TEXT NOT NULL,
    quote_currency TEXT NOT NULL,
    rate REAL NOT NULL CHECK(rate > 0),
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    source TEXT NOT NULL DEFAULT 'manual',
    locked INTEGER NOT NULL DEFAULT 1,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(base_currency, quote_currency, effective_from)
);

CREATE TABLE IF NOT EXISTS cost_items (
    id INTEGER PRIMARY KEY,
    sku_id INTEGER NOT NULL REFERENCES skus(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    label TEXT NOT NULL,
    amount REAL NOT NULL DEFAULT 0,
    currency TEXT NOT NULL,
    allocation_method TEXT NOT NULL DEFAULT 'per_unit'
        CHECK(allocation_method IN ('per_unit','per_kg','per_m3','per_batch','percentage_of_sale')),
    basis_quantity REAL,
    exchange_rate_override REAL,
    enabled INTEGER NOT NULL DEFAULT 1,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS account_cost_items (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    label TEXT NOT NULL,
    amount REAL NOT NULL DEFAULT 0,
    currency TEXT NOT NULL,
    allocation_method TEXT NOT NULL DEFAULT 'per_unit'
        CHECK(allocation_method IN ('per_unit','per_kg','per_m3','per_batch','percentage_of_sale')),
    basis_quantity REAL,
    exchange_rate_override REAL,
    enabled INTEGER NOT NULL DEFAULT 1,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS ad_bindings (
    id INTEGER PRIMARY KEY,
    sku_id INTEGER NOT NULL REFERENCES skus(id) ON DELETE CASCADE,
    campaign_id TEXT NOT NULL,
    allocation_mode TEXT NOT NULL DEFAULT 'exact_sku',
    enabled INTEGER NOT NULL DEFAULT 1,
    note TEXT,
    UNIQUE(sku_id, campaign_id)
);

CREATE TABLE IF NOT EXISTS daily_metrics (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,
    sku_id INTEGER NOT NULL REFERENCES skus(id) ON DELETE CASCADE,
    units REAL NOT NULL DEFAULT 0,
    orders REAL NOT NULL DEFAULT 0,
    sales REAL NOT NULL DEFAULT 0,
    sales_currency TEXT NOT NULL,
    ad_spend REAL,
    ad_currency TEXT,
    cancellation_units REAL NOT NULL DEFAULT 0,
    return_units REAL NOT NULL DEFAULT 0,
    unit_cost REAL,
    total_cost REAL,
    profit REAL,
    profit_currency TEXT,
    cost_status TEXT,
    cost_breakdown_json TEXT,
    source_status TEXT NOT NULL DEFAULT 'success',
    source_note TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(date, sku_id)
);

CREATE TABLE IF NOT EXISTS wb_financial_raw (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    rrd_id TEXT NOT NULL,
    rr_date TEXT NOT NULL,
    vendor_code TEXT,
    nm_id TEXT,
    operation TEXT,
    doc_type TEXT,
    currency TEXT NOT NULL DEFAULT 'RUB',
    sale_units REAL NOT NULL DEFAULT 0,
    return_units REAL NOT NULL DEFAULT 0,
    settlement_revenue REAL NOT NULL DEFAULT 0,
    sales_base REAL NOT NULL DEFAULT 0,
    gross_sales REAL NOT NULL DEFAULT 0,
    logistics REAL NOT NULL DEFAULT 0,
    storage REAL NOT NULL DEFAULT 0,
    acceptance REAL NOT NULL DEFAULT 0,
    penalties REAL NOT NULL DEFAULT 0,
    deductions REAL NOT NULL DEFAULT 0,
    other_adjustments REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(account_id, rrd_id)
);

CREATE TABLE IF NOT EXISTS api_fetch_cache_days (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    dataset TEXT NOT NULL,
    cache_date TEXT NOT NULL,
    payload_blob BLOB NOT NULL,
    row_count INTEGER NOT NULL DEFAULT 0,
    source_start TEXT NOT NULL,
    source_end TEXT NOT NULL,
    fetched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(account_id, dataset, cache_date)
);

CREATE TABLE IF NOT EXISTS api_fetch_snapshots (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    dataset TEXT NOT NULL,
    source_start TEXT NOT NULL,
    source_end TEXT NOT NULL,
    payload_blob BLOB NOT NULL,
    row_count INTEGER NOT NULL DEFAULT 0,
    fetched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS financial_metrics (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,
    sku_id INTEGER NOT NULL REFERENCES skus(id) ON DELETE CASCADE,
    sale_units REAL,
    return_units REAL,
    realized_units REAL,
    settlement_revenue REAL,
    sales REAL,
    logistics REAL,
    storage REAL,
    acceptance REAL,
    penalties REAL,
    deductions REAL,
    other_adjustments REAL,
    ad_spend REAL,
    fixed_cost REAL,
    platform_fees REAL,
    total_cost REAL,
    actual_profit REAL,
    currency TEXT NOT NULL,
    cost_status TEXT,
    source_status TEXT NOT NULL DEFAULT 'unsettled',
    source_note TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(date, sku_id)
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    platform TEXT NOT NULL,
    status TEXT NOT NULL,
    scanned INTEGER NOT NULL DEFAULT 0,
    success INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    details_json TEXT
);

CREATE TABLE IF NOT EXISTS cost_calibration_log (
    id INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES sync_runs(id) ON DELETE SET NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    sku_id INTEGER REFERENCES skus(id) ON DELETE SET NULL,
    platform TEXT NOT NULL,
    category TEXT NOT NULL,
    old_amount REAL,
    new_amount REAL NOT NULL,
    allocation_method TEXT NOT NULL,
    sample_sales REAL,
    sample_units REAL,
    source_start TEXT NOT NULL,
    source_end TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS catalog_sync_runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    account_id INTEGER REFERENCES accounts(id),
    platform TEXT NOT NULL,
    status TEXT NOT NULL,
    fetched INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL DEFAULT 0,
    details_json TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS customer_interactions (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    platform TEXT NOT NULL CHECK(platform IN ('wb','ozon','kaspi')),
    item_type TEXT NOT NULL CHECK(item_type IN ('review','question')),
    external_id TEXT NOT NULL,
    sku_id INTEGER REFERENCES skus(id) ON DELETE SET NULL,
    platform_sku TEXT,
    external_product_id TEXT,
    product_name TEXT,
    author_name TEXT,
    rating INTEGER,
    original_text TEXT NOT NULL DEFAULT '',
    pros_text TEXT,
    cons_text TEXT,
    created_at_platform TEXT,
    zh_translation TEXT,
    ai_category TEXT,
    ai_confidence REAL,
    ai_reason TEXT,
    ai_draft_ru TEXT,
    ai_draft_zh TEXT,
    status TEXT NOT NULL DEFAULT 'new'
        CHECK(status IN ('new','pending_review','auto_replied','manual_replied','ignored','failed')),
    reply_text TEXT,
    reply_zh TEXT,
    replied_at TEXT,
    reply_source TEXT,
    last_error TEXT,
    raw_json TEXT,
    fetched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(account_id, item_type, external_id)
);

CREATE TABLE IF NOT EXISTS interaction_sync_runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    fetched INTEGER NOT NULL DEFAULT 0,
    auto_replied INTEGER NOT NULL DEFAULT 0,
    pending_count INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    details_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_daily_date ON daily_metrics(date);
CREATE INDEX IF NOT EXISTS idx_ci_status_created ON customer_interactions(status, created_at_platform DESC);
CREATE INDEX IF NOT EXISTS idx_ci_account_type ON customer_interactions(account_id, item_type);
CREATE INDEX IF NOT EXISTS idx_wb_financial_date ON wb_financial_raw(account_id,rr_date);
CREATE INDEX IF NOT EXISTS idx_wb_financial_vendor ON wb_financial_raw(account_id,vendor_code);
CREATE INDEX IF NOT EXISTS idx_api_fetch_cache_days ON api_fetch_cache_days(account_id,dataset,cache_date);
CREATE INDEX IF NOT EXISTS idx_api_fetch_snapshots ON api_fetch_snapshots(account_id,dataset,fetched_at);
CREATE INDEX IF NOT EXISTS idx_financial_metrics_date ON financial_metrics(date);
CREATE INDEX IF NOT EXISTS idx_cost_calibration_run ON cost_calibration_log(run_id);
CREATE INDEX IF NOT EXISTS idx_cost_calibration_sku ON cost_calibration_log(sku_id,created_at);
CREATE INDEX IF NOT EXISTS idx_skus_managed ON skus(managed);
CREATE INDEX IF NOT EXISTS idx_cost_sku_dates ON cost_items(sku_id, effective_from, effective_to);
CREATE INDEX IF NOT EXISTS idx_cost_account_dates ON account_cost_items(account_id, effective_from, effective_to);
CREATE INDEX IF NOT EXISTS idx_wb_commission_reference_cn ON wb_commission_reference_cn(parent_name_cn,subject_name_cn);
CREATE UNIQUE INDEX IF NOT EXISTS ux_cost_sku_category ON cost_items(sku_id, category);
CREATE UNIQUE INDEX IF NOT EXISTS ux_cost_account_category ON account_cost_items(account_id, category);
"""


def db_path() -> Path:
    raw = os.environ.get("ERP_DB_PATH")
    return Path(raw).expanduser().resolve() if raw else DEFAULT_DB


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, factory=ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def rows_to_dicts(rows: list[sqlite3.Row] | tuple[sqlite3.Row, ...]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def utc_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _is_standalone_distribution() -> bool:
    return (APP_ROOT / "config" / "standalone.flag").exists() or not SEED_DIR.exists()


def init_db() -> None:
    with transaction() as conn:
        conn.executescript(SCHEMA)
        _migrate_schema(conn)
        _seed_settings(conn)
        if not _is_standalone_distribution():
            _seed_accounts_and_skus(conn)
            _seed_chinese_names(conn)
        _seed_rates(conn)
        if not _is_standalone_distribution():
            _seed_daily_metrics(conn)
            _seed_ad_bindings(conn)
        _migrate_schema(conn)


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Apply additive migrations without replacing the user's existing database."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(skus)")}
    if "operator_id" not in columns:
        conn.execute("ALTER TABLE skus ADD COLUMN operator_id INTEGER REFERENCES operators(id)")
    if "chinese_name" not in columns:
        conn.execute("ALTER TABLE skus ADD COLUMN chinese_name TEXT")
    if "wb_subject_id" not in columns:
        conn.execute("ALTER TABLE skus ADD COLUMN wb_subject_id INTEGER")
    if "wb_subject_name" not in columns:
        conn.execute("ALTER TABLE skus ADD COLUMN wb_subject_name TEXT")
    if "fulfillment_model" not in columns:
        conn.execute(
            "ALTER TABLE skus ADD COLUMN fulfillment_model TEXT CHECK(fulfillment_model IN ('FBS','FBW'))"
        )
    financial_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(wb_financial_raw)")
    }
    if "gross_sales" not in financial_columns:
        conn.execute(
            "ALTER TABLE wb_financial_raw ADD COLUMN gross_sales REAL NOT NULL DEFAULT 0"
        )
    ci_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(customer_interactions)")
    }
    if ci_columns and "reply_zh" not in ci_columns:
        conn.execute("ALTER TABLE customer_interactions ADD COLUMN reply_zh TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_skus_operator ON skus(operator_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_skus_wb_subject ON skus(wb_subject_id)")
    reserved = tuple(sorted(RESERVED_OPERATOR_NAMES))
    placeholders = ",".join("?" for _ in reserved)
    conn.execute(
        f"""UPDATE skus SET operator=NULL,operator_id=NULL
              WHERE TRIM(COALESCE(operator,'')) IN ({placeholders})
                 OR operator_id IN (
                    SELECT id FROM operators WHERE TRIM(name) IN ({placeholders})
                 )""",
        [*reserved, *reserved],
    )
    conn.execute(
        f"DELETE FROM operators WHERE TRIM(name) IN ({placeholders})",
        reserved,
    )
    names = [
        row["operator"]
        for row in conn.execute(
            f"""SELECT DISTINCT operator FROM skus
                  WHERE operator IS NOT NULL AND TRIM(operator)<>''
                    AND TRIM(operator) NOT IN ({placeholders})""",
            reserved,
        )
    ]
    for name in names:
        conn.execute("INSERT OR IGNORE INTO operators(name) VALUES(?)", (name.strip(),))
    conn.execute(
        """UPDATE skus SET operator_id=(SELECT id FROM operators WHERE name=TRIM(skus.operator))
           WHERE operator_id IS NULL AND operator IS NOT NULL AND TRIM(operator)<>''"""
    )


def _read_seed(name: str) -> list[dict[str, Any]]:
    path = SEED_DIR / name
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def _seed_settings(conn: sqlite3.Connection) -> None:
    defaults = {
        "schedule": {
            "enabled": True,
            "mode": "daily",
            "timezone": "Asia/Shanghai",
            "time": "12:00",
            "weekdays_only": True,
            "holiday_catchup": True,
            "rolling_refresh_days": 7,
        },
        "financial_schedule": {
            "enabled": True,
            "mode": "weekly",
            "timezone": "Asia/Shanghai",
            "weekday": 0,
            "time": "14:00",
            "lookback_days": 15,
            "auto_calibrate_costs": True,
        },
        "catalog_schedule": {
            "enabled": True,
            "mode": "daily",
            "timezone": "Asia/Shanghai",
            "time": "07:30",
        },
        "dashboard_columns": {
            "units": True,
            "orders": False,
            "sales": True,
            "ad_spend": True,
            "unit_cost": True,
            "total_cost": False,
            "profit": True,
            "profit_rate": True,
        },
        "kaspi_sales_basis": {
            "field": "kaspiDelivery.courierTransmissionDate",
            "timezone": "Asia/Almaty",
            "exclude_cancelled": True,
        },
        "exchange_rate_sync": {
            "enabled": True,
            "provider": "auto",
            "spread_percent": 0.0,
            "currencies": ["RUB", "KZT", "USD"],
        },
        "customer_service": {
            "enabled": True,
            "interval_minutes": 60,
            "dry_run": True,
            "model": "gemini-2.5-flash",
            "proxy_url": "",
            "min_confidence": 0.85,
            "auto_template_5star_empty": True,
            "store_policies": {},
        },
    }
    for key, value in defaults.items():
        existing = conn.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
        if not existing:
            conn.execute(
                "INSERT INTO settings(key, value_json) VALUES(?, ?)",
                (key, json.dumps(value, ensure_ascii=False)),
            )
            continue
        current = json.loads(existing["value_json"])
        if isinstance(current, dict):
            merged = {**value, **current}
            conn.execute(
                "UPDATE settings SET value_json=? WHERE key=?",
                (json.dumps(merged, ensure_ascii=False), key),
            )


def _seed_accounts_and_skus(conn: sqlite3.Connection) -> None:
    account_defs = [
        ("ozon", "Прекрасная Ванна", "RUB", "Прекрасная Ванна", "work/ozon-seller", 1),
        ("wb", "Росточек", "RUB", "Росточек", "WB_API_TOKEN", 1),
        ("kaspi", "Kaspi店铺", "KZT", None, "work/kaspi", 0),
    ]
    for row in account_defs:
        conn.execute(
            """INSERT OR IGNORE INTO accounts
               (platform,name,settlement_currency,identity_expected,credential_ref,ads_supported)
               VALUES(?,?,?,?,?,?)""",
            row,
        )
    accounts = {
        (row["platform"], row["name"]): row["id"]
        for row in conn.execute("SELECT id,platform,name FROM accounts")
    }
    for item in _read_seed("skus.json"):
        account_id = accounts[(item["platform"], item["store"])]
        conn.execute(
            """INSERT OR IGNORE INTO skus
               (account_id,internal_sku,platform_sku,external_id,name,operator,managed)
               VALUES(?,?,?,?,?,?,?)""",
            (
                account_id,
                item["internal_sku"],
                item["platform_sku"],
                item.get("external_id"),
                item["name"],
                item.get("operator"),
                1 if item.get("managed", True) else 0,
            ),
        )
        sku_row = conn.execute(
            "SELECT id FROM skus WHERE account_id=? AND platform_sku=?",
            (account_id, item["platform_sku"]),
        ).fetchone()
        if not sku_row or item.get("legacy_unit_cost") is None:
            continue
        exists = conn.execute(
            "SELECT 1 FROM cost_items WHERE sku_id=? AND category='legacy_total'",
            (sku_row["id"],),
        ).fetchone()
        if not exists:
            conn.execute(
                """INSERT INTO cost_items
                   (sku_id,category,label,amount,currency,allocation_method,effective_from,note)
                   VALUES(?,?,?,?,?,'per_unit','2026-01-01',?)""",
                (
                    sku_row["id"],
                    "legacy_total",
                    "旧表单件成本（待拆分）",
                    item["legacy_unit_cost"],
                    item["settlement_currency"],
                    "从每日销量利润表迁移；新增分项前请先停用本项，避免重复计算。",
                ),
            )


def _seed_chinese_names(conn: sqlite3.Connection) -> None:
    for item in _read_seed("chinese_names.json"):
        conn.execute(
            """UPDATE skus SET chinese_name=?
               WHERE platform_sku=? AND (chinese_name IS NULL OR TRIM(chinese_name)='')""",
            (item["chinese_name"], item["platform_sku"]),
        )


def _seed_rates(conn: sqlite3.Connection) -> None:
    rates = [
        ("CNY", "RUB", 1 / 0.0779, "2026-01-01", "旧表汇率迁移"),
        ("CNY", "KZT", 1 / 0.0142, "2026-01-01", "旧表汇率迁移"),
    ]
    for base, quote, rate, effective, source in rates:
        conn.execute(
            """INSERT OR IGNORE INTO exchange_rates
               (base_currency,quote_currency,rate,effective_from,source,locked,note)
               VALUES(?,?,?,?,?,1,?)""",
            (base, quote, rate, effective, source, "1基础币种兑换的目标币种数量"),
        )


def _seed_daily_metrics(conn: sqlite3.Connection) -> None:
    for item in _read_seed("daily_metrics.json"):
        row = conn.execute(
            """SELECT s.id,a.settlement_currency FROM skus s
               JOIN accounts a ON a.id=s.account_id
               WHERE a.platform=? AND s.platform_sku=?""",
            (item["platform"], item["platform_sku"]),
        ).fetchone()
        if not row:
            continue
        conn.execute(
            """INSERT OR IGNORE INTO daily_metrics
               (date,sku_id,units,orders,sales,sales_currency,ad_spend,ad_currency,source_status,source_note)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                item["date"],
                row["id"],
                item["units"],
                item.get("orders", item["units"]),
                item["sales"],
                item["sales_currency"],
                item.get("ad_spend"),
                row["settlement_currency"] if item.get("ad_spend") is not None else None,
                item.get("source_status", "verified_import"),
                "从已回读验证的腾讯文档快照迁移",
            ),
        )


def _seed_ad_bindings(conn: sqlite3.Connection) -> None:
    bindings = [
        ("ozon", "ru-sun-phoneholder02", "37007202", "exact_sku"),
        ("ozon", "ru-sun-earphone02", "37000165", "exact_sku"),
    ]
    for platform, sku, campaign, mode in bindings:
        row = conn.execute(
            """SELECT s.id FROM skus s JOIN accounts a ON a.id=s.account_id
               WHERE a.platform=? AND s.platform_sku=?""",
            (platform, sku),
        ).fetchone()
        if row:
            conn.execute(
                """INSERT OR IGNORE INTO ad_bindings
                   (sku_id,campaign_id,allocation_mode,note)
                   VALUES(?,?,?,?)""",
                (row["id"], campaign, mode, "已验证的Ozon精确SKU推广计划"),
            )


def _positive_metric(value: Any) -> bool:
    try:
        return float(value or 0) > 0
    except (TypeError, ValueError):
        return False


def auto_enable_managed_on_sale(
    conn: sqlite3.Connection,
    sku_id: int,
    *,
    units: Any = 0,
    orders: Any = 0,
    sales: Any = 0,
) -> bool:
    """Automatically enable SKU tracking (`managed=1`) once a real SKU has sales."""
    if not (_positive_metric(units) or _positive_metric(orders) or _positive_metric(sales)):
        return False
    cursor = conn.execute(
        """UPDATE skus
              SET managed=1,updated_at=CURRENT_TIMESTAMP
            WHERE id=? AND managed=0 AND SUBSTR(platform_sku,1,2)<>'__'""",
        (int(sku_id),),
    )
    return cursor.rowcount > 0


def auto_enable_managed_for_existing_sales(conn: sqlite3.Connection) -> int:
    """Backfill `managed=1` for all real SKUs that already have sales records."""
    cursor = conn.execute(
        """UPDATE skus
              SET managed=1,updated_at=CURRENT_TIMESTAMP
            WHERE managed=0
              AND SUBSTR(platform_sku,1,2)<>'__'
              AND (
                  id IN (
                      SELECT DISTINCT sku_id FROM daily_metrics
                       WHERE units>0 OR orders>0 OR sales>0
                  )
                  OR id IN (
                      SELECT DISTINCT sku_id FROM financial_metrics
                       WHERE sale_units>0 OR sales>0
                  )
              )"""
    )
    return int(cursor.rowcount)
