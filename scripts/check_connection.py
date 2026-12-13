"""券商連線檢查（只讀）：登入 → 呼叫查詢 → 印出「欄位名稱與格式」，用來確認 API 欄位。

用法：
    uv run python scripts/check_connection.py            # 檢查 .env 中 MYMONEY_BROKERS 列出的券商
    uv run python scripts/check_connection.py taishin    # 只檢查台新
    uv run python scripts/check_connection.py kgi --show-values   # 顯示實際值（只在自己電腦看，勿貼給別人）

預設會遮蔽所有值：數字變 9、英文字母變 a、中文變「中」，帳號、金額、股票代號都不會出現。
只有買賣別、市場別這類分類欄位會顯示原值，因為對照欄位意義需要它們。
本程式只呼叫查詢函式，不會下單。
"""

from __future__ import annotations

import argparse
import enum
import re
import sys
from collections.abc import Iterable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mymoney.config import load_settings

SAFE_FIELDS = {
    "buy_sell",
    "market_type",
    "market",
    "order_type",
    "kind",
    "account_type",
    "is_success",
    "s_mark",
    "Side",
    "OrdLot",
    "OrdClass",
    "OrderFunc",
    "Market",
    "OTYPE",
    "QUNIT",
    "CURRENCY",
    "change_type",
    "sys_code",
}
SHOW_VALUES = False
# 名稱含這些字的欄位一律完全隱藏（連長度、格式都不顯示），即使加了 --show-values
SECRET_HINTS = ("pwd", "pass", "person_id", "personal_id", "cert", "token", "secret", "path", "id_no")


def mask(value: Any, field: str = "") -> str:
    if any(h in field.lower() for h in SECRET_HINTS):
        return "（隱藏）"
    if value is None:
        return "None"
    if isinstance(value, bool):
        return repr(value)
    kind = type(value).__name__
    if SHOW_VALUES or field in SAFE_FIELDS:
        return f"{kind} {value!r}"[:80]
    text = str(value)
    text = re.sub(r"[0-9]", "9", text)
    text = re.sub(r"[A-Za-z]", "a", text)
    text = re.sub(r"[^\x00-\x7f]", "中", text)
    return f"{kind} {text[:40]!r}"


def _safe_getattr(obj: Any, name: str) -> Any:
    try:
        return getattr(obj, name, None)
    except Exception:  # noqa: BLE001 — 有些 SDK 物件的屬性一讀就丟錯，當成沒有
        return None


def public_attrs(obj: Any) -> list[str]:
    return [n for n in dir(obj) if not n.startswith("_") and not callable(_safe_getattr(obj, n))]


def describe(obj: Any, label: str = "", indent: int = 0, depth: int = 0) -> None:
    pad = "  " * indent
    if depth > 4:
        print(f"{pad}{label}: ...")
        return
    if hasattr(obj, "columns") and hasattr(obj, "to_dict"):  # pandas DataFrame
        print(f"{pad}{label}: DataFrame，{len(obj)} 列，欄位 {list(obj.columns)}")
        for row in obj.head(2).to_dict("records"):
            describe(row, "第一列範例", indent + 1, depth + 1)
        return
    if isinstance(obj, dict):
        print(f"{pad}{label}: dict")
        for k, v in obj.items():
            _field(k, v, indent + 1, depth)
        return
    if isinstance(obj, list | tuple):
        print(f"{pad}{label}: list，{len(obj)} 筆")
        if obj:
            describe(obj[0], "[0]", indent + 1, depth + 1)
        return
    if not is_leaf(obj):
        attrs = public_attrs(obj)
        print(f"{pad}{label}: {type(obj).__name__}")
        for a in attrs:
            _field(a, _safe_getattr(obj, a), indent + 1, depth)
        return
    print(f"{pad}{label}: {mask(obj, label)}")


def is_leaf(value: Any) -> bool:
    """字串、數字、列舉值直接印，不展開。"""
    if value is None or isinstance(value, str | int | float | bool | enum.Enum):
        return True
    attrs = public_attrs(value)
    # SDK 的列舉：每個公開屬性都是同型別的成員（例如 BSAction.Buy、BSAction.Sell）
    return not attrs or all(isinstance(getattr(type(value), a, None), type(value)) for a in attrs)


def _field(name: str, value: Any, indent: int, depth: int) -> None:
    if isinstance(value, list | tuple | dict) or not is_leaf(value):
        describe(value, name, indent, depth + 1)
        return
    print(f"{'  ' * indent}{name}: {mask(value, name)}")


def step(title: str, fn, show: bool = True) -> Any:
    print(f"\n--- {title}")
    try:
        result = fn()
    except Exception as e:  # noqa: BLE001 — 檢查程式要把每一步的錯誤都印出來
        print(f"  失敗：{type(e).__name__}: {e}")
        return None
    if show:
        describe(result, "結果", 1)
    return result


def check_taishin(settings) -> None:
    from mymoney.brokers.taishin import as_list, pick_account, unwrap

    s = settings.taishin
    print("\n========== 台新 taishin_sdk ==========")
    if not (s.personal_id and s.password and s.cert_path):
        print(
            "  .env 缺 TAISHIN_PERSONAL_ID／TAISHIN_PASSWORD／TAISHIN_CERT_PATH"
            "（或讀不到 MYMONEY_CREDENTIAL 那筆認證），略過"
        )
        return
    if not Path(s.cert_path).is_file():
        print(f"  找不到憑證檔：TAISHIN_CERT_PATH 指向的檔案不存在（{Path(s.cert_path).name}）")
        return
    import taishin_sdk

    sdk = taishin_sdk.TaishinSDK()
    login = step("登入 login()", lambda: sdk.login(s.personal_id, s.password, s.cert_path, s.cert_password or None))
    if login is None:
        return
    try:
        account = pick_account(as_list(unwrap(login)), s.account)
    except Exception as e:  # noqa: BLE001
        print(f"  選擇帳號失敗：{e}")
        return
    today = date.today()
    step("今日成交明細 stock.get_filled_detail()", lambda: sdk.stock.get_filled_detail(account))
    step("今日成交彙總 stock.get_filled()", lambda: sdk.stock.get_filled(account))
    step("庫存 accounting.inventories()", lambda: sdk.accounting.inventories(account))
    step("銀行餘額 accounting.bank_balance()", lambda: sdk.accounting.bank_balance(account))
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        start, end = (today - timedelta(days=30)).strftime(fmt), today.strftime(fmt)
        r = step(
            f"近 30 天對帳單 accounting.account_statment()（日期格式 {fmt}）",
            lambda start=start, end=end: sdk.accounting.account_statment(account, start, end),
        )
        if r is not None:
            break


def check_kgi(settings) -> None:
    s = settings.kgi
    print("\n========== 凱基 kgisuperpy ==========")
    if not (s.person_id and s.password):
        print("  .env 缺 KGI_PERSON_ID／KGI_PASSWORD（或讀不到 MYMONEY_CREDENTIAL 那筆認證），略過")
        return
    import kgisuperpy as kgi

    print(f"  環境：{'測試' if s.simulation else '正式'}（KGI_SIMULATION）")
    from mymoney.brokers.kgi import login_stock_account

    # 登入回傳的是整個 API 物件（含行情、回測等），不展開
    api = step("登入並選擇證券帳號 login() + set_Account()", lambda: login_stock_account(kgi, s), show=False)
    if api is None:
        print("  請看上面凱基的系統訊息，常見是帳戶權限、CA 憑證或憑證元件版本問題（見 docs/SETUP.md 5.2）")
        return
    print("  交易登入與帳號選擇：成功")
    step("今日成交 Account.ExecReport()", lambda: api.Account.ExecReport())
    step("庫存明細 Account.Inventory(FType='D')", lambda: api.Account.Inventory(FType="D"))
    step("交割金額 Account.SettleAmt(FType='SS')", lambda: api.Account.SettleAmt(FType="SS"))
    step("登出 logout()", lambda: api.logout())


def main(argv: Iterable[str] | None = None) -> None:
    global SHOW_VALUES
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("brokers", nargs="*", help="要檢查的券商：taishin、kgi（不填則依 .env）")
    parser.add_argument("--show-values", action="store_true", help="顯示實際值（含個人資料，只在自己電腦看）")
    args = parser.parse_args(list(argv) if argv is not None else None)
    SHOW_VALUES = args.show_values
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # 主控台編碼不支援的字改印問號，不中斷
    unknown = [b for b in args.brokers if b not in ("taishin", "kgi")]
    if unknown:
        parser.error(f"未知的券商：{', '.join(unknown)}（可用 taishin、kgi）")
    settings = load_settings()
    targets = args.brokers or [b for b in settings.brokers if b in ("taishin", "kgi")]
    if not targets:
        print("沒有要檢查的券商：請在 .env 設定 MYMONEY_BROKERS=taishin,kgi，或在命令後面加 taishin／kgi")
        return
    for b in targets:
        {"taishin": check_taishin, "kgi": check_kgi}[b](settings)
    print("\n檢查完成。沒有「失敗」字樣代表連線與查詢都正常。")


if __name__ == "__main__":
    main()
