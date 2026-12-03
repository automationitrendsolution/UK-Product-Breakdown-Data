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
