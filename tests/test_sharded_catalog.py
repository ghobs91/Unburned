import functools
import hashlib
import http.server
import json
import os
import threading

import pytest

import catalog_protocol as cp
import catalog_torrent as ct


PRIV = "02" * 32
PUB = cp.pubkey_from_private(PRIV)
MD5_ES = "a" * 32
MD5_EN = "b" * 32
BTIH = "aa" * 20


def _rows():
    base = {
        "tipo": "libro", "anio": "1605", "extension": "epub", "tamano": "1234",
        "edicion": "1", "isbn13": "9780000000001", "torrents": "", "aacids": "",
    }
    return [
        dict(base, md5=MD5_ES, idiomas="es", titulo="El Quijote", autor="Miguel de Cervantes",
             editorial="Editorial", colecciones="Clásicos", descripcion="caballero andante"),
        dict(base, md5=MD5_EN, idiomas="en", titulo="Moby Dick", autor="Herman Melville",
             editorial="Editorial", colecciones="Classics", descripcion="white whale"),
    ]


def _torrents():
    return {
        MD5_ES: [{"url": f"/torrents/{MD5_ES}", "btih": BTIH, "bytes": 2048,
                  "magnet": f"magnet:?xt=urn:btih:{BTIH}"}],
        MD5_EN: [{"url": f"/torrents/{MD5_EN}", "btih": "bb" * 20, "bytes": 4096,
                  "magnet": "magnet:?xt=urn:btih:" + "bb" * 20}],
    }


def _build(out_root):
    bundle = out_root / cp.bundle_name(PUB, 0)
    bundle.mkdir(parents=True, exist_ok=True)
    manifest, raw, _torrent, infohash, magnet = ct.write_sharded_bundle(
        _rows(), _torrents(), str(bundle), PUB, 0, created_at=1790000000,
        private_key=PRIV, mirrors=(), snapshot_date="2026-12-22")
    return {
        "bundle": str(bundle), "manifest": manifest, "digest": hashlib.sha256(raw).hexdigest(),
        "infohash": infohash, "magnet": magnet,
    }


def _ann(info, mirror):
    m = info["manifest"]
    return {
        "pubkey": PUB, "sequence": 0, "manifest_sha256": info["digest"],
        "infohash": info["infohash"], "magnet": info["magnet"],
        "files": ["manifest.json"] + [f["path"] for f in m["files"]],
        "mirrors": [mirror], "size": sum(f["size"] for f in m["files"]),
    }


def _serve(directory):
    requested = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self):
            requested.append(self.path)
            return super().do_GET()

        def log_message(self, *args, **kwargs):
            pass

    handler = functools.partial(Handler, directory=str(directory))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", requested


def test_sharded_bundle_manifest_and_selective_verify(tmp_path):
    info = _build(tmp_path)
    m = info["manifest"]
    assert m["format"] == cp.CATALOG_FORMAT
    assert m["catalog"]["format_version"] == 2
    ids = {s["id"] for s in m["catalog"]["shards"]}
    assert ids == {"lang-es", "lang-en"}

    # selected shard verification passes even when the other shard is corrupt
    en_file = os.path.join(info["bundle"], "shards", "lang-en.sqlite")
    with open(en_file, "ab") as fh:
        fh.write(b"tamper")
    cp.verify_bundle(info["bundle"], info["digest"], PUB, None, wanted_shards=["es"])
    with pytest.raises(cp.ProtocolError, match="size mismatch"):
        cp.verify_bundle(info["bundle"], info["digest"], PUB, None, wanted_shards=None)


def test_http_selective_download_and_local_fts_search(tmp_path):
    info = _build(tmp_path)
    srv, base, requested = _serve(info["bundle"])
    try:
        ann = _ann(info, base + "/")
        dest = str(tmp_path / "selective")
        bundle = ct.download_http_bundle(ann, dest, timeout=10, wanted_shards=["es"])
        assert os.path.isfile(os.path.join(bundle, "shards", "lang-es.sqlite"))
        assert not os.path.exists(os.path.join(bundle, "shards", "lang-en.sqlite"))
        paths = "/".join(requested)
        assert "shards/lang-es.sqlite" in paths
        assert "shards/lang-en.sqlite" not in paths
        cp.verify_bundle(bundle, info["digest"], PUB, None, wanted_shards=["lang-es"])

        snap = ct.SnapshotCatalog(bundle, wanted_shards=["lang-es"])
        assert snap.info()["libros"] == 1
        assert snap.info()["shards"] == ["lang-es"]
        hits = snap.search("q=caballero")
        assert hits["total"] == 1 and hits["resultados"][0]["md5"] == MD5_ES
        assert snap.search("q=white")["total"] == 0
        assert snap.book(MD5_EN)["error"] == "no encontrado"
        detail = snap.book(MD5_ES)
        assert detail["detalles"]["stripped_description_best"] == "caballero andante"
        assert detail["torrents"] and detail["torrents"][0]["btih"] == BTIH
        assert snap.search("idioma=es&q=cervantes")["total"] == 1
    finally:
        srv.shutdown()


def test_local_plan_md5_only_does_not_materialize_snapshot(tmp_path):
    info = _build(tmp_path)
    snap = ct.SnapshotCatalog(info["bundle"])
    rows, refs = snap.rows_for_md5s([MD5_ES])
    assert [r["md5"] for r in rows] == [MD5_ES]
    assert refs[MD5_ES][0]["btih"] == BTIH

    def fail():
        raise AssertionError("full snapshot materialized")

    snap._ensure_memory = fail
    plan = ct.build_local_plan(
        {"incluir": [{"md5": [MD5_ES]}], "excluir": [], "siempre": []},
        contenedores=False, piezas=True, snap=snap)
    assert plan["resumen"]["archivos"] == 1
    assert [t["btih"] for t in plan["torrents"]] == [BTIH]


class _SelectiveMotor:
    """Simulates the two-phase libtorrent catalog download without network I/O."""

    def __init__(self, source_bundle):
        self.source_bundle = source_bundle
        self.handles = {}
        self.added = []
        self.jobs = {}
        self.complete = set()
        self.removed = []

    def agregar_catalogo(self, btih, magnet, carpeta, raiz=None, torrent_bytes=None, archivos=None):
        h = btih.lower()
        self.handles[h] = object()
        self.complete.discard(h)
        self.jobs[h] = (carpeta, raiz)
        self.added.append((h, archivos))
        dest = os.path.join(carpeta, raiz or "")
        os.makedirs(dest, exist_ok=True)
        for rel in archivos or []:
            src = os.path.join(self.source_bundle, rel)
            dst = os.path.join(dest, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(src, "rb") as fi, open(dst, "wb") as fo:
                fo.write(fi.read())
        if archivos is not None and (archivos == ["manifest.json"] or any(x.startswith("shards/") for x in archivos)):
            self.complete.add(h)
        return True

    def estado_catalogo(self, h):
        return {"complete": h in self.complete, "progress": 1 if h in self.complete else 0,
                "metadata": h in self.jobs, "peers": 1, "seeds": 1,
                "download_rate": 0, "upload_rate": 0, "path": ""}

    def quitar(self, h):
        self.removed.append(h)
        self.handles.pop(h, None)
        return None


def test_manager_selective_torrent_then_seed(tmp_path, monkeypatch):
    monkeypatch.setenv("UNBURNED_DATA", str(tmp_path / "data"))
    import unburned as app
    monkeypatch.setattr(app, "DATOS", str(tmp_path / "data"))
    info = _build(tmp_path)
    motor = _SelectiveMotor(info["bundle"])
    ann = _ann(info, "https://unused.invalid/")
    monkeypatch.setattr(ct, "discover", lambda *a, **k: ({PUB: ann}, []))
    cfg = {
        "catalogo_fuente": "nostr", "catalogo_pubs": [{"pubkey_hex": PUB, "label": "test"}],
        "catalogo_shards": ["es"], "catalogo_permitir_http": False,
        "catalogo_relays": [], "catalogo_conservar": 2,
        "catalogo_torrent_timeout": 2,
    }
    mgr = ct.CatalogManager(lambda: cfg, lambda create=True: motor,
                            datos=str(tmp_path / "data"), log_fn=lambda *a: None)
    result = mgr.refresh(force=True)
    assert result["ok"] is True and result["source"] == "torrent"
    # Phase 1 only manifest, phase 2 only required selected shard, no en shard.
    calls = [arch for _h, arch in motor.added]
    assert calls[0] == ["manifest.json"]
    assert "shards/lang-es.sqlite" in calls[1]
    assert "shards/lang-en.sqlite" not in calls[1]
    snap = ct.get_snapshot(str(tmp_path / "data"), cfg)
    assert snap.search("q=quijote")["total"] == 1
    assert snap.search("q=whale")["total"] == 0


def test_motor_catalog_completion_needs_file_on_disk_despite_shared_piece(tmp_path):
    """Regression: one small piece can cover several shards, making file_progress claim
    every shard is complete before libtorrent has materialized the selected file."""
    import motor_piezas as mp

    dest = tmp_path / "dest"
    root = "unburned-catalog-test-0"
    (dest / root / "shards").mkdir(parents=True)
    (dest / root / "manifest.json").write_bytes(b"1234")

    names = [root + "/manifest.json", root + "/shards/lang-en.sqlite",
             root + "/shards/lang-es.sqlite"]

    class Files:
        def num_files(self):
            return 3

        def file_path(self, i):
            return names[i]

        def file_size(self, i):
            return 4

        def file_offset(self, i):
            return i * 4

    class Info:
        def piece_length(self):
            return 262144

        def files(self):
            return Files()

    class Status:
        has_metadata = True
        progress = 0.0
        num_peers = 0
        num_seeds = 0
        download_rate = 0
        upload_rate = 0
        state = 4  # seeding
        is_seeding = False
        is_finished = False
        total_wanted = 8
        total_wanted_done = 0

        def __init__(self):
            self.pieces = [True]  # single piece covering all small files

    class Handle:
        def is_valid(self):
            return True

        def status(self, *args):
            return Status()

        def torrent_file(self):
            return Info()

        def file_progress(self, *args):
            return [4, 4, 4]  # piece granularity claims all files complete

    h = "aa" * 20
    motor = object.__new__(mp.Motor)
    motor.handles = {h: Handle()}
    motor.mapas = {}
    motor.trabajos = {h: {"carpeta": str(dest), "catalogo": True,
                           "catalogo_archivos": ["manifest.json", "shards/lang-es.sqlite"]}}

    st = motor.estado_catalogo(h)
    assert st["complete"] is False and st["progress"] < 1
    (dest / root / "shards" / "lang-es.sqlite").write_bytes(b"5678")
    st = motor.estado_catalogo(h)
    assert st["complete"] is True and st["progress"] == 1.0


def test_catalog_carries_cover_url_and_reads_old_shards(tmp_path):
    import sqlite3
    import tools.import_annas_archive as ia
    row = ia.normalize_metadata_row({
        "md5": MD5_ES, "title": "El Quijote", "author": "Miguel de Cervantes",
        "language": "Spanish", "extension": "epub", "size": 1234,
        "cover_url": "https://covers.openlibrary.org/b/id/123-M.jpg",
    })
    assert row["portada"] == "https://covers.openlibrary.org/b/id/123-M.jpg"

    rows = _rows()
    rows[0]["portada"] = row["portada"]
    bundle = tmp_path / cp.bundle_name(PUB, 0)
    bundle.mkdir(parents=True)
    ct.write_sharded_bundle(rows, _torrents(), str(bundle), PUB, 0, created_at=1790000000,
                            private_key=PRIV, mirrors=(), snapshot_date="2026-12-22")
    snap = ct.SnapshotCatalog(str(bundle), wanted_shards=["es"])
    assert snap.search("q=caballero")["resultados"][0]["portada"] == row["portada"]
    assert snap.book(MD5_ES)["portada"] == row["portada"]

    # A schema-1 shard without the portada column still loads with an empty cover.
    old = tmp_path / "old.sqlite"
    con = sqlite3.connect(str(old))
    con.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, md5 TEXT, tipo TEXT, anio TEXT, idiomas TEXT, "
                "extension TEXT, tamano INTEGER, titulo TEXT, autor TEXT, editorial TEXT, edicion TEXT, "
                "isbn13 TEXT, colecciones TEXT, torrents TEXT, aacids TEXT, descripcion TEXT)")
    con.execute("INSERT INTO books(md5, titulo) VALUES(?, ?)", (MD5_ES, "Viejo"))
    con.commit()
    con.close()
    con = ct._open_shard(str(old))
    try:
        old_row = ct._shard_row(con.execute("SELECT * FROM books").fetchone())
    finally:
        con.close()
    assert old_row["portada"] == ""
    assert old_row["titulo"] == "Viejo"
