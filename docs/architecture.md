# How Omnisub works

A map of the code for contributors: what runs, where work flows, and where each piece lives. For running it from
source and the conventions, see [CONTRIBUTING.md](../CONTRIBUTING.md); for every setting,
[settings.md](settings.md).

## The big picture

```
 Sonarr / Radarr ──sync, webhooks──▶ Library (projects, episodes) ──▶ the queue (SQLite)
 Plex / Jellyfin / Emby ──playback──▶                                   │
 Autopilot, Translate buttons ─────▶                                   │
                                                                         ├─▶ agent CLI runner (agy, Claude Code, Gemini CLI)
                                                                         └─▶ Gemini API worker
                                                       translated lines ─┘
                        checks (alphabet, glossary, alignment) ─▶ export next to the video ─▶ media server rescan
```

One Python process (FastAPI on port 2945) serves the API and the built web app, and runs everything else in the
background: the queue worker (asyncio), the agent runner's lanes (threads), the Autopilot's loops and a maintenance
loop. Nothing runs on a schedule outside it. The web app is React (Vite, Tailwind) and talks only to the API.

## The queue

`utils/translation_queue.py` keeps every piece of work in `omnisub.db` (SQLite, WAL), one row per item:

- **kind:** `translation`, `extraction` (an English track pulled out of the video with ffmpeg, which may then
  queue its translation) or `export_retry` (writing a subtitle that failed, for example a share that was offline).
- **priority:** a person asking (Run now, Translate) comes before new imports, then the scheduled gap-fill, then
  the backlog. A show's tier (high, normal, low, ignored) shifts its items. `services/queue_service.py` is where
  everything enqueues.
- **status:** `pending` → `running` → `completed` / `failed` / `cancelled`; `postponed`, and `paused_daily_limit`
  while the Gemini API's daily quota is used up.
- **claims are atomic** (`BEGIN IMMEDIATE`), so two lanes or two engines never take the same item.

"Pause translations" (`queue_worker_paused`) stops both engines from taking new episodes; the ones in hand finish.
An update that waits for a gap holds new work the same way (`services/work_hold.py`).

## Two engines

`services/engine_policy.py` decides who takes what. `translation_engine` is the first engine; `second_engine` says
what the other does: `off`, `refused` (the lines the first refuses or leaves out), `standby` (also whole episodes
while the first cannot translate) or `both` (both take episodes). `options.engine` on a queue item is a hand-over:
`agent` for an item given to the runner (the Gemini API hit its daily limit), `model` for one given to the worker
(the runner gave up on it). `services/engine_switch.py` starts or stops the runner when the choice changes.

### The agent CLI runner

`services/agent_runner.py` with its parts in `services/runner/`:

- **claims.py:** picks the next item (`per_show` keeps several episodes of one show from running at once) and
  builds its workspace (`services/agent_tasks/`, `services/agent_workspace.py`): the episode's lines as numbered
  units, the plan, the brief.
- **episode.py / requests.py:** one request per chunk (`chunk_lines`, cut at scene changes) with everything inline:
  the show's shared part first (role, rules, guide, style rules, so the CLI's prompt cache reuses it), then the
  previous episodes, the characters, the glossary terms these lines use and the lines. Lines that come back
  missing, in English or misplaced go back in up to `fix_rounds` rounds. Lines a safety filter refuses are set
  aside and sent at the end to the Gemini API (second engine) or to another model family.
- **review.py:** the optional second pass (`review`: fix / flag / off).
- **models.py:** the model and its fallbacks, quota pauses (Antigravity's quota report is read before each
  episode), what a failed request means.
- A finished episode is submitted like any agent submission (`services/agent_tasks/submission.py`): validation,
  the alphabet guard, glossary merge, translation memory, summary, export.

`services/agy_llm.py` sends one-off requests through the same CLI (retranslate a line, build a guide or glossary,
summaries, term harvest), and the lines the Gemini API could not translate when the CLI is the second engine.
`services/agent_cli.py` builds each CLI's command line and reads its JSON event stream.

### The Gemini API worker

`services/background_worker.py` claims items and runs `services/worker/translation_item_worker.py` for each:
resolve the model (`utils/model_resolver.py`, with a fallback model and the daily-limit policy), make sure the show
has a guide and glossary (`services/project_bootstrap.py`), then `services/translation/atomic_runner.py`:

1. Lines found in translation memory are reused; the rest go in scenes (`max_lines_per_scene`), each request with
   the episode summaries, the characters in the scene, the glossary terms the scene uses and the previous scene.
2. Dropped lines are repaired in one batched request, then one by one with their context; what still fails goes to
   the agent CLI when it is the second engine.
3. Checks: glossary enforcement, the alphabet guard, validators with one batched repair, consistency within the
   episode, the optional reviewer.
4. Export (`services/translation/export_formatter.py`), summary, translation memory.

`adk_agents/` holds the model calls (`llm_factory.generate` is the one seam: rate limiter, usage and cost
telemetry, safety settings). `services/batch_translator.py` sends backlogs through the Batch API when that is on.

## A show's context

Stored in `projects/<show>/project.json` and used by both engines:

- **Context guide:** premise, setting, tone, how characters address each other.
- **Glossary:** names and terms with their rendering, type, gender and an optional sense ("only as …").
  `utils/glossary_judgment.py` matches terms in lines (whole words, plurals, possessives).
- **Characters:** gender and how they speak (`utils/character_profiles.py`).
- **Episode summaries:** what happened before (`utils/episode_summaries.py`).
- **Translation memory:** earlier lines of the show (`utils/translation_memory.py`, LanceDB with a small local
  embedding model).

**Universes** (`services/universe.py`): a show with `parent_project` set uses that project's glossary, guide and
characters too (`storage.load_resolved_project_metadata`); its own terms win. The universe page suggests the terms
two or more of its shows define on their own, and sharing one moves it into the universe.

## Where things are on disk

Everything lives in the data folder (`OMNISUB_DATA_DIR`; `/config` in Docker):

| Path | What |
| --- | --- |
| `config.json` | the settings (secrets included; owner-only) |
| `omnisub.db` | the queue, jobs, Autopilot state, usage |
| `projects/<show>/project.json` | the show: languages, glossary, guide, characters, settings |
| `projects/<show>/episodes/<ep>/` | `data.json` (every line with its translations), `metadata.json`, the original subtitle |
| `translation_memory/` | LanceDB tables |
| `agent_tasks/` | the runner's workspaces |
| `logs/` | `omnisub.log`, `agent_runner.log` |

Subtitles Omnisub writes go next to the videos, named `<video>.<lang>.<ext>` (`utils/subtitle_naming.py`).

## Outside connections

- **Sonarr / Radarr** (`integrations/`, `services/autopilot/`): library sync, webhooks, the Autopilot's grace
  period for Bazarr, path mappings (`integrations/path_resolver.py`).
- **Plex / Jellyfin / Emby:** rescans after each export (`services/plex_refresh.py`), playback webhooks that move
  what is being watched to the front (`services/playback.py`).
- **Notifications:** Discord and any webhook (`services/discord_notifier.py`, `services/notify_webhook.py`).
- **Updates:** GitHub releases (`services/update_service.py`); Docker installs are told to pull the new image.

## Security

`main.py` puts every API path behind the login's API key (`utils/auth.py`), refuses cross-site writes, and serves
the web app with a strict Content-Security-Policy (`utils/spa.py`). Webhooks carry their own token. See
[SECURITY.md](../SECURITY.md).

## Settings and migrations

`routers/schemas.py` (`SettingsRequest`) lists every setting the API accepts; `docs/settings.md` documents each
one (a test keeps the two in step). A change to how settings are stored is a migration in
`utils/config_migrations.py`: it runs once at startup and is recorded in `config.json`.

## Tests

`backend/tests/` (pytest, all offline: a fake Gemini client and `tests/fake_agent_cli.py` for the CLIs) and
`frontend/src/__tests__/` (Vitest, Testing Library). CI runs both on every push.
