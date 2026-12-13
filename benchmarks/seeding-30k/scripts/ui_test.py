"""Hydra's browser UI with a huge transfer list: headless Chromium against a running daemon.

py -3.11 ui_test.py URL DAEMON_PID [SECONDS_STEADY]

Measures: time to first row and to all rows, how long the page stays frozen (long tasks,
and how long a trivial page.evaluate() takes to come back), WebSocket push size and rate,
JS heap, and the daemon process's CPU with the page open vs closed.
"""
import sys, time
import psutil
from playwright.sync_api import sync_playwright

url, pid = sys.argv[1], int(sys.argv[2])
steady = float(sys.argv[3]) if len(sys.argv) > 3 else 30
daemon = psutil.Process(pid)


def daemon_cpu(secs):
    daemon.cpu_percent(None); time.sleep(secs); return daemon.cpu_percent(None)


print(f"daemon CPU, no UI connected, {steady:.0f}s: {daemon_cpu(steady):.1f}% of one core", flush=True)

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

with sync_playwright() as pw:
    br = pw.chromium.launch(headless=True, channel="chrome")   # installed Google Chrome, headless
    page = br.new_page(viewport={"width": 1400, "height": 900})
    page.add_init_script(INIT)
    page.set_default_timeout(600_000)
    t0 = time.time()
    page.goto(url, wait_until="domcontentloaded")
    print(f"page DOM ready: {time.time()-t0:.1f}s", flush=True)
    first = None
    worst_eval = 0.0
    last_rows = -1
    while time.time() - t0 < 600:
        te = time.time()
        rows = page.evaluate("document.querySelectorAll('.tx-item[data-name]').length")
        lag = time.time() - te
        worst_eval = max(worst_eval, lag)
        if rows and first is None:
            first = time.time() - t0
            print(f"first row visible: {first:.1f}s", flush=True)
        if rows != last_rows:
            print(f"  {rows} rows at {time.time()-t0:.1f}s (page answered in {lag:.2f}s)", flush=True)
            last_rows = rows
        if rows >= 30000:
            break
        time.sleep(1)
    print(f"all rows: {time.time()-t0:.1f}s; worst page answer while loading: {worst_eval:.1f}s", flush=True)

    # steady state with the page open
    page.evaluate("window.__lt = []; window.__ws = []")
    daemon.cpu_percent(None)
    ts = time.time()
    lags = []
    while time.time() - ts < steady:
        te = time.time(); page.evaluate("1"); lags.append(time.time() - te)
        time.sleep(0.5)
    span = time.time() - ts
    dcpu = daemon.cpu_percent(None)
    lt = page.evaluate("window.__lt")
    ws = page.evaluate("window.__ws")
    heap = page.evaluate("performance.memory ? performance.memory.usedJSHeapSize : 0")
    busy = sum(d for _, d in lt) / 1000
    print(f"steady {span:.0f}s with the page open:")
    print(f"  page main thread blocked by long tasks: {busy:.1f}s of {span:.0f}s ({100*busy/span:.0f}%), "
          f"longest {max([d for _, d in lt] or [0])/1000:.1f}s")
    print(f"  page answer time: median {sorted(lags)[len(lags)//2]:.2f}s, worst {max(lags):.2f}s")
    print(f"  WebSocket: {len(ws)} pushes, {sum(n for _, n in ws)/1e6:.1f} MB total, "
          f"{(sum(n for _, n in ws)/max(len(ws),1))/1e6:.1f} MB each")
    print(f"  JS heap {heap/1e6:.0f} MB; daemon CPU {dcpu:.1f}% of one core", flush=True)
    br.close()

print(f"daemon CPU after the page closed, {steady:.0f}s: {daemon_cpu(steady):.1f}% of one core", flush=True)
