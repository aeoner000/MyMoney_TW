"""排程設定測試：時間檢查、星期位元、讀取結果解析、產生的 PowerShell 指令只含檢查過的值。不實際修改工作排程。"""

import json
from datetime import datetime, time

import pytest

from mymoney.scheduler import (
    apply_script,
    days_from_mask,
    describe,
    make_config,
    parse_status,
    parse_times,
    read_script,
    result_text,
)


def test_parse_times_sorts_dedups_and_accepts_common_separators():
    assert parse_times("14:00, 9:30，14:00 13:45") == (time(9, 30), time(13, 45), time(14, 0))


@pytest.mark.parametrize("bad", ["", "25:00", "14:60", "14", "2pm", "14:00; rm"])
def test_parse_times_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        parse_times(bad)


def test_parse_times_limits_count():
    with pytest.raises(ValueError):
        parse_times(", ".join(f"{h:02d}:00" for h in range(7)))


def test_make_config_requires_time_and_day():
    with pytest.raises(ValueError):
        make_config(True, [], [0])
    with pytest.raises(ValueError):
        make_config(True, [time(14)], [])
    with pytest.raises(ValueError):
        make_config(True, [time(14)], [7])
    cfg = make_config(False, [time(14), time(9, 30)], [4, 0, 0])
    assert cfg.times == (time(9, 30), time(14)) and cfg.weekdays == (0, 4) and not cfg.enabled


def test_weekday_mask_and_description():
    assert days_from_mask(62) == (0, 1, 2, 3, 4)  # 工作排程器的「一到五」
    assert days_from_mask(65) == (5, 6)  # 日=1、六=64
    assert describe(make_config(True, [time(14)], range(5))) == "平日 14:00"
    assert describe(make_config(True, [time(9, 30), time(14)], [0, 2, 4])) == "一、三、五 09:30、14:00"
    assert describe(make_config(True, [time(8)], range(7))) == "每天 08:00"


def test_parse_status_merges_weekly_triggers_and_ignores_never_run_dates():
    raw = json.dumps(
        {
            "State": "Ready",
            "Triggers": [
                {"Class": "MSFT_TaskWeeklyTrigger", "Start": "2026-12-08T14:00:00+08:00", "Days": 62},
                {"Class": "MSFT_TaskWeeklyTrigger", "Start": "2026-12-08T09:30:00+08:00", "Days": 2},
                {"Class": "MSFT_TaskLogonTrigger", "Start": None, "Days": 0},
            ],
            "LastRun": "1999-11-30T00:00:00",
            "LastResult": 267011,
            "NextRun": "2026-12-10T09:30:00",
        }
    )
    s = parse_status(raw)
    assert s.config.enabled and s.config.times == (time(9, 30), time(14)) and s.config.weekdays == (0, 1, 2, 3, 4)
    assert s.last_run is None and result_text(s.last_result) == "尚未執行過"
    assert s.next_run == datetime(2026, 12, 10, 9, 30)
    assert s.other_triggers == 1


def test_parse_status_single_trigger_object_and_disabled_state():
    raw = json.dumps(
        {
            "State": "Disabled",
            "Triggers": {"Class": "MSFT_TaskWeeklyTrigger", "Start": "2026-12-08T13:45:00+08:00", "Days": 32},
            "LastRun": "2026-12-09T14:00:00",
            "LastResult": 1,
            "NextRun": None,
        }
    )
    s = parse_status(raw)
    assert not s.config.enabled and s.config.times == (time(13, 45),) and s.config.weekdays == (4,)
    assert s.last_run == datetime(2026, 12, 9, 14) and result_text(s.last_result) == "失敗（代碼 1）"
    assert s.next_run is None


def test_scripts_only_contain_checked_values():
    cfg = make_config(False, [time(9, 30), time(14, 5)], [0, 4])
    script = apply_script("MyMoney_TW Sync", cfg)
    assert "-DaysOfWeek Monday,Friday" in script
    assert "AddHours(9).AddMinutes(30)" in script and "AddHours(14).AddMinutes(5)" in script
    assert "Disable-ScheduledTask -TaskName 'MyMoney_TW Sync'" in script
    assert "Get-ScheduledTask -TaskName 'MyMoney_TW Sync'" in read_script("MyMoney_TW Sync")
    for bad in ("x'; Remove-Item C:\\", "名稱", ""):
        with pytest.raises(ValueError):
            apply_script(bad, cfg)
