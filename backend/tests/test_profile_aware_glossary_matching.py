"""Regression tests for profile-aware non-space-delimited and Korean prefix glossary matching.

Covers:
- backend/utils/text_normalize.py (contains_term, PreparedTarget, GlossaryTermIndex)
- backend/utils/qc_funnel.py (validate_line, run_repair_pass)
- backend/utils/review_pipeline.py (apply_review_results)
- backend/utils/glossary_enforcer.py (detect_glossary_violations, enforce_glossary)
- backend/utils/glossary_judgment.py (missing_terms)
- backend/utils/consistency.py (build_report)
"""

from unittest.mock import AsyncMock, patch

import pytest

from utils import consistency
from utils.glossary_enforcer import detect_glossary_violations, enforce_glossary
from utils.glossary_judgment import COMMON_WORDS, Matcher, missing_terms
from utils.qc_funnel import run_repair_pass, validate_line
from utils.review_pipeline import ReviewResult, apply_review_results
from utils.text_normalize import GlossaryTermIndex, contains_term


def _assert_matcher_parity(
    haystack: str,
    term: str,
    lang: str,
    expected: bool,
    *,
    normalization: bool = True,
    stemming: bool = True,
) -> None:
    """Assert that contains_term and GlossaryTermIndex.target_contains agree."""
    assert contains_term(
        haystack,
        term,
        lang=lang,
        normalization=normalization,
        stemming=stemming,
    ) is expected

    index = GlossaryTermIndex(
        [("SourceTerm", term)],
        source_lang="English",
        target_lang=lang,
        normalization=normalization,
        stemming=stemming,
    )
    prepared = index.prepare_target(haystack)
    assert index.target_contains(prepared, 0) is expected


# ==============================================================================
# 1. text_normalize: contains_term & GlossaryTermIndex.target_contains
# ==============================================================================


class TestNonSpaceDelimitedMatching:
    @pytest.mark.parametrize(
        "lang,haystack,term",
        [
            ("ja", "炭治郎は鬼殺隊に入隊した。", "炭治郎"),
            ("Japanese", "炭治郎は鬼殺隊に入隊した。", "鬼殺隊"),
            ("ja-JP", "<i>ネズコ</i>を守れ！", "ネズコ"),
            ("zh", "炭治郎加入了鬼杀队。", "鬼杀队"),
            ("zh-Hans", "炭治郎加入了鬼杀队。", "炭治郎"),
            ("Chinese (Simplified)", "这是{\\an8}鬼杀队\\N的命令。", "鬼杀队"),
            ("zh-Hant", "炭治郎加入了鬼殺隊。", "鬼殺隊"),
            ("th", "ทันจิโร่เข้าร่วมหน่วยพิฆาตอสูร", "ทันจิโร่"),
            ("Thai", "ทันจิโร่เข้าร่วมหน่วยพิฆาตอสูร", "หน่วยพิฆาตอสูร"),
            ("km", "តាន់ជីរ៉ូបានចូលរួមក្រុម", "តាន់ជីរ៉ូ"),
            ("lo", "ທັນຈິໂຣເຂົ້າຮ່ວມກຸ່ມ", "ທັນຈິໂຣ"),
            ("my", "တန်ဂျီရိုသည်အဖွဲ့ဝင်ဖြစ်သည်", "တန်ဂျီရို"),
        ],
    )
    def test_valid_non_space_delimited_terms_match(self, lang, haystack, term):
        _assert_matcher_parity(haystack, term, lang, True)

    @pytest.mark.parametrize(
        "lang,haystack,term",
        [
            ("ja", "彼は山へ行った。", "炭治郎"),
            ("zh-Hans", "他去了山上。", "鬼杀队"),
            ("zh-Hant", "他去了山上。", "鬼殺隊"),
            ("th", "เขาเดินไปที่ภูเขา", "ทันจิโร่"),
            ("km", "គាត់បានទៅភ្នំ", "តាន់ជីរ៉ូ"),
            ("lo", "ລາວໄປພູເຂົາ", "ທັນຈິໂຣ"),
            ("my", "သူတောင်ပေါ်သို့သွားသည်", "တန်ဂျီရို"),
        ],
    )
    def test_absent_non_space_delimited_terms_do_not_match(self, lang, haystack, term):
        _assert_matcher_parity(haystack, term, lang, False)

    def test_markup_and_whitespace_normalization_in_unspaced_text(self):
        _assert_matcher_parity("{\\an8}鬼舞辻   無惨が来た！", "鬼舞辻 無惨", "ja", True)
        _assert_matcher_parity("<i>炭治郎</i>\\Nが走った。", "炭治郎", "ja", True)

    @pytest.mark.parametrize(
        "lang,haystack,term,expected",
        [
            # Purely ASCII/Latin terms match on ASCII word boundaries even next to CJK/Thai chars
            ("ja", "これはVIPルームです。", "VIP", True),
            ("ja", "VIPが到着した。", "VIP", True),
            ("ja", "これはvip", "VIP", True),
            ("zh-Hans", "欢迎来到Dr. Stone的世界。", "Dr. Stone", True),
            ("ja", "Caféが最高だ。", "Cafe", True),
            ("th", "นี่คือห้องVIPของฉัน", "VIP", True),
            # Must NOT match inside longer Latin words
            ("ja", "これはVIPERです。", "VIP", False),
            ("ja", "彼はSUPERMANだ。", "Man", False),
            ("ja", "MAINが世界を変える。", "AI", False),
            ("zh-Hans", "这是VIPER系统。", "VIP", False),
            ("th", "นี่คือระบบVIPERของฉัน", "VIP", False),
            # Second occurrence on valid boundary still matches after an invalid substring
            ("ja", "PAINとAIの物語。", "AI", True),
            # Mixed Latin + non-ASCII uses normalized substring containment
            ("ja", "Dr.ストーンが始まる。", "Dr.ストーン", True),
        ],
    )
    def test_ascii_word_boundaries_for_latin_terms_in_unspaced_targets(
        self, lang, haystack, term, expected
    ):
        _assert_matcher_parity(haystack, term, lang, expected)


class TestKoreanPrefixMatching:
    @pytest.mark.parametrize(
        "lang,haystack,term,expected",
        [
            # Exact token match
            ("ko", "탄지로 왔어.", "탄지로", True),
            ("Korean", "귀살대 대원이다.", "귀살대", True),
            # Attached Korean particles (single-token term)
            ("ko", "탄지로가 왔어.", "탄지로", True),
            ("ko", "탄지로는 강하다.", "탄지로", True),
            ("ko-KR", "탄지로에게 말했다.", "탄지로", True),
            ("ko", "귀살대의 대원이다.", "귀살대", True),
            ("ko", "<i>탄지로와</i> 네즈코는 함께 갔다.", "탄지로", True),
            # Multi-token Korean term with particle attached to final token
            ("ko", "카마도 탄지로가 왔다.", "카마도 탄지로", True),
            ("ko", "카마도 탄지로를 찾았다.", "카마도 탄지로", True),
            ("ko", "카마도 네즈코가 왔다.", "카마도 탄지로", False),
            # Latin term with attached Korean particle vs longer Latin word
            ("ko", "VIP가 도착했다.", "VIP", True),
            ("ko", "VIPER가 도착했다.", "VIP", False),
            # NFC syllable safety: 탄지록 shares NFD Jamo prefix with 탄지로 but is a different syllable
            ("ko", "탄지록이 왔다.", "탄지로", False),
            # Absent term
            ("ko", "네즈코가 왔다.", "탄지로", False),
        ],
    )
    def test_korean_exact_and_hangul_prefix_matching(self, lang, haystack, term, expected):
        _assert_matcher_parity(haystack, term, lang, expected)


class TestSpaceDelimitedBehaviorPreserved:
    def test_greek_inflection_stemming_preserved(self):
        _assert_matcher_parity("Είδα τον Πέτρο χθες.", "Πέτρος", "el", True)
        _assert_matcher_parity("Είδα τον Πέτρο χθες.", "Πέτρος", "Greek", True)
        _assert_matcher_parity("Είδα τον Γιάννη χθες.", "Πέτρος", "el", False)
        _assert_matcher_parity("Είδα τον Πέτρο χθες.", "Πέτρος", "el", False, stemming=False)

    def test_english_and_other_space_delimited_remain_exact_tokens(self):
        _assert_matcher_parity("The current is strong.", "Ren", "en", False)
        _assert_matcher_parity("Ren arrived early.", "Ren", "en", True)
        _assert_matcher_parity("Le courant est fort.", "Ren", "fr", False)

    def test_normalization_false_preserves_raw_substring(self):
        _assert_matcher_parity("<i>VIPER</i>", "vip", "ja", True, normalization=False)
        _assert_matcher_parity("<i>탄지로가</i>", "탄지로", "ko", True, normalization=False)


# ==============================================================================
# 2. qc_funnel: validate_line & run_repair_pass
# ==============================================================================


class TestQCFunnelProfileAwareGlossary:
    @pytest.mark.parametrize(
        "lang,source,valid_trans,missing_trans,term,translation",
        [
            ("ja", "Tanjiro joined the Demon Slayer Corps.", "炭治郎は鬼殺隊に入隊した。", "彼は隊に入隊した。", "Tanjiro", "炭治郎"),
            ("zh-Hans", "Tanjiro joined the corps.", "炭治郎加入了队伍。", "他加入了队伍。", "Tanjiro", "炭治郎"),
            ("zh-Hant", "Tanjiro joined the corps.", "炭治郎加入了隊伍。", "他加入了隊伍。", "Tanjiro", "炭治郎"),
            ("th", "Tanjiro is ready.", "ทันจิโร่พร้อมแล้ว", "เขาพร้อมแล้ว", "Tanjiro", "ทันจิโร่"),
            ("ko", "Tanjiro arrived early.", "탄지로가 일찍 도착했다.", "그가 일찍 도착했다.", "Tanjiro", "탄지로"),
            ("el", "I saw Peter yesterday.", "Είδα τον Πέτρο χθες.", "Είδα τον άντρα χθες.", "Peter", "Πέτρος"),
        ],
    )
    def test_validate_line_zero_false_positives_and_catches_missing(
        self, lang, source, valid_trans, missing_trans, term, translation
    ):
        glossary = {"terms": [{"term": term, "translation": translation}]}
        assert validate_line(source, valid_trans, lang, glossary=glossary) == []

        issues = validate_line(source, missing_trans, lang, glossary=glossary)
        assert any("missing glossary term" in issue for issue in issues)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "lang_code,lang_name,source,broken_trans,repaired_trans,term,translation",
        [
            ("ja", "Japanese", "Tanjiro is here.", "彼が来た。", "炭治郎が来た。", "Tanjiro", "炭治郎"),
            ("zh-Hans", "Chinese (Simplified)", "Tanjiro is here.", "他来了。", "炭治郎来了。", "Tanjiro", "炭治郎"),
            ("th", "Thai", "Tanjiro is here.", "เขามาแล้ว", "ทันจิโร่มาแล้ว", "Tanjiro", "ทันจิโร่"),
            ("ko", "Korean", "Tanjiro is here.", "그가 왔다.", "탄지로가 왔다.", "Tanjiro", "탄지로"),
        ],
    )
    async def test_run_repair_pass_accepts_valid_repaired_lines(
        self, lang_code, lang_name, source, broken_trans, repaired_trans, term, translation
    ):
        glossary = {"terms": [{"term": term, "translation": translation}]}
        parsed_srt = [{"original": source, "translated": broken_trans}]
        tickets = [{"index": 0, "issues": [f"missing glossary term '{term}' -> render as '{translation}'"]}]

        with patch("adk_agents.llm_factory.generate", new=AsyncMock(return_value=f"1. {repaired_trans}")):
            fixed = await run_repair_pass(
                parsed_srt=parsed_srt,
                tickets=tickets,
                target_lang_code=lang_code,
                target_lang_name=lang_name,
                primary_code=lang_code,
                model_name="gemini-2.5-flash",
                rate_limiter=None,
                glossary=glossary,
            )

        assert fixed == 1
        assert parsed_srt[0]["translated"] == repaired_trans


# ==============================================================================
# 3. review_pipeline: apply_review_results
# ==============================================================================


class TestReviewPipelineProfileAwareGlossary:
    @pytest.mark.parametrize(
        "lang_code,source,old_trans,valid_suggestion,invalid_suggestion,term,translation",
        [
            ("ja", "Tanjiro saved us.", "彼が助けてくれた。", "炭治郎が助けてくれた。", "あの人が助けてくれた。", "Tanjiro", "炭治郎"),
            ("zh-Hans", "Tanjiro saved us.", "他救了我们。", "炭治郎救了我们。", "那个人救了我们。", "Tanjiro", "炭治郎"),
            ("th", "Tanjiro saved us.", "เขาช่วยพวกเราไว้", "ทันจิโร่ช่วยพวกเราไว้", "คนนั้นช่วยพวกเราไว้", "Tanjiro", "ทันจิโร่"),
            ("ko", "Tanjiro saved us.", "그가 우리를 구했다.", "탄지로가 우리를 구했다.", "저 사람이 우리를 구했다.", "Tanjiro", "탄지로"),
        ],
    )
    def test_apply_review_results_accepts_valid_and_rejects_missing(
        self, lang_code, source, old_trans, valid_suggestion, invalid_suggestion, term, translation
    ):
        glossary = {"terms": [{"term": term, "translation": translation}]}

        parsed_valid = [{"original": source, "translated": old_trans}]
        stats_valid = apply_review_results(
            parsed_valid,
            [
                ReviewResult(
                    line_index=0,
                    scores={"accuracy": 0.5, "naturalness": 0.9, "consistency": 0.4},
                    issues="missing character name",
                    suggestion=valid_suggestion,
                    needs_retranslation=True,
                )
            ],
            lang_code=lang_code,
            primary_code=lang_code,
            glossary=glossary,
        )
        assert stats_valid["retranslated"] == 1
        assert stats_valid["rejected"] == 0
        assert parsed_valid[0]["translated"] == valid_suggestion

        parsed_invalid = [{"original": source, "translated": old_trans}]
        stats_invalid = apply_review_results(
            parsed_invalid,
            [
                ReviewResult(
                    line_index=0,
                    scores={"accuracy": 0.5, "naturalness": 0.9, "consistency": 0.4},
                    issues="missing character name",
                    suggestion=invalid_suggestion,
                    needs_retranslation=True,
                )
            ],
            lang_code=lang_code,
            primary_code=lang_code,
            glossary=glossary,
        )
        assert stats_invalid["retranslated"] == 0
        assert stats_invalid["rejected"] == 1
        assert parsed_invalid[0]["translated"] == old_trans


# ==============================================================================
# 4. glossary_enforcer: detect_glossary_violations & enforce_glossary
# ==============================================================================


class TestGlossaryEnforcerProfileAware:
    @pytest.fixture(autouse=True)
    def mock_global_config(self):
        with patch(
            "utils.storage.load_global_config",
            return_value={"morphology_normalization": True, "morphology_stemming": True},
        ):
            yield

    @pytest.mark.parametrize(
        "lang,source,valid_trans,missing_trans,term,translation",
        [
            ("ja", "Tanjiro is coming.", "炭治郎が来ている。", "Tanjiroが来ている。", "Tanjiro", "炭治郎"),
            ("zh-Hans", "Tanjiro is coming.", "炭治郎来了。", "Tanjiro来了。", "Tanjiro", "炭治郎"),
            ("th", "Tanjiro is coming.", "ทันจิโร่กำลังมา", "Tanjiroกำลังมา", "Tanjiro", "ทันจิโร่"),
            ("ko", "Tanjiro is coming.", "탄지로가 오고 있다.", "Tanjiro가 오고 있다.", "Tanjiro", "탄지로"),
            ("el", "I saw Peter.", "Είδα τον Πέτρο.", "Είδα τον Peter.", "Peter", "Πέτρος"),
        ],
    )
    def test_detect_and_enforce_glossary(
        self, lang, source, valid_trans, missing_trans, term, translation
    ):
        glossary = {"terms": [{"term": term, "translation": translation}]}

        assert detect_glossary_violations([source], [valid_trans], glossary, target_lang=lang) == []

        violations = detect_glossary_violations([source], [missing_trans], glossary, target_lang=lang)
        assert len(violations) == 1
        assert violations[0]["term"] == term
        assert violations[0]["expected"] == translation

        unchanged, count = enforce_glossary([valid_trans], glossary, [source], target_lang=lang)
        assert count == 0
        assert unchanged == [valid_trans]


# ==============================================================================
# 5. glossary_judgment: missing_terms
# ==============================================================================


class TestGlossaryJudgmentProfileAware:
    @pytest.mark.parametrize(
        "lang,source,valid_trans,missing_trans,term,translation",
        [
            ("ja", "Tanjiro is ready.", "炭治郎は準備ができている。", "彼は準備ができている。", "Tanjiro", "炭治郎"),
            ("zh-Hans", "Tanjiro is ready.", "炭治郎准备好了。", "他准备好了。", "Tanjiro", "炭治郎"),
            ("th", "Tanjiro is ready.", "ทันจิโร่พร้อมแล้ว", "เขาพร้อมแล้ว", "Tanjiro", "ทันจิโร่"),
            ("ko", "Tanjiro is ready.", "탄지로는 준비됐다.", "그는 준비됐다.", "Tanjiro", "탄지로"),
            ("el", "I saw Peter.", "Είδα τον Πέτρο.", "Είδα τον φίλο.", "Peter", "Πέτρος"),
        ],
    )
    def test_missing_terms_profile_aware(
        self, lang, source, valid_trans, missing_trans, term, translation
    ):
        matcher = Matcher([{"term": term, "translation": translation}], COMMON_WORDS)
        assert missing_terms(source, valid_trans, matcher, target_language=lang) == []
        missing = missing_terms(source, missing_trans, matcher, target_language=lang)
        assert [m["term"] for m in missing] == [term]


# ==============================================================================
# 6. consistency: build_report
# ==============================================================================


class TestConsistencyBuildReportProfileAware:
    @pytest.mark.parametrize(
        "lang,source,valid_trans,drift_trans,term,translation",
        [
            ("ja", "Tanjiro arrived.", "炭治郎が到着した。", "彼が到着した。", "Tanjiro", "炭治郎"),
            ("zh-Hans", "Tanjiro arrived.", "炭治郎到了。", "他到了。", "Tanjiro", "炭治郎"),
            ("th", "Tanjiro arrived.", "ทันจิโร่มาถึงแล้ว", "เขามาถึงแล้ว", "Tanjiro", "ทันจิโร่"),
            ("ko", "Tanjiro arrived.", "탄지로가 도착했다.", "그가 도착했다.", "Tanjiro", "탄지로"),
            ("el", "I saw Peter.", "Είδα τον Πέτρο.", "Είδα τον Peter.", "Peter", "Πέτρος"),
        ],
    )
    def test_build_report_zero_false_drift_and_detects_real_drift(
        self, lang, source, valid_trans, drift_trans, term, translation
    ):
        meta = {
            "target_language": lang,
            "glossary": {"terms": [{"term": term, "translation": translation}]},
        }
        cfg = {"morphology_normalization": True, "morphology_stemming": True}

        valid_episodes = {"ep01": {"data": [{"original": source, "translated": valid_trans}]}}
        with (
            patch("utils.storage.load_project_metadata", return_value=meta),
            patch("utils.storage.load_global_config", return_value=cfg),
            patch("utils.storage.list_translated_episodes", return_value=["ep01"]),
            patch("utils.storage.load_episode", side_effect=lambda _p, ep: valid_episodes.get(ep)),
        ):
            clean_report = consistency.build_report("demo_project")
        assert clean_report == {"terms": [], "count": 0}

        mixed_episodes = {
            "ep01": {
                "data": [
                    {"original": source, "translated": valid_trans},
                    {"original": source, "translated": drift_trans},
                ]
            }
        }
        with (
            patch("utils.storage.load_project_metadata", return_value=meta),
            patch("utils.storage.load_global_config", return_value=cfg),
            patch("utils.storage.list_translated_episodes", return_value=["ep01"]),
            patch("utils.storage.load_episode", side_effect=lambda _p, ep: mixed_episodes.get(ep)),
        ):
            drift_report = consistency.build_report("demo_project")
        assert drift_report["count"] == 1
        assert drift_report["terms"][0]["term"] == term
        assert drift_report["terms"][0]["occurrences"] == 2
        assert drift_report["terms"][0]["with_canonical"] == 1
        assert drift_report["terms"][0]["drift_count"] == 1
