"""Importing a member's pbinfo history, which the app can't fetch itself.

pbinfo has no API, and its pages sit behind a browser check that a server can't pass (and shouldn't try to). But
the public profile page, `pbinfo.ro/profil/<user>/probleme`, carries the account's whole history: one entry per
submission with its date, problem number, problem name and score. So the member's own browser reads that page
(the bookmarklet built from static/pbinfo-export.js) and hands the list to this app, which stores it as
submissions (platform "pbinfo"): the heatmap, the recent list, the boards and the matrix then work as for any judge.
No pbinfo password or cookie reaches the app.

Each import replaces the stored copy whole, since the page always has the full history. pbinfo gives a date but no
time, so a submission is stored at 12:00 UTC of its day (the same calendar day in Romania) and shown without a time.
The dates are real, so unlike a first CSES import nothing is `backfilled`.

Unlike CSES there is no public number to check the list against (the server can't read pbinfo at all), so the
list is taken as sent; a pbinfo account can be linked to only one member.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app import models
from app.platforms import imported

PLATFORM = "pbinfo"
MAX_ROWS = 50_000        # the most prolific pbinfo accounts have under 10,000 submissions
COOLDOWN_SECONDS = 60
FIRST_DAY = date(2008, 1, 1)  # pbinfo didn't exist before this; anything earlier is not a real date
ACCEPTED_SCORE = 100

_HANDLE = re.compile(r"[A-Za-z0-9_.\-]{1,50}")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


class ImportRejected(Exception):
    """The import can't be accepted. `message` is shown to the member as it is."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass(frozen=True)
class Entry:
    day: date
    problem_id: str
    score: Optional[int]  # 0-100, or None where pbinfo has no score (a negative number on the page: -1, -2)


@dataclass(frozen=True)
class ImportResult:
    handle: str
    submissions: int
    solved: int        # distinct problems with a 100-point submission
    new: int           # of those, the ones not stored before the import


def clean_entries(raw, today: date) -> list[Entry]:
    """The list as the bookmarklet sends it: [["YYYY-MM-DD", problem number, score], ...], newest first."""
    if not isinstance(raw, (list, tuple)):
        raise ImportRejected("The list of submissions is missing.")
    if len(raw) > MAX_ROWS:
        raise ImportRejected(f"That list is too long (at most {MAX_ROWS:,} submissions).")
    entries = []
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) != 3:
            raise ImportRejected("A submission in the list isn't in the expected shape.")
        day_text, problem, score = str(row[0]), str(row[1]).strip(), row[2]
        try:
            day = date.fromisoformat(day_text) if _DAY.fullmatch(day_text) else None
        except ValueError:
            day = None
        if day is None or not FIRST_DAY <= day <= today + timedelta(days=1):
            raise ImportRejected(f"'{day_text[:20]}' is not a date pbinfo could show.")
        if not re.fullmatch(r"\d{1,7}", problem) or int(problem) == 0:
            raise ImportRejected(f"'{problem[:20]}' is not a pbinfo problem number.")
        if isinstance(score, bool) or not isinstance(score, int) or not -1000 <= score <= 100:
            raise ImportRejected(f"'{str(score)[:20]}' is not a pbinfo score.")
        entries.append(Entry(day, str(int(problem)), None if score < 0 else score))
    return entries


def clean_names(raw) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v).strip()[:300] for k, v in list(raw.items())[:MAX_ROWS]
            if re.fullmatch(r"\d{1,7}", str(k)) and str(v).strip()}


def _verdict(score: Optional[int]) -> str:
    if score is None:
        return "?"
    return "AC" if score == ACCEPTED_SCORE else "PT"


async def import_history(db: Session, user: models.User, handle, raw_rows, raw_names=None, *,
                         now: Optional[float] = None) -> ImportResult:
    """Replace `user`'s stored pbinfo submissions with `raw_rows`, read off the profile of pbinfo user `handle`.

    Raises ImportRejected without changing anything but the attempt time (which is what the cooldown reads); the
    caller commits either way. On success the caller records the audit event and commits."""
    now = time.time() if now is None else now
    stamp = datetime.utcfromtimestamp(now)  # naive UTC, like every other stored time here

    handle = str(handle or "").strip()
    if not _HANDLE.fullmatch(handle):
        raise ImportRejected("Run the bookmark on your pbinfo profile page (pbinfo.ro/profil/<your name>).")
    entries = clean_entries(raw_rows, datetime.fromtimestamp(now, timezone.utc).date())
    names = clean_names(raw_names)
    taken = (db.query(models.User)
             .filter(models.User.pbinfo_handle.isnot(None), models.User.id != user.id).all())
    if any(u.pbinfo_handle.lower() == handle.lower() for u in taken):
        raise ImportRejected("That pbinfo account is already linked to another member.", 409)

    state = db.query(models.SubmissionSync).filter_by(user_id=user.id, platform=PLATFORM).first()
    if state is None:
        state = models.SubmissionSync(user_id=user.id, platform=PLATFORM, submission_count=0)
        db.add(state)
    if state.last_attempt_at and (stamp - state.last_attempt_at).total_seconds() < COOLDOWN_SECONDS:
        raise ImportRejected("You imported a moment ago. Wait a minute and try again.", 429)
    state.last_attempt_at = stamp
    db.flush()

    same_account = (state.handle or "").lower() == handle.lower()
    before = set()
    if same_account:
        before = {key for (key,) in db.query(models.Submission.problem_key)
                  .filter_by(user_id=user.id, platform=PLATFORM, accepted=True).distinct()}

    db.query(models.Submission).filter_by(user_id=user.id, platform=PLATFORM).delete()
    rows = []
    # The page lists newest first; ids count up from the oldest, so a later submission has a larger id.
    for number, entry in enumerate(reversed(entries), start=1):
        noon = datetime(entry.day.year, entry.day.month, entry.day.day, 12, tzinfo=timezone.utc)
        rows.append({
            "user_id": user.id, "platform": PLATFORM, "submission_id": number, "problem_key": entry.problem_id,
            "problem_name": names.get(entry.problem_id), "verdict": _verdict(entry.score),
            "accepted": entry.score == ACCEPTED_SCORE, "final": True,
            "score": None if entry.score is None else float(entry.score),
            "max_score": None if entry.score is None else float(ACCEPTED_SCORE),
            "submitted_at": int(noon.timestamp()), "backfilled": False,
        })
    if rows:
        db.bulk_insert_mappings(models.Submission, rows)

    solved = {e.problem_id for e in entries if e.score == ACCEPTED_SCORE}
    state.handle = handle
    state.last_synced_at = stamp
    state.full_sync_at = stamp
    state.submission_count = len(entries)
    user.pbinfo_handle = handle
    db.flush()  # the results below read what was just added

    for item in imported.items_of_member(db, user, PLATFORM):  # every pbinfo problem of their groups
        imported.sync_results(db, item, [user], PLATFORM)

    return ImportResult(handle=handle, submissions=len(entries), solved=len(solved),
                        new=len(solved - before) if same_account else len(solved))
