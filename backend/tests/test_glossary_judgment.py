"""
Glossary with judgment
======================
A glossary term is the agreed rendering of a name or term, not of every occurrence of the same
letters: "Load" (the menu command) is not "a heavy load", "Ren" is not inside "current". These
tests pin how terms are found (whole words, plurals, names case-sensitively, everyday words only
where used as the term), how briefs word them ("only as …"), that the glossary check leaves
ambiguous terms to the translator, and that agents cannot add plain everyday words as terms.
The vocabulary of a show is read from its episodes once and then kept on disk until a data file
changes.
"""

import json
import threading
import time

import pytest

from utils import glossary_judgment, paths, storage
from utils.glossary_judgment import (
    Matcher, accept_new_term, brief_lines, is_ambiguous, missing_terms, project_vocabulary, vocabulary,
)

TERMS = [
    {"term": "Load", "translation": "Φόρτωση", "type": "other", "sense": "the menu command"},
    {"term": "Ren", "translation": "Ρεν", "type": "character", "case_sensitive": True},
    {"term": "Titan", "translation": "Τιτάνας", "type": "other"},
    {"term": "Survey Corps", "translation": "Σώμα Αναγνώρισης", "type": "organization"},
    {"term": "Pillar", "translation": "Πυλώνας", "type": "title"},
    {"term": "Rose", "translation": "Ρόουζ", "type": "character", "case_sensitive": True},
]
VOCAB = vocabulary(["carry the load", "a heavy load", "the load is", "the pillar fell", "a pillar of", "pillar"] * 2)


def names(hits):
    return sorted(h["term"] for h in hits)


def test_whole_words_only():
    m = Matcher(TERMS, VOCAB)
    assert names(m.find("The current is strong.")) == []
    assert names(m.find("Ren, wait for me!")) == ["Ren"]


def test_everyday_word_counts_only_where_used_as_the_term():
    m = Matcher(TERMS, VOCAB)
    assert names(m.find("You carry a heavy load.")) == []
    assert names(m.find("Load the game.")) == []             # sentence start: could be the verb
    assert names(m.find("Select Load to continue.")) == ["Load"]
    assert names(m.find("The pillar collapsed.")) == []
    assert names(m.find("He became a Pillar last year.")) == ["Pillar"]


def test_plurals_possessives_phrases_and_case():
    m = Matcher(TERMS, VOCAB)
    assert names(m.find("Titans are coming!")) == ["Titan"]
    assert names(m.find("The Titan's arm moved.")) == ["Titan"]
    assert names(m.find("The Survey Corps rides out.")) == ["Survey Corps"]
    assert names(m.find("A rose garden.")) == []              # names are case-sensitive
    assert names(m.find("Rose said no.")) == ["Rose"]


def test_brief_lines_say_in_which_sense():
    m = Matcher(TERMS, VOCAB)
    lines = brief_lines(m.find_all(["Select Load to continue.", "He became a Pillar.", "The Survey Corps rides."]))
    assert "- Load → Φόρτωση  (other) — only as the menu command" in lines
    assert any(line.startswith("- Pillar → Πυλώνας") and "only as a title or form of address" in line for line in lines)
    assert "- Survey Corps → Σώμα Αναγνώρισης  (organization)" in lines


def test_glossary_check_leaves_ambiguous_terms_to_the_translator():
    m = Matcher(TERMS, VOCAB)
    assert missing_terms("Select Load to continue.", "Πάτα Συνέχεια.", m) == []
    assert names(missing_terms("The Survey Corps rides out.", "Η ομάδα φεύγει.", m)) == ["Survey Corps"]
    assert missing_terms("The Survey Corps rides out.", "Το Σώμα Αναγνώρισης φεύγει.", m) == []


def test_ambiguity():
    assert is_ambiguous({"term": "Load"}, VOCAB)
    assert is_ambiguous({"term": "Eren", "sense": "the boy"}, VOCAB)
    assert not is_ambiguous({"term": "Eren"}, VOCAB)
    assert not is_ambiguous({"term": "Load", "keep_original": True}, VOCAB)


def test_new_terms_must_not_be_plain_everyday_words():
    assert not accept_new_term({"term": "load", "translation": "φορτίο"}, VOCAB)
    assert accept_new_term({"term": "Load", "translation": "Φόρτωση", "sense": "the menu command"}, VOCAB)
    assert accept_new_term({"term": "Johnny", "translation": "Τζόνι"}, VOCAB)
    assert accept_new_term({"term": "Survey Corps", "translation": "Σώμα Αναγνώρισης"}, VOCAB)


# ===========================================================================
# The everyday words of a show, kept on disk
# ===========================================================================

def _cues(*lines):
    return [{"index": i + 1, "start": "00:00:01,000", "end": "00:00:02,000", "original": text}
            for i, text in enumerate(lines)]


def _cache_file(name="Vocab Show"):
    return paths.DATA_DIR / "cache" / "vocab" / f"{name}.json"


@pytest.fixture
def show():
    glossary_judgment._VOCAB.clear()
    storage.create_project("Vocab Show", {"show_name": "Vocab Show", "target_language": "Greek"})
    storage.save_episode("Vocab Show", "S01E01", _cues("The ominous door creaked.", "An ominous sound, so ominous."))
    storage.save_episode("Vocab Show", "S01E02", _cues("Nothing here.", "Nothing at all."))
    yield "Vocab Show"
    glossary_judgment._VOCAB.clear()


@pytest.fixture
def loads(monkeypatch):
    """Every episode read through storage.load_episode_data, as (project, episode)."""
    calls = []
    real = storage.load_episode_data

    def counting(project, episode):
        calls.append((project, episode))
        return real(project, episode)

    monkeypatch.setattr(storage, "load_episode_data", counting)
    return calls


def test_vocabulary_comes_from_disk_while_the_episode_files_are_unchanged(show, loads):
    first = project_vocabulary(show)
    assert "ominous" in first and "creaked" not in first  # seen three times in lowercase: an everyday word
    assert sorted(loads) == [(show, "S01E01"), (show, "S01E02")]
    cache = _cache_file()
    assert cache.is_file()
    assert [p.name for p in cache.parent.iterdir()] == ["Vocab Show.json"]  # no temp file left behind
    saved = json.loads(cache.read_text(encoding="utf-8"))
    assert saved["version"] == 1 and "ominous" in saved["words"].split()

    glossary_judgment._VOCAB.clear()  # the server starts again
    loads.clear()
    assert project_vocabulary(show) == first
    assert loads == []  # no episode was read
    assert project_vocabulary(show) is project_vocabulary(show)  # repeats come from memory


def test_a_changed_episode_file_rebuilds_the_vocabulary(show, loads):
    assert "zorblax" not in project_vocabulary(show)
    storage.save_episode(show, "S01E02", _cues("A zorblax.", "The zorblax again.", "One more zorblax."))
    glossary_judgment._VOCAB.clear()
    loads.clear()
    after = project_vocabulary(show)
    assert "zorblax" in after and len(loads) == 2  # the cache did not match: both files were read
    glossary_judgment._VOCAB.clear()
    loads.clear()
    assert project_vocabulary(show) == after and loads == []  # and the new result is the cached one


def test_a_new_episode_rebuilds_the_vocabulary_in_the_same_process(show):
    assert "quibble" not in project_vocabulary(show)
    storage.save_episode(show, "S01E03", _cues("a quibble", "the quibble", "no quibble"))
    assert "quibble" in project_vocabulary(show)


def test_an_unreadable_cache_is_ignored_and_replaced(show, loads):
    first = project_vocabulary(show)
    _cache_file().write_text("{not json", encoding="utf-8")
    glossary_judgment._VOCAB.clear()
    loads.clear()
    assert project_vocabulary(show) == first and len(loads) == 2
    assert json.loads(_cache_file().read_text(encoding="utf-8"))["version"] == 1


def test_a_cache_that_cannot_be_written_never_fails_the_translation(show):
    (paths.DATA_DIR / "cache").write_text("in the way", encoding="utf-8")  # cache/vocab cannot be created
    assert "ominous" in project_vocabulary(show)
    glossary_judgment._VOCAB.clear()
    assert "ominous" in project_vocabulary(show)


def test_the_cache_folder_is_read_from_the_data_dir_when_asked(show, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    monkeypatch.setattr(paths, "DATA_DIR", elsewhere)
    project_vocabulary(show)
    assert (elsewhere / "cache" / "vocab" / "Vocab Show.json").is_file()


def test_cache_file_names_are_safe_and_stay_apart():
    odd = glossary_judgment._vocab_cache_file('Show: "Part 2"?')
    assert odd.parent == paths.DATA_DIR / "cache" / "vocab" and odd.suffix == ".json"
    assert not set(odd.name) & set('<>:"/\\|?*')
    assert odd != glossary_judgment._vocab_cache_file('Show_ _Part 2__')  # cleaning up must not merge two names
    assert glossary_judgment._vocab_cache_file("Plain Show").name == "Plain Show.json"


def test_lanes_asking_together_read_the_episodes_once(show, monkeypatch):
    reads = []
    real = storage.load_episode_data

    def slow(project, episode):
        reads.append(episode)
        time.sleep(0.05)
        return real(project, episode)

    monkeypatch.setattr(storage, "load_episode_data", slow)
    gate, results = threading.Barrier(3), []

    def ask():
        gate.wait()
        results.append(project_vocabulary(show))

    threads = [threading.Thread(target=ask) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(results) == 3 and all(r == results[0] for r in results)
    assert sorted(reads) == ["S01E01", "S01E02"]


def test_a_show_without_episodes_has_only_the_common_words():
    glossary_judgment._VOCAB.clear()
    storage.create_project("Empty Show", {"show_name": "Empty Show", "target_language": "Greek"})
    assert project_vocabulary("Empty Show") == glossary_judgment.COMMON_WORDS
    assert project_vocabulary("not/a/project") == glossary_judgment.COMMON_WORDS
    assert not _cache_file("Empty Show").exists()
    glossary_judgment._VOCAB.clear()


def test_matcher_allow_overlapping_and_enforce_case_sensitive():
    terms = [
        {"term": "Shadow Blade", "translation": "Σκιώδης Λεπίδα"},
        {"term": "Blade", "translation": "Λεπίδα"},
        {"term": "Will", "translation": "Γουίλ", "case_sensitive": True},
        {"term": "Light", "translation": "Λάιτ"},
    ]
    m = Matcher(terms, glossary_judgment.COMMON_WORDS)

    # Default behavior stays greedy (non-overlapping) and filters sentence-initial everyday words
    assert names(m.find("He drew the Shadow Blade.")) == ["Shadow Blade"]
    assert names(m.find("WILL!")) == []
    assert names(m.find("Light the fire.")) == []
    assert names(m.find("Turn off the light.")) == []

    # Opt-in QC mode matches overlapping multi-word + single-word terms and enforces explicit case_sensitive=True
    assert names(m.find("He drew the Shadow Blade.", allow_overlapping=True)) == ["Blade", "Shadow Blade"]
    assert names(m.find("WILL!", enforce_case_sensitive=True)) == ["Will"]
    assert names(m.find("I will help you.", enforce_case_sensitive=True)) == []
    assert names(m.find("Light the fire.", enforce_case_sensitive=True)) == []
    assert names(m.find("Turn off the light.", enforce_case_sensitive=True)) == []


def test_full_token_case_matching_for_acronyms_inflections_mixed_case_and_shouting():
    from utils.text_normalize import tokens_match_case

    # Direct helper checks
    assert tokens_match_case(["IT"], ["IT"])
    assert not tokens_match_case(["IT"], ["It"])
    assert not tokens_match_case(["IT"], ["it"])
    assert tokens_match_case(["IT"], ["IT's"], allow_inflection=True)
    assert tokens_match_case(["IT"], ["IT’s"], allow_inflection=True)
    assert not tokens_match_case(["IT"], ["It's"], allow_inflection=True)
    assert tokens_match_case(["AI"], ["AIs"], allow_inflection=True)
    assert not tokens_match_case(["AI"], ["Ais"], allow_inflection=True)
    assert tokens_match_case(["Will"], ["WILL"])
    assert tokens_match_case(["Will"], ["WILL'S"], allow_inflection=True)
    assert tokens_match_case(["iPhone"], ["iPhone"])
    assert tokens_match_case(["iPhone"], ["IPHONE"])
    assert not tokens_match_case(["iPhone"], ["Iphone"])
    assert not tokens_match_case(["load"], ["LOAD"])
    assert not tokens_match_case(["Will"], ["HELLO"])

    terms = [
        {"term": "IT", "translation": "Πληροφορική", "case_sensitive": True},
        {"term": "US", "translation": "ΗΠΑ", "case_sensitive": True},
        {"term": "AI", "translation": "Τεχνητή Νοημοσύνη", "case_sensitive": True},
        {"term": "iPhone", "translation": "iPhone", "case_sensitive": True},
        {"term": "Will", "translation": "Γουίλ", "case_sensitive": True},
    ]
    m = Matcher(terms, glossary_judgment.COMMON_WORDS)

    # Sentence-initial everyday words must not match uppercase acronyms
    assert names(m.find("It is raining outside.", enforce_case_sensitive=True)) == []
    assert names(m.find("It's raining outside.", enforce_case_sensitive=True)) == []
    assert names(m.find("Us? We didn't do it!", enforce_case_sensitive=True)) == []
    assert names(m.find("Ai is the best idol.", enforce_case_sensitive=True)) == []
    assert names(m.find("Ais are not acronyms.", enforce_case_sensitive=True)) == []

    # True uppercase acronyms and their inflected forms must match
    assert names(m.find("Call IT now.", enforce_case_sensitive=True)) == ["IT"]
    assert names(m.find("IT's servers are down.", enforce_case_sensitive=True)) == ["IT"]
    assert names(m.find("IT’s servers are down.", enforce_case_sensitive=True)) == ["IT"]
    assert names(m.find("He left the US.", enforce_case_sensitive=True)) == ["US"]
    assert names(m.find("The US's policy changed.", enforce_case_sensitive=True)) == ["US"]
    assert names(m.find("The AI answered.", enforce_case_sensitive=True)) == ["AI"]
    assert names(m.find("The AIs answered.", enforce_case_sensitive=True)) == ["AI"]
    assert names(m.find("The AI's answer was clear.", enforce_case_sensitive=True)) == ["AI"]

    # Mixed-case terms match exact or all-caps shouting, not title-cased variants
    assert names(m.find("Check your iPhone.", enforce_case_sensitive=True)) == ["iPhone"]
    assert names(m.find("CHECK YOUR IPHONE!", enforce_case_sensitive=True)) == ["iPhone"]
    assert names(m.find("Iphone is misspelled.", enforce_case_sensitive=True)) == []

    # Shouting cues on proper nouns remain matched
    assert names(m.find("WILL!", enforce_case_sensitive=True)) == ["Will"]
    assert names(m.find("WILL'S jacket is here!", enforce_case_sensitive=True)) == ["Will"]


def test_missing_terms_single_pass_tokenization_and_lazy_unique_stemming(monkeypatch):
    from utils import text_normalize

    terms = [
        {"term": "Titan", "translation": "Τιτάνας", "type": "other"},
        {"term": "Survey Corps", "translation": "Σώμα Αναγνώρισης", "type": "organization"},
        {"term": "Wall Maria", "translation": "Τείχος Μαρία", "type": "location"},
        {"term": "Commander", "translation": "Διοικητής", "type": "title"},
        {"term": "Load", "translation": "Φόρτωση", "type": "other", "sense": "the menu command"},
        {"term": "Levi", "translation": "Levi", "type": "character", "keep_original": True},
    ]

    tok_calls = []
    stem_calls = []
    real_tok = text_normalize.tokenize_and_normalize
    real_stem = text_normalize.stem_greek

    def counting_tok(text, lang="Greek", stem_tokens=False):
        tok_calls.append((text, lang, stem_tokens))
        return real_tok(text, lang, stem_tokens=stem_tokens)

    def counting_stem(word):
        stem_calls.append(word)
        return real_stem(word)

    monkeypatch.setattr(text_normalize, "tokenize_and_normalize", counting_tok)
    monkeypatch.setattr(text_normalize, "stem_greek", counting_stem)

    # Matcher.__init__ must not eagerly tokenize or stem target translations
    m = Matcher(terms, VOCAB)
    assert tok_calls == []
    assert stem_calls == []

    # No checkable terms -> skip line tokenization and stemming completely
    assert missing_terms("Nothing matches here.", "Τίποτα δεν ταιριάζει.", m, "Greek") == []
    assert missing_terms("Select Load for Levi.", "Πάτα εδώ για τον Levi.", m, "Greek") == []
    assert tok_calls == []
    assert stem_calls == []

    # Exact token matches across 4 terms -> line tokenized once, 0 Greek stem calls
    src_four = "The Commander led the Survey Corps past Wall Maria against the Titan."
    exact_line = "Ο Διοικητής οδήγησε το Σώμα Αναγνώρισης πέρα από το Τείχος Μαρία ενάντια στον Τιτάνας."
    assert missing_terms(src_four, exact_line, m, "Greek") == []
    assert sum(1 for text, _, _ in tok_calls if text == exact_line) == 1
    assert stem_calls == []

    # Second exact line with an alias target language ("el") reuses cached target tokens -> 1 total call (the line)
    tok_calls.clear()
    exact_line_2 = "<i>Ο Διοικητής</i> με το Σώμα Αναγνώρισης στο Τείχος Μαρία είδε Τιτάνας."
    assert missing_terms(src_four, exact_line_2, m, "el") == []
    assert tok_calls == [(exact_line_2, "el", False)]
    assert stem_calls == []

    # Declined Greek forms across 4 matched terms with repeated tokens in the line:
    # tokenize_and_normalize is called once for the line, and stem_greek at most once per unique line token
    # (plus once per unique term token not already stemmed).
    tok_calls.clear()
    stem_calls.clear()
    declined_line = (
        "<i>Ο Διοικητή</i> και του Διοικητή του Σώματος Αναγνώρισης "
        "του Τείχους Μαρία και των Τιτάνων και των Τιτάνων."
    )
    assert missing_terms(src_four, declined_line, m, "gre") == []
    assert tok_calls == [(declined_line, "el", False)]

    line_unique_tokens = set(real_tok(declined_line, "el", stem_tokens=False))
    # Every stemmed token must be stemmed at most once (no duplicate stem_greek calls for repeated line tokens)
    assert len(stem_calls) == len(set(stem_calls))
    assert line_unique_tokens.issubset(set(stem_calls))


def test_matcher_case_ok_reuses_cached_source_tokens(monkeypatch):
    terms = [
        {"term": "Ren", "translation": "Ρεν", "type": "character", "case_sensitive": True},
        {"term": "Shadow Blade", "translation": "Σκιώδης Λεπίδα", "type": "object", "case_sensitive": True},
    ]
    m = Matcher(terms, VOCAB)

    class _NoFindallToken:
        finditer = staticmethod(glossary_judgment._TOKEN.finditer)

        @staticmethod
        def findall(_text):
            raise AssertionError("_TOKEN.findall should not be called by _case_ok for cached terms")

    monkeypatch.setattr(glossary_judgment, "_TOKEN", _NoFindallToken)
    assert names(m.find("Ren drew the Shadow Blade.")) == ["Ren", "Shadow Blade"]
    assert names(m.find("ren drew the shadow blade.")) == []


def test_missing_terms_parity_with_contains_term():
    from utils.text_normalize import contains_term

    terms = [
        {"term": "Titan", "translation": "Τιτάνας", "type": "other"},
        {"term": "Survey Corps", "translation": "Σώμα Αναγνώρισης", "type": "organization"},
        {"term": "Wall Maria", "translation": "Τείχος Μαρία", "type": "location"},
        {"term": "Ren", "translation": "Ρεν", "type": "character", "case_sensitive": True},
        {"term": "Load", "translation": "Φόρτωση", "type": "other", "sense": "the menu command"},
        {"term": "Pillar", "translation": "Πυλώνας", "type": "title"},
        {"term": "Levi", "translation": "Levi", "type": "character", "keep_original": True},
        {"term": "BlankTerm", "translation": "   ", "type": "other"},
        {"term": "PunctTerm", "translation": "---", "type": "other"},
        {"term": "Guild", "translation": "Gremio", "type": "organization"},
        {"term": "Dragon Knight", "translation": "Chevalier Dragon", "type": "title"},
        {"term": "Shogun", "translation": "将軍", "type": "title"},
        {"term": "AI", "translation": "AI", "type": "other"},
        {"term": "Tanjiro", "translation": "탄지로", "type": "character"},
        {"term": "Hashira", "translation": "ทันจิโร่", "type": "character"},
    ]

    def reference_missing(source, translation, matcher, target_language):
        out = []
        for t in matcher.find(source):
            if t.get("ambiguous") or t.get("keep_original") or not (t.get("translation") or "").strip():
                continue
            if contains_term(translation or "", t["translation"], lang=target_language, normalization=True, stemming=True):
                continue
            out.append(t)
        return out

    cases = [
        # Declined Greek single-word and multi-word terms + markup
        (
            "Ren saw the Titans and the Survey Corps near Wall Maria.",
            "{\\an8}Η <i>Ρεν</i> είδε τους Τιτάνων και του Σώματος Αναγνώρισης\\Nκοντά στο Τείχους Μαρία.",
            "Greek",
        ),
        # Partial matches (some present declined, some missing)
        (
            "Ren saw the Titans and the Survey Corps near Wall Maria.",
            "Η Ρεν είδε τους Τιτάνες κοντά στο τείχος.",
            "el",
        ),
        # Ambiguous, keep_original, blank translation, punctuation-only translation
        (
            "Select Load as a Pillar with Levi, BlankTerm, and PunctTerm.",
            "Επίλεξε κάτι με τον Levi και ---.",
            "Greek",
        ),
        # Empty, None, whitespace-only, and markup-only translations
        ("The Survey Corps fights the Titan.", "", "Greek"),
        ("The Survey Corps fights the Titan.", None, "Greek"),
        ("The Survey Corps fights the Titan.", "   \t  ", "Greek"),
        ("The Survey Corps fights the Titan.", "{\\an8}<i></i>\\N\\h", "Greek"),
        # Multi-word order sensitivity
        ("The Survey Corps rides out.", "Αναγνώρισης Σώμα φεύγει.", "Greek"),
        # Non-Greek languages sharing the same Matcher instance
        ("The Guild welcomed the Dragon Knight.", "El gremio recibió al caballero.", "Spanish"),
        ("The Dragon Knight arrived.", "<i>Le Chevalier Dragon</i> est arrivé.", "French"),
        ("The Dragon Knight arrived.", "Le dragon est arrivé.", "fr"),
        ("The Shogun spoke.", "将軍が話した。", "Japanese"),
        ("The Shogun spoke.", "将軍说话了。", "zh-Hans"),
        ("The AI spoke.", "AIが話した。", "ja"),
        ("The AI spoke.", "MAINが話した。", "ja"),
        ("Tanjiro is ready.", "탄지로는 준비됐다.", "ko"),
        ("Tanjiro is ready.", "그는 준비됐다.", "Korean"),
        ("Hashira arrived.", "ทันจิโร่มาถึงแล้ว", "th"),
        ("The Guild is open.", "Welcome to the Guild!", "English"),
    ]

    shared_matcher = Matcher(terms, VOCAB)
    for source, translation, target_language in cases:
        got = missing_terms(source, translation, shared_matcher, target_language)
        expected = reference_missing(source, translation, shared_matcher, target_language)
        assert got == expected, f"Parity mismatch for ({source!r}, {translation!r}, {target_language!r})"



