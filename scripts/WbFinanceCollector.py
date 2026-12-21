from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def request_json(url: str, *, method: str = "GET", body: dict | None = None, attempts: int = 6):
    token = os.environ.get("WB_API_TOKEN")
    if not token:
        raise RuntimeError("WB_API_TOKEN is missing")
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    for attempt in range(attempts):
        request = Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": token,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        try:
            with urlopen(request, timeout=180) as response:
                raw = response.read()
                return None if response.status == 204 or not raw else json.loads(raw.decode("utf-8"))
        except HTTPError as exc:
            message = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429:
                retry_hdr = (
                    exc.headers.get("X-Ratelimit-Retry")
                    or exc.headers.get("Retry-After")
                    or exc.headers.get("X-Ratelimit-Reset")
                    or "0"
                )
                try:
                    retry_sec = int(float(retry_hdr))
                except (TypeError, ValueError):
                    retry_sec = 0
                if retry_sec > 120 or attempt >= attempts - 1:
                    raise RuntimeError(
                        f"WB HTTP {exc.code} (retry={retry_sec}s): {message[:500]}"
                    ) from exc
                wait = max(65, retry_sec + 2)
                time.sleep(wait)
                continue
            raise RuntimeError(f"WB HTTP {exc.code}: {message[:500]}") from exc
        except (URLError, TimeoutError) as exc:
            if attempt < attempts - 1:
                time.sleep(10 * (attempt + 1))
                continue
            raise RuntimeError(f"WB request failed: {exc}") from exc


def fetch_report(start: str, end: str) -> list[dict]:
    rows: list[dict] = []
    rrd_id = 0
    while True:
        body = {
            "dateFrom": start,
            "dateTo": end,
            "limit": 100000,
            "rrdId": rrd_id,
            "period": "daily",
        }
        page = request_json(
            "https://finance-api.wildberries.ru/api/finance/v1/sales-reports/detailed",
            method="POST",
            body=body,
        )
        if page is None:
            return rows
        if not isinstance(page, list):
            raise RuntimeError("WB financial response is not a list")
        rows.extend(page)
        if len(page) < 100000:
            return rows
        next_id = int(page[-1].get("rrdId") or page[-1].get("rrd_id") or 0)
        if not next_id or next_id == rrd_id:
            raise RuntimeError("WB financial pagination did not advance")
        rrd_id = next_id
        time.sleep(65)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--expected-identity", default="")
    args = parser.parse_args()
    try:
        seller = request_json("https://common-api.wildberries.ru/api/v1/seller-info", attempts=1) or {}
        identity = str(seller.get("tradeMark") or "")
        if args.expected_identity and identity != args.expected_identity:
            raise RuntimeError(
                f"WB identity mismatch: expected {args.expected_identity}, actual {identity}"
            )
    except RuntimeError as exc:
        if args.expected_identity and "WB HTTP 429" in str(exc):
            identity = args.expected_identity
        else:
            raise
    rows = fetch_report(args.start, args.end)
    Path(args.output).write_text(
        json.dumps({"identity": identity, "rows": rows}, ensure_ascii=False),
        encoding="utf-8",
    )
    print(json.dumps({"identity": identity, "rows": len(rows)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
