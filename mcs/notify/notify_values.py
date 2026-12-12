"""通知の値検査で共有する小さな判定を提供する。"""
import math
from datetime import datetime

from mcs_queries import JST


def valid_epoch(value) -> bool:
    """Whether value is a finite epoch second within 0 < value < 9999-12-31."""
    return type(value) in (int, float) and math.isfinite(value) and 0 < value < 253402214400


def finite_time(value) -> float | None:
    """A real, finite timestamp as float, else None (bool, NaN, inf and
    integers too large for a double are not timestamps)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def jst_label(value) -> str:
    """``MM-DD HH:MM`` in JST for a valid epoch, else the shared missing-time word."""
    if not valid_epoch(value):
        return "日時未取得"
    return datetime.fromtimestamp(value, JST).strftime("%m-%d %H:%M")
