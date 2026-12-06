"""infoarena.ro: problems only (rounds aren't tracked). There is no API, but the public evaluation monitor lists a
user's submissions (app/scraper/infoarena.py), so members with an infoarena handle get their submissions stored like
on any judge and their matrix cells follow them; members without one still mark problems by hand."""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import ParseResult, urlparse

from app import submissions
from app.platforms import imported
from app.platforms.base import KnownState, ParsedLink, Platform, SubmissionData
from app.scraper import infoarena as api

INFOARENA = "infoarena"
FULL_SCORE = 100  # every infoarena problem is scored out of 100

# A problem's page is /problema/<id>, where the id is its short name ("adunare", "bfs", "cmlsc").
_NAME = r"[A-Za-z0-9_-]{1,100}"
_PROBLEM_PATH = re.compile(rf"^/problema/({_NAME})(?:/|$)")
_BARE_NAME = re.compile(rf"^{_NAME}$")


def is_url(url: ParseResult) -> bool:
    host = (url.hostname or "").lower()
    return host == "infoarena.ro" or host.endswith(".infoarena.ro")


def _verdict(job: api.Job) -> tuple[str, bool, bool]:
    """(verdict, accepted, final) for one monitor row. Anything that isn't a finished evaluation or an error is
    still waiting to be judged."""
    status = job.status.lower()
    if status.startswith("evaluare completa"):
        if job.score == FULL_SCORE:
            return "AC", True, True
        return ("PT" if job.score else "WA"), False, True
    if status.startswith("eroare de compilare"):
        return "CE", False, True
    if status.startswith("eroare"):  # "Eroare de sistem", "Eroare în configurarea problemei": the judge's fault
        return "FL", False, True
    return "", False, False


def _convert(job: api.Job) -> SubmissionData:
    verdict, accepted, final = _verdict(job)
    return SubmissionData(
        submission_id=job.job_id, problem_key=job.problem, problem_name=job.problem_name or None,
        submitted_at=job.submitted_at, verdict=verdict, accepted=accepted, final=final,
        score=None if job.score is None else float(job.score), max_score=float(FULL_SCORE),
    )


def _problem_link(name: str) -> ParsedLink:
    name = name.lower()
    return ParsedLink("infoarena", "problem", name, f"infoarena problem {name}")


class Infoarena(Platform):
    key = "infoarena"
    label = "infoarena"
    icon = "infoarena-icon.png"
    handle_attr = "infoarena_handle"
    profile_url = "https://www.infoarena.ro/utilizator/{handle}"
    has_submissions = True

    def parse_url(self, source: str, url: ParseResult) -> Optional[ParsedLink]:
        m = _PROBLEM_PATH.match(url.path)
        return _problem_link(m.group(1)) if m else None

    def parse_form(self, item_type: str, raw: str) -> tuple[Optional[ParsedLink], Optional[str]]:
        if item_type == "contest":
            return None, "infoarena rounds aren't tracked; add its problems one by one as problems."
        raw = raw.strip()
        if _BARE_NAME.match(raw):
            return _problem_link(raw), None
        if re.match(r"^(https?://|www\.|infoarena\.ro/)", raw, re.I):
            url = urlparse(raw if re.match(r"^https?://", raw, re.I) else "https://" + raw)
            link = self.parse_url(INFOARENA, url) if is_url(url) else None
            if link:
                return link, None
        return None, "Invalid infoarena problem URL or name (e.g. adunare or https://www.infoarena.ro/problema/adunare)."

    def item_url(self, item) -> str:
        return f"https://www.infoarena.ro/problema/{item.external_id}"

    def manual_status(self, item) -> bool:
        return True

    def default_title(self, item) -> str:
        return item.external_id

    def locked_status(self, item, user, solved: bool) -> Optional[str]:
        if not user.infoarena_handle:
            return None
        return ("Solved on infoarena (read from their submissions)" if solved else
                "Not solved on infoarena yet (read from their submissions)")

    def manual_hint(self, item) -> str:
        return " Add your infoarena handle to your profile and this follows your submissions on its own."

    def submission_url(self, sub) -> str:
        return f"https://www.infoarena.ro/job_detail/{sub.submission_id}"

    def submission_problem_url(self, sub) -> str:
        return f"https://www.infoarena.ro/problema/{sub.problem_key}"

    def submission_problem_label(self, sub) -> str:
        return sub.problem_name or sub.problem_key

    async def fetch_submissions(self, handle: str, known: KnownState) -> list[SubmissionData]:
        jobs = await api.get_user_jobs(handle, known.stop_id)
        if not jobs and known.stop_id is None and not await api.user_exists(handle):
            raise ValueError(f"infoarena user '{handle}' was not found")
        return [_convert(job) for job in jobs]

    async def sync_item(self, item, members: list, db) -> None:
        # A manual platform's items skip the usual refresh in app/sync.py, so the linked members' stores are
        # refreshed here; then their cells follow their submissions, as for an import.
        linked = [u for u in members if u.infoarena_handle]
        await submissions.refresh_users(db, linked, self)
        imported.sync_results(db, item, [u for u in linked if submissions.is_synced(db, u.id, self.key)], self.key)


PLATFORM = Infoarena()
