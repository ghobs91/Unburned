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


def test_range_torrent_with_pending_book_is_not_volunteer():
    t = {"rangos": {"0": [0, 10]},
         "libros": {"md5": {"md5": "md5", "estado": "bajando"}}}
    assert not pe.Motor._es_voluntario(t)
    t["libros"]["md5"]["estado"] = "listo"
    assert pe.Motor._es_voluntario(t)


def test_range_torrent_pending_book_is_listed_and_prioritized():
    m = _motor()
    h = "c" * 40
    m.nombre_de = lambda lb: lb.get("archivo") or lb["md5"]
    m.trabajos[h] = {"ruta": "range.torrent", "magnet": "m", "rangos": {"0": [0, 8]},
                     "libros": {"x": {"md5": "x", "titulo": "Book", "archivo": "book.epub",
                                      "estado": "bajando"}}}
    m.handles = {}
    pend = m.libros_pendientes()
    assert len(pend) == 1
    assert pend[0]["btih"] == h and pend[0]["archivo"] == "book.epub"

    vol = "d" * 40
    m.trabajos[vol] = {"ruta": "vol.torrent", "magnet": "m", "rangos": {"0": [0, 8]}}
    m.handles = {h: _Handle(wanted=100, done=10), vol: _Handle(wanted=100, done=100)}
    m._priorizar_libros()
    assert m.handles[h].limits == []
    assert m.handles[vol].limits == [pe.FONDO_BPS]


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


def test_direct_torrent_file_is_not_treated_as_a_tar_slice():
    offset, tam = 73247569289, 210864
    fs = SimpleNamespace(file_offset=lambda i: offset, file_size=lambda i: tam)
    lb = {"tam": tam, "inicio": offset, "fin": offset + tam, "tipo": "bin"}
    assert pe.Motor._es_libro_directo(lb, fs, 18084)
    lb["directo"] = True
    assert pe.Motor._rango(None, lb) == (0, tam)

    # A real tar member is a slice inside the archive, not a whole file of the torrent.
    archive = SimpleNamespace(file_offset=lambda i: 1000, file_size=lambda i: 50000)
    member = {"tam": tam, "inicio": 5000, "fin": 5000 + tam, "tipo": "tar"}
    assert not pe.Motor._es_libro_directo(member, archive, 0)
    assert pe.Motor._rango(None, member) == (5000 - 512, 5000 + tam)


class _CtlHandle(_Handle):
    def __init__(self):
        super().__init__()
        self.paused = False
        self.resumed = 0
        self.unset = []

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False
        self.resumed += 1

    def unset_flags(self, f):
        self.unset.append(f)


def test_pause_and_resume_persist_and_control_handle(tmp_path):
    m = _motor()
    m.aplicado = {"a" * 40}
    m.sucio = False
    m.dir_resume = str(tmp_path)
    m._guardar = lambda: None
    m._corto = lambda h: "book.torrent"
    h = "a" * 40
    hd = _CtlHandle()
    m.trabajos[h] = {"ruta": "book.torrent", "magnet": "m", "libros": {}}
    m.handles[h] = hd

    assert m.pausar(h, True)
    assert m.trabajos[h]["pausado"] is True and hd.paused
    assert "Paused" in m.logs[-1]
    # A paused torrent is not applied or counted as pending.
    assert not m._aplicar(h)
    assert not m._libro_pendiente(h, hd, hd.status())

    assert m.pausar(h, False)
    assert "pausado" not in m.trabajos[h]
    assert hd.resumed == 1
    assert h not in m.aplicado
    assert m.logs[-1].startswith("Resumed")


def test_delete_one_file_marks_it_and_last_file_removes_torrent(tmp_path):
    m = _motor()
    m.aplicado = set()
    m.visto = {}
    m.fallos = {}
    m.espera = {}
    m.revisado_regalos = {}
    m.dir_resume = str(tmp_path)
    m.carpeta = str(tmp_path)
    m.mapas = {}
    m.sucio = False
    m._guardar = lambda: None
    m._corto = lambda h: "two.torrent"
    m.base = tmp_path / "t"
    m.base.mkdir()
    f1, f2 = m.base / "one.epub", m.base / "two.epub"
    f1.write_bytes(b"1")
    f2.write_bytes(b"2")
    removed = []
    m.ses = SimpleNamespace(remove_torrent=lambda hd, flags=None: removed.append((hd, flags)))
    h = "b" * 40
    hd = _CtlHandle()
    m.handles[h] = hd
    m.trabajos[h] = {"ruta": "two.torrent", "magnet": "m", "libros": {},
                     "archivos": {
                         "0": {"nombre": "one.epub", "tam": 1, "estado": "listo"},
                         "1": {"nombre": "two.epub", "tam": 1, "estado": "listo"},
                     }}
    m.mapas[h] = [(0, 1, "one.epub"), (1, 1, "two.epub")]
    m._base = lambda hh: str(m.base)

    assert m.borrar(h, indice=0)
    assert m.trabajos[h]["archivos"]["0"]["estado"] == "borrado"
    assert h in m.trabajos and not removed
    for _ in range(30):
        if not f1.exists(): break
        threading.Event().wait(0.1)
    assert not f1.exists() and f2.exists()

    assert m.borrar(h, indice=1)
    assert h not in m.trabajos and h not in m.handles
    assert removed and removed[0][1] == pe.lt.session.delete_files


def test_pending_book_added_to_donated_torrent_leaves_volunteer_queue():
    m = _motor()
    h = "e" * 40
    hd = _CtlHandle()
    m.trabajos[h] = {"ruta": "range.torrent", "magnet": "m",
                     "libros": {}, "rangos": {"0": [0, 8]}}
    m.handles[h] = hd
    m.sucio = False
    m._guardar = lambda: None
    m._hay_mas = lambda hh: None
    m._priorizar_libros = lambda: None
    added = m.agregar({"ruta": "range.torrent", "magnet": "m", "btih": h,
                       "libros": [{"md5": "x", "estado": "esperando"}]})
    assert added == 1
    assert pe.lt.torrent_flags.auto_managed in hd.unset
