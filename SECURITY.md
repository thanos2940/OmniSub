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
