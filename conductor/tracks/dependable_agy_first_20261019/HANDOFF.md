# Handoff — track `dependable_agy_first_20261019` (2026-10-21)

Read this first, then `spec.md` (review findings + target design) and `plan.md` (task checklist) in this
folder. `CLAUDE.md` at the repo root is **git-ignored** (all `*.md` are ignored except force-added ones),
so a fresh clone does not have it — the architecture notes that matter for this track are summarised below.

## The owner's goal (verbatim intent)
Omnisub must run like Sonarr/Radarr/Bazarr: dependable, easily installed, updated, managed, reachable
through **Caddy**; connected to Sonarr/Radarr/Plex like Bazarr; translations efficient and clean.
Translation **always tries agy (Antigravity CLI) first**, the Gemini API only for lines agy's safety filter
refuses; every "Translate" button respects that. No subtitle file → probe the container, extract the
embedded track, translate. Context guide + glossary created when missing and enhanced as a show
progresses. UI and processes simplified, intentional, organised. The owner asked that code be written by
**Claude Sonnet 5.5 subagents (medium/high effort)** and reviewed by the orchestrator.

## Environment facts
- Owner: Windows 11. Repo on the PC: `P:\Tools\Omnisub - Google Seminar Capstone Project`. GitHub:
  `thanos2940/OmniSub` (old name `Omnisub---Google-Seminar-Capstone-Project` redirects).
- Live install: the **server** `Morpiceserver`, `C:\ServerTools\OmniSub`, port **2945**, Service mode
  (boot task running `tray_app.py --headless` after the next reinstall; before that it runs
  `run_server.py` directly). Media on the server's local drives `D: E: F: M: S:`.
- Python 3.11 venv at repo-root `.venv`; tests from `backend/`:
  `../.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider` (≈1820 tests, ~3.5 min, all passing at
  commit `2ef95e7`; frontend-only commits since). In a Linux cloud box use `python -m pytest` from
  `backend/` after `pip install -r backend/requirements.lock.txt` (Windows-only deps may need skipping;
  a few tests are Windows-specific).
- Frontend: `cd frontend && npm ci && npm run lint && npm run build` (lint now covers `.jsx`; 0 errors,
  19 harmless fast-refresh warnings).
- PowerShell 5.1 quirks matter for `deploy/windows/*.ps1`: native-command args lose embedded double
  quotes; a one-item `@(...)` unrolls. Parse-check every .ps1 you touch.
- Never run tests or a dev backend that can reach the real `agy` CLI or real media: `tests/conftest.py`
  stubs runner autostart + Plex. For a manual UI preview, use a scratch `OMNISUB_DATA_DIR` with blanked
  `arr_*` paths, `agent_runner_autostart: false`, and agy removed from PATH/LOCALAPPDATA.

## What is DONE (on `main`, local commits ahead of origin until pushed)
Backend (all reviewed + merged, tests green):
- **WS-A ops**: supervised Service mode (respawn on crash 5/15/60 s, at once on exit 42),
  `deploy/windows/install.cmd|update.cmd|uninstall.cmd` (+ `update.ps1`), updater channel
  `auto|main|releases` (follows `origin/main`, cached status, lock-file deps, UI rebuild, exit 42),
  `GET /api/system/status`, `/api/system/logs[/list]`, `url_base` for Caddy (`utils/url_base.py`,
  `utils/spa.py`), `trusted_proxies`, docs in `deploy/windows/README.md`.
- **WS-B engine**: `services/agy_llm.py` (agy first, API only on refusal); retranslate-line, context/
  glossary create+enhance, summaries, term harvest, ScriptGuard via agy in agent mode; runner show
  **bootstrap** before the first episode (`project_bootstrap.bootstrap_project`); **guide growth** every 6
  episodes; `translation_engine` default `agent`; pause semantics.
- **WS-C integrations**: Autopilot is the only automation (legacy `arr_auto_translate` removed), sync
  never mass-enqueues, Plex refresh after every export (`services/plex_refresh.py`) + `POST
  /integrations/plex/test`, "Translate missing" reaches never-imported episodes (`on_demand.translate_missing`).
- Orchestrator: config migrations (`utils/config_migrations.py`), library-wide translate-missing
  background job, job-id collision fix, test guard against real runner autostart, sync stores
  `arr_year/genres/overview`, `agent_runner.recover()` after errors, "translate missing lines" via runner,
  agent-path missing-source extraction, Sonnet 5.5 fallback, `/quota` prompt-spend fix, SPA routes.
Frontend (merged; **built and linted, NOT yet visually verified together**):
- Shared kit `frontend/src/components/ui/index.jsx`.
- **F1**: top bar (Library · Activity · Review · Settings · System, runner pill), Library at `/`,
  Activity (`/activity`: runner panel, Queue, History, Autopilot), System (`/system`: Status, Logs,
  Backup, Updates), redirects from old routes.
- **F2a**: project page (4 tabs, one Translate/Retranslate per episode, overflow menu, Build/Enhance
  with agy), episode view, `hooks/useTranslate.js`; fixed an editor crash (missing `useMemo` import —
  this crash is LIVE on the server until the update).
- **F2b**: Settings (`?section=translation|connections|subtitles|automation|security|general`, one
  sticky save bar), agy-first setup wizard, `PUT /api/agent/runner/config`.

## Verification and fixes (2026-10-21, branch `claude/tender-pascal-go38dg`)
Every page was walked at 1440 and 390 px, light and dark (Playwright), on a scratch `OMNISUB_DATA_DIR`
with `agent_runner_autostart: false`, no `claude` CLI on PATH, no Gemini key, and agy replaced by the test
suite's `tests/fake_agent_cli.py` (`OMNISUB_ANTIGRAVITY_CMD`). The Translate → queued → runner → translated
→ Delete-translation flow was driven in the browser. No console errors, failed API calls or horizontal
overflow remain. Changed:
- `GET /integrations/webhooks` (behind the API key when login is on) returns the webhook paths with the
  stored token; Settings › Connections shows the real URLs.
- `GET /api/queue?project=` filters items and extractions to one project (cap 1000); `useEpisodeQueue` uses it.
- One `ConfirmDialog` (kit, with the `checkbox` option); `project/ConfirmDialog.jsx` removed.
- EpisodeView fills the viewport under the TopBar (`100dvh - 3.5rem - 1px`); EditorView uses `h-full`
  (its `h-screen` hid the last ~180 px of cues below the window) and its header wraps on phones.
- `useAdaptivePolling`: the in-flight guard is per effect run. The shared ref let a cancelled run block the
  next one, so polling died after the first request under React StrictMode (dev) or any effect re-run.
- `useTranslate.ensureRunnerStarted` starts a runner that is not `running` (it only started `stopped`
  ones; a runner started without watch ends as `done` and was never restarted).
- Agent runner: the "queue empty, stop" decision is taken under `claim_lock` and counts claimed episodes
  (`held`); idle lanes stopped the runner while another lane was bootstrapping a just-claimed episode,
  leaving it `running` with nobody on it (regression test in `test_agent_runner.py`).
- Endpoints whose work goes to agy (glossary/context create & enhance, summary generation, retranslate-line)
  no longer demand a Gemini key in agent mode (`validate_llm_access`); subtitle upload needs none at all.
- System › Status finds agent CLIs the way the runner does (`agent_cli.engine_command`), not `which`.
- JobContext fallback link → `/activity`; `SettingsRequest` drops `api_rescue`/`rescue_model`.
Tests: 1809 pass, 5 skip on Linux; 20 fail identically on the base commit `1590ae8` (Windows paths/UNC/drive
letters, root ignoring read-only files, no sentence-transformers) and are environment-only.

### Engine choice and Gemini API models (2026-10-23)
- Settings › Translation opens with "Translate with: Antigravity (agy) | Gemini API" (`translation_engine`
  agent | model); the page shows only the chosen engine's settings. Saving a change runs
  `services/engine_switch.py`: to the API, the runner finishes its episodes in hand and stops (and stays
  off at boot) and episodes queued for it go to the worker (`TranslationQueue.release_agent_items`,
  `mode: full` → `force`); to agy, the runner autostarts (when "Start with Omnisub" is on).
- `utils/gemini_models.py` decides the thinking setting per model for all three Gemini paths
  (`cached_translator`, ADK agents, Batch API). `-latest` aliases now get the thinking budget (they did not,
  so every API translation thought at full length); a 400 about the thinking setting is retried once
  without it and remembered for that model.
- "Send a test line" (`POST /api/config/test-gemini-model`) translates one line with a chosen model through
  the real request path and shows which model answered (`model_version`, i.e. what an alias points to).

- Sampling follows Google's defaults: temperature / top-k / top-p are sent only when set in Settings
  (or a project); every hard-coded 0.1–0.3 is gone. Migration `2026-10-23-google-sampling-defaults` clears
  stored values equal to the old defaults (0.3 / 64 / 0.95) from the settings and every project and drops
  the unused `max_output_tokens`. New projects no longer copy sampling in; they inherit it.

### Still open
- Merge `claude/tender-pascal-go38dg` into `main` and push `main`; then the server steps below.
- ~~Command palette's light/dark toggle has no effect~~ (2026-10-30: `darkMode: 'class'`, see below).
- ~~GitHub push webhook accepts unsigned pushes when no secret is set~~ (2026-10-30: it now refuses every
  event without `github_webhook_secret`). Its settings card stays out; exempting it from the API key is only
  needed if it is ever re-added.
- `/api/system/status` `port` is null under plain uvicorn (set by `run_server.py`; fine on the server).

### Review 2026-10-30: cancellation, the runner's claims, cleanup (branch `claude/ecstatic-lovelace-efom9o`)
Found by reading the queue/runner/worker/autopilot paths end to end and driving the UI against the fake agy.
Every item has a regression test (`tests/test_cancel_and_cleanup.py` unless noted); full suite: same 20
environment-only failures on Linux as before, nothing new.
- **Cancel never reached the runner.** Cancel, Stop, Delete, "cancel all", "clear the queue", a job cancel,
  the pipeline cascade and the Autopilot (file deleted in Sonarr) only flipped the row; the lane kept
  translating, submitted, exported, and `update_status(completed)` brought the cancelled row back as
  completed (MorpiceHub then saw "completed" too). Now every path goes through
  `queue_service.cancel_item` (worker task, job flag, agent workspace, row); `cancel_agent_task` tells the
  runner (`AgentRunner.cancel_task`), which kills that lane's CLI request so the lane moves on at once;
  `_ask` treats a failure on a workspace that is no longer its own as a stop, not a model failure; and
  `submit_task_result` refuses when the row is cancelled or gone. `POST /api/queue/{id}/release` puts an
  orphaned running row back to pending (the Active Tasks "Release" used to cancel it).
- `/api/queue/cancel-all` ignored the UI's `?status=` (always "active"); it now honours it. The Activity
  menu has "Cancel waiting translations" and "Cancel all translations" instead of one mislabelled item.
- **The runner ignored `next_retry_at`**: an episode whose share was offline was re-claimed in a tight loop
  and spent its five extraction attempts in seconds. `_pending_items` now waits for the retry time.
- **Extraction inside the claim lock**: building a workspace may extract the source subtitle from the video
  (minutes); it ran under `claim_lock`, so no other lane could claim meanwhile. The claim
  (`claim_item`) stays under the lock, the build (`build_claimed_workspace`) runs outside it; the claim is
  held as `claim:<id>` so per-show limits stay exact, the lane shows "preparing the episode", the Activity
  snapshot shows "being prepared" instead of "orphaned", `release_item` refuses it, and a cancel during the
  build closes the new workspace.
- **Give-ups were invisible**: an episode that failed twice stayed `pending` for nobody (and a Retry did
  nothing until a restart). It is now marked failed with the reason (History shows it with Retry) and the
  count is forgotten so a Retry works; give-ups inside a run of crashes that stops the runner are put back
  to pending (the fault was not the episode's). `test_agent_runner.py::TestCrashes` updated.
- **Autopilot undid cancels**: a cancelled row counted as a failed attempt and was queued again 5 min later
  (three times). It now parks the item as skipped, reason `cancelled` (`test_autopilot_pipeline.py`).
- **A restart cancelled model-engine work**: `worker.stop()` cancels its tasks and the handler marked the
  rows cancelled, so they never resumed. During shutdown (`worker.stopping`) and without a user cancel they
  go back to pending. `worker.cancel_task`/`trigger` are thread-safe now (they are called from threads).
  The worker's idle wait woke on "new item AND a translation finished" (gather); it is FIRST_COMPLETED now.
- **Process cleanup**: one-off agy requests (`agy_llm`) were not killed at shutdown and their timeout timer
  was non-daemon (shutdown could wait 5 min); `stop_all` kills them and they end as `stopped` instead of
  trying the fallback model. On POSIX the CLI runs in its own process group and the whole group is killed
  (a launcher's child kept the output pipe open, so a killed CLI could still hold a lane).
- **One working folder for every CLI request** (`agent_cli.call_dir()`, in the system temp folder): lanes ran
  each request in the episode's workspace, inside the repo when `DATA_DIR` is `backend/`. Claude Code and the
  Gemini CLI put the working folder into the context they send (the Gemini CLI also its listing) and read
  CLAUDE.md / GEMINI.md from it and its parents, so every episode's prompt differed early on and could pull in
  the checkout's own files. What Antigravity sends about its folder is not documented; one stable, empty
  folder costs nothing either way and keeps the CLI's preamble plus the show's shared block identical from
  request to request, which is what provider prefix caching needs.
- **Closed workspaces piled up** (each with the episode and a copy of the glossary): the maintenance loop
  deletes completed/cancelled/expired/released ones older than 7 days (`prune_closed_workspaces`).
- `/api/queue` did its SQLite reads and one metadata file per finished item on the event loop; it runs in a
  thread now. Sonarr/Radarr webhook token compared in constant time.
- UI: the runner panel's "Last error" disappears once something succeeded after it; History offers Retry only
  for failed/cancelled rows (it did nothing for completed ones); the floating Active Tasks panel waits as its
  pill on the Activity page (it covered the running rows' Cancel buttons) and opens again elsewhere; the
  Active Tasks text says "Building the show's context…" during the bootstrap; dark mode is `darkMode:
  'class'` with a pre-paint script in index.html (`src/utils/theme.js`): the palette toggle works and is
  remembered, "Use the system theme" goes back to following the OS.
- Tests: `test_auto_update.py::test_apply_update_executes_when_idle` ran a real `npm ci && npm run build` and
  replaced `backend/static` (network, and a working UI on the PC); it builds nothing now. The fake agy also
  records each request's working folder (`call_NNN.cwd`).

Follow-up 2026-10-31 (same branch):
- **Top-bar indicator replaces the floating Active Tasks panel** (`JobProgressWidget.jsx` removed):
  `activity/ActivityIndicator.jsx` (runner/worker state, `+n` background jobs, a mark when one failed; click:
  episodes in progress with Cancel / Put back, background jobs with Log / Cancel, just-finished jobs), built
  from the activity snapshot (`activity/liveWork.js`, `useLiveWork.js`, `LiveWorkList.jsx`). Activity gains a
  "Background jobs" card; its running queue rows show the snapshot's live step or "Nothing is working on it".
- **Library**: `GET /api/library` (`storage.get_library`: every project grouped, only row fields, cached) and
  per-title queue counts as `by_project` in `GET /api/activity`; the page no longer polls `/api/queue` (its
  counts were wrong past 100 queued items) or loads every project's full metadata. Rows memoized, 200 rendered
  at a time.
- **On-demand (MorpiceHub)**: progress of agy-translated episodes (from the runner lane), `ahead` for queued
  episodes, `POST /api/on-demand/subtitles/{id}/cancel`, status reports `engine`/`paused`/`runner`; a cancelled
  extraction reads as cancelled and no longer chains a translation. The integration guide for MorpiceHub is
  `deploy/morpicehub/README.md`. MorpiceHub's own code is not in any repository this account reaches, so
  whether it calls these endpoints today could not be checked from here.

Follow-up 2026-10-31, updates wait for the work in progress (same branch):
- A GitHub push that found Omnisub busy answered "deferred ... applied when queue is idle" and nothing ever
  applied it (only the polling loop could, and it also skipped busy ticks). Now `update_service.
  request_update_when_idle` serves the push webhook, the scheduled check and Install pressed during work: one
  waiter task installs at the first moment nothing is in progress (checked every 30 s, at once on a new
  request). After 10 minutes of continuous work (at once for Install) new work is held
  (`services/work_hold.py`, in memory only): the runner's lanes and the Gemini worker start nothing new and
  the episodes in hand finish. Nothing in progress is cut off. The hold is lifted after 2 hours if something
  never ends, on a refused install (local changes, wrong branch), on Cancel (`DELETE /api/system/updates/
  pending`) and at shutdown; a failed `git fetch` is tried again twice, 10 minutes apart.
- `has_active_jobs` read the runner's status, which says "waiting" while one lane is paused and another
  translates; it now counts episodes in hand (`AgentRunner.work_in_hand`, a claim in progress included), the
  worker's tasks before their job registers, export retries and one-off agy requests (`busy_reasons`). The
  install holds new work from its busy check to the restart (an episode started during the UI rebuild was
  cut off); a restart that cannot be started lifts the hold.
- System › Updates shows the waiting update (what it waits for, whether new work is held) with Cancel, and
  why the last one was not installed; Install during work answers 202 `deferred`. The top bar says
  "update waiting" for the Gemini engine; the runner's status message says it for agy.
- Pushes and scheduled checks install only with "Install updates when idle" on (`auto_update_enabled`, off
  by default); with it off a push only refreshes the update check.

Not changed, worth knowing:
- **Session reuse per show** was considered and rejected: a resumed CLI conversation re-sends its whole
  history every request (tokens and quota grow with every episode, quality drops with context length, lanes
  could no longer run a show's episodes in parallel, and a failure poisons the session). The runner's
  stateless requests with the shared block first (guide, style rules), then a curated per-chunk context
  (three episode summaries, matching glossary terms, characters, the last 8 translated lines) are the
  better design; the stable working folder above is what lets prefix caching do its part.
- Two lanes on a new show: the second waits on the per-show bootstrap lock and then finds the context built
  (no second request), so it idles for the bootstrap's duration. `per_show` 1 avoids that if it matters.
- `/api/agent/runner/start` has no `bootstrap` field (only `PUT /api/agent/runner/config` sets it).

### Frontend map (CLAUDE.md is git-ignored, so here)
Routes: `/` Library · `/activity?tab=queue|history|autopilot` · `/review` · `/settings?section=translation|
connections|subtitles|automation|security|general` · `/system?tab=status|logs|backup|updates` ·
`/project/:name?tab=episodes|glossary|context|history` · `/project/:name/episode/:ep`. Old routes redirect.
Shared kit: `frontend/src/components/ui/index.jsx` (Page, PageHeader, Card, Button, Tabs, Modal,
ConfirmDialog, OverflowMenu, StatusChip, ProgressBar, …). Translate actions: `hooks/useTranslate.js`.

## Server update steps for the owner (after push)
1. On the PC: **exit the old Omnisub instance** — tray app (`pythonw tray_app.py`, stuck in a respawn
   loop) and the `uvicorn --reload --port 8000` dev server. Both run from the repo with the real
   library; on 2026-10-19 the startup migrations ran there (engine→agent, Autopilot on) — reverted by
   hand to engine `model`, Autopilot off, translations paused, runner stopped. Nothing was translated or
   written (audited: no queue items, no autopilot items, no new owned files).
2. On the server, elevated PowerShell in `C:\ServerTools\OmniSub`: `git pull`, then
   `powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1 -Mode Service -Port 2945 -OpenFirewall -KeepAwake`
   (re-registers the task with the supervisor; installs `requirements.lock.txt`; builds the UI).
   Empty Windows password → S4U logon (prompt: leave empty).
3. First start runs the config migrations on the server: engine → agent (agy installed), Autopilot on
   for new imports only, update channel auto. Check System › Status and Activity.
4. Settings › General: URL base if Caddy serves a path; Settings › Connections: Test Sonarr/Radarr/Plex,
   copy webhook URLs into Sonarr/Radarr.

## Incidents / cautions
- Background agents shared the session scratchpad and once let a scratch backend start the real runner
  (one fake 14-line episode translated with real agy). Keep previews isolated as described above.
- The startup migration enabling Autopilot affects whichever instance boots the new code first — make
  sure only the server runs it.

## Review 2026-11-23: translation quality, first run, security (branch `claude/wizardly-lovelace-u9mke9`)
Evaluation of the app end to end (code, prompts, UI walked at 1440/390 px on a scratch data folder with the
fake agy). Every change has tests (`tests/test_greek_text_quality.py`, `tests/test_cross_site_guard.py`,
`tests/test_language_codes.py`); full suite: same environment-only failures as the base commit minus one.
- **Greek text was being rewritten.** `fix_japanese_name_greek_tonos` ran on every translated Greek line (Gemini
  path) and every harvested glossary term (agy path), for every show; its guess moved the accent of ordinary
  words and Western names ("Περίμενε" → "Πέριμενε", "Καλημέρα" → "Κάλημερα", "Λονδίνο" → "Λόνδινο", "Μαρία" →
  "Μάρια"), and the canonical list held "σαράντα" (forty). Through the glossary the wrong forms reached every
  later episode. Now: lines get only the known names, only in a Japanese work (`utils/work_origin.py`:
  series_type anime / original language Japanese / Anime genre); terms get the first-syllable accent only for
  words that transliterate a romaji word of the source (`normalize_japanese_term`; Greek cognates such as
  "Τιτάνας" are left alone). **Text translated before the fix still holds such forms** (above all what the
  Gemini engine translated, the server's engine until 2026-10-19): `cd backend && python -m
  scripts.repair_greek_accents` reports per project (nothing is written), `--apply --export` fixes common words
  from the project's own lower-case evidence (`utils/accent_repair.py`) and re-exports; names it cannot decide
  are listed to check by hand, in the episodes and in the glossaries. Translation Memory may hold the old forms
  too (exact reuse can bring them back): clear or review it for affected shows.
- Style rules (`utils/translation_rules.py`): wrong idioms fixed ("κλάιν" is not Greek), speaker/listener gender
  rule (Greek + gendered languages), Greek punctuation rule, the Japanese-names rule only for Japanese works,
  no Greek-only text in other languages' prompts; a Latin "?" in a mostly Greek line becomes ";"
  (`greek_question_marks`, in `sanitize_translation_text`).
- Prompts: ASS "Name" (actor) fields reach the runner prompt as a "Who speaks" section (`Unit.speaker`,
  `agent_prompts.speakers_block`), outside the numbered lines; character names match whole words; the main-cast
  fallback is labelled as such (it was presented as "Characters in this scene"); the show brief names the
  original language (sync stores `arr_original_language`) and anime.
- Languages: `to_code` knows ~70 languages, native names, locale tags, 3-letter codes ("Ελληνικά" wrote
  `x.ελ.srt`, "Estonian" Spanish's `es`). The wizard, Settings › General and New project use a picker; the wizard
  no longer proposes English (the source language).
- First run: the wizard's "How translation runs" offers the Gemini API next to the agent CLIs and preselects it
  when no CLI is found (a Docker install had no way to a working engine). New project has an anime checkbox.
- Security: CORS was `*` with auth off by default, so any web page could drive a local/LAN install through the
  browser. CORS allows `cors_allow_origins` or the Vite dev server only; cross-site unsafe requests and
  cross-site WebSockets are refused (Fetch Metadata), server-to-server callers are unaffected.
- `requirements.lock.txt`: pywin32 and onnxruntime-directml carry `sys_platform == "win32"` (Linux installs failed).
- Tests: `conftest.no_real_agent_cli` — no test can find an installed agy/claude/gemini (a term-harvest test
  could spend a real agy request on the owner's PC).
- UI: Library opens on a non-empty tab; editor timecodes on two short lines; missing-CLI warning links to the
  Gemini API setting. README rewritten (two engines, install paths, security, English-only sources).

### Open after this review
- ~~Product name~~: **Omnisub** everywhere since 2026-11-23 (owner's decision). What installs of the OmbiSub days
  left behind still works: the scheduled task 'OmbiSub' (update/uninstall/status use it, install replaces it),
  the `ombisub_*.lock` files (an old and a new server never share a data folder), `OMBISUB_*` environment
  variables, the `ombisub-skip` tag and `window.__OMBISUB_BASE__` (`tests/test_rename_compat.py`). The old
  `logs/ombisub.log` stays readable in System › Logs.
- Auth stays opt-in (wizard can be closed). Sonarr v4 made auth mandatory with "disabled for local addresses";
  worth copying for a public release.
- Source language is English only (prompts, glossary matcher, untranslated detection); the "Source language
  code" setting only picks which files/tracks are imported.
- No semantic review pass in the agent path (the Gemini path has an optional reviewer): a second, cheap model
  pass over flagged scenes (gender, consistency, meaning) would catch what format checks cannot.
- Linux test run: 1981 pass, 19 fail — all environment-only (Windows paths/UNC/drive letters, read-only files
  as root, no sentence-transformers), the same as the base commit minus the term-harvest test fixed here.

## Review 2026-11-30: merge, Translation Memory, other languages, live progress (main)
`claude/wizardly-lovelace-u9mke9` and `claude/ecstatic-lovelace-efom9o` are merged into `main` (the update-hold
changes ported into the split runner: `HELD_STATE` in `runner/common.py`, the claim check in `runner/claims.py`).
The app was then driven end to end in a browser (fresh install → login → wizard → Sonarr/Radarr sync → translate,
extract, cancel, retranslate, movie, anime) against a fake Sonarr/Radarr, real ffmpeg-muxed test videos and the fake
agy. Found and fixed, each with tests:
- **Translation Memory was read-dead.** LanceDB's `list_tables()` now returns a paged object, so
  `name in db.list_tables()` was always False: no fresh connection found the table (no exact reuse, no examples,
  stats 0, Clear did nothing). `_table_names()` reads both shapes. Similarity used `_distance` (already squared L2)
  squared again: cosine 0.85 scored 0.955, enough for "exact" reuse; it is `1 - d/2` now and exact reuse also needs
  the same line (case/punctuation aside). The project page's stats/Clear used the unsuffixed memory, translation
  writes `<project>_<code>`; `routers/translation_memory.py` reads every language's memory.
- **The Autopilot only knew Greek** (`TARGET_CODE = "el"` in the pipeline, watcher, notifications and UI): a
  Spanish install waited forever for `.el` files. `services/autopilot/language.py`: a title's project language, else
  the default (Greek when unset). State names stay `has_greek`/`original_greek` (stored identifiers); labels say the
  real language (`GET /api/autopilot/status` → `language`). The encoding repair of other tools' files is Greek-only
  and runs only for Greek.
- **On-demand lookups** read a finished extraction made for the main language as "this other language is queued",
  forever; an extraction counts only for the language its `translate_after` chains to.
- **Disk sync** created untracked episodes from whichever file the folder listed first (Linux: the video, the
  source subtitle was lost; Windows: the subtitle, the video path was lost). Files are grouped per episode.
- Per-title "Translate missing" queues at manual priority (it was backlog, behind the library-wide one).
- Live progress: queue rows and the activity snapshot take the runner lane's line counts and step (translating /
  fixing / second pass); the project page refreshes on `agent_task_claimed` and polls every 4 s while its work runs;
  the "Queued …" strip goes once the work has left the queue.
- UI: wizard webhook URLs are complete (origin + token; `utils/webhooks.js`), one "Sync complete" toast, "Missing"
  = not (fully) translated, aligned row actions, movie names said once (`workLabel`), no "time left" with nothing
  to do, language-neutral glossary genders, the project's "Quality" tab (was History) and the editor header use the
  kit, the editor shows the episode title.
- CI: installs `requirements.lock.txt` (it has pytest; CI failed on "No module named pytest" since October) with
  CPU-only torch. Windows-path tests carry `windows_only`, permission tests `not_as_root`; the tray tests skip where
  pystray cannot import. Linux: 2038 pass, 25 skip, 0 fail.

Still open:
- Two languages requested for one episode while its extraction runs: the extraction chains only the first.
- `tray_app` imports pystray at module level, so its supervisor logic is untested on Linux.

## UI/UX refinement 2026-11-30 (main)
Every dialog, question and notification now goes through the kit (`frontend/src/components/ui/index.jsx`):
- `Modal` is a native `<dialog>` opened with `showModal()`: the page behind is inert, focus stays inside, Escape
  closes it and focus returns to the control that opened it (the browser does this; no focus trap code). Header
  (icon, title as h1, subtitle, `headerActions`, close button), scrolling body, footer (`footerStart` on the left),
  widths sm…full, `dismissible={false}` while work runs, `data-autofocus` on the element that gets the focus
  (the first field, or Cancel in a destructive question). Unmounted while open, it closes first so focus returns.
  `index.css` contains the scroll containment for `dialog:modal` and its backdrop. jsdom has no `showModal`: the
  test setup adds one.
- `useDialogs()` (`context/DialogContext.jsx`): `await confirm({title, message, confirmLabel, danger, checkbox})` and
  `await prompt({...})` replace every `window.confirm/prompt` (~20 places). Deleting translations asks once, with
  "Also delete the subtitle file next to the video" as a checkbox (was two browser prompts naming `.el` files).
- Toasts: one "Notifications" region (a manual popover, so it shows above an open dialog), read out by screen
  readers (`ariaNotify` or a live region), timers pause while hovered or focused, a labelled close button, light
  and dark colours of the kit.
- `Tabs`: one Tab stop, arrow keys/Home/End move, Enter or Space opens (selection waits: it changes the URL).
  `OverflowMenu`: keyboard open lands on the first item, arrows/Home/End, Escape returns to the button, Tab leaves.
- New pieces: `ChoiceGroup` (segmented radio), `Checkbox` (with a description), `dangerSolid` button.
- The hand-made dialogs moved onto it with plainer words: show settings (sections instead of a token table; the
  token count is under "Prompt size"), sync this show, subtitles inside the video (a track picker, no stat tiles or
  log), check for missing lines, letters of the wrong alphabet (was "ScriptGuard Homoglyph Inspector"), SubtitleEdit
  fixes, find glossary terms, review suggested terms, character profile, library sync options (Quick / Standard /
  Thorough instead of "Initiate Media Scan"), the external-agent dialog (now light and dark), the editor's glossary.
  Left as they are: the command palette, the full-screen setup wizard, the Autopilot item drawer (already kit).
- "Check missing lines" said "0 source lines" for every complete episode (the client counted missing lines as the
  total); `GET /projects/{p}/check-missing?episode=` reports one episode with `total_lines`.
- The UI font is bundled (`@fontsource-variable/quicksand`): no request to Google Fonts, so it also works on a
  LAN-only or offline install. `color-scheme` follows the theme class, so native controls are dark in dark mode.
- Small: SubtitleEdit items are hidden (not disabled) for ASS episodes, no second "watching the queue" line on
  Activity, row sync dates moved to a tooltip, the gear button is "Show settings" like its dialog.
