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
    parse_announcement_event, parse_pubkey, sign_event, verify_event,
)

DEFAULT_RELAYS = [
    "wss://relay.damus.io",
    "wss://nos.lol",
    "wss://relay.primal.net",
    "wss://relay.nostr.band",
]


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


def fetch_events(relay, authors, d_tag=ANNOUNCE_D_TAG, timeout=6.0):
    """Subscribe, collect EVENT frames until EOSE or timeout, then close. Returns raw event dicts."""
    connect = _websockets_connect()
    url = normalize_relay(relay)
    if not url:
        return []
    sub = uuid.uuid4().hex[:16]
    out = []
    deadline = time.time() + float(timeout)
    try:
        with connect(url, **_connect_kwargs(url, timeout)) as ws:
            ws.send(json.dumps(["REQ", sub, relay_filter(authors, d_tag)], separators=(",", ":")))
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
                    out.append(msg[2])
                elif msg[0] == "EOSE":
                    break
            try:
                ws.send(json.dumps(["CLOSE", sub]))
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001 - one dead relay must not stop the others
        return out
    return out


def discover(relays, authors, timeout=6.0, d_tag=ANNOUNCE_D_TAG):
    """Query relays in parallel, verify events, choose highest created_at per publisher.

    Returns ({pubkey: parsed_announcement}, [errors]).
    """
    authors = [parse_pubkey(a) for a in (authors or [])]
    if not authors:
        return {}, []
    relays = [normalize_relay(r) for r in (relays or [])]
    relays = [r for r in relays if r]
    results, errors = {}, []
    events = []
    try:
        import concurrent.futures as cf
        with cf.ThreadPoolExecutor(max_workers=min(8, max(1, len(relays)))) as ex:
            futs = {ex.submit(fetch_events, r, authors, d_tag, timeout): r for r in relays}
            for fut in cf.as_completed(futs):
                relay = futs[fut]
                try:
                    events.extend((relay, ev) for ev in fut.result())
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{relay}: {exc}")
    except Exception as exc:  # noqa: BLE001
        errors.append(str(exc))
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


def publish_event(relays, event, timeout=8.0):
    """Publish a signed event to each relay. Returns list of (relay, ok, detail)."""
    verify_event(event)
    connect = _websockets_connect()
    out = []
    for relay in relays or []:
        url = normalize_relay(relay)
        if not url:
            continue
        try:
            with connect(url, **_connect_kwargs(url, timeout)) as ws:
                ws.send(json.dumps(["EVENT", event], ensure_ascii=False, separators=(",", ":")))
                detail = "sent"
                try:
                    raw = ws.recv(timeout=timeout)
                    msg = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8", "replace"))
                    if isinstance(msg, list) and msg and msg[0] == "OK" and len(msg) >= 3:
                        detail = str(msg[2])
                        out.append((url, bool(msg[1]), detail))
                        continue
                except Exception:  # noqa: BLE001 - relay accepted but did not send OK before close
                    pass
                out.append((url, True, detail))
        except Exception as exc:  # noqa: BLE001
            out.append((url, False, str(exc)))
    return out


def make_announcement_event(private_key, created_at, manifest_sha256, sequence, infohash, magnet,
                            size, files, mirrors, notes="", aux=b""):
    content = {
        "format": ANNOUNCE_FORMAT,
        "manifest_sha256": manifest_sha256,
        "sequence": int(sequence),
        "infohash": infohash.lower(),
        "magnet": magnet,
        "size": int(size),
        "files": list(files),
        "mirrors": list(mirrors),
        "notes": notes or "",
    }
    unsigned = build_announcement(pubkey_from_key(private_key), created_at, content)
    return sign_event(unsigned, private_key, aux=aux)


def pubkey_from_key(private_key):
    from catalog_protocol import pubkey_from_private
    return pubkey_from_private(private_key)
