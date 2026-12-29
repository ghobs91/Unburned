# SPDX-License-Identifier: AGPL-3.0-or-later
import unburned as ub


def _item(h, **kw):
    base = {"btih": h, "ruta": "/x/f.torrent", "donado": False, "bloques_donados": 1,
            "libros": 0, "fallo": "", "seeds": 0, "tengo_bytes": 0}
    base.update(kw)
    return base


class _FakeMotor:
    def __init__(self, h, item):
        self.trabajos = {h: {}}
        self.item = item
        self.quitados = []
        self.agregados = []

    def estado(self):
        return {"torrents": [dict(self.item)]}

    def quitar(self, h):
        self.quitados.append(h)
        self.trabajos.pop(h, None)

    def progreso(self, h):
        return 0.0

    def progreso_rangos(self, h):
        return None

    def agregar_completo(self, ruta, btih, magnet, donde, donado=False):
        self.agregados.append(("completo", btih, donde, donado))
        self.trabajos[btih] = {}

    def donar_rango(self, ruta, btih, magnet, bloque, inicio, fin):
        self.agregados.append(("rango", btih, bloque, inicio, fin))
        self.trabajos[btih] = {}


def _preparar(tmp_path, monkeypatch, h, item, avance=None, seeders=1):
    monkeypatch.setattr(ub, "DATOS", str(tmp_path))
    monkeypatch.setattr(ub, "carpeta_motor", lambda: str(tmp_path))
    ub.guardar_json("bloques_donados.json", {
        f"{h}:0": {"de": 4, "via": "motor", "bytes": 1 << 30, "auto": True, "seeders": seeders},
    })
    ub.guardar_json("donacion_auto.json", {
        "descartados": ["9" * 40],
        "avance": {h: avance if avance is not None else {"bytes": 0, "t": 0}},
    })
    return _FakeMotor(h, item)


def _candidato(h2, seeders=3):
    return {"btih": h2, "magnet": f"magnet:?xt=urn:btih:{h2}", "ruta": "/x/otro.torrent",
            "bytes": 1 << 30, "bloque": 0, "de": 1, "inicio": 0, "fin": 1 << 30, "seeders": seeders}


def test_estancado_se_cambia_por_otro_con_mas_seeders(tmp_path, monkeypatch):
    h, h2 = "a" * 40, "b" * 40
    m = _preparar(tmp_path, monkeypatch, h, _item(h, seeds=1))
    visto = {}

    def elegir(reglas, bytes_libre, motor, evitar, min_seeders):
        visto.update(bytes_libre=bytes_libre, evitar=evitar, min_seeders=min_seeders)
        return {"torrents": [_candidato(h2, 3)], "bytes": 1 << 30, "auto": True}

    monkeypatch.setattr(ub, "_elegir_reemplazo", elegir)
    cambios = ub._revisar_donacion_estancada(ahora=ub.DONACION_ESPERA_S + 1, m=m)
    assert cambios == [(h, h2)]
    assert visto["min_seeders"] == 2
    assert h in visto["evitar"] and "9" * 40 in visto["evitar"]
    assert m.quitados == [h]
    assert m.agregados == [("completo", h2, str(tmp_path / "donated"), True)]
    g = ub.leer_json("bloques_donados.json", {})
    assert f"{h}:0" not in g and g[f"{h2}:0"]["auto"] is True and g[f"{h2}:0"]["seeders"] == 3
    e = ub.leer_json("donacion_auto.json", {})
    assert h in e["descartados"] and "9" * 40 in e["descartados"]
    assert h not in e["avance"]
    assert any("estancado" in x for x in ub._MOTOR["log"])


def test_avance_reinicia_la_espera(tmp_path, monkeypatch):
    h = "a" * 40
    m = _preparar(tmp_path, monkeypatch, h, _item(h, tengo_bytes=200),
                  avance={"bytes": 100, "t": 0})
    llamadas = []
    monkeypatch.setattr(ub, "_elegir_reemplazo", lambda *a, **k: llamadas.append(1) or {"torrents": []})
    cambios = ub._revisar_donacion_estancada(ahora=ub.DONACION_ESPERA_S + 1, m=m)
    assert cambios == [] and m.quitados == [] and not llamadas
    e = ub.leer_json("donacion_auto.json", {})
    assert e["avance"][h] == {"bytes": 200, "t": ub.DONACION_ESPERA_S + 1}


def test_terminado_o_con_libros_no_se_toca(tmp_path, monkeypatch):
    h = "a" * 40
    m = _preparar(tmp_path, monkeypatch, h, _item(h, tengo_bytes=100, quiero_bytes=100))
    llamadas = []
    monkeypatch.setattr(ub, "_elegir_reemplazo", lambda *a, **k: llamadas.append(1) or {"torrents": []})
    assert ub._revisar_donacion_estancada(ahora=ub.DONACION_ESPERA_S + 1, m=m) == []
    m.item.update(tengo_bytes=0, quiero_bytes=0, libros=2)
    assert ub._revisar_donacion_estancada(ahora=ub.DONACION_ESPERA_S + 1, m=m) == []
    assert not llamadas and m.quitados == []


def test_sin_reemplazo_conserva_y_reintenta_despues(tmp_path, monkeypatch):
    h = "a" * 40
    m = _preparar(tmp_path, monkeypatch, h, _item(h, seeds=1))
    llamadas = []

    def sin_candidatos(*a, **k):
        llamadas.append(1)
        return {"torrents": [], "bytes": 0, "auto": True}

    monkeypatch.setattr(ub, "_elegir_reemplazo", sin_candidatos)
    ahora = ub.DONACION_ESPERA_S + 1
    assert ub._revisar_donacion_estancada(ahora=ahora, m=m) == []
    assert len(llamadas) == 1 and m.quitados == []
    # Reintento inmediato: no vuelve a golpear trackers.
    assert ub._revisar_donacion_estancada(ahora=ahora + 1, m=m) == []
    assert len(llamadas) == 1
    assert ub._revisar_donacion_estancada(ahora=ahora + ub.DONACION_REINTENTO_S + 1, m=m) == []
    assert len(llamadas) == 2
    assert ub.leer_json("bloques_donados.json", {})[f"{h}:0"]["auto"] is True


def test_tarea_donar_auto_guarda_metadata_y_descartados(tmp_path, monkeypatch):
    import catalog_torrent as ct
    monkeypatch.setattr(ub, "DATOS", str(tmp_path))
    monkeypatch.setattr(ub, "carpeta_motor", lambda: str(tmp_path))
    monkeypatch.setattr(ub, "_comprobar_carpeta", lambda p: 10 * 1024 ** 3)
    monkeypatch.setattr(ub, "pieces_root", lambda: str(tmp_path))
    monkeypatch.setattr(ub, "config", lambda: {"servidor": "", "catalogo_trackers": []})
    h = "c" * 40
    m = _FakeMotor("x" * 40, _item("x" * 40))
    m.trabajos = {}
    m.tamano = lambda _h: 0
    monkeypatch.setattr(ub, "motor", lambda: m)
    ub.guardar_json("reglas.json", {"incluir": [], "excluir": [], "siempre": []})
    ub.guardar_json("donacion_auto.json", {"descartados": ["9" * 40], "avance": {}})
    visto = {}

    def donar(reglas, presupuesto, **kw):
        visto.update(kw)
        return {"torrents": [_candidato(h, 2)], "bytes": 1 << 30, "auto": True}

    monkeypatch.setattr(ct, "local_donate", donar)
    t = type("T", (), {"escribir": lambda self, x: None, "parar": type("E", (), {"is_set": lambda self: False})(),
                       "datos": None})()
    ub.tarea_donar(t, 1, auto=True)
    assert visto["evitar"] == ["9" * 40] and visto["auto"] is True
    g = ub.leer_json("bloques_donados.json", {})
    assert g[f"{h}:0"]["auto"] is True and g[f"{h}:0"]["seeders"] == 2
    e = ub.leer_json("donacion_auto.json", {})
    assert e["descartados"] == ["9" * 40] and e["gb"] == 1.0 and e["desde"] > 0
