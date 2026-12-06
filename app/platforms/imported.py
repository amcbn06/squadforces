"""Results for judges whose progress a member imports from their own browser (CSES, pbinfo) instead of the app
fetching it: the import is stored as submissions, and this turns those into the `Result` rows of the items that
name the imported problems."""
from __future__ import annotations

from datetime import datetime

from app import models


def sync_results(db, item, users, platform_key: str) -> None:
    """Make `item`'s (one problem on `platform_key`) results of `users`, all of whom imported their progress there,
    match that import: solved where it has an accepted submission for the problem, no row where it doesn't (the
    judge is the source of truth for them, so a stale mark made by hand is replaced by what the import says)."""
    if item.type != "problem" or item.platform != platform_key or not users:
        return
    ids = [u.id for u in users]
    first: dict[int, models.Submission] = {}
    rows = (
        db.query(models.Submission)
        .filter(models.Submission.user_id.in_(ids), models.Submission.platform == platform_key,
                models.Submission.problem_key == item.external_id, models.Submission.accepted.is_(True))
        .order_by(models.Submission.submitted_at)
        .all()
    )
    for row in rows:
        first.setdefault(row.user_id, row)
    for user_id in ids:
        result = db.query(models.Result).filter_by(assignment_item_id=item.id, user_id=user_id).first()
        row = first.get(user_id)
        if row is None:
            if result is not None:
                db.delete(result)  # no row means "not marked", which the matrix shows as not solved here
            continue
        if result is None:
            result = models.Result(assignment_item_id=item.id, user_id=user_id)
            db.add(result)
        result.solved = True
        if result.solve_time is None and not row.backfilled:  # a backfilled row only says "before we started looking"
            result.solve_time = datetime.utcfromtimestamp(row.submitted_at)
        result.last_synced_at = datetime.utcnow()


def items_of_member(db, user, platform_key: str) -> list:
    """Every problem item on `platform_key` in the groups `user` belongs to."""
    return (
        db.query(models.AssignmentItem)
        .join(models.Assignment, models.Assignment.id == models.AssignmentItem.assignment_id)
        .join(models.GroupMembership, models.GroupMembership.group_id == models.Assignment.group_id)
        .filter(models.GroupMembership.user_id == user.id, models.AssignmentItem.platform == platform_key,
                models.AssignmentItem.type == "problem")
        .all()
    )
