# Helping The Unburned

Thank you for wanting to help! There's work for every kind of person. *(En español: [CONTRIBUIR.md](CONTRIBUIR.md).)*

## Without coding

- **Seed.** Keep The Unburned open: every book you hold is one more copy in the world.
- **Donate space** (Download tab): fill a few GB with whole torrents that have the fewest seeders.
- **Adopt** the suggestions of nearly dead torrents, and join the guardians board if the site you configure has one.
- **Flag bad files.** On any book page, report files that won't open, aren't the book they claim, or have wrong details.
- **Test and tell us:** if something breaks, open an issue with what you did, what you expected and what happened.
  Paste the log, but **remove personal paths and user names first**.
- **Explain:** guides, videos and answers in the community section of the site you configure, if it has one.

## Translating

All the interface text lives in the `TXT` dictionary inside `ui.html`.

1. Copy the `es: { … }` block (and the `Object.assign(TXT.es, …)` and `TXT.es[...]` lines after it) under your
   language code, for example `fr`.
2. Translate only the values, never the keys or the `{variables}`.
3. Add the language to `LOCALES` and to the `#idioma` selector.
4. Open The Unburned, pick your language and check nothing overflows.

The website (`sitio/`) and the forum (`sitio/community/`) have their own small dictionaries at the bottom of each page.

## Coding

- The app is **Python with only the standard library** (plus `libtorrent` for the piece engine) and **a single page**
  (`ui.html`, JavaScript with no dependencies and no build step). Let's keep it that easy to install.
- Files:
  - `unburned.py`: the local app (web server on 127.0.0.1, lists, reader, piece engine, community).
  - `unburned_nucleo.py`: applying plans, rules, inventory.
  - `motor_piezas.py`: fetching single books from inside .tar/.zip packages, piece by piece.
  - `ui.html`: the whole interface.
  - `.forgejo/workflows/build.yml`: the public build of the Windows exe, the command-line package and the Docker image.
- Before sending changes: `python -m pyflakes *.py` with no errors, the JS in `ui.html` passes `node --check`, and you
  tried it with the built-in engine on a real download.
- No trackers, analytics or third-party services in the interface. Covers come from embedded book files first, then Open Library by ISBN, then the optional server cache; Turnstile is loaded only when the operator explicitly configures a site key.
- Security: nothing inside a book may ever run code (the reader uses `sandbox` iframes and CSP). If you find a security
  bug, report it privately to the maintainer of the forge hosting this repository, not in a public issue.

## House rules

- The Unburned is **independent**: don't speak for Anna's Archive or any library, and don't use their logos.
- Respect first. Never share anyone's personal data.
- By contributing you agree that your work is published under the project's **AGPL-3.0** license.
