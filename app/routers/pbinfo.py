"""The pbinfo import page and the endpoint the page posts to (see app/pbinfo_import.py for what it does and why)."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session

from app import audit, models, pbinfo_import
from app.auth import require_auth
from app.database import get_db
from app.templating import make_templates

router = APIRouter(prefix="/pbinfo", tags=["pbinfo"])
templates = make_templates()


@router.get("", response_class=HTMLResponse)
async def pbinfo_page(request: Request, db: Session = Depends(get_db), account=Depends(require_auth)):
    state = db.query(models.SubmissionSync).filter_by(user_id=account.id, platform=pbinfo_import.PLATFORM).first()
    solved = (db.query(models.Submission.problem_key)
              .filter_by(user_id=account.id, platform=pbinfo_import.PLATFORM, accepted=True).distinct().count())
    return templates.TemplateResponse(request, "pbinfo.html", {
        "request": request, "account": account, "handle": account.pbinfo_handle, "solved": solved,
        "submissions": state.submission_count if state and account.pbinfo_handle else 0,
        "last_import": state.last_synced_at if state else None,
    })


@router.post("/import")
async def import_history(request: Request, db: Session = Depends(get_db), account=Depends(require_auth)):
    """JSON in: {"handle": "ana", "rows": [["2026-12-06", 1636, 100], ...], "names": {"1636": "Cifre15"}}.
    JSON out: what was recorded, or {"error": ...}."""
    if account.user_type == "admin":
        raise HTTPException(status_code=403, detail="The admin account has no pbinfo history to import.")
    try:
        data = await request.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return JSONResponse({"error": "That request wasn't understood."}, status_code=400)
    try:
        result = await pbinfo_import.import_history(db, account, data.get("handle"), data.get("rows"), data.get("names"))
    except pbinfo_import.ImportRejected as rejected:
        db.commit()  # keeps the attempt time, which is what the cooldown reads; nothing else was written
        return JSONResponse({"error": rejected.message}, status_code=rejected.status)
    audit.record(db, request, "pbinfo.import", actor=account, target_type="user", target_id=account.id,
                 target_label=account.username,
                 details={"pbinfo": result.handle, "submissions": result.submissions, "solved": result.solved,
                          "new": result.new})
    db.commit()
    return JSONResponse({"handle": result.handle, "submissions": result.submissions, "solved": result.solved,
                         "new": result.new})
