from datetime import date, datetime

from fastapi import APIRouter, Depends, Request, Form, BackgroundTasks, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.templating import make_templates, render_markdown
from sqlalchemy import or_

from app.models import (
    Group, Assignment, AssignmentItem, ContestProblem, Result, ProblemResult, GroupMembership, Hint, Resource, User,
)
from app.auth import require_auth, can_delete_item, can_manage_group
from app.platforms import registry
from app import audit, problems
from app import sync as sync_svc

router = APIRouter(prefix="/assignments", tags=["assignments"])
templates = make_templates()

MAX_TITLE_LENGTH = 300


def _check_group_access(account, group_id: int, db: Session):
    if account.user_type == "admin":
        return
    if db.query(GroupMembership).filter_by(group_id=group_id, user_id=account.id).first():
        return
    raise HTTPException(status_code=403)


@router.get("/new", response_class=HTMLResponse)
async def new_assignment_form(
    request: Request,
    group_id: int,
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    group = db.get(Group, group_id)
    if not group:
        return HTMLResponse("Group not found", status_code=404)
    _check_group_access(account, group_id, db)
    return templates.TemplateResponse(request,
        "assignments/form.html", {
            "request": request, "group": group, "error": None, "account": account,
            # Starting points for the fields, both editable: the next number and today's date
            "default_title": f"Assignment {db.query(Assignment).filter_by(group_id=group_id).count() + 1}",
            "default_date": date.today().isoformat(),
        }
    )


@router.post("/new")
async def create_assignment(
    request: Request,
    group_id: int = Form(...),
    title: str = Form(...),
    week_start_date: str = Form(""),
    description: str = Form(""),
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    from datetime import date
    group = db.get(Group, group_id)
    if not group:
        return HTMLResponse("Group not found", status_code=404)
    _check_group_access(account, group_id, db)

    parsed_date = None
    if week_start_date.strip():
        try:
            parsed_date = date.fromisoformat(week_start_date.strip())
        except ValueError:
            pass

    assignment = Assignment(
        group_id=group_id,
        title=title.strip(),
        week_start_date=parsed_date,
        description=description.strip() or None,
    )
    db.add(assignment)
    db.flush()
    audit.record(db, request, "assignment.create", actor=account, target_type="assignment", target_id=assignment.id,
                 target_label=assignment.title, group_id=group_id)
    db.commit()
    return RedirectResponse(f"/assignments/{assignment.id}", status_code=303)


@router.get("/{assignment_id}/edit-page", response_class=HTMLResponse)
async def edit_assignment_form(
    request: Request, assignment_id: int, db: Session = Depends(get_db), account=Depends(require_auth)
):
    assignment = db.get(Assignment, assignment_id)
    if not assignment:
        return HTMLResponse("Assignment not found", status_code=404)
    if not can_manage_group(account, assignment.group):  # the group's owner or the admin, same as Delete
        raise HTTPException(status_code=403)
    return templates.TemplateResponse(request,
        "assignments/form.html", {
            "request": request, "group": assignment.group, "assignment": assignment, "error": None,
            "account": account,
        }
    )


@router.post("/{assignment_id}/edit")
async def edit_assignment(
    request: Request,
    assignment_id: int,
    title: str = Form(...),
    week_start_date: str = Form(""),
    description: str = Form(""),
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    assignment = db.get(Assignment, assignment_id)
    if not assignment:
        return HTMLResponse("Assignment not found", status_code=404)
    if not can_manage_group(account, assignment.group):
        raise HTTPException(status_code=403)

    title = title.strip()
    if not title:
        return templates.TemplateResponse(request,
            "assignments/form.html", {
                "request": request, "group": assignment.group, "assignment": assignment,
                "error": "Title is required.", "account": account,
            }, status_code=422,
        )
    if len(title) > MAX_TITLE_LENGTH:
        return templates.TemplateResponse(request,
            "assignments/form.html", {
                "request": request, "group": assignment.group, "assignment": assignment,
                "error": f"Title is too long (max {MAX_TITLE_LENGTH} characters).", "account": account,
            }, status_code=422,
        )

    parsed_date = None
    if week_start_date.strip():
        try:
            parsed_date = date.fromisoformat(week_start_date.strip())
        except ValueError:
            pass

    before = {"title": assignment.title, "week_start_date": str(assignment.week_start_date) if assignment.week_start_date else None,
              "description": assignment.description}
    assignment.title = title
    assignment.week_start_date = parsed_date
    assignment.description = description.strip() or None
    after = {"title": assignment.title, "week_start_date": str(assignment.week_start_date) if assignment.week_start_date else None,
             "description": assignment.description}
    changed = {k: [before[k], after[k]] for k in after if before[k] != after[k]}
    if changed:
        audit.record(db, request, "assignment.edit", actor=account, target_type="assignment", target_id=assignment.id,
                     target_label=assignment.title, group_id=assignment.group_id, details=changed)
    db.commit()
    return RedirectResponse(f"/assignments/{assignment_id}", status_code=303)


@router.get("/{assignment_id}", response_class=HTMLResponse)
async def assignment_detail(
    request: Request,
    assignment_id: int,
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    assignment = db.get(Assignment, assignment_id)
    if not assignment:
        return HTMLResponse("Assignment not found", status_code=404)

    _check_group_access(account, assignment.group_id, db)
    return _render_detail(request, assignment, account, db)


@router.post("/{assignment_id}/delete")
async def delete_assignment(
    request: Request, assignment_id: int, db: Session = Depends(get_db), account=Depends(require_auth)
):
    assignment = db.get(Assignment, assignment_id)
    if not assignment:
        return HTMLResponse("Not found", status_code=404)
    if not can_manage_group(account, assignment.group):  # the group's owner or the admin
        raise HTTPException(status_code=403)
    group_id = assignment.group_id
    audit.record(db, request, "assignment.delete", actor=account, target_type="assignment", target_id=assignment.id,
                 target_label=assignment.title, group_id=group_id, details={"items": len(assignment.items)})
    db.delete(assignment)
    db.commit()
    return RedirectResponse(f"/groups/{group_id}", status_code=303)


@router.post("/{assignment_id}/items/add")
async def add_item(
    request: Request,
    assignment_id: int,
    background_tasks: BackgroundTasks,
    item_type: str = Form(...),
    platform: str = Form(...),
    external_id: str = Form(...),
    title: str = Form(""),
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    assignment = db.get(Assignment, assignment_id)
    if not assignment:
        return HTMLResponse("Assignment not found", status_code=404)

    _check_group_access(account, assignment.group_id, db)

    link, error = problems.parse_form(platform, item_type, external_id)
    if error:
        return _render_detail(request, assignment, account, db, status_code=422, add_error=error)

    item = AssignmentItem(
        assignment_id=assignment_id,
        type=link.type,
        platform=link.platform,
        external_id=link.external_id,
        title=title.strip()[:MAX_TITLE_LENGTH] or None,
        source_url=link.source_url,
        sync_status="pending",
        created_by_id=account.id,
    )
    db.add(item)
    db.flush()
    audit.record(db, request, "item.add", actor=account, target_type="item", target_id=item.id,
                 target_label=link.label, group_id=assignment.group_id,
                 details={"assignment": assignment.title, "platform": link.platform, "kind": link.type})
    db.commit()
    db.refresh(item)

    background_tasks.add_task(_run_sync, item.id)
    db.close()  # end the request's transaction: a background task that writes must not wait on it (SQLite locks the file)

    return RedirectResponse(f"/assignments/{assignment_id}", status_code=303)


@router.post("/{assignment_id}/items/bulk")
async def bulk_add_items(
    request: Request,
    assignment_id: int,
    background_tasks: BackgroundTasks,
    links: str = Form(...),
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    assignment = db.get(Assignment, assignment_id)
    if not assignment:
        return HTMLResponse("Assignment not found", status_code=404)
    _check_group_access(account, assignment.group_id, db)

    parsed, errors = problems.parse_links(links)
    if len(parsed) > problems.MAX_LINKS:
        return _render_detail(
            request, assignment, account, db, status_code=422,
            bulk_text=links,
            bulk_errors=[("", f"Too many links: {len(parsed)} found, the limit is {problems.MAX_LINKS} per submission.")],
        )

    existing = {(i.platform, i.type, i.external_id) for i in assignment.items}
    added, duplicates, new_items = [], [], []
    for p in parsed:
        if (p.platform, p.type, p.external_id) in existing:
            duplicates.append(p.label)
            continue
        item = AssignmentItem(
            assignment_id=assignment_id,
            type=p.type,
            platform=p.platform,
            external_id=p.external_id,
            source_url=p.source_url,
            sync_status="pending",
            created_by_id=account.id,
        )
        db.add(item)
        new_items.append(item)
        added.append(p.label)
    if added:
        audit.record(db, request, "item.add", actor=account, target_type="assignment", target_id=assignment.id,
                     target_label=assignment.title, group_id=assignment.group_id,
                     details={"count": len(added), "bulk": True})
    db.commit()

    for item in new_items:
        background_tasks.add_task(_run_sync, item.id)

    if not errors and not duplicates:
        db.close()  # end the request's transaction: a background task that writes must not wait on it (SQLite locks the file)
        return RedirectResponse(f"/assignments/{assignment_id}", status_code=303)

    db.refresh(assignment)
    response = _render_detail(
        request, assignment, account, db,
        bulk_added=added,
        bulk_duplicates=duplicates,
        bulk_errors=errors,
        bulk_text="\n".join(token for token, _ in errors),
    )
    db.close()  # the page is rendered; release the transaction before the background syncs start
    return response


MAX_HINT_LENGTH = 5000
MAX_TIME_MINUTES = 100_000  # ~69 days; generous upper bound against fat-fingering


def _parse_time_minutes(raw: str) -> tuple[int | None, bool]:
    """Returns (minutes, ok). minutes is None for blank input; ok is False for anything unparseable or out of range."""
    raw = raw.strip()
    if not raw:
        return None, True
    try:
        minutes = int(raw)
    except ValueError:
        return None, False
    if minutes <= 0 or minutes > MAX_TIME_MINUTES:
        return None, False
    return minutes, True


def _hint_redirect(assignment_id: int, target: str, hint_id: int | None = None) -> RedirectResponse:
    """Back to the assignment with the hint panel reopened (and one hint expanded, if given)."""
    url = f"/assignments/{assignment_id}?hint={target}"
    if hint_id:
        url += f"&hl={hint_id}"
    return RedirectResponse(url, status_code=303)


def _hint_target(hint: Hint) -> str:
    return f"i{hint.assignment_item_id}" if hint.assignment_item_id else f"p{hint.contest_problem_id}"


def _hint_owner_item(hint: Hint) -> AssignmentItem:
    return hint.assignment_item or hint.contest_problem.assignment_item


def _can_edit_hint(account, hint: Hint) -> bool:
    if can_manage_group(account, _hint_owner_item(hint).assignment.group):  # the group's owner or the admin
        return True
    return hint.kind == "note" and hint.author_id == account.id


@router.post("/{assignment_id}/hints/preview", response_class=HTMLResponse)
async def preview_hint(
    assignment_id: int,
    text: str = Form(""),
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    """The Markdown editor's Preview tab for hints, solutions and notes: `text` as it will be shown, through the same
    renderer the page uses. It writes nothing, and is open to whoever may write something here: anyone in the group
    while notes are on, and the group's owner (or the admin) while hints are."""
    assignment = db.get(Assignment, assignment_id)
    if not assignment:
        return HTMLResponse("Assignment not found", status_code=404)
    _check_group_access(account, assignment.group_id, db)
    group = assignment.group
    if not (group.notes_allowed or (group.hints_allowed and can_manage_group(account, group))):
        raise HTTPException(status_code=403)
    return HTMLResponse(str(render_markdown(text.replace("\r\n", "\n").strip()[:MAX_HINT_LENGTH])))


@router.post("/{assignment_id}/hints/add")
async def add_hint(
    assignment_id: int,
    target: str = Form(...),
    text: str = Form(""),  # blank is ignored below, not rejected as a 422
    is_solution: str = Form(""),
    time_minutes: str = Form(""),
    entry: str = Form("", alias="kind"),
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    assignment = db.get(Assignment, assignment_id)
    if not assignment:
        return HTMLResponse("Assignment not found", status_code=404)
    _check_group_access(account, assignment.group_id, db)
    group = assignment.group
    if not (group.hints_allowed or group.notes_allowed):
        raise HTTPException(status_code=400, detail="Hints and notes are not enabled for this group.")

    kind, raw_id = target[:1], target[1:]
    if kind not in ("i", "p") or not raw_id.isdigit():
        return HTMLResponse("Bad hint target", status_code=400)
    target_id = int(raw_id)

    text = text.replace("\r\n", "\n").strip()
    if not text:
        return _hint_redirect(assignment_id, target)
    if len(text) > MAX_HINT_LENGTH:
        raise HTTPException(status_code=400, detail=f"Hint is too long (max {MAX_HINT_LENGTH} characters).")

    # The group's owner (or the admin) chooses what to add: a hint, a solution or a note, each with its own button.
    # A form that names no kind is the older one: a hint, or a solution if it was ticked. Everyone else can only
    # ever leave a note, whatever they post.
    wants_note = entry == "note" or not can_manage_group(account, assignment.group)
    if wants_note and not group.notes_allowed:
        raise HTTPException(status_code=400, detail="Notes are not enabled for this group.")
    if not wants_note and not group.hints_allowed:
        raise HTTPException(status_code=400, detail="Hints are not enabled for this group.")
    if wants_note:
        entry_kind = "note"
        author_id = account.id  # a note carries its author and how long it took
        minutes, minutes_ok = _parse_time_minutes(time_minutes)
        if not minutes_ok:
            raise HTTPException(status_code=400, detail="Time to solve must be a whole number of minutes.")
    else:
        entry_kind = "solution" if (is_solution or entry == "solution") else "hint"
        author_id = None
        minutes = None

    if kind == "i":
        item = db.get(AssignmentItem, target_id)
        if not item or item.assignment_id != assignment_id or item.type != "problem":
            return HTMLResponse("Problem not found", status_code=404)
        hint = Hint(assignment_item_id=item.id, text=text, kind=entry_kind, author_id=author_id, time_minutes=minutes)
    else:
        cp = db.get(ContestProblem, target_id)
        if not cp or cp.assignment_item.assignment_id != assignment_id:
            return HTMLResponse("Problem not found", status_code=404)
        hint = Hint(contest_problem_id=cp.id, text=text, kind=entry_kind, author_id=author_id, time_minutes=minutes)
    db.add(hint)
    db.commit()
    return _hint_redirect(assignment_id, target, hint.id)


@router.post("/{assignment_id}/hints/{hint_id}/edit")
async def edit_hint(
    assignment_id: int,
    hint_id: int,
    text: str = Form(""),
    is_solution: str = Form(""),
    time_minutes: str = Form(""),
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    hint = db.get(Hint, hint_id)
    if not hint:
        return RedirectResponse(f"/assignments/{assignment_id}", status_code=303)
    owner_item = _hint_owner_item(hint)
    if owner_item.assignment_id != assignment_id:
        return HTMLResponse("Hint not found", status_code=404)
    _check_group_access(account, owner_item.assignment.group_id, db)
    if not _can_edit_hint(account, hint):
        raise HTTPException(status_code=403, detail="You can only edit your own notes.")

    text = text.replace("\r\n", "\n").strip()
    if len(text) > MAX_HINT_LENGTH:
        raise HTTPException(status_code=400, detail=f"Hint is too long (max {MAX_HINT_LENGTH} characters).")
    if text:
        hint.text = text
        # Only a manager-written hint/solution can be re-toggled; a note always stays a note.
        if can_manage_group(account, owner_item.assignment.group) and hint.kind != "note":
            hint.kind = "solution" if is_solution else "hint"
        if hint.kind == "note":
            minutes, minutes_ok = _parse_time_minutes(time_minutes)
            if not minutes_ok:
                raise HTTPException(status_code=400, detail="Time to solve must be a whole number of minutes.")
            hint.time_minutes = minutes
        db.commit()
    return _hint_redirect(assignment_id, _hint_target(hint), hint.id)


@router.post("/{assignment_id}/hints/{hint_id}/delete")
async def delete_hint(
    assignment_id: int,
    hint_id: int,
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    hint = db.get(Hint, hint_id)
    if not hint:
        return RedirectResponse(f"/assignments/{assignment_id}", status_code=303)
    owner_item = _hint_owner_item(hint)
    if owner_item.assignment_id != assignment_id:
        return HTMLResponse("Hint not found", status_code=404)
    _check_group_access(account, owner_item.assignment.group_id, db)
    if not _can_edit_hint(account, hint):
        raise HTTPException(status_code=403, detail="You can only delete your own notes.")
    target = _hint_target(hint)
    db.delete(hint)
    db.commit()
    return _hint_redirect(assignment_id, target)


MAX_RESOURCE_LENGTH = 2000
MAX_RESOURCES = 50  # per assignment


def _resources_redirect(assignment_id: int) -> RedirectResponse:
    return RedirectResponse(f"/assignments/{assignment_id}?resources=1", status_code=303)


def _managed_assignment_with_resources(db: Session, account, assignment_id: int) -> Assignment:
    """The assignment, once the caller may write its resources: the group's owner or the admin, and only while the
    group has resources switched on."""
    assignment = db.get(Assignment, assignment_id)
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    if not can_manage_group(account, assignment.group):
        raise HTTPException(status_code=403)
    if not assignment.group.resources_allowed:
        raise HTTPException(status_code=400, detail="Resources are not enabled for this group.")
    return assignment


def _clean_resource_text(text: str) -> str:
    text = text.replace("\r\n", "\n").strip()
    if len(text) > MAX_RESOURCE_LENGTH:
        raise HTTPException(status_code=400, detail=f"Resource is too long (max {MAX_RESOURCE_LENGTH} characters).")
    return text


@router.post("/{assignment_id}/resources/preview", response_class=HTMLResponse)
async def preview_resource(
    assignment_id: int,
    text: str = Form(""),
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    """The Markdown editor's Preview tab: `text` as it will be shown, through the same renderer the page uses. It
    writes nothing, and is open to whoever may write resources (anyone else has no editor to preview from)."""
    _managed_assignment_with_resources(db, account, assignment_id)
    return HTMLResponse(str(render_markdown(text.replace("\r\n", "\n").strip()[:MAX_RESOURCE_LENGTH])))


@router.post("/{assignment_id}/resources/add")
async def add_resource(
    request: Request,
    assignment_id: int,
    text: str = Form(""),  # blank is ignored below, not rejected as a 422
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    assignment = _managed_assignment_with_resources(db, account, assignment_id)
    text = _clean_resource_text(text)
    if not text:
        return _resources_redirect(assignment_id)
    if len(assignment.resources) >= MAX_RESOURCES:
        raise HTTPException(status_code=400, detail=f"At most {MAX_RESOURCES} resources per assignment.")
    db.add(Resource(assignment_id=assignment.id, text=text))
    audit.record(db, request, "assignment.resource_add", actor=account, target_type="assignment",
                 target_id=assignment.id, target_label=assignment.title, group_id=assignment.group_id,
                 details={"text": text[:120]})
    db.commit()
    return _resources_redirect(assignment_id)


@router.post("/{assignment_id}/resources/{resource_id}/edit")
async def edit_resource(
    request: Request,
    assignment_id: int,
    resource_id: int,
    text: str = Form(""),
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    assignment = _managed_assignment_with_resources(db, account, assignment_id)
    resource = db.get(Resource, resource_id)
    text = _clean_resource_text(text)
    # An emptied entry is left as it was (removing is the delete button's job), same as editing a hint.
    if resource and resource.assignment_id == assignment.id and text and text != resource.text:
        audit.record(db, request, "assignment.resource_edit", actor=account, target_type="assignment",
                     target_id=assignment.id, target_label=assignment.title, group_id=assignment.group_id,
                     details={"from": resource.text[:120], "to": text[:120]})
        resource.text = text
        db.commit()
    return _resources_redirect(assignment_id)


@router.post("/{assignment_id}/resources/{resource_id}/delete")
async def delete_resource(
    request: Request,
    assignment_id: int,
    resource_id: int,
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    assignment = _managed_assignment_with_resources(db, account, assignment_id)
    resource = db.get(Resource, resource_id)
    if resource and resource.assignment_id == assignment.id:
        audit.record(db, request, "assignment.resource_delete", actor=account, target_type="assignment",
                     target_id=assignment.id, target_label=assignment.title, group_id=assignment.group_id,
                     details={"text": resource.text[:120]})
        db.delete(resource)
        db.commit()
    return _resources_redirect(assignment_id)


@router.post("/{assignment_id}/stars")
async def set_star(
    request: Request,
    assignment_id: int,
    target: str = Form(""),
    starred: str = Form(""),
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    """Star or unstar one problem (`target` is 'i<item id>' for a standalone problem, 'p<contest problem id>' for one
    inside a contest, the same keys the hints use). Only the group's owner or the admin, and only while the group has
    stars switched on. `starred` is the state wanted, not a flip, so repeating a request changes nothing."""
    assignment = db.get(Assignment, assignment_id)
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    if not can_manage_group(account, assignment.group):
        raise HTTPException(status_code=403)
    if not assignment.group.stars_allowed:
        raise HTTPException(status_code=400, detail="Stars are not enabled for this group.")
    kind, raw_id = target[:1], target[1:]
    if kind not in ("i", "p") or not raw_id.isdigit():
        raise HTTPException(status_code=400, detail="Bad star target")
    if kind == "i":
        row = db.get(AssignmentItem, int(raw_id))
        if not row or row.assignment_id != assignment_id or row.type != "problem":
            raise HTTPException(status_code=404, detail="Problem not found")
        title = row.display_title
    else:
        row = db.get(ContestProblem, int(raw_id))
        if not row or row.assignment_item.assignment_id != assignment_id:
            raise HTTPException(status_code=404, detail="Problem not found")
        title = f"{row.index}. {row.name}"
    want = starred == "1"
    if row.starred != want:
        row.starred = want
        audit.record(db, request, "assignment.star" if want else "assignment.unstar", actor=account,
                     target_type="assignment", target_id=assignment.id, target_label=assignment.title,
                     group_id=assignment.group_id, details={"problem": title[:120]})
        db.commit()
    return JSONResponse({"starred": row.starred})


@router.post("/{assignment_id}/items/{item_id}/solved")
async def set_manual_solved(
    assignment_id: int,
    item_id: int,
    user_id: int = Form(...),
    solved: str = Form("1"),
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    """Mark or unmark a problem as solved where status can't be fetched (CSES, Codeforces EDU)."""
    item = db.get(AssignmentItem, item_id)
    if not item or item.assignment_id != assignment_id:
        return HTMLResponse("Item not found", status_code=404)
    group_id = item.assignment.group_id
    _check_group_access(account, group_id, db)
    if not item.manual_status:
        raise HTTPException(status_code=400, detail="Solve status for this problem is tracked automatically.")
    if not can_manage_group(account, item.assignment.group) and user_id != account.id:
        raise HTTPException(status_code=403, detail="You can only mark your own progress.")
    if not db.query(GroupMembership).filter_by(group_id=group_id, user_id=user_id).first():
        raise HTTPException(status_code=400, detail="That user is not a member of this group.")
    target = db.get(User, user_id)
    if target is not None and registry.for_item(item).locked_status(item, target, False) is not None:
        # their status here comes from data they imported (CSES), so a mark by hand would only be overwritten
        raise HTTPException(status_code=400, detail="This comes from their import, so it can't be marked by hand.")

    result = db.query(Result).filter_by(assignment_item_id=item.id, user_id=user_id).first()
    if solved == "1":
        if not result:
            result = Result(assignment_item_id=item.id, user_id=user_id)
            db.add(result)
        result.solved = True
        result.last_synced_at = datetime.utcnow()
    elif result:
        db.delete(result)  # no row means "not marked", which the matrix shows as unknown rather than "not solved"
    db.commit()
    return RedirectResponse(f"/assignments/{assignment_id}#item-{item_id}", status_code=303)


@router.post("/{assignment_id}/items/{item_id}/title")
async def set_item_title(
    assignment_id: int,
    item_id: int,
    title: str = Form(""),
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    """Set or clear the title of a manual-status problem (its title can't be looked up)."""
    item = db.get(AssignmentItem, item_id)
    if not item or item.assignment_id != assignment_id:
        return HTMLResponse("Item not found", status_code=404)
    _check_group_access(account, item.assignment.group_id, db)
    if not item.manual_status:
        raise HTTPException(status_code=400, detail="This problem's title is filled in automatically.")
    if not can_delete_item(account, item):
        raise HTTPException(status_code=403, detail="You can only rename items you added.")
    item.title = title.strip()[:MAX_TITLE_LENGTH] or None
    if item.title:  # typed once: the same problem elsewhere in the group that has no title yet gets it too
        unnamed = (
            db.query(AssignmentItem)
            .join(Assignment, Assignment.id == AssignmentItem.assignment_id)
            .filter(Assignment.group_id == item.assignment.group_id, AssignmentItem.id != item.id,
                    AssignmentItem.platform == item.platform, AssignmentItem.type == item.type,
                    AssignmentItem.external_id == item.external_id, AssignmentItem.title.is_(None))
            .all()
        )
        for other in unnamed:
            other.title = item.title
    db.commit()
    return RedirectResponse(f"/assignments/{assignment_id}#item-{item_id}", status_code=303)


@router.post("/{assignment_id}/items/{item_id}/delete")
async def delete_item(
    request: Request,
    assignment_id: int,
    item_id: int,
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    item = db.get(AssignmentItem, item_id)
    if item and item.assignment_id == assignment_id:
        _check_group_access(account, item.assignment.group_id, db)  # someone who left the group can't remove its items
        if not can_delete_item(account, item):
            raise HTTPException(status_code=403, detail="You can only remove items you added.")
        audit.record(db, request, "item.delete", actor=account, target_type="item", target_id=item.id,
                     target_label=item.display_title, group_id=item.assignment.group_id,
                     details={"assignment": item.assignment.title, "platform": item.platform})
        db.delete(item)
        db.commit()
    return RedirectResponse(f"/assignments/{assignment_id}", status_code=303)


@router.post("/{assignment_id}/sync")
async def sync_assignment(
    assignment_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    assignment = db.get(Assignment, assignment_id)
    if not assignment:
        return HTMLResponse("Not found", status_code=404)
    _check_group_access(account, assignment.group_id, db)
    for item in assignment.items:
        background_tasks.add_task(_run_sync, item.id)
    db.close()  # end the request's transaction: a background task that writes must not wait on it (SQLite locks the file)
    return RedirectResponse(f"/assignments/{assignment_id}", status_code=303)


@router.post("/{assignment_id}/items/{item_id}/sync")
async def sync_item(
    assignment_id: int,
    item_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    account=Depends(require_auth),
):
    item = db.get(AssignmentItem, item_id)
    if item and item.assignment_id == assignment_id:
        _check_group_access(account, item.assignment.group_id, db)
        background_tasks.add_task(_run_sync, item.id)
    db.close()  # end the request's transaction: a background task that writes must not wait on it (SQLite locks the file)
    return RedirectResponse(f"/assignments/{assignment_id}", status_code=303)


# --- Helpers ---

_HINT_KIND_ORDER = {"hint": 0, "note": 1, "solution": 2}


def _hints_map(assignment, db: Session, account, group) -> dict[str, list[dict]]:
    """Hints keyed by 'i<item id>' (standalone problem) or 'p<contest problem id>'."""
    item_ids = [i.id for i in assignment.items if i.type == "problem"]
    cp_ids = [cp.id for i in assignment.items for cp in i.contest_problems]
    if not item_ids and not cp_ids:
        return {}
    hints = (
        db.query(Hint)
        .filter(or_(Hint.assignment_item_id.in_(item_ids), Hint.contest_problem_id.in_(cp_ids)))
        .order_by(Hint.id)
        .all()
    )
    result: dict[str, list[dict]] = {}
    for h in hints:
        if not (group.notes_allowed if h.kind == "note" else group.hints_allowed):
            continue  # hints and notes are switched on and off separately
        result.setdefault(_hint_target(h), []).append({
            "id": h.id,
            "text": h.text,
            "html": str(render_markdown(h.text)),  # what readers see; the page's own renderer, so it is as safe as it
            "kind": h.kind,
            "author": h.author.username if h.author_id else None,
            "time_minutes": h.time_minutes,
            "can_edit": _can_edit_hint(account, h),
        })
    for entries in result.values():
        entries.sort(key=lambda e: (_HINT_KIND_ORDER[e["kind"]], e["id"]))  # hints, then notes, solutions last
    return result


def _render_detail(request: Request, assignment, account, db: Session, status_code: int = 200, **extra):
    group = assignment.group
    members = [m.user for m in group.memberships]
    return templates.TemplateResponse(request,
        "assignments/detail.html",
        {
            "request": request,
            "assignment": assignment,
            "group": group,
            "members": members,
            "items": assignment.items,
            "matrix": _build_matrix(assignment.items, members, db),
            "hints_map": _hints_map(assignment, db, account, group) if (group.hints_allowed or group.notes_allowed) else {},
            "account": account,
            "can_manage": can_manage_group(account, group),
            **extra,
        },
        status_code=status_code,
    )


def _build_matrix(items, members, db: Session) -> list[dict]:
    rows = []
    for item in items:
        cells = []
        for user in members:
            result = (
                db.query(Result)
                .filter_by(assignment_item_id=item.id, user_id=user.id)
                .first()
            )
            problem_results: dict = {}
            live_count = virtual_count = upsolve_count = standalone_count = attempted_count = 0
            for cp in item.contest_problems:
                pr = (
                    db.query(ProblemResult)
                    .filter_by(contest_problem_id=cp.id, user_id=user.id)
                    .first()
                )
                problem_results[cp.id] = pr
                if pr:
                    if pr.solve_type == "live":
                        live_count += 1
                    elif pr.solve_type == "virtual":
                        virtual_count += 1
                    elif pr.solve_type == "upsolving":
                        upsolve_count += 1
                    elif pr.solve_type == "standalone":
                        standalone_count += 1
                    elif not pr.solved and pr.attempts:
                        attempted_count += 1
            cells.append({
                "user": user,
                "result": result,
                "problem_results": problem_results,
                "live_count": live_count,
                "virtual_count": virtual_count,
                "upsolve_count": upsolve_count,
                "standalone_count": standalone_count,
                "attempted_count": attempted_count,
            })
        rows.append({"item": item, "cells": cells})
    return rows


async def _run_sync(item_id: int) -> None:
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        await sync_svc.sync_item(item_id, db)
    finally:
        db.close()
