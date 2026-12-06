"""Shared SQL literal lists used by schema migrations."""

ACTIONS = (
    "'read','local_execute','commit','fork','push','create_pr','comment',"
    "'rerun_ci','merge','force_push','delete','deliver'"
)
STAGES = (
    "'discovered','triaged','investigating','planning','implementing',"
    "'reviewing','verifying','publishing','follow_up','archived'"
)
EXECUTION_STATUSES = (
    "'idle','queued','running','paused','blocked','waiting','failed',"
    "'completed','cancelled'"
)
CHECK_STATUSES = (
    "'not_run','running','passed','failed','blocked','stale','not_applicable'"
)
