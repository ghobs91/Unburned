#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Build, sign, torrent and publish a catalog snapshot for The Unburned.

The private publisher key never leaves this process or its key file. Publishing is
a CLI-only operation; the desktop app is a consumer.

Examples:
  python tools/publish_catalog.py --gen-key
  python tools/publish_catalog.py --catalog data/export --mirror-url https://mirror.example/catalog/
  python tools/publish_catalog.py --catalog data/export --sequence 1 --dry-run --print-event
"""
import argparse
import csv
import datetime as _dt
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import catalog_protocol as cp  # noqa: E402
import catalog_torrent as ct  # noqa: E402
import nostr_discovery as nd  # noqa: E402

DEFAULT_KEY_FILE = "~/.config/unburned/publisher.key"
DEFAULT_OUTPUT_DIR = "~/.config/unburned/snapshots"
DEFAULT_SEQ_DIRS = ("unburned-catalog-*",)


def _die(msg, code=2):
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(code)


def _read_key(path):
    try:
        raw = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except OSError as exc:
        _die(f"cannot read key file {path}: {exc}")
    key = raw.splitlines()[0].strip() if raw else ""
    if not cp.HEX64_RE.match(key):
        _die(f"invalid private key in {path}")
    return key


def _write_key(path, key_hex):
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (key_hex + "\n").encode("ascii"))
    finally:
        os.close(fd)
    with __import__("contextlib").suppress(OSError):
        os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(p))
    with __import__("contextlib").suppress(OSError):
        os.chmod(str(p), 0o600)


def cmd_gen_key(key_file, force=False):
    p = Path(key_file).expanduser()
    if p.exists() and not force:
        _die(f"key file already exists: {p} (use --force to overwrite)")
    priv, pub = cp.generate_keypair()
    _write_key(p, priv)
    npub = cp.npub_encode(pub)
    print(f"key_file: {p}")
    print(f"pubkey: {pub}")
    print(f"npub: {npub}")
    return 0


def _looks_like_tsv(path):
    name = path.name.lower()
    return name.endswith((".tsv", ".tsv.gz", ".txt"))


def _gzip_to(src_rows, dst):
    with gzip.open(dst, "wt", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        for row in src_rows:
            w.writerow(row)


def _read_tsv_rows(path):
    path = Path(path)
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(str(path), "rt", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.reader(fh, delimiter="\t")
        header = next(reader, None)
        if header is None:
            return []
        if header and header[0] in ct.COLS:
            names = header
            first = None
        else:
            names = ct.COLS
            first = header
        rows = []
        if first:
            rows.append(dict(zip(names, first)))
        for row in reader:
            if row:
                rows.append(dict(zip(names, row)))
        return rows


def _gzip_text_open(dst, encoding="utf-8"):
    """Text handle over a deterministic gzip stream (mtime=0, filename hidden)."""
    import io
    raw = open(dst, "wb")
    gz = gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0)
    txt = io.TextIOWrapper(gz, encoding=encoding, newline="")
    return raw, gz, txt


def _export_rows_to_tsv_gz(rows, dst):
    raw, gz, txt = _gzip_text_open(dst)
    try:
        w = csv.writer(txt, delimiter="\t", lineterminator="\n")
        w.writerow(ct.COLS)
        for row in rows:
            w.writerow([row.get(c, "") for c in ct.COLS])
    finally:
        txt.close(); gz.close(); raw.close()


def _count_torrents(obj):
    if isinstance(obj, dict):
        return len(obj)
    if isinstance(obj, list):
        return len(obj)
    return 0


def _sqlite_export(src, workdir):
    db = sqlite3.connect(str(src))
    db.row_factory = sqlite3.Row
    try:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        if not tables:
            _die(f"SQLite file {src} has no tables")
        lower = {t.lower(): t for t in tables}
        # preferred catalog table
        table = None
        for cand in ("catalog", "catalogo", "books", "libros"):
            if cand in lower:
                table = lower[cand]
                break
        if not table:
            # find table whose columns overlap the known catalog columns
            for t in tables:
                cols = {r[1].lower() for r in db.execute(f'PRAGMA table_info("{t.replace(chr(34), chr(34) * 2)}")')}
                if len(cols & set(ct.COLS)) >= 5:
                    table = t
                    break
        if table:
            cols = [r[1] for r in db.execute(f'PRAGMA table_info("{table.replace(chr(34), chr(34) * 2)}")')]
            colmap = {c.lower(): c for c in cols}
            rows = []
            for r in db.execute(f'SELECT * FROM "{table.replace(chr(34), chr(34) * 2)}"'):
                d = {k: r[k] for k in r.keys()}
                norm = {}
                for c in ct.COLS:
                    src_col = colmap.get(c)
                    norm[c] = d.get(src_col, "") if src_col else ""
                rows.append(norm)
        else:
            _die(f"SQLite file {src} has no recognizable catalog table (tables: {', '.join(tables)})")
        trows = None
        for cand in ("torrents", "torrent"):
            if cand in lower:
                cols = [r[1] for r in db.execute(f'PRAGMA table_info("{lower[cand]}")')]
                trows = [{k: r[k] for k in r.keys()} for r in
                         db.execute(f'SELECT * FROM "{lower[cand]}"')]
                break
        data_files = {}
        books_path = os.path.join(workdir, ct.CATALOG_DATA_FILE)
        _export_rows_to_tsv_gz(rows, books_path)
        data_files[ct.CATALOG_DATA_FILE] = books_path
        if trows is not None:
            tpath = os.path.join(workdir, ct.CATALOG_TORRENTS_FILE)
            rawf, gzf, txtf = _gzip_text_open(tpath)
            try:
                json.dump(trows, txtf, ensure_ascii=False, sort_keys=True)
            finally:
                txtf.close(); gzf.close(); rawf.close()
            data_files[ct.CATALOG_TORRENTS_FILE] = tpath
        return data_files, len(rows), _count_torrents(trows) if trows is not None else 0
    finally:
        db.close()


def _prepare_catalog(catalog_path, workdir):
    """Normalize a source export into snapshot data files.

    Accepted inputs:
      * directory containing catalog.tsv(.gz) and optionally torrents.json(.gz), or TSV files
      * catalog.tsv / catalog.tsv.gz
      * torrents.json (only) + optional books TSV
      * SQLite db with a books/catalog table using COLS column names (and optional torrents table)
    Returns (data_files {relpath: src}, summary dict).
    """
    p = Path(catalog_path).expanduser()
    if not p.exists():
        _die(f"catalog path does not exist: {p}")
    data_files = {}
    book_count = 0
    torrent_count = 0
    cat_dir = None
    if p.is_dir():
        cat_dir = p
        candidates = [p / ct.CATALOG_DATA_FILE, p / "catalog.tsv", p / "catalog.tsv.gz"]
        tsv = next((x for x in candidates if x.is_file()), None)
        if tsv is None:
            tsv_files = sorted(x for x in p.iterdir() if _looks_like_tsv(x))
            if not tsv_files:
                _die(f"no catalog TSV/TSV.GZ found in {p}")
            rows = []
            for f in tsv_files:
                rows.extend(_read_tsv_rows(f))
            out = os.path.join(workdir, ct.CATALOG_DATA_FILE)
            _export_rows_to_tsv_gz(rows, out)
            data_files[ct.CATALOG_DATA_FILE] = out
            book_count = len(rows)
        else:
            if tsv.name == "catalog.tsv" or tsv.name == ct.CATALOG_DATA_FILE:
                if tsv.name.endswith(".gz"):
                    shutil.copyfile(tsv, os.path.join(workdir, ct.CATALOG_DATA_FILE))
                    book_count = len(_read_tsv_rows(tsv))
                else:
                    rows = _read_tsv_rows(tsv)
                    out = os.path.join(workdir, ct.CATALOG_DATA_FILE)
                    _export_rows_to_tsv_gz(rows, out)
                    book_count = len(rows)
                data_files[ct.CATALOG_DATA_FILE] = os.path.join(workdir, ct.CATALOG_DATA_FILE)
        tjson = next((x for x in (p / ct.CATALOG_TORRENTS_FILE, p / "torrents.json", p / "torrents.json.gz")
                      if x.is_file()), None)
        if tjson is not None:
            try:
                with (gzip.open if tjson.name.endswith(".gz") else open)(tjson, "rt", encoding="utf-8") as fh:
                    tobj = json.load(fh)
            except Exception as exc:  # noqa: BLE001
                _die(f"invalid torrents JSON {tjson}: {exc}")
            out = os.path.join(workdir, ct.CATALOG_TORRENTS_FILE)
            rawf, gzf, txtf = _gzip_text_open(out)
            try:
                json.dump(tobj, txtf, ensure_ascii=False, sort_keys=True)
            finally:
                txtf.close(); gzf.close(); rawf.close()
            data_files[ct.CATALOG_TORRENTS_FILE] = out
            torrent_count = _count_torrents(tobj)
    elif p.suffix.lower() in (".sqlite", ".sqlite3", ".db"):
        data_files, book_count, torrent_count = _sqlite_export(p, workdir)
    elif p.name.endswith((".tsv", ".tsv.gz", ".txt")):
        rows = _read_tsv_rows(p)
        out = os.path.join(workdir, ct.CATALOG_DATA_FILE)
        if p.name.endswith(".gz"):
            shutil.copyfile(p, out)
        else:
            _export_rows_to_tsv_gz(rows, out)
        data_files[ct.CATALOG_DATA_FILE] = out
        book_count = len(rows)
    elif p.name.endswith(".json"):
        with open(p, encoding="utf-8") as fh:
            tobj = json.load(fh)
        out = os.path.join(workdir, ct.CATALOG_TORRENTS_FILE)
        rawf, gzf, txtf = _gzip_text_open(out)
        try:
            json.dump(tobj, txtf, ensure_ascii=False, sort_keys=True)
        finally:
            txtf.close(); gzf.close(); rawf.close()
        data_files[ct.CATALOG_TORRENTS_FILE] = out
        torrent_count = _count_torrents(tobj)
    else:
        _die(f"unsupported catalog input: {p} (use a TSV/TSV.GZ, JSON torrents, SQLite db or a directory)")
    if not data_files:
        _die(f"could not prepare any data files from {p}")
    summary = {"books": book_count, "torrents": torrent_count,
               "snapshot_date": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")}
    return data_files, summary


def find_previous(output_dir, pubkey):
    """Return (sequence, manifest_sha256) of newest local snapshot for this publisher."""
    out = Path(output_dir).expanduser()
    prefix = f"unburned-catalog-{pubkey[:8]}-"
    best = None
    if out.is_dir():
        for d in out.iterdir():
            if not d.is_dir() or not d.name.startswith(prefix):
                continue
            try:
                seq = int(d.name[len(prefix):])
            except ValueError:
                continue
            mpath = d / "manifest.json"
            if not mpath.is_file():
                continue
            if best is None or seq > best[0]:
                best = (seq, hashlib.sha256(mpath.read_bytes()).hexdigest())
    return best


def build_parser():
    ap = argparse.ArgumentParser(description="Build/sign/torrent/publish a signed catalog snapshot for The Unburned")
    ap.add_argument("--gen-key", action="store_true", help="generate a publisher keypair and write the private key")
    ap.add_argument("--force", action="store_true", help="with --gen-key: overwrite an existing key file")
    ap.add_argument("--catalog", help="source data: directory, TSV/TSV.GZ, torrents JSON or SQLite db")
    ap.add_argument("--bundle", help="publish an already built signed bundle directory (manifest.json + shards) without rebuilding")
    ap.add_argument("--key-file", default=DEFAULT_KEY_FILE, help=f"publisher private key file (default {DEFAULT_KEY_FILE})")
    ap.add_argument("--sequence", type=int, default=None, help="snapshot sequence (default: previous local +1)")
    ap.add_argument("--created-at", type=int, default=None, help="unix timestamp for manifest and event")
    ap.add_argument("--mirror-url", action="append", default=[], help="HTTP mirror URL of the snapshot directory (repeatable)")
    ap.add_argument("--tracker", action="append", default=[], help="optional BitTorrent tracker URL hint (repeatable; DHT is used first by default)")
    ap.add_argument("--dht-node", action="append", default=[], help="DHT bootstrap node host:port (repeatable; defaults to public DHT routers)")
    ap.add_argument("--relay", action="append", default=[], help="Nostr relay URL (repeatable; default: client defaults)")
    ap.add_argument("--nip65-relay", action="append", default=[], help="write relay URL to advertise in publisher NIP-65 kind 10002 (repeatable; default: --relay values)")
    ap.add_argument("--no-relay-list", action="store_true", help="do not publish a NIP-65 relay list event")
    ap.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help=f"where snapshots and .torrent files go (default {DEFAULT_OUTPUT_DIR})")
    ap.add_argument("--dry-run", action="store_true", help="build everything and skip connecting to relays")
    ap.add_argument("--print-event", action="store_true", help="print the signed Nostr event JSON")
    ap.add_argument("--notes", default="", help="optional announcement notes")
    return ap


def _finish_publish(a, key, pub, npub, sequence, bundle_dir, torrent_path, manifest_sha,
                   infohash, magnet, files, mirrors, trackers, created_at, size, prev_sha=None):
    event = nd.make_announcement_event(
        key, created_at, manifest_sha, sequence, infohash, magnet, size,
        files, mirrors, notes=a.notes, trackers=trackers)
    relays = [nd.normalize_relay(r) for r in (a.relay or []) if nd.normalize_relay(r)]
    if not relays:
        relays = list(nd.DEFAULT_RELAYS)
    print(f"publisher_hex: {pub}")
    print(f"npub: {npub}")
    print(f"sequence: {sequence}")
    print("catalog_transport: dht-first" + (" (tracker hints: " + ", ".join(trackers) + ")" if trackers else " (trackers: none)"))
    print(f"snapshot_dir: {bundle_dir}")
    print(f"torrent_file: {torrent_path}")
    print(f"manifest_sha256: {manifest_sha}")
    print(f"infohash: {infohash}")
    print(f"magnet: {magnet}")
    print(f"event_id: {event['id']}")
    if prev_sha:
        print(f"prev_manifest_sha256: {prev_sha}")
    if a.print_event or a.dry_run:
        print(json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    if a.dry_run:
        print(f"dry_run: would publish to {len(relays)} relay(s): {', '.join(relays)}")
        return 0
    if not relays:
        print("error: no relay configured; pass at least one --relay", file=sys.stderr)
        return 2
    print(f"publishing to {len(relays)} relay(s)...")
    results = nd.publish_event(relays, event, private_key=key)
    for relay, ok, detail in results:
        print(f"relay {relay}: {'ok' if ok else 'FAILED'} ({detail})")
    if not any(ok for _r, ok, _d in results):
        print("error: no relay accepted the event", file=sys.stderr)
        return 1
    if not a.no_relay_list:
        nip_relays = [nd.normalize_relay(r) for r in (a.nip65_relay or relays) if nd.normalize_relay(r)]
        if nip_relays:
            relay_event = nd.make_relay_list_event(key, nip_relays, created_at=created_at)
            relay_results = nd.publish_event(relays, relay_event, private_key=key)
            for relay, ok, detail in relay_results:
                print(f"relay-list {relay}: {'ok' if ok else 'FAILED'} ({detail})")
    return 0


def _publish_existing_bundle(a, key, pub, npub):
    bundle_dir = Path(a.bundle).expanduser().resolve()
    manifest_path = bundle_dir / "manifest.json"
    if not manifest_path.is_file():
        _die(f"bundle manifest not found: {manifest_path}")
    manifest_bytes = manifest_path.read_bytes()
    try:
        manifest = json.loads(manifest_bytes)
        cp.verify_manifest(manifest)
    except Exception as exc:  # noqa: BLE001
        _die(f"invalid bundle manifest: {exc}")
    if ct.normalize_publisher(manifest.get("publisher", ""))["pubkey_hex"] != pub:
        _die("bundle publisher does not match --key-file")
    trackers = [t.strip() for t in a.tracker if t.strip()]
    mirrors = [m.strip() for m in a.mirror_url if m.strip()]
    dht_nodes = []
    for raw_node in a.dht_node:
        host, sep, port = str(raw_node).strip().rpartition(":")
        if not sep or not host or not port.isdigit():
            _die(f"invalid --dht-node {raw_node!r}; expected host:port")
        dht_nodes.append((host.strip("[]"), int(port)))
    if not dht_nodes:
        dht_nodes = list(ct.DEFAULT_DHT_NODES)
    raw_torrent, infohash, magnet = ct.build_catalog_torrent(
        str(bundle_dir), mirrors, trackers=trackers, dht_nodes=dht_nodes)
    out_dir = bundle_dir.parent
    bundle_name = bundle_dir.name
    torrent_path = out_dir / f"{bundle_name}.torrent"
    if torrent_path.exists():
        if torrent_path.read_bytes() != raw_torrent:
            _die(f"existing torrent {torrent_path} does not match bundle and --tracker/--mirror/--dht-node hints")
    else:
        torrent_path.write_bytes(raw_torrent)
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    files = ["manifest.json"] + [e["path"] for e in manifest["files"]]
    size = len(manifest_bytes) + sum(int(e["size"]) for e in manifest.get("files", []))
    created_at = int(a.created_at if a.created_at is not None else manifest.get("created_at", 0))
    sequence = int(manifest.get("sequence", 0))
    return _finish_publish(a, key, pub, npub, sequence, bundle_dir, torrent_path,
                           manifest_sha, infohash, magnet, files, mirrors, trackers,
                           created_at, size, manifest.get("previous_manifest_sha256"))


def main(argv=None):
    ap = build_parser()
    a = ap.parse_args(argv)
    if a.gen_key:
        return cmd_gen_key(a.key_file, force=a.force)
    if not a.catalog and not a.bundle:
        ap.error("--catalog or --bundle is required (or use --gen-key)")
    if a.catalog and a.bundle:
        ap.error("use either --catalog or --bundle, not both")

    key = _read_key(a.key_file)
    pub = cp.pubkey_from_private(key)
    npub = cp.npub_encode(pub)
    if a.bundle:
        return _publish_existing_bundle(a, key, pub, npub)
    out_dir = Path(a.output_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    prev = find_previous(out_dir, pub)
    if a.sequence is None:
        if prev is None:
            _die("no previous local snapshot found; pass --sequence explicitly for the first snapshot")
        sequence = prev[0] + 1
        prev_sha = prev[1]
    else:
        sequence = int(a.sequence)
        if sequence < 0:
            _die("--sequence must be >= 0")
        prev_sha = None
        if prev is not None:
            if sequence <= prev[0]:
                _die(f"--sequence {sequence} must be greater than previous local sequence {prev[0]}")
            # Any newer snapshot chains from the last locally published manifest,
            # even when the publisher deliberately skips sequence numbers.
            prev_sha = prev[1]
        elif sequence > 0:
            # No local chain to continue; the manifest explicitly starts a new chain.
            prev_sha = None

    bundle_name = cp.bundle_name(pub, sequence)
    bundle_dir = out_dir / bundle_name
    workdir = tempfile.mkdtemp(prefix="unburned-publish-")
    try:
        data_files, summary = _prepare_catalog(a.catalog, workdir)
        if summary.get("books") == 0 and summary.get("torrents") == 0:
            print("warning: snapshot summary reports zero books and zero torrents", file=sys.stderr)
        if bundle_dir.exists():
            shutil.rmtree(bundle_dir)
        mirrors = [m.strip() for m in a.mirror_url if m.strip()]
        trackers = [t.strip() for t in a.tracker if t.strip()]
        dht_nodes = []
        for raw_node in a.dht_node:
            host, sep, port = str(raw_node).strip().rpartition(":")
            if not sep or not host or not port.isdigit():
                _die(f"invalid --dht-node {raw_node!r}; expected host:port")
            dht_nodes.append((host.strip("[]"), int(port)))
        if not dht_nodes:
            dht_nodes = list(ct.DEFAULT_DHT_NODES)
        rows = _read_tsv_rows(Path(data_files[ct.CATALOG_DATA_FILE])) if ct.CATALOG_DATA_FILE in data_files else []
        torrents_raw = []
        if ct.CATALOG_TORRENTS_FILE in data_files:
            try:
                with gzip.open(data_files[ct.CATALOG_TORRENTS_FILE], "rt", encoding="utf-8") as fh:
                    torrents_raw = json.load(fh)
            except Exception as exc:  # noqa: BLE001
                _die(f"invalid normalized torrents data: {exc}")
        try:
            manifest, manifest_bytes, torrent_bytes, infohash, magnet = ct.write_sharded_bundle(
                rows, torrents_raw, str(bundle_dir), pub, sequence, created_at=a.created_at,
                prev_manifest_sha256=prev_sha, private_key=key, mirrors=mirrors,
                snapshot_date=summary.get("snapshot_date"), trackers=trackers, dht_nodes=dht_nodes)
        except cp.ProtocolError as exc:
            _die(str(exc))
        torrent_path = out_dir / f"{bundle_name}.torrent"
        torrent_path.write_bytes(torrent_bytes)
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        files = ["manifest.json"] + [e["path"] for e in manifest["files"]]
        size = len(manifest_bytes) + sum(int(e["size"]) for e in manifest["files"])
        created_at = int(a.created_at if a.created_at is not None else manifest["created_at"])
        return _finish_publish(a, key, pub, npub, sequence, bundle_dir, torrent_path,
                               manifest_sha, infohash, magnet, files, mirrors, trackers,
                               created_at, size, prev_sha)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
