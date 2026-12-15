"""The folder check in Settings says when Hydra may not write to a library."""
import os

import pytest

hd = pytest.importorskip("hydra_daemon")


def test_a_usable_folder_and_a_missing_one(tmp_path):
    assert hd.check_path(str(tmp_path)) == {"path": str(tmp_path), "exists": True, "writable": True}
    gone = str(tmp_path / "gone")
    assert hd.check_path(gone) == {"path": gone, "exists": False, "writable": False}
    assert hd.check_path("")["exists"] is False


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs POSIX permissions and a normal user")
def test_a_folder_hydra_may_not_write_to(tmp_path):
    lib = tmp_path / "movies"
    lib.mkdir()
    lib.chmod(0o555)
    try:
        got = hd.check_path(str(lib))
        assert got["exists"] is True and got["writable"] is False
    finally:
        lib.chmod(0o755)
