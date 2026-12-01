"""レート制限応答のヘッダー値を、上限つきの待ち秒数へ変換する共通処理。"""
from __future__ import annotations

import math


def wait_seconds(raw, *, missing: float, cap: float, nonpositive: float) -> float:
    """Seconds to wait from one rate-limit header value (``Retry-After``,
    ``ratelimit-reset``). An absent or unparsable value waits ``missing``;
    a non-finite or over-``cap`` value waits ``cap``; zero or a negative
    value waits ``nonpositive`` — each transport keeps its own policy."""
    try:
        wait = float(raw)
    except (TypeError, ValueError):
        wait = missing
    if not math.isfinite(wait) or wait > cap:
        return cap
    return wait if wait > 0 else nonpositive
