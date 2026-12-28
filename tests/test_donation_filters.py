# SPDX-License-Identifier: AGPL-3.0-or-later
import catalog_torrent as ct


def _raw(md5, btih):
    return {"url": f"/torrents/{md5}", "btih": btih,
            "magnet": f"magnet:?xt=urn:btih:{btih}", "bytes": 100 * 1024 * 1024}


def _row(md5, title, collections):
    return {"md5": md5, "tipo": "book_fiction", "anio": "2020", "idiomas": "en",
            "extension": "epub", "tamano": str(100 * 1024 * 1024), "titulo": title,
            "autor": "Author", "editorial": "Pub", "edicion": "1", "isbn13": "",
            "colecciones": collections, "torrents": "/torrents/" + md5, "aacids": "",
            "descripcion": ""}


class _FakeSnap:
    _shard_paths = [({"id": "shard"}, "unused.sqlite")]

    def __init__(self, rows):
        self.rows = rows

    def iter_torrent_rows(self, **kwargs):
        for md5, title, cols, btih in self.rows:
            yield _row(md5, title, cols), _raw(md5, btih), None


def test_es_coleccion_adulta_matches_clear_adult_only():
    assert ct._es_coleccion_adulta("Explicit Erotica")
    assert ct._es_coleccion_adulta("BDSM stories, Erotica")
    assert ct._es_coleccion_adulta("NSFW 18+ collection")
    assert not ct._es_coleccion_adulta("New Adult Romance")
    assert not ct._es_coleccion_adulta("Young Adult")
    assert not ct._es_coleccion_adulta("Sex Education")
    assert not ct._es_coleccion_adulta("Year's Best Hardcore Horror")


def test_local_donate_auto_and_custom_exclude_adult_collections(monkeypatch):
    monkeypatch.setattr(ct, "_scrape_seeders", lambda *a, **k: {})
    snap = _FakeSnap([
        ("a" * 32, "Adult book", "Explicit Erotica", "11" * 20),
        ("b" * 32, "Normal book", "Classics", "22" * 20),
    ])
    budget = 128 * 1024 * 1024
    # Adult collection excluded in auto mode.
    r = ct.local_donate({"excluir_adultos": True}, budget, datos=".", cfg={}, snap=snap, auto=True)
    assert [x["md5"] for x in r["torrents"]] == ["b" * 32]
    # Without the option the adult torrent can be picked (first by hash order).
    r = ct.local_donate({"excluir_adultos": False}, budget, datos=".", cfg={}, snap=snap, auto=True)
    assert [x["md5"] for x in r["torrents"]] == ["a" * 32]
    # Custom mode also applies the adult filter to a selected title.
    rules = {"incluir": [{"titulo": ["adult book"]}], "excluir_adultos": False}
    r = ct.local_donate(rules, budget, datos=".", cfg={}, snap=snap, auto=False)
    assert [x["md5"] for x in r["torrents"]] == ["a" * 32]
    r = ct.local_donate(dict(rules, excluir_adultos=True), budget, datos=".", cfg={}, snap=snap, auto=False)
    assert r["torrents"] == []
