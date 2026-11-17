"""LinkedIn job board: login + scrape orchestration.

Chrome lifecycle: we launch ONE real Chrome with an HTTP DevTools endpoint
(CDP) so the session can be attached live from the host (localhost:9222) for
debugging and manual 2FA/checkpoint solves. The login session and the scrape
spider both connect to that same Chrome over cdp_url and reuse its default
(persistent profile) context, so the login cookies carry into the scrape.
"""

import signal

from scrapling.fetchers import StealthySession

from boards.base import JobBoard
from boards.linkedin import login, scraper
from config import (
    CHROME_DEBUG_PORT,
    HEADLESS,
    KILL_CHROME_ON_START,
    LINKEDIN_ENABLED,
    LINKEDIN_LOGIN_URL,
    LINKEDIN_PROFILE_DIR,
    LINKEDIN_SEARCH_URLS,
)
from core import db, login_state, telegram
from core.browser import (
    cdp_url_for,
    install_cdp_default_context_patch,
    launch_cdp_chrome,
    patch_no_load_wait,
    stop_chrome,
)

def _timeout_handler(signum, frame):
    print("[linkedin] Hard timeout (5m) reached — terminating process to avoid container hang.")
    try:
        from core import telegram
        telegram.notify_failure(
            "LinkedIn run timed out",
            "The LinkedIn scraper exceeded the 5-minute timeout and was forcefully terminated to prevent hanging.",
        )
    except Exception:
        pass
    import os
    os._exit(1)

install_cdp_default_context_patch()


class LinkedInBoard(JobBoard):
    name = "linkedin"
    requires_login = True
    enabled = LINKEDIN_ENABLED

    def run(self) -> int:
        # Cooldown active — don't even start the browser. (Also re-checked
        # inside page_action as a safety net.)
        if login_state.is_blocked():
            remaining = login_state.remaining_seconds()
            print(f"[linkedin] Skipping run — blocked for {remaining}s.")
            run_id = db.start_run(self.name)
            db.finish_run(run_id, "blocked")
            return 0

        # Maxed retries + cooldown expired -> fresh login. The profile must
        # be wiped BEFORE the browser starts (never from under a live Chrome).
        if login_state.should_wipe_profile():
            print("[linkedin] Cooldown over, retry count maxed — wiping profile.")
            login.wipe_profile()
            login_state.reset_retries()

        # Clean up zombie Chrome from crashed runs — must happen BEFORE we
        # start our own browser (inside a page_action it would kill itself).
        login.kill_zombie_chrome()

        cdp = cdp_url_for(CHROME_DEBUG_PORT)
        chrome = launch_cdp_chrome(
            LINKEDIN_PROFILE_DIR, CHROME_DEBUG_PORT, headless=HEADLESS,
            clean_locks=KILL_CHROME_ON_START,
        )

        try:
            return self._run(chrome, cdp)
        except Exception as e:
            telegram.notify_failure(
                "LinkedIn board failed",
                str(e),
            )
            print(f"[linkedin] Run failed: {e}")
            return 0
        finally:
            stop_chrome(chrome)

    def _run(self, chrome, cdp: str) -> int:
        outcome: dict = {"ok": False}

        def page_action(page):
            outcome["ok"] = login.ensure_logged_in(page, self.selectors)

        try:
            with StealthySession(
                cdp_url=cdp,
                disable_resources=False,
                timeout=30_000,
                page_setup=patch_no_load_wait,
                page_action=page_action,
            ) as session:
                print("[linkedin] Opening login page (redirects to feed if active)")
                session.fetch(LINKEDIN_LOGIN_URL, wait=5000)

            if not outcome["ok"]:
                print("[linkedin] Login check failed — skipping scrape.")
                run_id = db.start_run(self.name)
                db.finish_run(run_id, "login_failed")
                return 0

            total_new = 0
            seen_ids = db.load_seen_ids(self.name)

            for query in LINKEDIN_SEARCH_URLS:
                url_str = query.url if hasattr(query, "url") else str(query)
                name_str = query.name if hasattr(query, "name") else ""
                log_suffix = f" ({name_str})" if name_str else ""
                print(f"[linkedin] Starting scrape for URL: {url_str}{log_suffix}")
                run_id = db.start_run(self.name, url=url_str, query_name=name_str)
                old_handler = None
                if hasattr(signal, "SIGALRM"):
                    old_handler = signal.signal(signal.SIGALRM, _timeout_handler)
                    signal.alarm(300)

                try:
                    result = scraper.scrape(
                        self.selectors,
                        cdp_url=cdp,
                        url=url_str,
                        query_name=name_str,
                        seen_ids=seen_ids,
                    )

                    if result["login_redirect"]:
                        print("[linkedin] Session died mid-scrape — aborting.")
                        db.finish_run(run_id, "session_expired", error="Redirected to login")
                        telegram.notify_failure(
                            "LinkedIn session expired mid-scrape",
                            "The browser was redirected to login while scraping."
                            " The next run will re-login.",
                            hint="Open chrome://inspect (target localhost:9222) if it persists",
                        )
                        return total_new

                    new_count = result["new_count"]
                    blocked_names = result["blocked_names"]
                    total_new += new_count

                    if blocked_names:
                        print(
                            f"[linkedin] Filtered out {len(blocked_names)} blocked-company"
                            f" job(s): {', '.join(sorted(set(blocked_names)))}"
                        )
                    print(f"[linkedin] Saved {new_count} new job(s) for this URL")
                    db.finish_run(run_id, "ok", jobs_found=new_count)

                except Exception as e:
                    print(f"[linkedin] Error scraping URL {url}: {e}")
                    db.finish_run(run_id, "error", error=str(e))
                    telegram.notify_failure("LinkedIn URL failed", f"URL: {url}\nError: {e}")
                finally:
                    if hasattr(signal, "SIGALRM"):
                        signal.alarm(0)
                        if old_handler:
                            signal.signal(signal.SIGALRM, old_handler)

            return total_new

        except SystemExit:
            raise
        except Exception as e:
            telegram.notify_failure(
                "LinkedIn board failed",
                str(e),
            )
            print(f"[linkedin] Run failed: {e}")
            return 0
