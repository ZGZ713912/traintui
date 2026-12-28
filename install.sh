#!/bin/sh
# Build a self-contained Python zip application and atomically replace our launcher.
set -eu
cd "$(dirname "$0")"
prefix=${PREFIX:-"$HOME/.local"}
python=${PYTHON:-$(command -v python3)}
"$python" -c 'import curses, sys; assert sys.version_info >= (3, 10), "Python >= 3.10 required"'
mkdir -p "$prefix/bin"
stage=$(mktemp -d "$prefix/bin/.traintui.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/src/traintui"
cp traintui/*.py "$stage/src/traintui/"
printf '%s\n' 'from traintui.__main__ import main' 'raise SystemExit(main())' > "$stage/src/__main__.py"
"$python" -m zipapp "$stage/src" -p "$python -I" -o "$stage/traintui"
mv "$stage/traintui" "$prefix/bin/traintui"
printf 'Installed %s/bin/traintui\n' "$prefix"
