"""Reading an agent's work file, checking it and ingesting it: validation, Script Guard, Translation Memory, summary, export, queue completion.

Part of the agent task service (services/agent_task_service.py): ``AgentTaskService`` inherits this mixin.
Moved here unchanged from that module; ``self`` is the service.
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from utils import storage
from utils.translation_queue import TranslationQueue, KIND_TRANSLATION
from utils.language_codes import to_code
from utils.episode_summaries import EpisodeSummaryManager
from services import agent_workspace as aw
from services.tm_policy import writeback_filtered_translations
from services.unit_finalizer import finalize_units, finalizer_options, flag_cue
from services.agent_tasks.common import logger, _LEGACY_OUTPUTS, _ACTIVE, _now, _options, cli_command


class SubmissionMixin:
    def parse_agent_translation(self, content: str, expected_count: int) -> List[str]:
        """Flexibly parse translations from SRT, ASS, numbered lines or JSON (legacy outputs)."""
        stripped = (content or "").strip()
        if not stripped:
            return []
        stripped = re.sub(r'^\s*```[a-zA-Z0-9_\-]*\s*\r?\n', '', stripped)
        stripped = re.sub(r'\r?\n\s*```\s*$', '', stripped).strip()
        if not stripped:
            return []

        def fit(res: List[str]) -> List[str]:
            if len(res) == expected_count:
                return res
            if abs(len(res) - expected_count) <= 5:
                return (res + [""] * (expected_count - len(res)))[:expected_count]
            return []

        if "[Events]" in stripped or "[Script Info]" in stripped:
            try:
                from utils.ass_parser import parse_ass
                parsed = parse_ass(stripped)
                if parsed:
                    return fit([c.get("translated", "") or c.get("original", "").strip() for c in parsed])
            except Exception:
                pass
            return []

        if stripped.startswith("[") or stripped.startswith("{"):
            try:
                data = json.loads(stripped)
                lines_data = (data.get("lines") or data.get("translations") or []) if isinstance(data, dict) else data
                if not isinstance(lines_data, list) or not lines_data:
                    return []

                index_keys = ("i", "index", "line", "line_number")
                text_keys = ("t", "text", "translation", "target")

                def _extract_text(lowered: Dict[str, Any]) -> str:
                    for key in text_keys:
                        val = lowered.get(key)
                        if val is not None:
                            s = str(val)
                            if s:
                                return s
                    return ""

                def _extract_index(lowered: Dict[str, Any]) -> Optional[int]:
                    for key in index_keys:
                        if key in lowered and lowered[key] is not None:
                            raw = lowered[key]
                            if isinstance(raw, bool):
                                return None
                            if isinstance(raw, int):
                                return raw
                            if isinstance(raw, str):
                                try:
                                    return int(raw.strip())
                                except ValueError:
                                    return None
                            return None
                    return None

                has_index_key = any(
                    isinstance(it, dict) and any(str(k).lower() in index_keys for k in it)
                    for it in lines_data
                )
                if has_index_key:
                    if expected_count <= 0:
                        return []
                    res = [""] * expected_count
                    seen: set[int] = set()
                    for it in lines_data:
                        if not isinstance(it, dict):
                            continue
                        lowered = {str(k).lower(): v for k, v in it.items()}
                        idx = _extract_index(lowered)
                        if idx is None or not (1 <= idx <= expected_count):
                            continue
                        if idx in seen:
                            res[idx - 1] = ""
                            continue
                        seen.add(idx)
                        res[idx - 1] = _extract_text(lowered)
                    return res if any(res) else []

                if len(lines_data) != expected_count:
                    return []
                res = []
                for it in lines_data:
                    if isinstance(it, str):
                        res.append(it)
                    elif isinstance(it, dict):
                        lowered = {str(k).lower(): v for k, v in it.items()}
                        res.append(_extract_text(lowered))
                    else:
                        return []
                return res if len(res) == expected_count else []
            except Exception:
                return []

        parsed, _ = aw.parse_work_file(stripped)
        non_empty = [l for l in stripped.splitlines() if l.strip()]
        numbered = sum(1 for l in non_empty if aw._NUMBERED.match(l))
        if parsed and (numbered == len(non_empty) or (numbered >= 2 and numbered / max(1, len(non_empty)) >= 0.3)
                       or (numbered >= 1 and len(non_empty) <= 3)):
            max_idx = max(max(parsed), expected_count)
            res = [""] * max_idx
            for idx, text in parsed.items():
                if 1 <= idx <= max_idx:
                    res[idx - 1] = text
            return res[:expected_count] if expected_count > 0 else res

        if "-->" in stripped:
            try:
                from utils.srt_parser import parse_srt
                parsed_cues = parse_srt(stripped)
                if parsed_cues:
                    return fit([c.get("original", "").strip() for c in parsed_cues])
            except Exception:
                pass
            return []

        plain = [l.strip() for l in stripped.splitlines() if l.strip()]
        return (plain + [""] * max(0, expected_count - len(plain)))[:expected_count]

    def _load_task(self, task_id: str):
        folder = self._find_task_folder(task_id)
        if not folder:
            return None, None, None, {"success": False, "status": "not_found", "message": f"Task '{task_id}' not found."}
        manifest = self._read_manifest(folder)
        if manifest.get("plan_version") != aw.PLAN_VERSION or not (folder / aw.PLAN_FILE).is_file():
            return folder, manifest, None, {
                "success": False, "status": "legacy_workspace",
                "message": (f"Task '{task_id}' uses the old workspace format. Release it with "
                            f"`{cli_command('release', task_id)}` and claim it again with `{cli_command('next')}`.")}
        plan = json.loads((folder / aw.PLAN_FILE).read_text(encoding="utf-8"))
        return folder, manifest, plan, None

    def _read_translations(self, folder: Path, units: List[aw.Unit], content: Optional[str]) -> Dict[int, str]:
        """Parse the agent's text: the work file, or a supplied file/content, falling
        back to a legacy output file (SRT/JSON/numbered, one entry per unit)."""
        work_text = content if content is not None else (folder / aw.WORK_FILE).read_text(encoding="utf-8")
        translations, _ = aw.parse_work_file(work_text)
        code_ok = sum(1 for u in units if (translations.get(u.id) or "").strip() and translations[u.id].strip() != u.text.strip())
        if code_ok >= max(1, len(units) // 2):
            return translations
        candidates = [work_text] if content is not None else []
        candidates += [(folder / n).read_text(encoding="utf-8") for n in _LEGACY_OUTPUTS if (folder / n).is_file()]
        for text in candidates:
            lines = self.parse_agent_translation(text, len(units))
            if lines and sum(1 for l in lines if l.strip()) > code_ok:
                return {u.id: lines[i] for i, u in enumerate(units) if i < len(lines)}
        return translations

    def check_task(self, task_id: str, file_path_or_content: Optional[str] = None) -> Dict[str, Any]:
        """Validate a workspace without changing anything."""
        folder, manifest, plan, err = self._load_task(task_id)
        if err:
            return err
        units = aw.units_from_plan(plan)
        content = self._resolve_content(file_path_or_content, allow_file_path=True, allowed_dir=folder)
        translations = self._read_translations(folder, units, content)
        proj_meta = storage.load_project_metadata(manifest["project_name"]) or {}
        report = aw.validate(units, translations, manifest.get("target_code") or "el",
                             proj_meta.get("glossary"), manifest.get("target_language", "Greek"),
                             vocab=self._vocab(manifest["project_name"]))
        problems = aw.describe_problems(report, units, translations)
        advisories = aw.describe_advisories(report, units)
        message = problems or f"All {report['total']} lines translated — ready to submit."
        return {
            "success": True,
            "status": "ready" if report["ok"] else "incomplete",
            "task_id": task_id,
            "project_name": manifest["project_name"],
            "episode_name": manifest["episode_name"],
            "report": report,
            "message": message + (f"\n{advisories}" if advisories else ""),
            "new_terms_ready": self._terms_file_count(folder),
            "summary_ready": bool((folder / aw.SUMMARY_FILE).is_file() and (folder / aw.SUMMARY_FILE).read_text(encoding="utf-8").strip()),
        }

    @staticmethod
    def _resolve_content(
        file_path_or_content: Optional[str],
        *,
        allow_file_path: bool = False,
        allowed_dir: Optional[Any] = None,
    ) -> Optional[str]:
        if not file_path_or_content or not isinstance(file_path_or_content, str):
            return None
        if not allow_file_path:
            return file_path_or_content if file_path_or_content.strip() else None
        try:
            if len(file_path_or_content) < 1024 and "\n" not in file_path_or_content:
                p = Path(file_path_or_content)
                if p.is_file():
                    real_p = p.resolve()
                    name_lower = real_p.name.lower()
                    if name_lower in ("config.json", ".env") or name_lower.endswith((".db", ".env", ".sqlite", ".key", ".pem")):
                        return file_path_or_content if file_path_or_content.strip() else None

                    import tempfile
                    allowed = False
                    if allowed_dir:
                        try:
                            if real_p.is_relative_to(Path(allowed_dir).resolve()):
                                allowed = True
                        except Exception:
                            pass
                    else:
                        try:
                            temp_dir = Path(tempfile.gettempdir()).resolve()
                            if real_p.is_relative_to(temp_dir):
                                allowed = True
                        except Exception:
                            pass
                        if not allowed:
                            try:
                                from utils import storage
                                proj_dir = Path(storage.PROJECTS_DIR).resolve()
                                if real_p.is_relative_to(proj_dir) and "agent_workspace" in real_p.parts:
                                    allowed = True
                            except Exception:
                                pass

                    if allowed:
                        return real_p.read_text(encoding="utf-8-sig")
        except OSError:
            pass
        return file_path_or_content if file_path_or_content.strip() else None

    @staticmethod
    def _export(project_name: str, episode_name: str, cues: List[Dict[str, Any]], overwrite: bool = False) -> Optional[str]:
        """Write the subtitle next to the video. ``overwrite``: the person asked to replace the file there even if
        Omnisub did not write it (otherwise a foreign subtitle is protected)."""
        try:
            from services.translation.export_formatter import auto_export_translated_subtitle
            ep_meta = storage.load_episode_metadata(project_name, episode_name) or {}
            exported = auto_export_translated_subtitle(project_name, episode_name, cues, ep_meta, force=overwrite)
            if exported:
                ep_meta = storage.load_episode_metadata(project_name, episode_name) or ep_meta
                ep_meta["arr_translated_from_fingerprint"] = ep_meta.get("arr_sub_fingerprint")
                storage.save_episode_metadata(project_name, episode_name, ep_meta, update_stats=False)
            return exported
        except Exception as e:
            logger.warning(f"Export failed for {project_name}/{episode_name}: {e}")
            return None

    @staticmethod
    def _why_not_exported(project_name: str, episode_name: str, is_primary: bool) -> str:
        """Why an ingested translation was not written next to the video, for the log and the result."""
        if not is_primary:
            return "not exported: only the main language is written next to the video"
        meta = storage.load_episode_metadata(project_name, episode_name) or {}
        warning = str(meta.get("translation_warning") or "")
        if warning.startswith("Not exported:"):
            return ("not exported: a subtitle Omnisub did not write is already next to the video "
                    "(Translate with “Replace the subtitle file next to the video” to replace it)")
        if warning.startswith("Export scheduled for retry"):
            return "not exported yet: the media folder could not be written; it is tried again"
        if not meta.get("arr_media_path"):
            return "not exported: no video file is linked to this episode"
        return "not exported (media folder unreachable)"

    def _finalize(self, project_name: str, units: List[aw.Unit], translations: Dict[int, str], target_code: str,
                  target_name: str) -> Tuple[Dict[int, str], Dict[int, List[str]]]:
        """The deterministic last pass over what was translated (services/unit_finalizer.py): ``(texts, issues)`` by
        unit id. It must never cost a finished translation: on an error the texts go on as they are."""
        known = {u.id: u.text for u in units}
        texts = {n: t for n, t in translations.items() if n in known}
        try:
            meta = storage.load_resolved_project_metadata(project_name) or storage.load_project_metadata(project_name)
            return finalize_units(known, texts, target_code, target_name, **finalizer_options(
                meta, storage.load_global_config() or {}, vocab=self._vocab(project_name)))
        except Exception as exc:
            logger.warning(f"The final checks of {project_name} were skipped: {exc}")
            return texts, {}

    @staticmethod
    def _flag_units(cues: List[Dict[str, Any]], units: List[aw.Unit], translations: Dict[int, str],
                    issues: Dict[int, List[str]]) -> None:
        """What the last pass found, as review flags on the cues of each translated unit."""
        for u in units:
            if u.id in issues or (translations.get(u.id) or "").strip():
                for ci in u.cues:
                    if ci < len(cues):
                        flag_cue(cues[ci], issues.get(u.id))

    def persist_partial_progress(self, task_id: str) -> Dict[str, Any]:
        """Persist verified translated units from an incomplete workspace to episode storage before release.

        Validates ``aw.plan_matches(cues, plan)`` so stale workspaces never overwrite edited or re-imported
        episodes. Only verified translations (non-empty, not untranslated/English, not misaligned/misplaced)
        are written. Never marks the episode complete, exports subtitles, runs TM writeback, or writes
        glossary, context guide, or summary artifacts.
        """
        folder, manifest, plan, err = self._load_task(task_id)
        if err:
            return {**err, "saved_units": 0, "saved_cues": 0}
        status = manifest.get("status")
        if status in ("completed", "cancelled", "expired", "released"):
            return {"success": False, "status": status, "task_id": task_id, "saved_units": 0, "saved_cues": 0}
        queue_id = manifest.get("queue_id")
        if queue_id:
            row = TranslationQueue().get_item(queue_id)
            if row is None or row.get("status") == "cancelled":
                return {"success": False, "status": "cancelled", "task_id": task_id, "saved_units": 0, "saved_cues": 0}

        project_name, episode_name = manifest["project_name"], manifest["episode_name"]
        target_name = manifest.get("target_language", "Greek")
        target_code = manifest.get("target_code") or to_code(target_name)
        is_primary = manifest.get("is_primary", True)
        work_path = folder / aw.WORK_FILE
        if not work_path.is_file():
            return {"success": False, "status": "no_work_file", "task_id": task_id, "saved_units": 0, "saved_cues": 0}

        units = aw.units_from_plan(plan)
        translations, _ = aw.parse_work_file(work_path.read_text(encoding="utf-8"))
        valid_translations: Dict[int, str] = {}
        for u in units:
            text = (translations.get(u.id) or "").strip()
            if text and not aw.looks_untranslated(u.text, text, target_code):
                valid_translations[u.id] = text
        if valid_translations:
            misplaced_ids = {m["id"] for m in aw.misplaced_lines(units, valid_translations, target_code)}
            for mid in misplaced_ids:
                valid_translations.pop(mid, None)
        if not valid_translations:
            return {"success": True, "status": "nothing_to_save", "task_id": task_id, "saved_units": 0, "saved_cues": 0}

        cues = storage.load_episode_data(project_name, episode_name) or []
        from utils.ass_parser import refresh_passthrough
        refresh_passthrough(cues)
        if not aw.plan_matches(cues, plan):
            logger.warning(f"Skipping partial persistence for {project_name}/{episode_name}: episode cues changed since claim.")
            return {"success": False, "status": "episode_changed", "task_id": task_id, "saved_units": 0, "saved_cues": 0}

        for i, cue in enumerate(cues):
            cue.setdefault("id", str(cue.get("index", i + 1)))
            if "timecode" not in cue:
                cue["timecode"] = f"{cue.get('start', '00:00:00,000')} --> {cue.get('end', '00:00:00,000')}"
        valid_translations, issues = self._finalize(project_name, units, valid_translations, target_code, target_name)
        valid_translations = {n: t for n, t in valid_translations.items() if t}
        written = aw.apply_translations(cues, units, valid_translations, target_code, is_primary)
        self._flag_units(cues, units, valid_translations, {n: i for n, i in issues.items() if n in valid_translations})
        if written <= 0:
            return {"success": True, "status": "nothing_to_save", "task_id": task_id, "saved_units": 0, "saved_cues": 0}
        storage.save_episode(project_name, episode_name, cues)

        if queue_id:
            self._set_item_options(queue_id, partial_progress=True, mode="gaps")
        manifest.update(partial_saved_units=len(valid_translations), partial_saved_cues=written)
        self._write_manifest(folder, manifest)
        logger.info(
            f"Persisted partial progress for {project_name}/{episode_name} ({task_id}): "
            f"{len(valid_translations)} unit(s), {written} cue(s)."
        )
        return {
            "success": True,
            "status": "partial_saved",
            "task_id": task_id,
            "saved_units": len(valid_translations),
            "saved_cues": written,
        }

    def submit_task_result(
        self,
        task_id: str,
        file_path_or_content: Optional[str] = None,
        context_guide: Optional[str] = None,
        new_terms: Optional[Any] = None,
        episode_summary: Optional[str] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Validate and ingest an agent's translation, then post-process and export.

        Nothing is written unless the work file passes validation (every line
        translated, no more than 1% still in the source language) — ``force``
        accepts it anyway. Resubmitting a completed task is a no-op.
        """
        folder, manifest, plan, err = self._load_task(task_id)
        if err:
            return err
        project_name, episode_name = manifest["project_name"], manifest["episode_name"]
        queue_id = manifest.get("queue_id")
        target_name = manifest.get("target_language", "Greek")
        target_code = manifest.get("target_code") or to_code(target_name)
        is_primary = manifest.get("is_primary", True)
        if manifest.get("status") == "completed":
            return {"success": True, "status": "already_completed", "task_id": task_id,
                    "project_name": project_name, "episode_name": episode_name,
                    "message": f"Task '{task_id}' was already submitted."}
        if manifest.get("status") in ("cancelled", "expired"):
            return {"success": False, "status": manifest["status"], "task_id": task_id,
                    "message": f"Task '{task_id}' was {manifest['status']}; claim the episode again with `{cli_command('next')}`."}
        overwrite = False
        disable_tm = bool(manifest.get("disable_tm", False))
        if queue_id:
            row = TranslationQueue().get_item(queue_id)
            row_opts = _options(row) if row else {}
            overwrite = bool(row_opts.get("overwrite"))
            disable_tm = disable_tm or bool(row_opts.get("disable_tm", False))
            if row is None or row.get("status") == "cancelled":
                # Cancelled (or removed with "Clear the queue") while it was being translated: nothing is saved,
                # and the row is not brought back as completed.
                manifest.update(status="cancelled", cancelled_at=_now())
                self._write_manifest(folder, manifest)
                return {"success": False, "status": "cancelled", "task_id": task_id,
                        "project_name": project_name, "episode_name": episode_name,
                        "message": f"{project_name} {episode_name} was cancelled while it was being translated; "
                                   f"nothing was saved."}

        units = aw.units_from_plan(plan)
        translations = self._read_translations(folder, units, self._resolve_content(file_path_or_content, allow_file_path=True, allowed_dir=folder))
        proj_meta = storage.load_project_metadata(project_name) or {}
        report = aw.validate(units, translations, target_code, proj_meta.get("glossary"), target_name,
                             vocab=self._vocab(project_name))
        if not report["ok"] and not force:
            return {"success": False, "status": "validation_failed", "task_id": task_id,
                    "project_name": project_name, "episode_name": episode_name, "report": report,
                    "message": aw.describe_problems(report, units, translations)
                    + f"\nFix these lines in {aw.WORK_FILE} and submit again"
                    + " (`--force` accepts them as they are)."}

        cues = storage.load_episode_data(project_name, episode_name) or []
        from utils.ass_parser import refresh_passthrough
        refresh_passthrough(cues)
        if not aw.plan_matches(cues, plan):
            return {"success": False, "status": "episode_changed", "task_id": task_id,
                    "message": (f"The source subtitle of {project_name} {episode_name} changed since this task was "
                                f"claimed. Release it (`{cli_command('release', task_id)}`) and claim it again.")}

        for i, cue in enumerate(cues):
            # Hand-made/imported cue lists may lack the fields the exporters index by.
            cue.setdefault("id", str(cue.get("index", i + 1)))
            if "timecode" not in cue:
                cue["timecode"] = f"{cue.get('start', '00:00:00,000')} --> {cue.get('end', '00:00:00,000')}"
        # After the reviewer's corrections (they are in the work file), before the cues and the Translation Memory.
        translations, issues = self._finalize(project_name, units, translations, target_code, target_name)
        written = aw.apply_translations(cues, units, translations, target_code, is_primary)
        reviewed = aw.apply_review(cues, units, folder)
        self._flag_units(cues, units, translations, issues)
        needs_review_count = sum(1 for cue in cues if cue.get("needs_review"))
        storage.save_episode(project_name, episode_name, cues)

        # Translation Memory: filtered writeback (duplicate or short lines only).
        tm_wb = writeback_filtered_translations(
            cues,
            project_name=project_name,
            episode_name=episode_name,
            target_code=target_code,
            is_primary=is_primary,
            config=storage.load_global_config() or {},
            disable_tm=disable_tm,
        )
        tm_pairs = tm_wb.stored_count
        if tm_wb.error:
            logger.warning(f"Failed to harvest Translation Memory: {tm_wb.error}")

        if new_terms or (folder / aw.TERMS_FILE).is_file():
            self._vocab(project_name)  # reads the episodes, so not under the project lock; kept for _merge_terms
        with storage.get_project_lock(project_name):
            # Song lyrics memory: store translated lyrics for reuse across episodes
            try:
                from utils.ass_parser import record_song_lyrics_memory
                pmeta = storage.load_project_metadata(project_name) or {}
                if record_song_lyrics_memory(cues, pmeta, target_code, is_primary=is_primary):
                    storage.save_project_metadata(project_name, pmeta)
            except Exception as e:
                logger.warning(f"Failed to record song lyrics memory: {e}")

            # Context guide
            context_guide_updated = False
            guide = context_guide or self._extract_context_guide(
                (folder / aw.GUIDE_FILE).read_text(encoding="utf-8") if (folder / aw.GUIDE_FILE).is_file() else "", project_name)
            if guide:
                context_guide_updated = self.save_context_guide(project_name, guide)

            # Glossary
            terms_raw = new_terms
            if not terms_raw and (folder / aw.TERMS_FILE).is_file():
                try:
                    terms_raw = json.loads((folder / aw.TERMS_FILE).read_text(encoding="utf-8") or "[]")
                except Exception as e:
                    logger.warning(f"Could not parse {aw.TERMS_FILE} in {folder}: {e}")
            terms = self._merge_terms(project_name, terms_raw, target_code) if terms_raw else {"added": 0, "updated": 0, "conflicts": []}

            # Episode summary
            summary_saved = False
            summary = (episode_summary or "").strip()
            if not summary and (folder / aw.SUMMARY_FILE).is_file():
                summary = (folder / aw.SUMMARY_FILE).read_text(encoding="utf-8").strip()
            if summary:
                try:
                    EpisodeSummaryManager(project_name).save_summary(episode_name, summary)
                    summary_saved = True
                except Exception as e:
                    logger.warning(f"Failed to save episode summary: {e}")

        # Export (primary language: next to the video, named after the current video file)
        exported_path = None
        if is_primary:
            exported_path = (self._export(project_name, episode_name, cues, overwrite=True) if overwrite
                             else self._export(project_name, episode_name, cues))
        export_note = None if exported_path else self._why_not_exported(project_name, episode_name, is_primary)

        ep_meta = storage.load_episode_metadata(project_name, episode_name) or {}
        ep_meta.update(translated=True, translation_status="completed", last_translated_at=_now(),
                       translation_source="agent", agent_task_id=task_id)
        remaining = aw.build_units(cues, target_code, is_primary, full=False, project_meta=proj_meta)[1]
        ep_meta["translation_gaps"] = {**aw.translation_gaps(remaining), "checked_at": _now()}
        storage.save_episode_metadata(project_name, episode_name, ep_meta)

        log = [f"Agent {task_id}: {report['total'] - len(report['missing'])}/{report['total']} lines translated ({written} cues).",
               f"Translation Memory: {tm_pairs} pairs."]
        if terms["added"] or terms["updated"]:
            log.append(f"Glossary: +{terms['added']} new, {terms['updated']} updated.")
        if context_guide_updated:
            log.append("Context guide updated.")
        if summary_saved:
            log.append("Episode summary saved.")
        if reviewed["fixes"] or reviewed["flags"]:
            log.append(f"Review: {reviewed['fixes']} line(s) corrected, {reviewed['flags']} flagged for a person.")
        if issues:
            log.append(f"Checks: {len(issues)} line(s) flagged for review.")
        log.append(f"Exported to {exported_path}." if exported_path else "Not exported (no reachable media folder).")
        if queue_id:
            TranslationQueue().update_status(queue_id, status="completed", completed_at=_now(), logs=log)
            self._set_item_options(queue_id, agent_task_id=None, partial_progress=None)
        self._complete_jobs(project_name, episode_name, queue_id)

        manifest.update(status="completed", completed_at=_now(), translated_units=report["total"] - len(report["missing"]),
                        translated_cues=written, exported_media_path=exported_path,
                        harvested_terms_count=terms["added"], context_guide_updated=context_guide_updated,
                        episode_summary_saved=summary_saved, tm_pairs_saved=tm_pairs)
        self._write_manifest(folder, manifest)

        result = {
            "success": True,
            "status": "completed",
            "task_id": task_id,
            "queue_id": queue_id,
            "project_name": project_name,
            "episode_name": episode_name,
            "target_language": target_name,
            "units_translated": report["total"] - len(report["missing"]),
            "units": report["total"],
            "cues_translated": written,
            "total_cues": len(cues),
            "exported_path": exported_path,
            "export_note": export_note,
            "harvested_terms_count": terms["added"],
            "review_fixes": reviewed["fixes"],
            "review_flags": reviewed["flags"],
            "check_flags": len(issues),
            "needs_review_count": needs_review_count,
            "glossary_updated_terms": terms["updated"],
            "glossary_conflicts": terms["conflicts"],
            "glossary_warnings": report["glossary_warnings"],
            "context_guide_updated": context_guide_updated,
            "episode_summary_saved": summary_saved,
            "tm_pairs_saved": tm_pairs,
            "next_command": cli_command("next"),
            "message": f"Ingested {report['total'] - len(report['missing'])}/{report['total']} lines ({written} cues)"
                       + (f"; exported to {exported_path}." if exported_path else f"; {export_note}."),
        }
        self._broadcast("agent_submission", {k: result[k] for k in (
            "task_id", "project_name", "episode_name", "queue_id", "status", "cues_translated", "total_cues", "exported_path")})
        self._broadcast("queue_updated", {"reason": "agent_submission", "queue_id": queue_id,
                                          "project_name": project_name, "episode_name": episode_name, "status": "completed"})
        logger.info(f"Agent task '{task_id}' ingested for {project_name}/{episode_name}.")
        return result

    @staticmethod
    def _complete_jobs(project_name: str, episode_name: str, queue_id: Optional[str]) -> None:
        try:
            from utils.jobs_manager import jobs, update_job
            for j in list(jobs.values()):
                same = (queue_id and j.id == f"bg_{queue_id}") or (j.project_name == project_name and j.episode_name == episode_name)
                if same and j.status in ("running", "pending"):
                    update_job(j.id, status="completed", progress=100.0, message="Translation completed.")
        except Exception:
            pass

    @staticmethod
    def _complete_jobs_batch(items: Sequence[Tuple[str, str, Optional[str]]]) -> None:
        if not items:
            return
        try:
            from utils.jobs_manager import jobs, update_job
            queue_job_ids = {f"bg_{qid}" for _, _, qid in items if qid}
            episode_keys = {(proj, ep) for proj, ep, _ in items}
            for j in list(jobs.values()):
                if j.status in ("running", "pending") and (
                    j.id in queue_job_ids or (j.project_name, j.episode_name) in episode_keys
                ):
                    update_job(j.id, status="completed", progress=100.0, message="Translation completed.")
        except Exception:
            pass

    def mark_tasks_completed_batch(
        self,
        items: Sequence[Tuple[str, str, str]],
    ) -> int:
        """Complete a batch of queue items by ``(project_name, episode_name, queue_id)``
        in one explicit SQLite transaction, then complete matching in-memory jobs in one pass."""
        if not items:
            return 0
        queue_ids = list(dict.fromkeys(qid for _, _, qid in items if qid))
        if not queue_ids:
            return 0

        q = TranslationQueue()
        now = _now()
        completed = 0
        active_placeholders = ",".join("?" * len(_ACTIVE))
        with q._conn() as conn:
            if conn.in_transaction:
                conn.rollback()
            conn.execute("BEGIN IMMEDIATE")
            try:
                for i in range(0, len(queue_ids), 500):
                    chunk = queue_ids[i : i + 500]
                    id_placeholders = ",".join("?" * len(chunk))
                    cur = conn.execute(
                        f"UPDATE translation_queue SET status = 'completed', completed_at = COALESCE(completed_at, ?) "
                        f"WHERE id IN ({id_placeholders}) AND status IN ({active_placeholders})",
                        (now, *chunk, *_ACTIVE),
                    )
                    completed += cur.rowcount
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        if completed:
            q._changed("mark_tasks_completed_batch")
            self._complete_jobs_batch(items)
        return completed

    def mark_task_completed(
        self,
        project_name: str,
        episode_name: str,
        queue_id: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> int:
        """Complete queue items for an episode that got its translation some other way
        (editor save, import, a subtitle found on disk).

        With ``queue_id`` only that item is completed. Otherwise explicit requests
        (items with a ``mode``) and items an agent is working on are left alone —
        a Greek file on disk does not mean the agent's gap-fill is done. Returns the
        number of items completed.
        """
        q = TranslationQueue()
        now = _now()
        completed = 0
        with q._conn() as conn:
            if queue_id:
                cur = conn.execute(
                    f"UPDATE translation_queue SET status = 'completed', completed_at = COALESCE(completed_at, ?) "
                    f"WHERE id = ? AND status IN ({','.join('?' * len(_ACTIVE))})", (now, queue_id, *_ACTIVE))
                completed = cur.rowcount
            else:
                rows = conn.execute(
                    f"SELECT id, status, options FROM translation_queue WHERE project_name = ? AND episode_name = ? "
                    f"AND kind = ? AND status IN ({','.join('?' * len(_ACTIVE))})",
                    (project_name, episode_name, KIND_TRANSLATION, *_ACTIVE)).fetchall()
                for r in rows:
                    opts = _options(r)
                    if opts.get("mode") or opts.get("agent_task_id") or opts.get("force"):
                        continue
                    conn.execute("UPDATE translation_queue SET status = 'completed', completed_at = COALESCE(completed_at, ?) WHERE id = ?",
                                 (now, r["id"]))
                    completed += 1
            conn.commit()
        if completed:
            q._changed("mark_task_completed")
            self._complete_jobs(project_name, episode_name, queue_id)
        if task_id:
            folder = self._find_task_folder(task_id)
            if folder:
                manifest = self._read_manifest(folder)
                if manifest and manifest.get("status") != "completed":
                    manifest.update(status="completed", completed_at=manifest.get("completed_at") or now)
                    self._write_manifest(folder, manifest)
        return completed

    def mark_tasks_completed(self, project_name: str, episode_names: Sequence[str]) -> int:
        """Batch-complete active translation queue items for multiple episodes in one transaction.

        Preserves the exact eligibility rules of ``mark_task_completed`` (skipping rows with
        ``mode``, ``agent_task_id``, or ``force`` in ``options``) and scans in-memory jobs once.
        """
        unique_episodes = list(dict.fromkeys(ep for ep in episode_names if ep))
        if not unique_episodes:
            return 0

        if getattr(self.mark_task_completed, "__func__", None) is not SubmissionMixin.mark_task_completed:
            return sum(self.mark_task_completed(project_name, ep) for ep in unique_episodes)

        q = TranslationQueue()
        now = _now()
        chunk_size = 500
        status_placeholders = ",".join("?" * len(_ACTIVE))
        eligible_ids: List[str] = []
        completed_episodes: Set[str] = set()
        completed = 0

        with q._conn() as conn:
            for i in range(0, len(unique_episodes), chunk_size):
                ep_chunk = unique_episodes[i:i + chunk_size]
                ep_placeholders = ",".join("?" * len(ep_chunk))
                rows = conn.execute(
                    f"SELECT id, episode_name, status, options FROM translation_queue "
                    f"WHERE project_name = ? AND episode_name IN ({ep_placeholders}) "
                    f"AND kind = ? AND status IN ({status_placeholders})",
                    (project_name, *ep_chunk, KIND_TRANSLATION, *_ACTIVE),
                ).fetchall()
                for r in rows:
                    opts = _options(r)
                    if opts.get("mode") or opts.get("agent_task_id") or opts.get("force"):
                        continue
                    eligible_ids.append(r["id"])
                    completed_episodes.add(r["episode_name"])

            if eligible_ids:
                if conn.in_transaction:
                    conn.rollback()
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for i in range(0, len(eligible_ids), chunk_size):
                        id_chunk = eligible_ids[i:i + chunk_size]
                        id_placeholders = ",".join("?" * len(id_chunk))
                        cur = conn.execute(
                            f"UPDATE translation_queue SET status = 'completed', "
                            f"completed_at = COALESCE(completed_at, ?) "
                            f"WHERE id IN ({id_placeholders})",
                            (now, *id_chunk),
                        )
                        completed += cur.rowcount
                    conn.commit()
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise

        if completed:
            q._changed("mark_tasks_completed")
            try:
                from utils.jobs_manager import jobs, update_job
                for j in list(jobs.values()):
                    if (
                        j.project_name == project_name
                        and j.episode_name in completed_episodes
                        and j.status in ("running", "pending")
                    ):
                        update_job(j.id, status="completed", progress=100.0, message="Translation completed.")
            except Exception:
                pass

        return completed
