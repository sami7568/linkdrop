# Linkdrop

Paste a link. Save the video, or download the file itself.

Linkdrop reads a YouTube, TikTok, X, or direct file link and saves it on your Mac. Files land in `~/Downloads/Linkdrop`.

Only save videos and files you have the right to keep.

## Run it

On a Mac, double-click `start.command`. It creates a virtualenv, installs the dependencies, and opens the app at `http://127.0.0.1:8787`.

Or from the project folder:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py
```

Highest quality needs `ffmpeg`. On a Mac, `imageio-ffmpeg` covers that. Single-file videos still save without it.

## What you can paste

- A video page, such as YouTube, TikTok, or X
- A direct link to a file

Playlists, live streams, private videos, and protected files are skipped.

## Live site

The Docker setup serves the same app on a server. Each browser only sees the videos it saved.

```bash
docker compose up -d --build
```

Useful environment variables:

| Variable | Purpose |
| --- | --- |
| `LINKDROP_DIR` | Folder where files are saved. Defaults to `~/Downloads/Linkdrop`. |
| `LINKDROP_HOST` | Bind address. Defaults to `127.0.0.1`. |
| `LINKDROP_PORT` | Port. Defaults to the first free port from `8787`. |
| `LINKDROP_HOME` | Mac app address. When set, lookups and saves run on that Mac. |
| `LINKDROP_PROXY` | HTTP proxy for sites that block the server. |
| `LINKDROP_NO_BROWSER` | Set to `1` to skip opening a browser window. |
