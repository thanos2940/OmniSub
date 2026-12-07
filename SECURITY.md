# Security

## Reporting a vulnerability

Please do not open a public issue for a security problem. Report it privately through GitHub instead:
**Security › Report a vulnerability** on this repository. Say what an attacker can do, and how to reproduce it.
You will get an answer within a week, and a fix in a release as soon as one is ready.

## Supported versions

Only the latest release gets fixes. Update with `docker compose pull && docker compose up -d`, or from
System › Updates in the app.

## How Omnisub protects itself

- A login is always required, and the first visit to a new install creates it. Settings › Security can let
  devices on your own network in without it; requests through a reverse proxy or from the internet always
  need it.
- Scripts and other tools authenticate with the API key from Settings › Security (`X-Api-Key`). Sonarr and
  Radarr webhooks carry their own token.
- The API refuses requests that other websites make through your browser.
- Expose Omnisub to the internet only through HTTPS (Caddy, Traefik, nginx).
- Keys, tokens and webhook URLs are stored in `config.json` in the data folder (on Linux and in Docker readable
  only by the account Omnisub runs as). The web app shows only whether one is set, never the value.
- Subtitles come from the internet and go into translation requests as text to translate. Every agent CLI
  request runs in an empty folder of its own and asks the model not to use tools; Claude Code also runs with its
  tools switched off. Run Omnisub as an ordinary account (the Docker image does: `PUID`/`PGID`), never as root or
  an administrator.
- Uploaded subtitle files and backups are checked before use: size limits, no paths outside the data folder, and
  a backup's checksums.

