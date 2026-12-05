"""Classify durable notification intents into their delivery route."""
INTERACTIVE_KINDS = frozenset({"new_messages", "signal", "daily_digest", "urgent_notice", "patient_history"})
