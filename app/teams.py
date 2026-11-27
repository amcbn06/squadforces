"""Team groups: a group for one ICPC team (limits.TEAM_SIZE people at most) linked to its Codeforces team.

Codeforces already tells us everything about a team's contests, because a team's submission is stored for each of
its members with the team's id (`Submission.team_id`). So nothing is fetched for a team:

  * the Codeforces team is *found* from those rows (the id that shows up for several of the group's members), or
    pasted by the owner;
  * what the team did in a gym (a virtual or a live participation) is *computed* from the same rows. Gym standings
    need a login on Codeforces, so there is no official result to read; the ICPC score is worked out here: the
    minute of each problem's first accepted submission plus 20 minutes for every wrong attempt before it.

Nothing here touches the network except `contest_info()`, which only reads names and durations from the public gym
list and gives up quickly.
"""
from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy.orm import Session

from app import models, recommend as rec
from app.platforms.cf import is_gym_id

PLATFORM = "codeforces"
WRONG_ATTEMPT_MINUTES = 20
NOT_A_WRONG_ATTEMPT = {"CE", "FL"}      # a compile error or a judge failure costs the team nothing
ATTEMPT_START_TOLERANCE = 120           # seconds: rows whose implied start differs by less are one attempt
NOT_DURING_A_CONTEST = 10 ** 9          # Codeforces sends 2147483647 as the relative time of practice submissions
ATTEMPT_KINDS = {"VIRTUAL": "virtual", "CONTESTANT": "live", "OUT_OF_COMPETITION": "unofficial"}
KIND_ORDER = ("virtual", "live", "unofficial")
INFO_TIMEOUT_SECONDS = 8


# ── the Codeforces team ────────────────────────────────────────────────────────────────────────────────────────

@dataclass
class Candidate:
    team_id: str
    name: Optional[str]
    members: set[int] = field(default_factory=set)   # ids of the group's members who have submissions under it


def candidates(db: Session, member_ids: list[int]) -> list[Candidate]:
    """Every Codeforces team that appears in the stored submissions of `member_ids`, the one shared by the most of
    them first. A team's name is the newest one seen (teams get renamed)."""
    if not member_ids:
        return []
    S = models.Submission
    rows = (
        db.query(S.team_id, S.team_name, S.user_id)
        .filter(S.user_id.in_(member_ids), S.platform == PLATFORM, S.team_id.isnot(None))
        .order_by(S.submitted_at, S.submission_id)
        .all()
    )
    found: dict[str, Candidate] = {}
    for team_id, name, user_id in rows:
        candidate = found.setdefault(team_id, Candidate(team_id, None))
        candidate.members.add(user_id)
        if name:
            candidate.name = name
    return sorted(found.values(), key=lambda c: (-len(c.members), c.team_id))


def detect(db: Session, group: models.Group) -> Optional[Candidate]:
    """The group's Codeforces team if it is unambiguous: shared by at least two of its members and by strictly more
    of them than any other team. With one member, or a tie (two teams the same members were in), there is no
    telling, and the owner picks."""
    found = candidates(db, [m.user_id for m in group.memberships])
    if not found or len(found[0].members) < 2:
        return None
    if len(found) > 1 and len(found[1].members) == len(found[0].members):
        return None
    return found[0]


def auto_link(db: Session, group: models.Group) -> Optional[Candidate]:
    """Link an unlinked team group to the team `detect()` is sure about. Returns it if it linked, else None."""
    if group.kind != "team" or group.cf_team_id:
        return None
    best = detect(db, group)
    if best is None:
        return None
    group.cf_team_id, group.cf_team_name = best.team_id, best.name
    return best


def parse_team_id(raw: str) -> Optional[str]:
    """A Codeforces team id from what the owner pasted: the bare number, or a link carrying it (".../team/12345")."""
    raw = (raw or "").strip()
    if re.fullmatch(r"\d{1,12}", raw):
        return str(int(raw))
    match = re.search(r"team(?:s|id)?[/=](\d{1,12})", raw, re.I)   # ".../team/12345", "teams/12345", "?teamId=12345"
    return str(int(match.group(1))) if match else None


# ── what the team did in gyms ────────────────────────────────────────────────────────────────────────────────

@dataclass
class ProblemResult:
    index: str
    name: Optional[str]
    solved: bool
    minutes: Optional[int]      # minute of the first accepted submission (None if unsolved)
    wrong: int                  # wrong attempts before it (all of them, if never solved)


@dataclass
class Participation:
    contest_key: str
    kind: str                   # "virtual" | "live" | "unofficial"
    start: int                  # unix seconds the attempt began
    problems: list[ProblemResult]
    upsolved: list[str] = field(default_factory=list)  # solved afterwards, in practice (newest attempt of a contest)

    @property
    def solved(self) -> int:
        return sum(1 for p in self.problems if p.solved)

    @property
    def url(self) -> str:
        return f"https://codeforces.com/{'gym' if is_gym_id(self.contest_key) else 'contest'}/{self.contest_key}"

    @property
    def penalty(self) -> int:
        return sum(p.minutes + WRONG_ATTEMPT_MINUTES * p.wrong for p in self.problems if p.solved)


def _score(rows: list) -> list[ProblemResult]:
    """ICPC scoring of one attempt's submissions (`rows` all belong to it)."""
    by_index: dict[str, list] = defaultdict(list)
    for row in sorted(rows, key=lambda r: (r.relative_seconds, r.submission_id)):
        if row.problem_index and row.final:
            by_index[row.problem_index].append(row)
    results = []
    for index in sorted(by_index):
        wrong, solved, minutes, name = 0, False, None, None
        for row in by_index[index]:
            name = name or row.problem_name
            if row.accepted:
                solved, minutes = True, row.relative_seconds // 60
                break
            if (row.verdict or "") not in NOT_A_WRONG_ATTEMPT:
                wrong += 1
        results.append(ProblemResult(index, name, solved, minutes, wrong))
    return results


def participations(db: Session, member_ids: list[int], cf_team_id: Optional[str]) -> list[Participation]:
    """Every gym attempt of the Codeforces team, newest first. A team submission is stored once per member, so the
    members' rows are merged by submission id. A contest the team did several times (virtuals can be repeated) is one
    entry per attempt: rows belong to the same attempt when their implied start time (`submitted_at` minus
    `relative_seconds`) agrees. Submissions sent outside a contest are upsolving, not part of an attempt."""
    if not cf_team_id or not member_ids:
        return []
    S = models.Submission
    rows = (
        db.query(S)
        .filter(S.user_id.in_(member_ids), S.platform == PLATFORM, S.team_id == str(cf_team_id), S.contest_key.isnot(None))
        .order_by(S.submitted_at, S.submission_id)
        .all()
    )
    seen: set[int] = set()
    by_contest: dict[str, list] = defaultdict(list)
    for row in rows:
        if row.submission_id not in seen:
            seen.add(row.submission_id)
            by_contest[row.contest_key].append(row)

    out: list[Participation] = []
    for contest_key, subs in by_contest.items():
        timed: list[tuple[str, int, object]] = []
        practice_solved: set[str] = set()
        for row in subs:
            kind = ATTEMPT_KINDS.get(row.participant_type or "")
            if kind is None or row.relative_seconds is None or row.relative_seconds >= NOT_DURING_A_CONTEST:
                if row.accepted and row.problem_index:
                    practice_solved.add(row.problem_index)
                continue
            timed.append((kind, row.submitted_at - row.relative_seconds, row))

        attempts: list[Participation] = []
        for kind in KIND_ORDER:
            current_start, current_rows = None, []
            for _, start, row in sorted((t for t in timed if t[0] == kind), key=lambda t: t[1]):
                if current_start is None or start - current_start > ATTEMPT_START_TOLERANCE:
                    if current_rows:
                        attempts.append(Participation(contest_key, kind, current_start, _score(current_rows)))
                    current_start, current_rows = start, []
                current_rows.append(row)
            if current_rows:
                attempts.append(Participation(contest_key, kind, current_start, _score(current_rows)))
        if attempts:
            attempts.sort(key=lambda a: a.start)
            done = {p.index for a in attempts for p in a.problems if p.solved}
            attempts[-1].upsolved = sorted(practice_solved - done)
            out.extend(attempts)
    return sorted(out, key=lambda a: a.start, reverse=True)


@dataclass
class Stats:
    contests: int
    attempts: int
    virtual: int
    live: int
    solved: int                  # problem-solves summed over every attempt
    best: Optional[Participation]


def stats(parts: list[Participation]) -> Stats:
    best = max(parts, key=lambda a: (a.solved, -a.penalty), default=None)
    return Stats(
        contests=len({a.contest_key for a in parts}), attempts=len(parts),
        virtual=sum(1 for a in parts if a.kind == "virtual"), live=sum(1 for a in parts if a.kind == "live"),
        solved=sum(a.solved for a in parts), best=best,
    )


# ── rating and recommendations ───────────────────────────────────────────────────────────────────────────────

@dataclass
class Rating:
    average: Optional[int]       # of the members with a Codeforces handle (an unrated one counts as the floor)
    with_handle: int
    rated: int                   # of those, how many have actually been rated


def team_rating(members: list[models.User]) -> Rating:
    linked = [m for m in members if m.codeforces_handle]
    if not linked:
        return Rating(None, 0, 0)
    average = int(sum(rec.effective_rating(m, "cf") for m in linked) / len(linked) + 0.5)
    return Rating(average, len(linked), sum(1 for m in linked if m.cf_rating is not None))


def recommendations(db: Session, members: list[models.User], rating: Optional[int], top_n: int = 5) -> list[dict]:
    """Codeforces contests suited to the team's rating that none of its members has touched."""
    if not members or db.query(models.CfContest).count() == 0:
        return []
    divisions = [d for d in rec.DIVISION_LABELS if d != "other"]
    return rec.get_cf_recommendations(db, divisions, rating or 1200, top_n, accounts=members, sub_filter="none")


# ── names of the gyms ────────────────────────────────────────────────────────────────────────────────────────

async def contest_info(keys: list[str]) -> dict[str, dict]:
    """{contest key: {"name", "duration"}} from the public gym list (cached for hours). Gives up after a few
    seconds with whatever it has, so a page never waits on Codeforces; callers fall back to "Contest <id>"."""
    from app.scraper import codeforces as cf_api
    found: dict[str, dict] = {}

    async def collect() -> None:
        for key in keys:
            try:
                meta = await cf_api.get_gym_metadata(key)
            except Exception:
                return
            if meta:
                found[key] = {"name": meta.get("name"), "duration": meta.get("durationSeconds")}

    try:
        await asyncio.wait_for(collect(), timeout=INFO_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        pass
    return found
