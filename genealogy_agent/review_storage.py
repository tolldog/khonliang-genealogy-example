"""Owner-side review state, stored alongside each proposal's owning table."""

REVIEW_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS review_publications (
        item_id TEXT PRIMARY KEY, locator TEXT NOT NULL, version INTEGER NOT NULL,
        created_at INTEGER NOT NULL, fingerprint TEXT NOT NULL, proposal_version INTEGER NOT NULL,
        owner_status TEXT NOT NULL DEFAULT 'candidate', reopen_version INTEGER
    )""",
    """CREATE TABLE IF NOT EXISTS review_verdicts (
        verdict_id TEXT PRIMARY KEY, item_id TEXT NOT NULL, kind TEXT NOT NULL,
        action TEXT NOT NULL, edited_fields TEXT NOT NULL, note TEXT NOT NULL,
        reviewer TEXT NOT NULL, decided_at INTEGER NOT NULL, applied_at INTEGER NOT NULL,
        result TEXT NOT NULL, previous TEXT NOT NULL,
        reverses TEXT UNIQUE REFERENCES review_verdicts(verdict_id)
    )""",
)

FIT_SCHEMA = """CREATE TABLE IF NOT EXISTS review_fit_proposals (
    task_id INTEGER NOT NULL REFERENCES tasks(id), candidate_key TEXT NOT NULL,
    candidate TEXT NOT NULL, created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'candidate', PRIMARY KEY (task_id, candidate_key)
)"""
