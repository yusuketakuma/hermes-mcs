"""通知の値検査で共有する小さな判定を提供する。"""
import math


def valid_epoch(value) -> bool:
    """Whether value is a finite epoch second within 0 < value < 9999-12-31."""
    return type(value) in (int, float) and math.isfinite(value) and 0 < value < 253402214400
