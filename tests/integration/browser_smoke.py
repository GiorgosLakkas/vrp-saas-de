"""Real Chromium smoke for the disposable authenticated Compose workspace."""
from playwright.sync_api import sync_playwright, expect
from http_smoke import credentials


def main():
    _, _, token = credentials("Browser smoke company", "dispatcher")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context()
        # No requests to external tile/CDN providers in automated tests.
        context.route("**/*", lambda route: route.continue_()
                      if route.request.url.startswith("http://localhost:8000/")
                      else route.abort())
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto("http://localhost:8000/")
        expect(page).to_have_url("http://localhost:8000/login")
        page.locator("#en").click()
        expect(page.locator("#title")).to_have_text("Welcome back")
        page.locator("#token").fill(token)
        page.locator("#submit").click()
        expect(page).to_have_url("http://localhost:8000/")
        expect(page.locator("#signOut")).to_be_visible(timeout=30000)
        expect(page.locator("#workspaceRole")).to_have_text("Browser smoke company · Dispatcher")
        assert page.evaluate("typeof window.maplibregl") == "object"
        cookie = next(c for c in context.cookies() if c["name"] == "routepilot_session")
        assert cookie["httpOnly"] and cookie["sameSite"] == "Strict"
        assert token not in page.evaluate("JSON.stringify(localStorage)")
        page.locator("#csvFile").set_input_files({
            "name": "synthetic.csv", "mimeType": "text/csv",
            "buffer": b"id,lat,lon,demand\nA,48.137,11.584,3\nB,48.133,11.580,2\n",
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
        with page.expect_response(lambda r: r.url.endswith("/api/v1/optimization-jobs") and r.request.method == "POST", timeout=30000) as submitted:
            page.locator("#optimize").click()
        assert submitted.value.status == 202
        expect(page.locator("#jobState")).to_have_text("Completed", timeout=90000)
        expect(page.locator("#cancelJob")).to_be_disabled()
        page.locator("#langDe").click()
        expect(page.locator("#jobState")).to_have_text("Abgeschlossen")
        page.locator("#signOut").click()
        expect(page).to_have_url("http://localhost:8000/login")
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
        expect(page).to_have_url("http://localhost:8000/login")
        page.locator("#token").fill(issued)
        page.locator("#submit").click()
        expect(page.locator("#workspaceRole")).to_contain_text("Nur Lesen", timeout=30000)
        expect(page.locator("#openCompany")).to_be_hidden()
        expect(page.locator("#optimize")).to_be_disabled()
        expect(page.locator("#openOrders")).to_be_disabled()
        page.locator("#openPlanning").click()
        expect(page.locator("#saveDraftCopy")).to_be_disabled()
        expect(page.locator("#draftList")).to_have_text("Keine Treffer")
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
