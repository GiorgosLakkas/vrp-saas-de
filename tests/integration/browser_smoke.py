"""Real Chromium smoke for the disposable authenticated Compose workspace."""
from playwright.sync_api import sync_playwright, expect
from http_smoke import credentials


def main(base='http://localhost:8000', *, test_tls=False):
    _, _, token = credentials("Browser smoke company", "dispatcher")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(ignore_https_errors=test_tls)
        # No requests to external tile/CDN providers in automated tests.
        context.route("**/*", lambda route: route.continue_()
                      if route.request.url.startswith(base + "/")
                      else route.abort())
        page = context.new_page()
        if test_tls:
            page.add_init_script("""window.rpScriptViolations = []; document.addEventListener('securitypolicyviolation', e => { if (e.effectiveDirective.startsWith('script-src')) window.rpScriptViolations.push(e.effectiveDirective); });""")
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(base + "/")
        expect(page).to_have_url(base + "/login")
        page.locator("#en").click()
        expect(page.locator("#title")).to_have_text("Welcome back")
        page.locator("#token").fill(token)
        page.locator("#submit").click()
        expect(page).to_have_url(base + "/")
        expect(page.locator("#signOut")).to_be_visible(timeout=30000)
        expect(page.locator("#workspaceRole")).to_have_text("Browser smoke company · Dispatcher")
        assert page.evaluate("typeof window.maplibregl") == "object"
        cookie = next(c for c in context.cookies() if c["name"] == "routepilot_session")
        assert cookie["httpOnly"] and cookie["sameSite"] == "Strict"
        if test_tls:
            assert cookie["secure"]
            assert page.evaluate("window.isSecureContext")
        assert token not in page.evaluate("JSON.stringify(localStorage)")
        page.locator("#openHelp").click()
        expect(page.locator("#helpHeading")).to_have_text("Help")
        expect(page.locator("#helpSteps li")).to_have_count(5)
        report=page.locator("#supportReport").input_value()
        assert "RoutePilot technical summary v1" in report and token not in report
        assert "Browser smoke company" not in report
        assert cookie["value"] not in report
        page.locator("#closeHelp").click()
        page.locator("#csvFile").set_input_files({
            "name": "synthetic.csv", "mimeType": "text/csv",
            "buffer": b"id,lat,lon,demand\n=1+1,48.137,11.584,3\nB,48.133,11.580,2\n",
        })
        expect(page.locator("#orderCount")).to_contain_text("2")
        # Save a complete draft and edit an individual order without reimporting.
        page.locator("#openPlanning").click()
        page.locator("#draftName").fill("Synthetic Monday")
        page.locator("#saveDraftCopy").click()
        expect(page.locator("#draftCurrent")).to_contain_text("v1", timeout=15000)
        expect(page.locator("#draftList")).to_contain_text("Synthetic Monday")
        page.locator("#closePlanning").click()
        page.locator("#openOrders").click()
        page.locator("#orderSelect").select_option("0")
        page.locator("#editDemand").fill("4")
        page.locator("#applyOrder").click()
        expect(page.locator("#orderEditStatus")).to_have_text("Order applied")
        page.locator("#closeOrders").click()
        page.locator("#openPlanning").click()
        page.locator("#saveDraftUpdate").click()
        expect(page.locator("#draftCurrent")).to_contain_text("v2", timeout=15000)
        page.locator("#closePlanning").click()
        page.reload()
        expect(page.locator("#signOut")).to_be_visible(timeout=30000)
        page.locator("#openPlanning").click()
        expect(page.locator("#draftList")).to_contain_text("Synthetic Monday")
        page.locator("#draftSearch").fill("does not exist")
        expect(page.locator("#draftList")).to_have_text("No matches")
        page.locator("#draftSearch").fill("Monday")
        page.locator("#draftList").get_by_role("button", name="Open", exact=True).click()
        expect(page.locator("#planningDialog")).to_be_hidden()
        expect(page.locator("#orderCount")).to_contain_text("2")
        page.locator("#openOrders").click()
        page.locator("#orderSelect").select_option("0")
        expect(page.locator("#editDemand")).to_have_value("4")
        page.locator("#closeOrders").click()
        page.locator("#budget").evaluate("(el) => { el.value = 10; el.dispatchEvent(new Event('input')); }")
        # Simulate an allowance rejection without consuming a real attempt.
        page.route("**/api/v1/optimization-jobs", lambda route: route.fulfill(status=429,content_type="application/json",body='{"detail":"Company monthly compute allowance exhausted"}') if route.request.method=="POST" else route.continue_(),times=1)
        page.locator("#optimize").click()
        expect(page.locator("#status")).to_contain_text("Monthly compute allowance exhausted")
        page.locator("#openHelp").click()
        assert "Last calculation error: quota" in page.locator("#supportReport").input_value()
        assert "=1+1" not in page.locator("#supportReport").input_value()
        page.locator("#closeHelp").click()
        with page.expect_response(lambda r: r.url.endswith("/api/v1/optimization-jobs") and r.request.method == "POST", timeout=30000) as submitted:
            page.locator("#optimize").click()
        assert submitted.value.status == 202
        expect(page.locator("#jobState")).to_have_text("Completed", timeout=90000)
        expect(page.locator("#cancelJob")).to_be_disabled()
        with page.expect_download() as export:
            page.locator("#exportManifests").click()
        assert export.value.suggested_filename == "driver-manifests.csv"
        import csv
        with export.value.path().open(encoding="utf-8-sig",newline="") as stream:
            rows=list(csv.DictReader(stream,delimiter=";"))
        assert sorted(row["order_id"] for row in rows)==["'=1+1","B"]
        if test_tls:
            assert not page.evaluate("window.rpScriptViolations")
        page.locator("#openJobs").click()
        expect(page.locator("#recentJobs")).to_contain_text("Completed")
        page.locator("#closeJobs").click()
        expect(page.locator("#roiKpi")).to_have_text("—")
        page.locator("#openInsights").click()
        expect(page.locator("#insightsSummary")).to_contain_text("Retained attempts")
        expect(page.locator("#subscriptionSummary")).to_contain_text("Pilot")
        expect(page.locator("#subscriptionSummary")).to_contain_text("1999 / 2000")
        expect(page.locator("#insightsGroups")).to_contain_text("OSRM matrix")
        expect(page.locator("#onboardingList")).to_contain_text("Plan saved")
        page.locator("#costRate").fill("0.45")
        page.locator("#costRepeat").fill("22")
        expect(page.locator("#costPreview")).to_contain_text("Estimate, not realized savings")
        expect(page.locator("#roiKpi")).to_contain_text("€")
        page.locator("#costRepeat").fill("32")
        expect(page.locator("#roiKpi")).to_have_text("—")
        page.locator("#costRepeat").fill("22")
        page.locator("#closeInsights").click()
        page.locator("#langDe").click()
        expect(page.locator("#jobState")).to_have_text("Abgeschlossen")
        page.locator("#openHelp").click()
        expect(page.locator("#helpHeading")).to_have_text("Hilfe")
        page.locator("#closeHelp").click()
        expect(page.locator("#exportManifests")).to_be_enabled()
        original=page.locator("#depotLat").input_value()
        page.locator("#depotLat").fill("48.136")
        expect(page.locator("#exportManifests")).to_be_disabled()
        expect(page.locator("#printManifests")).to_be_disabled()
        expect(page.locator("#manifests a")).to_have_count(0)
        page.locator("#depotLat").fill(original)
        expect(page.locator("#exportManifests")).to_be_disabled()
        assert page.locator("body").get_attribute("data-dispatch-ready")=="false"
        page.locator("#openHistory").click()
        page.locator("#recentRunsList [data-restore]").first.click()
        expect(page.locator("#historyDialog")).to_be_hidden()
        expect(page.locator("#exportManifests")).to_be_disabled()
        expect(page.locator("#printManifests")).to_be_disabled()
        expect(page.locator("#manifests a")).to_have_count(0)
        page.locator("#signOut").click()
        expect(page).to_have_url(base + "/login")
        assert not any(c["name"] == "routepilot_session" for c in context.cookies())
        # An administrator can create a member and show a one-time access key.
        _, _, admin_token = credentials("Browser admin company", "admin")
        page.locator("#token").fill(admin_token)
        page.locator("#submit").click()
        expect(page.locator("#openCompany")).to_be_visible(timeout=30000)
        page.locator("#openCompany").click()
        page.locator("#memberName").fill("Synthetic colleague")
        page.locator("#memberRole").select_option("viewer")
        page.locator("#createMember").click()
        expect(page.locator("#issuedKeyPanel")).to_be_visible(timeout=15000)
        issued = page.locator("#issuedKey").input_value()
        assert issued.startswith("rp_") and issued not in page.evaluate("JSON.stringify(localStorage)")
        expect(page.locator("#memberList")).to_contain_text("Synthetic colleague")
        expect(page.locator("#auditList")).to_contain_text("Mitglied erstellt")
        page.locator("#closeCompany").click()
        expect(page.locator("#issuedKey")).to_have_value("")
        page.locator("#signOut").click()
        expect(page).to_have_url(base + "/login")
        page.locator("#token").fill(issued)
        page.locator("#submit").click()
        expect(page.locator("#workspaceRole")).to_contain_text("Nur Lesen", timeout=30000)
        expect(page.locator("#openCompany")).to_be_hidden()
        expect(page.locator("#optimize")).to_be_disabled()
        expect(page.locator("#openOrders")).to_be_disabled()
        page.locator("#openPlanning").click()
        expect(page.locator("#saveDraftCopy")).to_be_disabled()
        expect(page.locator("#draftList")).to_have_text("Keine Treffer")
        if test_tls:
            assert not page.evaluate("window.rpScriptViolations")
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
