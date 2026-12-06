"""A manual problem's title is typed (or found) once: CSES names come from cses.fi's public list, and a title used
before for the same problem in the group, or a name a judge gave it in stored submissions, fills in a new item."""
import time
from unittest import mock

from app import histories, models
from app.scraper import cses as cses_api
from app.sync import sync_item
from tests.support import DbTestCase
from tests.test_invites_groups import SiteTestCase

LIST_PAGE = ('<ul class="task-list"><li class="task"><a href="/problemset/task/1068">Weird Algorithm</a>'
             '<span class="detail">1 / 2</span></li><li class="task"><a href="/problemset/task/1083/">Missing &amp; Number</a>')


def names(mapping):
    return mock.patch("app.scraper.cses.task_names", mock.AsyncMock(return_value=mapping))


class CsesNames(DbTestCase):
    def setUp(self):
        super().setUp()
        self.ana = self.user("ana")
        self.group_, self.assignment = self.group([self.ana])

    def test_the_public_list_is_read_into_names(self):
        self.assertEqual(cses_api.parse_task_names(LIST_PAGE), {"1068": "Weird Algorithm", "1083": "Missing & Number"})

    async def test_a_new_cses_item_gets_its_name_and_a_typed_one_is_kept(self):
        new = self.item(self.assignment, "cses", "problem", "1068")
        typed = self.item(self.assignment, "cses", "problem", "1083", title="My own name")
        with names({"1068": "Weird Algorithm", "1083": "Missing Number"}):
            await sync_item(new.id, self.db)
            await sync_item(typed.id, self.db)
        self.db.expire_all()
        self.assertEqual(self.db.get(models.AssignmentItem, new.id).title, "Weird Algorithm")
        self.assertEqual(self.db.get(models.AssignmentItem, typed.id).title, "My own name")

    async def test_cses_being_unreachable_leaves_the_title_empty_and_the_sync_done(self):
        item = self.item(self.assignment, "cses", "problem", "1068")
        with mock.patch("app.scraper.cses.task_names", mock.AsyncMock(side_effect=OSError("down"))):
            await sync_item(item.id, self.db)
        self.db.expire_all()
        item = self.db.get(models.AssignmentItem, item.id)
        self.assertEqual((item.title, item.sync_status), (None, "done"))

    async def test_the_list_is_fetched_once_and_cached(self):
        calls = []

        class Reply:
            status_code, text = 200, LIST_PAGE

            def raise_for_status(self):
                pass

        async def get(*a, **k):
            calls.append(1)
            return Reply()

        with mock.patch.object(cses_api, "_cache", None), mock.patch("httpx.AsyncClient.get", side_effect=get):
            self.assertEqual((await cses_api.task_names())["1068"], "Weird Algorithm")
            await cses_api.task_names()
        self.assertEqual(len(calls), 1)

    async def test_recent_cses_solves_are_listed_by_name(self):
        self.db.add(models.Submission(user_id=self.ana.id, platform="cses", submission_id=1068, problem_key="1068",
                                      verdict="AC", accepted=True, submitted_at=int(time.time())))
        self.db.commit()
        with names({"1068": "Weird Algorithm"}):
            recent = await histories.recent_submissions(self.db, self.ana)
        self.assertEqual(recent[0]["problem"], "Weird Algorithm")


class RememberedTitles(DbTestCase):
    def setUp(self):
        super().setUp()
        self.ana = self.user("ana")
        self.group_, self.assignment = self.group([self.ana])
        self.later = models.Assignment(group_id=self.group_.id, title="B")
        self.db.add(self.later)
        self.db.commit()

    async def test_a_title_typed_before_in_the_group_fills_the_same_problem_added_later(self):
        self.item(self.assignment, "spoj", "problem", "MIXTURES", title="Mixtures (range DP)")
        again = self.item(self.later, "spoj", "problem", "MIXTURES")
        await sync_item(again.id, self.db)
        self.db.expire_all()
        self.assertEqual(self.db.get(models.AssignmentItem, again.id).title, "Mixtures (range DP)")

    async def test_another_groups_titles_are_not_used(self):
        _, elsewhere = self.group([self.user("bob")], name="Other")
        self.item(elsewhere, "spoj", "problem", "MIXTURES", title="Their private note")
        mine = self.item(self.assignment, "spoj", "problem", "MIXTURES")
        await sync_item(mine.id, self.db)
        self.db.expire_all()
        self.assertIsNone(self.db.get(models.AssignmentItem, mine.id).title)

    async def test_a_name_the_judge_gave_in_stored_submissions_is_used(self):
        self.db.add(models.Submission(user_id=self.ana.id, platform="pbinfo", submission_id=1, problem_key="19",
                                      problem_name="BFS", verdict="AC", accepted=True, submitted_at=1))
        self.db.commit()
        item = self.item(self.assignment, "pbinfo", "problem", "19")
        await sync_item(item.id, self.db)
        self.db.expire_all()
        self.assertEqual(self.db.get(models.AssignmentItem, item.id).title, "BFS")


class TypingATitle(SiteTestCase):
    def test_setting_a_title_names_the_untitled_copies_in_the_group_only(self):
        owner = self.make_user("coach")
        gid, _ = self.new_group(owner, "Team")
        other_gid, _ = self.new_group(owner, "Other team")
        from app.database import SessionLocal
        db = SessionLocal()
        a1 = models.Assignment(group_id=gid, title="W1")
        a2 = models.Assignment(group_id=gid, title="W2")
        a3 = models.Assignment(group_id=other_gid, title="X")
        db.add_all([a1, a2, a3])
        db.flush()
        owner_id = db.query(models.User).filter_by(username="coach").one().id
        mk = lambda a, title=None: models.AssignmentItem(assignment_id=a.id, type="problem", platform="spoj",
                                                         external_id="ADASEA", title=title, created_by_id=owner_id)
        first, same_group, named, other_group = mk(a1), mk(a2), mk(a2, "Kept"), mk(a3)
        db.add_all([first, same_group, named, other_group])
        db.commit()
        ids = (a1.id, first.id, same_group.id, named.id, other_group.id)
        db.close()
        aid, first_id, same_id, named_id, other_id = ids
        r = owner.post(f"/assignments/{aid}/items/{first_id}/title", data={"title": "Ada and Island"})
        self.assertEqual(r.status_code, 303)
        db = SessionLocal()
        titles = {i.id: i.title for i in db.query(models.AssignmentItem)}
        db.close()
        self.assertEqual((titles[first_id], titles[same_id], titles[named_id], titles[other_id]),
                         ("Ada and Island", "Ada and Island", "Kept", None))
