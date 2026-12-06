"""Importing pbinfo history: the member's browser reads their public profile and sends the list, the app stores it as
submissions. Nothing here calls pbinfo.ro."""
import asyncio
import json
import re
import shutil
import subprocess
import unittest
from datetime import datetime, timezone
from unittest import mock

from fastapi.testclient import TestClient

from app import activity, histories, leaderboard, models, pbinfo_import, submissions
from app.database import SessionLocal
from app.main import app
from app.pbinfo_import import ImportRejected
from app.platforms import registry
from app.sync import sync_item
from tests.support import DbTestCase
from tests.test_invites_groups import SiteTestCase

NOW = datetime(2026, 12, 6, 15, tzinfo=timezone.utc).timestamp()
HISTORY = [["2026-12-06", 1636, 100], ["2026-12-05", 309, 100], ["2026-12-05", 309, -2], ["2026-12-01", 851, 60],
           ["2012-03-21", 1, 100]]   # newest first, as on the page
NAMES = {"1636": "Cifre15", "309": "Permutare", "851": "Email", "1": "sum"}


def noon(day):
    return int(datetime.fromisoformat(day).replace(hour=12, tzinfo=timezone.utc).timestamp())


class Importing(DbTestCase):
    def setUp(self):
        super().setUp()
        self.ana = self.user("ana")
        self.bob = self.user("bob")
        self.group_, self.assignment = self.group([self.ana, self.bob])

    async def run_import(self, user, handle="ana_pb", rows=HISTORY, names=NAMES, *, now=NOW):
        result = await pbinfo_import.import_history(self.db, user, handle, rows, names, now=now)
        self.db.commit()
        return result

    def rows(self, user):
        return (self.db.query(models.Submission).filter_by(user_id=user.id, platform="pbinfo")
                .order_by(models.Submission.submission_id).all())

    async def test_the_history_is_stored_by_day_with_its_scores(self):
        result = await self.run_import(self.ana)
        self.assertEqual((result.handle, result.submissions, result.solved, result.new), ("ana_pb", 5, 3, 3))
        rows = self.rows(self.ana)
        self.assertEqual([(r.submission_id, r.problem_key, r.verdict, r.accepted, r.score) for r in rows], [
            (1, "1", "AC", True, 100.0), (2, "851", "PT", False, 60.0), (3, "309", "?", False, None),
            (4, "309", "AC", True, 100.0), (5, "1636", "AC", True, 100.0)])
        self.assertEqual(rows[-1].submitted_at, noon("2026-12-06"))
        self.assertEqual(rows[-1].problem_name, "Cifre15")
        self.assertFalse(any(r.backfilled for r in rows))          # real dates: they count where dates matter
        state = self.db.query(models.SubmissionSync).filter_by(user_id=self.ana.id, platform="pbinfo").one()
        self.assertEqual((state.handle, state.submission_count), ("ana_pb", 5))
        self.assertIsNotNone(state.full_sync_at)
        self.assertEqual(self.db.get(models.User, self.ana.id).pbinfo_handle, "ana_pb")

    async def test_it_counts_on_the_board_by_the_day_of_the_first_solve(self):
        await self.run_import(self.ana)
        self.assertEqual(leaderboard.new_solves(self.db, [self.ana.id], since=noon("2026-12-02")),
                         {self.ana.id: {("pbinfo", "1636"), ("pbinfo", "309")}})

    async def test_a_new_import_replaces_the_old_one(self):
        await self.run_import(self.ana)
        result = await self.run_import(self.ana, rows=[["2026-12-07", 2, 100]] + HISTORY, now=NOW + 86400)
        self.assertEqual((result.submissions, result.solved, result.new), (6, 4, 1))
        self.assertEqual(len(self.rows(self.ana)), 6)
        self.assertEqual(self.rows(self.ana)[-1].problem_key, "2")

    async def test_one_pbinfo_account_belongs_to_one_member(self):
        await self.run_import(self.ana, "Ana_PB")
        with self.assertRaises(ImportRejected) as refused:
            await self.run_import(self.bob, "ana_pb")
        self.assertEqual(refused.exception.status, 409)

    async def test_a_second_import_within_a_minute_is_refused(self):
        await self.run_import(self.ana)
        with self.assertRaises(ImportRejected) as refused:
            await self.run_import(self.ana, now=NOW + 30)
        self.assertEqual(refused.exception.status, 429)

    async def test_bad_input_is_refused_and_stores_nothing(self):
        bad = [("not a handle!", HISTORY), ("ana", None), ("ana", [["2026-13-01", 1, 100]]), ("ana", [["2030-01-01", 1, 100]]),
               ("ana", [["2007-01-01", 1, 100]]), ("ana", [["2026-12-01", "x", 100]]), ("ana", [["2026-12-01", 1, 101]]),
               ("ana", [["2026-12-01", 1, True]]), ("ana", [["2026-12-01", 1]])]
        for i, (handle, rows) in enumerate(bad):
            with self.subTest(handle=handle, rows=rows), self.assertRaises(ImportRejected):
                await self.run_import(self.ana, handle, rows, now=NOW + 120 * i)
        self.assertEqual(self.rows(self.ana), [])

    async def test_the_matrix_follows_the_import_for_members_who_imported(self):
        solved = self.item(self.assignment, "pbinfo", "problem", "1636")
        partial = self.item(self.assignment, "pbinfo", "problem", "851")
        self.db.add_all([models.Result(assignment_item_id=partial.id, user_id=self.ana.id, solved=True),   # stale mark
                         models.Result(assignment_item_id=partial.id, user_id=self.bob.id, solved=True)])  # never imported
        self.db.commit()
        await self.run_import(self.ana)
        row = self.db.query(models.Result).filter_by(assignment_item_id=solved.id, user_id=self.ana.id).one()
        self.assertEqual((row.solved, row.solve_time), (True, datetime(2026, 12, 6, 12)))
        self.assertEqual({r.user_id for r in self.db.query(models.Result).filter_by(assignment_item_id=partial.id)},
                         {self.bob.id})
        later = self.item(self.assignment, "pbinfo", "problem", "309")     # added after the import
        await sync_item(later.id, self.db)
        self.assertTrue(self.db.query(models.Result).filter_by(assignment_item_id=later.id, user_id=self.ana.id).one().solved)

    async def test_the_cell_is_locked_for_a_member_who_imported(self):
        pbinfo = registry.get("pbinfo")
        item = self.item(self.assignment, "pbinfo", "problem", "1")
        self.assertIsNone(pbinfo.locked_status(item, self.ana, False))
        await self.run_import(self.ana)
        self.assertEqual(pbinfo.locked_status(item, self.ana, True), "Solved on pbinfo (from the last import)")

    async def test_the_heatmap_shows_imports_as_other_with_the_judge_named(self):
        await self.run_import(self.ana)
        self.db.add(models.Submission(user_id=self.ana.id, platform="cses", submission_id=1068, problem_key="1068",
                                      verdict="AC", accepted=True, submitted_at=noon("2026-12-06")))
        self.db.commit()
        data = await activity.user_activity(self.db, self.ana)
        self.assertEqual(data["2026-12-06"], {"cf": 0, "atc": 0, "kn": 0, "other": 2,
                                              "other_by": {"CSES": 1, "pbinfo": 1}})
        self.assertEqual(data["2026-12-05"]["other"], 1)          # the unscored submission is not a solve
        self.assertNotIn("2026-12-01", data)                     # neither is a partial score
        self.assertIn("2012-03-21", data)                        # the range reaches back to the first one

    async def test_the_recent_list_shows_the_day_only_and_links_the_problem(self):
        await self.run_import(self.ana)
        recent = await histories.recent_submissions(self.db, self.ana)
        first = recent[0]
        self.assertEqual((first["problem"], first["problem_url"], first["verdict"], first["date_only"]),
                         ("Cifre15", "https://www.pbinfo.ro/probleme/1636", "AC", True))
        self.assertEqual(recent[3]["verdict"], "PT 60/100")


class PbinfoWeb(SiteTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.make_user("coach")
        self.gid, _ = self.new_group(self.owner, "Team")
        self.ana = self.make_user("ana", groups=[self.gid])

    def post(self, client, body):
        return client.post("/pbinfo/import", content=json.dumps(body), headers={"Content-Type": "application/json"})

    def test_the_page_needs_a_sign_in_and_explains_how_to_import(self):
        r = TestClient(app, follow_redirects=False).get("/pbinfo")
        self.assertEqual((r.status_code, r.headers["location"]), (303, "/login?next=%2Fpbinfo"))
        page = self.ana.get("/pbinfo").text
        self.assertIn("Not linked yet", page)
        self.assertIn('<script src="/static/pbinfo-export.js">', page)
        self.assertIn('href="/pbinfo">pbinfo</a>', page)                 # in the menu

    def test_importing_through_the_endpoint_links_the_account_and_is_audited(self):
        r = self.post(self.ana, {"handle": "ana_pb", "rows": HISTORY, "names": NAMES})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"handle": "ana_pb", "submissions": 5, "solved": 3, "new": 3})
        page = self.ana.get("/pbinfo").text
        self.assertIn(">ana_pb</a>", page)
        self.assertIn("5 submissions and 3 solved problems recorded", page)
        db = SessionLocal()
        self.assertEqual(db.query(models.AuditEvent).filter_by(action="pbinfo.import").count(), 1)
        db.close()
        refused = self.post(self.ana, {"handle": "ana_pb", "rows": HISTORY})
        self.assertEqual((refused.status_code, "error" in refused.json()), (429, True))

    def test_bad_requests_are_json_errors(self):
        self.assertEqual(self.post(self.ana, ["nope"]).status_code, 400)
        r = self.post(self.ana, {"handle": "ana_pb", "rows": [["yesterday", 1, 100]]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("date", r.json()["error"])


@unittest.skipUnless(shutil.which("node"), "node is needed to run the bookmarklet")
class Bookmarklet(unittest.TestCase):
    """static/pbinfo-export.js is what runs on pbinfo.ro, so it is run here, exactly as the import page builds it."""

    PAGE = ('<script>$(document).ready(function(){ const vectorSurse = [["2026-12-06",1636,"Cifre15",9,100],'
            '["2026-12-05",309,"Permutare [v2]",9,-1]];\n const surse = vectorSurse.map(x => x);});</script>')

    def run_on(self, path, page):
        script = """
          const fs = require('fs'), vm = require('vm');
          const source = fs.readFileSync('static/pbinfo-export.js', 'utf8');
          const tab = { location: { href: '' } }, fetched = [];
          const context = { location: { pathname: process.argv[1], href: '' },
                            window: { open: () => tab, location: { href: '' } },
                            fetch: url => { fetched.push(url); return Promise.resolve({ text: () => Promise.resolve(process.argv[2]) }); },
                            JSON, encodeURIComponent, decodeURIComponent, String };
          const fn = vm.runInNewContext(source + '; pbinfoExport', context);
          const href = 'javascript:' + encodeURIComponent('(' + fn.toString() + ')(' + JSON.stringify('https://squad.example') + ')');
          vm.runInNewContext(decodeURIComponent(href.slice('javascript:'.length)), context);
          setTimeout(() => console.log(JSON.stringify({ url: tab.location.href, fetched })), 50);
        """
        out = subprocess.run(["node", "-e", script, path, page], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr[-600:])
        answer = json.loads(out.stdout)
        self.assertTrue(answer["url"].startswith("https://squad.example/pbinfo#"))
        from urllib.parse import unquote
        return json.loads(unquote(answer["url"].split("#", 1)[1])), answer["fetched"]

    def test_the_history_of_the_open_profile_is_sent(self):
        data, fetched = self.run_on("/profil/ana_pb", self.PAGE)
        self.assertEqual(fetched, ["/profil/ana_pb/probleme"])
        self.assertEqual(data, {"handle": "ana_pb", "rows": [["2026-12-06", 1636, 100], ["2026-12-05", 309, -1]],
                                "names": {"1636": "Cifre15", "309": "Permutare [v2]"}})

    def test_an_empty_history_is_an_empty_list(self):
        data, _ = self.run_on("/profil/ana_pb/jurnal", "<script>const vectorSurse = [];</script>")
        self.assertEqual(data, {"handle": "ana_pb", "rows": [], "names": {}})

    def test_another_page_or_a_changed_layout_finds_nothing(self):
        self.assertEqual(self.run_on("/probleme/1/sum", self.PAGE)[0], {"error": "not-profile"})
        self.assertEqual(self.run_on("/profil/ana_pb", "<p>Verificare.</p>")[0], {"handle": "ana_pb", "error": "not-found"})
