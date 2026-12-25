"""
Cross-episode consistency report (Plan 12).

For each glossary term that has a defined target translation, scans all translated
episodes and finds lines where the source uses the term but the target does NOT
contain the canonical rendering — i.e. drift candidates. Fixing re-translates the
affected scenes (the glossary already carries the canonical target).
"""

import math
import re
from typing import Dict, List, Optional, Set, Tuple

from utils import storage
from utils.language_codes import to_code
from utils.text_normalize import strip_subtitle_markup, tokenize_and_normalize
from utils.token_helper import estimate_quarter_tokens, estimate_tokens
from utils.translation_lookup import get_entry_translation


def build_report(project_name: str) -> Dict:
    meta = storage.load_project_metadata(project_name) or {}
    terms = [
        t
        for t in (meta.get("glossary") or {}).get("terms", []) or []
        if t.get("term")
        and t.get("translation")
        and not t.get("keep_original", False)
        and not (t.get("sense") or "").strip()
    ]
    if not terms:
        return {"terms": [], "count": 0}

    target_lang = meta.get("target_language", "Greek")
    target_lang_code = to_code(target_lang)
    config = storage.load_global_config()
    morphology_normalization = config.get("morphology_normalization", True)
    morphology_stemming = config.get("morphology_stemming", True)

    from utils.text_normalize import GlossaryTermIndex

    term_index = GlossaryTermIndex(
        [(t["term"], t["translation"]) for t in terms],
        source_lang="English",
        target_lang=target_lang,
        normalization=morphology_normalization,
        stemming=morphology_stemming,
        case_sensitive=[bool(t.get("case_sensitive", False)) for t in terms],
    )

    agg = {t["term"]: {"canonical": t["translation"], "occurrences": 0, "with_canonical": 0, "drift": []} for t in terms}

    for ep in storage.list_translated_episodes(project_name):
        data = storage.load_episode(project_name, ep)
        if not data:
            continue
        for i, line in enumerate(data.get("data", [])):
            o = line.get("original", "") or ""
            tr = get_entry_translation(
                line,
                target_lang_code,
                primary_lang_code=target_lang_code,
            )
            if not tr.strip():
                continue

            matched_indices = term_index.match_source(o)
            if not matched_indices:
                continue

            prepared_target = term_index.prepare_target(tr)
            for idx in matched_indices:
                src = terms[idx]["term"]
                a = agg[src]
                a["occurrences"] += 1
                if term_index.target_contains(prepared_target, idx):
                    a["with_canonical"] += 1
                else:
                    a["drift"].append({"episode": ep, "line_index": i, "source": o, "target": tr})

    report = [
        {
            "term": s,
            "canonical": a["canonical"],
            "occurrences": a["occurrences"],
            "with_canonical": a["with_canonical"],
            "drift_count": len(a["drift"]),
            "drift": a["drift"][:50],
        }
        for s, a in agg.items() if a["occurrences"] > 0 and a["drift"]
    ]
    report.sort(key=lambda r: r["drift_count"], reverse=True)
    return {"terms": report, "count": len(report)}


DEFAULT_RECONCILE_MAX_TERMS = 15
DEFAULT_RECONCILE_MAX_OCCURRENCES_PER_TERM = 12
DEFAULT_RECONCILE_PROMPT_TOKEN_BUDGET = 4000
DEFAULT_RECONCILE_MAX_DOC_FREQ_RATIO = 0.15
DEFAULT_MIN_DOMINANT_RATIO = 0.60

# Deduplicated conversational English stopword list covering articles, pronouns,
# prepositions, conjunctions, auxiliaries/modals, contractions, common TV dialogue
# verbs, discourse markers, fillers, and everyday dialogue words.
STOPWORDS: Set[str] = {
    # Articles, determiners, pronouns, quantifiers
    "a", "an", "the", "this", "that", "these", "those",
    "i", "me", "my", "mine", "myself",
    "you", "your", "yours", "yourself", "yourselves",
    "he", "him", "his", "himself",
    "she", "her", "hers", "herself",
    "it", "its", "itself",
    "we", "us", "our", "ours", "ourselves",
    "they", "them", "their", "theirs", "themselves",
    "who", "whom", "whose", "which", "what", "whatever", "whoever", "whichever",
    "someone", "somebody", "something", "anyone", "anybody", "anything",
    "everyone", "everybody", "everything", "nobody", "nothing", "none",
    "some", "any", "all", "both", "each", "every", "either", "neither",
    "other", "another", "others", "such", "same", "own",
    "many", "much", "few", "little", "more", "most", "less", "least",
    "enough", "several", "plenty", "lot", "lots",
    # Prepositions & conjunctions
    "in", "on", "at", "to", "for", "of", "with", "by", "from",
    "up", "down", "out", "off", "over", "under", "into", "onto", "upon",
    "about", "above", "across", "after", "against", "along", "among", "around",
    "before", "behind", "below", "beneath", "beside", "between", "beyond",
    "during", "except", "inside", "near", "outside", "past", "since",
    "through", "throughout", "till", "toward", "towards", "until", "via",
    "within", "without",
    "and", "or", "but", "nor", "so", "yet", "if", "unless", "though",
    "although", "even", "because", "while", "whereas", "whether", "than", "as",
    # Auxiliaries & modals
    "be", "am", "is", "are", "was", "were", "been", "being",
    "do", "does", "did", "done", "doing",
    "have", "has", "had", "having",
    "will", "would", "shall", "should", "can", "could", "may", "might",
    "must", "ought", "need", "needs", "needed",
    # English contractions & informal spoken contractions
    "i'm", "i've", "i'll", "i'd",
    "you're", "you've", "you'll", "you'd",
    "he's", "he'll", "he'd",
    "she's", "she'll", "she'd",
    "it's", "it'll", "it'd",
    "we're", "we've", "we'll", "we'd",
    "they're", "they've", "they'll", "they'd",
    "that's", "that'll", "that'd",
    "there's", "there'll", "there'd", "here's",
    "what's", "what'll", "what'd",
    "who's", "who'll", "who'd",
    "where's", "when's", "why's", "how's", "let's",
    "don't", "doesn't", "didn't", "won't", "wouldn't",
    "can't", "cannot", "couldn't", "shouldn't", "shan't",
    "isn't", "aren't", "wasn't", "weren't",
    "haven't", "hasn't", "hadn't",
    "mustn't", "needn't", "mightn't", "ain't",
    "should've", "could've", "would've", "might've", "must've",
    "y'all", "c'mon", "ma'am", "o'clock",
    "gonna", "wanna", "gotta", "kinda", "sorta", "outta",
    "lemme", "gimme", "dunno", "cause",
    # Common TV dialogue verbs & inflections
    "know", "knows", "knew", "known", "knowing",
    "think", "thinks", "thought", "thinking",
    "want", "wants", "wanted", "wanting",
    "get", "gets", "got", "gotten", "getting",
    "go", "goes", "went", "gone", "going",
    "come", "comes", "came", "coming",
    "say", "says", "said", "saying",
    "tell", "tells", "told", "telling",
    "talk", "talks", "talked", "talking",
    "speak", "speaks", "spoke", "spoken", "speaking",
    "ask", "asks", "asked", "asking",
    "see", "sees", "saw", "seen", "seeing",
    "look", "looks", "looked", "looking",
    "watch", "watches", "watched", "watching",
    "hear", "hears", "heard", "hearing",
    "listen", "listens", "listened", "listening",
    "feel", "feels", "felt", "feeling",
    "make", "makes", "made", "making",
    "take", "takes", "took", "taken", "taking",
    "give", "gives", "gave", "given", "giving",
    "find", "finds", "found", "finding",
    "keep", "keeps", "kept", "keeping",
    "let", "lets", "letting",
    "put", "puts", "putting",
    "mean", "means", "meant", "meaning",
    "try", "tries", "tried", "trying",
    "leave", "leaves", "left", "leaving",
    "call", "calls", "called", "calling",
    "use", "uses", "used", "using",
    "work", "works", "worked", "working",
    "seem", "seems", "seemed",
    "help", "helps", "helped", "helping",
    "show", "shows", "showed", "shown", "showing",
    "turn", "turns", "turned", "turning",
    "start", "starts", "started", "starting",
    "stop", "stops", "stopped", "stopping",
    "wait", "waits", "waited", "waiting",
    "stay", "stays", "stayed", "staying",
    "move", "moves", "moved", "moving",
    "live", "lives", "lived", "living",
    "believe", "believes", "believed",
    "hold", "holds", "held", "holding",
    "bring", "brings", "brought", "bringing",
    "happen", "happens", "happened", "happening",
    "understand", "understands", "understood",
    "remember", "remembers", "remembered",
    "forget", "forgets", "forgot", "forgotten",
    "guess", "guesses", "guessed",
    "hope", "hopes", "hoped",
    "wish", "wishes", "wished",
    "like", "likes", "liked",
    "love", "loves", "loved",
    "hate", "hates", "hated",
    "care", "cares", "cared",
    "worry", "worries", "worried",
    "thank", "thanks", "thanked",
    "please", "excuse", "sorry",
    "check", "checked",
    "run", "runs", "ran", "running",
    "walk", "walks", "walked", "walking",
    "sit", "sits", "sat", "sitting",
    "stand", "stands", "stood", "standing",
    "open", "opens", "opened",
    "close", "closes", "closed",
    "play", "plays", "played", "playing",
    "read", "reads", "reading",
    "write", "writes", "wrote", "written",
    "meet", "meets", "met", "meeting",
    "pay", "pays", "paid",
    "send", "sends", "sent",
    "follow", "follows", "followed",
    "change", "changes", "changed",
    "lose", "loses", "lost",
    "win", "wins", "won",
    "eat", "ate", "drink", "drank", "sleep", "slept", "wake", "woke",
    "buy", "bought", "catch", "caught", "break", "broke", "broken",
    "fall", "fell", "fallen", "hurt", "hurts", "miss", "missed",
    "pick", "picked", "pull", "pulled", "push", "pushed", "set", "sets",
    "wear", "wore", "worn", "hang", "hung", "throw", "threw", "thrown",
    "deal", "dealt", "handle", "handled", "figure", "figured",
    "suppose", "supposed", "sound", "sounds", "sounded",
    "matter", "matters", "mattered", "mind", "minds", "minded",
    # Discourse markers, interjections, adverbs, time/place & everyday dialogue words
    "not", "no", "yes", "yeah", "yep", "yup", "nope", "nah",
    "okay", "ok", "alright", "well", "hey", "hi", "hello", "bye", "goodbye",
    "oh", "ah", "uh", "um", "hmm", "huh", "wow", "whoa", "ouch", "ugh", "oops", "shh",
    "man", "dude", "guy", "guys", "bro", "buddy", "pal", "sir", "folks",
    "people", "person", "thing", "things", "stuff", "way", "ways",
    "time", "times", "day", "days", "night", "nights", "year", "years",
    "week", "weeks", "month", "months", "hour", "hours", "minute", "minutes",
    "second", "seconds", "moment", "today", "tonight", "tomorrow", "yesterday",
    "now", "then", "here", "there", "where", "when", "why", "how",
    "just", "only", "very", "really", "actually", "basically", "literally",
    "seriously", "honestly", "probably", "maybe", "perhaps", "definitely",
    "certainly", "obviously", "clearly", "totally", "completely", "absolutely",
    "exactly", "simply", "pretty", "quite", "rather", "almost", "nearly",
    "already", "still", "always", "never", "ever", "often", "sometimes",
    "usually", "soon", "later", "early", "late", "again", "back", "away",
    "together", "alone", "else", "too", "also", "instead", "however",
    "anyway", "anyways", "right",
    "good", "great", "nice", "fine", "bad", "wrong", "true", "false",
    "real", "sure", "ready", "able", "happy", "glad", "sad", "mad", "angry",
    "afraid", "scared", "tired", "busy", "free", "full", "empty",
    "new", "old", "young", "big", "small", "long", "short", "high", "low",
    "hard", "easy", "fast", "slow", "hot", "cold", "last", "next", "first",
    "whole", "best", "better", "worst", "worse", "dead", "alive", "safe",
    "crazy", "stupid", "weird", "funny", "cool", "awesome", "amazing",
    "terrible", "horrible", "huge", "half",
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "hundred", "thousand", "million", "third", "once", "twice",
    "damn", "shit", "fuck", "fucking", "bitch", "ass", "crap", "heck", "jeez", "gosh",
}

# Short connectors permitted in the middle of a 3-gram phrase (e.g. "king of hell").
_CONNECTOR_STOPWORDS: Set[str] = {
    "of", "the", "and", "in", "on", "at", "to", "for", "by", "de", "la", "van", "von",
}

# Whole-word tokenizer that keeps English contractions (e.g. don't, can't, didn't) intact.
_TOKEN_RE = re.compile(r"\b[a-zA-Z]+(?:'[a-zA-Z]+)*\b")
_SENTENCE_BOUNDARY_RE = re.compile(r"(?:^|[.!?\u2026:\n]|--|—|\s-)\s*[\"'(\[]*$")


def _extract_ngrams_with_caps(text: str) -> Tuple[List[str], Set[str]]:
    """Strip subtitle markup, tokenize without splitting contractions, and extract
    filtered 1-to-3-grams along with the subset seen capitalized mid-sentence.
    """
    if not text:
        return [], set()

    cleaned = strip_subtitle_markup(text).replace("\u2019", "'")
    if not cleaned.strip():
        return [], set()

    is_all_caps = any(c.isalpha() for c in cleaned) and cleaned == cleaned.upper()

    tokens: List[Tuple[str, bool]] = []
    for m in _TOKEN_RE.finditer(cleaned):
        raw = m.group(0)
        lower = raw.lower()
        prefix = cleaned[:m.start()]
        is_sentence_start = (m.start() == 0) or bool(_SENTENCE_BOUNDARY_RE.search(prefix))
        is_mid_cap = (not is_all_caps) and (not is_sentence_start) and raw[0].isupper()
        tokens.append((lower, is_mid_cap))

    ngrams: Set[str] = set()
    mid_cap_ngrams: Set[str] = set()

    # 1-grams
    for w, cap in tokens:
        if 3 <= len(w) <= 20 and w not in STOPWORDS:
            ngrams.add(w)
            if cap:
                mid_cap_ngrams.add(w)

    # 2-grams (both tokens must be non-stopwords)
    for i in range(len(tokens) - 1):
        (w1, cap1), (w2, cap2) = tokens[i], tokens[i + 1]
        if (
            2 <= len(w1) <= 20
            and 2 <= len(w2) <= 20
            and w1 not in STOPWORDS
            and w2 not in STOPWORDS
        ):
            ng = f"{w1} {w2}"
            ngrams.add(ng)
            if cap1 or cap2:
                mid_cap_ngrams.add(ng)

    # 3-grams (boundary tokens must be non-stopwords; middle may be content or connector)
    for i in range(len(tokens) - 2):
        (w1, cap1), (w2, cap2), (w3, cap3) = tokens[i], tokens[i + 1], tokens[i + 2]
        if (
            2 <= len(w1) <= 20
            and 1 <= len(w2) <= 20
            and 2 <= len(w3) <= 20
            and w1 not in STOPWORDS
            and w3 not in STOPWORDS
            and (w2 not in STOPWORDS or w2 in _CONNECTOR_STOPWORDS)
        ):
            ng = f"{w1} {w2} {w3}"
            ngrams.add(ng)
            if cap1 or cap2 or cap3:
                mid_cap_ngrams.add(ng)

    return list(ngrams), mid_cap_ngrams


def _extract_ngrams(text: str) -> List[str]:
    ngrams, _ = _extract_ngrams_with_caps(text)
    return ngrams


def _stratified_sample_indices(indices: List[int], max_samples: int) -> List[int]:
    """Return up to `max_samples` indices evenly stratified across `indices`."""
    if max_samples <= 0 or not indices:
        return []
    if len(indices) <= max_samples:
        return list(indices)
    if max_samples == 1:
        return [indices[0]]
    step = (len(indices) - 1) / (max_samples - 1)
    return [indices[round(i * step)] for i in range(max_samples)]


# Maximum token length emitted by `_extract_ngrams_with_caps` (1-to-3-grams).
_MAX_NGRAM_TOKENS = 3


def _is_sub_ngram(shorter: str, longer: str) -> bool:
    """Return True if `shorter` is a strict contiguous token sub-phrase of `longer`."""
    if len(shorter) >= len(longer):
        return False
    return f" {shorter} " in f" {longer} "


def _build_excluded_sub_ngrams(
    normalized_excluded: Set[str],
    max_ngram_tokens: int = _MAX_NGRAM_TOKENS,
) -> Set[str]:
    """Expand normalized excluded terms into a set containing each term and all
    contiguous 1-to-`max_ngram_tokens` space-delimited sub-phrases for O(1) lookup.
    """
    excluded_sub_ngrams: Set[str] = set()
    for ex in normalized_excluded:
        if not ex:
            continue
        excluded_sub_ngrams.add(ex)
        parts = ex.split(" ")
        num_parts = len(parts)
        for i in range(num_parts):
            upper = min(num_parts, i + max_ngram_tokens)
            phrase = parts[i]
            if phrase:
                excluded_sub_ngrams.add(phrase)
            for j in range(i + 1, upper):
                phrase = f"{phrase} {parts[j]}"
                excluded_sub_ngrams.add(phrase)
    return excluded_sub_ngrams


def _normalize_term_key(term: str) -> str:
    """Normalize a term string to match `_extract_ngrams_with_caps` n-gram keys."""
    if not term:
        return ""
    cleaned = strip_subtitle_markup(term).replace("\u2019", "'").lower()
    tokens = _TOKEN_RE.findall(cleaned)
    return " ".join(tokens) if tokens else cleaned.strip()


def extract_verified_glossary_terms(proj_meta: Optional[Dict]) -> Set[str]:
    """Return normalized lowercase keys for project glossary terms already verified
    by deterministic glossary enforcement / QC validation (those with a defined
    translation or marked keep_original).
    """
    verified: Set[str] = set()
    if not proj_meta:
        return verified
    for entry in (proj_meta.get("glossary") or {}).get("terms", []) or []:
        raw_term = (entry.get("term") or "").strip()
        if not raw_term:
            continue
        has_translation = bool((entry.get("translation") or "").strip())
        keep_orig = bool(entry.get("keep_original", False))
        if not (has_translation or keep_orig):
            continue
        norm = _normalize_term_key(raw_term)
        if norm:
            verified.add(norm)
        verified.add(raw_term.lower())
    return verified


def _select_ledger_candidates(
    parsed_srt: List[Dict],
    reconcile_min_freq: int = 2,
    reconcile_max_terms: int = DEFAULT_RECONCILE_MAX_TERMS,
    reconcile_max_doc_freq_ratio: float = DEFAULT_RECONCILE_MAX_DOC_FREQ_RATIO,
    excluded_terms: Optional[Set[str]] = None,
) -> List[Tuple[str, List[int]]]:
    """Select and rank candidate terms by specificity while enforcing frequency bounds,
    excluding already-verified glossary terms, and dropping shorter sub-n-grams
    covered by a selected longer phrase.
    """
    if reconcile_max_terms <= 0 or not parsed_srt:
        return []

    excluded_sub_ngrams: Set[str] = set()
    if excluded_terms:
        normalized_excluded: Set[str] = set()
        for t in excluded_terms:
            if not t:
                continue
            norm = _normalize_term_key(t)
            if norm:
                normalized_excluded.add(norm)
            stripped = t.strip().lower()
            if stripped:
                normalized_excluded.add(stripped)
        if normalized_excluded:
            excluded_sub_ngrams = _build_excluded_sub_ngrams(normalized_excluded)

    ngram_to_lines: Dict[str, List[int]] = {}
    ngram_mid_cap_counts: Dict[str, int] = {}
    total_lines = 0

    for idx, line in enumerate(parsed_srt):
        orig = line.get("original", "") or ""
        if not orig.strip():
            continue
        total_lines += 1
        ngrams, mid_caps = _extract_ngrams_with_caps(orig)
        for ng in ngrams:
            bucket = ngram_to_lines.get(ng)
            if bucket is None:
                ngram_to_lines[ng] = [idx]
            else:
                bucket.append(idx)
            if ng in mid_caps:
                ngram_mid_cap_counts[ng] = ngram_mid_cap_counts.get(ng, 0) + 1

    if total_lines == 0:
        return []

    max_allowed_lines: Optional[int] = None
    if reconcile_max_doc_freq_ratio > 0:
        ceiling = int(total_lines * reconcile_max_doc_freq_ratio)
        if ceiling >= reconcile_min_freq:
            max_allowed_lines = ceiling

    scored: List[Tuple[float, int, int, str, List[int]]] = []
    denom_ratio = max(reconcile_max_doc_freq_ratio, 0.01)

    for ng, line_indices in ngram_to_lines.items():
        freq = len(line_indices)
        if freq < reconcile_min_freq:
            continue
        if max_allowed_lines is not None and freq > max_allowed_lines:
            continue
        if excluded_sub_ngrams and ng in excluded_sub_ngrams:
            continue

        word_count = ng.count(" ") + 1
        ngram_weight = 1.0 + 1.0 * (word_count - 1)  # 1.0, 2.0, 3.0
        mid_cap_ratio = ngram_mid_cap_counts.get(ng, 0) / freq
        cap_weight = 1.0 + 1.5 * mid_cap_ratio
        tf_weight = math.log1p(min(freq, DEFAULT_RECONCILE_MAX_OCCURRENCES_PER_TERM))
        doc_ratio = freq / total_lines
        idf_penalty = max(0.25, 1.0 - (doc_ratio / denom_ratio) * 0.75)

        score = ngram_weight * cap_weight * tf_weight * idf_penalty
        scored.append((score, word_count, -freq, ng, line_indices))

    if not scored:
        return []

    scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)

    selected: List[Tuple[str, List[int]]] = []
    selected_terms: List[str] = []

    for _score, _wc, _neg_freq, ng, line_indices in scored:
        if any(_is_sub_ngram(ng, existing) for existing in selected_terms):
            continue
        selected.append((ng, line_indices))
        selected_terms.append(ng)
        if len(selected) >= reconcile_max_terms:
            break

    return selected


def _format_ledger_prompt(
    target_lang_name: str,
    subtitle_lines: List[str],
    term_lines: List[str],
    include_json_schema: bool = False,
) -> str:
    base = (
        f"You are a translation alignment auditor. Given a list of English terms and the translated subtitle lines "
        f"they appear in, identify the exact target language ({target_lang_name}) translation (rendering) used for "
        f"each term in each line.\n"
        f"Do not translate the term yourself; extract the translation that was actually written in the translated text.\n\n"
        f"Lines:\n"
        f"{chr(10).join(subtitle_lines)}\n\n"
        f"Terms:\n"
        f"{chr(10).join(term_lines)}\n"
    )
    if not include_json_schema:
        return base
    return (
        f"{base}\n"
        f"Output JSON format:\n"
        f"{{\n"
        f"  \"t\": [\n"
        f"    {{\n"
        f"      \"k\": \"english term\",\n"
        f"      \"o\": [\n"
        f"        {{ \"i\": 0, \"r\": \"Greek/Target translation of the term\" }}\n"
        f"      ]\n"
        f"    }}\n"
        f"  ]\n"
        f"}}\n"
    )


def _clean_prompt_text(text: str) -> str:
    """Strip subtitle markup and collapse all whitespace for alignment prompts."""
    return " ".join(strip_subtitle_markup(text or "").split())


def _format_term_row(term: str, line_indices: List[int]) -> str:
    indices_str = ", ".join(str(idx) for idx in line_indices)
    return f'"{term}": [{indices_str}]'


def _build_ledger_prompt(
    parsed_srt: List[Dict],
    candidates: List[Tuple[str, List[int]]],
    target_lang_code: str,
    target_lang_name: str,
    reconcile_min_freq: int = 2,
    reconcile_max_occurrences_per_term: int = DEFAULT_RECONCILE_MAX_OCCURRENCES_PER_TERM,
    reconcile_prompt_token_budget: int = DEFAULT_RECONCILE_PROMPT_TOKEN_BUDGET,
    primary_lang_code: Optional[str] = None,
    include_json_schema: bool = False,
) -> Tuple[str, List[Tuple[str, List[int]]]]:
    """Build a deduplicated, bounded consistency alignment prompt using stratified
    occurrence sampling and incremental token accounting, enforcing a hard
    `estimate_tokens(prompt) <= reconcile_prompt_token_budget` cap.
    """
    if (
        not candidates
        or reconcile_max_occurrences_per_term <= 0
        or reconcile_prompt_token_budget <= 0
    ):
        return "", []

    line_cache: Dict[int, Tuple[str, int]] = {}

    def _get_line_entry(line_idx: int) -> Tuple[str, int]:
        cached = line_cache.get(line_idx)
        if cached is not None:
            return cached
        line = parsed_srt[line_idx]
        orig = _clean_prompt_text(line.get("original", "") or "")
        trans = _clean_prompt_text(
            get_entry_translation(
                line,
                target_lang_code,
                primary_lang_code=primary_lang_code,
            )
        )
        formatted = f'Line {line_idx}: "{orig}" -> "{trans}"'
        entry = (formatted, estimate_quarter_tokens(formatted))
        line_cache[line_idx] = entry
        return entry

    base_qt = estimate_quarter_tokens(
        _format_ledger_prompt(
            target_lang_name,
            [],
            [],
            include_json_schema=include_json_schema,
        )
    )
    current_qt = base_qt
    included_lines: Dict[int, str] = {}
    term_rows: List[str] = []
    included: List[Tuple[str, List[int]]] = []
    min_occ = max(1, reconcile_min_freq)

    def _measure_addition(term: str, line_indices: List[int]) -> Tuple[int, str, List[int]]:
        term_row = _format_term_row(term, line_indices)
        new_indices: List[int] = []
        seen_new: Set[int] = set()
        lines_qt = 0
        for idx in line_indices:
            if idx not in included_lines and idx not in seen_new:
                seen_new.add(idx)
                new_indices.append(idx)
                lines_qt += _get_line_entry(idx)[1]
        if new_indices:
            sep_lines = len(new_indices) if included_lines else (len(new_indices) - 1)
        else:
            sep_lines = 0
        term_qt = estimate_quarter_tokens(term_row)
        sep_term = 1 if term_rows else 0
        return lines_qt + sep_lines + term_qt + sep_term, term_row, new_indices

    for term, all_indices in candidates:
        translated_indices = [
            idx
            for idx in all_indices
            if 0 <= idx < len(parsed_srt)
            and _clean_prompt_text(
                get_entry_translation(
                    parsed_srt[idx],
                    target_lang_code,
                    primary_lang_code=primary_lang_code,
                )
            )
        ]
        if len(translated_indices) < min_occ:
            continue

        sampled = _stratified_sample_indices(translated_indices, reconcile_max_occurrences_per_term)
        if len(sampled) < min_occ:
            continue

        delta_qt, term_row, new_indices = _measure_addition(term, sampled)
        if (current_qt + delta_qt) // 4 <= reconcile_prompt_token_budget:
            for idx in new_indices:
                included_lines[idx] = _get_line_entry(idx)[0]
            term_rows.append(term_row)
            included.append((term, sampled))
            current_qt += delta_qt
            continue

        # Try fitting a smaller stratified subset for this term down to min_occ.
        fitted_delta_qt: Optional[int] = None
        fitted_term_row: Optional[str] = None
        fitted_new_indices: Optional[List[int]] = None
        fitted_indices: Optional[List[int]] = None
        for k in range(len(sampled) - 1, min_occ - 1, -1):
            sub_indices = _stratified_sample_indices(translated_indices, k)
            sub_delta_qt, sub_term_row, sub_new_indices = _measure_addition(term, sub_indices)
            if (current_qt + sub_delta_qt) // 4 <= reconcile_prompt_token_budget:
                fitted_delta_qt = sub_delta_qt
                fitted_term_row = sub_term_row
                fitted_new_indices = sub_new_indices
                fitted_indices = sub_indices
                break

        if (
            fitted_delta_qt is not None
            and fitted_term_row is not None
            and fitted_new_indices is not None
            and fitted_indices is not None
        ):
            for idx in fitted_new_indices:
                included_lines[idx] = _get_line_entry(idx)[0]
            term_rows.append(fitted_term_row)
            included.append((term, fitted_indices))
            current_qt += fitted_delta_qt
        else:
            break

    if not included:
        return "", []

    subtitle_lines = [included_lines[idx] for idx in sorted(included_lines)]
    prompt = _format_ledger_prompt(
        target_lang_name,
        subtitle_lines,
        term_rows,
        include_json_schema=include_json_schema,
    )

    # Single final hard-cap verification (defensive trim if estimate_tokens is ever overridden).
    while included and estimate_tokens(prompt) > reconcile_prompt_token_budget:
        included.pop()
        term_rows.pop()
        if not included:
            return "", []
        remaining_indices = sorted({idx for _, idxs in included for idx in idxs})
        subtitle_lines = [included_lines[idx] for idx in remaining_indices]
        prompt = _format_ledger_prompt(
            target_lang_name,
            subtitle_lines,
            term_rows,
            include_json_schema=include_json_schema,
        )

    return prompt, included


def save_suggestions(project_name: str, new_suggestions: List[Dict]):
    import json
    suggestions_file = storage.project_dir(project_name) / "suggestions.json"
    existing = []
    if suggestions_file.exists():
        try:
            with open(suggestions_file, 'r', encoding='utf-8') as f:
                existing = json.load(f)
        except Exception:
            existing = []
    
    sug_dict = {s["term"]: s for s in existing}
    for s in new_suggestions:
        sug_dict[s["term"]] = s

    suggestions_file.parent.mkdir(parents=True, exist_ok=True)
    with open(suggestions_file, 'w', encoding='utf-8') as f:
        json.dump(list(sug_dict.values()), f, indent=2, ensure_ascii=False)


async def build_intra_episode_ledger(
    project_name: str,
    parsed_srt: List[Dict],
    target_lang_code: str,
    target_lang_name: str,
    reconcile_min_freq: int = 2,
    reconcile_max_terms: Optional[int] = DEFAULT_RECONCILE_MAX_TERMS,
    reconcile_max_occurrences_per_term: Optional[int] = DEFAULT_RECONCILE_MAX_OCCURRENCES_PER_TERM,
    reconcile_prompt_token_budget: Optional[int] = DEFAULT_RECONCILE_PROMPT_TOKEN_BUDGET,
    reconcile_max_doc_freq_ratio: float = DEFAULT_RECONCILE_MAX_DOC_FREQ_RATIO,
    min_dominant_ratio: float = DEFAULT_MIN_DOMINANT_RATIO,
    project_meta: Optional[Dict] = None,
    exclude_glossary_terms: bool = True,
    preselected_candidates: Optional[List[Tuple[str, List[int]]]] = None,
) -> List[Dict]:
    """Scan parsed_srt, build occurrences, call GenAI to align renderings,
    and find terms with target drift (different stems).
    """
    max_terms = DEFAULT_RECONCILE_MAX_TERMS if reconcile_max_terms is None else reconcile_max_terms
    max_occ = (
        DEFAULT_RECONCILE_MAX_OCCURRENCES_PER_TERM
        if reconcile_max_occurrences_per_term is None
        else reconcile_max_occurrences_per_term
    )
    token_budget = (
        DEFAULT_RECONCILE_PROMPT_TOKEN_BUDGET
        if reconcile_prompt_token_budget is None
        else reconcile_prompt_token_budget
    )

    proj_meta = project_meta if project_meta is not None else (storage.load_project_metadata(project_name) or {})
    glossary_terms = {
        t.get("term", "").strip().lower(): (t.get("translation") or "").strip()
        for t in (proj_meta.get("glossary") or {}).get("terms", []) or []
        if (t.get("term") or "").strip()
    }
    verified_glossary_terms = extract_verified_glossary_terms(proj_meta) if exclude_glossary_terms else None

    if preselected_candidates is not None:
        candidates = preselected_candidates
    else:
        candidates = _select_ledger_candidates(
            parsed_srt=parsed_srt,
            reconcile_min_freq=reconcile_min_freq,
            reconcile_max_terms=max_terms,
            reconcile_max_doc_freq_ratio=reconcile_max_doc_freq_ratio,
            excluded_terms=verified_glossary_terms,
        )
    if not candidates:
        return []

    primary_lang_code = to_code(proj_meta.get("target_language", "Greek"))
    from utils.model_resolver import resolve_model
    from utils.structured_output import use_structured_output
    model_name = resolve_model("consistency", proj_meta)
    structured_active = use_structured_output(model_name)

    prompt, included_candidates = _build_ledger_prompt(
        parsed_srt=parsed_srt,
        candidates=candidates,
        target_lang_code=target_lang_code,
        target_lang_name=target_lang_name,
        reconcile_min_freq=reconcile_min_freq,
        reconcile_max_occurrences_per_term=max_occ,
        reconcile_prompt_token_budget=token_budget,
        primary_lang_code=primary_lang_code,
        include_json_schema=not structured_active,
    )
    if not prompt or not included_candidates:
        return []

    allowed_indices_by_term: Dict[str, Set[int]] = {}
    for cand_term, cand_indices in included_candidates:
        allowed_indices_by_term.setdefault(cand_term.strip().lower(), set()).update(cand_indices)

    try:
        from pydantic import BaseModel, Field
        from typing import List as TypingList

        class Occurrence(BaseModel):
            i: int = Field(description="0-based line index matching the input")
            r: str = Field(description="The exact translation of the term used in this line")

        class TermRenderings(BaseModel):
            k: str = Field(description="The English term")
            o: TypingList[Occurrence] = Field(description="Occurrences of the term in the listed lines")

        class LedgerResponse(BaseModel):
            t: TypingList[TermRenderings] = Field(description="Aligned renderings for each term")

        from adk_agents.llm_factory import generate
        response_text = await generate(
            model_name=model_name,
            prompt=prompt,
            system_instruction="You are a professional subtitle consistency reviewer.",
            temperature=0.1,
            response_schema=LedgerResponse,
            role="consistency",
        )

        import json
        from utils.structured_output import strip_reasoning_blocks
        clean_text = strip_reasoning_blocks(response_text)

        clean_candidate = clean_text.strip()
        if clean_candidate.startswith("```json"):
            clean_candidate = clean_candidate[7:]
        elif clean_candidate.startswith("```"):
            clean_candidate = clean_candidate[3:]
        if clean_candidate.endswith("```"):
            clean_candidate = clean_candidate[:-3]
        clean_candidate = clean_candidate.strip()

        match = re.search(r'(\{.*\})|(\[.*\])', clean_candidate, re.DOTALL)
        if match:
            clean_candidate = match.group(0)

        parsed = json.loads(clean_candidate)
        if not isinstance(parsed, dict):
            return []
        terms_data = parsed.get("t")
        if terms_data is None:
            terms_data = parsed.get("terms", [])
        if not isinstance(terms_data, list):
            return []

        drift_findings = []
        new_suggestions = []

        lang_hint = target_lang_name or target_lang_code
        is_greek = to_code(lang_hint) == "el" or to_code(target_lang_code) == "el"
        norm_lang = "el" if is_greek else lang_hint
        processed_terms: Set[str] = set()

        for t_entry in terms_data:
            if not isinstance(t_entry, dict):
                continue
            raw_term = t_entry.get("k")
            if raw_term is None:
                raw_term = t_entry.get("term")
            term = raw_term.strip() if isinstance(raw_term, str) else ""
            occurrences = t_entry.get("o")
            if occurrences is None:
                occurrences = t_entry.get("occurrences")
            if not term or not isinstance(occurrences, list) or not occurrences:
                continue

            term_key = term.lower()
            allowed_indices = allowed_indices_by_term.get(term_key)
            if not allowed_indices or term_key in processed_terms:
                continue
            processed_terms.add(term_key)

            stemmed_groups: Dict[Tuple[str, ...], List[Tuple[int, str]]] = {}
            seen_indices: Set[int] = set()
            for occ in occurrences:
                if not isinstance(occ, dict):
                    continue
                idx = occ.get("i")
                if idx is None:
                    idx = occ.get("line_index")
                raw_rendering = occ.get("r")
                if raw_rendering is None:
                    raw_rendering = occ.get("rendering")
                rendering = raw_rendering.strip() if isinstance(raw_rendering, str) else ""
                if (
                    not rendering
                    or isinstance(idx, bool)
                    or not isinstance(idx, int)
                    or idx not in allowed_indices
                    or idx < 0
                    or idx >= len(parsed_srt)
                    or idx in seen_indices
                ):
                    continue

                stem = tuple(
                    tokenize_and_normalize(
                        rendering,
                        lang=norm_lang,
                        stem_tokens=is_greek,
                    )
                )
                if not stem:
                    continue

                seen_indices.add(idx)
                stemmed_groups.setdefault(stem, []).append((idx, rendering))

            total_valid = sum(len(v) for v in stemmed_groups.values())
            if total_valid == 0:
                continue

            glossary_translation = glossary_terms.get(term_key)
            glossary_stem = (
                tuple(
                    tokenize_and_normalize(
                        glossary_translation,
                        lang=norm_lang,
                        stem_tokens=is_greek,
                    )
                )
                if glossary_translation
                else ()
            )

            if glossary_translation and glossary_stem:
                canonical_rendering = glossary_translation
                canonical_stem = glossary_stem
            else:
                if len(stemmed_groups) <= 1:
                    continue
                sorted_stems = sorted(stemmed_groups.items(), key=lambda x: len(x[1]), reverse=True)
                majority_count = len(sorted_stems[0][1])
                if (majority_count / total_valid) < min_dominant_ratio:
                    continue
                canonical_stem = sorted_stems[0][0]
                raw_renderings = [r for _, r in sorted_stems[0][1]]
                canonical_rendering = max(set(raw_renderings), key=raw_renderings.count)

            minority_lines = []
            for stem, occ_list in stemmed_groups.items():
                if stem != canonical_stem:
                    for idx, _rendering in occ_list:
                        minority_lines.append({
                            "index": idx,
                            "original": parsed_srt[idx].get("original", ""),
                            "current_translation": get_entry_translation(
                                parsed_srt[idx],
                                target_lang_code,
                                primary_lang_code=primary_lang_code,
                            ),
                        })

            if minority_lines:
                drift_findings.append({
                    "term": term,
                    "canonical": canonical_rendering,
                    "minority_lines": minority_lines,
                })

                new_suggestions.append({
                    "term": term,
                    "suggested_translation": canonical_rendering,
                    "occurrences": total_valid,
                    "accepted": False,
                })

        if new_suggestions:
            save_suggestions(project_name, new_suggestions)

        return drift_findings

    except Exception as e:
        import logging
        logger = logging.getLogger(__name__)
        logger.error(f"Failed to build intra-episode ledger: {e}")
        return []
