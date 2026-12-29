# SPDX-License-Identifier: AGPL-3.0-or-later
"""Minimal Nostr relay client for catalog discovery (NIP-01 / NIP-78).

Only outbound websocket connections; no listening ports and no accounts. The
client subscribes for kind 30078 events tagged d=unburned/catalog/1 authored
by the trusted publishers, verifies every event locally, and returns the
newest valid announcement per publisher. Heavy Nostr SDKs are deliberately not
required: websockets + coincurve cover everything here.
"""
import json
import ssl
import time
import uuid

from catalog_protocol import (
    ANNOUNCE_D_TAG, ANNOUNCE_FORMAT, ANNOUNCE_KIND, ProtocolError, build_announcement,
    npub_encode, parse_announcement_event, parse_pubkey, sign_event, verify_event,
)

# Public relays checked live (NIP-01/NIP-78 reads) on 2026-12-26. Some require
# NIP-42 AUTH for writes; publish_event() signs that challenge with the publisher
# key when private_key is supplied. Override with catalogo_relays / --relay.
DEFAULT_RELAYS = [
    "wss://relay.damus.io",
    "wss://nos.lol",
    "wss://relay.primal.net",
    "wss://relay.snort.social",
    "wss://offchain.pub",
    "wss://nostr.mom",
    "wss://nostr.bitcoiner.social",
    "wss://relay.nostr.net",
]
RELAY_LIST_KIND = 10002
NIP42_AUTH_KIND = 22242
MAX_RELAYS_PER_PUBLISHER = 20


def normalize_relay(url):
    url = (url or "").strip()
    if not url:
        return ""
    if not url.startswith(("ws://", "wss://")):
        url = "wss://" + url
    return url.rstrip("/")


def _ssl_context():
    """System trust store plus certifi (bundled by PyInstaller / installed by the launchers)."""
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(certifi.where())
    except Exception:  # noqa: BLE001
        pass
    return ctx


def _connect_kwargs(url, timeout):
    kwargs = {"open_timeout": min(timeout, 5), "close_timeout": 1, "max_size": 2 ** 20}
    if url.startswith("wss://"):
        kwargs["ssl"] = _ssl_context()
    return kwargs


def _websockets_connect():
    try:
        from websockets.sync.client import connect
        return connect
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("websockets is not installed (pip install websockets)") from exc


def relay_filter(authors, d_tag=ANNOUNCE_D_TAG):
    return {"kinds": [ANNOUNCE_KIND], "authors": sorted({a.lower() for a in authors if a}), "#d": [d_tag]}


def relay_list_filter(authors):
    """NIP-65 kind 10002 filter: no #d tag, replaceable event per author."""
    return {"kinds": [RELAY_LIST_KIND], "authors": sorted({a.lower() for a in authors if a})}


class RelayEvents(list):
    """Raw EVENT dicts from one relay, plus whether that relay was reachable."""

    def __init__(self, events=(), *, ok=False, error=None, eose=False):
        super().__init__(events)
        self.ok = bool(ok)
        self.error = error
        self.eose = bool(eose)


def fetch_events(relay, authors, d_tag=ANNOUNCE_D_TAG, timeout=6.0, kind=None, filter_obj=None):
    """Subscribe, collect EVENT frames until EOSE or timeout, then close.

    Returns a RelayEvents list (still a plain list for callers/tests) carrying
    `.ok`, `.error` and `.eose` diagnostics for the settings relay status panel.
    """
    connect = _websockets_connect()
    url = normalize_relay(relay)
    result = RelayEvents()
    if not url:
        result.error = "relay vacío"
        return result
    sub = uuid.uuid4().hex[:16]
    deadline = time.time() + float(timeout)
    connected = False
    try:
        with connect(url, **_connect_kwargs(url, timeout)) as ws:
            connected = True
            result.ok = True
            if filter_obj is None:
                filter_obj = relay_list_filter(authors) if kind == RELAY_LIST_KIND else relay_filter(authors, d_tag)
            ws.send(json.dumps(["REQ", sub, filter_obj], separators=(",", ":")))
            while time.time() < deadline:
                remaining = max(0.05, deadline - time.time())
                try:
                    raw = ws.recv(timeout=remaining)
                except TimeoutError:
                    break
                if raw is None:
                    break
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "replace")
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, list) or not msg:
                    continue
                if msg[0] == "EVENT" and len(msg) >= 3 and isinstance(msg[2], dict):
                    result.append(msg[2])
                elif msg[0] == "EOSE":
                    result.eose = True
                    break
            try:
                ws.send(json.dumps(["CLOSE", sub]))
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001 - one dead relay must not stop the others
        result.ok = connected
        result.error = str(exc) or exc.__class__.__name__
    return result


def discover(relays, authors, timeout=6.0, d_tag=ANNOUNCE_D_TAG, details=None):
    """Query relays in parallel, verify events, choose highest created_at per publisher.

    Returns ({pubkey: parsed_announcement}, [errors]). If `details` is a dict, it
    is filled with one reachability record per relay (same keys as the UI uses).
    """
    authors = [parse_pubkey(a) for a in (authors or [])]
    if not authors:
        return {}, []
    relays = [normalize_relay(r) for r in (relays or [])]
    relays = [r for r in relays if r]
    results, errors = {}, []
    events = []
    checked_at = int(time.time())

    def detail_for(relay):
        if details is None:
            return None
        return details.setdefault(relay, {
            "relay": relay, "ok": None, "error": None, "eose": False,
            "checked_at": checked_at,
        })

    for relay in relays:
        detail_for(relay)
    try:
        import concurrent.futures as cf
        with cf.ThreadPoolExecutor(max_workers=min(8, max(1, len(relays)))) as ex:
            futs = {ex.submit(fetch_events, r, authors, d_tag, timeout): r for r in relays}
            for fut in cf.as_completed(futs):
                relay = futs[fut]
                info = detail_for(relay)
                try:
                    raw = fut.result()
                    if info is not None:
                        if isinstance(raw, RelayEvents):
                            info.update(ok=raw.ok, error=raw.error, eose=raw.eose)
                        else:
                            # Monkeypatched or custom clients returning a plain list.
                            info.update(ok=True, error=None)
                    events.extend((relay, ev) for ev in raw)
                except Exception as exc:  # noqa: BLE001
                    message = str(exc) or exc.__class__.__name__
                    if info is not None:
                        info.update(ok=False, error=message, eose=False)
                    errors.append(f"{relay}: {message}")
    except Exception as exc:  # noqa: BLE001
        message = str(exc) or exc.__class__.__name__
        for relay in relays:
            info = detail_for(relay)
            if info is not None and info.get("ok") is None:
                info.update(ok=False, error=message, eose=False)
        errors.append(message)
    trusted = set(authors)
    for relay, ev in events:
        try:
            parsed = parse_announcement_event(ev)
        except (ProtocolError, ValueError):
            continue
        if parsed["pubkey"] not in trusted:
            continue
        old = results.get(parsed["pubkey"])
        if old is None or (parsed["created_at"], parsed["event_id"]) > (old["created_at"], old["event_id"]):
            results[parsed["pubkey"]] = parsed
    return results, errors


def discover_publishers(relays, timeout=6.0, d_tag=ANNOUNCE_D_TAG, details=None):
    """Find published catalog announcements from any publisher on the relays.

    Unlike discover(), no author is trusted or required up front. Every event is
    still signature-checked by parse_announcement_event; the result only proposes
    publishers and never changes trust. The highest (created_at, event id) event
    wins per publisher, with the relays that served it attached as `relays`.
    """
    relays = [normalize_relay(r) for r in (relays or [])]
    relays = list(dict.fromkeys(r for r in relays if r))
    results, errors, events = {}, [], []
    checked_at = int(time.time())
    filter_obj = {"kinds": [ANNOUNCE_KIND], "#d": [d_tag]}
    for relay in relays:
        if details is not None:
            details.setdefault(relay, {
                "relay": relay, "ok": None, "error": None, "eose": False,
                "checked_at": checked_at,
            })
    try:
        import concurrent.futures as cf
        with cf.ThreadPoolExecutor(max_workers=min(8, max(1, len(relays)))) as ex:
            futs = {
                ex.submit(fetch_events, r, [], d_tag, timeout, None, filter_obj): r
                for r in relays
            }
            for fut in cf.as_completed(futs):
                relay = futs[fut]
                info = details.get(relay) if details is not None else None
                try:
                    raw = fut.result()
                    if info is not None:
                        if isinstance(raw, RelayEvents):
                            info.update(ok=raw.ok, error=raw.error, eose=raw.eose)
                        else:
                            info.update(ok=True, error=None)
                    events.extend((relay, ev) for ev in raw)
                except Exception as exc:  # noqa: BLE001
                    message = str(exc) or exc.__class__.__name__
                    if info is not None:
                        info.update(ok=False, error=message, eose=False)
                    errors.append(f"{relay}: {message}")
    except Exception as exc:  # noqa: BLE001
        message = str(exc) or exc.__class__.__name__
        for relay in relays:
            info = details.get(relay) if details is not None else None
            if info is not None and info.get("ok") is None:
                info.update(ok=False, error=message, eose=False)
        errors.append(message)
    event_relays = {}
    for relay, ev in events:
        try:
            parsed = parse_announcement_event(ev)
        except (ProtocolError, ValueError):
            continue
        key = (parsed["pubkey"], parsed["event_id"])
        event_relays.setdefault(key, set()).add(relay)
        old = results.get(parsed["pubkey"])
        if old is None or (parsed["created_at"], parsed["event_id"]) > (old["created_at"], old["event_id"]):
            results[parsed["pubkey"]] = parsed
    for pk, parsed in list(results.items()):
        item = dict(parsed)
        item["relays"] = sorted(event_relays.get((pk, parsed["event_id"]), []))
        results[pk] = item
    return results, errors


def parse_relay_list_event(event):
    """Validate a NIP-65 kind 10002 event and return its write/read relays.

    Unmarked ``r`` tags are both readable and writable per NIP-65.  ``relays``
    remains the write-relay list for backwards compatibility.
    """
    verify_event(event)
    if event.get("kind") != RELAY_LIST_KIND:
        raise ProtocolError("not a NIP-65 relay list")
    pubkey = parse_pubkey(event.get("pubkey"))
    write_relays, read_relays = [], []
    write_seen, read_seen = set(), set()

    def _add(target, seen, url):
        if url and url not in seen and len(target) < MAX_RELAYS_PER_PUBLISHER:
            seen.add(url)
            target.append(url)

    for tag in event.get("tags") or []:
        if not isinstance(tag, list) or len(tag) < 2 or tag[0] != "r":
            continue
        marker = str(tag[2]).strip().lower() if len(tag) >= 3 and tag[2] else ""
        url = normalize_relay(tag[1])
        if not url or not url.startswith(("ws://", "wss://")):
            continue
        if marker == "read":
            _add(read_relays, read_seen, url)
        elif marker == "write":
            _add(write_relays, write_seen, url)
        else:
            _add(write_relays, write_seen, url)
            _add(read_relays, read_seen, url)
    return {
        "pubkey": pubkey, "relays": write_relays,
        "write_relays": write_relays, "read_relays": read_relays,
        "created_at": int(event.get("created_at") or 0), "event_id": event.get("id") or "",
    }


def discover_relay_lists(relays, authors, timeout=6.0, details=None):
    """Fetch NIP-65 relay lists for the given publishers from bootstrap relays."""
    authors = [parse_pubkey(a) for a in (authors or [])]
    if not authors:
        return {}, []
    relays = [normalize_relay(r) for r in (relays or [])]
    relays = list(dict.fromkeys(r for r in relays if r))
    errors, events = [], []
    checked_at = int(time.time())
    for relay in relays:
        if details is not None:
            details.setdefault(relay, {"relay": relay, "ok": None, "error": None, "eose": False, "checked_at": checked_at})
    try:
        import concurrent.futures as cf
        with cf.ThreadPoolExecutor(max_workers=min(8, max(1, len(relays)))) as ex:
            futs = {
                ex.submit(fetch_events, r, authors, "", timeout, RELAY_LIST_KIND): r
                for r in relays
            }
            for fut in cf.as_completed(futs):
                relay = futs[fut]
                info = details.get(relay) if details is not None else None
                try:
                    raw = fut.result()
                    if info is not None:
                        if isinstance(raw, RelayEvents):
                            info["nip65_ok"] = raw.ok
                            info["nip65_error"] = raw.error
                            info["nip65_eose"] = raw.eose
                        else:
                            info["nip65_ok"] = True
                            info["nip65_error"] = None
                    events.extend((relay, ev) for ev in raw)
                except Exception as exc:  # noqa: BLE001
                    message = str(exc) or exc.__class__.__name__
                    if info is not None:
                        info["nip65_ok"] = False
                        info["nip65_error"] = message
                    errors.append(f"{relay}: {message}")
    except Exception as exc:  # noqa: BLE001
        errors.append(str(exc) or exc.__class__.__name__)
    trusted = set(authors)
    best = {}
    for relay, ev in events:
        try:
            parsed = parse_relay_list_event(ev)
        except (ProtocolError, ValueError):
            continue
        if parsed["pubkey"] not in trusted:
            continue
        old = best.get(parsed["pubkey"])
        if old is None or (parsed["created_at"], parsed["event_id"]) > (old["created_at"], old["event_id"]):
            best[parsed["pubkey"]] = parsed
    return best, errors


def _nip42_auth_event(private_key, url, challenge):
    """Build the signed kind 22242 event answering a relay's NIP-42 challenge."""
    return sign_event({
        "created_at": int(time.time()),
        "kind": NIP42_AUTH_KIND,
        "tags": [["relay", url], ["challenge", challenge]],
        "content": "",
    }, private_key)


def publish_event(relays, event, timeout=8.0, private_key=None):
    """Publish a signed event, answering NIP-42 AUTH when private_key is given.

    Returns list of (relay, ok, detail) with ok taken from the relay's NIP-20 OK
    frame (a missing OK is reported as a failure, not as a successful send).
    """
    verify_event(event)
    connect = _websockets_connect()
    out = []
    for relay in relays or []:
        url = normalize_relay(relay)
        if not url:
            continue
        result = None
        detail = ""
        try:
            with connect(url, **_connect_kwargs(url, timeout)) as ws:
                ws.send(json.dumps(["EVENT", event], ensure_ascii=False, separators=(",", ":")))
                deadline = time.time() + float(timeout)
                while time.time() < deadline:
                    remaining = max(0.05, deadline - time.time())
                    try:
                        raw = ws.recv(timeout=remaining)
                    except TimeoutError:
                        break
                    if raw is None:
                        break
                    try:
                        msg = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8", "replace"))
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(msg, list) or not msg:
                        continue
                    if msg[0] == "OK" and len(msg) >= 3 and msg[1] == event.get("id"):
                        detail = str(msg[3]) if len(msg) > 3 and msg[3] else ("accepted" if msg[2] else "rejected")
                        result = (url, bool(msg[2]), detail)
                        break
                    if msg[0] == "AUTH" and len(msg) >= 2:
                        if not private_key:
                            result = (url, False, "AUTH required")
                            break
                        challenge = str(msg[1])
                        auth = _nip42_auth_event(private_key, url, challenge)
                        ws.send(json.dumps(["AUTH", auth], ensure_ascii=False, separators=(",", ":")))
                        # Re-send after authenticating in case the relay discarded the first EVENT.
                        ws.send(json.dumps(["EVENT", event], ensure_ascii=False, separators=(",", ":")))
                    elif msg[0] == "CLOSED":
                        result = (url, False, str(msg[-1]) if len(msg) >= 2 else "closed by relay")
                        break
                    elif msg[0] == "NOTICE":
                        detail = str(msg[-1]) if len(msg) >= 2 else ""
            if result is None:
                result = (url, False, detail or "no OK response")
        except Exception as exc:  # noqa: BLE001
            result = (url, False, str(exc) or exc.__class__.__name__)
        out.append(result)
    return out


def make_announcement_event(private_key, created_at, manifest_sha256, sequence, infohash, magnet,
                            size, files, mirrors, notes="", aux=b"", trackers=None):
    pub = pubkey_from_key(private_key)
    clean_trackers = []
    for tracker in trackers or ():
        value = str(tracker or "").strip()
        if value and value not in clean_trackers:
            clean_trackers.append(value)
    content = {
        "format": ANNOUNCE_FORMAT,
        "npub": npub_encode(pub),
        "manifest_sha256": manifest_sha256,
        "sequence": int(sequence),
        "infohash": infohash.lower(),
        "magnet": magnet,
        "size": int(size),
        "files": list(files),
        "mirrors": list(mirrors),
        "trackers": clean_trackers,
        "notes": notes or "",
    }
    unsigned = build_announcement(pub, created_at, content)
    return sign_event(unsigned, private_key, aux=aux)


def make_relay_list_event(private_key, relays, created_at=None, read_relays=None, write_relays=None):
    """Build and sign a NIP-65 kind 10002 event.

    Without ``read_relays``/``write_relays`` this keeps the original unmarked
    format (both read and write).  With either list, tags carry NIP-65 markers;
    a URL present in both lists is emitted unmarked.
    """
    def _clean(values):
        out = []
        for relay in values or []:
            url = normalize_relay(relay)
            if url and url.startswith(("ws://", "wss://")) and url not in out:
                out.append(url)
            if len(out) >= MAX_RELAYS_PER_PUBLISHER:
                break
        return out

    if read_relays is None and write_relays is None:
        tags = [["r", url] for url in _clean(relays)]
    else:
        writes = _clean(write_relays if write_relays is not None else (relays or []))
        reads = _clean(read_relays or [])
        tags = []
        for url in writes:
            tags.append(["r", url] if url in reads else ["r", url, "write"])
        for url in reads:
            if url not in writes:
                tags.append(["r", url, "read"])
    unsigned = {
        "created_at": int(time.time() if created_at is None else created_at),
        "kind": RELAY_LIST_KIND,
        "tags": tags,
        "content": "",
    }
    return sign_event(unsigned, private_key)


def pubkey_from_key(private_key):
    from catalog_protocol import pubkey_from_private
    return pubkey_from_private(private_key)
