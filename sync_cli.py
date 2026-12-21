from __future__ import annotations

import argparse
from datetime import date, timedelta

from erp.db import init_db
from erp.sync import sync_many


def main() -> None:
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    parser = argparse.ArgumentParser(description="ERP自动采集")
    parser.add_argument("--start", default=yesterday)
    parser.add_argument("--end")
    parser.add_argument("--platforms", nargs="+", default=["ozon", "wb", "kaspi"])
    args = parser.parse_args()
    init_db()
    run_ids = sync_many(args.start, args.end or args.start, args.platforms)
    print("sync run ids:", ",".join(map(str, run_ids)))


if __name__ == "__main__":
    main()
