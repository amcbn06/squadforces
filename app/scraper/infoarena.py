"""infoarena scraper: a user's submissions from the public evaluation monitor (infoarena.ro/monitor?user=...).

infoarena has no API, but the monitor lists every submission with its id, problem, time and score, filtered by user
and paged, and asking for `only_table=1` returns just the table. Times are Romanian local time with Romanian month
names ("6 dec 26 16:56:28"). Pages are fetched one after another with a pause, since this is someone's website.
"""
from __future__ import annotations

import asyncio
import html
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

import httpx

BASE = "https://www.infoarena.ro"
HEADERS = {"User-Agent": "Squadforces/1.0"}
PAGE_SIZE = 250        # the most the monitor shows at once
PAGE_PAUSE = 0.5       # seconds between pages of one history

# The monitor mixes Romanian and English abbreviations (seen: "ian", "nov", "dec"), so both are accepted.
MONTHS = {"ian": 1, "jan": 1, "feb": 2, "mar": 3, "apr": 4, "mai": 5, "may": 5, "iun": 6, "jun": 6,
          "iul": 7, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "noi": 11, "nov": 11, "dec": 12}


@dataclass(frozen=True)
class Job:
    """One row of the monitor."""
    job_id: int
    problem: str            # the problem's short name, lower case ("ctc"), as in /problema/<name>
    problem_name: str
    submitted_at: int       # unix seconds
    status: str             # the text of the status column
    score: Optional[int]    # points, once evaluated


_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
_JOB = re.compile(r'href="/job_detail/(\d+)"')
_PROBLEM = re.compile(r'<a href="/problema/([^"/?#]+)"[^>]*>(.*?)</a>', re.S)
_WHEN = re.compile(r"<td[^>]*>\s*(\d{1,2}) ([a-z]{3}) (\d{2}) (\d{2}):(\d{2}):(\d{2})\s*</td>")
_STATUS = re.compile(r'<span class="job-status-[a-z-]+">(.*?)</span>', re.S)
_POINTS = re.compile(r"(-?\d+) puncte")
_TOTAL = re.compile(r"\((\d+) rezultate\)")


def _last_sunday(year: int, month: int) -> int:
    last = datetime(year, month + 1, 1) - timedelta(days=1) if month < 12 else datetime(year, 12, 31)
    return last.day - (last.weekday() + 1) % 7


def romanian_time_to_epoch(year: int, month: int, day: int, hour: int, minute: int, second: int) -> int:
    """Romania is UTC+2, and UTC+3 in summer (EU rule: from 01:00 UTC on the last Sunday of March to 01:00 UTC on
    the last Sunday of October), so no time zone database is needed."""
    local = datetime(year, month, day, hour, minute, second)
    summer_start = datetime(year, 3, _last_sunday(year, 3), 4)    # clocks jump from 03:00 to 04:00
    summer_end = datetime(year, 10, _last_sunday(year, 10), 3)    # 04:00 back to 03:00; that repeated hour counts as winter
    offset = 3 if summer_start <= local < summer_end else 2
    return int((local - timedelta(hours=offset)).replace(tzinfo=timezone.utc).timestamp())


def parse_monitor(page: str) -> tuple[list[Job], int]:
    """The jobs on one monitor page (newest first) and the total count the pager reports (0 when there are none)."""
    jobs = []
    for row in _ROW.findall(page):
        job, problem, when, status = _JOB.search(row), _PROBLEM.search(row), _WHEN.search(row), _STATUS.search(row)
        if not (job and problem and when and status):
            continue  # the header row, or something unexpected
        day, month, year, hh, mm, ss = when.groups()
        if month not in MONTHS:
            continue
        text = html.unescape(re.sub(r"\s+", " ", status.group(1))).strip()
        points = _POINTS.search(text)
        jobs.append(Job(
            job_id=int(job.group(1)),
            problem=problem.group(1).lower(),
            problem_name=html.unescape(re.sub(r"<[^>]+>", "", problem.group(2))).strip(),
            submitted_at=romanian_time_to_epoch(2000 + int(year), MONTHS[month], int(day), int(hh), int(mm), int(ss)),
            status=text,
            score=int(points.group(1)) if points else None,
        ))
    total = _TOTAL.search(page)
    return jobs, int(total.group(1)) if total else len(jobs)


async def _get(client: httpx.AsyncClient, url: str) -> str:
    resp = await client.get(url)
    resp.raise_for_status()
    return resp.text


async def user_exists(username: str) -> bool:
    """An unknown user's profile URL lands on the front page instead of a "Profil <name>" page."""
    async with httpx.AsyncClient(timeout=20, headers=HEADERS, follow_redirects=True) as client:
        page = await _get(client, f"{BASE}/utilizator/{quote(username, safe='')}")
    return "<title>Profil " in page


async def get_user_jobs(username: str, stop_id: Optional[int] = None) -> list[Job]:
    """The user's submissions, newest first: all of them, or back to (and including) the page that reaches
    `stop_id`."""
    out: list[Job] = []
    first = 0
    async with httpx.AsyncClient(timeout=30, headers=HEADERS, follow_redirects=True) as client:
        while True:
            page = await _get(client, f"{BASE}/monitor?user={quote(username, safe='')}&only_table=1"
                                      f"&first_entry={first}&display_entries={PAGE_SIZE}")
            jobs, total = parse_monitor(page)
            out.extend(jobs)
            first += PAGE_SIZE
            if not jobs or first >= total:
                break
            if stop_id is not None and min(j.job_id for j in jobs) <= stop_id:
                break  # reached what the store already has
            await asyncio.sleep(PAGE_PAUSE)
    return out
