"""LinkedIn jobs from LinkedIn's own job-search API, read inside a signed-in page.

Since 2026-10-21 `/jobs/search/` redirects to an AI search page (relevance
order, randomized class names), so job cards can no longer be read from the
DOM. Each run opens the search page (proving the session) and then, from
INSIDE that page (real Chrome: its cookies, TLS and headers):

1. Lists the recent window via `voyagerJobsDashJobCards` filtered to
   `timePostedRange` (default r3600) plus the URL's `keywords`, `geoId`, and
   `distance`, paged until collected IDs reach the reported total.
2. Fetches one full posting record (`WebFullJobPosting`) per unseen ID: title,
   description, company (+ industry and description), location, job type,
   workplace and listing times.

Request templates live in markup/linkedin/selectors.json ("api"):
bind-mounted, so a new decoration version is a file edit, not a rebuild.
"""

import asyncio
import json
import random
import re
import time
from datetime import datetime
from urllib.parse import parse_qs, quote, urlsplit

from scrapling.fetchers import AsyncRemoteSession
from scrapling.spiders import Request, Response, Spider

from core import blocklist, db, markup, telegram
from core.browser import patch_no_load_wait

_SIGNED_OUT_PATHS = ("/login", "/checkpoint", "/authwall", "/security-verification", "/uas/login")
_CARD_URN = re.compile(r"^urn:li:fsd_jobPostingCard:\((\d+),")
_GIVE_UP_DETAIL_MINUTES = 45
_MAX_WINDOW_PAGES = 10
_MAX_DETAILS_PER_RUN = 40
_COUNT_AHEAD_MAX = 5
_PROBE_SORT = ("sortBy:List(DD)", "sortBy:List(R)")
_API_TIMEOUT_MS = 15_000

_FETCH_JS = """async ([url, csrf, timeoutMs]) => {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const r = await fetch(url, {credentials: 'include', signal: ctrl.signal, headers: {
      'csrf-token': csrf, 'x-restli-protocol-version': '2.0.0',
      'accept': 'application/vnd.linkedin.normalized+json+2.1', 'x-li-lang': 'en_US'}});
    return {status: r.status, url: r.url, body: await r.text()};
  } catch (e) {
    return {status: 0, url: '', body: String((e && e.name) || e)};
  } finally {
    clearTimeout(timer);
  }
}"""


class ApiShapeError(ValueError):
    """A 200 response without the fields we rely on: LinkedIn changed the API."""


def _wall(ms) -> str | None:
    """Epoch milliseconds -> local wall time (the posted_at format), else None."""
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _text(value) -> str:
    """A voyager TextViewModel's text (or a plain string), stripped."""
    if isinstance(value, dict):
        value = value.get("text")
    return value.strip() if isinstance(value, str) else ""


def _search_filters(url: str, default_window: str = "r3600") -> dict:
    """Extract keywords, geoId, distance, and f_TPR from a LinkedIn search URL."""
    query = parse_qs(urlsplit(url).query)
    keywords = (query.get("keywords") or [""])[0].strip()
    keywords_part = f"keywords:{quote(keywords, safe='')}," if keywords else ""
    return {
        "keywords_part": keywords_part,
        "geo_id": (query.get("geoId") or ["106155005"])[0],
        "distance": (query.get("distance") or ["25"])[0],
        "window": (query.get("f_TPR") or [default_window])[0],
    }


def _parse_cards(body) -> dict:
    """One job-cards page -> {"total", "ids", "unidentified", "cards"}."""
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        raise ApiShapeError("the response has no data object")
    paging, elements = data.get("paging"), data.get("elements")
    total = paging.get("total") if isinstance(paging, dict) else None
    if not isinstance(total, int) or not isinstance(elements, list):
        raise ApiShapeError(
            "expected data.paging.total and data.elements; data has keys "
            + ", ".join(sorted(map(str, data))[:12])
        )
    ids, urns, unidentified = [], {}, 0
    for element in elements:
        union = element.get("jobCardUnion") if isinstance(element, dict) else None
        urn = union.get("*jobPostingCard") if isinstance(union, dict) else None
        match = _CARD_URN.match(urn or "")
        if not match:
            unidentified += 1
            continue
        ids.append(match.group(1))
        urns[urn] = match.group(1)
    cards: dict[str, dict] = {}
    reposted: dict[str, bool] = {}
    for entity in body.get("included") or []:
        if not isinstance(entity, dict):
            continue
        urn = str(entity.get("entityUrn") or "")
        if urn in urns:
            card = cards.setdefault(urns[urn], {})
            card["title"] = _text(entity.get("jobPostingTitle")) or _text(entity.get("title"))
            card["company"] = _text(entity.get("primaryDescription"))
            card["location"] = _text(entity.get("secondaryDescription"))
            for item in entity.get("footerItems") or []:
                if isinstance(item, dict) and item.get("type") == "LISTED_DATE" and _wall(item.get("timeAt")):
                    card["listed_ms"] = int(item["timeAt"])
                    card["listed_at"] = _wall(item["timeAt"])
        elif urn.startswith("urn:li:fsd_jobPosting:") and isinstance(entity.get("repostedJob"), bool):
            reposted[urn.rsplit(":", 1)[1]] = entity["repostedJob"]
    for job_id, flag in reposted.items():
        if job_id in cards:
            cards[job_id]["reposted"] = flag
    return {"total": total, "ids": ids, "unidentified": unidentified, "cards": cards}


def _job_from_posting(body, job_id: str, card: dict) -> tuple[dict | None, str]:
    """A full posting record (WebFullJobPosting) -> (job, problem)."""
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict) or not data:
        return None, "the record has no data object"
    record_id = str(data.get("jobPostingId") or str(data.get("entityUrn") or "").rsplit(":", 1)[-1])
    if record_id != str(job_id):
        return None, f"the record is for job {record_id or '?'}, not {job_id}"
    description = data.get("description")
    description = description.get("text") if isinstance(description, dict) else None
    title = data.get("title") if isinstance(data.get("title"), str) else ""
    if not (title or "").strip() or not (description or "").strip():
        return None, (
            f"title present={bool((title or '').strip())}, description present="
            f"{bool((description or '').strip())}; record keys: {', '.join(sorted(data)[:15])}"
        )
    included = {e.get("entityUrn"): e for e in body.get("included") or [] if isinstance(e, dict)}
    details = data.get("companyDetails") if isinstance(data.get("companyDetails"), dict) else {}
    company = included.get(details.get("company") or details.get("*companyResolutionResult")) or {}
    names = [included.get(urn, {}).get("localizedName") for urn in data.get("workplaceTypes") or []]
    employment = included.get(data.get("employmentStatus")) or {}
    industries = [str(name) for name in company.get("industries") or [] if name]
    extra = {
        "detail_source": "jobs_api",
        "detail_location": data.get("formattedLocation") or card.get("location") or "",
        "workplace": ", ".join(dict.fromkeys(name for name in names if name)),
        "job_type": data.get("formattedEmploymentStatus") or employment.get("localizedName") or "",
        "company_industry": ", ".join(industries),
        "company_description": re.sub(r"\s+", " ", str(company.get("description") or "")).strip(),
        "original_listed_at": _wall(data.get("originalListedAt")),
        "linkedin_reposted": card.get("reposted"),
        "linkedin_state": data.get("jobState"),
    }
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    job = {
        "source": "linkedin",
        "external_id": str(job_id),
        "title": title.strip(),
        "company": (company.get("name") or details.get("companyName") or card.get("company") or "").strip(),
        "posted_at": _wall(data.get("listedAt")) or card.get("listed_at") or now_str,
        "description": description.strip(),
        "link": f"https://www.linkedin.com/jobs/view/{job_id}/",
        "extra": {key: value for key, value in extra.items() if value not in (None, "")},
        "scraped_at": now_str,
    }
    return job, ""


def _job_from_card(job_id: str, card: dict, reason: str) -> dict:
    """Fallback job built from its list card alone when posting fetch fails."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    return {
        "source": "linkedin",
        "external_id": str(job_id),
        "title": card.get("title") or "",
        "company": card.get("company") or "",
        "posted_at": card.get("listed_at") or now_str,
        "description": "",
        "link": f"https://www.linkedin.com/jobs/view/{job_id}/",
        "extra": {
            key: value
            for key, value in {
                "detail_source": "cards_api",
                "detail_status": "fetch_failed",
                "detail_error": reason[:200],
                "detail_location": card.get("location"),
                "linkedin_reposted": card.get("reposted"),
            }.items()
            if value not in (None, "")
        },
        "scraped_at": now_str,
    }


class LinkedInJobSpider(Spider):
    name = "linkedin_job_spider"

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
        self.api = selectors["api"]
        self.cdp_url = cdp_url
        self.url = url
        self.query_name = query_name
        self.seen_ids = seen_ids if seen_ids is not None else db.load_seen_ids("linkedin")
        self.query_name = query_name

        self._page_jobs: list[dict] = []
        self._login_redirect: bool = False
        self._new_count: int = 0
        self._blocked_names: list[str] = []
        self._csrf = ""

        super().__init__(*args, **kwargs)

    def configure_sessions(self, manager):
        manager.add(
            "stealth",
            AsyncRemoteSession(
                cdp_url=self.cdp_url,
                new_context=False,
                # disable_resources=False: page.route() disables Chrome's HTTP cache.
                disable_resources=False,
                timeout=30_000,
                retries=2,
                retry_delay=2,
                page_setup=self.setup_search_page,
            ),
        )

    async def setup_search_page(self, page):
        await patch_no_load_wait(page)

    async def start_requests(self):
        clean_url = re.sub(r"[?&]currentJobId=[^&]+", "", self.url)
        if "?" not in clean_url and "&" in clean_url:
            clean_url = clean_url.replace("&", "?", 1)
        yield Request(
            clean_url,
            callback=self.parse,
            sid="stealth",
            page_action=self.scan_window,
        )

    async def _signed_out(self, page) -> bool:
        if any(part in urlsplit(page.url or "").path.lower() for part in _SIGNED_OUT_PATHS):
            return True
        try:
            cookies = await page.context.cookies("https://www.linkedin.com")
        except Exception:
            return True
        return not any(c.get("name") == "li_at" and c.get("value") for c in cookies)

    async def _csrf_token(self, page) -> str:
        try:
            cookies = await page.context.cookies("https://www.linkedin.com")
        except Exception:
            return ""
        return next((str(c.get("value") or "").strip('"') for c in cookies if c.get("name") == "JSESSIONID"), "")

    async def _api(self, page, url: str) -> tuple[int, dict | None, str]:
        problem = ""
        for attempt in range(2):
            try:
                result = await page.evaluate(_FETCH_JS, [url, self._csrf, _API_TIMEOUT_MS])
            except Exception as exc:
                result, problem = {"status": 0, "url": "", "body": ""}, type(exc).__name__
            status = int(result.get("status") or 0)
            if any(part in urlsplit(result.get("url") or "").path.lower() for part in _SIGNED_OUT_PATHS):
                return 401, None, "redirected to sign-in/checkpoint"
            if status == 200:
                try:
                    return 200, json.loads(result.get("body") or ""), ""
                except ValueError:
                    return 200, None, "the response is not JSON"
            if status == 403 and "CSRF" in str(result.get("body") or "") and not attempt:
                self._csrf = await self._csrf_token(page)
                continue
            problem = problem or (f"HTTP {status}" if status else str(result.get("body") or "no response")[:80])
            if (status and status < 500) or attempt:
                return status, None, problem
            await asyncio.sleep(2)
            problem = ""
        return 0, None, problem

    def _cards_url(self, start: int) -> str:
        filters = _search_filters(self.url, default_window=self.api.get("window", "r3600"))
        return self.api["cards_url"].format(
            start=start,
            count=self.api.get("page_size", 25),
            **filters,
        )

    async def scan_window(self, page):
        self._page_jobs = []
        if await self._signed_out(page):
            self._login_redirect = True
            print(f"[linkedin] Signed out on search page ({urlsplit(page.url or '').path})")
            try:
                markup.save_snapshot("linkedin", "search_redirect", await page.content())
            except Exception:
                pass
            return

        self._csrf = await self._csrf_token(page)
        if not self._csrf:
            print("[linkedin] Missing JSESSIONID cookie for API CSRF token.")
            telegram.notify_failure(
                "LinkedIn API CSRF missing",
                "Signed-in page has no JSESSIONID cookie.",
            )
            return

        window = await self._list_window(page)
        if window is None:
            return
        ids, cards = window
        new = [key for key in ids if key not in self.seen_ids]
        print(f"[linkedin] Window: {len(ids)} job(s), {len(new)} new.")
        if new:
            await self._fetch_new(page, new, cards)

    async def _list_window(self, page) -> tuple[list[str], dict] | None:
        ids: list[str] = []
        cards: dict[str, dict] = {}
        served: list[int] = []
        repeated: list[str] = []
        total, calls = None, 0
        size = int(self.api.get("page_size", 25))
        for start in range(0, size * _MAX_WINDOW_PAGES, size):
            if calls:
                await asyncio.sleep(random.uniform(0.3, 0.8))
            status, body, problem = await self._api(page, self._cards_url(start))
            calls += 1
            if status == 401:
                self._login_redirect = True
                print(f"[linkedin] Job list answered 401 ({problem}).")
                return None
            if body is None:
                print(f"[linkedin] Job list request (start={start}) failed: {problem}")
                telegram.notify_failure(
                    "LinkedIn job list API failed",
                    f"URL: {self.url}\nstart={start}: {problem}",
                )
                return None
            try:
                parsed = _parse_cards(body)
            except ApiShapeError as exc:
                print(f"[linkedin] Job list API changed: {exc}")
                telegram.notify_failure(
                    "LinkedIn job list API changed",
                    f"{exc}. Update api.cards_url in markup/linkedin/selectors.json.",
                )
                return None
            total = parsed["total"] if total is None else total
            fresh = [key for key in parsed["ids"] if key not in cards]
            served.append(len(parsed["ids"]))
            repeated += [key for key in parsed["ids"] if key in cards]
            for key in parsed["ids"]:
                cards.setdefault(key, {}).update(parsed["cards"].get(key, {}))
            ids += fresh
            if not parsed["ids"] or len(ids) >= total:
                break

        if total is not None and 0 < total - len(ids) <= _COUNT_AHEAD_MAX and not repeated and served and served[-1] < size:
            await asyncio.sleep(random.uniform(0.3, 0.8))
            await self._probe(page, ids, cards)
        return ids, cards

    async def _probe(self, page, ids: list[str], cards: dict):
        url = self._cards_url(0)
        if _PROBE_SORT[0] not in url:
            return
        status, body, _ = await self._api(page, url.replace(*_PROBE_SORT))
        if body is None:
            return
        try:
            parsed = _parse_cards(body)
        except ApiShapeError:
            return
        found = list(dict.fromkeys(key for key in parsed["ids"] if key not in cards))
        for key in found:
            cards[key] = parsed["cards"].get(key, {})
        ids += found

    async def _fetch_new(self, page, new: list[str], cards: dict):
        new = sorted(new, key=lambda key: cards.get(key, {}).get("listed_ms") or 0)
        batch = new[:_MAX_DETAILS_PER_RUN]
        failures, shape_problems, stop = {}, {}, ""
        for job_id in batch:
            card = cards.get(job_id, {})
            if not stop:
                await asyncio.sleep(random.uniform(0.5, 1.2))
                status, body, problem = await self._api(page, self.api["posting_url"].format(job_id=job_id))
                if status == 401:
                    self._login_redirect = True
                    break
                if status == 404:
                    continue
                if body is not None:
                    job, problem = _job_from_posting(body, job_id, card)
                    if job is None:
                        shape_problems[job_id] = problem
                        if card.get("title"):
                            self._persist_job(_job_from_card(job_id, card, "record unusable: " + problem))
                        continue
                    if job["extra"].get("linkedin_state", "LISTED") != "LISTED":
                        continue
                    self._persist_job(job)
                    continue
                failures[job_id] = problem
                if status in (403, 429):
                    stop = problem
            listed = card.get("listed_ms")
            if card.get("title") and (not listed or time.time() * 1000 - listed >= _GIVE_UP_DETAIL_MINUTES * 60_000):
                self._persist_job(_job_from_card(job_id, card, failures.get(job_id) or stop or "not fetched"))

        if shape_problems:
            telegram.notify_failure(
                "LinkedIn posting API changed",
                "; ".join(f"{k}: {v}" for k, v in list(shape_problems.items())[:2]),
            )

    def _persist_job(self, job: dict):
        self.seen_ids.add(job["external_id"])
        if blocklist.is_blocked(job["source"], job.get("company") or ""):
            db.mark_seen(job["source"], job["external_id"])
            self._blocked_names.append(job.get("company") or "?")
            return
        db.save_job(job)
        self._page_jobs.append(job)
        self._new_count += 1
        print(f"  [ok] {job['title'][:45]} ({job.get('company', '')[:20]})")

    async def parse(self, response: Response):
        for job in self._page_jobs:
            yield job
        if self._new_count:
            sent = telegram.notify_jobs(db.get_unnotified("linkedin"))
            if sent:
                print(f"[linkedin] Notified {sent} job(s)")


def scrape(selectors: dict, cdp_url: str, url: str, seen_ids: set | None = None, query_name: str = "") -> dict:
    """Run the spider. Returns {'items': [...], 'login_redirect': bool, 'new_count': int, 'blocked_names': list}."""
    spider = LinkedInJobSpider(
        selectors=selectors, cdp_url=cdp_url, url=url, seen_ids=seen_ids, query_name=query_name
    )
    result = spider.start()
    items = list(result.items)
    print(
        f"[spider] {len(items)} item(s) scraped in {result.stats.elapsed_seconds:.1f}s"
    )
    return {
        "items": items,
        "login_redirect": spider._login_redirect,
        "new_count": spider._new_count,
        "blocked_names": spider._blocked_names,
    }
