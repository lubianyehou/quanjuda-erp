from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from erp.db import transaction


REPLACEMENT = "\ufffd"


def clean_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: clean_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean_value(item) for item in value]
    if isinstance(value, str) and REPLACEMENT in value:
        if "店铺身份不一致" in value:
            return "店铺身份验证失败：历史采集输出编码异常（现已修复）"
        return "历史采集错误信息存在编码异常（现已修复，原执行状态保留）"
    return value


def main() -> None:
    repaired_runs = 0
    with transaction() as conn:
        conn.execute(
            """UPDATE skus SET name='白色吹风机',updated_at=CURRENT_TIMESTAMP
               WHERE platform_sku='919486680' AND name LIKE ?""",
            (f"%{REPLACEMENT}%",),
        )
        for table in ("sync_runs", "catalog_sync_runs"):
            rows = conn.execute(
                f"SELECT id,details_json FROM {table} WHERE details_json LIKE ?", (f"%{REPLACEMENT}%",)
            ).fetchall()
            for row in rows:
                try:
                    data = json.loads(row["details_json"] or "{}")
                except json.JSONDecodeError:
                    data = {"error": "历史采集错误信息存在编码异常（现已修复，原执行状态保留）"}
                conn.execute(
                    f"UPDATE {table} SET details_json=? WHERE id=?",
                    (json.dumps(clean_value(data), ensure_ascii=False), row["id"]),
                )
                repaired_runs += 1
        for table, column in (("daily_metrics", "source_note"), ("skus", "note")):
            conn.execute(
                f"UPDATE {table} SET {column}='历史文本编码异常（现已修复）' WHERE {column} LIKE ?",
                (f"%{REPLACEMENT}%",),
            )
    print(json.dumps({"repaired_run_records": repaired_runs}, ensure_ascii=False))


if __name__ == "__main__":
    main()
