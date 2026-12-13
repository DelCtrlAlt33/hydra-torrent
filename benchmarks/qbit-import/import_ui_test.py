"""Import a qBittorrent library through Hydra's UI (headless Chrome), then check what Hydra has.

py -3.11 import_ui_test.py URL API_KEY BT_BACKUP_FOLDER EXPECTED

Seeding tab -> "import from qBittorrent" -> type the folder -> scan -> import. Times each phase, then
asks Hydra's API: how many are seeding, whether any are being hash-checked, trackers and upload totals.
"""
import json, sys, time
from playwright.sync_api import sync_playwright

url, key, folder, expected = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])


def api(page, path):
    return page.evaluate("async ([k, p]) => (await (await fetch(p, {headers: {'X-API-Key': k}})).json())", [key, path])


with sync_playwright() as pw:
    b = pw.chromium.launch(headless=True, channel="chrome")
    page = b.new_page(viewport={"width": 1400, "height": 1000})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(url)
    page.wait_for_timeout(1500)
    page.click('.tab[data-tab="seeding"]')
    page.click('[data-qi-open]')
    page.wait_for_selector('#qi-panel [data-qi-path]')
    page.fill('#qi-panel [data-qi-path]', folder)
    t0 = time.time()
    page.click('#qi-panel [data-qi-scan]')
    page.wait_for_selector('#qi-panel [data-qi-start]', timeout=900_000)
    t_scan = time.time() - t0
    print(f"scan: {t_scan:.1f}s", flush=True)
    print("preview:", page.inner_text('#qi-panel .qi-res').replace('\n', ' | ')[:400], flush=True)
    t0 = time.time()
    page.click('#qi-panel [data-qi-start]')
    # the result line ("imported 30,000: ..."), not "can be imported" in the preview
    page.wait_for_function("document.querySelector('#qi-panel') && document.querySelector('#qi-panel').innerText"
                           ".split('\\n').some(l => l.startsWith('imported '))", timeout=1_800_000)
    t_import = time.time() - t0
    print(f"import: {t_import:.1f}s", flush=True)
    print("result:", [l for l in page.inner_text('#qi-panel').split('\n') if l.startswith('imported')][0], flush=True)
    # settle, then ask Hydra
    t0 = time.time()
    while True:
        s = api(page, '/seeding/summary')
        tx = api(page, '/transfers')
        seeding = sum(1 for t in tx if t['status'] == 'Seeding')
        if seeding >= expected or time.time() - t0 > 300:
            break
        time.sleep(3)
    print(f"Hydra now: {len(tx)} transfers, {seeding} seeding, statuses "
          f"{json.dumps({k: sum(1 for t in tx if t['status'] == k) for k in set(t['status'] for t in tx)})}", flush=True)
    up = sum(t.get('total_uploaded', 0) for t in tx)
    print(f"all-time upload carried over: {up:,} bytes", flush=True)
    print("seeding summary:", json.dumps(s['totals']), flush=True)
    print("page errors:", errors)
    b.close()
