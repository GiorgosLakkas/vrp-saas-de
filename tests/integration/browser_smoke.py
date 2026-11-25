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
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
