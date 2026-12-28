<p align="center"><img src="assets/banner.svg" alt="The Unburned: guarda lo que lees, comparte lo que guardas" width="100%"></p>

<p align="center">
  <b>Licencia:</b> AGPL-3.0-or-later · <b>Funciona en:</b> Windows · Linux · macOS · Docker · <b>Interfaz:</b> English · Español · Português
</p>

<p align="center">
  <a href="../../releases/latest"><b>⬇ Descargar</b></a> ·
  <a href="docs/DECENTRALIZED_CATALOG.md"><b>🗂️ Catálogo</b></a> ·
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
mapa de torrents en el sitio que configures, si tienes uno (sales como «anonymous» salvo que elijas lo contrario).

</td>
</tr>
<tr>
<td valign="top">

### 💬 Comunidad, sin cuentas
Comenta cualquier libro y avisa de archivos malos (no abre, no es el libro, datos mal, malware…).
Eliges un apodo y te llevas un token: **sin correo ni contraseña.** Los comentarios, reportes y
verificaciones son eventos Nostr firmados que se guardan en local y se comparten por relays públicos,
así que la comunidad funciona sin servidor central. Los enlaces al foro/mapa apuntan al sitio que
configures, si tienes uno.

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
    C --> D["⬇ Motor propio<br>solo esos archivos"]
    C --> E["🧩 Motor de piezas<br>libros dentro de paquetes"]
    D --> F["📖 Leer<br>y seguir compartiendo"]
    E --> F
```

El catálogo es una instantánea firmada y dividida en shards, distribuida como torrent de BitTorrent y
descubrible por relays de Nostr; el programa la verifica, la mantiene activa y la comparte, y luego
busca y planea localmente. Cada shard es una base SQLite + FTS5 autónoma por idioma o colección, así
que puedes descargar y verificar solo los shards que suscribes (por ejemplo `es`) en lugar del
catálogo completo. Los espejos HTTP del catálogo siguen como respaldo, y las descargas usan el motor
propio.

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

No hay que instalar nada más: el programa baja y comparte solo.

| | Cómo | |
|---|---|---|
| 🪟 **Windows** | Baja `Unburned.exe` y dale doble clic. No necesita Python. | [Descargar](../../releases/latest) |
| 🐍 **Sin el .exe** (Windows, Linux, macOS) | Python 3.9 a 3.13, descomprime y abre `Unburned.bat` (Windows) o `./unburned.sh`. La primera vez instala `libtorrent` solo. | [.tar.gz / .zip](../../releases/latest) |
| 🐳 **Docker · NAS** | `docker compose up -d --build` levanta The Unburned, con contraseña. | [Abajo](#-docker) |

Se abre en tu navegador en http://127.0.0.1:8765. Después:

1. **Buscar** y marca libros con **Quiero**, o pon **Reglas**.
2. **Descargar** → *Calcular plan* → descargar.
3. Lee y organiza todo en **Mis libros**.

En Windows, **Ajustes → Segundo plano** lo deja compartiendo sin la ventana y puede abrirlo al
encender la computadora (viene apagado).

**Actualizaciones.** El aviso está desactivado salvo que apuntes `UNBURNED_REPO` (por ejemplo
`https://forge.example/owner/repo`) al repositorio que aloja este proyecto. Si lo activas y hay una versión
nueva, recibes un aviso; `Unburned.exe` puede actualizarse solo bajando la nueva versión de ese
repositorio, comparando su SHA-256 y volviendo a abrirse. Tus libros y ajustes se quedan. El aviso se apaga en **Ajustes**.

### 🐳 Docker

```sh
cp .env.example .env      # pon tus contraseñas y los ajustes opcionales de catálogo/sitio
docker compose up -d --build   # The Unburned, con contraseña
```

Abre `http://TU-SERVIDOR:8765`; pide el usuario y la contraseña del `.env`. La imagen se compila
localmente por defecto y se etiqueta `theunburned:local`; define `UNBURNED_IMAGE` para usar una imagen
que publiques en tu propio registro.

### 🌐 Sitio web (opcional)

`sitio/` es un sitio estático que puedes alojar tú. Edita `sitio/config.js` para poner tu API del
catálogo, la URL del repositorio fuente, el contacto y la clave opcional de Turnstile; los valores
vacíos ocultan esos enlaces. La aplicación y el sitio no hacen peticiones a ningún dominio fijo del proyecto.

## 🔏 Compilado en público: comprueba tu descarga

Cada archivo adjunto a las **Releases** del repositorio que aloja este proyecto lo genera el [flujo público](.forgejo/workflows/build.yml)
de este repositorio a partir del código etiquetado, nunca en la computadora de alguien. Cada versión
trae la SHA-256 de sus archivos y el enlace a su registro de compilación. En Windows:

```bat
certutil -hashfile Unburned.exe SHA256
```

El programa no pide permisos de administrador, no instala servicios, y solo habla con el servidor y
los espejos del catálogo que configures, los relays de Nostr que configures (los operadores del relay
ven tu IP, como en cualquier relay público), la red de relays de la comunidad, el enjambre del torrent del catálogo, el repositorio que
configures para las actualizaciones, la red de torrents y los proveedores de terceros que actives
explícitamente (tu proveedor de Turnstile, si lo configuras). Se quita borrando su carpeta.

**¿Tu antivirus se queja?** El .exe es Python empaquetado con PyInstaller y no está firmado, y algunos antivirus
marcan ese tipo de archivo. Comprueba su SHA-256, o ábrelo desde el código: es el mismo programa.

## 🗂️ El catálogo

Las instantáneas del catálogo se firman con la clave secp256k1 de un editor y se distribuyen como
torrents BitTorrent; los espejos HTTP del mismo paquete son web seeds opcionales. Los clientes
pueden descubrir el último anuncio por relays de Nostr (kind 30078, NIP-78) de una lista ordenada de
npubs editores de confianza, verificar la firma del manifiesto, la cadena de secuencias y el hash de
cada archivo seleccionado, y compartir la instantánea activa y la anterior. En **Ajustes → Catálogo**
eliges Nostr + torrent o solo HTTP, seleccionas los shards/idiomas del catálogo (vacío = todos),
gestionas editores y relays de confianza (por defecto usa varios relays públicos vivos; puedes editarlos
o elegir solo HTTP), descubres anuncios públicos de editores (siguen sin confianza hasta que pulses **Confiar**) y ves la instantánea activa y si se está compartiendo. No hay nada preconfigurado: pon tu
propio servidor de catálogo (**Ajustes → Servidor del catálogo**) o configura editores y relays de
confianza (**Ajustes → Catálogo**); sin nada de eso no hay catálogo que buscar hasta que configures uno. La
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
o abre un issue en la forja que aloja este repositorio.

## 💜 Apoya el proyecto

Gratis para siempre: sin pagos, sin cuentas, sin velocidad de pago. La donación más valiosa es
**dejar el programa abierto compartiendo**. Para ayudar con servidores y discos, las direcciones
para donar se muestran en el programa detrás del enlace 💜 y en la sección de apoyo del sitio si su
operador las configuró.

## 📬 Contacto

Preguntas, prensa o reportes de seguridad: abre un reporte privado con el mantenedor de la forja que
aloja este repositorio, o usa la dirección de contacto configurada en `sitio/config.js`.

## 📜 Licencia

[AGPL-3.0-or-later](LICENSE): úsalo, estúdialo, cámbialo y compártelo, siempre que compartas tus
cambios con la misma licencia.

## 📚 Gracias

A **Anna's Archive**, **Library Genesis**, **Z-Library**, **Sci-Hub** y a todos los que comparten.
Su trabajo y los datos que hicieron públicos hacen posible The Unburned. No hablamos en su nombre.
