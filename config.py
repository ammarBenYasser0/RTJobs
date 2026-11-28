"""
config.py
Single source of truth. All paths and credentials imported from here.
"""

import json
import os

from dotenv import load_dotenv

from typing import NamedTuple

load_dotenv()


class SearchQuery(NamedTuple):
    url: str
    name: str = ""


def _parse_search_queries(
    val: str | list | None, *defaults: str | dict | SearchQuery | list
) -> list[SearchQuery]:
    """Accept a plain URL string, a JSON list of URLs, or a JSON list of objects
    `{"url": "...", "name": "..."}` from env, or variable defaults.
    """
    raw = (val or "").strip() if isinstance(val, str) else ""
    if raw:
        candidates = []
        if (raw.startswith("'") and raw.endswith("'")) or (raw.startswith('"') and raw.endswith('"')):
            candidates.append(raw[1:-1].strip())
        candidates.append(raw)
        for c in candidates:
            try:
                parsed = json.loads(c)
                if isinstance(parsed, list):
                    res: list[SearchQuery] = []
                    for item in parsed:
                        if isinstance(item, dict):
                            u = str(item.get("url") or "").strip()
                            n = str(item.get("name") or "").strip()
                            if u:
                                res.append(SearchQuery(url=u, name=n))
                        elif isinstance(item, str) and item.strip():
                            res.append(SearchQuery(url=item.strip(), name=""))
                    return res
                if isinstance(parsed, dict):
                    u = str(parsed.get("url") or "").strip()
                    n = str(parsed.get("name") or "").strip()
                    if u:
                        return [SearchQuery(url=u, name=n)]
                if isinstance(parsed, str) and parsed.strip():
                    stripped_p = parsed.strip()
                    if stripped_p.startswith(("[", "{")):
                        try:
                            inner = json.loads(stripped_p)
                            if isinstance(inner, list):
                                res = []
                                for item in inner:
                                    if isinstance(item, dict):
                                        u = str(item.get("url") or "").strip()
                                        n = str(item.get("name") or "").strip()
                                        if u:
                                            res.append(SearchQuery(url=u, name=n))
                                    elif isinstance(item, str) and item.strip():
                                        res.append(SearchQuery(url=item.strip(), name=""))
                                return res
                            if isinstance(inner, dict):
                                u = str(inner.get("url") or "").strip()
                                n = str(inner.get("name") or "").strip()
                                if u:
                                    return [SearchQuery(url=u, name=n)]
                        except (ValueError, TypeError):
                            pass
                    return [SearchQuery(url=stripped_p, name="")]
            except (ValueError, TypeError):
                pass
        return [SearchQuery(url=raw, name="")]

    results: list[SearchQuery] = []
    for d in defaults:
        if isinstance(d, (list, tuple)):
            for item in d:
                if isinstance(item, SearchQuery):
                    results.append(item)
                elif isinstance(item, dict):
                    u = str(item.get("url") or "").strip()
                    n = str(item.get("name") or "").strip()
                    if u:
                        results.append(SearchQuery(url=u, name=n))
                elif isinstance(item, str) and item.strip():
                    results.append(SearchQuery(url=item.strip(), name=""))
        elif isinstance(d, SearchQuery):
            results.append(d)
        elif isinstance(d, dict):
            u = str(d.get("url") or "").strip()
            n = str(d.get("name") or "").strip()
            if u:
                results.append(SearchQuery(url=u, name=n))
        elif isinstance(d, str) and d.strip():
            results.append(SearchQuery(url=d.strip(), name=""))
    return results


# Backward compatibility alias
_parse_url_list = _parse_search_queries

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
LINKEDIN_PROFILE_DIR = os.path.abspath(
    os.environ.get("LINKEDIN_PROFILE_DIR", "./chromeprofile")
)
DATA_DIR = os.environ.get("DATA_DIR", ".")
MARKUP_DIR = os.environ.get("MARKUP_DIR", os.path.join(DATA_DIR, "markup"))

DB_PATH = os.path.join(DATA_DIR, "rtjobs.db")

# ---------------------------------------------------------------------------
# Browser
# ---------------------------------------------------------------------------
HEADLESS = os.environ.get("HEADLESS", "false").lower() == "true"

# Remote debugging port so you can attach to the live headful browser
# (chrome://inspect or any CDP client). Docker maps it to localhost.
CHROME_DEBUG_PORT = int(os.environ.get("CHROME_DEBUG_PORT", "9222"))
CHROME_ARGS = [f"--remote-debugging-port={CHROME_DEBUG_PORT}"]

# Kill stray chrome processes before starting (container-only safety net)
KILL_CHROME_ON_START = os.environ.get("KILL_CHROME_ON_START", "false").lower() == "true"

# ---------------------------------------------------------------------------
# LinkedIn
# ---------------------------------------------------------------------------
LINKEDIN_ENABLED = os.environ.get("LINKEDIN_ENABLED", "true").lower() == "true"
LINKEDIN_SEARCH_URLS = _parse_search_queries(
    os.environ.get("LINKEDIN_SEARCH_URLS") or os.environ.get("LINKEDIN_SEARCH_URL")
)
# Landing page for login: already-logged-in sessions get redirected to the
# feed; logged-out ones get the credential form directly.
LINKEDIN_LOGIN_URL = "https://www.linkedin.com/login"
LINKEDIN_EMAIL = os.environ.get("LINKEDIN_EMAIL", "")
LINKEDIN_PASSWORD = os.environ.get("LINKEDIN_PASSWORD", "")

# How long (seconds) to keep the browser open waiting for a manual
# checkpoint/2FA solve via CDP before aborting the run.
CHECKPOINT_WAIT_SECONDS = int(os.environ.get("CHECKPOINT_WAIT_SECONDS", "600"))

# ---------------------------------------------------------------------------
# Wuzzuf
# ---------------------------------------------------------------------------
WUZZUF_ENABLED = os.environ.get("WUZZUF_ENABLED", "true").lower() == "true"
WUZZUF_SEARCH_URLS = _parse_search_queries(
    os.environ.get("WUZZUF_SEARCH_URLS") or os.environ.get("WUZZUF_SEARCH_URL")
)
WUZZUF_PROFILE_DIR = os.path.abspath(
    os.environ.get("WUZZUF_PROFILE_DIR", "./wuzzufprofile")
)

# ---------------------------------------------------------------------------
# Indeed
# ---------------------------------------------------------------------------
# Disabled by default until the board is verified live (see INDEED.md).
INDEED_ENABLED = os.environ.get("INDEED_ENABLED", "false").lower() == "true"
INDEED_SEARCH_URLS = _parse_search_queries(
    os.environ.get("INDEED_SEARCH_URLS") or os.environ.get("INDEED_SEARCH_URL")
)
INDEED_PROFILE_DIR = os.path.abspath(
    os.environ.get("INDEED_PROFILE_DIR", "./indeedprofile")
)

# ---------------------------------------------------------------------------
# Workable
# ---------------------------------------------------------------------------
WORKABLE_ENABLED = os.environ.get("WORKABLE_ENABLED", "false").lower() == "true"
WORKABLE_SEARCH_URLS = _parse_search_queries(
    os.environ.get("WORKABLE_SEARCH_URLS") or os.environ.get("WORKABLE_SEARCH_URL")
)
WORKABLE_PROFILE_DIR = os.path.abspath(
    os.environ.get("WORKABLE_PROFILE_DIR", "./workableprofile")
)

# ---------------------------------------------------------------------------
# Tanqeeb
# ---------------------------------------------------------------------------
TANQEEB_ENABLED = os.environ.get("TANQEEB_ENABLED", "false").lower() == "true"
TANQEEB_SEARCH_URLS = _parse_search_queries(
    os.environ.get("TANQEEB_SEARCH_URLS") or os.environ.get("TANQEEB_SEARCH_URL")
)
TANQEEB_PROFILE_DIR = os.path.abspath(
    os.environ.get("TANQEEB_PROFILE_DIR", "./tanqeebprofile")
)

# ---------------------------------------------------------------------------
# NaukriGulf
# ---------------------------------------------------------------------------
NAUKRIGULF_ENABLED = os.environ.get("NAUKRIGULF_ENABLED", "false").lower() == "true"
NAUKRIGULF_SEARCH_URLS = _parse_search_queries(
    os.environ.get("NAUKRIGULF_SEARCH_URLS") or os.environ.get("NAUKRIGULF_SEARCH_URL")
)
NAUKRIGULF_PROFILE_DIR = os.path.abspath(
    os.environ.get("NAUKRIGULF_PROFILE_DIR", "./naukrigulfprofile")
)

# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
TELEGRAM_FAILURE_CHAT_ID = os.environ.get(
    "TELEGRAM_FAILURE_CHAT_ID", os.environ.get("TELEGRAM_TEST_ID", "")
)

# ---------------------------------------------------------------------------
# Login retries / cooldown
# ---------------------------------------------------------------------------
MAX_LOGIN_RETRIES = int(os.environ.get("MAX_LOGIN_RETRIES", "3"))
# Cooldown after the 1st, 2nd, 3rd+ consecutive failure.
LOGIN_COOLDOWN_SECONDS = [5 * 60, 15 * 60, 30 * 60]

# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------
MAX_JOBS = int(os.environ.get("MAX_JOBS", "10000"))

# ---------------------------------------------------------------------------
# Markup snapshots
# ---------------------------------------------------------------------------
MAX_SNAPSHOTS_PER_KIND = int(os.environ.get("MAX_SNAPSHOTS_PER_KIND", "20"))
