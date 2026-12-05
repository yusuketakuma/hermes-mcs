"""Classify durable notification intents into their delivery route."""
# kinds delivered as one card-less ``op=notice`` render (no card row, manifest, tokens or thread)
NOTICE_KINDS = frozenset({"daily_digest", "periodic_summary"})
INTERACTIVE_KINDS = frozenset({"new_messages", "signal", "urgent_notice", "patient_history"}) | NOTICE_KINDS
