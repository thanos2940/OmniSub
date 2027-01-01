"""
LLM Utilities - Shared helpers for LLM response processing.
"""

import json
import re
from typing import Any, Dict, Iterator, List, Optional, Tuple

# Opening or closing markdown code fence line (triple+ backticks or tildes).
_MARKDOWN_FENCE_RE = re.compile(r'^(?:`{3,}[^`]*|~{3,}[^~]*)$')


def _strip_markdown_fences(text: str) -> str:
    """Strip optional outer markdown code fences (```json ... ``` or ``` ... ```)."""
    candidate = text.strip()
    if candidate.startswith("```"):
        m = re.match(r'^`{3,}(?:[a-zA-Z0-9_-]+)?\s*', candidate)
        if m:
            candidate = candidate[m.end():]
    if candidate.endswith("```"):
        candidate = re.sub(r'\s*`{3,}$', '', candidate)
    return candidate.strip()


def _strip_trailing_commas(text: str) -> str:
    """Remove trailing commas before `]` or `}` outside JSON string literals."""
    out: List[str] = []
    in_string = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == '\\' and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == ',':
            j = i + 1
            while j < n and text[j] in ' \t\r\n':
                j += 1
            if j < n and text[j] in '}]':
                i += 1
                continue

        out.append(ch)
        i += 1
    return ''.join(out)


def _find_balanced_json_span(text: str, start: int) -> Optional[str]:
    """Return the balanced `{...}` or `[...]` span starting at `start`, or None."""
    opener = text[start]
    if opener == '{':
        stack = ['}']
    elif opener == '[':
        stack = [']']
    else:
        return None

    in_string = False
    i = start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if in_string:
            if ch == '\\' and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
        elif ch == '{':
            stack.append('}')
        elif ch == '[':
            stack.append(']')
        elif ch in '}]':
            if not stack or stack[-1] != ch:
                return None
            stack.pop()
            if not stack:
                return text[start:i + 1]
        i += 1
    return None


def _iter_balanced_json_spans(text: str) -> Iterator[str]:
    """Yield balanced `{...}` and `[...]` candidate spans in left-to-right order, those inside another included."""
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch in '{[':
            span = _find_balanced_json_span(text, i)
            if span is not None:
                yield span
        i += 1


def _parse_json_candidate(span: str) -> Tuple[bool, Any]:
    """Try strict json.loads first, falling back to string-safe trailing-comma repair."""
    try:
        return True, json.loads(span)
    except (json.JSONDecodeError, ValueError):
        cleaned = _strip_trailing_commas(span)
        if cleaned != span:
            try:
                return True, json.loads(cleaned)
            except (json.JSONDecodeError, ValueError):
                pass
        return False, None


def iter_parsed_json_spans(text: str) -> Iterator[Any]:
    """Yield every parseable JSON object/array in *text*, left to right (trailing commas tolerated).

    For callers that know the shape they want: a response may hold other brackets ("lines [0, 1, 2]",
    ``{an8}``) before the payload, where ``loads_tolerant`` would return the first span of any type.
    """
    for span in _iter_balanced_json_spans(_strip_markdown_fences(text or "")):
        ok, parsed = _parse_json_candidate(span)
        if ok:
            yield parsed


def iter_top_level_json_spans(text: str) -> Iterator[Any]:
    """Like ``iter_parsed_json_spans``, but without the objects and arrays inside one already yielded.

    For callers where a part of the payload looks like the payload itself (an item of ``new_terms`` may
    look like a translated line).
    """
    candidate = _strip_markdown_fences(text or "")
    i = 0
    while i < len(candidate):
        if candidate[i] in "{[":
            span = _find_balanced_json_span(candidate, i)
            if span is not None:
                ok, parsed = _parse_json_candidate(span)
                if ok:
                    yield parsed
                    i += len(span)
                    continue
        i += 1


def extract_json_text(text: str) -> str:
    """Return the most likely JSON substring from a model response.

    Strips ```json / ``` fences and scans candidate `{` and `[` positions for
    the first parseable balanced JSON object or array span. Shared by the
    structured-output parser and inline JSON consumers so fence and delimiter
    handling lives in one place.
    """
    if not text:
        return ""
    candidate = _strip_markdown_fences(text)
    if not candidate:
        return ""
    first_span: Optional[str] = None
    for span in _iter_balanced_json_spans(candidate):
        if first_span is None:
            first_span = span
        ok, _ = _parse_json_candidate(span)
        if ok:
            return span
    return first_span if first_span is not None else candidate


def loads_tolerant(text: str) -> Optional[Any]:
    """Best-effort JSON parse: isolate balanced JSON spans, repair trailing commas only on failure.

    Attempts strict ``json.loads`` on each balanced ``{...}`` or ``[...]`` span
    first so valid JSON strings are never mutated, and falls back to string-safe
    trailing-comma removal only when strict parsing fails.

    Returns the decoded object, or None if nothing parseable was found.
    """
    if not text:
        return None
    candidate = _strip_markdown_fences(text)
    if not candidate:
        return None
    for span in _iter_balanced_json_spans(candidate):
        ok, parsed = _parse_json_candidate(span)
        if ok:
            return parsed
    try:
        return json.loads(candidate)
    except Exception:
        return None


def strip_reasoning_blocks(text: str) -> str:
    """
    Strip internal reasoning blocks that local thinking models emit.

    Handles formats produced by Qwen, DeepSeek-R1, Gemma-thinking, etc.:
    - <think>...</think>
    - <thinking>...</thinking>
    - [REASONING]...[/REASONING]
    - "Thinking Process:\\n..." markdown header blocks
    """
    if not text:
        return text

    # XML-style tags (greedy across newlines)
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<thinking>.*?</thinking>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<internal_reasoning>.*?</internal_reasoning>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<\|channel>thought.*?<channel\|>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'\[REASONING\].*?\[/REASONING\]', '', text, flags=re.DOTALL | re.IGNORECASE)

    # Markdown "Thinking Process:" header block — strip until a numbered subtitle marker,
    # a markdown code fence, or a structured JSON object/array start.
    text = re.sub(
        r'(?:^|\n)(?:Thinking Process|Internal Reasoning|Chain of Thought)\s*:.*?'
        r'(?=\n[ \t]*(?:\d+[:.|]|`{3,}|~{3,}|\{\s*["}]|\[\s*(?:[{"\]]|-?\d|(?-i:true|false|null)(?=\s*[,\]])))|\Z)',
        '', text, flags=re.DOTALL | re.IGNORECASE
    )

    # Strip incomplete opening tags (model was cut off mid-think)
    text = re.sub(r'<think[^>]*>.*', '', text, flags=re.DOTALL | re.IGNORECASE)

    return text.strip()


def parse_glossary_from_text(text: str) -> dict:
    """
    Parse glossary from AI response text.
    
    Handles multiple formats:
    - XML Tag Parsing (The new standard: <glossary><term>...</term></glossary>)
    - JSON wrapped in markdown code blocks
    - Raw JSON objects (terms array or single object)
    """
    if not text or not text.strip():
        return {"terms": []}

    # Strip reasoning blocks first
    clean_text = strip_reasoning_blocks(text)

    # 1. Try XML Tag Parsing (New standard)
    if "<glossary>" in clean_text or "<term>" in clean_text:
        terms = []
        term_blocks = re.findall(r'<term>(.*?)</term>', clean_text, re.DOTALL)
        for block in term_blocks:
            term_data = {}
            # Standard tags
            for tag in ["source", "term", "translation", "description", "context_quote", "type", "gender", "case_sensitive", "keep_original"]:
                val_match = re.search(f'<{tag}>(.*?)</{tag}>', block, re.DOTALL)
                if val_match:
                    val = val_match.group(1).strip()
                    if tag in ["case_sensitive", "keep_original"]:
                        term_data[tag] = val.lower() == "true"
                    else:
                        term_data[tag] = val
            
            # Normalization
            if "source" in term_data and "term" not in term_data:
                term_data["term"] = term_data.pop("source")
            
            if "term" in term_data:
                terms.append(term_data)
        
        if terms:
            return {"terms": terms}

    # 2. Try JSON Parsing
    import json
    
    # Strip markdown code blocks
    json_candidate = clean_text.strip()
    if json_candidate.startswith("```json"):
        json_candidate = json_candidate[7:]
    elif json_candidate.startswith("```"):
        json_candidate = json_candidate[3:]
    if json_candidate.endswith("```"):
        json_candidate = json_candidate[:-3]
    json_candidate = json_candidate.strip()

    # Find the first { and last }
    obj_match = re.search(r'(\{.*\})', json_candidate, re.DOTALL)
    if obj_match:
        json_candidate = obj_match.group(1)

    try:
        parsed = json.loads(json_candidate)
        if isinstance(parsed, dict):
            if "terms" in parsed:
                return parsed
            if "term" in parsed:
                return {"terms": [parsed]}
        if isinstance(parsed, list):
            return {"terms": parsed}
    except Exception:
        pass

    # 3. Last resort: Find individual term objects in malformed JSON
    term_objects = re.findall(r'\{[^{}]+\}', clean_text, re.DOTALL)
    valid_terms = []
    for obj_str in term_objects:
        try:
            obj = json.loads(obj_str)
            if "term" in obj or "source" in obj:
                if "source" in obj and "term" not in obj:
                    obj["term"] = obj.pop("source")
                valid_terms.append(obj)
        except Exception:
            continue
    
    if valid_terms:
        return {"terms": valid_terms}

    return {"terms": []}


def attach_local_quotes(
    terms: List[Dict[str, Any]],
    source_lines: Optional[List[str]],
    field: str = "context_quote",
    max_len: int = 200,
) -> List[Dict[str, Any]]:
    """Populate missing context quotes/snippets locally by matching each term against source_lines.

    Matches case-insensitively (preferring a whole-word boundary match and falling back
    to a substring match). Existing non-empty values for ``field`` are preserved.
    """
    if not terms or not source_lines:
        return terms

    cleaned_lines: List[Tuple[str, str]] = []
    for line in source_lines:
        if isinstance(line, str):
            normalized = " ".join(line.split())
            if normalized:
                cleaned_lines.append((normalized, normalized.lower()))

    if not cleaned_lines:
        return terms

    for item in terms:
        if not isinstance(item, dict):
            continue
        existing = item.get(field)
        if isinstance(existing, str) and existing.strip():
            continue

        term_str = str(item.get("term") or item.get("source") or "").strip()
        if not term_str:
            continue

        term_lower = term_str.lower()
        boundary_re = re.compile(r'(?<!\w)' + re.escape(term_lower) + r'(?!\w)')

        matched_line: Optional[str] = None
        substring_fallback: Optional[str] = None
        for orig_line, lower_line in cleaned_lines:
            if term_lower not in lower_line:
                continue
            if boundary_re.search(lower_line):
                matched_line = orig_line
                break
            if substring_fallback is None:
                substring_fallback = orig_line

        chosen = matched_line or substring_fallback
        if chosen:
            if max_len > 0 and len(chosen) > max_len:
                chosen = chosen[: max_len - 1].rstrip() + "…"
            item[field] = chosen

    return terms


def _lookup_source_line(source_lines: Optional[Any], idx: int) -> Optional[str]:
    """Resolve a 1-based line index against an optional sequence or mapping of source lines."""
    if not source_lines:
        return None
    entry = None
    if isinstance(source_lines, dict):
        entry = source_lines.get(idx)
        if entry is None:
            entry = source_lines.get(str(idx))
    elif isinstance(source_lines, (list, tuple)):
        if 1 <= idx <= len(source_lines):
            entry = source_lines[idx - 1]
    if entry is None:
        return None
    if isinstance(entry, dict):
        entry = entry.get("original", "")
    text_val = str(entry)
    return text_val if text_val else None


def _without_blank_entries(entries: List[Dict]) -> List[Dict]:
    """Entries whose text survived sanitization, as the structured parser keeps them."""
    return [entry for entry in entries if (entry["text"] or "").strip()]


def parse_translations_from_text(
    text: str,
    expected_count: int = 0,
    source_lines: Optional[Any] = None,
    target_lang: Optional[str] = None,
    target_lang_code: Optional[str] = None,
) -> List[Dict]:
    """Parse translated lines from AI response.

    Supports (in priority order):
    1. Pipe-delimited: ``1| translated text``  (primary format)
    2. XML tags: ``<line index="1">Text</line>``  (legacy / fallback)
    3. Colon/dot numbered: ``1: text`` or ``1. text``  (last resort)

    A line whose text is blank after sanitization is left out, so callers see it as missing.

    Returns: List of {"index": int, "text": str}
    """
    if not text:
        return []

    clean_text = strip_reasoning_blocks(text)
    results = []

    # 1. Pipe-delimited format: N| text  (primary)
    pipe_matches = re.findall(r'^(\d+)\s*\|\s*(.*)', clean_text, re.MULTILINE)
    if pipe_matches:
        from utils.text_normalize import sanitize_translation_text
        # Build ordered list preserving continuation lines (lines without N| prefix)
        # and duplicate indices so downstream callers can detect index anomalies.
        current_idx = None
        for line in clean_text.split('\n'):
            stripped = line.strip()
            if not stripped:
                continue
            if _MARKDOWN_FENCE_RE.match(stripped):
                current_idx = None
                continue
            pipe_m = re.match(r'^(\d+)\s*\|\s*(.*)', stripped)
            if pipe_m:
                current_idx = int(pipe_m.group(1))
                results.append({
                    "index": current_idx,
                    "text": pipe_m.group(2).strip(),
                })
            elif current_idx is not None and results:
                # Continuation line — preserve line break within the current cue
                if results[-1]["text"]:
                    results[-1]["text"] += "\n" + stripped
                else:
                    results[-1]["text"] = stripped

        for r in results:
            val_clean = r["text"].replace("<br>", "\n")
            r["text"] = sanitize_translation_text(
                val_clean,
                source_text=_lookup_source_line(source_lines, r["index"]),
                target_lang=target_lang,
                target_lang_code=target_lang_code,
            )
        return _without_blank_entries(results)

    from utils.text_normalize import sanitize_translation_text

    # 2. XML tag format: <line index="N">text</line>  (legacy)
    line_matches = list(re.finditer(
        r'<line\s+index=["\']?(\d+)["\']?>\s*(.*?)\s*(?:</line>|(?=<line)|$)',
        clean_text, re.DOTALL
    ))
    if line_matches:
        for match in line_matches:
            item_idx = int(match.group(1))
            results.append({
                "index": item_idx,
                "text": sanitize_translation_text(
                    match.group(2).strip().replace("<br>", "\n"),
                    source_text=_lookup_source_line(source_lines, item_idx),
                    target_lang=target_lang,
                    target_lang_code=target_lang_code,
                ),
            })
        return _without_blank_entries(results)

    # 3. Colon/dot numbered list: N: text or N. text  (last resort)
    current_idx = None
    for line in clean_text.split('\n'):
        line = line.strip()
        if not line:
            continue
        if _MARKDOWN_FENCE_RE.match(line):
            current_idx = None
            continue
        match = re.match(r'^(\d+)\s*[:.]\s*(.*)', line)
        if match:
            current_idx = int(match.group(1))
            results.append({
                "index": current_idx,
                "text": match.group(2).strip().replace("<br>", "\n"),
            })
        elif current_idx is not None and results:
            continuation = line.replace("<br>", "\n")
            if results[-1]["text"]:
                results[-1]["text"] += "\n" + continuation
            else:
                results[-1]["text"] = continuation

    for r in results:
        r["text"] = sanitize_translation_text(
            r["text"],
            source_text=_lookup_source_line(source_lines, r["index"]),
            target_lang=target_lang,
            target_lang_code=target_lang_code,
        )

    return _without_blank_entries(results)
