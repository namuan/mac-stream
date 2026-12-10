# MacStream

MacStream is a local web app for browsing and playing streams from an Xtream-compatible M3U playlist. The Python app serves a browser UI on loopback; it is not a public or LAN server.

## Requirements

- macOS or Linux
- [uv](https://docs.astral.sh/uv/)
- [FFmpeg](https://ffmpeg.org/) available on `PATH`
- A compatible playlist server and its URL, username, and password

Flask and Requests are declared in the script's inline uv metadata and are installed by uv when the app runs. The browser player uses a locally bundled copy of [mpegts.js](https://github.com/xqq/mpegts.js); see `web/assets/MPEGTS-LICENSE.txt` and `web/assets/mpegts.js.LICENSE.txt` for its licenses.

## Run

```sh
./macstream.py
```

On first launch, enter the server URL, username, and password in the app. MacStream saves them to `~/.macstream/config.json` and opens the UI at `http://127.0.0.1:38471/`.

The desktop layout has three panes: categories, browsing, and playback. Search filters channels and series. In On Demand mode, switch between the channel list and series grouped from explicit `SxxExx` playlist names; episodes are ordered by season and episode. Categories remain available as filters, and Live TV keeps its channel-focused view. The playlist does not provide structured metadata, so the series library derives title and year from names; external metadata lookup is not performed. Channels can be sorted by playlist order, name, category, favorites, or recently played. Recent plays are persisted with the local config. Select an item to play it; MPEG-TS streams use the bundled MSE player, while other formats use the browser's native video support. Playback sessions cancel stale requests on channel changes. Upstream connection limits are configurable from 1 to 4 in the Connection panel; keep the default of 1 unless your provider permits more. The app caches On Demand byte ranges locally up to 2 GiB, serving overlapping browser requests without opening another provider connection. Live TV includes Pause, rewind, and Go Live controls backed by one rolling local buffer shared with recording. Set its disk budget from 64 MB to 1 GB in playback settings; the default is 256 MB. Buffer data is owner-only and removed when the playback session ends. Use the recording controls in the player to record one live channel at a time; the finalized MP4 path is displayed when recording ends. Native On Demand files can be queued with the download arrow beside a title; the Downloads panel supports pause, resume, removal, progress, storage accounting, integrity checks, and local playback. Downloads are stored in `~/.macstream/downloads/` with owner-only permissions. Resume after interruption is used only when the provider supports byte ranges and a validator; otherwise the partial file is discarded and the item restarts from byte zero. Downloads wait without timing out for an available provider slot and yield to interactive playback. With a single-stream provider, a download waits until playback releases its connection; it does not open a competing stream. The download budget is configurable from 1–100 GB (default 20 GB), separate from the live rewind budget.

## macOS menu bar app

Build a local menu bar app from this checkout with:

```sh
sh build-macos-app.sh
open MacStream.app
```

The menu bar app starts the local server in the background on port `38471`, opens the browser UI when it is ready, and provides Open, Refresh Playlist, View Logs, and Quit actions. View Logs opens `logs/macstream.log` in the default text editor. The command-line server uses the same default port; override it with `--port` if needed. It requires the Xcode Command Line Tools to build, `uv` to run the Python server, and FFmpeg on `PATH` for MPEG-TS playback and recording. The app bundle uses this checkout, so keep the project directory in place while using it. The existing `./macstream.py` command-line launch remains available.

Useful options:

```sh
./macstream.py --refresh
./macstream.py --reset
./macstream.py --port 8766
./macstream.py -v
./macstream.py -vv
```

`--refresh` fetches a fresh playlist at startup. `--reset` removes saved connection details. `-v` and `-vv` enable info and debug logging. Logs are written to `logs/macstream.log` and rotate at 5 MB, keeping three backups; the directory is Git-ignored.

## Data and privacy

- The server binds to `127.0.0.1` only.
- Connection details, the provider connection limit, Live TV buffer budget, download storage limit, favorite channels, and recently played channel identities are stored in `~/.macstream/config.json` with restrictive file permissions. Connection details are stored as plaintext; protect access to your user account and machine.
- The playlist is cached at `cache/playlist.m3u` inside the project directory. Playlist URLs may contain provider credentials. On Demand range data is cached under `cache/vod/` and cleared when MacStream starts; both caches and M3U files are ignored by Git. Do not force-add or publish them.
- Stream URLs are kept on the Python side and relayed to the browser through the local server.
- Live TV rewind data is held in a bounded owner-only ring buffer under `~/.macstream/live-buffer/`; it is not a permanent recording. Recordings are saved in `~/.macstream/recordings/` with owner-only permissions. Download metadata and media are stored under `~/.macstream/downloads/`; provider URLs are not written to its manifest or returned to the browser. Each recording is encoded as H.264/AAC MP4 and may use significant CPU while recording.

## Playback notes

Playback support depends on the selected stream's container, codecs, and browser. MPEG-TS streams are relayed through FFmpeg, which converts audio to AAC and copies video without re-encoding it. Unsupported video codecs may still fail to play. MP4/M4V are generally supported by current browsers; MKV, AVI, and other formats may not, including when played from Downloads. Run MacStream with `-vv` to log periodic upstream/client transfer rates and gaps, plus browser download speed, buffered seconds, dropped frames, and waiting/stalled events for playback diagnosis.

## Development

The UI is plain HTML, CSS, and JavaScript under `web/`. The Python server and local API are in `macstream.py`; persistent download handling is in `downloads.py`, and shared playback and connection controls are in `playback.py`. The sample UI concepts are under `mockups/`.

Run the Python backend and download-manager tests with uv; they use local fixtures and do not contact a playlist provider. Run the browser-side playback tests with Node.js:

```sh
uv run --with requests --with flask python -m unittest discover -s tests -v
node --test tests/*.test.cjs
```
