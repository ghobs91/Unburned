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
        raw = [x for x in raw.replace("\n", ",").split(",") if x.strip()] if "," in raw else raw.split()
    if not raw:
        env = os.environ.get("LASTSHELF_TRUSTED_PUBLISHERS", "").strip()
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
        ct.set_creator("Last Shelf catalog")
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


def local_response(camino, cuerpo=None, datos=None, cfg=None):
    """Answer catalog API calls from the active local snapshot. Returns NO_LOCAL when not applicable."""
    import unburned as app
    cfg = cfg if cfg is not None else app.config()
    if (cfg.get("catalogo_fuente") or "nostr") == "http":
        return NO_LOCAL
    if not load_trusted_publishers(cfg, datos):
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
    return NO_LOCAL


def _resolve_dirs(seq, pub):
    root = catalogs_root()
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
        try:
            m = self.motor_fn(True)
        except Exception:  # noqa: BLE001
            return
        reg = self.registry()
        active_pub = reg.get("active")
        jobs = []
        for pub, info in (reg.get("publishers") or {}).items():
            if not info.get("infohash") or not info.get("magnet"):
                continue
            if pub == active_pub or info.get("previous"):
                jobs.append((pub, info))
        for pub, info in jobs:
            self._seed_bundle(m, info)

    def _seed_bundle(self, m, info):
        bundle = info.get("bundle")
        root = catalogs_root(self.datos)
        path = bundle if os.path.isabs(bundle) else os.path.join(root, bundle or "")
        if not path or not os.path.isfile(os.path.join(path, "manifest.json")):
            return
        src_bundle = os.path.join(os.path.dirname(path), os.path.basename(path))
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
        reg = self.registry()
        keep = max(1, int(keep))
        active_pub = reg.get("active")
        root = catalogs_root(self.datos)
        for pub in os.listdir(root) if os.path.isdir(root) else []:
            pdir = os.path.join(root, pub)
            if not os.path.isdir(pdir) or len(pub) != 64:
                continue
            seqs = []
            for name in os.listdir(pdir):
                if not name.isdigit():
                    continue
                info = (reg.get("publishers") or {}).get(pub) or {}
                if pub == active_pub and int(name) in (int(info.get("sequence") or -1), int(info.get("previous_sequence") or -1)):
                    continue
                seqs.append(int(name))
            seqs.sort(reverse=True)
            for seq in seqs[max(0, keep - 1):]:
                shutil.rmtree(os.path.join(pdir, str(seq)), ignore_errors=True)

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

    def _refresh_inner(self, cfg):
        pubs = load_trusted_publishers(cfg, self.datos)
        if (cfg.get("catalogo_fuente") or "nostr") == "http":
            return {"ok": False, "error": "fuente configurada: solo HTTP"}
        if not pubs:
            return {"ok": False, "error": "sin editores de confianza"}
        relays = configured_relays(cfg)
        self.log(f"Catálogo: consultando {len(relays)} relay(s) Nostr…")
        announcements, errors = discover(relays, [p["pubkey_hex"] for p in pubs], timeout=float(cfg.get("catalogo_nostr_timeout") or 6))
        reg = self.registry()
        reg.setdefault("publishers", {})
        last_error = None
        for pub in pubs:
            pk = pub["pubkey_hex"]
            ann = announcements.get(pk)
            if not ann:
                last_error = last_error or "sin anuncio en los relays"
                continue
            state = reg["publishers"].get(pk) or {}
            if ann["sequence"] <= int(state.get("sequence") or -1):
                last_error = "anuncio antiguo (rollback rechazado)"
                continue
            dest_root = _resolve_dirs(ann["sequence"], pk)
            bundle_name = cp.bundle_name(pk, ann["sequence"])
            bundle_dir = os.path.join(dest_root, bundle_name)
            source = "torrent"
            activated = False
            # 1) already downloaded but not yet activated?
            if os.path.isdir(bundle_dir):
                try:
                    manifest, raw, digest = cp.verify_bundle(bundle_dir, ann["manifest_sha256"], pk, state or None)
                    activated = True
                except ProtocolError as exc:
                    shutil.rmtree(bundle_dir, ignore_errors=True)
                    last_error = str(exc)
            # 2) torrent via existing session
            if not activated:
                try:
                    got = self._download_torrent(ann, dest_root, float(cfg.get("catalogo_torrent_timeout") or 30))
                    if got and os.path.isdir(bundle_dir):
                        manifest, raw, digest = cp.verify_bundle(bundle_dir, ann["manifest_sha256"], pk, state or None)
                        activated = True
                except Exception as exc:  # noqa: BLE001
                    last_error = str(exc)
            # 3) HTTP mirror fallback, then seed the completed files
            if not activated:
                source = "http"
                try:
                    os.makedirs(dest_root, exist_ok=True)
                    bundle_dir = download_http_bundle(ann, dest_root, timeout=float(cfg.get("catalogo_http_timeout") or 90))
                    manifest, raw, digest = cp.verify_bundle(bundle_dir, ann["manifest_sha256"], pk, state or None)
                    activated = True
                    # add to motor so the verified files are seeded
                    try:
                        m = self.motor_fn(True)
                        torrent_bytes = None
                        try:
                            tb, ih, _mag = build_catalog_torrent(bundle_dir, ann.get("mirrors") or ())
                            if ih.lower() == ann["infohash"].lower():
                                torrent_bytes = tb
                        except Exception:  # noqa: BLE001
                            pass
                        m.agregar_catalogo(ann["infohash"], ann["magnet"], dest_root, bundle_name,
                                           torrent_bytes=torrent_bytes)
                    except Exception as exc:  # noqa: BLE001
                        self.log(f"Catálogo: descargado por HTTP pero no pude sembrarlo: {exc}")
                except Exception as exc:  # noqa: BLE001
                    last_error = str(exc)
                    shutil.rmtree(bundle_dir, ignore_errors=True)
            if not activated:
                continue
            # 4) activate atomically, keeping previous as fallback
            old = dict(state)
            prev_seq = old.get("sequence")
            if old.get("bundle") and old.get("bundle") != os.path.relpath(bundle_dir, catalogs_root(self.datos)):
                old["previous"] = True
            else:
                old.pop("previous", None)
            rel_bundle = os.path.relpath(bundle_dir, catalogs_root(self.datos)).replace(os.sep, "/")
            new_state = {
                "publisher": pk, "publisher_label": pub["label"], "npub": pub["npub"],
                "sequence": ann["sequence"], "manifest_sha256": ann["manifest_sha256"],
                "created_at": manifest.get("created_at"), "source": source,
                "infohash": ann["infohash"], "magnet": ann["magnet"], "bundle": rel_bundle,
                "bundle_name": bundle_name, "previous": False,
                "previous_sequence": prev_seq if old.get("bundle") else None,
                "activated_at": int(time.time()), "last_seen_at": int(time.time()),
            }
            # preserve previous snapshot state for seeding
            if old.get("bundle"):
                reg["publishers"][f"{pk}:previous"] = old
            reg["publishers"][pk] = new_state
            reg["active"] = pk
            reg["updated_at"] = int(time.time())
            self._save_registry(reg)
            self._gc(int(_float_cfg(cfg.get("catalogo_conservar"), 2)))
            self.log(f"Catálogo activo: {pub['label']} secuencia {ann['sequence']} ({source})")
            return {"ok": True, "publisher": pk, "sequence": ann["sequence"], "source": source,
                    "manifest_sha256": ann["manifest_sha256"], "infohash": ann["infohash"],
                    "bundle": rel_bundle, "relay_errors": errors}
        return {"ok": False, "error": last_error or "ningún snapshot válido", "relay_errors": errors}

    def loop(self):
        """Periodic refresh thread; never deletes a working catalog when refresh fails."""
        self.ensure_seeding()
        while not self.stop_event.is_set():
            try:
                cfg = self._cfg()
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
