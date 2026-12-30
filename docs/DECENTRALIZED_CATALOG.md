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
- Settings live in `data/config.json` (English keys on disk; the app maps them to legacy internal
  catalog field names in `CLAVES`). Catalog settings: `catalog_source` (`nostr` or `http`), `catalog_publishers`
  (ordered `[{"pubkey_hex","npub","label"}]`), `catalog_relays`, `catalog_shards` (list of
  shard ids/languages/collections; empty = all shards), `catalog_refresh_hours` (default
  24), `catalog_keep` (default 2), `catalog_nostr_timeout`, `catalog_torrent_timeout`,
  `catalog_http_timeout`, `catalog_bootstrap` (local signed bundle paths), `catalog_nip65`,
  `catalog_trackers`, `catalog_dht_nodes`.
- The libtorrent session is created once by `piece_engine.Motor` (via `unburned.motor()`) and used
  for books, the piece engine and catalog seeding. `agregar_catalogo()` tracks catalog handles
  separately so they never appear in “My books”; `estado_catalogo()` exposes their progress.
- Data paths: `DATOS` is `data/` (or `UNBURNED_DATA`); snapshots live in
  `data/catalogs/<publisher-hex>/<sequence>/unburned-catalog-<pub8>-<sequence>/`, with the active
  pointer and per-publisher state in `data/catalogs/state.json`.
- `ui.html` keeps translations in `TXT` (English base plus `TXT.pt` overrides) and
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
standard BitTorrent clients and existing magnet handling. The private flag is off and no trackers are required:
DHT is the primary discovery path and PEX supplements it. The importer and publisher include the
default public DHT bootstrap nodes in the `.torrent` (with `--dht-node` overriding them), while
trackers remain optional hints. Each optional HTTP mirror of the bundle is added as a BEP 19 web seed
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
  "npub": "npub1<64-hex publisher pubkey>",
  "manifest_sha256": "<64-hex sha256 of manifest.json bytes>",
  "sequence": 42,
  "infohash": "<40-hex btih>",
  "magnet": "magnet:?xt=urn:btih:<40-hex>&dn=unburned-catalog-...",
  "size": 12345678,
  "files": ["manifest.json", "shards/lang-es.sqlite"],
  "mirrors": ["https://mirror.example/catalog/unburned-catalog-ab12cd34-42/"],
  "trackers": ["udp://tracker.example:6969/announce"],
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
  list of relay URLs. The built-in defaults (`nostr_discovery.DEFAULT_RELAYS`) are eight widely used
  public relays verified live for reads (and, with NIP-42 AUTH where required, writes) on
  2026-12-26: `relay.damus.io`, `nos.lol`, `relay.primal.net`, `relay.snort.social`,
  `offchain.pub`, `nostr.mom`, `nostr.bitcoiner.social`, and `relay.nostr.net`. Override them with
  `catalog_relays` / `UNBURNED_CATALOG_RELAYS`; an empty list also falls back to these defaults.
  Use `catalog_source=http` to skip Nostr discovery. Trusted publishers are empty by default and
  can come from `catalog_publishers` in config, `UNBURNED_TRUSTED_PUBLISHERS`, or
  `data/trusted_publishers.json`. No publisher is hardcoded; the UI can add/remove an npub.
- Publisher discovery and explicit trust: `CatalogManager.discover_publishers()` queries the
  configured relays for kind `30078` events on `d=unburned/catalog/1` with no author filter,
  signature-checks every event, keeps the highest `(created_at, event_id)` per publisher, and
  returns candidate announcements separately from the trusted list. Discovery never trusts or
  activates anything: the UI shows untrusted candidates under Settings → Catalog → Discovered
  publishers, and only clicking Trust (`POST /api/catalog/trust`) persists the key in
  `data/trusted_publishers.json` and starts a verified refresh. Removing a publisher
  (`POST /api/catalog/untrust`) deletes it from the trust file and any config list; discovery also
  runs once at startup and on demand via `GET /api/catalog/discover`.
- With trusted publishers configured, the app tries Nostr discovery → torrent first, and falls back
  to the HTTP mirror URL from the announcement on failure or stall; if none are configured it
  behaves exactly like the old HTTP-only app.
- Multi-publisher merging: the client keeps an independent verified snapshot per trusted publisher
  and merges their catalog rows deterministically. A row with the same `md5` is flagged `dup` when
  publishers disagree on its content; ordering follows the trusted publisher list, then sequence.
  The highest valid sequence per publisher wins independently, so one stale or missing publisher
  does not hide newer snapshots from another.
- Per publisher the client stores the highest accepted `sequence` and manifest hash. It rejects an
  announcement with a lower `sequence`, or the same `sequence` with a different manifest hash, as
  well as one whose event signature or author does not
  match a trusted publisher, whose `manifest_sha256` does not match the downloaded manifest, whose
  manifest signature is invalid, whose `prev_manifest_sha256` does not match the previously accepted
  manifest (except the first accepted snapshot), or whose selected file size/hash does not match.
- A failed refresh never deletes a working catalog. `ensure_seeding()` seeds every active trusted
  publisher and each publisher's `:previous` fallback snapshot at bootstrap, after refresh/rotation
  and after trust changes, so multiple publishers and a sequence transition stay seeded together;
  snapshots older than `catalog_keep` (default 2) are garbage-collected only when not active/previous.

### Threat notes

- **Compromised publisher:** the user removes that npub from Settings → Catalog, which immediately
  drops that publisher’s merged rows and switches to remaining trusted publishers or back to HTTP.
  Signatures cannot be forged or revoked without removing trust.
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

## Local-first startup (tiers 0–4)

No publisher or HTTP domain is hardcoded; built-in default relays are public Nostr relays. The default local-first path is:

- **Tier 0 — local bootstrap:** on startup `CatalogManager.bootstrap()` scans
  `catalog_bootstrap` / `UNBURNED_CATALOG_BOOTSTRAP` paths plus `data/catalogs/bootstrap`
  for signed bundles. Each bundle is fully verified (manifest signature, hashes, declared
  files) before its publisher is persisted in `data/trusted_publishers.json` and the snapshot
  is activated, trusted and seeded immediately. Nothing is trusted from a directory name; only
  a valid signature is accepted, and an older sequence never replaces a newer active one.
- **Tier 1 — Docker/Compose defaults:** the container includes `tools/`, `zstandard`, and the
  `/data/catalogs/bootstrap` default path. Compose passes
  `UNBURNED_CATALOG_BOOTSTRAP=${UNBURNED_CATALOG_BOOTSTRAP:-/data/catalogs/bootstrap}`. Existing
  `config.json` settings are never overwritten by environment defaults.
- **Tier 2 — NIP-65 relay discovery:** with `catalog_nip65` enabled (default), the built-in or
  configured bootstrap relays are queried for trusted publishers’ kind `10002` relay lists
  (`make_relay_list_event` in `nostr_discovery.py`). Discovered write relays are cached per
  publisher in `state.json` and used before falling back to the last known-good relays; a valid
  list with no write relays clears stale cached relays. Discovery failure never blocks startup.
- **Tier 2b — client NIP-65 outbox for the community:** when `comunidad_nip65` is enabled
  (default), the community client discovers and caches each known participant’s kind `10002`
  relay list (`data/community_relays.json`), uses their **write** (outbox) relays for reading
  community events alongside the configured relays, and publishes its own events and relay list
  to its write relays. On join it advertises a kind `10002` list; cached entries expire after a
  day and discovery failures fall back to the configured relays. Disable with
  `UNBURNED_COMMUNITY_NIP65=false` or `comunidad_nip65: false`.
- **Tier 3 — DHT-first torrent publishing:** `catalog_dht_nodes`, `publish_catalog.py` and the
  importer default to the public DHT bootstrap nodes, so snapshots are discoverable over DHT/PEX
  without relying on trackers. `catalog_trackers` and `--tracker` remain optional hints and do
  not change the v1 infohash. Mirrors are optional web seeds; the engine seeds every active
  publisher immediately after verification.
- **Tier 4 — local covers and decentralized community:** the local app serves covers extracted
  from the user’s own EPUB/CBZ/FB2/MOBI files first (`/api/cover/<md5>` and
  `/api/my-cover/<md5>`). Only when a book has no embedded cover does it fall back to Open
  Library by ISBN, and then to the optional configured server cache; UI cards show a generated
  colored cover when all sources miss. Community comments, reports, verification,
  guardian/map summaries and forum data are signed Nostr events (kind `30079`, tag
  `t=unburned/community/1`) stored locally in `community_events.json` and relayed through
  `comunidad_relays` (plus NIP-65 outbox relays); no community server is required.
  `comunidad_fuente` accepts `auto` (local unless an explicit HTTP server is configured),
  `local`, or `http`.


## Decentralized community

`nostr_community.py` replaces the central community API with signed Nostr events. People still
join with a nickname and receive a local token (the private key encoded as `tls_<hex>`), without
email or password. Every profile, forum thread/comment, book comment/report/verification, vote,
guardian/map summary and moderation flag is a BIP-340 signed event:

- kind `30079` (addressable), tag `t=unburned/community/1`, tag `d=unburned/community/1/<type>/<id>`;
- the event body is JSON; signatures, author pubkeys and hashes are verified before events are
  accepted, and replaceable events keep the highest `created_at`;
- local events are cached in `community_events.json` under `DATOS`; relays are queried with
  `{kinds:[30079], "#t":["unburned/community/1"]}` and configured through `comunidad_relays` /
  `UNBURNED_COMMUNITY_RELAYS` (defaults to the same public relays as catalog discovery; an empty
  value also falls back to those defaults). To disable local community and use an HTTP server
  instead, set `comunidad_fuente=http` and configure `servidor`. `comunidad_sync_min` sets the
  background sync interval in minutes (default 15).
- `/api/c/challenge`, `/api/c/join`, `/api/c/me`, threads, comments, reports, votes, verification,
  summaries, blocks/pieces, guardians and map routes are served locally by `nostr_community.handle`.
- Moderation is decentralized: reports and flags are events, `pending`/`blocked`/`moderate` are
  not decided by a central authority. Relay operators see client IPs and pubkeys as with any
  public relay, and the local cache is not a global spam filter.

### Importing an Anna’s Archive dump

`tools/import_annas_archive.py` converts local Anna’s Archive metadata and torrent dumps into a
signed v2 snapshot without network access:

```sh
python tools/import_annas_archive.py \
  --metadata /path/to/zlib3_records.jsonl.seekable.zst \
  --files-metadata /path/to/zlib3_files_metadata.jsonl.seekable.zst \
  --torrents /path/to/data-torrents/ \
  --out data/catalogs/bootstrap \
  --sequence 1 \
  --tracker udp://tracker.opentrackr.org:1337/announce \
  --dht-node router.example:6881
```

`--metadata` accepts JSONL/JSON/TSV/CSV/SQLite, plain or `.gz`/`.zst`. For a full Anna’s
Archive dump, pass the `files` metadata stream via `--files-metadata` and the directory of
`annas_archive_data__aacid__zlib3_files__*.torrent` files via `--torrents`. The default
streaming importer writes a disk sidecar (`md5 → aacid → data torrent + file range`) and feeds
matched records directly into per-language SQLite shards; it never holds the full dump in RAM.
`--in-memory` selects the legacy all-in-memory path for small fixtures. Descriptions are
dropped and per-book torrent entries keep only the compact magnet plus file range, so a full
catalog stays small. `--torrents` also accepts JSON/JSONL indexes, and metadata records carrying
magnets are used directly.

Rows are normalized to `catalog_torrent.COLS` and associated by MD5; when `--files-metadata`
is supplied, rows without a file/torrent match are skipped unless `--keep-unmatched` is added.
The tool writes a sharded bundle with `manifest.json` and `.torrent` under
`<out>/<publisher-hex>/<sequence>/unburned-catalog-<pub8>-<sequence>/` and prints a JSON summary.
A publisher key is read from `--private-key`, `UNBURNED_PUBLISHER_KEY`, or
`~/.config/unburned/publisher.key`; if none exists a key is generated with mode `0600`.
Shader files are hard-linked into the final bundle when possible, avoiding a second copy of the
full catalog on the same filesystem.

The resulting directory is directly usable as a local bootstrap source (`--out` defaults to
`data/catalogs/bootstrap`, the tier-0 default). Re-running with `--prev-manifest <sha256>` builds
a chained upgrade.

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

# publish to relays (uses the built-in live relays unless --relay is passed)
python tools/publish_catalog.py --catalog /path/to/export \
  --key-file ~/.config/unburned/publisher.key --sequence 1 \
  --mirror-url https://mirror.example/catalog/unburned-catalog-ab12cd34-1/ \
  --relay wss://relay.example --output-dir ./snapshots
```

`--catalog` accepts a directory containing v1 `catalog.tsv[.gz]` and `torrents.json[.gz]`, or a TSV /
JSON / SQLite file. The publisher builds v2 sharded bundles automatically (sharded by primary
language; rows without a language go to `lang-other`). Publishing is DHT-first: public DHT
bootstrap nodes are embedded by default and `--tracker` is optional (`--dht-node` overrides the
defaults). By default the sequence is the previous local snapshot's sequence + 1; `--created-at`,
`--notes`, and repeated `--mirror-url` / `--relay` are optional. The command prints publisher hex, npub, sequence, snapshot directory, `.torrent`, manifest
hash, infohash, magnet and event id. A mirror is just an HTTP server serving the snapshot directory
(for example `python -m http.server`) at the mirror URL.

To announce an already built bundle (for example the compact full catalog written by
`tools/import_annas_archive.py`) without rebuilding it, pass `--bundle` instead of `--catalog` and
repeat the same `--tracker`/`--mirror-url`/`--dht-node` hints used to build its `.torrent`:

```sh
python tools/publish_catalog.py --bundle data/catalogs/bootstrap/<publisher>/3/unburned-catalog-<pub8>-3 \
  --key-file ~/.config/unburned/publisher.key \
  --tracker udp://tracker.opentrackr.org:1337/announce --dry-run --print-event
```

The tool checks the manifest signature and publisher key, rebuilds the deterministic torrent to
verify it matches the sibling `.torrent`, then signs and prints/publishes the kind `30078`
announcement (with `d=unburned/catalog/1`, publisher npub, sequence, manifest hash, infohash and
trackers).

## Manual end-to-end verification

Local-first smoke test (no relay or server required):

1. Import a small fixture dump with `python tools/import_annas_archive.py --metadata ... --out data/catalogs/bootstrap --limit 2`.
2. Start `UNBURNED_DATA=/tmp/profile python unburned.py --no-browser --port 8790` with `catalog_source=nostr` and no publishers.
3. Call `GET /api/catalog/status`: `active.source` should be `bootstrap`, the publisher should be in `trusted`, and the snapshot should be active; after `bootstrap()` the bundle is seeded by the engine.
4. Search with the HTTP server unset/killed: `/api/search` and `/api/book/<md5>` should answer from the local snapshot; `/api/cover/<md5>` should serve a local file cover if the matching book is present.
5. With no community server configured, open a book and post a comment or report: it is stored
   locally as a signed kind `30079` event and served by `/api/c/book/<md5>` with no HTTP server.
   With relays configured it syncs across profiles; `community_source=http` restores the old
   server-only behavior.

1. Generate a test key with `publish_catalog.py --gen-key --key-file /tmp/pub.key` and note the
   printed npub.
2. Prepare an export directory (`catalog.tsv`, `torrents.json`; see the format above), serve it with
   a local HTTP mirror, and run `publish_catalog.py --dry-run` to inspect the manifest/torrent.
3. Publish with `publish_catalog.py --mirror-url http://127.0.0.1:8898/<bundle>/` (uses the built-in
   live relays, answering NIP-42 AUTH when a relay requests it) or pass explicit `--relay` values.
4. Start a second profile: `UNBURNED_DATA=/tmp/profile python unburned.py --no-browser --port 8790`
   with `catalog_source=nostr` and `catalog_relays` containing the relay. Open **Settings → Catalog
   → Discover publishers** (`GET /api/catalog/discover`): the published announcement should appear
   as an untrusted candidate, with no active snapshot yet. Press Trust (`POST /api/catalog/trust`)
   or add the npub manually. The app should then discover the event, try the torrent, fall back to
   the HTTP mirror if the swarm has no peers, verify and activate the snapshot, and show it as
   seeding in `GET /api/catalog/status`.
5. Query `GET http://127.0.0.1:8790/api/search?q=...` and `/api/book/<md5>` with the HTTP catalog
   server killed (or pointed at a closed port): results still come from the active snapshot.
6. Kill the mirror too; the activated snapshot continues to answer and seed. Removing the npub
   from Settings (or POSTing `{"catalog_publishers": []}` to `/api/config`) makes the app fall back to
   the old HTTP catalog path (`/api/search` then reaches the configured catalog server).
7. Restore/restart with the same data directory: the active and previous snapshots are seeded
   again by the existing libtorrent session.
