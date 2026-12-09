# 設定（或移除）MyMoney_TW 的 Windows 工作排程，只影響目前登入的使用者，不需要系統管理員權限。
#   powershell -ExecutionPolicy Bypass -File scripts\schedule.ps1           # 建立或更新
#   powershell -ExecutionPolicy Bypass -File scripts\schedule.ps1 -Remove   # 移除（也會關掉背景的儀表板）
#   powershell -ExecutionPolicy Bypass -File scripts\schedule.ps1 -StopDashboard   # 只關掉背景的儀表板
# 建立兩個工作（都在登入時以你的身分執行，不跳出黑色視窗）：
#   MyMoney_TW Sync       平日 14:00 跑 scripts\sync_once.py（只讀，不下單）；錯過時間（沒開機）就在開機後補跑
#                         時間可在儀表板「帳戶與對帳 → 排程」修改；重跑本檔會保留已設定的時間與啟用狀態
#   MyMoney_TW Dashboard  登入 Windows 時在背景啟動儀表板，瀏覽器開 http://localhost:8501
param([switch]$Remove, [switch]$StopDashboard)
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$vbs = Join-Path $PSScriptRoot 'run_hidden.vbs'
$syncName = 'MyMoney_TW Sync'
$dashName = 'MyMoney_TW Dashboard'

function Stop-Dashboard {
    # 結束排程工作只會關掉啟動器，實際的儀表板（python.exe）要另外關。
    # 只找排程啟動的那一組（命令列含 run_hidden.vbs dashboard 或 dashboard\app.py --server.headless），不動你自己開的儀表板。
    Stop-ScheduledTask -TaskName $dashName -ErrorAction SilentlyContinue
    $mine = Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -and ($_.CommandLine -like '*run_hidden.vbs*dashboard*' -or
            $_.CommandLine -like '*streamlit run dashboard\app.py --server.headless true*')
    }
    if (-not $mine) { '背景沒有排程啟動的儀表板'; return }
    foreach ($p in $mine) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
    '已關掉背景的儀表板'
}

if ($StopDashboard) { Stop-Dashboard; return }
if ($Remove) {
    Stop-Dashboard
    foreach ($name in @($syncName, $dashName)) {
        try { Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction Stop; "已移除：$name" } catch { "沒有這個工作：$name" }
    }
    return
}

if (-not (Test-Path (Join-Path $root '.venv\Scripts\python.exe'))) {
    throw '找不到 .venv，請先在專案資料夾執行 uv sync'
}
$user = "$env:USERDOMAIN\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

$syncAction = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "//B //Nologo `"$vbs`" sync" -WorkingDirectory $root
# 已經有同步工作時保留原本的時間與啟用狀態（在儀表板「排程」改過的設定不會被蓋回 14:00）
$oldSync = Get-ScheduledTask -TaskName $syncName -ErrorAction SilentlyContinue
if ($oldSync -and $oldSync.Triggers) {
    $syncTrigger = $oldSync.Triggers
    $syncWhen = '保留原本的時間'
} else {
    $syncTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday -At '14:00'
    $syncWhen = '平日 14:00'
}
$syncSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $syncName -Action $syncAction -Trigger $syncTrigger -Settings $syncSettings `
    -Principal $principal -Description 'MyMoney_TW: scheduled read-only sync (scripts\sync_once.py)' -Force | Out-Null
if ($oldSync -and $oldSync.State -eq 'Disabled') { Disable-ScheduledTask -TaskName $syncName | Out-Null; $syncWhen += '，維持停用' }
"已建立：$syncName（$syncWhen；錯過時開機後補跑；摘要記在 log\sync_once.log；時間可在儀表板「排程」修改）"

$dashAction = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "//B //Nologo `"$vbs`" dashboard" -WorkingDirectory $root
$dashTrigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$dashSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $dashName -Action $dashAction -Trigger $dashTrigger -Settings $dashSettings `
    -Principal $principal -Description 'MyMoney_TW: start dashboard at logon (http://localhost:8501)' -Force | Out-Null
"已建立：$dashName（登入時在背景啟動，瀏覽器開 http://localhost:8501）"
