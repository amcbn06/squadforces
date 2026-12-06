"""Test suite (standard library unittest): `python -m unittest discover -s tests -t .`

Importing this package points the app at a throwaway SQLite database, so tests never touch a real one. Network
access is always faked; nothing here calls Codeforces, AtCoder or Kilonova.
"""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="squadforces-tests-")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(_TMP, "test.db").replace("\\", "/")
os.environ["ADMIN_PASSWORD"] = "test-admin-pw"
os.environ["ALLOW_OPEN_REGISTRATION"] = "1"  # tests that need registration closed switch it off themselves

# The CSES task list is read from cses.fi when a CSES item syncs: start every test run with an empty list that never
# expires, so nothing calls cses.fi (tests that need names patch app.scraper.cses.task_names).
from app.scraper import cses as _cses  # noqa: E402  (after the environment above is set)

_cses._cache = (float("inf"), {})
