"""Regressions for the 2026-11-27 security audit findings."""
import re

from app import models
from app.database import SessionLocal
from tests.test_invites_groups import SiteTestCase


class AuditFixes(SiteTestCase):
    def group_with(self, owner_name, *members):
        owner = self.make_user(owner_name)
        gid, _ = self.new_group(owner, "G")
        clients = {}
        for name in members:
            self.make_user(name, groups=[gid])
            clients[name] = self.login(name)
        r = owner.post("/assignments/new", data={"group_id": gid, "title": "Week"})
        aid = int(re.search(r"/assignments/(\d+)", r.headers["location"]).group(1))
        return owner, gid, aid, clients

    def add_item(self, client, aid, external_id="1"):
        client.post(f"/assignments/{aid}/items/add",
                    data={"item_type": "problem", "platform": "cses", "external_id": external_id})
        db = SessionLocal()
        try:
            return db.query(models.AssignmentItem).filter_by(assignment_id=aid, external_id=external_id).one().id
        finally:
            db.close()

    def test_a_removed_member_cannot_delete_the_items_they_added(self):
        owner, gid, aid, c = self.group_with("olga", "max")
        item = self.add_item(c["max"], aid)
        owner.post(f"/groups/{gid}/members/{self.uid('max')}/remove")
        self.assertEqual(c["max"].post(f"/assignments/{aid}/items/{item}/delete").status_code, 403)
        db = SessionLocal()
        self.assertIsNotNone(db.get(models.AssignmentItem, item))
        db.close()

    def test_an_owner_who_is_no_longer_a_member_cannot_manage_the_group(self):
        owner, gid, aid, c = self.group_with("olga", "max")
        db = SessionLocal()
        db.query(models.GroupMembership).filter_by(group_id=gid, user_id=self.uid("olga")).delete()
        db.commit()
        db.close()
        self.assertEqual(owner.post(f"/groups/{gid}/members/{self.uid('max')}/remove").status_code, 403)
        self.assertIn("max", self.group_row(gid)[2])

    def test_a_deleted_accounts_cookie_and_rows_do_not_pass_to_the_next_account(self):
        owner, gid, aid, c = self.group_with("olga", "mallory")
        item = self.add_item(c["mallory"], aid)
        old_id = self.uid("mallory")
        self.admin.post(f"/admin/users/{old_id}/delete")
        self.make_user("victim")
        self.assertEqual(self.uid("victim"), old_id)                         # SQLite hands the id out again
        r = c["mallory"].get("/profile")
        self.assertEqual(r.status_code, 303)
        self.assertTrue(r.headers["location"].startswith("/login"))          # the old cookie no longer signs anyone in
        db = SessionLocal()
        self.assertIsNone(db.get(models.AssignmentItem, item).created_by_id)  # nothing is inherited
        db.close()
        self.assertEqual(owner.get(f"/assignments/{aid}").status_code, 200)

    def test_only_the_admin_may_run_the_recommend_debug_fetch(self):
        member = self.make_user("max")
        self.assertEqual(member.get("/recommend/debug").status_code, 403)

    def test_wrong_passwords_from_elsewhere_do_not_lock_the_owner_out(self):
        self.make_user("max")
        stranger = self.client_from("198.51.100.66")
        for _ in range(6):
            stranger.post("/login", data={"username": "max", "password": "wrong-pass"})
        self.assertEqual(stranger.post("/login", data={"username": "max", "password": "wrong-pass"}).status_code, 429)
        owner = self.client_from("203.0.113.5")
        self.assertEqual(owner.post("/login", data={"username": "max", "password": "secret-pass1"}).status_code, 303)

    def test_responses_carry_the_security_headers_and_no_api_docs(self):
        r = self.admin.get("/groups/")
        self.assertEqual((r.headers["x-frame-options"], r.headers["x-content-type-options"]), ("DENY", "nosniff"))
        self.assertEqual(self.admin.get("/docs").status_code, 404)
        self.assertEqual(self.admin.get("/openapi.json").status_code, 404)

    def client_from(self, ip):
        from fastapi.testclient import TestClient
        from app.main import app
        return TestClient(app, follow_redirects=False, headers={"x-forwarded-for": ip})
