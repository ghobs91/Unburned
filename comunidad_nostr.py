# SPDX-License-Identifier: AGPL-3.0-or-later
"""Local-first, decentralized community backend backed by Nostr events.

Every post, comment, vote, report, verification and guardian/piece report is a
signed Nostr event (kind 30079) tagged with ``["t", "unburned/community/1"]`` and
an addressable ``d`` tag.  Events are verified with the same catalog_protocol
primitives used for catalog announcements, stored locally in
``data/community_events.json`` and synced with the configured relays in the
background.  No central HTTP community server is required.
"""
import hashlib
import json
import os
import re
import threading
import time
import urllib.parse

import catalog_protocol as cp
import nostr_discovery as nd

KIND = 30079
TAG = "unburned/community/1"
PREFIX = TAG + "/"
CATS = ("general", "help", "requests", "rescue", "translations", "meta")
REPORT_TYPES = ("broken", "wrong_book", "bad_metadata", "duplicate", "bad_quality", "malware")
MAX_TEXT = 4000
MAX_NAME = 40

_LOCK = threading.RLock()


class CommunityError(RuntimeError):
    """Errors intended to be shown to the user as-is."""


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _save_json(path, value, mode=None):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(value, fh, ensure_ascii=False, indent=1)
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, path)


def _events_path(datos):
    return os.path.join(datos, "community_events.json")


def _community_path(datos):
    return os.path.join(datos, "community.json")


def _anon_path(datos):
    return os.path.join(datos, "community_anon.json")


def _d_of(event):
    for tag in event.get("tags") or ():
        if isinstance(tag, (list, tuple)) and len(tag) >= 2 and tag[0] == "d":
            return str(tag[1])
    return ""


def _t_of(event):
    return any(isinstance(tag, (list, tuple)) and len(tag) >= 2 and tag[0] == "t" and tag[1] == TAG
               for tag in event.get("tags") or ())


def _parse_event(event):
    """Return (type, suffix, content) for a valid community event, else None."""
    if not isinstance(event, dict) or event.get("kind") != KIND or not _t_of(event):
        return None
    d = _d_of(event)
    if not d.startswith(PREFIX):
        return None
    rest = d[len(PREFIX):]
    typ, sep, suffix = rest.partition("/")
    if not sep or not typ or not suffix:
        return None
    try:
        content = json.loads(event.get("content") or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(content, dict):
        return None
    return typ, suffix, content


def _better(new, old):
    nt, ot = int(new.get("created_at") or 0), int(old.get("created_at") or 0)
    if nt != ot:
        return nt > ot
    # NIP-01 tie-break: highest id wins (Postel-friendly stable choice; our own
    # publishes always advance created_at until strictly newer).
    return str(new.get("id") or "") > str(old.get("id") or "")


def _load_events(datos):
    raw = _load_json(_events_path(datos), [])
    out = {}
    if isinstance(raw, list):
        for ev in raw:
            if not isinstance(ev, dict) or not ev.get("id"):
                continue
            if _parse_event(ev) is None:
                continue
            out[ev["id"]] = ev
    elif isinstance(raw, dict):
        for ev in raw.values():
            if not isinstance(ev, dict) or not ev.get("id"):
                continue
            if _parse_event(ev) is None:
                continue
            out[ev["id"]] = ev
    # keep only the newest event per (pubkey, d)
    best = {}
    for ev in out.values():
        key = (ev.get("pubkey"), _d_of(ev))
        cur = best.get(key)
        if cur is None or _better(ev, cur):
            best[key] = ev
    return {ev["id"]: ev for ev in best.values()}


def _save_events(datos, events):
    _save_json(_events_path(datos), list(events.values()))


def _ingest(datos, incoming, verify=True, broadcast=False, cfg=None, private_key=None):
    """Verify and merge events into local storage. Returns number accepted."""
    accepted = []
    if not isinstance(incoming, (list, tuple)):
        incoming = [incoming]
    with _LOCK:
        events = _load_events(datos)
        for ev in incoming:
            try:
                if verify:
                    cp.verify_event(ev)
                if _parse_event(ev) is None:
                    continue
            except Exception:  # noqa: BLE001 - reject malformed/forged events
                continue
            key = (ev.get("pubkey"), _d_of(ev))
            existing = next((x for x in events.values()
                             if (x.get("pubkey"), _d_of(x)) == key), None)
            if existing is not None and not _better(ev, existing):
                continue
            events[ev["id"]] = ev
            # drop superseded events with the same key
            events = {k: v for k, v in events.items()
                      if not ((v.get("pubkey"), _d_of(v)) == key and k != ev["id"])}
            accepted.append(ev)
        if accepted:
            _save_events(datos, events)
    if broadcast and accepted and cfg is not None:
        for ev in accepted:
            _broadcast(cfg, ev, private_key)
    return len(accepted)


_CFG_ALIASES = {
    "comunidad_relays": "community_relays", "catalogo_relays": "catalog_relays",
    "comunidad_fuente": "community_source", "comunidad_nip65": "community_nip65",
    "comunidad_sync_min": "community_sync_minutes", "catalogo_nostr_timeout": "catalog_nostr_timeout",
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


def _relays(cfg):
    if not isinstance(cfg, dict):
        return []
    raw = cfg_get(cfg, "community_relays")
    if raw is None:
        raw = cfg_get(cfg, "catalog_relays")
    if isinstance(raw, str):
        raw = re.split(r"[\s,]+", raw)
    out = []
    for r in raw or []:
        u = nd.normalize_relay(str(r))
        if u and u not in out:
            out.append(u)
    return out


def _nip65_enabled(cfg):
    value = cfg_get(cfg, "community_nip65", True)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(value)


def _relay_cache_path(datos):
    return os.path.join(datos, "community_relays.json")


def _relay_cache(datos):
    raw = _load_json(_relay_cache_path(datos), {}) or {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for pub, entry in raw.items():
        if not isinstance(entry, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(pub)):
            continue
        writes = _clean_relay_list(entry.get("write_relays") or entry.get("relays"))
        reads = _clean_relay_list(entry.get("read_relays") or [])
        if writes or reads:
            out[pub] = dict(entry, write_relays=writes, read_relays=reads)
    return out


def _clean_relay_list(values):
    out = []
    for r in values or []:
        u = nd.normalize_relay(str(r))
        if u and u.startswith(("ws://", "wss://")) and u not in out:
            out.append(u)
    return out


def _save_relay_cache(datos, cache):
    try:
        _save_json(_relay_cache_path(datos), cache)
    except OSError:
        pass


def _normalize_discovered_relays(raw):
    """Accept a discover_relay_lists mapping, parsed entries, or signed events."""
    out = {}
    if isinstance(raw, dict):
        # Either {pubkey: parsed_entry} or a single parsed entry / event.
        if "kind" in raw and "tags" in raw:
            raw = [raw]
        elif "pubkey" in raw and ("write_relays" in raw or "read_relays" in raw or "relays" in raw):
            raw = [raw]
        else:
            raw = list(raw.values())
    if not isinstance(raw, (list, tuple)):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        if "kind" in item and "tags" in item:
            try:
                parsed = nd.parse_relay_list_event(item)
            except Exception:  # noqa: BLE001
                continue
        elif re.fullmatch(r"[0-9a-f]{64}", str(item.get("pubkey") or "")) and (
                "write_relays" in item or "read_relays" in item or "relays" in item):
            writes = _clean_relay_list(item.get("write_relays")
                                       if "write_relays" in item else item.get("relays"))
            reads = _clean_relay_list(item.get("read_relays"))
            parsed = {
                "pubkey": item["pubkey"], "relays": writes,
                "write_relays": writes, "read_relays": reads,
                "created_at": int(item.get("created_at") or 0),
                "event_id": str(item.get("event_id") or ""),
            }
        else:
            continue
        pk = parsed["pubkey"]
        old = out.get(pk)
        if old is None or (parsed["created_at"], parsed["event_id"]) > (old["created_at"], old["event_id"]):
            out[pk] = parsed
    return out


def _discover_author_relays(seed, authors, timeout, resolver=None, fetcher=None):
    authors = list(dict.fromkeys(a for a in authors if re.fullmatch(r"[0-9a-f]{64}", str(a))))
    if not seed or not authors:
        return {}
    if resolver is not None:
        try:
            raw = resolver(seed, authors, timeout)
        except Exception:  # noqa: BLE001
            return {}
        found = _normalize_discovered_relays(raw)
    elif fetcher is not None:
        # Keep injected/custom transports offline and deterministic.
        raw_items = []
        try:
            filter_obj = nd.relay_list_filter(authors)
        except Exception:  # noqa: BLE001
            filter_obj = {"kinds": [nd.RELAY_LIST_KIND], "authors": authors}
        for relay in seed:
            try:
                raw = fetcher(relay, authors, filter_obj=filter_obj, timeout=timeout)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(raw, dict):
                raw_items.extend(raw.get("events") if isinstance(raw.get("events"), list) else [raw])
            elif isinstance(raw, (list, tuple)):
                raw_items.extend(raw)
        found = _normalize_discovered_relays(raw_items)
    else:
        try:
            found, _ = nd.discover_relay_lists(seed, authors, timeout=timeout)
        except Exception:  # noqa: BLE001
            return {}
        found = _normalize_discovered_relays(found)
    return {pk: v for pk, v in found.items() if pk in set(authors)}


def _update_relay_cache(datos, found):
    if not found:
        return
    cache = _relay_cache(datos)
    changed = False
    for pk, entry in found.items():
        old = cache.get(pk)
        if old is not None and (
                int(entry.get("created_at") or 0), str(entry.get("event_id") or "")) < (
                int(old.get("created_at") or 0), str(old.get("event_id") or "")):
            continue
        cache[pk] = {
            "write_relays": _clean_relay_list(entry.get("write_relays")),
            "read_relays": _clean_relay_list(entry.get("read_relays")),
            "created_at": int(entry.get("created_at") or 0),
            "event_id": str(entry.get("event_id") or ""),
            "checked_at": int(_now()),
        }
        changed = True
    if changed:
        _save_relay_cache(datos, cache)


def _known_authors(datos):
    out = []
    for ev in _load_events(datos).values():
        pk = str(ev.get("pubkey") or "")
        if re.fullmatch(r"[0-9a-f]{64}", pk) and pk not in out:
            out.append(pk)
    ident = _identity(_current_token(datos))
    if ident and ident[1] not in out:
        out.append(ident[1])
    return out


def _inbox_relays(datos, cfg, timeout, resolver=None, fetcher=None):
    """Static relays plus NIP-65 outbox relays for known community authors."""
    seed = _relays(cfg)
    if not seed or not _nip65_enabled(cfg):
        return seed
    authors = _known_authors(datos)
    if not authors:
        return seed
    cache = _relay_cache(datos)
    now = int(_now())
    ttl = 24 * 3600
    missing = [pk for pk in authors
               if pk not in cache or now - int((cache.get(pk) or {}).get("checked_at") or 0) > ttl]
    if missing:
        found = _discover_author_relays(
            seed, missing, min(float(timeout), 4.0), resolver=resolver, fetcher=fetcher)
        _update_relay_cache(datos, found)
        cache = _relay_cache(datos)
    out = list(seed)
    for pk in authors:
        entry = cache.get(pk) or {}
        # Outbox model: read a user's events from the relays they write to.
        for relay in entry.get("write_relays") or []:
            if relay not in out:
                out.append(relay)
    return out


def _outbox_relays(datos, cfg, pub=None):
    seed = _relays(cfg)
    if not pub or not _nip65_enabled(cfg):
        return seed
    entry = _relay_cache(datos).get(pub) or {}
    writes = entry.get("write_relays") or []
    out = list(writes)
    for relay in seed:
        if relay not in out:
            out.append(relay)
    return out


def _announce_own_relay_list(datos, cfg, private, pub):
    """Persist and advertise our NIP-65 write/read relay list."""
    seed = _relays(cfg)
    if not seed or not _nip65_enabled(cfg):
        return None
    event = nd.make_relay_list_event(private, seed, read_relays=seed, write_relays=seed)
    parsed = {
        "pubkey": pub, "relays": seed, "write_relays": seed, "read_relays": seed,
        "created_at": int(event.get("created_at") or 0), "event_id": event.get("id") or "",
    }
    _update_relay_cache(datos, {pub: parsed})

    def send():
        try:
            nd.publish_event(seed, event, timeout=8.0, private_key=private)
        except Exception:  # noqa: BLE001 - best effort relay list publish
            pass

    threading.Thread(target=send, daemon=True).start()
    return event


def _broadcast(cfg, event, private_key=None, relays=None, datos=None):
    if relays is None:
        relays = _outbox_relays(datos, cfg, event.get("pubkey")) if datos else _relays(cfg)
    relays = _clean_relay_list(relays)
    if not relays:
        return

    def send():
        try:
            nd.publish_event(relays, event, timeout=8.0, private_key=private_key)
        except Exception:  # noqa: BLE001 - best effort background relay publish
            pass

    threading.Thread(target=send, daemon=True).start()


def sync_once(datos, cfg=None, fetcher=None, timeout=None, resolver=None):
    """Fetch community events from configured relays plus NIP-65 outbox relays."""
    cfg = cfg() if callable(cfg) else (cfg or {})
    if timeout is None:
        try:
            timeout = float(cfg_get(cfg, "community_timeout") or cfg_get(cfg, "catalog_nostr_timeout") or 6)
        except (TypeError, ValueError):
            timeout = 6.0
    relays = _inbox_relays(datos, cfg, timeout, resolver=resolver, fetcher=fetcher)
    if not relays:
        return {"relays": [], "accepted": 0}
    filter_obj = {"kinds": [KIND], "#t": [TAG]}
    fetch = fetcher or nd.fetch_events
    total = 0
    for relay in relays:
        try:
            events = fetch(relay, [], filter_obj=filter_obj, timeout=timeout)
        except Exception:  # noqa: BLE001
            continue
        if events:
            total += _ingest(datos, list(events), verify=True)
    return {"relays": relays, "accepted": total}


def sync_loop(datos, cfg=None, interval=None):
    while True:
        try:
            sync_once(datos, cfg)
        except Exception:  # noqa: BLE001 - background loop must survive
            pass
        cfg_now = cfg() if callable(cfg) else (cfg or {})
        try:
            secs = float(interval if interval is not None else (cfg_get(cfg_now, "community_sync_minutes") or 15)) * 60
        except (TypeError, ValueError):
            secs = 900.0
        if secs < 20:
            secs = 20.0
        time.sleep(secs)


def _identity(token):
    if not token or not isinstance(token, str) or not token.startswith("tls_"):
        return None
    private = token[4:].strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", private):
        return None
    private = private.lower()
    try:
        pub = cp.pubkey_from_private(private)
    except Exception:  # noqa: BLE001
        return None
    return private, pub


def _current_token(datos, token=None):
    if token:
        return token
    return str((_load_json(_community_path(datos), {}) or {}).get("token") or "")


def _require_identity(datos, token=None):
    ident = _identity(_current_token(datos, token))
    if not ident:
        raise CommunityError("sign in to the community")
    return ident


def _anonymous_key(datos):
    path = _anon_path(datos)
    stored = _load_json(path, {}) or {}
    if stored.get("private"):
        try:
            return stored["private"], cp.pubkey_from_private(stored["private"])
        except Exception:  # noqa: BLE001
            pass
    private, _ = cp.generate_keypair()
    _save_json(path, {"private": private}, mode=0o600)
    return private, cp.pubkey_from_private(private)


def _now():
    return int(time.time())


def _next_created(events, pub, d):
    now = _now()
    prev = 0
    for ev in events.values():
        if ev.get("pubkey") == pub and _d_of(ev) == d:
            try:
                prev = max(prev, int(ev.get("created_at") or 0))
            except (TypeError, ValueError):
                pass
    return max(now, prev + 1)


def _publish(datos, cfg, private, pub, payload, typ, suffix, extra_tags=None):
    """Sign, store and broadcast one replaceable community event."""
    d = PREFIX + typ + "/" + str(suffix)
    tags = [["d", d], ["t", TAG]] + list(extra_tags or [])
    with _LOCK:
        events = _load_events(datos)
        created_at = _next_created(events, pub, d)
        event = cp.sign_event({"created_at": created_at, "kind": KIND, "tags": tags,
                               "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))},
                              private)
        _ingest(datos, [event], verify=False)
    _broadcast(cfg, event, private, datos=datos)
    return event


def _texto(value, maxlen=MAX_TEXT, field="texto"):
    text = str(value or "").strip()
    if not text:
        raise CommunityError(f"{field} is required")
    if len(text) > maxlen:
        raise CommunityError(f"{field} is too long")
    return text


def _md5(value):
    md5 = str(value or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        raise CommunityError("invalid md5")
    return md5


def _id_value(value):
    s = str(value if value is not None else "").strip()
    if not s:
        raise CommunityError("missing id")
    if len(s) > 80:
        raise CommunityError("invalid id")
    return int(s) if re.fullmatch(r"-?\d+", s) else s


def _id_str(value):
    return str(_id_value(value))


def _next_id(events):
    highest = 0
    for ev in events.values():
        parsed = _parse_event(ev)
        if not parsed:
            continue
        typ, suffix, _ = parsed
        if typ in ("thread", "comment") and re.fullmatch(r"\d+", suffix):
            highest = max(highest, int(suffix))
    return max(int(time.time() * 1000), highest + 1)


def _records(datos):
    """Latest parsed records as dicts with event metadata."""
    events = _load_events(datos)
    out = []
    for ev in events.values():
        parsed = _parse_event(ev)
        if not parsed:
            continue
        typ, suffix, content = parsed
        out.append({"event": ev, "pub": ev.get("pubkey") or "", "type": typ,
                    "suffix": suffix, "content": content, "at": int(ev.get("created_at") or 0)})
    return out


def _profiles(records):
    profiles = {}
    for r in records:
        if r["type"] == "profile":
            profiles[r["pub"]] = r["content"] or {}
    return profiles


def _apodo(profiles, pub, fallback="anon"):
    p = profiles.get(pub) or {}
    if p.get("borrado"):
        return "anon"
    name = str(p.get("apodo") or "").strip()
    return name or fallback


def _profile_view(profiles, pub):
    p = profiles.get(pub) or {}
    return {"apodo": _apodo(profiles, pub), "ranking": bool(p.get("ranking")),
            "rol": "user", "creado": int(p.get("creado") or 0),
            "borrado": bool(p.get("borrado"))}


def _vote_map(records):
    votes = {}  # target string -> {pubkey: valor}
    for r in records:
        if r["type"] != "vote":
            continue
        parts = r["suffix"].split("/")
        if len(parts) != 2:
            continue
        target, voter = parts
        try:
            val = int(r["content"].get("valor") or 0)
        except (TypeError, ValueError):
            val = 0
        if val not in (-1, 1):
            val = 0
        votes.setdefault(target, {})[voter] = val
    return votes


def _post_view(r, profiles, me_pub, votes, extra=None):
    content = r["content"]
    target_key = str(_id_value(r["suffix"])) if re.fullmatch(r"-?\d+", r["suffix"]) else r["suffix"]
    vm = votes.get(target_key, {})
    total = sum(vm.values())
    out = {
        "id": _id_value(r["suffix"]),
        "apodo": _apodo(profiles, r["pub"]),
        "rol": "user",
        "creado": int(content.get("creado") or r["at"]),
        "editado": bool(content.get("editado")),
        "pendiente": False,
        "texto": str(content.get("texto") or ""),
        "votos": total,
        "mi_voto": vm.get(me_pub, 0) if me_pub else 0,
        "mio": bool(me_pub and r["pub"] == me_pub),
    }
    if extra:
        out.update(extra)
    return out


def _threads(records, profiles, votes, me_pub):
    threads = []
    for r in records:
        if r["type"] != "thread" or r["content"].get("deleted"):
            continue
        c = r["content"]
        tid = _id_value(r["suffix"]) if re.fullmatch(r"-?\d+", r["suffix"]) else r["suffix"]
        cat = str(c.get("categoria") or "general")
        if cat not in CATS:
            cat = "general"
        replies = [x for x in records if x["type"] == "comment" and not x["content"].get("deleted")
                   and str(x["content"].get("hilo")) == str(tid)]
        last = max([int(c.get("creado") or r["at"])] + [int(x["content"].get("creado") or x["at"]) for x in replies])
        post = _post_view(r, profiles, me_pub, votes)
        threads.append({
            "id": tid, "categoria": cat, "titulo": str(c.get("titulo") or ""),
            "apodo": post["apodo"], "creado": int(c.get("creado") or r["at"]),
            "ultimo": last, "respuestas": len(replies), "cerrado": bool(c.get("cerrado")),
            "fijado": bool(c.get("fijado")), "post": post,
        })
    threads.sort(key=lambda h: (not h["fijado"], -int(h["ultimo"])))
    return threads


def _comments(records):
    return [r for r in records if r["type"] == "comment" and not r["content"].get("deleted")]


def _reports(records):
    """md5 -> {tipo: count}, and pubkey -> set(md5) -> set(tipos)."""
    counts = {}
    by_user = {}
    for r in records:
        if r["type"] != "report":
            continue
        c = r["content"]
        md5 = str(c.get("md5") or r["suffix"].split("/")[0]).lower()
        if not re.fullmatch(r"[0-9a-f]{32}", md5):
            continue
        entries = c.get("reportes")
        if not isinstance(entries, list):
            entries = [{"tipo": c.get("tipo"), "nota": c.get("nota"), "creado": c.get("creado")}]
        for item in entries:
            if not isinstance(item, dict):
                continue
            tipo = str(item.get("tipo") or "")
            if tipo not in REPORT_TYPES:
                continue
            counts.setdefault(md5, {})
            counts[md5][tipo] = counts[md5].get(tipo, 0) + 1
            by_user.setdefault(r["pub"], {}).setdefault(md5, set()).add(tipo)
    return counts, by_user


def _verifications(records):
    """md5 -> set(verifier pubkey)."""
    out = {}
    for r in records:
        if r["type"] != "verify":
            continue
        for md5 in r["content"].get("md5s") or []:
            m = str(md5 or "").strip().lower()
            if re.fullmatch(r"[0-9a-f]{32}", m):
                out.setdefault(m, set()).add(r["pub"])
    return out


def _book_view(datos, md5, me_pub=None):
    records = _records(datos)
    profiles = _profiles(records)
    votes = _vote_map(records)
    reps, by_user = _reports(records)
    vers = _verifications(records)
    coms = [r for r in _comments(records) if str(r["content"].get("md5") or "").lower() == md5]
    coms.sort(key=lambda r: (int(r["content"].get("creado") or r["at"]), str(r["suffix"])))
    lista = [_post_view(r, profiles, me_pub, votes) for r in coms]
    mis = sorted((by_user.get(me_pub) or {}).get(md5, set())) if me_pub else []
    return {"md5": md5, "verificados": len(vers.get(md5, set())),
            "comentarios": len(lista), "comentarios_lista": lista,
            "reportes": reps.get(md5, {}), "mis_reportes": mis}


def _summaries(datos, md5s, me_pub=None):
    wanted = []
    for m in md5s or []:
        try:
            wanted.append(_md5(m))
        except CommunityError:
            continue
    records = _records(datos)
    reps, _ = _reports(records)
    vers = _verifications(records)
    coms = {}
    for r in _comments(records):
        m = str(r["content"].get("md5") or "").lower()
        if m in wanted:
            coms[m] = coms.get(m, 0) + 1
    return {m: {"verificados": len(vers.get(m, set())), "comentarios": coms.get(m, 0),
                "reportes": reps.get(m, {})} for m in wanted}


def _me_payload(datos, token=None):
    private, pub = _require_identity(datos, token)
    records = _records(datos)
    profiles = _profiles(records)
    prof = _profile_view(profiles, pub)
    comments = sum(1 for r in records if r["type"] in ("comment", "thread")
                   and r["pub"] == pub and not r["content"].get("deleted"))
    report_count = 0
    for r in records:
        if r["type"] == "report" and r["pub"] == pub:
            report_count += len(r["content"].get("reportes") or []) or 1
    return {"apodo": prof["apodo"], "ranking": prof["ranking"], "rol": "user",
            "comentarios": comments, "reportes": report_count, "token": token or _current_token(datos)}


def _pieces_map(records, profiles):
    """Build the map view from latest pieces events."""
    torrents = {}  # btih -> {"total": int, "quien": {label: [ranges]}, "pubkeys": set}
    for r in records:
        if r["type"] != "pieces":
            continue
        c = r["content"]
        mostrar = bool(c.get("mostrar_apodo"))
        label = _apodo(profiles, r["pub"]) if mostrar else ""
        for item in c.get("torrents") or []:
            if not isinstance(item, (list, tuple)) or len(item) < 3:
                continue
            btih = str(item[0] or "").lower()
            if not re.fullmatch(r"[0-9a-f]{40}", btih):
                continue
            try:
                total = int(item[1] or 0)
            except (TypeError, ValueError):
                total = 0
            ranges = []
            for rg in item[2] or []:
                if isinstance(rg, (list, tuple)) and len(rg) >= 2:
                    try:
                        a, b = int(rg[0]), int(rg[1])
                    except (TypeError, ValueError):
                        continue
                    if 0 <= a <= b:
                        ranges.append([a, min(b, max(total - 1, b))])
            if not ranges:
                continue
            t = torrents.setdefault(btih, {"total": total, "quien": {}, "pubkeys": set()})
            t["total"] = max(t["total"], total)
            t["pubkeys"].add(r["pub"])
            # A user can have multiple report events only in legacy data; merge ranges per label.
            prev = t["quien"].setdefault(label, [])
            prev.extend(ranges)
    cells, items, groups = [], [], []
    for btih, t in sorted(torrents.items()):
        if t["total"] <= 0:
            continue
        covered = set()
        who = []
        for label, ranges in t["quien"].items():
            who.append({"apodo": label, "rangos": ranges})
            for a, b in ranges:
                covered.update(range(a, min(b, t["total"] - 1) + 1))
        pct = round(100.0 * len(covered) / t["total"], 1)
        cells.append([0, 0, pct, len(t["pubkeys"]), btih])
        items.append({"btih": btih, "ruta": btih + ".torrent", "seeders": 0, "bytes": 0,
                      "de": 1, "bloques": {}, "piezas": {"total": t["total"], "quien": who},
                      "pieza": 0, "indice": len(cells) - 1})
    if cells:
        groups.append(["shared-pieces", 0, len(cells)])
    return {"celdas": cells, "grupos": groups, "fecha": time.strftime("%Y-%m-%d")}, items


def _guardians(records, profiles):
    out = []
    for r in records:
        if r["type"] != "guardian":
            continue
        prof = _profile_view(profiles, r["pub"])
        if not prof["ranking"]:
            continue
        c = r["content"]
        completed = 0
        rescued = 0
        for item in c.get("torrents") or []:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                try:
                    n = int(item[1] or 0)
                except (TypeError, ValueError):
                    n = 0
                completed += max(0, n)
                if n > 0:
                    rescued += 1
        gb = completed / 1e9
        out.append({"apodo": prof["apodo"], "puntos_mes": int(gb), "puntos_total": int(gb),
                    "gb": round(gb, 2), "rescatados": rescued, "racha": 0,
                    "insignias": []})
    out.sort(key=lambda x: (-x["gb"], x["apodo"]))
    return {"guardianes": out, "personas": len(out),
            "gb_total": round(sum(x["gb"] for x in out), 2),
            "rescatados_total": sum(x["rescatados"] for x in out)}


def _find_record(records, target_id):
    target = _id_str(target_id)
    for r in records:
        if r["type"] in ("comment", "thread") and r["suffix"] == target:
            return r
    return None


def _book_comments_target(records, target_id):
    target = _id_str(target_id)
    for r in records:
        if r["type"] == "comment" and r["suffix"] == target:
            return str(r["content"].get("md5") or "")
    return ""


def handle(camino, cuerpo=None, datos=".", cfg=None, token=None, fetcher=None):
    """Dispatch one /api/c/* request against the local decentralized backend."""
    cfg = cfg or {}
    cuerpo = cuerpo if isinstance(cuerpo, dict) else {}
    u = urllib.parse.urlparse(camino or "")
    path = u.path.rstrip("/") or "/"
    query = urllib.parse.parse_qs(u.query or "")
    me_pub = None
    ident = _identity(_current_token(datos, token))
    if ident:
        me_pub = ident[1]

    if path in ("/api/c/challenge", "/api/c/reto"):
        return {"reto": hashlib.sha256(os.urandom(32)).hexdigest()[:32], "dificultad": 0}

    if path in ("/api/c/join", "/api/c/registro"):
        apodo = _texto(cuerpo.get("apodo"), MAX_NAME, "apodo")
        if any(ord(ch) < 32 for ch in apodo):
            raise CommunityError("invalid nickname")
        existing = _identity(_current_token(datos))
        if existing:
            private, pub = existing
            token_out = "tls_" + private
        else:
            private, pub = cp.generate_keypair()
            token_out = "tls_" + private
        records = _records(datos)
        profiles = _profiles(records)
        prev = profiles.get(pub) or {}
        payload = {"apodo": apodo, "ranking": bool(prev.get("ranking")), "mapa": bool(prev.get("mapa")),
                   "creado": int(prev.get("creado") or _now())}
        _publish(datos, cfg, private, pub, payload, "profile", "profile")
        _announce_own_relay_list(datos, cfg, private, pub)
        _save_json(_community_path(datos), {"token": token_out}, mode=0o600)
        return dict(_me_payload(datos, token_out), apodo=apodo)

    if path in ("/api/c/me", "/api/c/yo"):
        return _me_payload(datos, token)

    if path in ("/api/c/settings", "/api/c/ajustes"):
        private, pub = _require_identity(datos, token)
        records = _records(datos)
        profiles = _profiles(records)
        prev = profiles.get(pub) or {}
        apodo = str(prev.get("apodo") or "anon")
        ranking = bool(cuerpo.get("ranking")) if "ranking" in cuerpo else bool(prev.get("ranking"))
        payload = {"apodo": apodo, "ranking": ranking, "mapa": bool(prev.get("mapa")),
                   "creado": int(prev.get("creado") or _now())}
        _publish(datos, cfg, private, pub, payload, "profile", "profile")
        return _me_payload(datos, token)

    if path in ("/api/c/delete-account", "/api/c/borrar_cuenta"):
        private, pub = _require_identity(datos, token)
        records = _records(datos)
        profiles = _profiles(records)
        prev = profiles.get(pub) or {}
        payload = {"apodo": str(prev.get("apodo") or "anon"), "ranking": False, "mapa": False,
                   "creado": int(prev.get("creado") or _now()), "borrado": True}
        _publish(datos, cfg, private, pub, payload, "profile", "profile")
        try:
            os.remove(_community_path(datos))
        except OSError:
            pass
        return {"ok": True}

    if path in ("/api/c/summaries", "/api/c/resumenes"):
        md5s = cuerpo.get("md5s") or []
        if not isinstance(md5s, list):
            raise CommunityError("md5s must be a list")
        return _summaries(datos, md5s, me_pub)

    if path.startswith("/api/c/book/") or path.startswith("/api/c/libro/"):
        parts = path.split("/")
        md5 = _md5(parts[4] if len(parts) > 4 else "")
        return _book_view(datos, md5, me_pub)

    if path in ("/api/c/threads", "/api/c/hilos"):
        records = _records(datos)
        profiles = _profiles(records)
        votes = _vote_map(records)
        threads = _threads(records, profiles, votes, me_pub)
        cat = (query.get("cat") or [""])[0]
        counts = {c: 0 for c in CATS}
        for h in threads:
            counts[h["categoria"]] = counts.get(h["categoria"], 0) + 1
        if cat:
            threads = [h for h in threads if h["categoria"] == cat]
        return {"categorias": [{"id": c, "hilos": counts.get(c, 0)} for c in CATS],
                "hilos": [{k: v for k, v in h.items() if k != "post"} for h in threads]}

    if path in ("/api/c/thread", "/api/c/hilo"):
        private, pub = _require_identity(datos, token)
        cat = str(cuerpo.get("categoria") or "general")
        if cat not in CATS:
            raise CommunityError("invalid category")
        titulo = _texto(cuerpo.get("titulo"), 140, "titulo")
        texto = _texto(cuerpo.get("texto"), MAX_TEXT, "texto")
        with _LOCK:
            tid = _next_id(_load_events(datos))
        payload = {"titulo": titulo, "texto": texto, "categoria": cat, "creado": _now(),
                   "cerrado": False, "fijado": False, "editado": False}
        _publish(datos, cfg, private, pub, payload, "thread", str(tid))
        return {"id": tid, "pendiente": False}

    if path.startswith("/api/c/thread/") or path.startswith("/api/c/hilo/"):
        parts = path.split("/")
        tid = _id_str(parts[4] if len(parts) > 4 else "")
        records = _records(datos)
        profiles = _profiles(records)
        votes = _vote_map(records)
        h = next((x for x in _threads(records, profiles, votes, me_pub) if str(x["id"]) == tid), None)
        if not h:
            raise CommunityError("thread not found")
        replies = [r for r in _comments(records) if str(r["content"].get("hilo")) == tid]
        replies.sort(key=lambda r: (int(r["content"].get("creado") or r["at"]), str(r["suffix"])))
        hilo = {"id": h["id"], "categoria": h["categoria"], "titulo": h["titulo"],
                "apodo": h["apodo"], "creado": h["creado"], "cerrado": h["cerrado"]}
        coms = [h["post"]] + [_post_view(r, profiles, me_pub, votes) for r in replies]
        return {"hilo": hilo, "comentarios": coms}

    if path in ("/api/c/comment", "/api/c/comentar"):
        private, pub = _require_identity(datos, token)
        texto = _texto(cuerpo.get("texto"))
        md5 = str(cuerpo.get("md5") or "").strip().lower()
        hilo = cuerpo.get("hilo")
        if md5:
            md5 = _md5(md5)
            suffix = str(_id_from_lock(datos))
            payload = {"texto": texto, "md5": md5, "creado": _now(), "editado": False}
        elif hilo is not None and str(hilo).strip() != "":
            hilo_s = _id_str(hilo)
            records = _records(datos)
            if not any(r["type"] == "thread" and r["suffix"] == hilo_s and not r["content"].get("deleted")
                           for r in records):
                raise CommunityError("thread not found")
            suffix = str(_id_from_lock(datos))
            payload = {"texto": texto, "hilo": _id_value(hilo_s), "creado": _now(), "editado": False}
        else:
            raise CommunityError("md5 or hilo is required")
        _publish(datos, cfg, private, pub, payload, "comment", suffix)
        return {"id": _id_value(suffix), "pendiente": False}

    if path in ("/api/c/vote", "/api/c/votar"):
        private, pub = _require_identity(datos, token)
        target = _id_str(cuerpo.get("id"))
        try:
            valor = int(cuerpo.get("valor") or 0)
        except (TypeError, ValueError):
            raise CommunityError("invalid vote")
        if valor not in (-1, 0, 1):
            raise CommunityError("invalid vote")
        records = _records(datos)
        if _find_record(records, target) is None:
            raise CommunityError("post not found")
        _publish(datos, cfg, private, pub, {"valor": valor, "creado": _now()},
                 "vote", target + "/" + pub)
        return {"ok": True}

    if path in ("/api/c/report", "/api/c/reportar"):
        private, pub = _require_identity(datos, token)
        md5 = _md5(cuerpo.get("md5"))
        tipo = str(cuerpo.get("tipo") or "")
        if tipo not in REPORT_TYPES:
            raise CommunityError("invalid report type")
        nota = str(cuerpo.get("nota") or "").strip()[:1000]
        records = _records(datos)
        prev = None
        for r in records:
            if r["type"] == "report" and r["pub"] == pub and str(r["content"].get("md5") or "").lower() == md5:
                prev = r
                break
        entries = []
        if prev:
            entries = [x for x in (prev["content"].get("reportes") or []) if isinstance(x, dict)]
        entries = [x for x in entries if x.get("tipo") != tipo]
        entries.append({"tipo": tipo, "nota": nota, "creado": _now()})
        payload = {"md5": md5, "reportes": entries, "creado": int((prev or {}).get("content", {}).get("creado") or _now())}
        _publish(datos, cfg, private, pub, payload, "report", md5 + "/" + pub)
        return {"ok": True}

    if path in ("/api/c/edit", "/api/c/editar"):
        private, pub = _require_identity(datos, token)
        target = _id_str(cuerpo.get("id"))
        texto = _texto(cuerpo.get("texto"))
        records = _records(datos)
        r = _find_record(records, target)
        if not r or r["pub"] != pub or r["content"].get("deleted"):
            raise CommunityError("post not found")
        payload = dict(r["content"])
        payload.update({"texto": texto, "editado": True,
                        "creado": int(r["content"].get("creado") or r["at"])})
        _publish(datos, cfg, private, pub, payload, r["type"], r["suffix"])
        return {"ok": True}

    if path in ("/api/c/delete", "/api/c/borrar"):
        private, pub = _require_identity(datos, token)
        target = _id_str(cuerpo.get("id"))
        records = _records(datos)
        r = _find_record(records, target)
        if not r or r["pub"] != pub or r["content"].get("deleted"):
            raise CommunityError("post not found")
        payload = {"deleted": True, "creado": int(r["content"].get("creado") or r["at"])}
        if r["content"].get("hilo") is not None:
            payload["hilo"] = r["content"]["hilo"]
        if r["content"].get("md5"):
            payload["md5"] = r["content"]["md5"]
        _publish(datos, cfg, private, pub, payload, r["type"], r["suffix"])
        return {"ok": True}

    if path in ("/api/c/flag", "/api/c/marcar"):
        private, pub = _require_identity(datos, token)
        target = _id_str(cuerpo.get("id"))
        records = _records(datos)
        if _find_record(records, target) is None:
            raise CommunityError("post not found")
        motivo = str(cuerpo.get("motivo") or "").strip()[:1000]
        _publish(datos, cfg, private, pub, {"motivo": motivo, "creado": _now()},
                 "flag", target + "/" + pub)
        return {"ok": True}

    if path in ("/api/c/verify", "/api/c/verificar"):
        ident = _identity(_current_token(datos, token))
        if ident:
            private, pub = ident
        else:
            private, pub = _anonymous_key(datos)
        instalacion = str(cuerpo.get("instalacion") or "").strip()[:120]
        md5s = []
        for m in cuerpo.get("md5s") or []:
            m = str(m or "").strip().lower()
            if re.fullmatch(r"[0-9a-f]{32}", m) and m not in md5s:
                md5s.append(m)
        if not md5s:
            return {"ok": True, "n": 0}
        batch = hashlib.sha256(",".join(sorted(md5s)).encode("ascii")).hexdigest()[:24]
        _publish(datos, cfg, private, pub, {"instalacion": instalacion, "md5s": md5s, "creado": _now()},
                 "verify", pub + "/" + batch)
        return {"ok": True, "n": len(md5s)}

    if path in ("/api/c/blocks", "/api/c/bloques"):
        ident = _identity(_current_token(datos, token))
        private, pub = ident if ident else _anonymous_key(datos)
        instalacion = str(cuerpo.get("instalacion") or "").strip()[:120]
        bloques = cuerpo.get("bloques") if isinstance(cuerpo.get("bloques"), (list, dict)) else []
        _publish(datos, cfg, private, pub,
                 {"instalacion": instalacion, "bloques": bloques, "creado": _now()},
                 "blocks", pub)
        return {"ok": True}

    if path in ("/api/c/pieces", "/api/c/piezas"):
        ident = _identity(_current_token(datos, token))
        private, pub = ident if ident else _anonymous_key(datos)
        instalacion = str(cuerpo.get("instalacion") or "").strip()[:120]
        torrents = cuerpo.get("torrents") if isinstance(cuerpo.get("torrents"), list) else []
        _publish(datos, cfg, private, pub,
                 {"instalacion": instalacion, "mostrar_apodo": bool(cuerpo.get("mostrar_apodo")),
                  "torrents": torrents, "creado": _now()}, "pieces", pub)
        return {"ok": True}

    if path in ("/api/c/guardian", "/api/c/guardianes"):
        private, pub = _require_identity(datos, token)
        torrents = cuerpo.get("torrents") if isinstance(cuerpo.get("torrents"), list) else []
        libros = int(cuerpo.get("books") or 0) if str(cuerpo.get("books") or "0").isdigit() else 0
        _publish(datos, cfg, private, pub,
                 {"torrents": torrents, "books": libros, "creado": _now()}, "guardian", pub)
        return {"ok": True}

    if path in ("/api/c/recent", "/api/c/recientes"):
        records = _records(datos)
        profiles = _profiles(records)
        reps, _ = _reports(records)
        vers = _verifications(records)
        threads = [r for r in records if r["type"] == "thread" and not r["content"].get("deleted")]
        coms = _comments(records)
        return {"personas": sum(1 for p in profiles.values() if not p.get("borrado")),
                "total_comentarios": len(coms) + len(threads),
                "total_reportes": sum(sum(v.values()) for v in reps.values()),
                "total_verificados": len(vers)}

    if path in ("/api/c/notices", "/api/c/avisos"):
        private, pub = _require_identity(datos, token)
        try:
            desde = int((query.get("desde") or ["0"])[0])
        except (TypeError, ValueError):
            desde = 0
        records = _records(datos)
        profiles = _profiles(records)
        threads = {str(r["suffix"]): r for r in records if r["type"] == "thread" and not r["content"].get("deleted")}
        my_threads = {k for k, r in threads.items() if r["pub"] == pub}
        my_md5s = {str(r["content"].get("md5") or "").lower() for r in records
                   if r["type"] == "comment" and r["pub"] == pub and not r["content"].get("deleted")}
        avisos = []
        for r in _comments(records):
            if r["pub"] == pub:
                continue
            creado = int(r["content"].get("creado") or r["at"])
            if creado <= desde:
                continue
            hilo = str(r["content"].get("hilo") or "")
            md5 = str(r["content"].get("md5") or "").lower()
            if hilo in my_threads:
                avisos.append({"apodo": _apodo(profiles, r["pub"]), "creado": creado,
                               "texto": str(r["content"].get("texto") or ""),
                               "hilo": _id_value(hilo),
                               "titulo": str(threads[hilo]["content"].get("titulo") or "")})
            elif md5 in my_md5s:
                avisos.append({"apodo": _apodo(profiles, r["pub"]), "creado": creado,
                               "texto": str(r["content"].get("texto") or ""), "md5": md5})
        avisos.sort(key=lambda a: -a["creado"])
        return {"avisos": avisos[:50]}

    if path in ("/api/c/guardians", "/api/c/guardianes"):
        records = _records(datos)
        profiles = _profiles(records)
        g = _guardians(records, profiles)
        orden = (query.get("orden") or ["mes"])[0]
        if orden == "total":
            g["guardianes"].sort(key=lambda x: (-x["puntos_total"], x["apodo"]))
        else:
            g["guardianes"].sort(key=lambda x: (-x["puntos_mes"], x["apodo"]))
        return g

    if path in ("/api/c/map", "/api/c/mapa"):
        records = _records(datos)
        profiles = _profiles(records)
        return _pieces_map(records, profiles)[0]

    if path.startswith("/api/c/map/") or path.startswith("/api/c/mapa/"):
        records = _records(datos)
        profiles = _profiles(records)
        _mapa, items = _pieces_map(records, profiles)
        what = path.split("/", 4)[4] if len(path.split("/")) > 4 else ""
        if what.startswith("b/"):
            btih = what[2:].lower()
            for item in items:
                if item["btih"] == btih:
                    return item
            raise CommunityError("torrent not found")
        try:
            idx = int(what)
        except (TypeError, ValueError):
            raise CommunityError("invalid map index")
        if 0 <= idx < len(items):
            return items[idx]
        raise CommunityError("map index out of range")

    if path in ("/api/c/moderate", "/api/c/moderar"):
        raise CommunityError("moderation is not centralized; flag posts for community review")

    raise CommunityError("unknown community route")


def _id_from_lock(datos):
    """Generate a fresh local comment id under the module lock."""
    with _LOCK:
        return _next_id(_load_events(datos))
