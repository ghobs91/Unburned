<p align="center"><img src="assets/banner.svg" alt="The Unburned: keep what you read, share what you keep" width="100%"></p>

<p align="center">
  <b>License:</b> AGPL-3.0-or-later · <b>Runs on:</b> Windows · Linux · macOS · Docker · <b>UI:</b> English · Español · Português
</p>

<p align="center">
  <a href="../../releases/latest"><b>⬇ Download</b></a> ·
  <a href="docs/DECENTRALIZED_CATALOG.md"><b>🗂️ Catalog</b></a> ·
  <a href="#-support-the-project"><b>💜 Support</b></a>
  <br><sub><b>English</b> · <a href="README.es.md">Español</a></sub>
</p>

---

**Search books like in a library, pick exactly the ones you want, and The Unburned downloads only
those files from the public book torrents.** Read them in the built-in reader and keep seeding
them so they never disappear. Every person who keeps and shares a book is one more copy that
survives: *what remains unburned.*

<p align="center"><img src="assets/screenshots/library.jpg" alt="My books" width="880"></p>

## ✨ What it does

<table>
<tr>
<td width="50%" valign="top">

### 🎯 Only what you choose
Mark books with **Want**, take *everything by this author*, or write **rules** (language, format,
series, publisher, year, size…). Only those files are fetched, never the whole torrent.

</td>
<td width="50%" valign="top">

### 🧩 Books inside giant packages
Some books only live inside multi-terabyte `.tar` packages. The **piece engine** asks the swarm only
for the pieces holding your book, checks its md5 and seeds them. One book from a 3 TB package ≈ 256 MB.

</td>
</tr>
<tr>
<td valign="top">

### 📖 A library on your computer
Shelf or list view with covers, filters, and a reader for EPUB, PDF, CBZ, FB2, TXT, HTML and images.
It even recognises files without extensions.

</td>
<td valign="top">

### 🌱 Keep books alive
**Adopt** suggests books from nearly dead torrents; **Donate space** hands each person a different
~1 GB block of the rarest torrents (or whole torrents when they fit), so many small disks cover
everything. **What I keep** lists every piece you hold for the library, with a link that opens the
torrent map on the website you configure, if you set one (you show up as “anonymous” unless you choose otherwise).

</td>
</tr>
<tr>
<td valign="top">

### 💬 A community, no accounts
Comment on any book and flag bad files (won't open, wrong book, wrong details, malware…).
Pick a nickname and get a token: **no email, no password.** Comments, reports and verifications are
signed Nostr events stored locally and shared through public relays, so the community works without a
central server. The forum/map links point to the website you configure, if you set one.

</td>
<td valign="top">

### 🔒 Yours, and private
Your lists and settings stay on your computer. No accounts, no tracking, no ads. Anonymous stats are off
until you turn them on in Settings. To show titles and covers, the app asks the catalog about your files by hash.
English, Español and Português; light and dark.

</td>
</tr>
</table>

## 🔄 How it works

```mermaid
flowchart LR
    A["🔎 Search<br>157M records"] --> B["✅ Choose<br>books or rules"]
    B --> C["🧮 Plan<br>which torrents, which files"]
    C --> D["⬇ Built-in engine<br>only those files"]
    C --> E["🧩 Piece engine<br>books inside packages"]
    D --> F["📖 Read<br>& keep seeding"]
    E --> F
```

The catalog is a signed, sharded snapshot distributed as a BitTorrent torrent and discoverable through
Nostr relays; the app verifies it, keeps it active and seeds it, then answers searches and plans
locally. Snapshots are split into self-contained SQLite + FTS5 shards by language/collection, so a
client can download and verify only the shards it subscribes to (for example `es`) instead of the
whole catalog. HTTP catalog mirrors remain as a fallback, and downloads use the built-in engine.

## 🖼️ A look inside

<table>
  <tr>
    <td><img src="assets/screenshots/search.jpg" alt="Search"></td>
    <td><img src="assets/screenshots/book.jpg" alt="Book page"></td>
  </tr>
  <tr><td align="center"><b>Search</b></td><td align="center"><b>Book page</b></td></tr>
  <tr>
    <td><img src="assets/screenshots/library.jpg" alt="My books"></td>
    <td><img src="assets/screenshots/download.jpg" alt="Downloading and seeding"></td>
  </tr>
  <tr><td align="center"><b>My books</b></td><td align="center"><b>Downloading &amp; seeding</b></td></tr>
</table>

## 🚀 Getting started

Nothing else to install: the app downloads and shares by itself.

| | How | |
|---|---|---|
| 🪟 **Windows** | Download `Unburned.exe` and double-click it. No Python needed. | [Download](../../releases/latest) |
| 🐍 **Without the .exe** (Windows, Linux, macOS) | Python 3.9 to 3.13, unzip, then `Unburned.bat` (Windows) or `./unburned.sh`. The first run installs `libtorrent` by itself. | [.tar.gz / .zip](../../releases/latest) |
| 🐳 **Docker · NAS** | `docker compose up -d --build` brings up The Unburned, password-protected. | [See below](#-docker) |

It opens in your browser at http://127.0.0.1:8765. Then:

1. **Search** and mark books with **Want**, or set **Rules**.
2. **Download** → *Calculate plan* → download.
3. Read and manage everything in **My books**.

On Windows, **Settings → Background** keeps it sharing without the window, and can open it when the
computer starts (off by default).

**Updates.** Update checks are off unless you point `UNBURNED_REPO` (for example
`https://forge.example/owner/repo`) at the repository hosting this project. When enabled and a new
version exists you get a notice; `Unburned.exe` can update itself by downloading the new release from
that repository, comparing its SHA-256 and reopening. Your books and settings stay. Turn the notice
off in **Settings**.

### 🐳 Docker

```sh
cp .env.example .env      # set your passwords and optional catalog/site settings
docker compose up -d --build   # The Unburned, password-protected
```

Open `http://YOUR-SERVER:8765`; it asks for the user and password from `.env`. The image is built
locally by default and tagged `theunburned:local`; set `UNBURNED_IMAGE` to use an image you publish
to your own registry.

**External drives.** The host folder where your system mounts drives is shared as `/drives` inside
the container (macOS `/Volumes` by default; on Linux set `UNBURNED_HOST_DRIVES` to e.g. `/media` or
`/run/media/your-user`). Open **Settings → Downloads** to see connected drives and click **Use this
drive** to save downloads to `Unburned` on that drive.

### 🌐 Website (optional)

`sitio/` is a static website you can host yourself. Edit `sitio/config.js` to set your catalog API,
source repository URL, contact address and optional Turnstile site key; empty values hide those
links. The app and website make no requests to any fixed project domain.

## 🔏 Built in public: check your download

Every file attached to the **Releases** of the repository hosting this project is built by this
repository's [public workflow](.forgejo/workflows/build.yml) from the tagged source, never on
someone's computer. Each release lists the SHA-256 of its files and links to its build log. On Windows:

```bat
certutil -hashfile Unburned.exe SHA256
```

The app needs no admin rights, installs no services, and only talks to the catalog server and mirrors you
configure, the built-in public Nostr relays or the relays you configure (relay operators can see your IP, as with any public relay), the community relay network, the
catalog torrent swarm, the repository you configure for update checks, the torrent network, and third-party
providers you explicitly opt into (your Turnstile provider, if configured). You remove it by deleting its folder.

**Does your antivirus complain?** The .exe is Python packed with PyInstaller and it isn't signed, and some
antivirus flag that kind of file. Check its SHA-256, or run it from source: it is the same program.

## 🗂️ The catalog

Catalog snapshots are signed with a publisher's secp256k1 key and distributed as BitTorrent
torrents; HTTP mirrors of the same bundle are optional web seeds. Clients can discover the latest
announcement through Nostr relays (kind 30078, NIP-78) from an ordered list of trusted publisher
npubs, verify the manifest signature, sequence chain and every selected file hash, then seed the
active and previous snapshots. **Settings → Catalog** lets you choose Nostr + torrent or HTTP only,
select catalog shards/languages (empty downloads all), discover public publisher announcements (they stay untrusted until you press **Trust**), manage trusted publishers and relays (built-in live
public relays are the default; edit the list or choose HTTP only), and see the active snapshot and whether it is seeding. No publisher is preconfigured: set your own catalog server
(**Settings → Catalog server**) or configure trusted publishers and relays (**Settings → Catalog**);
with none of those set, there is no catalog to search until you configure one. The existing HTTP
mirror list (**Settings → Catalog server**) is still used as a fallback and whenever no publisher is
trusted. Publishing a snapshot and running a mirror are described in
[docs/DECENTRALIZED_CATALOG.md](docs/DECENTRALIZED_CATALOG.md).

**Known limits:** the catalog comes from the last public metadata dump (2026-02-08), so later files
appear without a record; positions for the 33 scihub packages from 2026 are still missing; the piece
engine seeds while The Unburned is open.

> **Independent project.** The Unburned is not part of Anna's Archive, Library Genesis, Z-Library,
> Sci-Hub or any other library, and does not speak for them. It hosts no books: it only uses the
> metadata and torrent lists those libraries made public. Everyone downloads and shares over
> BitTorrent at their own responsibility. When seeding, your IP is visible to the swarm, as with
> any torrent.

## 🤝 Contributing

Translations, testing, code and docs are all welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md), or open an
issue in the forge hosting this repository.

## 💜 Support the project

Free forever: no paywalls, no accounts, no paid speed. The most valuable donation is **keeping the
app open and seeding**. To help pay for servers and disks, the donation addresses are shown in the
app behind the 💜 link, and on the site's Support section if its operator configured them.

## 📬 Contact

Questions, press or security reports: open a private report with the maintainer of the forge hosting
this repository, or use the contact address configured in `sitio/config.js`.

## 📜 License

[AGPL-3.0-or-later](LICENSE): use, study, change and share it, as long as you share your changes
under the same license.

## 📚 Thanks

To **Anna's Archive**, **Library Genesis**, **Z-Library**, **Sci-Hub** and everyone who seeds.
Their work and the data they made public make The Unburned possible. We don't speak for them.
