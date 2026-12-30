# SPDX-License-Identifier: AGPL-3.0-or-later
"""Your books always outrank archive-volunteer downloads."""
import threading
from types import SimpleNamespace

import piece_engine as pe


class _Handle:
    def __init__(self, *, valid=True, metadata=True, wanted=100, done=0):
        self.valid = valid
        self._st = SimpleNamespace(has_metadata=metadata, total_wanted=wanted, total_wanted_done=done)
        self.limits = []

    def is_valid(self):
        return self.valid

    def status(self):
        return self._st

    def set_download_limit(self, limit):
        self.limits.append(limit)


def _motor():
    m = object.__new__(pe.Motor)
    m.lock = threading.RLock()
    m.trabajos = {}
    m.handles = {}
    m.limites_fondo = {}
    m.fondo_activo = False
    m.logs = []
    m.escribir = m.logs.append
    return m


def test_volunteer_classification():
    assert pe.Motor._es_voluntario({"rangos": {"0": [0, 1]}})
    assert pe.Motor._es_voluntario({"donado": True})
    assert pe.Motor._es_voluntario({"catalogo": True})
    assert not pe.Motor._es_voluntario({"libros": {"md5": {}}})
    assert not pe.Motor._es_voluntario({"carpeta": "/books", "pedido": {"claves": ["k"]}})
    assert not pe.Motor._es_voluntario({"todo": True})


def test_pending_book_throttles_volunteer_then_restores_it():
    m = _motor()
    book, vol = "a" * 40, "b" * 40
    book_h, vol_h = _Handle(wanted=500, done=0), _Handle(wanted=0, done=0)
    m.trabajos[book] = {"ruta": "book.torrent", "magnet": "m", "libros": {"x": {}}}
    m.trabajos[vol] = {"ruta": "vol.torrent", "magnet": "m", "libros": {}, "rangos": {"0": [0, 10]}}
    m.handles = {book: book_h, vol: vol_h}

    m._priorizar_libros()
    assert vol_h.limits == [pe.FONDO_BPS]
    assert book_h.limits == []
    assert m.fondo_activo and "priority" in m.logs[-1]

    # Already applied: no repeated calls while the state does not change.
    m._priorizar_libros()
    assert vol_h.limits == [pe.FONDO_BPS]

    book_h._st.total_wanted_done = 500  # book finished
    m._priorizar_libros()
    assert vol_h.limits == [pe.FONDO_BPS, 0]
    assert not m.fondo_activo and "normal speed" in m.logs[-1]
    m._priorizar_libros()
    assert vol_h.limits == [pe.FONDO_BPS, 0]


def test_book_without_metadata_counts_as_pending():
    m = _motor()
    book, vol = "a" * 40, "b" * 40
    m.trabajos[book] = {"ruta": "book.torrent", "magnet": "m", "libros": {"x": {}}}
    m.trabajos[vol] = {"ruta": "vol.torrent", "magnet": "m", "libros": {}, "donado": True}
    m.handles = {book: _Handle(metadata=False), vol: _Handle()}

    m._priorizar_libros()
    assert m.handles[vol].limits == [pe.FONDO_BPS]


def test_catalog_is_throttled_with_volunteer():
    m = _motor()
    cat, vol = "c" * 40, "b" * 40
    m.trabajos[cat] = {"ruta": "cat", "magnet": "m", "libros": {}, "catalogo": True}
    m.trabajos[vol] = {"ruta": "vol", "magnet": "m", "libros": {}, "rangos": {"0": [0, 1]}}
    m.handles = {cat: _Handle(), vol: _Handle()}

    m._priorizar_libros()  # no user book pending
    assert m.handles[cat].limits == [0]
    assert m.handles[vol].limits == [0]
