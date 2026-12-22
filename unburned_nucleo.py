#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
unburned_nucleo.py - Núcleo de Unburned: de los torrents públicos de libros, baja SOLO lo que te interesa.

Unburned es un proyecto independiente de la comunidad. No forma parte de Anna's Archive ni de
ninguna biblioteca; solo usa los metadatos y la lista de torrents que esas bibliotecas publicaron.

Lo usa el programa (unburned.py) para: hablar con qBittorrent, meter el plan que calcula el
servidor (solo los archivos elegidos), validar reglas e inventariar lo que tienes.

Solo biblioteca estándar. Para catálogos .zst:  pip install zstandard
(o tener el programa `zstd` en el PATH).
"""
import argparse
import csv
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import http.cookiejar

# ----------------------------------------------------------------------------- constantes

COLS = ["md5", "tipo", "anio", "idiomas", "extension", "tamano", "titulo", "autor",
        "editorial", "edicion", "isbn13", "colecciones", "torrents", "aacids"]
I = {c: n for n, c in enumerate(COLS)}

TIPOS = {
    "book_nonfiction": "Libro no ficción", "book_fiction": "Libro ficción",
    "book_unknown": "Libro (sin clasificar)", "book_comic": "Cómic / manga",
    "magazine": "Revista", "standards_document": "Norma técnica",
    "musical_score": "Partitura", "journal_article": "Artículo académico",
    "audiobook": "Audiolibro", "other": "Otro",
}
ALIAS_TIPO = {
    "no_ficcion": "book_nonfiction", "noficcion": "book_nonfiction", "ficcion": "book_fiction",
    "libro": "book_unknown", "comic": "book_comic", "comics": "book_comic", "manga": "book_comic",
    "revista": "magazine", "revistas": "magazine", "norma": "standards_document",
    "partitura": "musical_score", "articulo": "journal_article", "articulos": "journal_article",
    "audiolibro": "audiobook", "otro": "other",
}

MD5_RE = re.compile(r"(?<![0-9a-f])([0-9a-f]{32})(?![0-9a-f])", re.I)
AACID_RE = re.compile(r"(aacid__[A-Za-z0-9_]+__\d{8}T\d{6}Z__[A-Za-z0-9_]+)")

# Torrents donde los libros van dentro de .tar/.zip: no se pueden elegir sueltos.
# (Los zlib antiguos «pilimi-zlib-…» NO: traen archivos sueltos nombrados con el id de zlib.)
CONTENEDORES = ("managed_by_aa/zlib/pilimi-zlib2", "managed_by_aa/ia/annas-archive-ia-", "external/scihub/")
# Torrents cuyos archivos se llaman por el id de zlib (p. ej. pilimi-zlib-5640000-5659999/5659928).
POR_ID_ZLIB = "managed_by_aa/zlib/pilimi-zlib-"


def por_id_zlib(ruta):
    return ruta.startswith(POR_ID_ZLIB) and "-index-" not in ruta and "derived" not in ruta


def es_contenedor(ruta):
    return ruta.startswith(CONTENEDORES)


def norm(s):
    """minúsculas y sin acentos, para comparar texto."""
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def humano(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1024 or u == "PB":
            return f"{n:.1f} {u}" if u != "B" else f"{int(n)} B"
        n /= 1024


def salida_utf8():
    for f in (sys.stdout, sys.stderr):
        try:
            f.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass


# ----------------------------------------------------------------------------- lectura del catálogo

def abrir(ruta):
    if ruta.endswith(".gz"):
        return gzip.open(ruta, "rt", encoding="utf-8", errors="replace")
    if ruta.endswith(".zst"):
        try:
            import zstandard
            fh = open(ruta, "rb")
            r = zstandard.ZstdDecompressor(max_window_size=2**31).stream_reader(fh, read_across_frames=True)
            return io.TextIOWrapper(r, encoding="utf-8", errors="replace")
        except ImportError:
            if not shutil.which("zstd"):
                sys.exit("Para leer catálogos .zst instala:  pip install zstandard")
            p = subprocess.Popen(["zstd", "-dc", ruta], stdout=subprocess.PIPE)
            return io.TextIOWrapper(p.stdout, encoding="utf-8", errors="replace")
    return open(ruta, "r", encoding="utf-8", errors="replace")


def archivos_catalogo(ruta):
    if os.path.isdir(ruta):
        fs = sorted(os.path.join(ruta, f) for f in os.listdir(ruta)
                    if re.search(r"\.tsv(\.gz|\.zst)?$", f))
        if not fs:
            sys.exit(f"No hay archivos .tsv/.tsv.gz/.tsv.zst en {ruta}")
        return fs
    if not os.path.exists(ruta):
        sys.exit(f"No existe el catálogo {ruta}. Usa --catalogo CARPETA")
    return [ruta]


def es_db(ruta):
    return ruta.endswith(".db") and os.path.isfile(ruta)


def buscar_catalogo(ruta):
    """Devuelve la ruta de catálogo a usar: catalogo.db si existe, si no la carpeta de TSV."""
    if os.path.isdir(ruta) and os.path.isfile(os.path.join(ruta, "catalogo.db")):
        return os.path.join(ruta, "catalogo.db")
    return ruta














def leer_catalogo(ruta, progreso=True):
    """Genera listas de columnas (ver COLS)."""
    ruta = buscar_catalogo(ruta)
    if es_db(ruta):
        from unburned_privado import leer_db  # leer la base es parte del servidor
        for c in leer_db(ruta, progreso):
            c[I["tamano"]] = str(c[I["tamano"]] or "")
            yield c
        return
    fs = archivos_catalogo(ruta)
    total = 0
    for k, f in enumerate(fs, 1):
        with abrir(f) as fh:
            for linea in fh:
                if linea.startswith("#"):
                    continue
                c = linea.rstrip("\n").split("\t")
                if len(c) < len(COLS):
                    c += [""] * (len(COLS) - len(c))
                total += 1
                if progreso and total % 500000 == 0:
                    print(f"  ... {total:,} registros leídos (archivo {k}/{len(fs)})", end="\r", file=sys.stderr)
                yield c
    if progreso:
        print(" " * 70, end="\r", file=sys.stderr)


def entero(s):
    try:
        return int(s[:4]) if s else None
    except ValueError:
        return None


# ----------------------------------------------------------------------------- reglas

REGLAS_EJEMPLO = {
    "_ayuda": [
        "Un archivo se baja si cumple ALGUNA regla de 'incluir' (si 'incluir' está vacío: todo)",
        "y NO cumple ninguna de 'excluir'. Lo que cumpla 'siempre' se baja pase lo que pase.",
        "Dentro de una regla, todas las condiciones tienen que cumplirse a la vez.",
        "Condiciones: tipo, idioma, formato, autor, titulo, editorial, serie, texto, isbn, md5,",
        "md5_archivo, coleccion, torrent, anio_min, anio_max, tamano_min_mb, tamano_max_mb.",
        "Texto: sin distinguir mayúsculas ni acentos; basta con que contenga lo escrito. En 'texto', todas las palabras en cualquier orden.",
        "Tipos: ficcion, no_ficcion, libro, comic, revista, norma, partitura, articulo, audiolibro, otro.",
    ],
    "incluir": [
        {"tipo": ["ficcion", "no_ficcion", "libro"], "idioma": ["es", "en"], "formato": ["epub", "pdf", "mobi", "azw3"]},
        {"autor": ["Asimov"]},
        {"serie": ["Discworld"]},
        {"md5_archivo": "mis_libros.txt"},
    ],
    "excluir": [
        {"tipo": ["comic", "revista"]},
        {"tamano_min_mb": 300},
        {"titulo": ["manga"]},
        {"md5_archivo": "no_quiero.txt"},
    ],
    "siempre": [
        {"md5": ["0c31c1b74360bc370e88e45394983e38"]},
    ],
}


class Regla:
    def __init__(self, d, base=".", permitir_archivos=True):
        if not isinstance(d, dict):
            raise ValueError("cada regla debe ser un objeto {condición: valor}")
        self.chk = []
        lst = lambda v: v if isinstance(v, list) else [v]
        for k, v in d.items():
            if k.startswith("_") or v in (None, [], ""):
                continue
            if k == "tipo":
                s = {ALIAS_TIPO.get(norm(x), x) for x in lst(v)}
                self.chk.append(lambda c, s=s: c[I["tipo"]] in s)
            elif k == "idioma":
                s = {norm(x) for x in lst(v)}
                self.chk.append(lambda c, s=s: any(x in s for x in c[I["idiomas"]].split(",")))
            elif k == "formato":
                s = {norm(x).lstrip(".") for x in lst(v)}
                self.chk.append(lambda c, s=s: c[I["extension"]] in s)
            elif k in ("autor", "titulo", "editorial", "serie"):
                col = I["edicion" if k == "serie" else k]
                s = [norm(x) for x in lst(v)]
                self.chk.append(lambda c, s=s, col=col: any(x in norm(c[col]) for x in s))
            elif k == "texto":
                s = [norm(x).split() for x in lst(v)]
                cols = [I[x] for x in ("titulo", "autor", "editorial", "edicion")]
                self.chk.append(lambda c, s=s, cols=cols: (lambda t: any(all(w in t for w in ws) for ws in s))(
                    norm(" ".join(c[j] for j in cols))))
            elif k == "isbn":
                s = {re.sub(r"[^0-9Xx]", "", x) for x in lst(v)}
                self.chk.append(lambda c, s=s: any(x in s for x in c[I["isbn13"]].split(",")))
            elif k in ("md5", "md5_archivo"):
                if k == "md5":
                    s = {x.lower() for x in lst(v)}
                else:
                    if not permitir_archivos:
                        raise ValueError("md5_archivo no se admite aquí; manda la lista en 'md5'")
                    s = set()
                    for ruta in lst(v):
                        p = ruta if os.path.isabs(ruta) else os.path.join(base, ruta)
                        if not os.path.exists(p):
                            print(f"AVISO: no existe {p}; esa regla no seleccionará nada.", file=sys.stderr)
                            continue
                        with open(p, encoding="utf-8") as fh:
                            s |= {m.lower() for m in MD5_RE.findall(fh.read())}
                self.chk.append(lambda c, s=s: c[I["md5"]] in s)
            elif k == "coleccion":
                s = {norm(x) for x in lst(v)}
                self.chk.append(lambda c, s=s: any(x in s for x in c[I["colecciones"]].split(",")))
            elif k == "torrent":
                s = [x.lower() for x in lst(v)]
                self.chk.append(lambda c, s=s: any(x in c[I["torrents"]].lower() for x in s))
            elif k in ("anio_min", "anio_max"):
                lim = int(v)
                op = (lambda a, b: a >= b) if k == "anio_min" else (lambda a, b: a <= b)
                self.chk.append(lambda c, lim=lim, op=op: (entero(c[I["anio"]]) is not None) and op(entero(c[I["anio"]]), lim))
            elif k in ("tamano_min_mb", "tamano_max_mb"):
                lim = float(v) * 1024 * 1024
                op = (lambda a, b: a >= b) if k == "tamano_min_mb" else (lambda a, b: a <= b)
                self.chk.append(lambda c, lim=lim, op=op: c[I["tamano"]].isdigit() and op(int(c[I["tamano"]]), lim))
            else:
                raise ValueError(f"Condición desconocida en reglas: '{k}'")
        self.d = d

    def cumple(self, c):
        return all(f(c) for f in self.chk)


class Reglas:
    """Si 'incluir' está vacío: todo, salvo que haya reglas 'siempre' (entonces solo eso)."""
    def __init__(self, fuente, base=None, permitir_archivos=True):
        if isinstance(fuente, dict):
            d = fuente
            base = base or "."
        else:
            with open(fuente, encoding="utf-8") as fh:
                d = json.load(fh)
            base = base or os.path.dirname(os.path.abspath(fuente))
        self.d = d
        mk = lambda k: [Regla(r, base, permitir_archivos) for r in d.get(k) or [] if r]
        self.inc, self.exc, self.siempre = mk("incluir"), mk("excluir"), mk("siempre")

    def quiere(self, c):
        if any(r.cumple(c) for r in self.siempre):
            return True
        if self.inc:
            if not any(r.cumple(c) for r in self.inc):
                return False
        elif self.siempre:
            return False
        return not any(r.cumple(c) for r in self.exc)


def cmd_ejemplo(a):
    if os.path.exists(a.salida) and not a.forzar:
        sys.exit(f"{a.salida} ya existe (usa --forzar para sobrescribir)")
    with open(a.salida, "w", encoding="utf-8") as fh:
        json.dump(REGLAS_EJEMPLO, fh, indent=2, ensure_ascii=False)
    print(f"Escrito {a.salida}. Edítalo a tu gusto.")


# ----------------------------------------------------------------------------- buscar



# ----------------------------------------------------------------------------- torrents.json

def cargar_torrents(ruta):
    if not ruta or not os.path.exists(ruta):
        print("AVISO: sin torrents.json no puedo saber magnets ni seeders (usa --torrents).", file=sys.stderr)
        return {}
    op = gzip.open if ruta.endswith(".gz") else open
    with op(ruta, "rt", encoding="utf-8") as fh:
        lista = json.load(fh)
    out = {}
    for t in lista:
        ruta_t = t["url"].split("/torrents/", 1)[-1]
        out[ruta_t] = t
    return out




# ----------------------------------------------------------------------------- plan







# ----------------------------------------------------------------------------- plan rápido con SQL





# ----------------------------------------------------------------------------- qBittorrent

class QBit:
    def __init__(self, url, usuario, clave):
        self.url = url.rstrip("/")
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        if usuario:
            # qBittorrent 4 responde "Ok." / "Fails."; qBittorrent 5 responde 204 vacío si entra.
            try:
                r = self.post("/api/v2/auth/login", {"username": usuario, "password": clave}).strip()
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    sys.exit("qBittorrent rechazó el usuario/contraseña (o bloqueó tu IP por muchos intentos).")
                raise
            if r not in ("Ok.", ""):
                sys.exit("qBittorrent rechazó el usuario/contraseña.")
        try:
            self.version = self.get("/api/v2/app/version")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                sys.exit("qBittorrent pide usuario y contraseña: ponlos en Ajustes, o activa en qBittorrent "
                         "«Omitir autenticación para clientes en localhost».")
            raise

    def req(self, ruta, datos=None):
        body = urllib.parse.urlencode(datos).encode() if datos is not None else None
        r = urllib.request.Request(self.url + ruta, data=body, headers={"Referer": self.url})
        with self.op.open(r, timeout=60) as resp:
            return resp.read().decode("utf-8")

    def get(self, ruta):
        return self.req(ruta)

    def post(self, ruta, datos):
        return self.req(ruta, datos)

    def info(self, h):
        r = json.loads(self.get(f"/api/v2/torrents/info?hashes={h}"))
        return r[0] if r else None

    def archivos(self, h):
        try:
            return json.loads(self.get(f"/api/v2/torrents/files?hash={h}"))
        except Exception:
            return []

    def prioridad(self, h, ids, prio):
        for i in range(0, len(ids), 1000):
            self.post("/api/v2/torrents/filePrio", {"hash": h, "id": "|".join(map(str, ids[i:i + 1000])), "priority": prio})

    def arrancar(self, h):
        for ruta in ("/api/v2/torrents/resume", "/api/v2/torrents/start"):
            try:
                self.post(ruta, {"hashes": h}); return
            except Exception:
                pass

    def agregar(self, magnet, carpeta, categoria):
        d = {"urls": magnet, "category": categoria, "stopCondition": "MetadataReceived",
             "paused": "false", "stopped": "false"}
        if carpeta:
            d["savepath"] = carpeta
        return self.post("/api/v2/torrents/add", d)


def clave_de(nombre):
    base = os.path.basename(nombre)
    m = AACID_RE.search(base)
    if m:
        return m.group(1)
    m = MD5_RE.search(base)
    return m.group(1).lower() if m else None


def descargar_plan(plan, qb, carpeta=None, categoria="unburned", max_torrents=None, espera=900,
                   sumar=False, log=print, parar=None, conocidas=None, unchosen=None, save_unchosen=None):
    """Mete el plan en qBittorrent marcando solo los archivos elegidos. Devuelve (listos, pendientes).
    conocidas: {"hash:índice": clave} de archivos que ya renombramos (su nombre ya no lleva el md5).
    En torrents que ya estaban en qBittorrent no se desmarca nada: solo se suman archivos."""
    conocidas = conocidas or {}
    # Torrents we added whose files were never chosen (closed, stopped or timed out before that). They still have
    # every file marked, so they must be treated as new: otherwise the whole torrent would be downloaded.
    unchosen = set(unchosen or ())
    save_unchosen = save_unchosen or (lambda s: None)
    ts = [t for t in plan["torrents"] if t.get("btih")]
    if max_torrents:
        ts = ts[:max_torrents]
    v = qb.version.lstrip("v").split(".")
    if int(v[0]) < 4 or (int(v[0]) == 4 and int(v[1]) < 5):
        raise ValueError(f"Hace falta qBittorrent 4.5 o más nuevo (tienes {qb.version}).")
    pendientes, previos = {}, set()
    for n, t in enumerate(ts, 1):
        h = t["btih"].lower()
        if qb.info(h) is None:
            unchosen.add(h)
            save_unchosen(unchosen)  # before adding it, in case we are closed right after
            qb.agregar(t["magnet"], carpeta, categoria)
        elif h not in unchosen:
            previos.add(h)
        pendientes[h] = t
        if n % 50 == 0:
            log(f"  añadidos {n:,} de {len(ts):,} torrents...")
    log(f"Esperando la lista de archivos de {len(pendientes):,} torrents (puede tardar unos minutos)...")
    limite = time.time() + espera
    listos = 0
    while pendientes and not (parar and parar.is_set()):
        if time.time() >= limite:
            # on a network drive qBittorrent can take long to check big torrents: wait while it is at it
            if not any(x["state"].startswith("checking") and x["hash"].lower() in pendientes
                       for x in json.loads(qb.get("/api/v2/torrents/info"))):
                break
        for h in list(pendientes):
            fs = qb.archivos(h)
            if not fs:
                continue
            t = pendientes.pop(h)
            claves = set(t["claves"])
            idx = [f.get("index", n) for n, f in enumerate(fs)]
            nombres = set(t.get("nombres") or [])  # p. ej. ids de zlib en los pilimi-zlib antiguos

            def es_mio(i, f):
                return (clave_de(f["name"]) in claves or conocidas.get(f"{h}:{i}") in claves
                        or os.path.basename(f["name"]) in nombres)
            si = [i for i, f in zip(idx, fs) if t.get("contenedor") or es_mio(i, f)]
            ssi = set(si)
            no = [i for i in idx if i not in ssi]
            if not si:
                if h not in previos:
                    qb.prioridad(h, idx, 0)  # que no baje nada por accidente
                    unchosen.discard(h)
                    save_unchosen(unchosen)
                log(f"  ! {t['ruta'].split('/')[-1]}: el libro no está dentro de este torrent "
                    "(el catálogo de AA se equivoca a veces); no se baja nada de él.")
                continue
            if no and not sumar and h not in previos:
                qb.prioridad(h, no, 0)
            qb.prioridad(h, si, 1)
            unchosen.discard(h)
            save_unchosen(unchosen)
            qb.arrancar(h)
            listos += 1
            peso = sum(f["size"] for i, f in zip(idx, fs) if i in ssi)
            log(f"  ok {t['ruta'].split('/')[-1]}: {len(si):,} de {len(fs):,} archivos ({humano(peso)})")
        if pendientes:
            time.sleep(3)
    log(f"Listos: {listos:,}." + (f" Sin lista de archivos todavía: {len(pendientes):,} "
        "(quedan parados; vuelve a lanzar la descarga más tarde y se completan)." if pendientes else ""))
    return listos, len(pendientes)


def cmd_descargar(a):
    with open(a.plan, encoding="utf-8") as fh:
        plan = json.load(fh)
    qb = QBit(a.url, a.usuario, a.clave or os.environ.get("QBIT_CLAVE", ""))
    ts = [t for t in plan["torrents"] if t.get("btih")][:a.max_torrents or None]
    print(f"qBittorrent {qb.version}. Torrents a preparar: {len(ts):,}")
    if not a.si:
        print(f"Se bajarán unos {humano(sum(t['bytes'] for t in ts))}. Repite con --si para hacerlo.")
        return
    descargar_plan(plan, qb, a.carpeta, a.categoria, a.max_torrents, a.espera, a.sumar)


# ----------------------------------------------------------------------------- inventario y resumen

def cmd_inventario(a):
    en_disco = {}
    for raiz, _, nombres in os.walk(a.carpeta):
        for n in nombres:
            k = clave_de(n)
            p = os.path.join(raiz, n)
            if k:
                en_disco.setdefault(k, []).append(p)
    print(f"{sum(len(v) for v in en_disco.values()):,} archivos reconocibles en {a.carpeta}. Buscando en el catálogo...")
    filas, vistos = [], set()
    for c in leer_catalogo(a.catalogo):
        ks = [c[I["md5"]]] + [x for x in c[I["aacids"]].split(",") if x]
        for k in ks:
            if k in en_disco and k not in vistos:
                vistos.add(k)
                for p in en_disco[k]:
                    filas.append([c[I["titulo"]], c[I["autor"]], c[I["anio"]], c[I["idiomas"]], c[I["extension"]],
                                  TIPOS.get(c[I["tipo"]], c[I["tipo"]]), os.path.getsize(p), c[I["md5"]], p])
    for k, ps in en_disco.items():
        if k not in vistos:
            for p in ps:
                filas.append(["", "", "", "", "", "(sin metadatos)", os.path.getsize(p), k, p])
    por = {}
    for f in filas:
        e = por.setdefault(f[5], [0, 0]); e[0] += 1; e[1] += f[6]
    for k, (n, b) in sorted(por.items(), key=lambda x: -x[1][1]):
        print(f"  {k:28} {n:>10,}  {humano(b):>10}")
    with open(a.csv, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["titulo", "autor", "anio", "idiomas", "formato", "tipo", "tamano", "md5", "ruta"])
        w.writerows(filas)
    print(f"Inventario en {a.csv}")




# ----------------------------------------------------------------------------- CLI

def _privado(nombre):
    """Los comandos del servidor (preparar, buscar, plan, resumen) viven en la parte privada."""
    try:
        return getattr(__import__("unburned_privado"), nombre)
    except ImportError:
        sys.exit("Ese comando es del servidor del catálogo y no viene en el programa público. "
                 "Usa la interfaz (Unburned.bat / unburned.sh).")


def main():
    salida_utf8()
    p = argparse.ArgumentParser(description="The Unburned (proyecto independiente): de los torrents públicos de libros, baja solo lo que te interesa.")
    p.add_argument("--catalogo", default="catalogo", help="carpeta o archivo .tsv(.gz/.zst) del índice (por defecto ./catalogo)")
    s = p.add_subparsers(dest="cmd", required=True)

    x = s.add_parser("buscar", help="buscar en el catálogo y guardar lo que te guste")
    x.add_argument("texto", nargs="*", help="busca en título, autor, editorial y serie")
    for k in ("autor", "titulo", "editorial", "serie", "isbn", "idioma", "formato", "tipo", "coleccion"):
        x.add_argument("--" + k)
    x.add_argument("--max", type=int, default=50)
    x.add_argument("--guardar", metavar="LISTA.txt", help="añadir los md5 encontrados a este archivo")
    x.set_defaults(f=lambda a: _privado("cmd_buscar")(a))

    x = s.add_parser("preparar", help="convertir el catálogo TSV en catalogo.db (búsquedas instantáneas)")
    x.add_argument("origen", nargs="?", default="catalogo", help="carpeta con los .tsv/.tsv.zst")
    x.add_argument("--destino", help="por defecto ORIGEN/catalogo.db")
    x.add_argument("--cache-mb", type=int, default=1500, help="memoria para SQLite durante la carga")
    x.add_argument("--fecha-indice", default="2026-02-08", help="fecha del volcado de origen")
    x.add_argument("--forzar", action="store_true"); x.set_defaults(f=lambda a: _privado("cmd_preparar")(a))

    x = s.add_parser("gui", help="abrir la interfaz gráfica en el navegador")
    x.add_argument("--puerto", type=int, default=8765)
    x.add_argument("--no-abrir", action="store_true", help="no abrir el navegador")
    x.set_defaults(f=lambda a: __import__("unburned").iniciar(a.puerto, not a.no_abrir))

    x = s.add_parser("ejemplo", help="crear reglas.json de ejemplo")
    x.add_argument("salida", nargs="?", default="reglas.json"); x.add_argument("--forzar", action="store_true")
    x.set_defaults(f=cmd_ejemplo)

    x = s.add_parser("resumen", help="qué hay en el catálogo (o lo que cumple tus reglas)")
    x.add_argument("--reglas"); x.add_argument("--top", type=int, default=15); x.set_defaults(f=lambda a: _privado("cmd_resumen")(a))

    x = s.add_parser("plan", help="calcular qué torrents y archivos bajar")
    x.add_argument("--reglas", default="reglas.json")
    x.add_argument("--torrents", default="torrents.json", help="torrents.json de Anna's Archive (.json o .json.gz)")
    x.add_argument("--salida", "-o", default="plan.json")
    x.add_argument("--csv", help="guardar también la lista de archivos elegidos")
    x.add_argument("--contenedores", action="store_true", help="incluir paquetes .tar/.zip completos")
    x.set_defaults(f=lambda a: _privado("cmd_plan")(a))

    x = s.add_parser("descargar", help="meter el plan en qBittorrent (solo los archivos elegidos)")
    x.add_argument("plan", nargs="?", default="plan.json")
    x.add_argument("--url", default="http://localhost:8080")
    x.add_argument("--usuario", default=""); x.add_argument("--clave", help="o variable QBIT_CLAVE")
    x.add_argument("--carpeta", help="dónde guardar (por defecto la de qBittorrent)")
    x.add_argument("--categoria", default="unburned")
    x.add_argument("--max-torrents", type=int, help="solo los N primeros (para ir por partes)")
    x.add_argument("--espera", type=int, default=900, help="segundos máximos esperando metadatos")
    x.add_argument("--sumar", action="store_true", help="no desmarcar archivos que ya estuvieran marcados")
    x.add_argument("--contenedores", action="store_true")
    x.add_argument("--si", action="store_true", help="hacerlo de verdad (sin esto solo dice cuánto bajaría)")
    x.set_defaults(f=cmd_descargar)

    x = s.add_parser("inventario", help="qué tengo ya en disco (CSV)")
    x.add_argument("carpeta"); x.add_argument("--csv", default="inventario.csv"); x.set_defaults(f=cmd_inventario)

    a = p.parse_args()
    try:
        a.f(a)
    except ValueError as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
