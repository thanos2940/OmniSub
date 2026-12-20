"""
Reviewer and User Correction Feedback Loop (Plan 28).
"""

from contextlib import contextmanager
import sqlite3
from datetime import datetime, timezone
from typing import List, Dict, Optional
import logging

from utils import storage
from utils import blacklist
from utils.translation_memory import TranslationMemory
from utils.paths import DB_FILE

logger = logging.getLogger(__name__)


@contextmanager
def _conn():
    c = sqlite3.connect(DB_FILE, timeout=30.0)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA busy_timeout=30000")
        yield c
    finally:
        c.close()


def _init():
    with _conn() as c:
        try:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            pass
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS reviewer_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project TEXT NOT NULL,
                episode TEXT NOT NULL,
                line_index INTEGER NOT NULL,
                source TEXT NOT NULL,
                bad_target TEXT NOT NULL,
                corrected_target TEXT NOT NULL,
                reason TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_rf_proj_src_corr "
            "ON reviewer_feedback(project, source, corrected_target)"
        )
        c.commit()
        # Migration to add lang_code column
        try:
            cursor = c.execute("PRAGMA table_info(reviewer_feedback)")
            columns = [row["name"] for row in cursor.fetchall()]
            if "lang_code" not in columns:
                c.execute("ALTER TABLE reviewer_feedback ADD COLUMN lang_code TEXT")
                c.commit()
        except Exception as e:
            logger.warning(f"Could not perform migration for reviewer_feedback: {e}")


_init()


def record_feedback_batch(items: List[Dict]) -> None:
    """Record a batch of reviewer or human corrections in one SQLite transaction and batched TM writes.

    Only human-approved edits (``is_human_approved=True``, default ``True``)
    blacklist the prior translation and promote the replacement to Translation
    Memory as a gold ``is_user_edited=True`` entry. Automated LLM reviewer
    suggestions (``is_human_approved=False``) are logged in ``reviewer_feedback``
    without blacklisting or poisoning gold TM.
    """
    if not items:
        return

    normalized_items: List[Dict] = []
    for item in items:
        source = (item.get("source") or "").strip()
        bad_target = (item.get("bad_target") or "").strip()
        corrected_target = (item.get("corrected_target") or "").strip()
        if not source or not corrected_target or bad_target == corrected_target:
            continue
        normalized_items.append({
            "project": item["project"],
            "episode": item["episode"],
            "line_index": item["line_index"],
            "source": source,
            "bad_target": bad_target,
            "corrected_target": corrected_target,
            "reason": item.get("reason") or "",
            "lang_code": item.get("lang_code"),
            "is_human_approved": bool(item.get("is_human_approved", True)),
            "character": str(item.get("character") or "").strip(),
        })

    if not normalized_items:
        return

    now = datetime.now(timezone.utc).isoformat()
    feedback_rows = []
    human_items: List[Dict] = []
    for item in normalized_items:
        feedback_rows.append((
            item["project"],
            item["episode"],
            item["line_index"],
            item["source"],
            item["bad_target"],
            item["corrected_target"],
            item["reason"],
            now,
            item["lang_code"],
        ))
        if item["is_human_approved"]:
            human_items.append(item)

    blacklist_items = [
        {
            "project": item["project"],
            "episode": item["episode"],
            "line_index": item["line_index"],
            "source_text": item["source"],
            "bad_target": item["bad_target"],
            "reason": f"Feedback: {item['reason']}",
        }
        for item in human_items
        if item["bad_target"]
    ]

    use_legacy_blacklist_add = blacklist.add is not getattr(blacklist, "_ORIG_ADD", blacklist.add)

    # 1 & 2. Insert reviewer_feedback and (via SAVEPOINT) translation_blacklist in one commit
    with _conn() as c:
        c.executemany(
            "INSERT INTO reviewer_feedback "
            "(project, episode, line_index, source, bad_target, corrected_target, reason, created_at, lang_code) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            feedback_rows,
        )
        if blacklist_items and not use_legacy_blacklist_add:
            c.execute("SAVEPOINT sp_blacklist")
            try:
                blacklist.add_batch(blacklist_items, conn=c)
            except Exception as e:
                try:
                    c.execute("ROLLBACK TO SAVEPOINT sp_blacklist")
                    c.execute("RELEASE SAVEPOINT sp_blacklist")
                except Exception:
                    pass
                logger.error(f"Failed to blacklist bad target: {e}")
            else:
                c.execute("RELEASE SAVEPOINT sp_blacklist")
        c.commit()

    if blacklist_items and use_legacy_blacklist_add:
        for item in blacklist_items:
            try:
                blacklist.add(
                    item["project"],
                    item["episode"],
                    item["line_index"],
                    item["source_text"],
                    item["bad_target"],
                    reason=item["reason"],
                )
            except Exception as e:
                logger.error(f"Failed to blacklist bad target: {e}")

    if not human_items:
        return

    # 3. Route positive -> Add to Translation Memory as gold examples (is_user_edited=True)
    try:
        global_config = storage.load_global_config()
        if global_config.get("tm_enabled", True):
            tm_groups: Dict[tuple, tuple] = {}
            for item in human_items:
                key = (item["project"], item["episode"], item["lang_code"])
                if key not in tm_groups:
                    tm_groups[key] = ([], [], [])
                tm_groups[key][0].append(item["source"])
                tm_groups[key][1].append(item["corrected_target"])
                tm_groups[key][2].append(item["character"])

            for (proj, ep, lc), (sources, targets, characters) in tm_groups.items():
                try:
                    tm = TranslationMemory(proj, lang_code=lc)
                    add_kwargs = {
                        "source_lines": sources,
                        "target_lines": targets,
                        "episode_name": ep,
                        "is_user_edited": True,
                    }
                    if any(characters):
                        add_kwargs["characters"] = characters
                    tm.add_translations(**add_kwargs)
                except Exception as e:
                    logger.error(f"Failed to add corrected target to TM: {e}")
    except Exception as e:
        logger.error(f"Failed to add corrected target to TM: {e}")


def record_feedback(
    project: str,
    episode: str,
    line_index: int,
    source: str,
    bad_target: str,
    corrected_target: str,
    reason: str = "",
    lang_code: Optional[str] = None,
    is_human_approved: bool = True,
    character: str = "",
) -> None:
    """Record reviewer or human correction and route to blacklist/TM/suggestions.

    Only human-approved edits (``is_human_approved=True``) blacklist the prior
    translation and promote the replacement to Translation Memory as a gold
    ``is_user_edited=True`` entry. Automated LLM reviewer suggestions are logged
    in ``reviewer_feedback`` without blacklisting or poisoning gold TM.
    """
    record_feedback_batch([{
        "project": project,
        "episode": episode,
        "line_index": line_index,
        "source": source,
        "bad_target": bad_target,
        "corrected_target": corrected_target,
        "reason": reason,
        "lang_code": lang_code,
        "is_human_approved": is_human_approved,
        "character": character,
    }])


def get_glossary_suggestions(project: str, min_freq: int = 3) -> List[Dict]:
    """Query frequent source->corrected pairings and filter out existing glossary terms."""
    meta = storage.load_project_metadata(project) or {}
    glossary = meta.get("glossary", {})
    existing_terms = {t.get("term", "").lower().strip() for t in glossary.get("terms", []) if t.get("term")}
    
    with _conn() as c:
        cur = c.execute(
            "SELECT source, corrected_target, COUNT(*) as freq "
            "FROM reviewer_feedback "
            "WHERE project = ? "
            "GROUP BY source, corrected_target "
            "HAVING freq >= ? "
            "ORDER BY freq DESC",
            (project, min_freq)
        )
        suggestions = []
        for row in cur.fetchall():
            src = row["source"]
            tgt = row["corrected_target"]
            if src.lower().strip() not in existing_terms:
                suggestions.append({
                    "term": src,
                    "translation": tgt,
                    "occurrences": row["freq"]
                })
        return suggestions
