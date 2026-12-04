"""A Sellerboard announcement floating over the export page must not block the export clicks."""
from __future__ import annotations

import pytest

from app import sellerboard

PAGE = """<html><body>
<a id="report" href="#" onclick="document.title='clicked'" style="display:block;width:300px">Dashboard by product</a>
<div id="notice" style="position:fixed;inset:0;background:#fff;z-index:10">
  <div><b>sellerboard MCP update</b><p>Now you can let your connected AI assistant read ...</p>{close}</div>
</div>
</body></html>"""


@pytest.mark.parametrize("close", ['<button class="btn-close" onclick="this.closest(\'#notice\').remove()">×</button>', ""],
                         ids=["with-close-button", "without-close-button"])
def test_notice_over_the_page_is_closed_before_clicking(close):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(PAGE.replace("{close}", close))
            with pytest.raises(Exception):   # without the handler the notice swallows the click
                page.locator('text="Dashboard by product"').first.click(timeout=1_000)
            sellerboard._close_notices(page, {"notices": ["sellerboard MCP update"]})
            sellerboard._run_step(page, {"action": "click", "selector": 'text="Dashboard by product"'}, {}, 1)
            assert page.title() == "clicked"
        finally:
            browser.close()


def test_step_selector_may_list_alternatives():
    """A reworded export entry is still found through the fallback in selectors.json."""
    from playwright.sync_api import sync_playwright

    import json
    step = json.loads((sellerboard.Path(__file__).parent.parent / "config" / "selectors.json")
                      .read_text(encoding="utf-8"))["export_steps"][0]
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            for label in ("Dashboard by product", "Dashboard By Products"):
                page.set_content(f'<a href="#" onclick="document.title=\'clicked\'">{label}</a>')
                sellerboard._run_step(page, step, {}, 1)
                assert page.title() == "clicked", label
        finally:
            browser.close()


def test_leftover_downloading_popup_is_cancelled():
    from playwright.sync_api import sync_playwright

    page_html = """<html><body><a id="report" href="#">Dashboard by product</a>
    <div id="popup" style="position:fixed;inset:0;background:#fff">Downloading ...
      <button onclick="document.getElementById('popup').remove()">Cancel</button></div></body></html>"""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(page_html)
            sellerboard._dismiss_leftover_export(page)
            assert page.locator("#popup").count() == 0
            page.set_content("<html><body><button>Cancel</button></body></html>")  # no pop-up: left alone
            sellerboard._dismiss_leftover_export(page)
            assert page.get_by_role("button", name="Cancel").count() == 1
        finally:
            browser.close()


# The account menu as Sellerboard renders it (recorded 2026-12-04): the opener shows the
# current account, the dropdown holds one a[data-account] per account, and choosing one
# reloads the page as that account.
ACCOUNT_PAGE = """<html><body>
<li data-accountfilter>
  <a href="#" data-accountfilter-opener onclick="document.querySelector('[data-accountfilter-dropdown]').style.display='block'">
    <span class="current-account-name privacyBlock"> {current} </span></a>
  <div data-accountfilter-dropdown style="display:none"><ul>
    <li><a href="#" data-account="ud" onclick="pick(this)"><span> Summary Dashboard </span></a></li>
    <li><a href="#" data-account="in" onclick="pick(this)"><span><span class="privacyBlock text-line">Amazon IN</span></span></a></li>
    <li><a href="#" data-account="uk" onclick="pick(this)"><span><span class="privacyBlock text-line">Uk-AMZ</span></span></a></li>
    <li><a href="#" data-account="us" onclick="pick(this)"><span><span class="privacyBlock text-line">premiumcarproduct@gmail.com</span></span></a></li>
  </ul></div>
</li>
{cover}
<script>function pick(a) { document.querySelector('.current-account-name').textContent = a.textContent.trim();
  document.querySelector('[data-accountfilter-dropdown]').style.display = 'none'; }</script>
</body></html>"""
SELECTORS = {"account": "Uk-AMZ", "account_opener": "a[data-accountfilter-opener]",
             "reports_url": "https://app.sellerboard.com/en/export"}


def _account_page(p, html):
    browser = p.chromium.launch(headless=True)
    page = browser.new_page()
    page.set_content(html)
    return browser, page


@pytest.mark.parametrize("cover", ["", '<div style="position:fixed;inset:0;z-index:99;background:#fff">Please wait</div>'],
                         ids=["menu-free", "menu-covered"])
def test_account_is_switched_even_when_something_covers_the_menu(monkeypatch, tmp_path, cover):
    from types import SimpleNamespace

    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(sellerboard, "_goto", lambda page, url: None)
    settings = SimpleNamespace(account=None, screenshot_dir=tmp_path)
    with sync_playwright() as p:
        browser, page = _account_page(p, ACCOUNT_PAGE.replace("{current}", "premiumcarproduct@gmail.com").replace("{cover}", cover))
        try:
            sellerboard._ensure_account(page, SELECTORS, settings)
            assert sellerboard._current_account(page, SELECTORS) == "Uk-AMZ"
            settings.account = "premiumcarproduct@gmail.com"   # and back, as the US job does
            sellerboard._ensure_account(page, SELECTORS, settings)
            assert sellerboard._current_account(page, SELECTORS) == "premiumcarproduct@gmail.com"
        finally:
            browser.close()


def test_unknown_account_names_the_accounts_found(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from playwright.sync_api import sync_playwright

    monkeypatch.setattr(sellerboard, "_goto", lambda page, url: None)
    with sync_playwright() as p:
        browser, page = _account_page(p, ACCOUNT_PAGE.replace("{current}", "Amazon IN").replace("{cover}", ""))
        try:
            with pytest.raises(sellerboard.PageChanged, match="'Uk-AMZX' is not in the account menu.*Amazon IN"):
                sellerboard._ensure_account(page, SELECTORS, SimpleNamespace(account="Uk-AMZX", screenshot_dir=tmp_path))
        finally:
            browser.close()


def test_downloading_popup_that_fades_in_late_is_cancelled():
    """The page keeps a hidden copy of the pop-up and shows it a moment after loading."""
    from playwright.sync_api import sync_playwright

    html = """<html><body><h4 id="hidden-copy" style="display:none">Downloading</h4>
    <div id="popup" style="display:none;position:fixed;inset:0;background:#fff"><h4>Downloading</h4>
      <button onclick="document.getElementById('popup').remove()">Cancel</button></div>
    <script>setTimeout(() => document.getElementById('popup').style.display = 'block', 800)</script></body></html>"""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(html)
            sellerboard._dismiss_leftover_export(page)
            assert page.locator("#popup").count() == 0
        finally:
            browser.close()


class _ReloadingPage:
    """Stands in for a page whose own reload (after an account switch) cancels goto()."""
    def __init__(self, failures, message="Page.goto: net::ERR_ABORTED at https://app.sellerboard.com/en/export"):
        self.failures, self.message, self.calls, self.url = failures, message, 0, "https://app.sellerboard.com/en/export"

    def goto(self, url, **_):
        from playwright.sync_api import Error
        self.calls += 1
        if self.calls <= self.failures:
            raise Error(self.message)

    def wait_for_load_state(self, *_, **__):
        pass

    def wait_for_timeout(self, _):
        pass


def test_goto_waits_out_the_pages_own_reload():
    page = _ReloadingPage(failures=1)
    sellerboard._goto(page, page.url)
    assert page.calls == 2


def test_goto_gives_up_after_repeated_aborts_and_on_other_errors():
    from playwright.sync_api import Error

    with pytest.raises(Error, match="ERR_ABORTED"):
        sellerboard._goto(_ReloadingPage(failures=5), "https://app.sellerboard.com/en/export")
    page = _ReloadingPage(failures=1, message="Page.goto: net::ERR_NAME_NOT_RESOLVED")
    with pytest.raises(Error, match="NAME_NOT_RESOLVED"):
        sellerboard._goto(page, page.url)
    assert page.calls == 1


def test_timeout_reason_names_what_covers_the_target():
    exc = Exception("Locator.click: Timeout 15000ms exceeded.\nCall log:\n  - waiting for locator\n"
                    '  - <div class="modal-backdrop fade in"></div> intercepts pointer events\n  - retrying click action')
    assert sellerboard._timeout_reason(exc) == ('Locator.click: Timeout 15000ms exceeded.; '
                                                '<div class="modal-backdrop fade in"></div> intercepts pointer events')
