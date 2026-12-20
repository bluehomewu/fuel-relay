"""時間工具。台灣沒有日光節約時間，固定使用 UTC+8，不依賴系統的 tzdata。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

TPE = timezone(timedelta(hours=8), "Asia/Taipei")


def now_tpe() -> datetime:
    return datetime.now(TPE).replace(microsecond=0)


def iso(dt: datetime) -> str:
    """統一的儲存與輸出格式：秒精度、+08:00。

    資料庫裡所有時間字串格式一致，因此可以直接用字串比較排序。
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TPE)
    return dt.astimezone(TPE).replace(microsecond=0).isoformat()


def parse_time(value: str) -> datetime:
    """解析 API 參數：接受 ISO 8601 日期時間或純日期；沒有時區時視為台北時間。"""
    value = value.strip()
    try:
        dt = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"invalid ISO 8601 time: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TPE)
    return dt.astimezone(TPE)


def start_of_day(d: date) -> datetime:
    return datetime.combine(d, time(0, 0), TPE)


def roc_to_date(value: str) -> date:
    """民國年 YYYMMDD（或 YYMMDD）轉西元日期，例如 1151214 → 2026-12-14。"""
    s = value.strip()
    if not s.isdigit() or len(s) not in (6, 7):
        raise ValueError(f"invalid ROC date: {value!r}")
    year = int(s[:-4]) + 1911
    return date(year, int(s[-4:-2]), int(s[-2:]))
