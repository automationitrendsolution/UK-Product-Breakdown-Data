"""Sellerboard in a browser (Playwright): sign-in, report download, page inspection.

The login page is protected by reCAPTCHA, which refuses browsers started by
automation ("invalid login" with the right password). So the job never types a
password: a person signs in once with ``run.py --login`` in an ordinary Google
Chrome, the session is saved to data/browser/session.json, and scheduled runs
reuse it headless. When Sellerboard ends the session the run stops with
SignInNeeded (exit 3) and someone signs in again.

The export clicks live in config/selectors.json, so a change to Sellerboard's page
is fixed there (exit 4 plus a screenshot in data/screenshots/ shows what changed).
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import os
import re
import subprocess
import time
from pathlib import Path

from .config import Settings
from .excel import filename_period
from .exceptions import ConfigurationError, DownloadFailed, PageChanged, SignInNeeded
from .logging_config import get_logger

APP_URL = "https://app.sellerboard.com"
LOGIN_URL = f"{APP_URL}/en/auth/login"
CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)

log = get_logger("sellerboard")


def is_login_page(url: str) -> bool:
    return "/auth/login" in url


def find_chrome() -> str | None:
    for candidate in CHROME_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe"
    return str(local) if local.is_file() else None


def _save_session(context, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    context.storage_state(path=str(path))
    try:
        path.chmod(0o600)  # the cookies are as good as the password
    except OSError:
        pass


def _load_selectors(settings: Settings) -> dict:
    try:
        return json.loads(settings.selectors_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigurationError(f"cannot read {settings.selectors_file}: {exc}") from None


# --------------------------------------------------------------------------- sign-in


AUTOMATIC_RETRY_AFTER = dt.timedelta(hours=24)


def login(settings: Settings, *, headed: bool, timeout_minutes: int = 20) -> None:
    """Save a session for scheduled runs: in a Chrome window when there is a screen,
    otherwise in the terminal with the .env credentials."""
    if not headed:
        credential_login(settings, automatic=False)
        return
    chrome = find_chrome()
    if chrome is None:
        raise ConfigurationError("Google Chrome is not installed; it is needed for the one-time sign-in")
    _chrome_login(settings, chrome, timeout_minutes=timeout_minutes)


def _attempts_file(settings: Settings) -> Path:
    return settings.session_file.parent / "login-attempts.json"


def _last_failure(settings: Settings) -> dt.datetime | None:
    try:
        record = json.loads(_attempts_file(settings).read_text(encoding="utf-8"))
        return dt.datetime.fromisoformat(record["last_failure"]) if record.get("last_failure") else None
    except (OSError, ValueError, KeyError):
        return None


def _record_attempt(settings: Settings, ok: bool, detail: str) -> None:
    path = _attempts_file(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"last_attempt": dt.datetime.now().isoformat(timespec="seconds"), "ok": ok, "detail": detail[:300]}
    record["last_failure"] = None if ok else record["last_attempt"]
    path.write_text(json.dumps(record, indent=1), encoding="utf-8")


def credential_login(settings: Settings, *, automatic: bool) -> None:
    """Sign in headless with SELLERBOARD_LOGIN_EMAIL/PASSWORD and save the session.

    Exactly one attempt, like a person would make: fill the form, tick "Keep me
    logged in", click Continue. Nothing works around the page's reCAPTCHA; if
    Sellerboard refuses, the reason and a screenshot are reported and, for
    automatic (scheduled) attempts, no new attempt is made for 24 hours, because
    repeated failed sign-ins lock the account.
    """
    import sys

    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright

    if not (settings.login_email and settings.login_password):
        raise SignInNeeded("set SELLERBOARD_LOGIN_EMAIL and SELLERBOARD_LOGIN_PASSWORD in .env, or copy a "
                           f"session.json from a PC to {settings.session_file}")
    last = _last_failure(settings)
    if automatic and last and dt.datetime.now() - last < AUTOMATIC_RETRY_AFTER:
        raise SignInNeeded(f"the last automatic sign-in was refused at {last:%Y-%m-%d %H:%M}; not trying again "
                           "for 24 hours so the account is not locked. Run `python run.py --login` by hand.")
    if last:
        print(f"note: the previous sign-in was refused at {last:%Y-%m-%d %H:%M}", flush=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1400, "height": 900}, locale="en-GB")
        page = context.new_page()
        try:
            print("opening the Sellerboard login page ...", flush=True)
            page.goto(LOGIN_URL, wait_until="networkidle", timeout=90_000)
            page.fill("#username", settings.login_email)
            page.fill("#password", settings.login_password)
            keep = page.locator("#keeploggedin")
            try:
                if not keep.is_checked():
                    keep.check(timeout=5_000)
            except PlaywrightTimeout:
                page.get_by_text("Keep me logged in").first.click()
            print(f"signing in as {settings.login_email} (one attempt) ...", flush=True)
            page.locator("button[type=submit]").first.click()
            try:
                page.wait_for_url(lambda url: not is_login_page(url), timeout=45_000)
            except PlaywrightTimeout:
                pass

            code_box = page.locator("input[autocomplete=one-time-code], input[name*=code i], input[name*=otp i]")
            if is_login_page(page.url) and code_box.count() and sys.stdin.isatty():
                code = input("Sellerboard verification code: ").strip()
                code_box.first.fill(code)
                code_box.first.press("Enter")
                try:
                    page.wait_for_url(lambda url: not is_login_page(url), timeout=45_000)
                except PlaywrightTimeout:
                    pass

            if is_login_page(page.url):
                messages = [t.strip() for t in page.locator(
                    ".alert, .error, .invalid-feedback, .help-block, .form-error, [class*=error]").all_inner_texts()
                    if t.strip()]
                detail = "; ".join(dict.fromkeys(messages))[:200] or "no message shown"
                shot = _screenshot(page, settings, "login-refused")
                _record_attempt(settings, False, detail)
                raise SignInNeeded(f"Sellerboard did not accept the sign-in ({detail}); see {shot}. "
                                   "Do not retry repeatedly: copy a session.json from a PC instead.")
            _save_session(context, settings.session_file)
            _record_attempt(settings, True, page.url)
            print(f"signed in; session saved to {settings.session_file}", flush=True)
        finally:
            browser.close()


def _chrome_login(settings: Settings, chrome: str, *, port: int = 9222, timeout_minutes: int = 20) -> None:
    """Chrome runs as an ordinary browser with its own profile; Playwright only attaches
    through the local debugging port to save the session once the person is signed in."""
    from playwright.sync_api import sync_playwright

    settings.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
    process = subprocess.Popen([
        chrome, f"--user-data-dir={settings.chrome_profile_dir}", f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check", LOGIN_URL,
    ])
    saved = False
    try:
        with sync_playwright() as p:
            browser = None
            for _ in range(30):
                try:
                    browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
                    break
                except Exception:
                    if process.poll() is not None:
                        break
                    time.sleep(1)
            if browser is None:
                raise SignInNeeded(f"could not attach to Chrome (is another Chrome using port {port}?)")
            context = browser.contexts[0]
            print("Sign in in the Chrome window (tick 'Keep me logged in'), then close Chrome.", flush=True)
            seen: set[str] = set()
            deadline = time.monotonic() + timeout_minutes * 60
            last_save = 0.0
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    for page in context.pages:
                        where = page.url.split("?")[0]
                        if where not in seen:
                            seen.add(where)
                            print(f"page: {where}", flush=True)
                    signed_in = any(APP_URL in pg.url and not is_login_page(pg.url) for pg in context.pages)
                    if signed_in and time.monotonic() - last_save > 5:
                        _save_session(context, settings.session_file)
                        last_save = time.monotonic()
                        if not saved:
                            saved = True
                            print(f"Signed in; session saved to {settings.session_file}", flush=True)
                except Exception:
                    if process.poll() is not None:
                        break
                # A Playwright call, not time.sleep: the sync API only takes in page events
                # (navigation, so page.url) while it is inside one of its own calls.
                try:
                    context.pages[0].wait_for_timeout(1000)
                except Exception:
                    time.sleep(1)
    finally:
        if process.poll() is None:
            process.terminate()
    if not saved:
        raise SignInNeeded("Chrome was closed before signing in; no session saved")


# --------------------------------------------------------------------------- headless use


def _require_session(settings: Settings) -> None:
    if not settings.session_file.is_file():
        raise SignInNeeded(f"no saved session at {settings.session_file}: run `python run.py --login`")


def _open(p, settings: Settings, headless: bool):
    _require_session(settings)
    browser = p.chromium.launch(headless=headless)
    context = browser.new_context(storage_state=str(settings.session_file), accept_downloads=True,
                                  viewport={"width": 1600, "height": 1000})
    return browser, context


# Chromium's words for "this navigation was replaced by another one" (the page reloading itself).
_NAVIGATION_REPLACED = ("net::ERR_ABORTED", "interrupted by another navigation", "frame was detached")


def _goto(page, url: str, attempts: int = 3) -> None:
    """Load url. When the page is navigating by itself at that moment (Sellerboard reloads
    after an account switch), that navigation cancels ours: wait for it to end and retry."""
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    for attempt in range(1, attempts + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            break
        except PlaywrightTimeout:
            raise
        except PlaywrightError as exc:
            if attempt == attempts or not any(words in str(exc) for words in _NAVIGATION_REPLACED):
                raise
            log.info("the page was reloading by itself while opening %s; trying again", url)
            try:
                page.wait_for_load_state("load", timeout=60_000)
            except PlaywrightError:
                pass
            page.wait_for_timeout(2_000)
    page.wait_for_load_state("networkidle", timeout=60_000)
    if is_login_page(page.url):
        raise SignInNeeded("Sellerboard ended the saved session: run `python run.py --login`")


def _screenshot(page, settings: Settings, name: str) -> Path:
    path = settings.screenshot_dir / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{name}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        page.screenshot(path=str(path), full_page=True)
    except Exception:
        pass
    try:  # the visible text says which page it really was (a pop-up, a notice, another account)
        path.with_suffix(".txt").write_text(f"{page.url}\n\n{page.inner_text('body', timeout=5_000)}", encoding="utf-8")
    except Exception:
        pass
    return path


def _page_hint(page, limit: int = 300) -> str:
    """The start of the page's visible text, for the error line in cron.log, so a failure
    says what was on screen without opening the screenshot on the server."""
    try:
        text = " ".join(page.inner_text("body", timeout=5_000).split())
    except Exception:
        return ""
    return f'; page shows: "{text[:limit]}{"..." if len(text) > limit else ""}"'


# Closes the floating box around the notice text: its close control when there is one,
# then hides the box anyway, so it can no longer cover the export form.
_CLOSE_NOTICE_JS = """(text) => {
    const hits = [...document.querySelectorAll('body *')].filter(e => (e.innerText || '').includes(text));
    const hit = hits[hits.length - 1];
    if (!hit) return 'gone';
    let box = hit;
    while (box.parentElement && box.parentElement !== document.body
           && !['fixed', 'absolute', 'sticky'].includes(getComputedStyle(box).position)) box = box.parentElement;
    const close = [...box.querySelectorAll('[aria-label*="close" i], [class*="close" i], [data-dismiss], [data-bs-dismiss], button, a')]
        .find(e => /close|dismiss/i.test(e.getAttribute('aria-label') || '') || /close/i.test(String(e.className))
                   || e.hasAttribute('data-dismiss') || e.hasAttribute('data-bs-dismiss')
                   || /^(×|✕|x|close|got it|ok|dismiss)$/i.test((e.innerText || '').trim()));
    if (close) close.click();
    box.style.setProperty('display', 'none', 'important');
    document.querySelectorAll('.modal-backdrop').forEach(e => e.remove());
    return close ? 'closed' : 'hidden';
}"""


def _close_notices(page, selectors: dict) -> None:
    """Sellerboard announcements (e.g. "sellerboard MCP update") float over the page and
    swallow clicks; close any listed in selectors.json whenever one shows up."""
    for text in selectors.get("notices", []):
        def close(_, text=text):
            log.info("closed Sellerboard notice %r (%s)", text, page.evaluate(_CLOSE_NOTICE_JS, text))
        page.add_locator_handler(page.get_by_text(text).first, close, no_wait_after=True)


def _template_values(start: dt.date, end: dt.date) -> dict:
    # The export form keeps the range as UTC-midnight timestamps of the From and To days.
    return {"start": start, "end": end, "start_ts": calendar.timegm(start.timetuple()),
            "end_ts": calendar.timegm(end.timetuple())}


ACCOUNT_ITEM = "[data-accountfilter-dropdown] a[data-account]"  # one entry per account in the account menu


def _current_account(page, selectors: dict) -> str:
    return page.locator(selectors["account_opener"]).first.inner_text(timeout=30_000).strip()


def _choose_account(page, selectors: dict, wanted: str) -> None:
    """Open the account menu and click ``wanted``. If something covers the menu (a pop-up,
    a notice) and the clicks time out, the entry is clicked directly, as the page's own
    script only needs the click on that link."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    entries = page.locator(selectors.get("account_item", ACCOUNT_ITEM))
    entry = entries.filter(has_text=re.compile(rf"^\s*{re.escape(wanted)}\s*$")).first
    if not entry.count():
        names = [" ".join(t.split()) for t in entries.all_text_contents()]
        raise PageChanged(f"Sellerboard account {wanted!r} is not in the account menu (found: {', '.join(names) or 'none'})")
    try:
        page.locator(selectors["account_opener"]).first.click(timeout=15_000)
        entry.click(timeout=15_000)
    except PlaywrightTimeout as exc:
        log.warning("the account menu did not respond (%s); clicking %r directly", _timeout_reason(exc), wanted)
        page.keyboard.press("Escape")
        entry.dispatch_event("click", timeout=15_000)
    # The page now switches the account and reloads itself: let that finish before going on.
    page.wait_for_timeout(2_000)
    page.wait_for_load_state("load", timeout=60_000)


def _timeout_reason(exc) -> str:
    """The first line of a Playwright timeout, plus the line naming what covered the target
    ("<div ...> intercepts pointer events"), so cron.log says what was in the way."""
    lines = [line.strip(" -") for line in str(exc).splitlines() if line.strip()]
    covering = next((line for line in reversed(lines) if "intercepts pointer events" in line), "")
    return f"{lines[0] if lines else 'timeout'}{'; ' + covering[:200] if covering else ''}"


def _ensure_account(page, selectors: dict, settings: Settings) -> None:
    """Switch Sellerboard to the configured account (e.g. Uk-AMZ) if another one is selected.

    The account is chosen for the whole login, not for this browser only, so the other job
    (UK/US) normally leaves its own account selected. A switch that times out or does not
    take is tried once more on a freshly loaded export page.
    """
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    wanted = settings.account or selectors.get("account")
    if not wanted:
        return
    _dismiss_leftover_export(page)
    current = _current_account(page, selectors)
    if current == wanted:
        return
    for attempt in (1, 2):
        try:
            _choose_account(page, selectors, wanted)
            page.wait_for_load_state("networkidle", timeout=90_000)
        except PlaywrightTimeout as exc:
            if attempt == 2:
                raise
            log.warning("switching to account %r timed out (%s); reloading and trying once more",
                        wanted, _timeout_reason(exc))
        _goto(page, selectors["reports_url"])
        _dismiss_leftover_export(page)
        current = _current_account(page, selectors)
        if current == wanted:
            log.info("switched Sellerboard account to %s", wanted)
            return
        log.warning("account is still %r after choosing %r", current, wanted)
    shot = _screenshot(page, settings, "account-switch")
    raise PageChanged(f"could not switch to Sellerboard account {wanted!r} (still {current!r}){_page_hint(page)}; "
                      f"see {shot}")


def _locate(page, selector: str | list[str]):
    """One selector, or a list of alternatives (the first one on the page is used), so a
    small wording change on Sellerboard's page does not stop the export."""
    alternatives = [selector] if isinstance(selector, str) else list(selector)
    locator = page.locator(alternatives[0])
    for alternative in alternatives[1:]:
        locator = locator.or_(page.locator(alternative))
    return locator.first


def _run_step(page, step: dict, values: dict, number: int) -> None:
    action = step["action"]
    target = _locate(page, step["selector"])
    value = str(step.get("value", "")).format(**values)
    if action == "click":
        target.click(timeout=30_000)
    elif action == "fill":
        target.fill(value, timeout=30_000)
    elif action == "press":
        target.press(value, timeout=30_000)
    elif action == "check":  # a styled checkbox: click its label, then confirm the input is ticked
        if not target.is_checked(timeout=30_000):
            page.locator(step["click"]).first.click(timeout=30_000)
        if not target.is_checked():
            raise PageChanged(f"step {number}: {step['selector']} did not become checked")
    elif action == "expect_checked":
        if not target.is_checked(timeout=30_000):
            raise PageChanged(f"step {number}: {step['selector']} is not checked")
    elif action == "expect_value":
        actual = target.input_value(timeout=30_000)
        if actual != value:
            raise PageChanged(f"step {number}: {step['selector']} is {actual!r}, expected {value!r}")
    else:
        raise ConfigurationError(f"selectors.json step {number}: unknown action {action!r}")


def _cancel_export(page) -> None:
    """Press Cancel on Sellerboard's "Downloading" pop-up, so an export we stopped waiting
    for is not left preparing in Sellerboard's queue ahead of the next run's export."""
    try:
        page.get_by_role("button", name="Cancel", exact=True).filter(visible=True).first.click(timeout=5_000)
        log.info("cancelled the unfinished Sellerboard export")
    except Exception:
        pass


def _dismiss_leftover_export(page, wait_ms: int = 3_000) -> None:
    """A "Downloading" pop-up left by an earlier run that was stopped (cron timeout, crash)
    covers the export list and the account menu: cancel it before using the page.

    The pop-up fades in a moment after the page has loaded, so this waits ``wait_ms`` for
    it; and only a visible one counts (the page always holds a hidden copy).
    """
    popup = page.get_by_text("Downloading").filter(visible=True).first
    try:
        popup.wait_for(state="visible", timeout=wait_ms)
    except Exception:
        return
    log.warning("an earlier Sellerboard export was still open; cancelling it")
    _cancel_export(page)
    try:
        popup.wait_for(state="hidden", timeout=30_000)
    except Exception:
        page.keyboard.press("Escape")  # no Cancel button: close the pop-up so it stops covering the page


def fetch_report(settings: Settings, start: dt.date, end: dt.date, *, headless: bool = True) -> Path:
    """Export "Dashboard by product" for start..end (both included) into data/incoming/.

    The form is filled and checked first; only the final Download click waits for a
    file, so an early or accidental submit can never be taken for the result. The
    file name's period must match the request, or the file goes to data/failed/.
    """
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright

    selectors = _load_selectors(settings)
    steps, download_step = selectors.get("export_steps") or [], selectors.get("download_step")
    if not selectors.get("verified") or not steps or not download_step:
        raise PageChanged(
            "the Sellerboard export steps in config/selectors.json are not filled in yet: after --login, run "
            "--inspect-page and record the export clicks there"
        )
    _require_session(settings)
    timeout_ms = int(selectors.get("download_timeout_seconds", 300)) * 1000
    values = _template_values(start, end)
    with sync_playwright() as p:
        browser, context = _open(p, settings, headless)
        page = context.new_page()
        _close_notices(page, selectors)
        try:
            # Timeouts here are about reaching the export form as the right account, not the
            # download: report them as such (they used to read "no download within ...s").
            stage = "opening the export page"
            try:
                _goto(page, selectors["reports_url"])
                stage = f"switching to account {settings.account or selectors.get('account')!r}"
                _ensure_account(page, selectors, settings)
            except PlaywrightTimeout as exc:
                shot = _screenshot(page, settings, "account-switch")
                first_line = _timeout_reason(exc)
                raise PageChanged(f"timed out {stage} at {page.url} ({first_line}){_page_hint(page)}; "
                                  f"see {shot}") from None
            _dismiss_leftover_export(page)
            for number, step in enumerate(steps, 1):
                try:
                    try:
                        _run_step(page, step, values, number)
                    except PlaywrightTimeout:
                        if number != 1:
                            raise
                        # Right after an account switch the export list is sometimes not shown
                        # yet: load the export page once more before giving up.
                        log.warning("export step 1 not found; reloading the export page once")
                        _goto(page, selectors["reports_url"])
                        _dismiss_leftover_export(page)
                        _run_step(page, step, values, number)
                except PlaywrightTimeout:
                    hint = _page_hint(page)
                    shot = _screenshot(page, settings, "page-changed")
                    raise PageChanged(f"export step {number} ({step['selector']}) not found at {page.url}{hint}; "
                                      f"see {shot}") from None
                except PageChanged as exc:
                    shot = _screenshot(page, settings, "page-changed")
                    raise PageChanged(f"{exc}; see {shot}") from None
            with page.expect_download(timeout=timeout_ms) as pending:
                _run_step(page, download_step, values, len(steps) + 1)
            download = pending.value
            name = download.suggested_filename
            period = filename_period(name)
            folder = settings.incoming_dir if period == (start, end) else settings.failed_dir
            target = folder / name
            if target.exists():
                target = target.with_name(f"{target.stem}_{dt.datetime.now():%H%M%S}{target.suffix}")
            download.save_as(str(target))
            _save_session(context, settings.session_file)  # keep the refreshed cookies
            if folder is settings.failed_dir:
                raise DownloadFailed(f"Sellerboard returned {name} for {period}, not {start}..{end}; kept in data/failed/")
            log.info("downloaded %s", target.name)
            return target
        except PlaywrightTimeout:
            hint = _page_hint(page)
            shot = _screenshot(page, settings, "download-timeout")
            _cancel_export(page)
            raise DownloadFailed(f"no download within {timeout_ms // 1000}s{hint}; see {shot}") from None
        except PlaywrightError as exc:
            raise DownloadFailed(f"browser error: {exc}") from None
        finally:
            browser.close()


def inspect_page(settings: Settings, *, headless: bool = True) -> tuple[Path, Path]:
    """Screenshot of the dashboard plus a JSON list of its controls, for config/selectors.json."""
    from playwright.sync_api import sync_playwright

    url = _load_selectors(settings).get("dashboard_url", f"{APP_URL}/en/dashboard")
    _require_session(settings)
    with sync_playwright() as p:
        browser, context = _open(p, settings, headless)
        page = context.new_page()
        try:
            _goto(page, url)
            shot = _screenshot(page, settings, "inspect")
            controls = page.evaluate("""() => [...document.querySelectorAll(
                'button, a, input, select, [role=button], [role=menuitem], [data-toggle], [data-target]')]
                .filter(e => e.offsetParent !== null)
                .map(e => ({tag: e.tagName.toLowerCase(), text: (e.innerText || e.value || '').trim().slice(0, 80),
                            id: e.id || null, name: e.getAttribute('name'), type: e.getAttribute('type'),
                            cls: e.className && typeof e.className === 'string' ? e.className.slice(0, 120) : null,
                            aria: e.getAttribute('aria-label'), href: e.getAttribute('href'),
                            data: Object.fromEntries([...e.attributes].filter(a => a.name.startsWith('data-'))
                                                     .map(a => [a.name, a.value.slice(0, 80)]))}))""")
            controls_file = shot.with_suffix(".json")
            controls_file.write_text(json.dumps({"url": page.url, "controls": controls}, indent=1,
                                                ensure_ascii=False), encoding="utf-8")
            _save_session(context, settings.session_file)
            return shot, controls_file
        finally:
            browser.close()
