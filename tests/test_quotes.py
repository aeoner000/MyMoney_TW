"""證交所公開報價解析測試。回應格式取自 2026-12-07 實際回應的欄位，數值為示範用。"""

import json
from datetime import date, datetime
from decimal import Decimal

import pytest

from mymoney.models import Quote
from mymoney.quotes import create_quote_source
from mymoney.quotes.broker import BrokerQuotes
from mymoney.quotes.twse import TwseMisQuotes, parse_response, pick_price

NOW = datetime(2026, 12, 7, 14, 0)

BODY = json.dumps(
    {
        "msgArray": [
            {
                "c": "2330",
                "n": "台積電",
                "z": "2140.0000",
                "b": "2140.0000_2135.0000_",
                "y": "2260.0000",
                "d": "20261207",
                "t": "13:30:00",
            },
            {"c": "", "z": "-"},  # 不存在的市場別（例如把上市股當上櫃查）
            {
                "c": "6488",
                "n": "環球晶",
                "z": "-",
                "b": "533.0000_532.0000_",
                "y": "578.0000",
                "d": "20261207",
                "t": "13:30:00",
            },
            {"c": "9999", "z": "-", "b": "-", "y": "-"},
        ]
    }
)


def test_parse_response_fallbacks():
    q = parse_response(BODY, NOW)
    assert set(q) == {"2330", "6488"}
    assert q["2330"].price == Decimal("2140") and q["2330"].name == "台積電"
    assert q["2330"].quoted_at == datetime(2026, 12, 7, 13, 30)
    assert q["6488"].price == Decimal("533")  # 無成交價改用最佳買價


def test_quote_time_never_later_than_local_clock():
    early = datetime(2026, 12, 7, 13, 29, 58)
    assert parse_response(BODY, early)["2330"].quoted_at == early


def test_pick_price_uses_previous_close_last():
    assert pick_price({"z": "-", "b": "", "y": "50.5"}) == Decimal("50.5")
    assert pick_price({"z": "-", "b": "-", "y": "-"}) is None


def test_pick_price_prefers_best_bid_over_last_trade():
    # 權證成交稀少：早上成交 1.35，現在買價只有 1.19（2026-12-16 實際情形，數值為示範用）
    assert pick_price({"z": "1.3500", "b": "1.1900_1.1800_", "y": "1.2600"}) == Decimal("1.19")
    assert pick_price({"z": "1.3500", "b": "-", "y": "1.2600"}) == Decimal("1.35")


class FixedQuotes:
    def __init__(self, name, prices=None, error=None):
        self.name = name
        self.prices = prices or {}
        self.error = error
        self.asked: list[list[str]] = []

    def fetch_quotes(self, symbols):
        self.asked.append(list(symbols))
        if self.error:
            raise self.error
        return {s: Quote(s, Decimal(self.prices[s]), NOW) for s in symbols if s in self.prices}


def test_broker_quotes_fill_missing_from_fallback():
    broker = FixedQuotes("taishin", {"2480": "184.5"})
    twse = FixedQuotes("twse", {"03254T": "1.19"})
    src = BrokerQuotes("taishin", lambda name: broker if name == "taishin" else None, twse)
    out = src.fetch_quotes(["2480", "03254T"])
    assert {s: q.price for s, q in out.items()} == {"2480": Decimal("184.5"), "03254T": Decimal("1.19")}
    assert twse.asked == [["03254T"]]  # 只向備援查券商查不到的
    assert src.warnings == []


def test_broker_quotes_failure_uses_fallback_with_warning():
    twse = FixedQuotes("twse", {"2480": "184.5"})
    src = BrokerQuotes("taishin", lambda _n: FixedQuotes("taishin", error=TimeoutError("逾時")), twse)
    assert src.fetch_quotes(["2480"])["2480"].price == Decimal("184.5")
    assert src.warnings == ["台新報價失敗，改用證交所：逾時"]
    # 券商還沒登入：直接用備援，不提示
    src = BrokerQuotes("taishin", lambda _n: None, twse)
    assert "2480" in src.fetch_quotes(["2480"]) and src.warnings == []


def test_broker_quotes_both_failing_raises():
    src = BrokerQuotes(
        "taishin",
        lambda _n: FixedQuotes("taishin", error=TimeoutError("逾時")),
        FixedQuotes("twse", error=ConnectionError("斷線")),
    )
    with pytest.raises(RuntimeError, match="台新：逾時；證交所：斷線"):
        src.fetch_quotes(["2480"])
    # 券商有拿到一部分、備援失敗：留下拿到的並提示
    src = BrokerQuotes(
        "taishin",
        lambda _n: FixedQuotes("taishin", {"2480": "184.5"}),
        FixedQuotes("twse", error=ConnectionError("斷線")),
    )
    assert set(src.fetch_quotes(["2480", "03254T"])) == {"2480"}
    assert src.warnings == ["1 檔台新查不到，證交所報價也失敗：斷線"]


def test_create_taishin_quote_source():
    src = create_quote_source("taishin", lambda _n: None)
    assert isinstance(src, BrokerQuotes) and src.fallback.name == "twse"
    with pytest.raises(ValueError, match="taishin"):
        create_quote_source("nope")


def test_fetch_builds_tse_and_otc_codes_in_batches():
    urls = []

    def fake_get(url):
        urls.append(url)
        return BODY

    src = TwseMisQuotes(http_get=fake_get, clock=lambda: NOW)
    out = src.fetch_quotes([str(1000 + i) for i in range(41)] + ["2330"])
    assert len(urls) == 2  # 42 檔、每批 40 檔
    assert "tse_1000.tw|otc_1000.tw" in urls[0]
    assert "2330" in out


# ---- 歷史收盤價（格式取自 2026-12-08 實際回應，數值為示範用） ----
TWSE_MONTH = json.dumps(
    {
        "stat": "OK",
        "fields": [
            "日期",
            "成交股數",
            "成交金額",
            "開盤價",
            "最高價",
            "最低價",
            "收盤價",
            "漲跌價差",
            "成交筆數",
            "註記",
        ],
        "data": [
            [
                "115/12/01",
                "40,249,937",
                "92,405,821,913",
                "2,270.00",
                "2,335.00",
                "2,270.00",
                "2,280.00",
                " 0.00",
                "1",
                "",
            ],
            ["115/12/02", "0", "0", "--", "--", "--", "--", " ", "0", ""],
            ["115/12/07", "1", "1", "2,215.00", "2,235.00", "2,140.00", "2,140.00", "-120.00", "1", ""],
        ],
    }
)
TWSE_NONE = json.dumps({"stat": "很抱歉，沒有符合條件的資料!", "total": 0})
TPEX_MONTH = json.dumps(
    {
        "tables": [
            {
                "title": "個股日成交資訊",
                "data": [
                    ["115/12/01", "8,977", "5,456,109", "618.00", "618.00", "584.00", "618.00", "56.00", "12,314"],
                    ["115/12/08", "7,208", "3,855,981", "518.00", "552.00", "506.00", "541.00", "8.00", "10,496"],
                ],
            }
        ],
        "stat": "ok",
    }
)


def test_parse_history_months():
    from mymoney.quotes.history import parse_tpex_month, parse_twse_month, roc_date

    assert roc_date("115/12/01") == date(2026, 12, 1)
    assert roc_date("bad") is None
    assert parse_twse_month(TWSE_MONTH) == {date(2026, 12, 1): Decimal("2280"), date(2026, 12, 7): Decimal("2140")}
    assert parse_twse_month(TWSE_NONE) == {}
    assert parse_tpex_month(TPEX_MONTH) == {date(2026, 12, 1): Decimal("618"), date(2026, 12, 8): Decimal("541")}
    assert parse_tpex_month(json.dumps({"tables": [], "stat": "ok"})) == {}


def test_history_closes_falls_back_to_tpex_and_spaces_requests():
    from mymoney.quotes.history import TwHistoryCloses

    urls: list[str] = []
    waits: list[float] = []

    def fake_get(url):
        urls.append(url)
        if "twse" in url:
            return TWSE_MONTH if "stockNo=2330" in url else TWSE_NONE
        return TPEX_MONTH

    src = TwHistoryCloses(http_get=fake_get, sleep=waits.append, clock=lambda: 100.0, min_interval=2.5)
    assert src.fetch_month("2330", 2026, 12)[date(2026, 12, 7)] == Decimal("2140")
    assert src.fetch_month("6488", 2026, 12)[date(2026, 12, 8)] == Decimal("541")
    assert "date=20261201" in urls[0] and "stockNo=2330" in urls[0]
    assert "tpex" in urls[2] and "code=6488" in urls[2] and "date=2026%2F12%2F01" in urls[2]
    assert len(urls) == 3
    assert waits == [2.5, 2.5]  # 第一次不等，之後每次至少間隔 2.5 秒
