import random
import time
import pytest
import utils.source_clean as source_clean
from utils.source_clean import align_and_carry_translations, _align_hunt_szymanski
from routers.schemas import SettingsRequest, ProjectSettings, ProjectMetadata


@pytest.mark.timing
def test_align_and_carry_translations_fast_window_10k():
    """Verify windowed LCS matching completes in < 0.5s for 10k rows without OOM."""
    n_cues = 10000
    old_lines = []
    new_lines = []

    for i in range(n_cues):
        text = f"Dialogue line {i} with some content here."
        old_lines.append({
            "original": text,
            "translated": f"Μεταφρασμένη γραμμή {i}",
            "translations": {"el": f"Μεταφρασμένη γραμμή {i}"},
            "from_tm": True if i % 10 == 0 else False,
            "tm_user_edited": True if i % 10 == 0 else False,
            "tm_origin_episode": "Ep01" if i % 10 == 0 else "",
            "needs_review": True if i % 20 == 0 else False,
            "review_issues": ["Issue"] if i % 20 == 0 else [],
            "previous_translated": f"Παλιά {i}" if i % 20 == 0 else "",
            "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},500"
        })
        new_lines.append({
            "original": text,
            "timecode": f"00:00:{i:02d},000 --> 00:00:{i:02d},500"
        })

    # Benchmark windowed matching (10,000 x 10,000 would be 100M matrix cells if full DP)
    start_time = time.perf_counter()
    result_lines, carried = align_and_carry_translations(old_lines, new_lines, min_unchanged_ratio=0.5)
    elapsed = time.perf_counter() - start_time

    assert carried is True
    assert len(result_lines) == n_cues
    # Should complete well under 0.5s with linear windowed scan
    assert elapsed < 0.5, f"Execution took {elapsed:.4f}s, expected < 0.5s"

    # Spot-check carried metadata
    assert result_lines[0]["translated"] == "Μεταφρασμένη γραμμή 0"
    assert result_lines[0]["translations"] == {"el": "Μεταφρασμένη γραμμή 0"}
    assert result_lines[0]["from_tm"] is True
    assert result_lines[0]["needs_review"] is True
    assert result_lines[1]["from_tm"] is False
    assert result_lines[1]["needs_review"] is False
    assert result_lines[9999]["translated"] == "Μεταφρασμένη γραμμή 9999"


def test_align_and_carry_translations_translatable_filtering():
    """Verify non-translatable cues (translatable=False or _ass.translatable=False) are ignored during matching."""
    old_lines = [
        {"original": "Sign text", "translatable": False, "_ass": {"translatable": False}},
        {"original": "Hello world", "translated": "Γεια σου κόσμε", "translations": {"el": "Γεια σου κόσμε"}},
        {"original": "Karaoke FX", "translatable": False},
        {"original": "Goodbye", "translated": "Αντίο", "translations": {"el": "Αντίο"}}
    ]

    new_lines = [
        {"original": "Sign text updated", "translatable": False, "_ass": {"translatable": False}},
        {"original": "Hello world"},
        {"original": "Karaoke FX updated", "translatable": False},
        {"original": "Goodbye"}
    ]

    result_lines, carried = align_and_carry_translations(old_lines, new_lines, min_unchanged_ratio=0.5)

    assert carried is True
    assert len(result_lines) == 4
    # Non-translatable lines should not have translated field carried over
    assert "translated" not in result_lines[0]
    assert "translated" not in result_lines[2]
    # Translatable lines should have translated carried over
    assert result_lines[1]["translated"] == "Γεια σου κόσμε"
    assert result_lines[3]["translated"] == "Αντίο"


def test_align_and_carry_translations_low_ratio_rejected():
    """Verify changes below min_unchanged_ratio are rejected."""
    old_lines = [
        {"original": "Line A", "translated": "Γραμμή Α"},
        {"original": "Line B", "translated": "Γραμμή Β"},
    ]
    new_lines = [
        {"original": "Totally different 1"},
        {"original": "Totally different 2"},
    ]

    result_lines, carried = align_and_carry_translations(old_lines, new_lines, min_unchanged_ratio=0.5)
    assert carried is False
    assert "translated" not in result_lines[0]


def test_project_settings_schemas_translate_lyrics():
    """Verify schemas define and default translate_lyrics=True."""
    settings_req = SettingsRequest()
    assert settings_req.translate_lyrics is True

    proj_settings = ProjectSettings()
    assert proj_settings.translate_lyrics is True

    proj_meta = ProjectMetadata()
    assert proj_meta.translate_lyrics is True

    # Check override
    custom_settings = ProjectSettings(translate_lyrics=False)
    assert custom_settings.translate_lyrics is False

    custom_req = SettingsRequest(translate_lyrics=False)
    assert custom_req.translate_lyrics is False


def _reference_lcs_len(a, b):
    """Reference O(n*m) 2D DP LCS length for small test inputs."""
    n, m = len(a), len(b)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            if a[i - 1] == b[j - 1]:
                dp[i][j] = dp[i - 1][j - 1] + 1
            else:
                dp[i][j] = dp[i - 1][j] if dp[i - 1][j] >= dp[i][j - 1] else dp[i][j - 1]
    return dp[n][m]


def test_align_hunt_szymanski_exact_lcs_edits_insertions_deletions():
    """Verify exact LCS carry-over across edits, insertions, deletions, and non-translatable cues."""
    old_lines = [
        {"original": "Sign A", "translatable": False},
        {"original": "Line 1", "translated": "T1", "translations": {"el": "T1"}, "from_tm": True},
        {"original": "Line 2 (deleted)", "translated": "T2", "translations": {"el": "T2"}},
        {"original": "Line 3", "translated": "T3", "translations": {"el": "T3"}},
        {"original": "Line 4 (old)", "translated": "T4", "translations": {"el": "T4"}},
        {"original": "Line 5", "translated": "T5", "translations": {"el": "T5"}, "needs_review": True},
        {"original": "Line 6", "translated": "T6", "translations": {"el": "T6"}},
    ]
    new_lines = [
        {"original": "Sign A updated", "translatable": False},
        {"original": "Line 1"},
        {"original": "Inserted cue"},
        {"original": "Line 3"},
        {"original": "Line 4 (edited)"},
        {"original": "Line 5"},
        {"original": "Line 6"},
    ]

    result, carried = align_and_carry_translations(old_lines, new_lines, min_unchanged_ratio=0.5)
    assert carried is True
    assert "translated" not in result[0]
    assert result[1]["translated"] == "T1"
    assert result[1]["from_tm"] is True
    assert "translated" not in result[2]
    assert result[3]["translated"] == "T3"
    assert "translated" not in result[4]
    assert result[5]["translated"] == "T5"
    assert result[5]["needs_review"] is True
    assert result[6]["translated"] == "T6"


def test_align_hunt_szymanski_repeated_short_dialogue_equivalence():
    """Verify exact LCS length and valid monotonic matches on repeated short dialogue cues."""
    rng = random.Random(42)
    vocab = ["Yes.", "No.", "Wait.", "What?", "Okay.", "Huh?", "Sure.", "Right."]

    for _ in range(15):
        old_texts = [
            vocab[rng.randrange(len(vocab))] if rng.random() < 0.7 else f"Unique cue {i}"
            for i in range(60)
        ]
        new_texts = []
        for idx, text in enumerate(old_texts):
            r = rng.random()
            if r < 0.1:
                continue  # deletion
            if r < 0.2:
                new_texts.append(f"Edited {idx}")  # edit
            else:
                new_texts.append(text)
            if rng.random() < 0.1:
                new_texts.append(vocab[rng.randrange(len(vocab))])  # repeated insertion

        old_translatable = [(i, {"original": t}) for i, t in enumerate(old_texts)]
        new_translatable = [(j, {"original": t}) for j, t in enumerate(new_texts)]
        matches = _align_hunt_szymanski(old_translatable, new_translatable, old_texts, new_texts)

        expected_len = _reference_lcs_len(old_texts, new_texts)
        assert len(matches) == expected_len

        prev_old = -1
        prev_new = -1
        for old_i, new_j in matches:
            assert old_i > prev_old
            assert new_j > prev_new
            assert old_texts[old_i] == new_texts[new_j]
            prev_old = old_i
            prev_new = new_j


def test_align_hunt_szymanski_prefix_suffix_fast_paths():
    """Verify identical, pure insertion, and pure deletion sequences resolve via prefix/suffix trimming."""
    base = [
        {"original": f"Cue {i}", "translated": f"T{i}", "translations": {"el": f"T{i}"}}
        for i in range(20)
    ]

    # Identical
    res_same, carried_same = align_and_carry_translations(
        base, [{"original": f"Cue {i}"} for i in range(20)]
    )
    assert carried_same is True
    assert [r["translated"] for r in res_same] == [f"T{i}" for i in range(20)]

    # Pure middle insertion
    with_insert = [{"original": f"Cue {i}"} for i in range(10)] + [{"original": "NEW"}] + [
        {"original": f"Cue {i}"} for i in range(10, 20)
    ]
    res_ins, carried_ins = align_and_carry_translations(base, with_insert)
    assert carried_ins is True
    assert "translated" not in res_ins[10]
    assert res_ins[9]["translated"] == "T9"
    assert res_ins[11]["translated"] == "T10"

    # Pure middle deletion
    with_delete = [{"original": f"Cue {i}"} for i in range(20) if i != 10]
    res_del, carried_del = align_and_carry_translations(base, with_delete)
    assert carried_del is True
    assert res_del[9]["translated"] == "T9"
    assert res_del[10]["translated"] == "T11"


@pytest.mark.timing
def test_align_hunt_szymanski_high_duplication_fallback(monkeypatch):
    """Verify >1,000,000 candidate pairs in the untrimmed middle triggers _align_windowed fallback."""
    windowed_calls = []
    orig_windowed = source_clean._align_windowed

    def spy_windowed(*args, **kwargs):
        windowed_calls.append(len(args[0]))
        return orig_windowed(*args, **kwargs)

    monkeypatch.setattr(source_clean, "_align_windowed", spy_windowed)

    # Distinct sentinels prevent prefix/suffix trimming from collapsing the 1,100 repeated lines.
    # 1,100 * 1,100 = 1,210,000 > 1,000,000 candidate pairs, while 1,102 * 1,102 < 4,000,000.
    n_rep = 1100
    old_lines = (
        [{"original": "START_OLD", "translated": "S_OLD"}]
        + [{"original": "Yeah.", "translated": "Ναι.", "translations": {"el": "Ναι."}} for _ in range(n_rep)]
        + [{"original": "END_OLD", "translated": "E_OLD"}]
    )
    new_lines = (
        [{"original": "START_NEW"}]
        + [{"original": "Yeah."} for _ in range(n_rep)]
        + [{"original": "END_NEW"}]
    )

    start = time.perf_counter()
    result, carried = align_and_carry_translations(old_lines, new_lines, min_unchanged_ratio=0.5)
    elapsed = time.perf_counter() - start

    assert windowed_calls == [n_rep + 2]
    assert carried is True
    assert elapsed < 0.5, f"High-duplication fallback took {elapsed:.4f}s, expected < 0.5s"
    assert "translated" not in result[0]
    assert "translated" not in result[-1]
    carried_count = sum(1 for line in result[1:-1] if line.get("translated") == "Ναι.")
    assert carried_count == n_rep


@pytest.mark.timing
def test_align_and_carry_translations_2k_latency_budget():
    """Verify 2,000-cue realistic re-import completes well below 2D DP latency."""
    n_cues = 2000
    old_lines = [
        {
            "original": f"Dialogue cue {i} with distinct subtitle content.",
            "translated": f"Μετάφραση {i}",
            "translations": {"el": f"Μετάφραση {i}"},
        }
        for i in range(n_cues)
    ]

    # Modify first, last, and scattered interior cues so prefix/suffix trimming does not collapse middle.
    new_lines = []
    expected_carried = 0
    for i in range(n_cues):
        if i in (0, n_cues - 1) or i % 50 == 17:
            new_lines.append({"original": f"Edited dialogue cue {i}."})
        elif i % 100 == 33:
            continue  # deletion
        else:
            new_lines.append({"original": old_lines[i]["original"]})
            expected_carried += 1
            if i % 150 == 75:
                new_lines.append({"original": f"Inserted dialogue cue after {i}."})

    assert len(old_lines) * len(new_lines) <= 4_000_000

    start = time.perf_counter()
    result, carried = align_and_carry_translations(old_lines, new_lines, min_unchanged_ratio=0.5)
    elapsed = time.perf_counter() - start

    assert carried is True
    actual_carried = sum(1 for line in result if line.get("translated"))
    assert actual_carried == expected_carried
    # 2D DP takes ~2.0s on 2,000 cues; Hunt-Szymanski completes in < 10ms.
    assert elapsed < 0.25, f"2,000-cue alignment took {elapsed:.4f}s, expected < 0.25s"



@pytest.mark.parametrize("insert_count", [60, 110])
def test_align_and_carry_translations_large_prefix_inserts(insert_count):
    """Verify 100% translation carry-over for 2,100-cue files with 60-cue and 110-cue prefix inserts."""
    n_cues = 2100
    old_lines = [
        {
            "original": f"Episode cue {i} dialogue line.",
            "translated": f"Μετάφραση {i}",
            "translations": {"el": f"Μετάφραση {i}"},
            "from_tm": (i % 7 == 0),
            "tm_user_edited": (i % 11 == 0),
            "tm_origin_episode": "Ep02" if i % 7 == 0 else "",
            "needs_review": (i % 13 == 0),
            "review_issues": ["Check"] if i % 13 == 0 else [],
            "previous_translated": f"Παλιά {i}" if i % 13 == 0 else "",
        }
        for i in range(n_cues)
    ]

    inserted_prefix = [
        {"original": f"Previously on recap cue {k}."}
        for k in range(insert_count)
    ]
    unchanged_body = [
        {"original": f"Episode cue {i} dialogue line."}
        for i in range(n_cues)
    ]
    new_lines = inserted_prefix + unchanged_body

    result_lines, carried = align_and_carry_translations(
        old_lines, new_lines, min_unchanged_ratio=0.5
    )

    assert carried is True
    assert len(result_lines) == insert_count + n_cues

    # Newly inserted prefix cues must remain untranslated
    for k in range(insert_count):
        assert "translated" not in result_lines[k]
        assert not result_lines[k].get("translations")

    # All 2,100 unchanged cues must carry over 100% of translations and metadata
    carried_count = 0
    for i in range(n_cues):
        entry = result_lines[insert_count + i]
        assert entry.get("translated") == f"Μετάφραση {i}"
        assert entry.get("translations") == {"el": f"Μετάφραση {i}"}
        assert entry.get("from_tm") is (i % 7 == 0)
        assert entry.get("tm_user_edited") is (i % 11 == 0)
        assert entry.get("tm_origin_episode") == ("Ep02" if i % 7 == 0 else "")
        assert entry.get("needs_review") is (i % 13 == 0)
        assert entry.get("review_issues") == (["Check"] if i % 13 == 0 else [])
        assert entry.get("previous_translated") == (f"Παλιά {i}" if i % 13 == 0 else "")
        carried_count += 1

    assert carried_count == n_cues


def test_align_and_carry_translations_repeated_short_cue_no_lockout():
    """Verify matching a repeated short cue like 'Yeah.' at index 5 does not lock out indices 6..49."""
    n_cues = 2100
    old_lines = []
    for i in range(n_cues):
        if i in (5, 50, 500, 1500):
            text = "Yeah."
        else:
            text = f"Unique dialogue line {i}."
        old_lines.append({
            "original": text,
            "translated": f"Ναι-{i}" if text == "Yeah." else f"Γραμμή {i}",
            "translations": {"el": f"Ναι-{i}" if text == "Yeah." else f"Γραμμή {i}"},
        })

    # Re-import where the first 'Yeah.' at index 5 is shifted/duplicated nearby while 6..49 are unchanged
    new_lines = [{"original": line["original"]} for line in old_lines]
    # Remove index 5's original 'Yeah.' from old? No: insert a cue before index 5 so index 5 in old
    # could previously be mis-matched to index 50 in the old greedy +/-50 scanner, locking out 6..49.
    # Specifically, if new has 'Yeah.' at index 5 and old has 'Yeah.' at index 50 (e.g. index 5 was edited in old),
    # old_lines[5] is different so greedy matched new[5] ('Yeah.') to old[50] ('Yeah.'), setting last_matched_pos=50
    # and locking out all 44 cues in indices 6..49!
    old_lines[5]["original"] = "Old line 5 replaced."
    old_lines[5]["translated"] = "Παλιά 5"
    old_lines[5]["translations"] = {"el": "Παλιά 5"}

    result_lines, carried = align_and_carry_translations(
        old_lines, new_lines, min_unchanged_ratio=0.5
    )

    assert carried is True
    # Every unchanged cue in indices 6..49 must preserve its translation without being locked out
    for i in range(6, 50):
        assert result_lines[i].get("translated") == f"Γραμμή {i}", f"Cue {i} was locked out"
        assert result_lines[i].get("translations") == {"el": f"Γραμμή {i}"}
    # Index 50 ('Yeah.') should still match old index 50
    assert result_lines[50].get("translated") == "Ναι-50"


@pytest.mark.timing
def test_align_and_carry_translations_10k_scattered_edits_and_repeats():
    """Verify 10,000-cue alignment with 5% scattered edits and 20% repeated cues runs in < 0.5s."""
    n_cues = 10000
    repeated_phrases = [
        "Yeah.", "No.", "Wait.", "What?", "Okay.",
        "Sure.", "Right.", "Hey!", "Stop!", "Come on.",
    ]

    old_lines = []
    new_lines = []
    expected_unchanged_indices = []

    for i in range(n_cues):
        if i % 5 == 0:
            # 20% repeated short cues
            text = repeated_phrases[(i // 5) % len(repeated_phrases)]
        else:
            text = f"Unique line {i} with dialogue content."

        old_lines.append({
            "original": text,
            "translated": f"Τ-{i}",
            "translations": {"el": f"Τ-{i}"},
        })

        if i % 20 == 7:
            # 5% scattered edits
            new_lines.append({"original": f"Edited line {i} completely changed."})
        else:
            new_lines.append({"original": text})
            expected_unchanged_indices.append(i)

    start_time = time.perf_counter()
    result_lines, carried = align_and_carry_translations(
        old_lines, new_lines, min_unchanged_ratio=0.5
    )
    elapsed = time.perf_counter() - start_time

    assert carried is True
    assert elapsed < 0.5, f"Execution took {elapsed:.4f}s, expected < 0.5s"

    # All 9,500 unchanged cues should carry over, and all 500 edited cues should remain untranslated
    carried_count = sum(1 for line in result_lines if line.get("translated"))
    assert carried_count == len(expected_unchanged_indices)
    for i in range(n_cues):
        if i % 20 == 7:
            assert "translated" not in result_lines[i]
        else:
            assert result_lines[i].get("translated") == f"Τ-{i}"


def test_align_and_carry_translations_large_file_low_ratio_rejected():
    """Verify a large file (>2000 cues) below min_unchanged_ratio returns (new_lines, False) with no partial carry-over."""
    n_cues = 2100
    old_lines = [
        {
            "original": f"Episode A cue {i}.",
            "translated": f"Μετάφραση Α {i}",
            "translations": {"el": f"Μετάφραση Α {i}"},
        }
        for i in range(n_cues)
    ]
    # Only 20% of cues overlap (well below default 0.5 min_unchanged_ratio)
    new_lines = [
        {"original": f"Episode A cue {i}." if i < 420 else f"Episode B unrelated cue {i}."}
        for i in range(n_cues)
    ]

    result_lines, carried = align_and_carry_translations(
        old_lines, new_lines, min_unchanged_ratio=0.5
    )

    assert carried is False
    assert len(result_lines) == n_cues
    assert all("translated" not in line for line in result_lines)
    assert all("translations" not in line for line in result_lines)


@pytest.mark.timing
def test_align_and_carry_translations_heavy_repetition_and_non_translatable():
    """Verify large files with heavily repeated unanchored blocks and non-translatable cues align fast and safely."""
    old_lines = []
    new_lines = []

    # 1,200 repeated alternating cues in the middle (1200 x 1200 = 1.44M > 100k gap budget, zero unique keys)
    # surrounded by unique anchors and interleaved with non-translatable cues.
    for i in range(500):
        old_lines.append({"original": f"Lead unique {i}", "translated": f"L{i}", "translations": {"el": f"L{i}"}})
        new_lines.append({"original": f"Lead unique {i}"})

    old_lines.append({"original": "Sign FX", "translatable": False, "translated": "SHOULD_NOT_CARRY"})
    new_lines.append({"original": "Sign FX", "translatable": False})

    # Insert one cue before and after the repeated region so prefix/suffix peeling cannot consume it
    new_lines.append({"original": "Inserted before repeat block"})
    for i in range(1200):
        phrase = "Ha!" if i % 2 == 0 else "Ho!"
        old_lines.append({"original": phrase, "translated": f"R{i}", "translations": {"el": f"R{i}"}})
        new_lines.append({"original": phrase})
    new_lines.append({"original": "Inserted after repeat block"})

    old_lines.append({"original": "ASS Karaoke", "_ass": {"translatable": False}, "translated": "NO_CARRY"})
    new_lines.append({"original": "ASS Karaoke", "_ass": {"translatable": False}})

    for i in range(500):
        old_lines.append({"original": f"Tail unique {i}", "translated": f"T{i}", "translations": {"el": f"T{i}"}})
        new_lines.append({"original": f"Tail unique {i}"})

    start_time = time.perf_counter()
    result_lines, carried = align_and_carry_translations(
        old_lines, new_lines, min_unchanged_ratio=0.5
    )
    elapsed = time.perf_counter() - start_time

    assert carried is True
    assert elapsed < 0.5, f"Execution took {elapsed:.4f}s, expected < 0.5s"
    # Non-translatable lines must not receive carried translations
    assert "translated" not in result_lines[500]
    assert "translated" not in result_lines[500 + 1 + 1 + 1200 + 1]
    # All unique leading and trailing cues must carry over
    assert result_lines[0]["translated"] == "L0"
    assert result_lines[499]["translated"] == "L499"
    assert result_lines[-1]["translated"] == "T499"
