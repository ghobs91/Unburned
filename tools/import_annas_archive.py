#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Import an Anna's Archive metadata + torrents dump into a signed Unburned catalog bundle.

The importer is intentionally offline: it reads local dump files, normalizes the
records into the Unburned catalog schema, associates torrent entries by MD5 or
by parsing .torrent files, and writes a v2 sharded snapshot with a manifest and
deterministic torrent. Descriptions are intentionally dropped from catalog rows
to keep the compact distributed metadata catalog small. The resulting directory can be used directly as a local
bootstrap snapshot (see `--out`, default `data/catalogs/bootstrap`).

Examples:
  python tools/import_annas_archive.py --metadata annas_meta.jsonl.gz \
      --torrents annas_torrents/ --out data/catalogs/bootstrap
  python tools/import_annas_archive.py --metadata annas_meta.jsonl.gz \
      --torrents annas_torrents.jsonl.gz --tracker udp://tracker.example:80 \
      --dht-node router.example:6881 --sequence 1
"""
import argparse
import csv
import gzip
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import catalog_protocol as cp  # noqa: E402
import catalog_torrent as ct  # noqa: E402

DEFAULT_KEY_FILE = "~/.config/unburned/publisher.key"
DEFAULT_OUT = "data/catalogs/bootstrap"
MD5_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{32})(?![0-9a-fA-F])")
HEX40_RE = re.compile(r"([0-9a-fA-F]{40})")
AACID_RE = re.compile(r"aacid__[A-Za-z0-9_]+")
TEXT_SUFFIXES = (".json", ".jsonl", ".ndjson", ".tsv", ".csv", ".txt", ".gz", ".zst", ".db", ".sqlite", ".sqlite3")


def _open_text(path):
    """Open plain, gzip or zstd text files without requiring optional modules."""
    path = str(path)
    if path.endswith(".gz"):
        return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8", errors="replace", newline="")
    if path.endswith(".zst"):
        try:
            import zstandard  # type: ignore
        except ImportError:
            try:
                proc = subprocess.Popen(["zstd", "-dc", path], stdout=subprocess.PIPE)
            except OSError as exc:
                raise RuntimeError(f"zstd file {path} needs the zstandard module or zstd CLI") from exc
            return io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="replace", newline="")
        fh = open(path, "rb")
        reader = zstandard.ZstdDecompressor().stream_reader(fh, read_across_frames=True)
        return io.TextIOWrapper(reader, encoding="utf-8", errors="replace", newline="")
    return open(path, "r", encoding="utf-8", errors="replace", newline="")


def _iter_json_or_lines(path):
    name = str(path).lower()
    if ".jsonl" in name or ".ndjson" in name:
        with _open_text(path) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
        return
    with _open_text(path) as fh:
        text = fh.read()
    try:
        obj = json.loads(text)
    except ValueError:
        # Some dumps are JSON Lines even if named .json.
        for line in text.splitlines():
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
        return
    yield from _iter_json_obj(obj)


def _iter_json_obj(obj):
    if isinstance(obj, list):
        for item in obj:
            yield from _iter_json_obj(item)
        return
    if isinstance(obj, dict):
        if "md5" in obj or "md5_reported" in obj or "aacid" in obj or "title" in obj or "titulo" in obj:
            yield obj
            return
        for key, value in obj.items():
            if isinstance(value, dict):
                if "md5" not in value and MD5_RE.fullmatch(str(key or "")):
                    value = dict(value, md5=key)
                yield from _iter_json_obj(value)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        if "md5" not in item and MD5_RE.fullmatch(str(key or "")):
                            item = dict(item, md5=key)
                        yield from _iter_json_obj(item)
            elif isinstance(value, str) and value.strip().startswith(("{", "[")):
                try:
                    yield from _iter_json_obj(json.loads(value))
                except ValueError:
                    continue


def _iter_delimited(path):
    with _open_text(path) as fh:
        sample = fh.read(4096)
        fh.seek(0)
        first = sample.splitlines()[0] if sample.splitlines() else ""
        delim = "\t" if "\t" in first else ","
        reader = csv.DictReader(fh, delimiter=delim)
        for row in reader:
            yield {str(k or "").strip().lower(): v for k, v in row.items() if k}


def _iter_sqlite(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    try:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            if table.startswith("sqlite_"):
                continue
            esc = table.replace('"', '""')
            cols = {r[1].lower() for r in db.execute(f'PRAGMA table_info("{esc}")')}
            if not (cols & {"md5", "md5_reported", "title", "titulo", "aacid"}):
                continue
            for row in db.execute(f'SELECT * FROM "{esc}"'):
                yield {str(k).lower(): row[k] for k in row.keys()}
    finally:
        db.close()


def _iter_metadata_file(path):
    name = str(path).lower()
    if name.endswith((".db", ".sqlite", ".sqlite3")):
        yield from _iter_sqlite(path)
    elif name.endswith((".tsv", ".csv", ".txt", ".tsv.gz", ".csv.gz")):
        yield from _iter_delimited(path)
    else:
        yield from _iter_json_or_lines(path)


def iter_metadata(source):
    """Yield metadata dicts from a file or a directory of dump files."""
    paths = []
    if source:
        p = Path(source).expanduser()
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and not child.name.lower().endswith(".torrent"):
                    if child.name.lower().endswith(TEXT_SUFFIXES):
                        paths.append(str(child))
        elif p.is_file():
            paths.append(str(p))
        else:
            raise FileNotFoundError(f"metadata source not found: {source}")
    for path in paths:
        yield from _iter_metadata_file(path)


# --------------------------------------------------------------------- bencode / .torrent parsing
def _bdecode(raw, pos=0):
    c = raw[pos:pos + 1]
    if c == b"i":
        end = raw.index(b"e", pos)
        return int(raw[pos + 1:end]), end + 1
    if c == b"l":
        pos += 1
        out = []
        while raw[pos:pos + 1] != b"e":
            val, pos = _bdecode(raw, pos)
            out.append(val)
        return out, pos + 1
    if c == b"d":
        pos += 1
        out = {}
        while raw[pos:pos + 1] != b"e":
            key, pos = _bdecode(raw, pos)
            val, pos = _bdecode(raw, pos)
            out[key] = val
        return out, pos + 1
    if c.isdigit():
        colon = raw.index(b":", pos)
        length = int(raw[pos:colon])
        start = colon + 1
        return raw[start:start + length], start + length
    raise ValueError(f"invalid bencode at byte {pos}")


def _bencode(obj):
    if isinstance(obj, bytes):
        return str(len(obj)).encode() + b":" + obj
    if isinstance(obj, str):
        return _bencode(obj.encode("utf-8"))
    if isinstance(obj, int):
        return b"i" + str(obj).encode() + b"e"
    if isinstance(obj, list):
        return b"l" + b"".join(_bencode(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        items = []
        for k in sorted(obj, key=lambda x: x if isinstance(x, bytes) else str(x).encode()):
            kb = k if isinstance(k, bytes) else str(k).encode()
            items.append(_bencode(kb) + _bencode(obj[k]))
        return b"d" + b"".join(items) + b"e"
    raise TypeError(f"cannot bencode {type(obj)!r}")


def _as_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value or "")


def _torrent_info(raw):
    """Parse a .torrent file. Returns dict or raises ValueError."""
    data, end = _bdecode(raw, 0)
    if not isinstance(data, dict) or not isinstance(data.get(b"info"), dict):
        raise ValueError("missing torrent info dictionary")
    info = data[b"info"]
    ih = hashlib.sha1(_bencode(info)).hexdigest()
    name = _as_text(info.get(b"name") or "")
    files = []
    if isinstance(info.get(b"files"), list):
        for item in info[b"files"]:
            if not isinstance(item, dict):
                continue
            length = int(item.get(b"length") or 0)
            parts = [_as_text(x) for x in (item.get(b"path") or [])]
            files.append({"path": "/".join(parts), "length": length})
    else:
        files.append({"path": name, "length": int(info.get(b"length") or 0)})
    trackers = []
    announce = data.get(b"announce")
    if announce:
        trackers.append(_as_text(announce))
    for tier in data.get(b"announce-list") or []:
        if isinstance(tier, list):
            for item in tier:
                t = _as_text(item)
                if t and t not in trackers:
                    trackers.append(t)
    webseeds = []
    raw_ws = data.get(b"url-list")
    if isinstance(raw_ws, bytes):
        webseeds = [_as_text(raw_ws)]
    elif isinstance(raw_ws, list):
        webseeds = [_as_text(x) for x in raw_ws if x]
    entries = []
    offset = 0
    for item in files:
        entries.append({"name": item["path"], "size": item["length"], "offset": offset})
        offset += item["length"]
    return {
        "infohash": ih, "name": name, "total_size": offset,
        "files": entries, "trackers": trackers, "webseeds": webseeds,
    }


def _magnet(btih, name, trackers=(), webseeds=()):
    import urllib.parse
    parts = [f"magnet:?xt=urn:btih:{btih}"]
    if name:
        parts.append("dn=" + urllib.parse.quote(str(name), safe=""))
    for tracker in trackers or ():
        if tracker:
            parts.append("tr=" + urllib.parse.quote(str(tracker), safe=""))
    for seed in webseeds or ():
        if seed:
            parts.append("ws=" + urllib.parse.quote(str(seed), safe=""))
    return "&".join(parts)


def _index_torrent_file(path):
    try:
        info = _torrent_info(Path(path).read_bytes())
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"cannot parse torrent {path}: {exc}") from exc
    md5s = []
    for token in [info["name"]] + [f["name"] for f in info["files"]]:
        for match in MD5_RE.findall(token):
            low = match.lower()
            if low not in md5s:
                md5s.append(low)
    base = {
        "btih": info["infohash"],
        "infohash": info["infohash"],
        "magnet": _magnet(info["infohash"], info["name"], info["trackers"], info["webseeds"]),
        "name": info["name"],
        "trackers": info["trackers"],
        "webseeds": info["webseeds"],
        "ruta": f"/torrents/{info['infohash']}.torrent",
    }
    # Anna's Archive data torrents contain thousands of aacid-named files. Index
    # each file as its own selectable entry with a global offset into the torrent.
    out = {}
    for item in info["files"]:
        file_name = item.get("name") or item.get("path") or ""
        aacid_match = AACID_RE.search(file_name)
        if not aacid_match:
            continue
        aacid = aacid_match.group(0)
        entry = dict(base)
        entry.update({
            "aacid": aacid, "name": file_name, "bytes": item["size"], "size": item["size"],
            "total_size": info["total_size"], "inicio": item["offset"],
            "fin": item["offset"] + item["size"], "tam": item["size"],
            "archivo": file_name,
            "tipo": (file_name.rsplit(".", 1)[-1] if "." in file_name else "bin"),
        })
        out[aacid] = entry
    if not out:
        entry = dict(base, bytes=info["total_size"], size=info["total_size"], files=info["files"])
        out = {md5: dict(entry, md5=md5) for md5 in md5s}
    return out


def _normalize_torrent_entry(raw, key_md5=None):
    if isinstance(raw, str):
        raw = {"magnet": raw}
    if not isinstance(raw, dict):
        return []
    md5s = []
    for field in ("md5", "md5_reported", "md5s", "books", "libros", "claves"):
        value = raw.get(field)
        if isinstance(value, (list, tuple)):
            md5s.extend(str(x).strip().lower() for x in value if MD5_RE.fullmatch(str(x).strip()))
        else:
            for token in re.split(r"[,;\s]+", str(value or "")):
                if MD5_RE.fullmatch(token.strip()):
                    md5s.append(token.strip().lower())
    if key_md5 and MD5_RE.fullmatch(str(key_md5).lower()):
        md5s.append(str(key_md5).lower())
    if not md5s:
        return []
    magnet = raw.get("magnet") or raw.get("link") or raw.get("uri") or ""
    btih = str(raw.get("btih") or raw.get("infohash") or raw.get("info_hash") or raw.get("hash") or "").lower()
    if not btih and isinstance(magnet, str):
        m = re.search(r"urn:btih:([0-9a-fA-F]{40})", magnet)
        if m:
            btih = m.group(1).lower()
    if btih and HEX40_RE.fullmatch(btih) and not magnet:
        magnet = _magnet(btih, raw.get("name") or "")
    if not btih or not magnet:
        return []
    entry = dict(raw)
    entry.update({"btih": btih, "magnet": magnet, "md5": md5s[0]})
    if not entry.get("bytes"):
        entry["bytes"] = entry.get("size") or entry.get("length") or entry.get("tamano") or entry.get("bytes_torrent") or 0
    if not entry.get("size"):
        entry["size"] = entry["bytes"]
    return [dict(entry, md5=md5) for md5 in dict.fromkeys(md5s)]


def iter_torrents(source):
    """Yield normalized torrent entries from dump files, JSON indexes or a .torrent directory."""
    if not source:
        return
    p = Path(source).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"torrents source not found: {source}")
    paths = []
    if p.is_dir():
        for child in sorted(p.rglob("*")):
            if child.is_file() and child.name.lower().endswith((".torrent", ".json", ".jsonl", ".ndjson",
                                                                 ".gz", ".tsv", ".csv", ".zst", ".db", ".sqlite")):
                paths.append(child)
    else:
        paths = [p]
    for path in paths:
        name = str(path).lower()
        if name.endswith(".torrent"):
            try:
                for md5, entry in _index_torrent_file(path).items():
                    yield md5, entry
            except ValueError as exc:
                print(f"warning: {exc}", file=sys.stderr)
            continue
        try:
            if name.endswith((".db", ".sqlite", ".sqlite3")):
                rows = _iter_sqlite(path)
            elif name.endswith((".tsv", ".csv", ".tsv.gz", ".csv.gz")):
                rows = _iter_delimited(path)
            else:
                rows = _iter_json_or_lines(path)
            for row in rows:
                if not isinstance(row, dict):
                    continue
                for entry in _normalize_torrent_entry(row):
                    yield entry["md5"], entry
        except Exception as exc:  # noqa: BLE001
            print(f"warning: cannot read torrents {path}: {exc}", file=sys.stderr)


# --------------------------------------------------------------------- metadata normalization
def _first(row, *names):
    for name in names:
        if name in row and row[name] not in (None, "", []):
            value = row[name]
            if isinstance(value, (list, tuple)):
                return value[0] if value else ""
            return value
    return ""


def _joined(row, *names, sep=", "):
    for name in names:
        if name in row and row[name] not in (None, "", []):
            value = row[name]
            if isinstance(value, (list, tuple)):
                return sep.join(str(x).strip() for x in value if str(x).strip())
            return str(value).strip()
    return ""


def _md5_value(row):
    raw = _first(row, "md5", "md5_reported", "md5sum", "hash", "identifier")
    raw = str(raw or "").strip().lower()
    if MD5_RE.fullmatch(raw):
        return raw
    match = MD5_RE.search(raw)
    return match.group(1).lower() if match else ""


def _isbn13_from_row(lower):
    """Find an ISBN (prefer ISBN-13, converting ISBN-10) in any of the dump's spellings."""
    candidates = []
    for key in ("isbns", "isbn13", "isbn_13", "isbn", "isbn10", "isbn_10"):
        value = lower.get(key)
        if isinstance(value, (list, tuple)):
            candidates.extend(value)
        elif value not in (None, ""):
            candidates.append(value)
    flat = []
    for value in candidates:
        for part in re.split(r"[,;]+", str(value)):
            part = re.sub(r"[-\s]+", "", part.strip().upper())
            if part:
                flat.append(part)
    for value in flat:
        if re.fullmatch(r"\d{13}", value):
            return value
    for value in flat:
        if re.fullmatch(r"\d{9}[\dX]", value):
            core = "978" + value[:9]
            total = sum((1 if i % 2 == 0 else 3) * int(digit) for i, digit in enumerate(core))
            return core + str((10 - total % 10) % 10)
    return ""


def _cover_url_from_row(lower):
    """Extract the first usable cover URL from common catalog metadata spellings."""
    keys = ("portada", "cover", "cover_url", "cover_urls", "cover_image", "coverimage",
            "image", "image_url", "image_urls", "thumbnail", "thumbnail_url", "thumb",
            "picture", "picture_url", "cubierta", "tapa")
    def walk(value):
        if isinstance(value, str):
            text = value.strip()
            if re.match(r"^https?://\S+$", text, re.I):
                return text
        elif isinstance(value, dict):
            for k in ("url", "src", "href", "image", "cover"):
                if k in value:
                    found = walk(value[k])
                    if found:
                        return found
            for v in value.values():
                found = walk(v)
                if found:
                    return found
        elif isinstance(value, (list, tuple)):
            for v in value:
                found = walk(v)
                if found:
                    return found
        return ""
    for key in keys:
        if key in lower:
            found = walk(lower[key])
            if found:
                return found
    return ""


def normalize_metadata_row(row):
    """Map an Anna's Archive/export row to the Unburned catalog row schema."""
    if not isinstance(row, dict):
        return None
    # case-insensitive keys; Anna's Archive wraps bibliographic fields under "metadata"
    lower = {str(k).strip().lower(): v for k, v in row.items()}
    if isinstance(row.get("metadata"), dict):
        for k, v in row["metadata"].items():
            lower.setdefault(str(k).strip().lower(), v)
    md5 = _md5_value(lower)
    if not md5:
        return None
    tipo_raw = str(_first(lower, "tipo", "type", "record_type", "media_type") or "").strip().lower()
    if tipo_raw in ("", "book", "libro", "text", "texts", "bibliographic"):
        tipo = "libro"
    else:
        tipo = tipo_raw
    extension = str(_first(lower, "extension", "format", "filetype", "file_type") or "").strip().lower()
    extension = extension.lstrip(".")
    year = _first(lower, "anio", "year", "date", "publication_year")
    if isinstance(year, (list, tuple)):
        year = next((str(x) for x in year if str(x).strip()), "")
    match = re.search(r"\b(1[4-9]\d\d|20\d\d)\b", str(year or ""))
    year = match.group(1) if match else str(year or "").strip()
    isbn13 = _isbn13_from_row(lower)
    size = _first(lower, "tamano", "size", "filesize", "filesize_reported", "size_reported",
                  "file_size", "bytes", "length")
    try:
        size = int(float(size or 0))
    except (TypeError, ValueError):
        size = 0
    aacids_raw = lower.get("aacids")
    if aacids_raw is None:
        aacids_raw = lower.get("aacid") or lower.get("aacids_reported") or ""
    if isinstance(aacids_raw, (list, tuple)):
        aacids = ", ".join(str(x).strip() for x in aacids_raw if str(x).strip())
    else:
        aacids = str(aacids_raw or "").strip()
    collections = _joined(lower, "colecciones", "collections", "collection", "series", "series_list", sep=", ")
    return {
        "md5": md5,
        "tipo": tipo,
        "anio": str(year or ""),
        "idiomas": _joined(lower, "idiomas", "language", "languages", "language_original", sep=", "),
        "extension": extension,
        "tamano": size,
        "titulo": _joined(lower, "titulo", "title", "name", sep="; "),
        "autor": _joined(lower, "autor", "author", "authors", sep=", "),
        "editorial": _joined(lower, "editorial", "publisher", sep=", "),
        "edicion": _joined(lower, "edicion", "edition", sep=", "),
        "isbn13": isbn13,
        "colecciones": collections,
        "torrents": _joined(lower, "torrents", "torrent", sep=", "),
        "aacids": aacids,
        "portada": _cover_url_from_row(lower),
    }


def _direct_torrents_from_metadata(row):
    """Some dumps include magnet/btih fields directly on the metadata record."""
    lower = {str(k).strip().lower(): v for k, v in row.items()}
    md5 = _md5_value(lower)
    if not md5:
        return []
    magnet = lower.get("magnet") or lower.get("magnet_uri") or lower.get("uri")
    btih = lower.get("btih") or lower.get("infohash") or lower.get("info_hash") or lower.get("hash")
    if not magnet and not btih:
        return []
    entries = _normalize_torrent_entry({
        "md5": md5, "magnet": magnet, "btih": btih,
        "name": _first(lower, "name", "title", "titulo"),
        "bytes": _first(lower, "torrent_size", "bytes", "size", "filesize"),
        "ruta": lower.get("torrent_path") or lower.get("ruta") or lower.get("url"),
    })
    return entries


def _read_key(value):
    value = str(value or "").strip()
    if cp.HEX64_RE.match(value):
        return value.lower()
    path = Path(value).expanduser()
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SystemExit(f"cannot read publisher key {path}: {exc}")
    key = raw.splitlines()[0].strip() if raw else ""
    if not cp.HEX64_RE.match(key):
        raise SystemExit(f"invalid publisher private key in {path}")
    return key.lower()


def archive_metadata(source, limit=0):
    rows = []
    for raw in iter_metadata(source):
        row = normalize_metadata_row(raw)
        if row:
            rows.append(row)
            if limit and len(rows) >= limit:
                break
    return rows


def _split_token_values(value):
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    return [x.strip() for x in re.split(r"[,;\s]+", str(value or "")) if x.strip()]


def build_catalog(metadata_source, torrents_source=None, out_dir=DEFAULT_OUT, sequence=1,
                  private_key=None, prev_manifest_sha256=None, shard_by="language",
                  snapshot_date=None, mirrors=(), trackers=(), dht_nodes=None, limit=0,
                  created_at=None, files_metadata=None, keep_unmatched=False):
    """Import dumps and write a signed v2 sharded snapshot. Returns a result dict."""
    if dht_nodes is None:
        dht_nodes = list(ct.DEFAULT_DHT_NODES)
    key = private_key or os.environ.get("UNBURNED_PUBLISHER_KEY") or str(Path(DEFAULT_KEY_FILE).expanduser())
    if not os.path.isfile(str(Path(str(key)).expanduser())) and not cp.HEX64_RE.match(str(key).strip()):
        try:
            priv, pub = cp.generate_keypair()
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"no private key given and cannot generate one: {exc}") from exc
        key_path = Path(str(key)).expanduser()
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_text(priv + "\n", encoding="ascii")
        with __import__("contextlib").suppress(OSError):
            os.chmod(str(key_path), 0o600)
        key = priv
        print(f"generated publisher key: {key_path}", file=sys.stderr)
    private_hex = _read_key(key)
    pub_hex = cp.pubkey_from_private(private_hex)

    rows = []
    direct_entries = []
    file_aacids = {}
    file_md5s = set()

    def collect_files(source):
        if not source:
            return
        for raw in iter_metadata(source):
            if not isinstance(raw, dict):
                continue
            meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else raw
            md5 = _md5_value({str(k).lower(): v for k, v in meta.items()})
            aacid = str(raw.get("aacid") or meta.get("aacid") or "").strip()
            if md5 and aacid:
                file_md5s.add(md5)
                file_aacids.setdefault(md5, [])
                if aacid not in file_aacids[md5]:
                    file_aacids[md5].append(aacid)

    for raw in iter_metadata(metadata_source):
        if not isinstance(raw, dict):
            continue
        meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else raw
        # A zlib3_files metadata row maps md5 -> file aacid; it has no title.
        if isinstance(raw.get("metadata"), dict) and not _first(
                {str(k).lower(): v for k, v in meta.items()}, "title", "titulo", "name", "author", "autor"):
            md5 = _md5_value({str(k).lower(): v for k, v in meta.items()})
            aacid = str(raw.get("aacid") or "").strip()
            if md5 and aacid:
                file_md5s.add(md5)
                file_aacids.setdefault(md5, [])
                if aacid not in file_aacids[md5]:
                    file_aacids[md5].append(aacid)
            continue
        row = normalize_metadata_row(raw)
        if row:
            rows.append(row)
            direct_entries.extend(_direct_torrents_from_metadata(raw))
            if limit and len(rows) >= limit:
                break
    collect_files(files_metadata)
    if not rows:
        raise SystemExit("no valid metadata rows found")
    # Attach file-aacid mappings collected from either source.
    for row in rows:
        aas = file_aacids.get(row["md5"]) or []
        if aas:
            existing = [x.strip() for x in str(row.get("aacids") or "").split(",") if x.strip()]
            merged = existing + [x for x in aas if x not in existing]
            row["aacids"] = ", ".join(merged)
    known = {row["md5"] for row in rows}
    md5_by_token = {}
    for row in rows:
        md5_by_token[row["md5"]] = row["md5"]
        for a in _split_token_values(row.get("aacids")):
            md5_by_token[a.lower()] = row["md5"]
    torrents_by_md5 = {}
    seen_entries = set()

    def add_entry(key, entry):
        md5 = md5_by_token.get(str(key or "").lower())
        if not md5:
            md5 = str(entry.get("md5") or "").lower()
        if md5 not in known:
            return
        entry = dict(entry)
        entry["md5"] = md5
        marker = (md5, entry.get("btih"), entry.get("magnet"), entry.get("inicio"), entry.get("archivo"))
        if marker in seen_entries:
            return
        seen_entries.add(marker)
        torrents_by_md5.setdefault(md5, []).append(entry)

    for entry in direct_entries:
        add_entry(entry.get("md5"), entry)
    for key, entry in iter_torrents(torrents_source):
        add_entry(key, entry)
    for row in rows:
        if row["md5"] in torrents_by_md5 and not row.get("torrents"):
            row["torrents"] = "/torrents/" + row["md5"]

    out_root = Path(out_dir).expanduser().resolve()
    bundle_name = cp.bundle_name(pub_hex, sequence)
    bundle_dir = out_root / pub_hex / str(int(sequence)) / bundle_name
    manifest, manifest_bytes, raw, infohash, magnet = ct.write_sharded_bundle(
        rows, torrents_by_md5, str(bundle_dir), pub_hex, int(sequence),
        created_at=created_at, prev_manifest_sha256=prev_manifest_sha256,
        private_key=private_hex, mirrors=mirrors, shard_by=shard_by,
        snapshot_date=snapshot_date, trackers=trackers, dht_nodes=dht_nodes,
    )
    torrent_path = bundle_dir.parent / f"{bundle_name}.torrent"
    torrent_path.write_bytes(raw)
    result = {
        "ok": True,
        "torrent_file": str(torrent_path),
        "publisher": pub_hex,
        "npub": cp.npub_encode(pub_hex),
        "sequence": int(sequence),
        "bundle_dir": str(bundle_dir),
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "books": len(rows),
        "torrents": sum(len(v) for v in torrents_by_md5.values()),
        "infohash": infohash,
        "magnet": magnet,
        "files": [entry["path"] for entry in manifest.get("files") or []],
        "shards": len((manifest.get("catalog") or {}).get("shards") or []),
    }
    return result



# --------------------------------------------------------------------- streaming compact importer
def _compact_entry(md5, entry):
    """Keep only fields needed by local plans; drop bulky duplicated tracker lists."""
    if not isinstance(entry, dict):
        return None
    magnet = entry.get("magnet") or entry.get("link") or entry.get("uri") or ""
    btih = str(entry.get("btih") or entry.get("infohash") or "").lower()
    if not btih and magnet:
        match = re.search(r"urn:btih:([0-9a-zA-Z]{40})", str(magnet))
        if match:
            btih = match.group(1).lower()
    if not magnet or not HEX40_RE.fullmatch(btih or ""):
        return None
    try:
        total = int(entry.get("bytes") or entry.get("total_size") or entry.get("size") or 0)
    except (TypeError, ValueError):
        total = 0
    out = {
        "md5": md5,
        "btih": btih,
        "magnet": str(magnet),
        "ruta": entry.get("ruta") or ("/torrents/" + md5),
        "bytes": total,
    }
    for key in ("inicio", "fin", "tam", "archivo", "tipo"):
        if entry.get(key) is not None and entry.get(key) != "":
            out[key] = entry[key]
    if "tam" not in out and entry.get("size") is not None:
        out["tam"] = int(entry.get("size") or 0)
    if "archivo" not in out and (entry.get("name") or entry.get("archivo")):
        out["archivo"] = entry.get("name") or entry.get("archivo")
    return out


def _stream_private_key(private_key):
    key = private_key or os.environ.get("UNBURNED_PUBLISHER_KEY") or str(Path(DEFAULT_KEY_FILE).expanduser())
    if not os.path.isfile(str(Path(str(key)).expanduser())) and not cp.HEX64_RE.match(str(key).strip()):
        try:
            priv, _pub = cp.generate_keypair()
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"no private key given and cannot generate one: {exc}") from exc
        key_path = Path(str(key)).expanduser()
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_text(priv + "\n", encoding="ascii")
        try:
            os.chmod(str(key_path), 0o600)
        except OSError:
            pass
        key = priv
        print(f"generated publisher key: {key_path}", file=sys.stderr)
    private_hex = _read_key(key)
    return private_hex, cp.pubkey_from_private(private_hex)


def _write_torrent_sidecar(db, source):
    """Index .torrent data files into the sidecar without loading their entries into RAM."""
    if not source:
        return 0
    p = Path(source).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"torrents source not found: {source}")
    torrent_paths = []
    other_paths = []
    if p.is_dir():
        for child in sorted(p.rglob("*")):
            if not child.is_file():
                continue
            low = child.name.lower()
            if low.endswith(".torrent"):
                torrent_paths.append(child)
            elif low.endswith((".json", ".jsonl", ".ndjson", ".gz", ".tsv", ".csv", ".zst", ".db", ".sqlite", ".sqlite3")):
                other_paths.append(child)
    elif p.name.lower().endswith(".torrent"):
        torrent_paths = [p]
    else:
        other_paths = [p]
    count = 0
    for path in torrent_paths:
        try:
            info = _torrent_info(path.read_bytes())
        except Exception as exc:  # noqa: BLE001
            print(f"warning: cannot parse torrent {path}: {exc}", file=sys.stderr)
            continue
        folder = path.stem
        # Keep a compact magnet: two trackers and one web seed are enough for DHT/tracker lookup.
        magnet = _magnet(info["infohash"], "", info["trackers"][:1], info["webseeds"][:1])
        cur = db.execute(
            "INSERT INTO torrents(folder, infohash, name, total_size, magnet) VALUES(?,?,?,?,?)",
            (folder, info["infohash"], info["name"], int(info["total_size"]), magnet),
        )
        tid = cur.lastrowid
        rows = []
        for item in info["files"]:
            fname = item.get("name") or item.get("path") or ""
            match = AACID_RE.search(fname)
            if not match:
                continue
            aacid = match.group(0)
            size = int(item.get("size") or 0)
            offset = int(item.get("offset") or 0)
            ext = fname.rsplit(".", 1)[-1] if "." in fname else "bin"
            rows.append((aacid, tid, fname, offset, offset + size, size, ext))
        db.executemany(
            "INSERT OR IGNORE INTO torrent_files(aacid, torrent_id, archivo, inicio, fin, tam, tipo) "
            "VALUES(?,?,?,?,?,?,?)", rows,
        )
        db.commit()
        count += len(rows)
    # Non-.torrent indexes / direct entries are loaded into a small side table.
    for path in other_paths:
        try:
            for key, entry in iter_torrents(str(path)):
                if not isinstance(entry, dict):
                    continue
                md5 = entry.get("md5") or key
                if not MD5_RE.fullmatch(str(md5 or "").lower()):
                    continue
                db.execute("INSERT OR IGNORE INTO direct(md5, entry) VALUES(?, ?)",
                           (str(md5).lower(), json.dumps(entry, ensure_ascii=False, separators=(",", ":"))))
        except Exception as exc:  # noqa: BLE001
            print(f"warning: cannot read torrents {path}: {exc}", file=sys.stderr)
        db.commit()
    return count


def build_catalog_streaming(metadata_source, torrents_source=None, out_dir=DEFAULT_OUT, sequence=1,
                            private_key=None, prev_manifest_sha256=None, shard_by="language",
                            snapshot_date=None, mirrors=(), trackers=(), dht_nodes=None, limit=0,
                            created_at=None, files_metadata=None, keep_unmatched=False):
    """Streaming compact importer for full Anna's Archive dumps.

    The full metadata dump is too large to hold in RAM. This writes a disk
    sidecar for md5 -> file aacid and aacid -> data-torrent offsets, then feeds
    each matched metadata row directly into a per-language SQLite shard writer.
    Only records present in files_metadata (when supplied) and having a torrent
    match are kept unless keep_unmatched is set.
    """
    if dht_nodes is None:
        dht_nodes = list(ct.DEFAULT_DHT_NODES)
    from datetime import datetime, timezone

    private_hex, pub_hex = _stream_private_key(private_key)
    out_root = Path(out_dir).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    work = Path(__import__("tempfile").mkdtemp(prefix=".import-", dir=str(out_root)))
    side = sqlite3.connect(str(work / "sidecar.sqlite"))
    side.execute("PRAGMA journal_mode=OFF")
    side.execute("PRAGMA synchronous=OFF")
    side.execute("PRAGMA temp_store=FILE")
    side.executescript("""
        CREATE TABLE files (
            md5 TEXT NOT NULL,
            aacid TEXT NOT NULL,
            folder TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(md5, aacid)
        ) WITHOUT ROWID;
        CREATE INDEX idx_files_md5 ON files(md5);
        CREATE TABLE torrents (
            id INTEGER PRIMARY KEY,
            folder TEXT NOT NULL DEFAULT '',
            infohash TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL DEFAULT '',
            total_size INTEGER NOT NULL DEFAULT 0,
            magnet TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE torrent_files (
            aacid TEXT PRIMARY KEY,
            torrent_id INTEGER NOT NULL,
            archivo TEXT NOT NULL DEFAULT '',
            inicio INTEGER NOT NULL DEFAULT 0,
            fin INTEGER NOT NULL DEFAULT 0,
            tam INTEGER NOT NULL DEFAULT 0,
            tipo TEXT NOT NULL DEFAULT ''
        ) WITHOUT ROWID;
        CREATE TABLE direct (
            md5 TEXT NOT NULL,
            entry TEXT NOT NULL,
            PRIMARY KEY(md5, entry)
        ) WITHOUT ROWID;
        CREATE TABLE seen (md5 TEXT PRIMARY KEY) WITHOUT ROWID;
    """)
    writers = {}
    writer_books = {}
    writer_langs = {}
    writer_cols = {}
    torrent_count = 0
    books = 0

    def writer_for(row):
        langs = ct._language_tokens(row.get("idiomas"))
        if shard_by == "collection":
            cols = ct._collection_tokens(row.get("colecciones"))
            key = cols[0] if cols else "other"
            sid = "col-" + ct._slug(key)
        else:
            key = langs[0] if langs else "other"
            sid = "lang-" + ct._slug(key)
        if sid not in writers:
            writers[sid] = ct.ShardWriter(work / "shards" / (sid + ".sqlite"))
            writer_books[sid] = 0
            writer_langs[sid] = set()
            writer_cols[sid] = set()
        writer_books[sid] += 1
        writer_langs[sid].update(langs)
        writer_cols[sid].update(ct._collection_tokens(row.get("colecciones")))
        return writers[sid]

    def flush():
        side.commit()
        for writer in writers.values():
            writer.db.commit()

    try:
        # 1. File metadata maps md5 -> file aacid(s), which is the join key into data torrents.
        if files_metadata:
            batch = []
            for raw in iter_metadata(files_metadata):
                if not isinstance(raw, dict):
                    continue
                meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else raw
                lmeta = {str(k).strip().lower(): v for k, v in meta.items()}
                md5 = _md5_value(lmeta)
                aacid = str(raw.get("aacid") or lmeta.get("aacid") or "").strip()
                if not md5 or not aacid:
                    continue
                folder = str(raw.get("data_folder") or lmeta.get("data_folder") or "")
                batch.append((md5, aacid, folder))
                if len(batch) >= 20000:
                    side.executemany("INSERT OR IGNORE INTO files(md5, aacid, folder) VALUES(?,?,?)", batch)
                    side.commit()
                    batch = []
            if batch:
                side.executemany("INSERT OR IGNORE INTO files(md5, aacid, folder) VALUES(?,?,?)", batch)
                side.commit()
        # 2. Data .torrent files -> aacid -> (torrent metadata, file offset).
        _write_torrent_sidecar(side, torrents_source)
        # 3. Fast membership set for the comparatively small md5 catalog.
        n_files = side.execute("SELECT COUNT(DISTINCT md5) FROM files").fetchone()[0]
        known = None
        if files_metadata:
            if n_files <= 12000000:
                known = {r[0] for r in side.execute("SELECT DISTINCT md5 FROM files")}
            print(f"stream import: {n_files} file md5s, sidecar {side.execute('SELECT COUNT(*) FROM torrent_files').fetchone()[0]} torrent files", file=sys.stderr)

        def known_md5(md5):
            if not files_metadata:
                return True
            if known is not None:
                return md5 in known
            return side.execute("SELECT 1 FROM files WHERE md5=? LIMIT 1", (md5,)).fetchone() is not None

        def direct_entries(md5):
            out = []
            for (raw,) in side.execute("SELECT entry FROM direct WHERE md5=?", (md5,)):
                try:
                    out.append(json.loads(raw))
                except ValueError:
                    pass
            return out

        def torrent_entries(md5):
            out = []
            aas = []
            for row in side.execute("""
                SELECT f.aacid, tf.archivo, tf.inicio, tf.fin, tf.tam, tf.tipo,
                       t.infohash, t.magnet, t.total_size
                FROM files f
                JOIN torrent_files tf ON tf.aacid = f.aacid
                JOIN torrents t ON t.id = tf.torrent_id
                WHERE f.md5 = ?
            """, (md5,)):
                aacid, archivo, inicio, fin, tam, tipo, btih, magnet, total_size = row
                aas.append(aacid)
                out.append({
                    "md5": md5, "btih": btih, "magnet": magnet, "ruta": "/torrents/" + md5,
                    "bytes": int(total_size), "archivo": archivo,
                    "inicio": int(inicio), "fin": int(fin), "tam": int(tam), "tipo": tipo,
                })
            return aas, out

        # 4. Stream metadata records through sidecar joins into shard writers.
        for raw in iter_metadata(metadata_source):
            if not isinstance(raw, dict):
                continue
            meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else raw
            lmeta = {str(k).strip().lower(): v for k, v in meta.items()}
            # Skip file-listing rows without bibliographic fields.
            if not _first(lmeta, "title", "titulo", "name", "author", "autor"):
                continue
            row = normalize_metadata_row(raw)
            if not row:
                continue
            md5 = row["md5"]
            if not known_md5(md5):
                continue
            if side.execute("SELECT 1 FROM seen WHERE md5=?", (md5,)).fetchone():
                continue
            aas, entries = torrent_entries(md5)
            for entry in direct_entries(md5):
                compact = _compact_entry(md5, entry)
                if compact:
                    entries.append(compact)
            for entry in _direct_torrents_from_metadata(raw):
                compact = _compact_entry(md5, entry)
                if compact:
                    entries.append(compact)
            if aas:
                existing = [x.strip() for x in str(row.get("aacids") or "").split(",") if x.strip()]
                row["aacids"] = ", ".join(existing + [a for a in aas if a not in existing])
            if entries:
                row["torrents"] = "/torrents/" + md5
            elif files_metadata and not keep_unmatched:
                continue
            row = ct._normalize_shard_row(row)
            writer_for(row).add(row, entries)
            side.execute("INSERT OR IGNORE INTO seen(md5) VALUES(?)", (md5,))
            books += 1
            torrent_count += len(entries)
            if books % 2000 == 0:
                flush()
            if limit and books >= limit:
                break
        flush()
        if not books:
            raise SystemExit("no valid metadata rows found")
        shards_meta = []
        data_files = {}
        for sid in sorted(writers):
            writer = writers[sid]
            writer.close()
            rel = f"shards/{sid}.sqlite"
            path = work / "shards" / (sid + ".sqlite")
            data_files[rel] = str(path)
            shards_meta.append({
                "id": sid, "path": rel, "books": writer_books[sid],
                "bytes": os.path.getsize(path),
                "languages": sorted(writer_langs[sid]), "collections": sorted(writer_cols[sid]),
            })
        if snapshot_date is None:
            snapshot_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        summary = {
            "format_version": 2, "books": books, "torrents": torrent_count,
            "snapshot_date": snapshot_date, "shards": shards_meta,
        }
        bundle_name = cp.bundle_name(pub_hex, sequence)
        bundle_dir = out_root / pub_hex / str(int(sequence)) / bundle_name
        manifest, manifest_bytes, raw, infohash, magnet = ct.write_bundle(
            data_files, str(bundle_dir), pub_hex, int(sequence), created_at=created_at,
            prev_manifest_sha256=prev_manifest_sha256, catalog_summary=summary,
            private_key=private_hex, mirrors=mirrors, trackers=trackers, dht_nodes=dht_nodes,
        )
        torrent_path = bundle_dir.parent / f"{bundle_name}.torrent"
        torrent_path.write_bytes(raw)
        return {
            "ok": True, "torrent_file": str(torrent_path), "publisher": pub_hex,
            "npub": cp.npub_encode(pub_hex), "sequence": int(sequence), "bundle_dir": str(bundle_dir),
            "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(), "books": books,
            "torrents": torrent_count, "infohash": infohash, "magnet": magnet,
            "files": [entry["path"] for entry in manifest.get("files") or []],
            "shards": len(shards_meta),
        }
    finally:
        for writer in writers.values():
            try:
                writer.abort()
            except Exception:  # noqa: BLE001
                pass
        try:
            side.close()
        except Exception:  # noqa: BLE001
            pass
        __import__("shutil").rmtree(str(work), ignore_errors=True)



def main(argv=None):
    ap = argparse.ArgumentParser(description="Import an Anna's Archive metadata + torrents dump into an Unburned catalog snapshot")
    ap.add_argument("--metadata", required=True, help="metadata dump file or directory (JSONL/JSON/TSV/CSV/SQLite, .gz/.zst)")
    ap.add_argument("--torrents", default=None, help="torrents dump file/directory (.torrent files or JSON/JSONL index)")
    ap.add_argument("--files-metadata", default=None,
                    help="optional zlib3_files metadata dump mapping md5 -> file aacid")
    ap.add_argument("--out", default=os.environ.get("UNBURNED_BOOTSTRAP_DIR") or DEFAULT_OUT,
                    help=f"output root directory (default: {DEFAULT_OUT})")
    ap.add_argument("--sequence", type=int, default=1)
    ap.add_argument("--private-key", default=None,
                    help=f"publisher private key file/hex (default: env UNBURNED_PUBLISHER_KEY or {DEFAULT_KEY_FILE})")
    ap.add_argument("--prev-manifest", default=None, help="sha256 of previous manifest for chain upgrades")
    ap.add_argument("--shard-by", choices=("language", "collection"), default="language")
    ap.add_argument("--snapshot-date", default=None)
    ap.add_argument("--created-at", type=int, default=None)
    ap.add_argument("--mirror", action="append", default=[])
    ap.add_argument("--tracker", action="append", default=[])
    ap.add_argument("--dht-node", action="append", default=[])
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--in-memory", action="store_true",
                    help="use legacy in-memory importer (small fixtures only; full dumps use streaming)")
    ap.add_argument("--keep-unmatched", action="store_true",
                    help="keep metadata rows that have no data-torrent match (default: skip in streaming mode)")
    args = ap.parse_args(argv)
    builder = build_catalog if args.in_memory else build_catalog_streaming
    result = builder(
        args.metadata, args.torrents, out_dir=args.out, sequence=args.sequence,
        private_key=args.private_key, prev_manifest_sha256=args.prev_manifest,
        shard_by=args.shard_by, snapshot_date=args.snapshot_date, created_at=args.created_at,
        mirrors=args.mirror, trackers=args.tracker, dht_nodes=args.dht_node, limit=args.limit,
        files_metadata=args.files_metadata, keep_unmatched=args.keep_unmatched,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
