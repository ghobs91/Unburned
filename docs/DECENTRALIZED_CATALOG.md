# Decentralized catalog

The catalog is metadata, not books. Current v2 snapshots are self-contained SQLite + FTS5 shards
(keyed by language or collection), plus a signed `manifest.json` that describes their hashes and
metadata. The legacy v1 (`catalog.tsv.gz` + `torrents.json.gz`) remains accepted for existing
snapshots. A snapshot is distributed as a BitTorrent torrent and discovered through Nostr relays,
while the existing HTTP catalog mirrors remain as a fallback. Clients can subscribe to selected
shards (for example `es`) and download only those files, both over BitTorrent and HTTP.

## How the catalog was fetched before

- `unburned.py` called the configured HTTP catalog server through `remoto()` (GET/POST JSON to
  `/api/info`, `/api/search`, `/api/book/<md5>`, `/api/plan`, `/api/neighbors`, …).
- The server answered queries from its database; it was a query API, not a downloadable file.
- The local snapshot therefore captures the backing dataset as `catalog.tsv.gz` (columns from
  `catalog_torrent.COLS`) and `torrents.json.gz` (md5 → list of torrents with `url`, `btih`,
  `magnet`, `bytes`). `catalog_torrent.local_response()` is a local query shim that answers the
  same routes and shapes (`/api/info`, `/api/search`, `/api/book/<md5>`, `/api/identify`,
  `/api/neighbors`, `/api/plan`) so search, book details and planning work with no catalog server.
- Settings live in `data/config.json` (English keys on disk; the app maps them to Spanish internal
  keys in `CLAVES`). Catalog settings: `catalog_source` (`nostr` or `http`), `catalog_publishers`
  (ordered `[{"pubkey_hex","npub","label"}]`), `catalog_relays`, `catalog_shards` (list of
  shard ids/languages/collections; empty = all shards), `catalog_refresh_hours` (default
  24), `catalog_keep` (default 2), `catalog_nostr_timeout`, `catalog_torrent_timeout`,
  `catalog_http_timeout`.
- The libtorrent session is created once by `motor_piezas.Motor` (via `unburned.motor()`) and used
  for books, the piece engine and catalog seeding. `agregar_catalogo()` tracks catalog handles
  separately so they never appear in “My books”; `estado_catalogo()` exposes their progress.
- Data paths: `DATOS` is `data/` (or `UNBURNED_DATA`); snapshots live in
  `data/catalogs/<publisher-hex>/<sequence>/unburned-catalog-<pub8>-<sequence>/`, with the active
  pointer and per-publisher state in `data/catalogs/state.json`.
- `ui.html` keeps translations in `TXT` (Spanish base plus `TXT.en` and `TXT.pt` overrides) and
  renders settings in the `#p-ajustes` panel; catalog settings are in `#set-catalog`.
- Launchers (`unburned.sh`, `Unburned.bat`), `Dockerfile` and the public PyInstaller workflow install
  `libtorrent`, `coincurve`, `websockets` and `certifi`. The workflow collects `coincurve` and
  `websockets` for PyInstaller, and the CLI package includes the new modules.

## Snapshot bundle format

```
manifest.json
shards/lang-es.sqlite
shards/lang-en.sqlite
...
```

Each shard is a standalone SQLite database with a `books` table and an FTS5 index over titles,
authors, descriptions and other searchable metadata. Torrent references needed by its rows are
embedded in the shard, so a selected shard is sufficient for local search, book details and
sparse-plan generation. Legacy v1 bundles contain `manifest.json`, `catalog.tsv.gz` and
`torrents.json.gz` and are still accepted.

`manifest.json` is UTF-8 JSON. The signature covers the canonical form: JSON with sorted keys, no
whitespace, `ensure_ascii=false`, excluding `sig`; the digest signed is
`sha256(canonical_manifest_without_sig)`.

```json
{
  "format": "unburned-catalog/2",
  "publisher": "<64-hex x-only secp256k1 pubkey>",
  "sequence": 42,
  "created_at": 1790000000,
  "prev_manifest_sha256": "<64-hex or null>",
  "files": [
    {"path": "shards/lang-es.sqlite", "size": 123456, "sha256": "<64-hex>"}
  ],
  "catalog": {
    "format_version": 2,
    "books": 123456,
    "torrents": 789,
    "snapshot_date": "2026-02-08",
    "shards": [
      {"id": "lang-es", "path": "shards/lang-es.sqlite", "books": 1000,
       "bytes": 123456, "languages": ["es"], "collections": ["clasicos"]}
    ]
  },
  "sig": "<128-hex BIP-340 signature>"
}
```

Rules:

- `sequence` increases monotonically per publisher.
- `prev_manifest_sha256` is the SHA-256 of the previous snapshot's `manifest.json` bytes, or `null`
  for the first snapshot.
- `files` lists every file except `manifest.json` with size and SHA-256; paths are relative, no
  traversal, and the bundle must not contain undeclared files.
- In v2, `catalog.shards` describes each shard; a shard selector token may match a shard `id`, one of
  its `languages`, or one of its `collections`.
- The bundle directory is `unburned-catalog-<first 8 hex of publisher>-<sequence>`.

BIP-340 Schnorr is implemented with `coincurve` for both Nostr events and manifest signatures (the
same secp256k1 keypair). The Nostr pubkey is the 32-byte x-only key in hex; the UI also displays
the bech32 `npub`. Private keys are only handled by `tools/publish_catalog.py` and never shipped in
the client.

## Torrent

`create_torrent` uses **v1-only** mode so the infohash is a standard 40-hex `btih` understood by
qBittorrent and existing magnet handling. The private flag is off and no trackers are required:
DHT and PEX provide discovery. Each optional HTTP mirror of the bundle is added as a BEP 19 web seed
(`add_url_seed`), so mirrors and seeders are interchangeable; every byte is still verified against
the manifest hashes before activation.

With selected shards (`catalog_shards`), the client downloads only `manifest.json` first, computes
the required file list, and narrows libtorrent file priorities to those files (or fetches only
those paths over HTTP). It verifies only the selected shards plus shared manifest files; corrupt or
missing unselected shards do not block activation. Progress and completion are measured over the
selected files.

## Nostr announcement

Kind `30078` (NIP-78 addressable data), tag `["d", "unburned/catalog/1"]`. `content` is JSON:

```json
{
  "format": "unburned-announce/1",
  "manifest_sha256": "<64-hex sha256 of manifest.json bytes>",
  "sequence": 42,
  "infohash": "<40-hex btih>",
  "magnet": "magnet:?xt=urn:btih:<40-hex>&dn=unburned-catalog-...",
  "size": 12345678,
  "files": ["manifest.json", "catalog.tsv.gz", "torrents.json.gz"],
  "mirrors": ["https://mirror.example/catalog/unburned-catalog-ab12cd34-42/"],
  "notes": ""
}
```

Events are serialized per NIP-01: `id = sha256(JSON([0, pubkey, created_at, kind, tags, content]))`
(UTF-8, no whitespace, `ensure_ascii=false`) and `sig = schnorr(id)`. The test suite validates
against the NIP-01 example event vector. The relay client subscribes with
`{kinds:[30078], authors:[trusted pubkeys], "#d":["unburned/catalog/1"]}`, collects events until
EOSE or a short timeout, picks the highest `created_at` per publisher, and closes. It uses only
outbound websockets (plus `certifi` for TLS trust); no listening ports or services are added.

## Trust model and rollback protection

- Client settings hold an ordered list of trusted publishers (`{pubkey_hex, npub, label}`) and a
  list of relay URLs. Default relays are public relays (`relay.damus.io`, `nos.lol`,
  `relay.primal.net`, `relay.nostr.band`) and can be overridden. Trusted publishers are empty by
  default and can come from `catalog_publishers` in config, `UNBURNED_TRUSTED_PUBLISHERS`, or
  `data/trusted_publishers.json`. No publisher is hardcoded; the UI can add/remove an npub.
- With trusted publishers configured, the app tries Nostr discovery → torrent first, and falls back
  to the HTTP mirror URL from the announcement on failure or stall; if none are configured it
  behaves exactly like the old HTTP-only app.
- v1 uses the first publisher in the ordered trust list that has a valid snapshot. Cross-publisher
  merging is out of scope for v1 (future work).
- Per publisher the client stores the highest accepted `sequence` and manifest hash. It rejects an
  announcement with a lower `sequence`, or the same `sequence` with a different manifest hash, as
  well as one whose event signature or author does not
  match a trusted publisher, whose `manifest_sha256` does not match the downloaded manifest, whose
  manifest signature is invalid, whose `prev_manifest_sha256` does not match the previously accepted
  manifest (except the first accepted snapshot), or whose selected file size/hash does not match.
- A failed refresh never deletes a working catalog. The previous snapshot is kept as fallback and
  both active and previous snapshots keep seeding while the app runs; snapshots older than
  `catalog_keep` (default 2) are garbage-collected.

### Threat notes

- **Compromised publisher:** the user removes that npub from Settings → Catalog, which immediately
  switches to the next trusted publisher or back to HTTP. Signatures cannot be forged or revoked
  without removing trust.
- **Relay censorship / outage:** multiple relays and multiple mirrors are configured; an
  announcement only needs one relay and the snapshot bytes only need one seeder or mirror. An
  announcement can also be carried out-of-band and added via `publish_catalog.py`.
- **Mirror poisoning / malicious seeder:** impossible without breaking the manifest signature,
  `manifest_sha256` match, and per-file hashes/sizes. A poisoned mirror fails verification and the
  next mirror/seed is tried.
- **Rollback / replay:** sequences are monotonic and `prev_manifest_sha256` chains accepted
  manifests; an old signed announcement or snapshot is rejected.
- **Privacy:** Nostr relay operators see the client IP and the pubkeys/filter it subscribes to, as
  with any public relay; torrent peers see the client IP while seeding, as with any torrent. The app
  only makes outbound connections and opens no new listening ports.

## Publishing a snapshot

`tools/publish_catalog.py` is the publisher CLI (consumer clients never contain a private key).

```sh
# generate a publisher keypair (0600 file, default ~/.config/unburned/publisher.key)
python tools/publish_catalog.py --gen-key

# build a snapshot, torrent and signed event without contacting relays
python tools/publish_catalog.py --catalog /path/to/export \
  --key-file ~/.config/unburned/publisher.key --sequence 0 \
  --mirror-url https://mirror.example/catalog/unburned-catalog-ab12cd34-0/ \
  --output-dir ./snapshots --dry-run --print-event

# publish to relays (omit --relay to use the client defaults)
python tools/publish_catalog.py --catalog /path/to/export \
  --key-file ~/.config/unburned/publisher.key --sequence 1 \
  --mirror-url https://mirror.example/catalog/unburned-catalog-ab12cd34-1/ \
  --relay wss://relay.damus.io --output-dir ./snapshots
```

`--catalog` accepts a directory containing v1 `catalog.tsv[.gz]` and `torrents.json[.gz]`, or a TSV /
JSON / SQLite file. The publisher builds v2 sharded bundles automatically (sharded by primary
language; rows without a language go to `lang-other`). By default the sequence is the previous local
snapshot's sequence + 1; `--created-at`, `--notes`, and repeated `--mirror-url` / `--relay` are
optional. The command prints publisher hex, npub, sequence, snapshot directory, `.torrent`, manifest
hash, infohash, magnet and event id. A mirror is just an HTTP server serving the snapshot directory
(for example `python -m http.server`) at the mirror URL.

## Manual end-to-end verification

1. Generate a test key with `publish_catalog.py --gen-key --key-file /tmp/pub.key` and note the
   printed npub.
2. Prepare an export directory (`catalog.tsv`, `torrents.json`; see the format above), serve it with
   a local HTTP mirror, and run `publish_catalog.py --dry-run` to inspect the manifest/torrent.
3. Publish with `publish_catalog.py --relay wss://relay.damus.io ... --mirror-url http://127.0.0.1:8898/<bundle>/`.
4. Start a second profile: `UNBURNED_DATA=/tmp/profile python unburned.py --no-browser --port 8790`
   with `catalog_source=nostr`, `catalog_publishers` containing that npub, and `catalog_relays`
   containing the relay. The app should discover the event, try the torrent, fall back to the HTTP
   mirror if the swarm has no peers, verify and activate the snapshot, and show it as seeding in
   `GET /api/catalog/status`.
5. Query `GET http://127.0.0.1:8790/api/search?q=...` and `/api/book/<md5>` with the HTTP catalog
   server killed (or pointed at a closed port): results still come from the active snapshot.
6. Kill the mirror too; the activated snapshot continues to answer and seed. Removing the npub
   from Settings (or POSTing `{"catalogo_pubs": []}` to `/api/config`) makes the app fall back to
   the old HTTP catalog path (`/api/search` then reaches the configured catalog server).
7. Restore/restart with the same data directory: the active and previous snapshots are seeded
   again by the existing libtorrent session.
