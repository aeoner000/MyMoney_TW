# 交接文件

> 更新日期：2026-12-17｜用途：換人或換 AI 助手接手時，先看這份就知道目前進度、執行環境與踩雷注意事項、Git 狀態與建議下一步。
> 本專案放在 GitHub，這份文件不寫金額、持股、帳號與本機路徑等個人資料；個人環境的細節留在自己電腦。
> 這不是規格。系統規格、計算規則與券商欄位對照以 [README](README.md)、[設計說明](docs/DESIGN.md)、[安裝與使用](docs/SETUP.md) 為準。

## 一、接手先讀什麼
1. [README.md](README.md)：專案目標、畫面功能、目前進度表、快速開始與目錄結構。
2. [AGENTS.md](AGENTS.md)：開發規則與紅線（`CLAUDE.md` 只指向它）。
3. [docs/DESIGN.md](docs/DESIGN.md)：分層架構、核心規則、本金與手續費計算、SQLite 資料表（v6）、成交序號與「待實測確認」清單。
4. [docs/SETUP.md](docs/SETUP.md)：環境安裝、`.env` 設定、台新／凱基憑證與連線設定、每日使用與排程。

## 二、目前進度與狀態（2026-12-09）
- **核心定位**：只讀不下單的台股帳務與本金即時儀表板（Streamlit + SQLite）。金額一律使用 `Decimal`，快照不使用未來資料，券商只呼叫登入、查成交、查庫存、查對帳單、取報價與登出。
- **測試與品質檢查**：`pytest -q` 171 項測試（2026-12-17）全數通過，`ruff check .` 與 `ruff format --check .` 皆通過。
- **已完成項目**：
  - **帳本與手續費計算（Implemented）**：先進先出（2026-12-17 起，與券商 App 一致；之前為平均成本法）、已實現／未實現損益、持股買進價與成本價、現金股利、`as_of` 時間截斷；支援日扣／月退手續費折讓、最低手續費（整股 20 元／零股 1 元）、ETF／債券 ETF／手動當沖稅率；支援開始記帳前已付但隔月才退的 `prestart_fees` 計算。
  - **SQLite 儲存（Implemented）**：目前 schema 版本為 `v6`（`trades`、`cash_flows`、`equity_history`（含來源 `live`／`close_est`）、`sync_state`、`prestart_fees`、`history_events`、`app_state`），以 `(broker, trade_id)` 防止重複記帳，支援 `daily_equity` 與依年度篩選 `equity_years`。
  - **報價來源（2026-12-16 改成台新優先）**：2026-12-16 手機畫面出現「報價更新失敗：The read operation timed out」，實測證交所報價網站盤中回應 0～20 秒（程式上限 10 秒）。改成 `MYMONEY_QUOTES=taishin`：借用登入中的台新連線查即時報價，查不到的改用證交所；兩邊都改成**最佳買價優先**（使用者確認）。盤中正式帳號實測 3 檔約 0.15 秒、價格與證交所買價一致（Implemented，儀表板長時間運作待觀察）。凱基報價的權證是前一天資料，不採用。細節見 [設計說明第 7 節](docs/DESIGN.md#7-報價來源)。
  - **台新 `taishin_sdk 1.0.2`（Implemented）**：2026-12-07 正式環境登入、查今日成交、查庫存、對帳單回補（近 60 天成交，序號不重複）及期初持股自動匯入（於資料庫複本實測，對帳差異歸零）。
  - **凱基 `kgisuperpy 2.1.4`（Implemented）**：2026-12-07 正式環境登入（CA 憑證驗證通過）、`set_Account` 選取證券帳號、查今日成交、查庫存、對帳單回補（近 60 天成交）；期初持股匯入尚未實作。
  - **Streamlit 儀表板與 CLI（Implemented）**：一頁式深色畫面（視窗高 560 以上不捲動，各區塊依視窗高度伸縮、內容多時在區塊內捲動）：主數字列（總價值、今日損益、總損益、剩餘資金、持股市值與持股投入成本、本金）、總價值走勢（1M／3M／今年／全部／自訂）、持股、損益卡（各年度／各月份／報酬拆解）、近期成交與本金、帳戶與對帳（「排程」按鈕可改每日同步的星期與時間）；寬度 640 以下改成手機一頁式（上方固定總價值、今日損益、總損益，底部分頁切換總覽／走勢／持股／損益／紀錄）；提供 `scripts/check_connection.py`（預設遮蔽個資）、`scripts/sync_once.py`（適合排程）與 `scripts/import_history.py`（記帳前歷年明細）。
  - **背景同步（Implemented，2026-12-14）**：原本要等券商與報價查完才畫下方內容（實測第一次至少 85 秒，期間整頁空白）；改成先用資料庫畫出來、同步在背景跑、完成後自動更新（`Tracker.start_sync()`／`view()`，見 [設計說明](docs/DESIGN.md)）。查 `mis.twse.com.tw` 網址偶爾要 11 秒，2026-12-16 查出主因是電腦的 DNS 設定（見第三節）。
  - **收盤補值（Implemented，2026-12-08）**：沒開程式、或只在盤中開過的交易日，同步時用證交所／櫃買中心「個股日成交資訊」的收盤價補一筆 13:30 的估計值（`quotes/history.py`，實測上市、上櫃皆可取價）；處理進度記在 `app_state`。
  - **Windows 工作排程（2026-12-08 實際建立並觸發成功）**：`scripts/schedule.ps1` 建立 `MyMoney_TW Sync`（平日 14:00 跑 `sync_once.py`，錯過就開機後補跑，摘要在 `log/sync_once.log`）與 `MyMoney_TW Dashboard`（登入時背景啟動儀表板，固定 8501 埠）；透過 `scripts/run_hidden.vbs` 不跳出視窗。已手動觸發兩者成功；`-StopDashboard` 可關掉背景儀表板。2026-12-09 起同步時間可在儀表板「排程」修改（`mymoney/scheduler.py`，只改觸發時間與啟用狀態），重跑 `schedule.ps1` 會保留已設定的時間。
  - **記帳前歷年明細（Implemented，2026-12-08 實際匯入成功）**：由銀行交割戶明細與券商已實現損益整理成 CSV（放 `data/`，不進 Git），用 `scripts/import_history.py` 匯入；匯入前會自動備份資料庫到 `data/mymoney-before-history-*.db`，升級資料表前的備份在 `data/mymoney-before-v6-*.db`。記帳前走勢以成本計。
  - **公開前整理（2026-12-17）**：README 加「使用限制」與「需要自己準備的檔案」，SETUP 第 2 節寫明先放台新 wheel 再 `uv sync`；文件中的金額、筆數、持股代號、本機路徑與網路環境改成一般說法。Git 歷史中的舊版文件仍保有這些內容，要完全乾淨須另開新倉庫。

## 三、執行環境與注意事項
- **系統與套件**：Windows 10+、Python 3.12+、uv 管理 `.venv` 與 `uv.lock`；正式 SQLite 資料在 `data/mymoney.db`（不進 Git）。
- **券商帳密（2026-12-13）**：兩家帳密相同時可共用 Windows 認證管理員的一筆一般認證，由 `.env` 的 `MYMONEY_CREDENTIAL` 指定（[安裝與使用第 5 節](docs/SETUP.md#5-建立券商連線)）；2026-12-13 用此方式登入兩家正式環境並查詢成功。
- **台新 `taishin_sdk 1.0.2`**：
  - 無模擬環境，登入即正式帳號。
  - 安裝檔（wheel）放在 `vendor/`、憑證 `.pfx` 放在 `secrets/`，兩者皆不進 Git；換電腦時須先放回 `vendor/` 再執行 `uv sync`。
- **凱基 `kgisuperpy 2.1.4`**：
  - Windows 上直接讀取系統憑證區安裝的凱基 CA 憑證與 64 位元 ATL 憑證元件，不需在 `.env` 填 `.pfx`；憑證有到期日，到期前要展延。
  - 若正式環境登入在 `[Login2][CheckCAInfo]` 發生 `access violation`，通常是 `careg.bat` 註冊了舊版（2.5.12）元件所致；以系統管理員身分執行 `regsvr32 "C:\Program Files\Common Files\KGICGCAPIATL2x64.dll"` 即可修復（見 [docs/SETUP.md](docs/SETUP.md) 第 5.2 節）。
  - 測試主機 `itradetest.kgi.com.tw` 夜間常不開放（錯誤碼 `12029`），檢查連線可直接測正式環境（程式只查詢不下單）。
- **DNS 每次多等約 7 秒（2026-12-16 發現）**：VPN 軟體的虛擬網路卡優先順序最高、又設了只服務內部網路的 DNS 時，Windows 被拒後才改問下一個 DNS，所有連網程式在網址位址快取過期時都會卡 7～11 秒（證交所報價、台新報價都受影響）。修法：把那張網路卡的 DNS 拿掉或改成公開 DNS，要系統管理員權限；用 `Resolve-DnsName mis.twse.com.tw -DnsOnly -QuickTimeout` 量（正常 1 秒內）。
- **台新報價與 `fugle_marketdata` 版本**：taishin_sdk 1.0.2 的 `marketdata.rest_client.stock` 和裝好的新版 `fugle_marketdata` 不相容，程式改成自己查富果網址（見 `brokers/taishin.py` 開頭說明）；之後升級 taishin_sdk 時要重測報價。
- **改了程式要重啟背景儀表板**：儀表板用 `st.cache_resource` 快取 `Tracker`，只重新整理網頁會沿用舊程式；在工作排程器對 `MyMoney_TW Dashboard` 先結束、關掉佔用 8501 的 python，再按「執行」。
- **畫面驗證方式**：用 `uv run --no-project --with playwright python -I 腳本` 搭配 `channel="msedge"`（用本機 Edge，不另外下載瀏覽器），另開一份模擬資料的儀表板（`MYMONEY_BROKERS=mock`、`MYMONEY_QUOTES=mock`、暫存資料庫、8502 埠）截圖；Edge 命令列 `--screenshot` 在窄寬度時視窗最小寬度不對，不準。
- **手機連線**：透過 Tailscale 連回的步驟見 [安裝與使用 7.3](docs/SETUP.md#73-用手機看tailscale)；實體手機連線還沒實測。
- **本機不進 Git 的項目**：`.env`、`secrets/`、`vendor/`、`data/`、`*.db`、`log/`、`*.log`、`*.log.*`、`errMsg.ini`、`.vscode/`。

## 四、Git 狀態
- **倉庫與分支**：GitHub 私人倉庫 `MyMoney_TW`（帳號 `aeoner000`）；`feat/broker-sync-and-backfill` 已合併進 `main`。2026-12-09 的工作（各月份損益、自訂區間、本金與持股投入成本分開、手機一頁式排版、排程設定）已於 2026-12-09 由分支 `feat/monthly-pnl-mobile-layout` 合併進 `main` 並推到 GitHub。2026-12-17 的先進先出、持股買進價與公開前文件整理在分支 `fix/background-sync` 提交後合併進 `main`。
- **提交紅線**：絕不提交 `.env`、`secrets/`、`vendor/`、`data/`、`log/`、`*.log*`、`errMsg.ini` 或 `.vscode/`，也不在文件與輸出中寫入身分證字號、密碼、券商帳號或個人信箱。

## 五、待實測確認與限制
完整待確認欄位表見 [docs/DESIGN.md「待實測確認」](docs/DESIGN.md#待實測確認)。目前主要未實測項目：
- **盤中即時成交欄位**：`kgisuperpy` `ExecReport` 與 `taishin_sdk` `get_filled_detail` 的部分欄位假設（清單第 #1、#2、#4、#5、#6、#7、#9、#10 項）待下一筆真實盤中成交確認。
- **跨日對帳單定稿**：目前僅以近 60 天對帳單在資料庫複本驗證 `sync_once.py`，尚未歷經真實跨日補抓與定稿。
- **凱基期初持股匯入**：因凱基帳戶目前無庫存，`kgi.py` 尚未實作含成本的 `fetch_positions()`。
- **配股（股票股利）**：目前畫面無手動輸入管道，收到配股時上方會提示帳本與券商庫存不一致。
- **儀表板與排程同步同時登入券商**（待實測第 11 項）：儀表板開著時 14:00 排程會再登入一次，是否會把儀表板的連線踢掉還沒確認。
- **登入過期（2026-12-15 發生）**：儀表板 12-14 11:47 啟動後只登入一次，隔天 13:00 台新成交、庫存、對帳單都回 `EOF while parsing`，凱基對帳單回「沒有回傳資料」；同時間 14:00 排程同步（重新登入）全部正常。原因是登入失效（過期，或被 14:00 排程擠掉，第 11 項仍未分辨）。已加 `MYMONEY_RELOGIN_HOURS`（預設 6）與 `MYMONEY_RELOGIN_ON_ERROR`（預設 true）：登入過久或查詢失敗就重新登入再查。真實券商只在資料庫複本實測過「同一個程式裡強制重新登入兩家」成功（約 30 秒，之後查詢無警告）；「真的過期後自動恢復」要等下次發生才看得到。

## 六、建議的下一步
1. 在下一筆真實交易日成交發生時，透過對帳提示與 `scripts/check_connection.py` 核對 [docs/DESIGN.md「待實測確認」](docs/DESIGN.md#待實測確認) 的剩餘欄位，並觀察真實跨日對帳單定稿是否正常。
2. 平日 14:00 排程跑過後看 `log/sync_once.log`，並在儀表板開著時按「立即更新」確認沒有被踢線（待實測第 11 項）；留意凱基 CA 憑證到期前完成展延。
3. 手機一頁式排版（底部分頁）已完成（2026-12-09 用 Edge 在 360×640、390×664 逐一切換分頁截圖確認）；Tailscale 與防火牆規則要使用者自己安裝設定（[安裝與使用 7.3](docs/SETUP.md#73-用手機看tailscale)），尚未在實體手機實測，iPhone Safari 網址列伸縮時的高度也待確認。
4. 排程設定只用暫時的測試工作實測過修改、停用與重建保留；使用者第一次在畫面上改正式工作後，確認下次執行時間與 `log/sync_once.log` 正常。儀表板自動更新間隔（`MYMONEY_SYNC_SECONDS`）目前只能改 `.env`。
5. 後續可依序擴充：配股輸入介面、凱基庫存期初匯入（待有持股或確認欄位後）、成交主動回報、交割戶餘額核對、券商已實現損益對帳；記帳前走勢若要改用市值，需要當時持股與歷史收盤價。歷年明細 CSV 若有缺漏的日期，補齊後重新匯入一次即可（匯入會先撤銷舊的再套用）。
