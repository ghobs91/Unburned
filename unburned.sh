#!/bin/sh
# Opens The Unburned (Linux / macOS). On macOS you can rename it to unburned.command to open it with a double click.
# The first run puts its dependencies (libtorrent, coincurve, websockets, certifi) in a private folder (.venv)
# next to the app, so nothing is installed system-wide.
cd "$(dirname "$0")" || exit 1

has_deps() { "$1" -c "import libtorrent, coincurve, websockets, certifi" >/dev/null 2>&1; }
new_enough() { "$1" -c "import sys; sys.exit(sys.version_info < (3, 9))" >/dev/null 2>&1; }

if has_deps .venv/bin/python; then exec .venv/bin/python unburned.py "$@"; fi
if has_deps python3; then exec python3 unburned.py "$@"; fi

found=""
# libtorrent takes a while to support each new Python: if the default one doesn't work, try the others you have
for py in python3 python3.13 python3.12 python3.11 python3.10 python3.9; do
  command -v "$py" >/dev/null 2>&1 && new_enough "$py" || continue
  [ -n "$found" ] || { found="$py"; echo "Installing dependencies (first run only)..."; }
  rm -rf .venv
  if "$py" -m venv .venv >/dev/null 2>&1 \
     && .venv/bin/python -m pip install -q --disable-pip-version-check --only-binary=:all: libtorrent coincurve websockets certifi >/dev/null 2>&1 \
     && has_deps .venv/bin/python; then
    exec .venv/bin/python unburned.py "$@"
  fi
  rm -rf .venv
done

if [ -z "$found" ]; then
  echo "Python 3.9 or newer is needed. Install it (for example: sudo apt install python3) or get it from https://www.python.org/downloads/"
  exit 1
fi
echo
echo "Could not install libtorrent, coincurve, websockets and certifi with $("$found" --version 2>&1)."
echo "They are ready for Python 3.9 to 3.13. Install one of those and open this again, for example:"
echo "  Fedora / Nobara:  sudo dnf install python3.12"
echo "  Debian / Ubuntu:  sudo apt install python3-venv"
echo "  macOS:            brew install python@3.12"
echo "Opening without it: you can search, but downloading needs libtorrent or qBittorrent."
echo
exec "$found" unburned.py "$@"
