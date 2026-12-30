#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
unburned_core.py - Unburned core: from public book torrents, download ONLY what interests you.

Unburned is an independent community project. It is not part of Anna's Archive or any
library; it only uses metadata and the torrent list those libraries published.

Used by the program (unburned.py) to: validate rules, recognize files by their key, and
inventory what you have; downloads are done by its own engine (piece_engine.py).

Standard library only. For .zst catalogs:  pip install zstandard
(or have the `zstd` program on PATH).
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

# ----------------------------------------------------------------------------- constants

COLS = ["md5", "tipo", "anio", "idiomas", "extension", "tamano", "titulo", "autor",
        "editorial", "edicion", "isbn13", "colecciones", "torrents", "aacids"]
I = {c: n for n, c in enumerate(COLS)}

TIPOS = {
    "book_nonfiction": "Non-fiction book", "book_fiction": "Fiction book",
    "book_unknown": "Book (unclassified)", "book_comic": "Comic / manga",
    "magazine": "Magazine", "standards_document": "Technical standard",
    "musical_score": "Sheet music", "journal_article": "Academic article",
    "audiobook": "Audiobook", "other": "Other",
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

# Torrents where books live inside .tar/.zip: they can't be picked individually.
# (Old zlib torrents "pilimi-zlib-…" do NOT: they have loose files named by zlib id.)
CONTENEDORES = ("managed_by_aa/zlib/pilimi-zlib2", "managed_by_aa/ia/annas-archive-ia-", "external/scihub/")
# Torrents whose files are named by zlib id (e.g. pilimi-zlib-5640000-5659999/5659928).
POR_ID_ZLIB = "managed_by_aa/zlib/pilimi-zlib-"


def por_id_zlib(ruta):
    return ruta.startswith(POR_ID_ZLIB) and "-index-" not in ruta and "derived" not in ruta


def es_contenedor(ruta):
    return ruta.startswith(CONTENEDORES)


def norm(s):
    """lowercase and without accents, for comparing text."""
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


# ----------------------------------------------------------------------------- catalog reading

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
                sys.exit("To read .zst catalogs install:  pip install zstandard")
            p = subprocess.Popen(["zstd", "-dc", ruta], stdout=subprocess.PIPE)
            return io.TextIOWrapper(p.stdout, encoding="utf-8", errors="replace")
    return open(ruta, "r", encoding="utf-8", errors="replace")


def archivos_catalogo(ruta):
    if os.path.isdir(ruta):
        fs = sorted(os.path.join(ruta, f) for f in os.listdir(ruta)
                    if re.search(r"\.tsv(\.gz|\.zst)?$", f))
        if not fs:
            sys.exit(f"No .tsv/.tsv.gz/.tsv.zst files in {ruta}")
        return fs
    if not os.path.exists(ruta):
        sys.exit(f"Catalog {ruta} does not exist. Use --catalog FOLDER")
    return [ruta]


def es_db(ruta):
    return ruta.endswith(".db") and os.path.isfile(ruta)


def buscar_catalogo(ruta):
    """Return the catalog path to use: catalogo.db if it exists, otherwise the TSV folder."""
    if os.path.isdir(ruta) and os.path.isfile(os.path.join(ruta, "catalogo.db")):
        return os.path.join(ruta, "catalogo.db")
    return ruta














def leer_catalogo(ruta, progreso=True):
    """Yield lists of columns (see COLS)."""
    ruta = buscar_catalogo(ruta)
    if es_db(ruta):
        from unburned_privado import leer_db  # reading the DB is part of the server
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
                    print(f"  ... {total:,} records read (file {k}/{len(fs)})", end="\r", file=sys.stderr)
                yield c
    if progreso:
        print(" " * 70, end="\r", file=sys.stderr)


def entero(s):
    try:
        return int(s[:4]) if s else None
    except ValueError:
        return None


# ----------------------------------------------------------------------------- rules

REGLAS_EJEMPLO = {
    "_ayuda": [
        "A file is downloaded if it matches ANY 'incluir' rule (if 'incluir' is empty: everything)",
        "and matches none of 'excluir'. Anything matching 'siempre' is downloaded no matter what.",
        "Within a rule, all conditions must be met at once.",
        "Conditions: tipo, idioma, formato, autor, titulo, editorial, serie, texto, isbn, md5,",
        "md5_archivo, coleccion, torrent, anio_min, anio_max, tamano_min_mb, tamano_max_mb.",
        "Text: case- and accent-insensitive; containing the text is enough. In 'texto', all words in any order.",
        "Types: ficcion, no_ficcion, libro, comic, revista, norma, partitura, articulo, audiolibro, otro.",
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


LANG_NAMES = {
    "es": "spanish", "en": "english", "fr": "french", "de": "german", "pt": "portuguese",
    "it": "italian", "ru": "russian", "zh": "chinese", "ja": "japanese", "ar": "arabic",
    "nl": "dutch", "pl": "polish", "ca": "catalan", "gl": "galician", "eu": "basque",
    "ko": "korean", "sv": "swedish", "tr": "turkish", "fa": "persian", "he": "hebrew",
    "hi": "hindi", "id": "indonesian", "el": "greek", "cs": "czech", "da": "danish",
    "fi": "finnish", "no": "norwegian", "ro": "romanian", "hu": "hungarian", "uk": "ukrainian",
}

GENEROS = {
    "ciencia_ficcion": ["ciencia ficcion", "ciencia-ficcion", "sci-fi", "scifi", "cyberpunk", "space opera", "distopia", "distopian", "dystopia"],
    "fantasia": ["fantasia", "fantasy", "magia", "magical", "epica epica"],
    "misterio": ["misterio", "mystery", "novela negra", "policiaca", "policial", "thriller", "suspense", "detective", "crimen"],
    "romance": ["romance", "romantica", "romantic", "novela rosa"],
    "terror": ["terror", "horror", "gotico", "gothic", "sobrenatural"],
    "historia": ["historia", "historico", "historical", "history", "guerra mundial", "segunda guerra"],
    "filosofia": ["filosofia", "philosophy", "filosofico", "ensayo filosofico"],
    "ciencia": ["ciencia", "science", "cientifico", "cientifica", "matematica", "fisica", "biologia", "astronomia", "medicina"],
    "poesia": ["poesia", "poetry", "poemas", "verso", "versos"],
    "comic": ["comic", "comics", "manga", "novela grafica", "graphic novel", "banda desenhada", "historieta"],
    "infantil": ["infantil", "juvenil", "children", "children's", "kids", "cuentos", "cuento infantil", "young adult"],
    "biografia": ["biografia", "biography", "autobiografia", "autobiography", "memorias", "memoir"],
}


def _texto_genero(c):
    cols = [I[x] for x in ("titulo", "autor", "editorial", "edicion", "colecciones")]
    txt = norm(" ".join(str(c[j] or "") for j in cols))
    if len(c) > len(COLS):
        txt += " " + norm(str(c[len(COLS)] or ""))
    return txt


class Regla:
    def __init__(self, d, base=".", permitir_archivos=True):
        if not isinstance(d, dict):
            raise ValueError("each rule must be an object {condition: value}")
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
                s |= {LANG_NAMES.get(x, x) for x in list(s)}
                self.chk.append(lambda c, s=s: any(x.strip() in s for x in norm(c[I["idiomas"]]).split(",")))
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
                        raise ValueError("md5_archivo isn't allowed here; send the list in 'md5'")
                    s = set()
                    for ruta in lst(v):
                        p = ruta if os.path.isabs(ruta) else os.path.join(base, ruta)
                        if not os.path.exists(p):
                            print(f"WARNING: {p} does not exist; that rule will not select anything.", file=sys.stderr)
                            continue
                        with open(p, encoding="utf-8") as fh:
                            s |= {m.lower() for m in MD5_RE.findall(fh.read())}
                self.chk.append(lambda c, s=s: c[I["md5"]] in s)
            elif k == "genero":
                ids = {norm(x) for x in lst(v)}
                kws = list(dict.fromkeys(kw for g in ids for kw in GENEROS.get(g, [])))
                for g in ids:
                    if g in GENEROS:
                        kws.extend(GENEROS[g])
                kws = list(dict.fromkeys(kws))
                if kws:
                    self.chk.append(lambda c, s=kws: (lambda t: any(x in t for x in s))(_texto_genero(c)))
                else:
                    self.chk.append(lambda c: False)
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
                raise ValueError(f"Unknown condition in rules: '{k}'")
        self.d = d

    def cumple(self, c):
        return all(f(c) for f in self.chk)


class Reglas:
    """If 'incluir' is empty: everything, unless there are 'siempre' rules (then only those)."""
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
        sys.exit(f"{a.salida} already exists (use --forzar to overwrite)")
    with open(a.salida, "w", encoding="utf-8") as fh:
        json.dump(REGLAS_EJEMPLO, fh, indent=2, ensure_ascii=False)
    print(f"Wrote {a.salida}. Edit it to your taste.")


# ----------------------------------------------------------------------------- search



# ----------------------------------------------------------------------------- torrents.json

def cargar_torrents(ruta):
    if not ruta or not os.path.exists(ruta):
        print("WARNING: without torrents.json I can't know magnets or seeders (use --torrents).", file=sys.stderr)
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







# ----------------------------------------------------------------------------- fast plan with SQL





def clave_de(nombre):
    base = os.path.basename(nombre)
    m = AACID_RE.search(base)
    if m:
        return m.group(1)
    m = MD5_RE.search(base)
    return m.group(1).lower() if m else None


# ----------------------------------------------------------------------------- inventory and summary

def cmd_inventario(a):
    en_disco = {}
    for raiz, _, nombres in os.walk(a.carpeta):
        for n in nombres:
            k = clave_de(n)
            p = os.path.join(raiz, n)
            if k:
                en_disco.setdefault(k, []).append(p)
    print(f"{sum(len(v) for v in en_disco.values()):,} recognizable files. Looking them up in the catalog...")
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
                filas.append(["", "", "", "", "", "(no metadata)", os.path.getsize(p), k, p])
    por = {}
    for f in filas:
        e = por.setdefault(f[5], [0, 0]); e[0] += 1; e[1] += f[6]
    for k, (n, b) in sorted(por.items(), key=lambda x: -x[1][1]):
        print(f"  {k:28} {n:>10,}  {humano(b):>10}")
    with open(a.csv, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["titulo", "autor", "anio", "idiomas", "formato", "tipo", "tamano", "md5", "ruta"])
        w.writerows(filas)
    print(f"Inventory saved to {a.csv}")




# ----------------------------------------------------------------------------- CLI

def _privado(nombre):
    """Server commands (preparar, buscar, plan, resumen) live in the private part."""
    try:
        return getattr(__import__("unburned_privado"), nombre)
    except ImportError:
        sys.exit("That command belongs to the catalog server and is not in the public program. "
                 "Use the interface (Unburned.bat / unburned.sh).")


LEGACY_CLI = {
    "buscar": "search", "preparar": "prepare", "ejemplo": "example",
    "resumen": "summary", "inventario": "inventory",
    "--catalogo": "--catalog", "--autor": "--author", "--titulo": "--title",
    "--editorial": "--publisher", "--serie": "--series", "--idioma": "--language",
    "--formato": "--format", "--tipo": "--type", "--coleccion": "--collection",
    "--guardar": "--save", "--origen": "--source", "--destino": "--output",
    "--fecha-indice": "--index-date", "--forzar": "--force", "--puerto": "--port",
    "--no-abrir": "--no-browser", "--reglas": "--rules", "--salida": "--output",
    "--contenedores": "--packages", "--carpeta": "--folder",
}


def _cli_args(argv):
    """Accept legacy option/subcommand names while exposing the English CLI."""
    out = []
    for arg in argv:
        name, eq, value = arg.partition("=")
        name = LEGACY_CLI.get(name, name)
        out.append(name + eq + value)
    return out


def main():
    salida_utf8()
    p = argparse.ArgumentParser(description="The Unburned (independent project): from public book torrents, downloads only what interests you.")
    p.add_argument("--catalog", dest="catalogo", default="catalogo", metavar="FOLDER",
                   help="folder or .tsv(.gz/.zst) file of the index (default ./catalogo)")
    s = p.add_subparsers(dest="cmd", required=True)

    x = s.add_parser("search", help="search the catalog and save what you like")
    x.add_argument("texto", nargs="*", metavar="TEXT", help="search title, author, publisher and series")
    for dest, flag, meta in (("autor", "--author", "AUTHOR"), ("titulo", "--title", "TITLE"),
                             ("editorial", "--publisher", "PUBLISHER"), ("serie", "--series", "SERIES"),
                             ("isbn", "--isbn", "ISBN"), ("idioma", "--language", "LANGUAGE"),
                             ("formato", "--format", "FORMAT"), ("tipo", "--type", "TYPE"),
                             ("coleccion", "--collection", "COLLECTION")):
        x.add_argument(flag, dest=dest, metavar=meta)
    x.add_argument("--max", type=int, default=50)
    x.add_argument("--save", dest="guardar", metavar="LIST.txt", help="append the md5s found to this file")
    x.set_defaults(f=lambda a: _privado("cmd_buscar")(a))

    x = s.add_parser("prepare", help="convert the TSV catalog into a searchable SQLite database")
    x.add_argument("origen", nargs="?", default="catalogo", metavar="FOLDER", help="folder with the .tsv/.tsv.zst files")
    x.add_argument("--output", dest="destino", metavar="FILE", help="defaults to FOLDER/catalogo.db")
    x.add_argument("--cache-mb", type=int, default=1500, help="memory for SQLite during loading")
    x.add_argument("--index-date", dest="fecha_indice", default="2026-02-08", metavar="DATE", help="date of the source dump")
    x.add_argument("--force", dest="forzar", action="store_true"); x.set_defaults(f=lambda a: _privado("cmd_preparar")(a))

    x = s.add_parser("gui", help="open the graphical interface in the browser")
    x.add_argument("--port", dest="puerto", type=int, default=8765, metavar="PORT")
    x.add_argument("--no-browser", dest="no_abrir", action="store_true", help="do not open the browser")
    x.set_defaults(f=lambda a: __import__("unburned").iniciar(a.puerto, not a.no_abrir))

    x = s.add_parser("example", help="create a sample reglas.json")
    x.add_argument("salida", nargs="?", default="reglas.json", metavar="FILE")
    x.add_argument("--force", dest="forzar", action="store_true")
    x.set_defaults(f=cmd_ejemplo)

    x = s.add_parser("summary", help="what is in the catalog (or what matches your rules)")
    x.add_argument("--rules", dest="reglas", metavar="RULES"); x.add_argument("--top", type=int, default=15)
    x.set_defaults(f=lambda a: _privado("cmd_resumen")(a))

    x = s.add_parser("plan", help="work out which torrents and files to download")
    x.add_argument("--rules", dest="reglas", default="reglas.json", metavar="RULES")
    x.add_argument("--torrents", default="torrents.json", help="Anna's Archive torrents.json (.json or .json.gz)")
    x.add_argument("--output", "-o", dest="salida", default="plan.json", metavar="FILE")
    x.add_argument("--csv", help="also save the list of chosen files")
    x.add_argument("--packages", dest="contenedores", action="store_true", help="include whole .tar/.zip packages")
    x.set_defaults(f=lambda a: _privado("cmd_plan")(a))

    x = s.add_parser("inventory", help="what I already have on disk (CSV)")
    x.add_argument("carpeta", metavar="FOLDER"); x.add_argument("--csv", default="inventario.csv")
    x.set_defaults(f=cmd_inventario)

    a = p.parse_args(_cli_args(sys.argv[1:]))
    try:
        a.f(a)
    except ValueError as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
