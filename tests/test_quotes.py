"""證交所公開報價解析測試。回應格式取自 2026-12-07 實際回應的欄位，數值為示範用。"""

import json
from datetime import date, datetime
from decimal import Decimal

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
