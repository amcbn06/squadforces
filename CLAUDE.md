# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the app

```bash
pip install -r requirements.txt
python run.py
```

App runs at `http://localhost:8000`. The SQLite database (`squadforces.db`) is created automatically on first startup via SQLAlchemy's `create_all`. To reset the DB, delete the file and restart.

Initial admin password: set in `.env` as `ADMIN_PASSWORD` (default `squadforces2024` locally; a deployed instance, i.e. with `RAILWAY_ENVIRONMENT` set, refuses to start without it, and without `SECRET_KEY`). It only seeds the admin account when the database is first created; after that, change it from the **Password** link in the nav (`/account/password`), and editing `ADMIN_PASSWORD` has no effect.

## Architecture

**Single-process FastAPI app** — no build step, no separate frontend. Templates are server-rendered Jinja2; interactivity comes from HTMX (dropdowns, expand/collapse) and Alpine.js (local toggle state). No React, no JS bundler.

### Request flow

1. Browser hits a FastAPI route in `app/routers/groups.py` or `app/routers/assignments.py`
2. Route checks auth via `Depends(require_auth)` → `app/auth.py` (signed session cookie)
3. Route renders a Jinja2 template from `app/templates/`
4. On item add, a `BackgroundTasks` task calls `app/sync.py::sync_item()`, which refreshes the members' stored submissions and derives the item's results from them

### Key data flow: the submission store

Judges are only ever asked for *a user's submissions*, once, and every contest/problem status is then read from the database:

- `app/submissions.py` — the store. `refresh_user(db, user, platform)` mirrors a user's whole history on one platform into the `submissions` table and afterwards only fetches what is newer than the newest stored submission (plus anything the judge hadn't finished grading). `submission_syncs` records when each user/platform was last refreshed; changing a handle resets that user's copy; rating history lives in `rating_entries`. Reads: `for_contest`, `for_problem`, `for_problems`.
- `app/sync.py` — `sync_item(item_id, db)`: refresh the members' stores (skipped if the copy is < 90 s old), then call the item's platform module to fill in titles / problem lists and derive `Result` / `ProblemResult` rows. `AssignmentItem.sync_status` tracks `pending → syncing → done | error | not_started`. Sync is idempotent.
- The live / virtual / upsolved classification is `classify_contest()` in `app/platforms/cf.py` (participant type from the stored submissions) and `app/platforms/atc.py` (submission time vs the contest window). `tests/test_classify.py` checks both against the pre-store implementation (`tests/legacy_reference.py`).

### Platforms and problem detection

- `app/problems.py` — the universal switch. `detect_source(token)` is a chain of `if`s (CF, CF EDU, CF gym, AtCoder, Kilonova, CSES, pbinfo, infoarena, SPOJ, CodeChef, default = unknown link); `parse_link` / `parse_links` (bulk paste) / `parse_form` (the add-item form) turn input into a `ParsedLink`.
- `app/platforms/<name>.py` — everything specific to one judge, as a `Platform` subclass (see `app/platforms/base.py`): its links (`parse_url`, `parse_bare`, `parse_form`), how it is displayed (`item_url`, `problem_url`, icon, `manual_status`, `default_title`, and for the profile's recent-submissions list `submission_url`, `submission_problem_url`, `submission_problem_label`, `fetch_problem_names` where submissions carry no title), how its submissions are fetched (`fetch_submissions`, `fetch_rating_history`) and how an item's results are derived (`sync_item`). `registry.py` lists them; templates get `platform_of`, `item_url`, `problem_url` from `app/templating.py`, so there are no per-platform `if`s in templates.
- `app/scraper/` — only the HTTP calls (`codeforces.py`, `atcoder.py` via kenkoooo + atcoder.jp rating history, `kilonova.py`, `infoarena.py` from the public monitor). Codeforces requests are serialized and spaced 2.1 s apart.
- Manual platforms have no API: `cses`, `pbinfo`, `infoarena`, `spoj`, `codechef` and `other` (any http(s) link, shown with a "?" icon) — plus Codeforces EDU problems. Members mark these solved themselves, except where the app knows better for a member: CSES and pbinfo can be imported (see "CSES progress import", "pbinfo history import"), and infoarena is read from its monitor for members with an infoarena handle (see "infoarena").

### Database

SQLAlchemy ORM with SQLite (switchable to PostgreSQL by changing `DATABASE_URL` in `.env`). All models are in `app/models.py`. No Alembic migrations yet — schema is managed via `Base.metadata.create_all` at startup (fine for SQLite, needs Alembic before a Postgres deploy).

Central entities:
- `AssignmentItem` — one contest or standalone problem attached to an `Assignment`
- `ContestProblem` — problems within a contest, auto-populated on sync
- `Submission` — one row per judge submission per user (a team submission is stored for each member); `SubmissionSync` — per user/platform refresh state; `RatingEntry` — rated-contest history
- `Result` — one row per (user, item): contest rank/rating/score or problem solved/unsolved (derived from the store, or set by hand for manual platforms)
- `ProblemResult` — one row per (user, problem-within-contest): solved bool, solve type, attempts

Existing databases get new columns through `ensure_columns()` in `app/database.py` (additive `ALTER TABLE ADD COLUMN`); new tables come from `create_all`; one-time data steps go in idempotent functions called right after it (`migrate_groups()`; `migrate_old_links()` turns plain `other` links that `parse_link` now recognises, such as pbinfo or infoarena problems pasted before those were supported, into items of their judge, keeping the item id and so its marks, hints and title, unless that problem is already in the same assignment).

### Groups, ownership and invites

- A `Group` has an `owner_id` (the admin, id 0, for groups made before ownership existed) and a `max_members`. `can_manage_group(account, group)` in `app/auth.py` (owner or admin) gates removing members, writing hints/solutions, deleting assignments, editing/deleting the group and making invite links. Any signed-in `user`-type account may create groups until it owns `MAX_GROUPS_PER_USER` (5); students may not; the admin is exempt. Limits live in `app/limits.py`.
- Only the admin can add someone by username (`/groups/<id>/members/add`, ignoring the member limit); everyone else joins by accepting an invite link. Members can leave; an owner can't (the admin can transfer ownership).
- `app/invites.py` + `app/routers/invites.py`: one `Invite` shape for platform invites (admin; create an account, optionally joining a group) and group invites (owner or admin; an existing account joins; an admin-made one can also allow sign-up). Only the token's SHA-256 is stored; the link is shown once (session flash). `redeem()` is atomic. Registration (`/register`) needs a valid invite unless `ALLOW_OPEN_REGISTRATION` is set.

### Team groups

A group is for **individual users** or for **one ICPC team**: `Group.kind` is `"individual"` (the default, so existing groups are unchanged) or `"team"`, chosen on the new-group form and never changed afterwards (the edit form only states it; a posted `kind` is ignored). A team group's member limit is `limits.TEAM_SIZE` (3) whatever is posted, and not even the admin's add-member form can exceed it; people join it through the ordinary invite links, so the usual full-group checks apply. Creating one counts towards the same `MAX_GROUPS_PER_USER` as any group. A person may be in several team groups.

`app/teams.py` holds the logic and `routers/groups.py::_team_context()` feeds the "Team on Codeforces" box of `groups/detail.html` (shown only for team groups). Codeforces already stores a team submission for each member with `team_id` / `team_name`, so nothing is fetched for a team:

- **Finding the team.** `candidates()` lists the team ids in the members' stored submissions, `detect()` returns one only when it is shared by at least two members and by strictly more of them than any other (one member, or a tie between two teams the same people were in, is not enough), and `auto_link()` links an unlinked team group to it. That runs on **every GET of the group page** (a small, idempotent side effect: the submissions may have finished loading since the last visit) and is audited as `group.team_link` with `auto: true`. The owner or admin can also link by hand (`POST /groups/{id}/team/link`, a team number or a link containing it, `parse_team_id()`), which replaces any earlier link, or pick one of the found candidates; there is no unlink, only a change. `Group.cf_team_id` / `cf_team_name` hold it.
- **What the team did.** `participations()` merges the members' rows with that `team_id` by `submission_id` (a team submission is stored once per member). Gym standings need a login on Codeforces, so the ICPC score is **computed**: per problem the minute of the first accepted submission plus 20 minutes for each wrong attempt before it; compile errors (`CE`) and judge failures (`FL`) cost nothing, submissions still being judged are not scored, anything after the accepted one is ignored. Rows belong to one attempt when their implied start (`submitted_at - relative_seconds`) agrees within 2 minutes, which tells repeated virtuals apart; `VIRTUAL`, `CONTESTANT` and `OUT_OF_COMPETITION` attempts are listed as virtual, live and unofficial. Submissions sent outside a contest (`PRACTICE`, relative time 2147483647) are upsolving, shown as "upsolved afterwards" on the newest attempt. Whether compile errors really cost nothing in Codeforces' ICPC scoring should be checked against a real standings page.
- **Around it.** `team_rating()` averages the members' effective Codeforces ratings (an unrated linked member counts as the 800 floor); `recommendations()` is the Recommend engine at that rating with the members pooled and the "not attempted" filter, so it suggests contests none of them has touched, and the box links to the Recommend page with all members ticked; `contest_info()` reads the gym's name and duration from the cached public gym list with an 8 s ceiling and falls back to "Contest <id>".

### Audit log

`app/audit.py::record(db, request, action, actor=..., target_*, group_id, details, ok, commit)` adds an `AuditEvent` to the **same session as the action**, before the action's own `db.commit()`, so they commit or roll back together; pass `commit=True` only for events with no other change (failed sign-in, refusal). It never raises. Any new route that changes users, groups, membership, invites or assignments should record an event and add its code to `ACTION_LABELS` (and to `GROUP_ACTIONS` if a group's owner may see it). Secrets are dropped by `_scrub` (any detail key containing password/token/secret/hash/cookie), so don't name a harmless flag that way. Refused (403) requests are recorded by the exception handler in `app/main.py` through `request.state.audit_db`, set by `require_auth`. Read it at `/admin/audit`; owners see `audit.for_group()` on their group page. Rows aren't linked to users or groups (they outlive them) and are pruned after `RETENTION_DAYS` by the scheduler. `User.last_login_at` is set on sign-in and registration.

### Dialogs (no browser popups)

The app never uses the browser's built-in `confirm`/`prompt`/`alert` popups: some browsers and embedded panes suppress them (a click then silently does nothing), and they can't be styled. `base.html` carries one shared centred panel (`#dialog-overlay`, styles in `style.css` under "Platform dialogs") with `window.confirmDialog({title, message, okLabel, danger})` and `window.promptDialog({title, message, value, okLabel})`, both returning a Promise (`true`/`false`, and a string/`null`). Forms opt in declaratively: `data-confirm="Question?"` (+ `data-confirm-title`, `data-ok-label`) asks before submitting; `data-prompt="Question:"` + `data-prompt-field="<input name>"` (+ `data-prompt-value`, `data-prompt-title`) asks for text and fills that input first. A delegated capture-phase `submit` listener handles them, so forms built by other scripts (the hints delete) work too. A destructive question starts focused on Cancel; Escape cancels and only closes the dialog (not a panel behind it). `tests/test_dialogs.py` fails if any template or static script calls a native popup.

### Resources

`Group.resources_allowed` is a third switch beside `hints_allowed` / `notes_allowed` (group form, audited in `group.edit`). With it on, each assignment page shows a collapsed "Resources" box under the bulk add, listing that assignment's `Resource` rows (free text, up to 2000 characters, 50 per assignment; `Assignment.resources`, deleted with it). Writing (`POST /assignments/{id}/resources/add|{rid}/edit|{rid}/delete`) is `can_manage_group` only and refused (400) while the switch is off; members just read, and see no box at all while it's empty. An edit that is blank or unchanged is ignored (removing is the delete button's job). Turning the switch off hides the entries without deleting them. Entries are Markdown, rendered by the `markdown` template filter (`app/templating.py::render_markdown`, markdown-it-py): raw HTML is off so typed markup shows as text, markdown-it refuses `javascript:`/`data:`/`vbscript:` link targets, images are off, links open in a new tab, bare URLs are linkified (linkify-it-py) and a single newline is a line break — so it is safe to render user text without a separate sanitizer, and the `tests/test_resources.py` `Markdown` cases pin that. Changes are audited as `assignment.resource_add` / `resource_edit` / `resource_delete`, visible to the group's owner like the other `assignment.` events.

The Markdown editor (`static/md-editor.js`) enhances a `<textarea data-md-editor data-preview-url="...">`: a toolbar (bold, italic, heading, code, link, lists, quote), Ctrl/Cmd+B/I/K, Ctrl+Enter to submit, list continuation on Enter, a character counter, and a Write / Preview switch. Textareas present at load are enhanced automatically; forms a page builds later call `MdEditor.enhance(textarea)` (the hints panel does, in `hintForm()`). The preview is a POST that renders the draft with the same `render_markdown` filter the page uses (so what the editor shows is what readers get, with the same raw-HTML and link-target safety) and writes nothing: `/assignments/{id}/resources/preview` for whoever may write resources, `/assignments/{id}/hints/preview` for hints, solutions and notes (anyone in the group while notes are on, the owner or admin while hints are). The script is loaded only where something can be written, and without it the textarea still works as a plain one.

Hints, solutions and notes are Markdown too. They are drawn by JavaScript from the `HINTS` JSON that `_hints_map()` builds, and each entry carries both `text` (the raw Markdown, which the edit form needs) and `html` (the same text rendered by `render_markdown`); `showHintText()` puts `html` in with `innerHTML`, which is safe for the same reason the resources are: the server rendered it with raw HTML off. Don't put raw user text through `innerHTML`.

### Stars

`Group.stars_allowed` is a fourth switch beside hints / notes / resources (group form, audited in `group.create` / `group.edit`). With it on, the group's owner (or the admin: `can_manage_group`) gets a star icon beside the notes icon on every problem row of an assignment, grey when off and yellow when on, and everyone else sees a read-only yellow star on the starred problems and nothing at all on the others. The flag lives on the row it marks: `AssignmentItem.starred` for a standalone problem and `ContestProblem.starred` for one inside a contest (a whole contest can't be starred; `sync` updates `ContestProblem` rows in place, so a star survives a re-sync). Existing databases get the three new columns from `ensure_columns()`. `POST /assignments/{id}/stars` takes `target` (`i<item id>` / `p<contest problem id>`, the hints' keys) and `starred` (`1`/`0`, the state wanted rather than a flip, so repeating it is harmless), answers `{"starred": bool}`, is refused 403 for non-managers and 400 while the switch is off, and records `assignment.star` / `assignment.unstar` only when the state really changes. The star button calls it with `fetch` and redraws only on success (`toggleStar()` in `assignments/detail.html`, loaded only for those who can use it). Turning the switch off hides the stars without clearing them.

### CSES progress import

CSES has no API and shows a member's solved tasks only to that member, logged in, so the member's own browser reads them (`/cses`, `app/routers/cses.py`, `app/cses_import.py`, `static/cses-export.js`). The page builds a bookmarklet from `csesExport.toString()`, so what runs on cses.fi is exactly that one self-contained function (Node-tested in `tests/test_cses.py`): it reads `<li class="task">` / `<span class="task-score ... full">` off `cses.fi/problemset/`, then opens `/cses#<json>` (the fragment never reaches a server). The member confirms there and presses Import, which `POST`s `{cses_id, solved}` to `/cses/import` with the normal session cookie. No CSES password or cookie reaches the app, and `User.cses_id` (unique) records the account.

The list can't be verified, so the import is checked against the one public number CSES shows for any account, `cses.fi/user/<id>`'s submission count: a member can't have more solved tasks than submissions, and between imports can't gain more solved tasks than submissions (`SubmissionSync.submission_count` holds the count at the last import). cses.fi being unreachable refuses the import (503) rather than skipping the check; imports are 60 s apart (the attempt time is kept even when refused); one CSES account belongs to one member; a different account starts over. Solves are stored as `Submission(platform="cses", submission_id=task number, accepted)` plus `SubmissionSync.full_sync_at`, so the leaderboards need no CSES special case. The first import (and any import for a new account) stores `Submission.backfilled=True`: the member had solved those earlier, so they must not count as "new this month" — `leaderboard.new_solves`, `submissions.recent`, `earliest_submission_at` and `daily_solved_counts` all leave `backfilled` rows out. Tasks that first appear in a later import are stamped with the import time and count normally. `Cses.sync_item` (reached through the manual-platform branch of `sync._sync`) and `sync_results_from_import()` make the `Result` rows of the CSES items of the member's groups match the import: for a member who has imported (`User.cses_id`), solved where their import has the task and *no row* where it doesn't, so a stale mark by hand is replaced by what CSES says; members who never imported keep their marks by hand. Two platform hooks drive the matrix cell without a per-platform `if` in the template: `Platform.locked_status(item, user, solved)` returns a tooltip when the user's status comes from an import, and the cell is then a locked ✓ / · (no circle button, and `set_manual_solved` answers 400 even for the group's owner); `Platform.manual_hint(item)` appends a sentence to the clickable circle's tooltip (for CSES: a mark by hand doesn't count in the rankings, importing does). CSES solves from later imports show on the heatmap under "Other" (see Activity heatmap); the first import's `backfilled` rows don't.

### pbinfo history import

pbinfo has no API and sits behind a browser check a server can't pass (the app doesn't try), but the public profile page `pbinfo.ro/profil/<user>/probleme` carries the account's whole history in a script, `const vectorSurse = [["YYYY-MM-DD", problem id, "name", class, score], ...]` (newest first; a negative score, -1 or -2, means no score). So it works like the CSES import: `/pbinfo` (`app/routers/pbinfo.py`, `app/pbinfo_import.py`, `static/pbinfo-export.js`, Node-tested in `tests/test_pbinfo.py`) builds a bookmarklet from `pbinfoExport.toString()`; run on the member's profile (no pbinfo login needed) it fetches that page, opens a tab first (so the popup isn't blocked after the fetch) and points it at `/pbinfo#<json>`, and the member presses Import, which `POST`s `{handle, rows: [[day, id, score]], names}` to `/pbinfo/import`. Each import **replaces** the stored copy (the page always has the full history): `Submission(platform="pbinfo")` with `submission_id` counting up from the oldest, `submitted_at` at 12:00 UTC of the day (pbinfo gives no time, so `Platform.submission_times = False` and the profile's recent list shows the day only), verdict `AC` at 100 points, `PT` (with `score` / `max_score` 100) below, `?` with no score. The dates are real, so nothing is `backfilled`: the rows count on the boards and the heatmap by their day. `User.pbinfo_handle` (unique, compared case-insensitively) links one pbinfo account to one member; there is no public number to check the list against, so it is taken as sent. Imports are 60 s apart, audited as `pbinfo.import`. The matrix follows the import the same way as for CSES: `app/platforms/imported.py::sync_results()` (shared by both) makes a linked member's `Result` rows of the platform's problem items match their accepted submissions, and `Pbinfo.locked_status` / `manual_hint` lock the cell and explain the circle.

### infoarena

infoarena has no API, but its public evaluation monitor (`infoarena.ro/monitor?user=<name>&only_table=1&first_entry=N&display_entries=250`, 250 being the most it shows) lists a user's submissions newest first with job id, problem short name, time and status; `app/scraper/infoarena.py` reads it page by page (0.5 s apart), stopping at the page that reaches the stored copy, and `parse_monitor()` turns rows into jobs. Times are Romanian local time with month abbreviations that mix Romanian and English (`ian`, `nov`), converted with the EU summer-time rule in `romanian_time_to_epoch()` rather than a time zone database. Statuses: "Evaluare completa: N puncte" is `AC` at 100 (every problem is out of 100), `PT` above 0, `WA` at 0; "Eroare de compilare" is `CE`; any other "Eroare ..." (system or problem setup) is `FL`; anything else is still being judged (`final=False`). A user with no submissions and no `utilizator/<name>` profile (an unknown name lands on the front page) is an error. `User.infoarena_handle` is edited like the other handles (registration, profile, admin) and is in `histories.HISTORY_PLATFORMS`, so it gets a chip on the profile, the scheduled refresh and the Reload button. infoarena stays a manual platform (it has no rounds, and members without a handle still tick by hand), so `sync._sync` takes the manual branch and `Infoarena.sync_item()` refreshes the linked members' stores itself, then `imported.sync_results()` makes their cells follow their accepted submissions; `locked_status` locks those cells like an import's.

### Titles of manual problems

A problem's name is typed (or found) once. CSES items take their title from the public problem list (`app/scraper/cses.py::task_names()`, `cses.fi/problemset/`, cached a day per process) in `Cses.sync_item`, which also serves `fetch_problem_names` for the recent list; cses.fi being down just leaves the title empty. Then, for any manual item still without a title, `sync.remembered_title()` (in `_sync`'s manual branch) takes the title of the same problem (platform, type, external id) elsewhere **in the same group** (typed text never crosses groups), else a `Submission.problem_name` for it (pbinfo and infoarena histories carry names). Setting a title with ✎ (`set_item_title`) also gives it to the untitled copies of that problem in the group. A typed title always wins. `tests/__init__.py` seeds the CSES list cache empty and non-expiring, so no test calls cses.fi.

### Editing an assignment

`GET/POST /assignments/{id}/edit-page` and `/edit` reuse `assignments/form.html` (an optional `assignment` in context switches it between New and Edit, the same pattern as `groups/form.html`); gated by `can_manage_group`, same as Delete. The new-assignment JS that fills today's date only runs when there is no `assignment`, so editing never overwrites a stored (or deliberately empty) date.

### Leaderboards

`app/leaderboard.py`: a problem counts for a user once, if their *first* accepted submission (per platform + problem key) falls in the last 30 days. Computed by query (accepted in the window and no older acceptance, via the `(user, platform, problem_key)` index) rather than a stored flag, so it can't go stale as submissions are added or re-graded; only users whose full history is loaded (`SubmissionSync.full_sync_at`) are counted. The group board intersects that with the group's problems from `Platform.problem_keys(item)` (override it if a platform's contest problems are keyed differently from `ContestProblem.platform_problem_id`); the platform board (home page, right side) is per account type: users are ranked against users, students against students (the admin sees both, and is never ranked). An account created by the admin with an empty password stores `auth.NO_LOGIN` (`"!"`): `verify_password` always refuses it, so it can be a group member and on the boards but never signed in to; setting a password later enables it. Manual platforms (SPOJ, CodeChef, links) have no submissions and don't count; infoarena counts for members with a handle, and CSES and pbinfo for members who imported their progress, which stores `platform="cses"` / `"pbinfo"` submissions (rows with `backfilled=True` are skipped, see below).

### Recommend page

`app/recommend.py` grades and ranks two independent pools, one per tab (`/recommend?platform=cf|atc`), both through
the same `grade_contest()` / `_problem_fit()` — a geometric-weighted fit score with the same ideal (0–300 over the
graded rating) and stretch (300–500) bands for both judges. Both pools are DB-backed the same way —
`CfContest`/`CfContestProblem` and `AtcContest`/`AtcContestProblem` — filled by the scheduler, never queried live
at render time; a request only ever reads the DB. Codeforces refreshes at one contest per minute because its API
is rate-limited; AtCoder has no such limit (`app/scraper/atcoder.py`'s catalog is already cached in-process), so
its cache is normally built in one pass (`bootstrap_atc_cache()` / the daily `_refresh_atc_contest_cache` job) —
that's the whole reason it has its own tables instead of being computed live as it first was. Divisions are CF's
existing `div1`../`combined`/`other` vs. AtCoder's `abc`/`arc`/`agc`/`other` (`detect_atc_division()`, from the
contest id prefix) — two separate checkbox groups and default sets, not merged.

The Members checklist (`app/routers/recommend.py::recommend_page`; any number of members can be ticked, the `member_id` query parameter repeats, and the form always sends a blank one so that ticking nobody means "nobody" rather than "not specified") is scoped to the active tab: only accounts of the
viewer's own `user_type` (a user sees users, a student sees students, the admin sees both — same rule as
`leaderboard.for_platform()`) that have a handle linked to that tab's platform. With nobody explicitly chosen (or a
stale id left over from switching tabs), the viewer is auto-selected if they themselves qualify, else the checklist
has nothing ticked. `recommend.effective_rating(user, platform)` is the number both the checklist's pre-fill and the
default grading rating use — the cached rating, or the 800 floor if a handle is linked but has never rated a
contest there (e.g. someone unrated on Codeforces). With several members ticked the default is the *average* of
their effective ratings (also what ticking a box fills in client-side). A typed `rating` always overrides whatever
the selected members would imply, and is parsed leniently so a bad value never 422s.

The "submissions" filter (`sub_filter=all|none|attempted|solved`) keeps only contests where the *selected
members'* (not necessarily the viewer's) stored submissions land in that bucket (`_submission_bucket()`) — the
members ticked are who gets graded *and* whose history is checked; with nobody picked it falls back to the viewer.
Several members are **pooled into one history** (`_pooled_submissions()`; the engine functions take `accounts=[...]`,
with the old single `account=` still accepted): a contest counts as touched or solved when *any* of them touched or
solved it, so "Not attempted" means none of them has tried it, and a card's progress counts a problem once whoever
solved it. Members without a handle on the platform are left out of the pool (the page says so; if nobody left can
be checked, no contest passes a filter). It only applies to contests with a real, cached problem set (`exact`
grading) — the typical-distribution fallback isn't a real problem list to check submissions against.

### Cached rating vs rating_entries

`User.cf_rating` / `cf_rank` (shown wherever a member is listed: matrix, group page, leaderboards, Recommend) are a snapshot, refreshed by `Codeforces.refresh_profile()` on every submission refresh (`app/submissions.py::refresh_user`) — not the same thing as `rating_entries`, which already came from `fetch_rating_history` on every refresh and was never the stale one. Before this, the snapshot was set only when a handle was first saved, so a rating change after a contest didn't reach it until the handle was next edited by hand. `User.atc_rating` is the same idea for AtCoder (`AtCoder.refresh_profile()`): the latest *rated* entry's `NewRating` from the handle's history, skipping unrated contests in between; stays `None` for a handle that has never finished a rated one, same as an unrated CF handle leaves `cf_rating` `None`.

### Activity heatmap

`app/activity.py::user_activity()` returns daily *solved* counts (`submissions.daily_solved_counts()`, accepted submissions only — an all-WA day doesn't light up) from the user's very first stored submission on any of the three judges (`submissions.earliest_submission_at()` per platform, oldest wins, regardless of verdict — only the range needs to reach back that far); `app/templates/users/profile.html`'s script renders the current year from Jan 1 to today, then complete Jan-Dec years below back to the first one with data. Solves stored for any platform outside `HEATMAP_PLATFORMS` (infoarena, which the heatmap also refreshes, the CSES and pbinfo imports, and whatever is added later) are summed under `other`, with an `other_by` breakdown by platform label for the tooltip; the heatmap draws them in one purple.

### Kilonova: tried vs untried

`ProblemResult.attempts` (per-problem, in a contest item) and `Result.raw_scrape_data["kn_attempted"]` (a whole contest's total, or a standalone problem) record whether a member submitted anything at all, so the matrix can tell "never touched it" (a dash) from "submitted and scored 0" ("0p"), which used to look identical.

### Matrix view

`app/routers/assignments.py::_build_matrix()` constructs a list of `{item, cells: [{user, result, problem_results}]}` dicts passed to `assignments/detail.html`. The template renders the table and handles the Alpine.js expand/collapse for contest sub-rows without a round-trip.

## Environment variables

| Variable | Purpose |
|---|---|
| `ADMIN_PASSWORD` | Initial admin password, used only when the admin account is first created |
| `SECRET_KEY` | Signs the session cookies; set a long random value in production |
| `COOKIE_SECURE` | `1` to mark the session cookie Secure outside Railway (it is on automatically when `RAILWAY_ENVIRONMENT` is set) |
| `ALLOW_OPEN_REGISTRATION` | `1` = registration without an invite (development / demo). Off by default; read on every request |
| `PUBLIC_URL` | Base URL for invite links (else `RAILWAY_PUBLIC_DOMAIN`, else the request's address) |
| `SYNC_INTERVAL_HOURS` | How often stored submissions and stale items refresh (default 2) |
| `DATABASE_URL` | SQLAlchemy URL, defaults to `sqlite:///./squadforces.db` |
| `CF_API_KEY` / `CF_API_SECRET` | Optional; enables signed CF API requests for higher rate limits |

## Extending

**Add a new platform**: (1) create `app/platforms/<name>.py` with a `Platform` subclass (copy the closest existing one: `cses.py` for a manual platform, `kn.py` for one with an API) and a `PLATFORM = ...` instance; (2) register it in `app/platforms/registry.py`; (3) add one `if` for its links to `detect_source()` in `app/problems.py` and one line to `SOURCE_PLATFORM`; (4) if it has submissions, add its handle column to `User` (+ `ensure_columns`) and the HTTP calls to `app/scraper/`. The add-item form's platform dropdown and the matrix icons/links follow from the registry.

**Tests**: `python -m unittest discover -s tests -t .` (standard library only; the network is always faked).

**Switch to PostgreSQL**: set `DATABASE_URL=postgresql://...` and run Alembic migrations (needs `alembic init` + migration scripts — not yet set up).

**Cron refresh**: sync is idempotent; run `python -c "import asyncio; from app.sync import sync_item; ..."` from GitHub Actions or any scheduler targeting active assignments.
