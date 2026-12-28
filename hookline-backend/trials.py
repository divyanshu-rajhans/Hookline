"""Persist anonymous job limits on the laptop running Hookline."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from fastapi import HTTPException

TRIAL_DB = Path(__file__).with_name(".hookline-trials.sqlite3")
TRIALS_PER_BROWSER = 2
TRIALS_PER_DAY = 6


@contextmanager
def free_job_trial(visitor: UUID):
    """Reserve one trial, rolling it back if the job cannot be queued."""
    today = datetime.now(timezone.utc).date().isoformat()
    try:
        with closing(sqlite3.connect(TRIAL_DB, timeout=5)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS trials (visitor TEXT NOT NULL, day TEXT NOT NULL)")
            db.execute("BEGIN IMMEDIATE")
            used = db.execute("SELECT COUNT(*) FROM trials WHERE visitor = ?", (visitor.hex,)).fetchone()[0]
            if used >= TRIALS_PER_BROWSER:
                raise HTTPException(403, "You’ve used both free jobs. Enter the job password to continue.")
            today_used = db.execute("SELECT COUNT(*) FROM trials WHERE day = ?", (today,)).fetchone()[0]
            if today_used >= TRIALS_PER_DAY:
                raise HTTPException(403, "Today’s free jobs have been used. Enter the job password to continue.")
            db.execute("INSERT INTO trials (visitor, day) VALUES (?, ?)", (visitor.hex, today))
            yield
    except sqlite3.Error as exc:
        raise HTTPException(503, "Free jobs are temporarily unavailable. Please try again.") from exc
