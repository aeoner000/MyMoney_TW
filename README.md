# MyMoney_TW

即時追蹤台股買賣紀錄、持股，以及「投入本金 → 買入後剩餘資金 → 目前本金價值」的變化。
資料來源為台新、凱基證券 API，**只讀查詢、不下單**。

## 目前進度

| 項目 | 狀態 |
|---|---|
| 帳本計算（平均成本法、已實現／未實現損益） | Implemented，有單元測試 |
| SQLite 儲存（成交冪等寫入、本金價值歷史） | Implemented，有測試 |
| Streamlit 儀表板（自動更新） | Implemented |
| 模擬券商（假資料，用來先跑通流程） | Implemented |
| 台新 API 介接（第一優先） | Todo：需取得官方 SDK 與文件、API 帳號與憑證 |
| 凱基 API 介接 | Todo |

## 流程

```
券商 API（台新／凱基，只讀）
   │ 成交回報、即時報價
   ▼
service.refresh() ── 成交依（券商, 成交序號）寫入 SQLite，不重複
   │
   ▼
ledger.build_snapshot() ── 本金、剩餘資金、持股、損益（只用當下以前的資料）
   │
   ▼
Streamlit 儀表板 ── 每 N 秒更新，並記錄本金價值走勢
```

本金價值 = 剩餘資金 + 持股市值；剩餘資金 = 投入本金 − 買進金額與費用 + 賣出淨收。

## 快速開始

```powershell
uv sync                                   # 建立 .venv 並安裝鎖定依賴
copy .env.example .env                    # 預設 MYMONEY_BROKER=mock
uv run pytest                             # 執行測試
uv run streamlit run dashboard/app.py     # 開啟儀表板，先在左側記錄投入本金
```

## 目錄結構

| 路徑 | 用途 |
|---|---|
| `mymoney/models.py` | 資料格式：成交、本金異動、報價、持股、本金快照 |
| `mymoney/ledger.py` | 帳本計算（純函式，確定性） |
| `mymoney/storage.py` | SQLite 讀寫 |
| `mymoney/service.py` | 同步流程：拉成交 → 取報價 → 算快照 → 存歷史 |
| `mymoney/config.py` | 從環境變數／`.env` 讀設定 |
| `mymoney/brokers/` | 券商來源：`base.py` 介面、`mock.py` 模擬、`taishin.py`、`kgi.py` |
| `dashboard/app.py` | Streamlit 儀表板 |
| `tests/` | pytest 測試 |
| `.env.example` | 設定範本（實際 `.env` 不提交） |
| `AGENTS.md`／`CLAUDE.md` | 開發 agent 規則 |

## 下一步

1. 取得台新證券 API 的官方 SDK、文件與測試帳號，實作 `mymoney/brokers/taishin.py` 的成交與報價查詢。
2. 確認台新回報的手續費、交易稅欄位，帳本以券商回報值為準。
3. 再接凱基；多券商同時使用時，以（券商, 成交序號）區分。
