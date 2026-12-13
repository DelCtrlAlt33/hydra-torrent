import requests, sys
s = requests.Session(); port = sys.argv[2]
user, pw = open(sys.argv[1] + '/webui_login.txt').read().split('\n')
s.post(f'http://127.0.0.1:{port}/api/v2/auth/login', data={'username': user, 'password': pw})
def ex(i): return len(s.get(f'http://127.0.0.1:{port}/api/v2/torrents/info', params={'filter': 'seeding', 'limit': 1, 'offset': i}).json()) > 0
lo, hi = 0, 1
while ex(hi - 1): lo, hi = hi, hi * 2
while lo < hi:
    m = (lo + hi) // 2
    if ex(m): lo = m + 1
    else: hi = m
print(lo)
