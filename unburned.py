#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
unburned.py - The program each user runs. Opens the interface in the browser.

  python unburned.py            (opens http://127.0.0.1:8765)

- Searches and views records on the catalog server (doesn't download the index).
- Saves your lists ("want" / "don't want") and rules in the data/ folder.
- Calculates the plan on the server and downloads and shares it with its built-in engine,
  downloading only the chosen files and continuing to share them (seeding).
"""
import argparse
import base64
import contextlib
import hmac
import html
import csv
import gzip
import json
import ssl
import socket
import os
import re
import secrets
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
import unburned_core as fa  # noqa: E402
import nostr_discovery as nd  # noqa: E402
import nostr_community as cn  # noqa: E402

# Packaged as an .exe (PyInstaller): data sits next to the executable, not in the temporary folder.
CASA = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else AQUI
DATOS = os.environ.get("UNBURNED_DATA") or os.environ.get("UNBURNED_DATOS") or os.path.join(CASA, "data")
_DATOS_VIEJA = os.path.join(CASA, "mis_datos")  # versions up to 1.1: renamed automatically to data/
# Optional login (required if opened to other machines). Set with --user/--password or
# the UNBURNED_USER / UNBURNED_PASSWORD environment variables.
ACCESO = {"usuario": os.environ.get("UNBURNED_USER") or os.environ.get("UNBURNED_USUARIO", ""),
          "clave": os.environ.get("UNBURNED_PASSWORD") or os.environ.get("UNBURNED_CLAVE", "")}
# Web login sessions (cookie based) live in memory: restarting the app signs everyone out.
SESIONES = {}
SESION_TTL = 30 * 86400
COOKIE_SESION = "unburned_session"


def _crear_sesion():
    ahora = time.time()
    for k in [k for k, v in SESIONES.items() if v < ahora]:
        SESIONES.pop(k, None)
    token = secrets.token_urlsafe(32)
    SESIONES[token] = ahora + SESION_TTL
    return token


def _sesion_valida(token):
    exp = SESIONES.get(token or "")
    if not exp:
        return False
    if exp < time.time():
        SESIONES.pop(token, None)
        return False
    return True


def _credenciales_ok(usuario, clave):
    return (hmac.compare_digest(str(usuario).encode(), ACCESO["usuario"].encode())
            and hmac.compare_digest(str(clave).encode(), ACCESO["clave"].encode()))


def _destino_seguro(destino):
    """Only allow redirects inside this app (no //evil, no absolute URLs)."""
    destino = str(destino or "/")
    if not destino.startswith("/") or destino.startswith("//") or "\\" in destino:
        return "/"
    return destino
CONFIG_DEF = {
    # No server by default: the catalog can be used decentralized
    # (Nostr + torrent) or point to your own server in Settings.
    "server": "",
    "site": "",  # optional own website (map/community); empty = no external links
    "folder": "", "readable_names": True,
    # books inside .tar/.zip packages: download only their pieces with the built-in engine (libtorrent)
    "pieces": True, "pieces_port": 6891, "extras": True, "pieces_folder": "",
    "server_key": "",  # if the catalog server requires a key
    "turnstile_key": "",  # optional: Cloudflare Turnstile public key if your server asks for it
    # every 30 min sends the catalog only 3 anonymous numbers (books, bytes and torrents you share) and the
    # version, with a random id for this installation: no IP stored, no book names. false = send nothing.
    "share_stats": False,  # off until you turn it on
    # on the website torrent map: show your nickname next to the pieces you keep (otherwise "anonymous")
    "nickname_on_map": False,
    # ask our own site, at most every 12 hours, whether there is a newer version. It sends nothing about you.
    "check_updates": True,
    # Decentralized catalog: source "nostr" (Nostr + signed torrent, with HTTP fallback) or "http".
    "catalog_source": "nostr",
    # Languages/collections to download from the catalog by shards (empty = all; e.g. ["en"]).
    "catalog_shards": [],
    # Trusted publishers (ordered list): [{"pubkey_hex": "...", "npub": "npub1...", "label": "..."}]
    "catalog_publishers": [],
    # Nostr relays: defaults to live public relays from nostr_discovery; configure them or use source "http".
    "catalog_relays": list(nd.DEFAULT_RELAYS),
    "catalog_refresh_hours": 24,
    "catalog_keep": 2,
    "catalog_nostr_timeout": 6,
    "catalog_torrent_timeout": 30,
    "catalog_http_timeout": 90,
    # Local bootstrap (tier 0/1): paths to already downloaded/imported signed snapshots.
    "catalog_bootstrap": [],
    # Discover NIP-65 relays of trusted publishers using the configured relays.
    "catalog_nip65": True,
    # Optional hints for catalog torrents (they do not change the infohash).
    "catalog_trackers": [],
    "catalog_dht_nodes": [],
    # Decentralized community (Nostr): "auto" uses local if no server is configured.
    "community_source": "auto",
    "community_relays": list(nd.DEFAULT_RELAYS),
    "community_nip65": True,
    "community_sync_minutes": 15,
}

# Legacy config key aliases are still accepted for backwards compatibility.
CONFIG_ALIASES = {
    "servidor": "server", "sitio": "site", "servidor_clave": "server_key",
    "carpeta": "folder", "nombres_legibles": "readable_names",
    "piezas": "pieces", "puerto_piezas": "pieces_port", "carpeta_piezas": "pieces_folder",
    "estadisticas_anonimas": "share_stats", "apodo_en_mapa": "nickname_on_map",
    "catalogo_fuente": "catalog_source", "catalogo_shards": "catalog_shards",
    "catalogo_pubs": "catalog_publishers", "catalogo_relays": "catalog_relays",
    "catalogo_refresco_h": "catalog_refresh_hours", "catalogo_conservar": "catalog_keep",
    "catalogo_nostr_timeout": "catalog_nostr_timeout",
    "catalogo_torrent_timeout": "catalog_torrent_timeout",
    "catalogo_http_timeout": "catalog_http_timeout",
    "catalogo_bootstrap": "catalog_bootstrap", "catalogo_nip65": "catalog_nip65",
    "catalogo_trackers": "catalog_trackers", "catalogo_dht_nodes": "catalog_dht_nodes",
    "comunidad_fuente": "community_source", "comunidad_relays": "community_relays",
    "comunidad_nip65": "community_nip65", "comunidad_sync_min": "community_sync_minutes",
}
VERSION = "1.4.5"

# On disk everything is in English (filenames and keys); internally the code keeps its usual names.
ARCHIVOS = {"listas.json": "lists.json", "reglas.json": "rules.json", "fichas.json": "catalog_cache.json",
            "nombres.json": "readable_names.json", "carpetas.json": "folders.json", "comunidad.json": "community.json",
            "instalacion.json": "install.json", "verificados_enviados.json": "verified_sent.json",
            "portadas_enviadas.json": "covers_sent.json", "donaciones_pendientes.json": "donation_pending.json",
            "bloques_donados.json": "donated_blocks.json",
            "donacion_auto.json": "donation_auto.json",
            "inventario.csv": "inventory.csv", "piezas": "pieces", "portadas": "covers"}
CLAVES = {
    "listas.json": {"quiero": "want", "no_quiero": "dont_want"},
    "reglas.json": {"incluir": "include", "excluir": "exclude", "siempre": "always",
                    "excluir_adultos": "exclude_adult"},
}


def ruta(n):
    return os.path.join(DATOS, ARCHIVOS.get(n, n))


def migrar_datos():
    """From 1.1 to 1.2: mis_datos/ -> data/ and files renamed to English. Renames only (no copy)."""
    if not os.environ.get("UNBURNED_DATA") and not os.environ.get("UNBURNED_DATOS") \
            and os.path.isdir(_DATOS_VIEJA) and not os.path.exists(DATOS):
        os.rename(_DATOS_VIEJA, DATOS)
    if os.path.isdir(DATOS):
        for viejo, nuevo in ARCHIVOS.items():
            a, b = os.path.join(DATOS, viejo), os.path.join(DATOS, nuevo)
            if os.path.exists(a) and not os.path.exists(b):
                os.rename(a, b)


def _canonical_config(obj):
    if not isinstance(obj, dict):
        return obj
    out = {}
    for k, v in obj.items():
        out[CONFIG_ALIASES.get(k, k)] = v
    return out


def leer_json(n, defecto):
    try:
        with open(ruta(n), encoding="utf-8") as fh:
            obj = json.load(fh)
    except (OSError, ValueError):
        return defecto
    if n == "config.json" and isinstance(obj, dict):
        obj = _canonical_config(obj)
    elif n in CLAVES and isinstance(obj, dict):
        inv = {v: k for k, v in CLAVES[n].items()}
        obj = {inv.get(k, k): v for k, v in obj.items()}
    return obj


def guardar_json(n, obj):
    os.makedirs(DATOS, exist_ok=True)
    if n == "config.json" and isinstance(obj, dict):
        obj = _canonical_config(obj)
    elif n in CLAVES and isinstance(obj, dict):
        obj = {CLAVES[n].get(k, k): v for k, v in obj.items()}
    tmp = ruta(n) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, ruta(n))


# In Docker/servers, settings can come from environment variables (UNBURNED_SERVIDOR, ...).
# (legacy names still work for compatibility)
ENTORNO = {"server": ("UNBURNED_SERVER", "UNBURNED_SERVIDOR"),
           "site": ("UNBURNED_SITE", "UNBURNED_SITIO"),
           "server_key": ("UNBURNED_SERVER_KEY", "UNBURNED_SERVIDOR_CLAVE"),
           "turnstile_key": ("UNBURNED_TURNSTILE_KEY",),
           "folder": ("UNBURNED_FOLDER", "UNBURNED_CARPETA"), "pieces_folder": ("UNBURNED_PIECES_FOLDER", "UNBURNED_CARPETA_PIEZAS"),
           "pieces_port": ("UNBURNED_PIECES_PORT", "UNBURNED_PUERTO_PIEZAS"),
           "catalog_source": ("UNBURNED_CATALOG_SOURCE",), "catalog_shards": ("UNBURNED_CATALOG_SHARDS",),
           "catalog_publishers": ("UNBURNED_CATALOG_PUBLISHERS",),
           "catalog_relays": ("UNBURNED_CATALOG_RELAYS",), "catalog_refresh_hours": ("UNBURNED_CATALOG_REFRESH_HOURS",),
           "catalog_keep": ("UNBURNED_CATALOG_KEEP",),
           "catalog_bootstrap": ("UNBURNED_CATALOG_BOOTSTRAP",),
           "catalog_nip65": ("UNBURNED_CATALOG_NIP65",),
           "catalog_trackers": ("UNBURNED_CATALOG_TRACKERS",),
           "catalog_dht_nodes": ("UNBURNED_CATALOG_DHT_NODES",),
           "community_source": ("UNBURNED_COMMUNITY_SOURCE",),
           "community_relays": ("UNBURNED_COMMUNITY_RELAYS",),
           "community_nip65": ("UNBURNED_COMMUNITY_NIP65",),
           "community_sync_minutes": ("UNBURNED_COMMUNITY_SYNC_MIN",)}


def config():
    c = dict(CONFIG_DEF)
    for k, vs in ENTORNO.items():
        for v in vs:
            if os.environ.get(v):
                c[k] = os.environ[v]
                break
    c.update(leer_json("config.json", {}))
    return c


def config_get(cfg, key, default=None):
    """Read an English config key, falling back to its legacy alias."""
    if not isinstance(cfg, dict):
        return default
    if key in cfg:
        return cfg[key]
    for old, new in CONFIG_ALIASES.items():
        if new == key and old in cfg:
            return cfg[old]
    return default


def _raices_discos():
    """Host folders where external drives are mounted (in Docker, /drives)."""
    if os.environ.get("UNBURNED_DRIVES_DIR"):
        return [p for p in os.environ["UNBURNED_DRIVES_DIR"].split(os.pathsep) if p]
    if os.path.isdir("/drives"):
        return ["/drives"]
    casa = os.path.basename(os.path.expanduser("~"))
    candidatos = ["/Volumes"]
    for base in ("/run/media", "/media"):
        propio = os.path.join(base, casa) if casa else base
        elegido = propio if os.path.isdir(propio) else base
        if os.path.isdir(elegido):
            candidatos.append(elegido)
    if os.path.isdir("/mnt"):
        candidatos.append("/mnt")
    return list(dict.fromkeys(candidatos))


def discos_externos():
    """External drives mounted on the host, ready to choose as the download folder."""
    c = config()
    actual = os.path.abspath(config_get(c, "folder") or "")
    salida, vistos = [], set()
    for raiz in _raices_discos():
        try:
            nombres = sorted(os.listdir(raiz), key=str.casefold)
        except OSError:
            continue
        for nombre in nombres:
            if nombre.startswith(".") or nombre in ("Recovery", "lost+found"):
                continue
            ruta = os.path.join(raiz, nombre)
            try:
                if os.path.islink(ruta) or not os.path.isdir(ruta):
                    continue
                real = os.path.realpath(ruta)
                if real in vistos:
                    continue
                uso = shutil.disk_usage(ruta)
                base = os.path.abspath(ruta)
                try:
                    seleccionado = bool(actual) and os.path.commonpath([actual, base]) == base
                except ValueError:
                    seleccionado = False
            except OSError:
                continue
            vistos.add(real)
            salida.append({"name": nombre, "path": ruta, "target": os.path.join(ruta, "Unburned"),
                           "free": int(uso.free), "total": int(uso.total),
                           "writable": os.access(ruta, os.W_OK), "selected": seleccionado})
    salida.sort(key=lambda d: d["name"].casefold())
    # The download folder can be created on the first book; the target drive must exist.
    return {"drives": salida, "configured": actual,
            "configured_present": bool(actual) and (os.path.isdir(actual) or os.path.isdir(os.path.dirname(actual)))}


RUTAS_EN = [
    ("/api/c/delete-account", "/api/c/borrar_cuenta"),
    ("/api/community/leave", "/api/comunidad/salir"),
    ("/api/community/token", "/api/comunidad/token"),
    ("/api/community/join", "/api/comunidad/registro"),
    ("/api/pieces/remove", "/api/piezas/quitar"),
    ("/api/downloads/control", "/api/descargas/control"),
    ("/api/catalog/status", "/api/catalogo/estado"),
    ("/api/catalog/check", "/api/catalogo/comprobar"),
    ("/api/catalog/refresh", "/api/catalogo/comprobar"),
    ("/api/catalog/discover", "/api/catalogo/descubrir"),
    ("/api/catalog/trust", "/api/catalogo/confiar"),
    ("/api/catalog/untrust", "/api/catalogo/desconfiar"),
    ("/api/community/me", "/api/comunidad/yo"),
    ("/api/cover-proxy", "/api/portada"),
    ("/api/c/challenge", "/api/c/reto"),
    ("/api/c/summaries", "/api/c/resumenes"),
    ("/api/c/guardians", "/api/c/guardianes"),
    ("/api/file-cover", "/api/tapa_local"),
    ("/api/c/settings", "/api/c/ajustes"),
    ("/api/c/moderate", "/api/c/moderar"),
    ("/api/inventory", "/api/inventario"),
    ("/api/task/stop", "/api/tarea/parar"),
    ("/api/seed", "/api/sembrar"),
    ("/api/seeders", "/api/semillas"),
    ("/api/c/comment", "/api/c/comentar"),
    ("/api/c/threads", "/api/c/hilos"),
    ("/api/c/notices", "/api/c/avisos"),
    ("/api/download", "/api/descargar"),
    ("/api/my-cover", "/api/tapa_md5"),
    ("/api/my-pieces", "/api/mis_piezas"),
    ("/api/downloads", "/api/descargas"),
    ("/api/c/delete", "/api/c/borrar"),
    ("/api/c/thread", "/api/c/hilo"),
    ("/api/c/report", "/api/c/reportar"),
    ("/api/c/verify", "/api/c/verificar"),
    ("/api/c/recent", "/api/c/recientes"),
    ("/api/folders", "/api/carpetas"),
    ("/api/library/md5", "/api/biblioteca_md5"),
    ("/api/download-book", "/api/descargar_libro"),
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
    ("/api/cover-isbn", "/api/portada_isbn"),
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
    """Public routes are short and in English; internally they keep their usual names (and the old ones
    still work, for programs that haven't updated yet)."""
    camino, sep, resto = p.partition("?")
    for en, es in RUTAS_EN:
        if camino == en or camino.startswith(en + "/"):
            return es + camino[len(en):] + sep + resto
    return p


# ----------------------------------------------------------------------------- remote server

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


_BUENO = {"url": None}  # the last server that answered


def _motivo_red(e):
    """Reason for a network failure in fixed words (Windows reports them in the system language)."""
    r = getattr(e, "reason", e)
    n = getattr(r, "winerror", None) or getattr(r, "errno", None)
    if isinstance(r, socket.timeout) or isinstance(e, socket.timeout) or n in (10060, 110):
        return "it didn't answer in time"
    if isinstance(r, socket.gaierror):
        return "that address doesn't exist"
    if n in (10054, 104):
        return "the connection was cut"
    if n in (10061, 111):
        return "nothing is listening at that address"
    if isinstance(r, ssl.SSLError):
        return "the secure connection (https) failed"
    return str(r)


def remoto(camino, cuerpo=None, timeout=120, cabeceras=None):
    """Calls the catalog server. Settings can list several (separated by spaces):
    if one doesn't answer, the next one is tried. If a signed snapshot is active, catalog queries
    are answered locally without touching the network."""
    try:
        import catalog_torrent as _ct
        local = _ct.local_response(camino, cuerpo)
        if local is not _ct.NO_LOCAL:
            return local
    except Exception:  # noqa: BLE001 - the usual HTTP path still works
        pass
    urls = [u.rstrip("/") for u in config()["server"].split() if u.strip()]
    if _BUENO["url"] in urls:
        urls.remove(_BUENO["url"]); urls.insert(0, _BUENO["url"])
    datos = None
    cab = {"Accept-Encoding": "gzip", "User-Agent": "Unburned/" + VERSION}
    if config().get("server_key"):
        cab["Authorization"] = "Bearer " + config()["server_key"]
    cab.update(cabeceras or {})
    if cuerpo is not None:
        datos = gzip.compress(json.dumps(cuerpo).encode("utf-8"))
        cab.update({"Content-Type": "application/json", "Content-Encoding": "gzip"})
    ultimo = "no server configured"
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
            if e.code in (502, 503, 504, 530):  # down or behind a stale tunnel: try another
                ultimo = f"{base} answered {e.code}"
                continue
            try:
                msg = json.loads(e.read()).get("error")
            except Exception:  # noqa: BLE001
                msg = str(e)
            raise RuntimeError(f"server: {msg}")
        except (urllib.error.URLError, OSError) as e:
            ultimo = f"can't connect to {base} ({_motivo_red(e)})"
    raise RuntimeError(ultimo)


# ----------------------------------------------------------------------------- community
# The community token (your nickname) lives only in this file on your computer: never in the browser.

def _token_comunidad():
    return (leer_json("comunidad.json", {}) or {}).get("token") or ""


def comunidad_local():
    """True when the local Nostr community backend should answer /api/c requests."""
    c = config()
    fuente = str(c.get("community_source") or "auto").strip().lower()
    if fuente in ("http", "server", "servidor", "remote"):
        return False
    if fuente in ("local", "nostr", "descentralizada"):
        return True
    return not (c.get("server") or "").strip()


def comunidad(camino, cuerpo=None, token=None):
    t = token if token is not None else _token_comunidad()
    if comunidad_local():
        return cn.handle(camino, cuerpo, datos=DATOS, cfg=config(), token=t or None)
    return remoto(camino, cuerpo, timeout=30, cabeceras={"X-Community-Token": t} if t else None)


def comunidad_registrar(apodo):
    import hashlib
    r = comunidad("/api/c/challenge")
    reto, bits, n = r["reto"], int(r["dificultad"]), 0
    while bits and int.from_bytes(hashlib.sha256(f"{reto}:{n}".encode()).digest()[:4], "big") >> (32 - bits):
        n += 1
    yo = comunidad("/api/c/join", {"apodo": apodo, "reto": reto, "nonce": n})
    guardar_json("comunidad.json", {"token": yo["token"]})
    return comunidad("/api/c/me")


def comunidad_usar_token(token):
    token = (token or "").strip()
    if not token.startswith("tls_"):
        raise ValueError("that is not a community token")
    yo = comunidad("/api/c/me", token=token)
    guardar_json("comunidad.json", {"token": token})
    return yo


# ----------------------------------------------------------------------------- background tasks

class Tarea:
    def __init__(self):
        self.nombre, self.log, self.activa, self.fin, self.datos = "", [], False, None, None
        self.parar = threading.Event()

    def empezar(self, nombre, fn):
        if self.activa:
            raise RuntimeError(f"a task is already running: {self.nombre}")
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


# ----------------------------------------------------------------------------- built-in engine

_MOTOR = {"m": None, "lock": threading.Lock(), "log": []}


def _log_motor(txt):
    _MOTOR["log"].append(time.strftime("%H:%M ") + str(txt))
    del _MOTOR["log"][:-200]


def carpeta_piezas():
    c = config()
    return c.get("pieces_folder") or (os.path.join(c["folder"], "Unburned") if c.get("folder") else
                                        os.path.join(os.path.expanduser("~"), "Unburned"))


def carpeta_motor():
    """Where the built-in engine leaves loose files and complete torrents."""
    return config().get("folder") or carpeta_piezas()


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
    base = config().get("folder")
    if not base:
        return ""
    folder = os.path.join(base, "pieces")
    return folder if _holds_sparse(folder) else ""


def _comprobar_carpeta(carpeta, bytes_=0):
    """Before starting: make sure we can write there and that it fits."""
    prueba = os.path.join(carpeta, ".unburned_prueba")
    try:
        os.makedirs(carpeta, exist_ok=True)
        with open(prueba, "wb") as fh:
            fh.write(b"1")
        os.remove(prueba)
        libre = shutil.disk_usage(carpeta).free
    except OSError:
        raise RuntimeError(f"I can't write to the folder {carpeta}. Choose another one in Settings.")
    if bytes_ > libre:
        raise RuntimeError(f"It doesn't fit in {carpeta}: {fa.humano(bytes_)} needed, {fa.humano(libre)} free.")
    return libre


_RENOMBRAR = {"lock": threading.Lock(), "pedido": False, "t": 0}


def _renombrar_pronto():
    """The engine reports finished files: they get readable names in the background, right away."""
    _RENOMBRAR["t"] = time.time()
    if not config().get("readable_names", True) or _RENOMBRAR["pedido"]:
        return
    _RENOMBRAR["pedido"] = True

    def correr():
        t0 = time.time()
        while time.time() - _RENOMBRAR["t"] < 4 and time.time() - t0 < 120:  # they finish in batches: wait for them to stop
            time.sleep(1)
        _RENOMBRAR["pedido"] = False
        _sin_error(renombrar_motor, _log_motor)
    threading.Thread(target=correr, daemon=True).start()


def motor(crear=True):
    """The piece engine (started automatically the first time it's needed)."""
    import piece_engine as mp
    with _MOTOR["lock"]:
        if _MOTOR["m"] is None and crear:
            if not mp.disponible():
                raise RuntimeError("libtorrent is missing: install it with “pip install libtorrent”.")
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

            try:
                import catalog_torrent as _ct
                _dht_nodes = _ct.configured_dht_nodes(c)
            except Exception:  # noqa: BLE001
                _dht_nodes = []
            _MOTOR["m"] = mp.Motor(ruta("piezas"), carpeta_piezas(), int(c.get("pieces_port") or 6891),
                                   nombre_de=nombre, escribir=_log_motor, vecinos=vecinos,
                                   clave_de=fa.clave_de, quiere_extra=quiere_extra, al_terminar=_renombrar_pronto,
                                   pieces_root=pieces_root, dht_nodes=_dht_nodes)
            _log_motor("Piece engine on.")
        return _MOTOR["m"]


def reglas_finales():
    """The user's rules + their lists: 'want' goes to 'always', 'don't want' to 'exclude'."""
    raw = leer_json("reglas.json", {"incluir": [], "excluir": [], "siempre": []})
    listas = leer_json("listas.json", {"quiero": {}, "no_quiero": {}})
    r = {k: [x for x in (raw.get(k) or []) if x] for k in ("incluir", "excluir", "siempre")}
    if raw.get("excluir_adultos"):
        r["excluir_adultos"] = True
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
    folder = config().get("folder") or carpeta_piezas()
    probe = folder
    while probe and not os.path.isdir(probe) and os.path.dirname(probe) != probe:
        probe = os.path.dirname(probe)
    try:
        if not os.path.isdir(probe):
            return None
        d = shutil.disk_usage(probe)
        free, margin = d.free, max(10 * 1024 ** 3, d.total // 20)
    except OSError:
        return None
    return max(0, free - margin - sum(left for _, left in _unfinished()))


def _unfinished():
    """[(hash, bytes left)] of the torrents of this plan that are still downloading."""
    sent, out = set(_plan_sent()), []
    if not sent:
        return out
    m = _MOTOR["m"]
    if m:
        for x in m.estado()["torrents"]:
            if x["btih"] in sent and (x["listos"] < x["libros"] or not x["libros"]):
                out.append((x["btih"], max(0, x["quiero_bytes"] - x["tengo_bytes"])))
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
        raise RuntimeError("Your rules or lists changed after you calculated the plan: calculate it again.")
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
                TAREA.empezar("Next part of the plan", seguir_plan)
        except Exception as e:  # noqa: BLE001 - no network or engine busy now: next time
            plan_auto(note=str(e)[:200])


# ----------------------------------------------------------------------------- decentralized catalog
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
            os.remove(ruta("plan.json"))  # don't leave an old plan in view
        raise RuntimeError("You haven't chosen anything yet: mark books with “Want” or create rules.")
    t.escribir("Sending your rules to the server...")
    import piece_engine as mp
    piezas = bool(config().get("pieces", True)) and mp.disponible() and not contenedores
    pedido = {"reglas": reglas, "contenedores": contenedores, "piezas": piezas}
    if next_part:
        pedido["skip"] = _plan_sent()
    plan = None
    try:
        import catalog_torrent as ct
        local = ct.local_response("/api/plan", pedido, datos=DATOS, cfg=config())
        if local is not ct.NO_LOCAL:
            t.escribir("Calculating the plan with the signed local catalog...")
            plan = local
    except Exception as exc:  # noqa: BLE001 - if the local snapshot fails, try the HTTP server
        t.escribir(f"Local catalog: {exc}")
    if plan is None:
        tid, antes = remoto("/api/plan", pedido)["trabajo"], ""
        while True:
            r = remoto(f"/api/job/{tid}", timeout=600)
            if r["estado"] == "listo":
                plan = r["resultado"]
                break
            if r["estado"] == "error":
                raise RuntimeError(r.get("error"))
            linea = f"  {r['estado']}: {r['leidos']:,} records checked, {r['elegidos']:,} chosen"
            if linea != antes:
                t.escribir(linea)
                antes = linea
            time.sleep(2)
    plan["reglas"] = reglas
    guardar_json("plan.json", plan)
    res = plan["resumen"]
    t.datos = {"resumen": res, "torrents": [{k: v for k, v in x.items() if k not in ("claves", "libros")} for x in plan["torrents"][:200]]}
    t.escribir(f"Plan ready: {res['archivos']:,} files, {fa.humano(res['bytes'])}, {res['torrents']:,} torrents.")


def tarea_descargar(t, max_torrents, only=None):
    plan = leer_json("plan.json", None)
    if not plan:
        raise RuntimeError("Calculate the plan first.")
    if plan.get("reglas") != reglas_finales():
        raise RuntimeError("Your rules or lists changed after you calculated the plan: calculate it again.")
    todos = plan["torrents"] if only is None else [x for x in plan["torrents"] if (x.get("btih") or "").lower() in only]
    if max_torrents:  # "start with the first N": the first N of the plan, packages included, wherever they go
        todos = [x for x in todos if x.get("btih")][:max_torrents]
    _ejecutar_torrents(t, todos)


def _ejecutar_torrents(t, todos):
    por_piezas = [x for x in todos if x.get("piezas") and x.get("libros")]
    normales = [x for x in todos if not x.get("piezas")]
    if por_piezas:
        m = motor()
        n = sum(m.agregar(x) for x in por_piezas)
        t.escribir(f"Piece engine: {n} book(s) from {len(por_piezas)} package(s). It will download only their pieces, "
                   f"put them in {carpeta_piezas()} and share those pieces while Unburned is open.")
    if not normales:
        t.datos = {"listos": [], "pendientes": []}
        return
    _descargar_con_motor(t, normales)


def tarea_descargar_libro(t, md5):
    """One-click download of a single book: works out its torrent and starts the piece/whole engine."""
    md5 = (md5 or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        raise ValueError("invalid md5")
    import piece_engine as mp
    piezas = bool(config().get("pieces", True)) and mp.disponible()
    pedido = {"reglas": {"incluir": [{"md5": [md5]}], "excluir": [], "siempre": []},
              "contenedores": True, "piezas": piezas}
    plan = None
    try:
        import catalog_torrent as ct
        local = ct.local_response("/api/plan", pedido, datos=DATOS, cfg=config())
        if local is not ct.NO_LOCAL:
            plan = local
    except Exception as exc:  # noqa: BLE001 - local snapshot down: try the server
        t.escribir(f"Local catalog: {exc}")
    if plan is None:
        tid = remoto("/api/plan", pedido)["trabajo"]
        while True:
            r = remoto(f"/api/job/{tid}", timeout=600)
            if r["estado"] == "listo":
                plan = r["resultado"]
                break
            if r["estado"] == "error":
                raise RuntimeError(r.get("error"))
            time.sleep(2)
    torrents = plan.get("torrents") or []
    if not torrents:
        raise RuntimeError("I didn't find a torrent for this book.")
    t.escribir(f"Downloading book {md5} ({len(torrents)} torrent(s))...")
    _ejecutar_torrents(t, torrents)


def _descargar_con_motor(t, torrents):
    """Loose files with the built-in engine. Waits a while for file lists to report what it found;
    anything still missing continues on its own in the background."""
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
    t.escribir(f"Unburned's engine will download only what you picked to {carpeta}.")
    t.escribir(f"Waiting for the file list of {len(esperan):,} torrents (may take a few minutes)...")
    limite, listos = time.time() + 180, 0
    while esperan and time.time() < limite and not t.parar.is_set():
        for h in list(esperan):
            r = m.resuelto(h)
            if r is None:
                continue
            nombre = esperan.pop(h)
            if r[0]:
                listos += 1
                t.escribir(f"  ok {nombre}: {r[0]:,} of {r[1]:,} files ({fa.humano(r[2])})")
            else:
                t.escribir(f"  ! {nombre}: the book is not inside this torrent "
                           "(the catalog is sometimes wrong); nothing is downloaded from it.")
        if esperan:
            time.sleep(1)
    t.escribir(f"Ready: {listos:,}." + (f" Still without a file list: {len(esperan):,} (the engine keeps looking for them by itself)."
                                         if esperan else ""))
    t.datos = {"listos": listos, "pendientes": len(esperan)}
    t.escribir("It downloads in the background and then keeps being shared while Unburned is open.")


def _guardados():
    """Blocks you keep: {"btih:bloque": {"de", "via": "motor", "bytes"}}."""
    g = leer_json("bloques_donados.json", {})
    return {k: v for k, v in g.items() if isinstance(v, dict) and v.get("via") == "motor"}


# Adaptive automatic donation: if a torrent picked by "Choose for me" doesn't advance for a
# while, we swap it for another that still has few seeders but more than the stalled one.
_DONACION_LOCK = threading.RLock()
DONACION_REVISION_S = 60          # how often to check whether something stalled
DONACION_ESPERA_S = 20 * 60       # no progress for this long = stalled
DONACION_REINTENTO_S = 10 * 60    # wait before looking for a replacement again if there was none
DONACION_MAX_SEEDERS = 10         # "few seeders": above 10 it's no longer a torrent in need


def _estado_auto():
    e = leer_json("donacion_auto.json", {})
    if not isinstance(e, dict):
        e = {}
    e.setdefault("descartados", [])
    e.setdefault("avance", {})
    return e


def _aplicar_donacion(m, x, guardados, donde, auto=False):
    """Adds a chosen torrent to the engine and records it in the saved blocks. Returns its key."""
    h = x["btih"].lower()
    k = f"{h}:{x.get('bloque', 0)}"
    if x.get("de", 1) > 1:  # a block: a byte range of the torrent
        m.donar_rango(x["ruta"], h, x["magnet"], x["bloque"], x["inicio"], x.get("fin"))
    else:
        m.agregar_completo(x["ruta"], h, x["magnet"], donde, donado=True)
    guardados[k] = {"de": x.get("de", 1), "via": "motor", "bytes": x["bytes"],
                    "auto": bool(auto), "seeders": x.get("seeders")}
    return k


def tarea_donar(t, gb, auto=False):
    """Donates space: spreads rare torrents among donors. If a torrent fits whole, it goes WHOLE;
    otherwise you get a ~1 GB block. With auto=True it picks the ones with fewest seeders."""
    m = motor()
    with _DONACION_LOCK:
        guardados = _guardados()
        guardados = {k: v for k, v in guardados.items() if k.split(":")[0] in m.trabajos}  # what you already removed doesn't count
        for k, v in guardados.items():  # the ones you added with "Share whole" had no size
            if not v.get("bytes"):
                v["bytes"] = m.tamano(k.split(":")[0])
        ya = sum(v.get("bytes") or 0 for v in guardados.values())
        estado_auto = _estado_auto() if auto else None
        descartados = [str(x).lower() for x in (estado_auto or {}).get("descartados") or []]
    presupuesto = int(float(gb) * 1024 ** 3) - ya
    if presupuesto <= 0:
        t.escribir(f"You already donate {fa.humano(ya)}: nothing else fits in {gb} GB.")
        return
    donde = os.path.join(carpeta_motor(), "donated")
    libre = min(_comprobar_carpeta(donde), _comprobar_carpeta(pieces_root() or ruta("piezas"))) - 1024 ** 3  # 1 GB margin
    if presupuesto > libre:
        t.escribir(f"Your disk only has {fa.humano(max(0, libre))} left to lend: I'll use that.")
        presupuesto = libre
        if presupuesto <= 0:
            return
    r = None
    reglas = leer_json("reglas.json", {"incluir": [], "excluir": [], "siempre": []})
    if not (config().get("server") or "").strip():
        try:
            import catalog_torrent as ct
            inst = (leer_json("instalacion.json", {}) or {}).get("id") or ""
            r = ct.local_donate(reglas, presupuesto, tengo=list(m.trabajos),
                                datos=DATOS, cfg=config(), inst=inst, auto=bool(auto),
                                evitar=descartados if auto else None)
        except Exception as exc:  # noqa: BLE001 - if the snapshot fails, try the server
            t.escribir(f"Local catalog: {exc}")
    if r is None:
        extra = "&excluir_adultos=1" if reglas.get("excluir_adultos") else ""
        tengo = list(m.trabajos) + (descartados if auto else [])
        r = remoto(f"/api/donate?bytes={presupuesto}&tengo={','.join(tengo)}&auto={'1' if auto else '0'}{extra}", timeout=60)
    if not r["torrents"]:
        t.escribir("I didn't find torrents that fit in that space.")
        return
    t.escribir(f"You get {len(r['torrents'])} piece(s), {fa.humano(r['bytes'])} in total, from the torrents with fewest seeders:")
    with _DONACION_LOCK:
        guardados = _guardados()  # re-read: the watcher may have changed something while we were looking
        guardados = {k: v for k, v in guardados.items() if k.split(":")[0] in m.trabajos}
        for k, v in guardados.items():
            if not v.get("bytes"):
                v["bytes"] = m.tamano(k.split(":")[0])
        for x in r["torrents"]:
            if t.parar.is_set():
                break
            nombre = x["ruta"].rsplit("/", 1)[-1]
            k = _aplicar_donacion(m, x, guardados, donde, auto=auto)
            seeders = f" · {x['seeders']} seeders" if x.get("seeders") is not None else ""
            if x.get("de", 1) > 1:  # a block: a byte range of the torrent
                t.escribir(f"  {nombre} · block {x['bloque'] + 1} of {x.get('de')} · {fa.humano(x['bytes'])}{seeders}")
            else:
                t.escribir(f"  {nombre} · whole · {fa.humano(x['bytes'])}{seeders}")
        guardar_json("bloques_donados.json", guardados)
        if auto:
            est = _estado_auto()
            est["gb"] = float(gb)
            est["desde"] = est.get("desde") or time.time()
            est["descartados"] = sorted(set(descartados) | {str(x).lower() for x in est.get("descartados") or []})
            activos = {k.split(":")[0] for k, v in guardados.items() if v.get("auto")}
            av = est.get("avance") if isinstance(est.get("avance"), dict) else {}
            est["avance"] = {h: v for h, v in av.items() if h in activos}
            guardar_json("donacion_auto.json", est)
    t.datos = r
    t.escribir(f"Done. Unburned's engine downloads and shares them (the whole ones, in {donde}) while it's "
               "open. Thank you!")


def _elegir_reemplazo(reglas, bytes_libre, m, evitar, min_seeders):
    """Looks for another torrent with more seeders than the stalled one, but still few (<= DONACION_MAX_SEEDERS)."""
    cfg = config()
    if not (cfg.get("server") or "").strip():
        import catalog_torrent as ct
        inst = (leer_json("instalacion.json", {}) or {}).get("id") or ""
        return ct.local_donate(reglas, bytes_libre, tengo=list(m.trabajos), datos=DATOS, cfg=cfg,
                               inst=inst, auto=True, min_seeders=min_seeders,
                               max_seeders=DONACION_MAX_SEEDERS, evitar=evitar)
    extra = "&excluir_adultos=1" if reglas.get("excluir_adultos") else ""
    tengo = list(m.trabajos) + [h for h in evitar if h not in m.trabajos]
    r = remoto(f"/api/donate?bytes={bytes_libre}&tengo={','.join(tengo)}&auto=1{extra}", timeout=60)
    torrents = []
    for x in r.get("torrents") or []:
        n = x.get("seeders")
        if n is None or not (min_seeders <= int(n) <= DONACION_MAX_SEEDERS):
            continue
        torrents.append(x)
    return {"torrents": torrents, "bytes": sum(int(x.get("bytes") or 0) for x in torrents), "auto": True}


def _revisar_donacion_estancada(ahora=None, m=None):
    """Swaps automatic torrents that have gone DONACION_ESPERA_S without downloading anything for others with more seeders."""
    m = m or _MOTOR.get("m")
    if m is None:
        return []
    ahora = time.time() if ahora is None else float(ahora)
    cambios = []
    with _DONACION_LOCK:
        guardados = _guardados()
        estado = _estado_auto()
        descartados = [str(x).lower() for x in estado.get("descartados") or []]
        avance = estado.get("avance") if isinstance(estado.get("avance"), dict) else {}
        cambio_auto = False
        # Remove entries for torrents no longer in the engine (the user removed them by hand).
        for k in [k for k in guardados if k.split(":")[0].lower() not in m.trabajos]:
            h = k.split(":")[0].lower()
            guardados.pop(k, None)
            if avance.pop(h, None) is not None:
                cambio_auto = True
            guardar_json("bloques_donados.json", guardados)
        activos = {k.split(":")[0].lower() for k, v in guardados.items() if v.get("auto")}
        for h in list(avance):
            if h not in activos:
                avance.pop(h, None)
                cambio_auto = True
        if not activos:
            if cambio_auto:
                estado["descartados"], estado["avance"] = descartados, avance
                guardar_json("donacion_auto.json", estado)
            return cambios
        try:
            por_h = {str(x.get("btih") or "").lower(): x for x in m.estado().get("torrents") or []}
        except Exception:  # noqa: BLE001
            return cambios
        for k, v in list(guardados.items()):
            if not v.get("auto"):
                continue
            h = k.split(":")[0].lower()
            item = por_h.get(h)
            if not item or item.get("fallo"):
                continue
            if (item.get("libros") or 0) > 0:
                continue  # it also contains your own books: leave it alone
            if not (item.get("donado") or item.get("bloques_donados")):
                continue
            cur = int(item.get("tengo_bytes") or 0)
            quiero = int(item.get("quiero_bytes") or 0)
            if quiero > 0 and cur >= quiero:
                if avance.pop(h, None) is not None:
                    cambio_auto = True
                continue
            prev = avance.get(h) if isinstance(avance.get(h), dict) else None
            if not prev or int(prev.get("bytes", -1)) != cur:
                avance[h] = {"bytes": cur, "t": ahora}
                cambio_auto = True
                continue
            t_prev = prev.get("t")
            if ahora - float(ahora if t_prev is None else t_prev) < DONACION_ESPERA_S:
                continue
            seed_reg = v.get("seeders")
            stalled_seeders = max(int(seed_reg) if seed_reg is not None else 0, int(item.get("seeds") or 0))
            if stalled_seeders >= DONACION_MAX_SEEDERS:
                continue
            intento = prev.get("intento_t")
            if intento is not None and ahora - float(intento) < DONACION_REINTENTO_S:
                continue
            viejas = {kk: vv for kk, vv in guardados.items() if kk.split(":")[0].lower() == h}
            bytes_libre = sum(int(vv.get("bytes") or 0) for vv in viejas.values())
            if bytes_libre < 64 * 1024 ** 2:
                avance[h]["intento_t"] = ahora
                cambio_auto = True
                continue
            reglas = leer_json("reglas.json", {"incluir": [], "excluir": [], "siempre": []})
            evitar = list(dict.fromkeys(descartados + [h]))
            try:
                r = _elegir_reemplazo(reglas, bytes_libre, m, evitar, stalled_seeders + 1)
            except Exception as exc:  # noqa: BLE001
                _log_motor(f"Donation: couldn't look for a replacement for {h[:12]}: {exc}")
                avance[h]["intento_t"] = ahora
                cambio_auto = True
                continue
            nuevos = [x for x in (r or {}).get("torrents") or []]
            if not nuevos:
                avance[h]["intento_t"] = ahora
                cambio_auto = True
                continue
            try:
                m.quitar(h)
            except Exception as exc:  # noqa: BLE001
                _log_motor(f"Donation: couldn't remove the stalled torrent {h[:12]}: {exc}")
                continue
            for kk in viejas:
                guardados.pop(kk, None)
            if h not in descartados:
                descartados.append(h)
            avance.pop(h, None)
            donde = os.path.join(carpeta_motor(), "donated")
            for x in nuevos:
                _aplicar_donacion(m, x, guardados, donde, auto=True)
                cambios.append((h, str(x.get("btih") or "").lower()))
                _log_motor(f"Donation: {h[:12]} stalled with {stalled_seeders} seeders; "
                           f"switching to {str(x.get('btih') or '')[:12]} ({x.get('seeders')} seeders)")
            guardar_json("bloques_donados.json", guardados)
            cambio_auto = True
        if cambio_auto:
            estado["descartados"], estado["avance"] = descartados, avance
            guardar_json("donacion_auto.json", estado)
    return cambios


def _vigilar_donacion():
    time.sleep(15)
    while True:
        try:
            _revisar_donacion_estancada()
        except Exception:  # noqa: BLE001 - in the background: never crash anything
            traceback.print_exc()
        time.sleep(DONACION_REVISION_S)


def sembrar_completo(magnet, btih):
    """Shares a WHOLE torrent (all its books) with the built-in engine."""
    if not magnet.startswith("magnet:?"):
        raise ValueError("invalid magnet")
    btih = (btih or "").lower()
    encontrado = re.search(r"btih:([0-9a-fA-F]{40})", magnet)
    h = encontrado.group(1).lower() if encontrado else btih
    carpeta = os.path.join(carpeta_motor(), "donated")
    _comprobar_carpeta(carpeta)
    nombre = (urllib.parse.parse_qs(magnet.partition("?")[2]).get("dn") or [h])[0]
    nuevo = motor().agregar_completo(nombre, h, magnet, carpeta, donado=True)
    guardados = _guardados()
    guardados.setdefault(f"{h}:0", {"de": 1, "via": "motor", "bytes": 0})
    guardar_json("bloques_donados.json", guardados)
    return {"ok": True, "ya": not nuevo}


def _avisar_bloques(inst):
    """For the website map: which blocks you keep and how much you've got. Anonymous (install id);
    your nickname only appears if you turned on "show me on the guardians board"."""
    guardados = _guardados()
    if not guardados:
        return
    m = _MOTOR.get("m")
    bloques = []
    for k, v in list(guardados.items()):
        h, b = k.split(":")
        if not m:
            continue  # the engine hasn't started yet: I don't know how much I have
        if h not in m.trabajos:
            del guardados[k]  # you removed it
            continue
        prog = (m.progreso(h) if v["de"] == 1 else m.progreso_rangos(h)) or 0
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
    busy engine asking every torrent takes minutes). The second value says if it is still updating."""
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
            except Exception:  # noqa: BLE001 - a weird torrent doesn't crash the list
                continue
    for x in out.values():
        x["tiene"] = sum(b - a + 1 for a, b in x["rangos"])
        x["bytes"] = x["tiene"] * (x["pieza"] or 0)
    return sorted(out.values(), key=lambda x: -x["bytes"])


def mis_piezas():
    """The pieces you keep of each library torrent (single books and donated blocks). For "What I keep"
    and the map on the website."""
    if time.time() - _MIS_PIEZAS["t"] < 10:
        return _MIS_PIEZAS["datos"]
    datos = _piezas_motor()
    _MIS_PIEZAS.update(t=time.time(), datos=datos, listo=True)
    return datos


def _avisar_piezas(inst):
    """Sends the website map which pieces you keep (anonymous; with your nickname only if you turned it on)."""
    datos = mis_piezas()
    comunidad("/api/c/pieces", {"instalacion": inst, "mostrar_apodo": bool(config().get("nickname_on_map")),
                                "torrents": [[x["btih"], x["total"], x["rangos"]] for x in datos]})


def tarea_inventario(t, carpeta):
    if not os.path.isdir(carpeta):
        raise RuntimeError(f"Folder doesn't exist: {carpeta}")
    en_disco = {}
    for raiz, _, nombres in os.walk(carpeta):
        for n in nombres:
            k = fa.clave_de(n)
            if k:
                en_disco.setdefault(k, []).append(os.path.join(raiz, n))
    t.escribir(f"{sum(len(v) for v in en_disco.values()):,} recognizable files. Looking them up in the catalog...")
    claves = list(en_disco)
    info = {}
    for i in range(0, len(claves), 20000):
        info.update(remoto("/api/identify", {"claves": claves[i:i + 20000]}, timeout=600))
        t.escribir(f"  {min(i + 20000, len(claves)):,} of {len(claves):,}")
    filas, por = [], {}
    for k, ps in en_disco.items():
        d = info.get(k) or {}
        for p in ps:
            tam = os.path.getsize(p)
            tipo = d.get("tipo_nombre") or "(no metadata)"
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
    t.escribir(f"Inventory saved to {destino}")


# ----------------------------------------------------------------------------- covers

PORTADA_HOSTS = ("libgen.li", "libgen.rs", "libgen.is", "archive.org", "covers.openlibrary.org",
                 "od-cdn.com", "z-lib", "zlibrary", "amazon.com", "media-amazon.com", "googleusercontent.com")


def obtener_portada(url):
    """Downloads the cover from here (without browser headers, which some sites block)
    and saves it to data/covers. Returns (bytes, type) or None."""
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
        agente = "Unburned/" + VERSION
        sitio = (config().get("site") or "").strip().rstrip("/")
        if sitio:
            agente += " (+" + sitio + ")"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": agente, "Accept": "image/*"})
            with urllib.request.urlopen(req, timeout=12) as r:
                datos = r.read(3_000_000) if (r.headers.get("Content-Type") or "").startswith("image/") else b""
        except urllib.error.HTTPError as e:
            if e.code != 404:
                return None  # temporary failure: not saved, retried another day
            datos = b""  # 404 = no cover: saved to avoid repeating the query
        except (urllib.error.URLError, OSError, ValueError):
            return None  # temporary failure: not saved, retried another day
        with open(ruta, "wb") as fh:
            fh.write(datos)  # empty = "no cover", to avoid asking again
    if not datos:
        return None
    tipo = ("image/png" if datos[:4] == b"\x89PNG" else "image/gif" if datos[:3] == b"GIF"
            else "image/webp" if datos[8:12] == b"WEBP" else "image/jpeg")
    return datos, tipo


def _isbn13(isbn):
    limpio = re.sub(r"[\s-]+", "", str(isbn or "")).upper()
    if re.fullmatch(r"\d{13}", limpio):
        return limpio
    if re.fullmatch(r"\d{9}[\dX]", limpio):
        core = "978" + limpio[:9]
        total = sum((1 if i % 2 == 0 else 3) * int(d) for i, d in enumerate(core))
        return core + str((10 - total % 10) % 10)
    return ""


def portada_isbn(isbn):
    """Cover by ISBN from the Open Library Covers API (local cache in data/covers)."""
    limpio = _isbn13(isbn)
    if not limpio:
        return None
    url = "https://covers.openlibrary.org/b/isbn/{}-M.jpg?default=false".format(limpio)
    return obtener_portada(url)


def _title_author_from_md5(md5):
    """Return (title, author) for an md5 from local metadata or the active catalog."""
    md5 = str(md5 or "").lower()
    meta = _MIS.get("meta") if isinstance(_MIS, dict) else None
    rows = []
    if isinstance(meta, dict) and md5 in meta:
        rows.append(meta.get(md5))
    else:
        try:
            rows.append(remoto("/api/book/" + md5, timeout=8))
        except Exception:  # noqa: BLE001 - no catalog/no server; Open Library lookup simply skips
            pass
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = str(row.get("titulo") or row.get("title") or "").strip()
        author = row.get("autor") or row.get("author") or ""
        if isinstance(author, (list, tuple)):
            author = ", ".join(str(a).strip() for a in author if str(a).strip())
        author = str(author).strip()
        if title:
            return title, author
    return "", ""


def portada_titulo_autor(title, author=""):
    """Find an Open Library cover by title/author search (cached in data/covers)."""
    title = re.sub(r"\s+", " ", str(title or "")).strip()[:250]
    author = re.sub(r"\s+", " ", str(author or "")).strip()[:200]
    if not title:
        return None
    import hashlib
    import json
    carpeta = ruta("portadas")
    os.makedirs(carpeta, exist_ok=True)
    clave = hashlib.sha1((title + "\0" + author).encode("utf-8")).hexdigest()
    cache_path = os.path.join(carpeta, "olsearch_" + clave + ".json")
    cover_id = None
    cache_ok = False
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as fh:
                cached = json.load(fh)
            if isinstance(cached, dict):
                cover_id = cached.get("cover_id")
                if cover_id:
                    cache_ok = True
                elif time.time() - float(cached.get("ts") or 0) < 7 * 86400:
                    return None  # known miss: avoid repeating the search for a week
        except (OSError, ValueError, TypeError):
            cover_id = None
    if not cache_ok:
        params = {"title": title, "limit": 1, "fields": "cover_i"}
        if author:
            params["author"] = author
        url = "https://openlibrary.org/search.json?" + urllib.parse.urlencode(params)
        agente = "Unburned/" + VERSION
        sitio = (config().get("site") or "").strip().rstrip("/")
        if sitio:
            agente += " (+" + sitio + ")"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": agente, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=12) as r:
                data = json.loads(r.read(1_000_000).decode("utf-8", "replace"))
        except (urllib.error.URLError, OSError, ValueError):
            return None  # temporary failure: don't cache the miss
        docs = data.get("docs") if isinstance(data, dict) else None
        for doc in docs or []:
            if isinstance(doc, dict) and doc.get("cover_i"):
                cover_id = doc.get("cover_i")
                break
        try:
            with open(cache_path, "w", encoding="utf-8") as fh:
                json.dump({"cover_id": cover_id, "ts": time.time()}, fh)
        except OSError:
            pass
        if not cover_id:
            return None
    return obtener_portada("https://covers.openlibrary.org/b/id/{}-M.jpg?default=false".format(cover_id))


def _primer_isbn(valor):
    texto = str(valor or "")
    # Accept hyphenated/space-separated ISBN-10 or ISBN-13 values.
    patron = r"(?<![0-9Xx])(?:97[89][\s-]?(?:\d[\s-]?){10}|\d[\s-]?(?:\d[\s-]?){8}[\dXx])(?![0-9Xx])"
    for m in re.finditer(patron, texto):
        limpio = _isbn13(re.sub(r"[\s-]+", "", m.group(0)))
        if limpio:
            return limpio
    return ""


def _isbn_de_md5(md5):
    """Find an ISBN for an md5 from local metadata or the active catalog snapshot."""
    md5 = str(md5 or "").lower()
    meta = _MIS.get("meta") if isinstance(_MIS, dict) else None
    if isinstance(meta, dict):
        row = meta.get(md5)
        if isinstance(row, dict):
            for key in ("isbn13", "isbn"):
                isbn = _primer_isbn(row.get(key))
                if isbn:
                    return isbn
    try:
        row = remoto("/api/book/" + md5, timeout=8)
    except Exception:  # noqa: BLE001 - no catalog/no server; Open Library lookup simply skips
        row = None
    if isinstance(row, dict):
        for key in ("isbn13", "isbn"):
            isbn = _primer_isbn(row.get(key))
            if isbn:
                return isbn
        det = row.get("detalles") if isinstance(row.get("detalles"), dict) else {}
        ids = det.get("identifiers_unified") if isinstance(det.get("identifiers_unified"), dict) else {}
        for key in ("isbn13", "isbn", "isbn10"):
            isbn = _primer_isbn(ids.get(key))
            if isbn:
                return isbn
    return ""


def portada_md5(md5):
    """Cover chain: embedded file cover, Open Library by ISBN, Open Library search, server."""
    md5 = str(md5 or "").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        return None
    ruta_local = (_MIS.get("con_tapa") or {}).get(md5)
    if ruta_local:
        r = tapa_de_archivo(ruta_local)
        if r:
            return r
    isbn = _isbn_de_md5(md5)
    if isbn:
        r = portada_isbn(isbn)
        if r:
            return r
    title, author = _title_author_from_md5(md5)
    if title:
        r = portada_titulo_autor(title, author)
        if r:
            return r
    return portada_servidor(md5)


_TAPAS = {}


def _tipo_imagen(d):
    return ("image/png" if d[:4] == b"\x89PNG" else "image/gif" if d[:3] == b"GIF"
            else "image/webp" if d[8:12] == b"WEBP" else "image/jpeg" if d[:2] == b"\xff\xd8" else None)


def tapa_de_archivo(ruta):
    """The cover the book itself carries (EPUB, CBZ, FB2, MOBI/AZW). Doesn't depend on any website.
    Returns (bytes, type) or None."""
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
                if "META-INF/container.xml" in nombres:  # EPUB: the one the OPF marks as cover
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
                if not elegida and imgs:  # CBZ (or unmarked EPUB): the first image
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
        elif cab[60:68] == b"BOOKMOBI":  # MOBI / AZW: image record indicated by EXTH 201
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
    except Exception:  # noqa: BLE001 - weird or partial book: no cover
        datos = None
    r = (datos, _tipo_imagen(datos)) if datos and _tipo_imagen(datos) else None
    _TAPAS[clave] = r
    return r


def portada_servidor(md5):
    """The cover stored by the catalog server (central cache). Copied to data/covers
    so it isn't requested again. Returns (bytes, type) or None."""
    md5 = md5.lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        return None
    carpeta = ruta("portadas")
    ruta_l = os.path.join(carpeta, "md5_" + md5)
    if os.path.exists(ruta_l):
        # asked again every 2 weeks: the server may have replaced it with a better one
        if os.path.getsize(ruta_l) and time.time() - os.path.getmtime(ruta_l) < 14 * 86400:
            with open(ruta_l, "rb") as fh:
                return fh.read(), "image/jpeg"
        if time.time() - os.path.getmtime(ruta_l) < 7 * 86400:
            return None  # the server didn't have it recently
    urls = [u.rstrip("/") for u in config()["server"].split() if u.strip()]
    if not urls:
        return None
    if _BUENO["url"] in urls:
        urls.remove(_BUENO["url"]); urls.insert(0, _BUENO["url"])
    cab = {"User-Agent": "Unburned/2"}
    if config().get("server_key"):
        cab["Authorization"] = "Bearer " + config()["server_key"]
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


# ----------------------------------------------------------------------------- readable names

_PROHIBIDO = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_RESERVADO = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def _limpio(t, maximo=150):
    t = _PROHIBIDO.sub(" ", t or "")
    t = re.sub(r"\s+", " ", t).strip(" .")
    if len(t) > maximo:
        t = t[:maximo].rsplit(" ", 1)[0].strip(" .")
    return "" if t.lower() in _RESERVADO else t


def nombre_legible(libro, ext):
    """Original name if readable (has words); otherwise "Author - Title (year)"."""
    orig = re.split(r"[\\/]", (libro or {}).get("nombre_original") or "")[-1]
    tallo = orig.rsplit(".", 1)[0] if "." in orig else orig
    if re.search(r"[^\W\d_]{3,}.*[\s_\-]+.*[^\W\d_]{2,}", tallo) and not fa.MD5_RE.fullmatch(tallo.lower()):
        base = _limpio(tallo)
    else:
        l = libro or {}
        autor = (l.get("autor") or "").split(";")[0].strip()
        titulo = (l.get("titulo") or "").strip()
        if autor and fa.norm(titulo).startswith(fa.norm(autor)):  # the title already includes the author
            autor = ""
        base = _limpio(" - ".join(x for x in (autor, titulo) if x) + (f" ({l['anio']})" if l.get("anio") else ""))
    return f"{base}.{ext}" if base else None


def renombrar_motor(escribir=print):
    """Readable names for loose files downloaded by the built-in engine (it keeps sharing them)."""
    m = _MOTOR["m"]
    if m is None or not m.hay_sueltos():
        return 0
    with _RENOMBRAR["lock"]:
        xs = m.archivos()
        if not any(x["clave"] and fa.clave_de(os.path.basename(x["ruta"])) == x["clave"] and x["progreso"] >= 1
                   and not x["donado"] for x in xs):
            return 0  # they all already have their name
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
            if destino.lower() in usados or os.path.exists(destino):  # two books with the same name
                nuevo = nuevo.rsplit(".", 1)[0] + f" [{k[-6:]}]." + nuevo.rsplit(".", 1)[1]
                destino = os.path.join(carpeta, nuevo)
            dentro = x["nombre"].rsplit("/", 1)[0] + "/" if "/" in x["nombre"] else ""
            try:
                if not m.renombrar(x["btih"], x["indice"], dentro + nuevo):
                    continue
            except OSError as e:
                escribir(f"  couldn't rename {archivo}: error {e.errno}")
                continue
            usados.add(destino.lower())
            hechos += 1
        if hechos:
            escribir(f"Readable names: {hechos} renamed, {saltados} unchanged.")
        return hechos


def renombrar_todo(escribir=print):
    """The "Set readable names" button: the built-in engine's files."""
    hechos = renombrar_motor(escribir)
    if not hechos:
        escribir("Readable names: 0 renamed, 0 unchanged.")
    return hechos


# ----------------------------------------------------------------------------- my books

LEIBLES = {"epub", "pdf", "mobi", "azw", "azw3", "djvu", "djv", "fb2", "cbz", "cbr", "cb7", "txt", "rtf",
           "doc", "docx", "odt", "chm", "lit", "htm", "html", "kfx", "pdb", "lrf", "zip", "rar", "7z"}
_MIS = {"rutas": set(), "meta": {}, "sin_ficha": {}, "server": None}


def _cargar_fichas():
    """Catalog records for your books, saved to disk so they aren't requested on every start
    (with the full catalog, each record means several reads on the server disk)."""
    servidor = config().get("server")
    if _MIS["server"] == servidor:
        return
    d = leer_json("fichas.json", {})
    if d.get("server") == servidor:
        _MIS["meta"], _MIS["sin_ficha"] = d.get("fichas", {}), d.get("sin_ficha", {})
    else:  # another catalog: start from scratch
        _MIS["meta"], _MIS["sin_ficha"] = {}, {}
    _MIS["server"] = servidor


def _guardar_fichas():
    guardar_json("fichas.json", {"server": _MIS["server"], "fichas": _MIS["meta"], "sin_ficha": _MIS["sin_ficha"]})


def _id_ruta(ruta):
    import hashlib
    return hashlib.sha1(ruta.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _de_carpetas(ya, avisos, maximo=200_000):
    """Loose books in the folders the user added (their usual library)."""
    libros = []
    for carpeta in leer_json("carpetas.json", []):
        if not os.path.isdir(carpeta):
            avisos.append(f"Can't find the folder {carpeta}")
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
                    st = e.stat()  # on Windows it already comes with the listing: no extra read needed
                except OSError:
                    continue
                ya.add(e.path)
                libros.append({"clave": fa.clave_de(n), "archivo": n, "ruta": e.path, "origen": "carpeta",
                               "carpeta": carpeta, "tamano": st.st_size, "progreso": 1, "existe": True,
                               "_st": (st.st_size, st.st_mtime)})
                if len(libros) >= maximo:
                    avisos.append(f"There are more than {maximo:,} files in your folders; showing the first ones.")
                    return libros
    return libros


def _de_motor():
    """Books downloaded by the built-in engine: from inside packages, loose, and from complete torrents."""
    m = _MOTOR["m"]
    if m is None:
        return []
    out = []
    for lb in m.libros_listos():
        r = lb["ruta_local"]
        out.append({"clave": lb["md5"], "archivo": os.path.basename(r), "ruta": os.path.normpath(r),
                    "origen": "piezas", "extra": bool(lb.get("regalo")), "tamano": lb.get("tam") or 0,
                    "progreso": 1, "existe": os.path.exists(r), "hash": lb.get("btih")})
    for lb in m.libros_pendientes():
        r = os.path.join(m.carpeta, lb["archivo"])
        out.append({"clave": lb["md5"], "archivo": lb["archivo"], "ruta": r,
                    "origen": "piezas", "extra": False, "tamano": lb.get("tam") or 0,
                    "progreso": lb.get("progreso", 0), "existe": False, "hash": lb.get("btih"),
                    "estado": "error" if lb.get("estado") == "error" else "downloading"})
    for a in m.archivos():
        out.append({"clave": a["clave"], "archivo": os.path.basename(a["ruta"]), "ruta": a["ruta"],
                    "origen": "donado" if a["donado"] else "motor", "hash": a["btih"], "indice": a["indice"],
                    "nombre_torrent": a["nombre"], "tamano": a["tam"], "progreso": a["progreso"],
                    "existe": os.path.exists(a["ruta"]), "torrent": a["torrent"],
                    "estado": "uploading" if a["progreso"] >= 1 else "downloading", "subido": a["subido"], "extra": a["extra"]})
    return out


def _descargas_motor():
    """What the engine is downloading and the files it is sharing right now."""
    import piece_engine as mp
    m = _MOTOR["m"]
    out = {"disponible": mp.disponible(), "encendido": m is not None, "carpeta": carpeta_piezas(),
           "bajando": [], "compartiendo": [],
           "totales": {"bajando": 0, "compartiendo": 0, "bajada": 0, "subida": 0, "subido_total": 0},
           "log": _MOTOR["log"][-50:]}
    if m is None:
        return out
    est = m.estado()
    archivos = m.archivos()
    torrentes = {str(x.get("btih") or "").lower(): x for x in est.get("torrents") or []}

    def de_torrente(btih, nombre=""):
        h = str(btih or "").lower()
        t = torrentes.get(h) or {}
        return {"btih": h,
                "torrent": nombre or os.path.basename((t.get("ruta") or "").rstrip("/\\")),
                "bajada": t.get("bajada", 0), "subida": t.get("subida", 0),
                "seeds": t.get("seeds", 0), "pares": t.get("pares", 0),
                "subido_total": t.get("subido_total", 0), "tipo_torrente": t.get("tipo", ""),
                "donado": bool(t.get("donado")), "bloques_donados": t.get("bloques_donados", 0),
                "fallo": t.get("fallo") or "", "pausado": bool(t.get("pausado"))}

    vistos = set()
    _cargar_fichas()
    metas = _MIS.get("meta") or {}
    con_tapa = _MIS.setdefault("con_tapa", {})

    def poner_tapa(item, md5=None):
        """Attach cover metadata so download rows can draw a thumbnail like My books."""
        md5 = str(md5 or item.get("md5") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{32}", md5):
            return
        item["md5"] = md5
        row = metas.get(md5)
        row = row if isinstance(row, dict) else {}
        if not item.get("titulo") or item.get("titulo") == md5:
            titulo = row.get("titulo") or row.get("title") or ""
            if titulo:
                item["titulo"] = str(titulo)
        if not item.get("autor"):
            autor = row.get("autor") or row.get("author") or ""
            if isinstance(autor, (list, tuple)):
                autor = ", ".join(str(a).strip() for a in autor if str(a).strip())
            if autor:
                item["autor"] = str(autor).strip()
        isbn = _primer_isbn(row.get("isbn13") or row.get("isbn") or "")
        if isbn and not item.get("isbn13"):
            item["isbn13"] = isbn
        portada = row.get("portada") or row.get("cover") or ""
        if isinstance(portada, str) and portada and not item.get("portada"):
            item["portada"] = portada
        ruta_l = item.get("ruta") or ""
        if ruta_l and os.path.isfile(ruta_l):
            ext = ruta_l.rsplit(".", 1)[-1].lower() if "." in ruta_l else ""
            if ext in ("epub", "cbz", "fb2", "mobi", "azw", "azw3", "prc"):
                con_tapa.setdefault(md5, ruta_l)

    def clave(x):
        return (x.get("btih") or "", x.get("ruta") or x.get("nombre") or "")

    for a in archivos:
        prog = max(0.0, min(1.0, float(a.get("progreso") or 0)))
        h = str(a.get("btih") or "").lower()
        item = {"tipo": "archivo", "nombre": os.path.basename(a.get("nombre") or a.get("ruta") or ""),
                "ruta": a.get("ruta") or "", "tam": a.get("tam") or 0, "indice": a.get("indice"),
                "progreso": prog, "subido": a.get("subido") or 0,
                "extra": bool(a.get("extra")), "donado": bool(a.get("donado"))}
        poner_tapa(item, a.get("clave"))
        voluntario = bool(a.get("donado"))
        item.update(de_torrente(h, a.get("torrent") or ""))
        item["voluntario"] = voluntario
        if prog >= 1:
            k = clave(item)
            if k not in vistos:
                vistos.add(k)
                out["compartiendo"].append(item)
        else:
            out["bajando"].append(item)
    for lb in m.libros_pendientes():
        h = str(lb.get("btih") or "").lower()
        item = {"tipo": "libro", "nombre": lb.get("archivo") or lb.get("titulo") or lb.get("md5") or "",
                "titulo": lb.get("titulo") or "", "autor": lb.get("autor") or "", "ruta": "",
                "md5": str(lb.get("md5") or "").lower(),
                "tam": lb.get("tam") or 0,
                "progreso": max(0.0, min(1.0, float(lb.get("progreso") or 0))),
                "subido": 0, "estado": lb.get("estado") or "downloading", "error": lb.get("error") or ""}
        poner_tapa(item)
        item.update(de_torrente(h))
        item["voluntario"] = bool(item.get("donado"))
        out["bajando"].append(item)
    for lb in m.libros_listos():
        h = str(lb.get("btih") or "").lower()
        r = lb.get("ruta_local") or ""
        item = {"tipo": "libro", "nombre": os.path.basename(r) or lb.get("titulo") or lb.get("md5") or "",
                "titulo": lb.get("titulo") or "", "ruta": r, "tam": lb.get("tam") or 0,
                "md5": str(lb.get("md5") or "").lower(),
                "progreso": 1.0, "subido": 0, "extra": bool(lb.get("regalo")),
                "existe": bool(r and os.path.exists(r))}
        poner_tapa(item)
        item.update(de_torrente(h))
        item["voluntario"] = bool(item.get("donado"))
        k = clave(item)
        if k not in vistos:
            vistos.add(k)
            out["compartiendo"].append(item)
    # torrents without file/book entries: donated blocks, packages still without a list or failed
    con_items = {}
    for x in out["bajando"] + out["compartiendo"]:
        con_items.setdefault(x.get("btih"), []).append(x)
    for h, t in torrentes.items():
        existentes = con_items.get(h) or []
        if existentes and (any(x.get("voluntario") for x in existentes) or not (t.get("bloques_donados") or 0)):
            continue
        nombre = os.path.basename((t.get("ruta") or "").rstrip("/\\")) or h[:12]
        quiero = float(t.get("quiero_bytes") or 0)
        tengo = float(t.get("tengo_bytes") or 0)
        libros, listos = int(t.get("libros") or 0), int(t.get("listos") or 0)
        prog = (tengo / quiero) if quiero else (1.0 if libros and listos >= libros else 0.0)
        item = {"tipo": "torrent", "nombre": nombre, "ruta": t.get("ruta") or "",
                "tam": quiero or t.get("paquete_bytes") or 0,
                "progreso": max(0.0, min(1.0, prog)), "subido": t.get("subido_total") or 0,
                "bloques_donados": t.get("bloques_donados") or 0, "donado": bool(t.get("donado"))}
        item.update(de_torrente(h, nombre))
        item["voluntario"] = bool(item.get("donado") or (item.get("bloques_donados") or 0) > 0)
        terminado = (quiero > 0 and tengo >= quiero) or (libros > 0 and listos >= libros and not t.get("errores"))
        (out["compartiendo"] if terminado else out["bajando"]).append(item)
    out["totales"] = {"bajando": len(out["bajando"]), "compartiendo": len(out["compartiendo"]),
                      "bajada": sum(x.get("bajada", 0) for x in torrentes.values()),
                      "subida": sum(x.get("subida", 0) for x in torrentes.values()),
                      "subido_total": est.get("subido_total", 0)}
    return out


# ----------------------------------------------------------------------------- the file's own metadata

_META_ARCHIVO = {"datos": None, "cambios": 0, "t": 0}


def _limpio_meta(t):
    t = re.sub(r"\s+", " ", html.unescape(str(t or ""))).strip(" \x00")
    return t[:300]


def _clave_archivo(ruta, st=None):
    """path|size|date: if the file changes, the key changes. None if it's missing."""
    if st is None:
        try:
            x = os.stat(ruta)
        except OSError:
            return None
        st = (x.st_size, x.st_mtime)
    return f"{ruta}|{st[0]}|{int(st[1])}"


def meta_archivo(ruta, st=None, solo_cache=False):
    """Title and author read FROM THE FILE (EPUB, MOBI/AZW/PRC, FB2, PDF), for books the catalog doesn't
    know. Only reads headers: fast and without running anything. Returns {} if it can't.
    With solo_cache=True it opens nothing: None if it hasn't been read yet."""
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
    except Exception:  # noqa: BLE001 - weird or partial file: no metadata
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
    """Saves a cache that keeps growing, but not on every change (with thousands of books it would be very slow)."""
    if cache["cambios"] and time.time() - cache["t"] > segundos:
        guardar_json(archivo, cache["datos"])
        cache["cambios"], cache["t"] = 0, time.time()


_MD5S = {"datos": None, "cambios": 0, "t": 0}


def md5_de_archivo(ruta, st=None, solo_cache=False):
    """Content md5 (cached in data/md5s.json by path+size+date).
    With solo_cache=True it doesn't read the file: "" if it still needs calculating."""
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


_TODO = threading.Lock()  # the full review, one at a time


def mis_libros():
    """Everything you have: the piece engine's books and those in your folders."""
    with _TODO:
        return _mis_libros()[:2]


def _mis_libros(rapido=False):
    """(books, warnings, pending). With rapido=True it doesn't read files or ask the catalog: it uses what
    it already knows and counts what is still pending, so the list appears right away even with thousands."""
    avisos, pend = [], 0
    libros = _de_motor()
    libros += _de_carpetas({x["ruta"] for x in libros}, avisos)
    # Files that don't carry the md5 in the name (package aacid, readable names, your folders):
    # it is computed from the content, which is exactly the catalog md5. Saved so it isn't repeated.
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
            avisos.append("No connection to the catalog: some books show without a title.")
            break
        _MIS["meta"].update(r)
        for k in trozo:  # the catalog doesn't have it: don't ask again for a week
            if k not in r:
                _MIS["sin_ficha"][k] = ahora
        _guardar_fichas()  # in chunks: if it closes halfway, what was already asked isn't repeated
    quiero = set(leer_json("listas.json", {}).get("quiero", {}))
    for x in libros:
        x["libro"] = _MIS["meta"].get(x["clave"]) or _MIS["meta"].get(x.get("md5_calc") or "")
        if not (x["libro"] or {}).get("titulo") and x.get("existe", True) and x.get("progreso", 1) >= 1:
            m = meta_archivo(x["ruta"], x.get("_st"), rapido)  # the catalog doesn't know it: whatever the file says
            pend += m is None
            if m:
                x["libro"] = dict(x["libro"] or {}, **m)
                md5 = x["clave"] if re.fullmatch(r"[0-9a-fA-F]{32}", x["clave"] or "") else x.get("md5_calc")
                if md5:
                    x["libro"].setdefault("md5", md5.lower())
                x["libro"].setdefault("extension", x["archivo"].rsplit(".", 1)[-1].lower() if "." in x["archivo"] else "")
        md5 = ((x["libro"] or {}).get("md5") or x.get("md5_calc") or x["clave"] or "").lower()
        # why you have it: you marked it, a rule brought it, it came in the pieces, you donate it, or it's from your folders
        x["motivo"] = ("carpeta" if x["origen"] == "carpeta" else "donado" if x["origen"] == "donado"
                       else "extra" if x.get("extra") else "quiero" if md5 in quiero else "reglas")
        x["id"] = _id_ruta(x["ruta"])
        x["formato"] = (x["archivo"].rsplit(".", 1)[-1].lower() if "." in x["archivo"] else
                        ((x["libro"] or {}).get("extension") or "").lower())
        if not x["formato"] and x.get("existe", True) and x.get("progreso", 1) >= 1:
            if rapido and x["ruta"] not in _FORMATOS:
                pend += 1
            else:
                x["formato"] = _formato_por_contenido(x["ruta"])  # files without an extension (aacid, md5...)
        x.pop("_st", None)
    if not rapido or not pend:
        # Verified: complete files whose content matches a catalog record
        # (their computed md5 is in the catalog, or the engine already checked their pieces).
        _MIS["verificados"] = {m for x in libros if x.get("existe", True) and x.get("progreso", 1) >= 1 and x["origen"] != "carpeta"
                               for m in [(x.get("md5_calc") or x["clave"] or "").lower()] if m in _MIS["meta"]} | \
                              {x["md5_calc"].lower() for x in libros if x.get("md5_calc") and x["md5_calc"] in _MIS["meta"]}
        # Complete books that carry their own cover inside. We don't require the content
        # to have been verified against the catalog: if the user already has the local file,
        # its cover should work even if the catalog doesn't know it or there is no server.
        con_tapa = {}
        for x in libros:
            if not (x.get("existe", True) and x.get("progreso", 1) >= 1):
                continue
            if x.get("formato") not in ("epub", "cbz", "fb2", "mobi", "azw", "azw3", "prc"):
                continue
            m = ((x.get("libro") or {}).get("md5") or x.get("md5_calc") or x.get("clave") or "").lower()
            if re.fullmatch(r"[0-9a-f]{32}", m):
                con_tapa.setdefault(m, x["ruta"])
        _MIS["con_tapa"] = con_tapa
    if not rapido:
        _guardar_cada(_MD5S, "md5s.json", 0)
        _guardar_cada(_META_ARCHIVO, "metas_archivo.json", 0)
    _MIS["rutas"] = {x["ruta"] for x in libros}
    _MIS["por_id"] = {x["id"]: x["ruta"] for x in libros}
    libros.sort(key=lambda x: ((x["libro"] or {}).get("titulo") or x["archivo"]).lower())
    return libros, avisos, pend


# The already-built list: "My books" opens immediately with this and updates behind the scenes.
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
    """The "My books" JSON. Answers with the latest list and reviews it behind the scenes; the first time (or
    with fresca=True) it builds a quick one without opening files."""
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
        cuerpo, estado = _LISTA["json"], estado_lista()  # together: the version is that of THIS list
    return ("{" + cuerpo + ", " + json.dumps(dict(estado, carpetas=leer_json("carpetas.json", [])),
                                             ensure_ascii=False)[1:]).encode("utf-8")


# ----------------------------------------------------------------------------- reader

MIME = {"html": "text/html", "htm": "text/html", "xhtml": "application/xhtml+xml", "xml": "application/xml",
        "css": "text/css", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
        "webp": "image/webp", "svg": "image/svg+xml", "ttf": "font/ttf", "otf": "font/otf", "woff": "font/woff",
        "woff2": "font/woff2", "pdf": "application/pdf", "txt": "text/plain; charset=utf-8", "ncx": "application/xml"}
IMAGENES = ("jpg", "jpeg", "png", "gif", "webp")
# What comes inside a book cannot execute anything on this page.
CSP_LIBRO = "default-src 'self' data:; script-src 'none'; object-src 'none'; style-src 'self' 'unsafe-inline' data:; img-src 'self' data:; font-src 'self' data:"

# PWA: manifest, service worker and icons live in ./pwa and are served from the root so the
# service worker controls the whole app. Only these names are ever served.
PWA_DIR = os.path.join(AQUI, "pwa")
PWA_FICHEROS = {
    "manifest.webmanifest": "application/manifest+json; charset=utf-8",
    "manifest-dark.webmanifest": "application/manifest+json; charset=utf-8",
    "sw.js": "text/javascript; charset=utf-8",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
    "icon-maskable-512.png": "image/png",
    "apple-touch-icon.png": "image/png",
    "favicon-32.png": "image/png",
}
PWA_RUTAS = {
    "/manifest.webmanifest": "manifest.webmanifest",
    "/manifest-dark.webmanifest": "manifest-dark.webmanifest",
    "/sw.js": "sw.js",
    # Browsers and phone installers fetch these without cookies or credentials.
    "/favicon.ico": "favicon-32.png",
    "/apple-touch-icon.png": "apple-touch-icon.png",
    "/apple-touch-icon-precomposed.png": "apple-touch-icon.png",
}


def ruta_de_id(i):
    if i not in _MIS.get("por_id", {}):
        _mis_libros(rapido=True)
    ruta = _MIS.get("por_id", {}).get(i)
    if not ruta or not os.path.exists(ruta):
        raise RuntimeError("That book isn't there (still downloading, or did you move it?).")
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
    """File format from its extension or, if it has none (libgen files are named by md5), from its content."""
    import zipfile
    base = os.path.basename(ruta)
    ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
    if ext in ("jpg", "jpeg", "png", "gif", "webp"):
        return "imagen"
    if ext in ("htm", "html", "xhtml"):
        return "html"
    if ext in ("pdf", "txt", "epub", "cbz", "fb2", "mobi", "azw", "azw3", "prc"):
        return "mobi" if ext in ("mobi", "azw", "azw3", "prc") else ext
    try:
        with open(ruta, "rb") as fh:
            cab = fh.read(512)
    except OSError:
        return "otro"
    if cab[60:68] in (b"BOOKMOBI", b"TEXtREAd"):
        return "mobi"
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
    """FB2 (XML) to simple HTML for reading."""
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


# ----------------------------------------------------------------------------- pages of the book

_HTML_VACIOS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
                "param", "source", "track", "wbr", "basefont", "frame", "isindex"}
_HTML_VISIBLE = {"img", "svg", "image", "video", "audio", "canvas", "iframe", "object", "embed", "math"}
_HTML_ATTR = re.compile(r"""([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?""")
_HTML_BREAK_CSS = re.compile(r"(?:page-)?break-(before|after)\s*:\s*(?:always|page|left|right)", re.I)


def _html_attrs(texto):
    d = {}
    for m in _HTML_ATTR.finditer(texto):
        v = next((x for x in (m.group(2), m.group(3), m.group(4)) if x is not None), "")
        d[m.group(1).lower()] = html.unescape(v)
    return d


def _html_tokens(s):
    """Tokens of an HTML fragment: text/raw/start/end, keeping attributes and quotes intact."""
    i, n = 0, len(s)
    while i < n:
        lt = s.find("<", i)
        if lt < 0:
            yield ("text", s[i:])
            break
        if lt > i:
            yield ("text", s[i:lt])
        if s.startswith("<!--", lt):
            j = s.find("-->", lt + 4)
            j = n if j < 0 else j + 3
            yield ("raw", s[lt:j])
            i = j
            continue
        if s.startswith("<![CDATA[", lt):
            j = s.find("]]>", lt + 9)
            j = n if j < 0 else j + 3
            yield ("raw", s[lt:j])
            i = j
            continue
        if s.startswith("<!", lt) or s.startswith("<?", lt):
            j = s.find(">", lt + 2)
            j = n if j < 0 else j + 1
            yield ("raw", s[lt:j])
            i = j
            continue
        m = re.match(r"</\s*([A-Za-z][\w:.-]*)[^>]*>", s[lt:])
        if m:
            yield ("end", m.group(1).lower(), m.group(0))
            i = lt + m.end()
            continue
        m = re.match(r"<\s*([A-Za-z][\w:.-]*)", s[lt:])
        if not m:
            yield ("text", "<")
            i = lt + 1
            continue
        j = lt + m.end()
        quote = None
        while j < n:
            c = s[j]
            if quote:
                if c == quote:
                    quote = None
            elif c in "\"'":
                quote = c
            elif c == ">":
                break
            j += 1
        if j >= n:
            yield ("text", s[lt:])
            break
        raw = s[lt:j + 1]
        cuerpo = raw[m.end():-1]
        cierre = cuerpo.rstrip().endswith("/")
        nombre = m.group(1).lower()
        yield ("start", nombre, raw, _html_attrs(cuerpo), cierre)
        i = j + 1
        if nombre in ("script", "style") and not cierre:
            m2 = re.compile(r"</\s*" + re.escape(nombre) + r"\s*>", re.I).search(s, i)
            if m2:
                if m2.start() > i:
                    yield ("raw", s[i:m2.start()])
                yield ("end", nombre, m2.group(0))
                i = m2.end()


def _html_es_marca_pagina(tag, attrs, pagina_ids):
    """'antes' / 'despues' if the element marks a page boundary of the book itself."""
    if tag == "mbp:pagebreak":
        return "antes"
    if "pagebreak" in (attrs.get("epub:type") or "").lower().split():
        return "antes"
    if any(k.endswith(":type") and "pagebreak" in v.lower().split() for k, v in attrs.items()):
        return "antes"
    if "doc-pagebreak" in (attrs.get("role") or "").lower().split():
        return "antes"
    clases = (attrs.get("class") or "").lower().split()
    if set(clases) & {"pagebreak", "page-break", "mbp_pagebreak"} or any(c.startswith("calibre_pb_") for c in clases):
        return "antes"
    if pagina_ids and attrs.get("id") in pagina_ids:
        return "antes"
    m = _HTML_BREAK_CSS.search(attrs.get("style") or "")
    if m:
        return "antes" if m.group(1).lower() == "before" else "despues"
    return None


def _dividir_cuerpo_html(inner, pagina_ids=None):
    """Split the inside of a body at the book's page breaks. Returns [] when there is no break."""
    pila = []  # [tag, raw_open, break_after, original_name]
    actual = []
    paginas = []
    tiene = False

    def abrir():
        return "".join(p[1] for p in pila)

    def cerrar():
        return "".join(f"</{p[3]}>" for p in reversed(pila))

    def cortar():
        nonlocal actual, tiene
        if tiene:
            paginas.append("".join(actual) + cerrar())
        actual = [abrir()]
        tiene = False

    for tok in _html_tokens(inner):
        tipo = tok[0]
        if tipo == "text":
            actual.append(tok[1])
            if tok[1].strip():
                tiene = True
        elif tipo == "raw":
            actual.append(tok[1])
        elif tipo == "start":
            tag, raw, attrs, cierre = tok[1], tok[2], tok[3], tok[4]
            marca = _html_es_marca_pagina(tag, attrs, pagina_ids)
            if marca == "antes":
                cortar()
                if tag == "mbp:pagebreak":
                    continue
            actual.append(raw)
            if tag in _HTML_VISIBLE:
                tiene = True
            if not cierre and tag not in _HTML_VACIOS:
                mn = re.match(r"<\s*([A-Za-z][\w:.-]*)", raw)
                pila.append([tag, raw, marca == "despues", mn.group(1) if mn else tag])
            elif marca == "despues":
                cortar()
        else:
            tag, raw = tok[1], tok[2]
            idx = next((k for k in range(len(pila) - 1, -1, -1) if pila[k][0] == tag), None)
            if idx is None:
                continue
            sacado = pila[idx:]
            pila = pila[:idx]
            for _, _, _, nombre in reversed(sacado[1:]):
                actual.append(f"</{nombre}>")
            actual.append(raw)
            if any(p[2] for p in sacado):
                cortar()
    if tiene:
        paginas.append("".join(actual) + cerrar())
    if len(paginas) <= 1:
        return []
    return paginas


def dividir_html_paginas(texto, pagina_ids=None):
    """Complete HTML documents, one per page as marked by the book itself."""
    m = re.search(r"<body\b[^>]*>", texto, re.I)
    if not m:
        return [texto]
    inicio = m.end()
    cierre = re.search(r"</body\s*>", texto[inicio:], re.I)
    if cierre:
        inner = texto[inicio:inicio + cierre.start()]
        post = texto[inicio + cierre.start():]
    else:
        inner = texto[inicio:]
        post = "</body></html>"
    partes = _dividir_cuerpo_html(inner, pagina_ids)
    if not partes:
        return [texto]
    pre = texto[:inicio]
    return [pre + p + post for p in partes]


def dividir_html_fragmento(texto):
    """The same, for HTML without html/body (a cleaned MOBI chunk)."""
    partes = _dividir_cuerpo_html(texto)
    return partes if partes else [texto]


_PAGINAS_EPUB = {}
_PAGINAS_EPUB_LOCK = threading.Lock()


def _resolver_href_pagina(base_doc, href):
    import posixpath
    href = urllib.parse.unquote((href or "").strip())
    destino, _, frag = href.partition("#")
    destino = destino.split("?", 1)[0]
    if destino:
        doc = posixpath.normpath(posixpath.join(posixpath.dirname(base_doc), destino)).lstrip("/")
    else:
        doc = base_doc
    return doc, frag


def _indice_epub_paginas(ruta):
    """Page counts per spine document + page-list anchor ids, from the book's own markers."""
    import posixpath
    import xml.etree.ElementTree as ET
    st = os.stat(ruta)
    clave = (ruta, st.st_size, st.st_mtime)
    with _PAGINAS_EPUB_LOCK:
        if clave in _PAGINAS_EPUB:
            return _PAGINAS_EPUB[clave]
    with zipfile.ZipFile(ruta) as z:
        cont = ET.fromstring(z.read("META-INF/container.xml"))
        opf = next(e.get("full-path") for e in cont.iter() if e.tag.endswith("rootfile"))
        base = posixpath.dirname(opf)
        raiz = ET.fromstring(z.read(opf))
        manif = {}
        for e in raiz.iter():
            if e.tag.endswith("}item") or e.tag == "item":
                href = e.get("href") or ""
                manif[e.get("id")] = {
                    "ruta": posixpath.normpath(posixpath.join(base, urllib.parse.unquote(href))),
                    "props": (e.get("properties") or "").split(),
                    "tipo": e.get("media-type") or "",
                }
        caps = []
        for e in raiz.iter():
            if e.tag.endswith("itemref") and e.get("idref") in manif:
                caps.append(manif[e.get("idref")]["ruta"])
        toc_id = None
        for e in raiz.iter():
            if e.tag.endswith("}spine") or e.tag == "spine":
                toc_id = e.get("toc")
        ids = {}

        def anotar(doc, frag):
            if frag:
                ids.setdefault(doc, set()).add(frag)

        def leer(nombre):
            try:
                return z.read(nombre).decode("utf-8", "replace")
            except KeyError:
                return ""

        nav = next((m for m in manif.values() if "nav" in m["props"]), None)
        if nav and nav["ruta"].lower().endswith((".xhtml", ".html", ".htm")):
            texto_nav = leer(nav["ruta"])
            for mnav in re.finditer(r"<nav\b[^>]*>.*?</nav\s*>", texto_nav, re.I | re.S):
                bloque = mnav.group(0)
                cabeza = re.match(r"<nav\b[^>]*>", bloque, re.I).group(0)
                if not re.search(r"page-list|doc-pagelist", cabeza, re.I):
                    continue
                for ma in re.finditer(r"<a\b[^>]*>", bloque, re.I):
                    mh = re.search(r"""href\s*=\s*(?:"([^"]*)"|'([^']*)')""", ma.group(0), re.I)
                    if mh:
                        anotar(*_resolver_href_pagina(nav["ruta"], mh.group(1) or mh.group(2) or ""))
        ncx = (manif.get(toc_id) or {}).get("ruta") if toc_id else None
        if not ncx:
            ncx = next((m["ruta"] for m in manif.values() if "ncx" in m["tipo"] or m["ruta"].lower().endswith(".ncx")), None)
        if ncx:
            texto_ncx = leer(ncx)
            for mp in re.finditer(r"<pageList\b.*?</pageList\s*>", texto_ncx, re.I | re.S):
                for mc in re.finditer(r"<content\b[^>]*>", mp.group(0), re.I):
                    ms = re.search(r"""src\s*=\s*(?:"([^"]*)"|'([^']*)')""", mc.group(0), re.I)
                    if ms:
                        anotar(*_resolver_href_pagina(ncx, ms.group(1) or ms.group(2) or ""))
        # EPUB2 books may carry the printed page map in the package instead of the NCX.
        for mp in raiz.iter():
            if mp.tag.endswith("}page-map") or mp.tag == "page-map":
                for pg in mp:
                    if (pg.tag.endswith("}page") or pg.tag == "page") and pg.get("href"):
                        anotar(*_resolver_href_pagina(opf, pg.get("href")))
        cuentas = {}
        for doc in caps:
            n = 1
            if doc.lower().endswith((".xhtml", ".html", ".htm")):
                datos = leer(doc)
                if datos:
                    n = len(dividir_html_paginas(datos, ids.get(doc)))
            cuentas[doc] = n
    res = {"caps": caps, "ids": ids, "cuentas": cuentas}
    with _PAGINAS_EPUB_LOCK:
        if len(_PAGINAS_EPUB) >= 6:
            _PAGINAS_EPUB.pop(next(iter(_PAGINAS_EPUB)))
        _PAGINAS_EPUB[clave] = res
    return res


def _mobi_trailing_size(raw):
    """MOBI text records end with backwards-encoded trailing entries. Returns the size of the last one."""
    n = 0
    for b in raw[-4:]:
        if b & 0x80:
            n = 0
        n = (n << 7) | (b & 0x7f)
    return n


def _mobi_palmdoc(raw):
    """Decompress a PalmDOC FLM record."""
    out = bytearray()
    i, n = 0, len(raw)
    while i < n:
        c = raw[i]
        i += 1
        if c == 0 or 9 <= c <= 0x7f:
            out.append(c)
        elif c <= 8:
            out += raw[i:i + c]
            i += c
        elif c <= 0xbf:
            if i >= n:
                break
            c = (c << 8) | raw[i]
            i += 1
            dist = (c >> 3) & 0x7ff
            length = (c & 7) + 3
            if not dist or dist > len(out):
                out += b"\x00" * length
            else:
                for _ in range(length):
                    out.append(out[-dist])
        else:
            out.append(32)
            out.append(c ^ 0x80)
    return bytes(out)


def _mobi_quitar_css_suelto(p):
    """Some KF8 files leave CSS rules as plain text (outside any <style>).
    Only text nodes that contain declaration blocks that look like CSS are cleaned."""
    regla = re.compile(r"(?:[^{}<>]+\{[^{}]*:[^{}]*\})\s*")

    def limpiar(m):
        t = m.group(0)
        return regla.sub("", t) if "{" in t and "}" in t else t

    return re.sub(r"(?s)(?<=>)[^<]+", limpiar, p)


def _mobi_limpiar_marcado(texto):
    """Turn old MOBI/KF8 markup into safe, self-contained HTML that reads well in the iframe."""
    import html as H
    t = texto.replace("\x00", "")
    # Page breaks (MOBI6) or concatenated KF8 fragments give natural reading pages.
    brk = re.compile(r"<\s*mbp:pagebreak\b[^>]*>\s*(?:</\s*mbp:pagebreak\s*>)?", re.I)
    if brk.search(t):
        partes = brk.split(t)
    else:
        partes = re.split(r"</html\s*>", t, flags=re.I)
        if len(partes) < 3:
            partes = [t]
    salida = []
    for p in partes:
        p = re.sub(r"<\?xml[^>]*>", "", p, flags=re.I)
        p = re.sub(r"<head\b[^>]*>.*?</head\s*>", "", p, flags=re.I | re.S)
        p = re.sub(r"<guide\b[^>]*>.*?</guide\s*>", "", p, flags=re.I | re.S)
        p = re.sub(r"<(script|style)\b[^>]*>.*?</\1\s*>", "", p, flags=re.I | re.S)
        p = _mobi_quitar_css_suelto(p)
        p = re.sub(r"</?(?:html|body|guide|mbp:pagebreak)\b[^>]*>", "", p, flags=re.I)
        p = re.sub(r"<(?:link|meta)\b[^>]*>", "", p, flags=re.I)
        # Old <img recindex="00001"> and KF8 <image xlink:href="kindle:embed:0001">.
        def img_rec(m):
            tag = m.group(0)
            mm = re.search(r'recindex\s*=\s*"?0*(\d+)"?', tag, re.I)
            return f'<img src="img/{mm.group(1)}" alt="">' if mm else ""
        p = re.sub(r"<img\b[^>]*recindex[^>]*>", img_rec, p, flags=re.I)
        def img_embed(m):
            tag = m.group(0)
            mm = re.search(r"kindle:embed:0*(\d+)", tag, re.I)
            return f'<img src="img/{mm.group(1)}" alt="">' if mm else ""
        p = re.sub(r"<img\b[^>]*kindle:embed[^>]*>", img_embed, p, flags=re.I)
        p = re.sub(r"<image\b[^>]*kindle:embed[^>]*>", img_embed, p, flags=re.I)
        # Flow references (KF8 internal CSS/SVG) cannot be resolved from here: drop broken tags.
        p = re.sub(r"<(?:img|image)\b[^>]*kindle:(?:flow|embed)[^>]*>", "", p, flags=re.I)
        p = re.sub(r"\s(?:aid|filepos|recindex)\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+)", "", p, flags=re.I)
        p = re.sub(r"\son\w+\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+)", "", p, flags=re.I)
        p = p.strip()
        visible = re.sub(r"<[^>]*>", "", p)
        visible = re.sub(r"&(?:nbsp|#0*160|#x0*a0);", "", visible, flags=re.I)
        visible = re.sub(r"[\s\u00a0\u200b\ufeff]+", "", visible)
        if visible or re.search(r"<img\b", p, re.I):
            salida.extend(dividir_html_fragmento(p))
    if not salida:
        salida = [re.sub(r"<[^>]+>", " ", t)]
    return salida


_MOBI_CACHE = {}


def _mobi_documento(ruta):
    """Parse a MOBI/AZW/AZW3/PRC file: chapters (HTML) plus the image record table."""
    st = os.stat(ruta)
    clave = (ruta, st.st_size, st.st_mtime)
    if clave in _MOBI_CACHE:
        return _MOBI_CACHE[clave]
    with open(ruta, "rb") as fh:
        datos = fh.read()
    if len(datos) < 86 or datos[60:68] not in (b"BOOKMOBI", b"TEXtREAd"):
        raise RuntimeError("That file isn't a readable MOBI/AZW book.")
    n = int.from_bytes(datos[76:78], "big")
    if n < 1 or len(datos) < 78 + 8 * n:
        raise RuntimeError("The book is incomplete or corrupt.")
    offs = [int.from_bytes(datos[78 + 8 * i:82 + 8 * i], "big") for i in range(n)] + [len(datos)]
    if any(offs[i] > offs[i + 1] for i in range(n)):
        raise RuntimeError("The book is incomplete or corrupt.")
    r0 = datos[offs[0]:offs[1]]
    if len(r0) < 16:
        raise RuntimeError("The book is incomplete or corrupt.")
    compresion = int.from_bytes(r0[0:2], "big")
    largo_texto = int.from_bytes(r0[4:8], "big")
    n_texto = int.from_bytes(r0[8:10], "big")
    cifrado = int.from_bytes(r0[12:14], "big")
    if cifrado:
        raise RuntimeError("This book has DRM and can't be read here.")
    codificacion, primera_imagen = "cp1252", None
    multibyte, trailers = False, 0
    mobi = r0[16:]
    if mobi[:4] == b"MOBI" and len(mobi) >= 0x64:
        largo_cab = int.from_bytes(mobi[4:8], "big")
        version = int.from_bytes(mobi[20:24], "big")
        codificacion = "utf-8" if int.from_bytes(mobi[12:16], "big") == 65001 else "cp1252"
        primera_imagen = int.from_bytes(mobi[92:96], "big")
        if largo_cab >= 0xE4 and version >= 5 and len(mobi) >= 0xE4:
            flags = int.from_bytes(mobi[0xE2:0xE4], "big")
            multibyte = bool(flags & 1)
            trailers = bin(flags >> 1).count("1")
    if compresion not in (0, 1, 2):
        raise RuntimeError("This MOBI uses a compression format that isn't supported here yet.")
    partes_txt = []
    for i in range(1, min(n_texto, n - 1) + 1):
        raw = datos[offs[i]:offs[i + 1]]
        for _ in range(trailers):
            k = _mobi_trailing_size(raw)
            if 0 < k <= len(raw):
                raw = raw[:-k]
        if multibyte and raw:
            raw = raw[:-((raw[-1] & 3) + 1)]
        partes_txt.append(raw if compresion in (0, 1) else _mobi_palmdoc(raw))
    texto = b"".join(partes_txt)
    if 0 < largo_texto <= len(texto):
        texto = texto[:largo_texto]
    crudo = texto.decode(codificacion, "replace")
    caps = _mobi_limpiar_marcado(crudo)
    doc = {"capitulos": caps, "offs": offs, "primera_imagen": primera_imagen, "n": n}
    if len(_MOBI_CACHE) >= 6:
        _MOBI_CACHE.pop(next(iter(_MOBI_CACHE)))
    _MOBI_CACHE[clave] = doc
    return doc


def _mobi_imagen(ruta, indice):
    doc = _mobi_documento(ruta)
    first, offs = doc.get("primera_imagen"), doc["offs"]
    if first is None or indice < 1:
        return None, None
    k = first + indice - 1
    if k < 1 or k >= len(offs) - 1:
        return None, None
    with open(ruta, "rb") as fh:
        fh.seek(offs[k])
        datos = fh.read(offs[k + 1] - offs[k])
    return datos, _tipo_imagen(datos) or "application/octet-stream"


def info_lector(i):
    """Which reader type to use and, for EPUB/CBZ/MOBI, the list of chapters or pages."""
    import zipfile
    import xml.etree.ElementTree as ET
    import posixpath
    ruta = ruta_de_id(i)
    ext = tipo_real(ruta)
    if ext in ("pdf", "txt", "imagen", "html", "fb2"):
        return {"tipo": ext}
    if ext == "mobi":
        caps = _mobi_documento(ruta)["capitulos"]
        return {"tipo": "mobi", "capitulos": [f"_mobi/{n}" for n in range(len(caps))],
                "paginas": [[f"_mobi/{n}", 0] for n in range(len(caps))]}
    if ext == "epub":
        idx = _indice_epub_paginas(ruta)
        paginas = [[doc, k] for doc in idx["caps"] for k in range(idx["cuentas"].get(doc, 1))]
        return {"tipo": "epub", "capitulos": idx["caps"], "paginas": paginas}
    if ext == "cbz":
        with zipfile.ZipFile(ruta) as z:
            pags = sorted((n for n in z.namelist() if n.rsplit(".", 1)[-1].lower() in IMAGENES), key=lambda n: [
                int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", n)])
        return {"tipo": "cbz", "paginas": pags}
    return {"tipo": "otro"}


def parte_de_libro(i, interno, tam_letra=100, oscuro=False, pagina=None):
    """A file inside an EPUB/CBZ/MOBI. HTML gets styling added (font size, dark mode)."""
    import zipfile
    ruta = ruta_de_id(i)
    es_mobi = False
    if tipo_real(ruta) == "mobi":
        es_mobi = True
        doc = _mobi_documento(ruta)
        if interno.startswith("_mobi/img/"):
            try:
                idx = int(interno.rsplit("/", 1)[-1])
            except ValueError:
                return None, None
            return _mobi_imagen(ruta, idx)
        if not interno.startswith("_mobi/"):
            return None, None
        try:
            n = int(interno.split("/", 1)[1])
            datos = doc["capitulos"][n].encode("utf-8")
        except (ValueError, IndexError):
            return None, None
        interno = "capitulo.xhtml"
    else:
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
                  "p{margin:0 0 1em}h1,h2,h3{line-height:1.25}font[size='7']{font-size:1.7em}font[size='6']{font-size:1.45em}"
                  + ("html,body{background:#15171c !important;color:#dcdcdc !important}a{color:#8ab4f8 !important}"
                     "*{background-color:transparent !important;color:inherit !important}" if oscuro else "") + "</style>")
        texto = datos.decode("utf-8", "replace")
        if not es_mobi and pagina is not None:
            idx = _indice_epub_paginas(ruta)
            pags = dividir_html_paginas(texto, idx["ids"].get(interno))
            if not 0 <= pagina < len(pags):
                return None, None
            texto = pags[pagina]
        if interno == "capitulo.xhtml":
            texto = f"<!doctype html><html><head><meta charset='utf-8'>{estilo}</head><body>{texto}</body></html>"
        else:
            m = re.search(r"</head\s*>", texto, re.I)
            texto = texto[:m.start()] + estilo + texto[m.start():] if m else estilo + texto
        datos = texto.encode("utf-8")
        # MOBI markup is HTML (often not well-formed XML): serve it as HTML so the
        # browser doesn't reject the chapter with an XML parse error.
        tipo = "text/html; charset=utf-8" if es_mobi else tipo + "; charset=utf-8"
    return datos, tipo


def abrir_archivo(ruta, carpeta):
    """Opens a downloaded book (or its folder). Only paths that came from mis_libros(), and only reading formats."""
    ruta = os.path.normpath(ruta)
    if ruta not in _MIS["rutas"]:
        _mis_libros(rapido=True)
        if ruta not in _MIS["rutas"]:
            raise RuntimeError("That file isn't one of your books.")
    if not os.path.exists(ruta):
        raise RuntimeError("The file isn't on disk yet (still downloading?).")
    if not carpeta and ruta.rsplit(".", 1)[-1].lower() not in LEIBLES:
        raise RuntimeError("For safety I only open book formats; use “Show in folder”.")
    import subprocess
    if sys.platform.startswith("win"):
        if carpeta:
            subprocess.Popen(["explorer", "/select,", ruta])
        else:
            os.startfile(ruta)  # noqa: S606 - the user asked for it with the button
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", ruta] if carpeta else ["open", ruta])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(ruta) if carpeta else ruta])


# ----------------------------------------------------------------------------- HTTP local

_LOGO_SVG = ("%3Csvg%20xmlns%3D%22http%3A//www.w3.org/2000/svg%22%20viewBox%3D%220%200%2064%2064%22%3E"
             "%3Crect%20x%3D%2242%22%20y%3D%2241%22%20width%3D%2217%22%20height%3D%228%22%20rx%3D%221.5%22%20fill%3D%22%2310b981%22/%3E"
             "%3Cg%20transform%3D%22rotate%28-20%2019%2049%29%22%3E%3Crect%20x%3D%2212%22%20y%3D%2223%22%20width%3D%2210%22%20height%3D%2226%22%20rx%3D%221.5%22%20fill%3D%22%233b82f6%22/%3E%3C/g%3E"
             "%3Crect%20x%3D%2226%22%20y%3D%229%22%20width%3D%2213%22%20height%3D%2240%22%20rx%3D%221.8%22%20fill%3D%22%23f59e0b%22/%3E"
             "%3Crect%20x%3D%224%22%20y%3D%2249%22%20width%3D%2256%22%20height%3D%226%22%20rx%3D%222%22%20fill%3D%22%23a16207%22/%3E%3C/svg%3E")


def _pagina_login(error="", next_url="/", usuario="", codigo=200):
    """Standalone login page (same glass look as the app, works on phones and as an installed PWA)."""
    e = html.escape
    error_html = f'<p class="err" role="alert">{e(error)}</p>' if error else ""
    return f"""<!DOCTYPE html>
<!-- The Unburned · SPDX-License-Identifier: AGPL-3.0-or-later -->
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Sign in · The Unburned</title>
<meta name="theme-color" content="#eef2fa" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#070b14" media="(prefers-color-scheme: dark)">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Unburned">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" href="/pwa/apple-touch-icon.png">
<link rel="icon" type="image/png" sizes="32x32" href="/pwa/favicon-32.png">
<link rel="icon" type="image/png" sizes="192x192" href="/pwa/icon-192.png">
<style>
:root{{--fondo:#edf1f8;--papel:rgba(255,255,255,.72);--tinta:#162033;--suave:#586785;--linea:rgba(92,108,145,.16);
 --campo:rgba(255,255,255,.72);--campo-borde:rgba(88,105,140,.22);--azul:#2f6fed;--rojo:#b91c1c;--rojo-claro:#fee2e2;
 --sombra:0 18px 42px -20px rgba(31,49,95,.28),0 2px 8px rgba(31,49,95,.06)}}
@media (prefers-color-scheme:dark){{:root{{--fondo:#070b14;--papel:rgba(20,27,44,.72);--tinta:#e7edf9;--suave:#94a3bd;
 --linea:rgba(148,163,189,.16);--campo:rgba(20,27,44,.65);--campo-borde:rgba(148,163,189,.24);--azul:#5a91ff;
 --rojo:#f87171;--rojo-claro:rgba(248,113,113,.12);--sombra:0 18px 42px -20px rgba(0,0,0,.6),0 2px 8px rgba(0,0,0,.4)}}}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100dvh;display:flex;align-items:center;justify-content:center;padding:20px;
 font:15px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
 background:var(--fondo);color:var(--tinta);-webkit-font-smoothing:antialiased}}
.tarjeta{{width:100%;max-width:380px;background:var(--papel);border:1px solid var(--linea);border-radius:20px;
 padding:28px 26px 24px;box-shadow:var(--sombra);backdrop-filter:blur(18px) saturate(160%);-webkit-backdrop-filter:blur(18px) saturate(160%)}}
.cab{{display:flex;align-items:center;gap:11px;margin-bottom:6px}}
.cab i{{display:inline-block;width:36px;height:36px;flex:none;background:url("data:image/svg+xml,{_LOGO_SVG}") center/contain no-repeat}}
h1{{margin:0;font-size:21px;letter-spacing:-.3px}}
p.sub{{margin:0 0 18px;color:var(--suave);font-size:13.5px}}
label{{display:block;font-size:13px;font-weight:600;color:var(--suave);margin:12px 0 5px}}
input{{width:100%;padding:10px 12px;border:1px solid var(--campo-borde);border-radius:10px;background:var(--campo);
 color:inherit;font:inherit;font-size:16px}}
input:focus{{outline:none;border-color:var(--azul);box-shadow:0 0 0 4px rgba(47,111,237,.2)}}
button{{width:100%;margin-top:18px;padding:11px 16px;border:0;border-radius:10px;background:var(--azul);color:#fff;
 font:inherit;font-weight:700;font-size:15px;cursor:pointer}}
button:hover{{filter:brightness(1.06)}}
.err{{margin:14px 0 0;padding:9px 12px;border-radius:9px;background:var(--rojo-claro);color:var(--rojo);font-size:13.5px;font-weight:600}}
.pie{{margin-top:16px;color:var(--suave);font-size:12.5px;text-align:center}}
</style>
</head>
<body>
<main class="tarjeta">
  <div class="cab"><i aria-hidden="true"></i><h1>The Unburned</h1></div>
  <p class="sub">Sign in to use this copy of the app.</p>
  <form method="post" action="/login" autocomplete="on">
    <input type="hidden" name="next" value="{e(next_url)}">
    <label for="username">Username</label>
    <input id="username" name="username" type="text" value="{e(usuario)}" autocomplete="username" autocapitalize="none" autocorrect="off" spellcheck="false" required autofocus>
    <label for="password">Password</label>
    <input id="password" name="password" type="password" autocomplete="current-password" required>
    {error_html}
    <button type="submit">Sign in</button>
  </form>
  <p class="pie">Only on this app: there is no account system.</p>
</main>
</body>
</html>""".encode("utf-8")


class Local(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def responder(self, obj, codigo=200, tipo="application/json; charset=utf-8", cabeceras=None):
        datos = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(datos)))
        self.send_header("Cache-Control", "private, max-age=600" if tipo.startswith("image/") else "no-store")
        for k, v in (cabeceras or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(datos)

    def redirigir(self, destino, cabeceras=None):
        self.send_response(303)
        self.send_header("Location", destino)
        self.send_header("Content-Length", "0")
        for k, v in (cabeceras or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def pwa(self, camino):
        """Manifest, service worker and icons (whitelist: nothing else is exposed)."""
        nombre = PWA_RUTAS.get(camino) or camino[len("/pwa/"):]
        tipo = PWA_FICHEROS.get(nombre)
        ruta_pwa = os.path.join(PWA_DIR, nombre)
        if not tipo or not os.path.isfile(ruta_pwa):
            return self.responder({"error": "unknown route"}, 404)
        with open(ruta_pwa, "rb") as fh:
            datos = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(datos)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if nombre == "sw.js":
            self.send_header("Service-Worker-Allowed", "/")
        self.send_header("Cache-Control", "no-cache" if nombre in ("sw.js", "manifest.webmanifest", "manifest-dark.webmanifest") else "private, max-age=86400")
        self.end_headers()
        self.wfile.write(datos)

    def _cookie_sesion(self):
        import http.cookies
        crudo = self.headers.get("Cookie") or ""
        if not crudo:
            return ""
        try:
            c = http.cookies.SimpleCookie()
            c.load(crudo)
        except http.cookies.CookieError:
            return ""
        m = c.get(COOKIE_SESION)
        return m.value if m else ""

    def _host_permitido(self):
        h = (self.headers.get("Host") or "").strip().lower()
        h = h[1:].split("]")[0] if h.startswith("[") else h.rsplit(":", 1)[0]
        return h in ("127.0.0.1", "localhost", "::1") or h in os.environ.get("UNBURNED_ALLOWED_HOSTS", "").lower().split()

    def _basic_ok(self):
        h = self.headers.get("Authorization") or ""
        if not h.startswith("Basic "):
            return False
        try:
            u, _, c = base64.b64decode(h[6:]).decode("utf-8").partition(":")
        except Exception:  # noqa: BLE001
            u = c = ""
        return _credenciales_ok(u, c)

    def autorizado(self):
        """Password check: web session cookie, or HTTP Basic for scripts. No popup dialog."""
        if not ACCESO["clave"]:
            # Without a password we only answer on this computer, and only when called by one of its names: a website
            # can point its own domain to 127.0.0.1 and use the app as if it were part of that site.
            if self._host_permitido():
                return True
            self.close_connection = True
            self.responder({"error": "open the app at http://127.0.0.1"}, 403)
            return False
        if self._basic_ok():
            return True
        if _sesion_valida(self._cookie_sesion()):
            return True
        if (self.headers.get("Authorization") or "").startswith("Basic "):
            time.sleep(1)  # slows down anyone trying passwords with Basic auth
        return False

    def denegar(self):
        """Send a browser without session to the login page (navigation) or 401 JSON (API)."""
        if not ACCESO["clave"]:
            return  # host check already answered 403
        ruta = urllib.parse.urlparse(self.path).path
        accept = self.headers.get("Accept") or ""
        if "text/html" in accept or ruta in ("/", "/index.html"):
            destino = _destino_seguro(self.path)
            return self.redirigir("/login?next=" + urllib.parse.quote(destino, safe="/#?"))
        return self.responder({"error": "login required", "login": "/login"}, 401)

    def pagina_login(self, error="", next_url="/", usuario="", codigo=200):
        return self.responder(_pagina_login(error=error, next_url=next_url, usuario=usuario),
                              codigo=codigo, tipo="text/html; charset=utf-8")

    def cerrar_sesion(self):
        tok = self._cookie_sesion()
        if tok:
            SESIONES.pop(tok, None)
        cookie = f"{COOKIE_SESION}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
        return self.redirigir("/login" if ACCESO["clave"] else "/", {"Set-Cookie": cookie})

    def login_post(self, u):
        n = int(self.headers.get("Content-Length") or 0)
        crudo = self.rfile.read(n).decode("utf-8", "replace") if n > 0 else ""
        ctype = (self.headers.get("Content-Type") or "").lower()
        datos = {}
        if "application/json" in ctype:
            try:
                datos = json.loads(crudo or "{}") or {}
            except ValueError:
                datos = {}
        else:
            datos = {k: v[0] for k, v in urllib.parse.parse_qs(crudo, keep_blank_values=True).items()}
        usuario = str(datos.get("username") or datos.get("usuario") or "")
        clave = str(datos.get("password") or datos.get("clave") or "")
        next_url = _destino_seguro(datos.get("next") or "/")
        if not ACCESO["clave"]:
            return self.redirigir(next_url)
        if _credenciales_ok(usuario, clave):
            token = _crear_sesion()
            cookie = f"{COOKIE_SESION}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESION_TTL}"
            if "application/json" in ctype:
                return self.responder({"ok": True}, cabeceras={"Set-Cookie": cookie})
            return self.redirigir(next_url, {"Set-Cookie": cookie})
        time.sleep(1)  # slows down anyone trying passwords
        if "application/json" in ctype:
            return self.responder({"error": "wrong username or password"}, 401)
        return self.pagina_login(error="Wrong username or password.", next_url=next_url, usuario=usuario, codigo=401)

    def do_GET(self):
        self.path = ruta_interna(self.path)
        u = urllib.parse.urlparse(self.path)
        # Public routes: apparatus needed to render the login page and to install the PWA.
        if u.path == "/logout":
            return self.cerrar_sesion()
        if u.path in PWA_RUTAS or u.path.startswith("/pwa/"):
            return self.pwa(u.path)
        if u.path == "/login":
            if not ACCESO["clave"]:
                return self.redirigir(_destino_seguro((urllib.parse.parse_qs(u.query).get("next") or ["/"])[0]))
            if self.autorizado():
                return self.redirigir(_destino_seguro((urllib.parse.parse_qs(u.query).get("next") or ["/"])[0]))
            return self.pagina_login(next_url=_destino_seguro((urllib.parse.parse_qs(u.query).get("next") or ["/"])[0]))
        if not self.autorizado():
            return self.denegar()
        try:
            if u.path in ("/", "/index.html"):
                with open(os.path.join(AQUI, "ui.html"), "rb") as fh:
                    return self.responder(fh.read(), tipo="text/html; charset=utf-8")
            if u.path in PWA_RUTAS or u.path.startswith("/pwa/"):
                return self.pwa(u.path)
            if u.path == "/api/info":
                try:
                    info = remoto("/api/info", timeout=15)
                    info["server_ok"] = True
                except RuntimeError as e:
                    info = {"name": "The Unburned", "server_ok": False, "server_error": str(e)}
                info["local"] = True
                info["auth"] = bool(ACCESO["clave"])
                info["covers"] = True  # local app serves own covers and proxies the optional server
                info["remote_server"] = bool((config().get("server") or "").strip())
                info["community"] = comunidad_local() or bool(info.get("server_ok") and info.get("remote_server"))
                info["community_local"] = comunidad_local()
                info["site"] = (config().get("site") or "").rstrip("/")
                info["turnstile_key"] = (config().get("turnstile_key") or "").strip()
                # Legacy aliases for older clients.
                info.setdefault("servidor_ok", info.get("server_ok"))
                info.setdefault("servidor_error", info.get("server_error"))
                info.setdefault("servidor_remoto", info.get("remote_server"))
                info.setdefault("comunidad", info.get("community"))
                info.setdefault("comunidad_local", info.get("community_local"))
                return self.responder(info)
            if u.path.startswith("/api/portada_md5/"):
                md5_p = u.path.split("/")[3]
                # Embedded cover first, then Open Library by ISBN, then the optional server mirror.
                r = portada_md5(md5_p)
                if not r and (config().get("server") or "").strip() and md5_p.lower() in (_MIS.get("con_tapa") or {}):
                    threading.Thread(target=lambda: _sin_error(subir_tapa, md5_p), daemon=True).start()
                if not r:
                    return self.responder({"error": "no cover"}, 404)
                return self.responder(r[0], tipo=r[1])
            if u.path == "/api/portada_md5":
                r = obtener_portada((urllib.parse.parse_qs(u.query).get("u") or [""])[0])
                if not r:
                    return self.responder({"error": "no cover"}, 404)
                self.send_response(200)
                self.send_header("Content-Type", r[1])
                self.send_header("Content-Length", str(len(r[0])))
                self.send_header("Cache-Control", "max-age=2592000")
                self.end_headers()
                return self.wfile.write(r[0])
            if u.path.startswith("/api/portada_isbn/"):
                r = portada_isbn(urllib.parse.unquote(u.path[len("/api/portada_isbn/"):]))
                if not r:
                    return self.responder({"error": "no cover"}, 404)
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
            if u.path == "/api/semillas":
                qs = urllib.parse.parse_qs(u.query)
                md5s = []
                for key in ("md5", "md5s"):
                    for val in qs.get(key) or []:
                        md5s.extend(x.strip().lower() for x in str(val).split(",") if x.strip())
                md5s = list(dict.fromkeys(m for m in md5s if re.fullmatch(r"[0-9a-f]{32}", m)))[:60]
                try:
                    import catalog_torrent as _ct
                    return self.responder(_ct.seeders_for_md5s(md5s, datos=DATOS, cfg=config()))
                except Exception:  # noqa: BLE001
                    return self.responder({})
            if u.path == "/api/listas":
                return self.responder(leer_json("listas.json", {"quiero": {}, "no_quiero": {}}))
            if u.path == "/api/reglas":
                return self.responder(leer_json("reglas.json", {"incluir": [], "excluir": [], "siempre": [],
                                                                "excluir_adultos": False}))
            if u.path == "/api/drives":
                return self.responder(discos_externos())
            if u.path == "/api/config":
                c = config()
                c["server_key"] = "•••" if c.get("server_key") else ""
                return self.responder(c)
            if u.path == "/api/update":
                return self.responder(check_update(bool(urllib.parse.parse_qs(u.query).get("now"))))
            if u.path == "/api/tarea":
                return self.responder(TAREA.estado())
            if u.path == "/api/catalogo/estado":
                return self.responder(catalogo_manager().status())
            if u.path == "/api/catalogo/descubrir":
                return self.responder(catalogo_manager().discover_publishers())
            if u.path == "/api/catalogo/comprobar":
                m = catalogo_manager()
                if m.busy:
                    return self.responder({"ok": False, "checking": True, "error": "already checking"})
                threading.Thread(target=_sin_error, args=(m.refresh, True), daemon=True).start()
                return self.responder({"ok": True, "checking": True})
            if u.path == "/api/plan":
                plan = leer_json("plan.json", None)
                if not plan:
                    return self.responder({})
                viejo = plan.get("reglas") != reglas_finales()  # you changed rules or lists after calculating it
                return self.responder({"resumen": plan.get("resumen"), "creado": plan.get("creado"), "desactualizado": viejo,
                                       "auto": {k: v for k, v in plan_auto().items() if k != "current"},
                                       "torrents": [{k: v for k, v in x.items() if k not in ("claves", "libros")}
                                                    for x in plan["torrents"][:200]]})
            if u.path == "/api/piezas":
                import piece_engine as mp
                m = _MOTOR["m"]
                e = m.estado() if m else {"torrents": [], "subido_total": 0}
                e.update(disponible=mp.disponible(), encendido=m is not None, log=_MOTOR["log"][-50:],
                         carpeta=carpeta_piezas())
                return self.responder(e)
            if u.path == "/api/descargas":
                return self.responder(_descargas_motor())
            if u.path == "/api/adoptar":
                return self.responder(remoto(u.path + ("?" + u.query if u.query else ""), timeout=30))
            if u.path == "/api/mis_libros":
                q = urllib.parse.parse_qs(u.query)
                if q.get("status"):
                    return self.responder(estado_lista())
                return self.responder(lista_libros(bool(q.get("fresh"))), tipo="application/json; charset=utf-8")
            if u.path in ("/api/biblioteca_md5", "/api/library-md5"):
                est = {}
                for x in _de_motor():
                    k = (x.get("clave") or "").lower()
                    if re.fullmatch(r"[0-9a-f]{32}", k):
                        est[k] = "listo" if x.get("progreso", 1) >= 1 and x.get("estado") != "error" else ("error" if x.get("estado") == "error" else "bajando")
                return self.responder(est)
            if u.path.startswith("/api/tapa_md5/"):  # the cover your copy of that book carries, if you have it
                ruta_t = (_MIS.get("con_tapa") or {}).get(u.path.split("/")[3].lower())
                r = tapa_de_archivo(ruta_t) if ruta_t else None
                if not r:
                    return self.responder({"error": "no cover"}, 404)
                return self.responder(r[0], tipo=r[1])
            if u.path.startswith("/api/tapa_local/"):
                r = tapa_de_archivo(ruta_de_id(u.path.split("/")[3]))
                if not r:
                    return self.responder({"error": "no cover"}, 404)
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
                    return self.responder({"error": "unsupported format"}, 415)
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
                try:
                    pagina = int((q.get("p") or [None])[0])
                except (TypeError, ValueError):
                    pagina = None
                datos, tipo = parte_de_libro(i, urllib.parse.unquote(interno),
                                             float((q.get("t") or ["100"])[0]), (q.get("o") or ["0"])[0] == "1", pagina)
                if datos is None:
                    return self.responder({"error": "not in the book"}, 404)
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
            self.responder({"error": "unknown route"}, 404)
        except Exception as e:  # noqa: BLE001
            self.responder({"error": str(e)}, 502 if isinstance(e, RuntimeError) else 500)

    def do_POST(self):
        self.path = ruta_interna(self.path)
        u = urllib.parse.urlparse(self.path)
        if u.path == "/login":
            return self.login_post(u)
        if u.path == "/logout":
            return self.cerrar_sesion()
        if not self.autorizado():
            if ACCESO["clave"]:
                return self.responder({"error": "login required", "login": "/login"}, 401)
            return
        if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            return self.responder({"error": "request from another page"}, 403)  # another open site can't control your program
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
                reglas["excluir_adultos"] = bool(b.get("excluir_adultos"))
                guardar_json("reglas.json", reglas)
                return self.responder(reglas)
            if u.path == "/api/background":  # {"autostart": true/false} | {"action": "hide" | "quit"}
                if not _puede_fondo():
                    raise RuntimeError("Only on Windows and open on your own computer.")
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
                # Accept legacy config key aliases in request bodies.
                for legacy, english in CONFIG_ALIASES.items():
                    if legacy in b and english not in b:
                        b[english] = b[legacy]
                _MIS_PIEZAS["t"] = 0
                for k in CONFIG_DEF:
                    if k in b and not (k == "server_key" and b[k] == "•••"):
                        c[k] = b[k]
                c["site"] = str(c.get("site") or "").strip().rstrip("/")
                c["turnstile_key"] = str(c.get("turnstile_key") or "").strip()
                if c["site"] and not c["site"].startswith(("http://", "https://")):
                    raise ValueError("site: must start with http:// or https://")
                if (c.get("catalog_source") or "nostr") not in ("nostr", "http"):
                    raise ValueError("catalog_source: nostr or http")
                if not isinstance(c.get("catalog_publishers"), list):
                    raise ValueError("catalog_publishers must be a list")
                if not isinstance(c.get("catalog_relays"), list):
                    raise ValueError("catalog_relays must be a list")
                c["catalog_relays"] = [str(x).strip() for x in c["catalog_relays"] if str(x).strip()]
                for list_key in ("catalog_bootstrap", "catalog_trackers", "catalog_dht_nodes"):
                    value = c.get(list_key)
                    if isinstance(value, str):
                        value = [x.strip() for x in value.replace("\n", ",").split(",") if x.strip()]
                    if value is None:
                        value = []
                    if not isinstance(value, list):
                        raise ValueError(f"{list_key} must be a list")
                    c[list_key] = [str(x).strip() for x in value if str(x).strip()]
                if isinstance(c.get("catalog_nip65"), str):
                    c["catalog_nip65"] = c["catalog_nip65"].strip().lower() not in ("0", "false", "no", "off", "")
                c["catalog_nip65"] = bool(c.get("catalog_nip65", True))
                if isinstance(c.get("community_nip65"), str):
                    c["community_nip65"] = c["community_nip65"].strip().lower() not in ("0", "false", "no", "off", "")
                c["community_nip65"] = bool(c.get("community_nip65", True))
                raw_shards = c.get("catalog_shards")
                if isinstance(raw_shards, str):
                    raw_shards = [x for x in raw_shards.replace("\n", ",").replace(" ", ",").split(",") if x.strip()]
                if raw_shards is None:
                    raw_shards = []
                if not isinstance(raw_shards, list):
                    raise ValueError("catalog_shards must be a list")
                c["catalog_shards"] = [str(x).strip() for x in raw_shards if str(x).strip()]
                guardar_json("config.json", c)
                try:
                    mgr = catalogo_manager()
                    mgr.reconcile_trust()
                    if (c.get("catalog_source") or "nostr") == "nostr":
                        threading.Thread(target=_sin_error, args=(mgr.bootstrap,), daemon=True).start()
                    import catalog_torrent as ct
                    pubs_ahora = ct.load_trusted_publishers(c, DATOS)
                    if (c.get("catalog_source") or "nostr") != "http" and pubs_ahora:
                        threading.Thread(target=_sin_error, args=(mgr.refresh, True), daemon=True).start()
                except Exception:  # noqa: BLE001
                    pass
                inst = (leer_json("instalacion.json", {}) or {}).get("id")
                if "nickname_on_map" in b and inst and c.get("share_stats", False):
                    threading.Thread(target=_sin_error, args=(_avisar_piezas, inst), daemon=True).start()
                return self.responder({"ok": True})
            if u.path == "/api/carpetas":
                cs = leer_json("carpetas.json", [])
                c = os.path.normpath(str(b.get("carpeta") or "").strip().strip('"'))
                if b.get("accion") == "quitar":
                    cs = [x for x in cs if x != c]
                else:
                    if not os.path.isdir(c):
                        raise RuntimeError(f"Folder doesn't exist: {c}")
                    if c not in cs:
                        cs.append(c)
                guardar_json("carpetas.json", cs)
                return self.responder({"carpetas": cs})
            if u.path == "/api/renombrar":
                TAREA.empezar("Readable names", lambda t: renombrar_todo(t.escribir))
                return self.responder({"ok": True})
            if u.path == "/api/abrir":
                abrir_archivo(str(b.get("ruta") or ""), bool(b.get("carpeta")))
                return self.responder({"ok": True})
            if u.path == "/api/descargas/control":
                accion = str(b.get("accion") or "")
                h = str(b.get("btih") or "").lower()
                if accion in ("pausar", "reanudar"):
                    motor().pausar(h, accion == "pausar")
                elif accion == "borrar":
                    motor().borrar(h, md5=b.get("md5"), indice=b.get("indice"))
                    _MIS_PIEZAS["t"] = 0
                else:
                    raise RuntimeError("unknown action")
                return self.responder({"ok": True})
            if u.path == "/api/piezas/quitar":
                if b.get("todo"):
                    m = motor()
                    cs = leer_json("carpetas.json", [])
                    conocidas = {os.path.normpath(x) for x in cs}
                    quitados = 0
                    for h in list(m.trabajos):
                        carpeta = m.quitar(str(h).lower())
                        quitados += 1
                        if carpeta and os.path.isdir(carpeta):  # the books stay: keep them in "My books"
                            p = os.path.normpath(carpeta)
                            if p not in conocidas:
                                cs.append(p)
                                conocidas.add(p)
                    if cs:
                        guardar_json("carpetas.json", cs)
                    _MIS_PIEZAS["t"] = 0
                    return self.responder({"ok": True, "quitados": quitados})
                carpeta = motor().quitar(str(b.get("btih") or "").lower())
                _MIS_PIEZAS["t"] = 0
                if carpeta and os.path.isdir(carpeta):  # the books stay: keep them in "My books"
                    cs = leer_json("carpetas.json", [])
                    if os.path.normpath(carpeta) not in [os.path.normpath(x) for x in cs]:
                        guardar_json("carpetas.json", cs + [os.path.normpath(carpeta)])
                return self.responder({"ok": True, "carpeta": carpeta})
            if u.path == "/api/plan/auto":
                plan_auto(on=bool(b.get("on")), state="downloading" if b.get("on") else "stopped", moved=time.time())
                return self.responder({"ok": True})
            if u.path in ("/api/catalogo/comprobar", "/api/catalog/check", "/api/catalog/refresh"):
                m = catalogo_manager()
                if m.busy:
                    return self.responder({"ok": False, "checking": True, "error": "already checking"})
                threading.Thread(target=_sin_error, args=(m.refresh, True), daemon=True).start()
                return self.responder({"ok": True, "checking": True})
            if u.path == "/api/catalogo/confiar":
                import catalog_torrent as ct
                try:
                    pub = ct.normalize_publisher({
                        "pubkey_hex": b.get("pubkey_hex"), "npub": b.get("npub"),
                        "label": str(b.get("label") or "").strip()[:80],
                    })
                except Exception as exc:  # noqa: BLE001
                    raise ValueError("npub or 64-hex public key required") from exc
                if not ct.trust_publisher_file(DATOS, pub):
                    raise ValueError("could not save publisher trust")
                m = catalogo_manager()
                m.reconcile_trust()
                if (config().get("catalog_source") or "nostr") != "http":
                    threading.Thread(target=_sin_error, args=(m.refresh, True), daemon=True).start()
                return self.responder({"ok": True, "publisher": pub})
            if u.path == "/api/catalogo/desconfiar":
                import catalog_torrent as ct
                try:
                    pub = ct.normalize_publisher({
                        "pubkey_hex": b.get("pubkey_hex"), "npub": b.get("npub"),
                    })
                except Exception as exc:  # noqa: BLE001
                    raise ValueError("npub or 64-hex public key required") from exc
                removed = ct.untrust_publisher_file(DATOS, pub)
                raw_cfg = leer_json("config.json", {})
                if isinstance(raw_cfg, dict) and isinstance(raw_cfg.get("catalog_publishers"), list):
                    kept = []
                    for item in raw_cfg["catalog_publishers"]:
                        try:
                            if ct.normalize_publisher(item)["pubkey_hex"] == pub["pubkey_hex"]:
                                removed = True
                                continue
                        except Exception:  # noqa: BLE001
                            pass
                        kept.append(item)
                    if len(kept) != len(raw_cfg["catalog_publishers"]):
                        raw_cfg["catalog_publishers"] = kept
                        guardar_json("config.json", raw_cfg)
                m = catalogo_manager()
                m.reconcile_trust()
                still = any(p["pubkey_hex"] == pub["pubkey_hex"]
                            for p in ct.load_trusted_publishers(config(), DATOS))
                return self.responder({"ok": True, "removed": removed, "still_trusted": still})
            if u.path == "/api/plan":
                TAREA.empezar("Calculate plan", lambda t: tarea_plan(t, bool(b.get("contenedores"))))
                return self.responder({"ok": True})
            if u.path in ("/api/descargar_libro", "/api/download-book"):
                md5 = str(b.get("md5") or "").strip().lower()
                if not re.fullmatch(r"[0-9a-f]{32}", md5):
                    raise ValueError("invalid md5")
                TAREA.empezar("Download book", lambda t: tarea_descargar_libro(t, md5))
                return self.responder({"ok": True, "tarea": "Download book", "md5": md5})
            if u.path == "/api/descargar":
                nombre = "Download books"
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
                TAREA.empezar("Donate space", lambda t: tarea_donar(t, float(b.get("gb") or 0), auto=bool(b.get("auto"))))
                return self.responder({"ok": True})
            if u.path == "/api/sembrar":
                return self.responder(sembrar_completo(b.get("magnet") or "", b.get("btih") or ""))
            if u.path == "/api/inventario":
                TAREA.empezar("Inventory", lambda t: tarea_inventario(t, b.get("carpeta", "")))
                return self.responder({"ok": True})
            if u.path == "/api/tarea/parar":
                TAREA.parar.set()
                return self.responder({"ok": True})
            self.responder({"error": "unknown route"}, 404)
        except Exception as e:  # noqa: BLE001
            self.responder({"error": str(e)}, 400 if isinstance(e, (ValueError, KeyError)) else 500)


# ---------------------------------------------------------------- background and Windows startup
CLAVE_ARRANQUE = os.environ.get("UNBURNED_RUN_KEY") or r"Software\Microsoft\Windows\CurrentVersion\Run"
PROCESO = {"srv": None, "puerto": 8765, "fondo": False, "local": False}


def _orden_fondo():
    """How this same program opens without a window or browser."""
    yo = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, os.path.abspath(__file__)]
    return yo + ["--background"] + (["--port", str(PROCESO["puerto"])] if PROCESO["puerto"] != 8765 else [])


def _puede_fondo():
    return sys.platform == "win32" and PROCESO["local"]


def arranca_solo(poner=None):
    """Does it open when signing in to Windows? With poner=True/False it changes it (only for your user, no admin rights)."""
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
    """Another copy of the program, without a window. If this one is already open, the other waits for it to close."""
    import subprocess
    # PYINSTALLER_RESET_ENVIRONMENT: so the .exe copy uses its own temp folder, not this one's
    subprocess.Popen(_orden_fondo() + ["--detached"], cwd=CASA, env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=subprocess.CREATE_NO_WINDOW)


def terminar():
    threading.Timer(0.5, PROCESO["srv"].shutdown).start()  # gives the page time to respond


# ------------------------------------------------------------------------------------------- updates
REPO = (os.environ.get("UNBURNED_REPO") or "").rstrip("/")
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
    if not REPO:
        return {"current": VERSION, "off": True}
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
    if not REPO:
        raise RuntimeError("Update checks are disabled: UNBURNED_REPO is not set.")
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
    """Is a copy already serving? On Windows two programs can bind the same port without an error."""
    with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", puerto), 1):
        return True
    return False


def iniciar(puerto=8765, abrir=True, host="127.0.0.1", fondo=False, updated=False):
    fa.salida_utf8()
    os.makedirs(DATOS, exist_ok=True)
    if host not in ("127.0.0.1", "localhost", "::1") and not ACCESO["clave"]:
        sys.exit("To open Unburned to other machines, set a username and password (--user/--password or "
                 "UNBURNED_USUARIO/UNBURNED_CLAVE): anyone could control your Unburned.")
    url = f"http://127.0.0.1:{puerto}/"
    limite = time.time() + (90 if updated else 40 if fondo else 0)
    while True:
        try:
            if _ya_abierto(puerto):
                raise OSError("already open")
            srv = ThreadingHTTPServer((host, puerto), Local)
            break
        except OSError:
            if time.time() < limite:  # the windowed copy is still closing
                time.sleep(0.5)
                continue
            # Already open (double-click again): just open the browser.
            print(f"Unburned was already open at {url}")
            if abrir:
                webbrowser.open(url)
            return
    srv.daemon_threads = True
    PROCESO.update(srv=srv, puerto=puerto, fondo=fondo, local=host in ("127.0.0.1", "localhost", "::1"))
    if os.path.exists(os.path.join(ruta("piezas"), "piezas.json")):
        # there were piece books: keep downloading and sharing them
        try:
            motor()
        except Exception as e:  # noqa: BLE001
            print(f"Piece engine: {e}")
    try:
        threading.Thread(target=catalogo_manager().loop, daemon=True).start()
    except Exception as e:  # noqa: BLE001
        print(f"Catalog: {e}")
    try:
        if comunidad_local() and cn._relays(config()):
            threading.Thread(target=cn.sync_loop, args=(DATOS, config), daemon=True).start()
    except Exception as e:  # noqa: BLE001
        print(f"Community: {e}")
    threading.Thread(target=_remove_old_exe, daemon=True).start()
    print(f"Open at {url}  (close this window to exit)")
    if abrir:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    with contextlib.suppress(KeyboardInterrupt):
        srv.serve_forever()
    if _MOTOR["m"]:
        _MOTOR["m"].cerrar()


def main():
    ap = argparse.ArgumentParser(description="The Unburned (independent project): choose and download only what you want from public book torrents")
    ap.add_argument("--port", dest="puerto", type=int, default=8765, metavar="PORT",
                    help="Local port for the web interface (default: 8765)")
    ap.add_argument("--puerto", dest="puerto", type=int, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    ap.add_argument("--no-browser", dest="no_abrir", action="store_true",
                    help="Do not open the browser automatically")
    ap.add_argument("--no-abrir", dest="no_abrir", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    ap.add_argument("--background", dest="fondo", action="store_true", help="Windows: no window or browser")
    ap.add_argument("--fondo", dest="fondo", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    ap.add_argument("--detached", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--updated", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--host", default=os.environ.get("UNBURNED_HOST", "127.0.0.1"),
                    help="0.0.0.0 to use it from other machines (asks for username and password)")
    ap.add_argument("--user", dest="usuario", default=None, metavar="USER")
    ap.add_argument("--usuario", dest="usuario", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    ap.add_argument("--password", dest="clave", default=None, metavar="PASSWORD")
    ap.add_argument("--clave", dest="clave", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.clave is not None:
        ACCESO["usuario"], ACCESO["clave"] = a.usuario or "unburned", a.clave
    if a.fondo and not a.detached and sys.platform == "win32":
        PROCESO["puerto"] = a.puerto
        return abrir_en_fondo()
    migrar_datos()
    threading.Thread(target=_latidos, daemon=True).start()
    threading.Thread(target=_follow_plan, daemon=True).start()
    threading.Thread(target=_vigilar_donacion, daemon=True).start()
    threading.Timer(4, lambda: _sin_error(lista_libros)).start()  # list "My books" before you go in
    iniciar(a.puerto, not (a.no_abrir or a.fondo), a.host, a.detached, a.updated)


def _del_motor():
    """What you share with the built-in engine: [(btih, books, bytes)]."""
    m = _MOTOR["m"]
    return m.totales() if m else []


def _cuanto_comparto():
    mio = _del_motor()
    return {"books": sum(x[1] for x in mio), "bytes": sum(x[2] for x in mio), "torrents": len(mio)}


def _mandar_verificados(inst):
    """Anonymous (install id, not your nickname): "these files are intact". Only new ones."""
    nuevos = sorted(set(_MIS.get("verificados") or ()) - set(leer_json("verificados_enviados.json", [])))
    for i in range(0, len(nuevos), 2000):
        comunidad("/api/c/verify", {"instalacion": inst, "md5s": nuevos[i:i + 2000]})
        guardar_json("verificados_enviados.json", sorted(set(leer_json("verificados_enviados.json", [])) | set(nuevos[i:i + 2000])))


def _sin_error(f, *a):
    try:
        return f(*a)
    except Exception:  # noqa: BLE001 (in the background: never crash anything)
        return None


def subir_tapa(md5):
    """If the catalog has no cover for a book you have, it sends the one the file itself carries.
    Only the image and md5, no personal data. Only if you turned on share_stats."""
    import base64
    md5 = (md5 or "").lower()
    ruta_l = (_MIS.get("con_tapa") or {}).get(md5)
    if not ruta_l or not config().get("share_stats", False) or not (config().get("server") or "").strip():
        return None
    r = tapa_de_archivo(ruta_l)
    if not r or len(r[0]) > 6_000_000:
        return None
    res = remoto("/api/cover-upload", {"md5": md5, "imagen": base64.b64encode(r[0]).decode()}, timeout=60).get("resultado")
    cache = os.path.join(ruta("portadas"), "md5_" + md5)
    if res == "guardada" and os.path.exists(cache) and not os.path.getsize(cache):
        os.remove(cache)  # next time it's requested from the server again, which now has it
    return res


def _mandar_portadas():
    """Little by little (40 per round): covers the catalog lacks, taken from your books."""
    if not (config().get("server") or "").strip():
        return
    hechas = set(leer_json("portadas_enviadas.json", []))
    pendientes = [m for m in (_MIS.get("con_tapa") or {}) if m not in hechas][:40]
    for m in pendientes:
        if portada_servidor(m) is None:  # the server doesn't have it (and already searched the web)
            try:
                subir_tapa(m)
            except RuntimeError:
                break
        hechas.add(m)
    if pendientes:
        guardar_json("portadas_enviadas.json", sorted(hechas))


def _latido_guardian():
    """Only if you have a nickname and turned on "show me on the ranking": which torrents you share (infohash and bytes)."""
    if not _token_comunidad() or not comunidad("/api/c/me").get("ranking"):
        return
    ts = [{"hash": h, "completed": n} for h, _, n in _del_motor()]
    libros = len(_MIS.get("verificados") or ())
    comunidad("/api/c/guardian", {"torrents": [[t["hash"], int(t.get("completed") or 0)] for t in ts], "books": libros})


def _latidos():
    """Anonymous heartbeat so the project knows how many people share and how much. Only if you turned it on (share_stats)."""
    import secrets
    time.sleep(120)
    while True:
        try:
            if config().get("share_stats", False):
                inst = leer_json("instalacion.json", {}) or {}
                if not inst.get("id"):
                    inst = {"id": secrets.token_hex(16)}
                    guardar_json("instalacion.json", inst)
                # each notice on its own: if one fails, the others are still sent
                _sin_error(lambda: remoto("/api/heartbeat", dict(_cuanto_comparto(), id=inst["id"], version=VERSION), timeout=30))
                _mandar_verificados(inst["id"])
                _mandar_portadas()
                _sin_error(_avisar_bloques, inst["id"])
                _sin_error(_avisar_piezas, inst["id"])
            if config().get("readable_names", True):
                _sin_error(renombrar_motor, _log_motor)  # the ones left unnamed due to no connection
        except Exception:  # noqa: BLE001  no network: try again next time
            pass
        with contextlib.suppress(Exception):
            _latido_guardian()
        time.sleep(1800)


if __name__ == "__main__":
    main()
