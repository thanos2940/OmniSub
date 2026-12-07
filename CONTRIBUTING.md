# Contributing to Omnisub

Thanks for helping. Bug reports with logs, fixes and small improvements are all welcome. For a bigger change,
open an issue first so we can agree on the approach before you spend time on it.

## Run it from source

Python 3.11+ and Node.js 20+.

```bash
python -m venv .venv
source .venv/bin/activate                         # Windows: .venv\Scripts\activate
pip install -r backend/requirements.lock.txt -r backend/requirements-dev.txt   # tested versions + test tools
cd backend && python run_server.py --port 2945    # http://localhost:2945 (API, and the UI once it is built)
```

```bash
cd frontend && npm ci && npm run dev              # http://localhost:5173, talks to the backend on :2945
```

Without `OMNISUB_DATA_DIR` (or `--data-dir`) the server keeps its settings, databases and projects in `backend/`.
Point it at a scratch folder when you try things out, so your real library is never touched.

## Tests

```bash
cd backend && python -m pytest -q                 # ~2,300 offline tests
cd frontend && npm run lint && npm test && npm run build
```

The tests never call a model, a real agent CLI or Plex: the Gemini client is faked, and
`backend/tests/fake_agent_cli.py` stands in for `agy`/`claude` (point `OMNISUB_ANTIGRAVITY_CMD`,
`OMNISUB_CLAUDE_CMD` and `OMNISUB_GEMINI_CMD` at it when you run the app by hand). Tests that need Windows path
semantics are marked `windows_only`; tests that need file permissions to hold are skipped when run as root.
CI runs both suites, and builds the Docker image when a change touches it.

## How the code is laid out

A fuller tour, with how work flows through the queue and the two engines: [docs/architecture.md](docs/architecture.md).

| Where | What |
| --- | --- |
| `backend/main.py`, `run_server.py` | the FastAPI app, its startup, and the production entry point |
| `backend/routers/` | the HTTP API, one module per area (projects, episodes, queue, settings, system, ...) |
| `backend/services/` | the work: the translation queue and its runners, the Autopilot, Sonarr/Radarr sync, updates, backups |
| `backend/services/translation/`, `adk_agents/` | the Gemini API translation pipeline (context, glossary, review) |
| `backend/services/runner/`, `agent_*.py` | the agent-CLI engine (agy, Claude Code, Gemini CLI) |
| `backend/integrations/` | Sonarr/Radarr clients, path mappings, embedded subtitle tracks (ffmpeg) |
| `backend/utils/` | storage, subtitle formats (SRT/ASS), quality checks, settings migrations |
| `frontend/src/components/ui/index.jsx` | the shared UI kit: page header, cards, buttons, tabs, dialogs, menus, notices |
| `frontend/src/components/` | pages and panels: Library, show page, editor, Activity, Review, Settings, System |
| `docker/`, `Dockerfile`, `deploy/windows/` | the Docker image and the Windows service installer |

Routes of the web app: `/` Library · `/activity` · `/review` · `/settings?section=…` · `/system?tab=…` ·
`/project/:name` · `/project/:name/episode/:ep`.

## Conventions

- **Plain words in the UI.** Say what happens ("Translate the missing lines"), not how it is built. Dialogs,
  menus, notices and buttons come from the UI kit, so they look and behave the same everywhere (keyboard, dark
  mode, focus).
- **Never cut off work in progress.** Cancelling, updating and restarting wait for, or cleanly stop, what runs.
- **Settings change through migrations** (`backend/utils/config_migrations.py`), never by hand at startup.
- English is the only source language, and the UI is in English.

## Releases

1. Raise `__version__` in `backend/version.py` and add the release to `CHANGELOG.md` (a `## X.Y.Z` section:
   it becomes the release notes).
2. Push to `main`. The Release workflow sees a version that has no tag yet, tags the commit `vX.Y.Z`, publishes
   the GitHub release with the built web interface, and the Docker images `ghcr.io/thanos2940/omnisub:X.Y.Z`
   and `:latest` (amd64 and arm64). Pushing a tag `vX.Y.Z` by hand does the same; a tag that does not match
   `version.py` is refused.

Every push to `main` also publishes `ghcr.io/thanos2940/omnisub:main`.
