# SPDX-License-Identifier: AGPL-3.0-or-later
"""Publisher discovery/trust tests: discovery proposes, trust is explicit."""
import json

import catalog_protocol as cp
import catalog_torrent as ct
import nostr_discovery as nd

PRIV_A = "03" * 32
PUB_A = cp.pubkey_from_private(PRIV_A)
PRIV_B = "04" * 32
PUB_B = cp.pubkey_from_private(PRIV_B)


def _event(priv, created_at, sequence=3, manifest_sha="ab" * 32):
    infohash = "%040x" % sequence
    return nd.make_announcement_event(
        priv, created_at, manifest_sha, sequence, infohash,
        "magnet:?xt=urn:btih:" + infohash, 12345, ["manifest.json"],
        ["https://mirror.example/bundle.tar.zst"], notes="test notes",
        trackers=["udp://tracker.example:80/announce"],
    )


def test_discover_publishers_returns_newest_valid_and_never_trusts(monkeypatch):
    old = _event(PRIV_A, 100, 1)
    new = _event(PRIV_A, 200, 2, "cd" * 32)
    forged = dict(_event(PRIV_B, 300, 9))
    forged["sig"] = "00" * 64
    fake = {"wss://r1": [old, forged], "wss://r2": [new]}

    def fetch(relay, authors, d_tag, timeout, kind=None, filter_obj=None):
        assert authors == [] and kind is None
        assert filter_obj["kinds"] == [cp.ANNOUNCE_KIND]
        assert filter_obj["#d"] == [cp.ANNOUNCE_D_TAG]
        return fake[relay]

    monkeypatch.setattr(nd, "fetch_events", fetch)
    details = {}
    found, errors = nd.discover_publishers(["wss://r1", "wss://r2"], timeout=0.1, details=details)
    assert errors == []
    assert set(found) == {PUB_A}
    assert found[PUB_A]["sequence"] == 2
    assert found[PUB_A]["manifest_sha256"] == "cd" * 32
    assert found[PUB_A]["relays"] == ["wss://r2"]
    assert details["wss://r1"]["ok"] is True and details["wss://r2"]["ok"] is True


def test_trust_file_is_explicit_idempotent_and_untrust_removes(tmp_path):
    datos = tmp_path / "data"
    pub = {"npub": cp.npub_encode(PUB_A), "label": "Editor A"}
    # Discovery alone does not trust anything on disk or in config.
    assert ct.load_trusted_publishers({}, str(datos)) == []
    assert ct.trust_publisher_file(str(datos), pub) is True
    assert ct.trust_publisher_file(str(datos), pub) is True
    loaded = ct.load_trusted_publishers({}, str(datos))
    assert len(loaded) == 1
    assert loaded[0]["pubkey_hex"] == PUB_A
    assert loaded[0]["label"] == "Editor A"
    assert loaded[0]["npub"] == cp.npub_encode(PUB_A)
    assert ct.untrust_publisher_file(str(datos), {"npub": cp.npub_encode(PUB_A)}) is True
    assert ct.untrust_publisher_file(str(datos), {"npub": cp.npub_encode(PUB_A)}) is False
    assert ct.load_trusted_publishers({}, str(datos)) == []


def test_catalog_manager_discover_marks_trusted_and_active(tmp_path, monkeypatch):
    datos = tmp_path / "data"
    datas = str(datos)
    ev = _event(PRIV_A, 500, 4, "ef" * 32)
    parsed = cp.parse_announcement_event(ev)
    cfg = {
        "catalogo_fuente": "nostr",
        "catalogo_relays": ["wss://r1"],
        "catalogo_nostr_timeout": 0.1,
    }
    captured = {}

    def fake_discover(relays, timeout=6.0, details=None):
        captured["relays"] = relays
        if details is not None:
            for r in relays:
                details[r] = {"relay": r, "ok": True, "error": None, "eose": True, "checked_at": 1}
        return {PUB_A: dict(parsed, relays=["wss://r1"])}, []

    monkeypatch.setattr(ct, "discover_catalog_publishers", fake_discover)
    mgr = ct.CatalogManager(lambda: cfg, lambda create=True: None, datos=datas, log_fn=lambda *a: None)
    result = mgr.discover_publishers()
    assert result["ok"] is True
    assert captured["relays"] == ["wss://r1"]
    row = result["discovered"][0]
    assert row["pubkey_hex"] == PUB_A and row["npub"] == cp.npub_encode(PUB_A)
    assert row["trusted"] is False and row["active"] is False
    assert row["sequence"] == 4 and row["size"] == 12345
    assert row["trackers"] == ["udp://tracker.example:80/announce"]
    status = mgr.status()
    assert status["discovered"][0]["event_id"] == ev["id"]
    assert status["trusted"] == []

    # Trust persists and the cached active registry entry is not trusted until verified/trusted.
    assert ct.trust_publisher_file(datas, {"npub": cp.npub_encode(PUB_A), "label": "A"})
    mgr.reconcile_trust()
    result = mgr.discover_publishers()
    assert result["discovered"][0]["trusted"] is True
    assert ct.load_trusted_publishers(json.loads(json.dumps(cfg)), datas)[0]["label"] == "A"


def test_untrust_removes_config_publisher_entry(tmp_path):
    datos = tmp_path / "data"
    assert ct.trust_publisher_file(str(datos), {"npub": cp.npub_encode(PUB_A)}) is True
    cfg = {"catalogo_pubs": [{"npub": cp.npub_encode(PUB_A), "label": "A"}]}
    # Mirrors the API cleanup: config entries matching the untrusted key are dropped.
    kept = [p for p in cfg["catalogo_pubs"]
            if ct.normalize_publisher(p)["pubkey_hex"] != PUB_A]
    cfg["catalogo_pubs"] = kept
    assert kept == []
    assert ct.untrust_publisher_file(str(datos), {"npub": cp.npub_encode(PUB_A)}) is True
    assert ct.load_trusted_publishers(cfg, str(datos)) == []
