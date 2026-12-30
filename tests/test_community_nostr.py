import json

import pytest

import catalog_protocol as cp
import nostr_community as cn
import nostr_discovery as nd


def _cfg():
    return {"comunidad_relays": []}


def _sync_cfg():
    return {"comunidad_relays": ["wss://relay.invalid"]}


def _join(d, apodo):
    r = cn.handle("/api/c/join", {"apodo": apodo}, datos=d, cfg=_cfg())
    return r["token"], r


def _all_events(d):
    with open(cn._events_path(d), encoding="utf-8") as fh:
        return json.load(fh)


def test_join_thread_comment_vote_report_verify_and_summaries(tmp_path):
    d = str(tmp_path / "data")
    tok, me = _join(d, "Ana")
    assert me["apodo"] == "Ana" and tok.startswith("tls_")
    assert json.loads(open(cn._community_path(d)).read())["token"] == tok

    saved = open(cn._community_path(d)).read()
    import os
    os.remove(cn._community_path(d))
    with pytest.raises(cn.CommunityError):
        cn.handle("/api/c/thread", {"categoria": "general", "titulo": "x", "texto": "y"}, datos=d, cfg=_cfg())
    open(cn._community_path(d), "w").write(saved)

    t = cn.handle("/api/c/thread", {"categoria": "general", "titulo": "Hola", "texto": "cuerpo"},
                  datos=d, cfg=_cfg(), token=tok)
    th = cn.handle(f"/api/c/thread/{t['id']}", datos=d, cfg=_cfg(), token=tok)
    assert th["hilo"]["titulo"] == "Hola"
    assert th["comentarios"][0]["texto"] == "cuerpo" and th["comentarios"][0]["mio"]

    c = cn.handle("/api/c/comment", {"hilo": t["id"], "texto": "respuesta"}, datos=d, cfg=_cfg(), token=tok)
    v = cn.handle("/api/c/vote", {"id": c["id"], "valor": 1}, datos=d, cfg=_cfg(), token=tok)
    assert v["ok"]
    th = cn.handle(f"/api/c/thread/{t['id']}", datos=d, cfg=_cfg(), token=tok)
    reply = next(x for x in th["comentarios"] if x["id"] == c["id"])
    assert reply["votos"] == 1 and reply["mi_voto"] == 1

    md5 = "a" * 32
    bc = cn.handle("/api/c/comment", {"md5": md5, "texto": "me gustó"}, datos=d, cfg=_cfg(), token=tok)
    cn.handle("/api/c/report", {"md5": md5, "tipo": "broken", "nota": "roto"}, datos=d, cfg=_cfg(), token=tok)
    cn.handle("/api/c/verify", {"instalacion": "inst", "md5s": [md5]}, datos=d, cfg=_cfg(), token=tok)
    b = cn.handle(f"/api/c/book/{md5}", datos=d, cfg=_cfg(), token=tok)
    assert b["verificados"] == 1 and b["reportes"] == {"broken": 1}
    assert b["mis_reportes"] == ["broken"] and b["comentarios_lista"][0]["id"] == bc["id"]
    s = cn.handle("/api/c/summaries", {"md5s": [md5]}, datos=d, cfg=_cfg(), token=tok)
    assert s[md5]["verificados"] == 1 and s[md5]["comentarios"] == 1

    ed = cn.handle("/api/c/edit", {"id": bc["id"], "texto": "editado"}, datos=d, cfg=_cfg(), token=tok)
    assert ed["ok"]
    b = cn.handle(f"/api/c/book/{md5}", datos=d, cfg=_cfg(), token=tok)
    assert b["comentarios_lista"][0]["texto"] == "editado" and b["comentarios_lista"][0]["editado"]
    assert cn.handle("/api/c/delete", {"id": bc["id"]}, datos=d, cfg=_cfg(), token=tok)["ok"]
    b = cn.handle(f"/api/c/book/{md5}", datos=d, cfg=_cfg(), token=tok)
    assert b["comentarios_lista"] == []


def test_multi_user_votes_reports_guardians_map_and_sync(tmp_path):
    d1, d2 = str(tmp_path / "d1"), str(tmp_path / "d2")
    ta, _ = _join(d1, "Ana")
    tb, _ = _join(d2, "Beto")
    t = cn.handle("/api/c/thread", {"categoria": "help", "titulo": "Ayuda", "texto": "texto"},
                  datos=d1, cfg=_cfg(), token=ta)
    c = cn.handle("/api/c/comment", {"hilo": t["id"], "texto": "comentario"}, datos=d1, cfg=_cfg(), token=ta)
    ev1 = _all_events(d1)
    ev2 = _all_events(d2)
    cn.sync_once(d2, _sync_cfg(), fetcher=lambda relay, authors, filter_obj=None, timeout=0: ev1)
    cn.sync_once(d1, _sync_cfg(), fetcher=lambda relay, authors, filter_obj=None, timeout=0: ev2)
    cn.handle("/api/c/vote", {"id": c["id"], "valor": -1}, datos=d2, cfg=_cfg(), token=tb)
    md5 = "b" * 32
    cn.handle("/api/c/report", {"md5": md5, "tipo": "bad_metadata"}, datos=d2, cfg=_cfg(), token=tb)
    cn.handle("/api/c/comment", {"hilo": t["id"], "texto": "respuesta de Beto"}, datos=d2, cfg=_cfg(), token=tb)

    # Simulate relay sync: all events known in d2 (including d1's earlier ones) into d1.
    r = cn.sync_once(d1, _sync_cfg(), fetcher=lambda relay, authors, filter_obj=None, timeout=0: _all_events(d2))
    assert r["accepted"] > 0

    th = cn.handle(f"/api/c/thread/{t['id']}", datos=d1, cfg=_cfg(), token=ta)
    assert any(x["apodo"] == "Beto" and x["texto"] == "respuesta de Beto" for x in th["comentarios"])
    reply = next(x for x in th["comentarios"] if x["texto"] == "comentario")
    assert reply["votos"] == -1 and reply["mi_voto"] == 0

    # Notices for Ana: Beto replied to her thread.
    n = cn.handle("/api/c/notices?desde=0", datos=d1, cfg=_cfg(), token=ta)
    assert any(a["apodo"] == "Beto" and a["texto"] == "respuesta de Beto" for a in n["avisos"])

    # Reports and verification aggregate across users.
    cn.handle("/api/c/report", {"md5": md5, "tipo": "bad_metadata"}, datos=d1, cfg=_cfg(), token=ta)
    cn.handle("/api/c/verify", {"instalacion": "x", "md5s": [md5]}, datos=d1, cfg=_cfg(), token=ta)
    cn.handle("/api/c/verify", {"instalacion": "y", "md5s": [md5]}, datos=d2, cfg=_cfg(), token=tb)
    cn.sync_once(d1, _sync_cfg(), fetcher=lambda relay, authors, filter_obj=None, timeout=0: _all_events(d2))
    b = cn.handle(f"/api/c/book/{md5}", datos=d1, cfg=_cfg(), token=ta)
    assert b["verificados"] == 2 and b["reportes"] == {"bad_metadata": 2}

    # Guardian ranking opt-in.
    assert cn.handle("/api/c/guardians", datos=d1, cfg=_cfg())["personas"] == 0
    cn.handle("/api/c/settings", {"ranking": True}, datos=d1, cfg=_cfg(), token=ta)
    cn.handle("/api/c/guardian", {"torrents": [["a" * 40, 2_000_000_000]], "books": 3},
              datos=d1, cfg=_cfg(), token=ta)
    g = cn.handle("/api/c/guardians?orden=total", datos=d1, cfg=_cfg())
    assert g["personas"] == 1 and g["guardianes"][0]["apodo"] == "Ana"
    assert g["guardianes"][0]["rescatados"] == 1 and g["gb_total"] == 2.0

    # Pieces map with nicknames enabled and two users.
    cn.handle("/api/c/pieces", {"instalacion": "i1", "mostrar_apodo": True,
              "torrents": [["c" * 40, 10, [[0, 4]]]]}, datos=d1, cfg=_cfg(), token=ta)
    cn.handle("/api/c/pieces", {"instalacion": "i2", "mostrar_apodo": True,
              "torrents": [["c" * 40, 10, [[5, 9]]]]}, datos=d2, cfg=_cfg(), token=tb)
    cn.sync_once(d1, _sync_cfg(), fetcher=lambda relay, authors, filter_obj=None, timeout=0: _all_events(d2))
    m = cn.handle("/api/c/map", datos=d1, cfg=_cfg())
    assert m["celdas"][0][2] == 100.0 and m["celdas"][0][3] == 2
    item = cn.handle(f"/api/c/map/b/{'c'*40}", datos=d1, cfg=_cfg())
    assert {x["apodo"] for x in item["piezas"]["quien"]} == {"Ana", "Beto"}
    assert item["piezas"]["total"] == 10


def test_invalid_and_forged_events_are_rejected(tmp_path):
    d = str(tmp_path / "data")
    tok, _ = _join(d, "Ana")
    ev = _all_events(d)[0]
    forged = dict(ev, content=json.dumps({"apodo": "Mallory"}))
    before = cn.handle("/api/c/me", datos=d, cfg=_cfg(), token=tok)["apodo"]
    assert cn._ingest(d, [forged]) == 0
    assert cn.handle("/api/c/me", datos=d, cfg=_cfg(), token=tok)["apodo"] == before
    with pytest.raises(cn.CommunityError):
        cn.handle("/api/c/me", datos=d, cfg=_cfg(), token="tls_not-a-key")

    # Invalid route.
    with pytest.raises(cn.CommunityError):
        cn.handle("/api/c/nope", datos=d, cfg=_cfg())


def test_community_client_discovers_outbox_relay_list(tmp_path):
    d = str(tmp_path / "data")
    tok, _ = _join(d, "Ana")
    priv = tok[4:]
    pub = cp.pubkey_from_private(priv)
    relay_event = nd.make_relay_list_event(
        priv, [], created_at=100, read_relays=["wss://inbox.example"],
        write_relays=["wss://outbox.example"])
    seen = []

    def resolver(seed, authors, timeout):
        assert pub in authors
        return [relay_event]

    def fetcher(relay, authors, filter_obj=None, timeout=0):
        seen.append((relay, filter_obj))
        return []

    cfg = {"comunidad_relays": ["wss://seed.example"], "comunidad_nip65": True}
    res = cn.sync_once(d, cfg, fetcher=fetcher, resolver=resolver)
    assert "wss://outbox.example" in res["relays"]
    assert any(relay == "wss://outbox.example" for relay, _f in seen)
    cache = json.loads(open(cn._relay_cache_path(d), encoding="utf-8").read())
    assert cache[pub]["write_relays"] == ["wss://outbox.example"]
    assert cache[pub]["read_relays"] == ["wss://inbox.example"]
    # Cached list is reused for publishing our own event.
    assert "wss://outbox.example" in cn._outbox_relays(d, cfg, pub)
    # Second sync reuses the cache and does not resolve again.
    calls = []
    res2 = cn.sync_once(d, cfg, fetcher=fetcher,
                        resolver=lambda *a: calls.append(1) or [])
    assert "wss://outbox.example" in res2["relays"]
    assert calls == []
