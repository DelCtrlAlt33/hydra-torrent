"""The Seeding tab and Transfers with 30,000 long-term seeds: headless Chrome against a running daemon.

py -3.11 seeding_ui_test.py URL DAEMON_PID API_KEY [SECONDS_STEADY]

Same measures as ui_test.py (load, long tasks, page answer time, WebSocket pushes, daemon CPU), for both
tabs, plus timings of every Seeding-tab action: open a tracker, sort, page, filter, search, bulk pause and
resume of a few torrents.
"""
import json, sys, time
import psutil
from playwright.sync_api import sync_playwright

url, pid, key = sys.argv[1], int(sys.argv[2]), sys.argv[3]
steady = float(sys.argv[4]) if len(sys.argv) > 4 else 30
daemon = psutil.Process(pid)

INIT = """
window.__lt = []; window.__ws = [];
new PerformanceObserver(l => { for (const e of l.getEntries()) window.__lt.push([e.startTime, e.duration]); })
  .observe({ entryTypes: ['longtask'] });
const NW = window.WebSocket;
window.WebSocket = function (u, p) {
  const ws = p ? new NW(u, p) : new NW(u);
  ws.addEventListener('message', ev => window.__ws.push([performance.now(), (ev.data || '').length]));
  return ws;
};
window.WebSocket.prototype = NW.prototype;
Object.assign(window.WebSocket, { OPEN: 1, CLOSED: 3, CONNECTING: 0, CLOSING: 2 });
"""


def cpu_over(secs, page=None):
    daemon.cpu_percent(None)
    lags = []
    t = time.time()
    while time.time() - t < secs:
        if page:
            te = time.time(); page.evaluate("1"); lags.append(time.time() - te)
        time.sleep(0.5)
    return daemon.cpu_percent(None), lags


def steady_report(page, label):
    page.evaluate("window.__lt = []; window.__ws = []")
    t0 = time.time()
    cpu, lags = cpu_over(steady, page)
    span = time.time() - t0
    lt = page.evaluate("window.__lt"); ws = page.evaluate("window.__ws")
    busy = sum(d for _, d in lt) / 1000
    print(f"[{label}] {span:.0f}s open: main thread blocked {busy:.2f}s ({100*busy/span:.1f}%), longest task "
          f"{max([d for _, d in lt] or [0]):.0f} ms; page answer median {sorted(lags)[len(lags)//2]*1000:.0f} ms, "
          f"worst {max(lags)*1000:.0f} ms; WebSocket {len(ws)} pushes, {sum(n for _, n in ws)/1e3:.1f} KB total, "
          f"largest {max([n for _, n in ws] or [0])/1e3:.1f} KB; daemon CPU {cpu:.1f}%", flush=True)


def timed(page, label, action, done_js, limit=30):
    page.evaluate("window.__lt = []")
    t = time.time()
    action()
    page.wait_for_function(done_js, timeout=limit * 1000)
    el = time.time() - t
    lt = page.evaluate("window.__lt")
    print(f"  {label}: {el*1000:.0f} ms, longest task {max([d for _, d in lt] or [0]):.0f} ms", flush=True)


cpu, _ = cpu_over(steady)
print(f"daemon CPU, no page open, {steady:.0f}s: {cpu:.1f}%", flush=True)

with sync_playwright() as pw:
    br = pw.chromium.launch(headless=True, channel="chrome")
    page = br.new_page(viewport={"width": 1400, "height": 900})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(INIT)
    t0 = time.time()
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_function("typeof SeedingTab !== 'undefined' && document.getElementById('map-panel-label')", timeout=60000)
    page.wait_for_timeout(1000)                                    # first WebSocket push
    tx_rows = page.evaluate("document.querySelectorAll('.tx-item[data-name]').length")
    print(f"page loaded: {time.time()-t0:.2f}s; Transfers rows: {tx_rows}", flush=True)
    steady_report(page, "Transfers tab")

    timed(page, "open Seeding tab (summary drawn)", lambda: page.click('.tab[data-tab="seeding"]'),
          "document.querySelectorAll('#sd-rows .sd-row').length > 0")
    print("  head:", page.inner_text('#sd-head').replace('\n', ' '))
    print("  log:", page.inner_text('#sd-log').replace('\n', ' | '))
    timed(page, "open the tracker (first page of rows)", lambda: page.click('#sd-rows .sd-row .sd-rh'),
          "document.querySelectorAll('#sd-body tbody tr').length > 0")
    print("  pager:", page.inner_text('.sd-pager').split('prev')[0].strip())
    timed(page, "sort by uploaded", lambda: page.click('th[data-sd-sort="uploaded"]'),
          "document.querySelector('th.sorted') && document.querySelector('th.sorted').dataset.sdSort === 'uploaded'")
    timed(page, "show more (+200 rows)", lambda: page.click('button[data-sd-more]'),
          "document.querySelectorAll('#sd-body tbody tr').length >= 300")
    print("  pager:", page.inner_text('.sd-pager').split('prev')[0].strip())
    timed(page, "filter DONE", lambda: page.click('button[data-sd-filter="done"]'),
          "document.querySelector('button[data-sd-filter=\"done\"]').classList.contains('on') && !document.querySelector('#sd-rows .sd-row.open') || document.querySelector('.sd-empty')")
    timed(page, "filter ALL", lambda: page.click('button[data-sd-filter="all"]'),
          "document.querySelectorAll('#sd-rows .sd-row').length > 0")
    timed(page, "search '01234'", lambda: page.fill('#sd-q', '01234'),
          "document.querySelector('#sd-rows .sd-rh .s') && document.querySelector('#sd-rows .sd-rh .s').textContent.includes('match')", 10)
    print("  tracker row:", page.inner_text('#sd-rows .sd-rh').replace('\n', ' '))
    page.fill('#sd-q', ''); page.wait_for_timeout(1200)

    # bulk pause + resume of 3 torrents
    if not page.query_selector('#sd-rows .sd-row.open'):
        page.click('#sd-rows .sd-row .sd-rh')
        page.wait_for_function("document.querySelectorAll('#sd-body tbody tr').length > 0")
    names = page.eval_on_selector_all('#sd-body tbody input[data-sd-sel]', 'els => els.slice(0, 3).map(e => e.dataset.sdSel)')
    for n in names:   # ticking a box redraws the table, so find each one fresh
        page.check(f'#sd-body tbody input[data-sd-sel="{n}"]')
    page.wait_for_function("document.querySelector('.sd-bulk.on')")
    page.click('button[data-sd-bulk="pause"]'); page.wait_for_timeout(2500)
    st = page.evaluate("async ([k, n]) => (await (await fetch('/transfers/' + encodeURIComponent(n), {headers: {'X-API-Key': k}})).json())", [key, names[0]])
    print(f"  bulk pause of 3: first one now paused={st.get('paused')} status={st.get('status')}")
    for n in names:
        page.check(f'#sd-body tbody input[data-sd-sel="{n}"]') if page.query_selector(f'#sd-body tbody input[data-sd-sel="{n}"]') else None
    page.click('button[data-sd-bulk="resume"]'); page.wait_for_timeout(2500)
    st = page.evaluate("async ([k, n]) => (await (await fetch('/transfers/' + encodeURIComponent(n), {headers: {'X-API-Key': k}})).json())", [key, names[0]])
    print(f"  bulk resume: first one now paused={st.get('paused')} status={st.get('status')}")

    steady_report(page, "Seeding tab, a tracker open")
    print(f"JS heap {page.evaluate('performance.memory.usedJSHeapSize')/1e6:.0f} MB; page errors: {errors}")
    br.close()

cpu, _ = cpu_over(steady)
print(f"daemon CPU after the page closed, {steady:.0f}s: {cpu:.1f}%", flush=True)
