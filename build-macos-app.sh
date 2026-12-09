#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
APP="$ROOT/MacStream.app"
CONTENTS="$APP/Contents"

if [ "$(uname -s)" != "Darwin" ]; then
    printf '%s\n' "MacStream menu bar app can only be built on macOS." >&2
    exit 1
fi

if ! command -v xcrun >/dev/null 2>&1; then
    printf '%s\n' "Install the Xcode Command Line Tools before building MacStream.app." >&2
    exit 1
fi

mkdir -p "$CONTENTS/MacOS"
cp "$ROOT/MacStream-Info.plist" "$CONTENTS/Info.plist"
xcrun swiftc -O "$ROOT/MacStreamMenuBar.swift" -o "$CONTENTS/MacOS/MacStream" -framework AppKit
chmod +x "$CONTENTS/MacOS/MacStream"
printf 'Built %s\n' "$APP"
