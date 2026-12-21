from __future__ import annotations

import json
import sqlite3
import urllib.request
from datetime import date, timedelta
from typing import Any
from urllib.error import HTTPError, URLError

from .costs import recalculate_range
from .db import connect, transaction, utc_now


SUPPORTED_QUOTES = ("RUB", "KZT", "USD")
SUPPORTED_PROVIDERS = ("auto", "er_api", "cbr", "cdn")
DEFAULT_RATE_SYNC_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "provider": "auto",
    "spread_percent": 0.0,
    "currencies": list(SUPPORTED_QUOTES),
}


def validate_rate_sync_settings(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("浮动汇率设置格式不正确")
    merged = {**DEFAULT_RATE_SYNC_SETTINGS, **value}
    enabled = bool(merged.get("enabled", True))
    provider = str(merged.get("provider") or "auto").strip().lower()
    if provider not in SUPPORTED_PROVIDERS:
        raise ValueError("不支持的汇率数据源")
    try:
        spread = float(merged.get("spread_percent") or 0.0)
    except (TypeError, ValueError) as exc:
        raise ValueError("结汇点差必须是数字") from exc
    if spread < -20.0 or spread > 20.0:
        raise ValueError("结汇点差必须在 -20% 到 20% 之间")
    raw_currencies = merged.get("currencies") or list(SUPPORTED_QUOTES)
    if not isinstance(raw_currencies, list):
        raise ValueError("目标币种列表格式不正确")
    currencies = [
        str(item).upper().strip()
        for item in raw_currencies
        if str(item).upper().strip() in SUPPORTED_QUOTES
    ]
    if not currencies:
        currencies = list(SUPPORTED_QUOTES)
    merged["enabled"] = enabled
    merged["provider"] = provider
    merged["spread_percent"] = round(spread, 4)
    merged["currencies"] = currencies
    return merged


def read_rate_sync_settings(conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    if conn is None:
        with connect() as local_conn:
            return read_rate_sync_settings(local_conn)
    row = conn.execute(
        "SELECT value_json FROM settings WHERE key='exchange_rate_sync'"
    ).fetchone()
    if not row:
        return dict(DEFAULT_RATE_SYNC_SETTINGS)
    try:
        stored = json.loads(row["value_json"])
    except (TypeError, json.JSONDecodeError):
        return dict(DEFAULT_RATE_SYNC_SETTINGS)
    if not isinstance(stored, dict):
        return dict(DEFAULT_RATE_SYNC_SETTINGS)
    return {**DEFAULT_RATE_SYNC_SETTINGS, **stored}


def _save_rate_sync_settings(conn: sqlite3.Connection, value: dict[str, Any]) -> None:
    conn.execute(
        """INSERT INTO settings(key,value_json,updated_at) VALUES('exchange_rate_sync',?,CURRENT_TIMESTAMP)
           ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,
                                          updated_at=CURRENT_TIMESTAMP""",
        (json.dumps(value, ensure_ascii=False),),
    )


def _http_json(url: str, timeout: int = 10) -> Any:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "QuanJuDaERP/1.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _fetch_er_api(timeout: int = 10) -> dict[str, Any]:
    data = _http_json("https://open.er-api.com/v6/latest/CNY", timeout=timeout)
    if data.get("result") != "success":
        raise RuntimeError(f"open.er-api.com 返回异常：{data.get('error-type') or 'unknown'}")
    raw_rates = data.get("rates") or {}
    rates = {
        quote: float(raw_rates[quote])
        for quote in SUPPORTED_QUOTES
        if quote in raw_rates and float(raw_rates[quote]) > 0
    }
    if "RUB" not in rates or "KZT" not in rates:
        raise RuntimeError("open.er-api.com 缺少 RUB 或 KZT 汇率")
    return {
        "provider": "er_api",
        "provider_label": "国际市场(ER-API)",
        "as_of": str(data.get("time_last_update_utc") or ""),
        "rates": rates,
    }


def _fetch_cbr(timeout: int = 10) -> dict[str, Any]:
    data = _http_json("https://www.cbr-xml-daily.ru/daily_json.js", timeout=timeout)
    valute = data.get("Valute") or {}
    cny_info = valute.get("CNY") or {}
    cny_rub = float(cny_info.get("Value") or 0) / float(cny_info.get("Nominal") or 1)
    if cny_rub <= 0:
        raise RuntimeError("俄罗斯央行数据缺少 CNY 汇率")
    rates: dict[str, float] = {"RUB": cny_rub}
    for quote in ("KZT", "USD"):
        info = valute.get(quote) or {}
        val = float(info.get("Value") or 0)
        nom = float(info.get("Nominal") or 1)
        if val > 0 and nom > 0:
            quote_rub = val / nom
            rates[quote] = cny_rub / quote_rub
    return {
        "provider": "cbr",
        "provider_label": "俄罗斯央行(CBR)",
        "as_of": str(data.get("Date") or ""),
        "rates": rates,
    }


def _fetch_cdn(day: str | None = None, timeout: int = 10) -> dict[str, Any]:
    tag = day or "latest"
    url = f"https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{tag}/v1/currencies/cny.json"
    data = _http_json(url, timeout=timeout)
    cny_map = data.get("cny") or {}
    rates = {
        quote: float(cny_map[quote.lower()])
        for quote in SUPPORTED_QUOTES
        if quote.lower() in cny_map and float(cny_map[quote.lower()]) > 0
    }
    if "RUB" not in rates or "KZT" not in rates:
        raise RuntimeError("CDN 汇率源缺少 RUB 或 KZT 汇率")
    return {
        "provider": "cdn",
        "provider_label": "全球汇率镜像(CDN)",
        "as_of": str(data.get("date") or tag),
        "rates": rates,
    }


def fetch_live_rates(provider: str = "auto", timeout: int = 10) -> dict[str, Any]:
    """Fetch CNY->RUB/KZT/USD live exchange rates with multi-provider fallback."""
    chosen = str(provider or "auto").strip().lower()
    if chosen == "cbr":
        order = ("cbr", "er_api", "cdn")
    elif chosen == "cdn":
        order = ("cdn", "er_api", "cbr")
    elif chosen == "er_api":
        order = ("er_api", "cbr", "cdn")
    else:
        order = ("er_api", "cbr", "cdn")

    fetchers = {
        "er_api": _fetch_er_api,
        "cbr": _fetch_cbr,
        "cdn": _fetch_cdn,
    }
    errors: list[str] = []
    for key in order:
        try:
            return fetchers[key](timeout=timeout)
        except (HTTPError, URLError, TimeoutError, ValueError, KeyError, RuntimeError) as exc:
            errors.append(f"{key}: {exc}")
    raise RuntimeError("所有汇率数据源均获取失败：" + "；".join(errors))


def _apply_rates_for_day(
    conn: sqlite3.Connection,
    *,
    day: str,
    fetched: dict[str, Any],
    currencies: list[str],
    spread_percent: float,
    overwrite_manual: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    written: list[dict[str, Any]] = []
    skipped_manual: list[str] = []
    source_tag = f"auto:{fetched['provider']}"
    provider_label = fetched.get("provider_label") or fetched["provider"]
    as_of = fetched.get("as_of") or day
    factor = 1.0 + spread_percent / 100.0

    for quote in currencies:
        market_rate = fetched["rates"].get(quote)
        if not market_rate or market_rate <= 0:
            continue
        effective_rate = round(float(market_rate) * factor, 8)
        if effective_rate <= 0:
            raise ValueError(f"{quote} 应用点差后汇率必须大于0")
        spread_note = (
            f"，点差 {spread_percent:+.2f}%"
            if abs(spread_percent) > 1e-9
            else "，无点差"
        )
        note = f"{provider_label} 中间价 {round(float(market_rate), 6)}{spread_note}（源时间 {as_of}）"
        existing = conn.execute(
            """SELECT id,source,locked FROM exchange_rates
               WHERE base_currency='CNY' AND quote_currency=? AND effective_from=?""",
            (quote, day),
        ).fetchone()
        if existing:
            is_manual = str(existing["source"] or "").lower() == "manual" or bool(
                existing["locked"]
            )
            if is_manual and not overwrite_manual:
                skipped_manual.append(quote)
                continue
            conn.execute(
                """UPDATE exchange_rates
                      SET rate=?, source=?, locked=0, note=?
                    WHERE id=?""",
                (effective_rate, source_tag, note, existing["id"]),
            )
        else:
            conn.execute(
                """INSERT INTO exchange_rates
                   (base_currency,quote_currency,rate,effective_from,effective_to,source,locked,note)
                   VALUES('CNY',?,?,?,NULL,?,0,?)""",
                (quote, effective_rate, day, source_tag, note),
            )
        written.append(
            {
                "base_currency": "CNY",
                "quote_currency": quote,
                "effective_from": day,
                "market_rate": round(float(market_rate), 6),
                "rate": effective_rate,
                "spread_percent": spread_percent,
                "source": source_tag,
            }
        )
    return written, skipped_manual


def sync_latest_rates(
    *,
    target_date: str | None = None,
    spread_percent: float | None = None,
    provider: str | None = None,
    recalculate: bool = True,
    overwrite_manual: bool = False,
) -> dict[str, Any]:
    """Fetch live exchange rates and persist them for target_date (default today)."""
    day = target_date or date.today().isoformat()
    date.fromisoformat(day)  # validate format

    with connect() as conn:
        settings = read_rate_sync_settings(conn)
    if spread_percent is not None:
        settings["spread_percent"] = spread_percent
    if provider is not None:
        settings["provider"] = provider
    settings = validate_rate_sync_settings(settings)

    fetched = fetch_live_rates(settings["provider"])
    with transaction() as conn:
        written, skipped_manual = _apply_rates_for_day(
            conn,
            day=day,
            fetched=fetched,
            currencies=settings["currencies"],
            spread_percent=settings["spread_percent"],
            overwrite_manual=overwrite_manual,
        )
        recalc = {"processed": 0, "complete": 0, "incomplete": 0}
        if recalculate and written:
            recalc = recalculate_range(conn, day, "9999-12-31")
        settings.update(
            last_sync_at=utc_now(),
            last_sync_date=day,
            last_provider=fetched["provider"],
            last_provider_label=fetched.get("provider_label") or fetched["provider"],
            last_error=None,
        )
        _save_rate_sync_settings(conn, settings)

    return {
        "date": day,
        "provider": fetched["provider"],
        "provider_label": fetched.get("provider_label") or fetched["provider"],
        "as_of": fetched.get("as_of"),
        "spread_percent": settings["spread_percent"],
        "written": written,
        "skipped_manual": skipped_manual,
        "recalculated": recalc,
        "settings": settings,
    }


def backfill_rates(
    start: str,
    end: str,
    *,
    spread_percent: float | None = None,
    recalculate: bool = True,
    overwrite_manual: bool = False,
) -> dict[str, Any]:
    """Backfill historical daily rates from jsDelivr currency-api snapshots."""
    first = date.fromisoformat(start)
    last = date.fromisoformat(end)
    if last < first:
        raise ValueError("结束日期不能早于开始日期")
    if (last - first).days > 93:
        raise ValueError("单次回补历史汇率最多94天")

    with connect() as conn:
        settings = read_rate_sync_settings(conn)
    if spread_percent is not None:
        settings["spread_percent"] = spread_percent
    settings = validate_rate_sync_settings(settings)

    days_written = 0
    failed_days: list[dict[str, str]] = []
    skipped_manual_days = 0
    current = first
    while current <= last:
        day_str = current.isoformat()
        try:
            fetched = _fetch_cdn(day=day_str, timeout=10)
            with transaction() as conn:
                written, skipped = _apply_rates_for_day(
                    conn,
                    day=day_str,
                    fetched=fetched,
                    currencies=settings["currencies"],
                    spread_percent=settings["spread_percent"],
                    overwrite_manual=overwrite_manual,
                )
            if written:
                days_written += 1
            if skipped:
                skipped_manual_days += 1
        except Exception as exc:
            failed_days.append({"date": day_str, "error": str(exc)})
        current += timedelta(days=1)

    recalc = {"processed": 0, "complete": 0, "incomplete": 0}
    if recalculate and days_written:
        with transaction() as conn:
            recalc = recalculate_range(conn, start, end)
    return {
        "start": start,
        "end": end,
        "days_written": days_written,
        "skipped_manual_days": skipped_manual_days,
        "failed_days": failed_days,
        "recalculated": recalc,
    }


def ensure_daily_rates_fresh(target_date: str | None = None) -> dict[str, Any] | None:
    """Best-effort daily auto refresh; never raises to block sales synchronization."""
    day = target_date or date.today().isoformat()
    try:
        with connect() as conn:
            settings = read_rate_sync_settings(conn)
            if not settings.get("enabled", True):
                return None
            existing = {
                row["quote_currency"]
                for row in conn.execute(
                    """SELECT quote_currency FROM exchange_rates
                       WHERE base_currency='CNY' AND effective_from=?""",
                    (day,),
                )
            }
        required = set(settings.get("currencies") or ("RUB", "KZT"))
        if required.issubset(existing):
            return None
        return sync_latest_rates(target_date=day, recalculate=False)
    except Exception as exc:
        try:
            with transaction() as conn:
                settings = read_rate_sync_settings(conn)
                settings["last_error"] = str(exc)[:300]
                _save_rate_sync_settings(conn, settings)
        except Exception:
            pass
        return None
