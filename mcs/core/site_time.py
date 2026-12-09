"""The site's fixed UTC+09:00 (JST) offset for modules that do not keep their own copy.

cloud_usage_accounting and views/followup_items still define the same fixed
offset, and mcs_queries, summary_schedule and private_previsit keep their own
ZoneInfo copy; most of them feed the extraction or semantic fingerprints, so
moving them would restale stored results."""
from datetime import timedelta, timezone

JST = timezone(timedelta(hours=9))
