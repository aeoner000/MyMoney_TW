# 設計說明

本文件說明系統怎麼算、資料怎麼存、券商欄位怎麼對應，以及哪些地方還需要用真實帳號確認。
安裝與操作見 [安裝與使用](SETUP.md)。

## 1. 架構

```
成交來源（brokers/）                 報價來源（quotes/）
 台新 今日成交明細 ──┐                證交所公開報價 twse ─┐
 凱基 ExecReport ────┼─ fetch_new_trades()               ├─ fetch_quotes()
 模擬 mock ──────────┘                模擬 mock ──────────┘
                     │                         │
                     ▼                         ▼
              service.Tracker.refresh(force)
               到了查詢間隔（預設每小時）或按「立即更新」才做 1、2、3、5 的外部查詢，
               其他時候只用資料庫與上次報價重算：
               1. 對帳單定稿：開始記帳後到昨天還沒定稿的日子，用對帳單取代即時成交
               2. 各來源取今日成交 → storage 寫入（依成交序號去重）
               3. 對持有中的股票取報價（失敗沿用上次報價）
               4. ledger.build_snapshot() 算本金快照；每分鐘最多記一筆本金走勢
               5. 向券商查庫存；每次都用最近查到的庫存和最新帳本對帳
                     │
                     ▼
              dashboard/app.py（Streamlit 畫面；手動輸入也寫進同一個 storage）
```

**畫面不等同步**（2026-12-14 起）：登入券商加查詢可能要一兩分鐘，所以畫面不直接呼叫 `refresh()`，而是：

- `start_sync(force)`：到了查詢時間或按「立即更新」時，在背景執行緒做上面 1～5；同一時間只有一個同步，登入券商也延到第一次同步才做。
- `view()`：只用資料庫、上次報價與上次庫存馬上算出畫面內容；警告沿用最近一次同步的。
- 同步期間畫面每 2 秒看一次完成了沒，完成就重畫；有視窗開著時等視窗關掉再重畫。
- 第一次同步完成前沒有報價，市值暫用成本：不顯示「今日損益」；這時與同步進行中 `view()` 都**不寫入本金走勢**，避免記到不完整的總價值。
- 背景同步整個失敗時變成警告，到下一個查詢時間才再試。

`scripts/sync_once.py` 仍用 `refresh(force=True)`，等查完才結束。

| 模組 | 職責 | 不負責 |
|---|---|---|
| `models.py` | 資料格式 | 計算、存取 |
| `ledger.py` | 純計算：本金、剩餘資金、持股、損益 | 連網、資料庫 |
| `fees.py` | 手續費與證交稅估算 | 判斷是否當沖 |
| `storage.py` | SQLite 讀寫、資料表升級 | 計算 |
| `service.py` | 串起來源、儲存、計算；錯誤轉成警告 | 畫面 |
| `brokers/*` | 把券商資料轉成 `Trade`；可選擇提供庫存、對帳單 | 下單（禁止） |
| `quotes/*` | 把即時報價轉成 `Quote`；`history.py` 取歷史收盤價（補收盤總價值用） | — |
| `manual.py` | 手動輸入與記帳前歷年明細 CSV 的檢查 | — |
| `scheduler.py` | 讀取、修改 Windows 工作排程器裡每日同步工作的時間與啟用狀態（給畫面的「排程」視窗用） | 建立、刪除工作（交給 `scripts/schedule.ps1`）；非 Windows 系統 |
| `dashboard/app.py` | 顯示與輸入 | 計算規則（一律呼叫上面的模組） |

## 2. 核心規則

1. **只讀**：只呼叫登入、查詢、回報、登出；任何下單、改單、刪單都不可加入。
2. **金額用 `Decimal`**：資料庫以文字存，避免浮點誤差。
3. **不用未來資料**：快照只用 `as_of` 當下或之前的本金異動、成交、報價。報價時間若因時鐘誤差晚於本機時間，取本機時間。
4. **不重複記帳**：成交以（券商, 成交序號）為唯一鍵，重複同步只寫一次。
5. **錯誤隔離**：單一券商或報價失敗只顯示警告，其他功能照常；帳本不合理（超賣）時顯示錯誤但不當機。
6. **設定注入**：路徑、帳密、費率都由 `.env`／環境變數提供，身分證字號與密碼也可改由 Windows 認證管理員提供（`MYMONEY_CREDENTIAL`）；帳密欄位不會出現在印出的設定。

## 3. 計算方式

| 項目 | 算法 |
|---|---|
| 本金（投入本金） | 投入本金合計 − 提出本金合計 − 記帳前累計損益（現金股利、手續費退佣不算）。匯入歷年明細後＝歷年實際從外部存入交割戶的本金淨額 |
| 剩餘資金 | 投入 − 提出 + 現金股利 + 已收退佣 − 每筆買進（價金 + 手續費）+ 每筆賣出（價金 − 手續費 − 證交稅） |
| 手續費折讓（月退） | 每月記錄的手續費合計 ×（1 − 折扣），元以下捨去。未到退回日：算「待退手續費折讓」，加進本金價值、不加進剩餘資金；到退回日：自動記成本金異動（編號 `auto-rebate-券商-YYYY-MM`）轉入剩餘資金。成交增刪時重算。開始記帳前已付、但退回日晚於第一筆本金的月份（例如 12/7 開始記帳時的 11 月與 12/1～12/6），手續費從對帳單查得（`prestart_fees`）一起算；期初持股的手續費不算 |
| 平均成本 | 買進時：（原成本 + 價金 + 手續費）÷ 新股數；賣出不改變均價；全部賣光後歸零 |
| 已實現損益 | 賣出淨收 − 賣出股數 × 平均成本 |
| 持股市值 | 股數 × 最新報價；**取不到報價時用成本**，避免總值突然掉下來（畫面會提示） |
| 投入成本（持股） | 目前持股的平均成本 × 股數合計（含買進手續費）；只算還持有的股票，和「本金」不同。`PortfolioSnapshot.stock_cost` |
| 未實現損益 | 市值 − 成本 |
| 目前本金價值（實際本金） | 剩餘資金 + 持股市值 + 待退手續費折讓 |
| 收盤補值（估計） | 開始記帳後、到昨天為止，沒有 13:30 以後紀錄的交易日（沒開電腦、或只在盤中開過）補一筆 13:30 的本金價值：持股、剩餘資金、待退折讓用當天 13:30 以前的成交與本金異動（已用對帳單定稿），股價用當天收盤價（當天沒成交沿用前一個收盤價；查不到以成本計並提示）。交易日以 0050 有沒有收盤資料判斷，收盤資料還沒公布的日子先不處理、下次再補；處理過的日子記在 `app_state`，不再查。紀錄來源標 `close_est` |
| 總報酬（總損益） | 本金價值 − 投入本金（報酬率 = 總報酬 ÷ 投入本金）。拆解：未實現 + 已實現 + 現金股利 + 待退折讓 + 已收退佣 + 記帳前累計損益 |
| 期間損益（走勢圖） | （期末總價值 − 期初總價值）−（期末投入本金 − 期初投入本金）；用每日最後一筆。報酬率 = 損益 ÷ 期間平均資金（修正 Dietz 法）：平均資金 = 期初總價值 + Σ 每筆本金進出 × 該筆之後剩下的天數 ÷ 期間天數。例：年初 100 萬、7/1 再投入 100 萬 → 上半年以 100 萬、下半年以 200 萬計，平均約 150 萬。期初總價值為 0 時從第一筆入金那天算起（＝以入金當下的本金計）。本金進出日期取自走勢中本金變動的那天。`ledger.weighted_gain()` |
| 今日損益 | 以今天之前最後一個有紀錄日的最後一筆為基準算到現在；報酬率 ÷（基準總價值 + 當天本金進出的一半）（一天內無法分時段，取一半）；沒有更早紀錄時不顯示。`ledger.change_since_previous_day()`、`ledger.period_gain()` |
| 各年度損益 | 每年用期間損益與報酬率公式（期間 1/1～12/31，今年到今天）：年初＝前一年最後一個點（第一年從 0 開始），年底＝當年最後一個點，今年用現在的值。各年加總＝總損益。`ledger.yearly_gains()` |
| 各月份損益 | 選定年份的每個月用同一套公式（期間每月 1 日～月底，本月到今天）：月初＝上個月最後一個點，月底＝當月最後一個點；第一筆紀錄之前的月份不列。相鄰月份首尾相接，當年各月加總＝該年度損益。`ledger.monthly_gains()` |
| 記帳前歷年走勢 | 開始記帳前沒有每天的持股市值，以**成本口徑**計：總價值＝累計投入本金 + 累計已實現損益、台新現金股利、交割折讓、存款息、抽籤與轉帳手續費等收支（凱基的已實現損益已把股利從成本扣掉，不另計）。只用開始記帳那天之前的明細，接在記帳後每日紀錄前面。`ledger.history_points()`、`ledger.merge_history()` |
| 記帳前累計損益 | 開始記帳那一刻記的本金（期初餘額 + 期初持股成本）− 歷年實際投入本金。記成一筆 `PRESTART_GAIN`（編號 `prestart-gain`，可為負數）：不動剩餘資金，把這部分從本金移到總報酬。匯入時同一個交易內把已存走勢中這筆之後的本金一起修正；重複匯入先撤銷舊金額再套用新金額。`ledger.prestart_gain_amount()`、`Storage.import_history()` |
| 不含本月折讓的總價值 | 總價值 − 本月成交產生、還沒退回的折讓（下個月退的那筆）。`ledger.rebate_for_month()` |
| 配股 | 以價格 0 的買進記錄：股數增加、總成本不變，均價自動下降 |
| 期初持股 | 券商庫存 − 帳本股數的差額，以券商總成本（按股數比例）記成一筆買進，同時記一筆等額投入本金：剩餘資金不變、投入本金增加持股成本。時間 = 帳本最早一筆紀錄。手續費不算進月退。成交與本金在同一個資料庫交易寫入、一起刪除；寫入前依最新帳本重算差額，不會重複匯入 |
| 同一時間的買賣 | 先算買進再算賣出（手動輸入時間相同時不會誤判超賣） |

## 4. 手續費與證交稅

券商 API 沒提供逐筆手續費與稅時，依下表估算，並在成交紀錄標示「估算」。實際金額以券商對帳單為準；
手動輸入時可勾選自填。

| 項目 | 規則 | 設定 |
|---|---|---|
| 手續費（日扣） | 價金 × 0.1425% × 折扣，元以下捨去 | `<券商>_FEE_DISCOUNT`、`<券商>_FEE_REBATE=daily` |
| 手續費（月退） | 成交時記全額：價金 × 0.1425%；隔月退回日自動記「手續費退佣」＝當月手續費合計 ×（1 − 折扣），元以下捨去 | `<券商>_FEE_REBATE=monthly`、`<券商>_FEE_REBATE_DAY` |
| 最低手續費 | 整股 20 元；零股（未滿 1000 股）1 元 | `MYMONEY_MIN_FEE`、`MYMONEY_MIN_FEE_ODD` |
| 股票證交稅（賣出） | 0.3%，元以下捨去 | — |
| 現股當沖證交稅（賣出） | 0.15%（只在手動輸入勾選時使用；API 成交不自動判斷當沖） | — |
| ETF 證交稅（代號 00 開頭） | 0.1% | — |
| 債券 ETF（00 開頭、B 結尾） | 停徵期間 0 | `MYMONEY_BOND_ETF_TAX` |
| 價格 0（配股） | 不收手續費與稅 | — |

稅率與減徵期限會隨法規變動，變動時改 `fees.py` 的 `FeeSchedule` 或對應設定。

## 5. 資料表（SQLite）

| 資料表 | 內容 | 唯一鍵 |
|---|---|---|
| `trades` | 成交：券商、成交序號、代號、買賣、股數、價格、手續費、稅、成交時間、寫入時間、`fees_estimated` | （broker, trade_id） |
| `cash_flows` | 本金異動：`DEPOSIT` 投入、`WITHDRAW` 提出、`DIVIDEND` 現金股利、`FEE_REBATE` 手續費退佣、`PRESTART_GAIN` 記帳前累計損益（v5 起） | flow_id |
| `equity_history` | 本金走勢：時間、投入本金、剩餘資金、持股市值、本金價值、來源 `source`（v6 起：`live` 即時、`close_est` 收盤補值估計） | as_of |
| `app_state` | 簡單狀態（v6 起）：`closes_checked_through` 收盤補值已處理到哪一天（含） | key |
| `sync_state` | 各券商已用對帳單定稿到哪一天（`finalized_through`，含當天） | broker |
| `history_events` | 記帳前歷年明細（v5 起）：日期、種類（`DEPOSIT`、`WITHDRAW`、`REALIZED`、`DIVIDEND`、`REBATE`、`INTEREST`、`OTHER`）、金額（本金進出為正數，其他帶正負號）、備註；每次匯入整份取代 | seq |
| `prestart_fees` | 月退制券商：開始記帳前已付、折讓還沒退回的月份手續費合計（從對帳單查一次後存下；0 也存，代表查過） | （broker, month） |

- 資料表版本記在 `PRAGMA user_version`（目前 6）。改資料表時在 `storage.py` 的 `_MIGRATIONS` 加一步；每步在同一個交易中執行，失敗整步回滾。
- v0 → v1：`trades` 加 `fees_estimated`；`cash_flows` 允許 `DIVIDEND`。
- v1 → v2：`cash_flows` 允許 `FEE_REBATE`。
- v2 → v3：新增 `sync_state`。
- v3 → v4：新增 `prestart_fees`。
- v4 → v5：`cash_flows` 允許 `PRESTART_GAIN`；新增 `history_events`。
- v5 → v6：`equity_history` 加 `source`（舊紀錄為 `live`）；新增 `app_state`。
- 定稿（`Storage.replace_history`）在同一個交易裡：刪除範圍內這家券商的 API 成交（不含 `manual-`、`opening-`）→
  寫入對帳單成交 → 更新 `sync_state`；任一步失敗整筆回滾。

### 成交序號規則

| 來源 | 成交序號 | 說明 |
|---|---|---|
| 凱基 | `交易日-委託書號-市場成交序號`（`TradeDate-OrderNo-MarketNo`） | 每次查詢都回傳當日全部成交，靠序號去重 |
| 台新對帳單 | `交易日-委託書號-F成交編號`（`filled_date-order_no-Ffilled_no`） | 實測不重複 |
| 凱基對帳單 | `交易日-TERMSEQNO-買賣別流水號`（例如 `…-B1`） | 同一委託可能多筆（當沖），依出現順序編流水號；重查順序相同 |
| 台新 | `交易日-委託書號-累計成交股數` | 明細沒有逐筆序號：依委託加總股數與金額，和已記錄的部分相減，差額才是新成交（價格 = 新增金額 ÷ 新增股數）；不論回傳逐筆或彙總都不會重複 |
| 手動 | `manual-` + 隨機碼 | 可從畫面刪除 |
| 期初持股 | `opening-股票代號-序號`；對應投入本金編號 `opening-券商-股票代號-序號` | 可從畫面刪除（連同投入本金） |
| 模擬 | `日期-M001` 等 | 示範用 |

台新重新啟動時，會用資料庫中已記錄的台新成交還原各委託的累計股數與金額，避免重算成新成交。

## 6. 券商欄位對照

### 凱基 KGI SUPER PY（2026-12-07 讀官方文件）

| 用途 | 呼叫 | 使用欄位 |
|---|---|---|
| 登入／登出 | `kgisuperpy.login(person_id, person_pwd, simulation)`、`api.logout()` | — |
| 選帳號（2026-12-07 正式環境實測） | `api.show_account()` → `api.set_Account(帳號)`，之後才有 `api.Account` | `account`、`account_flag`（「證券」）、`broker_id` |
| 今日成交 | `api.Account.ExecReport()` | `StockID`、`Side`（B/S）、`DealQty`、`OrdLot`、`Price`、`TradeDate`、`ReportTime`（HHMMSS）、`OrderNo`、`MarketNo`、`OrdClass` |
| 庫存 | `api.Account.Inventory(FType="D")` | `STOCK`、`RQTY`（今日剩餘股數）、`OTYPE`（0 現股） |
| 對帳單（定稿用，2026-12-07 實測） | `api.Account.BalanceStatement(FType="D", StartDate, EndDate)`（日期 `YYYYMMDD`） | `TradeDate`、`TERMSEQNO`、`Descript`（現股買進／賣出、零股買進／賣出、現買當沖、現賣當沖；「現股當沖」是損益彙總，略過）、`Symbol`、`QTY`（股）、`AMT`、`FEE`、`TAX`、`ordClass`（0 現股）。買進 `NETAMT` = −(AMT+FEE)、賣出 = AMT−FEE−TAX |

- 只處理 `OrdClass = 0`（現股）；其他類別（融資融券、當沖、自營）略過並在畫面提示。
- 未使用但可擴充：`Account.SettleAmt`（交割金額，可用來核對剩餘資金）、`Account.RealizePL`、`Quote.subscribe_tick`（即時報價推送）。

### 台新 taishin_sdk 1.0.2（2026-12-07 讀官方文件並檢查實際安裝的函式簽名）

| 用途 | 呼叫 | 使用欄位 |
|---|---|---|
| 登入 | `TaishinSDK().login(personal_id, pass, cert_path, cert_pass=None)` → 帳號清單 | `account`、`account_type`（`stk`） |
| 今日成交 | `sdk.stock.get_filled_detail(account)` | `order_no`、`symbol`、`buy_sell`（Buy/Sell）、`filled_qty`（股）、`filled_price`、`filled_date` |
| 對帳單（定稿用，2026-12-07 實測） | `sdk.accounting.account_statment(account, from, to)`（日期 `YYYYMMDD`） | `filled_records[]`：`filled_date`、`order_no`、`filled_no`、`symbol`、`buy_sell`（B/S）、`order_type`（0 現股）、`filled_qty`（股）、`filled_amount`、`fee`、`tax`。買進 `net_amount` = −(金額+手續費)、賣出 = 金額−手續費−稅 |
| 庫存 | `sdk.accounting.inventories(account)` | `position_summaries[]`：`symbol`、`symbol_name`、`order_type`（0 現股）、`current_quantity`（股）、`cost`（= `amount` 成交金額 + `fee` 手續費）、`average_filled_price`（2026-12-07 正式環境實測） |

- 新版 SDK 沒有模擬環境；回傳值可能包成 `{is_success, data, message}`，`unwrap()` 兩種都接受。
- 本系統不呼叫 SDK 的 `place_order`、`modify_price`、`modify_volume`、`register_api_auth`。
- 未使用但可擴充：`accounting.account_statment(account, from, to)`（對帳單，含實際手續費、交易稅、成交序號，
  可用來補抓歷史成交與校正估算費用）、`set_on_filled()` + `connect_websocket()`（成交主動回報）、
  `accounting.bank_balance()`（交割戶餘額，可核對剩餘資金）、`init_realtime()`（富果行情）。

## 7. 報價來源：證交所基本市況報導

- 網址：`https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=tse_2330.tw|otc_2330.tw&json=1&delay=0`
- 每檔同時查上市（`tse_`）與上櫃（`otc_`），不存在的那個會回傳空代號而被忽略；每次最多 40 檔。
- 價格優先順序：最新成交價 `z` → 最佳買價 `b` 第一檔 → 昨收 `y`。
- 2026-12-07 實測：2330、6488（上櫃）、0050、00679B 均取得價格；不存在的 9999 被略過。
- 這不是正式 API：太頻繁會被暫時封鎖，所以更新間隔下限是 5 秒；之後也可改用券商推送報價。

## 待實測確認

以下是官方文件沒寫清楚、目前用合理假設處理的地方。**第一次用正式帳號時，請看畫面上方的對帳提示確認**；
不符時只需改表中列出的函式。

| # | 項目 | 目前假設 | 確認方法 | 要改的地方 |
|---|---|---|---|---|
| 1 | 凱基 `DealQty` 單位 | 整股為「張」、零股為「股」 | 買 1 張後對帳：帳本 1000 股＝券商庫存 | `kgi.py` `deal_shares()` |
| 2 | 凱基 `ExecReport` 是逐筆成交還是委託彙總 | 逐筆成交，`MarketNo` 每筆不同 | 一筆委託分兩次成交時，成交紀錄應有兩筆且總股數正確 | `kgi.py` `row_to_trade()` |
| 3 | 凱基 `ExecReport`／`Inventory` 回傳型別 | DataFrame 或 list[dict] 皆可 | **已確認（2026-12-07）**：正式環境回傳 DataFrame，欄位名稱與上表一致 | `kgi.py` `rows_of()` |
| 4 | 凱基 `Inventory` 的 `RQTY` 單位 | 股 | 對帳 | `kgi.py` `holdings_from_inventory()` |
| 5 | 台新 `get_filled_detail` 是逐筆成交還是委託彙總 | 兩者皆可（依委託加總後取差額） | 分批成交時成交紀錄總股數正確 | — |
| 6 | 台新查詢回傳是否包成 `is_success/data` | 兩者皆可 | 連線檢查輸出 | `taishin.py` `unwrap()` |
| 7 | 台新 `buy_sell` 的值 | `Buy`／`Sell`（字串或列舉） | 連線檢查輸出；無法辨識時畫面提示略過 | `taishin.py` `parse_side()` |
| 8 | 台新庫存 `current_quantity` 單位、`order_type` 現股代碼 | 股；`0` 為現股 | **已確認（2026-12-07）**：3 檔持股的成交金額 ≈ 均價 × 股數，單位為股；`order_type` 皆為 0 | `taishin.py` `positions_from_inventories()` |
| 9 | 台新 `filled_date` 格式 | `YYYYMMDD` | 連線檢查輸出 | `taishin.py` `fill_row()` |
| 10 | 台新多帳號時 `account` 欄位格式 | 分公司代碼＋帳號（例：`592v980000`） | `--show-values` 自行查看 | `.env` `TAISHIN_ACCOUNT` |
| 11 | 儀表板開著時，排程的 `sync_once.py` 再登入同一個券商帳號，會不會把儀表板的連線踢掉 | 兩邊可同時登入 | 儀表板開著、過了平日 14:00 後按「立即更新」，看有沒有「查詢成交／庫存失敗」警告 | 若會互踢：2026-12-15 起查詢失敗會自動重新登入再查（`MYMONEY_RELOGIN_ON_ERROR`），被踢掉的一方會在下次同步恢復；仍不理想時再由 `scripts/schedule.ps1` 拿掉其中一個工作 |
| 12 | 證交所、櫃買中心「個股日成交資訊」（歷史收盤價） | 欄位位置與格式如 `quotes/history.py` 說明 | **已確認（2026-12-08）**：上市 2330、2480、0050 與上櫃 6488 取得 12 月收盤價；2480 當天收盤價與收盤後的即時報價相同 | `quotes/history.py` |

## 8. 限制

- 只支援**現股**；融資、融券、現股當沖先賣、複委託不在範圍（凱基會略過並提示；台新請勿用本系統追蹤這些交易）。
- 除權息不會自動處理：現金股利、配股請手動輸入。
- API 成交的手續費與稅是估算值；當沖減半稅率不會自動套用。
- 台新成交時間是「查詢時發現這筆成交的時間」（今日成交明細沒有逐筆成交時間）。
- 兩家都只查「今日成交」：儀表板沒開的那天的成交不會自動補進來，需手動輸入（日後可用台新對帳單補抓）。
- 時間一律是本機時間（台灣時間），沒有時區資訊。
- 證交所公開報價與歷史收盤價都不是正式 API，可能隨時變更格式或限制存取（失敗只會變成警告）。
- 收盤補值是估計值：13:40 以後的盤後零股成交不算進當天；除權息當天的股價下跌在股利入帳前會先反映成下跌。
- 記帳前的走勢與各年度損益以成本計（沒有當時每天的持股市值）：持股未賣出前的漲跌不會反映，賣出那天才一次反映；開始記帳那天起才含未實現損益。歷年明細要自己從銀行交割戶明細與券商已實現損益整理成 CSV。

## 9. 擴充方式

- **新券商**：在 `mymoney/brokers/` 新增一個類別，實作 `name` 與 `fetch_new_trades()`（可選 `fetch_positions()`（含成本，可匯入期初持股）或 `fetch_holdings()`（只有股數，只能對帳）、`close()`），
  在 `brokers/__init__.py` 的 `create_trade_source()` 註冊，並寫對應測試（用假的 SDK 物件，不連真實帳號）。
- **新報價來源**：在 `mymoney/quotes/` 實作 `fetch_quotes()`，在 `quotes/__init__.py` 註冊。
- **改資料表**：在 `storage.py` 的 `_MIGRATIONS` 新增一步，並在 `tests/test_storage.py` 加升級測試。
