"""Sprint 22A: real Chromium retry of a lost optimization-job response.

Self-contained local check (no Docker): starts uvicorn on a disposable SQLite
database in required-auth, durable-job, isolated-worker mode with the offline
matrix estimate, signs in with a synthetic key and loses the first job
submission response after the server has accepted it.

Requires `bash scripts/build_frontend.sh` and `pip install playwright` with a
Chromium (bundled or `--chrome /usr/bin/google-chrome`). CI covers the same
flow against the Compose stack in browser_smoke.py.

    python tests/integration/browser_job_retry.py [--chrome PATH]
"""
import argparse
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", help="Chromium/Chrome executable instead of Playwright's bundle")
    args = parser.parse_args()
    from playwright.sync_api import sync_playwright, expect
    workdir = Path(tempfile.mkdtemp(prefix="routepilot-22a-"))
    port = free_port()
    base = f"http://localhost:{port}"
    env = {**os.environ, "DATABASE_PATH": str(workdir / "browser.db"),
           "ROUTEPILOT_AUTH_MODE": "required", "ROUTEPILOT_JOB_STORE": "durable",
           "ROUTEPILOT_WORKER_MODE": "isolated", "ROUTEPILOT_DEPLOYMENT_MODE": "development",
           "ROUTEPILOT_PUBLIC_ORIGIN": base, "OSRM_BASE_URL": ""}
    env.pop("ROUTEPILOT_DATABASE_URL", None)
    setup = ("from app.services import auth;o=auth.create_organization('Retry GmbH');"
             "print(auth.issue_key(auth.create_account(o,'Dispatcher','dispatcher'))[1])")
    token = subprocess.run([sys.executable, "-c", setup], cwd=ROOT, env=env, check=True,
                           capture_output=True, text=True).stdout.strip().splitlines()[-1]
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                               "--port", str(port)], cwd=ROOT, env=env)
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
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(base + "/login")
            page.locator("#en").click()
            page.locator("#token").fill(token)
            page.locator("#submit").click()
            expect(page.locator("#signOut")).to_be_visible(timeout=30000)
            page.locator("#loadDemo").click()
            expect(page.locator("#orderCount")).to_contain_text("60", timeout=15000)
            submissions = []

            def lose_first_response(route):
                if route.request.method != "POST":
                    return route.continue_()
                submissions.append((route.request.headers.get("idempotency-key"), route.request.post_data))
                if len(submissions) == 1:
                    accepted = route.fetch()  # the server accepts and queues the job
                    assert accepted.status == 202, accepted.text()
                    return route.abort("connectionreset")  # ...but the browser never sees it
                return route.continue_()

            page.route("**/api/v1/optimization-jobs", lose_first_response)
            with page.expect_response(lambda r: r.url.endswith("/api/v1/optimization-jobs")
                                      and r.request.method == "POST", timeout=30000) as submitted:
                page.locator("#optimize").click()
            replay = submitted.value
            assert replay.status == 202 and replay.headers.get("idempotent-replayed") == "true"
            assert len(submissions) == 2 and submissions[0] == submissions[1] and submissions[0][0]
            expect(page.locator("#jobState")).to_have_text("Completed", timeout=120000)
            jobs = page.request.get(base + "/api/v1/optimization-jobs").json()
            usage = page.request.get(base + "/api/v1/subscription").json()
            runs = page.request.get(base + "/api/v1/runs").json()
            assert len(jobs) == 1 and jobs[0]["status"] == "succeeded", jobs
            assert usage["optimization_attempts"] == 1, usage
            assert len(runs) == 1, runs
            # A second click is a new intent: new key, new job.
            page.unroute("**/api/v1/optimization-jobs", lose_first_response)
            keys = []
            page.on("request", lambda r: keys.append(r.headers.get("idempotency-key"))
                    if r.method == "POST" and r.url.endswith("/api/v1/optimization-jobs") else None)
            page.locator("#optimize").click()
            expect(page.locator("#jobState")).to_have_text("Completed", timeout=120000)
            assert len(keys) == 1 and keys[0] != submissions[0][0]
            assert len(page.request.get(base + "/api/v1/optimization-jobs").json()) == 2
            assert token not in page.evaluate("JSON.stringify(localStorage)+JSON.stringify(sessionStorage)")
            assert not errors, errors
            browser.close()
        print("browser job retry: OK (1 replayed submission, 1 job, 1 charge, 1 history entry)")
    finally:
        server.terminate()
        server.wait(timeout=30)


if __name__ == "__main__":
    main()
