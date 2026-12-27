# SPDX-License-Identifier: AGPL-3.0-or-later
"""
motor_piezas.py - El motor propio de Unburned: baja y comparte libros.

Hace tres cosas (un mismo torrent puede tener de las tres):
  - archivos sueltos de un torrent, o el torrent completo, directo a tu carpeta de descarga;
  - bloques donados: un tramo de bytes de un torrent;
  - libros que viven DENTRO de paquetes .tar/.zip.

Para estos últimos, en vez de bajar el paquete entero (cientos de GB), pide solo las piezas del torrent que
cubren el libro, lo extrae, comprueba su md5 y lo deja en tu carpeta. Esas piezas se
quedan y se siguen compartiendo (sembrando) mientras el programa esté abierto.

Usa libtorrent (pip install libtorrent). Guarda su estado en data/pieces/.
"""
import hashlib
import json
import os
import re
import shutil
import struct
import threading
import time
import zlib

try:
    import libtorrent as lt
except ImportError:  # el resto del programa funciona sin esto
    lt = None

PRIO = 7  # prioridad alta para las piezas que sí queremos
NORMAL = 4  # archivos sueltos y torrents completos
# lo que se guarda de cada torrent además de sus libros de paquete y sus bloques:
#   carpeta   dónde van sus archivos (si falta, es un trabajo de piezas y vive en data/pieces/paquetes)
#   destino   carpeta de descarga pedida; pedido: claves que aún no se han buscado en la lista de archivos
#   archivos  {índice: {"clave","nombre","tam","estado": bajando|listo|borrado, "extra"}}
#   todo      se quiere el torrent completo; donado: es espacio prestado; completo: ya se tiene entero
EXTRA_ESTADO = ("carpeta", "destino", "pedido", "archivos", "todo", "donado", "completo", "raiz", "pieces_root", "catalogo", "catalogo_archivos")
MOTIVOS = {112: "no queda espacio en el disco", 28: "no queda espacio en el disco", 39: "no queda espacio en el disco",
           5: "no tengo permiso para escribir en esa carpeta", 13: "no tengo permiso para escribir en esa carpeta",
           2: "falta un archivo o la carpeta", 3: "falta un archivo o la carpeta",
           21: "el disco no está listo", 19: "el disco está protegido contra escritura"}


def disponible():
    return lt is not None


class Motor:
    def __init__(self, dir_datos, carpeta_libros, puerto=6891, nombre_de=None, escribir=print, vecinos=None,
                 clave_de=None, quiere_extra=None, al_terminar=None, pieces_root=None, dht_nodes=None):
        if lt is None:
            raise RuntimeError("Falta libtorrent: instala con «pip install libtorrent».")
        self.dir = dir_datos
        self.dir_paquetes = os.path.join(dir_datos, "paquetes")
        self.dir_resume = os.path.join(dir_datos, "resume")
        self.carpeta = carpeta_libros
        self.nombre_de = nombre_de or (lambda libro: f"{libro['md5']}.{libro.get('extension') or 'bin'}")
        self.escribir = escribir
        # vecinos(ruta, rangos) -> libros que caben completos en esos bytes ("extras"); None = no buscar
        self.vecinos = vecinos
        # clave_de(nombre) -> md5/aacid que lleva el nombre; quiere_extra(clave) -> guardar los que vienen de regalo;
        # al_terminar() -> se llama cuando se completan archivos sueltos (para ponerles nombre legible)
        self.clave_de = clave_de or (lambda nombre: None)
        self.quiere_extra = quiere_extra or (lambda clave: False)
        self.al_terminar = al_terminar or (lambda: None)
        # pieces_root() -> folder for the pieces of new packages; "" = next to the app's data (as always)
        self.pieces_root = pieces_root or (lambda: "")
        self.mapas = {}  # btih -> [(inicio, tamaño, nombre)] de cada archivo (nombre None = relleno)
        self.visto = {}  # btih -> nº de piezas la última vez que se miraron sus archivos
        self.fallos = {}  # btih -> {"motivo", "t"}: no se puede escribir o leer en el disco
        self.motivos_disco = {}  # btih -> último motivo que dio libtorrent
        self.espera = {}  # btih -> vueltas esperando a que libtorrent aplique las prioridades
        self.rehacer = set()  # btih que hay que volver a comprobar (se volvió a pedir un archivo borrado)
        self.no_estaba = set()  # btih pedidos cuyo libro no venía en el torrent
        self.terminados, self.realta = set(), set()  # btih que tenían todo cuando se pidió algo más; btih por dar de alta otra vez
        self.por_guardar = set()  # btih cuyo estado hay que anotar ya
        self.sucio, self.ultimo_guardado, self.prisa = False, 0, False
        self.revisado_regalos = {}  # btih -> nº de piezas que teníamos la última vez
        for d in (self.dir_paquetes, self.dir_resume):  # la carpeta de libros se crea al usarla: puede ser un disco desconectado
            os.makedirs(d, exist_ok=True)
        self.lock = threading.RLock()
        self.trabajos = {}  # btih -> {"ruta","magnet","libros":{md5: libro}}
        self.handles = {}
        self.aplicado = set()
        self.ses = lt.session({
            "listen_interfaces": f"0.0.0.0:{puerto},[::]:{puerto}",
            "enable_dht": True, "enable_lsd": True, "enable_upnp": True, "enable_natpmp": True,
            "alert_mask": lt.alert.category_t.error_notification | lt.alert.category_t.status_notification
                          | lt.alert.category_t.storage_notification,
            # con muchos torrents se turnan (solo los que van a tu carpeta; lo demás no usa turnos)
            "active_downloads": 40, "active_seeds": 1000, "active_limit": 1200, "alert_queue_size": 20000,
            "user_agent": "Unburned/1.0 libtorrent/" + lt.__version__,
        })
        for node in dht_nodes or []:
            try:
                host, port = node[0], int(node[1])
                if hasattr(self.ses, "add_dht_node"):
                    self.ses.add_dht_node((str(host), port))
            except Exception:  # noqa: BLE001 - optional DHT bootstrap hint
                pass
        if dht_nodes:
            try:
                self.ses.apply_settings({
                    "dht_bootstrap_nodes": ",".join(f"{str(h)}:{int(p)}" for h, p in dht_nodes if str(h) and int(p) > 0)
                })
            except Exception:  # noqa: BLE001 - unsupported/old libtorrent setting
                pass
        self._cargar()
        self.vivo = True
        self.hilo = threading.Thread(target=self._bucle, daemon=True)
        self.hilo.start()

    # ------------------------------------------------------------------ estado en disco
    def _ruta_estado(self):
        return os.path.join(self.dir, "piezas.json")

    def _guardar(self):
        with self.lock:
            datos = {h: {"ruta": t["ruta"], "magnet": t["magnet"], "libros": list(t["libros"].values()),
                         "rangos": t.get("rangos") or {}, **{k: t[k] for k in EXTRA_ESTADO if t.get(k)}}
                     for h, t in self.trabajos.items()}
            self.sucio = False
            texto = json.dumps(datos, ensure_ascii=False)
        tmp = self._ruta_estado() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(texto)
        os.replace(tmp, self._ruta_estado())
        self.ultimo_guardado = time.time()

    def _cargar(self):
        try:
            with open(self._ruta_estado(), encoding="utf-8") as fh:
                datos = json.load(fh)
        except (OSError, ValueError):
            datos = {}
        for h, t in datos.items():
            for x in t["libros"]:  # hasta la 1.4.0 a los de scihub les faltaba el último byte: se rehacen
                if x.get("tipo") == "zip" and x.get("fin") and x["fin"] - x["inicio"] == (x.get("tam") or 0) - 1:
                    x["fin"] += 1
                    if x.get("estado") == "error":
                        x["estado"], x["intentos"] = "esperando", 0
                        x.pop("error", None)
            self.trabajos[h] = {"ruta": t["ruta"], "magnet": t["magnet"], "libros": {x["md5"]: x for x in t["libros"]},
                                "rangos": t.get("rangos") or {}, **{k: t[k] for k in EXTRA_ESTADO if t.get(k)}}
            try:
                self._anadir_handle(h)
            except Exception as e:  # noqa: BLE001 - uno malo no deja sin arrancar a los demás
                self.escribir(f"motor de piezas: {e}")

    # ------------------------------------------------------------------ torrents
    def _base(self, h):
        """La carpeta donde libtorrent guarda los archivos de ese torrent."""
        t = self.trabajos[h]
        return t.get("carpeta") or os.path.join(t.get("pieces_root") or self.dir_paquetes, h)

    def _choose_root(self, t):
        """A new package: decide where its pieces live. It is remembered, so changing the folder later
        does not lose what was already downloaded."""
        root = self.pieces_root()
        if root:
            t["pieces_root"] = root

    def _falta_carpeta(self, h):
        """True si su carpeta no está (p. ej. un disco externo desconectado): no se toca nada hasta que vuelva."""
        t = self.trabajos[h]
        if not t.get("carpeta"):
            root = t.get("pieces_root")
            if not root or os.path.isdir(root):
                return False
            if os.path.exists(os.path.join(self.dir_resume, h + ".fastresume")):
                return True  # it was there before: the drive is not connected
            try:
                os.makedirs(root, exist_ok=True)
            except OSError:
                return True
            return False
        if os.path.isdir(t["carpeta"]):
            return False
        if t.get("completo") or any(a["estado"] == "listo" for a in (t.get("archivos") or {}).values()):
            return True
        try:
            os.makedirs(t["carpeta"], exist_ok=True)
        except OSError:
            return True
        return False

    def _marcar_borrados(self, h):
        """Archivos ya completos que borraste a mano: no se vuelven a bajar solos. Si reaparecen, se recuperan."""
        n = 0
        for a in (self.trabajos[h].get("archivos") or {}).values():
            esta = os.path.exists(self.ruta_archivo(h, a))
            if a["estado"] == "listo" and not esta:
                a["estado"] = "borrado"
                n += 1
            elif a["estado"] == "borrado" and esta:
                a["estado"] = "bajando"
                self.rehacer.add(h)
                n += 1
        self.sucio |= bool(n)
        return n

    def _anadir_handle(self, h, torrent_bytes=None):
        t = self.trabajos[h]
        carpeta = t.get("carpeta")
        if carpeta:
            if self._falta_carpeta(h):
                self._fallo(h, "falta un archivo o la carpeta")
                return
            if t.get("todo") and t.get("completo") and t.get("raiz") and not t.get("archivos") \
                    and not os.path.exists(os.path.join(carpeta, t["raiz"])):
                self.escribir(f"{self._corto(h)}: borraste su carpeta, así que dejo de compartirlo.")
                del self.trabajos[h]
                self.sucio = True
                return
            self._marcar_borrados(h)
        elif self._falta_carpeta(h):
            self._fallo(h, "falta un archivo o la carpeta")
            return
        resume = os.path.join(self.dir_resume, h + ".fastresume")
        atp = None
        if os.path.exists(resume):
            try:
                with open(resume, "rb") as fh:
                    atp = lt.read_resume_data(fh.read())
            except Exception:  # noqa: BLE001
                atp = None
        if atp is None:
            if torrent_bytes:
                atp = lt.add_torrent_params()
                atp.ti = lt.torrent_info(torrent_bytes)
            else:
                atp = lt.parse_magnet_uri(t["magnet"])
            # modo "solo subir" hasta tener los metadatos y marcar qué piezas queremos
            atp.flags |= lt.torrent_flags.upload_mode
            if carpeta and t.get("archivos"):  # se perdió el estado pero los archivos siguen ahí, con su nombre nuevo
                atp.renamed_files = {int(i): a["nombre"] for i, a in t["archivos"].items()}
        if not atp.peers and "magnet" in t:
            atp.peers = lt.parse_magnet_uri(t["magnet"]).peers  # los que traiga el propio enlace
        if torrent_bytes and t.get("magnet"):
            try:
                mp = lt.parse_magnet_uri(t["magnet"])
                extra_trackers = list(getattr(mp, "trackers", None) or [])
                if extra_trackers:
                    current = list(getattr(atp, "trackers", None) or [])
                    for tr in extra_trackers:
                        if tr not in current:
                            current.append(tr)
                    atp.trackers = current
            except Exception:  # noqa: BLE001 - magnet might have malformed tracker hints
                pass
        atp.save_path = self._base(h)
        atp.flags &= ~lt.torrent_flags.paused
        if carpeta:
            atp.flags |= lt.torrent_flags.auto_managed | lt.torrent_flags.upload_mode  # _aplicar lo destapa
            borrados = [int(i) for i, a in (t.get("archivos") or {}).items() if a["estado"] == "borrado"]
            if borrados and len(atp.file_priorities) > max(borrados):
                fp = list(atp.file_priorities)
                for i in borrados:
                    fp[i] = 0
                atp.file_priorities = fp
        else:
            atp.flags &= ~lt.torrent_flags.auto_managed
        self.handles[h] = self.ses.add_torrent(atp)

    def agregar(self, torrent):
        """torrent: {"ruta","btih","magnet","libros":[{md5,inicio,fin,cab,archivo,tipo,tam,titulo,autor,extension}]}"""
        h = (torrent.get("btih") or "").lower()
        if not h or not torrent.get("magnet"):
            raise RuntimeError(f"sin magnet: {torrent.get('ruta')}")
        with self.lock:
            nuevo = h not in self.trabajos
            t = self.trabajos.setdefault(h, {"ruta": torrent["ruta"], "magnet": torrent["magnet"], "libros": {}})
            n = 0
            for lb in torrent["libros"]:
                if t["libros"].get(lb["md5"], {"estado": "error"})["estado"] == "error":  # nuevo, o falló: otra vez
                    t["libros"][lb["md5"]] = dict(lb, estado="esperando")
                    n += 1
            if nuevo:
                self._choose_root(t)
                self._anadir_handle(h)
            self._hay_mas(h)
        self._guardar()
        return n

    def _hay_mas(self, h):
        """Se pidió algo más de un torrent: recalcular qué piezas bajar."""
        hd = self.handles.get(h)
        if hd and hd.is_valid() and hd.status().is_finished and hd.status().has_metadata:
            self.terminados.add(h)
        self.aplicado.discard(h)

    def _agregar_suelto(self, ruta, btih, magnet, carpeta):
        """Da de alta (o recupera) un torrent cuyos archivos van a una carpeta tuya. Llamar con el candado puesto."""
        h = (btih or "").lower()
        if not h or not magnet:
            raise RuntimeError(f"sin magnet: {ruta}")
        nuevo = h not in self.trabajos
        # si ya estaba como bloque o paquete, se queda donde está y sus archivos se copian al terminar
        t = self.trabajos.setdefault(h, {"ruta": ruta, "magnet": magnet, "libros": {}, "carpeta": carpeta})
        t["destino"] = carpeta
        return h, t, nuevo

    def agregar_archivos(self, ruta, btih, magnet, claves, nombres, carpeta):
        """Baja solo los archivos del torrent cuyo nombre lleva una de esas claves (md5 o aacid) o que se
        llaman así. Cuáles son se sabe cuando llega la lista de archivos."""
        with self.lock:
            h, t, nuevo = self._agregar_suelto(ruta, btih, magnet, carpeta)
            p = t.get("pedido") or {"claves": [], "nombres": []}
            t["pedido"] = {"claves": sorted(set(p["claves"]) | set(claves or [])),
                           "nombres": sorted(set(p["nombres"]) | set(nombres or []))}
            self.no_estaba.discard(h)
            if nuevo:
                self._anadir_handle(h)
            self._hay_mas(h)
        self._guardar()
        return nuevo

    def agregar_completo(self, ruta, btih, magnet, carpeta, donado=False):
        """El torrent entero, con todos sus archivos. Devuelve False si ya lo tenías (entonces se completa)."""
        with self.lock:
            h, t, nuevo = self._agregar_suelto(ruta, btih, magnet, carpeta)
            t["todo"] = True
            if nuevo:
                if donado:
                    t["donado"] = True
                self._anadir_handle(h)
            self._hay_mas(h)
        self._guardar()
        return nuevo

    def agregar_catalogo(self, btih, magnet, carpeta, raiz=None, torrent_bytes=None, archivos=None):
        """Piggyback a catalog snapshot on the same libtorrent session and seed it while the app runs.
        Catalog jobs are marked and excluded from My books / sharing totals.

        archivos=None downloads the whole snapshot (legacy behavior). A list of
        relative file paths (e.g. ["manifest.json", "shards/lang-es.sqlite"])
        prioritizes only those files and completes once they are verified.
        """
        h = (btih or "").lower()
        if not h or not magnet:
            raise RuntimeError("catálogo sin btih/magnet")
        with self.lock:
            nuevo = h not in self.trabajos
            t = self.trabajos.setdefault(h, {"ruta": raiz or magnet, "magnet": magnet, "libros": {}})
            t["ruta"] = raiz or t.get("ruta") or magnet
            t["carpeta"] = carpeta
            t["catalogo"] = True
            if archivos is None:
                t["todo"] = True
                t.pop("catalogo_archivos", None)
            else:
                t["todo"] = False
                t["catalogo_archivos"] = sorted({str(x).replace("\\", "/").lstrip("/")
                                                 for x in archivos if str(x).strip()})
            os.makedirs(carpeta, exist_ok=True)
            hd = self.handles.get(h)
            needs = h not in self.handles or not hd or not hd.is_valid()
            if torrent_bytes and hd and hd.is_valid() and not hd.status().has_metadata:
                try:
                    self.ses.remove_torrent(hd)
                except Exception:  # noqa: BLE001
                    pass
                self.handles.pop(h, None)
                needs = True
            if needs:
                self._anadir_handle(h, torrent_bytes=torrent_bytes)
            self._hay_mas(h)
        self._guardar()
        return nuevo

    def estado_catalogo(self, h):
        h = (h or "").lower()
        hd = self.handles.get(h)
        t = self.trabajos.get(h) or {}
        if not hd or not hd.is_valid():
            return {"complete": False, "progress": 0, "metadata": False, "peers": 0, "seeds": 0,
                    "download_rate": 0, "upload_rate": 0, "path": t.get("carpeta") or ""}
        st = hd.status()
        wanted = t.get("catalogo_archivos")
        if st.has_metadata and wanted is not None:
            ti = hd.torrent_file()
            fs = ti.files()
            plen = ti.piece_length()
            bits = self.tengo(hd)
            base = self._base(h)
            indices, total, got, complete = [], 0, 0, True
            for i in range(fs.num_files()):
                raw_name = fs.file_path(i)
                name = raw_name.replace("\\", "/").lstrip("/")
                if not any(name == w or name.endswith("/" + w) for w in wanted):
                    continue
                indices.append(i)
                size, ini = fs.file_size(i), fs.file_offset(i)
                total += size
                # file_progress is piece-granular: with small snapshots adjacent
                # shards can share a boundary piece and look complete before they
                # were ever materialized on disk. Require both verified pieces and
                # the final file written by libtorrent.
                disk = os.path.join(base, raw_name)
                disk_ok = os.path.isfile(disk) and os.path.getsize(disk) == size
                file_got = 0
                if size:
                    for p in range(ini // plen, (ini + size - 1) // plen + 1):
                        if p < len(bits) and bits[p]:
                            a, b = max(ini, p * plen), min(ini + size, (p + 1) * plen)
                            file_got += max(0, b - a)
                if not disk_ok or file_got < size:
                    complete = False
                got += file_got
            complete = complete and bool(indices)
            progress = (got / total) if total else (1.0 if complete else 0.0)
            if not complete:
                progress = min(progress, 0.999)
        else:
            complete = bool(st.has_metadata and (st.is_seeding or st.is_finished or
                                                 (st.total_wanted and st.total_wanted_done >= st.total_wanted)))
            progress = float(st.progress)
        return {"complete": complete, "progress": round(progress, 4),
                "metadata": bool(st.has_metadata), "peers": st.num_peers, "seeds": st.num_seeds,
                "download_rate": st.download_rate, "upload_rate": st.upload_rate,
                "path": self._base(h), "state": str(st.state)}

    def es_suelto(self, h):
        """¿El motor lleva este torrent por archivos (no solo por piezas de un paquete o un bloque)?"""
        t = self.trabajos.get((h or "").lower()) or {}
        if t.get("catalogo"):
            return False
        return bool(t.get("carpeta") or t.get("todo") or t.get("archivos") or t.get("pedido"))

    def hay_sueltos(self):
        with self.lock:
            return any(self.es_suelto(h) and not (self.trabajos.get(h) or {}).get("catalogo") for h in self.trabajos)

    def resuelto(self, h):
        """None = aún sin lista de archivos; si no, (elegidos, archivos del torrent, bytes elegidos).
        elegidos = 0: el libro no venía en ese torrent."""
        h = h.lower()
        if h in self.no_estaba:
            return 0, 0, 0
        with self.lock:
            t = self.trabajos.get(h)
            if not t or t.get("pedido") or h not in self.mapas:
                return None
            reales = [x for x in self.mapas[h] if x[2] is not None]
            if t.get("todo"):
                return len(reales), len(reales), sum(x[1] for x in reales)
            mios = [a for a in (t.get("archivos") or {}).values() if not a.get("extra")]
            return len(mios), len(reales), sum(a["tam"] for a in mios)

    def donar_rango(self, ruta, btih, magnet, bloque, inicio, fin):
        """Un bloque donado: baja y comparte los bytes [inicio, fin) del torrent (posición global), sea un
        archivo gigante o muchos chicos. No se extrae nada: es para que el torrent no se pierda."""
        h = btih.lower()
        with self.lock:
            nuevo = h not in self.trabajos
            t = self.trabajos.setdefault(h, {"ruta": ruta, "magnet": magnet, "libros": {}})
            t.setdefault("rangos", {})[str(bloque)] = [int(inicio), int(fin) if fin else None]
            if nuevo:
                self._choose_root(t)
                self._anadir_handle(h)
            self._hay_mas(h)
        self._guardar()

    def progreso_rangos(self, h):
        """De 0 a 1: cuánto tengo de los bloques donados de este torrent (None si aún sin metadatos)."""
        hd = self.handles.get(h)
        with self.lock:
            rangos = dict((self.trabajos.get(h) or {}).get("rangos") or {})
        if not rangos or not hd or not hd.is_valid() or not hd.status().has_metadata:
            return None
        ti = hd.torrent_file()
        piezas = set()
        for s, e in rangos.values():
            piezas.update(self._piezas_de(ti, s, e))
        tengo = self.tengo(hd)
        return round(sum(tengo[p] for p in piezas) / max(1, len(piezas)), 3)

    def progreso(self, h):
        """De 0 a 1: cuánto tengo de lo que quiero de este torrent."""
        hd = self.handles.get(h)
        if not hd or not hd.is_valid():
            return 0
        st = hd.status()
        return round(st.total_wanted_done / st.total_wanted, 3) if st.has_metadata and st.total_wanted else 0

    def tamano(self, h):
        """Bytes que ocupa (u ocupará) lo que quiero de este torrent."""
        hd = self.handles.get(h)
        return hd.status().total_wanted if hd and hd.is_valid() else 0

    @staticmethod
    def tengo(hd):
        """[True, False...] por pieza, en una sola consulta (preguntar una por una es lentísimo)."""
        st = hd.status(lt.torrent_handle.query_pieces)
        bits = list(st.pieces)
        if not bits and st.has_metadata:
            bits = [bool(st.is_seeding)] * hd.torrent_file().num_pieces()
        return bits

    @staticmethod
    def _piezas_de(ti, s, e):
        total, plen = ti.total_size(), ti.piece_length()
        s, e = min(max(0, s), total - 1), min(e or total, total)
        return range(s // plen, (max(e, s + 1) - 1) // plen + 1)

    def quitar(self, h):
        """Deja de compartir un torrent. Lo prestado y las piezas de paquetes se borran; los libros que bajaste
        a tu carpeta se quedan. Devuelve dónde quedaron (None si no quedó nada)."""
        with self.lock:
            hd = self.handles.pop(h, None)
            t = self.trabajos.pop(h, None) or {}
            mapa = self.mapas.pop(h, None) or []
            self.aplicado.discard(h)
            for d in (self.visto, self.fallos, self.espera, self.revisado_regalos):
                d.pop(h, None)
        quedo = None
        if hd and self._conserva(t):
            avance = hd.file_progress(lt.torrent_handle.piece_granularity) if mapa else []
            archivos = t.get("archivos") or {}
            a_medias = [os.path.join(t["carpeta"], f".{h}.parts")]
            for i, (_, tam, nombre) in enumerate(mapa):
                a = archivos.get(str(i))
                if nombre is None or not (a or t.get("todo")) or (a and a["estado"] == "borrado"):
                    continue
                if i < len(avance) and avance[i] >= tam:
                    quedo = os.path.join(t["carpeta"], nombre.split("/")[0])
                else:
                    a_medias.append(os.path.join(t["carpeta"], a["nombre"] if a else nombre))
            self.ses.remove_torrent(hd)
            threading.Thread(target=self._borrar, args=(a_medias,), daemon=True).start()
        elif hd:
            self.ses.remove_torrent(hd, lt.session.delete_files)
        try:
            os.remove(os.path.join(self.dir_resume, h + ".fastresume"))
        except OSError:
            pass
        self._guardar()
        return quedo

    @staticmethod
    def _conserva(t):
        """¿Al quitarlo se quedan sus archivos? Sí si los bajaste para ti; no si era solo espacio prestado."""
        return bool(t.get("carpeta")) and not (t.get("donado") and not t.get("archivos"))

    @staticmethod
    def _borrar(rutas):
        """Borra los archivos a medias; libtorrent puede tardar un momento en soltarlos."""
        for _ in range(20):
            time.sleep(0.5)
            for r in rutas:
                try:
                    os.remove(r)
                except OSError:
                    pass
            rutas = [r for r in rutas if os.path.exists(r)]
            if not rutas:
                return

    # ------------------------------------------------------------------ archivos sueltos
    def _corto(self, h):
        return self.trabajos[h]["ruta"].rsplit("/", 1)[-1]

    def ruta_archivo(self, h, a):
        """Dónde está en el disco un archivo elegido."""
        return os.path.normpath(a.get("copia") or os.path.join(self._base(h), a["nombre"]))

    def _mapa(self, h, ti):
        if h not in self.mapas:
            fs = ti.orig_files() if hasattr(ti, "orig_files") else ti.files()
            relleno = fs.flag_pad_file
            self.mapas[h] = [(fs.file_offset(i), fs.file_size(i),
                              None if fs.file_flags(i) & relleno else fs.file_path(i).replace("\\", "/"))
                             for i in range(fs.num_files())]
            nombres = [x[2] for x in self.mapas[h] if x[2]]
            if nombres:
                self.trabajos[h]["raiz"] = nombres[0].split("/")[0]
        return self.mapas[h]

    def _resolver(self, h, mapa):
        """Ya hay lista de archivos: busca los pedidos. Devuelve False si no venía ninguno."""
        t = self.trabajos[h]
        p = t.get("pedido")
        if not p:
            return True
        claves, nombres = set(p["claves"]), set(p["nombres"])
        archivos, n = t.setdefault("archivos", {}), 0
        for i, (_, tam, nombre) in enumerate(mapa):
            if nombre is None:
                continue
            clave = self.clave_de(nombre)
            if clave not in claves and os.path.basename(nombre) not in nombres:
                continue
            n += 1
            a = archivos.get(str(i))
            if a is None:
                archivos[str(i)] = {"clave": clave, "nombre": nombre, "tam": tam, "estado": "bajando"}
            else:
                a.pop("extra", None)
                if a["estado"] == "borrado":  # lo borraste y lo vuelves a pedir
                    a["estado"] = "bajando"
                    a.pop("copia", None)
                    self.rehacer.add(h)
        t.pop("pedido", None)
        self.visto.pop(h, None)
        self.sucio = True
        if not n:
            self.no_estaba.add(h)
            self.escribir(f"  ! {self._corto(h)}: el libro no está dentro de este torrent "
                          "(el catálogo de AA se equivoca a veces); no se baja nada de él.")
            if not archivos and not t.get("todo") and not t["libros"] and not t.get("rangos"):
                self.quitar(h)
                return False
        return True

    def _prioridades_archivos(self, t, mapa):
        """Qué archivos se escriben en tu carpeta. Lo que sobra de las piezas compartidas con sus vecinos
        lo guarda libtorrent aparte, en un archivo .parts, para poder seguir compartiendo esas piezas."""
        if t.get("catalogo") and t.get("catalogo_archivos") is not None:
            wanted = set(t.get("catalogo_archivos") or [])
            fp = []
            for _ini, _tam, nombre in mapa:
                name = (nombre or "").replace("\\", "/").lstrip("/")
                fp.append(NORMAL if name and any(name == w or name.endswith("/" + w) for w in wanted) else 0)
            return fp
        fp = [NORMAL if t.get("todo") and x[2] is not None else 0 for x in mapa]
        for i, a in (t.get("archivos") or {}).items():
            fp[int(i)] = 0 if a["estado"] == "borrado" else NORMAL
        for lb in t["libros"].values():  # libros de paquete: su archivo tiene que existir para poder extraerlos
            if "_s" in lb:
                for i, (ini, tam, nombre) in enumerate(mapa):
                    if nombre is not None and ini < lb["_e"] and ini + tam > lb["_s"]:
                        fp[i] = fp[i] or 1
        return fp

    def _revisar_archivos(self, h, hd, st):
        """Da por listos los archivos elegidos que ya están completos y comprobados."""
        t = self.trabajos.get(h)
        if not t or not self.es_suelto(h) or h not in self.mapas:
            return False
        if st.state in (lt.torrent_status.checking_files, lt.torrent_status.checking_resume_data) \
                or self.visto.get(h) == st.num_pieces:
            return False
        plen, bits, t0 = hd.torrent_file().piece_length(), self.tengo(hd), time.time()
        falta, cambios, vaciado = False, False, False
        with self.lock:
            pend = [(int(i), a) for i, a in (t.get("archivos") or {}).items() if a["estado"] == "bajando"]
        for i, a in pend:
            ini, tam, _ = self.mapas[h][i]
            if tam and not all(bits[ini // plen:(ini + tam - 1) // plen + 1]):
                continue
            if time.time() - t0 > 3:  # no parar el motor: los demás en la próxima vuelta
                falta = self.prisa = True
                break
            if not vaciado:
                hd.flush_cache()
                vaciado = True
            if self._comprobar(h, hd, a):
                cambios = True
            else:
                falta = True
        if not falta:
            self.visto[h] = st.num_pieces
            if t.get("todo") and not t.get("completo") and bits and all(bits):
                t["completo"] = cambios = True
                self.escribir(f"Torrent completo: {self._corto(h)}")
            if t.get("carpeta") and not t.get("todo") and t.get("archivos") and \
                    all(a["estado"] != "bajando" for a in t["archivos"].values()):
                cambios |= self._extras(h, bits, plen)
        if cambios:
            self.sucio = True
            self.por_guardar.add(h)
            self.al_terminar()
        return cambios

    def _comprobar(self, h, hd, a):
        """El archivo ya tiene todas sus piezas (verificadas por el torrent): que esté entero en el disco y que
        sea el del catálogo. Devuelve False si hay que volver a mirar."""
        origen = os.path.join(self._base(h), a["nombre"])
        lleva = time.time() - a.setdefault("_t", time.time())  # el disco puede tardar en escribir lo último
        try:
            if os.path.getsize(origen) != a["tam"]:
                raise OSError("a medias")
            if re.fullmatch(r"[0-9a-f]{32}", a.get("clave") or ""):
                m = hashlib.md5()
                with open(origen, "rb") as fh:
                    for trozo in iter(lambda: fh.read(1 << 20), b""):
                        m.update(trozo)
                if m.hexdigest() != a["clave"]:
                    if lleva < 5:
                        return False
                    a["distinto"] = True
            if not self.trabajos[h].get("carpeta"):
                a["copia"] = self._copiar(origen, self.trabajos[h].get("destino") or self.carpeta)
        except OSError as e:
            if lleva > 60:
                self.escribir(f"ERROR con {os.path.basename(a['nombre'])}: {e}")
                a.pop("_t", None)
                hd.force_recheck()
            return False
        a.pop("_t", None)
        a["estado"] = "listo"
        self.escribir(f"Listo: {os.path.basename(a['nombre'])}")
        if a.get("distinto"):
            self.escribir(f"  ! {os.path.basename(a['nombre'])}: viene así en el torrent, pero no es igual al del catálogo.")
        return True

    @staticmethod
    def _copiar(origen, carpeta):
        """Un libro de un torrent que vive en data/pieces: a tu carpeta, sin ocupar el doble si se puede."""
        os.makedirs(carpeta, exist_ok=True)
        base, ext = os.path.splitext(os.path.join(carpeta, os.path.basename(origen)))
        destino, k = base + ext, 2
        while os.path.exists(destino):
            if os.path.samefile(destino, origen):
                return destino
            destino = f"{base} ({k}){ext}"
            k += 1
        try:
            os.link(origen, destino)
        except OSError:  # otro disco
            shutil.copyfile(origen, destino + ".parcial")
            os.replace(destino + ".parcial", destino)
        return destino

    def _extras(self, h, bits, plen):
        """Libros que no elegiste pero que vinieron completos en las mismas piezas: se sacan del .parts a tu
        carpeta sin bajar nada más."""
        t, mapa = self.trabajos[h], self.mapas[h]
        mias = set()
        for i, a in t["archivos"].items():
            ini, tam, _ = mapa[int(i)]
            if tam and a["estado"] != "borrado":
                mias.update(range(ini // plen, (ini + tam - 1) // plen + 1))
        n = 0
        for i, (ini, tam, nombre) in enumerate(mapa):
            if nombre is None or not tam or str(i) in t["archivos"] or ini // plen not in mias:
                continue
            if all(p in mias and bits[p] for p in range(ini // plen, (ini + tam - 1) // plen + 1)):
                clave = self.clave_de(nombre)
                if self.quiere_extra(clave):
                    t["archivos"][str(i)] = {"clave": clave, "nombre": nombre, "tam": tam, "estado": "bajando", "extra": True}
                    n += 1
        if n:
            self.escribir(f"{n} libro(s) más venían completos en esas piezas: los guardo también como extras.")
            self.aplicado.discard(h)
            self.visto.pop(h, None)
        return bool(n)

    def renombrar(self, h, indice, nuevo):
        """Cambia el nombre de un archivo en el disco sin dejar de compartirlo. «nuevo» es relativo a su carpeta."""
        with self.lock:
            t = self.trabajos.get(h)
            a = ((t or {}).get("archivos") or {}).get(str(indice))
            hd = self.handles.get(h)
            if not a or a["estado"] != "listo" or not hd or not hd.is_valid():
                return False
            if a.get("copia"):
                destino = os.path.join(os.path.dirname(a["copia"]), os.path.basename(nuevo))
                os.rename(a["copia"], destino)
                a["copia"] = destino
                self.sucio = True
                return True
        hd.rename_file(int(indice), nuevo)  # el resultado llega como aviso (_renombrado)
        return True

    def _renombrado(self, alerta):
        h = str(alerta.handle.info_hashes().v1).lower()
        with self.lock:
            a = ((self.trabajos.get(h) or {}).get("archivos") or {}).get(str(int(alerta.index)))
            if a:
                nuevo = alerta.new_name  # función en libtorrent 2; propiedad en otras versiones
                a["nombre"] = (nuevo() if callable(nuevo) else nuevo).replace("\\", "/")
                self.sucio = True
                self.por_guardar.add(h)

    def archivos(self):
        """Todos los archivos elegidos (y los de los torrents completos), para «Mis libros»."""
        out = []
        for h, t in list(self.trabajos.items()):
            if t.get("catalogo"):
                continue
            mapa, hd = self.mapas.get(h), self.handles.get(h)
            if not self.es_suelto(h) or not mapa or not hd or not hd.is_valid():
                continue
            with self.lock:
                elegidos = {int(i): dict(a) for i, a in (t.get("archivos") or {}).items()}
            avance = hd.file_progress(lt.torrent_handle.piece_granularity)
            subido, base = hd.status().all_time_upload, self._base(h)
            for i in (range(len(mapa)) if t.get("todo") else sorted(elegidos)):
                _, tam, nombre = mapa[i]
                a = elegidos.get(i)
                if nombre is None or (a and a["estado"] == "borrado"):
                    continue
                prog = min(1, avance[i] / tam) if tam and i < len(avance) else 0
                if a:
                    prog = 1 if a["estado"] == "listo" else min(prog, 0.999)  # 0.999: falta comprobarlo
                out.append({"btih": h, "indice": i, "clave": a["clave"] if a else self.clave_de(nombre),
                            "nombre": a["nombre"] if a else nombre, "tam": tam, "progreso": prog,
                            "ruta": self.ruta_archivo(h, a) if a else os.path.normpath(os.path.join(base, nombre)),
                            "extra": bool(a and a.get("extra")), "donado": bool(t.get("donado")) and not a,
                            "torrent": self._corto(h), "subido": subido})
        return out

    def totales(self, solo_sueltos=False):
        """Lo que compartes por torrent: [(btih, libros completos, bytes)]."""
        out = []
        for h, t in list(self.trabajos.items()):
            if t.get("catalogo"):
                continue
            hd = self.handles.get(h)
            if not hd or not hd.is_valid() or (solo_sueltos and not self.es_suelto(h)):
                continue
            n = sum(lb["estado"] == "listo" for lb in list(t["libros"].values())) + self._completos(h, t, hd)[1]
            out.append((h, n, hd.status().total_wanted_done))
        return out

    def _completos(self, h, t, hd):
        """(archivos que quiero, cuántos están completos) de un torrent por archivos."""
        if t.get("todo") and h in self.mapas:
            avance = hd.file_progress(lt.torrent_handle.piece_granularity)
            reales = [(x[1], v) for x, v in zip(self.mapas[h], avance) if x[2] is not None]
            return len(reales), sum(v >= tam for tam, v in reales)
        mios = [a for a in list((t.get("archivos") or {}).values()) if a["estado"] != "borrado"]
        return len(mios), sum(a["estado"] == "listo" for a in mios)

    # ------------------------------------------------------------------ fallos de disco
    def _fallo(self, h, motivo):
        antes = self.fallos.get(h)
        if not antes or antes["motivo"] != motivo:
            self.escribir(f"{self._corto(h)}: {motivo}. Lo reintento cada 30 segundos.")
        self.fallos[h] = {"motivo": motivo, "t": time.time()}

    def _atender_fallo(self, h, hd, st):
        """Disco lleno, sin permiso, carpeta desaparecida…: se avisa y se reintenta solo. True = sigue fallando."""
        n, f = st.errc.value(), self.fallos.get(h)
        # libtorrent deja de bajar (upload_mode) cuando no puede escribir
        tapado = h in self.aplicado and bool(st.flags & lt.torrent_flags.upload_mode)
        if not n and not tapado:
            if f and time.time() - f["t"] > 10:  # aguantó el reintento
                self.fallos.pop(h, None)
                self.escribir(f"{self._corto(h)}: ya puedo seguir.")
            return False
        if f and time.time() - f["t"] < 30:
            return True
        motivo = self.motivos_disco.pop(h, None)
        self._fallo(h, MOTIVOS.get(n) or motivo or (f["motivo"] if f else f"error de disco {n}"))
        if self._falta_carpeta(h):
            return True
        if self._marcar_borrados(h):
            self.aplicado.discard(h)
        hd.clear_error()
        if h in self.aplicado:
            hd.unset_flags(lt.torrent_flags.upload_mode)
        hd.resume()
        return True

    def _indice_archivo(self, fs, archivo):
        if archivo:
            a = archivo.replace("\\", "/").lower()
            for i in range(fs.num_files()):
                p = fs.file_path(i).replace("\\", "/").lower()
                if p == a or p.endswith("/" + a):
                    return i
            return None
        # paquete de un solo archivo (o el más grande)
        return max(range(fs.num_files()), key=fs.file_size)

    def _rango(self, lb):
        """Bytes (relativos al archivo dentro del torrent) que hay que bajar para este libro."""
        if lb.get("tipo") == "zip":
            s = lb["inicio"] - (lb.get("cab") or 30)
            e = lb.get("fin") or (lb["inicio"] + (lb.get("tam") or 0))
        else:  # tar: la cabecera de 512 bytes va justo antes de los datos
            s = max(0, lb["inicio"] - 512)
            e = lb["inicio"] + (lb.get("tam") or 0)
        return s, e

    def _aplicar(self, h):
        hd = self.handles.get(h)
        if not hd or not hd.is_valid() or not hd.status().has_metadata:
            return False
        ti = hd.torrent_file()
        fs, plen = ti.files(), ti.piece_length()
        prios = [0] * ti.num_pieces()
        with self.lock:
            t = self.trabajos.get(h)
            if t is None:
                return False
            mapa = self._mapa(h, ti)
            if not self._resolver(h, mapa):
                return False
            for lb in t["libros"].values():
                if lb["estado"] in ("listo", "error"):
                    pass
                if lb.get("global"):  # posiciones contadas desde el inicio del torrent (scihub)
                    base = 0
                else:
                    i = self._indice_archivo(fs, lb.get("archivo"))
                    if i is None:
                        lb["estado"], lb["error"] = "error", f"no encuentro {lb.get('archivo')} en el torrent"
                        continue
                    base = fs.file_offset(i)
                s, e = self._rango(lb)
                lb["_s"], lb["_e"] = base + s, base + e
                lb["_p"] = list(range(lb["_s"] // plen, (max(lb["_e"], lb["_s"] + 1) - 1) // plen + 1))
                # las piezas de libros ya listos se quedan para seguir compartiéndolas
                for p in lb["_p"]:
                    prios[p] = PRIO
                if lb["estado"] == "esperando":
                    lb["estado"] = "bajando"
            for s_, e_ in (t.get("rangos") or {}).values():
                for p in self._piezas_de(ti, s_, e_):
                    prios[p] = 1  # bloques donados: prioridad normal (tus libros van primero)
            fp = self._prioridades_archivos(t, mapa)
        if t.get("carpeta"):
            # libtorrent aplica las prioridades de archivo con retraso, y al hacerlo pisa las de piezas:
            # se espera (sin pedir nada) a que estén puestas y solo entonces se sigue
            ahora = [0 if x[2] is None else v for x, v in zip(mapa, hd.get_file_priorities())]
            if ahora != fp and self.espera.get(h, 0) < 10:
                self.espera[h] = self.espera.get(h, 0) + 1
                hd.set_flags(lt.torrent_flags.upload_mode)
                hd.prioritize_files(fp)
                return False
            self.espera.pop(h, None)
        if not t.get("carpeta") or t["libros"] or t.get("rangos"):
            for (ini, tam, _), v in zip(mapa, fp):
                if v == NORMAL and tam:
                    for p in range(ini // plen, (ini + tam - 1) // plen + 1):
                        prios[p] = max(prios[p], NORMAL)
            hd.prioritize_pieces(prios)
        hd.unset_flags(lt.torrent_flags.upload_mode)
        hd.resume()
        if h in self.rehacer:
            self.rehacer.discard(h)
            hd.force_recheck()
        if h in self.terminados:
            # Había terminado y ahora se quiere algo más. Al terminar, libtorrent descarta a los seeders y ya no
            # vuelve a llamarlos (si el torrent solo tiene uno, se quedaría parado): se da de alta otra vez.
            self.terminados.discard(h)
            if not hd.status().is_finished:
                self.realta.add(h)
        self.visto.pop(h, None)
        self.aplicado.add(h)
        self.por_guardar.add(h)
        return True

    def _extraer(self, h, lb):
        hd = self.handles[h]
        hd.flush_cache()
        datos = self._leer(h, hd.torrent_file().files(), lb["_s"], lb["_e"])
        if lb.get("tipo") == "zip":
            if datos[:4] != b"PK\x03\x04":
                raise ValueError("la cabecera zip no está donde se esperaba")
            metodo, = struct.unpack("<H", datos[8:10])
            n, x = struct.unpack("<HH", datos[26:30])
            cuerpo = datos[30 + n + x:]
            if metodo == 8:
                cuerpo = zlib.decompressobj(-15).decompress(cuerpo)
            elif metodo != 0:
                raise ValueError(f"compresión zip {metodo} no soportada")
        else:
            cab = datos[:512] if lb["inicio"] >= 512 else b""
            cuerpo = datos[len(cab):]
            try:
                tam = int(cab[124:136].strip(b"\0 ") or b"0", 8) if cab else 0
            except ValueError:
                tam = 0
            if tam and tam <= len(cuerpo):
                cuerpo = cuerpo[:tam]
        if hashlib.md5(cuerpo).hexdigest() != lb["md5"]:
            raise ValueError("el md5 no coincide")
        carpeta = os.path.join(self.carpeta, "Extras") if lb.get("regalo") else self.carpeta
        os.makedirs(carpeta, exist_ok=True)
        destino = os.path.join(carpeta, self.nombre_de(lb))
        base, ext = os.path.splitext(destino)
        k = 2
        while os.path.exists(destino) and hashlib.md5(open(destino, "rb").read()).hexdigest() != lb["md5"]:
            destino = f"{base} ({k}){ext}"; k += 1
        tmp = destino + ".parcial"
        with open(tmp, "wb") as fh:
            fh.write(cuerpo)
        os.replace(tmp, destino)
        return destino

    def _leer(self, h, fs, s, e):
        """Lee los bytes [s, e) del torrent (posición global), aunque crucen de un archivo a otro."""
        partes = []
        for i in range(fs.num_files()):
            a = fs.file_offset(i)
            b = a + fs.file_size(i)
            if b <= s or a >= e:
                continue
            mio = (self.trabajos[h].get("archivos") or {}).get(str(i))  # puede tener otro nombre
            with open(os.path.join(self._base(h), mio["nombre"] if mio else fs.file_path(i)), "rb") as fh:
                fh.seek(max(s, a) - a)
                partes.append(fh.read(min(e, b) - max(s, a)))
        return b"".join(partes)

    def _revisar(self):
        cambios = False
        for h in [h for h in list(self.trabajos) if h not in self.handles]:  # su disco no estaba al arrancar
            if time.time() - self.fallos.get(h, {"t": 0})["t"] > 30:
                with self.lock:
                    if h in self.trabajos and h not in self.handles:
                        self._anadir_handle(h)
        for h, hd in list(self.handles.items()):
            if not hd.is_valid() or h not in self.trabajos:
                continue
            st = hd.status()
            if self._atender_fallo(h, hd, st):
                continue
            if h not in self.aplicado and not self._aplicar(h):
                continue
            self._revisar_archivos(h, hd, st)
            with self.lock:
                pend = [lb for lb in self.trabajos.get(h, {}).get("libros", {}).values()
                        if lb["estado"] == "bajando" and "_p" in lb]
            for lb in pend:
                if all(hd.have_piece(p) for p in lb["_p"]):
                    try:
                        lb["ruta_local"] = self._extraer(h, lb)
                        lb["estado"] = "listo"
                        self.escribir(f"Listo (por piezas): {os.path.basename(lb['ruta_local'])}")
                    except Exception as e:  # noqa: BLE001
                        lb["intentos"] = lb.get("intentos", 0) + 1
                        if lb["intentos"] >= 3:
                            lb["estado"], lb["error"] = "error", str(e)
                            self.escribir(f"ERROR con {lb['md5']}: {e}")
                    cambios = True
            t = self.trabajos.get(h) or {}
            if self.vecinos and not t.get("carpeta") and not t.get("todo"):
                try:
                    cambios |= self._regalos(h, hd)
                except Exception as e:  # noqa: BLE001 - el servidor puede no estar
                    self.revisado_regalos[h] = -1
                    self.escribir(f"no pude buscar libros de regalo: {e}")
        if cambios:
            self._guardar()

    def _regalos(self, h, hd):
        """Las piezas bajadas traen otros libros completos: los pedimos al servidor y se extraen también."""
        st = hd.status()
        if not st.has_metadata:
            return False
        ti = hd.torrent_file()
        plen, n, total = ti.piece_length(), ti.num_pieces(), ti.total_size()
        if self.revisado_regalos.get(h) == st.num_pieces:
            return False
        bits = self.tengo(hd)
        tengo = [p for p in range(n) if bits[p]]
        if not tengo or self.revisado_regalos.get(h) == len(tengo):
            return False
        self.revisado_regalos[h] = len(tengo)
        rangos, ini, prev = [], tengo[0], tengo[0]
        for p in tengo[1:] + [None]:
            if p is not None and p == prev + 1:
                prev = p
                continue
            rangos.append([ini * plen, min((prev + 1) * plen, total)])
            if p is not None:
                ini = prev = p
        with self.lock:
            ruta = self.trabajos[h]["ruta"]
        nuevos = 0
        for lb in self.vecinos(ruta, rangos):
            with self.lock:
                libros = self.trabajos[h]["libros"]
                if lb["md5"] not in libros:
                    libros[lb["md5"]] = dict(lb, estado="esperando", regalo=True)
                    nuevos += 1
        if nuevos:
            self.escribir(f"{nuevos} libro(s) más venían completos en esas piezas: van a la carpeta «Extras».")
            self.aplicado.discard(h)
        return bool(nuevos)

    def _bucle(self):
        ultimo_resume = time.time()
        while self.vivo:
            for a in self.ses.pop_alerts():
                try:
                    if isinstance(a, lt.save_resume_data_alert):
                        self._escribir_resume(a)
                        self._dar_realta(str(a.handle.info_hashes().v1).lower())
                    elif isinstance(a, lt.metadata_received_alert):
                        self.aplicado.discard(str(a.handle.info_hashes().v1).lower())
                    elif isinstance(a, lt.torrent_finished_alert):  # ya tiene todo lo pedido: que conste
                        self.por_guardar.add(str(a.handle.info_hashes().v1).lower())
                    elif isinstance(a, lt.file_renamed_alert):
                        self._renombrado(a)
                    elif isinstance(a, lt.file_rename_failed_alert):
                        self.escribir(f"  no pude renombrar {self._corto(str(a.handle.info_hashes().v1).lower())}: "
                                      f"error {a.error.value()}")
                    elif isinstance(a, lt.file_error_alert):
                        n = a.error.value()
                        self.motivos_disco[str(a.handle.info_hashes().v1).lower()] = MOTIVOS.get(n, f"error de disco {n}")
                except Exception:  # noqa: BLE001 - el torrent ya se quitó, o falló el disco de data/
                    continue
            try:
                self._revisar()
                if self.sucio and time.time() - self.ultimo_guardado > 10:
                    self._guardar()
            except Exception as e:  # noqa: BLE001
                self.escribir(f"motor de piezas: {e}")
            # lo que cambió se anota enseguida (si se apaga de golpe, se retoma ahí) y lo demás cada minuto
            for h in list(self.por_guardar):
                self.por_guardar.discard(h)
                hd = self.handles.get(h)
                if hd and hd.is_valid():
                    hd.save_resume_data(lt.torrent_handle.save_info_dict)
            if time.time() - ultimo_resume > 60:
                self.guardar_resume()
                ultimo_resume = time.time()
            self.ses.wait_for_alert(50 if self.prisa else 2000)
            self.prisa = False

    def _escribir_resume(self, a):
        h = str(a.handle.info_hashes().v1).lower()
        if h not in self.trabajos:
            return
        ruta = os.path.join(self.dir_resume, h + ".fastresume")
        with open(ruta + ".tmp", "wb") as fh:
            fh.write(lt.write_resume_data_buf(a.params))
        os.replace(ruta + ".tmp", ruta)

    def _dar_realta(self, h):
        """Con su estado recién guardado: quitarlo de la sesión y volver a ponerlo, sin tocar sus archivos."""
        with self.lock:
            if h not in self.realta or h not in self.handles:
                return
            self.realta.discard(h)
            st = self.handles[h].status()
            if st.num_peers or st.is_finished:  # ya encontró a alguien: no hace falta
                return
            self.aplicado.discard(h)
            self.ses.remove_torrent(self.handles.pop(h))
            self._anadir_handle(h)

    def guardar_resume(self):
        """Pide guardar el estado de los que cambiaron; devuelve cuántos (cada uno responde con un aviso)."""
        n = 0
        for hd in list(self.handles.values()):
            if hd.is_valid() and hd.status().has_metadata and hd.need_save_resume_data():
                hd.save_resume_data(lt.torrent_handle.save_info_dict)
                n += 1
        return n

    def cerrar(self):
        self.vivo = False
        self.hilo.join(5)
        self._guardar()
        self.ses.pause()
        n, limite = self.guardar_resume(), time.time() + 10
        while n > 0 and time.time() < limite:
            self.ses.wait_for_alert(500)
            for a in self.ses.pop_alerts():
                if isinstance(a, lt.save_resume_data_alert):
                    self._escribir_resume(a)
                    n -= 1
                elif isinstance(a, lt.save_resume_data_failed_alert):
                    n -= 1

    # ------------------------------------------------------------------ para la interfaz
    def estado(self):
        out, sub_total = [], 0
        with self.lock:
            for h, t in self.trabajos.items():
                if t.get("catalogo"):
                    continue
                hd = self.handles.get(h)
                st = hd.status() if hd and hd.is_valid() else None
                libros = list(t["libros"].values())
                suelto = self.es_suelto(h)
                quiero, listos = self._completos(h, t, hd) if suelto and st else (0, 0)
                extras = sum(bool(lb.get("regalo")) for lb in libros) + \
                    sum(bool(a.get("extra")) and a["estado"] != "borrado" for a in (t.get("archivos") or {}).values())
                sub_total += st.all_time_upload if st else 0
                out.append({
                    "btih": h, "ruta": t["ruta"],
                    "metadatos": bool(st and st.has_metadata),
                    "tipo": "completo" if t.get("todo") else "archivos" if suelto else "paquete",
                    "donado": bool(t.get("donado")), "extras": extras, "conserva": self._conserva(t),
                    "fallo": (self.fallos.get(h) or {}).get("motivo") or "",
                    "libros": len(libros) + quiero, "listos": sum(lb["estado"] == "listo" for lb in libros) + listos,
                    "bloques_donados": len(t.get("rangos") or {}),
                    "errores": sum(lb["estado"] == "error" for lb in libros),
                    "progreso": round(st.progress * 100, 1) if st else 0,
                    "bajada": st.download_rate if st else 0, "subida": st.upload_rate if st else 0,
                    "subido_total": st.all_time_upload if st else 0,
                    "seeds": st.num_seeds if st else 0, "pares": st.num_peers if st else 0,
                    # lo que de verdad se baja: las piezas que contienen tus libros (no el paquete)
                    "quiero_bytes": st.total_wanted if st else 0, "tengo_bytes": st.total_wanted_done if st else 0,
                    "paquete_bytes": st.total if st and st.has_metadata else 0,
                    "detalle": [{k: v for k, v in lb.items() if not k.startswith("_")} for lb in libros[:200]],
                })
        return {"torrents": out, "subido_total": sub_total}

    def libros_listos(self):
        with self.lock:
            return [dict(lb, btih=h) for h, t in self.trabajos.items() for lb in t["libros"].values()
                    if lb["estado"] == "listo" and lb.get("ruta_local")]

    def libros_pendientes(self):
        """Libros de piezas que aún se están bajando (o fallaron), para mostrarlos en la biblioteca."""
        out = []
        with self.lock:
            for h, t in self.trabajos.items():
                if t.get("catalogo") or t.get("todo") or t.get("pedido") or t.get("rangos"):
                    continue
                hd = self.handles.get(h)
                st = hd.status() if hd and hd.is_valid() else None
                tengo = self.tengo(hd) if st and st.has_metadata else []
                for lb in t["libros"].values():
                    if lb["estado"] == "listo" or lb.get("ruta_local"):
                        continue
                    prog = 0.0
                    p = lb.get("_p") or []
                    if p and tengo:
                        prog = min(0.999, sum(1 for i in p if i < len(tengo) and tengo[i]) / max(1, len(p)))
                    out.append({"md5": lb["md5"], "titulo": lb.get("titulo") or lb["md5"],
                                "autor": lb.get("autor") or "", "archivo": self.nombre_de(lb),
                                "tam": lb.get("tam") or 0, "estado": lb["estado"],
                                "error": lb.get("error") or "", "progreso": round(prog, 3), "btih": h})
        return out
