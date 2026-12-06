"""CSES: no API, so titles come from the public problem list (app/scraper/cses.py), and solved status is marked by
hand or comes from the member's own browser: app/cses_import.py takes the solved list a member's bookmarklet reads
off their logged-in CSES page and stores it as submissions, which this module turns into Result rows for the items
that name those tasks."""
from __future__ import annotations

import logging
import re
from typing import Optional
from urllib.parse import ParseResult, urlparse

from app.platforms import imported
from app.platforms.base import ParsedLink, Platform
from app.scraper import cses as api

logger = logging.getLogger(__name__)

CSES = "cses"

_TASK_PATH = re.compile(r"^/problemset/(?:task|view)/(\d+)(?:/|$)")


def is_url(url: ParseResult) -> bool:
    host = (url.hostname or "").lower()
    return host == "cses.fi" or host.endswith(".cses.fi")


def _task_link(task_id: str) -> ParsedLink:
    return ParsedLink("cses", "problem", task_id, f"CSES problem {task_id}")


def sync_results_from_import(db, item, users) -> None:
    """Make `item`'s (a CSES task's) results of the members among `users` who imported their CSES progress match
    that import (see app/platforms/imported.py). Members who never imported keep whatever they marked by hand."""
    imported.sync_results(db, item, [u for u in users if u.cses_id], "cses")


class Cses(Platform):
    key = "cses"
    label = "CSES"
    icon = "cses-icon.png"

    def parse_url(self, source: str, url: ParseResult) -> Optional[ParsedLink]:
        m = _TASK_PATH.match(url.path)
        return _task_link(m.group(1)) if m else None

    def parse_form(self, item_type: str, raw: str) -> tuple[Optional[ParsedLink], Optional[str]]:
        if item_type == "contest":
            return None, "CSES has no contests; add its tasks one by one as problems."
        raw = raw.strip()
        if raw.isdigit():
            return _task_link(raw), None
        if re.match(r"^(https?://|www\.|cses\.fi/)", raw, re.I):
            url = urlparse(raw if re.match(r"^https?://", raw, re.I) else "https://" + raw)
            link = self.parse_url(CSES, url) if is_url(url) else None
            if link:
                return link, None
        return None, "Invalid CSES task URL or ID (e.g. 1068 or https://cses.fi/problemset/task/1068)."

    def item_url(self, item) -> str:
        return f"https://cses.fi/problemset/task/{item.external_id}"

    def manual_status(self, item) -> bool:
        return True

    def default_title(self, item) -> str:
        return f"CSES {item.external_id}"

    async def sync_item(self, item, members: list, db) -> None:
        if not item.title:
            try:
                item.title = (await api.task_names()).get(item.external_id)
            except Exception:
                logger.warning("Could not read the CSES task list for %s", item.external_id, exc_info=True)
        sync_results_from_import(db, item, members)

    async def fetch_problem_names(self, keys: list[str]) -> dict[str, str]:
        names = await api.task_names()
        return {k: names[k] for k in keys if k in names}

    def locked_status(self, item, user, solved: bool) -> Optional[str]:
        if not user.cses_id:
            return None
        return ("Solved on CSES (from the last import)" if solved else
                "Not solved on CSES at the last import. Import again to update it.")

    def manual_hint(self, item) -> str:
        return " It doesn't count in the rankings; importing your CSES progress (CSES in the menu) does."

    def submission_problem_url(self, sub) -> str:
        return f"https://cses.fi/problemset/task/{sub.problem_key}"

    def submission_problem_label(self, sub) -> str:
        return sub.problem_name or f"CSES {sub.problem_key}"


PLATFORM = Cses()
