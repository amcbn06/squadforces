"""Team groups: a group for one ICPC team (three people at most) linked to its Codeforces team. What the team did is
computed from the members' stored submissions (a team submission is stored once per member), so nothing here calls
Codeforces; the one network read, the gym names, is patched out."""
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from app import models, teams
from app.database import SessionLocal
from app.main import app
from tests.support import DbTestCase
from tests.test_invites_groups import SiteTestCase

START = 1_750_000_000
TEAM = "900001"


def sub(db, user, sid, contest, index, verdict, rel, *, ptype="VIRTUAL", team=TEAM, name="Squad", start=START, final=True):
    """One stored submission. `rel` is the seconds since the attempt began; `start` is when it began."""
    at = start + rel if rel < 10 ** 9 else start
    db.add(models.Submission(
        user_id=user.id, platform="codeforces", submission_id=sid, problem_key=f"{contest}/{index}", contest_key=str(contest),
        problem_index=index, problem_name=f"Problem {index}", verdict=verdict, accepted=verdict == "AC", final=final,
        submitted_at=at, relative_seconds=rel, participant_type=ptype, team_id=team, team_name=name))
    db.commit()


class Detecting(DbTestCase):
    def setUp(self):
        super().setUp()
        self.a, self.b, self.c = self.user("a", cf="a_cf"), self.user("b", cf="b_cf"), self.user("c", cf="c_cf")
        self.g, _ = self.group([self.a, self.b, self.c])
        self.g.kind = "team"
        self.db.commit()

    def test_candidates_are_ordered_by_how_many_of_the_members_share_them(self):
        sub(self.db, self.a, 1, 1, "A", "AC", 60, team="100", name="Old name")
        sub(self.db, self.b, 1, 1, "A", "AC", 60, team="100", name="Old name")
        sub(self.db, self.c, 1, 1, "A", "AC", 60, team="100", name="New name", start=START + 999)   # renamed since
        sub(self.db, self.a, 2, 2, "A", "AC", 60, team="200", name="Other")
        found = teams.candidates(self.db, [self.a.id, self.b.id, self.c.id])
        self.assertEqual([(c.team_id, len(c.members)) for c in found], [("100", 3), ("200", 1)])
        self.assertEqual(found[0].name, "New name")                       # the newest name wins

    def test_a_team_shared_by_two_members_is_detected_and_linked(self):
        sub(self.db, self.a, 1, 1, "A", "AC", 60)
        sub(self.db, self.b, 1, 1, "A", "AC", 60)
        self.assertEqual(teams.detect(self.db, self.g).team_id, TEAM)
        self.assertEqual(teams.auto_link(self.db, self.g).team_id, TEAM)
        self.assertEqual((self.g.cf_team_id, self.g.cf_team_name), (TEAM, "Squad"))
        self.assertIsNone(teams.auto_link(self.db, self.g))                # already linked: left alone

    def test_one_member_or_a_tie_is_not_enough_to_choose(self):
        sub(self.db, self.a, 1, 1, "A", "AC", 60)
        self.assertIsNone(teams.detect(self.db, self.g))                   # only one of them has it
        for who, sid in ((self.a, 2), (self.b, 2)):
            sub(self.db, who, sid, 2, "A", "AC", 60, team="800", name="Old team")
        for who, sid in ((self.a, 3), (self.b, 3)):
            sub(self.db, who, sid, 3, "A", "AC", 60, team="900", name="Other team")
        self.assertIsNone(teams.detect(self.db, self.g))                   # two teams, same two members: ambiguous

    def test_the_team_that_covers_more_members_wins_a_near_tie(self):
        for who in (self.a, self.b):
            sub(self.db, who, 10 + who.id, 1, "A", "AC", 60, team="800", name="Old team")
        for who in (self.a, self.b, self.c):
            sub(self.db, who, 20 + who.id, 2, "A", "AC", 60, team="900", name="Current team")
        self.assertEqual(teams.detect(self.db, self.g).team_id, "900")

    def test_only_a_team_group_that_is_unlinked_is_auto_linked(self):
        sub(self.db, self.a, 1, 1, "A", "AC", 60)
        sub(self.db, self.b, 1, 1, "A", "AC", 60)
        self.g.kind = "individual"
        self.db.commit()
        self.assertIsNone(teams.auto_link(self.db, self.g))
        self.assertIsNone(self.g.cf_team_id)

    def test_a_pasted_team_id_may_be_a_number_or_a_link(self):
        for raw, want in [("12345", "12345"), (" 007 ", "7"), ("https://codeforces.com/team/226957", "226957"),
                          ("codeforces.com/teams?teamId=55", "55"), ("", None), ("abc", None), ("12 34", None),
                          ("https://example.com/", None), ("9" * 13, None)]:
            self.assertEqual(teams.parse_team_id(raw), want, raw)


class Scoring(DbTestCase):
    """ICPC scoring from stored rows: the minute of the first accepted submission plus 20 per wrong attempt before it."""

    def setUp(self):
        super().setUp()
        self.a, self.b = self.user("a", cf="a_cf"), self.user("b", cf="b_cf")
        self.ids = [self.a.id, self.b.id]

    def both(self, sid, contest, index, verdict, rel, **kw):
        for who in (self.a, self.b):                                       # a team submission is stored for each member
            sub(self.db, who, sid, contest, index, verdict, rel, **kw)

    def one(self, **kw):
        found = teams.participations(self.db, self.ids, TEAM)
        self.assertEqual(len(found), 1, found)
        return found[0]

    def test_the_minute_and_the_penalty_of_a_problem(self):
        self.both(1, 100, "A", "WA", 5 * 60)
        self.both(2, 100, "A", "TLE", 9 * 60)
        self.both(3, 100, "A", "AC", 42 * 60 + 30)
        p = self.one()
        (a,) = p.problems
        self.assertEqual((a.solved, a.minutes, a.wrong), (True, 42, 2))   # 42:30 counts as minute 42
        self.assertEqual((p.solved, p.penalty), (1, 42 + 2 * 20))

    def test_both_members_rows_are_one_submission(self):
        self.both(1, 100, "A", "AC", 600)
        self.assertEqual(len(self.one().problems), 1)
        self.assertEqual(self.one().penalty, 10)

    def test_compile_errors_and_judge_failures_cost_nothing(self):
        self.both(1, 100, "A", "CE", 60)
        self.both(2, 100, "A", "FL", 120)
        self.both(3, 100, "A", "WA", 180)
        self.both(4, 100, "A", "AC", 600)
        (a,) = self.one().problems
        self.assertEqual((a.wrong, self.one().penalty), (1, 10 + 20))

    def test_submissions_after_the_accepted_one_change_nothing(self):
        self.both(1, 100, "A", "AC", 600)
        self.both(2, 100, "A", "WA", 900)
        self.both(3, 100, "A", "AC", 1200)
        (a,) = self.one().problems
        self.assertEqual((a.minutes, a.wrong), (10, 0))

    def test_an_unsolved_problem_is_listed_with_its_wrong_attempts_but_costs_no_penalty(self):
        self.both(1, 100, "A", "AC", 600)
        self.both(2, 100, "B", "WA", 700)
        self.both(3, 100, "B", "WA", 800)
        p = self.one()
        b = [x for x in p.problems if x.index == "B"][0]
        self.assertEqual((b.solved, b.minutes, b.wrong), (False, None, 2))
        self.assertEqual((p.solved, p.penalty), (1, 10))

    def test_submissions_still_being_judged_are_not_scored(self):
        self.both(1, 100, "A", "AC", 600, final=False)
        p = self.one()
        self.assertEqual((p.problems, p.solved, p.penalty), ([], 0, 0))

    def test_practice_submissions_are_upsolving_not_an_attempt(self):
        self.both(1, 100, "A", "AC", 600)                                  # solved during the attempt
        self.both(2, 100, "B", "AC", 2147483647, ptype="PRACTICE")         # and these two afterwards
        self.both(3, 100, "A", "AC", 2147483647, ptype="PRACTICE")
        p = self.one()
        self.assertEqual([x.index for x in p.problems], ["A"])
        self.assertEqual(p.upsolved, ["B"])                                # A was already solved in the attempt

    def test_a_contest_with_only_practice_submissions_has_no_attempt(self):
        self.both(1, 100, "A", "AC", 2147483647, ptype="PRACTICE")
        self.assertEqual(teams.participations(self.db, self.ids, TEAM), [])

    def test_repeated_virtuals_are_separate_attempts_and_live_is_its_own_kind(self):
        self.both(1, 100, "A", "AC", 600, start=START)
        self.both(2, 100, "A", "WA", 300, start=START + 86400 * 30)        # a second virtual a month later
        self.both(3, 100, "A", "AC", 900, start=START + 86400 * 30)
        self.both(4, 100, "B", "AC", 1200, ptype="CONTESTANT", start=START + 86400 * 90)
        found = teams.participations(self.db, self.ids, TEAM)
        self.assertEqual([(p.kind, p.solved, p.penalty) for p in found],
                         [("live", 1, 20), ("virtual", 1, 15 + 20), ("virtual", 1, 10)])   # newest first
        self.assertEqual(found[0].problems[0].index, "B")

    def test_submissions_of_other_teams_and_other_people_are_ignored(self):
        self.both(1, 100, "A", "AC", 600, team="777")                      # another team's id
        sub(self.db, self.user("stranger", cf="s_cf"), 2, 100, "A", "AC", 600)   # not one of the members
        self.assertEqual(teams.participations(self.db, self.ids, TEAM), [])
        self.assertEqual(teams.participations(self.db, self.ids, None), [])
        self.assertEqual(teams.participations(self.db, [], TEAM), [])

    def test_stats_and_the_contest_link(self):
        self.both(1, 105427, "A", "AC", 600)
        self.both(2, 105427, "B", "AC", 1200)
        self.both(3, 105428, "A", "AC", 300, start=START + 100000)
        found = teams.participations(self.db, self.ids, TEAM)
        st = teams.stats(found)
        self.assertEqual((st.contests, st.attempts, st.virtual, st.live, st.solved), (2, 2, 2, 0, 3))
        self.assertEqual((st.best.contest_key, st.best.solved), ("105427", 2))
        self.assertEqual(found[1].url, "https://codeforces.com/gym/105427")
        self.assertEqual(teams.stats([]).best, None)


class Rating(DbTestCase):
    def test_the_average_counts_the_floor_for_an_unrated_member(self):
        rated = self.user("a", cf="a_cf")
        rated.cf_rating = 1500
        unrated = self.user("b", cf="b_cf")                                # linked, never rated: 800
        nohandle = self.user("c")                                          # no handle: not part of it
        self.db.commit()
        r = teams.team_rating([rated, unrated, nohandle])
        self.assertEqual((r.average, r.with_handle, r.rated), (1150, 2, 1))
        self.assertEqual(teams.team_rating([nohandle]).average, None)
        self.assertEqual(teams.team_rating([]).average, None)

    def test_recommendations_skip_contests_any_member_touched(self):
        a, b = self.user("a", cf="a_cf"), self.user("b", cf="b_cf")
        for cid, probs in ((1, {"A": 1200, "B": 1500}), (2, {"A": 1200, "B": 1500})):
            self.db.add(models.CfContest(id=cid, name=f"Round {cid}", start_time=1_700_000_000 + cid, division="div2", problems_fetched=True))
            self.db.flush()
            for idx, r in probs.items():
                self.db.add(models.CfContestProblem(contest_id=cid, index=idx, rating=r))
        self.db.commit()
        self.assertEqual({r["contest"].id for r in teams.recommendations(self.db, [a, b], 1300)}, {1, 2})
        sub(self.db, b, 1, 1, "A", "WA", 60, team=None)                    # b alone has tried contest 1
        self.assertEqual([r["contest"].id for r in teams.recommendations(self.db, [a, b], 1300)], [2])
        self.assertEqual(teams.recommendations(self.db, [], 1300), [])


class TeamGroupsWeb(SiteTestCase):
    def setUp(self):
        super().setUp()
        p = mock.patch("app.teams.contest_info", new=mock.AsyncMock(return_value={}))   # no call to the gym list
        p.start()
        self.addCleanup(p.stop)
        self.owner = self.make_user("coach")
        self.ana = self.make_user("ana")
        self.bob = self.make_user("bob")
        self.gid, r = self.new_group(self.owner, "Squad", kind="team")
        self.assertEqual(r.status_code, 303)
        for name in ("ana", "bob"):
            self.admin.post(f"/groups/{self.gid}/members/add", data={"member_username": name})

    def group(self, gid=None):
        db = SessionLocal()
        try:
            g = db.get(models.Group, gid or self.gid)
            return (g.kind, g.max_members, g.cf_team_id, g.cf_team_name)
        finally:
            db.close()

    def users(self):
        db = SessionLocal()
        try:
            return {u.username: u for u in db.query(models.User)}
        finally:
            db.close()

    def seed(self, *specs):
        db = SessionLocal()
        users = {u.username: u for u in db.query(models.User)}
        for who, sid, contest, index, verdict, rel, kw in specs:
            sub(db, users[who], sid, contest, index, verdict, rel, **kw)
        db.close()

    # creating and editing ----------------------------------------------------------------------------------------

    def test_a_team_group_has_a_fixed_size_of_three_whatever_is_asked_for(self):
        self.assertEqual(self.group()[:2], ("team", 3))
        gid, r = self.new_group(self.owner, "Big team", max_members=9, kind="team")
        self.assertEqual(self.group(gid)[:2], ("team", 3))
        gid, _ = self.new_group(self.owner, "Plain")                       # no kind sent: an ordinary group
        self.assertEqual(self.group(gid)[:2], ("individual", 10))
        gid, _ = self.new_group(self.owner, "Plain 2", kind="individual", max_members=4)
        self.assertEqual(self.group(gid)[:2], ("individual", 4))

    def test_an_unknown_kind_is_refused(self):
        r = self.owner.post("/groups/new", data={"name": "X", "kind": "league", "max_members": 5})
        self.assertEqual(r.status_code, 422)
        self.assertIn("what the group is for", r.text)

    def test_the_new_group_form_offers_the_choice_and_the_edit_form_only_states_it(self):
        form = self.owner.get("/groups/new").text
        self.assertRegex(form, r'name="kind" value="individual" checked')
        self.assertIn('name="kind" value="team"', form)
        edit = self.owner.get(f"/groups/{self.gid}/edit-page").text
        self.assertNotIn('name="kind"', edit)                               # not changeable afterwards
        self.assertIn("team group", edit)
        self.assertNotIn('name="max_members"', edit)                        # and a team has no member limit to set

    def test_a_kind_or_limit_posted_when_editing_changes_nothing(self):
        self.owner.post(f"/groups/{self.gid}/edit", data={"name": "Renamed", "kind": "individual", "max_members": 9})
        self.assertEqual(self.group()[:2], ("team", 3))
        plain, _ = self.new_group(self.owner, "Plain")
        self.owner.post(f"/groups/{plain}/edit", data={"name": "Plain", "kind": "team", "max_members": 5})
        self.assertEqual(self.group(plain)[:2], ("individual", 5))

    def test_team_groups_count_towards_the_same_limit_of_groups(self):
        for i in range(4):                                                 # the owner already has one team group
            self.assertEqual(self.new_group(self.owner, f"Team {i}", kind="team")[1].status_code, 303)
        self.assertEqual(self.new_group(self.owner, "One too many", kind="team")[1].status_code, 403)

    def test_the_list_marks_team_groups(self):
        self.new_group(self.owner, "Plain")
        page = self.owner.get("/groups/").text
        self.assertIn("· team", page)
        self.assertEqual(page.count("· team"), 1)

    # the size cap ---------------------------------------------------------------------------------------------------

    def test_not_even_the_admin_can_put_a_fourth_person_in_a_team(self):
        self.make_user("dan")                                              # coach (the owner), ana and bob are the three
        r = self.admin.post(f"/groups/{self.gid}/members/add", data={"member_username": "dan"})
        self.assertIn("at most 3 members", r.text)
        db = SessionLocal()
        self.assertEqual(db.query(models.GroupMembership).filter_by(group_id=self.gid).count(), 3)
        db.close()

    def test_a_full_team_has_no_room_for_an_invite_link(self):
        token = self.make_invite(self.owner, self.gid)                    # the team is full: coach, ana and bob
        late = self.make_user("late").post(f"/invite/{token}/join")
        self.assertEqual(late.status_code, 409)
        self.assertIn("is full (3 members)", late.text)

    def test_a_team_with_room_takes_a_member_through_the_normal_invite(self):
        alone, _ = self.new_group(self.owner, "Forming", kind="team")      # just coach so far
        token = self.make_invite(self.owner, alone)
        self.assertEqual(self.make_user("newbie").post(f"/invite/{token}/join").status_code, 303)
        db = SessionLocal()
        self.assertEqual(db.query(models.GroupMembership).filter_by(group_id=alone).count(), 2)
        db.close()

    # the Codeforces team ------------------------------------------------------------------------------------------

    def test_an_unlinked_team_group_links_itself_when_the_choice_is_clear(self):
        self.assertIsNone(self.group()[2])
        self.assertIn("Not linked to a Codeforces team yet", self.ana.get(f"/groups/{self.gid}").text)
        self.seed(("ana", 1, 105427, "A", "AC", 600, {}), ("bob", 1, 105427, "A", "AC", 600, {}))
        page = self.ana.get(f"/groups/{self.gid}").text
        self.assertEqual(self.group()[2:], (TEAM, "Squad"))
        self.assertIn("Linked to", page)
        self.assertIn("Codeforces team 900001", page)
        db = SessionLocal()
        event = db.query(models.AuditEvent).filter_by(action="group.team_link").one()
        db.close()
        self.assertIn('"auto": true', event.details if isinstance(event.details, str) else __import__("json").dumps(event.details))

    def test_the_owner_can_link_by_number_or_link_and_can_change_it(self):
        r = self.owner.post(f"/groups/{self.gid}/team/link", data={"team": "https://codeforces.com/team/226957"})
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.group()[2], "226957")
        self.owner.post(f"/groups/{self.gid}/team/link", data={"team": "555"})
        self.assertEqual(self.group()[2], "555")                            # replaces the earlier one

    def test_a_bad_team_number_is_explained_and_changes_nothing(self):
        r = self.owner.post(f"/groups/{self.gid}/team/link", data={"team": "not a team"})
        self.assertEqual(r.status_code, 422)
        self.assertIn("Enter the Codeforces team&#39;s number", r.text)
        self.assertIsNone(self.group()[2])

    def test_only_the_owner_or_admin_may_link_and_only_a_team_group(self):
        self.assertEqual(self.ana.post(f"/groups/{self.gid}/team/link", data={"team": "1"}).status_code, 403)
        self.assertEqual(self.admin.post(f"/groups/{self.gid}/team/link", data={"team": "1"}).status_code, 303)
        plain, _ = self.new_group(self.owner, "Plain")
        self.assertEqual(self.owner.post(f"/groups/{plain}/team/link", data={"team": "1"}).status_code, 400)
        self.assertIn(TestClient(app, follow_redirects=False).post(
            f"/groups/{self.gid}/team/link", data={"team": "1"}).status_code, (303, 401))   # signed out: sent to log in

    def test_linking_is_in_the_groups_recent_changes(self):
        self.owner.post(f"/groups/{self.gid}/team/link", data={"team": "42"})
        self.assertIn("Linked the group to a Codeforces team", self.owner.get(f"/groups/{self.gid}").text)

    def test_candidates_found_in_the_submissions_are_offered_to_the_owner_only(self):
        self.seed(("ana", 1, 105427, "A", "AC", 600, {}))                    # one member only: no auto link
        owner_page = self.owner.get(f"/groups/{self.gid}").text
        self.assertIn("Found in your submissions", owner_page)
        self.assertIn('name="team" value="900001"', owner_page)
        self.assertNotIn("Found in your submissions", self.ana.get(f"/groups/{self.gid}").text)

    # what the page shows ------------------------------------------------------------------------------------------

    def test_an_ordinary_group_has_no_team_box(self):
        plain, _ = self.new_group(self.owner, "Plain")
        self.assertNotIn("Team on Codeforces", self.owner.get(f"/groups/{plain}").text)
        self.assertIn("Team on Codeforces", self.owner.get(f"/groups/{self.gid}").text)

    def test_the_page_lists_the_gym_attempts_with_scores_and_chips(self):
        self.owner.post(f"/groups/{self.gid}/team/link", data={"team": TEAM})
        self.seed(("ana", 1, 105427, "A", "WA", 300, {}), ("bob", 1, 105427, "A", "WA", 300, {}),
                  ("ana", 2, 105427, "A", "AC", 42 * 60, {}), ("bob", 2, 105427, "A", "AC", 42 * 60, {}),
                  ("ana", 3, 105427, "B", "WA", 3000, {}), ("ana", 4, 105427, "C", "AC", 2147483647, {"ptype": "PRACTICE"}))
        with mock.patch("app.teams.contest_info", new=mock.AsyncMock(return_value={"105427": {"name": "NCPC 2023", "duration": 18000}})):
            page = re.sub(r"\s+", " ", self.ana.get(f"/groups/{self.gid}").text)
        self.assertIn("NCPC 2023", page)
        self.assertIn('href="https://codeforces.com/gym/105427"', page)
        self.assertIn(">virtual<", page)
        self.assertIn("<b>1</b>", page)                                     # one problem solved
        self.assertIn("A 0:42 +1", page)                                    # minute 42 after one wrong attempt
        self.assertIn("B ✗ 1", page)
        self.assertIn("upsolved afterwards: C", page)

    def test_the_page_falls_back_to_the_contest_number_when_the_names_cannot_be_read(self):
        self.owner.post(f"/groups/{self.gid}/team/link", data={"team": TEAM})
        self.seed(("ana", 1, 105427, "A", "AC", 600, {}))
        self.assertIn("Contest 105427", self.ana.get(f"/groups/{self.gid}").text)

    def test_the_page_says_what_is_missing(self):
        page = self.ana.get(f"/groups/{self.gid}").text
        self.assertIn("Link the Codeforces team to see its contests", page)
        self.owner.post(f"/groups/{self.gid}/team/link", data={"team": TEAM})
        self.assertIn("No gym attempts by this team found yet", self.ana.get(f"/groups/{self.gid}").text)

    def test_the_stats_and_a_recommend_link_with_the_members_ticked(self):
        db = SessionLocal()
        db.query(models.User).filter_by(username="ana").update({"codeforces_handle": "ana_cf", "cf_rating": 1400})
        db.query(models.User).filter_by(username="bob").update({"codeforces_handle": "bob_cf", "cf_rating": 1600})
        db.commit()
        db.close()
        page = self.ana.get(f"/groups/{self.gid}").text
        self.assertIn(">1500<", page)                                       # the average of 1400 and 1600
        self.assertIn("2 of 2 rated", page)
        ids = {u.username: u.id for u in self.users().values()}
        link = re.search(r'href="(/recommend\?[^"]*)"', page).group(1).replace("&amp;", "&")
        for name in ("ana", "bob"):
            self.assertIn(f"member_id={ids[name]}", link)
        self.assertIn("rating=1500", link)

    def test_recommended_contests_are_the_ones_nobody_in_the_team_has_touched(self):
        db = SessionLocal()
        db.query(models.User).filter_by(username="ana").update({"codeforces_handle": "ana_cf", "cf_rating": 1300})
        for cid, name in ((1, "Fresh Round"), (2, "Touched Round")):
            db.add(models.CfContest(id=cid, name=name, start_time=1_700_000_000 + cid, division="div2", problems_fetched=True))
            db.flush()
            db.add(models.CfContestProblem(contest_id=cid, index="A", rating=1300))
        db.commit()
        ana = db.query(models.User).filter_by(username="ana").one()
        sub(db, ana, 5, 2, "A", "WA", 60, team=None, ptype="PRACTICE")
        db.close()
        page = self.ana.get(f"/groups/{self.gid}").text
        self.assertIn("Fresh Round", page)
        self.assertNotIn("Touched Round", page)


class UpgradingAnOldDatabase(unittest.TestCase):
    def test_existing_groups_become_individual_groups_with_no_team(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db").replace("\\", "/")
            con = sqlite3.connect(path)
            con.executescript("""
                CREATE TABLE groups (id INTEGER PRIMARY KEY, name VARCHAR(100), hints_allowed BOOLEAN NOT NULL DEFAULT 0);
                INSERT INTO groups (id, name) VALUES (1, 'Old group');
            """)
            con.commit()
            con.close()
            code = ("from app.database import ensure_columns, engine\n"
                    "from sqlalchemy import text\n"
                    "ensure_columns(); ensure_columns()\n"
                    "with engine.connect() as c:\n"
                    "    print(c.execute(text('SELECT kind, cf_team_id, cf_team_name FROM groups')).all())\n")
            out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                 env={**os.environ, "DATABASE_URL": "sqlite:///" + path}, cwd=os.getcwd())
            self.assertEqual(out.returncode, 0, out.stderr[-500:])
            self.assertEqual(out.stdout.strip(), "[('individual', None, None)]")


if __name__ == "__main__":
    unittest.main()
