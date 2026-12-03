"""系統時鐘：所有時間一律以伺服器時間（台灣時間 UTC+8）為準，避免各裝置時間不一致。"""
from __future__ import annotations  # 讓 Python 3.7 也能使用新式型別標註

from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo("Asia/Taipei")
except Exception:  # 系統沒有時區資料時退回固定 UTC+8
    TZ = timezone(timedelta(hours=8), "Asia/Taipei")


def now() -> datetime:
    return datetime.now(TZ)


def now_iso() -> str:
    """精確到毫秒的 ISO 8601 時間字串，例如 2026-12-02T22:01:05.123+08:00"""
    return now().isoformat(timespec="milliseconds")


def display(iso: str | None) -> str:
    """把 ISO 時間轉成好讀的格式：2026-12-02 22:01:05"""
    if not iso:
        return ""
    return datetime.fromisoformat(iso).astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")
