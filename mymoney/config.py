"""設定：一律由環境變數（或 .env）注入，不寫死路徑與憑證。各欄位說明見 docs/SETUP.md。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv

from mymoney.credentials import read_credential
from mymoney.fees import DEFAULT_FEES, FeeSchedule


class ConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class TaishinSettings:
    personal_id: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    cert_path: str = ""  # 憑證 e 管家匯出的 .pfx
    cert_password: str = field(default="", repr=False)
    account: str = ""  # 有多個證券帳號時指定；只有一個可留空


@dataclass(frozen=True, slots=True)
class KgiSettings:
    person_id: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    simulation: bool = True
    account: str = ""  # 有多個證券帳號時指定要用哪一個；只有一個可留空


@dataclass(frozen=True, slots=True)
class Settings:
    db_path: Path = Path("data/mymoney.db")
    brokers: tuple[str, ...] = ("mock",)
    quote_source: str = "mock"
    fees: FeeSchedule = DEFAULT_FEES  # 沒有個別設定的券商（含手動輸入的「其他」）
    broker_fees: dict[str, FeeSchedule] = field(default_factory=dict)  # 各券商自己的折扣與扣法
    snapshot_seconds: int = 60  # 本金價值歷史最短記錄間隔
    trade_poll_seconds: int = 15  # 向券商查成交的最短間隔
    sync_seconds: int = 3600  # 自動向券商、報價來源查詢的間隔；畫面上的「立即更新」不受限制
    relogin_hours: int = 6  # 登入超過幾小時就在下次同步前重新登入；0 = 不定時重新登入
    relogin_on_error: bool = True  # 券商查詢失敗時，重新登入那家券商並重查一次
    taishin: TaishinSettings = field(default_factory=TaishinSettings)
    kgi: KgiSettings = field(default_factory=KgiSettings)

    def fees_for(self, broker: str) -> FeeSchedule:
        return self.broker_fees.get(broker, self.fees)


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "y", "on"}:
        return True
    if raw in {"0", "false", "no", "n", "off"}:
        return False
    raise ConfigError(f"{name} 應為 true 或 false，目前是 {raw!r}")


def _decimal(name: str, default: str) -> Decimal:
    raw = os.environ.get(name, "").strip() or default
    try:
        return Decimal(raw)
    except ArithmeticError as e:
        raise ConfigError(f"{name} 應為數字，目前是 {raw!r}") from e


def _int(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError as e:
        raise ConfigError(f"{name} 應為整數，目前是 {raw!r}") from e
    if value < minimum:
        raise ConfigError(f"{name} 不可小於 {minimum}")
    return value


def _discount(name: str, default: Decimal) -> Decimal:
    value = _decimal(name, str(default))
    if not Decimal(0) < value <= Decimal(1):
        raise ConfigError(f"{name} 應介於 0 與 1 之間，例如 6 折填 0.6、2.8 折填 0.28")
    return value


def _rebate_mode(name: str) -> bool:
    """日扣 daily（預設）→ False；月退 monthly → True。"""
    raw = os.environ.get(name, "").strip().lower() or "daily"
    if raw not in {"daily", "monthly"}:
        raise ConfigError(f"{name} 應為 daily（日扣）或 monthly（月退），目前是 {raw!r}")
    return raw == "monthly"


def _rebate_day(name: str) -> int:
    day = _int(name, 10, 1)
    if day > 28:
        raise ConfigError(f"{name} 應介於 1 到 28（每個月都有的日期）")
    return day


def load_settings(env_file: str | Path | None = ".env") -> Settings:
    """讀取設定；已存在的環境變數優先於 .env 檔。"""
    if env_file is not None:
        load_dotenv(env_file, override=False)
    env = os.environ.get
    brokers_raw = env("MYMONEY_BROKERS", "mock")
    brokers = tuple(b.strip().lower() for b in brokers_raw.split(",") if b.strip())
    base_fees = FeeSchedule(
        discount=_discount("MYMONEY_FEE_DISCOUNT", Decimal(1)),
        min_fee=_decimal("MYMONEY_MIN_FEE", "20"),
        min_fee_odd=_decimal("MYMONEY_MIN_FEE_ODD", "1"),
        bond_etf_tax=_decimal("MYMONEY_BOND_ETF_TAX", "0"),
    )
    broker_fees = {
        name: replace(
            base_fees,
            discount=_discount(f"{prefix}_FEE_DISCOUNT", base_fees.discount),
            monthly_rebate=_rebate_mode(f"{prefix}_FEE_REBATE"),
            rebate_day=_rebate_day(f"{prefix}_FEE_REBATE_DAY"),
        )
        for name, prefix in (("taishin", "TAISHIN"), ("kgi", "KGI"))
    }
    # 指定認證名稱後，兩家的身分證字號與密碼都只用那一筆，不和 .env 的值混用
    credential = env("MYMONEY_CREDENTIAL", "").strip()
    if credential:
        person_id, password = read_credential(credential)
        person_id = person_id.upper()
        taishin_login = kgi_login = (person_id, password)
    else:
        taishin_login = (env("TAISHIN_PERSONAL_ID", "").strip(), env("TAISHIN_PASSWORD", ""))
        kgi_login = (env("KGI_PERSON_ID", ""), env("KGI_PASSWORD", ""))
    return Settings(
        db_path=Path(env("MYMONEY_DB_PATH", "data/mymoney.db")),
        brokers=brokers,
        quote_source=env("MYMONEY_QUOTES", "mock").strip().lower(),
        fees=base_fees,
        broker_fees=broker_fees,
        snapshot_seconds=_int("MYMONEY_SNAPSHOT_SECONDS", 60, 5),
        trade_poll_seconds=_int("MYMONEY_TRADE_POLL_SECONDS", 15, 3),
        sync_seconds=_int("MYMONEY_SYNC_SECONDS", 3600, 60),
        relogin_hours=_int("MYMONEY_RELOGIN_HOURS", 6, 0),
        relogin_on_error=_bool("MYMONEY_RELOGIN_ON_ERROR", True),
        taishin=TaishinSettings(
            personal_id=taishin_login[0],
            password=taishin_login[1],
            cert_path=env("TAISHIN_CERT_PATH", "").strip().strip('"'),
            cert_password=env("TAISHIN_CERT_PASSWORD", ""),
            account=env("TAISHIN_ACCOUNT", "").strip(),
        ),
        kgi=KgiSettings(
            person_id=kgi_login[0],
            password=kgi_login[1],
            simulation=_bool("KGI_SIMULATION", True),
            account=env("KGI_ACCOUNT", "").strip(),
        ),
    )
