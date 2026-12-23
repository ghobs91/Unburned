<p align="center"><img src="assets/banner.svg" alt="The Unburned: keep what you read, share what you keep" width="100%"></p>

<p align="center">
  <a href="https://git.theunburned.org/theunburned/unburned/releases/latest"><img alt="Latest version" src="https://img.shields.io/gitea/v/release/theunburned/unburned?gitea_url=https%3A%2F%2Fgit.theunburned.org&label=version&color=f59e0b"></a>
  <a href="LICENSE"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-3b82f6"></a>
  <img alt="Windows · Linux · macOS · Docker" src="https://img.shields.io/badge/runs%20on-Windows%20·%20Linux%20·%20macOS%20·%20Docker-555">
  <img alt="English · Español · Português" src="https://img.shields.io/badge/UI-EN%20·%20ES%20·%20PT-10b981">
</p>

<p align="center">
  <a href="https://git.theunburned.org/theunburned/unburned/releases/latest"><b>⬇ Download</b></a> ·
  <a href="https://theunburned.org"><b>🌐 Website</b></a> ·
  <a href="https://theunburned.org/community/"><b>💬 Community</b></a> ·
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
[torrent map](https://theunburned.org/map/) right on it (you show up as “anonymous” unless you choose otherwise).

</td>
</tr>
<tr>
<td valign="top">

### 💬 A community, no accounts
Comment on any book and flag bad files (won't open, wrong book, wrong details, malware…).
Pick a nickname and get a token: **no email, no password.** Forum at
[theunburned.org/community](https://theunburned.org/community/).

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
    C --> D["⬇ Built-in engine or qBittorrent<br>only those files"]
    C --> E["🧩 Piece engine<br>books inside packages"]
    D --> F["📖 Read<br>& keep seeding"]
    E --> F
```

The catalog is a signed, sharded snapshot distributed as a BitTorrent torrent and discoverable through
Nostr relays; the app verifies it, keeps it active and seeds it, then answers searches and plans
locally. Snapshots are split into self-contained SQLite + FTS5 shards by language/collection, so a
client can download and verify only the shards it subscribes to (for example `es`) instead of the
whole catalog. HTTP catalog mirrors remain as a fallback, and downloads still use the built-in engine or
your own qBittorrent if you prefer.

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

Nothing else to install: the app downloads and shares by itself. Already use
**[qBittorrent](https://www.qbittorrent.org/) 4.5+**? Turn on its Web UI (Tools → Options → **Web UI**) and the app
will use it instead; you choose in **Settings**.

| | How | |
|---|---|---|
| 🪟 **Windows** | Download `Unburned.exe` and double-click it. No Python needed. | [Download](https://git.theunburned.org/theunburned/unburned/releases/latest) |
| 🐍 **Without the .exe** (Windows, Linux, macOS) | Python 3.9 to 3.13, unzip, then `Unburned.bat` (Windows) or `./unburned.sh`. The first run installs `libtorrent` by itself. | [.tar.gz / .zip](https://git.theunburned.org/theunburned/unburned/releases/latest) |
| 🐳 **Docker · NAS** | `docker compose up -d` brings up The Unburned **and** qBittorrent, password-protected. | [See below](#-docker) |

It opens in your browser at http://127.0.0.1:8765. Then:

1. **Search** and mark books with **Want**, or set **Rules**.
2. **Download** → *Calculate plan* → download.
3. Read and manage everything in **My books**.

On Windows, **Settings → Background** keeps it sharing without the window, and can open it when the
computer starts (off by default).

**Updates.** When there is a new version you get a notice. `Unburned.exe` can update itself: it downloads the new
one from Releases, compares its SHA-256 and reopens. Your books and settings stay. Turn the notice off in **Settings**.

### 🐳 Docker

```sh
cp .env.example .env      # set your passwords
docker compose up -d      # The Unburned + qBittorrent, already wired together
```

Open `http://YOUR-SERVER:8765`; it asks for the user and password from `.env`. The image is built in
public: `docker pull git.theunburned.org/theunburned/unburned:latest`.

## 🔏 Built in public: check your download

Every file in [Releases](https://git.theunburned.org/theunburned/unburned/releases) is built by this repository's
[public workflow](.forgejo/workflows/build.yml) from the tagged source, never on someone's computer.
Each release lists the SHA-256 of its files and links to its build log. On Windows:

```bat
certutil -hashfile Unburned.exe SHA256
```

The app needs no admin rights, installs no services, and only talks to the catalog server and mirrors you
configure, the Nostr relays you configure (relay operators can see your IP, as with any public relay), the
catalog torrent swarm, this repository (to see if there is a new version), the torrent network and your
qBittorrent if you use it. You remove it by deleting its folder.

**Does your antivirus complain?** The .exe is Python packed with PyInstaller and it isn't signed, and some
antivirus flag that kind of file. Check its SHA-256, or run it from source: it is the same program.

## 🗂️ The catalog

Catalog snapshots are signed with a publisher's secp256k1 key and distributed as BitTorrent
torrents; HTTP mirrors of the same bundle are optional web seeds. Clients can discover the latest
announcement through Nostr relays (kind 30078, NIP-78) from an ordered list of trusted publisher
npubs, verify the manifest signature, sequence chain and every selected file hash, then seed the
active and previous snapshots. **Settings → Catalog** lets you choose Nostr + torrent or HTTP only,
select catalog shards/languages (empty downloads all), manage trusted publishers and relays, and see
the active snapshot and whether it is seeding. The existing HTTP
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

Translations, testing, code and docs are all welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md), ask in
the [community](https://theunburned.org/community/) or open an issue.

## 💜 Support the project

Free forever: no paywalls, no accounts, no paid speed. The most valuable donation is **keeping the
app open and seeding**. To help pay for servers and disks, the donation addresses are on
[theunburned.org](https://theunburned.org/#support) and behind the 💜 link in the app.

## 📬 Contact

Questions, press or security reports: **theunburned@qrypty.com**

## 📜 License

[AGPL-3.0-or-later](LICENSE): use, study, change and share it, as long as you share your changes
under the same license.

## 📚 Thanks

To **Anna's Archive**, **Library Genesis**, **Z-Library**, **Sci-Hub** and everyone who seeds.
Their work and the data they made public make The Unburned possible. We don't speak for them.
