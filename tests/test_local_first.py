# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the Anna's Archive importer and local-first tiers 0–4."""
import importlib.util
import json
import os
import sqlite3
import threading
from pathlib import Path

import pytest

import catalog_protocol as cp
import catalog_torrent as ct
import nostr_discovery as nd

ROOT = Path(__file__).resolve().parent.parent
IMPORTER = ROOT / "tools" / "import_annas_archive.py"


def _load_importer():
    spec = importlib.util.spec_from_file_location("import_annas_archive", IMPORTER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PRIV = "02" * 32
PUB = cp.pubkey_from_private(PRIV)


def test_default_catalog_relays_are_built_in_when_empty():
    assert len(nd.DEFAULT_RELAYS) >= 5
    assert ct.configured_relays({"catalogo_relays": []}) == list(nd.DEFAULT_RELAYS)
    assert ct.configured_relays({}) == list(nd.DEFAULT_RELAYS)
    assert ct.configured_relays({"catalogo_relays": ["wss://own.example"]}) == ["wss://own.example"]


class FakeMotor:
    def __init__(self):
        self.added = []
        self.handles = {}

    def agregar_catalogo(self, btih, magnet, carpeta, raiz=None, torrent_bytes=None, archivos=None):
        h = btih.lower()
        if h in self.handles:
            return True
        self.added.append((h, magnet, carpeta, raiz, bool(torrent_bytes), archivos))
        self.handles[h] = object()
        return True

    def estado_catalogo(self, h):
        return {"complete": True, "progress": 1.0, "metadata": True, "peers": 0, "seeds": 0,
                "download_rate": 0, "upload_rate": 0, "path": ""}

    def quitar(self, h):
        return self.handles.pop(h, None)


def _fixture(tmp_path):
    meta = tmp_path / "meta.jsonl"
    rows = [
        {"md5": "0123456789abcdef0123456789abcdef", "title": "Libro Uno", "author": "Autora Uno",
         "year": 2020, "language": "es", "extension": "epub", "filesize": 120000,
         "publisher": "Editorial A", "edition": "1", "isbn13": "9780000000001",
         "collections": ["Coleccion X"]},
        {"md5": "abcdef0123456789abcdef0123456789", "title": "Second Book", "author": "Author Two",
         "year": 2021, "language": "en", "extension": "pdf", "filesize": 340000,
         "publisher": "Press B", "edition": "2", "isbn13": "9780000000002"},
    ]
    meta.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    torrents = tmp_path / "torrents"
    torrents.mkdir()
    (torrents / "index.json").write_text(json.dumps([
        {"md5": rows[0]["md5"], "magnet": "magnet:?xt=urn:btih:" + "11" * 20 + "&dn=Libro+Uno"},
        {"md5": rows[1]["md5"], "magnet": "magnet:?xt=urn:btih:" + "22" * 20 + "&dn=Second+Book"},
    ]), encoding="utf-8")
    return meta, torrents


def _build_bundle(tmp_path, **kwargs):
    meta, torrents = _fixture(tmp_path)
    mod = _load_importer()
    out = tmp_path / "bootstrap"
    res = mod.build_catalog(str(meta), str(torrents), out_dir=str(out), sequence=1,
                            private_key=PRIV, created_at=1000, **kwargs)
    return res, out


def test_importer_writes_signed_bundle_and_torrent_hints(tmp_path):
    res, out = _build_bundle(tmp_path, trackers=["udp://tracker.example:80"],
                             dht_nodes=["router.example:6881"])
    assert res["ok"] is True
    assert res["books"] == 2 and res["torrents"] == 2
    bundle = Path(res["bundle_dir"])
    assert (bundle / "manifest.json").is_file()
    assert (bundle / "shards" / "lang-es.sqlite").is_file()
    torrent_file = Path(res["torrent_file"])
    assert torrent_file.is_file() and torrent_file.parent == bundle.parent
    manifest, raw, digest = cp.verify_bundle(str(bundle), trusted_publisher=PUB)
    assert manifest["publisher"] == PUB and manifest["sequence"] == 1
    assert digest == res["manifest_sha256"]
    raw_torrent = torrent_file.read_bytes()
    assert b"udp://tracker.example:80" in raw_torrent
    assert b"router.example" in raw_torrent
    assert "tr=udp%3A%2F%2Ftracker.example%3A80" in res["magnet"]
    # Local snapshot answers without a server.
    snap = ct.SnapshotCatalog(str(bundle))
    assert snap.book("0123456789abcdef0123456789abcdef")["titulo"] == "Libro Uno"
    assert snap.search("q=Second")["total"] == 1


def test_importer_drops_descriptions_from_normalized_rows_and_shards(tmp_path):
    mod = _load_importer()
    row = mod.normalize_metadata_row({
        "aacid": "aacid__test__1",
        "metadata": {
            "md5_reported": "0123456789abcdef0123456789abcdef",
            "title": "No Description",
            "description": "long publisher blurb that must not be kept",
            "isbns": ["0132350884", "9780132350884"],
        },
    })
    assert row and row["titulo"] == "No Description"
    assert row["isbn13"] == "9780132350884"
    assert "descripcion" not in row
    row10 = mod.normalize_metadata_row({
        "md5_reported": "abcdef0123456789abcdef0123456789",
        "title": "ISBN-10 only",
        "isbns": ["0-13-235088-4"],
    })
    assert row10 and row10["isbn13"] == "9780132350884"

    meta, torrents = _fixture(tmp_path)
    with meta.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"md5": "11111111111111111111111111111111", "title": "Described",
                             "description": "must be dropped", "language": "en"}) + "\n")
    out = tmp_path / "bootstrap"
    res = mod.build_catalog(str(meta), str(torrents), out_dir=str(out), sequence=1,
                            private_key=PRIV, created_at=1000)
    shard = Path(res["bundle_dir"]) / "shards" / "lang-en.sqlite"
    with sqlite3.connect(shard) as db:
        assert db.execute("SELECT COUNT(*) FROM books WHERE descripcion != ''").fetchone()[0] == 0


def test_bootstrap_activates_trusted_snapshot_and_seeds_without_network(tmp_path):
    res, out = _build_bundle(tmp_path)
    motor = FakeMotor()
    cfg = {"catalogo_fuente": "nostr", "catalogo_bootstrap": [str(out)]}
    mgr = ct.CatalogManager(lambda: cfg, lambda *_a: motor, datos=str(tmp_path / "data"))
    result = mgr.bootstrap()
    assert result["ok"] is True, result
    assert result["activated"][0]["publisher"] == PUB
    assert len(motor.added) == 1 and motor.added[0][0] == res["infohash"]
    st = mgr.status()
    assert st["active"]["source"] == "bootstrap"
    assert st["active"]["sequence"] == 1
    assert st["trusted"] and st["trusted"][0]["pubkey_hex"] == PUB
    # Trusted publisher is persisted for later startups.
    assert (tmp_path / "data" / "trusted_publishers.json").is_file()
    # A second bootstrap is idempotent and never re-adds a duplicate torrent.
    again = ct.CatalogManager(lambda: cfg, lambda *_a: motor, datos=str(tmp_path / "data")).bootstrap()
    assert again["ok"] is True
    assert len(motor.added) == 1


def test_multi_publisher_bootstrap_seeds_all_and_previous(tmp_path):
    priv_a, priv_b = PRIV, "22" * 32
    pub_a = cp.pubkey_from_private(priv_a)
    pub_b = cp.pubkey_from_private(priv_b)
    mod = _load_importer()
    outs = []
    for name, key, seq in (("a", priv_a, 1), ("b", priv_b, 1)):
        case = tmp_path / name
        case.mkdir()
        meta, torrents = _fixture(case)
        out = tmp_path / ("boot_" + name)
        res = mod.build_catalog(str(meta), str(torrents), out_dir=str(out), sequence=seq,
                                private_key=key, created_at=1000)
        assert res["ok"] is True
        outs.append((out, res))
    # Second sequence for publisher A, activated later to exercise :previous seeding.
    case2 = tmp_path / "a2"
    case2.mkdir()
    meta2, torrents2 = _fixture(case2)
    out2 = tmp_path / "boot_a2"
    res2 = mod.build_catalog(str(meta2), str(torrents2), out_dir=str(out2), sequence=2,
                             private_key=priv_a, created_at=2000)
    assert res2["ok"] is True

    motor = FakeMotor()
    cfg = {"catalogo_fuente": "nostr", "catalogo_bootstrap": [str(outs[0][0]), str(outs[1][0])]}
    mgr = ct.CatalogManager(lambda: cfg, lambda *_a: motor, datos=str(tmp_path / "data"))
    result = mgr.bootstrap()
    assert result["ok"] is True, result
    assert set(ct.active_pubkeys(mgr.registry())) == {pub_a, pub_b}
    st = mgr.status()
    assert len(st["active_publishers"]) == 2
    assert all(p["seeding"] for p in st["active_publishers"])
    assert {m[0] for m in motor.added} == {outs[0][1]["infohash"], outs[1][1]["infohash"]}

    # Rotate publisher A to sequence 2; both the new active and previous A stay seeded.
    st_a = mgr.registry()["publishers"][pub_a]
    manifest, raw, digest = cp.verify_bundle(str(res2["bundle_dir"]), trusted_publisher=pub_a)
    ann = {"pubkey": pub_a, "sequence": 2, "manifest_sha256": digest,
           "infohash": res2["infohash"], "magnet": res2["magnet"], "mirrors": []}
    mgr._activate(mgr.registry(), {"pubkey_hex": pub_a, "npub": cp.npub_encode(pub_a), "label": "A"},
                  ann, manifest, res2["bundle_dir"], "bootstrap", st_a)
    mgr.ensure_seeding()
    reg = mgr.registry()
    prev = reg["publishers"][f"{pub_a}:previous"]
    assert prev["sequence"] == 1
    seeded = {m[0] for m in motor.added}
    assert {outs[0][1]["infohash"], outs[1][1]["infohash"], res2["infohash"]} <= seeded
    assert all(p["seeding"] for p in mgr.status()["active_publishers"])


def test_bootstrap_rejects_tampered_bundle(tmp_path):
    res, _out = _build_bundle(tmp_path)
    bundle = Path(res["bundle_dir"])
    shard = bundle / "shards" / "lang-es.sqlite"
    shard.write_bytes(shard.read_bytes() + b"tampered")
    cfg = {"catalogo_fuente": "nostr", "catalogo_bootstrap": [str(bundle)]}
    mgr = ct.CatalogManager(lambda: cfg, lambda *_a: FakeMotor(), datos=str(tmp_path / "data"))
    result = mgr.bootstrap()
    assert result["ok"] is False
    assert mgr.status()["active"] is None


def test_nip65_parse_keeps_write_relays_and_drops_read_only():
    ev = {
        "id": "00" * 32, "pubkey": PUB, "created_at": 10, "kind": 10002, "content": "",
        "tags": [["r", "wss://write-a.example"], ["r", "wss://read-only.example", "read"],
                 ["r", "wss://write-b.example", "write"], ["p", PUB], ["r", ""]], 
    }
    signed = nd.sign_event({k: ev[k] for k in ("created_at", "kind", "tags", "content", "pubkey")}, PRIV)
    parsed = nd.parse_relay_list_event(signed)
    assert parsed["pubkey"] == PUB
    assert parsed["relays"] == ["wss://write-a.example", "wss://write-b.example"]
    assert parsed["write_relays"] == ["wss://write-a.example", "wss://write-b.example"]
    assert parsed["read_relays"] == ["wss://write-a.example", "wss://read-only.example"]


def test_nip65_make_marks_read_write_and_shared_relays():
    signed = nd.make_relay_list_event(
        PRIV, ["wss://shared.example"], created_at=11,
        read_relays=["wss://read.example", "wss://shared.example"],
        write_relays=["wss://write.example", "wss://shared.example"])
    parsed = nd.parse_relay_list_event(signed)
    assert parsed["write_relays"] == ["wss://write.example", "wss://shared.example"]
    assert set(parsed["read_relays"]) == {"wss://read.example", "wss://shared.example"}
    assert ["r", "wss://shared.example"] in signed["tags"]
    assert ["r", "wss://read.example", "read"] in signed["tags"]
    assert ["r", "wss://write.example", "write"] in signed["tags"]


def test_nip65_discovery_over_local_websocket():
    from websockets.sync.server import serve

    event = nd.make_relay_list_event(PRIV, ["wss://publisher-relay.example"], created_at=123)
    seen = []

    def handler(ws):
        try:
            req = json.loads(ws.recv())
            seen.append(req)
            ws.send(json.dumps(["EVENT", req[1], event]))
            ws.send(json.dumps(["EOSE", req[1]]))
        except Exception:
            pass

    server = serve(handler, "127.0.0.1", 0)
    port = server.socket.getsockname()[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        res, errors = nd.discover_relay_lists([f"ws://127.0.0.1:{port}"], [PUB], timeout=2.0)
    finally:
        server.shutdown()
        thread.join(timeout=2)
    assert errors == []
    assert res[PUB]["relays"] == ["wss://publisher-relay.example"]
    assert seen and seen[0][0] == "REQ" and seen[0][2]["kinds"] == [10002]


def test_resolve_relays_caches_nip65_and_falls_back(tmp_path, monkeypatch):
    pubs = [{"pubkey_hex": PUB, "npub": cp.npub_encode(PUB), "label": "Editor"}]
    cfg = {"catalogo_fuente": "nostr", "catalogo_relays": ["wss://seed.example"],
           "catalogo_nip65": True}
    calls = []
    monkeypatch.setattr(ct, "discover_relay_lists",
                        lambda relays, authors, timeout=6, details=None: (
                            calls.append((relays, authors)) or
                            ({PUB: {"relays": ["wss://found.example"], "created_at": 5, "event_id": "x"}},
                             [])))
    mgr = ct.CatalogManager(lambda: cfg, lambda *_a: None, datos=str(tmp_path))
    relays, errors, _ = mgr._resolve_relays(cfg, pubs)
    assert errors == [] and relays[0] == "wss://found.example"
    assert calls == [(["wss://seed.example"], [PUB])]
    reg = mgr.registry()
    assert reg["relay_lists"][PUB]["relays"] == ["wss://found.example"]

    # Discovery failure falls back to the cached relay list.
    def boom(*a, **k):
        raise RuntimeError("offline")
    monkeypatch.setattr(ct, "discover_relay_lists", boom)
    relays2, errors2, _ = mgr._resolve_relays(cfg, pubs)
    assert relays2[0] == "wss://found.example"
    assert errors2 and "offline" in errors2[0]

    # A valid list with no write relays clears stale cached relays.
    monkeypatch.setattr(ct, "discover_relay_lists",
                        lambda *a, **k: ({PUB: {"relays": [], "created_at": 6, "event_id": "y"}}, []))
    relays3, _, _ = mgr._resolve_relays(cfg, pubs)
    assert "wss://found.example" not in relays3
    assert "wss://seed.example" in relays3
    assert mgr.registry()["relay_lists"][PUB]["relays"] == []


def test_nip65_disabled_never_calls_discovery(tmp_path, monkeypatch):
    pub = {"pubkey_hex": PUB, "npub": cp.npub_encode(PUB), "label": "Editor"}
    cfg = {"catalogo_relays": ["wss://seed.example"], "catalogo_nip65": False}
    monkeypatch.setattr(ct, "discover_relay_lists",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not call")))
    mgr = ct.CatalogManager(lambda: cfg, lambda *_a: None, datos=str(tmp_path))
    relays, errors, _ = mgr._resolve_relays(cfg, [pub])
    assert relays == ["wss://seed.example"] and errors == []


def test_streaming_importer_filters_joins_and_compacts_entries(tmp_path):
    mod = _load_importer()
    md5_a = "0123456789abcdef0123456789abcdef"
    md5_b = "abcdef0123456789abcdef0123456789"
    md5_missing = "11111111111111111111111111111111"
    aacid_a = "aacid__zlib3_files__test__A"
    aacid_b = "aacid__zlib3_files__test__B"
    meta = tmp_path / "meta.jsonl"
    rows = [
        {"aacid": "aacid__zlib3_records__test__A", "metadata": {
            "md5_reported": md5_a, "title": "Libro Stream", "author": "Autora",
            "language": "es", "extension": "epub", "filesize_reported": 120000,
            "description": "must not be imported"}},
        {"aacid": "aacid__zlib3_records__test__B", "metadata": {
            "md5_reported": md5_b, "title": "Stream Two", "author": "Author",
            "language": "en", "extension": "pdf", "filesize_reported": 340000}},
        {"aacid": "aacid__zlib3_records__test__C", "metadata": {
            "md5_reported": md5_missing, "title": "Not on data torrent",
            "language": "en", "extension": "pdf", "filesize_reported": 1}},
    ]
    meta.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    files_meta = tmp_path / "files.jsonl"
    frows = [
        {"aacid": aacid_a, "data_folder": "data-folder", "metadata": {"md5": md5_a}},
        {"aacid": aacid_b, "data_folder": "data-folder", "metadata": {"md5": md5_b}},
    ]
    files_meta.write_text("\n".join(json.dumps(r) for r in frows) + "\n", encoding="utf-8")
    tdir = tmp_path / "torrents"
    tdir.mkdir()
    info = {
        b"name": b"data-folder",
        b"piece length": 16384,
        b"pieces": b"\x00" * 20,
        b"files": [
            {b"length": 120000, b"path": [aacid_a.encode()]},
            {b"length": 340000, b"path": [aacid_b.encode()]},
        ],
    }
    torrent = {b"announce": b"udp://tracker.example:80", b"info": info}
    (tdir / "data-folder.torrent").write_bytes(mod._bencode(torrent))
    out = tmp_path / "bootstrap"
    res = mod.build_catalog_streaming(
        str(meta), str(tdir), out_dir=str(out), sequence=1, private_key=PRIV,
        created_at=1000, files_metadata=str(files_meta),
    )
    assert res["ok"] is True
    assert res["books"] == 2 and res["torrents"] == 2
    bundle = Path(res["bundle_dir"])
    snap = ct.SnapshotCatalog(str(bundle))
    assert snap.book(md5_a)["titulo"] == "Libro Stream"
    assert "error" in snap.book(md5_missing)
    shard = bundle / "shards" / "lang-es.sqlite"
    with sqlite3.connect(shard) as db:
        assert db.execute("SELECT COUNT(*) FROM books WHERE descripcion != ''").fetchone()[0] == 0
        entry = json.loads(db.execute("SELECT entry FROM torrent_refs").fetchone()[0])
    assert entry["inicio"] == 0 and entry["tam"] == 120000
    assert entry["archivo"] == aacid_a
    assert "trackers" not in entry and "webseeds" not in entry
    assert "tr=" in entry["magnet"] and "x" in entry["magnet"]
    assert len(entry["magnet"]) < 200
    assert Path(res["torrent_file"]).is_file()


def test_iter_metadata_streams_jsonl_seekable_zst(tmp_path):
    zstd = pytest.importorskip("zstandard")
    ia = _load_importer()
    path = tmp_path / "records.jsonl.seekable.zst"
    payload = b'{"md5":"' + b"a" * 32 + b'","title":"Uno"}\n{"md5":"' + b"b" * 32 + b'","title":"Dos"}\n'
    with open(path, "wb") as fh:
        with zstd.ZstdCompressor().stream_writer(fh) as writer:
            writer.write(payload)
    rows = list(ia.iter_metadata(str(path)))
    assert [r["title"] for r in rows] == ["Uno", "Dos"]
