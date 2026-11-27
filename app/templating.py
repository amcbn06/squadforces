import hashlib
from datetime import datetime
from pathlib import Path

from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from markupsafe import Markup

from app.platforms import registry
from app import auth


def _static_version() -> str:
    """Short content hash of style.css; appended to its URL so a changed file busts browser caches."""
    css = Path("static/style.css")
    return hashlib.md5(css.read_bytes()).hexdigest()[:10] if css.exists() else "0"


STATIC_VERSION = _static_version()


def time_ago(moment) -> str:
    """"3 hours ago" for a UTC datetime ("" for None). Coarse on purpose."""
    if moment is None:
        return ""
    seconds = max(0, int((datetime.utcnow() - moment).total_seconds()))
    for unit, size in (("year", 31536000), ("month", 2592000), ("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "just now"


def activity_title(user) -> str:
    """Tooltip for a member's "active ..." stamp: the exact last activity and last sign-in, in UTC."""
    if user.last_active_at is None:
        return "No sign-in recorded yet"
    title = f"Last active {user.last_active_at:%Y-%m-%d %H:%M} UTC"
    if user.last_login_at:
        title += f" · last sign-in {user.last_login_at:%Y-%m-%d %H:%M} UTC"
    return title


# Markdown for user-written text (a group's resources). Raw HTML is switched off, so anything typed as markup is
# shown as text; markdown-it also refuses javascript:/data:/vbscript: link targets. Images are off too (an owner's
# text shouldn't make every member's browser fetch something), bare http(s) URLs still become links, and a single
# newline is a line break, as plain text entries always were.
_md = MarkdownIt("commonmark", {"html": False, "linkify": True, "breaks": True}).enable("linkify").disable("image")


def _open_links_in_new_tab(renderer, tokens, idx, options, env):
    tokens[idx].attrSet("target", "_blank")
    tokens[idx].attrSet("rel", "noopener noreferrer")
    return renderer.renderToken(tokens, idx, options, env)


_md.add_render_rule("link_open", _open_links_in_new_tab)


def render_markdown(text) -> Markup:
    return Markup(_md.render(text or ""))


def make_templates() -> Jinja2Templates:
    templates = Jinja2Templates(directory="app/templates")
    templates.env.filters["markdown"] = render_markdown
    templates.env.filters["clock"] = lambda minutes: f"{minutes // 60}:{minutes % 60:02d}"  # 84 -> "1:24"
    templates.env.filters["ts_to_date"] = (
        lambda ts: datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d") if ts else "?")
    templates.env.globals["static_v"] = STATIC_VERSION
    templates.env.globals["time_ago"] = time_ago
    templates.env.globals["activity_title"] = activity_title
    templates.env.globals["can_log_in"] = auth.can_log_in
    templates.env.globals["pop_notice"] = lambda request: request.session.pop("notice", None)  # shown once
    # What differs per judge is answered by its platform module (app/platforms/), not by if-chains in templates.
    templates.env.globals["platform_of"] = registry.for_item
    templates.env.globals["platform_options"] = registry.all_platforms
    templates.env.globals["item_url"] = lambda item: registry.for_item(item).item_url(item)
    templates.env.globals["problem_url"] = lambda item, cp: registry.for_item(item).problem_url(item, cp)
    return templates
