"""NaukriGulf job board: Akamai-protected, client-rendered, public (no login).

Same Chrome/CDP model as the other boards: we launch it with an HTTP
DevTools endpoint (localhost:9222) and the spider connects to it.
The persistent profile keeps Akamai's sensor cookies and trust history.
Jobs come from the search API response the page itself receives (see
boards/naukrigulf/scraper.py).
"""

import signal

from boards.base import JobBoard
from boards.naukrigulf import scraper
from config import (
    CHROME_DEBUG_PORT,
    HEADLESS,
    KILL_CHROME_ON_START,
    NAUKRIGULF_ENABLED,
    NAUKRIGULF_PROFILE_DIR,
    NAUKRIGULF_SEARCH_URLS,
)
from core import db, telegram
from core.browser import (
    cdp_url_for,
    install_cdp_default_context_patch,
    launch_cdp_chrome,
    stop_chrome,
)


def _timeout_handler(signum, frame):
    print("[naukrigulf] Timeout (5m) reached — aborting this URL.")
    raise TimeoutError("NaukriGulf URL scrape exceeded the 5-minute timeout.")


install_cdp_default_context_patch()


class NaukriGulfBoard(JobBoard):
    name = "naukrigulf"
    requires_login = False
    enabled = NAUKRIGULF_ENABLED

    def run(self) -> int:
        chrome = launch_cdp_chrome(
            NAUKRIGULF_PROFILE_DIR,
            CHROME_DEBUG_PORT,
            headless=HEADLESS,
            clean_locks=KILL_CHROME_ON_START,
        )

        total_new = 0
        seen_ids = db.load_seen_ids(self.name)

        try:
            for query in NAUKRIGULF_SEARCH_URLS:
                url_str = query.url if hasattr(query, "url") else str(query)
                name_str = query.name if hasattr(query, "name") else ""
                log_suffix = f" ({name_str})" if name_str else ""
                print(f"[naukrigulf] Starting scrape for URL: {url_str}{log_suffix}")
                run_id = db.start_run(self.name, url=url_str, query_name=name_str)
                old_handler = None
                if hasattr(signal, "SIGALRM"):
                    old_handler = signal.signal(signal.SIGALRM, _timeout_handler)
                    signal.alarm(300)

                try:
                    result = scraper.scrape(
                        self.selectors,
                        cdp_url=cdp_url_for(CHROME_DEBUG_PORT),
                        url=url_str,
                        query_name=name_str,
                        seen_ids=seen_ids,
                    )

                    new_count = result["new_count"]
                    blocked_names = result["blocked_names"]
                    total_new += new_count

                    if blocked_names:
                        print(
                            f"[naukrigulf] Filtered out {len(blocked_names)} blocked-company"
                            f" job(s): {', '.join(sorted(set(blocked_names)))}"
                        )
                    print(f"[naukrigulf] Saved {new_count} new job(s) for this URL")
                    db.finish_run(run_id, "ok", jobs_found=new_count)

                except Exception as e:
                    print(f"[naukrigulf] Error scraping URL {url_str}: {e}")
                    db.finish_run(run_id, "error", error=str(e))
                    telegram.notify_failure(
                        "NaukriGulf URL failed", f"URL: {url_str}\nError: {e}"
                    )
                finally:
                    if hasattr(signal, "SIGALRM"):
                        signal.alarm(0)
                        if old_handler:
                            signal.signal(signal.SIGALRM, old_handler)

            return total_new

        except Exception as e:
            telegram.notify_failure("NaukriGulf board failed", str(e))
            print(f"[naukrigulf] Run failed: {e}")
            return 0
        finally:
            stop_chrome(chrome)
