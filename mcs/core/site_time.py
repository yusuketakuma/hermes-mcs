"""The site's fixed UTC+09:00 (JST) offset, owned in one place."""
from datetime import timedelta, timezone

JST = timezone(timedelta(hours=9))
