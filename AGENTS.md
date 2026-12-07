# 開發 Agent 工作規則

適用範圍：本專案全部檔案。`CLAUDE.md` 只指向本檔。

## 紅線
- **只讀不下單**：券商介接只能查成交、持股、報價與餘額；不得加入下單、改單、刪單功能。
- 金額一律用 `Decimal`，不用 float 計算帳務；手續費與交易稅以券商回報值為準。
- 快照只能使用當下（`as_of`）以前的成交與報價，不以未來資料算過去的值。
- 成交以（券商, 成交序號）寫入，重複同步不可重複記帳。
- 帳號、密碼、憑證只放 `.env` 或本機秘密資料夾，不提交 Git、不印在輸出中；`data/`、`*.db`、log 也不提交。
- 未取得官方 SDK 文件前，不猜測券商 API 的函式名稱；以 `NotImplementedError` 標示待實作。

## 實作原則
- 分層：`brokers`（外部來源）→ `service`（流程）→ `ledger`（純計算）→ `storage`（SQLite）→ `dashboard`（呈現）。計算不依賴 Streamlit 或券商 SDK。
- 新券商實作 `brokers/base.py` 的 `BrokerClient` 介面，並在 `brokers/__init__.py` 註冊。
- 設定由環境變數注入（見 `.env.example`），不寫死本機路徑。
- 使用 uv 管理虛擬環境與 `uv.lock`。

## 文件
- `README.md`：目標、進度表、流程、快速開始、實際目錄結構、下一步。新增、移動或刪除檔案時同步更新目錄結構；進度變更時更新進度表。
- 文件用繁體中文白話。狀態用語：Todo／In Progress／Implemented／Verified。Verified 只用於實際驗收過的項目。

## 交付前
- 執行 `uv run pytest`，帳務、冪等與時間相關改動須有測試。
- 執行 `git diff --check` 並檢視差異；未執行的命令不得寫成已測通。
- 以繁體中文簡要回報：變更、驗證結果、未完成事項與下一步。
