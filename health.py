"""
Reachability checks for Hydra's optional integrations (Jackett or Prowlarr,
Plex, Jellyfin).

Pure network calls, no GUI/daemon references - same "pure function" shape
as search.py's search_jackett(). Backs the /health endpoint, which exists
specifically so a broken Jackett/Plex/Jellyfin connection is visible in the
UI the moment it happens, instead of failing silently. Bobarr's own open
issues ("downloading wrong content", "completed downloads not moving")
are exactly the symptom of an integration quietly breaking with no
diagnostic signal anywhere for the user to see.
"""
import re

import requests


def _result(configured, reachable, error=None):
    return {"configured": configured, "reachable": reachable, "error": error}


def check_jackett(url: str, api_key: str, timeout: float = 5.0) -> dict:
    """
    Ask Jackett for its configured-indexer list (Torznab t=indexers) - cheap
    (about a second), read-only, and it really checks the API key.

    This used to hit t=caps, but Jackett answers caps with HTTP 200 for ANY
    key, even none, so a missing or wrong key still showed "Connected". With
    t=indexers a valid key returns an <indexers> list, while a missing or wrong
    one returns an XML <error code="100">Invalid API Key</error> (still HTTP
    200, as Torznab errors are), so the body has to be read.

    Returns {'configured': bool, 'reachable': bool, 'error': str|None}.
    'configured' is False (not an error) when the URL or key is missing -
    Jackett is an optional integration per the README.
    """
    if not url or not api_key:
        return _result(False, False)

    try:
        resp = requests.get(
            f"{url.rstrip('/')}/api/v2.0/indexers/all/results/torznab/api",
            params={"t": "indexers", "configured": "true", "apikey": api_key},
            timeout=timeout,
        )
        if resp.status_code in (401, 403):
            return _result(True, False, "invalid API key")
        if resp.status_code != 200:
            return _result(True, False, f"HTTP {resp.status_code}")
        body = resp.text or ""
        err = re.search(r'<error\s+code="(\d+)"\s+description="([^"]*)"', body)
        if err:
            code, description = err.groups()
            if code == "100":
                return _result(True, False, "invalid API key")
            return _result(True, False, description or f"Jackett error {code}")
        if "<indexers" in body:
            return _result(True, True)
        return _result(True, False, "unexpected response (is this Jackett's address?)")
    except requests.exceptions.Timeout:
        return _result(True, False, "timeout")
    except requests.exceptions.ConnectionError:
        return _result(True, False, "connection refused")
    except Exception as e:
        return _result(True, False, str(e))


def check_prowlarr(url: str, api_key: str, timeout: float = 5.0) -> dict:
    """
    Prowlarr's /api/v1/indexer lists the indexers the user set up: it needs a
    valid key (401 otherwise) and also tells us whether any are enabled,
    because a Prowlarr with no indexers "connects" but can never find anything.
    """
    if not url or not api_key:
        return _result(False, False)
    try:
        resp = requests.get(f"{url.rstrip('/')}/api/v1/indexer",
                            headers={"X-Api-Key": api_key}, timeout=timeout)
        if resp.status_code in (401, 403):
            return _result(True, False, "invalid API key")
        if resp.status_code != 200:
            return _result(True, False, f"HTTP {resp.status_code}")
        try:
            indexers = resp.json()
        except ValueError:
            return _result(True, False, "unexpected response (is this Prowlarr's address?)")
        if not isinstance(indexers, list):
            return _result(True, False, "unexpected response (is this Prowlarr's address?)")
        if not any(isinstance(i, dict) and i.get("enable", True)
                   and str(i.get("protocol", "torrent")).lower() == "torrent" for i in indexers):
            return _result(True, False, "no torrent indexers added in Prowlarr yet")
        return _result(True, True)
    except requests.exceptions.Timeout:
        return _result(True, False, "timeout")
    except requests.exceptions.ConnectionError:
        return _result(True, False, "connection refused")
    except Exception as e:
        return _result(True, False, str(e))


def check_indexer(url: str, api_key: str) -> dict:
    """Health of whichever indexer manager the Indexer URL points at
    (Jackett or Prowlarr), with 'kind' added so the UI can name it."""
    from search import detect_indexer_kind, JackettHTTPError
    if not url or not api_key:
        return {**_result(False, False), "kind": None}
    try:
        kind = detect_indexer_kind(url, api_key)
    except JackettHTTPError:
        return {**_result(True, False, "invalid API key"), "kind": "prowlarr"}
    check = check_prowlarr if kind == "prowlarr" else check_jackett
    return {**check(url, api_key), "kind": kind}


def check_plex(url: str, token: str, timeout: float = 5.0) -> dict:
    """
    Hit Plex's /library/sections - read-only, requires a valid token, so a
    200 confirms both "Plex is reachable" and "this token actually works,"
    the same distinction media_organizer.notify_plex() already draws
    between a connection failure and an invalid-token 401.

    Returns {'configured': bool, 'reachable': bool, 'error': str|None}.
    """
    if not url or not token:
        return _result(False, False)

    try:
        resp = requests.get(
            f"{url.rstrip('/')}/library/sections",
            params={"X-Plex-Token": token},
            timeout=timeout,
        )
        if resp.status_code == 200:
            return _result(True, True)
        if resp.status_code == 401:
            return _result(True, False, "invalid token")
        return _result(True, False, f"HTTP {resp.status_code}")
    except requests.exceptions.Timeout:
        return _result(True, False, "timeout")
    except requests.exceptions.ConnectionError:
        return _result(True, False, "connection refused (is Plex running?)")
    except Exception as e:
        return _result(True, False, str(e))


def jellyfin_headers(api_key: str) -> dict:
    """How Jellyfin wants the API key. The older X-Emby-Token header is off by
    default since Jellyfin 12, which answers it with 401 as if the key were
    wrong. This form works on 10.10 and 12 alike."""
    return {"Authorization": f'MediaBrowser Token="{api_key}"'}


def check_jellyfin(url: str, api_key: str, timeout: float = 5.0) -> dict:
    """
    Hit Jellyfin's /System/Info - read-only, requires a valid API key, same
    "reachable vs. authenticated" distinction as check_plex().

    Returns {'configured': bool, 'reachable': bool, 'error': str|None}.
    """
    if not url or not api_key:
        return _result(False, False)

    try:
        resp = requests.get(
            f"{url.rstrip('/')}/System/Info",
            headers=jellyfin_headers(api_key),
            timeout=timeout,
        )
        if resp.status_code == 200:
            return _result(True, True)
        if resp.status_code in (401, 403):
            return _result(True, False, "invalid API key")
        return _result(True, False, f"HTTP {resp.status_code}")
    except requests.exceptions.Timeout:
        return _result(True, False, "timeout")
    except requests.exceptions.ConnectionError:
        return _result(True, False, "connection refused (is Jellyfin running?)")
    except Exception as e:
        return _result(True, False, str(e))
