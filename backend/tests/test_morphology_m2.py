"""
Comprehensive M2 Test Suite:
- Morphologically-Aware Greek Suffix Stemming (Imparisyllabics, Ancient Genitives, Participles, Comparatives)
- Non-Destructive Glossary Enforcement (Elimination of raw nominative lemma overrides in oblique clauses)
- Zero-Token Morphology-Aware QC Funnel Validation & Batched Repair Integration
"""

import pytest
from unittest.mock import patch

from utils.text_normalize import (
    stem_greek,
    contains_term,
    tokenize_and_normalize,
    strip_accents_and_normalize,
    GlossaryTermIndex,
)
from utils.glossary_enforcer import enforce_glossary, detect_glossary_violations
from utils.qc_funnel import validate_lines, build_repair_prompt


# ==============================================================================
# SECTION 1: Modern Greek Morphology & Suffix Stemming Unit Tests
# ==============================================================================

class TestGreekMorphologyStemmer:

    def test_parisyllabic_masculines(self):
        """Parisyllabic masculine nouns/names in -ος, -ας, -ης across all cases."""
        # -ος: Πέτρος
        assert stem_greek("Πέτρος") == "πετρ"
        assert stem_greek("Πέτρου") == "πετρ"
        assert stem_greek("Πέτρο") == "πετρ"
        assert stem_greek("Πέτρε") == "πετρ"
        assert stem_greek("Πέτροι") == "πετρ"
        assert stem_greek("Πέτρων") == "πετρ"
        assert stem_greek("Πέτρους") == "πετρ"

        # -ος: Καπετάνιος
        assert stem_greek("Καπετάνιος") == "καπεταν"
        assert stem_greek("Καπετάνιου") == "καπεταν"
        assert stem_greek("Καπετάνιο") == "καπεταν"
        assert stem_greek("Καπετάνιε") == "καπεταν"
        assert stem_greek("Καπετάνιοι") == "καπεταν"
        assert stem_greek("Καπετάνιων") == "καπεταν"
        assert stem_greek("Καπετάνιους") == "καπεταν"

        # -ας: Κώστας / φύλακας
        assert stem_greek("Κώστας") == "κωστ"
        assert stem_greek("Κώστα") == "κωστ"
        assert stem_greek("Κώστες") == "κωστ"
        assert stem_greek("φύλακας") == "φυλακ"
        assert stem_greek("φύλακα") == "φυλακ"
        assert stem_greek("φύλακες") == "φυλακ"
        assert stem_greek("φυλάκων") == "φυλακ"

        # -ης: Γιάννης / ναύτης
        assert stem_greek("Γιάννης") == "γιανν"
        assert stem_greek("Γιάννη") == "γιανν"
        assert stem_greek("ναύτης") == "ναυτ"
        assert stem_greek("ναύτη") == "ναυτ"
        assert stem_greek("ναύτες") == "ναυτ"
        assert stem_greek("ναυτών") == "ναυτ"


    def test_imparisyllabic_neuters_geminate_and_various_roots(self):
        """Additional imparisyllabic neuters with single and double consonants across all inflections."""
        # γράμμα / γράμματος / γράμματα / γραμμάτων -> γραμ
        assert stem_greek("γράμμα") == "γραμ"
        assert stem_greek("γράμματος") == "γραμ"
        assert stem_greek("γράμματα") == "γραμ"
        assert stem_greek("γραμμάτων") == "γραμ"

        # πρόβλημα / προβλήματος / προβλήματα / προβλημάτων -> προβλημ
        assert stem_greek("πρόβλημα") == "προβλημ"
        assert stem_greek("προβλήματος") == "προβλημ"
        assert stem_greek("προβλήματα") == "προβλημ"
        assert stem_greek("προβλημάτων") == "προβλημ"

        # μάθημα / μαθήματος / μαθήματα / μαθημάτων -> μαθημ
        assert stem_greek("μάθημα") == "μαθημ"
        assert stem_greek("μαθήματος") == "μαθημ"
        assert stem_greek("μαθήματα") == "μαθημ"
        assert stem_greek("μαθημάτων") == "μαθημ"

        # πράγμα / πράγματος / πράγματα / πραγμάτων -> πραγμ
        assert stem_greek("πράγμα") == "πραγμ"
        assert stem_greek("πράγματος") == "πραγμ"
        assert stem_greek("πράγματα") == "πραγμ"
        assert stem_greek("πραγμάτων") == "πραγμ"

        # σφάλμα / σφάλματος / σφάλματα / σφαλμάτων -> σφαλμ
        assert stem_greek("σφάλμα") == "σφαλμ"
        assert stem_greek("σφάλματος") == "σφαλμ"
        assert stem_greek("σφάλματα") == "σφαλμ"
        assert stem_greek("σφαλμάτων") == "σφαλμ"

        # σώμα / σώματος / σώματα / σωμάτων -> σωμ
        assert stem_greek("σώμα") == "σωμ"
        assert stem_greek("σώματος") == "σωμ"
        assert stem_greek("σώματα") == "σωμ"
        assert stem_greek("σωμάτων") == "σωμ"

    def test_imparisyllabic_neuters(self):
        """Imparisyllabic neuters in -μα/-ματος and -σιμο/-σιματος."""
        # πρόγραμμα
        assert stem_greek("πρόγραμμα") == "προγραμ"
        assert stem_greek("προγράμματος") == "προγραμ"
        assert stem_greek("προγράμματα") == "προγραμ"
        assert stem_greek("προγραμμάτων") == "προγραμ"

        # σύστημα
        assert stem_greek("σύστημα") == stem_greek("συστήματος")
        assert stem_greek("σύστημα") == stem_greek("συστήματα")
        assert stem_greek("σύστημα") == stem_greek("συστημάτων")

        # όνομα
        assert stem_greek("όνομα") == "ονομ"
        assert stem_greek("ονόματος") == "ονομ"
        assert stem_greek("ονόματα") == "ονομ"
        assert stem_greek("ονομάτων") == "ονομ"

        # τρέξιμο / τρεξίματος
        assert stem_greek("τρέξιμο") == "τρεξ"
        assert stem_greek("τρεξίματος") == "τρεξ"
        assert stem_greek("τρεξίματα") == "τρεξ"
        assert stem_greek("τρεξιμάτων") == "τρεξ"

    def test_imparisyllabic_masculines_and_feminines(self):
        """Imparisyllabic plurals in -ηδες, -ηδων, -ουδες, -ουδων, -εδες, -εδων."""
        # καφετζής / καφετζήδες / καφετζήδων
        assert stem_greek("καφετζής") == "καφετζ"
        assert stem_greek("καφετζή") == "καφετζ"
        assert stem_greek("καφετζήδες") == "καφετζ"
        assert stem_greek("καφετζήδων") == "καφετζ"

        # παππούς / παππούδες / παππούδων
        assert stem_greek("παππούς") == "παππ"
        assert stem_greek("παππού") == "παππ"
        assert stem_greek("παππούδες") == "παππ"
        assert stem_greek("παππούδων") == "παππ"

        # καφές / καφέδες / καφέδων
        assert stem_greek("καφές") == "καφ"
        assert stem_greek("καφέ") == "καφ"
        assert stem_greek("καφέδες") == "καφ"
        assert stem_greek("καφέδων") == "καφ"

        # αλεπού / αλεπούδες / αλεπούδων
        assert stem_greek("αλεπού") == "αλεπ"
        assert stem_greek("αλεπούδες") == "αλεπ"
        assert stem_greek("αλεπούδων") == "αλεπ"

    def test_learned_ancient_genitives(self):
        """Learned / ancient genitives and plurals in -εως, -εων, -εις."""
        # πόλη / πόλεως / πόλεων / πόλεις
        assert stem_greek("πόλη") == "πολ"
        assert stem_greek("πόλης") == "πολ"
        assert stem_greek("πόλεως") == "πολ"
        assert stem_greek("πόλεων") == "πολ"
        assert stem_greek("πόλεις") == "πολ"

        # κίνηση / κινήσεως / κινήσεων / κινήσεις
        assert stem_greek("κίνηση") == "κινησ"
        assert stem_greek("κίνησης") == "κινησ"
        assert stem_greek("κινήσεως") == "κινησ"
        assert stem_greek("κινήσεων") == "κινησ"
        assert stem_greek("κινήσεις") == "κινησ"

        # τάξη / τάξεως / τάξεων / τάξεις
        assert stem_greek("τάξη") == "ταξ"
        assert stem_greek("τάξης") == "ταξ"
        assert stem_greek("τάξεως") == "ταξ"
        assert stem_greek("τάξεων") == "ταξ"
        assert stem_greek("τάξεις") == "ταξ"

    def test_participles_and_comparative_adjectives(self):
        """Participles (-μενος) and comparatives (-τερος) across all genders/cases."""
        # κουρασμένος / κουρασμένη / κουρασμένο / κουρασμένων / κουρασμένους
        assert stem_greek("κουρασμένος") == "κουρασ"
        assert stem_greek("κουρασμένη") == "κουρασ"
        assert stem_greek("κουρασμένο") == "κουρασ"
        assert stem_greek("κουρασμένου") == "κουρασ"
        assert stem_greek("κουρασμένης") == "κουρασ"
        assert stem_greek("κουρασμένων") == "κουρασ"
        assert stem_greek("κουρασμένους") == "κουρασ"
        assert stem_greek("κουρασμένες") == "κουρασ"
        assert stem_greek("κουρασμένα") == "κουρασ"
        assert stem_greek("κουρασμένοι") == "κουρασ"

        # καλύτερος / καλύτερη / καλύτερο / καλύτερων / καλύτερους
        assert stem_greek("καλύτερος") == "καλυ"
        assert stem_greek("καλύτερη") == "καλυ"
        assert stem_greek("καλύτερο") == "καλυ"
        assert stem_greek("καλύτερου") == "καλυ"
        assert stem_greek("καλύτερης") == "καλυ"
        assert stem_greek("καλύτερων") == "καλυ"
        assert stem_greek("καλύτερους") == "καλυ"
        assert stem_greek("καλύτερες") == "καλυ"
        assert stem_greek("καλύτερα") == "καλυ"
        assert stem_greek("καλύτεροι") == "καλυ"

    def test_short_roots_and_particles_stem_length_protection(self):
        """Roots with <= 3 characters must not be over-stripped."""
        assert stem_greek("της") == "τησ"
        assert stem_greek("τον") == "τον"
        assert stem_greek("Ρος") == "ροσ"
        assert stem_greek("φως") == "φωσ"
        assert stem_greek("γη") == "γη"

    def test_stem_greek_parity_with_baseline_reference(self):
        """Cached fast-path stem_greek must match baseline linear scan across all token classes."""
        from utils.text_normalize import GREEK_SUFFIXES, _stem_greek_cached

        def baseline_stem_greek(word: str) -> str:
            word = word.lower()
            word = strip_accents_and_normalize(word)
            word = word.replace("ς", "σ")
            if len(word) <= 3:
                return word
            for suffix in GREEK_SUFFIXES:
                if word.endswith(suffix):
                    stem = word[:-len(suffix)]
                    if len(stem) >= 3:
                        if "μμ" in stem:
                            norm = stem.replace("μμ", "μ")
                            if len(norm) >= 3:
                                stem = norm
                        return stem
            if "μμ" in word:
                norm = word.replace("μμ", "μ")
                if len(norm) >= 3:
                    return norm
            return word

        test_tokens = [
            "",
            "α",
            "γη",
            "της",
            "τον",
            "Ρος",
            "φως",
            "αμμ",
            "μμμ",
            "αμμα",
            "αμμων",
            "αμμτ",
            "προγραμμ",
            "Πέτρος",
            "πετροσ",
            "ΠΈΤΡΟΣ",
            "Πέτρου",
            "Καπετάνιος",
            "καπετανιοσ",
            "γράμμα",
            "γράμματος",
            "γραμμάτων",
            "πρόγραμμα",
            "προγράμματος",
            "τρέξιμο",
            "τρεξίματος",
            "τρεξιμάτων",
            "καφετζήδες",
            "κουρασμένους",
            "καλύτερους",
            "πόλεως",
            "κινήσεις",
            "Μαΐου",
            "πραΰνω",
            "αυτοκίνητο",
            "αυτοκινητο",
            "Peter",
            "peter",
            "Sub-Zero",
            "Café",
            "12345",
            "test_token_1",
        ]
        # Cover every suffix in GREEK_SUFFIXES at both boundary lengths (stem len 2 vs 3)
        for suffix in GREEK_SUFFIXES:
            test_tokens.append("αβ" + suffix)
            test_tokens.append("αβγ" + suffix)
            test_tokens.append("ΑΒΓ" + suffix.upper())
            test_tokens.append("αμμ" + suffix)

        _stem_greek_cached.cache_clear()
        for token in test_tokens:
            assert stem_greek(token) == baseline_stem_greek(token), f"Parity mismatch for {token!r}"

    def test_stem_greek_uses_bounded_cache_and_outperforms_linear_scan(self):
        """stem_greek should use a bounded LRU cache (maxsize=16384) and beat linear scan on repeats."""
        import time
        from utils.text_normalize import GREEK_SUFFIXES, _stem_greek_cached

        def linear_stem_greek(word: str) -> str:
            word = word.lower()
            word = strip_accents_and_normalize(word)
            word = word.replace("ς", "σ")
            if len(word) <= 3:
                return word
            for suffix in GREEK_SUFFIXES:
                if word.endswith(suffix):
                    stem = word[:-len(suffix)]
                    if len(stem) >= 3:
                        if "μμ" in stem:
                            norm = stem.replace("μμ", "μ")
                            if len(norm) >= 3:
                                stem = norm
                        return stem
            if "μμ" in word:
                norm = word.replace("μμ", "μ")
                if len(norm) >= 3:
                    return norm
            return word

        _stem_greek_cached.cache_clear()
        info_before = _stem_greek_cached.cache_info()
        assert info_before.maxsize == 16384
        assert info_before.hits == 0
        assert info_before.misses == 0

        vocab = [
            "πετροσ", "καπετανιοσ", "προγραμμα", "προγραμματοσ", "συστηματοσ",
            "κουρασμενουσ", "καλυτερουσ", "καφετζηδεσ", "πολεωσ", "κινησεισ",
            "αυτοκινητο", "τρεξιματοσ", "φυλακων", "ναυτων", "αλεπουδων",
        ]
        repeated_tokens = vocab * 400  # 6,000 calls over 15 unique tokens

        t0 = time.perf_counter()
        cached_results = [stem_greek(t) for t in repeated_tokens]
        cached_elapsed = time.perf_counter() - t0

        info_after = _stem_greek_cached.cache_info()
        assert info_after.misses == len(vocab)
        assert info_after.hits == len(repeated_tokens) - len(vocab)

        t0 = time.perf_counter()
        linear_results = [linear_stem_greek(t) for t in repeated_tokens]
        linear_elapsed = time.perf_counter() - t0

        assert cached_results == linear_results
        assert cached_elapsed * 5 < linear_elapsed, (
            f"Expected cached stem_greek ({cached_elapsed:.4f}s) to be >5x faster "
            f"than linear scan ({linear_elapsed:.4f}s)"
        )


# ==============================================================================
# SECTION 2: Non-Destructive Glossary Enforcement Tests
# ==============================================================================

class TestNonDestructiveGlossaryEnforcer:

    @pytest.fixture(autouse=True)
    def mock_global_config(self):
        with patch("utils.storage.load_global_config", return_value={
            "morphology_normalization": True,
            "morphology_stemming": True
        }):
            yield

    def test_oblique_accusative_clause_avoids_destructive_nominative_injection(self):
        """In an accusative clause ('τον Peter'), enforcer must NOT inject raw nominative 'Πέτρος'."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person", "gender": "masculine"}
            ]
        }
        src = ["I saw Peter yesterday."]
        trans = ["Συνάντησα τον Peter χθες."]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        # Must not inject 'τον Πέτρος'
        assert count == 0
        assert corrected[0] == "Συνάντησα τον Peter χθες."
        assert "τον Πέτρος" not in corrected[0]

    def test_oblique_genitive_clause_avoids_destructive_nominative_injection(self):
        """In a genitive clause ('του Peter' / 'της Hannah'), enforcer must NOT inject raw nominatives."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"},
                {"term": "Hannah", "translation": "Χάνα", "type": "person"}
            ]
        }
        src = [
            "This is Peter's car.",
            "Hannah's house is nearby."
        ]
        trans = [
            "Αυτό είναι το αυτοκίνητο του Peter.",
            "Το σπίτι της Hannah είναι κοντά."
        ]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        assert count == 0
        assert "του Πέτρος" not in corrected[0]
        assert "της Χάνα" not in corrected[1]

    def test_nominative_clause_safely_replaces_leak(self):
        """In a nominative clause ('Η Tohsaka'), enforcer safely replaces the leak."""
        glossary = {
            "terms": [
                {"term": "Tohsaka", "translation": "Τοχσάκα", "type": "person"}
            ]
        }
        src = ["Tohsaka is ready."]
        trans = ["Η Tohsaka είναι έτοιμη."]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        assert count == 1
        assert corrected[0] == "Η Τοχσάκα είναι έτοιμη."

    def test_indeclinable_proper_noun_safely_replaces_leak(self):
        """Indeclinable nouns (acronyms, loanwords in consonants) safely replace leaks."""
        glossary = {
            "terms": [
                {"term": "Winterfell", "translation": "Γουίντερφελ", "type": "location"}
            ]
        }
        src = ["Welcome to Winterfell."]
        trans = ["Καλώς ήρθατε στο Winterfell."]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        assert count == 1
        assert corrected[0] == "Καλώς ήρθατε στο Γουίντερφελ."

    def test_detect_glossary_violations_returns_structured_diagnostics(self):
        """detect_glossary_violations produces non-destructive structured diagnostics."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"}
            ]
        }
        src = ["I saw Peter."]
        trans = ["Συνάντησα τον Peter."]

        violations = detect_glossary_violations(src, trans, glossary, target_lang="Greek")
        assert len(violations) == 1
        assert violations[0]["index"] == 0
        assert violations[0]["term"] == "Peter"
        assert violations[0]["expected"] == "Πέτρος"

    def test_html_attributes_preserved_and_count_one_replaces_dialogue(self):
        """HTML tag attributes must stay intact and not consume count=1 before visible dialogue."""
        glossary = {
            "terms": [
                {"term": "Crimson", "translation": "Κόκκινο", "case_sensitive": False}
            ]
        }
        src = ["Crimson is the signal."]
        trans = ['<font color="crimson">Crimson</font>']

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        assert count == 1
        assert corrected[0] == '<font color="crimson">Κόκκινο</font>'

    def test_ass_override_commands_preserved_when_matching_glossary_term(self):
        """ASS override blocks like {\\pos(...)} must never be modified by glossary enforcement."""
        glossary = {
            "terms": [
                {"term": "Pos", "translation": "Ποζ", "case_sensitive": False}
            ]
        }
        src = [
            "Pos out of the way.",
            "Pos now!",
        ]
        trans = [
            r"{\pos(10,20)}Φύγε από τη μέση.",
            r"{\pos(10,20)}Pos τώρα!",
        ]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        assert count == 1
        assert corrected[0] == r"{\pos(10,20)}Φύγε από τη μέση."
        assert corrected[1] == r"{\pos(10,20)}Ποζ τώρα!"

    def test_ass_escapes_preserved_and_separate_greek_oblique_context(self):
        """ASS escapes (\\N, \\n, \\h) remain immutable and preserve word boundaries."""
        glossary = {
            "terms": [
                {"term": "N", "translation": "Ν", "case_sensitive": True},
                {"term": "Peter", "translation": "Πέτρος", "case_sensitive": True},
            ]
        }
        src = [
            "Agent N arrived.",
            "I saw Peter yesterday.",
        ]
        trans = [
            r"Πράκτορας\Nέφτασε N.",
            r"Συνάντησα τον\NPeter χθες.",
        ]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        assert count == 1
        assert corrected[0] == r"Πράκτορας\Nέφτασε Ν."
        assert corrected[1] == r"Συνάντησα τον\NPeter χθες."

    def test_greek_oblique_guard_detects_article_across_inline_html_and_ass_tags(self):
        """Oblique articles preceding <i> or {\\i1} tags still block destructive nominative injection."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"}
            ]
        }
        src = [
            "I saw Peter yesterday.",
            "I saw Peter yesterday.",
            "Peter is here.",
        ]
        trans = [
            "Συνάντησα τον <i>Peter</i> χθες.",
            r"Συνάντησα τον {\i1}Peter{\i0} χθες.",
            "Ο Peter είναι εδώ.",
        ]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        assert count == 1
        assert corrected[0] == "Συνάντησα τον <i>Peter</i> χθες."
        assert corrected[1] == r"Συνάντησα τον {\i1}Peter{\i0} χθες."
        assert corrected[2] == "Ο Πέτρος είναι εδώ."

    def test_repeated_plain_occurrences_replace_all_safe_leaks(self):
        """All safe leaked occurrences in a plain cue are replaced and counted."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"}
            ]
        }
        src = ["Peter said Peter is coming."]
        trans = ["Ο Peter είπε ότι ο Peter έρχεται."]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        assert count == 2
        assert corrected[0] == "Ο Πέτρος είπε ότι ο Πέτρος έρχεται."

    def test_multi_segment_html_and_ass_cues_replace_all_safe_leaks(self):
        """Multi-segment HTML and ASS cues replace every safe leak while preserving markup."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"},
                {"term": "Crimson", "translation": "Κόκκινο", "case_sensitive": False},
                {"term": "Pos", "translation": "Ποζ", "case_sensitive": False},
            ]
        }
        src = [
            "<i>Peter</i> said <b>Peter</b> arrived.",
            r"{\i1}Peter{\i0}\NPeter\nand\hPeter.",
            "Crimson and Crimson are ready.",
            "Pos! Pos now!",
        ]
        trans = [
            "Ο <i>Peter</i> είπε ότι ο <b>Peter</b> έφτασε.",
            r"Ο {\i1}Peter{\i0}\NΟ Peter\nκαι ο\hPeter.",
            '<font color="crimson">Το Crimson</font> και το <i>Crimson</i> είναι έτοιμα.',
            r"{\pos(10,20)}Pos!\NPos τώρα!",
        ]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        assert count == 9
        assert corrected[0] == "Ο <i>Πέτρος</i> είπε ότι ο <b>Πέτρος</b> έφτασε."
        assert corrected[1] == r"Ο {\i1}Πέτρος{\i0}\NΟ Πέτρος\nκαι ο\hΠέτρος."
        assert corrected[2] == '<font color="crimson">Το Κόκκινο</font> και το <i>Κόκκινο</i> είναι έτοιμα.'
        assert corrected[3] == r"{\pos(10,20)}Ποζ!\NΠοζ τώρα!"

    def test_mixed_nominative_and_greek_oblique_replaces_safe_and_is_flagged_by_qc(self):
        """Safe occurrences are replaced while oblique occurrences stay untouched and are flagged by QC."""
        from utils.qc_funnel import validate_line

        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"}
            ]
        }
        src = [
            "Peter saw Peter.",
            "I saw Peter, and Peter waved.",
            "<i>Peter</i> saw <b>Peter</b>.",
            r"Peter\NI saw Peter.",
        ]
        trans = [
            "Ο Peter είδε τον Peter.",
            "Είδα τον Peter, και ο Peter χαιρέτησε.",
            "Ο <i>Peter</i> είδε τον <b>Peter</b>.",
            r"Ο Peter\NΕίδα τον\NPeter.",
        ]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        assert count == 4
        assert corrected[0] == "Ο Πέτρος είδε τον Peter."
        assert corrected[1] == "Είδα τον Peter, και ο Πέτρος χαιρέτησε."
        assert corrected[2] == "Ο <i>Πέτρος</i> είδε τον <b>Peter</b>."
        assert corrected[3] == r"Ο Πέτρος\NΕίδα τον\NPeter."

        for s, c in zip(src, corrected):
            issues = validate_line(s, c, "el", glossary=glossary)
            assert any("'Peter'" in issue and "'Πέτρος'" in issue for issue in issues), (s, c, issues)

    def test_greek_allow_list_blocks_prepositions_vocatives_determiners_and_neuter_genitives(self):
        """Strict allow-list blocks bare prepositions, vocatives, oblique determiners, and neuter genitives."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"},
                {"term": "Blade", "translation": "Σπαθί", "type": "object"},
                {"term": "Crimson", "translation": "Κόκκινο", "type": "object"},
                {"term": "Asty", "translation": "Άστυ", "type": "location"},
                {"term": "Guild", "translation": "Συντεχνία", "type": "organization"},
            ]
        }
        blocked_cases = [
            ("For Peter.", "Αυτό είναι για Peter."),
            ("With Peter.", "Ήρθα με Peter."),
            ("From Peter.", "Ένα γράμμα από Peter."),
            ("Come, Peter!", "Έλα, Peter!"),
            ("Peter, wait!", "Peter, περίμενε!"),
            ("Mr. Peter arrived.", "Κύριε Peter, περάστε."),
            ("That Peter left.", "Είδα αυτόν Peter."),
            ("Of the Blade.", "Η δύναμη του Blade."),
            ("Of Crimson.", "Η απόχρωση του Crimson."),
            ("Of Asty.", "Τα τείχη του Asty."),
            ("Into the Guild.", "Μπες στο Guild."),
        ]
        src = [s for s, _ in blocked_cases]
        trans = [t for _, t in blocked_cases]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        assert count == 0
        assert corrected == trans

    def test_greek_allow_list_permits_whole_cue_indeclinable_and_matching_definite_article(self):
        """Strict allow-list allows whole-cue matches, indeclinable foreign names, and matching articles."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"},
                {"term": "Blade", "translation": "Σπαθί", "type": "object"},
                {"term": "Frieren", "translation": "Φρίρεν", "type": "character"},
                {"term": "Zenitsu", "translation": "Ζένιτσου", "type": "character"},
                {"term": "Mei", "translation": "Μέι", "type": "character"},
            ]
        }
        src = [
            "Peter!",
            "<i>Blade</i>",
            "The Blade shone.",
            "On the Blade.",
            "For Frieren.",
            "With Zenitsu.",
            "From Mei.",
        ]
        trans = [
            "Peter!",
            "<i>Blade</i>",
            "Το Blade έλαμψε.",
            "Πάνω στο Blade.",
            "Αυτό είναι για τη Frieren.",
            "Ήρθα με τον Zenitsu.",
            "Ένα δώρο από τη Mei.",
        ]
        expected = [
            "Πέτρος!",
            "<i>Σπαθί</i>",
            "Το Σπαθί έλαμψε.",
            "Πάνω στο Σπαθί.",
            "Αυτό είναι για τη Φρίρεν.",
            "Ήρθα με τον Ζένιτσου.",
            "Ένα δώρο από τη Μέι.",
        ]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        assert count == len(expected)
        assert corrected == expected

    def test_enforcer_and_violations_filter_everyday_words_and_align_case_sensitive_default(self):
        """Everyday words without case_sensitive=True are filtered via glossary_judgment, while
        non-everyday terms default to case_sensitive=False across both enforcer and violations."""
        glossary = {
            "terms": [
                {"term": "Will", "translation": "Γουίλ"},   # everyday word, case_sensitive omitted (False)
                {"term": "Light", "translation": "Λάιτ"},    # everyday word, case_sensitive omitted (False)
                {"term": "Guild", "translation": "Συντεχνία"},  # non-everyday, case_sensitive omitted (False)
            ]
        }
        src = [
            "Will you help me?",
            "Light the fire.",
            "The guild opened today.",
        ]
        trans = [
            "Will με βοηθήσεις;",
            "Light τη φωτιά.",
            "Η guild άνοιξε σήμερα.",
        ]

        violations = detect_glossary_violations(src, trans, glossary, target_lang="Greek")
        assert [(v["term"], v["index"]) for v in violations] == [("Guild", 2)]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
        assert count == 1
        assert corrected[0] == "Will με βοηθήσεις;"
        assert corrected[1] == "Light τη φωτιά."
        assert corrected[2] == "Η Συντεχνία άνοιξε σήμερα."


# ==============================================================================
# SECTION 3: QC Funnel Zero-Token Morphology-Aware Validation Tests
# ==============================================================================

class TestQCFunnelMorphologyAwareValidation:

    def test_inflected_greek_glossary_terms_produce_zero_tickets(self):
        """Valid inflected Greek terms across cases (Accusative, Genitive) produce 0 tickets."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"},
                {"term": "program", "translation": "πρόγραμμα", "type": "object"},
                {"term": "city", "translation": "πόλη", "type": "location"}
            ]
        }
        lines = [
            {"original": "I saw Peter.", "translated": "Συνάντησα τον Πέτρο.", "translations": {"el": "Συνάντησα τον Πέτρο."}},
            {"original": "The program's execution was fast.", "translated": "Η εκτέλεση του προγράμματος ήταν γρήγορη.", "translations": {"el": "Η εκτέλεση του προγράμματος ήταν γρήγορη."}},
            {"original": "The city's council agreed.", "translated": "Το συμβούλιο της πόλεως συμφώνησε.", "translations": {"el": "Το συμβούλιο της πόλεως συμφώνησε."}},
        ]
        tickets = validate_lines(lines, target_lang_code="el", glossary=glossary)
        assert tickets == []

    def test_missing_and_synonym_glossary_terms_emit_repair_tickets(self):
        """Missing terms (leaks or non-glossary synonyms) emit structured QC tickets."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"},
                {"term": "Elder", "translation": "Πρεσβύτερος", "type": "title"}
            ]
        }
        lines = [
            # Line 0: Leaked English term
            {"original": "I met Peter yesterday.", "translated": "Συνάντησα τον Peter χθες.", "translations": {"el": "Συνάντησα τον Peter χθες."}},
            # Line 1: Translated into synonym (Γέροντας) instead of glossary (Πρεσβύτερος)
            {"original": "The Elder spoke first.", "translated": "Ο Γέροντας μίλησε πρώτος.", "translations": {"el": "Ο Γέροντας μίλησε πρώτος."}},
        ]
        tickets = validate_lines(lines, target_lang_code="el", glossary=glossary)
        assert len(tickets) == 2
        assert tickets[0]["index"] == 0
        assert "missing glossary term 'Peter' -> render as 'Πέτρος'" in tickets[0]["issues"][0]
        assert "Greek syntax" in tickets[0]["issues"][0]

        assert tickets[1]["index"] == 1
        assert "missing glossary term 'Elder' -> render as 'Πρεσβύτερος'" in tickets[1]["issues"][0]

    def test_repair_prompt_incorporates_glossary_issues_cleanly(self):
        """build_repair_prompt includes the exact missing glossary issue instructions."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"}
            ]
        }
        lines = [
            {"original": "I saw Peter.", "translated": "Συνάντησα τον Peter.", "translations": {"el": "Συνάντησα τον Peter."}}
        ]
        tickets = validate_lines(lines, target_lang_code="el", glossary=glossary)
        prompt = build_repair_prompt(lines, tickets, "el", "Greek")

        assert "EN: I saw Peter." in prompt
        assert "CURRENT: Συνάντησα τον Peter." in prompt
        assert "missing glossary term 'Peter' -> render as 'Πέτρος'" in prompt
        assert "inflect case/article naturally for Greek syntax" in prompt


# ==============================================================================
# SECTION 4: GlossaryTermIndex Equivalence & Edge-Case Tests
# ==============================================================================

class TestGlossaryTermIndex:

    def test_multiword_overlapping_and_duplicate_terms_preserve_glossary_order(self):
        """Overlapping multi-word n-grams and duplicate source terms match once each in glossary order."""
        entries = [
            ("Demon", "Δαίμονας"),
            ("Demon Slayer", "Κυνηγός Δαιμόνων"),
            ("Slayer Corps", "Σώμα Κυνηγών"),
            ("Demon", "Δαίμονας Β"),
            ("Demon Slayer Corps", "Σώμα Κυνηγών Δαιμόνων"),
        ]
        index = GlossaryTermIndex(entries, source_lang="English", target_lang="Greek")

        line = "The Demon Slayer Corps fought a Demon twice."
        assert index.match_source(line) == [0, 1, 2, 3, 4]

        # Greek inflected multi-word target matching
        prepared = index.prepare_target("Το Σώματος Κυνηγών Δαιμόνων νίκησε τον δαίμονα.")
        assert index.target_contains(prepared, 0) is True
        assert index.target_contains(prepared, 4) is True
        assert index.target_contains(prepared, 2) is True
        assert index.target_contains(prepared, 3) is False

    def test_punctuation_only_terms_never_match_when_normalized(self):
        """Punctuation-only source/target terms tokenize to [] and must never match with normalization=True."""
        entries = [
            ("---", "Πέτρος"),
            ("Peter", "!!!"),
            ("...", "..."),
        ]
        index = GlossaryTermIndex(entries, source_lang="English", target_lang="Greek", normalization=True, stemming=True)

        assert index.match_source("Hello --- Peter ...") == [1]
        prepared = index.prepare_target("Πέτρος !!! ...")
        assert index.target_contains(prepared, 1) is False
        assert index.target_contains(prepared, 2) is False

    def test_normalization_false_path_matches_contains_term(self):
        """normalization=False preserves case-insensitive substring matching for index, enforcer, and violations."""
        entries = [
            ("Sub-Zero", "Σαμπ-Ζίρο"),
            ("---", "παύλα"),
        ]
        index = GlossaryTermIndex(entries, source_lang="English", target_lang="Greek", normalization=False, stemming=True)

        assert index.match_source("Watch out for sub-zero!") == [0]
        assert index.match_source("Break --- here") == [1]

        prepared_hit = index.prepare_target("Πρόσεχε τον σαμπ-ζίρο!")
        prepared_miss = index.prepare_target("Πρόσεχε τον Σαμπ Ζίρο!")
        assert index.target_contains(prepared_hit, 0) is True
        assert index.target_contains(prepared_miss, 0) is False

        glossary = {
            "terms": [
                {"term": "Winterfell", "translation": "Γουίντερφελ", "case_sensitive": False},
            ]
        }
        with patch("utils.storage.load_global_config", return_value={
            "morphology_normalization": False,
            "morphology_stemming": True,
        }):
            corrected, count = enforce_glossary(
                ["Καλώς ήρθατε στο winterfell."],
                glossary,
                ["Welcome to winterfell."],
                target_lang="Greek",
            )
            assert count == 1
            assert corrected == ["Καλώς ήρθατε στο Γουίντερφελ."]

            violations = detect_glossary_violations(
                ["Welcome to winterfell."],
                ["Καλώς ήρθατε στο winterfell."],
                glossary,
                target_lang="Greek",
            )
            assert len(violations) == 1
            assert violations[0]["term"] == "Winterfell"

    def test_multi_term_line_edit_invalidates_target_cache(self):
        """When an earlier term edits lines[i], later terms on the same line see the updated text."""
        glossary = {
            "terms": [
                {"term": "Alpha", "translation": "Άλφα Βήτα"},
                # Second term expects 'Βήτα', which only appears AFTER first term's replacement
                {"term": "Beta", "translation": "Βήτα"},
                # Third term still needs replacement on the same already-edited line
                {"term": "Gamma", "translation": "Γάμμα"},
            ]
        }
        src = ["Alpha and Beta met Gamma."]
        trans = ["Η Alpha και η Beta συνάντησαν την Gamma."]

        with patch("utils.storage.load_global_config", return_value={
            "morphology_normalization": True,
            "morphology_stemming": True,
        }):
            corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")

        # Alpha -> Άλφα Βήτα (count=1), Beta is now satisfied by the refreshed target cache
        # (no replacement), and oblique 'την Gamma' stays protected.
        assert "Άλφα Βήτα" in corrected[0]
        assert "η Beta" in corrected[0]
        assert count == 1

        # Now test two sequential safe replacements on the same line
        src2 = ["Alpha met Winterfell."]
        trans2 = ["Η Alpha πήγε στο Winterfell."]
        glossary2 = {
            "terms": [
                {"term": "Alpha", "translation": "Άλφα"},
                {"term": "Winterfell", "translation": "Γουίντερφελ"},
            ]
        }
        with patch("utils.storage.load_global_config", return_value={
            "morphology_normalization": True,
            "morphology_stemming": True,
        }):
            corrected2, count2 = enforce_glossary(trans2, glossary2, src2, target_lang="Greek")
        assert count2 == 2
        assert corrected2[0] == "Η Άλφα πήγε στο Γουίντερφελ."

    def test_detect_glossary_violations_preserves_term_then_line_order(self):
        """Violations are returned in exact (glossary_term_index, line_index) order."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος"},
                {"term": "Elder", "translation": "Πρεσβύτερος"},
            ]
        }
        src = [
            "The Elder met Peter.",
            "Only Elder arrived.",
            "Peter left early.",
        ]
        trans = [
            "Ο Γέροντας συνάντησε τον Peter.",
            "Μόνο ο Γέροντας έφτασε.",
            "Ο Peter έφυγε νωρίς.",
        ]
        with patch("utils.storage.load_global_config", return_value={
            "morphology_normalization": True,
            "morphology_stemming": True,
        }):
            violations = detect_glossary_violations(src, trans, glossary, target_lang="Greek")

        assert [(v["term"], v["index"]) for v in violations] == [
            ("Peter", 0),
            ("Peter", 2),
            ("Elder", 0),
            ("Elder", 1),
        ]

    @pytest.mark.parametrize("normalization", [True, False])
    @pytest.mark.parametrize("stemming", [True, False])
    def test_exact_equivalence_with_contains_term(self, normalization, stemming):
        """GlossaryTermIndex matches contains_term identically across all (line, term) pairs."""
        entries = [
            ("Peter", "Πέτρος"),
            ("Shadow Blade", "Σκιώδης Λεπίδα"),
            ("Blade", "Λεπίδα"),
            ("program", "πρόγραμμα"),
            ("city", "πόλη"),
            ("Peter", "Πέτρος"),  # duplicate
            ("---", "παύλα"),     # punctuation-only
            ("Winterfell", "Γουίντερφελ"),
        ]
        src_lines = [
            "I saw Peter with the Shadow Blade in the city.",
            "The program ran in Winterfell --- fast.",
            "Nothing matches here at all.",
            "",
        ]
        tgt_lines = [
            "Είδα τον Πέτρο με τη σκιώδη λεπίδα στην πόλεως.",
            "Το προγράμματος έτρεξε στο Γουίντερφελ παύλα.",
            "Τίποτα δεν ταιριάζει εδώ.",
            "",
        ]

        index = GlossaryTermIndex(
            entries,
            source_lang="English",
            target_lang="Greek",
            normalization=normalization,
            stemming=stemming,
        )

        for src_line, tgt_line in zip(src_lines, tgt_lines):
            expected_src_matches = [
                idx
                for idx, (s_term, _) in enumerate(entries)
                if contains_term(src_line, s_term, lang="English", normalization=normalization, stemming=False)
            ]
            assert index.match_source(src_line) == expected_src_matches

            prepared = index.prepare_target(tgt_line)
            for idx, (_, t_term) in enumerate(entries):
                expected_tgt = contains_term(
                    tgt_line,
                    t_term,
                    lang="Greek",
                    normalization=normalization,
                    stemming=stemming,
                )
                assert index.target_contains(prepared, idx) is expected_tgt

    def test_validate_lines_multi_term_ticket_order_and_truncation(self):
        """validate_lines emits missing glossary tickets in glossary order and honors max_tickets."""
        glossary = {
            "terms": [
                {"term": "Shadow Blade", "translation": "Σκιώδης Λεπίδα"},
                {"term": "Peter", "translation": "Πέτρος"},
                {"term": "Blade", "translation": "Λεπίδα"},
            ]
        }
        lines = [
            {
                "original": "Peter drew the Shadow Blade.",
                "translated": "Κάποιος τράβηξε το όπλο.",
                "translations": {"el": "Κάποιος τράβηξε το όπλο."},
            },
            {
                "original": "Peter spoke.",
                "translated": "Κάποιος μίλησε.",
                "translations": {"el": "Κάποιος μίλησε."},
            },
        ]

        tickets = validate_lines(lines, target_lang_code="el", max_tickets=40, glossary=glossary)
        assert len(tickets) == 2
        assert tickets[0]["index"] == 0
        assert len(tickets[0]["issues"]) == 3
        assert "'Shadow Blade'" in tickets[0]["issues"][0]
        assert "'Peter'" in tickets[0]["issues"][1]
        assert "'Blade'" in tickets[0]["issues"][2]

        truncated = validate_lines(lines, target_lang_code="el", max_tickets=1, glossary=glossary)
        assert len(truncated) == 1
        assert truncated[0]["index"] == 0

    def test_case_sensitive_source_matching_normalized_and_unnormalized(self):
        """GlossaryTermIndex respects case_sensitive for both normalization=True and normalization=False."""
        entries = [
            ("Will", "Γουίλ"),
            ("Guild", "Συντεχνία"),
            ("Holy Grail", "Άγιο Δισκοπότηρο"),
        ]
        cs_flags = [True, False, True]

        norm_idx = GlossaryTermIndex(
            entries,
            source_lang="English",
            target_lang="Greek",
            normalization=True,
            stemming=True,
            case_sensitive=cs_flags,
        )
        assert norm_idx.match_source("I will help you.") == []
        assert norm_idx.match_source("Ask Will now.") == [0]
        assert norm_idx.match_source("I will tell Will.") == [0]
        assert norm_idx.match_source("WILL!") == [0]
        assert norm_idx.match_source("Join the guild.") == [1]
        assert norm_idx.match_source("Find the holy grail.") == []
        assert norm_idx.match_source("Find the Holy Grail.") == [2]

        raw_idx = GlossaryTermIndex(
            entries,
            source_lang="English",
            target_lang="Greek",
            normalization=False,
            stemming=True,
            case_sensitive=cs_flags,
        )
        assert raw_idx.match_source("I will help you.") == []
        assert raw_idx.match_source("Ask <i>Will</i> now.") == [0]
        assert raw_idx.match_source("Join the guild.") == [1]
        assert raw_idx.match_source("Find the holy grail.") == []
        assert raw_idx.match_source("Find the Holy Grail.") == [2]

    def test_case_sensitive_uppercase_acronyms_and_mixed_case_full_token_matching(self):
        """GlossaryTermIndex compares full tokens so sentence-initial words do not match uppercase acronyms."""
        entries = [
            ("IT", "Πληροφορική"),
            ("US", "ΗΠΑ"),
            ("AI", "Τεχνητή Νοημοσύνη"),
        ]
        idx = GlossaryTermIndex(
            entries,
            source_lang="English",
            target_lang="Greek",
            normalization=True,
            stemming=True,
            case_sensitive=[True, True, True],
        )
        assert idx.match_source("It is raining outside.") == []
        assert idx.match_source("It's raining outside.") == []
        assert idx.match_source("Us? We didn't do it!") == []
        assert idx.match_source("Ai is the best idol.") == []

        assert idx.match_source("Call IT now.") == [0]
        assert idx.match_source("IT's servers are down.") == [0]
        assert idx.match_source("He left the US.") == [1]
        assert idx.match_source("The AI answered.") == [2]

        mixed_idx = GlossaryTermIndex(
            [("iPhone", "Άιφον"), ("Will", "Γουίλ")],
            source_lang="English",
            target_lang="Greek",
            normalization=True,
            stemming=True,
            case_sensitive=[True, True],
        )
        assert mixed_idx.match_source("Iphone is misspelled.") == []
        assert mixed_idx.match_source("Check your iPhone.") == [0]
        assert mixed_idx.match_source("CHECK YOUR IPHONE!") == [0]
        assert mixed_idx.match_source("WILL!") == [1]
        assert mixed_idx.match_source("I will help you.") == []

    @pytest.mark.parametrize("normalization", [True, False])
    def test_enforcer_and_violations_respect_case_sensitive_and_sense(self, normalization):
        """enforce_glossary and detect_glossary_violations honor case_sensitive and skip sense-scoped terms."""
        glossary = {
            "terms": [
                {"term": "Will", "translation": "Γουίλ", "case_sensitive": True},
                {"term": "Load", "translation": "Φόρτωση", "sense": "the menu command"},
                {"term": "Guild", "translation": "Συντεχνία", "case_sensitive": False},
            ]
        }
        src = [
            "I will help you.",
            "Ask Will now.",
            "I will tell Will.",
            "That is a heavy load.",
            "Load the file.",
            "Join the guild.",
        ]
        trans = [
            "Θα σε βοηθήσω.",
            "Ο Will είναι εδώ.",
            "Ο Will θα βοηθήσει.",
            "Αυτό είναι βαρύ φορτίο.",
            "Load το αρχείο.",
            "Η guild άνοιξε.",
        ]

        with patch("utils.storage.load_global_config", return_value={
            "morphology_normalization": normalization,
            "morphology_stemming": True,
        }):
            violations = detect_glossary_violations(src, trans, glossary, target_lang="Greek")
            assert [(v["term"], v["index"]) for v in violations] == [
                ("Will", 1),
                ("Will", 2),
                ("Guild", 5),
            ]

            corrected, count = enforce_glossary(trans, glossary, src, target_lang="Greek")
            assert count == 3
            assert corrected[0] == "Θα σε βοηθήσω."
            assert corrected[1] == "Ο Γουίλ είναι εδώ."
            assert corrected[2] == "Ο Γουίλ θα βοηθήσει."
            assert corrected[3] == "Αυτό είναι βαρύ φορτίο."
            assert corrected[4] == "Load το αρχείο."
            assert corrected[5] == "Η Συντεχνία άνοιξε."


# ==============================================================================
# SECTION 5: Greek Language Code & Alias Normalization Regression Tests
# ==============================================================================

GREEK_LANG_VARIANTS = ["Greek", "el", "ell", "gre", "el-GR", "Ελληνικά"]
NON_GREEK_AND_EMPTY_LANGS = ["en", "fr", "", None]


class TestGreekLanguageNormalization:

    @pytest.fixture(autouse=True)
    def mock_global_config(self):
        with patch("utils.storage.load_global_config", return_value={
            "morphology_normalization": True,
            "morphology_stemming": True,
        }):
            yield

    @pytest.mark.parametrize("lang", GREEK_LANG_VARIANTS)
    def test_contains_term_normalizes_greek_variants(self, lang):
        """contains_term enables Greek stemming for all Greek names and ISO codes."""
        assert contains_term("Είδα τον Πέτρο χθες.", "Πέτρος", lang=lang) is True
        assert contains_term("Η εκτέλεση του προγράμματος.", "πρόγραμμα", lang=lang) is True

    @pytest.mark.parametrize("lang", NON_GREEK_AND_EMPTY_LANGS)
    def test_contains_term_non_greek_and_empty_inputs(self, lang):
        """Non-Greek codes and empty/None inputs do not apply Greek stemming or raise."""
        assert contains_term("Είδα τον Πέτρο χθες.", "Πέτρος", lang=lang) is False
        assert contains_term("I saw Peter yesterday.", "Peter", lang=lang) is True

    @pytest.mark.parametrize("lang", GREEK_LANG_VARIANTS)
    def test_glossary_term_index_target_stemming_normalizes_greek_variants(self, lang):
        """GlossaryTermIndex enables Greek target stemming for all Greek names and ISO codes."""
        index = GlossaryTermIndex(
            [("Peter", "Πέτρος"), ("program", "πρόγραμμα")],
            source_lang="English",
            target_lang=lang,
        )
        assert index._use_target_stemming is True
        prepared = index.prepare_target("Είδα τον Πέτρο με του προγράμματος.")
        assert index.target_contains(prepared, 0) is True
        assert index.target_contains(prepared, 1) is True

    @pytest.mark.parametrize("lang", GREEK_LANG_VARIANTS)
    def test_glossary_term_index_source_final_sigma_folding_normalizes_greek_variants(self, lang):
        """GlossaryTermIndex enables Greek source final-sigma folding for all Greek names and ISO codes."""
        index_ci = GlossaryTermIndex(
            [("Πέτρος", "Peter")],
            source_lang=lang,
            target_lang="English",
            case_sensitive=[False],
        )
        assert index_ci._is_greek_source is True
        assert index_ci.match_source("Ο Πέτρος ήρθε.") == [0]
        assert index_ci.match_source("Ο ΠΕΤΡΟΣ ήρθε.") == [0]

        index_cs = GlossaryTermIndex(
            [("Πέτρος", "Peter")],
            source_lang=lang,
            target_lang="English",
            case_sensitive=[True],
        )
        assert index_cs._is_greek_source is True
        assert index_cs.match_source("Ο Πέτρος ήρθε.") == [0]
        assert index_cs.match_source("Ο ΠΕΤΡΟΣ ήρθε.") == [0]
        assert index_cs.match_source("Ο πέτρος ήρθε.") == []

    @pytest.mark.parametrize("lang", NON_GREEK_AND_EMPTY_LANGS)
    def test_glossary_term_index_non_greek_and_empty_inputs(self, lang):
        """Non-Greek codes and empty/None inputs disable Greek stemming/folding safely."""
        index = GlossaryTermIndex(
            [("Peter", "Πέτρος")],
            source_lang=lang,
            target_lang=lang,
        )
        assert index._use_target_stemming is False
        assert index._is_greek_source is False
        assert index.match_source("I saw Peter yesterday.") == [0]
        prepared_inflected = index.prepare_target("Είδα τον Πέτρο χθες.")
        prepared_exact = index.prepare_target("Ο Πέτρος ήρθε.")
        assert index.target_contains(prepared_inflected, 0) is False
        assert index.target_contains(prepared_exact, 0) is True

    @pytest.mark.parametrize("lang", GREEK_LANG_VARIANTS)
    def test_enforce_glossary_oblique_guard_normalizes_greek_variants(self, lang):
        """enforce_glossary applies the Greek oblique-case guard for all Greek names and ISO codes."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"},
            ]
        }
        src = ["I saw Peter yesterday."]
        trans = ["Είδα τον Peter χθες."]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang=lang)
        assert count == 0
        assert corrected == ["Είδα τον Peter χθες."]

    @pytest.mark.parametrize("lang", NON_GREEK_AND_EMPTY_LANGS)
    def test_enforce_glossary_non_greek_and_empty_inputs(self, lang):
        """Non-Greek codes and empty/None inputs skip Greek oblique guard without raising."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"},
            ]
        }
        src = ["I saw Peter yesterday."]
        trans = ["Είδα τον Peter χθες."]

        corrected, count = enforce_glossary(trans, glossary, src, target_lang=lang)
        assert count == 1
        assert corrected == ["Είδα τον Πέτρος χθες."]

    @pytest.mark.parametrize("lang", GREEK_LANG_VARIANTS)
    def test_detect_glossary_violations_normalizes_greek_variants(self, lang):
        """detect_glossary_violations recognizes inflected Greek forms for all Greek names and ISO codes."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"},
            ]
        }
        src = ["I saw Peter yesterday."]
        inflected_trans = ["Είδα τον Πέτρο χθες."]
        leaked_trans = ["Είδα τον Peter χθες."]

        assert detect_glossary_violations(src, inflected_trans, glossary, target_lang=lang) == []
        violations = detect_glossary_violations(src, leaked_trans, glossary, target_lang=lang)
        assert len(violations) == 1
        assert violations[0]["term"] == "Peter"

    @pytest.mark.parametrize("lang", NON_GREEK_AND_EMPTY_LANGS)
    def test_detect_glossary_violations_non_greek_and_empty_inputs(self, lang):
        """Non-Greek codes and empty/None inputs do not stem Greek inflections and do not raise."""
        glossary = {
            "terms": [
                {"term": "Peter", "translation": "Πέτρος", "type": "person"},
            ]
        }
        src = ["I saw Peter yesterday."]
        inflected_trans = ["Είδα τον Πέτρο χθες."]

        violations = detect_glossary_violations(src, inflected_trans, glossary, target_lang=lang)
        assert len(violations) == 1
        assert violations[0]["term"] == "Peter"



