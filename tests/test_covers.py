import unburned as ub


MD5 = "0123456789abcdef0123456789abcdef"


def test_cover_prefers_embedded_and_skips_network(monkeypatch):
    monkeypatch.setattr(ub, "_MIS", {"con_tapa": {MD5: "/tmp/book.epub"},
                                     "meta": {MD5: {"isbn13": "9780132350884"}}})
    calls = []
    monkeypatch.setattr(ub, "tapa_de_archivo", lambda p: (calls.append(("embedded", p)) or (b"cover", "image/jpeg")))
    monkeypatch.setattr(ub, "_isbn_de_md5", lambda m: calls.append(("isbn", m)) or "9780132350884")
    monkeypatch.setattr(ub, "portada_isbn", lambda i: calls.append(("ol", i)) or (b"ol", "image/jpeg"))
    monkeypatch.setattr(ub, "portada_servidor", lambda m: calls.append(("server", m)) or (b"srv", "image/jpeg"))
    assert ub.portada_md5(MD5) == (b"cover", "image/jpeg")
    assert calls == [("embedded", "/tmp/book.epub")]


def test_cover_falls_back_to_open_library_when_no_embedded(monkeypatch):
    monkeypatch.setattr(ub, "_MIS", {"con_tapa": {},
                                     "meta": {MD5: {"isbn": "0-13-235088-4"}}})
    calls = []
    monkeypatch.setattr(ub, "tapa_de_archivo", lambda p: calls.append(("embedded", p)))
    monkeypatch.setattr(ub, "portada_isbn", lambda i: calls.append(("ol", i)) or (b"ol", "image/jpeg"))
    monkeypatch.setattr(ub, "portada_servidor", lambda m: calls.append(("server", m)) or (b"srv", "image/jpeg"))
    assert ub.portada_md5(MD5) == (b"ol", "image/jpeg")
    assert calls == [("ol", "9780132350884")]


def test_cover_server_is_last_resort(monkeypatch):
    monkeypatch.setattr(ub, "_MIS", {"con_tapa": {}, "meta": {MD5: {"isbn13": "9780132350884"}}})
    calls = []
    monkeypatch.setattr(ub, "_isbn_de_md5", lambda m: "9780132350884")
    monkeypatch.setattr(ub, "portada_isbn", lambda i: calls.append(("ol", i)))
    monkeypatch.setattr(ub, "portada_servidor", lambda m: calls.append(("server", m)) or (b"srv", "image/jpeg"))
    assert ub.portada_md5(MD5) == (b"srv", "image/jpeg")
    assert calls == [("ol", "9780132350884"), ("server", MD5)]


def test_isbn_normalization_helpers():
    assert ub._primer_isbn("ISBN 0-13-235088-4 / 9780132350884") == "9780132350884"
    assert ub._primer_isbn("not an isbn") == ""


def test_cover_falls_back_to_open_library_search_without_isbn(monkeypatch):
    monkeypatch.setattr(ub, "_MIS", {"con_tapa": {},
                                     "meta": {MD5: {"titulo": "Dune", "autor": "Frank Herbert "}}})
    calls = []
    monkeypatch.setattr(ub, "_isbn_de_md5", lambda m: "")
    monkeypatch.setattr(ub, "portada_titulo_autor",
                        lambda title, author: calls.append((title, author)) or (b"search", "image/jpeg"))
    monkeypatch.setattr(ub, "portada_servidor", lambda m: calls.append(("server", m)) or (b"srv", "image/jpeg"))
    assert ub.portada_md5(MD5) == (b"search", "image/jpeg")
    assert calls == [("Dune", "Frank Herbert")]


def test_cover_falls_back_to_open_library_search_after_isbn_miss(monkeypatch):
    monkeypatch.setattr(ub, "_MIS", {"con_tapa": {},
                                     "meta": {MD5: {"titulo": "Dune", "autor": "Frank Herbert",
                                                    "isbn13": "9780441172719"}}})
    calls = []
    monkeypatch.setattr(ub, "portada_isbn", lambda i: calls.append(("isbn", i)))
    monkeypatch.setattr(ub, "portada_titulo_autor",
                        lambda title, author: calls.append(("search", title, author)) or (b"search", "image/jpeg"))
    monkeypatch.setattr(ub, "portada_servidor", lambda m: calls.append(("server", m)) or (b"srv", "image/jpeg"))
    assert ub.portada_md5(MD5) == (b"search", "image/jpeg")
    assert calls == [("isbn", "9780441172719"), ("search", "Dune", "Frank Herbert")]


def test_open_library_title_author_search_uses_cover_id_and_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(ub, "DATOS", str(tmp_path))
    monkeypatch.setattr(ub, "config", lambda: {"sitio": ""})
    requests = []

    class Response:
        def __init__(self, body, content_type="application/json"):
            self.body = body
            self.headers = {"Content-Type": content_type}

        def read(self, limit=-1):
            return self.body[:limit] if limit >= 0 else self.body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=0):
        requests.append(req.full_url)
        if "openlibrary.org/search.json" in req.full_url:
            return Response(b'{"docs":[{"cover_i":98765}]}')
        return Response(b"\xff\xd8\xffcover", "image/jpeg")

    monkeypatch.setattr(ub.urllib.request, "urlopen", fake_urlopen)
    assert ub.portada_titulo_autor("Dune", "Frank Herbert") == (b"\xff\xd8\xffcover", "image/jpeg")
    assert len(requests) == 2
    assert "covers.openlibrary.org/b/id/98765-M.jpg" in requests[1]
    assert ub.portada_titulo_autor("Dune", "Frank Herbert") == (b"\xff\xd8\xffcover", "image/jpeg")
    assert len(requests) == 2  # both the search result and image are cached
    assert list((tmp_path / "covers").glob("olsearch_*.json"))
