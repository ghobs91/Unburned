# SPDX-License-Identifier: AGPL-3.0-or-later
"""Multi-publisher merged catalog tests: trust priority, union of torrents, dedup."""
import gzip
import hashlib
import json
import shutil
from pathlib import Path

import catalog_protocol as cp
import catalog_torrent as ct


class FakeMotor:
    def __init__(self):
        self.handles = {}
        self.added = []

    def agregar_catalogo(self, btih, magnet, carpeta, raiz=None, torrent_bytes=None, archivos=None):
        h = str(btih).lower()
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


def _row(md5, title, author="Author", lang="en", btih="aa" * 20):
    return [
        md5, "libro", "2020", lang, "epub", "100", title, author, "Publisher", "1",
        "9780000000000", "", "/torrents/" + md5, "",
    ], {
        "url": "/torrents/" + md5,
        "btih": btih,
        "magnet": "magnet:?xt=urn:btih:" + btih,
        "bytes": 100,
    }


def _build_bundle(out_root, private_key, rows, seq=0, created_at=1790000000):
    pub = cp.pubkey_from_private(private_key)
    work = out_root.parent / f"work-{pub[:8]}-{seq}"
    work.mkdir(parents=True, exist_ok=True)
    header = "\t".join(ct.COLS)
    lines = [header] + ["\t".join(row) for row, _torrent in rows]
    tsv = work / "catalog.tsv.gz"
    tsv.write_bytes(gzip.compress(("\n".join(lines) + "\n").encode("utf-8"), mtime=0))
    torrents = {}
    for row, torrent in rows:
        torrents.setdefault(row[0], []).append(torrent)
    tjson = work / "torrents.json.gz"
    tjson.write_bytes(gzip.compress(json.dumps(torrents).encode("utf-8"), mtime=0))
    bundle = out_root / cp.bundle_name(pub, seq)
    manifest, raw, torrent, ih, magnet = ct.write_bundle(
        {ct.CATALOG_DATA_FILE: str(tsv), ct.CATALOG_TORRENTS_FILE: str(tjson)},
        str(bundle), pub, seq, created_at=created_at, private_key=private_key,
        catalog_summary={"books": len(rows), "torrents": len(torrents)},
    )
    return {
        "bundle": bundle, "name": cp.bundle_name(pub, seq), "manifest": manifest,
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "torrent": torrent, "infohash": ih, "magnet": magnet, "pub": pub,
        "files": ["manifest.json"] + [e["path"] for e in manifest["files"]],
    }


def _announcement(info):
    return {
        "event_id": "00" * 32, "pubkey": info["pub"], "created_at": 1790000000,
        "sequence": info["manifest"]["sequence"],
        "manifest_sha256": info["manifest_sha256"],
        "infohash": info["infohash"], "magnet": info["magnet"],
        "size": sum(e["size"] for e in info["manifest"]["files"]),
        "files": info["files"], "mirrors": [], "notes": "",
    }


def _place(data_root, info):
    dest_root = Path(ct.catalogs_root(str(data_root))) / info["pub"] / str(info["manifest"]["sequence"])
    dest_root.mkdir(parents=True, exist_ok=True)
    dest = dest_root / info["name"]
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(info["bundle"], dest)
    return dest


def test_federated_search_dedups_and_first_publisher_wins_metadata(tmp_path, monkeypatch):
    priv_a, priv_b = "03" * 32, "04" * 32
    pub_a, pub_b = cp.pubkey_from_private(priv_a), cp.pubkey_from_private(priv_b)
    md5_a, md5_dup, md5_b = "a" * 32, "c" * 32, "b" * 32
    rows_a = [_row(md5_a, "Alpha One", "Author A", "es", "11" * 20),
              _row(md5_dup, "Shared Alpha", "Author A", "es", "33" * 20)]
    rows_b = [_row(md5_dup, "Shared Alpha from B", "Author B", "en", "44" * 20),
              _row(md5_b, "Beta Two", "Author B", "en", "22" * 20)]
    a = _build_bundle(tmp_path / "out-a", priv_a, rows_a, created_at=1000)
    b = _build_bundle(tmp_path / "out-b", priv_b, rows_b, created_at=2000)
    data = tmp_path / "data"
    _place(data, a)
    _place(data, b)
    motor = FakeMotor()
    cfg = {
        "catalogo_fuente": "nostr", "catalogo_shards": [], "catalogo_relays": [],
        "catalogo_pubs": [{"pubkey_hex": pub_a, "label": "A"},
                          {"pubkey_hex": pub_b, "label": "B"}],
    }
    anns = {pub_a: _announcement(a), pub_b: _announcement(b)}
    monkeypatch.setattr(ct, "discover", lambda *args, **kwargs: (anns, []))
    mgr = ct.CatalogManager(lambda: cfg, lambda create=True: motor,
                            datos=str(data), log_fn=lambda *args: None)
    result = mgr.refresh(force=True)
    assert result["ok"] is True and result["publisher"] == pub_a
    assert result["active_publishers"] == [pub_a, pub_b]

    status = mgr.status()
    assert status["merged"] is True
    assert [p["publisher"] for p in status["active_publishers"]] == [pub_a, pub_b]
    assert "merged" in status["active"] or status["active"]["publisher"] == pub_a

    snap = ct.get_snapshot(str(data), cfg)
    assert isinstance(snap, ct.FederatedSnapshot)
    alpha = snap.search("q=alpha")
    assert alpha["merged"] is True and alpha["publishers"] == 2
    titles = {r["md5"]: r["titulo"] for r in alpha["resultados"]}
    assert titles == {md5_a: "Alpha One", md5_dup: "Shared Alpha"}
    assert alpha["total"] == 2
    beta = snap.search("q=beta")
    assert beta["total"] == 1 and beta["resultados"][0]["md5"] == md5_b
    detail = snap.book(md5_dup)
    assert detail["titulo"] == "Shared Alpha"
    btihs = {str(t.get("btih")) for t in detail["torrents"]}
    assert btihs == {"33" * 20, "44" * 20}

    # Removing the first publisher from trust promotes the second and drops its data.
    cfg["catalogo_pubs"] = [{"pubkey_hex": pub_b, "label": "B"}]
    result2 = mgr.refresh(force=True)
    assert result2["ok"] is True and result2["publisher"] == pub_b
    assert mgr.status()["active_publishers"][0]["publisher"] == pub_b
    snap2 = ct.get_snapshot(str(data), cfg)
    assert not isinstance(snap2, ct.FederatedSnapshot)
    assert snap2.search("q=alpha")["total"] == 1
    assert snap2.search("q=alpha")["resultados"][0]["titulo"] == "Shared Alpha from B"
    assert snap2.search("q=beta")["total"] == 1


def test_local_response_serves_merged_trusted_publishers(tmp_path):
    priv_a, priv_b = "05" * 32, "06" * 32
    pub_a, pub_b = cp.pubkey_from_private(priv_a), cp.pubkey_from_private(priv_b)
    a = _build_bundle(tmp_path / "out-a", priv_a,
                      [_row("d" * 32, "First", "A", "es", "55" * 20)], created_at=1000)
    b = _build_bundle(tmp_path / "out-b", priv_b,
                      [_row("e" * 32, "Second", "B", "en", "66" * 20)], created_at=1000)
    data = tmp_path / "data"
    _place(data, a)
    _place(data, b)
    reg = {
        "publishers": {
            pub_a: {"publisher": pub_a, "sequence": 0, "manifest_sha256": a["manifest_sha256"],
                    "infohash": a["infohash"], "magnet": a["magnet"],
                    "bundle": f"{pub_a}/0/{a['name']}", "source": "torrent"},
            pub_b: {"publisher": pub_b, "sequence": 0, "manifest_sha256": b["manifest_sha256"],
                    "infohash": b["infohash"], "magnet": b["magnet"],
                    "bundle": f"{pub_b}/0/{b['name']}", "source": "torrent"},
        },
        "actives": [pub_a, pub_b],
        "active": pub_a,
    }
    (Path(ct.catalogs_root(str(data))) / "state.json").parent.mkdir(parents=True, exist_ok=True)
    ct._write_json_atomic(ct.registry_path(str(data)), reg)
    cfg = {
        "catalogo_fuente": "nostr",
        "catalogo_pubs": [{"pubkey_hex": pub_a, "label": "A"},
                          {"pubkey_hex": pub_b, "label": "B"}],
        "catalogo_shards": [],
    }
    resp = ct.local_response("/api/search?q=", datos=str(data), cfg=cfg)
    assert resp is not ct.NO_LOCAL
    assert resp["total"] == 2
    assert resp["publishers"] == 2
    # Only one publisher trusted: only that publisher's rows are visible.
    cfg["catalogo_pubs"] = [{"pubkey_hex": pub_b, "label": "B"}]
    resp2 = ct.local_response("/api/search?q=", datos=str(data), cfg=cfg)
    assert resp2["total"] == 1 and resp2["resultados"][0]["titulo"] == "Second"
