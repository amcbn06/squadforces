"""infoarena: submissions read from the public evaluation monitor. The network is faked; nothing here calls infoarena."""
import asyncio
import unittest
from datetime import datetime, timezone
from unittest import mock

from app import activity, histories, leaderboard, models, submissions
from app.platforms import registry
from app.platforms.infoarena import _convert
from app.scraper import infoarena as api
from app.sync import sync_item
from tests.support import DbTestCase


def row(job_id, problem, name, when, status):
    return (f'<tr class="odd"><td ><a href="/job_detail/{job_id}">#{job_id}</a></td><td ><span class="tiny-user">'
            f'<a href="http://www.infoarena.ro/utilizator/ana">Ana</a></span></td>'
            f'<td ><a href="/problema/{problem}">{name}</a></td><td ><a href="/arhiva">Arhiva</a></td>'
            f'<td ><a href="/job_detail/{job_id}?action=view-source">1.47 kb</a></td><td > {when}</td>'
            f'<td ><a href="/job_detail/{job_id}"><span class="job-status-done">{status}</span></a></td></tr>')


def page(rows, total=None):
    count = f'<span class="count">&nbsp;({len(rows) if total is None else total} rezultate)</span>'
    return (f'<div class="pager">{count}</div><table class=\'monitor\'><thead><tr><th >ID</th><th >Data</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>')


MONITOR = page([
    row(3381348, "ctc", "Componente tare conexe", "6 dec 26 16:56:28", "Evaluare completa: 100 puncte"),
    row(3381347, "ctc", "Componente tare conexe", "6 dec 26 16:54:50", "Evaluare completa: 0 puncte"),
    row(3381000, "Dijkstra", "Algoritmul lui Dijkstra", "20 iul 26 09:00:00", "Evaluare completa: 40 puncte"),
    row(3380999, "dijkstra", "Algoritmul lui Dijkstra", "19 iul 26 09:00:00", "Eroare de compilare: 0 puncte"),
    row(3380998, "bfs", "BFS &amp; co", "8 ian 10 00:26:58", "Eroare de sistem"),
    row(3380997, "bfs", "BFS &amp; co", "8 nov 10 00:26:58", "In asteptare"),
], total=46)


def utc(*args):
    return int(datetime(*args, tzinfo=timezone.utc).timestamp())


class MonitorParsing(unittest.TestCase):
    def test_rows_become_jobs_with_romanian_time_and_the_total_is_read(self):
        jobs, total = api.parse_monitor(MONITOR)
        self.assertEqual(total, 46)
        self.assertEqual([j.job_id for j in jobs], [3381348, 3381347, 3381000, 3380999, 3380998, 3380997])
        first = jobs[0]
        self.assertEqual((first.problem, first.problem_name, first.score), ("ctc", "Componente tare conexe", 100))
        self.assertEqual(first.submitted_at, utc(2026, 12, 6, 14, 56, 28))     # winter: UTC+2
        self.assertEqual(jobs[2].submitted_at, utc(2026, 7, 20, 6, 0, 0))      # summer: UTC+3
        self.assertEqual(jobs[2].problem, "dijkstra")                          # names are lower case, like item ids
        self.assertEqual(jobs[4].problem_name, "BFS & co")
        self.assertEqual(jobs[4].submitted_at, utc(2010, 1, 7, 22, 26, 58))
        self.assertIsNone(jobs[4].score)

    def test_summer_time_starts_and_ends_on_the_last_sundays_of_march_and_october(self):
        self.assertEqual(api.romanian_time_to_epoch(2026, 3, 29, 2, 59, 0), utc(2026, 3, 29, 0, 59))   # before the jump
        self.assertEqual(api.romanian_time_to_epoch(2026, 3, 29, 4, 0, 0), utc(2026, 3, 29, 1, 0))
        self.assertEqual(api.romanian_time_to_epoch(2026, 10, 25, 2, 59, 0), utc(2026, 10, 24, 23, 59))
        self.assertEqual(api.romanian_time_to_epoch(2026, 10, 25, 4, 0, 0), utc(2026, 10, 25, 2, 0))

    def test_an_empty_monitor_has_nothing(self):
        self.assertEqual(api.parse_monitor('<div class="notice">Nici o solutie in coada de evaluare</div>'), ([], 0))

    def test_statuses_become_verdicts(self):
        jobs, _ = api.parse_monitor(MONITOR)
        got = [(d.verdict, d.accepted, d.final, d.score) for d in map(_convert, jobs)]
        self.assertEqual(got, [("AC", True, True, 100.0), ("WA", False, True, 0.0), ("PT", False, True, 40.0),
                               ("CE", False, True, 0.0), ("FL", False, True, None), ("", False, False, None)])


class Fetching(unittest.TestCase):
    def run_fetch(self, pages, known_stop=None, exists=True):
        calls = []

        async def fake_get(client, url):
            calls.append(url)
            first = int(url.split("first_entry=")[1].split("&")[0])
            return pages[first // api.PAGE_SIZE]

        with mock.patch("app.scraper.infoarena._get", side_effect=fake_get), \
             mock.patch("app.scraper.infoarena.PAGE_PAUSE", 0), \
             mock.patch("app.scraper.infoarena.user_exists", mock.AsyncMock(return_value=exists)):
            from app.platforms.base import KnownState
            result = asyncio.run(registry.get("infoarena").fetch_submissions("ana", KnownState(stop_id=known_stop)))
        return result, calls

    def pages(self, n):
        """n submissions over as many monitor pages as it takes, newest (highest id) first."""
        ids = list(range(n, 0, -1))
        chunks = [ids[i:i + api.PAGE_SIZE] for i in range(0, n, api.PAGE_SIZE)]
        return [page([row(j, "ctc", "C", "6 dec 26 16:56:28", "Evaluare completa: 100 puncte") for j in chunk], total=n)
                for chunk in chunks]

    def test_the_whole_history_is_read_page_by_page(self):
        result, calls = self.run_fetch(self.pages(600))
        self.assertEqual(len(result), 600)
        self.assertEqual(len(calls), 3)
        self.assertIn("user=ana&only_table=1&first_entry=250&display_entries=250", calls[1])

    def test_a_refresh_stops_at_the_page_that_reaches_the_stored_copy(self):
        result, calls = self.run_fetch(self.pages(600), known_stop=500)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(result), 250)

    def test_an_unknown_user_is_an_error_but_a_user_with_no_submissions_is_not(self):
        with self.assertRaises(ValueError):
            self.run_fetch([page([])], exists=False)
        self.assertEqual(self.run_fetch([page([])], exists=True)[0], [])


class Matrix(DbTestCase):
    def setUp(self):
        super().setUp()
        self.ana = self.user("ana")
        self.ana.infoarena_handle = "ana_ia"
        self.bob = self.user("bob")                     # no infoarena handle: marks by hand
        self.db.commit()
        self.group_, self.assignment = self.group([self.ana, self.bob])

    def fake_monitor(self, jobs_page=MONITOR):
        return mock.patch("app.scraper.infoarena._get", mock.AsyncMock(return_value=jobs_page))

    async def test_a_linked_member_follows_their_submissions_and_the_rest_mark_by_hand(self):
        solved = self.item(self.assignment, "infoarena", "problem", "ctc")
        tried = self.item(self.assignment, "infoarena", "problem", "dijkstra")
        self.db.add_all([models.Result(assignment_item_id=tried.id, user_id=self.ana.id, solved=True),   # stale
                         models.Result(assignment_item_id=tried.id, user_id=self.bob.id, solved=True)])  # by hand
        self.db.commit()
        with self.fake_monitor():
            await sync_item(solved.id, self.db)
            await sync_item(tried.id, self.db)
        row = self.db.query(models.Result).filter_by(assignment_item_id=solved.id, user_id=self.ana.id).one()
        self.assertEqual((row.solved, row.solve_time), (True, datetime(2026, 12, 6, 14, 56, 28)))
        self.assertEqual({r.user_id for r in self.db.query(models.Result).filter_by(assignment_item_id=tried.id)},
                         {self.bob.id})
        ia = registry.get("infoarena")
        self.assertIn("Solved on infoarena", ia.locked_status(solved, self.ana, True))
        self.assertIsNone(ia.locked_status(solved, self.bob, True))
        self.assertIn("infoarena handle", ia.manual_hint(solved))

    async def test_the_history_counts_on_the_heatmap_board_and_profile(self):
        with self.fake_monitor():
            data = await activity.user_activity(self.db, self.ana)
        self.assertEqual(data["2026-12-06"]["other_by"], {"infoarena": 1})
        self.assertEqual(leaderboard.new_solves(self.db, [self.ana.id], since=utc(2026, 12, 1)),
                         {self.ana.id: {("infoarena", "ctc")}})
        recent = await histories.recent_submissions(self.db, self.ana)
        self.assertEqual((recent[0]["url"], recent[0]["problem_url"], recent[0]["date_only"]),
                         ("https://www.infoarena.ro/job_detail/3381348", "https://www.infoarena.ro/problema/ctc", False))
        self.assertEqual([h["key"] for h in histories.history_status(self.db, self.ana)], ["infoarena"])
        self.assertEqual(submissions.sync_state(self.db, self.ana.id, "infoarena").submission_count, 6)
