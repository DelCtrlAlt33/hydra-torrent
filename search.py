import html
import json
import socket
import requests
from defusedxml import ElementTree as ET

from config import SERVER_PORT, logger
from certs import create_client_ssl_context


# ----------------------------------------------------------------------
# Size parser
# ----------------------------------------------------------------------
def parse_size_to_bytes(size_str: str) -> int:
    if not size_str:
        return 0
    size_str = size_str.upper().replace(',', '.').strip()
    try:
        num_str = ''.join(c for c in size_str if c.isdigit() or c == '.' or c == ' ')
        num = float(num_str.strip())
        if any(u in size_str for u in ['GI', 'GB', 'GIB']):
            return int(num * 1024**3)
        if any(u in size_str for u in ['MI', 'MB', 'MIB']):
            return int(num * 1024**2)
        if any(u in size_str for u in ['KI', 'KB', 'KIB']):
            return int(num * 1024)
        return int(num)
    except Exception:
        return 0


# ----------------------------------------------------------------------
# Jackett search (pure function, no GUI refs)
# ----------------------------------------------------------------------
class JackettHTTPError(Exception):
    """Jackett (or Prowlarr) answered, but not with 200. Carries the status so the caller
    can tell a rejected API key from a broken indexer."""
    def __init__(self, status):
        super().__init__(f"Indexer returned HTTP {status}")
        self.status = status


def search_jackett(server_url, keyword, api_key):
    """Query a Jackett torznab endpoint. Returns list of result dicts."""
    results = []
    url = f"{server_url}/api/v2.0/indexers/all/results/torznab/"
    params = {
        'q': keyword,
        'apikey': api_key,
        'extended': '1',
    }

    resp = requests.get(url, params=params, timeout=60)
    if resp.status_code != 200:
        raise JackettHTTPError(resp.status_code)

    def _parse_item(item):
        """One torznab <item> as a result dict, or None if it has neither a
        magnet nor a .torrent link. Raises on a malformed item."""
        # Some indexers double-escape titles ("&amp;amp;"), which the XML parser
        # decodes once and leaves a literal "&amp;" in the name.
        title = html.unescape(item.find('title').text or 'Unknown')
        magnet = None
        # Check enclosure URLs
        for enc in item.findall('enclosure'):
            u = enc.get('url', '')
            if u and u.startswith('magnet:'):
                magnet = u
                break
        # Check torznab magneturl attribute
        if not magnet:
            for attr in item.findall('{http://torznab.com/schemas/2015/feed}attr'):
                if attr.get('name') == 'magneturl':
                    magnet = attr.get('value')
                    break
        # Check <link> element
        if not magnet:
            link_el = item.find('link')
            if link_el is not None and link_el.text and link_el.text.startswith('magnet:'):
                magnet = link_el.text

        # Fall back to Jackett proxy download URL (torrent file) when no magnet
        torrent_url = None
        if not magnet:
            for enc in item.findall('enclosure'):
                u = enc.get('url', '')
                if u and u.startswith('http'):
                    torrent_url = u
                    break
            if not torrent_url:
                link_el = item.find('link')
                if link_el is not None and link_el.text and link_el.text.startswith('http'):
                    torrent_url = link_el.text
        if not magnet and not torrent_url:
            return None

        size = int(item.find('size').text or 0) if item.find('size') is not None else 0

        # seeders
        seeders = 0
        seeders_elem = item.find('{http://torznab.com/schemas/2015/feed}seeders')
        if seeders_elem is not None:
            seeders = int(seeders_elem.text or 0)
        else:
            for attr in item.findall('{http://torznab.com/schemas/2015/feed}attr'):
                if attr.get('name') == 'seeders':
                    seeders = int(attr.get('value') or 0)
                    break

        # peers
        peers = 0
        peers_elem = item.find('{http://torznab.com/schemas/2015/feed}peers')
        if peers_elem is not None:
            peers = int(peers_elem.text or 0)
        else:
            for attr in item.findall('{http://torznab.com/schemas/2015/feed}attr'):
                if attr.get('name') == 'peers':
                    peers = int(attr.get('value') or 0)
                    break

        # leechers
        leechers = 0
        leechers_elem = item.find('{http://torznab.com/schemas/2015/feed}leechers')
        if leechers_elem is not None:
            leechers = int(leechers_elem.text or 0)
        else:
            for attr in item.findall('{http://torznab.com/schemas/2015/feed}attr'):
                if attr.get('name') == 'leechers':
                    leechers = int(attr.get('value') or 0)
                    break
        if leechers == 0 and peers > 0:
            leechers = max(0, peers - seeders)

        pub_date = item.find('pubDate').text or 'Unknown'
        comments = item.find('comments').text or ''

        indexer = None
        for attr in item.findall('{http://torznab.com/schemas/2015/feed}attr'):
            if attr.get('name') == 'indexer':
                indexer = attr.get('value')
                break

        return {
            'filename': title,
            'size': size,
            'peers': [],
            'magnet': magnet,
            'torrent_url': torrent_url,
            'seeders': seeders,
            'leechers': leechers,
            'piece_size': 0,
            'piece_hashes': [],
            'source': indexer or 'Jackett',
            'published': pub_date[:19] if pub_date != 'Unknown' else 'Unknown',
            'engine_url': comments,
        }

    # One item at a time: a single malformed entry (no pubDate, a non-numeric
    # seeder count, a missing title) used to raise out of the whole function,
    # so one bad release from one indexer turned every search into
    # "Search failed".
    skipped = 0
    root = ET.fromstring(resp.content)
    # Jackett reports API errors as HTTP 200 with an <error> body. A wrong key
    # used to parse as zero results, so the user just saw "no results".
    if root.tag == 'error':
        if root.get('code') == '100':  # "Invalid API Key"
            raise JackettHTTPError(401)
        raise Exception(f"Jackett error {root.get('code')}: {root.get('description')}")
    for item in root.findall('.//item'):
        try:
            parsed = _parse_item(item)
        except Exception as e:
            skipped += 1
            logger.debug(f"Skipping a malformed Jackett result: {e}")
            continue
        if parsed is not None:
            results.append(parsed)
    if skipped:
        logger.warning(f"Skipped {skipped} malformed Jackett result(s)")

    logger.info(f"Jackett returned {len(results)} results")
    return results


# ----------------------------------------------------------------------
# Prowlarr search, and picking Jackett or Prowlarr from the one URL
# ----------------------------------------------------------------------
# Jackett and Prowlarr share one Settings box (URL + API key). Which one it
# is gets worked out from the server itself: Prowlarr answers
# /api/v1/system/status with its appName, Jackett does not have that route.
# Cached per (url, key) so a search costs one probe only the first time.
_kind_cache = {}


def detect_indexer_kind(server_url, api_key, timeout=5):
    """'prowlarr' or 'jackett'. Anything that is not clearly Prowlarr is
    treated as Jackett, which keeps every existing setup working exactly as
    before. A Prowlarr that rejects the key raises JackettHTTPError(401) so
    the caller can say "wrong key" rather than guess the wrong app."""
    base = (server_url or '').rstrip('/')
    cache_key = (base, api_key)
    if cache_key in _kind_cache:
        return _kind_cache[cache_key]
    kind = 'jackett'
    try:
        resp = requests.get(f"{base}/api/v1/system/status",
                            headers={'X-Api-Key': api_key}, timeout=timeout)
        if resp.status_code == 200:
            try:
                if str(resp.json().get('appName', '')).lower() == 'prowlarr':
                    kind = 'prowlarr'
            except ValueError:
                pass
        elif resp.status_code == 401:
            # Jackett has no such route (404 / login page); a 401 here is
            # Prowlarr refusing the key. Not cached: the key may get fixed.
            raise JackettHTTPError(401)
    except requests.exceptions.RequestException:
        # Unreachable: don't cache, let the real search report it.
        return kind
    _kind_cache[cache_key] = kind
    return kind


def known_indexer_kind(server_url, api_key):
    """What detect_indexer_kind() last decided for this URL and key, without
    asking the server again. None if it never got an answer (unreachable, or
    a Prowlarr that refused the key: that 401 is never cached)."""
    return _kind_cache.get(((server_url or '').rstrip('/'), api_key))


def search_prowlarr(server_url, keyword, api_key):
    """Search every indexer the user set up in Prowlarr (its own JSON search
    API, which already fans out to all of them). Torrent results only:
    Prowlarr also manages Usenet indexers, which Hydra can't use."""
    base = (server_url or '').rstrip('/')
    resp = requests.get(f"{base}/api/v1/search",
                        params={'query': keyword, 'type': 'search', 'limit': 100},
                        headers={'X-Api-Key': api_key}, timeout=90)
    if resp.status_code != 200:
        raise JackettHTTPError(resp.status_code)
    try:
        items = resp.json()
    except ValueError:
        raise Exception("Prowlarr returned something that isn't JSON")
    if not isinstance(items, list):
        raise Exception("Unexpected Prowlarr response")

    results, skipped = [], 0
    for it in items:
        try:
            if not isinstance(it, dict):
                continue
            if (it.get('protocol') or 'torrent').lower() != 'torrent':
                continue
            title = html.unescape(it.get('title') or 'Unknown')
            magnet = it.get('magnetUrl') or None
            if magnet and not magnet.startswith('magnet:'):
                magnet = None
            torrent_url = None
            if not magnet:
                dl = it.get('downloadUrl') or ''
                if dl.startswith('magnet:'):
                    magnet = dl
                elif dl.startswith('http'):
                    torrent_url = dl
            if not magnet and not torrent_url:
                continue
            seeders = int(it.get('seeders') or 0)
            leechers = int(it.get('leechers') or 0)
            published = it.get('publishDate') or 'Unknown'
            results.append({
                'filename': title,
                'size': int(it.get('size') or 0),
                'peers': [],
                'magnet': magnet,
                'torrent_url': torrent_url,
                'seeders': seeders,
                'leechers': leechers,
                'piece_size': 0,
                'piece_hashes': [],
                'source': it.get('indexer') or 'Prowlarr',
                'published': published[:19] if published != 'Unknown' else 'Unknown',
                'engine_url': it.get('infoUrl') or it.get('commentUrl') or '',
            })
        except Exception as e:
            skipped += 1
            logger.debug(f"Skipping a malformed Prowlarr result: {e}")
    if skipped:
        logger.warning(f"Skipped {skipped} malformed Prowlarr result(s)")
    logger.info(f"Prowlarr returned {len(results)} results")
    return results


def search_indexer(server_url, keyword, api_key):
    """Search whichever indexer manager the user pointed Hydra at."""
    if detect_indexer_kind(server_url, api_key) == 'prowlarr':
        return search_prowlarr(server_url, keyword, api_key)
    return search_jackett(server_url, keyword, api_key)


# ----------------------------------------------------------------------
# Local index server search (pure function, no GUI refs)
# ----------------------------------------------------------------------
def search_index_server(host, keyword):
    """Query the Hydra index server over TLS. Returns list of result dicts."""
    results = []
    ctx = create_client_ssl_context(host)
    host_only = host.replace('http://', '').replace('https://', '').split(':')[0]
    port = SERVER_PORT

    with socket.create_connection((host_only, port), timeout=15) as sock:
        sock.settimeout(15)
        with ctx.wrap_socket(sock, server_hostname=host_only) as ssock:
            payload_dict = {'type': 'search', 'keyword': keyword}
            payload_str = json.dumps(payload_dict) + '\n'
            ssock.sendall(payload_str.encode('utf-8'))
            response_data = b''
            while True:
                chunk = ssock.recv(8192)
                if not chunk:
                    break
                response_data += chunk
                if b'\n' in chunk:
                    break
                if len(response_data) > 65536:
                    break
            if not response_data:
                return results
            response_text = response_data.decode('utf-8', errors='ignore').rstrip('\n')
            result = json.loads(response_text)
            for match in result.get('matches', []):
                results.append({
                    'filename': match.get('filename', 'Unknown'),
                    'peers': match.get('peers', []),
                    'size': match.get('size', 0),
                    'piece_size': match.get('piece_size', 0),
                    'piece_hashes': match.get('piece_hashes', []),
                    'source': 'Local Index',
                })
    return results
