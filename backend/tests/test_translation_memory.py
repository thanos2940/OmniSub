"""Translation Memory write-path resilience.

Regression for the concurrent-create race: two episodes translating at once both
see the table missing, both call create_table, the loser gets "already exists" and
must NOT crash with ``'NoneType' object has no attribute 'add'`` — it has to reopen
on a fresh connection and append.
"""

from collections import OrderedDict
import shutil

import numpy as np
import pytest

from utils.translation_memory import (
    OnnxMiniLMEmbedder,
    TranslationMemory,
    _text_hash,
    build_glossary_matcher,
    encode_texts_cached,
    filter_glossary_for_chunk,
    get_embedder,
)


class _FakeTable:
    def __init__(self):
        self.added = []

    def add(self, records):
        self.added.append(records)

    def delete(self, *a, **k):
        pass


class _FakeDB:
    """list_tables() reflects a (possibly stale) view; create_table always loses."""

    def __init__(self, tables):
        self._tables = dict(tables)

    def list_tables(self):
        return list(self._tables.keys())

    def create_table(self, name, data=None):
        raise RuntimeError("Table already exists")

    def open_table(self, name):
        return self._tables[name]


class _Embedder:
    def encode(self, lines, **kwargs):
        return [np.zeros(4, dtype=float) for _ in lines]


@pytest.fixture
def tm(tmp_path, monkeypatch):
    import utils.translation_memory as tmod
    monkeypatch.setattr(tmod, "TM_DIR", tmp_path)
    monkeypatch.setattr(tmod, "_EMBEDDING_VECTOR_CACHE", OrderedDict())   # its 4-dim vectors must not reach other tests
    obj = TranslationMemory("race_proj", lang_code="el")
    monkeypatch.setattr(obj, "_get_embedder", lambda: _Embedder())
    yield obj
    shutil.rmtree(tmp_path, ignore_errors=True)


def test_add_survives_lost_create_race(tm, monkeypatch):
    # Table not visible in our listing → create path → "already exists" → reopen.
    fake_table = _FakeTable()
    monkeypatch.setattr(tm, "_get_db", lambda: _FakeDB({}))   # empty listing
    monkeypatch.setattr(tm, "_reopen_table", lambda: fake_table)

    added = tm.add_translations(["hello"], ["γεια"], "S01E10")

    assert added == 1
    assert fake_table.added and fake_table.added[0][0]["source"] == "hello"


def test_add_handles_stale_listing_returning_none_table(tm, monkeypatch):
    # Table IS in the listing, but _get_table returns None (stale handle) → reopen.
    fake_table = _FakeTable()
    monkeypatch.setattr(tm, "_get_db", lambda: _FakeDB({TranslationMemory.TABLE_NAME: object()}))
    monkeypatch.setattr(tm, "_get_table", lambda: None)
    monkeypatch.setattr(tm, "_reopen_table", lambda: fake_table)

    added = tm.add_translations(["hello"], ["γεια"], "S01E10")

    assert added == 1
    assert fake_table.added


def test_add_raises_clear_error_when_table_unopenable(tm, monkeypatch):
    # Both create and reopen fail to yield a table → a clear RuntimeError, never an
    # opaque AttributeError on None.
    monkeypatch.setattr(tm, "_get_db", lambda: _FakeDB({}))
    monkeypatch.setattr(tm, "_reopen_table", lambda: None)

    with pytest.raises(RuntimeError):
        tm.add_translations(["hello"], ["γεια"], "S01E10")


def test_add_deduplicates_batch_and_supports_list_tables_response(tm, monkeypatch):
    class _Resp:
        tables = [TranslationMemory.TABLE_NAME]

    class _FakeTableOpt(_FakeTable):
        def __init__(self):
            super().__init__()
            self.optimized = 0

        def optimize(self, **kwargs):
            self.optimized += 1

    class _FakeDBResp(_FakeDB):
        def list_tables(self):
            return _Resp()

    fake_table = _FakeTableOpt()
    monkeypatch.setattr(tm, "_get_db", lambda: _FakeDBResp({TranslationMemory.TABLE_NAME: fake_table}))
    monkeypatch.setattr(TranslationMemory, "OPTIMIZE_EVERY_WRITES", 1)
    TranslationMemory._writes_since_optimize.clear()

    added = tm.add_translations(["a", "a", "a", "hello"], ["α", "α", "α", "γεια"], "S01E01")
    assert added == 2
    assert len(fake_table.added[0]) == 2
    assert fake_table.optimized == 1


def test_embedding_lru_cache_eviction(monkeypatch):
    import utils.translation_memory as tmod

    monkeypatch.setattr(tmod, "_EMBEDDING_VECTOR_CACHE", OrderedDict())
    monkeypatch.setattr(tmod, "_EMBEDDING_CACHE_MAX_ENTRIES", 3)

    calls = []

    class _CountingEmbedder:
        def encode(self, texts, **kwargs):
            calls.append(list(texts))
            return np.array(
                [[float(i + 1), 0.0, 0.0, 0.0] for i, _ in enumerate(texts)],
                dtype=np.float32,
            )

    embedder = _CountingEmbedder()

    # Fill cache to capacity (3 entries: a, b, c)
    encode_texts_cached(embedder, ["a", "b", "c"])
    assert len(tmod._EMBEDDING_VECTOR_CACHE) == 3

    # Touch "a" so "b" becomes the least recently used entry
    encode_texts_cached(embedder, ["a"])
    assert len(calls) == 1  # served from cache

    # Insert "d" -> should evict "b", keeping "c", "a", "d"
    encode_texts_cached(embedder, ["d"])
    assert len(tmod._EMBEDDING_VECTOR_CACHE) == 3
    assert _text_hash("b") not in tmod._EMBEDDING_VECTOR_CACHE
    assert _text_hash("a") in tmod._EMBEDDING_VECTOR_CACHE
    assert _text_hash("c") in tmod._EMBEDDING_VECTOR_CACHE
    assert _text_hash("d") in tmod._EMBEDDING_VECTOR_CACHE


def test_onnx_minilm_embedder_mean_pooling_and_l2_norm():
    class _FakeEncoding:
        def __init__(self, ids, attention_mask, type_ids):
            self.ids = ids
            self.attention_mask = attention_mask
            self.type_ids = type_ids

    class _FakeTokenizer:
        def encode_batch(self, texts):
            # Row 0: 2 real tokens + 1 padded token; Row 1: 3 real tokens
            return [
                _FakeEncoding([101, 200, 0], [1, 1, 0], [0, 0, 0]),
                _FakeEncoding([101, 300, 400], [1, 1, 1], [0, 0, 0]),
            ][: len(texts)]

    class _InputInfo:
        def __init__(self, name):
            self.name = name

    class _FakeSession:
        def get_inputs(self):
            return [_InputInfo("input_ids"), _InputInfo("attention_mask"), _InputInfo("token_type_ids")]

        def run(self, output_names, feed):
            batch = feed["input_ids"].shape[0]
            seq_len = feed["input_ids"].shape[1]
            # Construct (batch, seq_len, 384) where padded token has huge value 999.0
            out = np.zeros((batch, seq_len, 384), dtype=np.float32)
            # Row 0: token 0 = [3, 0, ...], token 1 = [1, 4, ...], token 2 (padded!) = [999, 999, ...]
            out[0, 0, 0] = 3.0
            out[0, 1, 0] = 1.0
            out[0, 1, 1] = 4.0
            out[0, 2, :] = 999.0
            # Row 1: all 3 tokens = [0, 0, 6, 0, ...]
            if batch > 1:
                out[1, :, 2] = 6.0
            return [out]

    embedder = OnnxMiniLMEmbedder(session=_FakeSession(), tokenizer=_FakeTokenizer())

    # Unnormalized mean pooling: Row 0 average of [3, 0] and [1, 4] -> [2.0, 2.0, 0, ...] (pad ignored)
    raw = embedder.encode(["hello", "world"], normalize_embeddings=False)
    assert raw.dtype == np.float32
    assert raw.shape == (2, 384)
    assert raw[0, 0] == pytest.approx(2.0)
    assert raw[0, 1] == pytest.approx(2.0)
    assert raw[0, 2] == pytest.approx(0.0)
    assert raw[1, 2] == pytest.approx(6.0)

    # Normalized: unit L2 norm
    normed = embedder.encode(["hello", "world"], normalize_embeddings=True)
    assert normed.dtype == np.float32
    assert normed.shape == (2, 384)
    assert np.linalg.norm(normed[0]) == pytest.approx(1.0, abs=1e-6)
    assert np.linalg.norm(normed[1]) == pytest.approx(1.0, abs=1e-6)
    assert normed[0, 0] == pytest.approx(1.0 / np.sqrt(2.0), abs=1e-6)
    assert normed[1, 2] == pytest.approx(1.0, abs=1e-6)

    # Empty input
    empty = embedder.encode([])
    assert empty.shape == (0, 384)
    assert empty.dtype == np.float32


def test_get_embedder_returns_none_when_onnxruntime_missing(monkeypatch):
    import builtins
    import utils.translation_memory as tmod

    monkeypatch.setattr(tmod, "_EMBEDDER_CACHE", {})
    real_import = builtins.__import__

    def _fake_import(name, *args, **kwargs):
        if name == "onnxruntime":
            raise ImportError("No module named 'onnxruntime'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fake_import)
    assert get_embedder("all-MiniLM-L6-v2") is None


def test_filter_glossary_for_chunk_default_common_words_filters_everyday_words():
    glossary = {
        "terms": [
            {"term": "Load", "translation": "Φόρτωση", "type": "other", "sense": "the menu command"},
            {"term": "Light", "translation": "Λάιτ", "type": "character"},
            {"term": "Power", "translation": "Πάουερ", "type": "character"},
            {"term": "Tanjiro", "translation": "Ταντζίρο", "type": "character"},
            {"term": "Survey Corps", "translation": "Σώμα Αναγνώρισης", "type": "organization"},
            {"term": "Dark World", "translation": "Σκοτεινός Κόσμος", "type": "location"},
        ]
    }
    # Everyday lowercase and sentence-start uses of COMMON_WORDS should be excluded;
    # proper nouns, multi-word terms, and mid-sentence capitalized terms should match.
    lines = [
        "Carry a heavy load down the stairs.",
        "Load the cargo before sunrise.",
        "Turn on the light, it is dark.",
        "Light the candles now.",
        "We need more power to escape.",
        "Tanjiro joined the Survey Corps in the dark world.",
    ]
    filtered = filter_glossary_for_chunk(glossary, lines)
    matched = {t["term"] for t in filtered["terms"]}
    assert matched == {"Tanjiro", "Survey Corps", "Dark World"}

    # Mid-sentence capitalized everyday words ARE matched as terms.
    mid_sentence = filter_glossary_for_chunk(
        glossary,
        ["Please select Load to continue.", "Tell Light that Power is waiting."],
    )
    assert {t["term"] for t in mid_sentence["terms"]} == {"Load", "Light", "Power"}


def test_filter_glossary_for_chunk_custom_vocab_and_explicit_empty_vocab():
    glossary = {
        "terms": [
            {"term": "Pillar", "translation": "Πυλώνας", "type": "title"},
            {"term": "Load", "translation": "Φόρτωση", "type": "other"},
            {"term": "Tanjiro", "translation": "Ταντζίρο", "type": "character"},
        ]
    }
    lines = [
        "The pillar collapsed during the quake.",
        "Pillar of stone stood nearby.",
        "You carry a heavy load.",
        "Tanjiro ran forward.",
    ]

    # With default COMMON_WORDS, "load" is filtered out, while "pillar" (not in COMMON_WORDS) still matches.
    default_matched = {t["term"] for t in filter_glossary_for_chunk(glossary, lines)["terms"]}
    assert default_matched == {"Pillar", "Tanjiro"}

    # With a custom project vocabulary containing "pillar" and "load", both everyday uses are excluded.
    custom_vocab = {"pillar", "load"}
    custom_matched = {t["term"] for t in filter_glossary_for_chunk(glossary, lines, vocab=custom_vocab)["terms"]}
    assert custom_matched == {"Tanjiro"}

    # Mid-sentence capitalized "Pillar" still matches even when "pillar" is in custom_vocab.
    mid = filter_glossary_for_chunk(glossary, ["He became a Pillar last year."], vocab=custom_vocab)
    assert {t["term"] for t in mid["terms"]} == {"Pillar"}

    # Passing an explicit empty set disables disambiguation (does not fall back to COMMON_WORDS).
    raw_matched = {t["term"] for t in filter_glossary_for_chunk(glossary, lines, vocab=set())["terms"]}
    assert raw_matched == {"Pillar", "Load", "Tanjiro"}


def test_filter_glossary_for_chunk_empty_inputs():
    assert filter_glossary_for_chunk({}, ["Hello world"]) == {"terms": []}
    assert filter_glossary_for_chunk({"terms": []}, ["Hello world"]) == {"terms": []}
    assert filter_glossary_for_chunk(None, ["Hello world"]) == {"terms": []}
    glossary = {"terms": [{"term": "Tanjiro", "translation": "Ταντζίρο"}]}
    assert filter_glossary_for_chunk(glossary, []) == {"terms": []}


def test_filter_glossary_for_chunk_prebuilt_matcher_matches_uncached_and_avoids_rebuilds(monkeypatch):
    from utils.glossary_judgment import Matcher

    assert build_glossary_matcher(None) is None
    assert build_glossary_matcher({}) is None
    assert build_glossary_matcher({"terms": []}) is None

    glossary = {
        "terms": [
            {"term": "Pillar", "translation": "Πυλώνας", "type": "title"},
            {"term": "Load", "translation": "Φόρτωση", "type": "other", "sense": "the menu command"},
            {"term": "Tanjiro", "translation": "Ταντζίρο", "type": "character"},
            {"term": "Survey Corps", "translation": "Σώμα Αναγνώρισης", "type": "organization"},
        ]
    }
    chunks = [
        [
            "The pillar collapsed during the quake.",
            "You carry a heavy load.",
            "Tanjiro joined the Survey Corps.",
        ],
        [
            "He became a Pillar last year.",
            "Please select Load to continue.",
        ],
        [],
    ]

    for vocab in (None, {"pillar", "load"}, set()):
        matcher = build_glossary_matcher(glossary, vocab=vocab)
        assert matcher is not None
        for lines in chunks:
            expected = filter_glossary_for_chunk(glossary, lines, vocab=vocab)
            actual = filter_glossary_for_chunk(glossary, lines, vocab=vocab, matcher=matcher)
            assert actual == expected

    init_calls = 0
    orig_init = Matcher.__init__

    def spy_init(self, *args, **kwargs):
        nonlocal init_calls
        init_calls += 1
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(Matcher, "__init__", spy_init)

    # Empty source_lines returns early without constructing a Matcher.
    assert filter_glossary_for_chunk(glossary, []) == {"terms": []}
    assert init_calls == 0

    # Building once and filtering multiple chunks constructs Matcher only once.
    prebuilt = build_glossary_matcher(glossary, vocab={"pillar", "load"})
    assert init_calls == 1
    for lines in chunks:
        filter_glossary_for_chunk(glossary, lines, vocab={"pillar", "load"}, matcher=prebuilt)
    assert init_calls == 1
def test_format_few_shot_block_ranks_verified_over_unverified_and_by_score():
    search_results = {}
    # 5 early unverified matches (cues 0..4, scores 0.81..0.85)
    for i in range(5):
        search_results[i] = [
            {
                "source": f"Early unverified line {i}",
                "target": f"Πρώιμη γραμμή {i}",
                "score": 0.81 + i * 0.01,
                "is_user_edited": False,
            }
        ]
    # 5 late verified matches (cues 100..104, scores 0.90..0.94)
    for i in range(5):
        search_results[100 + i] = [
            {
                "source": f"Late verified line {i}",
                "target": f"Επαληθευμένη γραμμή {i}",
                "score": 0.90 + i * 0.01,
                "is_user_edited": True,
            }
        ]

    block = TranslationMemory.format_few_shot_block(
        search_results,
        target_language="Greek",
        max_examples=5,
        exact_threshold=0.95,
        reused_indices=set(),
    )

    expected = (
        "Previous translations for reference:\n"
        "  EN: Late verified line 4\n"
        "  GR: Επαληθευμένη γραμμή 4 [verified]\n"
        "  EN: Late verified line 3\n"
        "  GR: Επαληθευμένη γραμμή 3 [verified]\n"
        "  EN: Late verified line 2\n"
        "  GR: Επαληθευμένη γραμμή 2 [verified]\n"
        "  EN: Late verified line 1\n"
        "  GR: Επαληθευμένη γραμμή 1 [verified]\n"
        "  EN: Late verified line 0\n"
        "  GR: Επαληθευμένη γραμμή 0 [verified]"
    )
    assert block == expected


def test_format_few_shot_block_verified_beats_higher_score_unverified_and_sorts_scores_desc():
    search_results = {
        0: [
            {"source": "Unverified high", "target": "Ανεπιβεβαίωτο υψηλό", "score": 0.94, "is_user_edited": False},
            {"source": "Unverified low", "target": "Ανεπιβεβαίωτο χαμηλό", "score": 0.82, "is_user_edited": False},
        ],
        10: [
            {"source": "Verified lower score", "target": "Επαληθευμένο", "score": 0.80, "is_user_edited": True},
        ],
    }

    block = TranslationMemory.format_few_shot_block(search_results, max_examples=3)
    lines = block.splitlines()
    assert lines == [
        "Previous translations for reference:",
        "  EN: Verified lower score",
        "  GR: Επαληθευμένο [verified]",
        "  EN: Unverified high",
        "  GR: Ανεπιβεβαίωτο υψηλό",
        "  EN: Unverified low",
        "  GR: Ανεπιβεβαίωτο χαμηλό",
    ]


def test_format_few_shot_block_deterministic_tie_breaking():
    # Equal (is_user_edited, score) ties break on (idx, norm_key, raw_source)
    # regardless of dict insertion order.
    hits_order_a = {
        5: [
            {"source": "Beta!", "target": "Βήτα", "score": 0.88, "is_user_edited": False},
            {"source": "Alpha!", "target": "Άλφα", "score": 0.88, "is_user_edited": False},
        ],
        2: [
            {"source": "Gamma", "target": "Γάμμα", "score": 0.88, "is_user_edited": False},
        ],
    }
    hits_order_b = {
        2: [
            {"source": "Gamma", "target": "Γάμμα", "score": 0.88, "is_user_edited": False},
        ],
        5: [
            {"source": "Alpha!", "target": "Άλφα", "score": 0.88, "is_user_edited": False},
            {"source": "Beta!", "target": "Βήτα", "score": 0.88, "is_user_edited": False},
        ],
    }

    block_a = TranslationMemory.format_few_shot_block(hits_order_a, max_examples=5)
    block_b = TranslationMemory.format_few_shot_block(hits_order_b, max_examples=5)
    assert block_a == block_b
    assert block_a.splitlines() == [
        "Previous translations for reference:",
        "  EN: Gamma",
        "  GR: Γάμμα",
        "  EN: Alpha!",
        "  GR: Άλφα",
        "  EN: Beta!",
        "  GR: Βήτα",
    ]


def test_format_few_shot_block_deduplicates_normalized_variants_keeping_best_ranked():
    search_results = {
        0: [{"source": "Wait!", "target": "Περίμενε!", "score": 0.82, "is_user_edited": False}],
        1: [{"source": "wait...", "target": "περίμενε...", "score": 0.83, "is_user_edited": False}],
        2: [{"source": "WAIT?!", "target": "ΠΕΡΙΜΕΝΕ;", "score": 0.84, "is_user_edited": False}],
        3: [{"source": "- Wait", "target": "- Περίμενε", "score": 0.85, "is_user_edited": False}],
        4: [{"source": "  Wait,  ", "target": "Στάσου,", "score": 0.81, "is_user_edited": True}],
        5: [{"source": "Let's go.", "target": "Πάμε.", "score": 0.86, "is_user_edited": False}],
    }

    block = TranslationMemory.format_few_shot_block(search_results, max_examples=5)
    # All 5 "wait" variants collapse into the verified one; "Let's go." gets the second slot.
    assert block.splitlines() == [
        "Previous translations for reference:",
        "  EN:   Wait,  ",
        "  GR: Στάσου, [verified]",
        "  EN: Let's go.",
        "  GR: Πάμε.",
    ]


def test_format_few_shot_block_respects_reused_indices_and_exact_threshold():
    search_results = {
        0: [{"source": "Reused cue", "target": "Επαναχρησιμοποιημένο", "score": 0.90, "is_user_edited": True}],
        1: [{"source": "Near exact", "target": "Σχεδόν ακριβές", "score": 0.97, "is_user_edited": True}],
        2: [{"source": "Good reference", "target": "Καλή αναφορά", "score": 0.89, "is_user_edited": False}],
    }

    # reused_indices=None skips matches with score >= exact_threshold
    block_default = TranslationMemory.format_few_shot_block(
        search_results, exact_threshold=0.95, reused_indices=None
    )
    assert "Near exact" not in block_default
    assert "Reused cue" in block_default
    assert "Good reference" in block_default

    # reused_indices={0} skips cue 0, but keeps cue 1 even though score >= exact_threshold
    block_with_reused = TranslationMemory.format_few_shot_block(
        search_results, exact_threshold=0.95, reused_indices={0}
    )
    assert "Reused cue" not in block_with_reused
    assert "Near exact" in block_with_reused
    assert "Good reference" in block_with_reused


def test_format_few_shot_block_edge_cases_punctuation_missing_fields_and_non_positive_max():
    # Punctuation-only sources normalize to "" -> fall back to raw source so distinct ones survive
    punct_results = {
        0: [
            {"source": "...", "target": "...", "score": 0.85, "is_user_edited": False},
            {"source": "?!", "target": ";!", "score": 0.84, "is_user_edited": False},
            {"source": "...", "target": "dup", "score": 0.80, "is_user_edited": False},
        ],
        1: [
            # Missing is_user_edited and score keys default safely to False and 0.0
            {"source": "Fallback defaults", "target": "Προεπιλογή"},
        ],
    }

    block = TranslationMemory.format_few_shot_block(punct_results, max_examples=5)
    assert block.splitlines() == [
        "Previous translations for reference:",
        "  EN: ...",
        "  GR: ...",
        "  EN: ?!",
        "  GR: ;!",
        "  EN: Fallback defaults",
        "  GR: Προεπιλογή",
    ]

    assert TranslationMemory.format_few_shot_block(punct_results, max_examples=0) == ""
    assert TranslationMemory.format_few_shot_block(punct_results, max_examples=-3) == ""
    assert TranslationMemory.format_few_shot_block({}, max_examples=5) == ""


def test_encode_texts_cached_deduplicates_duplicate_uncached_hashes(monkeypatch):
    import utils.translation_memory as tmod

    monkeypatch.setattr(tmod, "_EMBEDDING_VECTOR_CACHE", OrderedDict())

    calls = []

    class _CountingEmbedder:
        def encode(self, texts, **kwargs):
            calls.append(list(texts))
            return np.array(
                [[float(i + 1), 0.0, 0.0, 0.0] for i, _ in enumerate(texts)],
                dtype=np.float32,
            )

    embedder = _CountingEmbedder()
    vecs = encode_texts_cached(embedder, ["Wait!", "wait...", "Hello.", "WAIT?!", "hello"])

    assert len(calls) == 1
    assert calls[0] == ["Wait!", "Hello."]
    assert vecs.shape == (5, 4)
    assert np.array_equal(vecs[0], vecs[1])
    assert np.array_equal(vecs[0], vecs[3])
    assert np.array_equal(vecs[2], vecs[4])
    assert not np.array_equal(vecs[0], vecs[2])


def test_add_translations_skips_unchanged_auto_rows_without_embedding_or_churn(tmp_path, monkeypatch):
    import utils.translation_memory as tmod

    monkeypatch.setattr(tmod, "TM_DIR", tmp_path)
    monkeypatch.setattr(tmod, "_EMBEDDING_VECTOR_CACHE", OrderedDict())
    TranslationMemory._writes_since_optimize.clear()

    encode_calls = []

    class _CountingEmbedder:
        def encode(self, texts, **kwargs):
            encode_calls.append(list(texts))
            return np.array(
                [[1.0, 0.0, 0.0, 0.0] for _ in texts],
                dtype=np.float32,
            )

    tm = TranslationMemory("NoopShow", lang_code="el")
    monkeypatch.setattr(tm, "_get_embedder", lambda: _CountingEmbedder())

    added_first = tm.add_translations(
        ["Hello.", "Goodbye."],
        ["Γεια.", "Αντίο."],
        episode_name="S01E01",
        characters=["Alice", "Bob"],
        is_user_edited=False,
    )
    assert added_first == 2
    assert len(encode_calls) == 1
    key = str(tm._db_path)
    assert TranslationMemory._writes_since_optimize.get(key) == 1

    # Clear embedding cache and spy on delete/add to prove unchanged writes are true no-ops
    tmod._EMBEDDING_VECTOR_CACHE.clear()
    encode_calls.clear()
    table = tm._get_table()
    delete_calls = []
    add_calls = []
    orig_delete = table.delete
    orig_add = table.add
    monkeypatch.setattr(table, "delete", lambda *a, **kw: (delete_calls.append((a, kw)), orig_delete(*a, **kw))[1])
    monkeypatch.setattr(table, "add", lambda *a, **kw: (add_calls.append((a, kw)), orig_add(*a, **kw))[1])

    added_noop = tm.add_translations(
        ["Hello!", "Goodbye."],
        ["Γεια.", "Αντίο."],
        episode_name="S01E02",
        characters=["Alice", "Bob"],
        is_user_edited=False,
    )
    assert added_noop == 0
    assert encode_calls == []
    assert delete_calls == []
    assert add_calls == []
    assert TranslationMemory._writes_since_optimize.get(key) == 1

    # Mixed batch: 1 unchanged + 1 changed -> embeds and writes only the changed line
    added_partial = tm.add_translations(
        ["Hello!", "Goodbye."],
        ["Γεια.", "Εις το επανιδείν."],
        episode_name="S01E03",
        characters=["Alice", "Bob"],
        is_user_edited=False,
    )
    assert added_partial == 1
    assert encode_calls == [["Goodbye."]]
    assert len(add_calls) == 1
    assert tm.get_stats()["total_records"] == 2
    exact_bob = tm.get_exact_matches(["Goodbye."], require_same_speaker=True, speakers=["Bob"])
    assert exact_bob[0]["target"] == "Εις το επανιδείν."


def test_add_translations_skips_embedding_for_protected_user_edited_rows(tmp_path, monkeypatch):
    import utils.translation_memory as tmod

    monkeypatch.setattr(tmod, "TM_DIR", tmp_path)
    monkeypatch.setattr(tmod, "_EMBEDDING_VECTOR_CACHE", OrderedDict())
    monkeypatch.setattr(tmod, "_GLOBAL_TM_CACHE", {})

    encode_calls = []

    class _CountingEmbedder:
        def encode(self, texts, **kwargs):
            encode_calls.append(list(texts))
            return np.array([[1.0, 0.0, 0.0, 0.0] for _ in texts], dtype=np.float32)

    monkeypatch.setattr(tmod, "get_embedder", lambda model_name="all-MiniLM-L6-v2": _CountingEmbedder())
    tm = TranslationMemory("ProtectedShow", lang_code="el")

    tm.add_translations(
        ["Hold on."],
        ["Κρατήσου."],
        episode_name="S01E01",
        characters=["Alice"],
        is_user_edited=True,
    )

    tmod._EMBEDDING_VECTOR_CACHE.clear()
    encode_calls.clear()

    # All lines protected -> 0 added, 0 embedder calls
    added_all_protected = tm.add_translations(
        ["Hold on!"],
        ["Περίμενε!"],
        episode_name="S01E02",
        characters=["Alice"],
        is_user_edited=False,
    )
    assert added_all_protected == 0
    assert encode_calls == []

    # One protected + one new -> only the new line is embedded
    added_mixed = tm.add_translations(
        ["Hold on!", "See you."],
        ["Περίμενε!", "Τα λέμε."],
        episode_name="S01E02",
        characters=["Alice", "Bob"],
        is_user_edited=False,
    )
    assert added_mixed == 1
    assert encode_calls == [["See you."]]
    exact = tm.get_exact_matches(["Hold on!"], require_same_speaker=True, speakers=["Alice"])
    assert exact[0]["target"] == "Κρατήσου."
    assert exact[0]["is_user_edited"] is True


def test_add_translations_migrates_legacy_hash_auto_row_once_then_skips(tmp_path, monkeypatch):
    import utils.translation_memory as tmod

    monkeypatch.setattr(tmod, "TM_DIR", tmp_path)
    monkeypatch.setattr(tmod, "_EMBEDDING_VECTOR_CACHE", OrderedDict())

    encode_calls = []

    class _CountingEmbedder:
        def encode(self, texts, **kwargs):
            encode_calls.append(list(texts))
            return np.array([[1.0, 0.0, 0.0, 0.0] for _ in texts], dtype=np.float32)

    tm = TranslationMemory("LegacyNoopShow", lang_code="el")
    monkeypatch.setattr(tm, "_get_embedder", lambda: _CountingEmbedder())

    legacy_h = tmod._legacy_text_hash("Good morning.")
    assert legacy_h != _text_hash("Good morning.")
    tm._get_db().create_table(
        tm.TABLE_NAME,
        data=[{
            "source_hash": legacy_h,
            "source": "Good morning.",
            "target": "Καλημέρα.",
            "vector": [1.0, 0.0, 0.0, 0.0],
            "episode": "S01E01",
            "character": "",
            "is_user_edited": False,
            "timestamp": "2026-01-01T00:00:00",
        }],
    )

    # First write migrates legacy hash to normalized hash even though target is identical
    added_migrate = tm.add_translations(
        ["Good morning."],
        ["Καλημέρα."],
        episode_name="S01E02",
        is_user_edited=False,
    )
    assert added_migrate == 1
    assert tm.get_stats()["total_records"] == 1

    # Second write sees normalized hash + identical target -> skips without embedding
    tmod._EMBEDDING_VECTOR_CACHE.clear()
    encode_calls.clear()
    added_again = tm.add_translations(
        ["Good morning."],
        ["Καλημέρα."],
        episode_name="S01E03",
        is_user_edited=False,
    )
    assert added_again == 0
    assert encode_calls == []


def test_encode_texts_cached_strips_subtitle_markup_before_encoding(monkeypatch):
    import utils.translation_memory as tmod

    monkeypatch.setattr(tmod, "_EMBEDDING_VECTOR_CACHE", OrderedDict())

    encoded_inputs = []

    class _TextDependentEmbedder:
        def encode(self, texts, **kwargs):
            encoded_inputs.append(list(texts))
            # Encode deterministic vectors that depend on the exact text received
            return np.array(
                [[float(len(t)), float(sum(ord(c) for c in t)), 0.0, 0.0] for t in texts],
                dtype=np.float32,
            )

    embedder = _TextDependentEmbedder()

    # Marked-up line first: must send markup-stripped text to embedder (preserving casing/punctuation)
    marked_vecs = encode_texts_cached(
        embedder,
        [
            "{\\an8\\pos(320,50)}Hello world",
            "<i>Wait!</i>",
            "Line one\\NLine two.",
        ],
    )
    assert encoded_inputs == [["Hello world", "Wait!", "Line one Line two."]]

    # Plain variants must hit cache and receive identical clean vectors with zero extra encode calls
    plain_vecs = encode_texts_cached(
        embedder,
        [
            "Hello world",
            "Wait!",
            "Line one Line two.",
        ],
    )
    assert len(encoded_inputs) == 1
    assert np.array_equal(marked_vecs, plain_vecs)

    # Fresh cache encoding plain text directly must match the vector cached via marked-up input
    tmod._EMBEDDING_VECTOR_CACHE.clear()
    fresh_plain_vecs = encode_texts_cached(embedder, ["Hello world"])
    assert np.array_equal(marked_vecs[0], fresh_plain_vecs[0])


def test_encode_texts_cached_falls_back_when_markup_stripping_is_empty(monkeypatch):
    import utils.translation_memory as tmod

    monkeypatch.setattr(tmod, "_EMBEDDING_VECTOR_CACHE", OrderedDict())

    encoded_inputs = []

    class _RecordingEmbedder:
        def encode(self, texts, **kwargs):
            encoded_inputs.append(list(texts))
            return np.array([[1.0, 0.0, 0.0, 0.0] for _ in texts], dtype=np.float32)

    vecs = encode_texts_cached(_RecordingEmbedder(), ["  {\\an8}  ", "<i>...</i>"])
    assert encoded_inputs == [["{\\an8}", "..."]]
    assert vecs.shape == (2, 4)


def test_encode_texts_cached_strips_subtitle_markup_and_avoids_cache_aliasing(monkeypatch):
    import utils.translation_memory as tmod

    monkeypatch.setattr(tmod, "_EMBEDDING_VECTOR_CACHE", OrderedDict())

    calls = []

    class _RecordingEmbedder:
        def encode(self, texts, **kwargs):
            calls.append(list(texts))
            # Encode a deterministic vector sensitive to whether tags leaked through
            vecs = []
            for t in texts:
                has_tag = 1.0 if ("<" in t or "{\\" in t or "\\N" in t) else 0.0
                vecs.append([float(len(t)), has_tag, 1.0, 0.0])
            return np.array(vecs, dtype=np.float32)

    embedder = _RecordingEmbedder()

    # Tagged line first -> embedder sees clean text, and subsequent clean line hits cache
    vecs_tagged = encode_texts_cached(embedder, ["<i>Hello world!</i>"])
    assert calls == [["Hello world!"]]
    assert vecs_tagged[0][1] == 0.0

    vecs_clean = encode_texts_cached(embedder, ["Hello world!"])
    assert len(calls) == 1  # served from cache with clean vector
    assert np.array_equal(vecs_tagged[0], vecs_clean[0])

    # HTML + ASS override + ASS escapes in one batch collapse to a single clean encode call
    tmod._EMBEDDING_VECTOR_CACHE.clear()
    calls.clear()
    vecs_batch = encode_texts_cached(
        embedder,
        [
            '<font color="#FFFFFF">Good\\Nmorning!</font>',
            "{\\an8\\pos(320,40)}Good\\hmorning!",
            "Good   morning!",
        ],
    )
    assert calls == [["Good morning!"]]
    assert vecs_batch.shape == (3, 4)
    assert np.array_equal(vecs_batch[0], vecs_batch[1])
    assert np.array_equal(vecs_batch[0], vecs_batch[2])

    # Markup-only input falls back to raw stripped text so embedder.encode never gets ""
    tmod._EMBEDDING_VECTOR_CACHE.clear()
    calls.clear()
    vecs_markup_only = encode_texts_cached(embedder, ["<i></i>", "{\\an8}"])
    assert calls == [["<i></i>", "{\\an8}"]]
    assert vecs_markup_only.shape == (2, 4)


def test_add_translations_per_row_episode_names_and_fallback(tm):
    added = tm.add_translations(
        ["Line one.", "Line two.", "Line three.", "Line four."],
        ["Γραμμή ένα.", "Γραμμή δύο.", "Γραμμή τρία.", "Γραμμή τέσσερα."],
        episode_name="S01E99",
        characters=["Alice", "Bob", "", "Cara"],
        episode_names=["S01E01", "", "   "],  # index 3 omitted -> fallback to scalar
    )
    assert added == 4
    rows = {r["source"]: r for r in tm._get_table().to_arrow().to_pylist()}
    assert rows["Line one."]["episode"] == "S01E01"
    assert rows["Line one."]["character"] == "Alice"
    assert rows["Line two."]["episode"] == "S01E99"
    assert rows["Line two."]["character"] == "Bob"
    assert rows["Line three."]["episode"] == "S01E99"
    assert rows["Line four."]["episode"] == "S01E99"
    assert rows["Line four."]["character"] == "Cara"


def test_add_translations_per_row_episode_names_last_wins_on_duplicate(tm):
    added = tm.add_translations(
        ["Recurring line.", "Recurring line."],
        ["Παλιά μετάφραση.", "Νέα μετάφραση."],
        episode_name="S01E99",
        characters=["Alice", "Alice"],
        episode_names=["S01E01", "S01E05"],
    )
    assert added == 1
    rows = tm._get_table().to_arrow().to_pylist()
    assert len(rows) == 1
    assert rows[0]["target"] == "Νέα μετάφραση."
    assert rows[0]["episode"] == "S01E05"


def test_add_translations_propagates_prefixed_episode_names_to_global_shared(tm, monkeypatch):
    import utils.translation_memory as tmod

    global_calls = []

    class _FakeGlobalTM:
        def add_translations(self, *args, **kwargs):
            global_calls.append((args, kwargs))
            return len(args[0])

    monkeypatch.setattr(tmod, "_get_global_shared_tm", lambda *a, **k: _FakeGlobalTM())

    added = tm.add_translations(
        ["Line A.", "Line B."],
        ["Γραμμή Α.", "Γραμμή Β."],
        episode_name="S01E10",
        is_user_edited=True,
        characters=["Alice", "Bob"],
        episode_names=["S01E01", ""],
    )
    assert added == 2
    assert len(global_calls) == 1
    _args, kwargs = global_calls[0]
    assert kwargs["episode_name"] == "race_proj:S01E10"
    assert kwargs["episode_names"] == ["race_proj:S01E01", "race_proj:S01E10"]
    assert kwargs["is_user_edited"] is True
    assert kwargs["characters"] == ["Alice", "Bob"]

