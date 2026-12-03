"""The site's fixed UTC+09:00 (JST) offset for modules that do not keep their own copy.

mcs_queries, cloud_usage_accounting, intervention_schedule, private_previsit and
two patient_context modules still define the same offset; most of them feed the
extraction or semantic fingerprints, so moving them would restale stored results."""
from datetime import timedelta, timezone

JST = timezone(timedelta(hours=9))
