# Omnisub on a Windows server

Omnisub runs like Sonarr or Radarr: it starts at boot, nobody has to be logged in, it comes back after a
crash, and it updates itself (or with one click). Everything below is run from the repo folder.

## Install (one click)

Double-click **`deploy\windows\install.cmd`**.

It asks for administrator rights, then for the port (default **2945**), then registers the boot task, opens
the Windows Firewall for that port on Private networks and stops the machine from sleeping on AC power. The
PowerShell step asks for the Windows password of your account: Task Scheduler needs it to run the task when
nobody is logged on (it is handed to Task Scheduler only, never written to a file; leave it empty if the
account has no password and the task is registered with S4U logon instead).

Prerequisites it checks: Python 3.11+, Node.js (only to build the UI), ffmpeg/ffprobe on the **system** PATH,
and the `agy` / `claude` CLIs, which must be signed in **as the account the task runs as**.

Then open `http://localhost:2945` (give it about 20 seconds on the first start).

Without the clicks, from an elevated PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1 -Mode Service -Port 2945 -OpenFirewall -KeepAwake
powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1 -WhatIf     # dry run
```

Options: `-Port`, `-DataDir D:\OmnisubData`, `-TaskName Omnisub`, `-User DOMAIN\name`, `-SkipBuild`,
`-OpenFirewall`, `-KeepAwake`, `-Mode Service|Tray|Headless`.

### Service or Tray?

| Mode | Starts | What runs | Use it for |
| --- | --- | --- | --- |
| **Service** (default for `install.cmd`) | at boot, nobody logged on | `tray_app.py --headless`, a supervisor that runs the server | the always-on server |
| **Tray** | at logon | `tray_app.py` with a tray icon (open UI, pause/resume runner, restart, logs) | a desktop PC |
| **Headless** | at logon | `run_server.py` directly, no supervisor | debugging |

The supervisor (Service and Tray) starts the server again **at once** after an update or *Restart* (exit code
42) and after a crash with a growing wait of 5 s, 15 s, then 60 s; the wait starts over after the server has
stayed up for a minute. Each respawn, with the exit code, is in `logs\tray_app.log`.

## Update

* **In the app:** System › Updates › *Check now* › *Install and restart*. The channel *Automatic* follows GitHub
  releases (and `origin/main` before the first release); *main branch* follows every pushed commit, with the
  commit subjects as the release notes. *Install updates when idle* does the same on a timer. An update never
  cuts off a translation: while one runs, no new work starts and the update goes in once it is finished. The
  updater refuses when the checkout has uncommitted changes or commits that are not on GitHub. It reinstalls the
  locked Python packages when `backend\requirements*` changed, puts in the new web interface (the release's
  `static.zip`, or a build with `npm`; the old one stays until the new one is ready) and restarts the server.
* **From the server:** double-click **`deploy\windows\update.cmd`**: stops the task, `git pull --ff-only`,
  `pip install -r backend\requirements.lock.txt`, rebuilds the UI if needed, starts the task. Your data is not
  touched.

## Uninstall

Double-click **`deploy\windows\uninstall.cmd`**. It removes the scheduled task and stops the server; your data
(config, databases, projects, logs), `.venv` and the UI build stay.

## Status and logs

```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows\status.ps1     # task state, server process, /api/health, autopilot
```

In the app (and through the API, behind the login when it is on): `GET /api/system/status` (version and commit,
uptime, port, URL base, data folder, supervisor, Python, ffmpeg, agent CLIs, runner state, free disk space)
and `GET /api/system/logs?name=omnisub&lines=500` (names: `omnisub`, `agent_runner`, `tray_app`,
`service_console`; `/api/system/logs/list` shows which exist).

Log files live in `<data folder>\logs` (`backend\logs` unless you used `-DataDir`):

| File | Written by |
| --- | --- |
| `omnisub.log` | the server (rotating, 10 MB x 5) |
| `agent_runner.log` | the agent runner |
| `tray_app.log` | the supervisor: starts, exits, respawns |
| `service_console.log` | console output of the boot task (tracebacks before logging starts) |

## Behind Caddy (reverse proxy)

Omnisub speaks plain HTTP on its port; let Caddy add HTTPS. Omnisub always asks for its own login; use a strong
password (Settings › Security) before you expose it to the internet.

**Own (sub)domain** - nothing to configure in Omnisub:

```caddyfile
omnisub.example.com {
    reverse_proxy localhost:2945
}
```

**Under a path** - set *Settings › General › Network › URL base* to `/omnisub` (setting `url_base`) and
restart Omnisub. Both forms work, with the prefix stripped or kept:

```caddyfile
example.com {
    handle_path /omnisub/* {      # strips /omnisub before proxying
        reverse_proxy localhost:2945
    }
}
```

```caddyfile
example.com {
    handle /omnisub/* {           # keeps /omnisub; Omnisub strips it itself
        reverse_proxy localhost:2945
    }
}
```

Omnisub serves `index.html` with `<base href="/omnisub/">`, so the UI, the API and the live-update WebSocket
all live under the path; requests without the prefix keep working (direct access by `IP:2945`).

`X-Forwarded-For` / `X-Forwarded-Proto` from Caddy are trusted when Caddy runs on the same machine
(setting `trusted_proxies`, default `127.0.0.1`; use the proxy's address when it is on another host).
Sonarr/Radarr webhooks then use `https://example.com/omnisub/api/webhook/...`.

## Files in this folder

`install.cmd` / `update.cmd` / `uninstall.cmd` (the clicks, self-elevating), `install.ps1` / `update.ps1` /
`uninstall.ps1` (what they run), `status.ps1`, `start_tray.vbs` (windowless tray launcher).
