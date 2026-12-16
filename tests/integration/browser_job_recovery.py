"""Sprint 22C: real Chromium cross-tab and reload recovery of durable jobs.

Self-contained local check (no Docker), same harness as browser_job_retry.py:
uvicorn on a disposable SQLite database in required-auth, durable-job,
isolated-worker mode with the offline matrix estimate, one synthetic
dispatcher signed in once and using two tabs of the same browser.

Checks:
  1. A second tab sees the first tab's outstanding job and asks before an
     additional (charged) calculation; declining sends nothing.
  2. Reloading the submitting tab mid-job keeps the job visible, reports its
     completion and links to History; the result never replaces a plan.
  3. Idle tabs do not poll the job list.
  4. Cancelling from another tab is shown as cancelled in the submitting tab.
  5. When the submitting tab's polling gives up, the job is still tracked to
     its outcome and is never resubmitted.
  6. Nothing but the language preference is written to browser storage.

Requires `bash scripts/build_frontend.sh` and `pip install playwright` with a
Chromium (bundled or `--chrome /usr/bin/google-chrome`).

    python tests/integration/browser_job_recovery.py [--chrome PATH]
"""
import argparse
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JOBS = "/api/v1/optimization-jobs"
JOB_HOLD_SECONDS = 8


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", help="Chromium/Chrome executable instead of Playwright's bundle")
    args = parser.parse_args()
    from playwright.sync_api import sync_playwright, expect
    workdir = Path(tempfile.mkdtemp(prefix="routepilot-22c-"))
    port = free_port()
    base = f"http://localhost:{port}"
    env = {**os.environ, "DATABASE_PATH": str(workdir / "browser.db"),
           "ROUTEPILOT_AUTH_MODE": "required", "ROUTEPILOT_JOB_STORE": "durable",
           "ROUTEPILOT_WORKER_MODE": "isolated", "ROUTEPILOT_DEPLOYMENT_MODE": "development",
           "ROUTEPILOT_PUBLIC_ORIGIN": base, "OSRM_BASE_URL": ""}
    env.pop("ROUTEPILOT_DATABASE_URL", None)
    setup = ("from app.services import auth;o=auth.create_organization('Recovery GmbH');"
             "print(auth.issue_key(auth.create_account(o,'Dispatcher','dispatcher'))[1])")
    token = subprocess.run([sys.executable, "-c", setup], cwd=ROOT, env=env, check=True,
                           capture_output=True, text=True).stdout.strip().splitlines()[-1]
    # Test-only launcher: the real app, with every durable job held for
    # JOB_HOLD_SECONDS before the real solve, so "outstanding" is observable.
    # The offline demo otherwise finishes in under a second. Cancellation
    # interrupts the hold like a running calculation. No production change.
    launcher = ("import asyncio,sys,uvicorn,app.main as m\n"
                "real=m._optimize\n"
                "async def held(*a,**k):\n"
                f"    await asyncio.sleep({JOB_HOLD_SECONDS})\n"
                "    return await real(*a,**k)\n"
                "m._optimize=held\n"
                "uvicorn.run(m.app,host='127.0.0.1',port=int(sys.argv[1]),log_level='warning')\n")
    server = subprocess.Popen([sys.executable, "-c", launcher, str(port)], cwd=ROOT, env=env)
    try:
        deadline = time.monotonic() + 120
        while True:
            try:
                urllib.request.urlopen(base + "/live", timeout=2)
                break
            except OSError:
                if time.monotonic() > deadline or server.poll() is not None:
                    raise RuntimeError("API did not start")
                time.sleep(.5)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, executable_path=args.chrome)
            context = browser.new_context()
            context.route("**/*", lambda route: route.continue_()
                          if route.request.url.startswith(base + "/") else route.abort())
            errors, posts, list_gets = [], [], []

            def watch(page, name):
                page.on("pageerror", lambda error: errors.append(f"{name}: {error}"))
                page.on("request", lambda r: posts.append(name)
                        if r.method == "POST" and r.url.endswith(JOBS) else
                        list_gets.append((name, time.monotonic()))
                        if r.method == "GET" and r.url.endswith(JOBS) else None)
                return page

            def jobs():
                return a.request.get(base + JOBS).json()

            def ready(page):
                page.goto(base + "/")
                expect(page.locator("#signOut")).to_be_visible(timeout=30000)
                page.locator("#langEn").click()
                page.locator("#loadDemo").click()
                expect(page.locator("#orderCount")).to_contain_text("60", timeout=15000)

            a = watch(context.new_page(), "A")
            a.goto(base + "/login")
            a.locator("#en").click()
            a.locator("#token").fill(token)
            a.locator("#submit").click()
            expect(a.locator("#signOut")).to_be_visible(timeout=30000)
            ready(a)
            expect(a.locator("#jobRecovery")).to_be_hidden()
            a.locator("#optimize").click()
            expect(a.locator("#jobState")).to_have_text(re.compile("Queued|Optimizing"), timeout=15000)

            # 1. Second tab: sees the job, asks, and sends nothing when declined.
            b = watch(context.new_page(), "B")
            ready(b)
            banner = b.locator("#jobRecoveryText")
            expect(banner).to_contain_text("Another calculation for your company is in progress", timeout=10000)
            expect(banner).to_contain_text("does not replace your current plan")
            dialogs = []
            b.once("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
            b.locator("#optimize").click()
            expect(b.locator("#optimize")).to_be_enabled(timeout=10000)
            assert dialogs and "already in progress" in dialogs[0], (dialogs, posts, jobs())
            assert posts == ["A"], posts
            assert len(jobs()) == 1
            expect(b.locator("#manifests")).to_have_text("No routes planned yet.")

            # 2. Reload the submitting tab mid-job: the job stays visible and its
            # completion is reported with a link to History, in both tabs.
            a.reload()
            expect(a.locator("#signOut")).to_be_visible(timeout=30000)
            expect(a.locator("#jobRecoveryText")).to_contain_text("in progress", timeout=10000)
            for page in (a, b):
                expect(page.locator("#jobRecoveryText")).to_contain_text(
                    "Another calculation finished. Its routes are in History.", timeout=120000)
            expect(b.locator("#manifests")).to_have_text("No routes planned yet.")
            assert b.locator("body").get_attribute("data-dispatch-ready") == "false"
            a.locator("#jobRecoveryOpen").click()
            expect(a.locator("#historyDialog")).to_be_visible()
            expect(a.locator("#recentRunsList [data-restore]")).to_have_count(1, timeout=15000)
            a.locator("#closeHistory").click()
            expect(a.locator("#jobRecovery")).to_be_hidden()
            b.locator("#jobRecoveryDismiss").click()
            expect(b.locator("#jobRecovery")).to_be_hidden()
            assert posts == ["A"] and [j["status"] for j in jobs()] == ["succeeded"]

            # 3. With nothing outstanding, open tabs do not poll the job list.
            mark = time.monotonic()
            a.wait_for_timeout(8000)
            idle = [entry for entry in list_gets if entry[1] >= mark]
            assert not idle, idle

            # 4. Cancel from tab B while tab A waits for its job.
            ready(a)
            a.locator("#optimize").click()
            expect(a.locator("#jobState")).to_have_text(re.compile("Queued|Optimizing"), timeout=15000)
            expect(b.locator("#jobRecoveryText")).to_contain_text("in progress", timeout=10000)
            b.locator("#openJobs").click()
            b.once("dialog", lambda d: d.accept())
            b.locator("#recentJobs").get_by_role("button", name="Cancel job").click()
            expect(a.locator("#jobState")).to_have_text("Cancelled", timeout=30000)
            expect(a.locator("#status")).to_have_text("Calculation cancelled.")
            b.locator("#closeJobs").click()
            expect(b.locator("#jobRecoveryText")).to_have_text("Another calculation was cancelled.", timeout=15000)
            assert len(posts) == 2

            # 5. Tab A's status polling fails three times: the job is handed to
            # recovery, followed to its outcome and never resubmitted.
            ready(a)
            fail_poll = lambda route: route.abort("connectionreset") if route.request.method == "GET" else route.continue_()
            a.route("**" + JOBS + "/*", fail_poll)
            a.locator("#optimize").click()
            expect(a.locator("#status")).to_contain_text("Job status unavailable", timeout=30000)
            a.unroute("**" + JOBS + "/*", fail_poll)
            expect(a.locator("#jobRecoveryText")).to_contain_text(
                "Another calculation finished", timeout=120000)
            assert len(posts) == 3 and len(jobs()) == 3, (posts, jobs())

            # 6. Storage and accounting.
            for page in (a, b):
                assert page.evaluate("Object.keys(localStorage)") == ["routepilot_language"]
                assert page.evaluate("sessionStorage.length") == 0
            usage = a.request.get(base + "/api/v1/subscription").json()
            assert usage["optimization_attempts"] == 3, usage
            assert not errors, errors
            browser.close()
        print("browser job recovery: OK (cross-tab notice + confirm, reload recovery, idle tabs silent, "
              "cross-tab cancel, poll hand-off, no storage)")
    finally:
        server.terminate()
        server.wait(timeout=30)


if __name__ == "__main__":
    main()
