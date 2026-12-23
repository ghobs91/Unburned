<p align="center"><img src="assets/banner.svg" alt="The Unburned: guarda lo que lees, comparte lo que guardas" width="100%"></p>

<p align="center">
  <a href="https://git.theunburned.org/theunburned/unburned/releases/latest"><img alt="Latest version" src="https://img.shields.io/gitea/v/release/theunburned/unburned?gitea_url=https%3A%2F%2Fgit.theunburned.org&label=version&color=f59e0b"></a>
  <a href="LICENSE"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-3b82f6"></a>
  <img alt="Windows · Linux · macOS · Docker" src="https://img.shields.io/badge/runs%20on-Windows%20·%20Linux%20·%20macOS%20·%20Docker-555">
  <img alt="English · Español · Português" src="https://img.shields.io/badge/UI-EN%20·%20ES%20·%20PT-10b981">
</p>

<p align="center">
  <a href="https://git.theunburned.org/theunburned/unburned/releases/latest"><b>⬇ Descargar</b></a> ·
  <a href="https://theunburned.org"><b>🌐 Página</b></a> ·
  <a href="https://theunburned.org/community/"><b>💬 Comunidad</b></a> ·
  <a href="#-apoya-el-proyecto"><b>💜 Apoyar</b></a>
  <br><sub><a href="README.md">English</a> · <b>Español</b></sub>
</p>

---

**Buscas libros como en una biblioteca, eliges exactamente los que quieres y The Unburned baja
solo esos archivos de los torrents públicos de libros.** Los lees en el lector integrado y los
sigues compartiendo para que nunca desaparezcan. Cada persona que guarda y comparte un libro es una
copia más que sobrevive: *lo que sigue sin arder.*

<p align="center"><img src="assets/screenshots/library.jpg" alt="Mis libros" width="880"></p>

## ✨ Qué hace

<table>
<tr>
<td width="50%" valign="top">

### 🎯 Solo lo que eliges
Marca libros con **Quiero**, toma *todo de este autor* o escribe **reglas** (idioma, formato, saga,
editorial, año, tamaño…). Se bajan solo esos archivos, nunca el torrent entero.

</td>
<td width="50%" valign="top">

### 🧩 Libros dentro de paquetes gigantes
Algunos libros solo existen dentro de paquetes `.tar` de varios terabytes. El **motor de piezas** pide
al enjambre solo las piezas de tu libro, comprueba su md5 y las comparte. Un libro de un paquete de
3 TB ≈ 256 MB.

</td>
</tr>
<tr>
<td valign="top">

### 📖 Una biblioteca en tu computadora
Vista de estante o lista con portadas, filtros y un lector de EPUB, PDF, CBZ, FB2, TXT, HTML e
imágenes. Reconoce hasta archivos sin extensión.

</td>
<td valign="top">

### 🌱 Mantén vivos los libros
**Adoptar** sugiere libros de torrents casi muertos; **Donar espacio** le da a cada persona un bloque
distinto de ~1 GB de los torrents más raros (o torrents enteros si caben), así muchos discos chicos
cubren todo. **Lo que guardo** lista cada pieza que guardas para la biblioteca, con un enlace que abre el
[mapa de torrents](https://theunburned.org/map/) justo ahí (sales como «anonymous» salvo que elijas lo contrario).

</td>
</tr>
<tr>
<td valign="top">

### 💬 Comunidad, sin cuentas
Comenta cualquier libro y avisa de archivos malos (no abre, no es el libro, datos mal, malware…).
Eliges un apodo y te llevas un token: **sin correo ni contraseña.** Foro en
[theunburned.org/community](https://theunburned.org/community/).

</td>
<td valign="top">

### 🔒 Tuyo y privado
Tus listas y ajustes se quedan en tu computadora. Sin cuentas, sin rastreo, sin anuncios. Las estadísticas
anónimas vienen apagadas; tú decides si las enciendes en Ajustes. Para ponerles título y portada, el programa le pregunta
al catálogo por tus archivos usando su huella.
Español, English y Português; modo claro y oscuro.

</td>
</tr>
</table>

## 🔄 Cómo funciona

```mermaid
flowchart LR
    A["🔎 Buscar<br>157M registros"] --> B["✅ Elegir<br>libros o reglas"]
    B --> C["🧮 Plan<br>qué torrents, qué archivos"]
    C --> D["⬇ Motor propio o qBittorrent<br>solo esos archivos"]
    C --> E["🧩 Motor de piezas<br>libros dentro de paquetes"]
    D --> F["📖 Leer<br>y seguir compartiendo"]
    E --> F
```

El catálogo es una instantánea firmada y dividida en shards, distribuida como torrent de BitTorrent y
descubrible por relays de Nostr; el programa la verifica, la mantiene activa y la comparte, y luego
busca y planea localmente. Cada shard es una base SQLite + FTS5 autónoma por idioma o colección, así
que puedes descargar y verificar solo los shards que suscribes (por ejemplo `es`) en lugar del
catálogo completo. Los espejos HTTP del catálogo siguen como respaldo, y las descargas usan el motor
propio o tu qBittorrent si lo prefieres.

## 🖼️ Por dentro

<table>
  <tr>
    <td><img src="assets/screenshots/search.jpg" alt="Buscar"></td>
    <td><img src="assets/screenshots/book.jpg" alt="Ficha del libro"></td>
  </tr>
  <tr><td align="center"><b>Buscar</b></td><td align="center"><b>Ficha del libro</b></td></tr>
  <tr>
    <td><img src="assets/screenshots/library.jpg" alt="Mis libros"></td>
    <td><img src="assets/screenshots/download.jpg" alt="Bajando y compartiendo"></td>
  </tr>
  <tr><td align="center"><b>Mis libros</b></td><td align="center"><b>Bajando y compartiendo</b></td></tr>
</table>

## 🚀 Empezar

No hay que instalar nada más: el programa baja y comparte solo. ¿Ya usas
**[qBittorrent](https://www.qbittorrent.org/) 4.5+**? Activa su interfaz web (Herramientas → Opciones → **Interfaz web**)
y el programa lo usará; tú eliges en **Ajustes**.

| | Cómo | |
|---|---|---|
| 🪟 **Windows** | Baja `Unburned.exe` y dale doble clic. No necesita Python. | [Descargar](https://git.theunburned.org/theunburned/unburned/releases/latest) |
| 🐍 **Sin el .exe** (Windows, Linux, macOS) | Python 3.9 a 3.13, descomprime y abre `Unburned.bat` (Windows) o `./unburned.sh`. La primera vez instala `libtorrent` solo. | [.tar.gz / .zip](https://git.theunburned.org/theunburned/unburned/releases/latest) |
| 🐳 **Docker · NAS** | `docker compose up -d` levanta The Unburned **y** qBittorrent, con contraseña. | [Abajo](#-docker) |

Se abre en tu navegador en http://127.0.0.1:8765. Después:

1. **Buscar** y marca libros con **Quiero**, o pon **Reglas**.
2. **Descargar** → *Calcular plan* → descargar.
3. Lee y organiza todo en **Mis libros**.

En Windows, **Ajustes → Segundo plano** lo deja compartiendo sin la ventana y puede abrirlo al
encender la computadora (viene apagado).

**Actualizaciones.** Cuando hay una versión nueva te avisa. `Unburned.exe` puede actualizarse solo: baja la nueva de
Releases, compara su SHA-256 y se vuelve a abrir. Tus libros y ajustes se quedan. El aviso se apaga en **Ajustes**.

### 🐳 Docker

```sh
cp .env.example .env      # pon tus contraseñas
docker compose up -d      # The Unburned + qBittorrent, ya conectados
```

Abre `http://TU-SERVIDOR:8765`; pide el usuario y la contraseña del `.env`. La imagen se compila en
público: `docker pull git.theunburned.org/theunburned/unburned:latest`.

## 🔏 Compilado en público: comprueba tu descarga

Cada archivo de [Releases](https://git.theunburned.org/theunburned/unburned/releases) lo genera el [flujo público](.forgejo/workflows/build.yml)
de este repositorio a partir del código etiquetado, nunca en la computadora de alguien. Cada versión
trae la SHA-256 de sus archivos y el enlace a su registro de compilación. En Windows:

```bat
certutil -hashfile Unburned.exe SHA256
```

El programa no pide permisos de administrador, no instala servicios, y solo habla con el servidor y
los espejos del catálogo que configures, los relays de Nostr que configures (los operadores del relay
ven tu IP, como en cualquier relay público), el enjambre del torrent del catálogo, este repositorio
(para ver si hay versión nueva), la red de torrents y tu qBittorrent si lo usas. Se quita borrando su
carpeta.

**¿Tu antivirus se queja?** El .exe es Python empaquetado con PyInstaller y no está firmado, y algunos antivirus
marcan ese tipo de archivo. Comprueba su SHA-256, o ábrelo desde el código: es el mismo programa.

## 🗂️ El catálogo

Las instantáneas del catálogo se firman con la clave secp256k1 de un editor y se distribuyen como
torrents BitTorrent; los espejos HTTP del mismo paquete son web seeds opcionales. Los clientes
pueden descubrir el último anuncio por relays de Nostr (kind 30078, NIP-78) de una lista ordenada de
npubs editores de confianza, verificar la firma del manifiesto, la cadena de secuencias y el hash de
cada archivo seleccionado, y compartir la instantánea activa y la anterior. En **Ajustes → Catálogo**
eliges Nostr + torrent o solo HTTP, seleccionas los shards/idiomas del catálogo (vacío = todos),
gestionas editores y relays de confianza, y ves la instantánea activa y si se está compartiendo. La
lista de espejos HTTP (**Ajustes → Servidor del catálogo**) sigue como respaldo y cuando no hay ningún
editor de confianza. Publicar una instantánea y montar un espejo se explica en
[docs/DECENTRALIZED_CATALOG.md](docs/DECENTRALIZED_CATALOG.md).

**Límites conocidos:** el catálogo viene del último volcado público de metadatos (2026-02-08), así
que los archivos posteriores salen sin ficha; faltan las posiciones de los 33 paquetes de scihub de
2026; el motor de piezas comparte mientras The Unburned está abierto.

> **Proyecto independiente.** The Unburned no forma parte de Anna's Archive, Library Genesis,
> Z-Library, Sci-Hub ni de ninguna otra biblioteca, y no habla en su nombre. No aloja libros: solo
> usa los metadatos y la lista de torrents que esas bibliotecas hicieron públicos. Cada quien baja y
> comparte por BitTorrent bajo su propia responsabilidad. Al compartir, tu IP es visible para el
> resto del enjambre, como con cualquier torrent.

## 🤝 Contribuir

Traducciones, pruebas, código y documentación son bienvenidos. Lee [CONTRIBUIR.md](CONTRIBUIR.md),
pregunta en la [comunidad](https://theunburned.org/community/) o abre un issue.

## 💜 Apoya el proyecto

Gratis para siempre: sin pagos, sin cuentas, sin velocidad de pago. La donación más valiosa es
**dejar el programa abierto compartiendo**. Para ayudar con servidores y discos, las direcciones
para donar están en [theunburned.org](https://theunburned.org/#support) y en el enlace 💜 del programa.

## 📬 Contacto

Preguntas, prensa o reportes de seguridad: **theunburned@qrypty.com**

## 📜 Licencia

[AGPL-3.0-or-later](LICENSE): úsalo, estúdialo, cámbialo y compártelo, siempre que compartas tus
cambios con la misma licencia.

## 📚 Gracias

A **Anna's Archive**, **Library Genesis**, **Z-Library**, **Sci-Hub** y a todos los que comparten.
Su trabajo y los datos que hicieron públicos hacen posible The Unburned. No hablamos en su nombre.
