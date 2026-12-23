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
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import catalog_protocol as cp
from catalog_protocol import ProtocolError
from nostr_discovery import DEFAULT_RELAYS, discover, normalize_relay

CATALOG_DATA_FILE = "catalog.tsv.gz"
CATALOG_TORRENTS_FILE = "torrents.json.gz"
TORRENT_PIECE_SIZE = 262144
NO_LOCAL = object()
COLS = ["md5", "tipo", "anio", "idiomas", "extension", "tamano", "titulo", "autor", "editorial",
        "edicion", "isbn13", "colecciones", "torrents", "aacids"]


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


def load_trusted_publishers(cfg, datos=None):
    """Ordered trust list. Config first; otherwise env or data/trusted_publishers.json."""
    datos = datos or _datos_root()
    raw = (cfg or {}).get("catalogo_pubs") or (cfg or {}).get("catalog_publishers") or []
    if isinstance(raw, str):
        raw = raw.strip()
        if raw.startswith("["):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = []
        else:
            raw = [x for x in raw.replace("\n", ",").split(",") if x.strip()] if "," in raw else raw.split()
    if not raw:
        env = os.environ.get("UNBURNED_TRUSTED_PUBLISHERS", "").strip()
        if env:
            raw = [x for x in env.replace("\n", ",").replace(" ", ",").split(",") if x.strip()]
        else:
            fp = os.path.join(datos, "trusted_publishers.json")
            if os.path.isfile(fp):
                raw = _load_json(fp, [])
    out, seen = [], set()
    for item in raw or []:
        try:
            # allow "label=npub" / "label=hex" in env/file strings
            if isinstance(item, str) and "=" in item and not item.startswith("npub"):
                label, item = item.split("=", 1)
                if isinstance(raw, list) and label:
                    item = {"pubkey_hex": item, "label": label}
            pub = normalize_publisher(item)
        except ProtocolError:
            continue
        if pub["pubkey_hex"] in seen:
            continue
        seen.add(pub["pubkey_hex"])
        out.append(pub)
    return out


def configured_relays(cfg):
    raw = (cfg or {}).get("catalogo_relays") or (cfg or {}).get("catalog_relays")
    if isinstance(raw, str):
        raw = [x for x in raw.replace("\n", ",").split(",") if x.strip()]
    relays = [normalize_relay(x) for x in (raw or []) if x]
    return relays or list(DEFAULT_RELAYS)


def _safe_rel(path, root):
    full = os.path.abspath(os.path.join(root, *path.split("/")))
    base = os.path.abspath(root)
    if full != base and not full.startswith(base + os.sep):
        raise ProtocolError("path escapes bundle")
    return full


def build_catalog_torrent(bundle_dir, mirrors=()):
    """Build the deterministic v1-only torrent for a snapshot bundle.

    Returns (torrent_bytes, infohash_hex, magnet_uri). Piece size is fixed so the
    client can reconstruct the exact same infohash from a verified HTTP bundle
    and seed it even when no peer ever sent metadata.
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
    for mirror in mirrors or ():
        m = (mirror or "").strip()
        if not m:
            continue
        # Mirror URLs point at the snapshot directory. BEP 19 base URLs are the
        # parent when libtorrent appends the torrent root name.
        base = m.rstrip("/") + "/"
        if base.rstrip("/").endswith("/" + name):
            base = base.rstrip("/")[: -len(name)]
        ct.add_url_seed(base)
    lt.set_piece_hashes(ct, os.path.dirname(os.path.normpath(bundle_dir)))
    raw = ct.generate()
    if isinstance(raw, dict):
        raw = lt.bencode(raw)
    ti = lt.torrent_info(raw)
    ih = str(ti.info_hash())
    magnet = f"magnet:?xt=urn:btih:{ih}&dn={name}"
    return raw, ih, magnet


def write_bundle(data_files, out_dir, publisher, sequence, created_at=None, prev_manifest_sha256=None,
                 catalog_summary=None, private_key=None, mirrors=()):
    """Create a snapshot directory, manifest, signed manifest and torrent. Used by tools/publish_catalog.py."""
    created_at = int(created_at if created_at is not None else time.time())
    os.makedirs(out_dir, exist_ok=True)
    file_entries = []
    for rel in sorted(data_files):
        src = data_files[rel]
        dst = _safe_rel(rel, out_dir)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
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
    raw, infohash, magnet = build_catalog_torrent(out_dir, mirrors)
    return manifest, manifest_bytes, raw, infohash, magnet


def download_http_bundle(announcement, dest_root, timeout=90):
    """Fetch and verify a snapshot from announcement mirrors. Returns bundle_dir."""
    name = cp.bundle_name(announcement["pubkey"], announcement["sequence"])
    bundle_dir = os.path.join(dest_root, name)
    last_err = "no mirrors"
    files = announcement.get("files") or ["manifest.json", CATALOG_DATA_FILE]
    if "manifest.json" not in files:
        files = ["manifest.json"] + list(files)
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
            for entry in manifest["files"]:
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


class SnapshotCatalog:
    """In-memory query shim over an activated snapshot's catalog.tsv(.gz)."""

    def __init__(self, bundle_dir):
        self.bundle_dir = bundle_dir
        self.manifest = _load_json(os.path.join(bundle_dir, "manifest.json"), {})
        self.rows = []
        self.by_md5 = {}
        self.torrents = {}
        self._load()

    def _load(self):
        path = os.path.join(self.bundle_dir, CATALOG_DATA_FILE)
        if not os.path.isfile(path):
            path_plain = os.path.join(self.bundle_dir, "catalog.tsv")
            path = path_plain if os.path.isfile(path_plain) else path
        if not os.path.isfile(path):
            return
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.reader(fh, delimiter="\t")
            try:
                header = next(reader)
            except StopIteration:
                return
            if header and header[0] in COLS:
                names = header
            else:
                names = COLS
                row0 = header
                if row0:
                    self._add_row(dict(zip(names, row0)))
            for row in reader:
                if not row:
                    continue
                self._add_row(dict(zip(names, row)))
        tp = os.path.join(self.bundle_dir, CATALOG_TORRENTS_FILE)
        if not os.path.isfile(tp):
            tp2 = os.path.join(self.bundle_dir, "torrents.json")
            tp = tp2 if os.path.isfile(tp2) else tp
        if os.path.isfile(tp):
            try:
                opener = gzip.open if tp.endswith(".gz") else open
                with opener(tp, "rt", encoding="utf-8") as fh:
                    self.torrents = json.load(fh)
            except Exception:  # noqa: BLE001
                self.torrents = {}

    def _add_row(self, row):
        row = {c: row.get(c, "") for c in COLS}
        row["md5"] = (row.get("md5") or "").lower()
        if not row["md5"]:
            return
        try:
            row["tamano"] = int(float(row.get("tamano") or 0))
        except ValueError:
            row["tamano"] = 0
        self.rows.append(row)
        self.by_md5[row["md5"]] = row

    def _item(self, row, detail=False):
        md5 = row["md5"]
        item = {
            "md5": md5, "tipo": row.get("tipo") or "", "anio": row.get("anio") or "",
            "idiomas": row.get("idiomas") or "", "extension": row.get("extension") or "",
            "tamano": row.get("tamano") or 0, "titulo": row.get("titulo") or "",
            "autor": row.get("autor") or "", "editorial": row.get("editorial") or "",
            "edicion": row.get("edicion") or "", "isbn13": row.get("isbn13") or "",
            "colecciones": row.get("colecciones") or "", "torrents": row.get("torrents") or "",
            "descripcion": "", "portada": "", "fuentes": [], "en_torrent": bool(row.get("torrents")),
            "verificado": False,
        }
        if detail:
            item["detalles"] = {"stripped_description_best": row.get("descripcion") or ""}
            item["torrents"] = self._torrents_for(md5)
        return item

    def _torrents_for(self, md5):
        if isinstance(self.torrents, dict):
            t = self.torrents.get(md5) or self.torrents.get("/torrents/" + md5) or []
            if isinstance(t, dict):
                t = t.get("torrents") or [t]
        elif isinstance(self.torrents, list):
            t = [x for x in self.torrents if isinstance(x, dict) and x.get("md5") == md5]
        else:
            t = []
        return t or []

    def info(self):
        m = self.manifest
        cat = m.get("catalog") or {}
        return {
            "nombre": "The Unburned", "local": True, "servidor_ok": True,
            "registros": len(self.rows), "libros": len(self.rows), "torrents": cat.get("torrents", 0),
            "portadas": 0, "catalogo": cat, "snapshot_date": cat.get("snapshot_date", ""),
        }

    def search(self, query_string):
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
        orden = one("orden", "").lower()
        if orden:
            coincidencias.sort(key=lambda r: str(r.get(orden) or ""), reverse=orden.startswith("-"))
        total = len(coincidencias)
        start = (pagina - 1) * por_pagina
        page = coincidencias[start:start + por_pagina]
        return {"total": total, "coincidencias": total, "tope": 10000, "ms": 0, "pagina": pagina,
                "por_pagina": por_pagina, "resultados": [self._item(r) for r in page], "facetas": facets}

    def book(self, md5):
        row = self.by_md5.get((md5 or "").lower())
        if not row:
            return {"error": "no encontrado"}
        return self._item(row, detail=True)

    def identify(self, claves):
        out = {}
        for key in claves or []:
            k = str(key).lower()
            row = self.by_md5.get(k)
            if row:
                out[key] = self._item(row)
                continue
            # match an md5 embedded in the filename (e.g. 32 hex chars)
            found = None
            for part in str(key).replace("-", " ").replace("_", " ").split():
                if part.lower() in self.by_md5:
                    found = self.by_md5[part.lower()]
                    break
            if found:
                out[key] = self._item(found)
        return out


_SNAPSHOT = {"key": None, "catalog": None, "lock": threading.Lock()}


def active_bundle_path(datos=None):
    reg = _load_json(registry_path(datos), {})
    pub = reg.get("active")
    info = (reg.get("publishers") or {}).get(pub) if pub else None
    if not info:
        return None, None, reg
    bundle = info.get("bundle") or ""
    root = catalogs_root(datos)
    path = bundle if os.path.isabs(bundle) else os.path.join(root, bundle)
    return path if os.path.isdir(path) else None, info, reg


def get_snapshot(datos=None):
    path, info, _reg = active_bundle_path(datos)
    if not path:
        return None
    key = (path, os.path.getmtime(os.path.join(path, "manifest.json")) if os.path.exists(os.path.join(path, "manifest.json")) else 0)
    with _SNAPSHOT["lock"]:
        if _SNAPSHOT["key"] != key or _SNAPSHOT["catalog"] is None:
            _SNAPSHOT["catalog"] = SnapshotCatalog(path)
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


def build_local_plan(reglas, contenedores=False, piezas=False, skip=None, datos=None, cfg=None, snap=None):
    """Answer /api/plan from the active snapshot without any HTTP catalog server.

    Produces the same plan shape unburned.py and unburned_nucleo.py consume. Piece ranges
    are used when the snapshot's torrents export includes them; otherwise torrents are
    planned as whole-file selections matched by md5/aacid.
    """
    import unburned as app
    import unburned_nucleo as fa
    datos = datos or _datos_root()
    snap = snap or get_snapshot(datos)
    if snap is None:
        raise RuntimeError("sin catálogo local activo")
    rules = fa.Reglas(reglas, base=datos, permitir_archivos=False)
    skip = {str(x).lower() for x in (skip or [])}
    index = _torrent_index(snap.torrents)
    torrents = {}
    containers = {"archivos": 0, "bytes": 0, "torrentes": set()}
    packages = {"torrents": set(), "bytes": 0, "archivos_elegidos": 0}
    piece_summary = {"archivos": 0, "bytes": 0}
    sin_pos = {"archivos": 0, "bytes": 0}
    sin_torrent = {"archivos": 0, "bytes": 0}
    groups = {}
    archivos = bytes_ = bytes_torrents = 0

    for row in snap.rows:
        cols = [row.get(c, "") for c in COLS]
        if not rules.quiere(cols):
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


def local_response(camino, cuerpo=None, datos=None, cfg=None):
    """Answer catalog API calls from the active local snapshot. Returns NO_LOCAL when not applicable."""
    import unburned as app
    cfg = cfg if cfg is not None else app.config()
    if (cfg.get("catalogo_fuente") or "nostr") == "http":
        return NO_LOCAL
    pubs = load_trusted_publishers(cfg, datos)
    if not pubs:
        return NO_LOCAL
    path_active, info, _reg = active_bundle_path(datos)
    if not path_active or (info or {}).get("publisher") not in {p["pubkey_hex"] for p in pubs}:
        return NO_LOCAL
    snap = get_snapshot(datos)
    if snap is None:
        return NO_LOCAL
    path = camino.split("?", 1)[0]
    if path == "/api/info":
        return snap.info()
    if path in ("/api/search", "/api/buscar"):
        q = camino.split("?", 1)[1] if "?" in camino else ""
        return snap.search(q)
    if path.startswith("/api/book/") or path.startswith("/api/libro/"):
        md5 = path.rstrip("/").rsplit("/", 1)[-1]
        return snap.book(md5)
    if path == "/api/identify":
        return snap.identify((cuerpo or {}).get("claves") or [])
    if path == "/api/neighbors":
        return {"libros": []}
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
        active_pub = reg.get("active")
        active = (reg.get("publishers") or {}).get(active_pub) if active_pub else None
        pub_status = []
        for p in pubs:
            st = (reg.get("publishers") or {}).get(p["pubkey_hex"]) or {}
            pub_status.append({
                "pubkey_hex": p["pubkey_hex"], "npub": p["npub"], "label": p["label"],
                "sequence": st.get("sequence"), "manifest_sha256": st.get("manifest_sha256"),
                "created_at": st.get("created_at"), "source": st.get("source"),
                "last_seen_at": st.get("last_seen_at"),
            })
        seeding = False
        if active:
            try:
                m = self.motor_fn(False)
                seeding = bool(m and active.get("infohash") and active["infohash"] in getattr(m, "handles", {}))
            except Exception:  # noqa: BLE001
                seeding = False
        return {
            "source_mode": cfg.get("catalogo_fuente") or "nostr",
            "configured": bool(pubs),
            "trusted": pub_status,
            "relays": configured_relays(cfg),
            "refresh_hours": _float_cfg(cfg.get("catalogo_refresco_h"), 24).__int__() if _float_cfg(cfg.get("catalogo_refresco_h"), 24).is_integer() else _float_cfg(cfg.get("catalogo_refresco_h"), 24),
            "keep": int(_float_cfg(cfg.get("catalogo_conservar"), 2)),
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
        }

    def ensure_seeding(self):
        """Restart seeding for the active and previous snapshot (same session as books)."""
        reg = self.registry()
        active_pub = reg.get("active")
        jobs = []
        for pub, info in (reg.get("publishers") or {}).items():
            if not info.get("infohash") or not info.get("magnet") or not info.get("bundle"):
                continue
            if pub == active_pub or info.get("previous") or pub.endswith(":previous"):
                jobs.append((pub, info))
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
        if not path or not os.path.isfile(os.path.join(path, "manifest.json")):
            return
        src_bundle = os.path.normpath(path)
        torrent_bytes = None
        try:
            raw, ih, _magnet = build_catalog_torrent(src_bundle, ())
            if info.get("infohash") and ih.lower() == info["infohash"].lower():
                torrent_bytes = raw
        except Exception as exc:  # noqa: BLE001
            self.log(f"Catálogo: no pude reconstruir el torrent para sembrar: {exc}")
        try:
            m.agregar_catalogo(info.get("infohash"), info.get("magnet"),
                               os.path.dirname(os.path.normpath(path)), info.get("bundle_name") or os.path.basename(path),
                               torrent_bytes=torrent_bytes)
        except Exception as exc:  # noqa: BLE001
            self.log(f"Catálogo: no pude sembrar {info.get('bundle')}: {exc}")

    def _download_torrent(self, announcement, dest_root, timeout):
        m = self.motor_fn(True)
        h = announcement["infohash"].lower()
        m.agregar_catalogo(h, announcement["magnet"], dest_root,
                           cp.bundle_name(announcement["pubkey"], announcement["sequence"]))
        deadline = time.time() + timeout
        last_progress = -1
        last_move = time.time()
        while time.time() < deadline and not self.stop_event.is_set():
            st = m.estado_catalogo(h)
            if st.get("complete"):
                return True
            prog = st.get("progress") or 0
            if prog != last_progress:
                last_progress, last_move = prog, time.time()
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
        """If the active publisher was removed from the trust list, stop using it (HTTP fallback takes over)."""
        cfg = self._cfg()
        pubs = load_trusted_publishers(cfg, self.datos)
        trusted = {p["pubkey_hex"] for p in pubs}
        reg = self.registry()
        active_pub = reg.get("active")
        if active_pub and active_pub not in trusted:
            reg["active"] = None
            self._save_registry(reg)
            try:
                m = self.motor_fn(False)
                info = (reg.get("publishers") or {}).get(active_pub) or {}
                if m and info.get("infohash"):
                    m.quitar(info["infohash"].lower())
            except Exception:  # noqa: BLE001
                pass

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

    def _existing_valid(self, pk, state):
        if not state or not state.get("bundle") or state.get("sequence") is None:
            return None
        root = catalogs_root(self.datos)
        bundle = state["bundle"]
        path = bundle if os.path.isabs(bundle) else os.path.join(root, bundle)
        if not os.path.isfile(os.path.join(path, "manifest.json")):
            return None
        try:
            manifest, raw, digest = cp.verify_bundle(path, state.get("manifest_sha256"), pk, None)
            if int(manifest["sequence"]) != int(state["sequence"]):
                return None
            return manifest, raw, digest, path
        except ProtocolError:
            return None

    def _activate(self, reg, pub, ann, manifest, bundle_dir, source, old_state=None):
        pk = pub["pubkey_hex"]
        old = dict(old_state or {})
        prev_seq = old.get("sequence")
        rel_bundle = os.path.relpath(bundle_dir, catalogs_root(self.datos)).replace(os.sep, "/")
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
        reg["active"] = pk
        reg["updated_at"] = int(time.time())
        self._save_registry(reg)
        return new_state

    def _refresh_inner(self, cfg):
        pubs = load_trusted_publishers(cfg, self.datos)
        if (cfg.get("catalogo_fuente") or "nostr") == "http":
            return {"ok": False, "error": "fuente configurada: solo HTTP"}
        if not pubs:
            self.reconcile_trust()
            return {"ok": False, "error": "sin editores de confianza"}
        relays = configured_relays(cfg)
        self.log(f"Catálogo: consultando {len(relays)} relay(s) Nostr…")
        announcements, errors = discover(relays, [p["pubkey_hex"] for p in pubs], timeout=float(cfg.get("catalogo_nostr_timeout") or 6))
        reg = self.registry()
        reg.setdefault("publishers", {})
        last_error = None
        outdated_only = False
        for pub in pubs:
            pk = pub["pubkey_hex"]
            state = reg["publishers"].get(pk) or {}
            existing = self._existing_valid(pk, state)
            ann = announcements.get(pk)
            # Reject rollback announcements even before touching the network.
            if ann and state and state.get("sequence") is not None and int(ann["sequence"]) <= int(state["sequence"]):
                outdated_only = True
                last_error = "anuncio antiguo (rollback rechazado)"
                ann = None
            if existing is not None and ann is None:
                manifest, raw, digest, path = existing
                if reg.get("active") != pk:
                    self._activate(reg, pub, {
                        "sequence": manifest["sequence"], "manifest_sha256": digest,
                        "infohash": state.get("infohash"), "magnet": state.get("magnet"),
                    }, manifest, path, state.get("source") or "torrent", state)
                else:
                    self._save_registry(reg)
                self.ensure_seeding()
                return {"ok": True, "unchanged": True, "publisher": pk,
                        "sequence": manifest["sequence"], "manifest_sha256": digest,
                        "infohash": state.get("infohash"), "bundle": state.get("bundle"),
                        "relay_errors": errors}
            if not ann:
                if existing is None:
                    last_error = last_error or "sin anuncio en los relays"
                continue
            if ann["pubkey"] != pk:
                last_error = "el anuncio no es del editor de confianza"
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
                    manifest, raw, digest = cp.verify_bundle(bundle_dir, ann["manifest_sha256"], pk, state_for_chain)
                    if int(manifest["sequence"]) != int(ann["sequence"]):
                        raise ProtocolError("announcement/manifest sequence mismatch")
                    verified = (manifest, raw, digest)
                except ProtocolError as exc:
                    shutil.rmtree(bundle_dir, ignore_errors=True)
                    last_error = str(exc)
            # 2) torrent via existing session
            if verified is None:
                try:
                    got = self._download_torrent(ann, dest_root, float(cfg.get("catalogo_torrent_timeout") or 30))
                    if got and os.path.isdir(bundle_dir):
                        manifest, raw, digest = cp.verify_bundle(bundle_dir, ann["manifest_sha256"], pk, state_for_chain)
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
                    bundle_dir = download_http_bundle(ann, dest_root, timeout=float(cfg.get("catalogo_http_timeout") or 90))
                    manifest, raw, digest = cp.verify_bundle(bundle_dir, ann["manifest_sha256"], pk, state_for_chain)
                    if int(manifest["sequence"]) != int(ann["sequence"]):
                        raise ProtocolError("announcement/manifest sequence mismatch")
                    verified = (manifest, raw, digest)
                except Exception as exc:  # noqa: BLE001
                    last_error = str(exc)
                    shutil.rmtree(bundle_dir, ignore_errors=True)
            if verified is None:
                # A refresh failure never deletes the working catalog; if this publisher
                # already had a valid snapshot, keep it active and stop trying others.
                if existing is not None:
                    self.ensure_seeding()
                    return {"ok": True, "unchanged": True, "publisher": pk,
                            "sequence": existing[0]["sequence"], "manifest_sha256": existing[2],
                            "infohash": state.get("infohash"), "bundle": state.get("bundle"),
                            "error": last_error, "relay_errors": errors}
                continue
            manifest, raw, digest = verified
            new_state = self._activate(reg, pub, ann, manifest, bundle_dir, source, state)
            self._gc(int(_float_cfg(cfg.get("catalogo_conservar"), 2)))
            # Seed the newly active snapshot in the same session as books.
            try:
                m = self.motor_fn(True)
                info = dict(new_state)
                if source == "http":
                    tb = None
                    try:
                        candidate, ih, _mag = build_catalog_torrent(bundle_dir, ann.get("mirrors") or ())
                        if ih.lower() == ann["infohash"].lower():
                            tb = candidate
                    except Exception:  # noqa: BLE001
                        pass
                    m.agregar_catalogo(ann["infohash"], ann["magnet"], dest_root,
                                       bundle_name, torrent_bytes=tb)
                else:
                    self._seed_bundle(m, info)
            except Exception as exc:  # noqa: BLE001
                self.log(f"Catálogo: no pude sembrarlo: {exc}")
            self.log(f"Catálogo activo: {pub['label']} secuencia {ann['sequence']} ({source})")
            return {"ok": True, "publisher": pk, "sequence": ann["sequence"], "source": source,
                    "manifest_sha256": ann["manifest_sha256"], "infohash": ann["infohash"],
                    "bundle": new_state["bundle"], "relay_errors": errors}
        self.reconcile_trust()
        if outdated_only:
            return {"ok": False, "error": "anuncio antiguo (rollback rechazado)", "relay_errors": errors}
        return {"ok": False, "error": last_error or "ningún snapshot válido", "relay_errors": errors}

    def loop(self):
        """Periodic refresh thread; never deletes a working catalog when refresh fails."""
        self.reconcile_trust()
        self.ensure_seeding()
        while not self.stop_event.is_set():
            try:
                cfg = self._cfg()
                self.reconcile_trust()
                hours = _float_cfg(cfg.get("catalogo_refresco_h"), 24)
                pubs = load_trusted_publishers(cfg, self.datos)
                if pubs and (cfg.get("catalogo_fuente") or "nostr") != "http":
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
