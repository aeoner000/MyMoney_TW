"""匯入記帳前的歷年明細（CSV），讓「投入成本」變成歷年實際投入的本金，走勢圖與各年度損益從第一天開始算。

不連券商、不下單。先預覽，確認無誤再加 --apply 寫入；寫入前自動備份資料庫到同一個資料夾。

    uv run python scripts/import_history.py data/history_events.csv           # 預覽
    uv run python scripts/import_history.py data/history_events.csv --apply   # 寫入

CSV 欄位：date,kind,amount,note（格式見 docs/SETUP.md「匯入記帳前歷年明細」）。
重複匯入會整份取代上一次的明細，不會重複記帳。
"""

from __future__ import annotations

import argparse
import shutil
import sys
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mymoney.config import ConfigError, load_settings
from mymoney.manual import parse_history_csv
from mymoney.quotes import create_quote_source
from mymoney.service import Tracker
from mymoney.storage import Storage


def main() -> int:
    parser = argparse.ArgumentParser(description="匯入記帳前歷年明細")
    parser.add_argument("csv", type=Path, help="歷年明細 CSV 檔")
    parser.add_argument("--apply", action="store_true", help="確認後寫入資料庫（沒加只預覽）")
    args = parser.parse_args()

    try:
        settings = load_settings()
        events = parse_history_csv(args.csv.read_text(encoding="utf-8"))
    except (ConfigError, OSError, ValueError) as e:
        print(f"無法匯入：{e}")
        return 2

    storage = Storage(settings.db_path)
    tracker = Tracker(storage, [], create_quote_source("mock"))
    plan = tracker.plan_history_import(events)

    by_year: dict[int, list[Decimal]] = defaultdict(lambda: [Decimal(0), Decimal(0)])
    for e in plan.events:
        by_year[e.day.year][0] += e.deposit_change
        by_year[e.day.year][1] += e.equity_change - e.deposit_change
    print(f"明細 {len(events)} 筆，使用 {len(plan.events)} 筆（開始記帳當天以後的 {plan.late_events} 筆不使用）")
    print("年度　　本金淨投入　　　損益與收支")
    for year in sorted(by_year):
        dep, inc = by_year[year]
        print(f"{year}　{dep:>14,.0f}　{inc:>14,.0f}")
    print(f"歷年本金淨投入：{plan.net_deposit:,.0f}")
    print(f"記帳前最後一天的成本口徑總價值：{plan.cost_value:,.0f}")
    if plan.start is None:
        print("帳本還沒有期初本金，只匯入明細（走勢圖會顯示，投入成本不調整）。")
    else:
        print(f"開始記帳：{plan.start:%Y-%m-%d %H:%M}，當時記的投入成本 {plan.opening_deposit:,.0f}")
        print(f"記帳前累計損益：{plan.prestart_gain:,.0f}（從投入成本移到總報酬，剩餘資金不變）")

    if not args.apply:
        print("\n這是預覽，資料庫沒有改變；確認無誤後加 --apply 寫入。")
        storage.close()
        return 0

    db = Path(settings.db_path)
    if db.exists():
        backup = db.with_name(f"{db.stem}-before-history-{datetime.now():%Y%m%d-%H%M%S}{db.suffix}")
        shutil.copy2(db, backup)
        print(f"\n已備份資料庫：{backup}")
    tracker.apply_history_import(plan)
    storage.close()
    print("已寫入歷年明細與記帳前累計損益。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
