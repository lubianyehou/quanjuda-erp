from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path


APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))

from erp.costs import cost_category_group  # noqa: E402
from erp.db import transaction  # noqa: E402


def deduplicate_table(
    conn, *, table: str, owner_column: str
) -> dict[str, int]:
    rows = conn.execute(
        f"SELECT id,{owner_column},category,enabled FROM {table} ORDER BY id"
    ).fetchall()
    groups = defaultdict(list)
    for row in rows:
        groups[(int(row[owner_column]), cost_category_group(row["category"]))].append(row)

    removed = 0
    duplicate_groups = 0
    for group_rows in groups.values():
        if len(group_rows) < 2:
            continue
        duplicate_groups += 1
        keep = max(group_rows, key=lambda row: (int(row["enabled"]), int(row["id"])))
        delete_ids = [int(row["id"]) for row in group_rows if row["id"] != keep["id"]]
        conn.execute(
            f"DELETE FROM {table} WHERE id IN ({','.join('?' for _ in delete_ids)})",
            delete_ids,
        )
        removed += len(delete_ids)

    return {
        "before": len(rows),
        "logical_groups": len(groups),
        "duplicate_groups": duplicate_groups,
        "removed": removed,
        "after": len(rows) - removed,
    }


def main() -> None:
    with transaction() as conn:
        result = {
            "sku_costs": deduplicate_table(
                conn, table="cost_items", owner_column="sku_id"
            ),
            "store_costs": deduplicate_table(
                conn, table="account_cost_items", owner_column="account_id"
            ),
        }
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_cost_sku_category "
            "ON cost_items(sku_id, category)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_cost_account_category "
            "ON account_cost_items(account_id, category)"
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
