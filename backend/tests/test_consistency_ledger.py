"""Unit and simulation tests for hardened intra-episode consistency ledger."""

import ast
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from routers.schemas import SettingsRequest
from utils import consistency
from utils.token_helper import estimate_tokens


class TestExtractNgramsAndStopwords:
    def test_contractions_return_no_fragments_and_no_stopwords(self):
        assert consistency._extract_ngrams("don't can't didn't") == []
        assert consistency._extract_ngrams("I don't know why we can't, she didn't say!") == []
        # Curly apostrophes must behave identically
        assert consistency._extract_ngrams("don\u2019t can\u2019t didn\u2019t won\u2019t isn\u2019t") == []

    def test_strips_html_and_ass_subtitle_markup(self):
        line = r'<i>{\an8}We need the</i> <font color="#ffffff">Nichirin\NBlade</font>{\i0}\hnow!'
        ngrams = consistency._extract_ngrams(line)
        assert "nichirin" in ngrams
        assert "blade" in ngrams
        assert "nichirin blade" in ngrams
        for forbidden in ("an8", "font", "color", "ffffff", "nichirinblade", "i0"):
            assert forbidden not in ngrams

    def test_stopwords_source_literal_has_no_duplicates(self):
        src = Path(consistency.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == "STOPWORDS":
                assert isinstance(node.value, ast.Set)
                elements = [elt.value for elt in node.value.elts if isinstance(elt, ast.Constant)]
                assert len(elements) == len(set(elements)), "Duplicate entries found in STOPWORDS literal"
                break
        else:
            pytest.fail("STOPWORDS assignment not found")

    def test_common_tv_dialogue_words_filtered(self):
        dialogue = "Yeah, I really think you know what I'm gonna say, okay? Just wait right here."
        assert consistency._extract_ngrams(dialogue) == []


class TestCandidateSelectionAndRanking:
    def test_frequency_ceiling_excludes_hyper_frequent_terms(self):
        # 100 lines: "station" appears in 25 lines (25% > 15% ceiling), "citadel" in 5 lines (5%)
        citadel_lines = [
            "Protect the Citadel today.",
            "Defend the Citadel walls.",
            "Reach the Citadel quickly.",
            "Guard the Citadel entrance.",
            "Enter the Citadel quietly.",
        ]
        lines = []
        for i in range(100):
            if i < 25:
                lines.append({"original": f"We went to the station near sector {i}.", "translated": "Πήγαμε στον σταθμό."})
            elif i < 30:
                lines.append({"original": citadel_lines[i - 25], "translated": "Προστάτεψε την Ακρόπολη."})
            else:
                lines.append({"original": "I don't know what we're gonna do.", "translated": "Δεν ξέρω τι θα κάνουμε."})

        selected = consistency._select_ledger_candidates(lines, reconcile_min_freq=2)
        terms = [t for t, _ in selected]
        assert "citadel" in terms
        assert "station" not in terms

    def test_specificity_ranking_and_sub_ngram_deduplication(self):
        lines = [
            {"original": "We joined the Demon Slayer Corps yesterday.", "translated": "Μπήκαμε στο Σώμα Κυνηγών Δαιμόνων."},
            {"original": "The Demon Slayer Corps protects the valley.", "translated": "Το Σώμα Κυνηγών Δαιμόνων προστατεύει."},
            {"original": "Every member of the Demon Slayer Corps trains hard.", "translated": "Κάθε μέλος του Σώματος προπονείται."},
            {"original": "They traveled north to Winterfell quickly.", "translated": "Ταξίδεψαν βόρεια στο Γουίντερφελ."},
            {"original": "Nobody leaves Winterfell alive.", "translated": "Κανείς δεν φεύγει από το Γουίντερφελ."},
            {"original": "He carried a wooden bucket outside.", "translated": "Κουβαλούσε έναν ξύλινο κουβά."},
            {"original": "She dropped the wooden bucket again.", "translated": "Έριξε τον ξύλινο κουβά."},
        ]
        # Pad with neutral dialogue so frequency ceiling doesn't interfere
        for _ in range(30):
            lines.append({"original": "I don't think we should stay here.", "translated": "Δεν νομίζω ότι πρέπει να μείνουμε."})

        selected = consistency._select_ledger_candidates(lines, reconcile_min_freq=2, reconcile_max_terms=10)
        terms = [t for t, _ in selected]

        # Multi-word capitalized phrase ranks first
        assert terms[0] == "demon slayer corps"
        # Shorter sub-n-grams covered by "demon slayer corps" must be dropped
        for sub in ("demon slayer", "slayer corps", "demon", "slayer", "corps"):
            assert sub not in terms
        # Mid-sentence capitalized proper noun "winterfell" is present
        assert "winterfell" in terms

    def test_mid_sentence_capitalized_outranks_lowercase_at_same_frequency(self):
        lines = [
            {"original": "They reached Winterfell before midnight.", "translated": "Έφτασαν στο Γουίντερφελ."},
            {"original": "Guard Winterfell at all costs.", "translated": "Φύλαξε το Γουίντερφελ."},
            {"original": "News from Winterfell arrived late.", "translated": "Νέα από το Γουίντερφελ."},
            {"original": "Check the lantern before leaving.", "translated": "Έλεγξε το φανάρι."},
            {"original": "Bring the lantern inside.", "translated": "Φέρε το φανάρι μέσα."},
            {"original": "Light the lantern quietly.", "translated": "Άναψε το φανάρι."},
        ]
        for _ in range(30):
            lines.append({"original": "Wait a second, I didn't see that.", "translated": "Περίμενε, δεν το είδα."})

        selected = consistency._select_ledger_candidates(lines, reconcile_min_freq=2)
        terms = [t for t, _ in selected]
        assert terms.index("winterfell") < terms.index("lantern")

    def test_excluded_sub_ngrams_matches_is_sub_ngram_semantics(self):
        # Directly compare `_build_excluded_sub_ngrams` against the `_is_sub_ngram` oracle
        # across exact matches, sub-n-grams, hyphens, apostrophes, punctuation, double spaces,
        # and 4+ token excluded phrases.
        normalized_excluded = {
            "demon slayer corps",
            "demon-slayer",
            "demon  slayer",
            "king's guard",
            "order of the silver lotus",
            "dr. strange!",
            "hashira",
        }
        indexed = consistency._build_excluded_sub_ngrams(normalized_excluded)

        probe_ngrams = [
            "demon",
            "slayer",
            "corps",
            "demon slayer",
            "slayer corps",
            "demon slayer corps",
            "king's",
            "guard",
            "king's guard",
            "order",
            "silver",
            "lotus",
            "silver lotus",
            "the silver lotus",
            "order of the",
            "of the silver",
            "strange",
            "hashira",
            "winterfell",
            "demon corps",
        ]
        for ng in probe_ngrams:
            expected = (
                ng in normalized_excluded
                or any(consistency._is_sub_ngram(ng, ex) for ex in normalized_excluded)
            )
            assert (ng in indexed) is expected, f"Mismatch for n-gram {ng!r}"

        # Specifically verify repeated spaces do not falsely collapse to single space
        double_space_only = consistency._build_excluded_sub_ngrams({"alpha  beta"})
        assert "alpha" in double_space_only
        assert "beta" in double_space_only
        assert "alpha beta" not in double_space_only
        assert not consistency._is_sub_ngram("alpha beta", "alpha  beta")

    def test_select_candidates_exclusion_edge_cases_and_empty_excluded(self):
        lines = [
            {"original": "We met the Demon-Slayer at the gate.", "translated": "t"},
            {"original": "The Demon-Slayer guarded the gate.", "translated": "t"},
            {"original": "Summon the King\u2019s Guard immediately.", "translated": "t"},
            {"original": "The King's Guard arrived at dawn.", "translated": "t"},
            {"original": "Join the Order of the Silver Lotus.", "translated": "t"},
            {"original": "Agents of the Order of the Silver Lotus watched.", "translated": "t"},
            {"original": "Defend Winterfell before midnight.", "translated": "t"},
            {"original": "Return to Winterfell tonight.", "translated": "t"},
        ]
        for _ in range(35):
            lines.append({"original": "I don't know what we're gonna do.", "translated": "t"})

        # Empty / None / whitespace-only excluded_terms must skip index construction and match None
        baseline = consistency._select_ledger_candidates(lines, reconcile_min_freq=2, excluded_terms=None)
        with patch("utils.consistency._build_excluded_sub_ngrams", wraps=consistency._build_excluded_sub_ngrams) as spy:
            assert consistency._select_ledger_candidates(lines, reconcile_min_freq=2, excluded_terms=None) == baseline
            assert consistency._select_ledger_candidates(lines, reconcile_min_freq=2, excluded_terms=set()) == baseline
            assert consistency._select_ledger_candidates(lines, reconcile_min_freq=2, excluded_terms={"", "   "}) == baseline
            assert spy.call_count == 0

        # Excluded terms with hyphens, curly apostrophes, double spaces, and 4+ tokens
        excluded = {
            "Demon-Slayer",
            "King\u2019s  Guard",
            "Order of the Silver Lotus",
        }
        selected = consistency._select_ledger_candidates(lines, reconcile_min_freq=2, excluded_terms=excluded)
        terms = [t for t, _ in selected]

        assert "winterfell" in terms
        for blocked in (
            "demon slayer",
            "demon",
            "slayer",
            "king's guard",
            "king's",
            "guard",
            "silver lotus",
            "silver",
            "lotus",
            "order",
        ):
            assert blocked not in terms

    def test_large_glossary_candidate_selection_avoids_linear_excluded_scan(self):
        def _alpha_word(n: int) -> str:
            chars = []
            x = n + 100
            for _ in range(6):
                chars.append(chr(ord("a") + (x % 26)))
                x //= 26
            return "".join(chars)

        lines = []
        for i in range(400):
            u1, u2 = _alpha_word(i * 2), _alpha_word(i * 2 + 1)
            r1 = _alpha_word(10000 + (i % 25))
            r2 = _alpha_word(20000 + (i % 25))
            lines.append({"original": f"The {u1.title()} {u2} visited {r1.title()} {r2.title()} today.", "translated": "t"})

        excluded = set()
        blocked_pairs = []
        for i in range(10):
            r1 = _alpha_word(10000 + i)
            r2 = _alpha_word(20000 + i)
            excluded.add(f"{r1.title()} {r2.title()}")
            blocked_pairs.append((r1, r2))
        for i in range(490):
            excluded.add(f"{_alpha_word(30000 + i).title()} {_alpha_word(40000 + i).title()} Guild")

        with patch("utils.consistency._is_sub_ngram", wraps=consistency._is_sub_ngram) as spy:
            selected = consistency._select_ledger_candidates(
                lines,
                reconcile_min_freq=2,
                reconcile_max_terms=15,
                excluded_terms=excluded,
            )

        selected_terms = {t for t, _ in selected}
        assert len(selected) == 15
        for r1, r2 in blocked_pairs:
            assert f"{r1} {r2}" not in selected_terms
            assert r1 not in selected_terms
            assert r2 not in selected_terms

        # `_is_sub_ngram` must only be used in the bounded `selected_terms` deduplication loop,
        # never to scan `excluded_terms`.
        normalized_excluded_lower = {e.lower() for e in excluded}
        for call in spy.call_args_list:
            assert call.args[1] not in normalized_excluded_lower
        assert spy.call_count < len(excluded)


class TestStratifiedSamplingAndTokenBudget:
    def test_stratified_sampling_caps_occurrences_evenly(self):
        indices = list(range(0, 200, 5))  # 40 occurrences
        sampled = consistency._stratified_sample_indices(indices, 12)
        assert len(sampled) == 12
        assert sampled[0] == indices[0]
        assert sampled[-1] == indices[-1]
        assert sampled == sorted(set(sampled))

    @pytest.mark.parametrize("num_lines", [500, 800, 1500])
    def test_prompt_builder_stays_within_budget_across_episode_sizes(self, num_lines):
        # Build a realistic dialogue episode with contractions, markup, stopwords, and recurring domain terms
        dialogue_templates = [
            "<i>I don't know what we're gonna do about this, man.</i>",
            "Wait, you can't just leave without telling anybody!",
            r"{\an8}He didn't think they would really come back tonight.",
            "Yeah, okay, I guess that's probably right after all.",
            "Seriously? I can't believe you didn't remember that!",
        ]
        domain_terms = [
            "Demon Slayer Corps",
            "Nichirin Blade",
            "Hashira Council",
            "Winterfell",
            "Muzan",
            "Tanjiro",
            "Nezuko",
            "Wisteria House",
            "Blood Art",
            "Water Breathing",
            "Final Selection",
            "Corps Headquarters",
            "Urokodaki",
            "Sakura Valley",
            "Shadow Guild",
            "Arcane Forge",
            "Crimson Order",
            "Silver Citadel",
        ]

        parsed_srt = []
        for i in range(num_lines):
            if i % 4 == 0:
                term = domain_terms[(i // 4) % len(domain_terms)]
                orig = f"<i>We must report to {term} before the battle begins!</i>"
                trans = f"Πρέπει να αναφέρουμε στο {term} πριν αρχίσει η μάχη!"
            else:
                orig = dialogue_templates[i % len(dialogue_templates)]
                trans = "Δεν ξέρω τι θα κάνουμε απόψε, πραγματικά δεν μπορώ να το πιστέψω."
            parsed_srt.append({"original": orig, "translated": trans})

        candidates = consistency._select_ledger_candidates(
            parsed_srt,
            reconcile_min_freq=2,
            reconcile_max_terms=15,
        )
        assert candidates
        candidate_terms = {t for t, _ in candidates}
        # Zero contraction fragments or stopwords
        for bad in ("don", "can", "didn", "don't", "can't", "didn't", "know", "think", "gonna", "an8"):
            assert bad not in candidate_terms

        prompt, included = consistency._build_ledger_prompt(
            parsed_srt=parsed_srt,
            candidates=candidates,
            target_lang_code="el",
            target_lang_name="Greek",
            reconcile_min_freq=2,
            reconcile_max_occurrences_per_term=12,
            reconcile_prompt_token_budget=4000,
        )
        assert prompt
        assert included
        assert estimate_tokens(prompt) <= 4000
        for _term, occ_indices in included:
            assert len(occ_indices) <= 12

    def test_hard_token_budget_truncates_prompt(self):
        parsed_srt = [
            {
                "original": f"We talked about Winterfell and Dragonstone on patrol number {i} with long extra details here.",
                "translated": f"Μιλήσαμε για το Γουίντερφελ και το Ντράγκονστοουν στην περιπολία {i} με πολλές λεπτομέρειες.",
            }
            for i in range(40)
        ]
        candidates = [
            ("winterfell", list(range(0, 40, 2))),
            ("dragonstone", list(range(1, 40, 2))),
        ]
        tight_budget = 450
        prompt, included = consistency._build_ledger_prompt(
            parsed_srt=parsed_srt,
            candidates=candidates,
            target_lang_code="el",
            target_lang_name="Greek",
            reconcile_min_freq=2,
            reconcile_max_occurrences_per_term=12,
            reconcile_prompt_token_budget=tight_budget,
        )
        assert prompt
        assert estimate_tokens(prompt) <= tight_budget
        # Should have truncated compared to the unconstrained 24 lines
        total_included_lines = sum(len(idxs) for _, idxs in included)
        assert total_included_lines < 24

    @pytest.mark.parametrize(
        "lang_code,lang_name,non_ascii_fill",
        [
            ("el", "Greek", "Μιλήσαμε για το Γουίντερφελ στην περιπολία με πολλές λεπτομέρειες."),
            ("ja", "Japanese", "私たちはパトロール中にウィンターフェルについて詳細に話し合いました。"),
        ],
    )
    def test_non_ascii_admits_fewer_occurrences_than_equal_length_ascii_under_same_budget(
        self, lang_code, lang_name, non_ascii_fill
    ):
        ascii_fill = "a" * len(non_ascii_fill)
        assert len(ascii_fill) == len(non_ascii_fill)

        ascii_srt = [
            {"original": f"Report about Winterfell patrol {i:02d}.", "translated": ascii_fill}
            for i in range(24)
        ]
        non_ascii_srt = [
            {"original": f"Report about Winterfell patrol {i:02d}.", "translated": non_ascii_fill}
            for i in range(24)
        ]
        candidates = [
            ("winterfell", list(range(0, 12))),
            ("patrol", list(range(12, 24))),
        ]
        budget = 450

        ascii_prompt, ascii_included = consistency._build_ledger_prompt(
            parsed_srt=ascii_srt,
            candidates=candidates,
            target_lang_code="es",
            target_lang_name="Spanish",
            reconcile_min_freq=2,
            reconcile_max_occurrences_per_term=12,
            reconcile_prompt_token_budget=budget,
        )
        non_ascii_prompt, non_ascii_included = consistency._build_ledger_prompt(
            parsed_srt=non_ascii_srt,
            candidates=candidates,
            target_lang_code=lang_code,
            target_lang_name=lang_name,
            reconcile_min_freq=2,
            reconcile_max_occurrences_per_term=12,
            reconcile_prompt_token_budget=budget,
        )

        assert ascii_prompt and non_ascii_prompt
        assert estimate_tokens(ascii_prompt) <= budget
        assert estimate_tokens(non_ascii_prompt) <= budget

        ascii_count = sum(len(idxs) for _, idxs in ascii_included)
        non_ascii_count = sum(len(idxs) for _, idxs in non_ascii_included)
        assert non_ascii_count < ascii_count


class TestDominantStemGatingAndLedger:
    @pytest.mark.asyncio
    async def test_suppresses_non_dominant_drift_and_emits_dominant_or_glossed(self, tmp_path):
        parsed_srt = [
            # Term 1: "citadel" -> 3x Ακρόπολη, 1x Κάστρο (75% dominant -> EMIT)
            {"original": "Reach the Citadel now.", "translated": "Φτάσε στην Ακρόπολη τώρα."},
            {"original": "Defend the Citadel walls.", "translated": "Υπερασπίσου την Ακρόπολη."},
            {"original": "Leave the Citadel soon.", "translated": "Φύγε από την Ακρόπολη."},
            {"original": "Enter the Citadel quietly.", "translated": "Μπες στο Κάστρο ήσυχα."},
            # Term 2: "spirit" -> 2x Πνεύμα, 2x Ψυχή (50% split, unglossed -> SUPPRESS)
            {"original": "A restless spirit appeared.", "translated": "Ένα ανήσυχο Πνεύμα εμφανίστηκε."},
            {"original": "The spirit spoke softly.", "translated": "Το Πνεύμα μίλησε απαλά."},
            {"original": "Calm the spirit down.", "translated": "Ηρέμησε την Ψυχή."},
            {"original": "Every spirit remembers.", "translated": "Κάθε Ψυχή θυμάται."},
            # Term 3: "hashira" -> 1x Χασίρα, 1x Στύλος (50% split, BUT in glossary -> EMIT)
            {"original": "Call the Hashira immediately.", "translated": "Κάλεσε τον Χασίρα αμέσως."},
            {"original": "The Hashira arrived.", "translated": "Ο Στύλος έφτασε."},
        ]
        # Pad with neutral lines so doc-freq ceiling doesn't drop test terms
        for _ in range(30):
            parsed_srt.append({"original": "I don't think we can't wait.", "translated": "Δεν νομίζω ότι πρέπει να περιμένουμε."})

        llm_payload = {
            "terms": [
                {
                    "term": "citadel",
                    "occurrences": [
                        {"line_index": 0, "rendering": "Ακρόπολη"},
                        {"line_index": 1, "rendering": "Ακρόπολη"},
                        {"line_index": 2, "rendering": "Ακρόπολη"},
                        {"line_index": 3, "rendering": "Κάστρο"},
                    ],
                },
                {
                    "term": "spirit",
                    "occurrences": [
                        {"line_index": 4, "rendering": "Πνεύμα"},
                        {"line_index": 5, "rendering": "Πνεύμα"},
                        {"line_index": 6, "rendering": "Ψυχή"},
                        {"line_index": 7, "rendering": "Ψυχή"},
                    ],
                },
                {
                    "term": "hashira",
                    "occurrences": [
                        {"line_index": 8, "rendering": "Χασίρα"},
                        {"line_index": 9, "rendering": "Στύλος"},
                        # Out-of-bounds index should be safely ignored
                        {"line_index": 9999, "rendering": "Άκυρο"},
                    ],
                },
            ]
        }

        meta = {
            "glossary": {
                "terms": [
                    {"term": "Hashira", "translation": "Χασίρα"},
                ]
            }
        }

        with (
            patch("utils.storage.load_project_metadata", return_value=meta),
            patch("utils.storage.project_dir", return_value=tmp_path),
            patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"),
            patch("adk_agents.llm_factory.generate", new=AsyncMock(return_value=json.dumps(llm_payload))),
        ):
            findings = await consistency.build_intra_episode_ledger(
                project_name="demo",
                parsed_srt=parsed_srt,
                target_lang_code="el",
                target_lang_name="Greek",
                reconcile_min_freq=2,
                # Glossed terms are only audited by the ledger in strict mode (#191).
                exclude_glossary_terms=False,
            )

        by_term = {f["term"]: f for f in findings}
        assert "citadel" in by_term
        assert by_term["citadel"]["canonical"] == "Ακρόπολη"
        assert [m["index"] for m in by_term["citadel"]["minority_lines"]] == [3]

        assert "hashira" in by_term
        assert by_term["hashira"]["canonical"] == "Χασίρα"
        assert [m["index"] for m in by_term["hashira"]["minority_lines"]] == [9]

        # Non-dominant unglossed term must be suppressed from both findings and suggestions.json
        assert "spirit" not in by_term

        suggestions_file = tmp_path / "suggestions.json"
        assert suggestions_file.exists()
        saved = json.loads(suggestions_file.read_text(encoding="utf-8"))
        saved_terms = {s["term"] for s in saved}
        assert "citadel" in saved_terms
        assert "hashira" in saved_terms
        assert "spirit" not in saved_terms
        for entry in saved:
            assert set(entry.keys()) == {"term", "suggested_translation", "occurrences", "accepted"}

    @pytest.mark.asyncio
    async def test_llm_error_returns_empty_list_without_raising(self):
        parsed_srt = [
            {"original": "Protect Winterfell today.", "translated": "Προστάτεψε το Γουίντερφελ."},
            {"original": "Return to Winterfell.", "translated": "Επίστρεψε στο Γουίντερφελ."},
        ]
        with (
            patch("utils.storage.load_project_metadata", return_value={}),
            patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"),
            patch("adk_agents.llm_factory.generate", new=AsyncMock(side_effect=RuntimeError("API down"))),
        ):
            findings = await consistency.build_intra_episode_ledger(
                project_name="demo",
                parsed_srt=parsed_srt,
                target_lang_code="el",
                target_lang_name="Greek",
            )
        assert findings == []

    def test_verified_glossary_terms_excluded_before_candidate_selection(self):
        lines = [
            {"original": "We joined the Demon Slayer Corps yesterday.", "translated": "Μπήκαμε στο Σώμα Κυνηγών Δαιμόνων."},
            {"original": "The Demon Slayer Corps protects the valley.", "translated": "Το Σώμα Κυνηγών Δαιμόνων προστατεύει."},
            {"original": "Call the Hashira immediately.", "translated": "Κάλεσε τον Χασίρα αμέσως."},
            {"original": "The Hashira arrived.", "translated": "Ο Χασίρα έφτασε."},
            {"original": "Protect Winterfell today.", "translated": "Προστάτεψε το Γουίντερφελ."},
            {"original": "Return to Winterfell tonight.", "translated": "Επίστρεψε στο Γουίντερφελ."},
            {"original": "Open the Vault immediately.", "translated": "Άνοιξε το Θησαυροφυλάκιο."},
            {"original": "Seal the Vault now.", "translated": "Σφράγισε το Θησαυροφυλάκιο."},
        ]
        for _ in range(30):
            lines.append({"original": "I don't think we should stay here.", "translated": "Δεν νομίζω ότι πρέπει να μείνουμε."})

        meta = {
            "glossary": {
                "terms": [
                    {"term": "Demon Slayer Corps", "translation": "Σώμα Κυνηγών Δαιμόνων"},
                    {"term": "Hashira", "keep_original": True, "translation": ""},
                    # Empty translation without keep_original is unverified -> should NOT be excluded
                    {"term": "Vault", "translation": ""},
                ]
            }
        }
        excluded = consistency.extract_verified_glossary_terms(meta)
        selected = consistency._select_ledger_candidates(lines, reconcile_min_freq=2, excluded_terms=excluded)
        terms = [t for t, _ in selected]

        assert "winterfell" in terms
        assert "vault" in terms
        for verified_or_sub in ("demon slayer corps", "demon slayer", "slayer corps", "demon", "slayer", "corps", "hashira"):
            assert verified_or_sub not in terms

    @pytest.mark.asyncio
    async def test_build_ledger_returns_early_without_llm_when_all_candidates_in_glossary(self):
        parsed_srt = [
            {"original": "Call the Hashira.", "translated": "Κάλεσε τον Χασίρα."},
            {"original": "The Hashira arrived.", "translated": "Ο Χασίρα έφτασε."},
            {"original": "Trust the Hashira.", "translated": "Εμπιστεύσου τον Χασίρα."},
        ]
        for _ in range(25):
            parsed_srt.append({"original": "I don't know what to say.", "translated": "Δεν ξέρω τι να πω."})

        meta = {"glossary": {"terms": [{"term": "Hashira", "translation": "Χασίρα"}]}}
        mock_load_meta = patch("utils.storage.load_project_metadata", return_value=meta)
        mock_generate = AsyncMock(return_value='{"terms": []}')

        with mock_load_meta as load_meta_spy, patch("adk_agents.llm_factory.generate", new=mock_generate):
            findings = await consistency.build_intra_episode_ledger(
                project_name="demo",
                parsed_srt=parsed_srt,
                target_lang_code="el",
                target_lang_name="Greek",
                reconcile_min_freq=2,
            )

        assert findings == []
        assert load_meta_spy.call_count == 1
        mock_generate.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_build_ledger_loads_metadata_once_and_omits_json_schema_when_structured(self):
        parsed_srt = [
            {"original": "Protect Winterfell today.", "translated": "Προστάτεψε το Γουίντερφελ."},
            {"original": "Return to Winterfell.", "translated": "Επίστρεψε στο Γουίντερφελ."},
            {"original": "Defend Winterfell always.", "translated": "Υπερασπίσου το Γουίντερφελ."},
        ]
        for _ in range(25):
            parsed_srt.append({"original": "I don't know what to say.", "translated": "Δεν ξέρω τι να πω."})

        captured_prompts = []

        async def _fake_generate(*args, **kwargs):
            captured_prompts.append(kwargs.get("prompt", ""))
            return '{"terms": []}'

        with (
            patch("utils.storage.load_project_metadata", return_value={}) as load_meta_spy,
            patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"),
            patch("utils.structured_output.use_structured_output", return_value=True),
            patch("adk_agents.llm_factory.generate", new=AsyncMock(side_effect=_fake_generate)),
        ):
            await consistency.build_intra_episode_ledger(
                project_name="demo",
                parsed_srt=parsed_srt,
                target_lang_code="el",
                target_lang_name="Greek",
            )

        assert load_meta_spy.call_count == 1
        assert len(captured_prompts) == 1
        assert "Output JSON format:" not in captured_prompts[0]

    @pytest.mark.asyncio
    async def test_build_ledger_includes_json_schema_when_structured_output_disabled(self):
        parsed_srt = [
            {"original": "Protect Winterfell today.", "translated": "Προστάτεψε το Γουίντερφελ."},
            {"original": "Return to Winterfell.", "translated": "Επίστρεψε στο Γουίντερφελ."},
            {"original": "Defend Winterfell always.", "translated": "Υπερασπίσου το Γουίντερφελ."},
        ]
        for _ in range(25):
            parsed_srt.append({"original": "I don't know what to say.", "translated": "Δεν ξέρω τι να πω."})

        captured_prompts = []

        async def _fake_generate(*args, **kwargs):
            captured_prompts.append(kwargs.get("prompt", ""))
            return '{"terms": []}'

        with (
            patch("utils.storage.load_project_metadata", return_value={}),
            patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"),
            patch("utils.structured_output.use_structured_output", return_value=False),
            patch("adk_agents.llm_factory.generate", new=AsyncMock(side_effect=_fake_generate)),
        ):
            await consistency.build_intra_episode_ledger(
                project_name="demo",
                parsed_srt=parsed_srt,
                target_lang_code="el",
                target_lang_name="Greek",
            )

        assert len(captured_prompts) == 1
        assert "Output JSON format:" in captured_prompts[0]


class TestReconcileSchemaDefaults:
    def test_settings_request_reconcile_defaults(self):
        req = SettingsRequest()
        assert req.intra_episode_reconcile_enabled is True
        assert req.intra_episode_reconcile_strict is False
        assert req.reconcile_min_freq == 2
        assert req.reconcile_max_lines == 30
        assert req.reconcile_max_terms == 15
        assert req.reconcile_max_occurrences_per_term == 12
        assert req.reconcile_prompt_token_budget == 4000


class TestConsistencyLedgerHardening:
    def test_prompt_sanitizes_ass_and_html_markup_and_collapses_whitespace(self):
        parsed_srt = [
            {
                "original": r'<i>{\an8}Protect the</i> <font color="#ffffff">Nichirin\NBlade</font>{\i0}\hnow!' + "\n  quickly.",
                "translated": r'{\pos(320,240)}<i>Προστάτεψε</i> το\N<font color="#00ff00">Σπαθί\hΝίτσιριν</font>{\i0}' + "\n  τώρα!",
            },
            {
                "original": r"{\i1}Bring\nthe\hNichirin Blade</i>\Nhere.",
                "translated": r"<b>Φέρε</b>\nτο\h{\an8}Σπαθί\NΝίτσιριν εδώ.",
            },
        ]
        candidates = [("nichirin blade", [0, 1])]
        prompt, included = consistency._build_ledger_prompt(
            parsed_srt=parsed_srt,
            candidates=candidates,
            target_lang_code="el",
            target_lang_name="Greek",
            reconcile_min_freq=2,
            reconcile_prompt_token_budget=4000,
            primary_lang_code="el",
        )
        assert prompt
        assert included == [("nichirin blade", [0, 1])]
        assert estimate_tokens(prompt) <= 4000
        for forbidden in (r"{\an8}", r"{\i0}", r"{\i1}", r"{\pos", "<i>", "</i>", "<font", "</font>", "<b>", "</b>", r"\N", r"\n", r"\h"):
            assert forbidden not in prompt
        assert 'Line 0: "Protect the Nichirin Blade now! quickly." -> "Προστάτεψε το Σπαθί Νίτσιριν τώρα!"' in prompt
        assert 'Line 1: "Bring the Nichirin Blade here." -> "Φέρε το Σπαθί Νίτσιριν εδώ."' in prompt

    @pytest.mark.parametrize("lang_variant", ["Greek", "el", "el-GR", "ell"])
    def test_tokenize_and_normalize_greek_detection_across_language_variants(self, lang_variant):
        from utils.text_normalize import tokenize_and_normalize

        nom = tuple(tokenize_and_normalize("Σώμα Κυνηγών Δαιμόνων", lang=lang_variant, stem_tokens=True))
        gen = tuple(tokenize_and_normalize("Σώματος Κυνηγών Δαιμόνων", lang=lang_variant, stem_tokens=True))
        styled = tuple(tokenize_and_normalize(r"<i>Σώμα</i> {\an8}Κυνηγών\NΔαιμόνων", lang=lang_variant, stem_tokens=True))
        assert nom == gen == styled
        assert len(nom) == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize("target_lang_name", ["Greek", "el", "el-GR", "ell"])
    async def test_multiword_greek_inflections_and_markup_produce_zero_false_drift(self, tmp_path, target_lang_name):
        parsed_srt = [
            {"original": "We joined the Demon Slayer Corps yesterday.", "translated": "Μπήκαμε στο Σώμα Κυνηγών Δαιμόνων."},
            {"original": "Every member of the Demon Slayer Corps trains.", "translated": "Κάθε μέλος του Σώματος Κυνηγών Δαιμόνων προπονείται."},
            {"original": "The Demon Slayer Corps protects us.", "translated": r"<i>Το Σώμα</i> {\an8}Κυνηγών\NΔαιμόνων μας προστατεύει."},
        ]
        for _ in range(30):
            parsed_srt.append({"original": "I don't think we should stay here.", "translated": "Δεν νομίζω ότι πρέπει να μείνουμε."})

        llm_payload = {
            "terms": [
                {
                    "term": "demon slayer corps",
                    "occurrences": [
                        {"line_index": 0, "rendering": "Σώμα Κυνηγών Δαιμόνων"},
                        {"line_index": 1, "rendering": "Σώματος Κυνηγών Δαιμόνων"},
                        {"line_index": 2, "rendering": r"<i>Σώμα</i> {\an8}Κυνηγών\NΔαιμόνων"},
                    ],
                }
            ]
        }

        with (
            patch("utils.storage.load_project_metadata", return_value={"target_language": "Greek"}),
            patch("utils.storage.project_dir", return_value=tmp_path),
            patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"),
            patch("adk_agents.llm_factory.generate", new=AsyncMock(return_value=json.dumps(llm_payload))),
        ):
            findings = await consistency.build_intra_episode_ledger(
                project_name="demo",
                parsed_srt=parsed_srt,
                target_lang_code="el",
                target_lang_name=target_lang_name,
                reconcile_min_freq=2,
            )

        assert findings == []
        assert not (tmp_path / "suggestions.json").exists()

    @pytest.mark.asyncio
    async def test_secondary_language_audit_isolates_missing_target_and_skips_before_budget(self, tmp_path):
        # Part A: Spanish translations missing on almost all lines -> must skip before LLM call and never leak Greek
        untranslated_es_srt = [
            {"original": "Reach the Citadel now.", "translated": "Φτάσε στην Ακρόπολη τώρα.", "translations": {"el": "Φτάσε στην Ακρόπολη τώρα.", "es": "Llega a la Ciudadela ahora."}},
            {"original": "Defend the Citadel walls.", "translated": "Υπερασπίσου την Ακρόπολη.", "translations": {"el": "Υπερασπίσου την Ακρόπολη."}},
            {"original": "Leave the Citadel soon.", "translated": "Φύγε από την Ακρόπολη."},
        ]
        for _ in range(25):
            untranslated_es_srt.append({"original": "I don't know what to say.", "translated": "Δεν ξέρω τι να πω.", "translations": {"el": "Δεν ξέρω τι να πω."}})

        prompt_empty, included_empty = consistency._build_ledger_prompt(
            parsed_srt=untranslated_es_srt,
            candidates=[("citadel", [0, 1, 2])],
            target_lang_code="es",
            target_lang_name="Spanish",
            reconcile_min_freq=2,
            primary_lang_code="el",
        )
        assert prompt_empty == ""
        assert included_empty == []

        mock_generate = AsyncMock()
        with (
            patch("utils.storage.load_project_metadata", return_value={"target_language": "Greek"}),
            patch("utils.storage.project_dir", return_value=tmp_path),
            patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"),
            patch("adk_agents.llm_factory.generate", new=mock_generate),
        ):
            findings_empty = await consistency.build_intra_episode_ledger(
                project_name="demo",
                parsed_srt=untranslated_es_srt,
                target_lang_code="es",
                target_lang_name="Spanish",
                reconcile_min_freq=2,
            )
        assert findings_empty == []
        mock_generate.assert_not_awaited()

        # Part B: 4 lines have Spanish, 1 line lacks Spanish (has only Greek) -> Greek must never appear in prompt or minority_lines
        partial_es_srt = [
            {"original": "Reach the Citadel now.", "translated": "Φτάσε στην Ακρόπολη.", "translations": {"el": "Φτάσε στην Ακρόπολη.", "es": "Llega a la Ciudadela."}},
            {"original": "Defend the Citadel walls.", "translated": "Υπερασπίσου την Ακρόπολη.", "translations": {"el": "Υπερασπίσου την Ακρόπολη.", "es": "Defiende la Ciudadela."}},
            {"original": "Guard the Citadel gate.", "translated": "Φύλαξε την Ακρόπολη.", "translations": {"el": "Φύλαξε την Ακρόπολη.", "es": "Vigila la Ciudadela."}},
            {"original": "Enter the Citadel quietly.", "translated": "Μπες στην Ακρόπολη.", "translations": {"el": "Μπες στην Ακρόπολη.", "es": "Entra en la Fortaleza."}},
            {"original": "Leave the Citadel soon.", "translated": "Φύγε από την Ακρόπολη.", "translations": {"el": "Φύγε από την Ακρόπολη."}},
        ]
        for _ in range(30):
            partial_es_srt.append({"original": "I don't think we should wait.", "translated": "Δεν νομίζω ότι πρέπει να περιμένουμε.", "translations": {"el": "Δεν νομίζω ότι πρέπει να περιμένουμε."}})

        captured_prompts = []

        async def _fake_generate(**kwargs):
            captured_prompts.append(kwargs["prompt"])
            return json.dumps({
                "terms": [
                    {
                        "term": "citadel",
                        "occurrences": [
                            {"line_index": 0, "rendering": "Ciudadela"},
                            {"line_index": 1, "rendering": "Ciudadela"},
                            {"line_index": 2, "rendering": "Ciudadela"},
                            {"line_index": 3, "rendering": "Fortaleza"},
                            # Line 4 was untranslated in Spanish and excluded from prompt
                            {"line_index": 4, "rendering": "Ακρόπολη"},
                        ],
                    }
                ]
            })

        with (
            patch("utils.storage.load_project_metadata", return_value={"target_language": "Greek"}),
            patch("utils.storage.project_dir", return_value=tmp_path),
            patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"),
            patch("adk_agents.llm_factory.generate", side_effect=_fake_generate),
        ):
            findings = await consistency.build_intra_episode_ledger(
                project_name="demo",
                parsed_srt=partial_es_srt,
                target_lang_code="es",
                target_lang_name="Spanish",
                reconcile_min_freq=2,
            )

        assert len(captured_prompts) == 1
        assert "Ακρόπολη" not in captured_prompts[0]
        assert "Line 4:" not in captured_prompts[0]
        assert len(findings) == 1
        assert findings[0]["term"] == "citadel"
        assert findings[0]["canonical"] == "Ciudadela"
        assert findings[0]["minority_lines"] == [
            {
                "index": 3,
                "original": "Enter the Citadel quietly.",
                "current_translation": "Entra en la Fortaleza.",
            }
        ]

    @pytest.mark.asyncio
    async def test_candidate_index_bounds_deduplication_and_suggestions_count(self, tmp_path):
        parsed_srt = [
            # citadel: lines 0..3
            {"original": "Reach the Citadel now.", "translated": "Φτάσε στην Ακρόπολη τώρα."},
            {"original": "Defend the Citadel walls.", "translated": "Υπερασπίσου την Ακρόπολη."},
            {"original": "Leave the Citadel soon.", "translated": "Φύγε από την Ακρόπολη."},
            {"original": "Enter the Citadel quietly.", "translated": "Μπες στο Κάστρο ήσυχα."},
            # spirit: lines 4..7 (true 50/50 split; duplicates must NOT inflate ratio above 60%)
            {"original": "A restless spirit appeared.", "translated": "Ένα ανήσυχο Πνεύμα εμφανίστηκε."},
            {"original": "The spirit spoke softly.", "translated": "Το Πνεύμα μίλησε απαλά."},
            {"original": "Calm the spirit down.", "translated": "Ηρέμησε την Ψυχή."},
            {"original": "Every spirit remembers.", "translated": "Κάθε Ψυχή θυμάται."},
        ]
        for _ in range(30):
            parsed_srt.append({"original": "I don't think we can't wait.", "translated": "Δεν νομίζω ότι πρέπει να περιμένουμε."})

        llm_payload = {
            "terms": [
                {
                    "term": "citadel",
                    "occurrences": [
                        {"line_index": 0, "rendering": "Ακρόπολη"},
                        {"line_index": 0, "rendering": "Ακρόπολη"},  # duplicate
                        {"line_index": 1, "rendering": "Ακρόπολη"},
                        {"line_index": True, "rendering": "Κάστρο"},  # boolean index
                        {"line_index": False, "rendering": "Κάστρο"},  # boolean index
                        {"line_index": 2, "rendering": "Ακρόπολη"},
                        {"line_index": 3, "rendering": "Κάστρο"},
                        {"line_index": 10, "rendering": "Κάστρο"},  # in-bounds of parsed_srt, but NOT requested for citadel
                        {"line_index": 2, "rendering": "<i>...</i>"},  # empty normalized stem
                    ],
                },
                {
                    "term": "spirit",
                    "occurrences": [
                        {"line_index": 4, "rendering": "Πνεύμα"},
                        {"line_index": 4, "rendering": "Πνεύμα"},  # duplicate trying to inflate majority
                        {"line_index": 4, "rendering": "Πνεύμα"},  # duplicate trying to inflate majority
                        {"line_index": 5, "rendering": "Πνεύμα"},
                        {"line_index": 6, "rendering": "Ψυχή"},
                        {"line_index": 7, "rendering": "Ψυχή"},
                    ],
                },
                {
                    "term": "unknown hallucinated term",
                    "occurrences": [
                        {"line_index": 0, "rendering": "Άλλο"},
                        {"line_index": 1, "rendering": "Κάτι"},
                    ],
                },
            ]
        }

        with (
            patch("utils.storage.load_project_metadata", return_value={"target_language": "Greek"}),
            patch("utils.storage.project_dir", return_value=tmp_path),
            patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"),
            patch("adk_agents.llm_factory.generate", new=AsyncMock(return_value=json.dumps(llm_payload))),
        ):
            findings = await consistency.build_intra_episode_ledger(
                project_name="demo",
                parsed_srt=parsed_srt,
                target_lang_code="el",
                target_lang_name="Greek",
                reconcile_min_freq=2,
            )

        by_term = {f["term"]: f for f in findings}
        assert list(by_term.keys()) == ["citadel"]
        assert [m["index"] for m in by_term["citadel"]["minority_lines"]] == [3]

        saved = json.loads((tmp_path / "suggestions.json").read_text(encoding="utf-8"))
        assert len(saved) == 1
        assert saved[0]["term"] == "citadel"
        # Must record total_valid (4 unique valid occurrences), NOT raw len(occurrences) (9)
        assert saved[0]["occurrences"] == 4

    @pytest.mark.asyncio
    async def test_100_percent_glossary_violation_emits_all_occurrences_and_match_emits_none(self, tmp_path):
        parsed_srt = [
            # Hashira: 100% wrong (all 3 rendered as Στύλος instead of glossary Χασίρα)
            {"original": "Call the Hashira immediately.", "translated": "Κάλεσε τον Στύλο αμέσως."},
            {"original": "The Hashira arrived at dawn.", "translated": "Ο Στύλος έφτασε την αυγή."},
            {"original": "Every Hashira protects the village.", "translated": "Κάθε Στύλος προστατεύει το χωριό."},
            # Demon Slayer Corps: 100% matching glossary via Greek inflection
            {"original": "Join the Demon Slayer Corps.", "translated": "Μπες στο Σώμα Κυνηγών Δαιμόνων."},
            {"original": "Orders from the Demon Slayer Corps.", "translated": "Διαταγές του Σώματος Κυνηγών Δαιμόνων."},
        ]
        for _ in range(30):
            parsed_srt.append({"original": "I don't think we should stay here.", "translated": "Δεν νομίζω ότι πρέπει να μείνουμε."})

        llm_payload = {
            "terms": [
                {
                    "term": "hashira",
                    "occurrences": [
                        {"line_index": 0, "rendering": "Στύλο"},
                        {"line_index": 1, "rendering": "Στύλος"},
                        {"line_index": 2, "rendering": "Στύλος"},
                    ],
                },
                {
                    "term": "demon slayer corps",
                    "occurrences": [
                        {"line_index": 3, "rendering": "Σώμα Κυνηγών Δαιμόνων"},
                        {"line_index": 4, "rendering": "Σώματος Κυνηγών Δαιμόνων"},
                    ],
                },
            ]
        }

        meta = {
            "target_language": "Greek",
            "glossary": {
                "terms": [
                    {"term": "Hashira", "translation": "Χασίρα"},
                    {"term": "Demon Slayer Corps", "translation": "Σώμα Κυνηγών Δαιμόνων"},
                ]
            },
        }

        with (
            patch("utils.storage.load_project_metadata", return_value=meta),
            patch("utils.storage.project_dir", return_value=tmp_path),
            patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"),
            patch("adk_agents.llm_factory.generate", new=AsyncMock(return_value=json.dumps(llm_payload))),
        ):
            findings = await consistency.build_intra_episode_ledger(
                project_name="demo",
                parsed_srt=parsed_srt,
                target_lang_code="el",
                target_lang_name="Greek",
                reconcile_min_freq=2,
                # Glossed terms are only audited by the ledger in strict mode (#191).
                exclude_glossary_terms=False,
            )

        assert len(findings) == 1
        assert findings[0]["term"] == "hashira"
        assert findings[0]["canonical"] == "Χασίρα"
        assert [m["index"] for m in findings[0]["minority_lines"]] == [0, 1, 2]

        saved = json.loads((tmp_path / "suggestions.json").read_text(encoding="utf-8"))
        assert len(saved) == 1
        assert saved[0]["term"] == "hashira"
        assert saved[0]["occurrences"] == 3


class TestDeduplicatedPromptAndCompactSchema:
    def test_shared_lines_emitted_once_in_lines_section_followed_by_terms_section(self):
        parsed_srt = [
            {
                "original": "The Demon Slayer Corps drew the Nichirin Blade at Winterfell.",
                "translated": "Το Σώμα Κυνηγών Δαιμόνων τράβηξε το Σπαθί Νίτσιριν στο Γουίντερφελ.",
            },
            {
                "original": "Winterfell guards respect the Demon Slayer Corps and the Nichirin Blade.",
                "translated": "Οι φρουροί του Γουίντερφελ σέβονται το Σώμα Κυνηγών Δαιμόνων και το Σπαθί Νίτσιριν.",
            },
            {
                "original": "Every Nichirin Blade belongs to the Demon Slayer Corps.",
                "translated": "Κάθε Σπαθί Νίτσιριν ανήκει στο Σώμα Κυνηγών Δαιμόνων.",
            },
        ]
        candidates = [
            ("demon slayer corps", [0, 1, 2]),
            ("nichirin blade", [0, 1, 2]),
            ("winterfell", [0, 1]),
        ]

        prompt, included = consistency._build_ledger_prompt(
            parsed_srt=parsed_srt,
            candidates=candidates,
            target_lang_code="el",
            target_lang_name="Greek",
            reconcile_min_freq=2,
            reconcile_max_occurrences_per_term=12,
            reconcile_prompt_token_budget=4000,
        )

        assert included == candidates
        lines_pos = prompt.index("Lines:\n")
        terms_pos = prompt.index("Terms:\n")
        assert lines_pos < terms_pos

        lines_section = prompt[lines_pos:terms_pos]
        terms_section = prompt[terms_pos:]
        assert lines_section.count("Line 0:") == 1
        assert lines_section.count("Line 1:") == 1
        assert lines_section.count("Line 2:") == 1
        assert '"demon slayer corps": [0, 1, 2]' in terms_section
        assert '"nichirin blade": [0, 1, 2]' in terms_section
        assert '"winterfell": [0, 1]' in terms_section

    def test_fifteen_overlapping_terms_fit_within_default_4000_token_budget(self):
        terms = [
            "demon slayer corps", "nichirin blade", "hashira council", "winterfell", "dragonstone",
            "wisteria house", "blood demon art", "water breathing", "final selection", "corps headquarters",
            "sakura valley", "shadow guild", "arcane forge", "crimson order", "silver citadel",
        ]
        parsed_srt = []
        term_to_indices = {t: [] for t in terms}
        for i in range(45):
            line_terms = [terms[(i + j * 3) % len(terms)] for j in range(4)]
            for t in line_terms:
                term_to_indices[t].append(i)
            parsed_srt.append({
                "original": (
                    f"Report at cue {i}: {line_terms[0]}, {line_terms[1]}, "
                    f"{line_terms[2]}, and {line_terms[3]} must hold."
                ),
                "translated": (
                    f"Αναφορά στη γραμμή {i}: τα {line_terms[0]}, {line_terms[1]}, "
                    f"{line_terms[2]} και {line_terms[3]} πρέπει να κρατήσουν."
                ),
            })

        candidates = [(t, term_to_indices[t]) for t in terms]
        prompt, included = consistency._build_ledger_prompt(
            parsed_srt=parsed_srt,
            candidates=candidates,
            target_lang_code="el",
            target_lang_name="Greek",
            reconcile_min_freq=2,
            reconcile_max_occurrences_per_term=12,
            reconcile_prompt_token_budget=4000,
        )

        assert len(included) == 15
        assert estimate_tokens(prompt) <= 4000
        # Each of the 45 shared cues must appear exactly once in the Lines section
        line_headers = [ln for ln in prompt.splitlines() if ln.startswith("Line ")]
        assert len(line_headers) == 45

    def test_build_ledger_prompt_runs_single_final_estimate_tokens_check(self):
        parsed_srt = [
            {
                "original": f"Patrol {i} reported sightings near Winterfell and Dragonstone.",
                "translated": f"Η περιπολία {i} ανέφερε κινήσεις κοντά στο Γουίντερφελ και το Ντράγκονστοουν.",
            }
            for i in range(30)
        ]
        candidates = [
            ("winterfell", list(range(0, 20))),
            ("dragonstone", list(range(5, 25))),
            ("patrol", list(range(10, 30))),
        ]

        with patch("utils.consistency.estimate_tokens", wraps=estimate_tokens) as est_spy:
            prompt, included = consistency._build_ledger_prompt(
                parsed_srt=parsed_srt,
                candidates=candidates,
                target_lang_code="el",
                target_lang_name="Greek",
                reconcile_min_freq=2,
                reconcile_max_occurrences_per_term=12,
                reconcile_prompt_token_budget=450,
            )

        assert prompt
        assert included
        assert estimate_tokens(prompt) <= 450
        # Incremental quarter-token tracking means estimate_tokens is only called once at the end.
        assert est_spy.call_count == 1

    @pytest.mark.asyncio
    async def test_compact_schema_fields_and_fallback_prompt_example(self):
        parsed_srt = [
            {"original": "Protect Winterfell today.", "translated": "Προστάτεψε το Γουίντερφελ."},
            {"original": "Return to Winterfell.", "translated": "Επίστρεψε στο Γουίντερφελ."},
            {"original": "Defend Winterfell always.", "translated": "Υπερασπίσου το Γουίντερφελ."},
        ]
        for _ in range(25):
            parsed_srt.append({"original": "I don't know what to say.", "translated": "Δεν ξέρω τι να πω."})

        captured_calls = []

        async def _fake_generate(*args, **kwargs):
            captured_calls.append(kwargs)
            return '{"t": []}'

        with (
            patch("utils.storage.load_project_metadata", return_value={}),
            patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"),
            patch("utils.structured_output.use_structured_output", return_value=False),
            patch("adk_agents.llm_factory.generate", new=AsyncMock(side_effect=_fake_generate)),
        ):
            await consistency.build_intra_episode_ledger(
                project_name="demo",
                parsed_srt=parsed_srt,
                target_lang_code="el",
                target_lang_name="Greek",
            )

        assert len(captured_calls) == 1
        call = captured_calls[0]
        prompt = call["prompt"]
        assert "Output JSON format:" in prompt
        assert '"t": [' in prompt
        assert '"k": "english term"' in prompt
        assert '"o": [' in prompt
        assert '"i": 0, "r":' in prompt

        schema_cls = call["response_schema"]
        schema_json = schema_cls.model_json_schema()
        assert "t" in schema_json["properties"]
        defs = schema_json.get("$defs", {})
        term_def = defs["TermRenderings"]["properties"]
        occ_def = defs["Occurrence"]["properties"]
        assert set(term_def.keys()) == {"k", "o"}
        assert set(occ_def.keys()) == {"i", "r"}

    @pytest.mark.asyncio
    async def test_compact_and_legacy_responses_produce_identical_drift_findings(self, tmp_path):
        parsed_srt = [
            {"original": "Reach the Citadel now.", "translated": "Φτάσε στην Ακρόπολη τώρα."},
            {"original": "Defend the Citadel walls.", "translated": "Υπερασπίσου την Ακρόπολη."},
            {"original": "Leave the Citadel soon.", "translated": "Φύγε από την Ακρόπολη."},
            {"original": "Enter the Citadel quietly.", "translated": "Μπες στο Κάστρο ήσυχα."},
        ]
        for _ in range(30):
            parsed_srt.append({"original": "I don't think we can't wait.", "translated": "Δεν νομίζω ότι πρέπει να περιμένουμε."})

        compact_payload = {
            "t": [
                {
                    "k": "citadel",
                    "o": [
                        {"i": 0, "r": "Ακρόπολη"},
                        {"i": 1, "r": "Ακρόπολη"},
                        {"i": 2, "r": "Ακρόπολη"},
                        {"i": 3, "r": "Κάστρο"},
                    ],
                }
            ]
        }
        legacy_payload = {
            "terms": [
                {
                    "term": "citadel",
                    "occurrences": [
                        {"line_index": 0, "rendering": "Ακρόπολη"},
                        {"line_index": 1, "rendering": "Ακρόπολη"},
                        {"line_index": 2, "rendering": "Ακρόπολη"},
                        {"line_index": 3, "rendering": "Κάστρο"},
                    ],
                }
            ]
        }

        compact_dir = tmp_path / "compact"
        legacy_dir = tmp_path / "legacy"

        with (
            patch("utils.storage.load_project_metadata", return_value={}),
            patch("utils.storage.project_dir", return_value=compact_dir),
            patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"),
            patch("adk_agents.llm_factory.generate", new=AsyncMock(return_value=json.dumps(compact_payload))),
        ):
            compact_findings = await consistency.build_intra_episode_ledger(
                project_name="demo",
                parsed_srt=parsed_srt,
                target_lang_code="el",
                target_lang_name="Greek",
                reconcile_min_freq=2,
            )

        with (
            patch("utils.storage.load_project_metadata", return_value={}),
            patch("utils.storage.project_dir", return_value=legacy_dir),
            patch("utils.model_resolver.resolve_model", return_value="gemini-flash-lite-latest"),
            patch("adk_agents.llm_factory.generate", new=AsyncMock(return_value=json.dumps(legacy_payload))),
        ):
            legacy_findings = await consistency.build_intra_episode_ledger(
                project_name="demo",
                parsed_srt=parsed_srt,
                target_lang_code="el",
                target_lang_name="Greek",
                reconcile_min_freq=2,
            )

        assert compact_findings == legacy_findings
        assert len(compact_findings) == 1
        assert compact_findings[0]["term"] == "citadel"
        assert compact_findings[0]["canonical"] == "Ακρόπολη"
        assert [m["index"] for m in compact_findings[0]["minority_lines"]] == [3]

        compact_suggestions = json.loads((compact_dir / "suggestions.json").read_text(encoding="utf-8"))
        legacy_suggestions = json.loads((legacy_dir / "suggestions.json").read_text(encoding="utf-8"))
        assert compact_suggestions == legacy_suggestions

    def test_compact_json_keys_reduce_output_tokens_by_at_least_25_percent(self):
        terms = [f"term_{idx:02d}" for idx in range(15)]
        verbose_payload = {
            "terms": [
                {
                    "term": t,
                    "occurrences": [
                        {"line_index": i * 3, "rendering": f"Μετάφραση_{t}"}
                        for i in range(12)
                    ],
                }
                for t in terms
            ]
        }
        compact_payload = {
            "t": [
                {
                    "k": t,
                    "o": [
                        {"i": i * 3, "r": f"Μετάφραση_{t}"}
                        for i in range(12)
                    ],
                }
                for t in terms
            ]
        }

        verbose_tokens = estimate_tokens(json.dumps(verbose_payload, ensure_ascii=False))
        compact_tokens = estimate_tokens(json.dumps(compact_payload, ensure_ascii=False))
        reduction = (verbose_tokens - compact_tokens) / verbose_tokens
        assert reduction >= 0.25

