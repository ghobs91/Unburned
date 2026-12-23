#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
unburned.py - El programa de cada usuario. Abre la interfaz en el navegador.

  python unburned.py            (abre http://127.0.0.1:8765)

- Busca y ve fichas en el servidor del catálogo (no baja el índice).
- Guarda tus listas ("quiero" / "no quiero") y reglas en la carpeta data/.
- Calcula el plan en el servidor y se lo pasa a TU qBittorrent, que baja solo
  los archivos elegidos y luego los sigue compartiendo (sembrando).
"""
import argparse
import contextlib
import html
import csv
import gzip
import json
import ssl
import socket
import os
import re
import shutil
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, AQUI)
import unburned_nucleo as fa  # noqa: E402

# Empaquetado como .exe (PyInstaller): los datos van junto al ejecutable, no en la carpeta temporal.
CASA = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else AQUI
DATOS = os.environ.get("UNBURNED_DATA") or os.environ.get("UNBURNED_DATOS") or os.path.join(CASA, "data")
_DATOS_VIEJA = os.path.join(CASA, "mis_datos")  # versiones hasta la 1.1: se renombra sola a data/
# Login opcional (obligatorio si se abre a otras máquinas). Se fija con --user/--password o
# las variables UNBURNED_USER / UNBURNED_PASSWORD.
ACCESO = {"usuario": os.environ.get("UNBURNED_USER") or os.environ.get("UNBURNED_USUARIO", ""),
          "clave": os.environ.get("UNBURNED_PASSWORD") or os.environ.get("UNBURNED_CLAVE", "")}
CONFIG_DEF = {
    "servidor": "https://catalog.theunburned.org",
    # con qué se baja y se comparte: "auto", "engine" (el motor propio, sin instalar nada) o "qbittorrent"
    "metodo_descarga": "auto",
    "qbit_url": "http://localhost:8080", "qbit_usuario": "", "qbit_clave": "",
    "carpeta": "", "categoria": "unburned", "nombres_legibles": True,
    # libros dentro de paquetes .tar/.zip: bajar solo sus piezas con el motor propio (libtorrent)
    "piezas": True, "puerto_piezas": 6891, "extras": True, "carpeta_piezas": "",
    "servidor_clave": "",  # si el servidor del catálogo tiene clave
    # cada 30 min manda al catálogo solo 3 números anónimos (libros, bytes y torrents que compartes) y la
    # versión, con un id al azar de esta instalación: sin IP guardada, sin nombres de libros. false = no mandar.
    "estadisticas_anonimas": False,  # apagadas hasta que tú las enciendas
    # en el mapa de torrents de la web: mostrar tu apodo junto a las piezas que guardas (si no, «anonymous»)
    "apodo_en_mapa": False,
    # ask our own site, at most every 12 hours, whether there is a newer version. It sends nothing about you.
    "check_updates": True,
    # Catálogo descentralizado: fuente "nostr" (Nostr + torrent firmado, con HTTP como respaldo) o "http".
    "catalogo_fuente": "nostr",
    # Idiomas/colecciones a bajar del catálogo por shards (vacío = todos; p. ej. ["es"]).
    "catalogo_shards": [],
    # Editores de confianza (lista ordenada): [{"pubkey_hex": "...", "npub": "npub1...", "label": "..."}]
    "catalogo_pubs": [],
    # Relays Nostr (vacío = los públicos por defecto)
    "catalogo_relays": [],
    "catalogo_refresco_h": 24,
    "catalogo_conservar": 2,
    "catalogo_nostr_timeout": 6,
    "catalogo_torrent_timeout": 30,
    "catalogo_http_timeout": 90,
}
VERSION = "1.4.5"
DONADOS = "-donated"  # sufijo de la categoría de qBittorrent para lo que prestas


# En disco todo va en inglés (nombres de archivo y claves); por dentro el código usa sus nombres de siempre.
ARCHIVOS = {"listas.json": "lists.json", "reglas.json": "rules.json", "fichas.json": "catalog_cache.json",
            "nombres.json": "readable_names.json", "carpetas.json": "folders.json", "comunidad.json": "community.json",
            "instalacion.json": "install.json", "verificados_enviados.json": "verified_sent.json",
            "portadas_enviadas.json": "covers_sent.json", "donaciones_pendientes.json": "donation_pending.json",
            "bloques_donados.json": "donated_blocks.json",
            "inventario.csv": "inventory.csv", "piezas": "pieces", "portadas": "covers"}
CLAVES = {
    "config.json": {"metodo_descarga": "download_method", "servidor": "server", "servidor_clave": "server_key", "qbit_usuario": "qbit_user", "qbit_clave": "qbit_password",
                    "carpeta": "folder", "categoria": "category", "nombres_legibles": "readable_names", "piezas": "pieces",
                    "puerto_piezas": "pieces_port", "carpeta_piezas": "pieces_folder", "estadisticas_anonimas": "share_stats", "apodo_en_mapa": "nickname_on_map",
                    "catalogo_fuente": "catalog_source", "catalogo_shards": "catalog_shards", "catalogo_pubs": "catalog_publishers", "catalogo_relays": "catalog_relays",
                    "catalogo_refresco_h": "catalog_refresh_hours", "catalogo_conservar": "catalog_keep",
                    "catalogo_nostr_timeout": "catalog_nostr_timeout", "catalogo_torrent_timeout": "catalog_torrent_timeout",
                    "catalogo_http_timeout": "catalog_http_timeout"},
    "listas.json": {"quiero": "want", "no_quiero": "dont_want"},
    "reglas.json": {"incluir": "include", "excluir": "exclude", "siempre": "always"},
}


def ruta(n):
    return os.path.join(DATOS, ARCHIVOS.get(n, n))


def migrar_datos():
    """De la 1.1 a la 1.2: mis_datos/ -> data/ y archivos con nombre en inglés. Solo renombra (no copia)."""
    if not os.environ.get("UNBURNED_DATA") and not os.environ.get("UNBURNED_DATOS") \
            and os.path.isdir(_DATOS_VIEJA) and not os.path.exists(DATOS):
        os.rename(_DATOS_VIEJA, DATOS)
    if os.path.isdir(DATOS):
        for viejo, nuevo in ARCHIVOS.items():
            a, b = os.path.join(DATOS, viejo), os.path.join(DATOS, nuevo)
            if os.path.exists(a) and not os.path.exists(b):
                os.rename(a, b)


def leer_json(n, defecto):
    try:
        with open(ruta(n), encoding="utf-8") as fh:
            obj = json.load(fh)
    except (OSError, ValueError):
        return defecto
    if n in CLAVES and isinstance(obj, dict):
        inv = {v: k for k, v in CLAVES[n].items()}
        obj = {inv.get(k, k): v for k, v in obj.items()}
    return obj


def guardar_json(n, obj):
    os.makedirs(DATOS, exist_ok=True)
    if n in CLAVES and isinstance(obj, dict):
        obj = {CLAVES[n].get(k, k): v for k, v in obj.items()}
    tmp = ruta(n) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, ruta(n))


# En Docker/servidores los ajustes pueden venir de variables de entorno (UNBURNED_SERVIDOR, QBIT_URL, ...).
# (los nombres en español siguen funcionando por compatibilidad)
ENTORNO = {"metodo_descarga": ("UNBURNED_DOWNLOAD_METHOD",), "servidor": ("UNBURNED_SERVER", "UNBURNED_SERVIDOR"), "servidor_clave": ("UNBURNED_SERVER_KEY", "UNBURNED_SERVIDOR_CLAVE"),
           "qbit_url": ("QBIT_URL",), "qbit_usuario": ("QBIT_USER", "QBIT_USUARIO"), "qbit_clave": ("QBIT_PASSWORD", "QBIT_CLAVE"),
           "carpeta": ("UNBURNED_FOLDER", "UNBURNED_CARPETA"), "carpeta_piezas": ("UNBURNED_PIECES_FOLDER", "UNBURNED_CARPETA_PIEZAS"),
           "puerto_piezas": ("UNBURNED_PIECES_PORT", "UNBURNED_PUERTO_PIEZAS"),
           "catalogo_fuente": ("UNBURNED_CATALOG_SOURCE",), "catalogo_shards": ("UNBURNED_CATALOG_SHARDS",),
           "catalogo_pubs": ("UNBURNED_CATALOG_PUBLISHERS",),
           "catalogo_relays": ("UNBURNED_CATALOG_RELAYS",), "catalogo_refresco_h": ("UNBURNED_CATALOG_REFRESH_HOURS",),
           "catalogo_conservar": ("UNBURNED_CATALOG_KEEP",)}


def config():
    c = dict(CONFIG_DEF)
    for k, vs in ENTORNO.items():
        for v in vs:
            if os.environ.get(v):
                c[k] = os.environ[v]
                break
    c.update(leer_json("config.json", {}))
    return c


RUTAS_EN = [
    ("/api/c/delete-account", "/api/c/borrar_cuenta"),
    ("/api/community/leave", "/api/comunidad/salir"),
    ("/api/community/token", "/api/comunidad/token"),
    ("/api/community/join", "/api/comunidad/registro"),
    ("/api/pieces/remove", "/api/piezas/quitar"),
    ("/api/catalog/status", "/api/catalogo/estado"),
    ("/api/catalog/check", "/api/catalogo/comprobar"),
    ("/api/catalog/refresh", "/api/catalogo/comprobar"),
    ("/api/community/me", "/api/comunidad/yo"),
    ("/api/cover-proxy", "/api/portada"),
    ("/api/qbit/status", "/api/qbit/estado"),
    ("/api/c/challenge", "/api/c/reto"),
    ("/api/c/summaries", "/api/c/resumenes"),
    ("/api/c/guardians", "/api/c/guardianes"),
    ("/api/file-cover", "/api/tapa_local"),
    ("/api/c/settings", "/api/c/ajustes"),
    ("/api/c/moderate", "/api/c/moderar"),
    ("/api/inventory", "/api/inventario"),
    ("/api/method", "/api/metodo"),
    ("/api/qbit/test", "/api/qbit/probar"),
    ("/api/task/stop", "/api/tarea/parar"),
    ("/api/seed", "/api/sembrar"),
    ("/api/qbit/remove", "/api/qbit/quitar"),
    ("/api/c/comment", "/api/c/comentar"),
    ("/api/c/threads", "/api/c/hilos"),
    ("/api/c/notices", "/api/c/avisos"),
    ("/api/download", "/api/descargar"),
    ("/api/my-cover", "/api/tapa_md5"),
    ("/api/my-pieces", "/api/mis_piezas"),
    ("/api/c/delete", "/api/c/borrar"),
    ("/api/c/thread", "/api/c/hilo"),
    ("/api/c/report", "/api/c/reportar"),
    ("/api/c/verify", "/api/c/verificar"),
    ("/api/c/recent", "/api/c/recientes"),
    ("/api/folders", "/api/carpetas"),
    ("/api/library", "/api/mis_libros"),
    ("/api/search", "/api/buscar"),
    ("/api/donate", "/api/donar"),
    ("/api/reader", "/api/lector"),
    ("/api/pieces", "/api/piezas"),
    ("/api/rename", "/api/renombrar"),
    ("/api/c/join", "/api/c/registro"),
    ("/api/c/edit", "/api/c/editar"),
    ("/api/c/vote", "/api/c/votar"),
    ("/api/c/flag", "/api/c/marcar"),
    ("/api/c/book", "/api/c/libro"),
    ("/api/adopt", "/api/adoptar"),
    ("/api/lists", "/api/listas"),
    ("/api/cover", "/api/portada_md5"),
    ("/api/rules", "/api/reglas"),
    ("/api/open", "/api/abrir"),
    ("/api/book", "/api/libro"),
    ("/api/task", "/api/tarea"),
    ("/api/c/me", "/api/c/yo"),
    ("/file", "/archivo"),
    ("/read", "/libro"),
]

def ruta_interna(p):
    """Las rutas públicas van en inglés y cortas; por dentro se siguen llamando como siempre (y las viejas
    siguen funcionando, para los programas que aún no se actualizan)."""
    camino, sep, resto = p.partition("?")
    for en, es in RUTAS_EN:
        if camino == en or camino.startswith(en + "/"):
            return es + camino[len(en):] + sep + resto
    return p


# ----------------------------------------------------------------------------- servidor remoto

def _tls_context():
    """HTTPS that works on every Windows. Python only trusts the roots Windows already has, and Windows
    downloads many of them only when a browser first needs one: on a PC that never met ISRG Root X2 (the
    root of our certificate) Python said "the secure connection failed" while the browser opened the site.
    So we trust both: the Windows store (it also has the roots of antivirus that inspect HTTPS) and the
    certifi list bundled with the app."""
    ctx = ssl.create_default_context()
    with contextlib.suppress(Exception):
        import certifi
        ctx.load_verify_locations(certifi.where())
    return ctx


urllib.request.install_opener(urllib.request.build_opener(urllib.request.HTTPSHandler(context=_tls_context())))


_BUENO = {"url": None}  # el último servidor que respondió


def _motivo_red(e):
    """Motivo de un fallo de red en palabras fijas (Windows los da en el idioma del sistema)."""
    r = getattr(e, "reason", e)
    n = getattr(r, "winerror", None) or getattr(r, "errno", None)
    if isinstance(r, socket.timeout) or isinstance(e, socket.timeout) or n in (10060, 110):
        return "no respondió a tiempo"
    if isinstance(r, socket.gaierror):
        return "no existe esa dirección"
    if n in (10054, 104):
        return "se cortó la conexión"
    if n in (10061, 111):
        return "nadie escucha en esa dirección"
    if isinstance(r, ssl.SSLError):
        return "falló la conexión segura (https)"
    return str(r)


def remoto(camino, cuerpo=None, timeout=120, cabeceras=None):
    """Llama al servidor del catálogo. En Ajustes puede haber varios (separados por espacios):
    si uno no responde se prueba el siguiente. Si hay un snapshot firmado activo, las consultas
    de catálogo se responden localmente sin tocar la red."""
    try:
        import catalog_torrent as _ct
        local = _ct.local_response(camino, cuerpo)
        if local is not _ct.NO_LOCAL:
            return local
    except Exception:  # noqa: BLE001 - la ruta HTTP de siempre sigue funcionando
        pass
    urls = [u.rstrip("/") for u in config()["servidor"].split() if u.strip()]
    if _BUENO["url"] in urls:
        urls.remove(_BUENO["url"]); urls.insert(0, _BUENO["url"])
    datos = None
    cab = {"Accept-Encoding": "gzip", "User-Agent": "Unburned/" + VERSION}
    if config().get("servidor_clave"):
        cab["Authorization"] = "Bearer " + config()["servidor_clave"]
    cab.update(cabeceras or {})
    if cuerpo is not None:
        datos = gzip.compress(json.dumps(cuerpo).encode("utf-8"))
        cab.update({"Content-Type": "application/json", "Content-Encoding": "gzip"})
    ultimo = "sin servidor configurado"
    for base in urls:
        req = urllib.request.Request(base + camino, data=datos, headers=cab)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                _BUENO["url"] = base
                return json.loads(raw)
        except urllib.error.HTTPError as e:
            if e.code in (502, 503, 504, 530):  # caído o detrás de un túnel apagado: probar otro
                ultimo = f"{base} respondió {e.code}"
                continue
            try:
                msg = json.loads(e.read()).get("error")
            except Exception:  # noqa: BLE001
                msg = str(e)
            raise RuntimeError(f"servidor: {msg}")
        except (urllib.error.URLError, OSError) as e:
            ultimo = f"no puedo conectar con {base} ({_motivo_red(e)})"
    raise RuntimeError(ultimo)


# ----------------------------------------------------------------------------- comunidad
# El token de la comunidad (tu apodo) vive solo en este archivo de tu computadora: nunca en el navegador.

def _token_comunidad():
    return (leer_json("comunidad.json", {}) or {}).get("token") or ""


def comunidad(camino, cuerpo=None):
    t = _token_comunidad()
    return remoto(camino, cuerpo, timeout=30, cabeceras={"X-Community-Token": t} if t else None)


def comunidad_registrar(apodo):
    import hashlib
    r = remoto("/api/c/challenge", timeout=30)
    reto, bits, n = r["reto"], int(r["dificultad"]), 0
    while int.from_bytes(hashlib.sha256(f"{reto}:{n}".encode()).digest()[:4], "big") >> (32 - bits):
        n += 1
    yo = remoto("/api/c/join", {"apodo": apodo, "reto": reto, "nonce": n}, timeout=30)
    guardar_json("comunidad.json", {"token": yo["token"]})
    return comunidad("/api/c/me")


def comunidad_usar_token(token):
    token = (token or "").strip()
    if not token.startswith("tls_"):
        raise ValueError("that is not a community token")
    yo = remoto("/api/c/me", timeout=30, cabeceras={"X-Community-Token": token})
    guardar_json("comunidad.json", {"token": token})
    return yo


# ----------------------------------------------------------------------------- tareas en segundo plano

class Tarea:
    def __init__(self):
        self.nombre, self.log, self.activa, self.fin, self.datos = "", [], False, None, None
        self.parar = threading.Event()

    def empezar(self, nombre, fn):
        if self.activa:
            raise RuntimeError(f"ya hay una tarea en marcha: {self.nombre}")
        self.nombre, self.log, self.activa, self.fin, self.datos = nombre, [], True, None, None
        self.parar.clear()

        def correr():
            try:
                fn(self)
                self.fin = "ok"
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                self.escribir(f"ERROR: {e}")
                self.fin = "error"
            self.activa = False
        threading.Thread(target=correr, daemon=True).start()

    def escribir(self, txt):
        for linea in str(txt).splitlines() or [""]:
            self.log.append(linea)
        del self.log[:-500]

    def estado(self):
        return {"nombre": self.nombre, "activa": self.activa, "fin": self.fin, "log": self.log[-200:], "datos": self.datos}


TAREA = Tarea()


def qbit():
    c = config()
    try:
        return fa.QBit(c["qbit_url"], c["qbit_usuario"], c["qbit_clave"])
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise RuntimeError("qBittorrent rechazó el acceso: revisa usuario y contraseña en Ajustes.")
        raise RuntimeError(f"qBittorrent respondió con error {e.code}.")
    except (urllib.error.URLError, OSError):
        raise RuntimeError(f"No encuentro qBittorrent en {c['qbit_url']}. ¿Está abierto y con la interfaz web "
                           "activada (Herramientas → Opciones → Interfaz web)?")
    except SystemExit as e:
        raise RuntimeError(str(e))


# ----------------------------------------------------------------------------- con qué se baja

METODOS = ("auto", "engine", "qbittorrent")
_HAY_QBIT = {"t": 0, "ok": None, "version": "", "error": "", "lock": threading.Lock()}


def hay_qbit(fresco=False):
    """¿Responde qBittorrent con los datos de Ajustes? Se recuerda un minuto: preguntarle a un puerto
    donde no hay nadie tarda segundos."""
    with _HAY_QBIT["lock"]:
        if _HAY_QBIT["ok"] is None or time.time() - _HAY_QBIT["t"] > (3 if fresco else 60):
            try:
                _HAY_QBIT.update(ok=True, version=qbit().version, error="")
            except Exception as e:  # noqa: BLE001
                _HAY_QBIT.update(ok=False, version="", error=str(e))
            _HAY_QBIT["t"] = time.time()
        return _HAY_QBIT["ok"]


def qbit_usado():
    """¿Unburned ya metió algo en qBittorrent en esta instalación? Entonces el modo automático no cambia
    nunca a otro sitio por su cuenta: lo que tienes ahí se bajaría dos veces."""
    if (leer_json("qbittorrent.json", {}) or {}).get("usado"):
        return True

    def plan_viejo():
        plan = leer_json("plan.json", None) or {}
        return "metodo" not in plan and any(not x.get("piezas") for x in plan.get("torrents") or [])
    antes = (os.path.exists(ruta("nombres.json")) or os.path.exists(ruta("extras_qbit.json"))
             or bool(leer_json("donaciones_pendientes.json", {}))
             or any(v.get("via") == "qbit" for v in _guardados().values())
             # sin nombres legibles no quedaba rastro de los envíos de versiones anteriores: ante la duda, sí
             or (not config().get("nombres_legibles", True) and plan_viejo()))
    if antes:
        marcar_qbit_usado()
    return antes


def marcar_qbit_usado():
    if not (leer_json("qbittorrent.json", {}) or {}).get("usado"):
        guardar_json("qbittorrent.json", {"usado": True})


def metodo(fresco=False):
    """Con qué se baja lo nuevo: "qbittorrent" o "engine". En automático: qBittorrent si ya lo usabas con
    Unburned (aunque ahora esté cerrado); si no, el motor propio si ya lleva descargas tuyas; y si es la
    primera vez, qBittorrent solo si está abierto y conectado."""
    import motor_piezas as mp
    elegido = config().get("metodo_descarga")
    if elegido in ("engine", "qbittorrent"):
        return elegido
    if qbit_usado() or not mp.disponible():
        return "qbittorrent"
    if _MOTOR["m"] and _MOTOR["m"].hay_sueltos():
        return "engine"
    return "qbittorrent" if hay_qbit(fresco) else "engine"


def qbit_para_leer():
    """qBittorrent para ver lo que ya tienes en él. Con el motor propio no es obligatorio: None si nunca se
    usó o si está cerrado. Con qBittorrent como método, falla con su explicación, como siempre."""
    if metodo() == "qbittorrent":
        return qbit()
    if not qbit_usado() or not hay_qbit():
        return None
    with contextlib.suppress(RuntimeError):
        return qbit()
    return None


# ----------------------------------------------------------------------------- motor propio

_MOTOR = {"m": None, "lock": threading.Lock(), "log": []}


def _log_motor(txt):
    _MOTOR["log"].append(time.strftime("%H:%M ") + str(txt))
    del _MOTOR["log"][:-200]


def carpeta_piezas():
    c = config()
    return c.get("carpeta_piezas") or (os.path.join(c["carpeta"], "Unburned") if c.get("carpeta") else
                                        os.path.join(os.path.expanduser("~"), "Unburned"))


def carpeta_motor():
    """Dónde deja el motor propio los archivos sueltos y los torrents completos."""
    return config().get("carpeta") or carpeta_piezas()


_SPARSE = {}  # folder -> can it hold huge, mostly empty files?


def _holds_sparse(folder):
    """A package can be 3 TB and we only write a few pieces of it. Where empty space is not free (FAT, exFAT,
    some network drives) the whole size would be reserved, so those drives are not used for pieces."""
    if folder in _SPARSE:
        return _SPARSE[folder]
    ok = False
    try:
        os.makedirs(folder, exist_ok=True)
        if os.name == "nt":
            import ctypes
            flags, root = ctypes.c_ulong(), ctypes.create_unicode_buffer(1024)
            k = ctypes.windll.kernel32
            ok = bool(k.GetVolumePathNameW(folder, root, 1024)
                      and k.GetVolumeInformationW(root.value, None, 0, None, None, ctypes.byref(flags), None, 0)
                      and flags.value & 0x40)
        else:
            test = os.path.join(folder, ".unburned_sparse")
            try:
                with open(test, "wb") as fh:
                    fh.seek(64 * 1024 ** 2)
                    fh.write(b"1")
                    fh.flush()
                    os.fsync(fh.fileno())
                ok = os.stat(test).st_blocks * 512 < 8 * 1024 ** 2
            finally:
                os.remove(test)
    except OSError:
        return False  # not connected right now: ask again next time
    _SPARSE[folder] = ok
    if not ok:
        _log_motor(f"{folder}: that drive can't hold package pieces, so they stay in {ruta('piezas')}.")
    return ok


def pieces_root():
    """Where the pieces of packages are kept: «pieces» in your download folder, or the app's data if you did not
    choose one (or if that drive is not suitable)."""
    base = config().get("carpeta")
    if not base:
        return ""
    folder = os.path.join(base, "pieces")
    return folder if _holds_sparse(folder) else ""


def _comprobar_carpeta(carpeta, bytes_=0):
    """Antes de empezar: que se pueda escribir ahí y que quepa."""
    prueba = os.path.join(carpeta, ".unburned_prueba")
    try:
        os.makedirs(carpeta, exist_ok=True)
        with open(prueba, "wb") as fh:
            fh.write(b"1")
        os.remove(prueba)
        libre = shutil.disk_usage(carpeta).free
    except OSError:
        raise RuntimeError(f"No puedo escribir en la carpeta {carpeta}. Elige otra en Ajustes.")
    if bytes_ > libre:
        raise RuntimeError(f"No cabe en {carpeta}: hacen falta {fa.humano(bytes_)} y quedan {fa.humano(libre)} libres.")
    return libre


_RENOMBRAR = {"lock": threading.Lock(), "pedido": False, "t": 0}


def _renombrar_pronto():
    """El motor avisa de que terminó archivos: se les pone nombre legible en segundo plano, de una vez."""
    _RENOMBRAR["t"] = time.time()
    if not config().get("nombres_legibles", True) or _RENOMBRAR["pedido"]:
        return
    _RENOMBRAR["pedido"] = True

    def correr():
        t0 = time.time()
        while time.time() - _RENOMBRAR["t"] < 4 and time.time() - t0 < 120:  # terminan en tandas: esperar a que paren
            time.sleep(1)
        _RENOMBRAR["pedido"] = False
        _sin_error(renombrar_motor, _log_motor)
    threading.Thread(target=correr, daemon=True).start()


def motor(crear=True):
    """El motor de piezas (se arranca solo la primera vez que hace falta)."""
    import motor_piezas as mp
    with _MOTOR["lock"]:
        if _MOTOR["m"] is None and crear:
            if not mp.disponible():
                raise RuntimeError("Falta libtorrent: instala con «pip install libtorrent»."
                                   if config().get("metodo_descarga") == "engine" else
                                   "Para bajar libros de dentro de paquetes falta libtorrent: "
                                   "abre una terminal y ejecuta «pip install libtorrent».")
            c = config()

            def nombre(lb):
                ext = (lb.get("extension") or "bin").lower()
                return nombre_legible(lb, ext) or f"{lb['md5']}.{ext}"

            def vecinos(ruta, rangos):
                if not config().get("extras", True):
                    return []
                return remoto("/api/neighbors", {"ruta": ruta, "rangos": rangos}, timeout=60)["libros"]

            def quiere_extra(clave):
                return bool(config().get("extras", True)) and \
                    (clave or "").lower() not in {k.lower() for k in leer_json("listas.json", {}).get("no_quiero", {})}

            _MOTOR["m"] = mp.Motor(ruta("piezas"), carpeta_piezas(), int(c.get("puerto_piezas") or 6891),
                                   nombre_de=nombre, escribir=_log_motor, vecinos=vecinos,
                                   clave_de=fa.clave_de, quiere_extra=quiere_extra, al_terminar=_renombrar_pronto,
                                   pieces_root=pieces_root)
            _log_motor("Motor de piezas encendido.")
        return _MOTOR["m"]


def reglas_finales():
    """Las reglas del usuario + sus listas: 'quiero' va a 'siempre', 'no quiero' a 'excluir'."""
    r = leer_json("reglas.json", {"incluir": [], "excluir": [], "siempre": []})
    listas = leer_json("listas.json", {"quiero": {}, "no_quiero": {}})
    r = {k: [x for x in (r.get(k) or []) if x] for k in ("incluir", "excluir", "siempre")}
    if listas.get("quiero"):
        r["siempre"].append({"md5": sorted(listas["quiero"])})
    if listas.get("no_quiero"):
        r["excluir"].append({"md5": sorted(listas["no_quiero"])})
    return r


def _plan_sent():
    """Torrents of this same plan already sent to download, from the parts before. A plan too big for one answer
    comes in parts, and this is how we ask for the next one."""
    x = leer_json("plan_sent.json", {})
    return x.get("torrents", []) if x.get("rules") == reglas_finales() else []


def _mark_sent(hashes):
    guardar_json("plan_sent.json", {"rules": reglas_finales(), "torrents": sorted(set(_plan_sent()) | set(hashes))})


# --- plans too big for one go -------------------------------------------------
# The server cuts them in parts (the torrents closest to disappearing first) and we follow them by ourselves: when a
# part is nearly done we ask for the next one, until the plan ends or the disk is almost full. plan_auto.json keeps
# where we are, so it goes on after closing the app.
AUTO_LOCK = threading.RLock()


def plan_auto(**changes):
    with AUTO_LOCK:
        a = leer_json("plan_auto.json", {})
        if changes:
            a.update(changes)
            guardar_json("plan_auto.json", a)
        return a


def _free_for_books():
    """Bytes we may still fill: what is free minus a margin and minus what is already on its way. None if unknown."""
    folder = config().get("carpeta") or carpeta_piezas()
    probe = folder
    while probe and not os.path.isdir(probe) and os.path.dirname(probe) != probe:
        probe = os.path.dirname(probe)
    remote = metodo() == "qbittorrent" and urllib.parse.urlparse(config()["qbit_url"]).hostname not in ("127.0.0.1", "localhost", "::1")
    try:
        if remote or not os.path.isdir(probe):
            raise OSError
        d = shutil.disk_usage(probe)
        free, margin = d.free, max(10 * 1024 ** 3, d.total // 20)
    except OSError:  # qBittorrent on another machine: it knows how much is left there
        qb = qbit_para_leer()
        if not qb:
            return None
        free = json.loads(qb.get("/api/v2/sync/maindata")).get("server_state", {}).get("free_space_on_disk")
        if free is None:
            return None
        margin = 20 * 1024 ** 3
    return max(0, free - margin - sum(left for _, left in _unfinished()))


def _unfinished():
    """[(hash, bytes left)] of the torrents of this plan that are still downloading."""
    sent, out = set(_plan_sent()), []
    if not sent:
        return out
    m = _MOTOR["m"]
    seen = set()
    if m:
        for x in m.estado()["torrents"]:
            if x["btih"] in sent:
                seen.add(x["btih"])
                if x["listos"] < x["libros"] or not x["libros"]:
                    out.append((x["btih"], max(0, x["quiero_bytes"] - x["tengo_bytes"])))
    qb = qbit_para_leer()
    if qb:
        for x in json.loads(qb.get("/api/v2/torrents/info")):
            h = x["hash"].lower()
            if h in sent and h not in seen and x.get("progress", 0) < 1:
                out.append((h, int(x.get("amount_left") or 0)))
    return out


def _that_fit(torrents):
    """The first ones that fit in the disk."""
    room = _free_for_books()
    if room is None:
        return [x["btih"].lower() for x in torrents]
    out = []
    for x in torrents:
        need = max(x.get("bytes_piezas") or 0, x.get("bytes") or 0)
        if need <= room:
            room -= need
            out.append(x["btih"].lower())
    return out


def seguir_plan(t):
    """Sends what is left of the current part, or asks for the next one. Used by the button and by the loop."""
    plan = leer_json("plan.json", None)
    left = lambda p: [x for x in p["torrents"] if x.get("btih") and x["btih"].lower() not in set(_plan_sent())]
    if not plan or plan.get("reglas") != reglas_finales():
        plan_auto(on=False, state="changed")
        raise RuntimeError("Tus reglas o listas cambiaron desde que calculaste el plan: vuelve a calcularlo.")
    rest = left(plan)
    if not rest and (plan.get("resumen") or {}).get("part"):
        tarea_plan(t, bool(plan_auto().get("packages")), True)
        rest = left(leer_json("plan.json", {"torrents": []}))
    if not rest:
        plan_auto(on=False, state="done")
        return
    now = _that_fit(rest)
    if not now:
        plan_auto(state="full", checked=time.time())
        t.escribir("The disk is almost full: the plan goes on by itself when there is room.")
        return
    books = sum(x.get("archivos") or 0 for x in rest if x["btih"].lower() in set(now))
    tarea_descargar(t, 0, set(now))
    if t.parar.is_set():
        plan_auto(on=False, state="stopped")
        return
    _mark_sent(now)
    a = plan_auto()
    plan_auto(state="downloading", books=(a.get("books") or 0) + books, current=now, left=None, moved=time.time(), checked=time.time())


def _follow_plan():
    """Every couple of minutes: is it time for the next part?"""
    while True:
        time.sleep(120)
        try:
            a = plan_auto()
            if not a.get("on") or TAREA.activa:
                continue
            if a.get("state") == "full":
                if time.time() - (a.get("checked") or 0) < 1800:
                    continue
            else:
                pend = dict(_unfinished())
                here, total = [h for h in a.get("current") or [] if h in pend], sum(pend.values())
                if total != a.get("left"):
                    a = plan_auto(left=total, moved=time.time())
                # nearly done, or stuck for hours on torrents nobody shares now (they stay, in case someone comes back)
                near = len(here) <= max(5, len(a.get("current") or []) // 10)
                stuck = time.time() - (a.get("moved") or 0) > 3 * 3600 and len(pend) < 200
                if not near and not stuck:
                    continue
            with contextlib.suppress(RuntimeError):  # another task started meanwhile
                TAREA.empezar("Seguir el plan", seguir_plan)
        except Exception as e:  # noqa: BLE001 - no network or no qBittorrent now: next time
            plan_auto(note=str(e)[:200])


# ----------------------------------------------------------------------------- catálogo descentralizado
_CATALOGO = {"m": None, "lock": threading.Lock()}


def catalogo_manager():
    """Singleton manager: trust list, Nostr refresh, torrent download/verify/seed, GC."""
    import catalog_torrent as ct
    with _CATALOGO["lock"]:
        if _CATALOGO["m"] is None:
            _CATALOGO["m"] = ct.CatalogManager(config, motor, datos=DATOS, log_fn=_log_motor)
        return _CATALOGO["m"]


def tarea_plan(t, contenedores, next_part=False):
    reglas = reglas_finales()
    if not any(reglas.values()):
        with contextlib.suppress(OSError):
            os.remove(ruta("plan.json"))  # no dejar a la vista un plan de antes
        raise RuntimeError("No has elegido nada todavía: marca libros con «Quiero» o crea reglas.")
    t.escribir("Enviando tus reglas al servidor...")
    import motor_piezas as mp
    piezas = bool(config().get("piezas", True)) and mp.disponible() and not contenedores
    pedido = {"reglas": reglas, "contenedores": contenedores, "piezas": piezas}
    if next_part:
        pedido["skip"] = _plan_sent()
    plan = None
    try:
        import catalog_torrent as ct
        local = ct.local_response("/api/plan", pedido, datos=DATOS, cfg=config())
        if local is not ct.NO_LOCAL:
            t.escribir("Calculando el plan con el catálogo local firmado...")
            plan = local
    except Exception as exc:  # noqa: BLE001 - si el snapshot local falla, se intenta el servidor HTTP
        t.escribir(f"Catálogo local: {exc}")
    if plan is None:
        tid, antes = remoto("/api/plan", pedido)["trabajo"], ""
        while True:
            r = remoto(f"/api/job/{tid}", timeout=600)
            if r["estado"] == "listo":
                plan = r["resultado"]
                break
            if r["estado"] == "error":
                raise RuntimeError(r.get("error"))
            linea = f"  {r['estado']}: {r['leidos']:,} registros revisados, {r['elegidos']:,} elegidos"
            if linea != antes:
                t.escribir(linea)
                antes = linea
            time.sleep(2)
    plan["reglas"] = reglas
    plan["metodo"] = config().get("metodo_descarga")  # los planes de versiones anteriores no lo llevan (ver qbit_usado)
    guardar_json("plan.json", plan)
    res = plan["resumen"]
    t.datos = {"resumen": res, "torrents": [{k: v for k, v in x.items() if k not in ("claves", "libros")} for x in plan["torrents"][:200]]}
    t.escribir(f"Plan listo: {res['archivos']:,} archivos, {fa.humano(res['bytes'])}, {res['torrents']:,} torrents.")


def tarea_descargar(t, max_torrents, only=None):
    plan = leer_json("plan.json", None)
    if not plan:
        raise RuntimeError("Primero calcula el plan.")
    if plan.get("reglas") != reglas_finales():
        raise RuntimeError("Tus reglas o listas cambiaron desde que calculaste el plan: vuelve a calcularlo.")
    c = config()
    todos = plan["torrents"] if only is None else [x for x in plan["torrents"] if (x.get("btih") or "").lower() in only]
    if max_torrents:  # "start with the first N": the first N of the plan, packages included, wherever they go
        todos = [x for x in todos if x.get("btih")][:max_torrents]
    por_piezas = [x for x in todos if x.get("piezas") and x.get("libros")]
    normales = dict(plan, torrents=[x for x in todos if not x.get("piezas")])
    if por_piezas:
        m = motor()
        n = sum(m.agregar(x) for x in por_piezas)
        t.escribir(f"Motor de piezas: {n} libro(s) de {len(por_piezas)} paquete(s). Bajará solo sus piezas, "
                   f"los dejará en {carpeta_piezas()} y compartirá esas piezas mientras Unburned esté abierto.")
    if not normales["torrents"]:
        t.datos = {"listos": [], "pendientes": []}
        return
    qb, del_motor = _repartir(t, normales["torrents"])
    if del_motor:
        _descargar_con_motor(t, del_motor)
        normales["torrents"] = [x for x in normales["torrents"] if x not in del_motor]
        if not normales["torrents"]:
            return
    t.escribir(f"Conectado a qBittorrent {qb.version}.")
    marcar_qbit_usado()
    listos, pend = fa.descargar_plan(normales, qb, c["carpeta"] or None, c["categoria"] or "unburned",
                                     max_torrents or None, 900, False, t.escribir, t.parar,
                                     conocidas=leer_json("nombres.json", {}),
                                     unchosen=leer_json("unchosen.json", []),
                                     save_unchosen=lambda s: guardar_json("unchosen.json", sorted(s)))
    t.datos = {"listos": listos + (t.datos or {}).get("listos", 0), "pendientes": pend + (t.datos or {}).get("pendientes", 0)}
    if c.get("nombres_legibles", True):
        try:
            renombrar(t.escribir)
        except Exception as e:  # noqa: BLE001 - no tumbar la descarga por esto
            t.escribir(f"No pude poner nombres legibles: {e}")
    t.escribir("qBittorrent bajará solo lo elegido y después lo seguirá compartiendo mientras esté abierto.")


def _repartir(t, torrents):
    """Qué torrents van al motor propio y cuáles a qBittorrent. Cada torrent se queda donde ya estaba: ni se
    mueve ni se baja dos veces. Devuelve (qbit o None, los del motor)."""
    if metodo(True) == "qbittorrent":
        m = _MOTOR["m"]
        ya = [x for x in torrents if m and m.es_suelto(x.get("btih"))]
        return (qbit() if len(ya) < len(torrents) else None), ya
    qb = qbit_para_leer()
    en_qbit = {x["hash"].lower() for x in json.loads(qb.get("/api/v2/torrents/info"))} if qb else set()
    ya = [x for x in torrents if (x.get("btih") or "").lower() in en_qbit]
    if ya:
        t.escribir(f"{len(ya)} torrent(s) ya los tienes en qBittorrent: se quedan ahí.")
    return qb, [x for x in torrents if x not in ya]


def _descargar_con_motor(t, torrents):
    """Archivos sueltos con el motor propio. Espera un rato las listas de archivos para contarte qué encontró;
    lo que falte sigue solo en segundo plano."""
    carpeta = carpeta_motor()
    torrents = [x for x in torrents if x.get("btih") and x.get("magnet")]
    _comprobar_carpeta(carpeta, sum(x.get("bytes") or 0 for x in torrents))
    m = motor()
    esperan = {}
    for x in torrents:
        if t.parar.is_set():
            break
        if x.get("contenedor"):
            m.agregar_completo(x["ruta"], x["btih"], x["magnet"], carpeta)
        else:
            m.agregar_archivos(x["ruta"], x["btih"], x["magnet"], x.get("claves"), x.get("nombres"), carpeta)
        esperan[x["btih"].lower()] = x["ruta"].rsplit("/", 1)[-1]
    t.escribir(f"El motor de Unburned bajará solo lo elegido a {carpeta}.")
    t.escribir(f"Esperando la lista de archivos de {len(esperan):,} torrents (puede tardar unos minutos)...")
    limite, listos = time.time() + 180, 0
    while esperan and time.time() < limite and not t.parar.is_set():
        for h in list(esperan):
            r = m.resuelto(h)
            if r is None:
                continue
            nombre = esperan.pop(h)
            if r[0]:
                listos += 1
                t.escribir(f"  ok {nombre}: {r[0]:,} de {r[1]:,} archivos ({fa.humano(r[2])})")
            else:
                t.escribir(f"  ! {nombre}: el libro no está dentro de este torrent "
                           "(el catálogo de AA se equivoca a veces); no se baja nada de él.")
        if esperan:
            time.sleep(1)
    t.escribir(f"Listos: {listos:,}." + (f" Sin lista de archivos todavía: {len(esperan):,} (el motor los sigue buscando solo)."
                                         if esperan else ""))
    t.datos = {"listos": listos, "pendientes": len(esperan)}
    t.escribir("Se baja en segundo plano y después se sigue compartiendo mientras Unburned esté abierto.")


def _guardados():
    """Bloques que guardas: {"btih:bloque": {"de", "via": "qbit"|"motor", "bytes"}}."""
    g = leer_json("bloques_donados.json", {})
    for k, v in list(g.items()):
        if isinstance(v, list):  # formato de antes: btih -> [bloque, de]
            del g[k]
            g[f"{k}:{v[0]}"] = {"de": v[1], "via": "qbit", "bytes": 0}
    return g


def tarea_donar(t, gb):
    """Dona espacio: el servidor reparte entre todos los donantes los torrents más raros. Si un torrent
    cabe entero, va COMPLETO (a qBittorrent o al motor propio); si no, te toca un bloque de ~1 GB (otro
    donante tiene otro)."""
    import motor_piezas as mp
    c = config()
    cat = (c["categoria"] or "unburned") + DONADOS
    con_qbit = metodo(True) == "qbittorrent"
    qb = qbit_para_leer()
    tengo = [x["hash"] for x in json.loads(qb.get("/api/v2/torrents/info"))] if qb else []
    guardados = _guardados()
    ya = sum(x["size"] for x in json.loads(qb.get(f"/api/v2/torrents/info?category={urllib.parse.quote(cat)}"))) if qb else 0
    m = _MOTOR["m"] if con_qbit else motor()
    if m:  # lo que ya quitaste del motor no cuenta
        guardados = {k: v for k, v in guardados.items() if v.get("via") != "motor" or k.split(":")[0] in m.trabajos}
        for k, v in guardados.items():  # los que añadiste con «Compartir completo» no traían tamaño
            if v.get("via") == "motor" and not v.get("bytes"):
                v["bytes"] = m.tamano(k.split(":")[0])
        tengo += [h for h in list(m.trabajos) if not con_qbit or m.es_suelto(h)]
    ya += sum(v.get("bytes") or 0 for v in guardados.values() if v.get("via") == "motor")
    presupuesto = int(float(gb) * 1024 ** 3) - ya
    if presupuesto <= 0:
        t.escribir(f"Ya donas {fa.humano(ya)}: no cabe nada más en {gb} GB.")
        return
    if not con_qbit:
        donde = os.path.join(carpeta_motor(), "donated")
        libre = min(_comprobar_carpeta(donde), _comprobar_carpeta(pieces_root() or ruta("piezas"))) - 1024 ** 3  # 1 GB de margen
        if presupuesto > libre:
            t.escribir(f"En tu disco solo quedan {fa.humano(max(0, libre))} para prestar: uso eso.")
            presupuesto = libre
            if presupuesto <= 0:
                return
    r = remoto(f"/api/donate?bytes={presupuesto}&tengo={','.join(tengo)}", timeout=60)
    if not r["torrents"]:
        t.escribir("No encontré torrents que quepan en ese espacio.")
        return
    t.escribir(f"Te tocan {len(r['torrents'])} pedazo(s), {fa.humano(r['bytes'])} en total, "
               f"de los torrents con menos seeders:")
    carpeta = os.path.join(c["carpeta"], "donated") if c["carpeta"] else ""
    con_motor = not con_qbit or bool(config().get("piezas", True)) and mp.disponible()
    for x in r["torrents"]:
        if t.parar.is_set():
            break
        nombre = x["ruta"].rsplit("/", 1)[-1]
        k = f"{x['btih'].lower()}:{x.get('bloque', 0)}"
        if x.get("de", 1) > 1:  # un bloque: un tramo de bytes del torrent
            if con_motor:  # el motor de piezas baja justo ese tramo, aunque sea parte de un archivo gigante
                motor().donar_rango(x["ruta"], x["btih"], x["magnet"], x["bloque"], x["inicio"], x.get("fin"))
                via = "motor"
            else:  # sin motor: qBittorrent con los archivos de ese tramo (si no son gigantes)
                qb.agregar(x["magnet"], carpeta, cat)
                pend = leer_json("donaciones_pendientes.json", {})
                pend[x["btih"].lower()] = [x["inicio"], x.get("fin"), x["bytes"]]
                guardar_json("donaciones_pendientes.json", pend)
                via = "qbit"
            t.escribir(f"  {nombre} · bloque {x['bloque'] + 1} de {x['de']} · {fa.humano(x['bytes'])} · {x['seeders']} seeders")
        elif not con_qbit:
            m.agregar_completo(x["ruta"], x["btih"], x["magnet"], donde, donado=True)
            via = "motor"
            t.escribir(f"  {nombre} · completo · {fa.humano(x['bytes'])} · {x['seeders']} seeders")
        else:
            datos = {"urls": x["magnet"], "category": cat}
            if carpeta:
                datos["savepath"] = carpeta
            qb.post("/api/v2/torrents/add", datos)
            via = "qbit"
            t.escribir(f"  {nombre} · completo · {fa.humano(x['bytes'])} · {x['seeders']} seeders")
        guardados[k] = {"de": x.get("de", 1), "via": via, "bytes": x["bytes"]}
    guardar_json("bloques_donados.json", guardados)
    if not con_qbit:
        t.datos = r
        t.escribir(f"Listo. Los baja y comparte el motor de Unburned (los completos, en {donde}) mientras lo tengas "
                   "abierto. Míralo en theunburned.org/map. ¡Gracias!")
        return
    marcar_qbit_usado()
    if leer_json("donaciones_pendientes.json", {}):
        t.escribir("Esperando los metadatos de los bloques para marcar solo sus archivos…")
        for _ in range(36):  # hasta 3 minutos aquí; lo que falte se termina solo después
            if t.parar.is_set() or not _terminar_bloques(qb):
                break
            time.sleep(5)
    t.datos = r
    t.escribir(f"Listo. Los completos van a qBittorrent (categoría «{cat}»); los bloques los baja "
               f"{'el motor de piezas de Unburned' if con_motor else 'qBittorrent'}. Todo se comparte "
               f"mientras lo tengas abierto. Míralo en theunburned.org/map. ¡Gracias!")


def sembrar_completo(magnet, btih):
    """Comparte un torrent ENTERO (todos sus libros). Si ya lo tenías con solo algunos archivos,
    marca el resto; si no, lo añade completo en la categoría de donados."""
    if not magnet.startswith("magnet:?"):
        raise ValueError("magnet inválido")
    btih = (btih or "").lower()
    encontrado = re.search(r"btih:([0-9a-fA-F]{40})", magnet)
    h, m = (encontrado.group(1).lower() if encontrado else btih), _MOTOR["m"]
    c = config()
    qb = None if m and m.es_suelto(h) else qbit() if metodo(True) == "qbittorrent" else qbit_para_leer()
    tengo = {x["hash"].lower(): x for x in json.loads(qb.get("/api/v2/torrents/info"))} if qb else {}
    if btih not in tengo and (not qb or metodo() == "engine"):
        carpeta = os.path.join(carpeta_motor(), "donated")
        _comprobar_carpeta(carpeta)
        nombre = (urllib.parse.parse_qs(magnet.partition("?")[2]).get("dn") or [h])[0]
        nuevo = motor().agregar_completo(nombre, h, magnet, carpeta, donado=True)
        guardados = _guardados()
        guardados.setdefault(f"{h}:0", {"de": 1, "via": "motor", "bytes": 0})
        guardar_json("bloques_donados.json", guardados)
        return {"ok": True, "ya": not nuevo}
    marcar_qbit_usado()
    if btih and btih in tengo:
        archivos = json.loads(qb.get(f"/api/v2/torrents/files?hash={btih}"))
        ids = [str(f.get("index", i)) for i, f in enumerate(archivos) if not f.get("priority")]
        if ids:
            qb.post("/api/v2/torrents/filePrio", {"hash": btih, "id": "|".join(ids), "priority": "1"})
        return {"ok": True, "ya": True, "marcados": len(ids)}
    datos = {"urls": magnet, "category": (c["categoria"] or "unburned") + DONADOS}
    if c["carpeta"]:
        datos["savepath"] = os.path.join(c["carpeta"], "donated")
    qb.post("/api/v2/torrents/add", datos)
    m = re.search(r"btih:([0-9a-fA-F]{40})", magnet)
    if m:
        guardados = _guardados()
        guardados[f"{m.group(1).lower()}:0"] = {"de": 1, "via": "qbit", "bytes": 0}
        guardar_json("bloques_donados.json", guardados)
    return {"ok": True, "ya": False}


def _avisar_bloques(inst):
    """Para el mapa de la web: qué bloques guardas y cuánto llevas. Anónimo (id de instalación);
    tu apodo solo sale si activaste «mostrarme en el tablero de guardianes»."""
    guardados = _guardados()
    if not guardados:
        return
    hay = {}
    if metodo() == "qbittorrent" or any(v.get("via") != "motor" for v in guardados.values()):
        hay = {x["hash"].lower(): x for x in json.loads(qbit().get("/api/v2/torrents/info"))}
    m = _MOTOR.get("m")
    bloques = []
    for k, v in list(guardados.items()):
        h, b = k.split(":")
        if v.get("via") == "motor":
            if not m:
                continue  # el motor aún no arranca: no sé cuánto llevo
            if h not in m.trabajos:
                del guardados[k]  # lo quitaste
                continue
            prog = (m.progreso(h) if v["de"] == 1 else m.progreso_rangos(h)) or 0
        else:
            if h not in hay:
                del guardados[k]  # lo quitaste de qBittorrent
                continue
            prog = float(hay[h].get("progress") or 0)
        bloques.append([h, int(b), v["de"], round(prog, 3)])
    guardar_json("bloques_donados.json", guardados)
    comunidad("/api/c/blocks", {"instalacion": inst, "bloques": bloques})


def _a_rangos(tengo):
    """[True, False, True, True] -> [[0, 0], [2, 3]]"""
    out, ini = [], None
    for i, x in enumerate(list(tengo) + [False]):
        if x and ini is None:
            ini = i
        elif not x and ini is not None:
            out.append([ini, i - 1])
            ini = None
    return out


_MIS_PIEZAS = {"t": 0, "datos": [], "hilo": None, "listo": False}


def mis_piezas_ya():
    """For the page: answer at once with what we know and bring it up to date in the background (with a big,
    busy qBittorrent asking every torrent takes minutes). The second value says if it is still updating."""
    hilo = _MIS_PIEZAS["hilo"]
    if time.time() - _MIS_PIEZAS["t"] >= 10 and not (hilo and hilo.is_alive()):
        hilo = _MIS_PIEZAS["hilo"] = threading.Thread(target=_sin_error, args=(mis_piezas,), daemon=True)
        hilo.start()
        hilo.join(8)  # usually it is quick: then the page gets it fresh
    if not _MIS_PIEZAS["listo"]:
        return _piezas_motor(), True
    return _MIS_PIEZAS["datos"], bool(hilo and hilo.is_alive())


def _piezas_motor():
    out = {}
    m = _MOTOR.get("m")
    if m:
        for h, hd in list(m.handles.items()):
            try:
                if not hd.is_valid() or not hd.status().has_metadata:
                    continue
                ti = hd.torrent_file()
                tengo = m.tengo(hd)
                if any(tengo):
                    out[h] = {"btih": h, "nombre": m.trabajos.get(h, {}).get("ruta", h).rsplit("/", 1)[-1],
                              "total": ti.num_pieces(), "pieza": ti.piece_length(), "rangos": _a_rangos(tengo),
                              "via": "motor", "subido": hd.status().all_time_upload, "ruta": m.trabajos.get(h, {}).get("ruta", "")}
            except Exception:  # noqa: BLE001 - un torrent raro no tumba la lista
                continue
    for x in out.values():
        x["tiene"] = sum(b - a + 1 for a, b in x["rangos"])
        x["bytes"] = x["tiene"] * (x["pieza"] or 0)
    return sorted(out.values(), key=lambda x: -x["bytes"])


def mis_piezas():
    """The pieces you keep of each library torrent: those of the piece engine (single books and donated
    blocks) and those of qBittorrent (your categories). For "What I keep" and the map on the website."""
    if time.time() - _MIS_PIEZAS["t"] < 10:
        return _MIS_PIEZAS["datos"]
    out = {x["btih"]: x for x in _piezas_motor()}
    try:
        qb = qbit_para_leer()
        cat = config()["categoria"] or "unburned"
        for suf in ("", DONADOS, "-donado") if qb else ():
            for t in json.loads(qb.get(f"/api/v2/torrents/info?category={urllib.parse.quote(cat + suf)}")):
                h = t["hash"].lower()
                if h in out or not t.get("total_size"):
                    continue
                with contextlib.suppress(Exception):
                    total, pieza, rangos = qb_pieces(qb, t)
                    if rangos:
                        out[h] = {"btih": h, "nombre": t.get("name") or h, "total": total, "pieza": pieza,
                                  "rangos": rangos, "via": "qbittorrent", "subido": int(t.get("uploaded") or 0), "ruta": ""}
    except Exception:  # noqa: BLE001 - qBittorrent apagado: solo lo del motor
        pass
    save_qb_cache()
    for x in out.values():
        x["tiene"] = sum(b - a + 1 for a, b in x["rangos"])
        x["bytes"] = x["tiene"] * (x["pieza"] or 0)
    datos = sorted(out.values(), key=lambda x: -x["bytes"])
    _MIS_PIEZAS.update(t=time.time(), datos=datos, listo=True)
    return datos


def _avisar_piezas(inst):
    """Manda al mapa de la web qué piezas guardas (anónimo; con tu apodo solo si lo activaste)."""
    datos = mis_piezas()
    comunidad("/api/c/pieces", {"instalacion": inst, "mostrar_apodo": bool(config().get("apodo_en_mapa")),
                                "torrents": [[x["btih"], x["total"], x["rangos"]] for x in datos]})


def _terminar_bloques(qb=None):
    """Bloques donados por qBittorrent (sin motor de piezas) que ya tienen metadatos: marca los archivos
    que caen en su tramo y los arranca. Si esos archivos son gigantes (más del doble del bloque), no lo
    baja: sería mucho más de lo que prestaste. Devuelve cuántos siguen esperando."""
    pend = leer_json("donaciones_pendientes.json", {})
    if not pend:
        return 0
    qb = qb or qbit()
    for h, val in list(pend.items()):
        info = qb.info(h)
        if not info:  # lo quitaste de qBittorrent
            del pend[h]
            continue
        archivos = qb.archivos(h)
        if not archivos:
            continue  # todavía sin metadatos
        ini, fin, tam = val if isinstance(val, list) and len(val) == 3 else (0, None, 0)
        quiero, pos = [], 0
        for i, f in enumerate(archivos):
            a, b = pos, pos + int(f.get("size") or 0)
            pos = b
            if b > ini and (fin is None or a < fin):
                quiero.append((i, b - a))
        if tam and sum(x[1] for x in quiero) > 2 * tam:
            qb.post("/api/v2/torrents/delete", {"hashes": h, "deleteFiles": "true"})  # aún no bajó nada
            guardados = _guardados()
            for k in [k for k in guardados if k.startswith(h + ":")]:
                del guardados[k]
            guardar_json("bloques_donados.json", guardados)
            _log_motor(f"Bloque de {info.get('name')}: sus archivos son gigantes y sin el motor de piezas "
                      f"tendría que bajar mucho más de lo que prestaste. Lo salté.")
        else:
            ids = {i for i, _ in quiero}
            todos = list(range(len(archivos)))
            qb.prioridad(h, [i for i in todos if i not in ids], 0)
            qb.prioridad(h, [i for i in todos if i in ids], 1)
            qb.arrancar(h)
        del pend[h]
    guardar_json("donaciones_pendientes.json", pend)
    return len(pend)


def tarea_inventario(t, carpeta):
    if not os.path.isdir(carpeta):
        raise RuntimeError(f"No existe la carpeta {carpeta}")
    en_disco = {}
    for raiz, _, nombres in os.walk(carpeta):
        for n in nombres:
            k = fa.clave_de(n)
            if k:
                en_disco.setdefault(k, []).append(os.path.join(raiz, n))
    t.escribir(f"{sum(len(v) for v in en_disco.values()):,} archivos reconocibles. Consultando el catálogo...")
    claves = list(en_disco)
    info = {}
    for i in range(0, len(claves), 20000):
        info.update(remoto("/api/identify", {"claves": claves[i:i + 20000]}, timeout=600))
        t.escribir(f"  {min(i + 20000, len(claves)):,} de {len(claves):,}")
    filas, por = [], {}
    for k, ps in en_disco.items():
        d = info.get(k) or {}
        for p in ps:
            tam = os.path.getsize(p)
            tipo = d.get("tipo_nombre") or "(sin metadatos)"
            filas.append([d.get("titulo", ""), d.get("autor", ""), d.get("anio", ""), d.get("idiomas", ""),
                          d.get("extension", ""), tipo, tam, d.get("md5", k), p])
            e = por.setdefault(tipo, [0, 0]); e[0] += 1; e[1] += tam
    destino = ruta("inventario.csv")
    os.makedirs(DATOS, exist_ok=True)
    with open(destino, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["titulo", "autor", "anio", "idiomas", "formato", "tipo", "tamano", "md5", "ruta"])
        w.writerows(filas)
    t.datos = {"csv": destino, "por_tipo": sorted(([k, n, b] for k, (n, b) in por.items()), key=lambda x: -x[2]),
               "total": len(filas)}
    t.escribir(f"Inventario guardado en {destino}")


# ----------------------------------------------------------------------------- portadas

PORTADA_HOSTS = ("libgen.li", "libgen.rs", "libgen.is", "archive.org", "covers.openlibrary.org",
                 "od-cdn.com", "z-lib", "zlibrary", "amazon.com", "media-amazon.com", "googleusercontent.com")


def obtener_portada(url):
    """Baja la portada desde aquí (sin las cabeceras del navegador, que algunos sitios bloquean)
    y la guarda en data/covers. Devuelve (bytes, tipo) o None."""
    import hashlib
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not any(h in (p.hostname or "") for h in PORTADA_HOSTS):
        return None
    carpeta = os.path.join(DATOS, ARCHIVOS["portadas"])
    os.makedirs(carpeta, exist_ok=True)
    ruta = os.path.join(carpeta, hashlib.sha1(url.encode()).hexdigest())
    if os.path.exists(ruta):
        with open(ruta, "rb") as fh:
            datos = fh.read()
    else:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "image/*"})
            with urllib.request.urlopen(req, timeout=12) as r:
                datos = r.read(3_000_000) if (r.headers.get("Content-Type") or "").startswith("image/") else b""
        except (urllib.error.URLError, OSError, ValueError):
            return None  # fallo temporal: no se guarda, se reintenta otro día
        with open(ruta, "wb") as fh:
            fh.write(datos)  # vacío = "no hay portada", para no volver a preguntar
    if not datos:
        return None
    tipo = ("image/png" if datos[:4] == b"\x89PNG" else "image/gif" if datos[:3] == b"GIF"
            else "image/webp" if datos[8:12] == b"WEBP" else "image/jpeg")
    return datos, tipo


_TAPAS = {}


def _tipo_imagen(d):
    return ("image/png" if d[:4] == b"\x89PNG" else "image/gif" if d[:3] == b"GIF"
            else "image/webp" if d[8:12] == b"WEBP" else "image/jpeg" if d[:2] == b"\xff\xd8" else None)


def tapa_de_archivo(ruta):
    """La portada que trae el propio libro (EPUB, CBZ, FB2, MOBI/AZW). No depende de ningún sitio web.
    Devuelve (bytes, tipo) o None."""
    try:
        st = os.stat(ruta)
    except OSError:
        return None
    clave = (ruta, st.st_size, st.st_mtime)
    if clave in _TAPAS:
        return _TAPAS[clave]
    datos = None
    try:
        with open(ruta, "rb") as fh:
            cab = fh.read(4096)
        if cab[:4] == b"PK\x03\x04":
            with zipfile.ZipFile(ruta) as z:
                nombres = z.namelist()
                imgs = [n for n in nombres if n.lower().rsplit(".", 1)[-1] in ("jpg", "jpeg", "png", "gif", "webp")]
                elegida = None
                if "META-INF/container.xml" in nombres:  # EPUB: la que el OPF marca como portada
                    cont = z.read("META-INF/container.xml").decode("utf-8", "replace")
                    opf = re.search(r'full-path="([^"]+)"', cont).group(1)
                    x = z.read(opf)[:300_000].decode("utf-8", "replace")
                    base = opf.rsplit("/", 1)[0] + "/" if "/" in opf else ""
                    items = {m.group(0): m for m in re.finditer(r"<(?:\w+:)?item\b[^>]*>", x)}
                    def attr(tag, k):
                        m = re.search(k + r'\s*=\s*"([^"]*)"', tag)
                        return m.group(1) if m else ""
                    m = re.search(r'<meta[^>]*name="cover"[^>]*content="([^"]+)"', x) or \
                        re.search(r'<meta[^>]*content="([^"]+)"[^>]*name="cover"', x)
                    for tag in items:
                        if (m and attr(tag, "id") == m.group(1)) or "cover-image" in attr(tag, "properties"):
                            href = urllib.parse.unquote(attr(tag, "href"))
                            cand = os.path.normpath(base + href).replace("\\", "/")
                            if cand in nombres and cand in imgs:
                                elegida = cand
                                break
                    if not elegida:
                        con_cover = [n for n in imgs if "cover" in n.lower() or "portada" in n.lower()]
                        elegida = con_cover[0] if con_cover else None
                if not elegida and imgs:  # CBZ (o EPUB sin marca): la primera imagen
                    elegida = sorted(imgs)[0] if "META-INF/container.xml" not in nombres else max(
                        imgs, key=lambda n: z.getinfo(n).file_size)
                if elegida and z.getinfo(elegida).file_size < 5_000_000:
                    datos = z.read(elegida)
        elif b"<FictionBook" in cab or ruta.lower().endswith(".fb2"):
            with open(ruta, "rb") as fh:
                x = fh.read(8_000_000).decode("utf-8", "replace")
            m = re.search(r'<coverpage>.*?href="#([^"]+)"', x, re.S)
            if m:
                b = re.search(r'<binary[^>]*id="' + re.escape(m.group(1)) + r'"[^>]*>(.*?)</binary>', x, re.S)
                if b:
                    import base64
                    datos = base64.b64decode(re.sub(r"\s+", "", b.group(1)))
        elif cab[60:68] == b"BOOKMOBI":  # MOBI / AZW: registro de imagen que indica el EXTH 201
            with open(ruta, "rb") as fh:
                todo = fh.read(40_000_000)
            n = int.from_bytes(todo[76:78], "big")
            offs = [int.from_bytes(todo[78 + 8 * i:82 + 8 * i], "big") for i in range(n)] + [len(todo)]
            r0 = todo[offs[0]:offs[1]]
            mobi = r0[16:]
            primera = int.from_bytes(mobi[92:96], "big")
            exth = mobi[int.from_bytes(mobi[4:8], "big"):]
            portada = None
            if exth[:4] == b"EXTH":
                i = 12
                for _ in range(min(int.from_bytes(exth[8:12], "big"), 300)):
                    tipo, tam = int.from_bytes(exth[i:i + 4], "big"), int.from_bytes(exth[i + 4:i + 8], "big")
                    if tam < 8:
                        break
                    if tipo == 201:
                        portada = int.from_bytes(exth[i + 8:i + tam], "big")
                    i += tam
            if portada is not None and 0 < primera + portada < n:
                k = primera + portada
                datos = todo[offs[k]:offs[k + 1]]
    except Exception:  # noqa: BLE001 - libro raro o a medias: sin portada
        datos = None
    r = (datos, _tipo_imagen(datos)) if datos and _tipo_imagen(datos) else None
    _TAPAS[clave] = r
    return r


def portada_servidor(md5):
    """La portada que guarda el servidor del catálogo (caché central). Se copia en data/covers
    para no volver a pedirla. Devuelve (bytes, tipo) o None."""
    md5 = md5.lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        return None
    carpeta = ruta("portadas")
    ruta_l = os.path.join(carpeta, "md5_" + md5)
    if os.path.exists(ruta_l):
        # cada 2 semanas se vuelve a preguntar: el servidor pudo cambiarla por una mejor
        if os.path.getsize(ruta_l) and time.time() - os.path.getmtime(ruta_l) < 14 * 86400:
            with open(ruta_l, "rb") as fh:
                return fh.read(), "image/jpeg"
        if time.time() - os.path.getmtime(ruta_l) < 7 * 86400:
            return None  # el servidor no la tenía hace poco
    urls = [u.rstrip("/") for u in config()["servidor"].split() if u.strip()]
    if _BUENO["url"] in urls:
        urls.remove(_BUENO["url"]); urls.insert(0, _BUENO["url"])
    cab = {"User-Agent": "Unburned/2"}
    if config().get("servidor_clave"):
        cab["Authorization"] = "Bearer " + config()["servidor_clave"]
    for base in urls[:2]:
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{base}/api/portada/{md5}", headers=cab), timeout=30) as r:
                datos = r.read(2_000_000)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                datos = b""
            else:
                continue
        except (urllib.error.URLError, OSError):
            continue
        os.makedirs(carpeta, exist_ok=True)
        with open(ruta_l, "wb") as fh:
            fh.write(datos)
        return (datos, "image/jpeg") if datos else None
    return None


# ----------------------------------------------------------------------------- nombres legibles

_PROHIBIDO = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_RESERVADO = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def _limpio(t, maximo=150):
    t = _PROHIBIDO.sub(" ", t or "")
    t = re.sub(r"\s+", " ", t).strip(" .")
    if len(t) > maximo:
        t = t[:maximo].rsplit(" ", 1)[0].strip(" .")
    return "" if t.lower() in _RESERVADO else t


def nombre_legible(libro, ext):
    """Nombre original si es legible (tiene palabras); si no, «Autor - Título (año)»."""
    orig = re.split(r"[\\/]", (libro or {}).get("nombre_original") or "")[-1]
    tallo = orig.rsplit(".", 1)[0] if "." in orig else orig
    if re.search(r"[^\W\d_]{3,}.*[\s_\-]+.*[^\W\d_]{2,}", tallo) and not fa.MD5_RE.fullmatch(tallo.lower()):
        base = _limpio(tallo)
    else:
        l = libro or {}
        autor = (l.get("autor") or "").split(";")[0].strip()
        titulo = (l.get("titulo") or "").strip()
        if autor and fa.norm(titulo).startswith(fa.norm(autor)):  # el título ya trae al autor
            autor = ""
        base = _limpio(" - ".join(x for x in (autor, titulo) if x) + (f" ({l['anio']})" if l.get("anio") else ""))
    return f"{base}.{ext}" if base else None


def renombrar_motor(escribir=print):
    """Nombres legibles para los archivos sueltos que bajó el motor propio (los sigue compartiendo)."""
    m = _MOTOR["m"]
    if m is None or not m.hay_sueltos():
        return 0
    with _RENOMBRAR["lock"]:
        xs = m.archivos()
        if not any(x["clave"] and fa.clave_de(os.path.basename(x["ruta"])) == x["clave"] and x["progreso"] >= 1
                   and not x["donado"] for x in xs):
            return 0  # todos tienen ya su nombre
        fichas = {x["id"]: x["libro"] for x in mis_libros()[0] if x["origen"] == "motor"}
        usados, hechos, saltados = {x["ruta"].lower() for x in xs}, 0, 0
        for x in xs:
            if x["donado"] or x["progreso"] < 1:
                continue
            archivo, k = os.path.basename(x["ruta"]), x["clave"]
            libro = fichas.get(_id_ruta(x["ruta"]))
            ext = archivo.rsplit(".", 1)[-1] if "." in archivo else ((libro or {}).get("extension") or "bin")
            nuevo = nombre_legible(libro, ext.lower()) if k and libro and fa.clave_de(archivo) == k else None
            if not nuevo:
                saltados += 1
                continue
            carpeta = os.path.dirname(x["ruta"])
            destino = os.path.join(carpeta, nuevo)
            if destino.lower() in usados or os.path.exists(destino):  # dos libros con el mismo nombre
                nuevo = nuevo.rsplit(".", 1)[0] + f" [{k[-6:]}]." + nuevo.rsplit(".", 1)[1]
                destino = os.path.join(carpeta, nuevo)
            dentro = x["nombre"].rsplit("/", 1)[0] + "/" if "/" in x["nombre"] else ""
            try:
                if not m.renombrar(x["btih"], x["indice"], dentro + nuevo):
                    continue
            except OSError as e:
                escribir(f"  no pude renombrar {archivo}: error {e.errno}")
                continue
            usados.add(destino.lower())
            hechos += 1
        if hechos:
            escribir(f"Nombres legibles: {hechos} renombrados, {saltados} sin cambio.")
        return hechos


def renombrar_todo(escribir=print):
    """El botón «Poner nombres legibles»: lo del motor propio y lo de qBittorrent, según lo que tengas."""
    hechos = renombrar_motor(escribir)
    if metodo() == "qbittorrent" or qbit_para_leer():
        return hechos + renombrar(escribir)
    if not hechos:
        escribir("Nombres legibles: 0 renombrados, 0 sin cambio.")
    return hechos


def renombrar(escribir=print):
    """Pone nombres legibles a los archivos ya elegidos, a través de qBittorrent (sigue compartiendo)."""
    libros = [x for x in mis_libros()[0] if x["origen"] == "qbittorrent"]
    qb = qbit()
    nombres = leer_json("nombres.json", {})
    usados, hechos, saltados, sin_torrent = set(), 0, 0, set()
    for x in libros:
        usados.add(x["nombre_torrent"].lower())
    for x in libros:
        k = x["clave"]
        if not k or not x["libro"] or fa.clave_de(x["archivo"]) != k:
            saltados += 1  # sin datos, o ya tiene nombre legible
            continue
        ext = x["archivo"].rsplit(".", 1)[-1] if "." in x["archivo"] else (x["libro"].get("extension") or "bin")
        nuevo = nombre_legible(x["libro"], ext.lower())
        if not nuevo:
            saltados += 1
            continue
        carpeta = x["nombre_torrent"].rsplit("/", 1)[0] + "/" if "/" in x["nombre_torrent"] else ""
        destino = carpeta + nuevo
        if destino.lower() in usados:  # dos libros con el mismo nombre
            destino = carpeta + nuevo.rsplit(".", 1)[0] + f" [{k[-6:]}]." + nuevo.rsplit(".", 1)[1]
        try:
            qb.post("/api/v2/torrents/renameFile", {"hash": x["hash"], "oldPath": x["nombre_torrent"], "newPath": destino})
            forget_qb_files(x["hash"])
        except urllib.error.HTTPError as e:
            if e.code == 404:  # qBittorrent ya no tiene ese torrent (lo quitaste): nada que renombrar
                sin_torrent.add(x["hash"])
            else:
                escribir(f"  no pude renombrar {x['archivo']}: error {e.code}")
            continue
        nombres[f"{x['hash']}:{x['indice']}"] = k
        usados.add(destino.lower())
        hechos += 1
    guardar_json("nombres.json", nombres)
    escribir(f"Nombres legibles: {hechos} renombrados, {saltados} sin cambio."
             + (f" {len(sin_torrent)} torrent(s) ya no están en qBittorrent: se saltaron." if sin_torrent else ""))
    return hechos


# ----------------------------------------------------------------------------- mis libros

LEIBLES = {"epub", "pdf", "mobi", "azw", "azw3", "djvu", "djv", "fb2", "cbz", "cbr", "cb7", "txt", "rtf",
           "doc", "docx", "odt", "chm", "lit", "htm", "html", "kfx", "pdb", "lrf", "zip", "rar", "7z"}
_MIS = {"rutas": set(), "meta": {}, "sin_ficha": {}, "servidor": None}


def _cargar_fichas():
    """Fichas del catálogo de tus libros, guardadas en disco para no preguntarlas en cada arranque
    (con el catálogo completo, cada ficha son varias lecturas en el disco del servidor)."""
    servidor = config().get("servidor")
    if _MIS["servidor"] == servidor:
        return
    d = leer_json("fichas.json", {})
    if d.get("servidor") == servidor:
        _MIS["meta"], _MIS["sin_ficha"] = d.get("fichas", {}), d.get("sin_ficha", {})
    else:  # otro catálogo: empezar de cero
        _MIS["meta"], _MIS["sin_ficha"] = {}, {}
    _MIS["servidor"] = servidor


def _guardar_fichas():
    guardar_json("fichas.json", {"servidor": _MIS["servidor"], "fichas": _MIS["meta"], "sin_ficha": _MIS["sin_ficha"]})


def _id_ruta(ruta):
    import hashlib
    return hashlib.sha1(ruta.encode("utf-8", "surrogatepass")).hexdigest()[:16]


# ------------------------------------------------------------- qBittorrent answers we can remember
# A big library has hundreds of torrents with tens of thousands of files each, and a busy qBittorrent can take
# seconds per answer. A torrent's file list and pieces only change when its downloaded bytes, its size (what is
# chosen) or its folder change, so we remember them by those and ask again only for the torrents that changed.
_QB_CACHE = {"files": None, "pieces": None, "dirty": False, "lock": threading.RLock()}
_FILE_KEYS = ("index", "name", "size", "progress", "priority", "piece_range")


def _qb_key(t):
    return [int(t.get("completed") or 0), int(t.get("size") or 0), t.get("save_path") or ""]


def _qb_cache(kind):
    with _QB_CACHE["lock"]:
        if _QB_CACHE[kind] is None:
            _QB_CACHE[kind] = leer_json(f"qbit_{kind}.json", {}) if config().get("qbit_url") else {}
        return _QB_CACHE[kind]


def save_qb_cache():
    with _QB_CACHE["lock"]:
        if not _QB_CACHE["dirty"]:
            return
        _QB_CACHE["dirty"] = False
        for kind in ("files", "pieces"):
            if _QB_CACHE[kind] is not None:
                guardar_json(f"qbit_{kind}.json", _QB_CACHE[kind])


def qb_files(qb, t):
    """The files of a qBittorrent torrent that matter to us: the chosen ones and the complete ones."""
    cache, h, key = _qb_cache("files"), t["hash"].lower(), _qb_key(t)
    hit = cache.get(h)
    if hit and hit[0] == key:
        return hit[1]
    fs = [{k: f[k] for k in _FILE_KEYS if k in f} for f in json.loads(qb.get(f"/api/v2/torrents/files?hash={h}"))
          if f.get("priority", 0) > 0 or f.get("progress", 0) >= 1]
    with _QB_CACHE["lock"]:
        cache[h] = [key, fs]
        _QB_CACHE["dirty"] = True
    return fs


def qb_pieces(qb, t):
    """(pieces in the torrent, piece size, ranges of pieces we have) of a qBittorrent torrent. A complete file
    means all its pieces are here, so the ranges come from the file list we already keep: asking qBittorrent
    for the state of every piece takes seconds per torrent when it is busy. The piece size never changes."""
    cache, h = _qb_cache("pieces"), t["hash"].lower()
    size = cache.get(h)
    if not isinstance(size, int):
        size = int(json.loads(qb.get(f"/api/v2/torrents/properties?hash={h}")).get("piece_size") or 0)
        if not size:
            return 0, 0, []
        with _QB_CACHE["lock"]:
            cache[h] = size
            _QB_CACHE["dirty"] = True
    total = -(-int(t.get("total_size") or 0) // size)
    have = sorted(tuple(f["piece_range"]) for f in qb_files(qb, t)
                  if f.get("progress", 0) >= 1 and len(f.get("piece_range") or ()) == 2)
    rangos = []
    for a, b in have:
        if rangos and a <= rangos[-1][1] + 1:
            rangos[-1][1] = max(rangos[-1][1], b)
        else:
            rangos.append([a, b])
    return total, size, rangos


def forget_qb_files(h):
    with _QB_CACHE["lock"]:
        if _qb_cache("files").pop(h.lower(), None) is not None:
            _QB_CACHE["dirty"] = True


def _stat_by_folder():
    """(size, mtime) of many files, or None if missing: each folder is read once. On a network drive
    asking file by file for tens of thousands of books takes minutes."""
    seen = {}
    fold = (lambda x: x.lower()) if os.name == "nt" else (lambda x: x)

    def stat(path):
        folder, name = os.path.split(path)
        entries = seen.get(folder)
        if entries is None:
            entries = {}
            try:
                with os.scandir(folder) as it:
                    for e in it:
                        with contextlib.suppress(OSError):
                            if e.is_file():
                                x = e.stat()
                                entries[fold(e.name)] = (x.st_size, x.st_mtime)
            except OSError:
                pass
            seen[folder] = entries
        return entries.get(fold(name))
    return stat


def _de_qbittorrent(avisos):
    """Archivos elegidos (prioridad > 0) de los torrents de nuestra categoría y de los donados."""
    try:
        c = config()
        qb = qbit_para_leer()
        if qb is None:
            return []
        cat = c["categoria"] or "unburned"
        ts = json.loads(qb.get(f"/api/v2/torrents/info?category={urllib.parse.quote(cat)}"))
        for t in [x for suf in (DONADOS, "-donado") for x in json.loads(qb.get(f"/api/v2/torrents/info?category={urllib.parse.quote(cat + suf)}"))]:
            t["_donado"] = True
            ts.append(t)
    except RuntimeError as e:
        avisos.append(str(e))
        return []
    if ts:
        marcar_qbit_usado()
    libros, nombres = [], leer_json("nombres.json", {})
    extras = set(leer_json("extras_qbit.json", []))
    no_quiero = {k.lower() for k in leer_json("listas.json", {}).get("no_quiero", {})}
    sacar_extras = bool(c.get("extras", True))
    stat = _stat_by_folder()
    for t in ts:
        try:
            fs = qb_files(qb, t)
        except Exception:  # noqa: BLE001 - one torrent that does not answer does not empty the list
            continue
        if sacar_extras and not t.get("_donado"):
            # Libros que NO elegiste pero que ya están completos porque venían en las mismas piezas:
            # qBittorrent los guarda escondidos en su archivo .parts. Al marcarlos los saca a disco
            # sin bajar ni un byte más. Van como «Extras».
            nuevos = [f for f in fs if f.get("priority", 0) == 0 and f.get("progress", 0) >= 1
                      and (fa.clave_de(f["name"]) or "").lower() not in no_quiero]
            if nuevos:
                with contextlib.suppress(Exception):
                    qb.prioridad(t["hash"], [f["index"] for f in nuevos], 1)
                    for f in nuevos:
                        f["priority"] = 1
                        extras.add(f"{t['hash']}:{f['index']}")
                    guardar_json("extras_qbit.json", sorted(extras))
        for f in fs:
            if f.get("priority", 0) <= 0:
                continue
            ruta = os.path.normpath(os.path.join(t["save_path"], f["name"]))
            st = stat(ruta)
            libros.append({"_st": st, "clave": nombres.get(f"{t['hash']}:{f.get('index')}") or fa.clave_de(f["name"]),
                           "archivo": os.path.basename(f["name"]), "ruta": ruta,
                           "origen": "donado" if t.get("_donado") else "qbittorrent",
                           "hash": t["hash"], "indice": f.get("index"), "nombre_torrent": f["name"],
                           "tamano": f["size"], "progreso": f["progress"], "existe": st is not None,
                           "torrent": t["name"], "estado": t["state"], "subido": t.get("uploaded", 0),
                           "extra": f"{t['hash']}:{f.get('index')}" in extras})
    save_qb_cache()
    return libros


def _de_carpetas(ya, avisos, maximo=200_000):
    """Libros sueltos en las carpetas que el usuario añadió (su biblioteca de siempre)."""
    libros = []
    for carpeta in leer_json("carpetas.json", []):
        if not os.path.isdir(carpeta):
            avisos.append(f"No encuentro la carpeta {carpeta}")
            continue
        pendientes = [os.path.normpath(carpeta)]
        while pendientes:
            try:
                entradas = list(os.scandir(pendientes.pop()))
            except OSError:
                continue
            for e in entradas:
                n = e.name
                try:
                    if e.is_dir(follow_symlinks=False):
                        pendientes.append(e.path)
                        continue
                    if n.rsplit(".", 1)[-1].lower() not in LEIBLES or n.startswith(".") or e.path in ya:
                        continue
                    st = e.stat()  # en Windows ya viene con la lista: no cuesta otra lectura
                except OSError:
                    continue
                ya.add(e.path)
                libros.append({"clave": fa.clave_de(n), "archivo": n, "ruta": e.path, "origen": "carpeta",
                               "carpeta": carpeta, "tamano": st.st_size, "progreso": 1, "existe": True,
                               "_st": (st.st_size, st.st_mtime)})
                if len(libros) >= maximo:
                    avisos.append(f"Hay más de {maximo:,} archivos en tus carpetas; muestro los primeros.")
                    return libros
    return libros


def _de_motor():
    """Libros que bajó el motor propio: de dentro de paquetes, sueltos y de torrents completos."""
    m = _MOTOR["m"]
    if m is None:
        return []
    out = []
    for lb in m.libros_listos():
        r = lb["ruta_local"]
        out.append({"clave": lb["md5"], "archivo": os.path.basename(r), "ruta": os.path.normpath(r),
                    "origen": "piezas", "extra": bool(lb.get("regalo")), "tamano": lb.get("tam") or 0,
                    "progreso": 1, "existe": os.path.exists(r)})
    for a in m.archivos():
        out.append({"clave": a["clave"], "archivo": os.path.basename(a["ruta"]), "ruta": a["ruta"],
                    "origen": "donado" if a["donado"] else "motor", "hash": a["btih"], "indice": a["indice"],
                    "nombre_torrent": a["nombre"], "tamano": a["tam"], "progreso": a["progreso"],
                    "existe": os.path.exists(a["ruta"]), "torrent": a["torrent"],
                    "estado": "uploading" if a["progreso"] >= 1 else "downloading", "subido": a["subido"], "extra": a["extra"]})
    return out


# ----------------------------------------------------------------------------- metadatos del propio archivo

_META_ARCHIVO = {"datos": None, "cambios": 0, "t": 0}


def _limpio_meta(t):
    t = re.sub(r"\s+", " ", html.unescape(str(t or ""))).strip(" \x00")
    return t[:300]


def _clave_archivo(ruta, st=None):
    """ruta|tamaño|fecha: si el archivo cambia, cambia la clave. None si no está."""
    if st is None:
        try:
            x = os.stat(ruta)
        except OSError:
            return None
        st = (x.st_size, x.st_mtime)
    return f"{ruta}|{st[0]}|{int(st[1])}"


def meta_archivo(ruta, st=None, solo_cache=False):
    """Título y autor leídos DEL ARCHIVO (EPUB, MOBI/AZW/PRC, FB2, PDF), para libros que el catálogo no
    conoce. Solo lee cabeceras: rápido y sin ejecutar nada. Devuelve {} si no se puede.
    Con solo_cache=True no abre nada: None si todavía no se ha leído."""
    if _META_ARCHIVO["datos"] is None:
        _META_ARCHIVO["datos"] = leer_json("metas_archivo.json", {})
    clave = _clave_archivo(ruta, st)
    if clave is None:
        return {}
    if clave in _META_ARCHIVO["datos"]:
        return _META_ARCHIVO["datos"][clave]
    if solo_cache:
        return None
    titulo = autor = ""
    try:
        with open(ruta, "rb") as fh:
            cab = fh.read(4096)
        if cab[:4] == b"PK\x03\x04":  # EPUB
            with zipfile.ZipFile(ruta) as z:
                cont = z.read("META-INF/container.xml").decode("utf-8", "replace")
                opf = re.search(r'full-path="([^"]+)"', cont).group(1)
                x = z.read(opf)[:200_000].decode("utf-8", "replace")
                m = re.search(r"<dc:title[^>]*>(.*?)</dc:title>", x, re.S | re.I)
                titulo = m.group(1) if m else ""
                autor = "; ".join(re.findall(r"<dc:creator[^>]*>(.*?)</dc:creator>", x, re.S | re.I)[:3])
        elif cab[60:68] in (b"BOOKMOBI", b"TEXtREAd"):  # MOBI / AZW / PRC
            with open(ruta, "rb") as fh:
                datos = fh.read(400_000)
            titulo = datos[:32].split(b"\x00")[0].decode("latin-1").replace("_", " ")
            r0 = int.from_bytes(datos[78:82], "big")
            mobi = datos[r0 + 16:]
            if mobi[:4] == b"MOBI":
                cod = "utf-8" if int.from_bytes(mobi[12:16], "big") == 65001 else "cp1252"
                off, largo = int.from_bytes(mobi[68:72], "big"), int.from_bytes(mobi[72:76], "big")
                if 0 < largo < 2000:
                    titulo = datos[r0 + off:r0 + off + largo].decode(cod, "replace")
                hl = int.from_bytes(mobi[4:8], "big")
                exth = mobi[hl:]
                if exth[:4] == b"EXTH":
                    n, i, autores = int.from_bytes(exth[8:12], "big"), 12, []
                    for _ in range(min(n, 200)):
                        tipo, tam = int.from_bytes(exth[i:i + 4], "big"), int.from_bytes(exth[i + 4:i + 8], "big")
                        if tam < 8:
                            break
                        v = exth[i + 8:i + tam].decode(cod, "replace")
                        if tipo == 100:
                            autores.append(v)
                        elif tipo == 503:
                            titulo = v
                        i += tam
                    autor = "; ".join(autores[:3])
        elif b"<FictionBook" in cab or ruta.lower().endswith(".fb2"):
            with open(ruta, "rb") as fh:
                x = fh.read(200_000).decode("utf-8", "replace")
            m = re.search(r"<book-title>(.*?)</book-title>", x, re.S)
            titulo = m.group(1) if m else ""
            a = re.search(r"<author>(.*?)</author>", x, re.S)
            if a:
                autor = " ".join(re.findall(r"<(?:first|middle|last)-name>(.*?)</", a.group(1)))
        elif cab[:5] == b"%PDF-":
            with open(ruta, "rb") as fh:
                x = fh.read(1_000_000)
                if len(x) == 1_000_000:
                    fh.seek(max(0, os.path.getsize(ruta) - 1_000_000))
                    x += fh.read()
            def pdfstr(k):
                m = re.search(rb"/" + k + rb"\s*\((.*?)(?<!\\)\)", x, re.S)
                if not m:
                    return ""
                b = m.group(1)
                if b[:2] == b"\xfe\xff":
                    return b[2:].decode("utf-16-be", "replace")
                return b.decode("latin-1").replace("\\(", "(").replace("\\)", ")")
            titulo, autor = pdfstr(b"Title"), pdfstr(b"Author")
    except Exception:  # noqa: BLE001 - archivo raro o a medias: sin metadatos
        pass
    titulo, autor = _limpio_meta(re.sub(r"<[^>]+>", "", titulo)), _limpio_meta(re.sub(r"<[^>]+>", "", autor))
    if re.fullmatch(r"(?i)(untitled|unknown|sin t[ií]tulo|microsoft word.*|[0-9a-f]{32})?", titulo):
        titulo = ""
    r = {"titulo": titulo, "autor": autor, "del_archivo": True} if titulo else {}
    _META_ARCHIVO["datos"][clave] = r
    _META_ARCHIVO["cambios"] += 1
    _guardar_cada(_META_ARCHIVO, "metas_archivo.json")
    return r


def _guardar_cada(cache, archivo, segundos=30):
    """Guarda una caché que va creciendo, pero no en cada cambio (con miles de libros sería lentísimo)."""
    if cache["cambios"] and time.time() - cache["t"] > segundos:
        guardar_json(archivo, cache["datos"])
        cache["cambios"], cache["t"] = 0, time.time()


_MD5S = {"datos": None, "cambios": 0, "t": 0}


def md5_de_archivo(ruta, st=None, solo_cache=False):
    """md5 del contenido (con caché en data/md5s.json por ruta+tamaño+fecha).
    Con solo_cache=True no lee el archivo: "" si falta calcularlo."""
    import hashlib
    if _MD5S["datos"] is None:
        _MD5S["datos"] = leer_json("md5s.json", {})
    clave = _clave_archivo(ruta, st)
    if clave is None:
        return None
    if clave in _MD5S["datos"]:
        return _MD5S["datos"][clave]
    if int(clave.rsplit("|", 2)[1]) > 2 * 1024 ** 3:
        return None
    if solo_cache:
        return ""
    h = hashlib.md5()
    try:
        with open(ruta, "rb") as fh:
            for bloque in iter(lambda: fh.read(1 << 20), b""):
                h.update(bloque)
    except OSError:
        return None
    _MD5S["datos"][clave] = h.hexdigest()
    _MD5S["cambios"] += 1
    _guardar_cada(_MD5S, "md5s.json")
    return h.hexdigest()


_TODO = threading.Lock()  # la revisión completa, de una en una


def mis_libros():
    """Todo lo que tienes: lo de qBittorrent, lo del motor de piezas y lo de tus carpetas."""
    with _TODO:
        return _mis_libros()[:2]


def _mis_libros(rapido=False):
    """(libros, avisos, pendientes). Con rapido=True no lee archivos ni pregunta al catálogo: usa lo que ya
    sabe y cuenta lo que falta por revisar, para enseñar la lista enseguida aunque sean miles."""
    avisos, pend = [], 0
    libros = _de_qbittorrent(avisos)
    libros += _de_motor()
    libros += _de_carpetas({x["ruta"] for x in libros}, avisos)
    # Archivos que no traen el md5 en el nombre (aacid de los paquetes, nombres legibles, tus carpetas):
    # se calcula del contenido, que es justo el md5 del catálogo. Se guarda para no repetirlo.
    if not rapido:
        _LISTA.update(hechos=0, total=len(libros))
    for i, x in enumerate(libros):
        if not rapido:
            _LISTA["hechos"] = i
        if not re.fullmatch(r"[0-9a-f]{32}", x["clave"] or "") and x.get("existe", True) and x.get("progreso", 1) >= 1:
            x["md5_calc"] = md5_de_archivo(x["ruta"], x.get("_st"), rapido)
            pend += x["md5_calc"] == ""
    _cargar_fichas()
    ahora = time.time()
    faltan = list({k for x in libros for k in (x["clave"], x.get("md5_calc"))
                   if k and k not in _MIS["meta"] and ahora - _MIS["sin_ficha"].get(k, 0) > 7 * 86400})
    if rapido:
        pend, faltan = pend + len(faltan), []
    for i in range(0, len(faltan), 2000):
        trozo = faltan[i:i + 2000]
        try:
            r = remoto("/api/identify", {"claves": trozo})
        except RuntimeError:
            avisos.append("Sin conexión con el catálogo: algunos libros salen sin título.")
            break
        _MIS["meta"].update(r)
        for k in trozo:  # el catálogo no lo tiene: no volver a preguntar en una semana
            if k not in r:
                _MIS["sin_ficha"][k] = ahora
        _guardar_fichas()  # por trozos: si se cierra a medias, lo ya preguntado no se repite
    quiero = set(leer_json("listas.json", {}).get("quiero", {}))
    for x in libros:
        x["libro"] = _MIS["meta"].get(x["clave"]) or _MIS["meta"].get(x.get("md5_calc") or "")
        if not (x["libro"] or {}).get("titulo") and x.get("existe", True) and x.get("progreso", 1) >= 1:
            m = meta_archivo(x["ruta"], x.get("_st"), rapido)  # el catálogo no lo conoce: lo que diga el archivo
            pend += m is None
            if m:
                x["libro"] = dict(x["libro"] or {}, **m)
                md5 = x["clave"] if re.fullmatch(r"[0-9a-fA-F]{32}", x["clave"] or "") else x.get("md5_calc")
                if md5:
                    x["libro"].setdefault("md5", md5.lower())
                x["libro"].setdefault("extension", x["archivo"].rsplit(".", 1)[-1].lower() if "." in x["archivo"] else "")
        md5 = ((x["libro"] or {}).get("md5") or x.get("md5_calc") or x["clave"] or "").lower()
        # por qué lo tienes: lo marcaste, lo trajo una regla, venía en las piezas, lo donas o es de tus carpetas
        x["motivo"] = ("carpeta" if x["origen"] == "carpeta" else "donado" if x["origen"] == "donado"
                       else "extra" if x.get("extra") else "quiero" if md5 in quiero else "reglas")
        x["id"] = _id_ruta(x["ruta"])
        x["formato"] = (x["archivo"].rsplit(".", 1)[-1].lower() if "." in x["archivo"] else
                        ((x["libro"] or {}).get("extension") or "").lower())
        if not x["formato"] and x.get("existe", True) and x.get("progreso", 1) >= 1:
            if rapido and x["ruta"] not in _FORMATOS:
                pend += 1
            else:
                x["formato"] = _formato_por_contenido(x["ruta"])  # archivos sin extensión (aacid, md5...)
        x.pop("_st", None)
    if not rapido or not pend:
        # Verificados: archivos completos cuyo contenido coincide con un registro del catálogo
        # (su md5 calculado está en el catálogo, o qBittorrent / el motor ya comprobaron sus piezas).
        _MIS["verificados"] = {m for x in libros if x.get("existe", True) and x.get("progreso", 1) >= 1 and x["origen"] != "carpeta"
                               for m in [(x.get("md5_calc") or x["clave"] or "").lower()] if m in _MIS["meta"]} | \
                              {x["md5_calc"].lower() for x in libros if x.get("md5_calc") and x["md5_calc"] in _MIS["meta"]}
        # libros verificados que traen su propia portada dentro: se puede compartir con el catálogo
        _MIS["con_tapa"] = {m: x["ruta"] for x in libros if x.get("existe", True) and x.get("progreso", 1) >= 1
                            and x["formato"] in ("epub", "cbz", "fb2", "mobi", "azw", "azw3", "prc")
                            for m in [((x["libro"] or {}).get("md5") or x.get("md5_calc") or x["clave"] or "").lower()]
                            if m in _MIS["verificados"]}
    if not rapido:
        _guardar_cada(_MD5S, "md5s.json", 0)
        _guardar_cada(_META_ARCHIVO, "metas_archivo.json", 0)
    _MIS["rutas"] = {x["ruta"] for x in libros}
    _MIS["por_id"] = {x["id"]: x["ruta"] for x in libros}
    libros.sort(key=lambda x: ((x["libro"] or {}).get("titulo") or x["archivo"]).lower())
    return libros, avisos, pend


# La lista ya armada: «Mis libros» abre al momento con esto y se pone al día por detrás.
_LISTA = {"json": None, "firma": None, "v": 0, "t": 0, "hilo": None, "hechos": 0, "total": 0}
_LISTA_LOCK = threading.Lock()


def _publicar_lista(libros, avisos):
    firma = hash(tuple([(x["id"], round(x["progreso"], 2), x["existe"], x["motivo"], (x["libro"] or {}).get("titulo"))
                        for x in libros] + avisos))
    with _LISTA_LOCK:
        _LISTA["json"] = json.dumps({"libros": libros, "avisos": avisos}, ensure_ascii=False)[1:-1]
        if firma != _LISTA["firma"]:
            _LISTA["firma"], _LISTA["v"] = firma, _LISTA["v"] + 1


def _refrescar_lista():
    try:
        _publicar_lista(*mis_libros())
    finally:
        _LISTA["t"] = time.time()


def estado_lista():
    h = _LISTA["hilo"]
    return {"revisando": bool(h and h.is_alive()), "hechos": _LISTA["hechos"], "total": _LISTA["total"], "v": _LISTA["v"]}


def lista_libros(fresca=False):
    """El JSON de «Mis libros». Contesta con la última lista y la revisa por detrás; la primera vez (o con
    fresca=True) arma una rápida sin abrir archivos."""
    pend = 1
    if fresca or _LISTA["json"] is None:
        libros, avisos, pend = _mis_libros(rapido=True)
        _publicar_lista(libros, avisos)
        if not pend:
            _LISTA["t"] = time.time()
    with _LISTA_LOCK:
        h = _LISTA["hilo"]
        if not (h and h.is_alive()) and pend and (fresca or time.time() - _LISTA["t"] > 5):
            _LISTA["hilo"] = threading.Thread(target=_refrescar_lista, daemon=True)
            _LISTA["hilo"].start()
        cuerpo, estado = _LISTA["json"], estado_lista()  # juntos: la versión es la de ESTA lista
    return ("{" + cuerpo + ", " + json.dumps(dict(estado, carpetas=leer_json("carpetas.json", [])),
                                             ensure_ascii=False)[1:]).encode("utf-8")


# ----------------------------------------------------------------------------- lector

MIME = {"html": "text/html", "htm": "text/html", "xhtml": "application/xhtml+xml", "xml": "application/xml",
        "css": "text/css", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
        "webp": "image/webp", "svg": "image/svg+xml", "ttf": "font/ttf", "otf": "font/otf", "woff": "font/woff",
        "woff2": "font/woff2", "pdf": "application/pdf", "txt": "text/plain; charset=utf-8", "ncx": "application/xml"}
IMAGENES = ("jpg", "jpeg", "png", "gif", "webp")
# Lo que viene dentro de un libro no puede ejecutar nada en esta página.
CSP_LIBRO = "default-src 'self' data:; script-src 'none'; object-src 'none'; style-src 'self' 'unsafe-inline' data:; img-src 'self' data:; font-src 'self' data:"


def ruta_de_id(i):
    if i not in _MIS.get("por_id", {}):
        _mis_libros(rapido=True)
    ruta = _MIS.get("por_id", {}).get(i)
    if not ruta or not os.path.exists(ruta):
        raise RuntimeError("Ese libro no está (¿sigue bajando o lo moviste?).")
    return ruta


_FORMATOS = {}


def _formato_por_contenido(ruta):
    if ruta in _FORMATOS:
        return _FORMATOS[ruta]
    f = ""
    try:
        with open(ruta, "rb") as fh:
            cab = fh.read(4096)
        if cab[60:68] == b"BOOKMOBI":
            f = "mobi"
        elif cab[:4] == b"AT&T" and b"DJVM" in cab[:16] or cab[:8] == b"AT&TFORM":
            f = "djvu"
        elif cab[:4] == b"ITOL":
            f = "lit"
        elif cab[:4] == b"Rar!":
            f = "cbr"
        elif cab[:5] == b"{\\rtf":
            f = "rtf"
        elif cab[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
            f = "doc"
        else:
            t = tipo_real(ruta)
            f = {"imagen": "jpg", "otro": ""}.get(t, t)
            if f == "" and cab[:2] == b"PK":
                f = "zip"
    except OSError:
        pass
    _FORMATOS[ruta] = f
    return f


def tipo_real(ruta):
    """Formato del archivo por su extensión o, si no tiene (los de libgen se llaman por md5), por su contenido."""
    import zipfile
    base = os.path.basename(ruta)
    ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
    if ext in ("jpg", "jpeg", "png", "gif", "webp"):
        return "imagen"
    if ext in ("htm", "html", "xhtml"):
        return "html"
    if ext in ("pdf", "txt", "epub", "cbz", "fb2"):
        return ext
    try:
        with open(ruta, "rb") as fh:
            cab = fh.read(512)
    except OSError:
        return "otro"
    if cab.startswith(b"%PDF"):
        return "pdf"
    if cab[:3] == b"\xff\xd8\xff" or cab.startswith(b"\x89PNG") or cab[:4] in (b"GIF8",) or cab[8:12] == b"WEBP":
        return "imagen"
    if cab.startswith(b"PK"):
        if b"mimetypeapplication/epub+zip" in cab:
            return "epub"
        try:
            with zipfile.ZipFile(ruta) as z:
                ns = z.namelist()
            if "META-INF/container.xml" in ns:
                return "epub"
            if ns and sum(n.rsplit(".", 1)[-1].lower() in IMAGENES for n in ns) >= len(ns) * 0.6:
                return "cbz"
        except (zipfile.BadZipFile, OSError):
            pass
        return "otro"
    if b"<FictionBook" in cab:
        return "fb2"
    if cab.lstrip()[:15].lower().startswith((b"<!doctype html", b"<html")):
        return "html"
    return "otro"


def fb2_a_html(datos):
    """FB2 (XML) a un HTML sencillo para leerlo."""
    import html as H
    import xml.etree.ElementTree as ET
    raiz = ET.fromstring(datos)
    partes = []

    def texto(e):
        return H.escape("".join(e.itertext()).strip())
    for e in raiz.iter():
        tag = e.tag.rsplit("}", 1)[-1]
        if tag == "title":
            partes.append(f"<h2>{texto(e)}</h2>")
        elif tag == "p" and e is not None:
            partes.append(f"<p>{texto(e)}</p>")
        elif tag == "empty-line":
            partes.append("<br>")
    return ("<!doctype html><meta charset=utf-8><style>body{max-width:46em;margin:auto;padding:1.2em;"
            "line-height:1.6;font-family:Georgia,serif}</style>" + "".join(partes)).encode("utf-8")


def info_lector(i):
    """Qué tipo de lector usar y, para EPUB/CBZ, la lista de capítulos o páginas."""
    import zipfile
    import xml.etree.ElementTree as ET
    import posixpath
    ruta = ruta_de_id(i)
    ext = tipo_real(ruta)
    if ext in ("pdf", "txt", "imagen", "html", "fb2"):
        return {"tipo": ext}
    if ext == "epub":
        with zipfile.ZipFile(ruta) as z:
            cont = ET.fromstring(z.read("META-INF/container.xml"))
            opf = next(e.get("full-path") for e in cont.iter() if e.tag.endswith("rootfile"))
            raiz = ET.fromstring(z.read(opf))
            base = posixpath.dirname(opf)
            manif = {e.get("id"): e.get("href") for e in raiz.iter() if e.tag.endswith("}item") or e.tag == "item"}
            caps = []
            for e in raiz.iter():
                if e.tag.endswith("itemref") and e.get("idref") in manif:
                    caps.append(posixpath.normpath(posixpath.join(base, urllib.parse.unquote(manif[e.get("idref")]))))
        return {"tipo": "epub", "capitulos": caps}
    if ext == "cbz":
        with zipfile.ZipFile(ruta) as z:
            pags = sorted((n for n in z.namelist() if n.rsplit(".", 1)[-1].lower() in IMAGENES), key=lambda n: [
                int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", n)])
        return {"tipo": "cbz", "paginas": pags}
    return {"tipo": "otro"}


def parte_de_libro(i, interno, tam_letra=100, oscuro=False):
    """Un archivo de dentro de un EPUB/CBZ. A los HTML se les añade estilo (tamaño de letra, modo oscuro)."""
    import zipfile
    ruta = ruta_de_id(i)
    with zipfile.ZipFile(ruta) as z:
        try:
            datos = z.read(interno)
        except KeyError:
            return None, None
    ext = interno.rsplit(".", 1)[-1].lower()
    tipo = MIME.get(ext, "application/octet-stream")
    if ext in ("html", "htm", "xhtml"):
        estilo = (f"<style>html{{font-size:{int(tam_letra)}% !important}}body{{max-width:46em;margin:0 auto !important;"
                  "padding:1.2em 1.4em !important;line-height:1.6 !important;font-family:Georgia,'Times New Roman',serif}"
                  "img,svg{max-width:100% !important;height:auto !important}"
                  + ("html,body{background:#15171c !important;color:#dcdcdc !important}a{color:#8ab4f8 !important}"
                     "*{background-color:transparent !important;color:inherit !important}" if oscuro else "") + "</style>")
        texto = datos.decode("utf-8", "replace")
        m = re.search(r"</head\s*>", texto, re.I)
        texto = texto[:m.start()] + estilo + texto[m.start():] if m else estilo + texto
        datos = texto.encode("utf-8")
        tipo += "; charset=utf-8"
    return datos, tipo


def abrir_archivo(ruta, carpeta):
    """Abre un libro descargado (o su carpeta). Solo rutas que salieron de mis_libros(), y solo formatos de lectura."""
    ruta = os.path.normpath(ruta)
    if ruta not in _MIS["rutas"]:
        _mis_libros(rapido=True)
        if ruta not in _MIS["rutas"]:
            raise RuntimeError("Ese archivo no es de tus libros.")
    if not os.path.exists(ruta):
        raise RuntimeError("El archivo todavía no está en disco (¿sigue bajando?).")
    if not carpeta and ruta.rsplit(".", 1)[-1].lower() not in LEIBLES:
        raise RuntimeError("Por seguridad solo abro formatos de libro; usa «Mostrar en carpeta».")
    import subprocess
    if sys.platform.startswith("win"):
        if carpeta:
            subprocess.Popen(["explorer", "/select,", ruta])
        else:
            os.startfile(ruta)  # noqa: S606 - el usuario lo pidió con el botón
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", ruta] if carpeta else ["open", ruta])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(ruta) if carpeta else ruta])


# ----------------------------------------------------------------------------- HTTP local

class Local(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def responder(self, obj, codigo=200, tipo="application/json; charset=utf-8"):
        datos = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(datos)))
        self.send_header("Cache-Control", "private, max-age=600" if tipo.startswith("image/") else "no-store")
        self.end_headers()
        self.wfile.write(datos)

    def autorizado(self):
        """Login básico del navegador, solo si se configuró usuario y clave."""
        if not ACCESO["clave"]:
            # Without a password we only answer on this computer, and only when called by one of its names: a website
            # can point its own domain to 127.0.0.1 and use the app as if it were part of that site.
            h = (self.headers.get("Host") or "").strip().lower()
            h = h[1:].split("]")[0] if h.startswith("[") else h.rsplit(":", 1)[0]
            if h in ("127.0.0.1", "localhost", "::1") or h in os.environ.get("UNBURNED_ALLOWED_HOSTS", "").lower().split():
                return True
            self.close_connection = True
            self.responder({"error": "open the app at http://127.0.0.1"}, 403)
            return False
        import base64
        import hmac
        h = self.headers.get("Authorization") or ""
        if h.startswith("Basic "):
            try:
                u, _, c = base64.b64decode(h[6:]).decode("utf-8").partition(":")
            except ValueError:
                u = c = ""
            if hmac.compare_digest(u.encode(), ACCESO["usuario"].encode()) and hmac.compare_digest(c.encode(), ACCESO["clave"].encode()):
                return True
        time.sleep(1)  # frena a quien prueba contraseñas
        cuerpo = "Hace falta usuario y contraseña.".encode("utf-8")
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="The Unburned", charset="UTF-8"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)
        return False

    def do_GET(self):
        self.path = ruta_interna(self.path)
        if not self.autorizado():
            return
        u = urllib.parse.urlparse(self.path)
        try:
            if u.path in ("/", "/index.html"):
                with open(os.path.join(AQUI, "ui.html"), "rb") as fh:
                    return self.responder(fh.read(), tipo="text/html; charset=utf-8")
            if u.path == "/api/info":
                try:
                    info = remoto("/api/info", timeout=15)
                    info["servidor_ok"] = True
                except RuntimeError as e:
                    info = {"nombre": "The Unburned", "servidor_ok": False, "servidor_error": str(e)}
                info["local"] = True
                return self.responder(info)
            if u.path.startswith("/api/portada_md5/"):
                md5_p = u.path.split("/")[3]
                r = portada_servidor(md5_p)
                if not r and md5_p.lower() in (_MIS.get("con_tapa") or {}):
                    threading.Thread(target=lambda: _sin_error(subir_tapa, md5_p), daemon=True).start()
                if not r:
                    return self.responder({"error": "sin portada"}, 404)
                return self.responder(r[0], tipo=r[1])
            if u.path == "/api/portada_md5":
                r = obtener_portada((urllib.parse.parse_qs(u.query).get("u") or [""])[0])
                if not r:
                    return self.responder({"error": "sin portada"}, 404)
                self.send_response(200)
                self.send_header("Content-Type", r[1])
                self.send_header("Content-Length", str(len(r[0])))
                self.send_header("Cache-Control", "max-age=2592000")
                self.end_headers()
                return self.wfile.write(r[0])
            if u.path == "/api/comunidad/yo":
                if not _token_comunidad():
                    return self.responder({"sin_cuenta": True})
                return self.responder(dict(comunidad("/api/c/me"), token=_token_comunidad()))
            if u.path.startswith("/api/c/"):
                return self.responder(comunidad(u.path + ("?" + u.query if u.query else "")))
            if u.path == "/api/buscar" or u.path.startswith("/api/libro/"):
                return self.responder(remoto(u.path + ("?" + u.query if u.query else "")))
            if u.path == "/api/listas":
                return self.responder(leer_json("listas.json", {"quiero": {}, "no_quiero": {}}))
            if u.path == "/api/reglas":
                return self.responder(leer_json("reglas.json", {"incluir": [], "excluir": [], "siempre": []}))
            if u.path == "/api/config":
                c = config()
                for k in ("qbit_clave", "servidor_clave"):
                    c[k] = "•••" if c.get(k) else ""
                return self.responder(c)
            if u.path == "/api/update":
                return self.responder(check_update(bool(urllib.parse.parse_qs(u.query).get("now"))))
            if u.path == "/api/tarea":
                return self.responder(TAREA.estado())
            if u.path == "/api/catalogo/estado":
                return self.responder(catalogo_manager().status())
            if u.path == "/api/catalogo/comprobar":
                m = catalogo_manager()
                if m.busy:
                    return self.responder({"ok": False, "checking": True, "error": "ya comprobando"})
                threading.Thread(target=_sin_error, args=(m.refresh, True), daemon=True).start()
                return self.responder({"ok": True, "checking": True})
            if u.path == "/api/plan":
                plan = leer_json("plan.json", None)
                if not plan:
                    return self.responder({})
                viejo = plan.get("reglas") != reglas_finales()  # cambiaste reglas o listas después de calcularlo
                return self.responder({"resumen": plan.get("resumen"), "creado": plan.get("creado"), "desactualizado": viejo,
                                       "auto": {k: v for k, v in plan_auto().items() if k != "current"},
                                       "torrents": [{k: v for k, v in x.items() if k not in ("claves", "libros")}
                                                    for x in plan["torrents"][:200]]})
            if u.path == "/api/piezas":
                import motor_piezas as mp
                m = _MOTOR["m"]
                e = m.estado() if m else {"torrents": [], "subido_total": 0}
                e.update(disponible=mp.disponible(), encendido=m is not None, log=_MOTOR["log"][-50:],
                         carpeta=carpeta_piezas())
                return self.responder(e)
            if u.path == "/api/adoptar":
                return self.responder(remoto(u.path + ("?" + u.query if u.query else ""), timeout=30))
            if u.path == "/api/mis_libros":
                q = urllib.parse.parse_qs(u.query)
                if q.get("status"):
                    return self.responder(estado_lista())
                return self.responder(lista_libros(bool(q.get("fresh"))), tipo="application/json; charset=utf-8")
            if u.path.startswith("/api/tapa_md5/"):  # la portada que trae tu copia de ese libro, si la tienes
                ruta_t = (_MIS.get("con_tapa") or {}).get(u.path.split("/")[3].lower())
                r = tapa_de_archivo(ruta_t) if ruta_t else None
                if not r:
                    return self.responder({"error": "sin portada"}, 404)
                return self.responder(r[0], tipo=r[1])
            if u.path.startswith("/api/tapa_local/"):
                r = tapa_de_archivo(ruta_de_id(u.path.split("/")[3]))
                if not r:
                    return self.responder({"error": "sin portada"}, 404)
                return self.responder(r[0], tipo=r[1])
            if u.path.startswith("/api/lector/"):
                return self.responder(info_lector(u.path.split("/")[3]))
            if u.path.startswith("/save/"):  # the book file as a download, for your own reader or from another device
                ruta = ruta_de_id(u.path.split("/")[2])
                nombre = os.path.basename(ruta)
                ascii_ = re.sub(r'[^A-Za-z0-9 ._()-]', "_", nombre) or "book"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(os.path.getsize(ruta)))
                self.send_header("Content-Disposition", f"attachment; filename=\"{ascii_}\"; "
                                                        f"filename*=UTF-8''{urllib.parse.quote(nombre)}")
                self.end_headers()
                with open(ruta, "rb") as fh:
                    shutil.copyfileobj(fh, self.wfile, 1024 * 1024)
                return
            if u.path.startswith("/archivo/"):
                ruta = ruta_de_id(u.path.split("/")[2])
                ext = tipo_real(ruta)
                if ext not in ("pdf", "txt", "imagen", "html", "fb2"):
                    return self.responder({"error": "formato no soportado"}, 415)
                with open(ruta, "rb") as fh:
                    datos = fh.read()
                if ext == "fb2":
                    datos, tipo = fb2_a_html(datos), "text/html; charset=utf-8"
                elif ext == "imagen":
                    tipo = {b"\x89P": "image/png", b"GI": "image/gif", b"RI": "image/webp"}.get(datos[:2], "image/jpeg")
                elif ext == "html":
                    tipo = "text/html; charset=utf-8"
                else:
                    tipo = MIME[ext]
                self.send_response(200)
                self.send_header("Content-Type", tipo)
                self.send_header("Content-Length", str(len(datos)))
                self.send_header("Content-Disposition", "inline")
                if ext != "pdf":
                    self.send_header("Content-Security-Policy", CSP_LIBRO)
                self.end_headers()
                return self.wfile.write(datos)
            if u.path.startswith("/libro/"):
                _, _, i, interno = u.path.split("/", 3)
                q = urllib.parse.parse_qs(u.query)
                datos, tipo = parte_de_libro(i, urllib.parse.unquote(interno),
                                             float((q.get("t") or ["100"])[0]), (q.get("o") or ["0"])[0] == "1")
                if datos is None:
                    return self.responder({"error": "no está en el libro"}, 404)
                self.send_response(200)
                self.send_header("Content-Type", tipo)
                self.send_header("Content-Length", str(len(datos)))
                self.send_header("Content-Security-Policy", CSP_LIBRO)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return self.wfile.write(datos)
            if u.path == "/api/mis_piezas":
                datos, updating = mis_piezas_ya()
                return self.responder({"torrents": datos, "updating": updating})
            if u.path == "/api/background":
                puede = _puede_fondo()
                return self.responder({"available": puede, "hidden": PROCESO["fondo"], "autostart": puede and arranca_solo()})
            if u.path == "/api/metodo":  # con qué se baja ahora mismo; nunca falla aunque no haya qBittorrent
                import motor_piezas as mp
                activo = metodo()
                if activo == "qbittorrent" or qbit_usado():
                    hay_qbit()
                q = {k: _HAY_QBIT[k] for k in ("ok", "version", "error")} if _HAY_QBIT["ok"] is not None else None
                return self.responder({"elegido": config().get("metodo_descarga") or "auto", "activo": activo,
                                       "motor": mp.disponible(), "qbit_usado": qbit_usado(), "qbit": q,
                                       "carpeta": carpeta_motor()})
            if u.path == "/api/qbit/estado":
                c = config()
                qb = qbit()
                cat, ts = c["categoria"] or "unburned", []
                for suf in ("", DONADOS, "-donado"):  # los que compartes completos van en su propia categoría
                    for x in json.loads(qb.get(f"/api/v2/torrents/info?category={urllib.parse.quote(cat + suf)}")):
                        ts.append(dict(x, donado=bool(suf)))
                tr = json.loads(qb.get("/api/v2/transfer/info"))
                return self.responder({"version": qb.version, "transfer": tr, "torrents": [
                    dict({k: x.get(k) for k in ("name", "hash", "progress", "dlspeed", "upspeed", "ratio", "state", "size",
                                                "total_size", "donado", "downloaded", "uploaded", "num_seeds", "num_leechs")},
                         real=_bytes_reales(qb, x)) for x in ts]})
            self.responder({"error": "ruta desconocida"}, 404)
        except Exception as e:  # noqa: BLE001
            self.responder({"error": str(e)}, 502 if isinstance(e, RuntimeError) else 500)

    def do_POST(self):
        self.path = ruta_interna(self.path)
        if not self.autorizado():
            return
        if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            return self.responder({"error": "petición de otra página"}, 403)  # otra web abierta no puede manejar tu programa
        u = urllib.parse.urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            b = json.loads(self.rfile.read(n) or b"{}")
            if u.path == "/api/human":
                token = str(b.get("token") or "").strip()
                if not token or len(token) > 2048:
                    raise ValueError("token required")
                return self.responder(remoto("/api/human", {"token": token}, timeout=30))
            if u.path == "/api/comunidad/registro":
                return self.responder(comunidad_registrar(str(b.get("apodo") or "")))
            if u.path == "/api/comunidad/token":
                return self.responder(comunidad_usar_token(b.get("token")))
            if u.path == "/api/comunidad/salir":
                guardar_json("comunidad.json", {})
                return self.responder({"ok": True})
            if u.path.startswith("/api/c/") and u.path != "/api/c/registro":
                return self.responder(comunidad(u.path, b))
            if u.path == "/api/listas":
                listas = leer_json("listas.json", {"quiero": {}, "no_quiero": {}})
                md5, lista = b["md5"].lower(), b.get("lista")
                for k in ("quiero", "no_quiero"):
                    listas.setdefault(k, {}).pop(md5, None)
                if b.get("accion") != "quitar" and lista in ("quiero", "no_quiero"):
                    listas[lista][md5] = b.get("desc", "")
                guardar_json("listas.json", listas)
                return self.responder(listas)
            if u.path == "/api/reglas":
                reglas = {k: b.get(k) or [] for k in ("incluir", "excluir", "siempre")}
                fa.Reglas(reglas, permitir_archivos=False)  # valida
                guardar_json("reglas.json", reglas)
                return self.responder(reglas)
            if u.path == "/api/background":  # {"autostart": true/false} | {"action": "hide" | "quit"}
                if not _puede_fondo():
                    raise RuntimeError("Solo en Windows y abierto en tu propia computadora.")
                if "autostart" in b:
                    arranca_solo(bool(b["autostart"]))
                if b.get("action") == "hide" and not PROCESO["fondo"]:
                    abrir_en_fondo()
                    terminar()
                elif b.get("action") == "quit":
                    terminar()
                return self.responder({"ok": True, "autostart": arranca_solo()})
            if u.path == "/api/update":
                return self.responder(install_update())
            if u.path == "/api/config":
                c = config()
                if b.get("metodo_descarga", "auto") not in METODOS:
                    raise ValueError("download_method: auto, engine, qbittorrent")
                _HAY_QBIT["ok"] = None  # pudo cambiar la dirección o la clave
                _MIS_PIEZAS["t"] = 0
                for k in CONFIG_DEF:
                    if k in b and not (k in ("qbit_clave", "servidor_clave") and b[k] == "•••"):
                        c[k] = b[k]
                if (c.get("catalogo_fuente") or "nostr") not in ("nostr", "http"):
                    raise ValueError("catalog_source: nostr or http")
                if not isinstance(c.get("catalogo_pubs"), list):
                    raise ValueError("catalog_publishers must be a list")
                if not isinstance(c.get("catalogo_relays"), list):
                    raise ValueError("catalog_relays must be a list")
                c["catalogo_relays"] = [str(x).strip() for x in c["catalogo_relays"] if str(x).strip()]
                raw_shards = c.get("catalogo_shards")
                if isinstance(raw_shards, str):
                    raw_shards = [x for x in raw_shards.replace("\n", ",").replace(" ", ",").split(",") if x.strip()]
                if raw_shards is None:
                    raw_shards = []
                if not isinstance(raw_shards, list):
                    raise ValueError("catalog_shards must be a list")
                c["catalogo_shards"] = [str(x).strip() for x in raw_shards if str(x).strip()]
                guardar_json("config.json", c)
                try:
                    mgr = catalogo_manager()
                    mgr.reconcile_trust()
                    if (c.get("catalogo_fuente") or "nostr") != "http" and c.get("catalogo_pubs"):
                        threading.Thread(target=_sin_error, args=(mgr.refresh, True), daemon=True).start()
                except Exception:  # noqa: BLE001
                    pass
                inst = (leer_json("instalacion.json", {}) or {}).get("id")
                if "apodo_en_mapa" in b and inst and c.get("estadisticas_anonimas", False):
                    threading.Thread(target=_sin_error, args=(_avisar_piezas, inst), daemon=True).start()
                return self.responder({"ok": True})
            if u.path == "/api/carpetas":
                cs = leer_json("carpetas.json", [])
                c = os.path.normpath(str(b.get("carpeta") or "").strip().strip('"'))
                if b.get("accion") == "quitar":
                    cs = [x for x in cs if x != c]
                else:
                    if not os.path.isdir(c):
                        raise RuntimeError(f"No existe la carpeta {c}")
                    if c not in cs:
                        cs.append(c)
                guardar_json("carpetas.json", cs)
                return self.responder({"carpetas": cs})
            if u.path == "/api/renombrar":
                TAREA.empezar("Nombres legibles", lambda t: renombrar_todo(t.escribir))
                return self.responder({"ok": True})
            if u.path == "/api/abrir":
                abrir_archivo(str(b.get("ruta") or ""), bool(b.get("carpeta")))
                return self.responder({"ok": True})
            if u.path == "/api/piezas/quitar":
                carpeta = motor().quitar(str(b.get("btih") or "").lower())
                _MIS_PIEZAS["t"] = 0
                if carpeta and os.path.isdir(carpeta):  # los libros se quedan: que sigan en «Mis libros»
                    cs = leer_json("carpetas.json", [])
                    if os.path.normpath(carpeta) not in [os.path.normpath(x) for x in cs]:
                        guardar_json("carpetas.json", cs + [os.path.normpath(carpeta)])
                return self.responder({"ok": True, "carpeta": carpeta})
            if u.path == "/api/qbit/probar":
                return self.responder({"version": qbit().version})
            if u.path == "/api/plan/auto":
                plan_auto(on=bool(b.get("on")), state="downloading" if b.get("on") else "stopped", moved=time.time())
                return self.responder({"ok": True})
            if u.path in ("/api/catalogo/comprobar", "/api/catalog/check", "/api/catalog/refresh"):
                m = catalogo_manager()
                if m.busy:
                    return self.responder({"ok": False, "checking": True, "error": "ya comprobando"})
                threading.Thread(target=_sin_error, args=(m.refresh, True), daemon=True).start()
                return self.responder({"ok": True, "checking": True})
            if u.path == "/api/plan":
                TAREA.empezar("Calcular plan", lambda t: tarea_plan(t, bool(b.get("contenedores"))))
                return self.responder({"ok": True})
            if u.path == "/api/descargar":
                nombre = "Enviar a qBittorrent" if metodo(True) == "qbittorrent" else "Descargar libros"
                n = int(b.get("max_torrents") or 0)

                def enviar(t):
                    plan = leer_json("plan.json", {})
                    part = (plan.get("resumen") or {}).get("part")
                    if not part or n:  # it all fits in one go, or only the first N were asked for
                        return tarea_descargar(t, n)
                    if not plan_auto().get("on"):
                        prev = (plan["resumen"].get("previous_parts") or {}).get("books") or 0
                        plan_auto(on=True, state="downloading", books=prev, total=part["total_books"] + prev, note="",
                                  packages=bool(plan["resumen"].get("paquetes_incluidos", {}).get("torrents")))
                    seguir_plan(t)
                TAREA.empezar(nombre, enviar)
                return self.responder({"ok": True, "tarea": nombre})
            if u.path == "/api/donar":
                TAREA.empezar("Donar espacio", lambda t: tarea_donar(t, float(b.get("gb") or 0)))
                return self.responder({"ok": True})
            if u.path == "/api/qbit/quitar":  # sin borrar archivos: deleteFiles=false, siempre
                h = (b.get("hash") or "").lower()
                if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", h):
                    raise ValueError("hash inválido")
                qb = qbit()
                info = (json.loads(qb.get(f"/api/v2/torrents/info?hashes={h}")) or [{}])[0]
                qb.post("/api/v2/torrents/delete", {"hashes": h, "deleteFiles": "false"})
                # para que sus libros sigan en «Mis libros»: su carpeta pasa a «tus carpetas»
                carpeta = os.path.normpath(info.get("content_path") or "")
                guardada = False
                if carpeta and os.path.isdir(carpeta):
                    cs = leer_json("carpetas.json", [])
                    if carpeta not in [os.path.normpath(x) for x in cs]:
                        guardar_json("carpetas.json", cs + [carpeta])
                    guardada = True
                return self.responder({"ok": True, "carpeta": carpeta if guardada else None})
            if u.path == "/api/sembrar":
                return self.responder(sembrar_completo(b.get("magnet") or "", b.get("btih") or ""))
            if u.path == "/api/inventario":
                TAREA.empezar("Inventario", lambda t: tarea_inventario(t, b.get("carpeta", "")))
                return self.responder({"ok": True})
            if u.path == "/api/tarea/parar":
                TAREA.parar.set()
                return self.responder({"ok": True})
            self.responder({"error": "ruta desconocida"}, 404)
        except Exception as e:  # noqa: BLE001
            self.responder({"error": str(e)}, 400 if isinstance(e, (ValueError, KeyError)) else 500)


# ---------------------------------------------------------------- segundo plano y arranque con Windows
CLAVE_ARRANQUE = os.environ.get("UNBURNED_RUN_KEY") or r"Software\Microsoft\Windows\CurrentVersion\Run"
PROCESO = {"srv": None, "puerto": 8765, "fondo": False, "local": False}


def _orden_fondo():
    """Cómo se abre este mismo programa sin ventana ni navegador."""
    yo = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(__file__)]
    return yo + ["--background"] + (["--port", str(PROCESO["puerto"])] if PROCESO["puerto"] != 8765 else [])


def _puede_fondo():
    return sys.platform == "win32" and PROCESO["local"]


def arranca_solo(poner=None):
    """¿Se abre al iniciar sesión en Windows? Con poner=True/False lo cambia (solo para tu usuario, sin permisos)."""
    import subprocess
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, CLAVE_ARRANQUE, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
        if poner:
            winreg.SetValueEx(k, "TheUnburned", 0, winreg.REG_SZ, subprocess.list2cmdline(_orden_fondo()))
        elif poner is False:
            with contextlib.suppress(FileNotFoundError):
                winreg.DeleteValue(k, "TheUnburned")
        try:
            return bool(winreg.QueryValueEx(k, "TheUnburned")[0])
        except FileNotFoundError:
            return False


def abrir_en_fondo():
    """Otra copia del programa, sin ventana. Si este ya está abierto, la otra espera a que cierre."""
    import subprocess
    # PYINSTALLER_RESET_ENVIRONMENT: que la copia del .exe use su propia carpeta temporal y no la de este
    subprocess.Popen(_orden_fondo() + ["--detached"], cwd=CASA, env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=subprocess.CREATE_NO_WINDOW)


def terminar():
    threading.Timer(0.5, PROCESO["srv"].shutdown).start()  # da tiempo a responder a la página


# ------------------------------------------------------------------------------------------- updates
REPO = (os.environ.get("UNBURNED_REPO") or "https://git.theunburned.org/theunburned/unburned").rstrip("/")
_UPDATE = {"t": 0, "data": None, "lock": threading.Lock(), "installing": False}


def _version_key(v):
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(v or "").strip())
    return tuple(map(int, m.groups())) if m else None


def _get(url, limit, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "Unburned/" + VERSION})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError("the update is bigger than expected")
    return data


def _can_install():
    """Only Unburned.exe, opened on your own computer, can replace itself. Elsewhere we just say where to get it."""
    return bool(getattr(sys, "frozen", False)) and sys.platform == "win32" and PROCESO["local"]


def check_update(force=False):
    """Is there a newer release? Asked to our own repository, at most every 12 hours."""
    if not force and not config().get("check_updates", True):
        return {"current": VERSION, "off": True}
    with _UPDATE["lock"]:
        if force or not _UPDATE["data"] or time.time() - _UPDATE["t"] > 12 * 3600:
            host, _, path = REPO.partition("://")[2].partition("/")
            api = f"{REPO.partition('://')[0]}://{host}/api/v1/repos/{path}/releases/latest"
            _UPDATE["data"] = json.loads(_get(api, 2 * 1024 ** 2))
            _UPDATE["t"] = time.time()
        rel = _UPDATE["data"]
    latest = _version_key(rel.get("tag_name"))
    newer = bool(latest and latest > _version_key(VERSION))
    return {"current": VERSION, "latest": ".".join(map(str, latest)) if latest else None, "newer": newer,
            "can_install": newer and _can_install(), "page": REPO + "/releases/latest"}


def install_update():
    """Download the new Unburned.exe, compare it with its published SHA-256, put it in place of this one and
    open it. The old one is kept until the new one starts; your data folder is not touched."""
    import hashlib
    import subprocess
    if not _can_install():
        raise RuntimeError("Only Unburned.exe can update itself. Get the new version from " + REPO + "/releases/latest")
    with _UPDATE["lock"]:
        if _UPDATE["installing"]:
            raise RuntimeError("It is already updating.")
        _UPDATE["installing"] = True
    exe = sys.executable
    new, old = exe + ".new", exe + ".old"
    try:
        info = check_update(force=True)
        if not info["newer"]:
            raise RuntimeError("You already have the latest version.")
        base = f"{REPO}/releases/download/{_UPDATE['data']['tag_name']}/Unburned.exe"
        expected = _get(base + ".sha256", 4096).decode("ascii", "replace").split()[:1]
        data = _get(base, 200 * 1024 ** 2, 120)
        if not expected or hashlib.sha256(data).hexdigest() != expected[0].lower() or data[:2] != b"MZ":
            raise RuntimeError("The download does not match its published SHA-256. Nothing was changed.")
        with open(new, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        with contextlib.suppress(FileNotFoundError):
            os.remove(old)
        os.rename(exe, old)  # Windows lets a running program be renamed, not overwritten
        try:
            os.rename(new, exe)
            # PYINSTALLER_RESET_ENVIRONMENT: the new copy must unpack itself, not reuse this one's files
            env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
            if PROCESO["fondo"]:
                subprocess.Popen(_orden_fondo() + ["--detached"], cwd=CASA, env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                subprocess.Popen([exe, "--port", str(PROCESO["puerto"]), "--no-browser", "--updated"], cwd=CASA, env=env,
                                 creationflags=subprocess.CREATE_NEW_CONSOLE)
        except OSError:
            if os.path.exists(exe):
                os.replace(exe, new)
            os.rename(old, exe)
            raise
    except BaseException:
        _UPDATE["installing"] = False
        with contextlib.suppress(OSError):
            os.remove(new)
        raise
    terminar()
    return {"ok": True, "version": info["latest"]}


def _remove_old_exe():
    """After an update: the previous .exe, once it has closed."""
    old = sys.executable + ".old"
    for _ in range(30):
        if not getattr(sys, "frozen", False) or not os.path.exists(old):
            return
        with contextlib.suppress(OSError):
            os.remove(old)
        time.sleep(2)


def _ya_abierto(puerto):
    """¿Hay ya una copia atendiendo? En Windows dos programas pueden abrir el mismo puerto sin que dé error."""
    with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", puerto), 1):
        return True
    return False


def iniciar(puerto=8765, abrir=True, host="127.0.0.1", fondo=False, updated=False):
    fa.salida_utf8()
    os.makedirs(DATOS, exist_ok=True)
    if host not in ("127.0.0.1", "localhost", "::1") and not ACCESO["clave"]:
        sys.exit("Para abrir Unburned a otras máquinas pon usuario y contraseña (--usuario/--clave o "
                 "UNBURNED_USUARIO/UNBURNED_CLAVE): cualquiera podría manejar tu qBittorrent.")
    url = f"http://127.0.0.1:{puerto}/"
    limite = time.time() + (90 if updated else 40 if fondo else 0)
    while True:
        try:
            if _ya_abierto(puerto):
                raise OSError("ya abierto")
            srv = ThreadingHTTPServer((host, puerto), Local)
            break
        except OSError:
            if time.time() < limite:  # la copia con ventana todavía está cerrando
                time.sleep(0.5)
                continue
            # Ya está abierto (doble clic otra vez): solo abrimos el navegador.
            print(f"Unburned ya estaba abierto en {url}")
            if abrir:
                webbrowser.open(url)
            return
    srv.daemon_threads = True
    PROCESO.update(srv=srv, puerto=puerto, fondo=fondo, local=host in ("127.0.0.1", "localhost", "::1"))
    if os.path.exists(os.path.join(ruta("piezas"), "piezas.json")):
        # había libros por piezas: seguir bajándolos y compartiéndolos
        try:
            motor()
        except Exception as e:  # noqa: BLE001
            print(f"Motor de piezas: {e}")
    try:
        threading.Thread(target=catalogo_manager().loop, daemon=True).start()
    except Exception as e:  # noqa: BLE001
        print(f"Catálogo: {e}")
    threading.Thread(target=_sin_error, args=(metodo,), daemon=True).start()  # ya sabido cuando abra la página
    threading.Thread(target=_remove_old_exe, daemon=True).start()
    print(f"Abierto en {url}  (cierra esta ventana para salir)")
    if abrir:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    with contextlib.suppress(KeyboardInterrupt):
        srv.serve_forever()
    if _MOTOR["m"]:
        _MOTOR["m"].cerrar()


def main():
    ap = argparse.ArgumentParser(description="The Unburned (proyecto independiente): elige y baja solo lo que quieres de los torrents públicos de libros")
    ap.add_argument("--port", "--puerto", dest="puerto", type=int, default=8765)
    ap.add_argument("--no-browser", "--no-abrir", dest="no_abrir", action="store_true")
    ap.add_argument("--background", "--fondo", dest="fondo", action="store_true", help="Windows: sin ventana ni navegador")
    ap.add_argument("--detached", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--updated", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--host", default=os.environ.get("UNBURNED_HOST", "127.0.0.1"),
                    help="0.0.0.0 para usarlo desde otras máquinas (pide usuario y clave)")
    ap.add_argument("--user", "--usuario", dest="usuario", default=None)
    ap.add_argument("--password", "--clave", dest="clave", default=None)
    a = ap.parse_args()
    if a.clave is not None:
        ACCESO["usuario"], ACCESO["clave"] = a.usuario or "unburned", a.clave
    if a.fondo and not a.detached and sys.platform == "win32":
        PROCESO["puerto"] = a.puerto
        return abrir_en_fondo()
    migrar_datos()
    threading.Thread(target=_latidos, daemon=True).start()
    threading.Thread(target=_follow_plan, daemon=True).start()
    threading.Timer(4, lambda: _sin_error(lista_libros)).start()  # «Mis libros» lista antes de que entres
    iniciar(a.puerto, not (a.no_abrir or a.fondo), a.host, a.detached, a.updated)


def _del_motor():
    """Lo que compartes con el motor propio: [(btih, libros, bytes)]. Con qBittorrent como método no se suman
    los paquetes ni los bloques: se sigue contando como siempre."""
    m = _MOTOR["m"]
    return m.totales(solo_sueltos=metodo() == "qbittorrent") if m else []


def _cuanto_comparto():
    c, qb, mio = config(), qbit_para_leer(), _del_motor()
    if qb is None:
        return {"books": sum(x[1] for x in mio), "bytes": sum(x[2] for x in mio), "torrents": len(mio)}
    cat = c["categoria"] or "unburned"
    ts = json.loads(qb.get(f"/api/v2/torrents/info?category={urllib.parse.quote(cat)}"))
    for suf in (DONADOS, "-donado"):  # "-donado": versiones anteriores a 1.2.3
        ts += json.loads(qb.get(f"/api/v2/torrents/info?category={urllib.parse.quote(cat + suf)}"))
    libros = 0
    for t in ts:
        with contextlib.suppress(Exception):
            libros += sum(1 for f in qb_files(qb, t) if f.get("priority", 0) > 0 and f.get("progress", 0) >= 1)
    save_qb_cache()
    return {"books": libros + sum(x[1] for x in mio), "torrents": len(ts) + len(mio),
            "bytes": sum(int(t.get("completed") or 0) for t in ts) + sum(x[2] for x in mio)}


def _mandar_verificados(inst):
    """Anónimo (id de instalación, no tu apodo): «estos archivos están íntegros». Solo los nuevos."""
    nuevos = sorted(set(_MIS.get("verificados") or ()) - set(leer_json("verificados_enviados.json", [])))
    for i in range(0, len(nuevos), 2000):
        remoto("/api/c/verify", {"instalacion": inst, "md5s": nuevos[i:i + 2000]}, timeout=30)
        guardar_json("verificados_enviados.json", sorted(set(leer_json("verificados_enviados.json", [])) | set(nuevos[i:i + 2000])))


def _sin_error(f, *a):
    try:
        return f(*a)
    except Exception:  # noqa: BLE001 (en segundo plano: que nunca tumbe nada)
        return None


_REALES = {}


def _bytes_reales(qb, t):
    """Lo que de verdad baja ese torrent: piezas completas de los archivos elegidos (qBittorrent
    sí sabe el tamaño de pieza y dónde cae cada archivo). Se calcula una vez por torrent y selección."""
    clave = (t.get("hash"), t.get("size"))
    if clave in _REALES:
        return _REALES[clave]
    try:
        pieza = json.loads(qb.get(f"/api/v2/torrents/properties?hash={t['hash']}")).get("piece_size") or 0
        archivos = qb_files(qb, t)
    except Exception:  # noqa: BLE001
        return None
    if not pieza or not archivos:
        return None  # todavía sin metadatos
    piezas = set()
    for f in archivos:
        if f.get("priority") and f.get("piece_range"):
            a, b = f["piece_range"]
            piezas.update(range(a, b + 1))
    _REALES[clave] = len(piezas) * pieza
    return _REALES[clave]


def subir_tapa(md5):
    """Si el catálogo no tiene portada de un libro que tienes, le manda la que trae el propio archivo.
    Solo la imagen y el md5, sin ningún dato tuyo. Solo si encendiste share_stats."""
    import base64
    md5 = (md5 or "").lower()
    ruta_l = (_MIS.get("con_tapa") or {}).get(md5)
    if not ruta_l or not config().get("estadisticas_anonimas", False):
        return None
    r = tapa_de_archivo(ruta_l)
    if not r or len(r[0]) > 6_000_000:
        return None
    res = remoto("/api/cover-upload", {"md5": md5, "imagen": base64.b64encode(r[0]).decode()}, timeout=60).get("resultado")
    cache = os.path.join(ruta("portadas"), "md5_" + md5)
    if res == "guardada" and os.path.exists(cache) and not os.path.getsize(cache):
        os.remove(cache)  # la próxima vez se pide otra vez al servidor, que ya la tiene
    return res


def _mandar_portadas():
    """Poco a poco (40 por vuelta): portadas que el catálogo no tiene, sacadas de tus libros."""
    hechas = set(leer_json("portadas_enviadas.json", []))
    pendientes = [m for m in (_MIS.get("con_tapa") or {}) if m not in hechas][:40]
    for m in pendientes:
        if portada_servidor(m) is None:  # el servidor no la tiene (y ya la buscó en internet)
            try:
                subir_tapa(m)
            except RuntimeError:
                break
        hechas.add(m)
    if pendientes:
        guardar_json("portadas_enviadas.json", sorted(hechas))


def _latido_guardian():
    """Solo si tienes apodo y activaste «mostrarme en el ranking»: qué torrents compartes (infohash y bytes)."""
    if not _token_comunidad() or not comunidad("/api/c/me").get("ranking"):
        return
    c, qb = config(), qbit_para_leer()
    cat = c["categoria"] or "unburned"
    ts = [{"hash": h, "completed": n} for h, _, n in _del_motor()]
    for suf in ("", DONADOS, "-donado") if qb else ():  # "-donado": versiones anteriores a 1.2.3
        ts += json.loads(qb.get(f"/api/v2/torrents/info?category={urllib.parse.quote(cat + suf)}"))
    libros = len(_MIS.get("verificados") or ())
    comunidad("/api/c/guardian", {"torrents": [[t["hash"], int(t.get("completed") or 0)] for t in ts], "books": libros})


def _latidos():
    """Latido anónimo para que el proyecto sepa cuánta gente comparte y cuánto. Solo si lo encendiste (share_stats)."""
    import secrets
    time.sleep(120)
    while True:
        try:
            if config().get("estadisticas_anonimas", False):
                inst = leer_json("instalacion.json", {}) or {}
                if not inst.get("id"):
                    inst = {"id": secrets.token_hex(16)}
                    guardar_json("instalacion.json", inst)
                # cada aviso por su lado: si uno falla, los demás igual se mandan
                _sin_error(lambda: remoto("/api/heartbeat", dict(_cuanto_comparto(), id=inst["id"], version=VERSION), timeout=30))
                _mandar_verificados(inst["id"])
                _mandar_portadas()
                _sin_error(_avisar_bloques, inst["id"])
                _sin_error(_avisar_piezas, inst["id"])
            _sin_error(_terminar_bloques)
            if config().get("nombres_legibles", True):
                _sin_error(renombrar_motor, _log_motor)  # los que se quedaron sin nombre por no haber conexión
        except Exception:  # noqa: BLE001  sin qBittorrent o sin red: se intenta en el próximo
            pass
        with contextlib.suppress(Exception):
            _latido_guardian()
        time.sleep(1800)


if __name__ == "__main__":
    main()
