import struct

import pytest

import unburned as ub


def _mobi(path, *, text_records, images=(), flags=0, compression=1, version=6,
          first_image=None, link_offset=0):
    """Build a minimal PalmDB/MOBI file around the given raw text records and images."""
    records = [b""]
    mobi = bytearray(0xE4)
    mobi[0:4] = b"MOBI"
    struct.pack_into(">I", mobi, 4, 0xE4)
    struct.pack_into(">I", mobi, 12, 65001)  # UTF-8
    struct.pack_into(">I", mobi, 20, version)
    struct.pack_into(">I", mobi, 92, first_image if first_image is not None else 1 + len(text_records))
    struct.pack_into(">H", mobi, 0xE2, flags)
    r0 = struct.pack(">HHIHHHH", compression, 0, link_offset, len(text_records), 4096, 0, 0) + bytes(mobi)
    records[0] = r0
    records.extend(text_records)
    records.extend(images)
    header = bytearray(78 + 8 * len(records))
    header[:68] = b"x" * 60 + b"BOOKMOBI"[:8]
    struct.pack_into(">H", header, 76, len(records))
    pos = len(header)
    for i, rec in enumerate(records):
        struct.pack_into(">I", header, 78 + 8 * i, pos)
        pos += len(rec)
    path.write_bytes(bytes(header) + b"".join(records))
    return path


def test_types_and_chapters(tmp_path, monkeypatch):
    path = _mobi(tmp_path / "book.mobi", compression=2,
                 text_records=[ub._mobi_palmdoc(b"<html><body><p>Hello</p><p>World</p></body></html>")])
    assert ub.tipo_real(str(path)) == "mobi"
    # extensionless files are detected by their content as well
    noext = tmp_path / "abcdef0123456789abcdef0123456789"
    noext.write_bytes(path.read_bytes())
    assert ub.tipo_real(str(noext)) == "mobi"
    monkeypatch.setattr(ub, "ruta_de_id", lambda i: str(path))
    info = ub.info_lector("id")
    assert info["tipo"] == "mobi"
    assert len(info["capitulos"]) == 1
    body, ctype = ub.parte_de_libro("id", "_mobi/0")
    assert "Hello" in body.decode("utf-8") and "html" in ctype


def test_trailing_entries_trimmed_before_decompression(tmp_path, monkeypatch):
    raw = b"<p>trailing data must come off before FLM decompression</p>"
    packed = ub._mobi_palmdoc(raw)
    # flags=0b111: two trailers plus one multibyte overlap byte. Each two-byte
    # trailing entry ends with a backward-encoded size (\x80\x02 => 2).
    flags = 0b111
    rec1 = packed + b"\x80\x02" + b"\x80\x02" + b"\x00"
    path = _mobi(tmp_path / "trim.mobi", flags=flags, text_records=[rec1])
    monkeypatch.setattr(ub, "ruta_de_id", lambda i: str(path))
    info = ub.info_lector("id")
    assert info["capitulos"]
    body, _ = ub.parte_de_libro("id", "_mobi/0")
    assert b"trailing data" in body


def test_drm_and_bad_file(tmp_path, monkeypatch):
    bad = tmp_path / "bad.mobi"
    bad.write_bytes(b"not a mobi")
    with pytest.raises(RuntimeError):
        ub._mobi_documento(str(bad))
    path = _mobi(tmp_path / "drm.mobi", text_records=[b"hi"])
    data = bytearray(path.read_bytes())
    off = struct.unpack_from(">I", data, 78)[0]
    struct.pack_into(">H", data, off + 12, 1)  # encryption flag
    path.write_bytes(data)
    with pytest.raises(RuntimeError, match="DRM"):
        ub._mobi_documento(str(path))


def test_image_lookup_and_route(tmp_path, monkeypatch):
    jpg = b"\xff\xd8\xff\xe0" + b"fakejpeg"
    html = b'<html><body><img recindex="00001"></body></html>'
    path = _mobi(tmp_path / "pic.mobi", flags=0, text_records=[html], images=[jpg], first_image=2)
    monkeypatch.setattr(ub, "ruta_de_id", lambda i: str(path))
    body, ctype = ub.parte_de_libro("id", "_mobi/0")
    assert b'src="img/1"' in body
    datos, tipo = ub.parte_de_libro("id", "_mobi/img/1")
    assert datos == jpg and tipo == "image/jpeg"
    datos, tipo = ub.parte_de_libro("id", "_mobi/img/2")
    assert datos is None


def test_palmdoc_decompression():
    raw = b"abc   def"
    assert ub._mobi_palmdoc(raw) == raw
    # literal + backreference (dist 3, len 3) + literal
    pair = (3 << 3) | (3 - 3)
    packed = b"abc" + bytes([0x80 | (pair >> 8), pair & 0xff]) + b"d"
    assert ub._mobi_palmdoc(packed) == b"abcabcd"


def test_chapters_with_only_markup_are_dropped():
    chapters = ub._mobi_limpiar_marcado(
        '<html><body><div class="empty"> &nbsp; </div></body></html>'
        '<mbp:pagebreak><h1>Real chapter</h1><p>Text</p>'
        '<mbp:pagebreak><div><img recindex="00002"></div>'
    )
    assert len(chapters) == 2
    assert "Real chapter" in chapters[0]
    assert 'src="img/2"' in chapters[1]


def test_loose_css_text_is_removed():
    chapters = ub._mobi_limpiar_marcado(
        '<html><body><p>Before</p></ul>\n'
        '@page { margin-bottom: 5pt; }\n'
        '.calibre { display: block; }\n'
        '<svg><img src="img/1" alt=""></svg></body></html>'
    )
    assert len(chapters) == 1
    assert "Before" in chapters[0]
    assert "margin-bottom" not in chapters[0]
    assert ".calibre" not in chapters[0]
    assert 'src="img/1"' in chapters[0]
