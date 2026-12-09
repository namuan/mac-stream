#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
APP="$ROOT/MacStream.app"
CONTENTS="$APP/Contents"
RESOURCES="$CONTENTS/Resources"

if [ "$(uname -s)" != "Darwin" ]; then
    printf '%s\n' "MacStream menu bar app can only be built on macOS." >&2
    exit 1
fi

if ! command -v xcrun >/dev/null 2>&1; then
    printf '%s\n' "Install the Xcode Command Line Tools before building MacStream.app." >&2
    exit 1
fi

mkdir -p "$CONTENTS/MacOS" "$RESOURCES"
cp "$ROOT/MacStream-Info.plist" "$CONTENTS/Info.plist"
sips --cropToHeightWidth 246 246 --cropOffset 53 66 "$ROOT/assets/logo.png" --out "$RESOURCES/logo.png" >/dev/null
xcrun swiftc -O "$ROOT/MacStreamMenuBar.swift" -o "$CONTENTS/MacOS/MacStream" -framework AppKit
chmod +x "$CONTENTS/MacOS/MacStream"
printf 'Built %s\n' "$APP"
