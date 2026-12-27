# SPDX-License-Identifier: AGPL-3.0-or-later
import json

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
        "#d": ["unburned/catalog/1"],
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


def test_discover_fills_per_relay_details(monkeypatch):
    good = _event(PRIV_A, 100, 1)

    def fake_fetch(relay, authors, d_tag, timeout):
        if relay == "wss://good":
            return nd.RelayEvents([good], ok=True, eose=True)
        if relay == "wss://empty":
            return nd.RelayEvents([], ok=True, eose=True)
        raise RuntimeError("connection refused")

    monkeypatch.setattr(nd, "fetch_events", fake_fetch)
    details = {}
    res, errs = nd.discover(
        ["wss://good", "wss://empty", "wss://bad"], [PUB_A], timeout=0.1, details=details
    )
    assert set(res) == {PUB_A}
    assert set(details) == {"wss://good", "wss://empty", "wss://bad"}
    assert details["wss://good"]["ok"] is True
    assert details["wss://good"]["eose"] is True
    assert details["wss://empty"]["ok"] is True
    assert details["wss://bad"]["ok"] is False
    assert details["wss://bad"]["error"] == "connection refused"
    assert all(row["checked_at"] for row in details.values())
    assert errs == ["wss://bad: connection refused"]


def test_discover_details_plain_list_compat(monkeypatch):
    good = _event(PRIV_A, 100, 1)
    monkeypatch.setattr(nd, "fetch_events", lambda relay, authors, d_tag, timeout: [good])
    details = {}
    res, errs = nd.discover(["wss://r1"], [PUB_A], timeout=0.1, details=details)
    assert res[PUB_A]["event_id"] == good["id"]
    assert details["wss://r1"]["ok"] is True
    assert errs == []


def test_default_relays_cover_popular_live_relays():
    assert len(nd.DEFAULT_RELAYS) >= 5
    assert len(set(nd.DEFAULT_RELAYS)) == len(nd.DEFAULT_RELAYS)
    assert all(url.startswith("wss://") for url in nd.DEFAULT_RELAYS)


def test_announcement_event_contains_npub_and_trackers():
    manifest = "ef" * 32
    infohash = "%040x" % 7
    event = nd.make_announcement_event(
        PRIV_A, 1234, manifest, 7, infohash, "magnet:?xt=urn:btih:" + infohash,
        99, ["manifest.json"], [], trackers=["udp://tracker.example:6969/announce",
                                            "udp://tracker.example:6969/announce"])
    parsed = cp.parse_announcement_event(event)
    assert parsed["npub"] == cp.npub_encode(PUB_A)
    assert parsed["trackers"] == ["udp://tracker.example:6969/announce"]
    assert parsed["sequence"] == 7 and parsed["manifest_sha256"] == manifest
    # A mismatched npub is rejected even when the signature itself is valid.
    content = json.loads(event["content"])
    content["npub"] = cp.npub_encode(PUB_B)
    bad = cp.sign_event(cp.build_announcement(PUB_A, 1234, content), PRIV_A, aux=b"\x01" * 32)
    import pytest
    with pytest.raises(cp.ProtocolError):
        cp.parse_announcement_event(bad)


class _FakeWS:
    def __init__(self, auth=False, result=True):
        self.auth = auth
        self.result = result
        self.authed = False
        self.frames = []
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        if msg[0] == "EVENT":
            if self.auth and not self.authed:
                self.frames.append(json.dumps(["AUTH", "challenge-123"]))
            else:
                self.frames.append(json.dumps(["OK", msg[1]["id"], self.result, "done"]))
        elif msg[0] == "AUTH":
            cp.verify_event(msg[1])
            assert ["relay", "wss://relay.example"] in msg[1]["tags"]
            assert ["challenge", "challenge-123"] in msg[1]["tags"]
            self.authed = True

    def recv(self, timeout=None):
        if not self.frames:
            raise TimeoutError()
        return self.frames.pop(0)


def test_publish_event_answers_nip42_auth(monkeypatch):
    created = nd.make_announcement_event(
        PRIV_A, 100, "ab" * 32, 1, "%040x" % 1,
        "magnet:?xt=urn:btih:" + "%040x" % 1, 10, ["manifest.json"], [])
    ws = _FakeWS(auth=True)
    monkeypatch.setattr(nd, "_websockets_connect", lambda: (lambda url, **kw: ws))
    res = nd.publish_event(["wss://relay.example"], created, timeout=1, private_key=PRIV_A)
    assert res == [("wss://relay.example", True, "done")]
    assert any(m[0] == "AUTH" for m in ws.sent)


def test_publish_event_reports_auth_required_without_key(monkeypatch):
    created = nd.make_announcement_event(
        PRIV_A, 100, "ab" * 32, 1, "%040x" % 1,
        "magnet:?xt=urn:btih:" + "%040x" % 1, 10, ["manifest.json"], [])
    ws = _FakeWS(auth=True)
    monkeypatch.setattr(nd, "_websockets_connect", lambda: (lambda url, **kw: ws))
    res = nd.publish_event(["wss://relay.example"], created, timeout=1)
    assert res == [("wss://relay.example", False, "AUTH required")]
