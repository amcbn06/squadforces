import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, DeclarativeBase
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./squadforces.db")

if DATABASE_URL.startswith("sqlite"):
    connect_args = {"check_same_thread": False, "timeout": 30}
else:
    connect_args = {}
engine = create_engine(DATABASE_URL, connect_args=connect_args)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def ensure_columns():
    """Additive schema upgrade: create_all skips existing tables, so add columns introduced later.
    Only ever adds a missing column; never drops or rewrites anything."""
    from sqlalchemy import inspect, text
    additions = {
        "groups": {"hints_allowed": "BOOLEAN NOT NULL DEFAULT {false}", "notes_allowed": "BOOLEAN NOT NULL DEFAULT {false}",
                   "resources_allowed": "BOOLEAN NOT NULL DEFAULT {false}", "stars_allowed": "BOOLEAN NOT NULL DEFAULT {false}",
                   "owner_id": "INTEGER", "max_members": "INTEGER", "kind": "VARCHAR(10) NOT NULL DEFAULT 'individual'",
                   "cf_team_id": "VARCHAR(20)", "cf_team_name": "VARCHAR(120)"},
        "assignment_items": {"rating": "INTEGER", "source_url": "VARCHAR(500)", "starred": "BOOLEAN NOT NULL DEFAULT {false}"},
        "contest_problems": {"max_score": "INTEGER", "starred": "BOOLEAN NOT NULL DEFAULT {false}"},
        "users": {"session_version": "INTEGER NOT NULL DEFAULT 0", "last_login_at": "DATETIME", "atc_rating": "INTEGER",
                  "cses_id": "VARCHAR(20)", "last_seen_at": "DATETIME", "pbinfo_handle": "VARCHAR(50)",
                  "infoarena_handle": "VARCHAR(50)"},
        "submissions": {"backfilled": "BOOLEAN NOT NULL DEFAULT {false}"},
        "hints": {
            "kind": "VARCHAR(10) NOT NULL DEFAULT 'hint'",
            "author_id": "INTEGER",
            "time_minutes": "INTEGER",
        },
    }
    false = "0" if engine.dialect.name == "sqlite" else "false"
    insp = inspect(engine)
    with engine.begin() as conn:
        existing_by_table = {}
        for table, columns in additions.items():
            if not insp.has_table(table):
                continue  # create_all makes missing tables complete; nothing to add to
            existing = {c["name"] for c in insp.get_columns(table)}
            existing_by_table[table] = existing
            for name, ddl in columns.items():
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl.format(false=false)}"))
                    if (table, name) == ("groups", "notes_allowed") and "hints_allowed" in existing:
                        # Notes used to be switched on together with hints: a group keeps what it had.
                        conn.execute(text("UPDATE groups SET notes_allowed = hints_allowed"))
        if insp.has_table("submissions"):
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_submissions_recent ON submissions (submitted_at)"))
        if insp.has_table("users"):  # a column added to an existing table has no UNIQUE constraint of its own
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_cses_id ON users (cses_id)"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_pbinfo_handle ON users (pbinfo_handle)"))
        # Older deploys stored solution/hint as a boolean on a since-removed column; fold it into kind.
        if "is_solution" in existing_by_table.get("hints", set()):
            conn.execute(text("UPDATE hints SET kind = 'solution' WHERE is_solution = 1"))


def migrate_groups():
    """One-time, idempotent data step for groups that predate ownership: the admin (id 0) owns them, and each gets
    a member limit (the default, or its current size if larger, so nobody is ever removed). Groups already
    migrated, and new ones, have both set and are left alone."""
    from sqlalchemy import text
    from app.limits import DEFAULT_GROUP_MEMBERS
    with engine.begin() as conn:
        conn.execute(text("UPDATE groups SET owner_id = 0 WHERE owner_id IS NULL"))
        conn.execute(text(
            "UPDATE groups SET max_members = CASE "
            "WHEN (SELECT COUNT(*) FROM group_memberships m WHERE m.group_id = groups.id) > :d "
            "THEN (SELECT COUNT(*) FROM group_memberships m WHERE m.group_id = groups.id) ELSE :d END "
            "WHERE max_members IS NULL"), {"d": DEFAULT_GROUP_MEMBERS})


def migrate_old_links():
    """One-time, idempotent data step for plain links (platform "other") added before the app knew their judge (a
    pbinfo or infoarena problem pasted before those were supported): each one that is now recognised as a problem
    on a known judge becomes an item of that judge, so imports and fetched submissions reach it. The item keeps its
    id, so its marks, hints, notes, star and title stay; it is synced again on the next scheduled run. Links still
    not recognised are left alone, and a link whose problem is already in the same assignment stays a link."""
    import logging
    from app import models
    from app.problems import parse_link
    db = SessionLocal()
    try:
        changed = 0
        for item in db.query(models.AssignmentItem).filter_by(platform="other").all():
            link, _ = parse_link(item.source_url or "")
            if link is None or link.platform == "other" or link.type != item.type:
                continue
            duplicate = db.query(models.AssignmentItem).filter_by(
                assignment_id=item.assignment_id, platform=link.platform, external_id=link.external_id).first()
            if duplicate:
                continue
            item.platform, item.external_id = link.platform, link.external_id
            item.source_url = link.source_url or item.source_url
            item.sync_status, item.last_synced_at = "done", None  # the scheduler picks it up as due
            changed += 1
        db.commit()
        if changed:
            logging.getLogger(__name__).info("Turned %d old plain links into items of their judges", changed)
    finally:
        db.close()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
