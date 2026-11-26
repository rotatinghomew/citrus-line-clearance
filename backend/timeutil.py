"""时间工具：所有带偏移量的 ISO 8601 时间统一换算为 UTC 后比较。"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from typing import Optional

# 交换样例均为 +08:00；未带偏移量的录入按厂区时间处理。
PLANT_TZ = timezone(timedelta(hours=8))


def parse_ts(value) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PLANT_TZ)
    return dt.astimezone(timezone.utc)


def iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat()


def now_ts() -> datetime:
    return datetime.now(timezone.utc)


def within_closed_window(t: datetime, start: Optional[datetime], end: datetime) -> bool:
    """start <= t <= end（证据沿用时限含边界）。start 为空时不限制下限。"""
    if start is not None and t < start:
        return False
    return t <= end


def in_half_open_interval(t: datetime, start: datetime, end: Optional[datetime]) -> bool:
    """中断区间 [open_from, open_until)；open_until 为空表示持续中。"""
    if t < start:
        return False
    if end is not None and t >= end:
        return False
    return True
