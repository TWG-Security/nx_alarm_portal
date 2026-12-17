"""Company monitoring switch end to end: TWG turns a customer's monitoring off on the Companies page (separate from
Sign-in): its site shows "monitoring off", NX alarms stop coming in, its users still sign in; on again: alarms arrive.

    tools/dev_up.sh && .venv/bin/python -m tools.e2e.monitoring [screenshot_dir]
"""
import sys
import time

from playwright.sync_api import sync_playwright

from tools.e2e.common import LOGIN, PORTAL, inject

out = sys.argv[1] if len(sys.argv) > 1 else "/tmp"
fails = []
ACME = ("admin@acme.test", "Acme-dev-password-123!")


def check(ok, msg):
    print(("PASS  " if ok else "FAIL  ") + msg)
    if not ok:
        fails.append(msg)


def call(pg, method, path, body=None):
    return pg.evaluate("""async ([m, p, b]) => { const t = document.querySelector('meta[name=csrf-token]').content;
        const r = await fetch(p, {method: m, headers: {'Content-Type': 'application/json', 'X-CSRF-Token': t},
                                  body: b === null ? undefined : JSON.stringify(b)});
        return {status: r.status, json: await r.json().catch(() => null)}; }""", [method, path, body])


def login(pg, email, password):
    pg.context.clear_cookies()
    pg.goto(f"{PORTAL}/login")
    pg.fill("#email", email); pg.fill("#password", password)
    pg.click("button[type=submit]"); pg.wait_for_url(f"{PORTAL}/")


def acme_alarms(pg, cid):
    return len(call(pg, "GET", f"/api/alarms?state=all&tenant_id={cid}&limit=500")["json"])


def wait_alarm(pg, cid, n, timeout_s):
    t, end = time.time(), time.time() + timeout_s
    while time.time() < end:
        if acme_alarms(pg, cid) > n:
            return round((time.time() - t) * 1000)
        time.sleep(0.1)
    return None


with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(viewport={"width": 1400, "height": 900})
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    login(pg, *LOGIN)
    r = call(pg, "POST", "/api/tenants", {"name": "Acme Security", "admin_email": ACME[0], "admin_name": "Acme Admin",
                                          "admin_password": ACME[1]})
    cid = r["json"]["id"]
    call(pg, "POST", "/api/scope", {"scope": str(cid)})
    r = call(pg, "POST", "/api/sites", {"name": "Acme HQ", "host": "http://127.0.0.1:8199", "nx_user": "portal", "nx_pass": "x",
                                        "address": "Harrisburg, PA", "lat": 40.2665, "lng": -76.8838})
    check(r["status"] == 200, f"Acme's site added ({r['status']})")
    time.sleep(6)                                         # its live push connects

    n = acme_alarms(pg, cid)
    inject("line")
    ms = wait_alarm(pg, cid, n, 10)
    check(ms is not None, f"monitoring on: an NX alarm arrives in {ms} ms")

    # Companies page: Edit Acme → untick "Their sites are monitored" → confirm.
    call(pg, "POST", "/api/scope", {"scope": "own"})
    pg.goto(f"{PORTAL}/companies")
    pg.wait_for_selector("#company-rows tr")
    check("Monitoring" in pg.text_content("thead"), "Companies table has a Monitoring column")
    row = pg.locator("#company-rows tr", has_text="Acme Security")
    row.locator("[data-edit]").click()
    pg.wait_for_selector("#edit-dialog[open] #e-monitoring")
    check(pg.is_checked("#e-monitoring") and pg.is_checked("#e-active"), "both switches start on")
    pg.uncheck("#e-monitoring")
    pg.locator("#edit-dialog").screenshot(path=f"{out}/monitoring-dialog.png")
    asked = []
    pg.once("dialog", lambda d: (asked.append(d.message), d.accept()))
    pg.click("#edit-dialog button[type=submit]")
    pg.wait_for_function("!document.querySelector('#edit-dialog').open")
    check(asked and "Stop monitoring Acme Security" in asked[0], f"asks first: {asked[0] if asked else None!r}")
    pg.wait_for_function("""() => [...document.querySelectorAll('#company-rows tr')].some(r => r.textContent.includes('Acme Security')
        && r.children[6].textContent.trim() === 'Off' && r.children[5].textContent.trim() === 'On')""", timeout=5000)
    check(True, "Acme row: Sign-in On, Monitoring Off")
    pg.screenshot(path=f"{out}/monitoring-companies.png", full_page=True)

    n = acme_alarms(pg, cid)
    inject("line")
    check(wait_alarm(pg, cid, n, 12) is None, "monitoring off: an NX alarm 12 s later never came in (push and poll stopped)")

    # Their users still sign in and see their site, marked.
    login(pg, *ACME)
    pg.goto(f"{PORTAL}/sites")
    pg.wait_for_selector("text=Monitoring off", timeout=10000)
    check(True, "Acme's own admin signs in; their Sites page says 'Monitoring off' (not Online)")
    pg.screenshot(path=f"{out}/monitoring-sites.png", full_page=True)

    # On again: alarms arrive.
    login(pg, *LOGIN)
    call(pg, "POST", "/api/scope", {"scope": "all"})
    before = acme_alarms(pg, cid)
    r = call(pg, "PUT", f"/api/tenants/{cid}", {"monitoring": True})
    check(r["json"]["monitoring"] is True, "back on")
    time.sleep(6)
    n = acme_alarms(pg, cid)
    check(n == before, f"the alarm NX logged while it was off isn't raised now ({n - before} new)")
    inject("line")
    ms = wait_alarm(pg, cid, n, 10)
    check(ms is not None, f"monitoring on again: an NX alarm arrives in {ms} ms")
    check(not errors, f"no page errors {errors}")
    b.close()

print("\nALL PASS" if not fails else f"\n{len(fails)} FAILED")
sys.exit(1 if fails else 0)
