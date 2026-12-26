from pathlib import Path
import os

from playwright.sync_api import sync_playwright


def verify(page):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.set_default_timeout(4000)
    url = (Path(__file__).parent / "index.html").resolve().as_uri()
    page.goto(url)
    page.evaluate("document.fonts.ready")
    assert page.locator(".case").count() == 12
    assert page.locator(".segments [aria-pressed=true]").count() == 1
    assert page.locator(".ins").count() > 0
    page.get_by_text("SQL", exact=True).click()
    assert page.locator(".ins").count() == 0
    page.get_by_text("Diff", exact=True).click()
    page.keyboard.press("/")
    page.keyboard.type("refund")
    page.keyboard.press("Enter")
    page.wait_for_url(url + "#benchmark/refunds/profile/3")
    page.get_by_role("heading", name="Refund handling").wait_for()
    page.keyboard.press("j")
    page.wait_for_url(url + "#benchmark/boundary/profile/2")
    page.locator("#info").click()
    page.keyboard.press("Escape")
    assert not page.locator("dialog").is_visible()
    for width in [1366, 910, 768, 390, 320]:
        page.set_viewport_size({"width":width, "height":820})
        if width <= 880:
            page.locator("#benchLink").click()
            page.locator("#path .id", has_text="SQL-07").wait_for()
            page.locator("#browse").click()
            page.locator(".case").first.click()
            page.locator("#rail").wait_for(state="hidden")
        for hash_ in ["benchmark/boolean/profile/1", "benchmark/refunds/retry/3",
                      "checkout", "checkout/first", "checkout/repair", "checkout/holdout"]:
            page.goto(url + "#" + hash_)
            expected = {"boolean": "SQL-10", "refunds": "SQL-06", "checkout": "STEP 01",
                        "first": "STEP 02", "repair": "STEP 03", "holdout": "STEP 04"}
            key = hash_.split("/")[1] if "/" in hash_ else hash_
            page.locator("#path .id", has_text=expected[key]).wait_for()
            for tab in range(3):
                page.locator("[data-tab]").nth(tab).click()
                assert page.locator("#output").inner_text().strip()
                assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, hash_, tab)
        assert page.locator(".sideStage.selected .id").text_content() == "04"
        page.locator("#runLink").click()
        page.locator("#spans button").first.wait_for()
        assert page.locator("#spans button").count() == 9
        assert not page.locator("#infer").count()
        assert page.locator(".lane div").nth(1).bounding_box()["height"] > 0
        for i in [1, 3, 7, 8]:
            page.locator("#spans button").nth(i).click()
            assert page.locator("#runEvidence").inner_text().strip()
            assert page.evaluate("document.body.scrollWidth <= innerWidth")
        page.locator("#suiteLink").click()
        page.locator("#path .id", has_text="SC-02").wait_for()
        assert page.locator(".scalingPanel").is_visible(), (width, "scalingPanel")
        row_count = page.locator(".scalingTable tbody tr").count()
        assert row_count >= 2, (width, row_count)
        chart_box = page.locator(".scalingChart").bounding_box()
        assert chart_box and chart_box["width"] > 0 and chart_box["height"] > 0, (width, chart_box)
        assert chart_box["width"] <= width, (width, chart_box)
        n_scenarios = page.locator("#suiteList .case").count()
        assert n_scenarios in (6, 10), (width, n_scenarios)
        assert page.locator(".suiteMeter").first.locator("span").count() == n_scenarios
        assert page.locator(".diagBox").count() == 1
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "suite")
        # Clicking a scaling row switches active run cleanly.
        page.locator(".scalingTable tbody tr").first.locator("td").first.click()
        page.locator(".scalingTable tbody tr[data-srun='0'][aria-pressed='true']").wait_for()
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "suite-row-click")
        broken_sid = f"SC-{n_scenarios:02d}"
        for s_hash, sid in [("suite/checkout_fanout/diagnosed", "SC-01"),
                            ("suite/late_arrivals/baseline", "SC-02"),
                            ("suite/late_arrivals/0", "SC-02"),
                            ("suite/broken_source/diagnosed", broken_sid)]:
            page.goto(url + "#" + s_hash)
            page.locator("#path .id", has_text=sid).wait_for()
            assert page.locator(".scalingPanel").is_visible(), (width, s_hash)
            for tab in range(3):
                page.locator("[data-stab]").nth(tab).click()
                assert page.locator("#suiteOutput").inner_text().strip()
                assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, s_hash, tab)
    assert not errors, errors


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        verify(browser.new_page())
        browser.close()
