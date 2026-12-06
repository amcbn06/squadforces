"""CSES task names, from the public problem list (cses.fi/problemset/), which names every task with its number.
The list rarely changes, so it is read at most once a day per process."""
from __future__ import annotations

import html
import re
import time

import httpx

LIST_URL = "https://cses.fi/problemset/"
CACHE_SECONDS = 24 * 3600

_TASK = re.compile(r'<li class="task">\s*<a href="/problemset/task/(\d+)/?">([^<]*)</a>')
_cache: tuple[float, dict[str, str]] | None = None


def parse_task_names(page: str) -> dict[str, str]:
    """{task number: name} from the problem list page."""
    return {num: html.unescape(name).strip() for num, name in _TASK.findall(page) if name.strip()}


async def task_names() -> dict[str, str]:
    """Every CSES task's name by number. Raises if cses.fi can't be read and nothing is cached."""
    global _cache
    if _cache and time.monotonic() - _cache[0] < CACHE_SECONDS:
        return _cache[1]
    async with httpx.AsyncClient(timeout=20, headers={"User-Agent": "Squadforces"}) as client:
        response = await client.get(LIST_URL)
    response.raise_for_status()
    names = parse_task_names(response.text)
    if names:  # a page without tasks is a changed layout, not "no tasks": keep asking next time
        _cache = (time.monotonic(), names)
    return names
