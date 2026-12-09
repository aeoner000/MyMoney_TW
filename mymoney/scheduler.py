"""每日自動同步的排程設定：讀取與修改 Windows 工作排程器裡的同步工作（只改觸發時間與啟用狀態）。

工作本身由 scripts/schedule.ps1 建立（執行內容、權限、錯過補跑等設定都在那裡）；這裡不新建、不刪除工作。
只有 Windows 能用；其他系統回報「不支援」。傳給 PowerShell 的只有檢查過的時間與固定的星期名稱，不夾帶任何使用者文字。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, time

SYNC_TASK = "MyMoney_TW Sync"  # 和 scripts/schedule.ps1 的工作名稱一致

# 工作排程器的星期位元：日=1、一=2、二=4 … 六=64；這裡的星期用 Python 慣例 0=一 … 6=日
_DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_DAY_BITS = (2, 4, 8, 16, 32, 64, 1)
WEEKDAY_LABELS = ("一", "二", "三", "四", "五", "六", "日")
MAX_TIMES = 6
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class SchedulerError(RuntimeError):
    """讀取或修改排程失敗（找不到工作、PowerShell 錯誤、不支援的系統）。"""


@dataclass(frozen=True, slots=True)
class ScheduleConfig:
    enabled: bool
    times: tuple[time, ...]  # 由早到晚、不重複
    weekdays: tuple[int, ...]  # 0=一 … 6=日，由小到大、不重複


@dataclass(frozen=True, slots=True)
class ScheduleStatus:
    config: ScheduleConfig
    last_run: datetime | None  # 從沒跑過時是 None
    last_result: int | None  # 0＝成功；其他是工作排程器的結束代碼
    next_run: datetime | None
    other_triggers: int  # 非「每週」類型的觸發程序數（這裡看不懂，存檔時會被換掉）


def parse_times(text: str) -> tuple[time, ...]:
    """「14:00, 9:30」→ 由早到晚的時間；格式不對時丟 ValueError（訊息給使用者看）。"""
    parts = [p.strip() for p in re.split(r"[,，、\s]+", text) if p.strip()]
    if not parts:
        raise ValueError("至少要填一個時間，例如 14:00")
    out: set[time] = set()
    for p in parts:
        m = _TIME_RE.match(p)
        if not m:
            raise ValueError(f"時間格式不對：{p}（請用 24 小時制，例如 09:30、14:00）")
        out.add(time(int(m.group(1)), int(m.group(2))))
    if len(out) > MAX_TIMES:
        raise ValueError(f"最多 {MAX_TIMES} 個時間")
    return tuple(sorted(out))


def make_config(enabled: bool, times: Iterable[time], weekdays: Iterable[int]) -> ScheduleConfig:
    t = tuple(sorted(set(times)))
    d = tuple(sorted(set(weekdays)))
    if not t:
        raise ValueError("至少要有一個時間")
    if not d:
        raise ValueError("至少要選一天")
    if any(x not in range(7) for x in d):
        raise ValueError("星期只能是 0（一）到 6（日）")
    return ScheduleConfig(enabled, t, d)


def days_from_mask(mask: int) -> tuple[int, ...]:
    return tuple(i for i, bit in enumerate(_DAY_BITS) if mask & bit)


def describe(config: ScheduleConfig) -> str:
    """給畫面顯示：例「平日 14:00」「一、三、五 09:30、14:00」。"""
    days = "".join(WEEKDAY_LABELS[d] for d in config.weekdays)
    named = {"一二三四五": "平日", "六日": "週末", "一二三四五六日": "每天"}.get(days)
    day_text = named or "、".join(WEEKDAY_LABELS[d] for d in config.weekdays)
    return f"{day_text} {'、'.join(f'{t:%H:%M}' for t in config.times)}"


# 工作排程器常見結束代碼（十進位）；其他非 0 代碼視為失敗
_RESULT_TEXT = {0: "成功", 267008: "待命中", 267009: "執行中", 267011: "尚未執行過", 267014: "被手動結束"}


def result_text(code: int | None) -> str:
    if code is None:
        return "—"
    return _RESULT_TEXT.get(code, f"失敗（代碼 {code}）")


def parse_status(raw: str) -> ScheduleStatus:
    """解析 _READ_SCRIPT 輸出的 JSON。每週觸發程序合併成一組設定（星期取聯集、時間取全部）。"""
    data = json.loads(raw)
    triggers = data.get("Triggers") or []
    if isinstance(triggers, dict):  # PowerShell 只有一筆時不包成陣列
        triggers = [triggers]
    times: set[time] = set()
    days: set[int] = set()
    other = 0
    for t in triggers:
        m = re.search(r"T(\d{2}):(\d{2})", str(t.get("Start") or ""))
        if t.get("Class") != "MSFT_TaskWeeklyTrigger" or not m:
            other += 1
            continue
        times.add(time(int(m.group(1)), int(m.group(2))))
        days.update(days_from_mask(int(t.get("Days") or 0)))
    config = ScheduleConfig(
        enabled=str(data.get("State")) != "Disabled",
        times=tuple(sorted(times)),
        weekdays=tuple(sorted(days)),
    )
    result = data.get("LastResult")
    return ScheduleStatus(
        config=config,
        last_run=_run_time(data.get("LastRun")),
        last_result=None if result is None else int(result),
        next_run=_run_time(data.get("NextRun")),
        other_triggers=other,
    )


def _run_time(v: object) -> datetime | None:
    """工作排程器用 1999-11-30 表示「從沒跑過／沒有下次」。"""
    if not v:
        return None
    at = datetime.fromisoformat(str(v))
    return None if at.year < 2000 else at


def apply_script(task: str, config: ScheduleConfig) -> str:
    """改觸發時間與啟用狀態的 PowerShell 指令；只放檢查過的時間與固定的星期名稱。"""
    _check_task_name(task)
    days = ",".join(_DAY_NAMES[d] for d in config.weekdays)
    # 用今天日期加時與分組出時間，避免字串轉換時帶進現在的秒數
    triggers = ", ".join(
        f"(New-ScheduledTaskTrigger -Weekly -DaysOfWeek {days} "
        f"-At ([datetime]::Today.AddHours({t.hour}).AddMinutes({t.minute})))"
        for t in config.times
    )
    toggle = "Enable-ScheduledTask" if config.enabled else "Disable-ScheduledTask"
    return (
        "$ErrorActionPreference = 'Stop'; "
        f"Set-ScheduledTask -TaskName '{task}' -Trigger @({triggers}) | Out-Null; "
        f"{toggle} -TaskName '{task}' | Out-Null"
    )


def read_script(task: str) -> str:
    _check_task_name(task)
    return (
        "$ErrorActionPreference = 'Stop'; "
        f"$t = Get-ScheduledTask -TaskName '{task}'; $i = $t | Get-ScheduledTaskInfo; "
        '[pscustomobject]@{ State = "$($t.State)"; '
        "Triggers = @($t.Triggers | ForEach-Object { [pscustomobject]@{ "
        "Class = $_.CimClass.CimClassName; Start = $_.StartBoundary; Days = [int]$_.DaysOfWeek } }); "
        "LastRun = $i.LastRunTime.ToString('yyyy-MM-ddTHH:mm:ss'); LastResult = $i.LastTaskResult; "
        "NextRun = $(if ($i.NextRunTime) { $i.NextRunTime.ToString('yyyy-MM-ddTHH:mm:ss') } else { $null }) "
        "} | ConvertTo-Json -Depth 4 -Compress"
    )


def _check_task_name(task: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_ .-]{1,64}", task):
        raise ValueError(f"工作名稱不合法：{task!r}")


class WindowsTaskScheduler:
    """讀寫一個已存在的排程工作；task 預設是每日同步工作。"""

    def __init__(self, task: str = SYNC_TASK, timeout: float = 30) -> None:
        _check_task_name(task)
        self.task = task
        self.timeout = timeout

    @staticmethod
    def supported() -> bool:
        return sys.platform == "win32"

    def status(self) -> ScheduleStatus:
        return parse_status(self._run(read_script(self.task)))

    def apply(self, config: ScheduleConfig) -> ScheduleStatus:
        self._run(apply_script(self.task, config))
        return self.status()

    def _run(self, script: str) -> str:
        if not self.supported():
            raise SchedulerError("排程設定只支援 Windows 工作排程器")
        try:
            # script 只由 read_script／apply_script 產生：工作名稱、時間、星期都先檢查過，不含使用者輸入的原文
            proc = subprocess.run(  # noqa: S603
                [_powershell(), "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                timeout=self.timeout,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # 背景執行時不跳出黑色視窗
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise SchedulerError(f"無法執行 PowerShell：{e}") from e
        out = _decode(proc.stdout)
        if proc.returncode != 0:
            err = _decode(proc.stderr)
            if "No MSFT_ScheduledTask objects found" in err or "找不到" in err:
                raise SchedulerError(
                    f"找不到排程工作「{self.task}」：請先執行 scripts\\schedule.ps1 建立（見 docs/SETUP.md 7.2）"
                )
            first = next((ln.strip() for ln in err.splitlines() if ln.strip()), "未知錯誤")
            raise SchedulerError(f"排程設定失敗：{first[:200]}")
        return out


def _powershell() -> str:
    """Windows PowerShell 5.1 的完整路徑，不依賴 PATH。"""
    root = os.environ.get("SystemRoot", r"C:\Windows")
    return os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def _decode(b: bytes) -> str:
    """Windows PowerShell 5.1 輸出用系統字碼頁（繁中是 cp950）；先試 UTF-8。"""
    for enc in ("utf-8", "cp950", "mbcs"):
        try:
            return b.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return b.decode("utf-8", errors="replace")
