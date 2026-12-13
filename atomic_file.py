"""Write a JSON file so that a reader, or the next start, never sees half of it.

Hydra's state files (hydra_config.json, transfers.json, rss_rules.json,
resume_data.json) used to be written in place: open(path, 'w') empties the
file first, then the new contents go in. A crash or power cut in between left
an empty or cut-off file, and two threads writing at once could interleave.
A transfers.json that fails to parse means every transfer is forgotten on the
next start; a config that fails to parse read as "no settings at all", which
includes "kill switch off".

Here the new contents go to a temporary file in the same folder, are flushed
to disk, and then replace the old file in one step (os.replace). Writers in
this process take a per-file lock, so one write finishes before the next
starts. No imports from the rest of Hydra, so hydra_app.py and hydra_tray.py
can use it before config.py's import-time side effects are wanted.
"""

import json
import os
import tempfile
import threading
import time

_locks: dict = {}
_locks_guard = threading.Lock()


def lock_for(path: str) -> threading.RLock:
    """The lock writers of this file share within this process."""
    key = os.path.normcase(os.path.abspath(path))
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.RLock()
        return lock


def _replace(src: str, dst: str) -> None:
    # On Windows os.replace fails while another process (the tray, an editor,
    # a virus scanner) has the target open, which is only ever for a moment.
    for attempt in range(40):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.025)


def write_json(path: str, data, indent=None) -> None:
    """Replace path with data as JSON, all at once. Raises on failure, and
    then the old file is still there, untouched."""
    folder = os.path.dirname(os.path.abspath(path))
    # json.dumps, not json.dump: dump always uses the pure-Python encoder,
    # dumps uses the C one. For a 30,000-torrent transfers.json that is 0.16s
    # instead of 1.5s. Encoded first, so data that can't be encoded never
    # leaves a temp file behind.
    text = json.dumps(data, indent=indent)
    with lock_for(path):
        fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(path) + '.', suffix='.tmp', dir=folder)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            _replace(tmp, path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
