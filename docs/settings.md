# Settings reference

Everything here is changed in the web app (**Settings**, and a few switches on other pages). The values live in
`config.json` in the data folder (`/config` in Docker); the app writes it, so edit it by hand only with Omnisub
stopped. Secrets (API keys, tokens, webhook URLs) are never shown again once saved: the page says only whether one
is set. `GET /api/settings` and `POST /api/settings` read and change the same values (with the API key).

A test keeps this page complete: every setting the server accepts must be listed here.

- [Environment variables](#environment-variables)
- [Translation](#translation) · [Connections](#connections) · [Subtitles](#subtitles) ·
  [Automation](#automation) · [Security](#security) · [General](#general) · [System › Updates](#system--updates)
- [Advanced](#advanced) (no field in the app; for tuning and troubleshooting)
- [Spending fewer tokens](#spending-fewer-tokens)
- [Playback webhooks](#playback-webhooks): setting up Plex, Tautulli, Jellyfin and Emby
- [Two engines](#two-engines): the agent CLI and the Gemini API together

## Environment variables

| Variable | Default | What it does |
| --- | --- | --- |
| `PUID`, `PGID` | `1000` | Docker: the user and group Omnisub runs as. Files it writes next to your videos belong to them. |
| `UMASK` | `002` | Docker: permissions of new files. |
| `TZ` | `Etc/UTC` | Time zone (off-peak window, digest hour, logs). |
| `PORT` | `2945` | The port inside the container or of the server. |
| `OMNISUB_DATA_DIR` | `/config` in Docker, `backend/` from source | Where settings, databases, projects and logs live. |
| `OMNISUB_ALLOW_REMOTE_SETUP` | off | `1` lets the first login of a fresh install be created through a reverse proxy or from the internet (a VPS). Remove it afterwards. |
| `OMNISUB_DEBUG` | off | `1` serves the API documentation at `/docs` without a login. |
| `GOOGLE_API_KEY` (or `GEMINI_API_KEY`) | | A Gemini API key, as an alternative to entering it in Settings. |
| `OMNISUB_ANTIGRAVITY_CMD`, `OMNISUB_CLAUDE_CMD`, `OMNISUB_GEMINI_CMD` | | Windows/source installs: the command of an agent CLI, when it is not found on PATH. |

## Translation

**Settings › Translation**

| Setting | Key | Default | What it does |
| --- | --- | --- | --- |
| First engine | `translation_engine` | Gemini API without an agent CLI; agent CLI when one is installed | `model` = the Gemini API with your key; `agent` = an agent CLI signed in on the server (Windows/source installs). |
| The other engine | `second_engine` | `refused` | What the engine that is not first does. `off`: nothing. `refused`: it translates only the lines the first refuses or leaves out. `standby`: that, and whole episodes while the first cannot translate (out of quota, signed out, no key). `both`: both translate episodes at the same time. See [Two engines](#two-engines). |
| Gemini API key | `gemini_api_key`, `api_key_obfuscated` | | The key from Google AI Studio. Stored obfuscated; shown only as "set". |
| Translation model | `default_translation_model` | `gemini-flash-lite-latest` | The model that translates episodes. |
| When that one is out of quota | `fallback_translation_model` | `gemini-3.1-flash-lite` | Used when the main model's daily quota is spent. |
| On a reached daily limit | `daily_limit_policy` | `auto_fallback` | `auto_fallback` switches to the fallback model; `pause_and_wait` waits for the quota to come back. |
| Context guide model | `default_context_model` | `gemini-flash-lite-latest` | Writes each show's context guide. |
| Glossary model | `default_glossary_model` | `gemini-flash-lite-latest` | Finds names and terms for the glossary. |
| Scan model | `default_scan_model` | `gemini-flash-lite-latest` | Quick checks (language, quality scans). |
| Formality | `formality_preference` | `auto` | `auto` follows the dialogue; `informal` or `formal` forces a register. Each show can override it. |
| Custom instructions | `custom_translation_instructions` | | Added to every translation request (dialect, honorifics, tone). Each show can override it. |
| Content filter | `gemini_safety_filter` | `off` | Gemini's adjustable filters: `off` (films and series contain violence and insults), `only_high`, or Google's `default`. |
| Second-pass review | `enable_reviewer` | off | A reviewer checks every line against the English (meaning, gender, forms of address). One more request per part. |
| Review model | `review_model` | `gemini-flash-lite-latest` | The model of that review. |
| Review threshold | `review_threshold` | `0.7` | Lines the reviewer scores below this are corrected or flagged. |
| Review at most | `review_max_pct` | `0.25` | The largest share of an episode's lines the reviewer may change. |
| Daily budget (USD) | `daily_budget_usd` | `0` (no cap) | Batch API: no new batch is submitted once the day's estimated spend reaches it. |
| Use the Batch API for backlog | `batch_api_enabled` | off | Backlog goes through Google's Batch API: slower, about half the price. |
| Batch window | `batch_window_size` | `200` | Lines per batch request. |
| Batch poll | `batch_poll_seconds` | `120` | How often a submitted batch is checked. |
| Episodes at once | `concurrent_episodes` | `2` | How many episodes translate in parallel. |
| Parts at once | `concurrent_scenes` | `3` | How many parts of one episode go to the model in parallel. |
| Lines per part | `max_lines_per_scene` | `200` | Size of one request when an episode is sent in parts. |
| Temperature, Top-K, Top-P | `temperature`, `top_k`, `top_p` | Google's default | Sampling. Empty = the model's own default. Each show can override them. |
| Translation memory | `tm_enabled` | on | Reuses earlier translations of the same or similar lines. |
| Similar-line threshold | `tm_similarity_threshold` | `0.80` | How similar a remembered line must be to be offered to the model. |
| Exact-match threshold | `tm_exact_match_threshold` | `0.95` | How close a remembered line must be to be reused as it is. |
| Character profiles | `character_profiles_enabled` | on | Who speaks (and their gender) is part of each request. |
| Episode summaries | `episode_summaries_enabled` | on | What happened before is part of each request. |
| Summaries remembered | `episode_summary_window` | `3` | How many earlier episodes' summaries are sent. |
| Translate song lyrics | `translate_lyrics` | on | Openings, endings and inserted songs; karaoke effects stay untouched. |

### Agent CLI

Kept with the runner (`agent_runner.json`; `PUT /api/agent/runner/config`), not in `config.json`.

| Setting | Key | Default | What it does |
| --- | --- | --- | --- |
| Agent CLI | `engine` | `antigravity` | `antigravity` (`agy`), `claude` (Claude Code) or `gemini` (Gemini CLI). |
| Model | `model` | `gemini-3.8-flash-low` | The CLI's model; empty for its own default. |
| Fallback models | `fallback_models` | `claude-sonnet-5-5-low` | Tried in order while the main model's quota is used up. |
| Lanes | `lanes` | `3` | Episodes translated at the same time (1–8). |
| Per show | `per_show` | `2` | At most this many of them from one show, so later episodes still get the story so far. |
| Lines per request | `chunk_lines` | `250` | Longer episodes are split at scene changes. |
| Fix rounds | `fix_rounds` | `2` | Follow-up requests for lines that came back missing or wrong. |
| Prepare a new show first | `bootstrap` | on | One request builds the context guide and glossary before a show's first episode. |
| Second pass (review) | `review` | `fix` | `fix` corrects real errors (unsure ones go to Review), `flag` only flags, `off`. One more request per part. |
| Model for refused lines | `rescue_model` | the default Gemini model | The Gemini API model for lines the CLI refuses (when the Gemini API is the second engine). |

## Spending fewer tokens

Omnisub already avoids the usual waste: a show's shared instructions come first in every request so the provider's
prompt cache serves them, only the glossary terms a part uses are sent, lines found in translation memory are
not translated again, fix rounds resend only the lines that need it, a long glossary is not repeated in every
Gemini API request, and an episode with a subtitle already on disk (from Bazarr, say) costs nothing. On top of that:

| Lever | Where | Trade-off |
| --- | --- | --- |
| Turn the review pass to `flag` or `off` | Agent CLI › Second pass | The review is about one more request per part; it catches gender, forms of address and lines on the wrong cue. |
| Fewer, longer requests | Agent CLI › Lines per request (`chunk_lines`) | Fewer copies of the shared part; very long parts drift more and need more fixing. |
| One fix round | Agent CLI › Fix rounds | Lines still wrong after it are flagged instead of retried. |
| The Batch API for backlogs | `batch_api_enabled` | About half the price; results take minutes to hours. |
| Context caching | `context_cache_enabled` (Advanced) | A long guide and glossary are cached for an hour and billed at Google's reduced rate for cached tokens (plus a small storage fee). |
| Reuse short lines from memory | `tm_exact_reuse_max_words` (Advanced) | "Yes.", "Thank you." and other short lines are reused without a request. |
| Let titles share a universe | Library › select › Universe… | One glossary and guide instead of the same terms in each title's own. |
| Skip what you will not watch | Priority *Ignored*, an `.omnisub-skip` file, *Translate what you watch first* | Nothing is spent on titles nobody opens. |

## Connections

**Settings › Connections**

| Setting | Key | Default | What it does |
| --- | --- | --- | --- |
| Sonarr on | `sonarr_enabled` | off | Sync and import from Sonarr. |
| Sonarr address | `sonarr_url` | `http://localhost:8989` | From inside Docker: `http://host.docker.internal:8989` or the server's address. |
| Sonarr API key | `sonarr_api_key` | | Sonarr › Settings › General. |
| Radarr on, address, API key | `radarr_enabled`, `radarr_url`, `radarr_api_key` | off, `http://localhost:7878` | The same for Radarr. |
| Library sync every | `arr_sync_interval` | `0` (manual) | Minutes between automatic syncs. The Autopilot follows Sonarr/Radarr on its own. |
| Path mappings | `arr_path_mappings` (`path_mappings` is the old name) | none | Sonarr/Radarr path → the path Omnisub sees, e.g. `D:\Media\TV` → `/media/tv`. |
| Plex rescan | `plex_refresh_enabled` | off | Ask Plex to rescan a folder after each subtitle. |
| Plex address, token | `plex_url`, `plex_token` | `http://localhost:32400` | The token is your account's `X-Plex-Token`. |
| Plex path mappings | `plex_path_mappings` | Sonarr's mappings | When Plex sees the media under other paths than Omnisub. |
| Jellyfin rescan, address, API key | `jellyfin_refresh_enabled`, `jellyfin_url`, `jellyfin_api_key` | off, `http://localhost:8096` | Jellyfin › Dashboard › API Keys. |
| Emby rescan, address, API key | `emby_refresh_enabled`, `emby_url`, `emby_api_key` | off, `http://localhost:8096` | Emby › Settings › API Keys. |
| Only use mapped folders | `strict_media_roots` | off | Omnisub reads, writes and probes media only inside the *On this machine* folders of your path mappings, and refuses webhooks for anything else. Every library folder then needs a mapping (one with the same path on both sides will do), and links that lead out of it are refused. A whole drive (`Z:\`) does not count as a folder for exports. |
| Webhook token | `webhook_secret` | generated | The token in every webhook URL (Sonarr, Radarr, playback). Webhooks without it are refused. |
| OpenSubtitles API key | `opensubtitles_api_key` | | Lets a show's page search OpenSubtitles for a missing English source. |

## Subtitles

**Settings › Subtitles**

| Setting | Key | Default | What it does |
| --- | --- | --- | --- |
| Language code in file names | `subtitle_lang_style` | `iso639_1` | `iso639_1` writes `Show.S01E01.el.srt`, `iso639_2b` `.gre.srt`, `iso639_2t` `.ell.srt`. All three are recognised, so changing it never translates again; Omnisub renames its own files at their next export. |
| Extract embedded subtitles | `embedded_extraction_enabled` | on | Use the English track inside a video when there is no subtitle file. |
| Extractions at once | `embedded_extraction_concurrency` | `1` | Extraction reads the whole video; more than one slows each down. |
| Tracks to rank last | `embedded_deprioritize_keywords` | `signs, songs, …` | Words in a track title that make it the last choice (never excluded). |
| ffmpeg location | `ffmpeg_path` | PATH | The ffmpeg executable or its folder (the Docker image has it). |
| Conform to reading limits | `conformance_enabled` | off | Re-wraps lines that are too long or too fast to read, in the exported file only. |
| Characters per line | `max_chars_per_line` | `42` | |
| Lines per cue | `max_lines` | `2` | |
| Characters per second | `max_cps` | `17.0` | |
| Shorten over-fast lines | `condense_enabled` | off | Asks the model to condense cues that stay too fast to read. |
| Clean the English source | `source_clean_enabled` | on | Removes clutter before translating. |
| Remove hearing-impaired notes | `strip_sdh` | on | `[door creaks]`, speaker labels. |
| Keep italics | `preserve_italics` | on | |
| Merge split lines | `merge_split_cues` | on | Joins one sentence split over several cues. |
| SubtitleEdit location | `subtitle_edit_path` | PATH | Windows: SubtitleEdit for its "Fix common errors". Not in the Docker image. |
| Apply SubtitleEdit fixes | `apply_subtitle_edit_fixes` | off | Run it on every exported subtitle. |

## Automation

**Settings › Automation**

| Setting | Key | Default | What it does |
| --- | --- | --- | --- |
| Autopilot on | `autopilot_enabled` | off | Translates what Sonarr and Radarr import. Switching it on records `autopilot_enabled_at`: only later imports count as new. |
| Wait for Bazarr | `autopilot_grace_minutes` | `5` | Minutes after an import before Omnisub acts, so Bazarr can fetch an existing subtitle first. |
| Check Sonarr/Radarr every | `autopilot_poll_seconds` | `60` | History polling (webhooks are faster). |
| Full check every | `autopilot_reconcile_hours` | `6` | Compares the whole library with what the Autopilot knows. |
| Backlog | `autopilot_backlog_mode` | `off` | Also translate older titles: `newest` or `oldest` first. |
| Backlog per day | `autopilot_backlog_daily_limit` | `20` | |
| An embedded track counts | `autopilot_count_embedded_greek` | on | A target-language track inside the video counts as a subtitle. |
| Skip media already in the target language | `autopilot_skip_original_greek` | on | A show whose original language is the target is left alone (also for playback). |
| Only monitored | `autopilot_monitored_only` | on | |
| Never overwrite other subtitles | `autopilot_protect_foreign_subs` | on | A target-language file Omnisub did not write is never replaced. |
| Repair other tools' Greek encoding | `autopilot_repair_foreign_encoding` | on | Greek only: fixes mojibake in place after a backup. |
| Skip tags | `autopilot_skip_tags` | `omnisub-skip` | Sonarr/Radarr tags that keep a title away. An `.omnisub-skip` file in a show's, season's or movie's folder does the same. |
| Translate what people start watching | `playback_queue_enabled` | off | The episode being watched and the next ones go to the front of the queue. Needs a [playback webhook](#playback-webhooks). |
| Episodes after the one being watched | `playback_queue_ahead` | `1` | `0`–`3`. |
| Off-peak window | `worker_schedule_enabled`, `worker_window_start`, `worker_window_end` | off, `01:00`–`08:00` | Automatic work runs only inside the window. |
| Allowed outside the window | `worker_schedule_priority_cutoff` | `1` | Work at least this urgent (a Translate button) still runs outside it. |
| Discord webhook | `discord_webhook_url` | | Finished and failed translations, a reached quota, the daily digest. |
| Webhook URL | `notify_webhook_url` | | The same events to a webhook of your own. |
| Format | `notify_webhook_format` | `json` | `json`: `{"event", "title", "message", "details", ...}` for Gotify, Home Assistant, n8n. `text`: plain text with a `Title` header for ntfy. |
| Report every finished episode | `autopilot_notify_success` | off | |
| Daily digest at | `autopilot_digest_hour` | `9` | Local hour; `-1` = off. |

## Security

**Settings › Security** (the login itself is changed there, not through `/api/settings`)

| Setting | Key | Default | What it does |
| --- | --- | --- | --- |
| Not for local addresses | `auth_local_bypass` | off | Devices on your network that connect directly need no login. Leave it off in Docker Desktop and rootless Docker, where every visitor can look local. |
| API key | `api_key` | generated | For scripts and tools (`X-Api-Key`). Regenerate it from the login form. |

## General

**Settings › General**

| Setting | Key | Default | What it does |
| --- | --- | --- | --- |
| Translate into | `default_target_language` | chosen in the wizard | The language of new shows; each show can change it and add more. |
| Most episodes in one request | `on_demand_max_episodes` | `30` | Caps what one on-demand API request (docs/on-demand-api.md) may queue. |
| URL base | `url_base` | `` | The path a reverse proxy serves Omnisub under, e.g. `/omnisub`. Restart to apply. |
| Trusted proxies | `trusted_proxies` | `127.0.0.1` | Whose `X-Forwarded-For` is believed. Restart to apply. |
| Allowed origins | `cors_allow_origins` | the app only | Other web origins allowed to call the API from a browser. |

## System › Updates

| Setting | Key | Default | What it does |
| --- | --- | --- | --- |
| Install updates when idle | `auto_update_enabled` | off | Windows/source installs: install a new version once nothing is in progress. Docker updates by pulling the image. |
| Check every | `auto_update_interval_hours` | `6` | |
| Channel | `update_channel` | `auto` | `releases`, `main` (every change), or `auto` (releases once there are any). |
| GitHub push webhook | `github_webhook_enabled`, `github_webhook_secret` | on, none | Lets a push announce an update; refused without the secret. |

## Advanced

No field in the app. Change them through `POST /api/settings` only when you know why.

| Key | Default | What it does |
| --- | --- | --- |
| `setup_completed` | `false` | The setup wizard has been finished or closed. |
| `arr_source_language` | `en` | Always English: Omnisub translates from English only. |
| `ai_provider`, `default_local_model`, `sequential_scenes` | `cloud`, `local`, off | The older local-model lane. |
| `agent_runner_autostart` | on | The agent runner starts with the server when the engine is `agent`. |
| `agent_claim_ttl_hours` | `12` | An agent's claim on an episode with no activity for this long goes back to the queue. |
| `export_retry_concurrency` | `2` | Parallel retries of exports that failed (an unreachable share). |
| `adaptive_concurrency_enabled`, `concurrency_max` | off, `6` | Let parallelism grow while the API keeps up. |
| `context_cache_enabled`, `context_cache_ttl_seconds` | on, `3600` | Gemini explicit context caching. |
| `batch_cache_ttl_seconds`, `batch_cache_expiry_margin_seconds`, `batch_cache_min_items` | `14400`, `3600`, `2` | Gemini Batch API explicit context cache TTL floor, minimum remaining expiry margin, and minimum queued items per `(project, lang, model)` group before creating a new cache. |
| `job_retention_seconds`, `job_registry_max` | `1800`, `500` | How long finished jobs stay in memory. |
| `daily_limit_recheck_minutes` | `30` | How often an exhausted model's quota is probed. |
| `structured_output_enabled` | on | Ask Gemini for JSON answers. |
| `scene_lookahead_lines` | `2` | English lines after a part sent as context. |
| `episode_request_mode`, `whole_episode_max_cues` | `auto`, `1200` | Whole-episode requests up to this size, parts above it (`whole`, `scenes` force one). |
| `thinking_budgets` | per role | Thinking tokens per kind of request (`0` = off). |
| `tm_exact_reuse_max_words`, `tm_exact_reuse_require_same_speaker` | `6`, off | When a remembered short line is reused without asking the model. |
| `morphology_normalization`, `morphology_stemming` | on, on | Greek-aware glossary matching. |
| `intra_episode_reconcile_enabled`, `intra_episode_reconcile_strict`, `reconcile_min_freq`, `reconcile_max_lines`, `reconcile_max_terms`, `reconcile_max_occurrences_per_term`, `reconcile_prompt_token_budget` | on, off, `2`, `30`, `15`, `12`, `4000` | Make repeated names and phrases consistent within an episode, with candidate and prompt token caps; whole-episode single-call runs skip the ledger by default unless `intra_episode_reconcile_strict` is enabled (which also audits verified glossary terms). |
| `missing_fallback_max_lines`, `atomic_failure_threshold` | `50`, `0.20` | Line-by-line fallback for lines a request lost. |
| `incremental_retranslate_enabled`, `incremental_min_unchanged_ratio` | on, `0.5` | When the English changes a little, translate only the changed lines. |
| `incremental_save_throttle_seconds` | `8.0` | How often progress is written during a translation. |
| `glossary_enforce_enabled`, `repair_pass_enabled`, `script_guard_enabled` | on | Quality checks after translating: glossary use, a repair round, letters of the wrong alphabet. |
| `review_episode_sample_pct` | `1.0` | Share of episodes the reviewer runs on. |
| `source_echo_enabled` | off | Ask the model to echo each English line's start, to catch misalignment (more tokens). |
| `debug_save_llm_responses` | off | Keep every model answer in the episode's `debug/` folder. |
| `new_terms_suggest_enabled` | on | Collect new glossary terms the model notices. |
| `glossary_stage_batch_threshold` | `25` | Staged glossary terms accumulated before flushing into the project glossary and invalidating the context cache while more episodes remain queued. |
| `glossary_harvest_max_terms` | `150` | Maximum existing glossary terms before automatic post-episode term harvesting is skipped (`0` or negative disables the cap; manual harvesting is always uncapped). |
| `autopilot_extract_embedded_target` | on | Extract an embedded target-language text track directly as a sidecar subtitle instead of translating with AI. |
| `autopilot_archive_resync_enabled` | on | Restore and resync an archived target-language subtitle when a video is upgraded or re-downloaded. |
| `batch_poll_max_consecutive_errors`, `batch_max_wait_seconds`, `batch_io_concurrency` | `5`, `28800`, `4` | Batch API guardrails and parallelism: consecutive poll failures before re-pending, maximum wall-clock wait per batch job (seconds; the job is then cancelled and its episodes go back to the queue), and max concurrent local planning/export tasks per window. |

## Playback webhooks

Turn on **Settings › Automation › When someone starts watching**, then point one of these at the URL shown in
**Settings › Connections › Webhooks** (it carries your webhook token). Omnisub must reach the same library: the show
is matched by title (or TVDB id where the server sends one), so it needs to be in Omnisub's library already.

**Plex** (needs Plex Pass): Plex Web › Settings › Webhooks › Add Webhook, paste the Plex URL. Plex sends every
event; Omnisub acts on play and resume only.

**Tautulli** (works without Plex Pass): Settings › Notification Agents › Add › Webhook. URL: the Tautulli URL,
method POST. Triggers: Playback Start. Data › Playback Start, JSON body:

```json
{"event": "playback.start", "media_type": "{media_type}", "show_name": "{show_name}",
 "season_num": "{season_num}", "episode_num": "{episode_num}", "title": "{title}", "year": "{year}",
 "thetvdb_id": "{thetvdb_id}", "themoviedb_id": "{themoviedb_id}", "imdb_id": "{imdb_id}"}
```

**Jellyfin**: install the Webhook plugin (Dashboard › Plugins › Catalog), then Dashboard › Webhook › Add Generic
Destination. URL: the Jellyfin URL. Notification type: Playback Start. Item types: Episodes, Movies. Template:

```json
{"NotificationType": "{{NotificationType}}", "ItemType": "{{ItemType}}", "SeriesName": "{{SeriesName}}",
 "SeasonNumber": "{{SeasonNumber}}", "EpisodeNumber": "{{EpisodeNumber}}", "Name": "{{Name}}",
 "Year": "{{Year}}", "Provider_tvdb": "{{Provider_tvdb}}", "Provider_tmdb": "{{Provider_tmdb}}"}
```

**Emby** (needs Emby Premiere): Settings › Webhooks › Add Webhook, URL: the Emby URL, events: Playback Start. Emby
sends its own JSON; nothing else to set.

Don't connect two of them to the same library: each would report the same playback (Omnisub counts it once per
episode within ten minutes, but there is no reason to send it twice).

## Two engines

Omnisub can translate with an agent CLI (Antigravity `agy`, Claude Code or the Gemini CLI, signed in on the server;
it uses that account's plan) and with the Gemini API (your key; free tier or pay per use). **Settings › Translation**
picks the first engine and what the other one does:

| The other engine | What happens |
| --- | --- |
| Off | Only the first engine translates. Lines the agent CLI refuses go to another model family of the same CLI, or stay untranslated and show up in the episode audit. |
| Refused lines (default) | The other engine translates only what the first refuses or leaves out. Agent CLI first: lines its safety filter refuses go to the Gemini API at the end of the episode. Gemini API first: lines it still has not translated after its own repair passes go to the agent CLI before the episode is saved. |
| Standby | As above, and the other engine takes whole episodes while the first cannot translate: the agent CLI's runner is stopped, the CLI is signed out, or every model is paused for quota; the Gemini API has no key or its daily limit is used up. An episode the runner gives up on goes to the Gemini API instead of being marked failed, and one waiting for the Gemini API's daily limit goes to the agent CLI. |
| Both at once | Both engines take episodes from the queue at the same time: more throughput, each with its own limits (runner lanes, episodes at once). |

The runner keeps an episode it has started (its workspace holds the work so far). "Pause translations" pauses both
engines. Context guides, glossaries, summaries and single-line requests use the first engine.

