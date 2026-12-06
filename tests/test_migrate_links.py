"""Plain links added before their judge was supported become items of that judge once, keeping everything on them."""
from app import models
from app.database import migrate_old_links
from tests.support import DbTestCase


class OldLinks(DbTestCase):
    def link(self, assignment, url, title=None):
        from app.platforms.other import link_for
        parsed = link_for(url)
        return self.item(assignment, "other", "problem", parsed.external_id, title=title, source_url=url)

    def test_recognised_links_change_judge_and_keep_their_marks_and_title(self):
        ana = self.user("ana")
        _, assignment = self.group([ana])
        pb = self.link(assignment, "https://www.pbinfo.ro/probleme/19/bfs", title="BFS #19")
        ia = self.link(assignment, "https://infoarena.ro/problema/apm")
        cc = self.link(assignment, "https://www.codechef.com/AMR18ROL/problems/MARTING1")
        sp = self.link(assignment, "https://www.spoj.com/problems/ADASEA/")
        uva = self.link(assignment, "https://onlinejudge.org/index.php?option=com_onlinejudge&page=show_problem&problem=3904")
        vj = self.link(assignment, "https://vjudge.net/")
        self.db.add(models.Result(assignment_item_id=pb.id, user_id=ana.id, solved=True))
        self.db.commit()

        migrate_old_links()
        migrate_old_links()  # a second run finds nothing left to do
        self.db.expire_all()

        got = {i.id: (i.platform, i.external_id) for i in self.db.query(models.AssignmentItem)}
        self.assertEqual(got[pb.id], ("pbinfo", "19"))
        self.assertEqual(got[ia.id], ("infoarena", "apm"))
        self.assertEqual(got[cc.id], ("codechef", "MARTING1"))
        self.assertEqual(got[sp.id], ("spoj", "ADASEA"))
        self.assertEqual(got[uva.id][0], "other")
        self.assertEqual(got[vj.id][0], "other")
        pb = self.db.get(models.AssignmentItem, pb.id)
        self.assertEqual((pb.title, pb.sync_status, pb.last_synced_at), ("BFS #19", "done", None))
        self.assertTrue(self.db.query(models.Result).filter_by(assignment_item_id=pb.id, user_id=ana.id).one().solved)

    def test_a_link_whose_problem_is_already_in_the_assignment_stays_a_link(self):
        _, assignment = self.group([self.user("ana")])
        self.item(assignment, "infoarena", "problem", "apm")
        old = self.link(assignment, "https://www.infoarena.ro/problema/apm")
        migrate_old_links()
        self.db.expire_all()
        self.assertEqual(self.db.get(models.AssignmentItem, old.id).platform, "other")
