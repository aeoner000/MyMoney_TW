"""證交所公開報價解析測試。回應格式取自 2026-12-07 實際回應的欄位，數值為示範用。"""

import json
from datetime import datetime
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
