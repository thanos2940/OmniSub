"""
LLM Utilities - Shared helpers for LLM response processing.
"""

import json
import re
from typing import Any, List, Dict, Optional

# Outermost JSON object or array, across newlines.
_JSON_SPAN_RE = re.compile(r'(\{.*\})|(\[.*\])', re.DOTALL)
# Opening or closing markdown code fence line (triple+ backticks or tildes).
_MARKDOWN_FENCE_RE = re.compile(r'^(?:`{3,}[^`]*|~{3,}[^~]*)$')


def extract_json_text(text: str) -> str:
    """Return the most likely JSON substring from a model response.

    Strips ```json / ``` fences and isolates the outermost {...} or [...] span.
    Shared by the structured-output parser and the inline JSON consumers so the
    fence/brace handling lives in exactly one place.
    """
    if not text:
        return ""
    candidate = text.strip()
    if candidate.startswith("```json"):
        candidate = candidate[7:]
    elif candidate.startswith("```"):
        candidate = candidate[3:]
    if candidate.endswith("```"):
        candidate = candidate[:-3]
    candidate = candidate.strip()
    m = _JSON_SPAN_RE.search(candidate)
    if m:
        candidate = m.group(0)
    return candidate


def loads_tolerant(text: str) -> Optional[Any]:
    """Best-effort JSON parse: isolate the JSON span, drop trailing commas, parse.

    Returns the decoded object, or None if nothing parseable was found.
    """
    candidate = extract_json_text(text)
    if not candidate:
        return None
    candidate = re.sub(r',\s*([\]}])', r'\1', candidate)  # tolerate trailing commas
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
        idx_map: Dict[int, str] = {}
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
                idx_map[current_idx] = pipe_m.group(2).strip()
            elif current_idx is not None and current_idx in idx_map:
                # Continuation line — preserve line break within the current cue
                if idx_map[current_idx]:
                    idx_map[current_idx] += "\n" + stripped
                else:
                    idx_map[current_idx] = stripped

        for k in idx_map:
            val_clean = idx_map[k].replace("<br>", "\n")
            idx_map[k] = sanitize_translation_text(
                val_clean,
                source_text=_lookup_source_line(source_lines, k),
                target_lang=target_lang,
                target_lang_code=target_lang_code,
            )
        return [{"index": k, "text": v} for k, v in sorted(idx_map.items())]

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
        return results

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

    return results
