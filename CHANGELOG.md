# Changelog

## 1.10.2 — 2027-01-01

**Translation quality**
- ASS override blocks with leading spaces or comments are treated as tags, sign collision checks refresh bounding geometry after fitting each group, and plain SRT companions unify stacked ASS dialogue layers (scoped by language and speaker).
- Missing-line recovery and script repair now route through `finalize_units` with shared passthrough guards and inherited glossaries.
- Kept glossary terms no longer skew the Latin-ratio check, matched outer quotes are preserved when the source line is quoted, `<I>` tags and speaker line breaks survive SRT cleaning, structured output parsers scan past bracketed preambles, CJK/Thai wrapping keeps inline HTML/ASS tags attached to adjacent characters, and episode summaries sort in natural numeric order.

**Speed & interface**
- Queue, runner, and new `autopilot_updated` WebSocket events carry project scope and coalesce invalidations with row reconciliation, cutting idle polling dramatically (idle runner polls once per minute; `TopBar` pauses review polling while WebSocket is open and slows update checks to 15 minutes).
- Added weak ETags and `conditionalGet` across jobs, logs, dashboard, activity snapshots, and `libraryCache`; `Settings` fetches system status once.
- Virtual lists (`useVirtualList`), `EditorView` single-cue typing, `GlossaryEditor` offsets, `LibraryPage` deferred search/sorting, and incremental log viewers avoid layout reads and full-list rebuilds.

## 1.10.1 — 2026-12-30

**Security**
- Embedded subtitle extraction, health-check media directory checks, and backup imports now enforce strict media-root containment unconditionally.

**Translation quality**
- Preserves native ASS line breaks with tag-aware restoration, extracts consistency ledger JSON using balanced spans, and guards structured fallbacks against blank text entries.
- Greek normalization now strips tonos from dialytika vowels (`ΐ`/`ΰ` → `ϊ`/`ϋ`) and preserves accents when matching Greek definite articles.
- Regional language variants (such as `pt-BR` and Chinese variants) and `grk` aliases are derived directly from language profiles across disk sync and routing; capitalized name homographs are guarded in verbatim English checks.
- Line recovery and consistency share resolved project metadata; `flag_rows` fallback is gated behind `primary_code`; deterministically scrubbed rows reconcile their review flags; `clean_srt` strips empty italic shells and multi-line speaker labels.

**Speed & interface**
- SRT and WebVTT timestamp shifting now runs directly without a pysubs2 round-trip.
- Top bar activity pill, popover, runner logs, character profile cards, library check scans, combobox listeners, and waiting countdowns are isolated/virtualized and avoid unnecessary re-renders.
- Runner and Autopilot status ETags exclude noisy log and internal loop timestamps, hidden Queue tab polling is disabled, and `TopBar` refreshes review counts on targeted `review_updated` events.

## 1.10.0 — 2026-12-29

**Translation quality**
- An answer whose lines slipped out of place is asked for once more. If that does not help, those lines go to Review.
- Agent translations and retranslated lines get a final clean-up and check before they are saved. A reviewer's
  correction that would break formatting or a glossary term is not applied and goes to Review.
- A glossary term left in the source language is replaced everywhere in the line, and flagged where that is not safe.
  In Greek it is only replaced where the form fits, and names take their accents from the glossary.
- One-word terms that are also everyday words, such as "May", are ignored unless marked *Case Sensitive*.
- Glossary terms are recognised in languages without spaces, such as Japanese and Thai, and in Korean with particles.
- Missing lines are first translated with the dialogue around them, and repairs keep two speakers on separate lines.
- The Gemini API is told who is speaking when an ASS file names the speaker, and agents get song lyrics as a group of
  their own.
- Signs and songs that return in several episodes of a Batch API run are translated once, so they always match.
- A show with a parent show or universe also uses the parent's translation memory.
- German, Dutch, Danish and Turkish lines are no longer mistaken for English, and one-word lines left in English are
  noticed.

**Speed & reliability**
- With agents, a show with many waiting episodes no longer holds up the others. *Run now* still goes first.
- When Gemini is overloaded, requests wait together instead of each trying again, and every model has its own limit.
- Context caches are only created when enough requests will use them, and never deleted while a batch needs them.
- Character profiles and context guides no longer use a thinking budget, which makes them cheaper.
- Batch API runs, exports and downloads of many episodes, and term collection do more at the same time.
- The server stops within about ten seconds, and interrupted episodes go on after the next start.
- A library sync that is already running is joined instead of started twice.
- Disk sync, the Autopilot page and the backup size estimate read much less from disk.
- Long lists in the queue, review page, library, glossary, episode summaries and term collection stay fast.

**Interface & accessibility**
- The editor, glossary and settings ask before you leave with unsaved changes.
- Ctrl+S saves the episode, exports and downloads save your edits first, and *Undo shift* puts shifted lines back.
- The review page offers to try again when it could not load, a translation can be changed before it goes into the
  glossary, and the count of lines to review in the top bar updates at once.
- Subtitle paths a library sync could not reach stay listed, with a link to the path mappings.
- Titles hidden by a filter are left out of bulk actions, and lists emptied by a filter offer *Clear filters*.
- Dialogs, tabs, lists and the model picker work with the keyboard alone, show where the focus is and tell screen
  readers what changes.
- Copy buttons also work when Omnisub is opened over plain HTTP on a home network.

**Fixed**
- The formality and custom translation instructions settings now reach the model. Until now they were saved but had no
  effect.
- *Accept all* on the Review page accepted the lines of every episode, even when you had filtered by one.
- Translating into a second language of a show could ask the model for its main language.
- An empty answer no longer replaces a translation, and valid lines that only look like leaked prompt text are kept.
- A blank line inside a subtitle no longer cuts it short in exported SRT files.
- Signs whose font is replaced because it lacks Greek letters keep their animations intact in ASS exports.
- Long prompts no longer leave an agent hanging, and a new request no longer changes an episode being translated.
- Autopilot no longer translates a file that was replaced or deleted while it was being checked, and a title you
  ignore during a sync stays ignored.

## 1.9.3 — 2026-12-25

**Fixed**
- Connections to Gemini are shared between requests and closed when the server stops. On Windows, connections left
  open could have kept it from exiting.

## 1.9.2 — 2026-12-24

**Speed**
- Syncing with the disk, Sonarr, Radarr, Plex, Jellyfin and Emby makes far fewer folder lookups and database writes,
  which helps most with media on network drives.
- Refreshes of several media servers run at the same time over kept connections.
- Renames from Sonarr and Radarr are looked up in one go instead of episode by episode.

**Fixed**
- On Windows, several writes of the same subtitle file at the same moment no longer end in "Access is denied".

## 1.9.1 — 2026-12-24

**Fixed**
- A Batch API run could hang when several episodes of one show finished saving at the same moment and the episode
  index could not be read (new in 1.9.0). Two older places with the same weakness are fixed too.

## 1.9.0 — 2026-12-24

**Changed defaults**
- Line repairs and consistency fixes use your translation model unless a repair or reconciliation model is set, so
  they share its context cache. With a Pro model they cost more than before.
- The reviewer no longer uses a thinking budget, which makes reviews cheaper.
- When a whole episode is translated in one request, its summary comes with the answer instead of a second request.

**Fixed**
- A Batch API run with two languages of one episode no longer loses one of them, and no longer overwrites edits made
  while it ran.
- With lyrics translation off, no step translates songs any more.
- Exports of a second language no longer fall back to the main language's text.
- Words after an unclosed `{` or in plain braces are no longer treated as formatting and lost.
- Batch extraction of embedded subtitles handles several episodes at once.

**Translation quality**
- Recovery of missing lines and repairs get the glossary and only the context of the lines they fix.
- Lines seen once are kept aside and enter translation memory when another episode repeats them.
- Answers with reasoning text, trailing commas or shifted signs are read more reliably.
- Greek accents and punctuation are repaired without touching formatting, and split cues keep their styling.
- Glossary fixes choose natural word forms and respect each term's flags in the consistency report.

**Reliability**
- The Batch API has its own rate limits, can use context caches, and cancels a batch it gives up on.
- Simultaneous rate-limit errors count once, retries are spread out, and requests in flight are capped across episodes.
- Context caches in use are renewed before they expire.

**Speed**
- The editor, review queue, glossary, activity page and logs stay responsive with long episodes and large lists.
- Unchanged pages are answered without sending the data again, and more disk and database work runs off the main loop.

**Statistics**
- Translation runs are recorded per release, with how many lines were edited afterwards.

## 1.8.0 — 2026-12-22

**New**
- *Only use mapped folders* (`strict_media_roots`, off; Settings › Connections): Omnisub reads, writes and probes
  media only inside your path mappings and refuses webhooks for anything else.

**Changed defaults**
- Automatic term collection stops once a glossary has 150 terms (`glossary_harvest_max_terms`, 0 for no limit).
- The agent CLI's lines per request follow the model's recommendation instead of a fixed 250.
- An episode translated in one request skips the consistency check, unless `intra_episode_reconcile_strict` is on.

**Translation quality**
- Repeated signs, lyrics and layered lines are translated once per episode, so they always match.
- Song lyrics are remembered per target language.
- Repair requests get the glossary and surrounding lines, and a rejected repair keeps the original review flags.
- Glossary terms are matched the same way everywhere, on whole words with their case rules.
- Answers with shifted lines are realigned more carefully, and unsure lines are left for recovery.
- Translation memory ignores subtitle markup when matching and puts it back around the reused line.
- Split cues keep their italics and other formatting balanced.

**Reliability**
- Context caches are kept per model, language and kind of request; an expired one no longer loses the glossary.
- Lines a safety filter refuses are split and retried on the same model.
- Changing rate limits no longer resets the requests already counted.
- Edited source files keep more of their existing translations, also in very large files.

**Security**
- Imported backups are checked for unsafe paths, and webhook paths with `..` or into Omnisub's own data are refused.
- Outgoing web requests connect only to the address that was checked.

**Speed**
- Library syncs, the queue, on-demand requests, exports and backups do far fewer file, database and network
  operations, and more of them run off the main loop.

## 1.7.0 — 2026-12-21

**Changed defaults**
- Gemini context caching is now on by default (`context_cache_enabled`). A long guide and glossary are cached and
  billed at Google's reduced rate for cached tokens (plus a small storage fee). An expired cache is recreated once
  automatically, and a daily-limit fallback to another model gets its own cache.

**Translation quality**
- Targeted and comparison retranslation build their requests the same way as a normal translation and share the
  project's context cache. A retranslation in a second language no longer overwrites the main language's text.
- The episode consistency check skips glossary terms that already have a translation (the glossary check covers
  them); `intra_episode_reconcile_strict` (off) audits them too. Redundant episode summaries are skipped.
- A model answer with more lines than asked keeps the original line numbers and ignores the extras, and the
  recovery retry asks the model to echo each source line.
- The answer cleaner's patterns are compiled once per language; lyrics and karaoke lines are handled more safely.

**Reliability**
- Cache and batch API calls respect the per-model rate limiter; reaching a daily limit pauses the affected
  batch items instead of retrying them. Batch status checks don't count against the daily request limit.
- Changing a glossary or guide clears cached content in the background instead of holding the project.
- Many slow file, database and network operations (on-demand requests, library scans, sign-in, exports, the
  dashboard, autopilot path checks) run off the main loop, so the web interface stays responsive during heavy work.

**Speed**
- Library syncs fetch from Sonarr in parallel, scan each folder once, and reuse episode metadata.
- Queue pages and lookups use new targeted indexes; project-wide scans skip episodes with nothing translated.

## 1.6.0 — 2026-12-18

**New**
- Subtitle archive: every translated subtitle is also kept in Omnisub's data folder, keyed by the show or movie
  and episode. When Sonarr or Radarr upgrades a video, or a deleted title is downloaded again, the archived
  translation is restored and its timing resynced to the new release (alass, a built-in alignment, or ffsubsync),
  without new model requests (`autopilot_archive_resync_enabled`, on).
- A video that already carries a text subtitle track in the target language gets that track extracted as the
  sidecar instead of being translated (`autopilot_extract_embedded_target`, on). The check runs in the background
  worker, not when an episode is queued; a track that turns out empty or garbled falls back to translation, and a
  forced or full retranslation skips the check.

**Translation quality**
- A whole-episode answer that drops a few lines (up to 10%) keeps the lines it got right and repairs only the
  missing ones, instead of redoing the whole episode.
- Missing-line recovery asks for the missing lines in batches with their surrounding context, instead of one
  request per line, and never takes another language's text as context.
- A second language no longer picks up the primary language's text in exports, checks, audits or recovery.
- The episode consistency check ignores common words and markup, sends at most 15 terms within a token budget
  (`reconcile_max_terms`, `reconcile_max_occurrences_per_term`, `reconcile_prompt_token_budget`), and flags far
  fewer false drifts. The alignment audit no longer reports drift when a neighbouring line owns the same name or
  number.
- Translation-memory examples are ranked by verification and similarity across the whole episode, without
  duplicates, and single-word glossary terms that are also everyday words are matched only in their glossary sense.
- QC and the glossary enforcer respect a term's case-sensitive and sense settings, ignore ASS line breaks, and
  resolve locale profiles; script checks no longer flag full-width or half-width characters.
- The answer cleaner no longer cuts proper nouns, stutters, dialogue dashes or arrows, and skips malformed line
  numbers in a structured answer instead of misplacing them.
- Japanese-specific and second-person prompt rules are sent only where they apply (shorter prompts for other
  works and English targets).
- Greek: cp1253-encoded files are detected correctly; extracted Greek tracks with mojibake are repaired.
- SRT files with odd blank lines, empty cues or loose timecodes are read correctly; wrapping keeps two-speaker dash
  lines apart; stacked ASS sign layers are fitted together.

**Context cache and rate limits**
- A cached prompt is renewed a few minutes before it expires, two episodes no longer create the same cache at once,
  a child project's cache includes its parent's glossary, and an expired cache falls back to an uncached request.
- Glossary, research, scan and test requests made by the app go through the same per-model rate limiter as
  translations, and adaptive parallelism grows only after a request succeeds.
- The agent runner stops a chunk that makes no progress, and keeps the lines it finished when an attempt ends early.

**Security**
- Writes and the live connection from another site are refused by Origin as well as Fetch Metadata. Same-origin
  browser requests still pass behind a reverse proxy that rewrites the Host header.
- URLs for Sonarr, Radarr, Plex, Jellyfin, Emby and notifications must be http(s) and cannot point at cloud
  metadata or link-local addresses; Discord webhooks must be Discord addresses.
- Paths to ffmpeg, alass and SubtitleEdit must name the real program (symlinks resolved) and may not lie inside
  Omnisub's data folder.
- Backup import: program files in project folders refuse the bundle, other unknown files are skipped, imported
  subtitle paths are checked, and the receiving server keeps its own CORS setting.
- Deleting an episode's translation removes only subtitle files inside the library or that Omnisub verifiably
  wrote; agent task IDs cannot point outside the task folder.

**Faster**
- Translation-memory search runs as one batched query that skips the stored vectors, and a long episode samples
  at most 64 lines for examples. Memory statistics, feedback and blacklist writes are batched too.
- Episode saves read and write the index once; recurring-line counts come from an incremental index instead of
  rereading every episode; full sync reuses loaded metadata and saves each project once.
- Autopilot handles up to four items at a time, looks up the queue once per tick, checks backlog folders only up
  to the day's quota, and its tables, the subtitle archive, blacklist and feedback have indexes.
- More server work (exports, workers, embedded extraction, status pages) runs off the event loop.
- The web interface re-renders only the rows that changed in the episode editor, library, glossary, queue, review
  and command palette; the queue and history lists show 200 rows per page. Autopilot, logs, update status and episode queue
  polls answer "not modified" when nothing changed, and poll less often while the live connection is up.

**Fixes**
- The agent audit no longer rewrites unchanged episodes because of a timestamp.

## 1.5.0 — 2026-12-16

**Translation quality**
- With Gemini's context cache on, each request carries its own output rules again (line echoes, new-term
  suggestions), which a cached prompt had left out. A project keeps a cache per model, language and output mode,
  so switching between them no longer throws the other caches away, and a model that refuses to cache is not
  asked again until the prompt changes.
- The batch lane translates a whole episode in one request (or a few large chunks for long ones), like the live
  lane, instead of many small scenes, and keeps the lines it finished when a retry is needed. Translating a second
  language no longer overwrites the primary language's text.
- Translation memory follows one policy in every lane: the agent lane now fills in exact matches and stores clean
  results too. Exact matches ignore differences in case, punctuation and spacing.
- Agent answers with numbered lines go to the line they name: a missing, repeated or out-of-range number leaves
  that line empty for review instead of shifting the lines after it. Whole-episode answers are checked for
  duplicate or missing line numbers.
- ASS: files whose events are not in time order no longer get translations in the wrong place, extra split rows
  keep their own timing, sign fitting handles scaling and geometry correctly, and wrapping keeps spaced tags and
  `\N` line breaks.
- Lines in non-Latin scripts and one-letter dialogue lines are translated and exported; only filler (`...`, `♪`,
  repeated characters) and one-letter signs are passed through.
- The glossary, source-echo and script checks ignore subtitle markup, and Latin terms that also appear in the
  source are no longer flagged in Korean or CJK text.
- The optional LLM review picks lines more carefully (aware of the target's script and of markup), and its
  suggestions are validated before they are applied or saved to translation memory.

**Glossary**
- New terms suggested while translating are collected and added to the glossary in batches: when a show's queue
  empties, or once 25 have built up (`glossary_stage_batch_threshold`; 1 adds them after every episode as before).
  When the translation already suggested terms, the separate after-episode term pass is skipped, and that pass
  uses the glossary model with thinking off.

**Faster**
- Library, dashboard and command palette read from a project summary table and update one project at a time
  instead of rebuilding everything after each save. Episode metadata is cached in memory and reread only when its
  file changes.
- Disk sync, Sonarr reconcile, on-demand inspection and embedded-subtitle extraction scan each folder once and
  reuse the result; project statistics are recomputed once per sync, not once per episode.
- The autopilot, the watcher and several pages do their file, queue and settings work off the server's event
  loop, so the interface stays responsive during big syncs.
- The rate limiter re-checks back-offs after waiting for a token, and allows a single request right after a 429.
- The queue page answers "not modified" when nothing changed, and the web interface backs off reconnecting its
  live connection during an outage (not at all while the tab is hidden).

**Fixes**
- Slip-gap timing is computed from the lines that were actually answered.

## 1.4.0 — 2026-12-15

**Translation quality**
- Lines repaired after QC are checked again with the same rules as the first pass (tags, untranslated text, the
  target's writing system, glossary). A repair that still fails is not applied, and fixing one problem no longer
  clears a line's other review notes.
- QC ignores formatting tags (`<i>`, `<font …>`, ASS `{\…}` overrides) when it checks for untranslated, truncated
  or English text, so styled lines are no longer flagged for their markup.
- Translation memory: exact matches are reused without a similarity search, repeated lines are stored once, and
  the batch lane now uses the memory as the live lane does (exact hits filled in, close ones shown as examples).
  Lines that are already translated are skipped by the batch lane too.
- The glossary is sent in a fixed order, and a short glossary (60 terms or fewer) is sent once, not again for
  every scene. Prompt sections that rarely change come first, so more of each request can be cached.
- ASS: malformed braces and unclosed override tags are cleaned up, `\t(…)` transforms no longer confuse sign
  fitting, positioned song fragments are kept as they are, and edge quotes that belong to the line are kept.
- Script checks: CJK and Japanese kana are recognised correctly, and Serbian accepts both Latin and Cyrillic.
- Alignment audits look at the cues around a shifted block and ignore tags in their anchors.

**Faster**
- Library scans, episode lists, disk sync and the autopilot read each folder once and do their file and database
  work off the web server's event loop. Media probes are cached in memory as well as on disk.
- The queue database has indexes for the queries the app makes, and the queue page reads less.
- The rate limiter no longer waits twice after a 429, and no longer hands out requests during a back-off.
- Settings are read from memory and reread only when `config.json` changes on disk.
- The web interface polls less: not at all while its tab is hidden (it refreshes as soon as you come back), less
  often when nothing is running, and an unchanged answer is a short "not modified". The editor, review queue
  and glossary re-render only the rows that changed, which keeps typing fast in long episodes.

**Fixes**
- Editor: editing a cue could also change the cue after it.
- Queue: two episodes queued at the same moment are worked on, and shown, in the order they were added.
- Downloads of episodes or projects whose names have quotes or non-English characters get a correct file name.

**Safety**
- Backup import accepts only the files a backup contains (settings, databases, projects, translation memory):
  paths outside them, links and folders in the archive stop the import.
- The alass path (settings, backups, `ALASS_PATH`) must be an absolute path to an `alass` program, like the
  ffmpeg and Subtitle Edit paths.

**Accessibility**
- Buttons and controls are at least 24×24 px, and animations follow the system's reduced-motion setting.
- Muted text, badges and status colours have enough contrast in light and dark mode.

**Under the hood**
- The Docker image runs Python 3.13 and builds the web interface on Node 26; CI uses Node 26 too.

## 1.3.1 — 2026-12-07

- Docker: with `PUID=0` the container started over and over without ever starting the server (the entrypoint
  handed over to root again and again). It now runs as root in that case, and says that a media user is the better
  choice.

## 1.3.0 — 2026-12-07

**Two engines, either one first**
- The Gemini API and an agent CLI can work together. Settings › Translation › Who translates picks the first
  engine and what the other does: nothing, the lines the first refuses or leaves out (the default), also whole
  episodes while the first cannot translate (out of quota, signed out, no key), or both at once. An episode the
  runner gives up on goes to the Gemini API instead of failing; one waiting for the Gemini API's daily limit goes
  to the agent CLI. With the Gemini API first, the lines it still could not translate go to the CLI.
- The Activity page and the top bar show both engines while both take episodes. The setup wizard offers the
  standby choice. Existing installs keep what they had (the runner's "refused lines to the Gemini API" switch
  became this setting).

**Universes**
- Titles of one franchise share a universe: one glossary, context guide and characters. Create one from titles
  selected in the Library (*Universe…*), link and take out titles on the universe's page, and see the universe in
  a title's header and breadcrumb. The Library has a Universes tab.
- The universe's Glossary tab lists the terms two or more of its titles define on their own (with each rendering
  and who uses it) and shares them in one click; the titles' identical copies go, so they inherit them. Titles
  that render a universe term their own way are listed too. Promoting a term from a title does the same.
- Linking can no longer make a loop (a universe inside its own member).

**Fewer tokens**
- A long glossary (over 60 terms) is no longer repeated in every Gemini API request: each part carries the terms
  its lines use, as with the agent CLI.
- Episode summaries read the English lines (half the tokens of most target languages).
- docs/settings.md: the agent CLI's settings, and a page on spending fewer tokens.

**Fixes and safety**
- Subtitles written next to videos get the usual permissions (0666 less the umask) instead of owner-only, so a
  media server running as another user can read them.
- New titles no longer freeze the default model names into their own settings: they follow Settings, as the page
  says. Existing copies of the defaults are removed (a model chosen for a title stays).
- An uploaded subtitle in Windows-1252, UTF-16 or another encoding imports (it failed unless UTF-8); uploads over
  20 MB are refused.
- A Gemini API key sent with the settings is always stored obfuscated; an old plain-text copy is moved.
- CI runs with a read-only token. SECURITY.md says how secrets, CLI requests and uploads are handled.

**Interface**
- Glossaries use the same term types and genders everywhere (character, location, organization, object,
  technique, other); a term with no gender says "Not set" instead of passing for neuter, and older spellings
  ("person", "item", "male") show as their usual form. An empty glossary says so instead of "no match".
- A universe's page shows no Translate, Sync or priority (it has no episodes of its own); its Library row shows
  how many titles share it. The glossary search fits on a phone.

**Cleanup**
- docs/architecture.md: how the queue, the two engines and a show's context fit together.
- Removed a show-specific repair script, a stray dev script, a stale example config and 100+ unused imports and
  functions.

## 1.2.0 — 2026-12-05

- **Translate what people start watching.** Plex (Plex Pass), Tautulli, Jellyfin (Webhook plugin) and Emby can
  report playback; the episode being watched and the next ones (0–3, across seasons) go to the front of the queue,
  a playing movie too. Off by default: Settings › Automation › When someone starts watching. Setup for each server
  in docs/settings.md.
- **Notifications to a webhook of your own** besides Discord: JSON (Gotify, Home Assistant, n8n) or plain text
  (ntfy), with a test button.
- **`.omnisub-skip` marker file** in a show's, season's or movie's folder: the Autopilot, playback and "Translate
  all missing" leave it alone; the show page says so.
- **Language code in file names:** `.el`, `.gre` or `.ell` (Settings › Subtitles). Every style is recognised, so
  changing it never re-translates.
- **docs/settings.md:** every setting, its default and meaning, the environment variables and the playback webhook
  setups; a test keeps it complete.
- Shows now store their TVDB/TMDB/IMDb ids from Sonarr and Radarr (for matching playback events).

## 1.1.0 — 2026-12-04

**Launch hardening**
- The first login of a fresh install can only be created from the server itself or the local network (not through a
  reverse proxy or from the internet), so a new install cannot be claimed by someone else.
  `OMNISUB_ALLOW_REMOTE_SETUP=1` allows it once, for a VPS.
- The web app is served with a strict Content-Security-Policy and refuses to be framed by other sites; every answer
  carries `nosniff` and a same-origin referrer policy. The live event feed opens with a one-time ticket, so the API
  key never appears in a URL or a reverse-proxy log. HEAD requests work (uptime monitors).
- Settings › Security warns that in Docker Desktop and rootless Docker every visitor can look local.
- All dependencies refreshed to current, patched versions; the lock is generated for Windows, Linux and arm64
  at once, and test tools moved to `requirements-dev.txt`. The Docker image no longer pulls PyTorch's CUDA build
  (an unused package still required it), and the bundled `alass-cli` download is checked against its SHA-256.
- The updater no longer offers an older release to a copy that runs ahead of it (a checkout of main).
- Plex, Jellyfin and Emby refreshes handle Windows-style paths the same on every system (a library moved from
  Windows to Docker).
- The setup wizard offers the browser's language instead of preselecting Greek; select menus keep room for their
  arrow; the agent CLI option says it is not in the Docker image; Omnisub has an app icon.

**Security & Reliability**
- Hardened Sonarr-style authentication: unauthenticated `/api/auth/status` no longer discloses the configured username; changing credentials via `POST /api/auth/credentials` now requires verifying the current password; `/docs`, `/openapi.json`, and `/redoc` require authentication unless `OMNISUB_DEBUG=1`.
- Hardened `browse-executable` against proxy-forwarded requests, validated rate-limit bounds, removed hardcoded local tool paths, and gated GitHub Releases and Docker publishes on passing CI tests.

**Token Efficiency & Cost Control**
- Added Gemini 3 `thinking_level="minimal"` fallback so newer models stay fast and low-cost without falling back to default thinking.
- Reduced output token usage by ~40–60% on standard runs by disabling per-line source echoing by default while automatically retrying with source-echo verification whenever alignment drift is detected.
- Improved Gemini implicit prefix caching (stable context ordering, deduplicated small glossaries, model/language-aware cache fingerprints), reused `genai.Client` connections, and added Batch 50% discount & free-tier telemetry plus pre-run USD estimates and a daily budget cap.

**Multi-Language & Customization**
- Unified 73 target language profiles (including `Portuguese (Brazil)`, `Spanish (Latin America)`, `Chinese (Simplified)`, and `Chinese (Traditional)`), with complete ISO-639 codes, legacy encodings, and language-aware CPS/CPL defaults.
- Preserved RTL BiDi marks for Arabic/Hebrew/Persian/Urdu, added character-level wrapping for CJK/non-space-delimited languages, improved Latin-script untranslated/contamination checks, and adapted alignment scoring for caseless scripts.
- Added global and per-project **Formality preference** (`Auto` / `Informal` / `Formal`) and **Custom translation instructions**.

**Ecosystem, Performance & Launch**
- Replaced PyTorch/`sentence-transformers` with a lightweight ONNX Runtime embedder (`all-MiniLM-L6-v2`) and a bounded LRU vector cache, cutting Docker image size and runtime memory significantly.
- Added **Jellyfin** and **Emby** library refresh support alongside **Plex** (including Docker path mapping support) and best-effort `alass-cli` bundling.
- Added an Unraid Community Applications template (`deploy/unraid/omnisub.xml`), `.github/FUNDING.yml`, illustrative before/after examples in `README.md`, and clean Gemini-first onboarding.

## 1.0.1 — 2026-11-30

- Gemini models that answer "Request contains an invalid argument" (such as `gemini-flash-lite-latest` since the
  alias moved to a newer model) are asked again without the thinking setting, then without the safety
  thresholds; what a model refused is remembered, so later requests go through at once.
- An update no longer stops at "Working tree has uncommitted changes": files changed in the Omnisub folder are set
  aside with `git stash` (kept, see `git stash list`) and the update goes on.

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
