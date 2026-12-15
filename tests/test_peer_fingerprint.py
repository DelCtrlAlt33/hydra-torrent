"""Hydra's peer_id prefix follows the standard Azureus style, so client
tables (libtorrent's identify_client, Transmission's clients.cc) read the
right version once HY is registered."""
import pytest

hd = pytest.importorskip("hydra_daemon")


@pytest.mark.parametrize("version, expected", [
    ("1.5.1", "-HY1510-"),
    ("1.5.0", "-HY1500-"),
    ("1.5.10", "-HY15A0-"),    # was -HY1510-, the same as 1.5.1
    ("1.4.46", "-HY14k0-"),    # was -HY1446-, which reads as 1.4.4.6
    ("2.0", "-HY2000-"),
    ("1.70.99", "-HY1zz0-"),   # past 61 stays at the last character
])
def test_peer_fingerprint_is_standard_azureus_style(version, expected):
    fp = hd.peer_fingerprint(version)
    assert fp == expected
    assert len(fp) == 8
