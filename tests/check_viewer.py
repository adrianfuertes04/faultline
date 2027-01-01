from pathlib import Path
import os

from playwright.sync_api import sync_playwright


def verify(page):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.set_default_timeout(4000)
    url = (Path(__file__).resolve().parents[1] / "index.html").as_uri()
    page.goto(url)
    page.evaluate("document.fonts.ready")
    assert page.locator(".case").count() == 12
    assert page.locator(".segments [aria-pressed=true]").count() == 1
    assert page.locator(".ins").count() > 0
    assert page.locator(".skyline").is_visible()
    assert page.locator(".split .paneTitle").all_text_contents() == ["Original", "Proposal"]
    page.locator("[data-layout]").click()
    assert page.locator(".source.split").count() == 0
    assert page.locator(".ins").count() == 2
    page.locator("[data-layout]").click()
    page.get_by_text("SQL", exact=True).click()
    assert page.locator(".ins").count() == 0
    assert not page.locator("[data-layout]").is_visible()
    page.set_viewport_size({"width": 390, "height": 844})
    page.set_viewport_size({"width": 1366, "height": 865})
    assert page.locator(".source.plain").is_visible()
    page.get_by_text("Diff", exact=True).click()
    assert page.locator(".split .codeLine").count() == 8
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
        page.locator("#benchLink").click()
        page.locator("#path .id", has_text="SQL-07").wait_for()
        assert page.locator("nav").evaluate("n => n.scrollWidth <= n.clientWidth"), (width, "nav")
        assert page.locator("[data-layout]").is_visible() == (width >= 1140)
        assert page.locator(".source.split").count() == int(width >= 1140)
        if width <= 880:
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
        assert page.locator("#scenarioHost").is_visible()
        assert page.locator("#suiteSource.split").count() == int(width >= 1140)
        page.locator("[data-section='scaling']").click()
        page.locator(".scalingPanel").wait_for()
        assert page.locator(".scalingPanel").is_visible(), (width, "scalingPanel")
        row_count = page.locator(".scalingTable tbody tr").count()
        assert row_count >= 2, (width, row_count)
        chart_box = page.locator(".scalingChart").bounding_box()
        assert chart_box and chart_box["width"] > 0 and chart_box["height"] > 0, (width, chart_box)
        assert chart_box["width"] <= width, (width, chart_box)
        pareto_box = page.locator(".paretoChart").bounding_box()
        assert pareto_box and pareto_box["width"] > 0 and pareto_box["height"] > 0, (width, pareto_box)
        assert pareto_box["width"] <= width, (width, pareto_box)
        page.locator("[data-paxis='usd']").click()
        assert page.locator("[data-paxis='usd'][aria-pressed='true']").count() == 1
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "pareto-usd")
        page.locator("[data-paxis='decode']").click()
        # RLVR v2 domain-held-out benchmark panel
        page.locator("[data-section='training']").click()
        page.locator(".rlvrPanel").wait_for()
        assert page.locator(".rlvrPanel").is_visible(), (width, "rlvrPanel")
        assert page.locator(".rlvrTable tbody tr").count() == 7, (width, "rlvrTable-rows")
        assert page.locator("[data-rsplit='eval_v2'][aria-pressed='true']").count() == 1, (width, "rlvr-default")
        rlvr_eval_text = page.locator(".rlvrPanel").inner_text()
        assert "13/14" in rlvr_eval_text and "McNemar" in rlvr_eval_text, (width, "rlvr-eval-v2")
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "rlvr-eval-v2-overflow")
        page.locator("[data-rsplit='test']").click()
        assert page.locator("[data-rsplit='test'][aria-pressed='true']").count() == 1, (width, "rlvr-test-active")
        rlvr_test_text = page.locator(".rlvrPanel").inner_text()
        assert "12/14" in rlvr_test_text and "McNemar" in rlvr_test_text, (width, "rlvr-test")
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "rlvr-test-overflow")
        page.locator("[data-rsplit='eval_v2']").click()
        assert page.locator("[data-rsplit='eval_v2'][aria-pressed='true']").count() == 1, (width, "rlvr-eval-v2-back")
        assert "13/14" in page.locator(".rlvrPanel").inner_text(), (width, "rlvr-eval-v2-back-text")
        page.locator("#path .id", has_text="SC-02").wait_for()
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "rlvr-eval-v2-back-overflow")
        n_scenarios = page.locator("#suiteList .case").count()
        assert n_scenarios in (6, 10), (width, n_scenarios)
        assert page.locator(".suiteMeter").first.locator("span").count() == n_scenarios
        page.locator("[data-section='scenario']").click()
        page.locator(".diagBox").wait_for()
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "suite")
        # Clicking a scaling row switches active run cleanly.
        page.locator("[data-section='scaling']").click()
        page.locator(".scalingTable tbody tr").first.locator("td").first.click()
        page.locator("#scenarioHost").wait_for()
        assert page.locator(".scalingTable tbody tr[data-srun='0'][aria-pressed='true']").count() == 1
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "suite-row-click")
        broken_sid = f"SC-{n_scenarios:02d}"
        for s_hash, sid in [("suite/checkout_fanout/diagnosed", "SC-01"),
                            ("suite/late_arrivals/baseline", "SC-02"),
                            ("suite/late_arrivals/0", "SC-02"),
                            ("suite/broken_source/diagnosed", broken_sid)]:
            page.goto(url + "#" + s_hash)
            page.locator("#path .id", has_text=sid).wait_for()
            assert page.locator("#scenarioHost").is_visible(), (width, s_hash)
            for tab in range(3):
                page.locator("[data-stab]").nth(tab).click()
                assert page.locator("#suiteOutput").inner_text().strip()
                assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, s_hash, tab)
        # Interactive DAG & RCA explorer (#rca)
        page.locator("#rcaLink").click()
        page.locator("#path .id", has_text="RCA-01").wait_for()
        dag_box = page.locator(".rcaDag").bounding_box()
        assert dag_box and dag_box["width"] > 0 and dag_box["height"] > 0, (width, dag_box)
        assert dag_box["width"] <= width, (width, dag_box)
        assert page.locator("#rcaDagHost [data-node]").count() == 6, (width, "rca-nodes")
        assert (dag_box["height"] > dag_box["width"] * .8) == (width <= 680), (width, "dag-layout")
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "rca-initial")
        # Click an SVG node and verify inspector updates cleanly.
        page.locator("#rcaDagHost [data-node='mart_daily_revenue']").click()
        assert page.locator("#rcaDagHost [data-node='mart_daily_revenue'][aria-pressed='true']").count() == 1
        assert "mart_daily_revenue" in page.locator("#rcaOutput").inner_text()
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "rca-node-click")
        # Switch tabs (PR Bot preview + SQL diff & checks)
        for rtab in [1, 2, 0]:
            page.locator(f"[data-rtab='{rtab}']").click()
            assert page.locator("#rcaOutput").inner_text().strip()
            assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "rca-tab", rtab)
        # Benchmarks & Red-Team Security panel inside #rca
        assert page.locator(".benchSecPanel").is_visible(), (width, "benchSecPanel")
        assert page.locator("[data-bstab='ablation'][aria-pressed='true']").count() == 1, (width, "bstab-default")
        assert page.locator(".benchSecPanel tbody tr").count() > 0, (width, "bstab-ablation-rows")
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "bstab-ablation-overflow")
        page.locator("[data-bstab='drift']").click()
        assert page.locator("[data-bstab='drift'][aria-pressed='true']").count() == 1, (width, "bstab-drift-active")
        assert page.locator(".benchSecPanel tbody tr").count() > 0, (width, "bstab-drift-rows")
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "bstab-drift-overflow")
        page.locator("[data-bstab='security']").click()
        assert page.locator("[data-bstab='security'][aria-pressed='true']").count() == 1, (width, "bstab-security-active")
        assert page.locator(".benchSecPanel tbody tr").count() > 0, (width, "bstab-security-rows")
        sec_text = page.locator(".benchSecPanel").inner_text()
        assert "58" in sec_text or "block" in sec_text.lower(), (width, "bstab-security-text")
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "bstab-security-overflow")
        page.locator("[data-bstab='enterprise']").click()
        assert page.locator("[data-bstab='enterprise'][aria-pressed='true']").count() == 1, (width, "bstab-enterprise-active")
        assert page.locator(".benchSecPanel tbody tr").count() > 0, (width, "bstab-enterprise-rows")
        ent_text = page.locator(".benchSecPanel").inner_text()
        assert "int_order_payments" in ent_text and "raw_orders" in ent_text, (width, "bstab-enterprise-text")
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "bstab-enterprise-overflow")
        page.locator("[data-bstab='ablation']").click()
        assert page.locator("[data-bstab='ablation'][aria-pressed='true']").count() == 1, (width, "bstab-ablation-back")
        assert page.locator(".benchSecPanel tbody tr").count() > 0, (width, "bstab-ablation-back-rows")
        assert page.locator("#rcaDagHost [data-node='mart_daily_revenue'][aria-pressed='true']").count() == 1, (width, "bstab-preserves-node")
        assert page.locator("[data-rtab='0'][aria-pressed='true']").count() == 1, (width, "bstab-preserves-rtab")
        page.locator("#path .id", has_text="RCA-01").wait_for()
        assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "bstab-ablation-back-overflow")
        page.locator("[data-report='enterprise']").click()
        page.wait_for_url("**/enterprise")
        page.locator("[data-bstab='enterprise'][aria-pressed='true']").wait_for()
        assert page.locator("#benchSecHost").bounding_box()["y"] < 100
        page.reload()
        page.locator("[data-bstab='enterprise'][aria-pressed='true']").wait_for()
        assert page.locator("#rcaDagHost [data-node='mart_daily_revenue'][aria-pressed='true']").count() == 1
        # Switch RCA fault cases (upstream blocked + healthy)
        for fault, expected_id in [("raw_source_duplicate", "RCA-04"), ("healthy", "RCA-05")]:
            page.goto(url + "#rca/" + fault)
            page.locator("#path .id", has_text=expected_id).wait_for()
            assert page.locator("#rcaDagHost [data-node]").count() == 6
            page.locator("[data-rtab='1']").click()
            assert "```mermaid" in page.locator("#rcaOutput").inner_text()
            assert page.evaluate("document.body.scrollWidth <= innerWidth"), (width, "rca-case", fault)
    assert not errors, errors


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        verify(browser.new_page())
        browser.close()
