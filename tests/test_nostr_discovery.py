# SPDX-License-Identifier: AGPL-3.0-or-later
import catalog_protocol as cp
import nostr_discovery as nd

PRIV_A = "01" * 32
PRIV_B = "02" * 32
PUB_A = cp.pubkey_from_private(PRIV_A)
PUB_B = cp.pubkey_from_private(PRIV_B)


def _event(priv, created_at, sequence, manifest_sha="ab" * 32):
    content = {
        "format": cp.ANNOUNCE_FORMAT,
        "manifest_sha256": manifest_sha,
        "sequence": sequence,
        "infohash": ("%040x" % sequence),
        "magnet": "magnet:?xt=urn:btih:" + ("%040x" % sequence),
        "size": 10,
        "files": ["manifest.json"],
        "mirrors": [],
        "notes": "",
    }
    return nd.make_announcement_event(priv, created_at, manifest_sha, sequence,
                                      "%040x" % sequence, content["magnet"], 10,
                                      ["manifest.json"], [], aux=b"\x01" * 32)


def test_relay_filter_shape():
    f = nd.relay_filter([PUB_B, PUB_A, PUB_A.lower()])
    assert f == {
        "kinds": [30078],
        "authors": sorted([PUB_A, PUB_B]),
        "#d": ["lastshelf/catalog/1"],
    }
    assert nd.normalize_relay("relay.example.com/") == "wss://relay.example.com"
    assert nd.normalize_relay("ws://localhost:8080") == "ws://localhost:8080"


def test_discover_picks_newest_per_publisher_and_ignores_untrusted(monkeypatch):
    old_a = _event(PRIV_A, 100, 1)
    new_a = _event(PRIV_A, 200, 2, "cd" * 32)
    b = _event(PRIV_B, 300, 9)
    fake = {
        "wss://r1": [old_a, b],
        "wss://r2": [new_a],
    }
    monkeypatch.setattr(nd, "fetch_events", lambda relay, authors, d_tag, timeout: fake[relay])
    res, errs = nd.discover(["wss://r1", "wss://r2"], [PUB_A], timeout=0.1)
    assert errs == []
    assert set(res) == {PUB_A}
    assert res[PUB_A]["sequence"] == 2
    assert res[PUB_A]["manifest_sha256"] == "cd" * 32


def test_discover_drops_forged_and_invalid(monkeypatch):
    good = _event(PRIV_A, 100, 1)
    forged = dict(_event(PRIV_A, 200, 2))
    forged["sig"] = "00" * 64
    bad_content = dict(good, content='{"format":"other"}')
    monkeypatch.setattr(nd, "fetch_events", lambda relay, authors, d_tag, timeout: [forged, bad_content, good])
    res, _ = nd.discover(["wss://r1"], [PUB_A], timeout=0.1)
    assert res[PUB_A]["sequence"] == 1
    assert res[PUB_A]["event_id"] == good["id"]


def test_discover_no_authors_skips_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not contact relays")
    monkeypatch.setattr(nd, "fetch_events", boom)
    res, errs = nd.discover(["wss://r1"], [])
    assert res == {} and errs == []
