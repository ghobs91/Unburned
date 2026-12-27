# SPDX-License-Identifier: AGPL-3.0-or-later
"""Signed catalog manifests and NIP-01 events for The Unburned.

One secp256k1 key per publisher. Manifest signatures are BIP-340 Schnorr over
sha256(canonical JSON without the sig field). Nostr events are signed with the
same BIP-340 primitive over the NIP-01 event id.
"""
import hashlib
import json
import os
import re

try:
    from coincurve import PrivateKey, PublicKeyXOnly
except ImportError:  # the HTTP-only path still works without coincurve
    PrivateKey = None
    PublicKeyXOnly = None

CATALOG_FORMAT = "unburned-catalog/2"
CATALOG_FORMAT_V1 = "unburned-catalog/1"
ANNOUNCE_FORMAT = "unburned-announce/1"
ANNOUNCE_KIND = 30078
ANNOUNCE_D_TAG = "unburned/catalog/1"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
HEX128_RE = re.compile(r"^[0-9a-f]{128}$")


class ProtocolError(ValueError):
    pass


def canonical_json(obj):
    """Deterministic UTF-8 bytes: sorted keys, no whitespace, non-ASCII literal."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_hex(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _require_coincurve():
    if PrivateKey is None or PublicKeyXOnly is None:
        raise ProtocolError("missing dependency: coincurve (pip install coincurve)")


def _priv(key):
    if PrivateKey is None:
        raise ProtocolError("missing dependency: coincurve (pip install coincurve)")
    if isinstance(key, PrivateKey):
        return key
    if isinstance(key, str):
        key = bytes.fromhex(key)
    if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
        raise ProtocolError("private key must be 32 bytes / 64 hex chars")
    try:
        return PrivateKey(bytes(key))
    except Exception as exc:  # noqa: BLE001
        raise ProtocolError("invalid private key") from exc


def pubkey_from_private(key):
    return _priv(key).public_key_xonly.format().hex()


def generate_keypair():
    priv = PrivateKey()
    return priv.secret.hex(), priv.public_key_xonly.format().hex()


# --------------------------------------------------------------------- bech32 / npub
_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _polymod(values):
    gen = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]
    chk = 1
    for v in values:
        b = chk >> 25
        chk = ((chk & 0x1FFFFFF) << 5) ^ v
        for i in range(5):
            if (b >> i) & 1:
                chk ^= gen[i]
    return chk


def _hrp_expand(hrp):
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


def _convertbits(data, frombits, tobits, pad=True):
    acc = bits = 0
    ret = []
    maxv = (1 << tobits) - 1
    for value in data:
        if value < 0 or value >> frombits:
            raise ProtocolError("invalid bech32 data")
        acc = (acc << frombits) | value
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if pad:
        if bits:
            ret.append((acc << (tobits - bits)) & maxv)
    elif bits >= frombits or ((acc << (tobits - bits)) & maxv):
        raise ProtocolError("invalid bech32 padding")
    return ret


def bech32_encode(hrp, data):
    values = _hrp_expand(hrp) + data
    polymod = _polymod(values + [0, 0, 0, 0, 0, 0]) ^ 1
    checksum = [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(_CHARSET[d] for d in data + checksum)


def bech32_decode(bech):
    if not isinstance(bech, str) or any(ord(x) < 33 or ord(x) > 126 for x in bech):
        raise ProtocolError("invalid bech32 string")
    if bech.lower() != bech and bech.upper() != bech:
        raise ProtocolError("mixed-case bech32 string")
    bech = bech.lower()
    pos = bech.rfind("1")
    if pos < 1 or pos + 7 > len(bech):
        raise ProtocolError("invalid bech32 string")
    hrp, data_part = bech[:pos], bech[pos + 1:]
    if not all(c in _CHARSET for c in data_part):
        raise ProtocolError("invalid bech32 character")
    data = [_CHARSET.find(c) for c in data_part]
    if _polymod(_hrp_expand(hrp) + data) != 1:
        raise ProtocolError("invalid bech32 checksum")
    return hrp, data[:-6]


def npub_encode(pubkey_hex):
    pubkey_hex = pubkey_hex.lower()
    if not HEX64_RE.match(pubkey_hex):
        raise ProtocolError("invalid public key hex")
    return bech32_encode("npub", _convertbits(bytes.fromhex(pubkey_hex), 8, 5))


def npub_decode(npub):
    hrp, data = bech32_decode(npub)
    if hrp != "npub":
        raise ProtocolError("not an npub")
    raw = bytes(_convertbits(data, 5, 8, pad=False))
    if len(raw) != 32:
        raise ProtocolError("invalid npub length")
    return raw.hex()


def parse_pubkey(value):
    """Accept 64-hex x-only pubkey or npub; return 64-hex lowercase."""
    value = (value or "").strip()
    if value.lower().startswith("npub1"):
        return npub_decode(value)
    value = value.lower()
    if not HEX64_RE.match(value):
        raise ProtocolError("invalid publisher public key")
    return value


# --------------------------------------------------------------------- manifests
def manifest_unsigned(manifest):
    if not isinstance(manifest, dict):
        raise ProtocolError("manifest must be an object")
    return {k: v for k, v in manifest.items() if k != "sig"}


def manifest_signing_hash(manifest):
    return hashlib.sha256(canonical_json(manifest_unsigned(manifest))).digest()


def validate_manifest_fields(manifest):
    if not isinstance(manifest, dict):
        raise ProtocolError("manifest must be an object")
    fmt = manifest.get("format")
    if fmt not in (CATALOG_FORMAT, CATALOG_FORMAT_V1):
        raise ProtocolError("unsupported manifest format")
    pubkey = manifest.get("publisher")
    if not isinstance(pubkey, str) or not HEX64_RE.match(pubkey):
        raise ProtocolError("invalid publisher pubkey")
    if not isinstance(manifest.get("sequence"), int) or isinstance(manifest.get("sequence"), bool) or manifest["sequence"] < 0:
        raise ProtocolError("invalid sequence")
    if not isinstance(manifest.get("created_at"), int) or isinstance(manifest.get("created_at"), bool):
        raise ProtocolError("invalid created_at")
    prev = manifest.get("prev_manifest_sha256")
    if prev is not None and (not isinstance(prev, str) or not HEX64_RE.match(prev)):
        raise ProtocolError("invalid prev_manifest_sha256")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise ProtocolError("manifest has no files")
    seen = set()
    for entry in files:
        if not isinstance(entry, dict):
            raise ProtocolError("invalid file entry")
        path = entry.get("path")
        if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path or ".." in path.split("/"):
            raise ProtocolError("unsafe file path in manifest")
        if path == "manifest.json" or path in seen:
            raise ProtocolError("duplicate or reserved file path in manifest")
        seen.add(path)
        if not isinstance(entry.get("size"), int) or entry["size"] < 0:
            raise ProtocolError("invalid file size")
        if not isinstance(entry.get("sha256"), str) or not HEX64_RE.match(entry["sha256"]):
            raise ProtocolError("invalid file sha256")
    if not isinstance(manifest.get("catalog"), dict):
        raise ProtocolError("invalid catalog summary")
    shards = manifest["catalog"].get("shards")
    if shards is not None:
        if fmt != CATALOG_FORMAT:
            raise ProtocolError("shards require catalog format v2")
        if not isinstance(shards, list) or not shards:
            raise ProtocolError("invalid catalog shards")
        shard_ids = set()
        for shard in shards:
            if not isinstance(shard, dict):
                raise ProtocolError("invalid shard entry")
            sid = shard.get("id")
            if not isinstance(sid, str) or not sid or sid in shard_ids:
                raise ProtocolError("invalid or duplicate shard id")
            shard_ids.add(sid)
            spath = shard.get("path")
            if not isinstance(spath, str) or not spath or spath.startswith("/") or "\\" in spath or ".." in spath.split("/"):
                raise ProtocolError("unsafe shard path in manifest")
            if spath not in seen:
                raise ProtocolError("shard path not listed in manifest files")
            if not isinstance(shard.get("books"), int) or isinstance(shard.get("books"), bool) or shard["books"] < 0:
                raise ProtocolError("invalid shard book count")
            for field in ("languages", "collections"):
                vals = shard.get(field, [])
                if not isinstance(vals, list) or any(not isinstance(x, str) for x in vals):
                    raise ProtocolError(f"invalid shard {field}")
    return True


def shard_selection(manifest, wanted_shards=None):
    """Return selected shard records for a manifest.

    wanted_shards=None/empty selects all shards. A token matches a shard id, one of
    its languages, or one of its collections. Raises ProtocolError on unknown tokens.
    """
    shards = ((manifest.get("catalog") or {}).get("shards") or [])
    if not shards:
        if wanted_shards:
            raise ProtocolError("snapshot has no shards")
        return []
    tokens = []
    if wanted_shards:
        if isinstance(wanted_shards, str):
            wanted_shards = [x for x in re.split(r"[,\s]+", wanted_shards) if x]
        tokens = [str(x).strip().lower() for x in wanted_shards if str(x).strip()]
    if not tokens:
        return list(shards)
    selected, matched = [], set()
    for shard in shards:
        vals = {shard["id"].lower()}
        vals.update(str(x).lower() for x in shard.get("languages") or [])
        vals.update(str(x).lower() for x in shard.get("collections") or [])
        if vals & set(tokens):
            selected.append(shard)
            matched |= vals & set(tokens)
    if not selected:
        raise ProtocolError(f"no catalog shards match: {', '.join(tokens)}")
    unknown = sorted(set(tokens) - matched)
    # A token like "en" may match the shard id "lang-en" via the language metadata;
    # if a configured token did not match anything, fail loudly rather than silently
    # downloading an incomplete catalog.
    if unknown:
        raise ProtocolError(f"unknown catalog shard selector: {', '.join(unknown)}")
    return selected


def bundle_required_paths(manifest, wanted_shards=None):
    """Relative file paths that must exist for a (possibly selective) snapshot."""
    declared = [entry["path"] for entry in manifest["files"]]
    shards = (manifest.get("catalog") or {}).get("shards") or []
    if not shards:
        return list(declared)
    selected = shard_selection(manifest, wanted_shards)
    shard_paths = {s["path"] for s in shards}
    required = [s["path"] for s in selected]
    # Any non-shard files in the manifest (e.g. shared metadata) are always required.
    required.extend(p for p in declared if p not in shard_paths)
    return required


def sign_manifest(manifest, private_key):
    validate_manifest_fields({**manifest, "sig": "0" * 128})
    unsigned = manifest_unsigned(manifest)
    sig = _priv(private_key).sign_schnorr(manifest_signing_hash(unsigned), None)
    out = dict(unsigned)
    out["sig"] = sig.hex()
    return out


def verify_manifest(manifest):
    validate_manifest_fields(manifest)
    sig = manifest.get("sig")
    if not isinstance(sig, str) or not HEX128_RE.match(sig):
        raise ProtocolError("invalid manifest signature encoding")
    _require_coincurve()
    try:
        ok = PublicKeyXOnly(bytes.fromhex(manifest["publisher"])).verify(
            bytes.fromhex(sig), manifest_signing_hash(manifest))
    except Exception as exc:  # noqa: BLE001
        raise ProtocolError("invalid manifest signature") from exc
    if not ok:
        raise ProtocolError("invalid manifest signature")
    return True


def bundle_name(publisher_hex, sequence):
    publisher_hex = publisher_hex.lower()
    if not HEX64_RE.match(publisher_hex):
        raise ProtocolError("invalid publisher public key")
    return f"unburned-catalog-{publisher_hex[:8]}-{int(sequence)}"


def verify_bundle(bundle_dir, expected_manifest_sha256=None, trusted_publisher=None, state=None, wanted_shards=None):
    """Verify a snapshot directory and anti-rollback chain.

    state: None or {"sequence": int, "manifest_sha256": str} of the last accepted snapshot.
    Returns (manifest, manifest_bytes, manifest_sha256).
    """
    manifest_path = os.path.join(bundle_dir, "manifest.json")
    try:
        with open(manifest_path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise ProtocolError("missing manifest.json") from exc
    digest = hashlib.sha256(raw).hexdigest()
    if expected_manifest_sha256 is not None and digest != expected_manifest_sha256.lower():
        raise ProtocolError("manifest sha256 does not match the announcement")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProtocolError("manifest.json is not valid UTF-8 JSON") from exc
    verify_manifest(manifest)
    if trusted_publisher is not None and manifest["publisher"] != trusted_publisher.lower():
        raise ProtocolError("manifest publisher is not trusted")
    if state:
        if manifest["sequence"] <= int(state.get("sequence", -1)):
            raise ProtocolError("sequence rollback rejected")
        if manifest.get("prev_manifest_sha256") != state.get("manifest_sha256"):
            raise ProtocolError("manifest chain mismatch")
    declared = {entry["path"] for entry in manifest["files"]}
    required = set(bundle_required_paths(manifest, wanted_shards))
    for entry in manifest["files"]:
        if entry["path"] not in required:
            continue
        full = os.path.join(bundle_dir, *entry["path"].split("/"))
        if not os.path.isfile(full):
            raise ProtocolError(f"missing bundle file: {entry['path']}")
        if os.path.getsize(full) != entry["size"]:
            raise ProtocolError(f"size mismatch: {entry['path']}")
        h = hashlib.sha256()
        with open(full, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        if h.hexdigest() != entry["sha256"]:
            raise ProtocolError(f"sha256 mismatch: {entry['path']}")
    # Every file in the bundle other than manifest.json must be declared.
    for root, _dirs, files in os.walk(bundle_dir):
        for name in files:
            rel = os.path.relpath(os.path.join(root, name), bundle_dir).replace(os.sep, "/")
            if rel != "manifest.json" and rel not in declared:
                raise ProtocolError(f"undeclared file in bundle: {rel}")
    return manifest, raw, digest


# --------------------------------------------------------------------- NIP-01 events
def event_id(event):
    payload = [0, event["pubkey"], event["created_at"], event["kind"], event["tags"], event["content"]]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def validate_event_structure(event):
    if not isinstance(event, dict):
        raise ProtocolError("event must be an object")
    for key in ("id", "pubkey"):
        value = event.get(key)
        if not isinstance(value, str) or not HEX64_RE.match(value):
            raise ProtocolError(f"invalid event {key}")
    sig = event.get("sig")
    if not isinstance(sig, str) or not HEX128_RE.match(sig):
        raise ProtocolError("invalid event sig")
    if not isinstance(event.get("created_at"), int) or isinstance(event.get("created_at"), bool):
        raise ProtocolError("invalid event created_at")
    if not isinstance(event.get("kind"), int) or isinstance(event.get("kind"), bool):
        raise ProtocolError("invalid event kind")
    if not isinstance(event.get("tags"), list) or not all(isinstance(t, list) and all(isinstance(x, str) for x in t) for t in event["tags"]):
        raise ProtocolError("invalid event tags")
    if not isinstance(event.get("content"), str):
        raise ProtocolError("invalid event content")
    return True


def sign_event(event, private_key, aux=b""):
    pub = pubkey_from_private(private_key)
    unsigned = {
        "pubkey": pub,
        "created_at": int(event["created_at"]),
        "kind": int(event["kind"]),
        "tags": event["tags"],
        "content": event["content"],
    }
    ev_id = event_id(unsigned)
    sig = _priv(private_key).sign_schnorr(bytes.fromhex(ev_id), aux).hex()
    return {**unsigned, "id": ev_id, "sig": sig}


def verify_event(event):
    validate_event_structure(event)
    if event_id(event) != event["id"]:
        raise ProtocolError("event id mismatch")
    _require_coincurve()
    try:
        ok = PublicKeyXOnly(bytes.fromhex(event["pubkey"])).verify(bytes.fromhex(event["sig"]), bytes.fromhex(event["id"]))
    except Exception as exc:  # noqa: BLE001
        raise ProtocolError("invalid event signature") from exc
    if not ok:
        raise ProtocolError("invalid event signature")
    return True


def build_announcement(pubkey, created_at, content):
    return {
        "pubkey": pubkey,
        "created_at": int(created_at),
        "kind": ANNOUNCE_KIND,
        "tags": [["d", ANNOUNCE_D_TAG]],
        "content": json.dumps(content, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
    }


def parse_announcement_event(event):
    """Validate a NIP-01 event and its unburned-announce/1 content. Returns parsed dict."""
    verify_event(event)
    if event.get("kind") != ANNOUNCE_KIND:
        raise ProtocolError("unexpected event kind")
    tags = event.get("tags") or []
    if not any(isinstance(t, list) and len(t) >= 2 and t[0] == "d" and t[1] == ANNOUNCE_D_TAG for t in tags):
        raise ProtocolError("missing unburned d tag")
    try:
        content = json.loads(event["content"])
    except ValueError as exc:
        raise ProtocolError("announcement content is not JSON") from exc
    if not isinstance(content, dict) or content.get("format") != ANNOUNCE_FORMAT:
        raise ProtocolError("unsupported announcement format")
    for key in ("manifest_sha256",):
        if not isinstance(content.get(key), str) or not HEX64_RE.match(content[key]):
            raise ProtocolError(f"invalid announcement {key}")
    if not isinstance(content.get("sequence"), int) or isinstance(content.get("sequence"), bool):
        raise ProtocolError("invalid announcement sequence")
    ih = content.get("infohash")
    if not isinstance(ih, str) or not re.match(r"^[0-9a-f]{40}$", ih):
        raise ProtocolError("invalid announcement infohash")
    if not isinstance(content.get("magnet"), str) or "xt=urn:btih:" not in content["magnet"]:
        raise ProtocolError("invalid announcement magnet")
    if not isinstance(content.get("size"), int) or content["size"] < 0:
        raise ProtocolError("invalid announcement size")
    if not isinstance(content.get("files"), list) or not all(isinstance(x, str) for x in content["files"]):
        raise ProtocolError("invalid announcement files")
    if not isinstance(content.get("mirrors"), list) or not all(isinstance(x, str) for x in content["mirrors"]):
        raise ProtocolError("invalid announcement mirrors")
    npub = content.get("npub")
    if npub is None:
        npub = npub_encode(event["pubkey"])
    elif not isinstance(npub, str):
        raise ProtocolError("invalid announcement npub")
    else:
        try:
            if npub_decode(npub) != event["pubkey"].lower():
                raise ProtocolError("announcement npub does not match signer")
        except ProtocolError as exc:
            raise ProtocolError(str(exc)) from exc
    trackers = content.get("trackers", [])
    if not isinstance(trackers, list) or not all(isinstance(x, str) for x in trackers):
        raise ProtocolError("invalid announcement trackers")
    return {
        "event_id": event["id"], "pubkey": event["pubkey"], "npub": npub, "created_at": event["created_at"],
        "sequence": content["sequence"], "manifest_sha256": content["manifest_sha256"],
        "infohash": ih.lower(), "magnet": content["magnet"], "size": content["size"],
        "files": content["files"], "mirrors": content["mirrors"], "trackers": trackers,
        "notes": content.get("notes") or "",
    }
