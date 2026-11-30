# Changelog

## 1.0.0 — 2026-11-30

The first public release.

**Install and update**
- A ready-made Docker image, `ghcr.io/thanos2940/omnisub` (amd64 and arm64), with a `docker-compose.yml` that
  works on Linux, NAS boxes and Docker Desktop for Windows. Files it writes belong to your `PUID`/`PGID`.
- One port everywhere: **2945** (Docker, the Windows service, running from source).
- System › Updates knows how Omnisub was installed. In Docker it says when a newer image is out and how to pull
  it; a Windows service or a git checkout installs updates itself, waiting for the work in progress first.
- Releases are tagged `vX.Y.Z`; the version is shown in System › Status and System › Updates.

**Translation**
- Translates English subtitles (SRT and ASS) into about 70 languages with a Gemini API key, or with an agent
  CLI (Antigravity, Claude Code, Gemini CLI) signed in on the server.
- A context guide, glossary, character profiles, episode summaries and translation memory per show keep names,
  terms and forms of address the same across a series.
- Checks every episode for missing lines, lines left in English, letters of the wrong alphabet and reading speed.

**Library**
- Sonarr and Radarr sync and webhooks, an Autopilot for new imports, priorities per show, an off-peak window,
  Plex rescans after each export, on-demand requests over an API.
- Subtitles inside videos are found and extracted with ffmpeg when there is no subtitle file.
- A side-by-side editor, a review queue for flagged lines, backups and restore.

**Interface**
- Every dialog, menu and notification works from the keyboard and in dark mode; the font ships with the app.
