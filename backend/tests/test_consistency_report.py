"""Equivalence and performance regression tests for consistency.build_report."""

import time
from typing import Dict, List
from unittest.mock import patch

import pytest

from utils import consistency, text_normalize
from utils.text_normalize import is_sublist, stem_greek, tokenize_and_normalize


def _reference_unindexed_build_report(
    meta: Dict,
    episodes: Dict[str, Dict],
    config: Dict,
) -> Dict:
    """Reference implementation of the previous unindexed build_report scan."""
    terms = [t for t in meta.get("glossary", {}).get("terms", []) if t.get("term") and t.get("translation")]
    if not terms:
        return {"terms": [], "count": 0}

    target_lang = meta.get("target_language", "Greek")
    morphology_stemming = config.get("morphology_stemming", True)

    compiled_terms = []
    for t in terms:
        src = t["term"]
        tgt = t["translation"]
        src_tokens = tokenize_and_normalize(src, lang="English", stem_tokens=False)
        tgt_tokens = tokenize_and_normalize(tgt, lang=target_lang, stem_tokens=False)
        tgt_stems = (
            [stem_greek(tk) for tk in tgt_tokens]
            if (morphology_stemming and target_lang.lower() == "greek")
            else None
        )
        compiled_terms.append(
            {
                "term": src,
                "translation": tgt,
                "src_tokens": src_tokens,
                "tgt_tokens": tgt_tokens,
                "tgt_stems": tgt_stems,
            }
        )

    agg = {
        t["term"]: {"canonical": t["translation"], "occurrences": 0, "with_canonical": 0, "drift": []}
        for t in terms
    }

    for ep, data in episodes.items():
        if not data:
            continue
        for i, line in enumerate(data.get("data", [])):
            o = line.get("original", "") or ""
            tr = line.get("translated", "") or ""
            if not tr.strip():
                continue

            o_tokens = tokenize_and_normalize(o, lang="English", stem_tokens=False)
            tr_tokens = tokenize_and_normalize(tr, lang=target_lang, stem_tokens=False)
            tr_stems = (
                [stem_greek(tk) for tk in tr_tokens]
                if (morphology_stemming and target_lang.lower() == "greek")
                else None
            )

            for term_info in compiled_terms:
                if not term_info["src_tokens"]:
                    continue
                if is_sublist(term_info["src_tokens"], o_tokens):
                    a = agg[term_info["term"]]
                    a["occurrences"] += 1
                    is_adherent = False
                    if term_info["tgt_tokens"] and is_sublist(term_info["tgt_tokens"], tr_tokens):
                        is_adherent = True
                    elif tr_stems is not None and term_info["tgt_stems"]:
                        if is_sublist(term_info["tgt_stems"], tr_stems):
                            is_adherent = True
                    if is_adherent:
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
        for s, a in agg.items()
        if a["occurrences"] > 0 and a["drift"]
    ]
    report.sort(key=lambda r: r["drift_count"], reverse=True)
    return {"terms": report, "count": len(report)}


def _run_build_report(meta: Dict, episodes: Dict[str, Dict], config: Dict | None = None) -> Dict:
    cfg = config if config is not None else {"morphology_normalization": True, "morphology_stemming": True}
    with (
        patch("utils.storage.load_project_metadata", return_value=meta),
        patch("utils.storage.load_global_config", return_value=cfg),
        patch("utils.storage.list_episodes", return_value=list(episodes.keys())),
        patch("utils.storage.load_episode", side_effect=lambda _proj, ep: episodes.get(ep)),
    ):
        return consistency.build_report("demo_project")


class TestConsistencyBuildReport:
    def test_empty_glossary_returns_empty_report(self):
        report = _run_build_report({"glossary": {"terms": []}}, {"ep01": {"data": []}})
        assert report == {"terms": [], "count": 0}

    def test_exact_inflected_multiword_and_drift_ordering(self):
        meta = {
            "target_language": "Greek",
            "glossary": {
                "terms": [
                    {"term": "Peter", "translation": "Πέτρος"},
                    {"term": "Demon Slayer Corps", "translation": "Σώμα Κυνηγών Δαιμόνων"},
                    {"term": "Elder", "translation": "Πρεσβύτερος"},
                    {"term": "Winterfell", "translation": "Γουίντερφελ"},
                ]
            },
        }
        episodes = {
            "ep01": {
                "data": [
                    # Exact match for Peter -> adherent
                    {"original": "Peter arrived early.", "translated": "Ο Πέτρος έφτασε νωρίς."},
                    # Inflected Greek accusative/genitive match for Peter -> adherent via stemming
                    {"original": "I saw Peter in town.", "translated": "Είδα τον Πέτρο στην πόλη."},
                    # Drift for Peter (untranslated leak)
                    {"original": "Peter spoke loudly.", "translated": "Ο Peter μίλησε δυνατά."},
                    # Multi-word inflected match -> adherent
                    {
                        "original": "The Demon Slayer Corps marched on.",
                        "translated": "Το Σώματος Κυνηγών Δαιμόνων προχώρησε.",
                    },
                    # Multi-word drift
                    {
                        "original": "Join the Demon Slayer Corps today.",
                        "translated": "Μπες στην Ομάδα Κυνηγών σήμερα.",
                    },
                    # Blank translation must be skipped
                    {"original": "Elder is waiting.", "translated": "   "},
                ]
            },
            "ep02": {
                "data": [
                    # Three drifts for Elder so it sorts first
                    {"original": "The Elder spoke.", "translated": "Ο Γέροντας μίλησε."},
                    {"original": "Ask the Elder.", "translated": "Ρώτα τον Γέροντα."},
                    {"original": "Elder agreed.", "translated": "Ο Γέροντας συμφώνησε."},
                    # Second drift for Demon Slayer Corps so it sorts second
                    {
                        "original": "The Demon Slayer Corps won.",
                        "translated": "Οι Κυνηγοί νίκησαν.",
                    },
                    # Winterfell matches everywhere -> must not appear in drift report
                    {"original": "Welcome to Winterfell.", "translated": "Καλώς ήρθατε στο Γουίντερφελ."},
                ]
            },
            # Missing episode payload should be ignored gracefully
            "ep03": None,
        }

        actual = _run_build_report(meta, episodes)
        expected = _reference_unindexed_build_report(
            meta,
            episodes,
            {"morphology_normalization": True, "morphology_stemming": True},
        )
        assert actual == expected

        assert actual["count"] == 3
        assert [t["term"] for t in actual["terms"]] == ["Elder", "Demon Slayer Corps", "Peter"]

        elder, corps, peter = actual["terms"]
        assert elder == {
            "term": "Elder",
            "canonical": "Πρεσβύτερος",
            "occurrences": 3,
            "with_canonical": 0,
            "drift_count": 3,
            "drift": [
                {"episode": "ep02", "line_index": 0, "source": "The Elder spoke.", "target": "Ο Γέροντας μίλησε."},
                {"episode": "ep02", "line_index": 1, "source": "Ask the Elder.", "target": "Ρώτα τον Γέροντα."},
                {"episode": "ep02", "line_index": 2, "source": "Elder agreed.", "target": "Ο Γέροντας συμφώνησε."},
            ],
        }
        assert corps["occurrences"] == 3
        assert corps["with_canonical"] == 1
        assert corps["drift_count"] == 2
        assert len(corps["drift"]) == 2
        assert corps["drift"][0]["episode"] == "ep01"
        assert corps["drift"][0]["line_index"] == 4
        assert corps["drift"][1]["episode"] == "ep02"
        assert corps["drift"][1]["line_index"] == 3

        assert peter["occurrences"] == 3
        assert peter["with_canonical"] == 2
        assert peter["drift_count"] == 1
        assert peter["drift"] == [
            {
                "episode": "ep01",
                "line_index": 2,
                "source": "Peter spoke loudly.",
                "target": "Ο Peter μίλησε δυνατά.",
            }
        ]

    def test_drift_slice_capped_at_50_while_preserving_total_drift_count(self):
        meta = {
            "target_language": "Greek",
            "glossary": {"terms": [{"term": "Elder", "translation": "Πρεσβύτερος"}]},
        }
        lines = [
            {"original": f"The Elder said line {i}.", "translated": f"Ο Γέροντας είπε {i}."}
            for i in range(65)
        ]
        episodes = {"ep01": {"data": lines}}

        report = _run_build_report(meta, episodes)
        assert report["count"] == 1
        entry = report["terms"][0]
        assert entry["occurrences"] == 65
        assert entry["with_canonical"] == 0
        assert entry["drift_count"] == 65
        assert len(entry["drift"]) == 50
        assert entry["drift"][0]["line_index"] == 0
        assert entry["drift"][-1]["line_index"] == 49

    def test_punctuation_only_glossary_term_is_skipped_under_normalization(self):
        meta = {
            "target_language": "Greek",
            "glossary": {
                "terms": [
                    {"term": "---", "translation": "παύλα"},
                    {"term": "Peter", "translation": "Πέτρος"},
                ]
            },
        }
        episodes = {
            "ep01": {
                "data": [
                    {"original": "Nothing matches here.", "translated": "Τίποτα δεν ταιριάζει εδώ."},
                    {"original": "Peter is missing.", "translated": "Ο Peter λείπει."},
                ]
            }
        }
        report = _run_build_report(meta, episodes)
        assert report["count"] == 1
        assert report["terms"][0]["term"] == "Peter"

    def test_honors_morphology_normalization_false_and_stemming_false(self):
        meta = {
            "target_language": "Greek",
            "glossary": {
                "terms": [
                    {"term": "Sub-Zero", "translation": "Σαμπ-Ζίρο"},
                    {"term": "Peter", "translation": "Πέτρος"},
                ]
            },
        }
        episodes = {
            "ep01": {
                "data": [
                    {"original": "Watch out for sub-zero!", "translated": "Πρόσεχε τον Σαμπ Ζίρο!"},
                    {"original": "I saw Peter.", "translated": "Είδα τον Πέτρο."},
                ]
            }
        }

        # With normalization=False, substring "σαμπ-ζίρο" does not match "σαμπ ζίρο" and stemming is off
        report_no_norm = _run_build_report(
            meta,
            episodes,
            {"morphology_normalization": False, "morphology_stemming": True},
        )
        assert {t["term"] for t in report_no_norm["terms"]} == {"Sub-Zero", "Peter"}

        # With normalization=True, stemming=False, "Πέτρο" does not match "Πέτρος"
        report_no_stem = _run_build_report(
            meta,
            episodes,
            {"morphology_normalization": True, "morphology_stemming": False},
        )
        assert [t["term"] for t in report_no_stem["terms"]] == ["Peter"]

    def test_stem_greek_not_called_on_non_matching_lines(self):
        meta = {
            "target_language": "Greek",
            "glossary": {
                "terms": [
                    {"term": "Peter", "translation": "Πέτρος"},
                    {"term": "Elder", "translation": "Πρεσβύτερος"},
                ]
            },
        }
        episodes = {
            "ep01": {
                "data": [
                    # Non-matching lines with distinctive Greek tokens
                    {
                        "original": "The weather is sunny today.",
                        "translated": "ΜοναδικήΛέξηΆλφα και ΜοναδικήΛέξηΒήτα.",
                    },
                    {
                        "original": "Let us walk to the harbor.",
                        "translated": "ΜοναδικήΛέξηΓάμμα στο λιμάνι.",
                    },
                    # Exact target match on a matching line -> lazy stemming also skipped
                    {
                        "original": "Peter is here.",
                        "translated": "Ο Πέτρος και ΜοναδικήΛέξηΔέλτα.",
                    },
                    # Inflected target on a matching line -> stemming runs only here
                    {
                        "original": "I saw Peter.",
                        "translated": "Είδα τον Πέτρο με ΜοναδικήΛέξηΈψιλον.",
                    },
                ]
            }
        }

        stemmed_words: List[str] = []
        orig_stem_greek = text_normalize.stem_greek

        def spy_stem_greek(word: str) -> str:
            stemmed_words.append(word)
            return orig_stem_greek(word)

        with patch("utils.text_normalize.stem_greek", side_effect=spy_stem_greek):
            report = _run_build_report(meta, episodes)

        assert report == {"terms": [], "count": 0}
        # None of the non-matching line tokens (or exact-match line tokens) should be stemmed
        assert "μοναδικηλεξηαλφα" not in stemmed_words
        assert "μοναδικηλεξηβητα" not in stemmed_words
        assert "μοναδικηλεξηγαμμα" not in stemmed_words
        assert "μοναδικηλεξηδελτα" not in stemmed_words
        # The inflected matching line DID trigger lazy stemming
        assert "μοναδικηλεξηεψιλον" in stemmed_words

    @pytest.mark.timing
    def test_indexed_build_report_outperforms_unindexed_scan_with_identical_output(self):
        num_terms = 150
        num_episodes = 4
        lines_per_episode = 250

        glossary_terms = [
            {"term": f"TermAlpha{i}", "translation": f"ΟροσΑλφα{i}"}
            for i in range(num_terms)
        ]
        meta = {"target_language": "Greek", "glossary": {"terms": glossary_terms}}
        config = {"morphology_normalization": True, "morphology_stemming": True}

        episodes: Dict[str, Dict] = {}
        for ep_idx in range(num_episodes):
            ep_lines = []
            for line_idx in range(lines_per_episode):
                if line_idx % 20 == 0:
                    t_idx = (ep_idx * 17 + line_idx) % num_terms
                    # Half adherent, half drifting
                    if line_idx % 40 == 0:
                        tr = f"Αυτή η γραμμή περιέχει ΟροσΑλφα{t_idx} σωστά."
                    else:
                        tr = "Αυτή η γραμμή έχει διαφορετική απόδοση εδώ."
                    ep_lines.append(
                        {
                            "original": f"We talked about TermAlpha{t_idx} during the meeting today.",
                            "translated": tr,
                        }
                    )
                else:
                    ep_lines.append(
                        {
                            "original": "Nothing special happened in this regular dialogue subtitle line.",
                            "translated": "Τίποτα ιδιαίτερο δεν συνέβη σε αυτή τη συνηθισμένη γραμμή διαλόγου.",
                        }
                    )
            episodes[f"ep{ep_idx + 1:02d}"] = {"data": ep_lines}

        t0 = time.perf_counter()
        baseline_report = _reference_unindexed_build_report(meta, episodes, config)
        baseline_elapsed = time.perf_counter() - t0

        t1 = time.perf_counter()
        indexed_report = _run_build_report(meta, episodes, config)
        indexed_elapsed = time.perf_counter() - t1

        assert indexed_report == baseline_report
        assert indexed_report["count"] > 0
        assert indexed_elapsed < baseline_elapsed

    def test_respects_case_sensitive_keep_original_and_sense_flags(self):
        meta = {
            "target_language": "Greek",
            "glossary": {
                "terms": [
                    {"term": "May", "translation": "Μέι", "case_sensitive": True},
                    {"term": "SHIELD", "translation": "ΑΣΠΙΔΑ", "keep_original": True},
                    {"term": "bank", "translation": "όχθη", "sense": "river"},
                    {"term": "blank_sense", "translation": "κενό", "sense": "   "},
                ]
            },
        }
        episodes = {
            "ep01": {
                "data": [
                    # Lowercase "may" must NOT match case-sensitive "May"
                    {"original": "We may leave tomorrow.", "translated": "Ίσως φύγουμε αύριο."},
                    # Exact-case "May" MUST match and detect drift
                    {"original": "May called us back.", "translated": "Η Μάγια μας κάλεσε πίσω."},
                    # keep_original term must be skipped even though translation differs
                    {"original": "SHIELD is watching.", "translated": "Η SHIELD παρακολουθεί."},
                    # sense-scoped term must be skipped
                    {"original": "Meet me at the bank.", "translated": "Συνάντησέ με στην τράπεζα."},
                    # whitespace-only sense is treated as empty and checked normally
                    {"original": "Check blank_sense here.", "translated": "Έλεγξε κάτι εδώ."},
                ]
            }
        }

        report = _run_build_report(meta, episodes)
        assert report["count"] == 2
        by_term = {entry["term"]: entry for entry in report["terms"]}
        assert set(by_term.keys()) == {"May", "blank_sense"}
        assert by_term["May"]["occurrences"] == 1
        assert by_term["May"]["drift_count"] == 1
        assert by_term["May"]["drift"][0]["line_index"] == 1
        assert by_term["blank_sense"]["occurrences"] == 1
        assert by_term["blank_sense"]["drift_count"] == 1

    def test_omitted_case_sensitive_defaults_to_case_insensitive(self):
        meta = {
            "target_language": "Greek",
            "glossary": {
                "terms": [
                    {"term": "Guild", "translation": "Συντεχνία"},
                ]
            },
        }
        episodes = {
            "ep01": {
                "data": [
                    {"original": "Join the guild tomorrow.", "translated": "Μπες στην ομάδα αύριο."},
                ]
            }
        }

        report = _run_build_report(meta, episodes)
        assert report["count"] == 1
        assert report["terms"][0]["term"] == "Guild"
        assert report["terms"][0]["drift_count"] == 1

    def test_everyday_words_without_case_sensitive_are_filtered_by_glossary_judgment(self):
        meta = {
            "target_language": "Greek",
            "glossary": {
                "terms": [
                    {"term": "May", "translation": "Μέι"},
                    {"term": "Will", "translation": "Γουίλ"},
                    {"term": "Light", "translation": "Λάιτ"},
                ]
            },
        }
        episodes = {
            "ep01": {
                "data": [
                    {"original": "We may leave tomorrow.", "translated": "Ίσως φύγουμε αύριο."},
                    {"original": "Will you help us?", "translated": "Θα μας βοηθήσεις;"},
                    {"original": "Light the fire.", "translated": "Άναψε τη φωτιά."},
                ]
            }
        }

        report = _run_build_report(meta, episodes)
        assert report == {"terms": [], "count": 0}

    def test_reads_translations_map_and_falls_back_to_legacy_translated(self):
        meta = {
            "target_language": "Greek",
            "glossary": {
                "terms": [
                    {"term": "Dragon", "translation": "Δράκος"},
                    {"term": "Phoenix", "translation": "Φοίνικας"},
                ]
            },
        }
        episodes = {
            "ep01": {
                "data": [
                    # Primary translated is empty, but translations["el"] has a drift
                    {
                        "original": "The Dragon flew away.",
                        "translated": "",
                        "translations": {"el": "Το θηρίο πέταξε μακριά."},
                    },
                    # translations["el"] takes precedence over legacy translated (adherent in el)
                    {
                        "original": "The Dragon returned.",
                        "translated": "Το θηρίο επέστρεψε.",
                        "translations": {"el": "Ο Δράκος επέστρεψε."},
                    },
                    # Only another language populated -> skipped for Greek
                    {
                        "original": "The Dragon slept.",
                        "translated": "",
                        "translations": {"fr": "Le dragon dormait."},
                    },
                    # Legacy line without translations dict -> falls back to translated
                    {
                        "original": "The Phoenix rose.",
                        "translated": "Το πουλί σηκώθηκε.",
                    },
                ]
            }
        }

        report = _run_build_report(meta, episodes)
        by_term = {entry["term"]: entry for entry in report["terms"]}
        assert set(by_term.keys()) == {"Dragon", "Phoenix"}

        dragon = by_term["Dragon"]
        assert dragon["occurrences"] == 2
        assert dragon["with_canonical"] == 1
        assert dragon["drift_count"] == 1
        assert dragon["drift"] == [
            {
                "episode": "ep01",
                "line_index": 0,
                "source": "The Dragon flew away.",
                "target": "Το θηρίο πέταξε μακριά.",
            }
        ]

        phoenix = by_term["Phoenix"]
        assert phoenix["occurrences"] == 1
        assert phoenix["with_canonical"] == 0
        assert phoenix["drift_count"] == 1
        assert phoenix["drift"] == [
            {
                "episode": "ep01",
                "line_index": 3,
                "source": "The Phoenix rose.",
                "target": "Το πουλί σηκώθηκε.",
            }
        ]

