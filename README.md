# Omnisub

[![CI](https://github.com/thanos2940/OmniSub/actions/workflows/ci.yml/badge.svg)](https://github.com/thanos2940/OmniSub/actions/workflows/ci.yml)
[![Docker image](https://github.com/thanos2940/OmniSub/actions/workflows/docker.yml/badge.svg)](https://github.com/thanos2940/OmniSub/pkgs/container/omnisub)
[![Release](https://img.shields.io/github/v/release/thanos2940/OmniSub)](https://github.com/thanos2940/OmniSub/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Subtitles in your language for every show in your Plex, Jellyfin, or Emby library, translated with the care of a human translator.**

Omnisub is a self-hosted companion to Sonarr, Radarr, Plex, Jellyfin, Emby, and Bazarr. When an episode or a movie
arrives with English subtitles, it translates them with Google's Gemini models and writes the result next to the
video, where Plex, Jellyfin, and Emby pick it up automatically. Unlike a line-by-line machine translation, it works the
way a translator does: it knows the show, keeps a glossary of its names and terms, knows who the characters are (and
their gender, which many languages must show), remembers what happened in earlier episodes and reads each line with
the ones around it. Names, terms and forms of address stay the same from the first episode to the last.

It is tuned first for **Greek** and works for about 70 target languages, including regional variants such as
**Spanish (Latin America)**, **Portuguese (Brazil)**, **Chinese (Simplified)**, and **Chinese (Traditional)**.

![The library](docs/images/library.png)

## What it does

- **Follows your library.** Sonarr and Radarr sync and webhooks; an Autopilot translates new imports on its own,
  with priorities per show and an optional off-peak window. Plex is asked to rescan after every subtitle, and
  `<video>.<lang>.srt` / `.ass` naming works out of the box with **Jellyfin** and **Emby**.
- **Works alongside Bazarr.** Give Bazarr a configurable grace period (5 minutes by default) after an import to
  fetch an existing subtitle; if one lands on disk, Omnisub skips translation and spends zero tokens.
- **Finds the English source.** A subtitle file next to the video, or the English track inside the video
  (extracted with ffmpeg).
- **Translates in context.** Before a new show starts it builds a guide to the show and a glossary from what Sonarr
  and Radarr know about it and from its dialogue, and grows both as the show goes on. Each episode goes in
  scene-aware parts; lines that come back missing, still in English or misaligned are fixed in another round.
- **Respects regional variants & style rules.** Pick regional targets (`es-419`, `pt-BR`, `zh-Hans`, `zh-Hant`),
  set global or per-show formality (`auto`, `informal`, `formal`), and add custom translation/style instructions.
- **Keeps the format.** SRT and ASS/SSA end to end: ASS styles, positions, karaoke and signs survive; long lines are
  balanced and checked for reading speed.
- **Lets you check the work.** A side-by-side editor, a review queue for the lines the checks flagged, and
  editors for each show's glossary, guide and characters.
- **Two engines, either one first.** The Gemini API with your key, an agent CLI signed in on the server
  (Antigravity, Claude Code, Gemini CLI), or both: the second takes the lines the first refuses, steps in when the
  first is out of quota, or shares the queue.
- **Universes.** The series and movies of one franchise share one glossary, context guide and characters, so a
  name comes out the same in all of them. Omnisub suggests the terms your shows already have in common.
- **Translates what you watch first.** When someone presses play in Plex, Jellyfin or Emby (or Tautulli), the
  episode and the next ones jump to the front of the queue, so the quota goes where it matters.
- **Tells you what happened.** Discord, or any webhook of your own: JSON for Gotify, Home Assistant and n8n, plain
  text for ntfy.
- **Runs unattended.** Live progress and history on the Activity page, backups, update notices, and nothing in
  progress is ever cut off by a cancel or an update.

### What context changes (illustrative examples)

These show the kind of mistakes context prevents; they are not benchmark results.

| Language | English source (context) | Line-by-line MT | Omnisub (context + glossary + gender) |
| --- | --- | --- | --- |
| **Greek** | *"I was ready, Chief."* (female officer, show glossary: *Chief* = *Επικεφαλής*) | `Ήμουν έτοιμος, Αρχηγέ.` *(wrong masculine gender, inconsistent title)* | `Ήμουν έτοιμη, Επικεφαλής.` *(feminine agreement + consistent glossary term)* |
| **Spanish** | *"I'm exhausted."* (female lead speaking informally to a close friend) | `Estoy agotado.` *(defaults to masculine)* | `Estoy agotada.` *(matches character gender & informal register)* |
| **Japanese** | *"I'll handle this."* (female detective speaking casually to her partner) | `私がこれを処理します。` *(stiff, overly literal)* | `私に任せて。` *(natural casual feminine register)* |

| | |
| --- | --- |
| ![A show](docs/images/show.png) | ![The editor](docs/images/editor.png) |

## What you need

- Sonarr and/or Radarr, and optionally Plex, Jellyfin, or Emby (without a media server connection, subtitles still
  land next to your videos with standard `<video>.<lang>.ext` naming).
- A **Gemini API key** from [Google AI Studio](https://aistudio.google.com/apikey). The free tier is enough to try
  Omnisub and for a small library; a billed key has higher limits. Backlogs can go through the Batch API at about
  half the price (Settings › Translation).
- **English** subtitles to translate from: a subtitle file next to the video, or an English track inside it.
  Omnisub translates from English only.

## Install with Docker

Make a folder for Omnisub, put this `docker-compose.yml` in it and change the media lines to your folders:

```yaml
services:
  omnisub:
    image: ghcr.io/thanos2940/omnisub:latest
    container_name: omnisub
    restart: unless-stopped
    ports:
      - "2945:2945"
    environment:
      - PUID=1000          # the user and group that own your media (run `id` on Linux)
      - PGID=1000
      - TZ=Europe/Athens   # your time zone
    volumes:
      - ./config:/config
      - /srv/media/tv:/media/tv
      - /srv/media/movies:/media/movies
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

```bash
docker compose up -d
```

Open **http://localhost:2945** (or `http://<server-ip>:2945`). The image is for amd64 and arm64 (Raspberry Pi,
ARM NAS boxes). Everything Omnisub keeps (settings, databases, projects, translation memory, logs) is in
`./config`; the subtitles it writes go next to your videos and belong to `PUID`:`PGID`.

### On Windows (Docker Desktop)

The same file, with two changes: Windows paths for the media, and the settings kept in a Docker volume rather than
a Windows folder (Omnisub's databases are SQLite, which is not reliable on a folder shared from Windows).

```yaml
services:
  omnisub:
    image: ghcr.io/thanos2940/omnisub:latest
    container_name: omnisub
    restart: unless-stopped
    ports:
      - "2945:2945"
    environment:
      - TZ=Europe/Athens
    volumes:
      - omnisub-config:/config
      - D:/Media/TV:/media/tv
      - D:/Media/Movies:/media/movies

volumes:
  omnisub-config:
```

Sonarr, Radarr and Plex installed on the same PC are reachable from Omnisub as `http://host.docker.internal:8989`,
`:7878` and `:32400`. Because Sonarr reports Windows paths (`D:\Media\TV\...`) and Omnisub sees `/media/tv/...`,
add the path mappings below.

## First run

1. **Create your login.** Omnisub always asks for one; the first visit to a new install creates it. For safety, that
   first visit must come from the server itself or your local network (not through a reverse proxy or from the
   internet), so nobody else can claim a new install. On a VPS with no local network, start it once with
   `OMNISUB_ALLOW_REMOTE_SETUP=1`, create the login, then remove the variable.
2. **The setup wizard** asks for the language to translate into, your Gemini API key, and Sonarr/Radarr. Then you
   can try a path the way Sonarr reports it, and add a path mapping when Omnisub cannot reach it.
3. **Settings › Connections:**
   - **Plex:** its address and token, so it rescans after each subtitle.
   - **Path mappings,** when Sonarr/Radarr see the media under other paths than Omnisub does. *Try a path* tests a
     mapping before you save it.

     | Sonarr or Radarr see | Omnisub sees |
     | --- | --- |
     | `D:\Media\TV` | `/media/tv` |
     | `/tv` (Sonarr in its own container) | `/media/tv` |

     Simplest of all: mount the media at the same path in Omnisub as in Sonarr and Radarr, and no mapping is needed.
   - **Webhooks:** copy the two URLs into Sonarr and Radarr (Settings › Connect › Webhook) so imports reach
     Omnisub at once.
4. **Add your shows** from the Library (*Sync the library*), translate an episode to see the result, then turn on
   the Autopilot (Activity › Autopilot) for new imports.

## Updating

```bash
docker compose pull
docker compose up -d
```

System › Updates says when a new version is out. `:latest` follows releases; `:main` follows every change.
Your settings and translations stay in `/config`.

## Moving an existing install to Docker

1. In the old install: **System › Backup › Export full bundle**, then stop it (on Windows,
   `deploy\windows\uninstall.cmd` stops and removes the service; your files stay), so that the two never translate at
   once.
2. Start the container, create a login, close the wizard, and **System › Backup › Restore** the bundle. Your shows,
   translations, glossaries, settings and old login come back.
3. In **Settings › Connections**, point Sonarr, Radarr and Plex at `host.docker.internal` (or their LAN addresses)
   and add the path mappings from your old paths to the container's.
4. In **Settings › Translation**, choose the **Gemini API** and check the key: the image has no agent CLIs.
   SubtitleEdit is not in the image either; its fixes are skipped.

## Other ways to run it

- **Unraid** (Community Applications XML template): use [deploy/unraid/omnisub.xml](deploy/unraid/omnisub.xml)
  (`ghcr.io/thanos2940/omnisub:latest`, port `2945`, `/config`, `/media/tv`, `/media/movies`, `PUID`/`PGID`/`UMASK`/`TZ`).
- **Windows service** (starts at boot like Sonarr, updates itself, can use agent CLIs): double-click
  `deploy\windows\install.cmd`. See [deploy/windows/README.md](deploy/windows/README.md).
- **From source** (Python 3.11+, Node.js 20+): see [CONTRIBUTING.md](CONTRIBUTING.md).

Both the Windows service and source installs can also translate through an **agent CLI** signed in on the server
(Antigravity `agy`, Claude Code or the Gemini CLI), using your own subscription, instead of the API key or together
with it (Settings › Translation › Who translates: the second engine can take the lines the first refuses, step in
when it is out of quota, or share the queue). Check that your plan's terms allow this kind of automated use.

## Media servers, Bazarr, and style rules

- **Plex, Jellyfin, and Emby.** Omnisub writes sidecar subtitles next to your media using standard
  `<video>.<lang>[.flags].<ext>` naming, which Plex, Jellyfin, and Emby all discover automatically. Add your Plex
  address and token, or your Jellyfin/Emby address and API key, in **Settings › Connections** and Omnisub asks the
  server to rescan the folder after each subtitle, so it shows up at once.
- **Bazarr companion workflow.** You can run Omnisub alongside Bazarr so human-made subtitles always take priority.
  When an episode or movie arrives, Autopilot waits for the configured grace period (5 minutes by default) so Bazarr
  can download an existing subtitle first. If the target subtitle already exists on disk when Omnisub checks, it
  skips translation and spends zero tokens; otherwise, it translates the English source automatically.
- **Regional language variants & custom style rules.** Choose regional variants such as `Spanish (Latin America)`
  (`es-419`), `Portuguese (Brazil)` (`pt-BR`), `Chinese (Simplified)` (`zh-Hans`), or `Chinese (Traditional)`
  (`zh-Hant`) in **Settings › Translation**. You can also set a default or per-show formality preference (`auto`,
  `informal`, or `formal`) and add custom translation or style instructions in **Settings › Translation** and each
  show's settings modal.

## Privacy and cost

Omnisub sends the subtitle text, with the show's title, guide, glossary and character notes, to Google's Gemini
API (or to the agent CLI you chose). Videos and audio never leave your server. What you pay is Google's price for
the tokens of your key, and the free tier costs nothing within its daily limits. An episode goes in parts of about
200 lines: one request per part, another for the lines that need fixing, and one more per part for the review
pass when it is on.

**On Gemini's free tier, Google may use what you send (and its answers) to improve its products**, and people at
Google may read it; on a billed key it does not. See Google's
[Gemini API terms](https://ai.google.dev/gemini-api/terms). Subtitle dialogue is usually not personal, but
choose a billed key if that matters to you.

**What Omnisub connects to.** No telemetry and no accounts. Its outbound connections are only:
the Gemini API (or your agent CLI) for translations; `api.github.com` to check for a new version; Hugging Face
once, to download the small model the translation memory uses; and the services you configure yourself
(Sonarr, Radarr, Plex, Jellyfin, Emby, OpenSubtitles, Discord).

## Security

- A login is always required. Settings › Security can let devices on your own network in without it; requests
  through a reverse proxy or from the internet always need it.
- Tools and scripts use the API key from Settings › Security (`X-Api-Key` header); Sonarr/Radarr webhooks carry
  their own token. The API refuses requests that other websites make through your browser.
- The web app is served with a strict Content-Security-Policy and may not be framed by other sites; the live
  event feed authenticates with one-time tickets, so the API key never appears in a URL or a proxy log.
- Put Omnisub behind HTTPS (Caddy, Traefik, nginx) before you open it to the internet, and set the URL base and
  trusted proxies in Settings › General. In Docker Desktop or rootless Docker every visitor can look local: leave
  "Not for local addresses" off there.

Report vulnerabilities privately: see [SECURITY.md](SECURITY.md).

## Settings

Every setting, its default and what it does, plus every environment variable and the setup of the playback
webhooks: **[docs/settings.md](docs/settings.md)**. A few worth knowing:

- An empty `.omnisub-skip` file in a show's, season's or movie's folder keeps everything automatic away from it,
  like the `omnisub-skip` Sonarr/Radarr tag.
- **Settings › Subtitles › Language code in file names** picks `Show.S01E01.el.srt`, `.gre.srt` or `.ell.srt`.
- Shows whose original language is already your target language are skipped (Settings › Automation).
- **Universes:** select a few titles in the Library and choose *Universe…* to let them share one glossary, context
  guide and characters.
- **Fewer tokens:** see [Spending fewer tokens](docs/settings.md#spending-fewer-tokens).

How the code fits together: [docs/architecture.md](docs/architecture.md).

## Troubleshooting

- **The web page does not open.** `docker logs omnisub` shows the server's start; the first start takes up to a
  minute. Check that nothing else uses port 2945 (or map another one: `"3000:2945"`).
- **Episodes show "No video" or extraction fails.** Omnisub cannot open the path Sonarr reports: add a path mapping
  and use *Try a path*.
- **Translations do not start.** Activity shows what the queue waits for: an API key, the daily limit of the
  free tier, the off-peak window, or a pause.
- **Subtitles do not show up in Plex.** Check the Plex address and token in Settings › Connections and that Plex
  sees the same files.
- **Logs:** System › Logs, or `config/logs/omnisub.log`.

## Support

Omnisub is free and open source, built and maintained in spare time. If it saves you time or makes your library
better, you can support it with the **Sponsor** button at the top of this page, or by starring the repository.
Bug reports and ideas are welcome in [Issues](https://github.com/thanos2940/OmniSub/issues).

## Contributing

Issues and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) explains how to run it from source, the
tests and the layout of the code. Requesting subtitles from another app over the API:
[docs/on-demand-api.md](docs/on-demand-api.md).

## License

[MIT](LICENSE)
