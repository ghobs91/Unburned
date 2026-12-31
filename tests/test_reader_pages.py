"""The reader must follow the page structure the book itself declares."""
import http.server
import threading
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

import pytest

import unburned as ub


def _epub(path, *, opf, files):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
                   'version="1.0"><rootfiles><rootfile full-path="OEBPS/content.opf" '
                   'media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("OEBPS/content.opf", opf)
        for name, text in files.items():
            z.writestr("OEBPS/" + name, text)
    return path


OPF = '''<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><manifest>
<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
<item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>
<item id="c2" href="ch2.xhtml" media-type="application/xhtml+xml"/>
</manifest><spine><itemref idref="c1"/><itemref idref="c2"/></spine></package>'''

NAV = '''<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"
 xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol><li><a href="ch1.xhtml">One</a></li></ol></nav>
<nav epub:type="page-list"><ol><li><a href="ch2.xhtml#anchor2">2</a></li></ol></nav></body></html>'''

CH1 = '''<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"
 xmlns:epub="http://www.idpf.org/2007/ops"><head><title>x</title></head><body><div>
<p>First page text.</p>
<p><span epub:type="pagebreak" role="doc-pagebreak" id="p2" title="2"/>Second page text.
<span epub:type="pagebreak" role="doc-pagebreak" id="p3" title="3"/>Third page text.</p>
</div></body></html>'''

CH2 = '''<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>y</title></head><body>
<p id="anchor2">Anchor two text.</p><p style="page-break-before: always">Styled new page.</p></body></html>'''


def test_epub_pages_follow_inline_and_page_list_markers(tmp_path, monkeypatch):
    path = _epub(tmp_path / "book.epub", opf=OPF,
                 files={"nav.xhtml": NAV, "ch1.xhtml": CH1, "ch2.xhtml": CH2})
    monkeypatch.setattr(ub, "ruta_de_id", lambda i: str(path))
    ub._PAGINAS_EPUB.clear()
    info = ub.info_lector("id")
    assert info["capitulos"] == ["OEBPS/ch1.xhtml", "OEBPS/ch2.xhtml"]
    assert info["paginas"] == [
        ["OEBPS/ch1.xhtml", 0], ["OEBPS/ch1.xhtml", 1], ["OEBPS/ch1.xhtml", 2],
        ["OEBPS/ch2.xhtml", 0], ["OEBPS/ch2.xhtml", 1],
    ]
    bodies = []
    for doc, num in info["paginas"]:
        datos, tipo = ub.parte_de_libro("id", doc, pagina=num)
        texto = datos.decode("utf-8")
        # Every page is a complete, well-formed XHTML document (served as XML).
        ET.fromstring(texto)
        bodies.append(" ".join(texto.split()))
    assert "First page text." in bodies[0]
    assert "Second page text." in bodies[1] and "First page text." not in bodies[1]
    assert "Third page text." in bodies[2] and "Second page text." not in bodies[2]
    assert "Anchor two text." in bodies[3] and "Styled new page." not in bodies[3]
    assert "Styled new page." in bodies[4] and "Anchor two text." not in bodies[4]
    assert ub.parte_de_libro("id", "OEBPS/ch1.xhtml", pagina=9) == (None, None)


def test_epub2_page_map_markers(tmp_path, monkeypatch):
    opf = '''<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0"><manifest>
<item id="c1" href="ch.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/></spine>
<page-map xmlns="http://www.idpf.org/2007/opf"><page name="1" href="ch.xhtml#a1"/><page name="2" href="ch.xhtml#a2"/></page-map>
</package>'''
    ch = '''<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><body>
<p><a id="a1"/>One continues.</p><p><a id="a2"/>Two starts here.</p></body></html>'''
    path = _epub(tmp_path / "old.epub", opf=opf, files={"ch.xhtml": ch})
    monkeypatch.setattr(ub, "ruta_de_id", lambda i: str(path))
    ub._PAGINAS_EPUB.clear()
    info = ub.info_lector("id")
    assert info["paginas"] == [["OEBPS/ch.xhtml", 0], ["OEBPS/ch.xhtml", 1]]
    p0, _ = ub.parte_de_libro("id", "OEBPS/ch.xhtml", pagina=0)
    p1, _ = ub.parte_de_libro("id", "OEBPS/ch.xhtml", pagina=1)
    assert b"One" in p0 and b"Two starts" not in p0
    assert b"Two starts" in p1 and b"One" not in p1


def test_mobi_fragment_css_pagebreak_split():
    parts = ub.dividir_html_fragmento(
        '<p>first</p><p style="page-break-before: always">second</p>')
    assert len(parts) == 2
    assert "first" in parts[0] and "second" not in parts[0]
    assert "second" in parts[1] and "first" not in parts[1]


def test_reader_routes_serve_one_book_page_at_a_time(tmp_path, monkeypatch):
    path = _epub(tmp_path / "book.epub", opf=OPF,
                 files={"nav.xhtml": NAV, "ch1.xhtml": CH1, "ch2.xhtml": CH2})
    monkeypatch.setattr(ub, "ruta_de_id", lambda i: str(path))
    monkeypatch.setitem(ub.ACCESO, "clave", "")
    ub._PAGINAS_EPUB.clear()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ub.Local)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        import json
        info = json.load(urllib.request.urlopen(base + "/api/reader/id"))
        assert len(info["paginas"]) == 5
        doc, num = info["paginas"][1]
        body = urllib.request.urlopen(base + "/read/id/" + doc + f"?t=100&o=0&p={num}").read().decode()
        assert "Second page text." in body and "First page text." not in body
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + "/read/id/" + doc + "?t=100&o=0&p=9")
        assert e.value.code == 404
    finally:
        srv.shutdown()
        srv.server_close()
