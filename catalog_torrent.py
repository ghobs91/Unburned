# SPDX-License-Identifier: AGPL-3.0-or-later
"""Signed catalog snapshots distributed as torrents + local query shim.

Layer 1 of decentralized discovery: a snapshot is a directory containing
manifest.json plus data files, wrapped in a v1-only BitTorrent torrent with
optional BEP 19 web seeds (HTTP mirrors) and announced over Nostr (Layer 3).
The existing HTTP catalog server remains the fallback.
"""
import csv
import gzip
import hashlib
import io
import json
import os
import random
import re
import shutil
import socket
import sqlite3
import struct
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

import catalog_protocol as cp
from catalog_protocol import ProtocolError
from nostr_discovery import DEFAULT_RELAYS, discover, discover_publishers as discover_catalog_publishers, discover_relay_lists, normalize_relay

CATALOG_DATA_FILE = "catalog.tsv.gz"
CATALOG_TORRENTS_FILE = "torrents.json.gz"
TORRENT_PIECE_SIZE = 262144
NO_LOCAL = object()
COLS = ["md5", "tipo", "anio", "idiomas", "extension", "tamano", "titulo", "autor", "editorial",
        "edicion", "isbn13", "colecciones", "torrents", "aacids", "portada"]

_CFG_ALIASES = {
    "servidor": "server", "carpeta": "folder", "piezas": "pieces",
    "carpeta_piezas": "pieces_folder", "catalogo_fuente": "catalog_source",
    "catalogo_shards": "catalog_shards", "catalogo_pubs": "catalog_publishers",
    "catalogo_relays": "catalog_relays", "catalogo_refresco_h": "catalog_refresh_hours",
    "catalogo_conservar": "catalog_keep", "catalogo_nostr_timeout": "catalog_nostr_timeout",
    "catalogo_torrent_timeout": "catalog_torrent_timeout", "catalogo_http_timeout": "catalog_http_timeout",
    "catalogo_bootstrap": "catalog_bootstrap", "catalogo_nip65": "catalog_nip65",
    "catalogo_trackers": "catalog_trackers", "catalogo_dht_nodes": "catalog_dht_nodes",
    "comunidad_fuente": "community_source", "comunidad_relays": "community_relays",
    "comunidad_nip65": "community_nip65", "comunidad_sync_min": "community_sync_minutes",
}


def cfg_get(cfg, key, default=None):
    """Read an English config key, accepting legacy Spanish aliases."""
    if not isinstance(cfg, dict):
        return default
    if key in cfg and cfg[key] is not None:
        return cfg[key]
    for legacy, english in _CFG_ALIASES.items():
        if english == key and legacy in cfg and cfg[legacy] is not None:
            return cfg[legacy]
    return default


def _datos_root():
    import unburned as app
    return app.DATOS


def catalogs_root(datos=None):
    return os.path.join(datos or _datos_root(), "catalogs")


def registry_path(datos=None):
    return os.path.join(catalogs_root(datos), "state.json")


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _write_json_atomic(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def normalize_publisher(item):
    """Accepts dict {pubkey_hex|npub, label}, hex string, or npub string."""
    if isinstance(item, dict):
        raw = item.get("pubkey_hex") or item.get("npub") or item.get("pubkey") or ""
        label = item.get("label") or ""
    else:
        raw, label = str(item), ""
    hexkey = cp.parse_pubkey(raw)
    return {"pubkey_hex": hexkey, "npub": cp.npub_encode(hexkey), "label": label or cp.npub_encode(hexkey)[:20] + "…"}


def _as_list(raw):
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                return parsed if isinstance(parsed, list) else []
            except ValueError:
                pass
        return [x for x in re.split(r"[\n,]+", text) if x.strip()]
    if isinstance(raw, (list, tuple, set)):
        return list(raw)
    return [raw]


def load_trusted_publishers(cfg, datos=None):
    """Ordered trust list from config/env plus data/trusted_publishers.json.

    The file is merged even when config/env has entries, so a locally bootstrapped
    snapshot's publisher can be trusted persistently without editing the config.
    """
    datos = datos or _datos_root()
    raw = []
    raw.extend(_as_list(cfg_get(cfg, "catalog_publishers")))
    env = os.environ.get("UNBURNED_TRUSTED_PUBLISHERS", "").strip()
    if env:
        raw.extend(_as_list(env.replace(" ", ",")))
    fp = os.path.join(datos, "trusted_publishers.json")
    if os.path.isfile(fp):
        raw.extend(_as_list(_load_json(fp, [])))
    out, seen = [], set()
    for item in raw:
        try:
            # allow "label=npub" / "label=hex" in env/file strings
            if isinstance(item, str) and "=" in item and not item.startswith("npub"):
                label, item = item.split("=", 1)
                if label:
                    item = {"pubkey_hex": item, "label": label}
            pub = normalize_publisher(item)
        except ProtocolError:
            continue
        if pub["pubkey_hex"] in seen:
            continue
        seen.add(pub["pubkey_hex"])
        out.append(pub)
    return out


def trust_publisher_file(datos, pub):
    """Persist a locally verified publisher in data/trusted_publishers.json."""
    fp = os.path.join(datos or _datos_root(), "trusted_publishers.json")
    current = _as_list(_load_json(fp, []))
    try:
        normalized = normalize_publisher(pub)
    except ProtocolError:
        return False
    found = False
    for item in current:
        try:
            existing = normalize_publisher(item)
        except ProtocolError:
            continue
        if existing["pubkey_hex"] == normalized["pubkey_hex"]:
            found = True
            # Preserve a user-provided label; fill it in when it was previously empty.
            if normalized["label"] and not existing.get("label"):
                item["label"] = normalized["label"]
            break
    if not found:
        current.append({"pubkey_hex": normalized["pubkey_hex"], "label": normalized["label"]})
    else:
        _write_json_atomic(fp, current)
        return True
    _write_json_atomic(fp, current)
    return True


def untrust_publisher_file(datos, pub):
    """Remove a publisher from the local trusted_publishers.json file."""
    fp = os.path.join(datos or _datos_root(), "trusted_publishers.json")
    if not os.path.isfile(fp):
        return False
    try:
        pk = normalize_publisher(pub)["pubkey_hex"]
    except ProtocolError:
        return False
    current = _as_list(_load_json(fp, []))
    kept = []
    removed = False
    for item in current:
        try:
            if normalize_publisher(item)["pubkey_hex"] == pk:
                removed = True
                continue
        except ProtocolError:
            continue
        kept.append(item)
    if removed:
        _write_json_atomic(fp, kept)
    return removed


def configured_relays(cfg):
    raw = cfg_get(cfg, "catalog_relays")
    if isinstance(raw, str):
        raw = [x for x in raw.replace("\n", ",").split(",") if x.strip()]
    if not raw:
        raw = DEFAULT_RELAYS
    return [normalize_relay(x) for x in (raw or []) if x]


# Public DHT bootstrap routers used when publishing/seeding a catalog torrent.
# Trackers stay empty by default: discovery is DHT-first, trackers are optional hints.
DEFAULT_DHT_NODES = (
    ("router.bittorrent.com", 6881),
    ("router.utorrent.com", 6881),
    ("dht.transmissionbt.com", 6881),
    ("dht.libtorrent.org", 25401),
)


def configured_trackers(cfg):
    raw = cfg_get(cfg, "catalog_trackers") or []
    if isinstance(raw, str):
        raw = [x.strip() for x in raw.replace("\n", ",").split(",") if x.strip()]
    out = []
    for item in raw or []:
        value = str(item or "").strip()
        if value and value not in out:
            out.append(value)
    return out


def configured_dht_nodes(cfg):
    raw = cfg_get(cfg, "catalog_dht_nodes") or []
    if isinstance(raw, str):
        raw = [x.strip() for x in raw.replace("\n", ",").split(",") if x.strip()]
    out = []
    for item in raw or []:
        node = None
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            try:
                node = (str(item[0]).strip(), int(item[1]))
            except (TypeError, ValueError):
                node = None
        elif isinstance(item, str):
            host, sep, port = item.strip().rpartition(":")
            if sep and host:
                try:
                    node = (host.strip("[]"), int(port))
                except ValueError:
                    node = None
        if node and node[1] > 0 and node not in out:
            out.append(node)
    return out or list(DEFAULT_DHT_NODES)


def bootstrap_sources(cfg, datos=None):
    """Local bundle/directory sources for startup bootstrap (tier 0)."""
    raw = cfg_get(cfg, "catalog_bootstrap")
    items = _as_list(raw)
    env = os.environ.get("UNBURNED_CATALOG_BOOTSTRAP", "").strip()
    if env:
        items.extend(_as_list(env))
    out = []
    for item in items:
        value = os.path.expanduser(str(item or "").strip())
        if value and value not in out:
            out.append(value)
    default = os.path.join(catalogs_root(datos), "bootstrap")
    if os.path.isdir(default) and default not in out:
        out.append(default)
    return out


def configured_bool(cfg, key, default=True):
    value = cfg_get(cfg, key)
    if value is None or value == "":
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() not in ("0", "false", "no", "off", "")


def _safe_rel(path, root):
    full = os.path.abspath(os.path.join(root, *path.split("/")))
    base = os.path.abspath(root)
    if full != base and not full.startswith(base + os.sep):
        raise ProtocolError("path escapes bundle")
    return full


def build_catalog_torrent(bundle_dir, mirrors=(), trackers=None, dht_nodes=None):
    """Build the deterministic v1-only torrent for a snapshot bundle.

    Returns (torrent_bytes, infohash_hex, magnet_uri). Piece size is fixed so the
    client can reconstruct the exact same infohash from a verified HTTP bundle
    and seed it even when no peer ever sent metadata. Trackers and DHT bootstrap
    nodes are optional hints; they do not affect the v1 info hash.
    """
    import libtorrent as lt
    manifest_path = os.path.join(bundle_dir, "manifest.json")
    with open(manifest_path, "rb") as fh:
        manifest = json.loads(fh.read().decode("utf-8"))
    cp.validate_manifest_fields(manifest)
    name = os.path.basename(os.path.normpath(bundle_dir))
    fs = lt.file_storage()
    entries = [{"path": "manifest.json", "size": os.path.getsize(manifest_path)}] + list(manifest["files"])
    for entry in entries:
        full = _safe_rel(entry["path"], bundle_dir)
        if not os.path.isfile(full):
            raise ProtocolError(f"missing bundle file: {entry['path']}")
        fs.add_file(name + "/" + entry["path"], os.path.getsize(full))
    ct = lt.create_torrent(fs, TORRENT_PIECE_SIZE, lt.create_torrent.v1_only)
    ct.set_priv(False)
    try:
        ct.set_creation_date(int(manifest.get("created_at") or 0))
        ct.set_creator("The Unburned catalog")
    except Exception:  # noqa: BLE001 - older libtorrent bindings may not expose setters
        pass
    clean_mirrors = []
    for mirror in mirrors or ():
        m = (mirror or "").strip()
        if not m:
            continue
        clean_mirrors.append(m)
        # Mirror URLs point at the snapshot directory. BEP 19 base URLs are the
        # parent when libtorrent appends the torrent root name.
        base = m.rstrip("/") + "/"
        if base.rstrip("/").endswith("/" + name):
            base = base.rstrip("/")[: -len(name)]
        ct.add_url_seed(base)
    clean_trackers = []
    for tracker in trackers or ():
        t = str(tracker or "").strip()
        if not t or t in clean_trackers:
            continue
        clean_trackers.append(t)
        try:
            ct.add_tracker(t)
        except Exception:  # noqa: BLE001 - ignore malformed/unsupported tracker hints
            pass
    if dht_nodes is None:
        dht_nodes = DEFAULT_DHT_NODES
    for node in dht_nodes or ():
        try:
            if isinstance(node, (list, tuple)) and len(node) >= 2:
                ct.add_node(str(node[0]), int(node[1]))
            elif isinstance(node, str) and ":" in node:
                host, _, port = node.rpartition(":")
                ct.add_node(host.strip("[]"), int(port))
        except Exception:  # noqa: BLE001
            pass
    lt.set_piece_hashes(ct, os.path.dirname(os.path.normpath(bundle_dir)))
    raw = ct.generate()
    if isinstance(raw, dict):
        raw = lt.bencode(raw)
    ti = lt.torrent_info(raw)
    ih = str(ti.info_hash())
    magnet = f"magnet:?xt=urn:btih:{ih}&dn={name}"
    for tracker in clean_trackers:
        magnet += "&tr=" + urllib.parse.quote(tracker, safe="")
    for mirror in clean_mirrors:
        magnet += "&ws=" + urllib.parse.quote(mirror, safe="")
    return raw, ih, magnet


SHARD_SCHEMA_VERSION = 2
SHARD_COLUMNS = list(COLS) + ["descripcion"]
_LANG_ALIASES = {
    "español": "es", "espanol": "es", "spanish": "es", "es": "es",
    "inglés": "en", "ingles": "en", "english": "en", "en": "en",
    "francés": "fr", "frances": "fr", "french": "fr", "fr": "fr",
    "alemán": "de", "aleman": "de", "german": "de", "de": "de",
    "portugués": "pt", "portugues": "pt", "portuguese": "pt", "pt": "pt",
    "italiano": "it", "italian": "it", "it": "it",
    "ruso": "ru", "russian": "ru", "ru": "ru",
    "chino": "zh", "chinese": "zh", "zh": "zh",
    "japonés": "ja", "japones": "ja", "japanese": "ja", "ja": "ja",
}


def _slug(value):
    value = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")
    return value or "other"


def _language_tokens(raw):
    out = []
    for part in re.split(r"[,;/|]+|[ \t]+", str(raw or "")):
        tok = part.strip().lower()
        if not tok:
            continue
        tok = _LANG_ALIASES.get(tok, tok)
        tok = _slug(tok)
        if tok and tok not in out:
            out.append(tok)
    return out


def _collection_tokens(raw):
    out = []
    for part in re.split(r"[,;|]+", str(raw or "")):
        tok = part.strip().lower()
        if tok and tok not in out:
            out.append(tok)
    return out


def _normalize_shard_row(row):
    out = {c: row.get(c, "") if row.get(c) is not None else "" for c in COLS}
    out["md5"] = str(out.get("md5") or "").lower()
    if not out["md5"]:
        return None
    try:
        out["tamano"] = int(float(out.get("tamano") or 0))
    except (TypeError, ValueError):
        out["tamano"] = 0
    out["descripcion"] = str(row.get("descripcion") or "")
    for c in COLS:
        if c != "tamano":
            out[c] = str(out.get(c) or "")
    return out


class ShardWriter:
    """Incremental writer for one self-contained SQLite/FTS5 catalog shard."""

    def __init__(self, path):
        os.makedirs(os.path.dirname(str(path)) or ".", exist_ok=True)
        if os.path.exists(path):
            os.remove(path)
        self.path = str(path)
        self.db = sqlite3.connect(self.path)
        self.db.execute("PRAGMA page_size=4096")
        self.db.execute("PRAGMA journal_mode=OFF")
        self.db.execute("PRAGMA synchronous=OFF")
        self.db.executescript("""
            CREATE TABLE shard_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE books (
                id INTEGER PRIMARY KEY,
                md5 TEXT NOT NULL UNIQUE,
                tipo TEXT NOT NULL DEFAULT '',
                anio TEXT NOT NULL DEFAULT '',
                idiomas TEXT NOT NULL DEFAULT '',
                extension TEXT NOT NULL DEFAULT '',
                tamano INTEGER NOT NULL DEFAULT 0,
                titulo TEXT NOT NULL DEFAULT '',
                autor TEXT NOT NULL DEFAULT '',
                editorial TEXT NOT NULL DEFAULT '',
                edicion TEXT NOT NULL DEFAULT '',
                isbn13 TEXT NOT NULL DEFAULT '',
                colecciones TEXT NOT NULL DEFAULT '',
                torrents TEXT NOT NULL DEFAULT '',
                aacids TEXT NOT NULL DEFAULT '',
                portada TEXT NOT NULL DEFAULT '',
                descripcion TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE torrent_refs (
                md5 TEXT NOT NULL,
                entry TEXT NOT NULL,
                PRIMARY KEY (md5, entry)
            );
            CREATE INDEX idx_torrent_refs_md5 ON torrent_refs(md5);
        """)
        self.fts = True
        try:
            self.db.execute("""CREATE VIRTUAL TABLE books_fts USING fts5(
                md5, titulo, autor, editorial, isbn13, colecciones, descripcion,
                tokenize='unicode61 remove_diacritics 2')""")
        except sqlite3.OperationalError:
            self.fts = False
        self.db.executemany("INSERT INTO shard_meta(key, value) VALUES(?, ?)",
                            [("format", "unburned-shard/1"), ("fts5", "1" if self.fts else "0"),
                             ("schema_version", str(SHARD_SCHEMA_VERSION))])
        self._cols = ("md5", "tipo", "anio", "idiomas", "extension", "tamano", "titulo", "autor",
                      "editorial", "edicion", "isbn13", "colecciones", "torrents", "aacids", "portada", "descripcion")
        self._insert = f"INSERT INTO books({','.join(self._cols)}) VALUES({','.join('?' for _ in self._cols)})"
        self.closed = False

    def add(self, row, entries=()):
        if self.closed:
            raise RuntimeError("shard writer is closed")
        cur = self.db.execute(self._insert, [row.get(c, "") for c in self._cols])
        if self.fts:
            self.db.execute("""INSERT INTO books_fts(rowid, md5, titulo, autor, editorial, isbn13,
                              colecciones, descripcion) VALUES(?,?,?,?,?,?,?,?)""",
                            (cur.lastrowid, row.get("md5", ""), row.get("titulo", ""),
                             row.get("autor", ""), row.get("editorial", ""), row.get("isbn13", ""),
                             row.get("colecciones", ""), row.get("descripcion", "")))
        seen = set()
        for entry in entries or ():
            ej = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if ej in seen:
                continue
            seen.add(ej)
            self.db.execute("INSERT OR IGNORE INTO torrent_refs(md5, entry) VALUES(?, ?)", (row["md5"], ej))

    def close(self, commit=True):
        if self.closed:
            return
        try:
            if commit:
                self.db.commit()
        finally:
            self.db.close()
            self.closed = True

    def abort(self):
        if self.closed:
            return
        try:
            self.db.close()
        finally:
            self.closed = True


def _write_shard_db(path, rows, entries_for_row):
    """Build one deterministic SQLite FTS5 shard. rows are normalized dicts sorted by md5."""
    writer = ShardWriter(path)
    try:
        for row in sorted(rows, key=lambda r: r["md5"]):
            writer.add(row, entries_for_row(row))
        writer.close()
    except Exception:
        writer.abort()
        raise

def write_sharded_bundle(rows, torrents_raw, out_dir, publisher, sequence, created_at=None,
                         prev_manifest_sha256=None, private_key=None, mirrors=(),
                         shard_by="language", snapshot_date=None, trackers=None, dht_nodes=None):
    """Build a v2 snapshot with self-contained SQLite/FTS5 shards, manifest, torrent.

    Each row belongs to one shard by primary language. Torrent references needed by
    rows are embedded in the same shard, so downloading one shard is sufficient for
    local search and sparse-plan generation over that shard.
    """
    from datetime import datetime, timezone
    normalized = []
    seen_md5 = set()
    for row in rows or []:
        n = _normalize_shard_row(row)
        if n and n["md5"] not in seen_md5:
            seen_md5.add(n["md5"])
            normalized.append(n)
    if not normalized:
        raise ProtocolError("no valid catalog rows to shard")
    index = _torrent_index(torrents_raw)
    groups = {}
    for row in normalized:
        langs = _language_tokens(row.get("idiomas"))
        if shard_by == "collection":
            cols = _collection_tokens(row.get("colecciones"))
            key = cols[0] if cols else "other"
            sid = "col-" + _slug(key)
        else:
            key = langs[0] if langs else "other"
            sid = "lang-" + _slug(key)
        groups.setdefault(sid, {"rows": [], "languages": set(), "collections": set()})["rows"].append(row)
        groups[sid]["languages"].update(langs)
        groups[sid]["collections"].update(_collection_tokens(row.get("colecciones")))

    work = tempfile.mkdtemp(prefix="unburned-shards-")
    try:
        data_files = {}
        shard_meta = []
        for sid in sorted(groups):
            g = groups[sid]
            rel = f"shards/{sid}.sqlite"
            path = os.path.join(work, sid + ".sqlite")

            def entries_for_row(row):
                md5 = row["md5"]
                out, seen = [], set()
                for key in (md5, "/torrents/" + md5):
                    for entry in index.get(key, []):
                        marker = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                        if marker not in seen:
                            seen.add(marker)
                            out.append(entry)
                return out

            _write_shard_db(path, g["rows"], entries_for_row)
            data_files[rel] = path
            shard_meta.append({
                "id": sid, "path": rel, "books": len(g["rows"]),
                "bytes": os.path.getsize(path),
                "languages": sorted(g["languages"]), "collections": sorted(g["collections"]),
            })
        if snapshot_date is None:
            snapshot_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        summary = {
            "format_version": 2,
            "books": len(normalized),
            "torrents": _count_torrent_entries(torrents_raw),
            "snapshot_date": snapshot_date,
            "shards": shard_meta,
        }
        return write_bundle(data_files, out_dir, publisher, sequence, created_at=created_at,
                            prev_manifest_sha256=prev_manifest_sha256, catalog_summary=summary,
                            private_key=private_key, mirrors=mirrors,
                            trackers=trackers, dht_nodes=dht_nodes)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _count_torrent_entries(raw):
    if isinstance(raw, (dict, list)):
        return len(raw)
    return 0


def write_bundle(data_files, out_dir, publisher, sequence, created_at=None, prev_manifest_sha256=None,
                 catalog_summary=None, private_key=None, mirrors=(), trackers=None, dht_nodes=None):
    """Create a snapshot directory, manifest, signed manifest and torrent. Used by tools/publish_catalog.py."""
    created_at = int(created_at if created_at is not None else time.time())
    os.makedirs(out_dir, exist_ok=True)
    file_entries = []
    for rel in sorted(data_files):
        src = data_files[rel]
        dst = _safe_rel(rel, out_dir)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.exists(dst):
            os.remove(dst)
        try:
            os.link(src, dst)
        except OSError:
            shutil.copyfile(src, dst)
        h = hashlib.sha256()
        with open(dst, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        file_entries.append({"path": rel.replace(os.sep, "/"), "size": os.path.getsize(dst), "sha256": h.hexdigest()})
    manifest = {
        "format": cp.CATALOG_FORMAT,
        "publisher": publisher.lower(),
        "sequence": int(sequence),
        "created_at": created_at,
        "prev_manifest_sha256": prev_manifest_sha256,
        "files": file_entries,
        "catalog": catalog_summary or {},
    }
    if private_key is None:
        raise ProtocolError("publisher private key required")
    manifest = cp.sign_manifest(manifest, private_key)
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    with open(os.path.join(out_dir, "manifest.json"), "wb") as fh:
        fh.write(manifest_bytes)
    raw, infohash, magnet = build_catalog_torrent(out_dir, mirrors, trackers=trackers, dht_nodes=dht_nodes)
    return manifest, manifest_bytes, raw, infohash, magnet


def download_http_bundle(announcement, dest_root, timeout=90, wanted_shards=None):
    """Fetch and verify a snapshot from announcement mirrors. Returns bundle_dir.

    For sharded v2 manifests only the selected shards (plus shared files and
    manifest.json) are fetched when wanted_shards is set.
    """
    name = cp.bundle_name(announcement["pubkey"], announcement["sequence"])
    bundle_dir = os.path.join(dest_root, name)
    last_err = "no mirrors"
    for mirror in announcement.get("mirrors") or []:
        base = (mirror or "").strip().rstrip("/") + "/"
        if not base:
            continue
        tmp = dest_root + ".http.tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        try:
            mraw = _http_get(base + "manifest.json", timeout)
            if cp.sha256_hex(mraw) != announcement["manifest_sha256"].lower():
                raise ProtocolError("manifest sha256 does not match announcement")
            with open(os.path.join(tmp, "manifest.json"), "wb") as fh:
                fh.write(mraw)
            manifest = json.loads(mraw.decode("utf-8"))
            cp.verify_manifest(manifest)
            if manifest["publisher"] != announcement["pubkey"]:
                raise ProtocolError("manifest publisher is not trusted")
            expected = {e["path"]: e for e in manifest["files"]}
            files = cp.bundle_required_paths(manifest, wanted_shards)
            for path in files:
                if path == "manifest.json":
                    continue
                if path not in expected:
                    raise ProtocolError(f"mirror file not in manifest: {path}")
                data = _http_get(base + path, timeout)
                full = _safe_rel(path, tmp)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "wb") as fh:
                    fh.write(data)
            # verify hashes before moving into place
            for path in files:
                if path == "manifest.json":
                    continue
                entry = expected[path]
                full = _safe_rel(entry["path"], tmp)
                if not os.path.isfile(full):
                    raise ProtocolError(f"mirror missing {entry['path']}")
                if os.path.getsize(full) != entry["size"] or _sha256_file(full) != entry["sha256"]:
                    raise ProtocolError(f"mirror hash mismatch: {entry['path']}")
            shutil.rmtree(bundle_dir, ignore_errors=True)
            os.makedirs(os.path.dirname(bundle_dir), exist_ok=True)
            os.replace(tmp, bundle_dir)
            return bundle_dir
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            shutil.rmtree(tmp, ignore_errors=True)
    raise RuntimeError(f"HTTP mirror download failed: {last_err}")


def _http_get(url, timeout=90):
    req = urllib.request.Request(url, headers={"User-Agent": "Unburned catalog fetch"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _open_shard(path):
    uri = "file:" + urllib.parse.quote(os.path.abspath(path), safe="/") + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    return con


def _like_pattern(value):
    value = str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + value + "%"


def _shard_row(row):
    """Convert a sqlite row to a dict, tolerating older shards missing newer columns."""
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    return {c: (row[c] if c in keys else "") for c in SHARD_COLUMNS}


class SnapshotCatalog:
    """Query shim over an activated snapshot.

    Legacy v1 snapshots are loaded from catalog.tsv(.gz) as before. Sharded v2
    snapshots query SQLite FTS5 shards directly; only selected shards are opened
    and the full row set is materialized lazily for the planner/back-compat.
    """

    def __init__(self, bundle_dir, wanted_shards=None):
        self.bundle_dir = bundle_dir
        self.manifest = _load_json(os.path.join(bundle_dir, "manifest.json"), {})
        self._wanted_shards = wanted_shards
        self._rows = None
        self._by_md5 = None
        self._torrents = None
        self._fts_cache = {}
        self._md5_shard = {}
        self._book_count = None
        shards = ((self.manifest.get("catalog") or {}).get("shards") or [])
        self._shards = cp.shard_selection(self.manifest, wanted_shards) if shards else []
        self._shard_paths = []
        for shard in self._shards:
            full = _safe_rel(shard["path"], bundle_dir)
            if not os.path.isfile(full):
                raise ProtocolError(f"missing shard file: {shard['path']}")
            self._shard_paths.append((shard, full))
        if not shards:
            self._load_legacy()

    # ---------------------------------------------------------------- memory view
    @property
    def rows(self):
        self._ensure_memory()
        return self._rows

    @property
    def by_md5(self):
        self._ensure_memory()
        return self._by_md5

    @property
    def torrents(self):
        self._ensure_memory()
        return self._torrents

    def _load_legacy(self):
        rows, by_md5, torrents = [], {}, {}
        path = os.path.join(self.bundle_dir, CATALOG_DATA_FILE)
        if not os.path.isfile(path):
            path_plain = os.path.join(self.bundle_dir, "catalog.tsv")
            path = path_plain if os.path.isfile(path_plain) else path
        if os.path.isfile(path):
            opener = gzip.open if path.endswith(".gz") else open
            with opener(path, "rt", encoding="utf-8", errors="replace", newline="") as fh:
                reader = csv.reader(fh, delimiter="\t")
                try:
                    header = next(reader)
                except StopIteration:
                    header = None
                names = None
                if header:
                    if header[0] in COLS:
                        names = header
                    else:
                        names = COLS
                        if header:
                            self._add_legacy_row(rows, by_md5, dict(zip(names, header)))
                if names:
                    for row in reader:
                        if row:
                            self._add_legacy_row(rows, by_md5, dict(zip(names, row)))
        tp = os.path.join(self.bundle_dir, CATALOG_TORRENTS_FILE)
        if not os.path.isfile(tp):
            tp2 = os.path.join(self.bundle_dir, "torrents.json")
            tp = tp2 if os.path.isfile(tp2) else tp
        if os.path.isfile(tp):
            try:
                opener = gzip.open if tp.endswith(".gz") else open
                with opener(tp, "rt", encoding="utf-8") as fh:
                    torrents = json.load(fh)
            except Exception:  # noqa: BLE001
                torrents = {}
        self._rows, self._by_md5, self._torrents = rows, by_md5, torrents

    @staticmethod
    def _add_legacy_row(rows, by_md5, row):
        row = {c: row.get(c, "") for c in COLS}
        row["md5"] = (row.get("md5") or "").lower()
        if not row["md5"]:
            return
        try:
            row["tamano"] = int(float(row.get("tamano") or 0))
        except ValueError:
            row["tamano"] = 0
        rows.append(row)
        by_md5[row["md5"]] = row

    def _connect_shard(self, path):
        con = _open_shard(path)
        import unburned_nucleo as fa
        con.create_function("unorm", 1, lambda s: fa.norm("" if s is None else str(s)))
        con.create_function("gtext", 6, lambda *xs: fa.norm(" ".join("" if x is None else str(x) for x in xs)))
        return con

    def iter_torrent_rows(self, where="", params=(), sample=None, sample_seed="", limit=None, shards=None, deadline=None):
        """Yield (row, raw_entry_json_or_obj, token) joined with torrents without loading the snapshot."""
        if not self._shard_paths:
            self._ensure_memory()
            index = _torrent_index(self._torrents or {})
            for row in self._rows or []:
                tokens = _split_tokens(row.get("torrents")) + _split_tokens(row.get("aacids"))
                md5 = row.get("md5") or ""
                keys = [md5, "/torrents/" + md5] + tokens + [t.rstrip("/").rsplit("/", 1)[-1] for t in tokens]
                for key in keys:
                    for raw in index.get(str(key).lower()) or []:
                        yield row, raw, key
            return
        for shard, path in (shards if shards is not None else self._shard_paths):
            if deadline is not None and time.time() > deadline:
                break
            con = self._connect_shard(path)
            try:
                base = "SELECT b.*, t.entry AS _entry FROM books b JOIN torrent_refs t ON t.md5 = b.md5"
                if sample:
                    mx = con.execute("SELECT MAX(id) FROM books").fetchone()[0]
                    if not mx:
                        continue
                    seed = f"{sample_seed}:{shard.get('id')}".encode()
                    start = int(hashlib.sha1(seed).hexdigest()[:8], 16) % int(mx)
                    if where:
                        q = base + " WHERE b.id >= ? AND (" + where + ") ORDER BY b.id LIMIT ?"
                        rows = list(con.execute(q, (start,) + tuple(params) + (int(sample),)))
                        if not rows and start:
                            rows = list(con.execute(base + " WHERE (" + where + ") ORDER BY b.id LIMIT ?", tuple(params) + (int(sample),)))
                    else:
                        q = base + " WHERE b.id >= ? ORDER BY b.id LIMIT ?"
                        rows = list(con.execute(q, (start, int(sample))))
                        if not rows and start:
                            rows = list(con.execute(base + " ORDER BY b.id LIMIT ?", (int(sample),)))
                else:
                    q = base + ((" WHERE " + where) if where else "")
                    args = tuple(params)
                    if limit:
                        q += " LIMIT ?"
                        args = args + (int(limit),)
                    rows = con.execute(q, args)
                for r in rows:
                    if deadline is not None and time.time() > deadline:
                        break
                    d = _shard_row(r)
                    try:
                        d["tamano"] = int(d.get("tamano") or 0)
                    except (TypeError, ValueError):
                        d["tamano"] = 0
                    yield d, r["_entry"], None
            finally:
                con.close()

    def _ensure_memory(self):
        if self._rows is not None:
            return
        rows, by_md5, torrents = [], {}, {}
        for _shard, path in self._shard_paths:
            con = _open_shard(path)
            try:
                for r in con.execute("SELECT * FROM books ORDER BY id"):
                    d = _shard_row(r)
                    try:
                        d["tamano"] = int(d.get("tamano") or 0)
                    except (TypeError, ValueError):
                        d["tamano"] = 0
                    rows.append(d)
                    by_md5[d["md5"]] = d
                for r in con.execute("SELECT md5, entry FROM torrent_refs ORDER BY md5, entry"):
                    try:
                        entry = json.loads(r["entry"])
                    except (TypeError, ValueError):
                        continue
                    bucket = torrents.setdefault(r["md5"], [])
                    marker = json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                    if all(json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(",", ":")) != marker
                           for x in bucket):
                        bucket.append(entry)
            finally:
                con.close()
        self._rows, self._by_md5, self._torrents = rows, by_md5, torrents

    def _fts_available(self, con, path):
        if path not in self._fts_cache:
            val = "0"
            try:
                row = con.execute("SELECT value FROM shard_meta WHERE key='fts5'").fetchone()
                val = row[0] if row else "0"
            except sqlite3.Error:
                pass
            self._fts_cache[path] = val == "1"
        return self._fts_cache[path]

    def _item(self, row, detail=False):
        md5 = row["md5"]
        item = {
            "md5": md5, "tipo": row.get("tipo") or "", "anio": row.get("anio") or "",
            "idiomas": row.get("idiomas") or "", "extension": row.get("extension") or "",
            "tamano": row.get("tamano") or 0, "titulo": row.get("titulo") or "",
            "autor": row.get("autor") or "", "editorial": row.get("editorial") or "",
            "edicion": row.get("edicion") or "", "isbn13": row.get("isbn13") or "",
            "colecciones": row.get("colecciones") or "", "torrents": row.get("torrents") or "",
            "descripcion": "", "portada": row.get("portada") or "", "fuentes": [],
            "en_torrent": bool(row.get("torrents")),
            "verificado": False,
        }
        if detail:
            item["detalles"] = {"stripped_description_best": row.get("descripcion") or ""}
            item["torrents"] = self._torrents_for(md5)
        return item

    def _torrents_for(self, md5):
        if self._shards:
            out, seen = [], set()
            for _shard, path in self._shard_paths:
                con = _open_shard(path)
                try:
                    for r in con.execute("SELECT entry FROM torrent_refs WHERE md5=?", (md5,)):
                        try:
                            entry = json.loads(r["entry"])
                        except (TypeError, ValueError):
                            continue
                        marker = json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                        if marker not in seen:
                            seen.add(marker)
                            out.append(entry)
                finally:
                    con.close()
            return out
        raw = self._torrents
        t = []
        if isinstance(raw, dict):
            t = raw.get(md5) or raw.get("/torrents/" + md5) or []
            if isinstance(t, dict):
                t = t.get("torrents") or [t]
        elif isinstance(raw, list):
            t = [x for x in raw if isinstance(x, dict) and x.get("md5") == md5]
        return t or []

    def torrent_btihs_for_md5s(self, md5s):
        """Return {md5: [btih, ...]} for the requested books, reading only torrent_refs."""
        wanted = []
        seen_md5 = set()
        for md5 in md5s or []:
            key = str(md5 or "").strip().lower()
            if key and key not in seen_md5:
                seen_md5.add(key)
                wanted.append(key)
        if not wanted:
            return {}
        out = {}
        if not self._shards:
            for md5 in wanted:
                raw = self.torrents
                refs = raw.get(md5) or raw.get("/torrents/" + md5) if isinstance(raw, dict) else []
                if isinstance(refs, dict):
                    refs = [refs]
                for entry in refs or []:
                    h = _btih_from_entry(entry)
                    if h and h not in out.setdefault(md5, []):
                        out[md5].append(h)
            return {k: v for k, v in out.items() if v}
        def scan(path, keys):
            marks = ",".join("?" for _ in keys)
            con = _open_shard(path)
            try:
                for r in con.execute(f"SELECT md5, entry FROM torrent_refs WHERE md5 IN ({marks})", tuple(keys)):
                    try:
                        entry = json.loads(r["entry"])
                    except (TypeError, ValueError):
                        continue
                    h = _btih_from_entry(entry)
                    if not h:
                        continue
                    md5 = str(r["md5"]).lower()
                    if h not in out.setdefault(md5, []):
                        out[md5].append(h)
            finally:
                con.close()

        known = {}
        unknown = []
        for md5 in wanted:
            path = self._md5_shard.get(md5)
            if path:
                known.setdefault(path, []).append(md5)
            else:
                unknown.append(md5)
        for path, keys in known.items():
            scan(path, keys)
        if unknown:
            for _shard, path in self._shard_paths:
                scan(path, unknown)
        return {k: v for k, v in out.items() if v}

    def rows_for_md5s(self, md5s):
        """Fetch only the requested md5 rows and torrent refs without materializing the snapshot."""
        wanted = []
        seen_md5 = set()
        for md5 in md5s or []:
            key = str(md5 or "").strip().lower()
            if key and key not in seen_md5:
                seen_md5.add(key)
                wanted.append(key)
        if not wanted:
            return [], {}
        if not self._shards:
            rows = [self.by_md5[m] for m in wanted if m in self.by_md5]
            torrents = {}
            for md5 in wanted:
                refs = self.torrents.get(md5) or self.torrents.get("/torrents/" + md5)
                if refs:
                    torrents[md5] = refs
            return rows, torrents
        rows, torrents = [], {}
        marks = ",".join("?" for _ in wanted)
        for _shard, path in self._shard_paths:
            con = _open_shard(path)
            try:
                for md5 in wanted:
                    r = con.execute("SELECT * FROM books WHERE md5=?", (md5,)).fetchone()
                    if not r:
                        continue
                    d = _shard_row(r)
                    try:
                        d["tamano"] = int(d.get("tamano") or 0)
                    except (TypeError, ValueError):
                        d["tamano"] = 0
                    rows.append(d)
                for r in con.execute(f"SELECT md5, entry FROM torrent_refs WHERE md5 IN ({marks})", tuple(wanted)):
                    try:
                        entry = json.loads(r["entry"])
                    except (TypeError, ValueError):
                        continue
                    bucket = torrents.setdefault(str(r["md5"]).lower(), [])
                    marker = json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                    if all(json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(",", ":")) != marker
                           for x in bucket):
                        bucket.append(entry)
            finally:
                con.close()
        return rows, torrents

    def _count_sharded_books(self):
        if self._book_count is not None:
            return self._book_count
        if not self._shards:
            self._book_count = len(self.rows)
            return self._book_count
        total = 0
        for _shard, path in self._shard_paths:
            con = _open_shard(path)
            try:
                total += con.execute("SELECT COUNT(*) FROM books").fetchone()[0]
            finally:
                con.close()
        self._book_count = total
        return total

    def info(self):
        m = self.manifest
        cat = m.get("catalog") or {}
        if self._shards:
            # Report the selected shards, not the whole bundle's total.
            n = 0
            for shard in self._shards:
                try:
                    n += int(shard.get("books") or 0)
                except (TypeError, ValueError):
                    n = 0
                    break
            if not n:
                n = self._count_sharded_books()
        else:
            try:
                n = int(cat.get("books"))
            except (TypeError, ValueError):
                n = len(self.rows)
        return {
            "nombre": "The Unburned", "local": True, "servidor_ok": True,
            "registros": n, "libros": n, "torrents": cat.get("torrents", 0),
            "portadas": 0, "catalogo": cat, "snapshot_date": cat.get("snapshot_date", ""),
            "shards": [s["id"] for s in self._shards] if self._shards else None,
        }

    def _parse_search(self, query_string):
        qs = urllib.parse.parse_qs(query_string or "")

        def one(k, default=""):
            return (qs.get(k) or [default])[0]

        q = (one("q") or "").strip().lower()
        autor = one("autor").strip().lower()
        titulo = one("titulo").strip().lower()
        editorial = one("editorial").strip().lower()
        isbn = (one("isbn") or one("md5")).strip().lower()
        tipo = one("tipo").strip().lower()
        idioma = one("idioma").strip().lower()
        formato = one("formato").strip().lower()
        try:
            pagina = max(1, int(one("pagina", "1")))
        except ValueError:
            pagina = 1
        try:
            por_pagina = max(1, min(200, int(one("por_pagina", "25"))))
        except ValueError:
            por_pagina = 25
        orden = one("orden", "").lower()
        return {"q": q, "autor": autor, "titulo": titulo, "editorial": editorial, "isbn": isbn,
                "tipo": tipo, "idioma": idioma, "formato": formato, "pagina": pagina,
                "por_pagina": por_pagina, "orden": orden}

    def search(self, query_string):
        return self._search_with_limit(query_string)

    def _search_with_limit(self, query_string, limit=None):
        p = self._parse_search(query_string)
        if limit is not None:
            p["por_pagina"] = max(1, int(limit))
            p["pagina"] = 1
        if self._shards:
            return self._search_sharded(p)
        return self._search_legacy(p)

    def _search_legacy(self, p):
        q, autor, titulo, editorial = p["q"], p["autor"], p["titulo"], p["editorial"]
        isbn, tipo, idioma, formato = p["isbn"], p["tipo"], p["idioma"], p["formato"]
        coincidencias = []
        for row in self.rows:
            if tipo and (row.get("tipo") or "").lower() != tipo:
                continue
            if idioma and idioma not in (row.get("idiomas") or "").lower():
                continue
            if formato and (row.get("extension") or "").lower() != formato.lstrip("."):
                continue
            if autor and autor not in (row.get("autor") or "").lower():
                continue
            if titulo and titulo not in (row.get("titulo") or "").lower():
                continue
            if editorial and editorial not in (row.get("editorial") or "").lower():
                continue
            if isbn and isbn not in ((row.get("isbn13") or "") + " " + (row.get("md5") or "")).lower():
                continue
            if q:
                blob = " ".join(str(row.get(c) or "") for c in ("titulo", "autor", "editorial", "isbn13", "md5", "colecciones")).lower()
                if q not in blob:
                    continue
            coincidencias.append(row)
        facets = {}
        for field in ("tipo", "formato", "idioma"):
            counts = {}
            key = {"formato": "extension", "idioma": "idiomas", "tipo": "tipo"}[field]
            for row in coincidencias:
                vals = row.get(key) or ""
                if field == "idioma":
                    vals = [v.strip() for v in vals.split(",")]
                else:
                    vals = [vals.strip()] if vals.strip() else []
                for v in vals:
                    counts[v] = counts.get(v, 0) + 1
            facets[field] = [[k, v] for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        orden = p["orden"]
        if orden:
            coincidencias.sort(key=lambda r: str(r.get(orden) or ""), reverse=orden.startswith("-"))
        total = len(coincidencias)
        start = (p["pagina"] - 1) * p["por_pagina"]
        page = coincidencias[start:start + p["por_pagina"]]
        return {"total": total, "coincidencias": total, "tope": 10000, "ms": 0, "pagina": p["pagina"],
                "por_pagina": p["por_pagina"], "resultados": [self._item(r) for r in page], "facetas": facets}

    def _shard_where(self, p, fts_ok):
        join, where, args = "", [], []
        q = p["q"]
        if q:
            if fts_ok:
                terms = [t for t in q.split() if t]
                # Exact matching for finished words; prefix match only on the last
                # token (as you type). Prefixing every token makes common words
                # scan enormous FTS doclists and stalls search for seconds.
                parts = []
                for i, t in enumerate(terms):
                    quoted = '"' + t.replace('"', '""') + '"'
                    if i == len(terms) - 1:
                        quoted += "*"
                    parts.append(quoted)
                expr = " AND ".join(parts)
                join = " JOIN books_fts ON books_fts.rowid = books.id"
                where.append("books_fts MATCH ?")
                args.append(expr)
            else:
                blob = ("lower(books.titulo || ' ' || books.autor || ' ' || books.editorial || ' ' || "
                        "books.isbn13 || ' ' || books.md5 || ' ' || books.colecciones || ' ' || books.descripcion)")
                for term in q.split():
                    where.append(blob + " LIKE ? ESCAPE '\\'")
                    args.append(_like_pattern(term))
        if p["tipo"]:
            where.append("lower(books.tipo) = ?"); args.append(p["tipo"])
        if p["idioma"]:
            where.append("lower(books.idiomas) LIKE ? ESCAPE '\\'"); args.append(_like_pattern(p["idioma"]))
        if p["formato"]:
            where.append("lower(books.extension) = ?"); args.append(p["formato"].lstrip("."))
        if p["autor"]:
            where.append("lower(books.autor) LIKE ? ESCAPE '\\'"); args.append(_like_pattern(p["autor"]))
        if p["titulo"]:
            where.append("lower(books.titulo) LIKE ? ESCAPE '\\'"); args.append(_like_pattern(p["titulo"]))
        if p["editorial"]:
            where.append("lower(books.editorial) LIKE ? ESCAPE '\\'"); args.append(_like_pattern(p["editorial"]))
        if p["isbn"]:
            where.append("(lower(books.isbn13) || ' ' || books.md5) LIKE ? ESCAPE '\\'")
            args.append(_like_pattern(p["isbn"]))
        return join, (" WHERE " + " AND ".join(where)) if where else "", args

    def _search_sharded(self, p):
        started = time.time()
        total = 0
        facet_counts = {"tipo": {}, "formato": {}, "idioma": {}}
        collected = []
        limit = p["pagina"] * p["por_pagina"]
        orden = p["orden"]
        order_col = orden.lstrip("-") if orden else ""
        if orden and order_col not in SHARD_COLUMNS:
            order_col = ""
        for _shard, path in self._shard_paths:
            con = _open_shard(path)
            try:
                fts_ok = self._fts_available(con, path)
                join, where_sql, args = self._shard_where(p, fts_ok)
                total += con.execute(f"SELECT COUNT(*) FROM books{join}{where_sql}", args).fetchone()[0]
                # facets aggregate over all filtered matches in this shard
                for field, col in (("tipo", "tipo"), ("formato", "extension"), ("idioma", "idiomas")):
                    rows = con.execute(
                        f"SELECT {col} AS v, COUNT(*) AS c FROM books{join}{where_sql} GROUP BY {col}", args)
                    for r in rows:
                        v = str(r["v"] or "")
                        vals = [x.strip() for x in v.split(",")] if field == "idioma" else [v.strip()]
                        for token in vals:
                            if token:
                                facet_counts[field][token] = facet_counts[field].get(token, 0) + int(r["c"])
                if order_col:
                    sql_order = f"ORDER BY books.{order_col} {'DESC' if orden.startswith('-') else 'ASC'}, books.md5 ASC"
                else:
                    sql_order = "ORDER BY books.md5 ASC"
                sql = f"SELECT books.* FROM books{join}{where_sql} {sql_order} LIMIT ?"
                for r in con.execute(sql, args + [limit]):
                    row = _shard_row(r)
                    md5 = str(row.get("md5") or "").lower()
                    if md5:
                        if len(self._md5_shard) >= 200000:
                            self._md5_shard.clear()
                        self._md5_shard[md5] = path
                    collected.append(row)
            finally:
                con.close()
        if orden and order_col:
            collected.sort(key=lambda r: str(r.get(order_col) or ""), reverse=orden.startswith("-"))
        else:
            collected.sort(key=lambda r: str(r.get("md5") or ""))
        start = (p["pagina"] - 1) * p["por_pagina"]
        page = collected[start:start + p["por_pagina"]]
        facets = {field: [[k, v] for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
                  for field, counts in facet_counts.items()}
        return {"total": total, "coincidencias": total, "tope": 10000,
                "ms": int(round((time.time() - started) * 1000)), "pagina": p["pagina"],
                "por_pagina": p["por_pagina"], "resultados": [self._item(r) for r in page],
                "facetas": facets}

    def _find_row(self, md5):
        md5 = (md5 or "").lower()
        if not md5:
            return None
        if self._shards:
            for _shard, path in self._shard_paths:
                con = _open_shard(path)
                try:
                    r = con.execute("SELECT * FROM books WHERE md5=?", (md5,)).fetchone()
                    if r:
                        return _shard_row(r)
                finally:
                    con.close()
            return None
        return self.by_md5.get(md5)

    def book(self, md5):
        row = self._find_row(md5)
        if not row:
            return {"error": "no encontrado"}
        return self._item(row, detail=True)

    def identify(self, claves):
        out = {}
        for key in claves or []:
            k = str(key).lower()
            row = self._find_row(k)
            if row:
                out[key] = self._item(row)
                continue
            # match an md5 embedded in the filename (e.g. 32 hex chars)
            found = None
            for part in str(key).replace("-", " ").replace("_", " ").split():
                if not re.fullmatch(r"[0-9a-f]{32}", part.lower()):
                    continue
                found = self._find_row(part.lower())
                if found:
                    break
            if found:
                out[key] = self._item(found)
        return out


class FederatedSnapshot:
    """Union view over multiple active publishers' snapshots.

    The trust-list order is the metadata priority: the first snapshot that has a
    book supplies its row, while torrent references from every matching snapshot
    are merged so a book covered by more than one publisher has more download
    sources. Search results are de-duplicated by md5.
    """

    def __init__(self, catalogs):
        self.catalogs = [c for c in catalogs if c is not None]
        if not self.catalogs:
            raise ValueError("FederatedSnapshot needs at least one catalog")
        self.bundle_dir = None
        self.manifest = self.catalogs[0].manifest
        self._rows = None
        self._by_md5 = None
        self._torrents = None
        paths, seen = [], set()
        for cat in self.catalogs:
            for shard, path in getattr(cat, "_shard_paths", []) or []:
                key = os.path.abspath(path)
                if key in seen:
                    continue
                seen.add(key)
                paths.append((shard, path))
        self._shard_paths = paths
        self._shards = [s for s, _ in paths]

    # ---------------------------------------------------------------- memory view
    @property
    def rows(self):
        self._ensure_memory()
        return self._rows

    @property
    def by_md5(self):
        self._ensure_memory()
        return self._by_md5

    @property
    def torrents(self):
        self._ensure_memory()
        return self._torrents

    def _ensure_memory(self):
        if self._rows is not None:
            return
        rows, by_md5, torrents = [], {}, {}
        for cat in self.catalogs:
            for row in cat.rows or []:
                md5 = (row.get("md5") or "").lower()
                if not md5 or md5 in by_md5:
                    continue
                by_md5[md5] = row
                rows.append(row)
            for md5, refs in (cat.torrents or {}).items():
                key = (md5 or "").lower()
                bucket = torrents.setdefault(key, [])
                seen = {json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(",", ":")) for x in bucket}
                for entry in refs or []:
                    marker = json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                    if marker not in seen:
                        seen.add(marker)
                        bucket.append(entry)
        self._rows, self._by_md5, self._torrents = rows, by_md5, torrents

    @staticmethod
    def _query_string(p, page, per_page):
        keys = ("q", "autor", "titulo", "editorial", "isbn", "tipo", "idioma", "formato", "orden")
        data = {k: p.get(k, "") for k in keys}
        data["pagina"] = int(page)
        data["por_pagina"] = int(per_page)
        return urllib.parse.urlencode(data)

    def _search_one(self, cat, p, limit):
        """Return (total, items, facets) fetching at most limit items."""
        want = min(max(0, int(limit)), 10000)
        if want > 200 and hasattr(cat, "_search_with_limit"):
            # Deep fetch in one scan instead of rescanning every shard per page.
            chunk = cat._search_with_limit(self._query_string(p, 1, 1), limit=want)
            return int(chunk.get("total") or 0), list(chunk.get("resultados") or []), chunk.get("facetas") or {}
        per = max(1, min(200, max(1, int(limit or 25))))
        first = cat.search(self._query_string(p, 1, per))
        total = int(first.get("total") or 0)
        items = list(first.get("resultados") or [])
        want = min(total, want)
        if want > len(items) and len(items):
            if hasattr(cat, "_search_with_limit"):
                chunk = cat._search_with_limit(self._query_string(p, 1, 1), limit=want)
                got = list(chunk.get("resultados") or [])
                if len(got) > len(items):
                    items = got
        return total, items, first.get("facetas") or {}

    def search(self, query_string):
        p = self.catalogs[0]._parse_search(query_string)
        per = p["por_pagina"]
        start = (p["pagina"] - 1) * per
        need = start + per
        # First pass gets totals (and all results for small merged catalogs).
        raw = []
        totals = []
        facet_sum = {"tipo": {}, "formato": {}, "idioma": {}}
        total_all = 0
        for cat in self.catalogs:
            # Small result sets come back whole on the first pass.
            total, items, facets = self._search_one(cat, p, 200)
            totals.append((total, items))
            total_all += total
            for field, counts in (facets or {}).items():
                bucket = facet_sum.setdefault(field, {})
                for key, val in counts or []:
                    bucket[str(key)] = bucket.get(str(key), 0) + int(val)
        exact = total_all <= 5000
        for idx, cat in enumerate(self.catalogs):
            total, items = totals[idx]
            limit = total if exact else min(total, max(need * 2, 200))
            if limit > len(items):
                # Fetch the remaining items needed (small catalogs are fully fetched).
                first_total, more, _facets = self._search_one(cat, p, limit)
                if len(more) > len(items):
                    items = more
            raw.append(items)
        merged, seen = [], set()
        for items in raw:
            for item in items:
                md5 = str(item.get("md5") or "").lower()
                if not md5 or md5 in seen:
                    continue
                seen.add(md5)
                merged.append(item)
        orden = p["orden"]
        if orden:
            col = orden.lstrip("-")
            if col in SHARD_COLUMNS:
                merged.sort(key=lambda r: str(r.get(col) or ""), reverse=orden.startswith("-"))
            else:
                merged.sort(key=lambda r: str(r.get("md5") or ""))
        else:
            merged.sort(key=lambda r: str(r.get("md5") or ""))
        if exact:
            total_merged = len(merged)
            facets = {"tipo": {}, "formato": {}, "idioma": {}}
            for item in merged:
                for field, col in (("tipo", "tipo"), ("formato", "extension"), ("idioma", "idiomas")):
                    if field == "formato":
                        vals = [str(item.get(col) or "").strip()]
                    elif field == "idioma":
                        vals = [v.strip() for v in str(item.get(col) or "").split(",")]
                    else:
                        vals = [str(item.get(col) or "").strip()]
                    for v in vals:
                        if v:
                            facets[field][v] = facets[field].get(v, 0) + 1
        else:
            total_merged = total_all
            facets = facet_sum
        page_items = merged[start:start + per]
        return {
            "total": total_merged, "coincidencias": total_merged, "tope": 10000,
            "ms": 0, "pagina": p["pagina"], "por_pagina": per,
            "resultados": page_items,
            "facetas": {field: [[k, v] for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
                        for field, counts in facets.items()},
            "merged": True, "publishers": len(self.catalogs),
            "total_exact": bool(exact),
        }

    def _find_row(self, md5):
        md5 = (md5 or "").lower()
        if not md5:
            return None
        for cat in self.catalogs:
            row = cat._find_row(md5)
            if row:
                return row
        return None

    def _torrents_all(self, md5):
        md5 = (md5 or "").lower()
        out, seen = [], set()
        for cat in self.catalogs:
            refs = cat._torrents_for(md5) or []
            for entry in refs:
                marker = json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                if marker not in seen:
                    seen.add(marker)
                    out.append(entry)
        return out

    def book(self, md5):
        item = None
        for cat in self.catalogs:
            got = cat.book(md5)
            if isinstance(got, dict) and not got.get("error"):
                item = got
                break
        if item is None:
            return {"error": "no encontrado"}
        refs = self._torrents_all(md5)
        if refs:
            item["torrents"] = refs
        item["merged"] = True
        item["publishers"] = len(self.catalogs)
        return item

    def identify(self, claves):
        out = {}
        for key in claves or []:
            for cat in self.catalogs:
                got = cat.identify([key])
                if key in got:
                    out[key] = got[key]
                    break
        return out

    def torrent_btihs_for_md5s(self, md5s):
        out = {}
        for cat in self.catalogs:
            for md5, hashes in (cat.torrent_btihs_for_md5s(md5s) or {}).items():
                bucket = out.setdefault(md5, [])
                for h in hashes:
                    if h not in bucket:
                        bucket.append(h)
        return out

    def rows_for_md5s(self, md5s):
        wanted, seen_md5 = [], set()
        for md5 in md5s or []:
            key = str(md5 or "").strip().lower()
            if key and key not in seen_md5:
                seen_md5.add(key)
                wanted.append(key)
        if not wanted:
            return [], {}
        found = {}
        torrents = {}
        for key in wanted:
            for cat in self.catalogs:
                rows, refs = cat.rows_for_md5s([key])
                if rows:
                    found[key] = rows[0]
                for ref in (refs or {}).get(key, []) or []:
                    bucket = torrents.setdefault(key, [])
                    marker = json.dumps(ref, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                    if all(json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(",", ":")) != marker for x in bucket):
                        bucket.append(ref)
        rows = [found[k] for k in wanted if k in found]
        return rows, torrents

    def iter_torrent_rows(self, where="", params=(), sample=None, sample_seed="", limit=None, shards=None, deadline=None):
        seen = set()
        for cat in self.catalogs:
            for row, raw, token in cat.iter_torrent_rows(where=where, params=params, sample=sample,
                                                         sample_seed=f"{sample_seed}:{len(seen)}", limit=limit,
                                                         shards=shards, deadline=deadline):
                key = (row.get("md5"), json.dumps(raw, sort_keys=True, ensure_ascii=False, separators=(",", ":")) if not isinstance(raw, str) else raw)
                if key in seen:
                    continue
                seen.add(key)
                yield row, raw, token

    def info(self):
        infos = []
        total_books = 0
        total_torrents = 0
        shards = []
        for cat in self.catalogs:
            info = cat.info()
            infos.append(info)
            total_books = max(total_books, int(info.get("libros") or 0))
            total_torrents = max(total_torrents, int(info.get("torrents") or 0))
            shards.extend(info.get("shards") or [])
        return {
            "nombre": "The Unburned", "local": True, "servidor_ok": True,
            "registros": total_books, "libros": total_books, "torrents": total_torrents,
            "portadas": 0, "merged": len(self.catalogs) > 1, "publishers": infos,
            "shards": shards or None,
            "snapshot_date": self.catalogs[0].info().get("snapshot_date", ""),
        }


def _wanted_shard_tokens(cfg):
    raw = cfg_get(cfg, "catalog_shards")
    if raw is None:
        raw = (cfg or {}).get("catalog_shards")
    if raw is None or raw == "" or raw == []:
        raw = os.environ.get("UNBURNED_CATALOG_SHARDS") or ""
    if isinstance(raw, str):
        return [x.strip().lower() for x in re.split(r"[,;\s]+", raw) if x.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(x).strip().lower() for x in raw if str(x).strip()]
    return []


_SNAPSHOT = {"key": None, "catalog": None, "lock": threading.Lock()}


def active_pubkeys(reg):
    """Ordered list of active publisher pubkeys in the registry.

    Older state files only have `active`; newer builds also persist `actives`
    so several trusted publishers can contribute to the merged catalog view.
    """
    reg = reg or {}
    pub = reg.get("active")
    actives = [x for x in (reg.get("actives") or []) if isinstance(x, str) and x]
    if not actives:
        actives = [pub] if pub else []
    elif pub and pub in actives:
        # The primary publisher is always listed first for stable priority.
        actives = [pub] + [x for x in actives if x != pub]
    return actives


def active_bundle_paths(datos=None, trusted=None):
    """Return [(path, info)] for every trusted active publisher in priority order."""
    reg = _load_json(registry_path(datos), {})
    pubs = reg.get("publishers") or {}
    root = catalogs_root(datos)
    out = []
    seen = set()
    for pub in active_pubkeys(reg):
        if pub in seen:
            continue
        seen.add(pub)
        info = pubs.get(pub)
        if not info:
            continue
        if trusted is not None and pub not in trusted:
            continue
        bundle = info.get("bundle") or ""
        path = bundle if os.path.isabs(bundle) else os.path.join(root, bundle)
        if os.path.isdir(path) and os.path.isfile(os.path.join(path, "manifest.json")):
            out.append((path, info))
    return out, reg


def active_bundle_path(datos=None):
    paths, reg = active_bundle_paths(datos)
    if not paths:
        return None, None, reg
    return paths[0][0], paths[0][1], reg


def get_snapshot(datos=None, cfg=None):
    trusted = {p["pubkey_hex"] for p in load_trusted_publishers(cfg, datos)}
    paths, _reg = active_bundle_paths(datos, trusted=trusted)
    if not paths:
        return None
    wanted = tuple(_wanted_shard_tokens(cfg))
    key = tuple((path, os.path.getmtime(os.path.join(path, "manifest.json")), wanted) for path, _info in paths)
    with _SNAPSHOT["lock"]:
        if _SNAPSHOT["key"] != key or _SNAPSHOT["catalog"] is None:
            catalogs = [SnapshotCatalog(path, wanted_shards=wanted) for path, _info in paths]
            _SNAPSHOT["catalog"] = catalogs[0] if len(catalogs) == 1 else FederatedSnapshot(catalogs)
            _SNAPSHOT["key"] = key
        return _SNAPSHOT["catalog"]


# --------------------------------------------------------------------- local planner
def _split_tokens(value):
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    return [x.strip() for x in re.split(r"[,;\s]+", str(value or "")) if x.strip()]


def _flatten_torrent_entries(value):
    """Turn any of the torrents.json shapes into a list of candidate entries."""
    if value is None:
        return []
    if isinstance(value, dict):
        if "torrents" in value and isinstance(value["torrents"], (list, dict)):
            return _flatten_torrent_entries(value["torrents"])
        return [value]
    if isinstance(value, list):
        out = []
        for item in value:
            out.extend(_flatten_torrent_entries(item))
        return out
    if isinstance(value, str):
        return [{"magnet": value}]
    return []


def _btih_from_entry(entry):
    if not isinstance(entry, dict):
        return ""
    for field in ("btih", "infohash", "info_hash", "hash"):
        v = str(entry.get(field) or "").strip().lower()
        if re.fullmatch(r"[0-9a-f]{40}", v):
            return v
    m = re.search(r"urn:btih:([0-9a-fA-F]{40})", str(entry.get("magnet") or ""))
    return m.group(1).lower() if m else ""


def _entry_keys(entry, key=None):
    keys = set()
    if key:
        keys.add(str(key).lower())
    if isinstance(entry, dict):
        for field in ("md5", "md5s", "books", "libros", "claves"):
            v = entry.get(field)
            for tok in _split_tokens(v):
                keys.add(tok.lower())
        for field in ("url", "ruta", "path", "name", "id", "torrent", "btih", "infohash", "hash"):
            v = entry.get(field)
            if isinstance(v, str) and v:
                keys.add(v.lower())
                keys.add(v.rstrip("/").rsplit("/", 1)[-1].lower())
        m = entry.get("magnet")
        if isinstance(m, str):
            match = re.search(r"urn:btih:([0-9a-fA-F]{40})", m)
            if match:
                keys.add(match.group(1).lower())
    return keys


def _torrent_index(raw):
    index = {}
    def add(k, entry):
        if not k:
            return
        k = str(k).lower()
        bucket = index.setdefault(k, [])
        if all(id(x) != id(entry) for x in bucket):
            bucket.append(entry)
    if isinstance(raw, dict):
        for key, value in raw.items():
            for entry in _flatten_torrent_entries(value):
                add(key, entry)
                for k in _entry_keys(entry, key):
                    add(k, entry)
    else:
        for entry in _flatten_torrent_entries(raw):
            for k in _entry_keys(entry):
                add(k, entry)
    return index


def _norm_entry(raw, token=None):
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = {"magnet": raw}
    if not isinstance(raw, dict):
        return None
    magnet = raw.get("magnet") or raw.get("link") or raw.get("uri") or ""
    btih = str(raw.get("btih") or raw.get("infohash") or raw.get("info_hash") or raw.get("hash") or "").lower()
    if not btih and magnet:
        m = re.search(r"urn:btih:([0-9a-fA-F]{40})", magnet)
        if m:
            btih = m.group(1).lower()
    if not magnet and btih:
        name = raw.get("name") or raw.get("dn") or ""
        magnet = f"magnet:?xt=urn:btih:{btih}" + (f"&dn={name}" if name else "")
    if not btih or not re.fullmatch(r"[0-9a-f]{40}", btih) or not magnet:
        return None
    ruta = (raw.get("ruta") or raw.get("url") or raw.get("path") or raw.get("torrent")
            or token or f"/torrents/{btih}")
    total = raw.get("bytes") or raw.get("size") or raw.get("length") or raw.get("tamano") or raw.get("total_size") or 0
    try:
        total = int(total or 0)
    except (TypeError, ValueError):
        total = 0
    out = dict(raw)
    out.update({"btih": btih, "magnet": magnet, "ruta": str(ruta), "bytes_torrent": total})
    return out


def _file_positions(raw, md5, tokens):
    """Extract per-file ranges from a torrents.json entry when the export includes them."""
    out = []
    libros = raw.get("libros") if isinstance(raw, dict) else None
    if isinstance(libros, list):
        for lb in libros:
            if isinstance(lb, dict) and str(lb.get("md5") or "").lower() == md5:
                out.append(dict(lb))
    files = raw.get("files") or raw.get("archivos") if isinstance(raw, dict) else None
    if isinstance(files, dict):
        files = [dict(v, name=k) if isinstance(v, dict) else {"name": k, "offset": v} for k, v in files.items()]
    if isinstance(files, list):
        offsets = []
        pos = 0
        for item in files:
            if isinstance(item, dict):
                name = item.get("name") or item.get("path") or item.get("archivo") or item.get("file") or ""
                size = item.get("size") or item.get("tam") or item.get("length") or item.get("tamano") or 0
                off = item.get("offset") if item.get("offset") is not None else item.get("inicio")
                if off is None:
                    off = item.get("start")
                if off is None:
                    off = pos
                try:
                    size, off = int(size or 0), int(off or 0)
                except (TypeError, ValueError):
                    size, off = 0, pos
                entry = dict(item)
                entry.update({"name": str(name), "size": size, "offset": off})
                pos = max(pos, off + size)
                offsets.append(entry)
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                name, size = str(item[0]), item[1]
                try:
                    size = int(size or 0)
                except (TypeError, ValueError):
                    size = 0
                off = int(item[2]) if len(item) > 2 and str(item[2]).isdigit() else pos
                entry = {"name": name, "size": size, "offset": off}
                pos = max(pos, off + size)
                offsets.append(entry)
        for item in offsets:
            name = item.get("name") or ""
            lname = name.lower()
            clave = str(item.get("md5") or item.get("clave") or "").lower()
            blob = lname + " " + clave
            if not (clave == md5 or md5 in blob or any(t.lower() in blob for t in tokens)):
                continue
            lb = {
                "md5": md5, "inicio": int(item.get("inicio") or item.get("offset") or 0),
                "fin": item.get("fin"), "tam": int(item.get("size") or item.get("tam") or 0),
                "archivo": name, "tipo": item.get("tipo") or ("zip" if lname.endswith(".zip") else "tar"),
                "cab": item.get("cab"),
            }
            if lb["inicio"] < 0:
                lb["inicio"] = 0
            out.append(lb)
            break
    # single-file entry with explicit range (global)
    if not out and isinstance(raw, dict) and (raw.get("inicio") is not None or raw.get("offset") is not None):
        if not raw.get("md5") or str(raw.get("md5")).lower() == md5:
            lb = {
                "md5": md5, "inicio": int(raw.get("inicio") if raw.get("inicio") is not None else raw.get("offset")),
                "fin": raw.get("fin"), "tam": int(raw.get("tam") or raw.get("size") or 0),
                "archivo": raw.get("archivo") or raw.get("name") or "",
                "tipo": raw.get("tipo") or ("zip" if str(raw.get("name") or raw.get("archivo") or "").lower().endswith(".zip") else "tar"),
                "cab": raw.get("cab"),
            }
            if raw.get("global") or not lb["archivo"]:
                lb["global"] = True
            out.append(lb)
    return out


def _md5_include_filter(rules):
    """Return the explicit md5 set when include rules are md5-only and no 'siempre' bypass exists."""
    if not rules.inc or rules.siempre:
        return None
    allowed = set()
    for rule in rules.inc:
        d = getattr(rule, "d", None)
        if not isinstance(d, dict):
            return None
        active = {k for k, v in d.items() if not k.startswith("_") and v not in (None, "", [])}
        if active != {"md5"}:
            return None
        vals = d.get("md5")
        vals = vals if isinstance(vals, (list, tuple, set)) else [vals]
        for v in vals:
            key = str(v or "").strip().lower()
            if key:
                allowed.add(key)
    return allowed or None


def build_local_plan(reglas, contenedores=False, piezas=False, skip=None, datos=None, cfg=None, snap=None):
    """Answer /api/plan from the active snapshot without any HTTP catalog server.

    Produces the same plan shape unburned.py and unburned_nucleo.py consume. Piece ranges
    are used when the snapshot's torrents export includes them; otherwise torrents are
    planned as whole-file selections matched by md5/aacid.
    """
    import unburned as app
    import unburned_nucleo as fa
    datos = datos or _datos_root()
    snap = snap or get_snapshot(datos, cfg)
    if snap is None:
        raise RuntimeError("sin catálogo local activo")
    rules = fa.Reglas(reglas, base=datos, permitir_archivos=False)
    skip = {str(x).lower() for x in (skip or [])}
    md5_only = _md5_include_filter(rules)
    if md5_only is not None:
        rows, local_torrents = snap.rows_for_md5s(md5_only)
        index = _torrent_index(local_torrents)
    else:
        rows, index = snap.rows, _torrent_index(snap.torrents)
    torrents = {}
    containers = {"archivos": 0, "bytes": 0, "torrentes": set()}
    packages = {"torrents": set(), "bytes": 0, "archivos_elegidos": 0}
    piece_summary = {"archivos": 0, "bytes": 0}
    sin_pos = {"archivos": 0, "bytes": 0}
    sin_torrent = {"archivos": 0, "bytes": 0}
    groups = {}
    archivos = bytes_ = bytes_torrents = 0

    for row in rows:
        if not rules.quiere(_donation_row_cols(row)):
            continue
        md5 = row["md5"]
        size = int(row.get("tamano") or 0)
        archivos += 1
        bytes_ += size
        gname = (row.get("colecciones") or "").split(",")[0].strip() or "Otros"
        g = groups.setdefault(gname, {"t": set(), "a": 0, "b": 0})
        g["a"] += 1
        g["b"] += size
        tokens = _split_tokens(row.get("torrents")) + _split_tokens(row.get("aacids"))
        keys = [md5, "/torrents/" + md5] + tokens + [t.rstrip("/").rsplit("/", 1)[-1] for t in tokens]
        candidates = []
        seen = set()
        for key in keys:
            for raw in index.get(str(key).lower(), []):
                if id(raw) in seen:
                    continue
                seen.add(id(raw))
                norm = _norm_entry(raw, key)
                if norm:
                    candidates.append((raw, norm, key))
        if not candidates:
            sin_torrent["archivos"] += 1
            sin_torrent["bytes"] += size
            continue
        for raw, norm, token in candidates:
            h = norm["btih"]
            ruta = norm["ruta"]
            cont = bool(raw.get("contenedor")) or fa.es_contenedor(ruta)
            ranges = _file_positions(raw, md5, tokens)
            lb = None
            if ranges:
                lb = ranges[0]
                lb.setdefault("md5", md5)
                lb.setdefault("titulo", row.get("titulo") or "")
                lb.setdefault("autor", row.get("autor") or "")
                lb.setdefault("extension", row.get("extension") or "")
                lb.setdefault("tam", size)
            # A container that we were not asked to include only makes sense via exact pieces.
            if cont and not contenedores and not (piezas and lb):
                containers["archivos"] += 1
                containers["bytes"] += size
                containers["torrentes"].add(h)
                break
            t = torrents.get(h)
            if t is None:
                t = {"btih": h, "magnet": norm["magnet"], "ruta": ruta, "bytes": 0,
                     "claves": [], "nombres": [], "contenedor": cont, "piezas": False,
                     "libros": [], "bytes_torrent": int(norm.get("bytes_torrent") or 0)}
                torrents[h] = t
            t["bytes"] += size
            g["t"].add(h)
            if cont and contenedores:
                packages["torrents"].add(h)
                packages["bytes"] += int(norm.get("bytes_torrent") or 0)
                packages["archivos_elegidos"] += 1
            if piezas and lb and lb.get("inicio") is not None:
                t["piezas"] = True
                if all(x.get("md5") != md5 for x in t["libros"]):
                    t["libros"].append(lb)
                piece_summary["archivos"] += 1
                piece_summary["bytes"] += size
            else:
                clave = md5
                if clave not in t["claves"]:
                    t["claves"].append(clave)
                for a in _split_tokens(row.get("aacids")):
                    if a not in t["claves"]:
                        t["claves"].append(a)
                if cont and not contenedores:
                    sin_pos["archivos"] += 1
                    sin_pos["bytes"] += size
            bytes_torrents += int(norm.get("bytes_torrent") or 0)
            break

    # Piece plans do not go through the whole-torrent path; keep compatible shape.
    for h in list(torrents):
        if h in skip:
            del torrents[h]
        else:
            t = torrents[h]
            if t["piezas"] and not t["libros"]:
                t["piezas"] = False
    total_bytes = sum(t["bytes"] for t in torrents.values())
    total_full = sum(int(t.get("bytes_torrent") or 0) or t["bytes"] for t in torrents.values())
    resumen = {
        "archivos": archivos,
        "bytes": bytes_,
        "bytes_piezas": max(bytes_, piece_summary["bytes"]) if piece_summary["archivos"] else bytes_,
        "piezas_exactas": bool(piece_summary["archivos"]) and not any(
            t.get("piezas") and not t.get("libros") for t in torrents.values()),
        "torrents": len(torrents),
        "bytes_torrents_completos": total_full or bytes_,
        "contenedores": {"archivos": containers["archivos"], "bytes": containers["bytes"],
                         "torrentes": len(containers["torrentes"]), "torrents": len(containers["torrentes"])},
        "paquetes_incluidos": {"torrents": len(packages["torrents"]), "bytes": packages["bytes"],
                               "archivos_elegidos": packages["archivos_elegidos"]},
        "piezas": {"archivos": piece_summary["archivos"], "bytes": piece_summary["bytes"]},
        "sin_posicion": sin_pos,
        "sin_torrent": {"archivos": sin_torrent["archivos"], "bytes": sin_torrent["bytes"]},
        "part": None,
        "grupos": [[name, len(g["t"]), g["a"], g["b"]]
                   for name, g in sorted(groups.items(), key=lambda kv: (-kv[1]["b"], kv[0]))],
    }
    # UI expects r.contenedores.archivos / .bytes / .torrents (already present).
    resumen["bytes_torrents_completos"] = max(resumen["bytes_torrents_completos"], resumen["bytes"])
    plan = {
        "creado": time.strftime("%Y-%m-%d %H:%M:%S"),
        "resumen": resumen,
        "torrents": sorted(torrents.values(), key=lambda x: (-int(x.get("bytes_torrent") or 0), x["btih"])),
    }
    return plan


DONATE_BLOCK = 1 << 30  # ~1 GB cover blocks, same idea as the server's rarest-torrent split
DONATE_TRACKERS = [("tracker.opentrackr.org", 1337), ("open.stealth.si", 80)]
_LANG_SHARD = {"es": "spanish", "en": "english", "fr": "french", "de": "german", "pt": "portuguese",
               "it": "italian", "ru": "russian", "zh": "chinese", "ja": "japanese", "ar": "arabic",
               "nl": "dutch", "pl": "polish", "ca": "catalan", "gl": "galician", "eu": "basque"}


def _donation_row_cols(row):
    vals = []
    for c in COLS:
        v = row.get(c, "")
        vals.append("" if v is None else str(v))
    vals.append(str(row.get("descripcion") or ""))
    return vals


_ADULT_COLLECTION_RE = re.compile(
    r"(?:"
    r"\beroti|\bporn|\bxxx\b|\bnsfw\b"
    r"|\bexplicit|\bexplicito|\bexplicite|\bexplizit|\besplicito"
    r"|\bhentai\b|\bsmut\b|\bsmutty\b|\bbdsm\b|\bbondage\b"
    r"|\bfetish|\bfetiche|\bfetisch|\bkink\b|\bkinky\b"
    r"|\bfemdom\b|\bfutanari\b|\bcuckold\b|\bhotwife\b|\bbimbofication\b"
    r"|\blewd\b|\bsoftcore\b|\bhardcore\s+(?:porn|sex|erotica)\b"
    r"|\br-?18\b|\bx-rated\b|(?:^|[^\d])18\s*\+|\+\s*18\b"
    r"|\badults?\s+only\b|\bonly\s+for\s+adults\b"
    r"|\bsolo\s+(?:para\s+)?adultos\b|\bpara\s+adultos\b|\bsolo\s+adulti\b"
    r"|\bnur\s+fur\s+erwachsene\b|\bpour\s+adultes\b"
    r"|\badult\s+content\b|\bcontenido\s+adulto\b|\bconteudo\s+adulto\b"
    r"|\bmature\s+(?:content|readers|audience)\b"
    r"|\bsex\s+(?:stories|story|scenes?|club|shop|comic)\b|\bsexo\s+explicito\b"
    r"|эротик|порно|для взрослых"
    r")",
    re.IGNORECASE,
)


def _es_coleccion_adulta(texto):
    """True if any collection/series name is clearly adult, explicit or NSFW."""
    t = unicodedata.normalize("NFKD", str(texto or ""))
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    return bool(_ADULT_COLLECTION_RE.search(t))


def _fts_or(vals):
    """Build a permissive FTS5 MATCH expression (AND of prefix words, OR across values)."""
    import unburned_nucleo as fa
    terms = []
    for val in vals:
        ws = [w for w in re.findall(r"[a-z0-9]+", fa.norm(str(val))) if w]
        if ws:
            terms.append("(" + " AND ".join(w + "*" for w in ws) + ")")
    return " OR ".join(terms)


def _donation_rule_sql(r):
    """Rough SQL prefilter for a rule; Python Regla still makes the final decision."""
    import unburned_nucleo as fa
    if not isinstance(r, dict):
        return None
    clauses, params = [], []
    for k, v in r.items():
        if k.startswith("_") or v in (None, "", []):
            continue
        lst = v if isinstance(v, list) else [v]
        if k == "tipo":
            vals = [fa.ALIAS_TIPO.get(fa.norm(x), x) for x in lst]
            clauses.append("b.tipo IN (" + ",".join("?" for _ in vals) + ")")
            params.extend(vals)
        elif k == "idioma":
            vals = []
            for x in lst:
                n = fa.norm(x)
                vals.append(n)
                name = fa.LANG_NAMES.get(n)
                if name and name not in vals:
                    vals.append(name)
            clauses.append("(" + " OR ".join("(',' || unorm(b.idiomas) || ',') LIKE ?" for _ in vals) + ")")
            params.extend("%," + v + ",%" for v in vals)
        elif k == "formato":
            vals = [fa.norm(x).lstrip(".") for x in lst]
            clauses.append("unorm(b.extension) IN (" + ",".join("?" for _ in vals) + ")")
            params.extend(vals)
        elif k in ("autor", "titulo", "editorial", "coleccion"):
            expr = _fts_or(lst)
            if expr:
                clauses.append("b.id IN (SELECT rowid FROM books_fts WHERE books_fts MATCH ?)")
                params.append(expr)
            else:
                clauses.append("0")
        elif k == "serie":
            clauses.append("(" + " OR ".join("unorm(b.edicion) LIKE ?" for _ in lst) + ")")
            params.extend("%" + fa.norm(x) + "%" for x in lst)
        elif k == "texto":
            expr = _fts_or(lst)
            if expr:
                clauses.append("b.id IN (SELECT rowid FROM books_fts WHERE books_fts MATCH ?)")
                params.append(expr)
            else:
                clauses.append("0")
        elif k == "genero":
            # FTS prefilter: fast even over the whole snapshot; Regla still makes the exact decision.
            kws = list(dict.fromkeys(kw for g in (fa.norm(x) for x in lst) for kw in fa.GENEROS.get(g, [])))
            expr = _fts_or(kws)
            if expr:
                clauses.append("b.id IN (SELECT rowid FROM books_fts WHERE books_fts MATCH ?)")
                params.append(expr)
            else:
                clauses.append("0")
        elif k == "torrent":
            clauses.append("(" + " OR ".join("LOWER(b.torrents) LIKE ?" for _ in lst) + ")")
            params.extend("%" + str(x).lower() + "%" for x in lst)
        elif k == "isbn":
            clauses.append("(" + " OR ".join("b.isbn13 LIKE ?" for _ in lst) + ")")
            params.extend("%" + str(x) + "%" for x in lst)
        elif k in ("anio_min", "anio_max", "tamano_min_mb", "tamano_max_mb"):
            col = "anio" if k.startswith("anio") else "tamano"
            val = int(v) if k.startswith("anio") else float(v) * 1024 * 1024
            op = ">=" if k.endswith("min") or k.endswith("min_mb") else "<="
            clauses.append(f"CAST(b.{col} AS REAL) {op} ?")
            params.append(val)
        elif k == "md5":
            clauses.append("LOWER(b.md5) IN (" + ",".join("?" for _ in lst) + ")")
            params.extend(str(x).lower() for x in lst)
        else:
            return None
    if not clauses:
        return None
    return " AND ".join(clauses), params


def _donation_sql_filter(reglas):
    inc = [r for r in (reglas or {}).get("incluir") or [] if r]
    if not inc:
        return "", []
    parts, params = [], []
    for r in inc:
        got = _donation_rule_sql(r)
        if got is None:
            return "", []
        w, p = got
        parts.append("(" + w + ")")
        params.extend(p)
    return "(" + " OR ".join(parts) + ")", params


def _parse_udp_tracker(raw):
    s = str(raw or "").strip()
    if not s:
        return None
    if "://" in s:
        u = urllib.parse.urlparse(s)
        if u.scheme.lower() != "udp" or not u.hostname:
            return None
        return u.hostname, int(u.port or 80)
    if ":" in s:
        host, port = s.rsplit(":", 1)
        try:
            return host, int(port)
        except ValueError:
            return None
    return None


def _scrape_tracker(host, port, hashes, timeout=0.85):
    hs = [h.lower() for h in hashes if re.fullmatch(r"[0-9a-f]{40}", str(h).lower())]
    if not hs:
        return {}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        tx = random.randrange(0, 2 ** 31)
        s.sendto(struct.pack("!QII", 0x41727101980, 0, tx), (host, port))
        data, _ = s.recvfrom(1024)
        if len(data) < 16:
            return {}
        action, rtx, cid = struct.unpack("!IIQ", data[:16])
        if action != 0 or rtx != tx:
            return {}
        tx2 = random.randrange(0, 2 ** 31)
        packet = struct.pack("!QII", cid, 2, tx2) + b"".join(bytes.fromhex(h) for h in hs)
        s.sendto(packet, (host, port))
        data, _ = s.recvfrom(4096)
        if len(data) < 8:
            return {}
        action, rtx = struct.unpack("!II", data[:8])
        if action != 2 or rtx != tx2:
            return {}
        out = {}
        for i, h in enumerate(hs):
            off = 8 + i * 12
            if off + 12 > len(data):
                break
            se, _comp, _le = struct.unpack("!III", data[off:off + 12])
            out[h] = int(se)
        return out
    except Exception:  # noqa: BLE001 - scrape is best effort
        return {}
    finally:
        try:
            s.close()
        except Exception:
            pass


def _scrape_seeders(hashes, trackers=None, workers=12, timeout=0.85):
    """Ask UDP trackers for seeder counts (BEP 15); best effort, returns {btih: seeders}."""
    hs = list(dict.fromkeys(str(h).lower() for h in hashes if re.fullmatch(r"[0-9a-f]{40}", str(h).lower())))
    if not hs:
        return {}
    parsed = []
    for t in list(trackers or []) + DONATE_TRACKERS:
        p = _parse_udp_tracker(t)
        if p and p not in parsed:
            parsed.append(p)
    parsed = parsed[:4]
    if not parsed:
        return {}
    batches = [hs[i:i + 20] for i in range(0, len(hs), 20)]
    jobs = [(t, b) for t in parsed for b in batches]
    out = {}
    try:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(jobs)))) as ex:
            futs = [ex.submit(_scrape_tracker, t[0], t[1], b, timeout) for t, b in jobs]
            for f in as_completed(futs):
                try:
                    res = f.result()
                except Exception:
                    continue
                for h, n in res.items():
                    out[h] = max(n, out.get(h, 0))
    except Exception:  # noqa: BLE001
        pass
    return out


_SEEDER_CACHE = {}
_SEEDER_MD5_CACHE = {}
_SEEDER_LOCK = threading.RLock()
_SEEDER_TTL = 600
_SEEDER_UNKNOWN_TTL = 120
_SEEDER_MD5_TTL = 3600
_SEEDER_CACHE_MAX = 4096


def _seeders_trackers(cfg=None, app=None):
    raw = None
    if app is not None and isinstance(cfg, dict):
        raw = app.config_get(cfg, "catalog_trackers")
    elif isinstance(cfg, dict):
        raw = cfg.get("catalog_trackers") or cfg.get("catalogo_trackers")
    if isinstance(raw, str):
        raw = [x.strip() for x in re.split(r"[,;\s]+", raw) if x.strip()]
    return [str(x).strip() for x in (raw or []) if str(x).strip()]


def seeders_for_btihs(hashes, cfg=None, trackers=None, timeout=1.0):
    """Best-effort current seeder counts, cached briefly so repeated searches are cheap."""
    wanted = list(dict.fromkeys(str(h or "").strip().lower() for h in (hashes or [])
                                if re.fullmatch(r"[0-9a-f]{40}", str(h or "").strip().lower())))
    if not wanted:
        return {}
    now = time.time()
    out, missing = {}, []
    with _SEEDER_LOCK:
        for h in wanted:
            ent = _SEEDER_CACHE.get(h)
            if ent and ent[0] > now:
                out[h] = ent[1]
            else:
                missing.append(h)
    if missing:
        if trackers is None:
            app = None
            if cfg is None:
                try:
                    import unburned as app
                    cfg = app.config()
                except Exception:  # noqa: BLE001
                    app = None
            raw = _seeders_trackers(cfg, app)
        else:
            raw = list(trackers)
        got = _scrape_seeders(missing, trackers=raw, timeout=timeout)
        now = time.time()
        with _SEEDER_LOCK:
            for h in missing:
                val = got.get(h)
                ttl = _SEEDER_TTL if val is not None else _SEEDER_UNKNOWN_TTL
                _SEEDER_CACHE[h] = (now + ttl, val)
                out[h] = val
            if len(_SEEDER_CACHE) > _SEEDER_CACHE_MAX:
                for h in list(_SEEDER_CACHE)[:len(_SEEDER_CACHE) - _SEEDER_CACHE_MAX]:
                    _SEEDER_CACHE.pop(h, None)
    return out


def seeders_for_md5s(md5s, datos=None, cfg=None, snap=None):
    """Map book md5 -> {"btih", "seeders"} for search-result badges. Unknown stays None."""
    wanted = []
    seen = set()
    for md5 in md5s or []:
        key = str(md5 or "").strip().lower()
        if re.fullmatch(r"[0-9a-f]{32}", key) and key not in seen:
            seen.add(key)
            wanted.append(key)
    if not wanted:
        return {}
    app = None
    if cfg is None:
        try:
            import unburned as app
            cfg = app.config()
        except Exception:  # noqa: BLE001
            app = None
    now = time.time()
    mapping, missing = {}, []
    with _SEEDER_LOCK:
        for md5 in wanted:
            ent = _SEEDER_MD5_CACHE.get(md5)
            if ent and ent[0] > now:
                mapping[md5] = list(ent[1])
            else:
                missing.append(md5)
    if missing:
        if snap is None:
            try:
                snap = get_snapshot(datos, cfg)
            except Exception:  # noqa: BLE001
                snap = None
        got = snap.torrent_btihs_for_md5s(missing) if snap is not None else {}
        now = time.time()
        with _SEEDER_LOCK:
            for md5 in missing:
                hashes = tuple(got.get(md5) or ())
                ttl = _SEEDER_MD5_TTL if hashes else _SEEDER_UNKNOWN_TTL
                _SEEDER_MD5_CACHE[md5] = (now + ttl, hashes)
                mapping[md5] = list(hashes)
    all_hashes = list(dict.fromkeys(h for hs in mapping.values() for h in hs))
    counts = seeders_for_btihs(all_hashes, cfg=cfg)
    result = {}
    for md5, hashes in mapping.items():
        if not hashes:
            continue
        cand = [(h, counts.get(h)) for h in hashes]
        known = [x for x in cand if x[1] is not None]
        btih, count = max(known, key=lambda x: x[1]) if known else cand[0]
        result[md5] = {"btih": btih, "seeders": count}
    return result


def local_donate(reglas, bytes_presupuesto, tengo=None, datos=None, cfg=None, snap=None, inst="", auto=False,
                 min_seeders=None, max_seeders=None, evitar=None):
    """Pick cover blocks to volunteer from the local snapshot, honoring the user's content rules.

    With auto=True, sample torrents across the snapshot, ask UDP trackers for their seeder
    counts and prefer the ones that need seeders most. Otherwise filter books with the rules.
    min_seeders/max_seeders restrict auto picks to a known seeder range (used to replace a
    stalled torrent with one that is still under-seeded but has more seeders); evitar excludes
    hashes that already failed. Both are optional and leave the default picker unchanged.
    """
    import unburned as app
    import unburned_nucleo as fa
    datos = datos or _datos_root()
    cfg = cfg if cfg is not None else app.config()
    snap = snap or get_snapshot(datos, cfg)
    if snap is None:
        raise RuntimeError("sin catálogo local activo")
    reglas = reglas or {}
    auto_adult = bool(reglas.get("excluir_adultos"))
    if auto:
        exc = reglas.get("excluir") or []
        rules = fa.Reglas({"incluir": [], "excluir": exc, "siempre": []}, base=datos, permitir_archivos=False) if exc else None
    else:
        rules = fa.Reglas(reglas, base=datos, permitir_archivos=False) if any(reglas.get(k) for k in ("incluir", "excluir", "siempre")) else None
    ya = set()
    for x in tengo or []:
        s = str(x).lower()
        ya.add(s)
        ya.add(s.split(":", 1)[0])
    for x in evitar or []:
        ya.add(str(x).lower().split(":", 1)[0])
    presupuesto = int(bytes_presupuesto)
    if auto:
        max_candidates = max(300, min(2500, int(presupuesto / (64 * 1024 ** 2)) * 3 + 200))
    else:
        max_candidates = max(40, min(250, int(presupuesto / (128 * 1024 ** 2)) * 3 + 20))
    cand = {}
    deadline = time.time() + 8.0
    if auto:
        n_shards = max(1, len(getattr(snap, "_shard_paths", []) or [1]))
        per_shard = max(3, min(12, (max_candidates * 2) // n_shards + 1))
        rows_iter = snap.iter_torrent_rows(sample=per_shard, sample_seed=f"{inst}:{time.time_ns()}:{random.random()}", deadline=deadline)
    else:
        where, params = _donation_sql_filter(reglas)
        # Visit shards in the user's preferred languages first so a common language
        # fills the candidate list quickly without scanning the whole snapshot.
        shard_paths = None
        idiomas = set()
        for r in reglas.get("incluir") or []:
            if isinstance(r, dict) and r.get("idioma"):
                vs = r["idioma"] if isinstance(r["idioma"], list) else [r["idioma"]]
                idiomas.update(fa.norm(str(x)) for x in vs)
        all_shards = getattr(snap, "_shard_paths", None) or []
        if idiomas and all_shards:
            names = set(idiomas) | {_LANG_SHARD.get(c, c) for c in idiomas}
            pref = [p for p in all_shards if (p[0].get("id") or "").replace("lang-", "") in names]
            if pref:
                # A chosen language is a strong preference: the shards are already
                # split by language, so stay inside them instead of scanning all 158.
                shard_paths = pref
        rows_iter = None
    def _consume(rows_iter):
        it = iter(rows_iter)
        try:
            for row, raw, token in it:
                if len(cand) >= max_candidates or time.time() > deadline:
                    break
                if auto_adult or rules is not None:
                    cols = _donation_row_cols(row)
                    if auto_adult and _es_coleccion_adulta(cols[COLS.index("colecciones")]):
                        continue
                    if rules is not None and not rules.quiere(cols):
                        continue
                try:
                    raw_obj = json.loads(raw) if isinstance(raw, str) else raw
                except (TypeError, ValueError):
                    continue
                norm = _norm_entry(raw_obj, token)
                if not norm:
                    continue
                h = norm["btih"].lower()
                if h in ya or h in cand:
                    continue
                total = int(norm.get("bytes_torrent") or 0) or int(row.get("tamano") or 0)
                if total <= 0:
                    continue
                cand[h] = {"btih": h, "magnet": norm["magnet"], "ruta": norm["ruta"], "bytes_torrent": total,
                           "titulo": row.get("titulo") or "", "md5": row.get("md5") or "", "seeders": None}
                if len(cand) >= max_candidates:
                    break
        finally:
            try:
                it.close()
            except Exception:
                pass
    if auto:
        _consume(rows_iter)
    else:
        # Random-offset chunks: books in a shard are often clustered in a few huge
        # torrents, so a plain LIMIT returns almost no unique torrents.
        n_sh = len(shard_paths) if shard_paths is not None else len(all_shards or [1])
        rounds = 30 if n_sh <= 2 else 3
        chunk = 300 if n_sh <= 2 else max(30, min(160, 900 // n_sh))
        for rnd in range(rounds):
            if len(cand) >= max_candidates or time.time() > deadline:
                break
            _consume(snap.iter_torrent_rows(
                where=where, params=params, sample=chunk,
                sample_seed=f"{inst}:{time.time_ns()}:{random.random()}:{rnd}",
                shards=shard_paths, deadline=deadline))
    if not cand:
        return {"torrents": [], "bytes": 0, "auto": bool(auto)}

    if auto:
        # Sample the largest candidates for tracker scrape so the budget can be filled.
        pick = sorted(cand, key=lambda h: (-cand[h]["bytes_torrent"], h))[:700]
        trackers = list(cfg_get(cfg, "catalog_trackers") or [])
        for h in pick[:120]:
            mag = cand[h].get("magnet") or ""
            try:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(mag).query)
                trackers.extend(qs.get("tr", []))
            except Exception:
                pass
            if len(trackers) >= 6:
                break
        counts = _scrape_seeders(pick, trackers=trackers)
        for h, n in counts.items():
            if h in cand:
                cand[h]["seeders"] = n
        known_live = any(cand[h]["seeders"] and cand[h]["seeders"] > 0 for h in pick)
        if known_live:
            for h in list(cand):
                if cand[h]["seeders"] == 0 and h in pick:
                    cand.pop(h, None)
        if min_seeders is not None or max_seeders is not None:
            for h in list(cand):
                n = cand[h].get("seeders")
                if n is None or (min_seeders is not None and n < min_seeders) or (max_seeders is not None and n > max_seeders):
                    cand.pop(h, None)

    def _orden(x):
        if inst:
            return hashlib.sha1(f"{inst}:{x['btih']}".encode()).hexdigest()
        return x["btih"]

    if auto:
        any_known = any(x.get("seeders") is not None for x in cand.values())
        if any_known:
            ordered = sorted(cand.values(), key=lambda x: (x.get("seeders") is None, x.get("seeders") or 0, -int(x["bytes_torrent"]), _orden(x)))
        else:
            ordered = sorted(cand.values(), key=_orden)
    else:
        ordered = sorted(cand.values(), key=_orden)

    restantes = presupuesto
    out, total_out = [], 0
    for x in ordered:
        if restantes < 64 * 1024 ** 2:
            break
        total = int(x["bytes_torrent"])
        if total <= restantes and total <= DONATE_BLOCK * 4:
            item = dict(x, bloque=0, de=1, inicio=0, fin=total, bytes=total)
        else:
            de = max(1, (total + DONATE_BLOCK - 1) // DONATE_BLOCK)
            if inst:
                b = int(hashlib.sha1(f"{inst}:{x['btih']}".encode()).hexdigest()[:8], 16) % de
            else:
                b = int(x["btih"][:8], 16) % de
            inicio = b * DONATE_BLOCK
            fin = min(total, inicio + DONATE_BLOCK)
            item = dict(x, bloque=b, de=de, inicio=inicio, fin=fin, bytes=fin - inicio)
        if item["bytes"] > restantes:
            continue
        out.append(item)
        restantes -= item["bytes"]
        total_out += item["bytes"]
    return {"torrents": out, "bytes": total_out, "auto": bool(auto)}


def local_response(camino, cuerpo=None, datos=None, cfg=None):
    """Answer catalog API calls from the active local snapshot. Returns NO_LOCAL when not applicable."""
    import unburned as app
    cfg = cfg if cfg is not None else app.config()
    if (cfg_get(cfg, "catalog_source") or "nostr") == "http":
        return NO_LOCAL
    pubs = load_trusted_publishers(cfg, datos)
    if not pubs:
        return NO_LOCAL
    trusted = {p["pubkey_hex"] for p in pubs}
    paths, _reg = active_bundle_paths(datos, trusted=trusted)
    if not paths:
        return NO_LOCAL
    snap = get_snapshot(datos, cfg)
    if snap is None:
        return NO_LOCAL
    path = camino.split("?", 1)[0]
    if path == "/api/info":
        return snap.info()
    if path in ("/api/search", "/api/buscar"):
        q = camino.split("?", 1)[1] if "?" in camino else ""
        qs = urllib.parse.parse_qs(q)
        orden = (qs.get("orden") or [""])[0].lower()
        if orden not in ("seeders", "seeders_asc", "semillas", "semillas_asc"):
            return snap.search(q)
        try:
            page = max(1, int((qs.get("pagina") or ["1"])[0]))
        except ValueError:
            page = 1
        try:
            per = max(1, min(200, int((qs.get("por_pagina") or ["25"])[0])))
        except ValueError:
            per = 25
        desc = not orden.endswith("_asc")
        wide = dict(qs)
        wide["pagina"] = ["1"]
        wide["por_pagina"] = ["200"]
        wide_q = urllib.parse.urlencode({k: v[-1] for k, v in wide.items() if v})
        r = snap.search(wide_q)
        total = int(r.get("total") or 0)
        candidates = list(r.get("resultados") or [])
        start = (page - 1) * per
        paginate_after = total <= len(candidates)
        if paginate_after:
            sortable = candidates
        else:
            sortable = candidates[start:start + per]
            if not sortable:
                r = snap.search(q)
                sortable = list(r.get("resultados") or [])
        if sortable:
            counts = seeders_for_md5s([str(x.get("md5") or "").lower() for x in sortable],
                                      datos=datos, cfg=cfg, snap=snap)
            def skey(x):
                md5 = str(x.get("md5") or "").lower()
                ent = counts.get(md5)
                n = ent.get("seeders") if ent else None
                return (n is None, -(n or 0) if desc else (n or 0), md5)
            sortable.sort(key=skey)
        r["resultados"] = sortable[start:start + per] if paginate_after else sortable
        r["pagina"] = page
        r["por_pagina"] = per
        return r
    if path.startswith("/api/book/") or path.startswith("/api/libro/"):
        md5 = path.rstrip("/").rsplit("/", 1)[-1]
        item = snap.book(md5)
        if isinstance(item, dict) and not item.get("error") and item.get("torrents"):
            counts = seeders_for_btihs([_btih_from_entry(t) for t in item["torrents"]], cfg=cfg)
            for t in item["torrents"]:
                h = _btih_from_entry(t)
                if h and counts.get(h) is not None and t.get("seeders") is None:
                    t["seeders"] = counts[h]
        return item
    if path == "/api/identify":
        return snap.identify((cuerpo or {}).get("claves") or [])
    if path == "/api/neighbors":
        return {"libros": []}
    if path in ("/api/seeders", "/api/semillas"):
        qs = urllib.parse.parse_qs(camino.split("?", 1)[1] if "?" in camino else "")
        md5s = []
        for key in ("md5", "md5s"):
            for val in qs.get(key) or []:
                md5s.extend(x.strip().lower() for x in str(val).split(",") if x.strip())
        return seeders_for_md5s(md5s[:60], datos=datos, cfg=cfg, snap=snap)
    if path == "/api/plan" and cuerpo is not None:
        return build_local_plan(cuerpo.get("reglas") or {}, cuerpo.get("contenedores") or False,
                                cuerpo.get("piezas") or False, cuerpo.get("skip") or [],
                                datos=datos, cfg=cfg, snap=snap)
    return NO_LOCAL


def _resolve_dirs(seq, pub, datos=None):
    root = catalogs_root(datos)
    return os.path.join(root, pub, str(int(seq)))


class CatalogManager:
    """Manages trust, download/verify/activate/seed lifecycle and GC."""

    def __init__(self, cfg_fn, motor_fn, datos=None, log_fn=print, event=None):
        self.cfg_fn = cfg_fn
        self.motor_fn = motor_fn
        self.datos = datos or _datos_root()
        self.log = log_fn or (lambda *a: None)
        self.lock = threading.RLock()
        self.busy = False
        self.last_result = None
        self.last_check = 0
        self.relay_status = []
        self.nip65_status = []
        self.discovered_publishers = []
        self.discovery_checked_at = 0
        self.discovery_errors = []
        self.stop_event = event or threading.Event()

    def _cfg(self):
        return self.cfg_fn()

    def registry(self):
        return _load_json(registry_path(self.datos), {"publishers": {}, "active": None})

    def _save_registry(self, reg):
        _write_json_atomic(registry_path(self.datos), reg)

    def status(self):
        cfg = self._cfg()
        pubs = load_trusted_publishers(cfg, self.datos)
        reg = self.registry()
        pub_state = reg.get("publishers") or {}
        active_keys = [pk for pk in active_pubkeys(reg) if pub_state.get(pk)]
        active = pub_state.get(active_keys[0]) if active_keys else None
        pub_status = []
        for p in pubs:
            st = (reg.get("publishers") or {}).get(p["pubkey_hex"]) or {}
            pub_status.append({
                "pubkey_hex": p["pubkey_hex"], "npub": p["npub"], "label": p["label"],
                "sequence": st.get("sequence"), "manifest_sha256": st.get("manifest_sha256"),
                "created_at": st.get("created_at"), "source": st.get("source"),
                "last_seen_at": st.get("last_seen_at"),
            })
        motor = None
        try:
            motor = self.motor_fn(False)
        except Exception:  # noqa: BLE001
            motor = None
        handles = getattr(motor, "handles", {}) if motor else {}
        def _seeding(info):
            return bool(info and info.get("infohash") and info["infohash"].lower() in {str(k).lower() for k in handles})
        seeding = _seeding(active)
        active_publishers = []
        for pk in active_keys:
            info = pub_state.get(pk) or {}
            active_publishers.append({
                "publisher": info.get("publisher") or pk,
                "publisher_label": info.get("publisher_label") or "",
                "npub": info.get("npub"), "sequence": info.get("sequence"),
                "manifest_sha256": info.get("manifest_sha256"),
                "created_at": info.get("created_at"), "source": info.get("source"),
                "infohash": info.get("infohash"), "magnet": info.get("magnet"),
                "bundle": info.get("bundle"), "seeding": _seeding(info),
                "activated_at": info.get("activated_at"),
            })
        relays = self._effective_relays(cfg, pubs, self.registry())
        with self.lock:
            cached_discovered = list(self.discovered_publishers)
            discovery_checked_at = self.discovery_checked_at
            discovery_errors = list(self.discovery_errors)
            saved_relays = {row.get("relay"): dict(row) for row in self.relay_status if row.get("relay")}
            nip65_status = list(self.nip65_status)
        trusted_by_pk = {p["pubkey_hex"]: p for p in pubs}
        active_by_pk = {a["publisher"]: a for a in active_publishers}
        discovered = []
        for row in cached_discovered:
            item = dict(row)
            pk = item.get("pubkey_hex")
            pub = trusted_by_pk.get(pk)
            item["trusted"] = pk in trusted_by_pk
            if pub and not item.get("label"):
                item["label"] = pub.get("label") or ""
            st = pub_state.get(pk) or {}
            item["accepted_sequence"] = st.get("sequence")
            act = active_by_pk.get(pk)
            item["active"] = bool(act and act.get("sequence") == item.get("sequence") and
                                  act.get("manifest_sha256") == item.get("manifest_sha256"))
            discovered.append(item)
        relay_status = []
        for relay in relays:
            row = saved_relays.get(relay)
            relay_status.append(row or {
                "relay": relay, "ok": None, "error": None, "eose": False, "checked_at": None,
            })
        return {
            "source_mode": cfg_get(cfg, "catalog_source") or "nostr",
            "configured": bool(pubs),
            "trusted": pub_status,
            "relays": relays,
            "relay_status": relay_status,
            "nip65": nip65_status,
            "bootstrap_sources": bootstrap_sources(cfg, self.datos),
            "refresh_hours": _float_cfg(cfg_get(cfg, "catalog_refresh_hours"), 24).__int__() if _float_cfg(cfg_get(cfg, "catalog_refresh_hours"), 24).is_integer() else _float_cfg(cfg_get(cfg, "catalog_refresh_hours"), 24),
            "keep": int(_float_cfg(cfg_get(cfg, "catalog_keep"), 2)),
            "busy": self.busy,
            "last_result": self.last_result,
            "last_check": self.last_check,
            "active": None if not active else {
                "publisher": active.get("publisher"), "publisher_label": (active.get("publisher_label") or ""),
                "npub": active.get("npub"), "sequence": active.get("sequence"),
                "manifest_sha256": active.get("manifest_sha256"), "created_at": active.get("created_at"),
                "source": active.get("source"), "infohash": active.get("infohash"),
                "magnet": active.get("magnet"), "bundle": active.get("bundle"),
                "seeding": seeding, "activated_at": active.get("activated_at"),
            },
            "active_publishers": active_publishers,
            "merged": len(active_publishers) > 1,
            "discovered": discovered,
            "discovery_checked_at": discovery_checked_at,
            "discovery_errors": discovery_errors,
        }

    def discover_publishers(self, timeout=None):
        """Refresh the untrusted publisher proposal list from current announcements.

        Discovery never modifies trust: UI/API users must explicitly trust a key,
        after which refresh() verifies and activates its signed snapshot.
        """
        cfg = self._cfg()
        if (cfg_get(cfg, "catalog_source") or "nostr") == "http":
            return {"ok": False, "error": "fuente configurada: solo HTTP",
                    "discovered": list(self.discovered_publishers)}
        pubs = load_trusted_publishers(cfg, self.datos)
        relays = self._effective_relays(cfg, pubs, self.registry())
        relays = [normalize_relay(r) for r in relays if r]
        if not relays:
            relays = [normalize_relay(r) for r in DEFAULT_RELAYS]
        details = {}
        errors = []
        t = _float_cfg(cfg_get(cfg, "catalog_nostr_timeout"), 6) if timeout is None else _float_cfg(timeout, 6)
        try:
            announced, derr = discover_catalog_publishers(relays, timeout=t, details=details)
            errors.extend(derr or [])
        except Exception as exc:  # noqa: BLE001 - discovery is optional
            announced, msg = {}, str(exc) or exc.__class__.__name__
            errors.append(msg)
        self._record_relay_status(relays, details)
        trusted = {p["pubkey_hex"]: p for p in pubs}
        reg = self.registry()
        pub_state = reg.get("publishers") or {}
        rows = []
        for pk, ann in announced.items():
            st = pub_state.get(pk) or {}
            pub = trusted.get(pk) or {}
            seq = ann.get("sequence")
            matches_active = bool(
                st.get("sequence") is not None and int(st["sequence"]) == int(seq or 0) and
                st.get("manifest_sha256") == ann.get("manifest_sha256")
            )
            rows.append({
                "pubkey_hex": pk,
                "npub": ann.get("npub") or cp.npub_encode(pk),
                "label": pub.get("label") or "",
                "sequence": seq,
                "manifest_sha256": ann.get("manifest_sha256"),
                "infohash": ann.get("infohash"),
                "magnet": ann.get("magnet"),
                "size": ann.get("size"),
                "files_count": len(ann.get("files") or []),
                "trackers": ann.get("trackers") or [],
                "mirrors": ann.get("mirrors") or [],
                "created_at": ann.get("created_at"),
                "event_id": ann.get("event_id"),
                "notes": ann.get("notes") or "",
                "relays": ann.get("relays") or [],
                "trusted": pk in trusted,
                "active": matches_active,
                "accepted_sequence": st.get("sequence"),
            })
        rows.sort(key=lambda r: (not r["trusted"], not r["active"], -(r.get("created_at") or 0), r["npub"]))
        now = int(time.time())
        with self.lock:
            self.discovered_publishers = rows
            self.discovery_checked_at = now
            self.discovery_errors = errors
        return {"ok": True, "discovered": rows, "relays": relays, "errors": errors, "checked_at": now}

    def ensure_seeding(self):
        """Restart seeding for all active snapshots and their previous fallbacks."""
        reg = self.registry()
        pubs_state = reg.get("publishers") or {}
        jobs = []
        for base in active_pubkeys(reg):
            for key in (base, f"{base}:previous"):
                info = pubs_state.get(key)
                if not info:
                    continue
                if not info.get("infohash") or not info.get("magnet") or not info.get("bundle"):
                    continue
                jobs.append((key, info))
        if not jobs:
            return
        try:
            m = self.motor_fn(True)
        except Exception:  # noqa: BLE001
            return
        seen = set()
        for _pub, info in jobs:
            key = (info.get("infohash"), info.get("bundle"))
            if key in seen:
                continue
            seen.add(key)
            self._seed_bundle(m, info)

    def _seed_bundle(self, m, info):
        bundle = info.get("bundle")
        root = catalogs_root(self.datos)
        path = bundle if os.path.isabs(bundle) else os.path.join(root, bundle or "")
        manifest_path = os.path.join(path, "manifest.json") if path else ""
        if not manifest_path or not os.path.isfile(manifest_path):
            return
        src_bundle = os.path.normpath(path)
        torrent_bytes = None
        archivos = None
        try:
            manifest = _load_json(manifest_path, {})
            wanted = _wanted_shard_tokens(self._cfg()) or None
            archivos = cp.bundle_required_paths(manifest, wanted) if manifest.get("catalog", {}).get("shards") else None
        except Exception:  # noqa: BLE001
            archivos = None
        try:
            cfg = self._cfg()
            torrent_bytes = None
            torrent_path = os.path.normpath(path) + ".torrent"
            if os.path.isfile(torrent_path) and info.get("infohash"):
                try:
                    import libtorrent as lt
                    candidate = open(torrent_path, "rb").read()
                    if str(lt.torrent_info(candidate).info_hash()).lower() == info["infohash"].lower():
                        torrent_bytes = candidate
                except Exception:
                    torrent_bytes = None
            if torrent_bytes is None:
                raw, ih, _magnet = build_catalog_torrent(
                    src_bundle, (), trackers=configured_trackers(cfg),
                    dht_nodes=configured_dht_nodes(cfg),
                )
                if info.get("infohash") and ih.lower() == info["infohash"].lower():
                    torrent_bytes = raw
        except Exception as exc:  # noqa: BLE001
            self.log(f"Catálogo: no pude reconstruir el torrent para sembrar: {exc}")
        try:
            m.agregar_catalogo(info.get("infohash"), info.get("magnet"),
                               os.path.dirname(os.path.normpath(path)), info.get("bundle_name") or os.path.basename(path),
                               torrent_bytes=torrent_bytes, archivos=archivos)
        except Exception as exc:  # noqa: BLE001
            self.log(f"Catálogo: no pude sembrar {info.get('bundle')}: {exc}")

    def _download_torrent(self, announcement, dest_root, timeout, wanted_shards=None):
        m = self.motor_fn(True)
        h = announcement["infohash"].lower()
        bundle_name = cp.bundle_name(announcement["pubkey"], announcement["sequence"])
        bundle_dir = os.path.join(dest_root, bundle_name)
        deadline = time.time() + timeout
        last_progress = -1
        last_move = time.time()
        if wanted_shards:
            # Phase 1: fetch only manifest.json, then compute which shards the
            # subscriber wants and narrow file priorities before downloading them.
            m.agregar_catalogo(h, announcement["magnet"], dest_root, bundle_name,
                               archivos=["manifest.json"])
            manifest_path = os.path.join(bundle_dir, "manifest.json")
            while time.time() < deadline and not self.stop_event.is_set():
                st = m.estado_catalogo(h)
                if st.get("complete") and os.path.isfile(manifest_path):
                    break
                prog = st.get("progress") or 0
                if prog != last_progress:
                    last_progress, last_move = prog, time.time()
                    deadline = max(deadline, time.time() + timeout)
                if time.time() - last_move > max(10, timeout / 3):
                    break
                time.sleep(0.5)
            else:
                st = {}
            if self.stop_event.is_set() or not os.path.isfile(manifest_path):
                try:
                    m.quitar(h)
                except Exception:  # noqa: BLE001
                    pass
                shutil.rmtree(dest_root, ignore_errors=True)
                return False
            try:
                manifest = _load_json(manifest_path, {})
                cp.validate_manifest_fields(manifest)
                required = cp.bundle_required_paths(manifest, wanted_shards)
            except Exception:  # noqa: BLE001
                try:
                    m.quitar(h)
                except Exception:  # noqa: BLE001
                    pass
                shutil.rmtree(dest_root, ignore_errors=True)
                return False
            m.agregar_catalogo(h, announcement["magnet"], dest_root, bundle_name, archivos=required)
            last_progress = -1
            last_move = time.time()
            deadline = time.time() + timeout
        else:
            m.agregar_catalogo(h, announcement["magnet"], dest_root, bundle_name)
        while time.time() < deadline and not self.stop_event.is_set():
            st = m.estado_catalogo(h)
            if st.get("complete"):
                return True
            prog = st.get("progress") or 0
            if prog != last_progress:
                last_progress, last_move = prog, time.time()
                deadline = max(deadline, time.time() + timeout)
            if time.time() - last_move > max(10, timeout / 3):
                break
            time.sleep(0.5)
        try:
            m.quitar(h)
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(dest_root, ignore_errors=True)
        return False

    def _gc(self, keep):
        """Delete snapshots older than the retained count, never the active or previous fallback."""
        reg = self.registry()
        keep = max(1, int(keep))
        active_pub = reg.get("active")
        root = catalogs_root(self.datos)
        pubs = reg.get("publishers") or {}
        for pub in (os.listdir(root) if os.path.isdir(root) else []):
            pdir = os.path.join(root, pub)
            if not os.path.isdir(pdir) or len(pub) != 64 or not re.fullmatch(r"[0-9a-f]{64}", pub):
                continue
            seqs = []
            for name in os.listdir(pdir):
                if name.isdigit():
                    seqs.append(int(name))
            seqs.sort(reverse=True)
            protected = set()
            for key in (pub, f"{pub}:previous"):
                info = pubs.get(key) or {}
                if info.get("sequence") is not None:
                    protected.add(int(info["sequence"]))
            # Always keep the newest `keep` snapshots plus the protected active/previous ones.
            keep_set = protected | set(seqs[:keep])
            for seq in seqs:
                if seq not in keep_set:
                    shutil.rmtree(os.path.join(pdir, str(seq)), ignore_errors=True)

    def reconcile_trust(self):
        """Drop actors that are no longer trusted from the active set and stop seeding them."""
        cfg = self._cfg()
        pubs = load_trusted_publishers(cfg, self.datos)
        trusted = {p["pubkey_hex"] for p in pubs}
        reg = self.registry()
        current = active_pubkeys(reg)
        removed = [pk for pk in current if pk not in trusted]
        kept = [pk for pk in current if pk in trusted]
        # Also catch a legacy registry whose active pointer was not listed in actives.
        legacy_active = reg.get("active")
        if legacy_active and legacy_active not in trusted and legacy_active not in removed:
            removed.append(legacy_active)
        if not removed and reg.get("actives") == kept and (reg.get("active") in kept or (not kept and not reg.get("active"))):
            return
        reg["actives"] = kept
        reg["active"] = kept[0] if kept else None
        self._save_registry(reg)
        if not removed:
            return
        try:
            m = self.motor_fn(False)
            pubs_state = reg.get("publishers") or {}
            if m:
                for pk in removed:
                    for key in (pk, f"{pk}:previous"):
                        info = pubs_state.get(key) or {}
                        if info.get("infohash"):
                            try:
                                m.quitar(info["infohash"].lower())
                            except Exception:  # noqa: BLE001
                                pass
        except Exception:  # noqa: BLE001
            pass

    def _effective_relays(self, cfg, pubs, reg):
        """Seed/configured relays plus cached NIP-65 write relays (deduped)."""
        out = []
        for relay in configured_relays(cfg):
            if relay not in out:
                out.append(relay)
        relay_lists = reg.get("relay_lists") or {}
        for pub in pubs:
            cached = (relay_lists.get(pub["pubkey_hex"]) or {}).get("relays") or []
            for relay in cached:
                try:
                    relay = normalize_relay(relay)
                except Exception:  # noqa: BLE001
                    relay = ""
                if relay and relay not in out:
                    out.append(relay)
        for relay in reg.get("relays_last_good") or []:
            if relay and relay not in out:
                out.append(relay)
        return out

    def _resolve_relays(self, cfg, pubs):
        """Resolve publisher relays: optional NIP-65 discovery with cached fallback."""
        seed = configured_relays(cfg)
        reg = self.registry()
        reg.setdefault("relay_lists", {})
        nip_details = {}
        nip_errors = []
        discovered = {}
        if configured_bool(cfg, "catalog_nip65", True) and seed and pubs:
            timeout = _float_cfg(
                cfg_get(cfg, "catalog_nip65_timeout") or cfg_get(cfg, "catalog_nostr_timeout"), 6)
            try:
                discovered, nip_errors = discover_relay_lists(
                    seed, [p["pubkey_hex"] for p in pubs], timeout=timeout, details=nip_details)
            except Exception as exc:  # noqa: BLE001 - discovery is optional
                discovered, nip_errors = {}, [str(exc) or exc.__class__.__name__]
        changed = False
        now = int(time.time())
        status = []
        resolved = []
        for pub in pubs:
            pk = pub["pubkey_hex"]
            got = discovered.get(pk)
            relay_list = (got or {}).get("relays") or []
            source = "nip65" if got is not None else "cache"
            if got is not None and relay_list:
                if (reg["relay_lists"].get(pk) or {}).get("relays") != relay_list:
                    reg["relay_lists"][pk] = {
                        "relays": relay_list, "updated_at": now,
                        "created_at": got.get("created_at"), "event_id": got.get("event_id"),
                    }
                    changed = True
            elif got is not None:
                # A valid kind 10002 with no write relays is meaningful: don't keep
                # using stale cached relays for this publisher.
                if reg["relay_lists"].get(pk) != {"relays": [], "updated_at": now}:
                    reg["relay_lists"][pk] = {"relays": [], "updated_at": now}
                    changed = True
            cached_one = (reg["relay_lists"].get(pk) or {}).get("relays") or []
            chosen = relay_list if got is not None else cached_one
            status.append({
                "publisher": pk, "label": pub["label"], "npub": pub["npub"],
                "relays": chosen, "source": source if chosen else "none",
                "found": got is not None, "error": None,
                "checked_at": now,
            })
            for relay in chosen:
                if relay not in resolved:
                    resolved.append(relay)
        # Announcement queries try publisher relays first, then configured seeds
        # and last-known-good relays. A valid NIP-65 list with no write relays must
        # not resurrect stale relays cached for that publisher.
        ordered = list(resolved)
        for relay in seed:
            if relay not in ordered:
                ordered.append(relay)
        for relay in reg.get("relays_last_good") or []:
            if relay and relay not in ordered:
                ordered.append(relay)
        if changed:
            reg["updated_at"] = now
            self._save_registry(reg)
        with self.lock:
            self.nip65_status = status
        return ordered, nip_errors, nip_details

    def _bootstrap_candidates(self, sources):
        manifest_dirs = []
        for source in sources or []:
            src = os.path.expanduser(str(source or "").strip())
            if not src:
                continue
            if os.path.isfile(os.path.join(src, "manifest.json")):
                manifest_dirs.append(src)
                continue
            if not os.path.isdir(src):
                continue
            for root, dirs, files in os.walk(src):
                dirs[:] = sorted(d for d in dirs if not d.startswith("."))
                if "manifest.json" in files:
                    manifest_dirs.append(root)
                    dirs[:] = []
        best = {}
        errors = []
        reg_pubs = self.registry().get("publishers") or {}
        for bdir in manifest_dirs:
            try:
                # Fast path: a manifest already accepted in state was fully
                # verified on activation. Re-hashing a multi-GB bundle on every
                # restart would block the app; verify the manifest signature and
                # file sizes, and fall back to full hashing when anything is new.
                with open(os.path.join(bdir, "manifest.json"), "rb") as fh:
                    raw = fh.read()
                digest = hashlib.sha256(raw).hexdigest()
                manifest = json.loads(raw.decode("utf-8"))
                cp.validate_manifest_fields(manifest)
                cp.verify_manifest(manifest)
                pub = normalize_publisher(manifest["publisher"])
                st = reg_pubs.get(pub["pubkey_hex"]) or {}
                migrated = False
                if (st.get("manifest_sha256") == digest and
                        st.get("sequence") is not None and
                        int(st["sequence"]) == int(manifest["sequence"])):
                    try:
                        for entry in manifest["files"]:
                            full = _safe_rel(entry["path"], bdir)
                            if not os.path.isfile(full) or os.path.getsize(full) != entry["size"]:
                                raise ProtocolError(f"missing bundle file: {entry['path']}")
                        migrated = True
                    except Exception:
                        migrated = False
                if not migrated:
                    manifest, raw, digest = cp.verify_bundle(bdir)
                    pub = normalize_publisher(manifest["publisher"])
                best_key = pub["pubkey_hex"]
                seq = int(manifest["sequence"])
                old = best.get(best_key)
                if old is None or seq > old[0]["sequence"] or (
                        seq == old[0]["sequence"] and digest == old[2] and
                        str(manifest.get("created_at") or "") > str(old[0].get("created_at") or "")):
                    best[best_key] = (manifest, raw, digest, os.path.normpath(bdir), pub)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{bdir}: {exc}")
        return best, errors

    def bootstrap(self):
        """Trust and activate locally provided signed bundle(s) (tier 0).

        Sources are `catalogo_bootstrap`/`UNBURNED_CATALOG_BOOTSTRAP` paths plus
        `data/catalogs/bootstrap`. A bundle is only activated after full signature
        and manifest verification; the verified publisher is then persisted in
        `data/trusted_publishers.json`.
        """
        try:
            cfg = self._cfg()
            if (cfg_get(cfg, "catalog_source") or "nostr") == "http":
                return {"ok": False, "error": "fuente configurada: solo HTTP"}
            sources = bootstrap_sources(cfg, self.datos)
            if not sources:
                return {"ok": False, "error": "sin fuentes de arranque"}
            best, errors = self._bootstrap_candidates(sources)
            if not best:
                return {"ok": False, "error": errors[0] if errors else "sin snapshots válidos",
                        "errors": errors}
            reg = self.registry()
            reg.setdefault("publishers", {})
            activated = []
            root = catalogs_root(self.datos)
            def _boot_rank(item):
                manifest = item[0]
                try:
                    created = float(manifest.get("created_at") or 0)
                except (TypeError, ValueError):
                    created = 0.0
                try:
                    seq = int(manifest.get("sequence") or 0)
                except (TypeError, ValueError):
                    seq = 0
                return (created, seq)
            winner_pk = max(best.items(), key=lambda kv: _boot_rank(kv[1]))[0]
            for pk, (manifest, raw, digest, bdir, pub) in best.items():
                trust_publisher_file(self.datos, pub)
                # Copy external bootstrap dirs into our catalog root so GC and
                # relative state paths never touch user-managed source files.
                try:
                    if os.path.commonpath([os.path.abspath(bdir), os.path.abspath(root)]) != os.path.abspath(root):
                        dest = os.path.join(root, "bootstrap", cp.bundle_name(pk, int(manifest["sequence"])))
                        if not os.path.isfile(os.path.join(dest, "manifest.json")):
                            os.makedirs(os.path.dirname(dest), exist_ok=True)
                            shutil.copytree(bdir, dest)
                        bdir = dest
                except ValueError:
                    pass
                state = reg["publishers"].get(pk) or {}
                seq = int(manifest["sequence"])
                if state.get("sequence") is not None:
                    if seq < int(state["sequence"]):
                        errors.append(f"{pub['label']}: secuencia {seq} anterior a {state['sequence']}")
                        continue
                    if seq == int(state["sequence"]) and digest != state.get("manifest_sha256"):
                        errors.append(f"{pub['label']}: manifiesto en conflicto para la secuencia {seq}")
                        continue
                    if seq == int(state["sequence"]) and state.get("manifest_sha256") == digest:
                        path = state.get("bundle") or bdir
                        full = path if os.path.isabs(path) else os.path.join(catalogs_root(self.datos), path)
                        if os.path.isdir(full) and os.path.isfile(os.path.join(full, "manifest.json")):
                            self.ensure_seeding()
                            activated.append({"publisher": pk, "label": pub["label"],
                                              "sequence": seq, "manifest_sha256": digest,
                                              "bundle": state.get("bundle")})
                            continue
                # Reconstruct the deterministic torrent from verified files.
                try:
                    raw_torrent, ih, magnet = build_catalog_torrent(
                        bdir, (), trackers=configured_trackers(cfg),
                        dht_nodes=configured_dht_nodes(cfg))
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{bdir}: {exc}")
                    continue
                ann = {
                    "pubkey": pk, "sequence": seq, "manifest_sha256": digest,
                    "infohash": ih, "magnet": magnet, "mirrors": [],
                }
                # Keep external bootstrap dirs intact by referencing them absolutely.
                new_state = self._activate(reg, pub, ann, manifest, bdir, "bootstrap", state)
                activated.append({"publisher": pk, "label": pub["label"], "sequence": seq,
                                  "manifest_sha256": digest, "bundle": new_state["bundle"],
                                  "infohash": ih})
                reg = self.registry()
                try:
                    m = self.motor_fn(True)
                    self._seed_bundle(m, new_state)
                except Exception as exc:  # noqa: BLE001
                    self.log(f"Catálogo: arranque sin siembra inmediata: {exc}")
            if not activated:
                return {"ok": False, "error": errors[0] if errors else "snapshot ya aceptado",
                        "errors": errors}
            reg = self.registry()
            pubs_state = reg.get("publishers") or {}
            ordered = [winner_pk] if winner_pk in pubs_state else []
            for item in load_trusted_publishers(cfg, self.datos):
                pk = item["pubkey_hex"]
                if pk not in ordered and (pubs_state.get(pk) or {}).get("bundle"):
                    ordered.append(pk)
            for pk in active_pubkeys(reg):
                if pk not in ordered and (pubs_state.get(pk) or {}).get("bundle"):
                    ordered.append(pk)
            reg["actives"] = ordered
            reg["active"] = ordered[0] if ordered else None
            self._save_registry(reg)
            self.ensure_seeding()
            return {"ok": True, "activated": activated, "errors": errors}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def refresh(self, force=False):
        with self.lock:
            if self.busy:
                return {"ok": False, "error": "ya comprobando"}
            self.busy = True
        try:
            cfg = self._cfg()
            result = self._refresh_inner(cfg)
            self.last_result = result
            self.last_check = time.time()
            return result
        finally:
            with self.lock:
                self.busy = False

    def _existing_valid(self, pk, state, wanted_shards=None):
        if not state or not state.get("bundle") or state.get("sequence") is None:
            return None
        root = catalogs_root(self.datos)
        bundle = state["bundle"]
        path = bundle if os.path.isabs(bundle) else os.path.join(root, bundle)
        if not os.path.isfile(os.path.join(path, "manifest.json")):
            return None
        try:
            manifest, raw, digest = cp.verify_bundle(
                path, state.get("manifest_sha256"), pk, None, wanted_shards=wanted_shards)
            if int(manifest["sequence"]) != int(state["sequence"]):
                return None
            return manifest, raw, digest, path
        except ProtocolError:
            return None

    def _activate(self, reg, pub, ann, manifest, bundle_dir, source, old_state=None):
        pk = pub["pubkey_hex"]
        old = dict(old_state or {})
        prev_seq = old.get("sequence")
        root = os.path.abspath(catalogs_root(self.datos))
        target = os.path.abspath(bundle_dir)
        try:
            inside = os.path.commonpath([target, root]) == root
        except ValueError:
            inside = False
        rel_bundle = (os.path.relpath(target, root).replace(os.sep, "/")
                      if inside else target)
        new_state = {
            "publisher": pk, "publisher_label": pub["label"], "npub": pub["npub"],
            "sequence": ann["sequence"], "manifest_sha256": ann["manifest_sha256"],
            "created_at": manifest.get("created_at"), "source": source,
            "infohash": ann["infohash"], "magnet": ann["magnet"], "bundle": rel_bundle,
            "bundle_name": os.path.basename(os.path.normpath(bundle_dir)),
            "previous": False, "previous_sequence": prev_seq if old.get("bundle") else None,
            "activated_at": int(time.time()), "last_seen_at": int(time.time()),
        }
        if old.get("bundle") and old.get("bundle") != rel_bundle:
            old["previous"] = True
            old["last_seen_at"] = int(time.time())
            reg["publishers"][f"{pk}:previous"] = old
        reg["publishers"][pk] = new_state
        actives = [x for x in (reg.get("actives") or ([reg.get("active")] if reg.get("active") else [])) if x]
        if pk not in actives:
            actives.append(pk)
        reg["actives"] = actives
        if not reg.get("active") or reg.get("active") not in reg["publishers"]:
            reg["active"] = pk
        reg["updated_at"] = int(time.time())
        self._save_registry(reg)
        return new_state

    def _record_relay_status(self, relays, details):
        """Persist the per-relay diagnostics from the latest discovery pass."""
        checked_at = int(time.time())
        rows = []
        for relay in relays:
            info = (details or {}).get(relay) or {}
            rows.append({
                "relay": relay,
                "ok": info.get("ok") if isinstance(info.get("ok"), bool) else None,
                "error": info.get("error"),
                "eose": bool(info.get("eose")),
                "checked_at": info.get("checked_at") or (checked_at if info else None),
            })
        with self.lock:
            self.relay_status = rows

    def _refresh_inner(self, cfg):
        pubs = load_trusted_publishers(cfg, self.datos)
        if (cfg_get(cfg, "catalog_source") or "nostr") == "http":
            return {"ok": False, "error": "fuente configurada: solo HTTP"}
        if not pubs:
            self.reconcile_trust()
            return {"ok": False, "error": "sin editores de confianza"}
        # Drop actors that were removed from trust before merging fresh results.
        self.reconcile_trust()
        reg = self.registry()
        pub_state = reg.get("publishers") or {}
        relays, nip_errors, _nip_details = self._resolve_relays(cfg, pubs)
        self.log(f"Catálogo: consultando {len(relays)} relay(s) Nostr…")
        relay_details = {}
        errors = list(nip_errors)
        try:
            announcements, discovery_errors = discover(
                relays, [p["pubkey_hex"] for p in pubs],
                timeout=float(cfg_get(cfg, "catalog_nostr_timeout") or 6),
                details=relay_details,
            )
            errors.extend(discovery_errors or [])
        except Exception as exc:  # noqa: BLE001 - fall back to cached snapshots
            announcements, errors = {}, errors + [str(exc) or exc.__class__.__name__]
        finally:
            self._record_relay_status(relays, relay_details)
        reg = self.registry()
        ok_relays = [r for r in relays if (relay_details.get(r) or {}).get("ok")]
        if ok_relays and reg.get("relays_last_good") != ok_relays[:20]:
            reg["relays_last_good"] = ok_relays[:20]
            self._save_registry(reg)
        reg.setdefault("publishers", {})
        last_error = None
        outdated_only = False
        wanted = _wanted_shard_tokens(cfg) or None
        valid_pks = []
        updated_pks = []
        for pub in pubs:
            pk = pub["pubkey_hex"]
            state = reg["publishers"].get(pk) or {}
            existing = self._existing_valid(pk, state, wanted)
            ann = announcements.get(pk)
            # Reject sequence rollback and equivocation for the accepted sequence.
            if ann and state and state.get("sequence") is not None:
                same_manifest = ann.get("manifest_sha256") == state.get("manifest_sha256")
                if int(ann["sequence"]) < int(state["sequence"]) or (
                        int(ann["sequence"]) == int(state["sequence"]) and not same_manifest):
                    outdated_only = True
                    last_error = "anuncio antiguo (rollback rechazado)"
                    ann = None
            if existing is not None and (ann is None or (
                    int(ann["sequence"]) == int(state.get("sequence")) and
                    ann.get("manifest_sha256") == state.get("manifest_sha256"))):
                # This publisher is already at the announced verified snapshot.
                valid_pks.append(pk)
                continue
            if not ann:
                if existing is None:
                    last_error = last_error or "sin anuncio en los relays"
                else:
                    valid_pks.append(pk)
                continue
            if ann["pubkey"] != pk:
                last_error = "el anuncio no es del editor de confianza"
                if existing is not None:
                    valid_pks.append(pk)
                continue
            dest_root = _resolve_dirs(ann["sequence"], pk, self.datos)
            bundle_name = cp.bundle_name(pk, ann["sequence"])
            bundle_dir = os.path.join(dest_root, bundle_name)
            source = "torrent"
            verified = None
            state_for_chain = None
            if state.get("sequence") is not None and state.get("manifest_sha256"):
                # The chain is anchored by the last accepted manifest. Even if the old
                # bundle was deleted or is corrupt, a newer snapshot must still chain
                # from what we accepted, and sequence rollback must be rejected.
                state_for_chain = {"sequence": int(state["sequence"]),
                                   "manifest_sha256": state["manifest_sha256"]}
            # 1) already downloaded but not yet activated?
            if os.path.isdir(bundle_dir):
                try:
                    manifest, raw, digest = cp.verify_bundle(
                        bundle_dir, ann["manifest_sha256"], pk, state_for_chain, wanted_shards=wanted)
                    if int(manifest["sequence"]) != int(ann["sequence"]):
                        raise ProtocolError("announcement/manifest sequence mismatch")
                    verified = (manifest, raw, digest)
                except ProtocolError as exc:
                    shutil.rmtree(bundle_dir, ignore_errors=True)
                    last_error = str(exc)
            # 2) torrent via existing session
            if verified is None:
                try:
                    got = self._download_torrent(ann, dest_root,
                                                 float(cfg_get(cfg, "catalog_torrent_timeout") or 30),
                                                 wanted_shards=wanted)
                    if got and os.path.isdir(bundle_dir):
                        manifest, raw, digest = cp.verify_bundle(
                            bundle_dir, ann["manifest_sha256"], pk, state_for_chain, wanted_shards=wanted)
                        if int(manifest["sequence"]) != int(ann["sequence"]):
                            raise ProtocolError("announcement/manifest sequence mismatch")
                        verified = (manifest, raw, digest)
                except Exception as exc:  # noqa: BLE001
                    last_error = str(exc)
            # 3) HTTP mirror fallback, then seed the completed files
            if verified is None:
                source = "http"
                try:
                    os.makedirs(dest_root, exist_ok=True)
                    bundle_dir = download_http_bundle(ann, dest_root,
                                                      timeout=float(cfg_get(cfg, "catalog_http_timeout") or 90),
                                                      wanted_shards=wanted)
                    manifest, raw, digest = cp.verify_bundle(
                        bundle_dir, ann["manifest_sha256"], pk, state_for_chain, wanted_shards=wanted)
                    if int(manifest["sequence"]) != int(ann["sequence"]):
                        raise ProtocolError("announcement/manifest sequence mismatch")
                    verified = (manifest, raw, digest)
                except Exception as exc:  # noqa: BLE001
                    last_error = str(exc)
                    shutil.rmtree(bundle_dir, ignore_errors=True)
            if verified is None:
                # A refresh failure never deletes the working catalog for this publisher.
                if existing is not None:
                    valid_pks.append(pk)
                continue
            manifest, raw, digest = verified
            new_state = self._activate(reg, pub, ann, manifest, bundle_dir, source, state)
            self._gc(int(_float_cfg(cfg_get(cfg, "catalog_keep"), 2)))
            # Seed the newly activated snapshot in the same session as books.
            try:
                m = self.motor_fn(True)
                info = dict(new_state)
                archivos = cp.bundle_required_paths(manifest, wanted) if manifest.get("catalog", {}).get("shards") else None
                if source == "http":
                    tb = None
                    try:
                        candidate, ih, _mag = build_catalog_torrent(bundle_dir, ann.get("mirrors") or ())
                        if ih.lower() == ann["infohash"].lower():
                            tb = candidate
                    except Exception:  # noqa: BLE001
                        pass
                    m.agregar_catalogo(ann["infohash"], ann["magnet"], dest_root,
                                       bundle_name, torrent_bytes=tb, archivos=archivos)
                else:
                    self._seed_bundle(m, info)
            except Exception as exc:  # noqa: BLE001
                self.log(f"Catálogo: no pude sembrarlo: {exc}")
            self.log(f"Catálogo activo: {pub['label']} secuencia {ann['sequence']} ({source})")
            valid_pks.append(pk)
            updated_pks.append(pk)
        # Preserve trust-list priority, regardless of which publisher updated today.
        trusted_order = [pub["pubkey_hex"] for pub in pubs]
        ordered = []
        for pk in trusted_order:
            if pk in valid_pks and pk not in ordered:
                ordered.append(pk)
        reg = self.registry()
        reg["actives"] = ordered
        reg["active"] = ordered[0] if ordered else None
        self._save_registry(reg)
        if ordered:
            primary = ordered[0]
            st = (reg.get("publishers") or {}).get(primary) or {}
            result = {
                "ok": True, "publisher": primary, "sequence": st.get("sequence"),
                "source": st.get("source"), "manifest_sha256": st.get("manifest_sha256"),
                "infohash": st.get("infohash"), "bundle": st.get("bundle"),
                "relay_errors": errors, "active_publishers": ordered,
            }
            if updated_pks:
                result["updated"] = updated_pks
            else:
                result["unchanged"] = True
            self.ensure_seeding()
            return result
        self.reconcile_trust()
        if outdated_only:
            return {"ok": False, "error": "anuncio antiguo (rollback rechazado)", "relay_errors": errors}
        return {"ok": False, "error": last_error or "ningún snapshot válido", "relay_errors": errors}

    def loop(self):
        """Periodic refresh thread; never deletes a working catalog when refresh fails."""
        self.reconcile_trust()
        try:
            boot = self.bootstrap()
            if boot.get("ok"):
                for row in boot.get("activated") or []:
                    self.log(f"Catálogo de arranque activo: {row.get('label')} secuencia {row.get('sequence')}")
        except Exception as exc:  # noqa: BLE001 - local bootstrap is optional
            self.log(f"Catálogo de arranque: {exc}")
        try:
            self.discover_publishers()
        except Exception as exc:  # noqa: BLE001 - discovery is optional
            self.log(f"Catálogo: descubrimiento: {exc}")
        self.ensure_seeding()
        while not self.stop_event.is_set():
            try:
                cfg = self._cfg()
                self.reconcile_trust()
                hours = _float_cfg(cfg_get(cfg, "catalog_refresh_hours"), 24)
                pubs = load_trusted_publishers(cfg, self.datos)
                if pubs and (cfg_get(cfg, "catalog_source") or "nostr") != "http":
                    due = hours <= 0 or (time.time() - self.last_check) >= hours * 3600
                    if due and not self.busy:
                        self.refresh()
            except Exception as exc:  # noqa: BLE001
                self.log(f"Catálogo: {exc}")
            self.stop_event.wait(30)


def _float_cfg(value, default):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)
