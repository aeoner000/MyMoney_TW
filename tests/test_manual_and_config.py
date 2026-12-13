"""手動輸入與設定讀取測試。"""

from datetime import datetime
from decimal import Decimal

import pytest

from mymoney import config
from mymoney.config import ConfigError, load_settings
from mymoney.credentials import read_credential
from mymoney.fees import FeeSchedule
from mymoney.manual import make_cash_flow, make_manual_trade, parse_history_csv
from mymoney.models import CashFlowKind, HistoryKind, Side

NOW = datetime(2026, 12, 7, 9, 0)


def _trade(**kw):
    base = dict(
        broker="kgi",
        symbol=" 2330 ",
        side=Side.SELL,
        quantity=1000,
        price=Decimal("1000"),
        traded_at=NOW,
        fees=FeeSchedule(),
    )
    return make_manual_trade(**{**base, **kw})


def test_manual_trade_estimates_costs():
    t = _trade()
    assert t.symbol == "2330" and t.is_manual and t.fees_estimated
    assert (t.fee, t.tax) == (Decimal("1425"), Decimal("3000"))
    assert _trade(day_trade=True).tax == Decimal("1500")


def test_manual_trade_with_own_costs():
    t = _trade(fee=Decimal("500"), tax=Decimal("3000"))
    assert (t.fee, t.fees_estimated) == (Decimal("500"), False)


@pytest.mark.parametrize(
    "kw", [{"symbol": "23"}, {"quantity": 0}, {"price": Decimal("-1")}, {"fee": Decimal("-1"), "tax": Decimal("0")}]
)
def test_manual_trade_validation(kw):
    with pytest.raises(ValueError):
        _trade(**kw)


def test_cash_flow_validation():
    assert make_cash_flow(CashFlowKind.DEPOSIT, Decimal("10"), NOW, " x ").note == "x"
    with pytest.raises(ValueError):
        make_cash_flow(CashFlowKind.DEPOSIT, Decimal("0"), NOW)


def test_load_settings_from_env(monkeypatch):
    monkeypatch.setenv("MYMONEY_BROKERS", "Taishin, kgi")
    monkeypatch.setenv("MYMONEY_QUOTES", "twse")
    monkeypatch.setenv("MYMONEY_FEE_DISCOUNT", "0.28")
    monkeypatch.setenv("KGI_SIMULATION", "false")
    monkeypatch.setenv("KGI_PASSWORD", "secret-value")
    s = load_settings(env_file=None)
    assert s.brokers == ("taishin", "kgi")
    assert s.quote_source == "twse"
    assert s.fees.discount == Decimal("0.28")
    assert s.kgi.simulation is False
    assert "secret-value" not in repr(s)  # 密碼不會出現在印出的設定


@pytest.mark.parametrize(
    "name,value", [("MYMONEY_FEE_DISCOUNT", "6"), ("KGI_SIMULATION", "maybe"), ("MYMONEY_SNAPSHOT_SECONDS", "1")]
)
def test_bad_settings_rejected(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError):
        load_settings(env_file=None)


def test_per_broker_fee_settings(monkeypatch):
    monkeypatch.setenv("MYMONEY_FEE_DISCOUNT", "1")
    monkeypatch.setenv("KGI_FEE_DISCOUNT", "0.6")
    monkeypatch.setenv("KGI_FEE_REBATE", "daily")
    monkeypatch.setenv("TAISHIN_FEE_DISCOUNT", "0.28")
    monkeypatch.setenv("TAISHIN_FEE_REBATE", "monthly")
    s = load_settings(env_file=None)
    assert (s.fees_for("kgi").discount, s.fees_for("kgi").monthly_rebate) == (Decimal("0.6"), False)
    assert (s.fees_for("taishin").discount, s.fees_for("taishin").monthly_rebate) == (Decimal("0.28"), True)
    assert s.fees_for("other").discount == Decimal("1")


def test_broker_discount_defaults_to_global(monkeypatch):
    monkeypatch.setenv("MYMONEY_FEE_DISCOUNT", "0.5")
    for name in ("KGI_FEE_DISCOUNT", "TAISHIN_FEE_DISCOUNT", "KGI_FEE_REBATE", "TAISHIN_FEE_REBATE"):
        monkeypatch.delenv(name, raising=False)
    s = load_settings(env_file=None)
    assert s.fees_for("kgi").discount == Decimal("0.5")
    assert s.fees_for("taishin").monthly_rebate is False


@pytest.mark.parametrize("name,value", [("TAISHIN_FEE_REBATE", "weekly"), ("KGI_FEE_DISCOUNT", "0")])
def test_bad_broker_fee_settings(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError):
        load_settings(env_file=None)


def test_rebate_day_setting(monkeypatch):
    monkeypatch.setenv("TAISHIN_FEE_REBATE", "monthly")
    monkeypatch.setenv("TAISHIN_FEE_REBATE_DAY", "10")
    assert load_settings(env_file=None).fees_for("taishin").rebate_day == 10
    monkeypatch.setenv("TAISHIN_FEE_REBATE_DAY", "31")
    with pytest.raises(ConfigError):
        load_settings(env_file=None)


def test_shared_credential_is_used_for_both_brokers(monkeypatch):
    asked = []
    monkeypatch.setattr(config, "read_credential", lambda name: asked.append(name) or ("a100000001", "shared-secret"))
    monkeypatch.setenv("MYMONEY_CREDENTIAL", " Securities ")
    monkeypatch.setenv("KGI_PERSON_ID", "old-id")
    monkeypatch.setenv("KGI_PASSWORD", "old-secret")
    s = load_settings(env_file=None)
    assert asked == ["Securities"]
    assert (s.kgi.person_id, s.kgi.password) == ("A100000001", "shared-secret")
    assert (s.taishin.personal_id, s.taishin.password) == ("A100000001", "shared-secret")
    assert "shared-secret" not in repr(s) and "A100000001" not in repr(s)


def test_missing_credential_does_not_fall_back_to_env(monkeypatch):
    monkeypatch.setattr(config, "read_credential", lambda name: ("", ""))
    monkeypatch.setenv("MYMONEY_CREDENTIAL", "Securities")
    monkeypatch.setenv("KGI_PERSON_ID", "old-id")
    monkeypatch.setenv("KGI_PASSWORD", "old-secret")
    s = load_settings(env_file=None)
    assert (s.kgi.person_id, s.kgi.password) == ("", "")


def test_without_credential_name_env_values_are_used(monkeypatch):
    monkeypatch.setattr(config, "read_credential", lambda name: pytest.fail("不應讀認證管理員"))
    monkeypatch.delenv("MYMONEY_CREDENTIAL", raising=False)
    monkeypatch.setenv("KGI_PASSWORD", "kgi-secret")
    monkeypatch.setenv("TAISHIN_PASSWORD", "taishin-secret")
    s = load_settings(env_file=None)
    assert (s.kgi.password, s.taishin.password) == ("kgi-secret", "taishin-secret")


def test_unknown_credential_returns_empty():
    assert read_credential("MyMoney_TW-test-not-exist") == ("", "")


def test_parse_history_csv():
    text = '\ufeffdate,kind,amount,note\n2024-03-01,deposit,"100,000",郵局轉入\n2024-06-01,REALIZED,-322.88,\n'
    events = parse_history_csv(text)
    assert [(e.day.isoformat(), e.kind, e.amount, e.note) for e in events] == [
        ("2024-03-01", HistoryKind.DEPOSIT, Decimal("100000"), "郵局轉入"),
        ("2024-06-01", HistoryKind.REALIZED, Decimal("-322.88"), ""),
    ]


@pytest.mark.parametrize(
    ("text", "msg"),
    [
        ("day,kind,amount,note\n2024-01-01,DEPOSIT,1,\n", "欄位名稱"),
        ("date,kind,amount,note\n2024-13-01,DEPOSIT,1,\n", "第 2 列"),
        ("date,kind,amount,note\n2024-01-01,BONUS,1,\n", "第 2 列"),
        ("date,kind,amount,note\n2024-01-01,DEPOSIT,abc,\n", "第 2 列"),
        ("date,kind,amount,note\n2024-01-01,WITHDRAW,-5,\n", "大於 0"),
        ("date,kind,amount,note\n", "沒有任何明細"),
    ],
)
def test_parse_history_csv_rejects_bad_rows(text, msg):
    with pytest.raises(ValueError, match=msg):
        parse_history_csv(text)
