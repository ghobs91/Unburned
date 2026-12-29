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
