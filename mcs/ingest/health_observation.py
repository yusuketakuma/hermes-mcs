"""健康状態の観測が上限で止まったのか、読めなかったのかを固定コードで分類する。"""
import sqlite3


def _observation_failure(exc) -> str:
    """A read stopped by its bound is 'observation_limit'; any other failure is unavailable."""
    limited = str(exc) == "observation_limit" or (
        isinstance(exc, sqlite3.OperationalError) and "interrupt" in str(exc))
    return "observation_limit" if limited else "observation_unavailable"
