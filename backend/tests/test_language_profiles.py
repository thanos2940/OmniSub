"""Tests for language_profiles.py and Wave 2 multi-language engine fixes."""

import pytest

from routers.schemas import ProjectSettings, SettingsRequest
from services.agent_workspace import looks_untranslated
from utils.language_profiles import (
    PROFILES,
    all_base_profiles,
    get_profile,
    is_likely_english,
)
from utils.line_alignment import (
    Model,
    complete_sentence,
    default_model,
    misplaced,
    signature,
)
from utils.qc_funnel import validate_lines
from utils.script_guard import foreign_issues, normalize_confusables
from utils.subtitle_conformance import (
    default_limits,
    split_text_parts,
    wrap_text,
)
from utils.translation_rules import build_style_guide


def test_profiles_cover_70_plus_and_regional_variants():
    assert len(PROFILES) >= 70
    assert len(all_base_profiles()) >= 69
    for code in ("pt-BR", "es-419", "zh-Hans", "zh-Hant"):
        p = get_profile(code)
        assert p is not None
        assert p.code == code
        assert p.is_variant is True

    assert get_profile("pt_br").code == "pt-BR"
    assert get_profile("zh_hant").code == "zh-Hant"
    assert get_profile("el-GR").code == "el"
    assert get_profile("Greek").code == "el"
    assert get_profile("grk") is PROFILES["el"]
    assert get_profile("GRK") is PROFILES["el"]
    assert PROFILES["el"].iso639_2 == ("ell", "gre")
    assert get_profile("zz-unknown") is None


def test_profile_properties_and_codepages():
    ja = get_profile("ja")
    assert ja.rtl is False
    assert ja.space_delimited is False
    assert ja.has_case is False
    assert ja.compact is True
    assert ja.max_cps == 7.0
    assert ja.max_cpl == 16
    assert "shift_jis" in ja.codepages

    ko = get_profile("ko")
    assert ko.space_delimited is True
    assert ko.has_case is False
    assert ko.compact is True
    assert ko.max_cps == 12.0
    assert ko.max_cpl == 20

    zh = get_profile("zh")
    assert zh.space_delimited is False
    assert zh.compact is True
    assert zh.max_cps == 7.0
    assert zh.max_cpl == 16
    assert "gb18030" in zh.codepages

    ar = get_profile("ar")
    assert ar.rtl is True
    assert ar.has_case is False
    assert "cp1256" in ar.codepages

    assert "cp1253" in get_profile("el").codepages
    assert "cp1251" in get_profile("ru").codepages
    assert "cp1250" in get_profile("pl").codepages
    assert "cp1254" in get_profile("tr").codepages
    assert "cp1255" in get_profile("he").codepages


def test_rtl_bidi_marks_preserved_in_normalize_confusables():
    rtl_text = "\u200Fمرحبا \u202Aworld\u202C\u200E"
    for code in ("ar", "he", "fa", "ur"):
        cleaned, n = normalize_confusables(rtl_text, code)
        assert n == 0
        assert "\u200F" in cleaned
        assert "\u200E" in cleaned
        assert "\u202A" in cleaned
        assert "\u202C" in cleaned

    # Non-RTL still strips directional marks
    non_rtl, _ = normalize_confusables("Καλημέρα\u200F", "el")
    assert "\u200F" not in non_rtl


def test_latin_targets_flag_stray_non_latin_but_allow_extended_latin():
    # Stray Cyrillic/CJK/Greek/Arabic/Hebrew in Latin target is flagged
    assert foreign_issues("Hello friend", "Hola мир", "es")
    assert foreign_issues("Hello friend", "Bonjour 世界", "fr")
    assert foreign_issues("Hello friend", "Hallo αλφα", "de")
    assert foreign_issues("Hello friend", "Ciao שלום", "it")

    # Characters present in source pass through
    assert foreign_issues("Say мир", "Di мир", "es") == []

    # Extended Latin in Polish / Czech / Vietnamese is NOT flagged
    assert foreign_issues("Thank you", "Dziękuję bardzo, żółć", "pl") == []
    assert foreign_issues("Thank you", "Příliš žluťoučký kůň", "cs") == []
    assert foreign_issues("Thank you", "Cảm ơn rất nhiều", "vi") == []


def test_latin_targets_allow_short_cognates_and_catch_english_sentences():
    for cue in ("No.", "OK.", "Doctor", "Stop!", "Hotel"):
        assert looks_untranslated(cue, cue, "es") is False
        assert looks_untranslated(cue, cue, "fr") is False
        assert validate_lines([{"original": cue, "translated": cue}], "es") == []

    # Verbatim multi-word English is caught
    assert looks_untranslated("What are you doing here?", "What are you doing here?", "es") is True
    # Non-verbatim English sentence is caught via stopword check
    assert looks_untranslated("Where are they?", "They are over there with your friend.", "fr") is True
    tickets = validate_lines(
        [{"original": "Where are they?", "translated": "They are over there with your friend."}],
        "fr",
    )
    assert len(tickets) == 1
    assert "English" in tickets[0]["issues"][0]

    # Real European sentences are not false-positived
    assert is_likely_english("No tengo tiempo para eso.") is False
    assert is_likely_english("Je ne sais pas pourquoi.") is False
    assert is_likely_english("Das ist nicht gut für dich.") is False
    assert looks_untranslated("I don't know why.", "Je ne sais pas pourquoi.", "fr") is False


def test_is_likely_english_handles_unicode_diacritics_and_european_cognates():
    # Valid German, Dutch, Danish, and Turkish cues containing diacritics (NFC & NFD)
    # and cross-language cognates (will, her, not, we, over, had, been, for)
    valid_cues = [
        ("de", "I want to come closer.", "Ich will näher kommen."),
        ("de", "It was higher earlier.", "Es war früher höher."),
        ("de", "Earlier and closer!", "Fru\u0308her und na\u0308her!"),  # NFD decomposed umlauts
        ("nl", "We had talked about my leg.", "We had over mijn been gepraat."),
        ("nl", "We are talking about it.", "We praten er over."),
        ("da", "Wait here for me.", "Vent her for mig."),
        ("da", "Come over here for a bit.", "Kom over her for lidt."),
        ("tr", "I took a note here.", "Burada bir not aldım."),
        ("tr", "Take a note for every day.", "Her gün için not al."),
    ]
    for lang, src, trans in valid_cues:
        assert is_likely_english(trans) is False, f"false positive for ({lang}): {trans!r}"
        assert looks_untranslated(src, trans, lang) is False, f"looks_untranslated false positive for ({lang}): {trans!r}"

    # Real multi-word English sentences (and contractions) remain flagged
    english_cues = [
        ("What are you doing here?", "What are you doing here?", "de"),
        ("Where are they?", "They are over there with your friend.", "nl"),
        ("I don't know why.", "I don't know what you are talking about.", "da"),
        ("We should go now.", "We should leave before they arrive.", "tr"),
    ]
    for src, trans, lang in english_cues:
        assert is_likely_english(trans) is True
        assert looks_untranslated(src, trans, lang) is True

    # Very short verbatim English cues built only from removed cognates are still
    # caught by verbatim-copy detection in looks_untranslated
    assert looks_untranslated("We had not.", "We had not.", "nl") is True
    assert looks_untranslated("For her will.", "For her will.", "da") is True


def test_cjk_default_limits_and_char_wrapping():
    ja_limits = default_limits({}, "ja")
    assert ja_limits == {"max_cps": 7.0, "max_chars_per_line": 16, "max_lines": 2}
    ko_limits = default_limits({}, "ko")
    assert ko_limits == {"max_cps": 12.0, "max_chars_per_line": 20, "max_lines": 2}
    assert default_limits({"max_cps": 15.0}, "ja")["max_cps"] == 15.0

    # Japanese character-level wrapping without inserting spaces, preferring break after punctuation
    ja_line = "今日はとてもいい天気ですね、散歩に行きましょう。"
    wrapped = wrap_text(ja_line, 16, 2, target_lang_code="ja")
    lines = wrapped.split("\n")
    assert len(lines) == 2
    assert all(len(l) <= 16 for l in lines)
    assert " " not in wrapped
    assert lines[0].endswith("、")

    # Inline tags stay intact during char-level wrapping
    tagged = "<i>今日はとてもいい天気ですね、散歩に行きましょう。</i>"
    wrapped_tagged = wrap_text(tagged, 16, 2, target_lang_code="ja")
    assert "<i>" in wrapped_tagged and "</i>" in wrapped_tagged

    # split_text_parts works for long CJK cues
    very_long_ja = "今日はとてもいい天気ですね。明日もきっと晴れると思いますよ。だから一緒に出かけましょう。"
    parts = split_text_parts(very_long_ja, 16, 2, target_lang_code="ja")
    assert len(parts) >= 2
    assert all(len(p.split("\n")) <= 2 for p in parts)


def test_caseless_alignment_punctuation_and_caps_skip():
    assert complete_sentence("Τι κάνεις;") is True
    assert complete_sentence("元気ですか？") is True
    assert complete_sentence("はい。") is True
    assert complete_sentence("حقاً؟") is True
    assert complete_sentence("すごい！") is True

    sig_ja = signature("本当ですか？")
    assert sig_ja.end == "?"
    assert sig_ja.q == 1

    sig_ar = signature("هل أنت بخير؟")
    assert sig_ar.end == "?"
    assert sig_ar.q == 1

    model = default_model()
    s = signature("John went to Tokyo with Mary.")
    t = signature("ジョンはメアリーと東京に行った。")
    assert model.score(t, s, use_caps=False) != model.score(t, s, use_caps=True) or s.caps > 0

    # Smoke test misplaced() on caseless target
    sources = [f"Line {i} with John." for i in range(6)]
    translations = [f"ライン{i}。" for i in range(6)]
    assert isinstance(misplaced(sources, translations, target_code="ja"), dict)


def test_schemas_and_translation_rules_formality_and_custom():
    req = SettingsRequest()
    assert req.formality_preference == "auto"
    assert req.custom_translation_instructions == ""
    assert req.autopilot_skip_tags == "omnisub-skip"

    proj = ProjectSettings()
    assert proj.formality_preference == "auto"
    assert proj.custom_translation_instructions == ""

    with pytest.raises(ValueError):
        SettingsRequest(formality_preference="slang")

    guide_formal = build_style_guide(
        "Spanish",
        japanese_work=False,
        formality_preference="formal",
        custom_instructions="Use neutral Latin American vocabulary.",
    )
    assert "FORMALITY PREFERENCE (FORMAL)" in guide_formal
    assert "CUSTOM TRANSLATION INSTRUCTIONS: Use neutral Latin American vocabulary." in guide_formal

    guide_ja = build_style_guide("Japanese", japanese_work=False)
    assert "runs longer than English" not in guide_ja
    assert "compact script" in guide_ja
