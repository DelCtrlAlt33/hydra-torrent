"""The race as an SVG chart and two HTML tables, from log.jsonl.   python chart.py WORKDIR MINUTES"""
import json, math, sys

D, XMAX = sys.argv[1], int(sys.argv[2])
picked = json.load(open(f'{D}/picked.json'))
start = float(open(f'{D}/start').read())
rows = [json.loads(x) for x in open(f'{D}/log.jsonl')]
N = len(picked)
C = [('hydra', 'Hydra', '#199e70'), ('transmission', 'Transmission', '#d95926'), ('qbittorrent', 'qBittorrent', '#3987e5')]
done = {c: {} for c, _, _ in C}
for s in rows:
    for c, _, _ in C:
        if isinstance(s[c], dict):
            for p in picked:
                v = s[c].get(p['torrent_name'])
                if v and v['pct'] >= 100 and not v.get('skipped') and p['torrent_name'] not in done[c]:
                    done[c][p['torrent_name']] = (s['t'] - start) / 60
last = rows[-1]
W, H, L, R, T, B = 640, 300, 34, 118, 14, 34
x = lambda m: L + (W - L - R) * m / XMAX
y = lambda n: H - B - (H - T - B) * n / N
o = [f'<svg class="race" viewBox="0 0 {W} {H}" role="img" aria-label="Torrents finished over the first {XMAX} minutes: ' +
     ', '.join(f'{n} {sum(t <= XMAX for t in done[c].values())} of {N}' for c, n, _ in C) + '">']
for n in range(0, N + 1, 6):
    o.append(f'<line x1="{L}" x2="{W - R}" y1="{y(n):.1f}" y2="{y(n):.1f}" class="g"/><text x="{L - 8}" y="{y(n) + 4:.1f}" text-anchor="end">{n}</text>')
for m in range(0, XMAX + 1, 5):
    o.append(f'<text x="{x(m):.1f}" y="{H - B + 18}" text-anchor="middle">{m}{" min" if m == XMAX else ""}</text>')
for c, name, col in reversed(C):
    ts = sorted(t for t in done[c].values() if t <= XMAX)
    d, n = f'M{x(0):.1f} {y(0):.1f}', 0
    for t in ts:
        d += f'H{x(t):.1f}'
        n += 1
        d += f'V{y(n):.1f}'
    d += f'H{x(XMAX):.1f}'
    o.append(f'<path d="{d}" fill="none" stroke="{col}" stroke-width="{3 if c == "hydra" else 2}" stroke-linejoin="round"/>')
    o.append(f'<circle cx="{x(XMAX):.1f}" cy="{y(n):.1f}" r="4.5" fill="{col}" stroke="#0e110f" stroke-width="2"/>'
             f'<text x="{x(XMAX) + 10:.1f}" y="{y(n) + 4:.1f}" class="n">{name} {n}</text>')
o.append('</svg>')
svg = '\n'.join(o)


def cell(c, n):
    if n in done[c]:
        t = done[c][n]
        return f'{t:.1f} min' if t < 60 else f'{int(t // 60)} h {int(t % 60)} min'
    v = last[c].get(n) if isinstance(last[c], dict) else None
    return '<span class="no">missing</span>' if v is None else f'<span class="no">{math.floor(v["pct"] * 10) / 10}%</span>'


marks = [m for m in (5, 10, 15, 30, 60, 180) if (last['t'] - start) / 60 >= m - 1]
summary = '<table>\n  <tr><th>Finished after</th>' + ''.join(f'<th>{n}</th>' for _, n, _ in C) + '</tr>\n'
for m in marks:
    summary += f'  <tr><td>{m} minutes</td>' if m < 180 else '  <tr><td>3 hours (the end)</td>'
    summary += ''.join(f'<td>{sum(t <= m for t in done[c].values())} of {N}</td>' for c, _, _ in C) + '</tr>\n'
summary += '</table>'
full = '<table class="full">\n  <tr><th>Torrent</th><th>MB</th>' + ''.join(f'<th>{n}</th>' for _, n, _ in C) + '</tr>\n'
for i, p in enumerate(picked, 1):
    n = p['torrent_name']
    kind = 'audiobook' if p['collection'] == 'librivoxaudio' else 'film'
    full += f'  <tr><td>{i}, {kind}</td><td>{p["size"] / 1e6:.0f}</td>' + ''.join(f'<td>{cell(c, n)}</td>' for c, _, _ in C) + '</tr>\n'
full += '</table>'
med = {c: sorted(list(done[c].values()) + [1e9] * (N - len(done[c]))) for c, _, _ in C}
json.dump({'svg': svg, 'summary': summary, 'full': full, 'finished': {c: len(done[c]) for c in done},
           'last_finish': {c: max(done[c].values(), default=None) for c in done},
           'faster_than_hydra': sum(done['transmission'].get(n, 1e9) < done['hydra'].get(n, 1e9) for n in (p['torrent_name'] for p in picked)),
           'median': {c: (med[c][N // 2 - 1] + med[c][N // 2]) / 2 for c in med}}, open(f'{D}/chart.json', 'w'), indent=1)
