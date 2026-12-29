# SPDX-License-Identifier: AGPL-3.0-or-later
"""App-level integration tests for local snapshots, planner and publisher trust/fallback."""
import functools
import gzip
import hashlib
import http.server
import json
import os
import shutil
import threading
from pathlib import Path

import pytest

import catalog_protocol as cp
import catalog_torrent as ct
import unburned as app


class FakeMotor:
    def __init__(self):
        self.handles = {}
        self.added = []
        self.removed = []

    def agregar_catalogo(self, btih, magnet, carpeta, raiz=None, torrent_bytes=None, archivos=None):
        h = btih.lower()
        self.added.append((h, carpeta, raiz, bool(torrent_bytes), archivos))
        self.handles[h] = object()
        return True

    def estado_catalogo(self, h):
        # Never completes: forces the manager into the HTTP-mirror fallback path.
        return {"complete": False, "progress": 0, "metadata": False, "peers": 0, "seeds": 0,
                "download_rate": 0, "upload_rate": 0, "path": ""}

    def quitar(self, h):
        self.removed.append(h)
        return self.handles.pop(h, None)


def _build_bundle(out_root, private_key, seq=0, prev=None, md5="abc123", btih="aa" * 20, mirrors=()):
    pub = cp.pubkey_from_private(private_key)
    work = out_root.parent / f"work-{pub[:8]}-{seq}"
    work.mkdir(parents=True, exist_ok=True)
    header = "\t".join(ct.COLS)
    row = "\t".join([md5, "libro", "2020", "es", "pdf", "100", "Título", "Autor", "Editorial",
                     "1", "9780", "Serie", "/torrents/" + md5, ""])
    tsv = work / "catalog.tsv.gz"
    tsv.write_bytes(gzip.compress((header + "\n" + row + "\n").encode("utf-8"), mtime=0))
    tjson = work / "torrents.json.gz"
    payload = json.dumps({md5: [{"url": "/torrents/" + md5, "btih": btih,
                                     "magnet": "magnet:?xt=urn:btih:" + btih, "bytes": 2048}]})
    tjson.write_bytes(gzip.compress(payload.encode("utf-8"), mtime=0))
    name = cp.bundle_name(pub, seq)
    bundle = out_root / name
    manifest, raw, torrent, ih, magnet = ct.write_bundle(
        {ct.CATALOG_DATA_FILE: str(tsv), ct.CATALOG_TORRENTS_FILE: str(tjson)},
        str(bundle), pub, seq, created_at=1790000000 + seq, prev_manifest_sha256=prev,
        catalog_summary={"books": 1, "torrents": 1, "snapshot_date": "2026-02-08"},
        private_key=private_key, mirrors=mirrors)
    return {
        "bundle": bundle, "name": name, "manifest": manifest,
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "torrent": torrent, "infohash": ih, "magnet": magnet, "pub": pub,
        "files": ["manifest.json"] + [e["path"] for e in manifest["files"]],
    }


def _announcement(info, pub=None, sequence=None, mirrors=()):
    pub = pub or info["pub"]
    seq = info["manifest"]["sequence"] if sequence is None else sequence
    return {
        "event_id": "00" * 32, "pubkey": pub, "created_at": 1790000000 + seq,
        "sequence": seq, "manifest_sha256": info["manifest_sha256"],
        "infohash": info["infohash"], "magnet": info["magnet"],
        "size": sum(e["size"] for e in info["manifest"]["files"]),
        "files": info["files"], "mirrors": list(mirrors), "notes": "",
    }


def _serve(directory):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))
    handler.log_message = lambda *a, **k: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _place(data_root, info):
    """Put an already-built bundle where the manager's sequence directory expects it."""
    dest_root = Path(ct.catalogs_root(str(data_root))) / info["pub"] / str(info["manifest"]["sequence"])
    dest_root.mkdir(parents=True, exist_ok=True)
    dest = dest_root / info["name"]
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(info["bundle"], dest)
    return dest


def _cfg(pub, **over):
    c = {
        "catalogo_fuente": "nostr",
        "catalogo_pubs": [{"pubkey_hex": pub, "label": "Test"}],
        "catalogo_relays": ["wss://relay.invalid"],
        "catalogo_nostr_timeout": 0.05,
        "catalogo_torrent_timeout": 0.05,
        "catalogo_http_timeout": 5,
        "catalogo_conservar": 2,
    }
    c.update(over)
    return c


def test_local_response_and_planner_without_http_server(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setattr(app, "DATOS", str(data))
    priv = "01" * 32
    info = _build_bundle(tmp_path / "out", priv, seq=0)
    _place(data, info)
    reg = {"active": info["pub"], "publishers": {info["pub"]: {
        "publisher": info["pub"], "publisher_label": "Test", "npub": cp.npub_encode(info["pub"]),
        "sequence": 0, "manifest_sha256": info["manifest_sha256"], "created_at": 1790000000,
        "source": "torrent", "infohash": info["infohash"], "magnet": info["magnet"],
        "bundle": os.path.relpath(_place(data, info), ct.catalogs_root(str(data))).replace(os.sep, "/"),
    }}}
    ct._write_json_atomic(ct.registry_path(str(data)), reg)
    cfg = _cfg(info["pub"])

    res = ct.local_response("/api/search?q=título", datos=str(data), cfg=cfg)
    assert res is not ct.NO_LOCAL and res["total"] == 1
    assert res["resultados"][0]["md5"] == "abc123"
    book = ct.local_response("/api/book/abc123", datos=str(data), cfg=cfg)
    assert book is not ct.NO_LOCAL and book["detalles"]["stripped_description_best"] == ""

    plan = ct.local_response("/api/plan", {
        "reglas": {"incluir": [], "excluir": [], "siempre": []},
        "contenedores": False, "piezas": False,
    }, datos=str(data), cfg=cfg)
    assert plan is not ct.NO_LOCAL
    assert plan["resumen"]["archivos"] == 1 and plan["resumen"]["torrents"] == 1
    t = plan["torrents"][0]
    assert t["btih"] == "aa" * 20 and t["claves"] == ["abc123"]
    assert t["ruta"] == "/torrents/abc123" and t["magnet"].endswith("aa" * 20)

    # HTTP-only mode (and removing the trusted publisher) falls back to the old path.
    assert ct.local_response("/api/search?q=título", datos=str(data),
                             cfg=_cfg(info["pub"], catalogo_fuente="http")) is ct.NO_LOCAL
    assert ct.local_response("/api/search?q=título", datos=str(data),
                             cfg=_cfg(info["pub"], catalogo_pubs=[])) is ct.NO_LOCAL


def test_manager_http_fallback_verify_activate_seed(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setattr(app, "DATOS", str(data))
    priv = "02" * 32
    info = _build_bundle(tmp_path / "out", priv, seq=0)
    srv, base = _serve(tmp_path / "out")
    try:
        mirror = f"{base}/{info['name']}/"
        ann = _announcement(info, mirrors=[mirror])
        motor = FakeMotor()
        cfg = _cfg(info["pub"])
        monkeypatch.setattr(ct, "discover", lambda *a, **k: ({info["pub"]: ann}, []))
        mgr = ct.CatalogManager(lambda: cfg, lambda create=True: motor, datos=str(data), log_fn=lambda *a: None)
        result = mgr.refresh(force=True)
        assert result["ok"] is True and result["source"] == "http"
        st = mgr.status()
        active = st["active"]
        assert active and active["sequence"] == 0 and active["source"] == "http"
        assert active["seeding"] is True
        bundle = Path(ct.catalogs_root(str(data))) / active["bundle"]
        assert (bundle / "manifest.json").is_file()
        cp.verify_bundle(str(bundle), info["manifest_sha256"], info["pub"])
        assert any(h == info["infohash"] for h, *_ in motor.added)
        # The old HTTP catalog path still answers locally from the verified snapshot.
        assert ct.local_response("/api/info", datos=str(data), cfg=cfg)["libros"] == 1
    finally:
        srv.shutdown()


def test_trust_order_and_chain_after_old_bundle_removed(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setattr(app, "DATOS", str(data))
    priv_a, priv_b = "03" * 32, "04" * 32
    pub_a, pub_b = cp.pubkey_from_private(priv_a), cp.pubkey_from_private(priv_b)
    a0 = _build_bundle(tmp_path / "out", priv_a, seq=0, md5="aaa", btih="11" * 20)
    a1 = _build_bundle(tmp_path / "out", priv_a, seq=1, prev=a0["manifest_sha256"], md5="aaa", btih="11" * 20)
    b0 = _build_bundle(tmp_path / "out", priv_b, seq=0, md5="bbb", btih="22" * 20)
    _place(data, a0)
    _place(data, a1)
    _place(data, b0)
    motor = FakeMotor()
    cfg = _cfg(pub_a)
    cfg["catalogo_pubs"] = [{"pubkey_hex": pub_a, "label": "A"}, {"pubkey_hex": pub_b, "label": "B"}]
    anns = {pub_a: _announcement(a0), pub_b: _announcement(b0)}
    monkeypatch.setattr(ct, "discover", lambda *a, **k: (anns, []))
    mgr = ct.CatalogManager(lambda: cfg, lambda create=True: motor, datos=str(data), log_fn=lambda *a: None)

    # First publisher in ordered trust list wins, even when both have valid snapshots.
    r = mgr.refresh(force=True)
    assert r["ok"] and r["publisher"] == pub_a
    assert mgr.status()["active"]["publisher"] == pub_a

    # A rollback announcement is rejected and leaves the active snapshot untouched.
    anns[pub_a] = _announcement(a0, sequence=0)
    r2 = mgr.refresh(force=True)
    assert r2["ok"] is True and r2.get("unchanged") is True
    assert mgr.status()["active"]["sequence"] == 0

    # Delete the active bundle; the accepted chain state must still authorize seq 1
    # (and reject a forged chain that does not point at the accepted manifest).
    shutil.rmtree(Path(ct.catalogs_root(str(data))) / pub_a / "0")
    anns[pub_a] = _announcement(a1, sequence=1)
    r3 = mgr.refresh(force=True)
    assert r3["ok"] is True and r3["publisher"] == pub_a and r3["sequence"] == 1

    # Removing the first publisher from trust falls back to the second trusted publisher.
    cfg["catalogo_pubs"] = [{"pubkey_hex": pub_b, "label": "B"}]
    r4 = mgr.refresh(force=True)
    assert r4["ok"] and r4["publisher"] == pub_b
    assert mgr.status()["active"]["publisher"] == pub_b


def test_seeders_for_md5s_and_book_detail_use_cache(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setattr(app, "DATOS", str(data))
    priv = "05" * 32
    md5 = "0123456789abcdef0123456789abcdef"
    btih = "ab" * 20
    info = _build_bundle(tmp_path / "out", priv, seq=0, md5=md5, btih=btih)
    bundle = _place(data, info)
    reg = {"active": info["pub"], "publishers": {info["pub"]: {
        "publisher": info["pub"], "publisher_label": "Test", "npub": cp.npub_encode(info["pub"]),
        "sequence": 0, "manifest_sha256": info["manifest_sha256"], "created_at": 1790000000,
        "source": "torrent", "infohash": info["infohash"], "magnet": info["magnet"],
        "bundle": os.path.relpath(bundle, ct.catalogs_root(str(data))).replace(os.sep, "/"),
    }}}
    ct._write_json_atomic(ct.registry_path(str(data)), reg)
    cfg = _cfg(info["pub"], catalogo_trackers=["udp://tracker.example:80"])
    ct._SEEDER_CACHE.clear()
    ct._SEEDER_MD5_CACHE.clear()
    calls = []

    def fake_scrape(hashes, **kwargs):
        calls.append((list(hashes), kwargs))
        return {h: 9 for h in hashes if h == btih}

    monkeypatch.setattr(ct, "_scrape_seeders", fake_scrape)
    res = ct.local_response("/api/seeders?md5=" + md5, datos=str(data), cfg=cfg)
    assert res == {md5: {"btih": btih, "seeders": 9}}
    assert calls and calls[0][1].get("trackers") == ["udp://tracker.example:80"]
    again = ct.local_response("/api/semillas?md5=" + md5, datos=str(data), cfg=cfg)
    assert again == res and len(calls) == 1
    book = ct.local_response("/api/book/" + md5, datos=str(data), cfg=cfg)
    assert book["torrents"][0]["seeders"] == 9 and len(calls) == 1

    ct._SEEDER_CACHE.clear()
    ct._SEEDER_MD5_CACHE.clear()
    monkeypatch.setattr(ct, "_scrape_seeders", lambda *a, **k: {})
    unknown = ct.seeders_for_md5s([md5], datos=str(data), cfg=cfg)
    assert unknown[md5] == {"btih": btih, "seeders": None}
