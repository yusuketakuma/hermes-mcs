"""Shared fetch_jobs kind constants for lease rows that are not queued work."""

EXTRACT_CLAIM = 'extract_claim'
PATIENT_CONTEXT_SUMMARY_QUALITY_CLAIM = 'patient_context_summary_quality_claim'
LEASE_KINDS = (EXTRACT_CLAIM, PATIENT_CONTEXT_SUMMARY_QUALITY_CLAIM)
# Jobs whose open row itself means source posts or bodies are not yet acquired.
# history_head/reconcile are recurring certification passes: a normal pending
# row is not, by itself, a recorded source gap.
SOURCE_GAP_JOB_KINDS = ("history", "thread", "reply")
