"""NaukriGulf job spider.

NaukriGulf is a client-rendered app behind Akamai Bot Manager (plain HTTP
clients and fresh automated browsers get HTTP/2 stream resets). The HTML is
only a splash screen: the page's own JS fetches the job list from
`/spapi/jobapi/search` — the newest 30 jobs, date-sorted, each with its FULL
HTML description, exact `latestPostedDate` (epoch seconds), company, location
and experience range. No per-job detail page.

We never call that API ourselves (its headers, cookies and the Akamai
sensor belong to the page). The spider loads the search page in our real
Chrome on a persistent profile, so the site's trust history accumulates,
and reads the response the page receives. First page only; every job on it
is checked.
"""

import asyncio
import re
import time
from datetime import datetime

from scrapling import Selector
from scrapling.fetchers import AsyncRemoteSession
from scrapling.spiders import Request, Response, Spider

from core import blocklist, db, markup, telegram
from core.browser import patch_no_load_wait

_API_WAIT_SECONDS = 30
_LOCAL_NETWORK_ERRORS = ("net::ERR_NETWORK_CHANGED",)
_LOCAL_RETRY_DELAY_SECONDS = 3


def _strip_html(html_text: str) -> str:
    """Convert the HTML description to plain text."""
    if not html_text:
        return ""
    try:
        text = Selector(html_text).get_all_text()
    except Exception:
        text = re.sub(r"<[^>]+>", " ", html_text)
    return re.sub(r"\s+", " ", text or "").strip()


def _posted_at(epoch) -> str | None:
    """`latestPostedDate` (epoch seconds, string) as local wall time."""
    try:
        return datetime.fromtimestamp(int(epoch)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _job_from_api(entry: dict, link_base: str) -> dict | None:
    """One API job entry as our job dict; None without a jobId."""
    job_id = str(entry.get("jobId") or "").strip()
    if not job_id:
        return None
    slug = str(entry.get("jdURL") or "").strip()
    link = slug if slug.startswith("http") else (link_base + slug.lstrip("/") if slug else "")
    company = entry.get("company") if isinstance(entry.get("company"), dict) else {}
    experience = entry.get("experience") if isinstance(entry.get("experience"), dict) else {}
    posted = _posted_at(entry.get("latestPostedDate"))
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    return {
        "source": "naukrigulf",
        "external_id": job_id,
        "title": (entry.get("designation") or "").strip(),
        "company": (company.get("name") or "").strip(),
        "posted_at": posted or now_str,
        "description": _strip_html(entry.get("description")),
        "link": link,
        "extra": {
            "location": entry.get("location") or "",
            "summary": entry.get("jobInfo") or "",
            "experience_min": experience.get("min"),
            "experience_max": experience.get("max"),
            "vacancies": entry.get("vacancies"),
            "company_id": company.get("id"),
            "is_consultant": bool(entry.get("isConsultant")),
            "is_confidential_company": bool(entry.get("isConfidentialCompany")),
            "is_sponsored": bool(entry.get("isSponsoredJob")),
            "is_easy_apply": bool(entry.get("isEasyApply")),
            "job_source": entry.get("jobSource"),
            "posted_at_exact": posted is not None,
        },
        "scraped_at": now_str,
    }


def _extract_jobs(body: dict, seen_ids: set[str], link_base: str) -> tuple[list[dict], dict]:
    """New jobs from one search response, plus counts for logging."""
    entries = body.get("jobs") if isinstance(body, dict) else None
    stats = {"entries": None, "known": 0, "no_id": 0, "no_date": 0, "total": None}
    if not isinstance(entries, list):
        return [], stats
    stats["entries"] = len(entries)
    stats["total"] = body.get("totalJobsCount")
    parsed = [(entry, _job_from_api(entry, link_base)) for entry in entries if isinstance(entry, dict)]
    stats["no_id"] = len(entries) - sum(1 for _, job in parsed if job)
    jobs = []
    for _, job in parsed:
        if job is None:
            continue
        if not job["extra"]["posted_at_exact"]:
            stats["no_date"] += 1
        if job["external_id"] in seen_ids:
            stats["known"] += 1
            continue
        jobs.append(job)
    return jobs, stats


class NaukriGulfJobSpider(Spider):
    name = "naukrigulf_job_spider"

    def __init__(
        self,
        selectors: dict,
        cdp_url: str,
        url: str,
        seen_ids: set | None = None,
        query_name: str = "",
        *args,
        **kwargs,
    ):
        self.sel = selectors
        self.cdp_url = cdp_url
        self.url = url
        self.query_name = query_name
        self.seen_ids = seen_ids if seen_ids is not None else db.load_seen_ids("naukrigulf")
        self._page_jobs: list[dict] = []
        self._new_count: int = 0
        self._blocked_names: list[str] = []
        self._api_body: dict | None = None
        self._api_status: int | None = None
        self._api_failure: str = ""
        self._api_reads: list = []
        self.navigation_error = ""
        self._fetched = False
        super().__init__(*args, **kwargs)

    def configure_sessions(self, manager):
        manager.add(
            "stealth",
            AsyncRemoteSession(
                cdp_url=self.cdp_url,
                new_context=False,
                # No resource blocking: interception disables Chrome's HTTP
                # cache, and an app whose images/styles never load is one more
                # automation signal for Akamai's sensor.
                disable_resources=False,
                timeout=60_000,
                # One navigation per run: repeated failing visits escalate Akamai.
                retries=1,
                page_setup=self.setup_page,
            ),
        )

    async def setup_page(self, page):
        await patch_no_load_wait(page)
        if getattr(page, "_rtjobs_naukrigulf_spider", None) is not self:
            page._rtjobs_naukrigulf_spider = self
            page.on("response", self._on_response)
            page.on("requestfailed", self._on_failed)

    def _api_url(self, url: str) -> bool:
        return self.sel["search"]["api_path"] in (url or "")

    def _on_response(self, response):
        if self._api_url(response.url):
            self._api_reads.append(asyncio.ensure_future(self._read_api(response)))

    def _on_failed(self, request):
        if self._api_url(request.url):
            self._api_failure = request.failure or "request failed"

    async def _read_api(self, response):
        self._api_status = response.status
        if response.status != 200:
            return
        try:
            body = await response.json()
        except Exception as exc:
            self._api_failure = f"unreadable JSON ({type(exc).__name__})"
            return
        if isinstance(body, dict) and isinstance(body.get("jobs"), list):
            self._api_body = body

    async def _wait_for_api(self, timeout: float = _API_WAIT_SECONDS):
        deadline = time.monotonic() + timeout
        while self._api_body is None and time.monotonic() < deadline:
            if self._api_failure or (self._api_status not in (None, 200)):
                break
            await asyncio.sleep(0.25)
        pending = [task for task in self._api_reads if not task.done()]
        if pending:
            await asyncio.wait(pending, timeout=2)

    async def _diagnose(self, page) -> str:
        """Why no job list arrived, from what the page and network showed."""
        if self._api_failure:
            return (
                f"The search API request failed ({self._api_failure}); an HTTP/2 protocol "
                "error is Akamai's soft-block signature for a flagged browser."
            )
        if self._api_status not in (None, 200):
            return f"The search API answered HTTP {self._api_status}."
        try:
            html = await page.content()
        except Exception:
            html = ""
        if re.search(r"var\s+puppeteer\s*=\s*true", html):
            return "The site flagged this browser as automation (puppeteer=true); the app never requests jobs."
        if self.sel["search"]["error_text"] in html:
            return f"The app shows its error screen ({self.sel['search']['error_text']!r})."
        return f"The search API response never arrived within {_API_WAIT_SECONDS}s."

    async def on_error(self, request: Request, error: Exception):
        self.navigation_error = str(error).splitlines()[0][:300] if str(error) else type(error).__name__

    async def start_requests(self):
        yield Request(
            self.url,
            callback=self.parse,
            sid="stealth",
            page_action=self.scan_page,
        )

    async def scan_page(self, page):
        self._page_jobs = []
        self._fetched = True
        await self._wait_for_api()
        if self._api_body is None:
            detail = await self._diagnose(page)
            print(f"[naukrigulf] No job list: {detail}")
            try:
                html = await page.content()
            except Exception:
                html = ""
            snap = markup.save_snapshot("naukrigulf", "empty_search", html) if html else None
            telegram.notify_failure(
                "NaukriGulf search API failed",
                f"URL: {self.url}\n{detail}",
                snap,
            )
            return

        body = self._api_body
        jobs, stats = _extract_jobs(body, self.seen_ids, self.sel["search"]["job_link_base"])
        entries = stats["entries"] or 0
        print(
            f"[naukrigulf] {len(jobs)} new, {stats['known']} already seen of {entries} "
            f"on the first page ({stats['total']} in the search window)"
        )

        for job in jobs:
            job.setdefault("extra", {})["search_url"] = self.url
            if self.query_name:
                job["extra"]["query_name"] = self.query_name
            self.seen_ids.add(job["external_id"])
            if blocklist.is_blocked(job["source"], job.get("company") or ""):
                db.mark_seen(job["source"], job["external_id"])
                self._blocked_names.append(job.get("company") or "?")
            else:
                db.save_job(job)
                self._page_jobs.append(job)
                self._new_count += 1

    async def parse(self, response: Response):
        for job in self._page_jobs:
            yield job
        if self._new_count:
            sent = telegram.notify_jobs(db.get_unnotified("naukrigulf"))
            if sent:
                print(f"[naukrigulf] Notified {sent} job(s)")


def scrape(selectors: dict, cdp_url: str, url: str, seen_ids: set | None = None, query_name: str = "") -> dict:
    """Run the spider. Returns {'items': [...], 'new_count': int, 'blocked_names': list}."""
    for attempt in range(2):
        spider = NaukriGulfJobSpider(
            selectors=selectors, cdp_url=cdp_url, url=url, seen_ids=seen_ids, query_name=query_name
        )
        result = spider.start()
        local = any(code in spider.navigation_error for code in _LOCAL_NETWORK_ERRORS)
        if attempt or spider._fetched or not local:
            break
        print(
            f"[naukrigulf] Search navigation hit a local network change ({spider.navigation_error}); "
            f"one more visit in {_LOCAL_RETRY_DELAY_SECONDS}s."
        )
        time.sleep(_LOCAL_RETRY_DELAY_SECONDS)

    if spider.navigation_error and not spider._fetched:
        raise RuntimeError(f"Search navigation failed: {spider.navigation_error}")

    items = list(result.items)
    print(f"[naukrigulf] {len(items)} item(s) scraped in {result.stats.elapsed_seconds:.1f}s")
    return {
        "items": items,
        "new_count": spider._new_count,
        "blocked_names": spider._blocked_names,
    }
