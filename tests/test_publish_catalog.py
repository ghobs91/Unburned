# SPDX-License-Identifier: AGPL-3.0-or-later
import gzip
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import catalog_protocol as cp
import catalog_torrent as ct

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "publish_catalog.py"


def _make_export(tmp_path):
    d = tmp_path / "export"
    d.mkdir()
    header = "\t".join(ct.COLS)
    row = "\t".join(["abc123", "libro", "2020", "es", "pdf", "100", "Título", "Autor",
                     "Editorial", "1", "9780", "col", "/torrents/x", ""])
    (d / "catalog.tsv").write_text(header + "\n" + row + "\n", encoding="utf-8")
    (d / "torrents.json").write_text(json.dumps({"abc123": [{"btih": "aa" * 20, "magnet": "magnet:?xt=urn:btih:" + "aa" * 20}]}))
    return d


def _run(*args):
    return subprocess.run([sys.executable, str(TOOL), *map(str, args)], capture_output=True, text=True, cwd=ROOT)


def test_gen_key_and_dry_run(tmp_path):
    key = tmp_path / "sub" / "publisher.key"
    r = _run("--gen-key", "--key-file", key)
    assert r.returncode == 0, r.stderr
    assert oct(os.stat(key).st_mode & 0o777) == "0o600"
    out_lines = dict(line.split(": ", 1) for line in r.stdout.strip().splitlines() if ": " in line)
    pub = out_lines["pubkey"]
    assert pub == cp.pubkey_from_private(key.read_text().strip())
    assert out_lines["npub"] == cp.npub_encode(pub)

    export = _make_export(tmp_path)
    out_dir = tmp_path / "out"
    r2 = _run("--catalog", export, "--key-file", key, "--sequence", "0", "--output-dir", out_dir,
              "--mirror-url", "https://mirror.example/catalog/",
              "--tracker", "udp://tracker.example:6969/announce", "--dry-run", "--print-event")
    assert r2.returncode == 0, r2.stderr
    info = dict(line.split(": ", 1) for line in r2.stdout.splitlines() if ": " in line and not line.startswith("{"))
    bundle = out_dir / cp.bundle_name(pub, 0)
    assert bundle.is_dir() and (out_dir / (bundle.name + ".torrent")).is_file()
    manifest, raw, digest = cp.verify_bundle(str(bundle), info["manifest_sha256"], pub)
    assert manifest["sequence"] == 0
    assert manifest["prev_manifest_sha256"] is None
    assert manifest["catalog"]["books"] == 1 and manifest["catalog"]["torrents"] == 1
    assert len(info["infohash"]) == 40

    import libtorrent as lt
    ti = lt.torrent_info(str(out_dir / (bundle.name + ".torrent")))
    assert ti.info_hashes().has_v1() and not ti.info_hashes().has_v2()
    assert str(ti.info_hash()) == info["infohash"]
    assert any(w["url"] == "https://mirror.example/catalog/" for w in ti.web_seeds())

    # the event line is valid signed NIP-01 announcement matching the snapshot
    event_line = next(line for line in r2.stdout.splitlines() if line.startswith("{") and '"kind"' in line)
    event = json.loads(event_line)
    parsed = cp.parse_announcement_event(event)
    assert parsed["pubkey"] == pub and parsed["npub"] == cp.npub_encode(pub)
    assert parsed["sequence"] == 0
    assert parsed["manifest_sha256"] == digest and parsed["infohash"] == info["infohash"]
    assert parsed["files"] == ["manifest.json", "shards/lang-es.sqlite"]
    assert parsed["trackers"] == ["udp://tracker.example:6969/announce"]
    assert manifest["format"] == cp.CATALOG_FORMAT
    assert manifest["catalog"]["shards"][0]["id"] == "lang-es"

    # default sequence reads previous local snapshot + 1 and chains prev hash
    r3 = _run("--catalog", export, "--key-file", key, "--output-dir", out_dir, "--dry-run")
    assert r3.returncode == 0, r3.stderr
    b1 = out_dir / cp.bundle_name(pub, 1)
    m1, _raw1, _d1 = cp.verify_bundle(str(b1), None, pub, {"sequence": 0, "manifest_sha256": digest})
    assert m1["prev_manifest_sha256"] == digest
    # sequence 2 without a local snapshot 1 in output dir works from latest
    r4 = _run("--catalog", export, "--key-file", key, "--output-dir", out_dir, "--dry-run")
    assert r4.returncode == 0, r4.stderr
    assert (out_dir / cp.bundle_name(pub, 2)).is_dir()


def test_dry_run_does_not_contact_relays(tmp_path, monkeypatch):
    import tools.publish_catalog as pc
    key = tmp_path / "k"
    pc.cmd_gen_key(str(key))
    export = _make_export(tmp_path)
    called = []
    monkeypatch.setattr(pc.nd, "publish_event", lambda *a, **k: called.append(1) or [])
    rc = pc.main(["--catalog", str(export), "--key-file", str(key), "--sequence", "0",
                  "--output-dir", str(tmp_path / "out"), "--dry-run"])
    assert rc == 0 and not called


def test_snapshot_catalog_query_shim(tmp_path):
    key = "01" * 32
    pub = cp.pubkey_from_private(key)
    export = _make_export(tmp_path)
    sys.path.insert(0, str(ROOT))
    from tools.publish_catalog import _prepare_catalog
    data_files, summary = _prepare_catalog(str(export), str(tmp_path))
    bundle = tmp_path / cp.bundle_name(pub, 0)
    ct.write_bundle(data_files, str(bundle), pub, 0, created_at=1790000000,
                    private_key=key, catalog_summary=summary)
    snap = ct.SnapshotCatalog(str(bundle))
    res = snap.search("q=título")
    assert res["total"] == 1 and res["resultados"][0]["md5"] == "abc123"
    assert snap.book("abc123")["detalles"]["stripped_description_best"] == ""
    assert snap.info()["libros"] == 1


def test_publish_existing_bundle(tmp_path):
    key = tmp_path / "publisher.key"
    assert _run("--gen-key", "--key-file", key).returncode == 0
    export = _make_export(tmp_path)
    out_dir = tmp_path / "out"
    args = ["--catalog", export, "--key-file", key, "--sequence", "0", "--output-dir", out_dir,
            "--tracker", "udp://tracker.example:6969/announce"]
    assert _run(*args, "--dry-run").returncode == 0
    pub = cp.pubkey_from_private(key.read_text().strip())
    bundle = out_dir / cp.bundle_name(pub, 0)
    r = _run("--bundle", bundle, "--key-file", key, "--dry-run", "--print-event",
             "--tracker", "udp://tracker.example:6969/announce")
    assert r.returncode == 0, r.stderr
    event = json.loads(next(line for line in r.stdout.splitlines() if line.startswith("{") and '"kind"' in line))
    parsed = cp.parse_announcement_event(event)
    assert parsed["sequence"] == 0 and parsed["pubkey"] == pub
    assert parsed["trackers"] == ["udp://tracker.example:6969/announce"]
    # different hints would make a different torrent: refuse rather than mismatch event and file
    bad = _run("--bundle", bundle, "--key-file", key, "--dry-run",
               "--tracker", "udp://other.example:6969/announce")
    assert bad.returncode == 2 and "does not match" in bad.stderr


def test_default_publish_is_dht_first_without_trackers(tmp_path):
    key = tmp_path / "k"
    r = _run("--gen-key", "--key-file", key)
    assert r.returncode == 0, r.stderr
    export = _make_export(tmp_path)
    out_dir = tmp_path / "out"
    r2 = _run("--catalog", export, "--key-file", key, "--sequence", "0",
              "--output-dir", out_dir, "--dry-run", "--print-event")
    assert r2.returncode == 0, r2.stderr
    info = dict(line.split(": ", 1) for line in r2.stdout.splitlines()
                if ": " in line and not line.startswith("{"))
    assert "dht-first" in info["catalog_transport"]
    event = json.loads(next(line for line in r2.stdout.splitlines()
                            if line.startswith("{") and '"kind"' in line))
    parsed = cp.parse_announcement_event(event)
    assert parsed["trackers"] == []
    import libtorrent as lt
    torrents = list(out_dir.glob("*.torrent"))
    assert len(torrents) == 1
    ti = lt.torrent_info(str(torrents[0]))
    nodes = [(str(h), int(p)) for h, p in ti.nodes()]
    for host, port in ct.DEFAULT_DHT_NODES:
        assert (host, port) in nodes
