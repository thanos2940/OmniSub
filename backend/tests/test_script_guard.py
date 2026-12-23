"""Script guard — wrong-alphabet detection and the deterministic twin repair.

Every fixture here is a real line taken from the project library, so the split
between "fix for free" and "send to the repair pass" is anchored to what models
(and imported OCR'd targets) actually produce.
"""

import unicodedata

import pytest

from utils.qc_funnel import validate_line
from utils.script_guard import (
    detect_latin_leakage,
    flag_rows,
    foreign_issues,
    latin_ratio,
    normalize_confusables,
    script_of,
    scrub_rows,
    strip_subtitle_markup,
)


# --------------------------------------------------------------------------
# Deterministic repair: visual twins only
# --------------------------------------------------------------------------

@pytest.mark.parametrize("bad, good", [
    ("Δεv ξέρω.", "Δεν ξέρω."),                       # Latin v for ν (OCR-style)
    ("Είμαι σε έvα μέρος.", "Είμαι σε ένα μέρος."),
    ("Tόνι, Τόνι...", "Τόνι, Τόνι..."),               # Latin T for Τ
    ("Σοk!", "Σοκ!"),                                  # Latin k for κ
    ("Mπορώ;", "Μπορώ;"),                              # Latin M for Μ
    ("Aλεξάντερ", "Αλεξάντερ"),                        # Latin A for Α
    ("μπορούσáς", "μπορούσάς"),                        # Latin á for ά
    ("παραγκouπόλεις", "παραγκουπόλεις"),              # Latin ou for ου
])
def test_visual_twins_are_repaired_deterministically(bad, good):
    fixed, n = normalize_confusables(bad, "el")
    assert fixed == good
    assert n > 0


@pytest.mark.parametrize("text", [
    "ακούsheτε",        # ακούσετε — 'sh' is a transliteration fragment, not a twin
    "Αλχημistή",        # Αλχημιστή — 'st' likewise
    "ικanοί",           # ικανοί — 'n' is ambiguous (ν or η)
    "μονόκlina",        # 'l' is ambiguous (λ or ι)
    "Χομούνκulus",
    "συντριptιικής",    # 'p' is ambiguous (π or ρ)
    "ήθεlα",
])
def test_ambiguous_contamination_is_left_for_the_repair_pass(text):
    """One unmapped character must escalate the whole token, never half-fix it."""
    fixed, n = normalize_confusables(text, "el")
    assert fixed == text
    assert n == 0
    assert foreign_issues("some source line", text, "el")


@pytest.mark.parametrize("text", [
    "Πάμε στο YouTube και μετά σπίτι.",   # Latin word, no Greek letters in it
    "Δες το Wi-Fi και το DVD.",
    "Ένα καφέ στο Café Müller.",          # Latin-1 accents in a proper noun
    "Ο κύριος Rick Tiegler ήρθε.",
])
def test_latin_words_in_greek_text_are_untouched(text):
    assert normalize_confusables(text, "el") == (text, 0)
    assert foreign_issues("source", text, "el") == []


def test_only_greek_target_has_a_twin_table():
    """Targets without a curated table must never be rewritten by guesswork."""
    text = "Дeн ξέρω"
    assert normalize_confusables(text, "ru") == (text, 0)


# --------------------------------------------------------------------------
# Detection
# --------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    "Ταγματάρχה!",                                  # Hebrew he
    "Ήταν ακριبتώς αυτή τη στιγμή,",                # Arabic
    "Εσύ, Τжон...",                                  # Cyrillic
    "Εσύ έχεις κάποια手がρίο;",                      # CJK + kana
    "Θα μπορούσłeś να πας;",                         # exotic Latin (Polish)
    "μερικές lầnες σε καταλαβαίνουν.",               # exotic Latin (Vietnamese)
])
def test_wrong_script_is_detected(bad):
    issues = foreign_issues("An English source line", bad, "el")
    assert issues, bad
    assert "writing system" in issues[0] or "mixes alphabets" in issues[0]


def test_characters_present_in_the_source_pass_through():
    """Signs, karaoke and quoted foreign text are legitimate, not contamination."""
    src = "巡り巡ってもまたここで逢いたい"
    assert foreign_issues(src, f"{src} (τραγούδι)", "el") == []


def test_clean_greek_is_not_flagged():
    assert foreign_issues("How are you today", "Πώς είσαι σήμερα;", "el") == []


def test_latin_target_language_is_not_second_guessed():
    """No script assertion for a target we have no script model for."""
    assert foreign_issues("Hello there", "Hallo daar vriend", "nl") == []


# --------------------------------------------------------------------------
# Episode-level helpers
# --------------------------------------------------------------------------

def _row(orig, trans):
    return {"original": orig, "translated": trans, "translations": {"el": trans}}


def test_scrub_rows_updates_both_fields_and_is_idempotent():
    rows = [_row("I don't know.", "Δεv ξέρω."), _row("Fine.", "Εντάξει.")]
    assert scrub_rows(rows, "el", "el") == 1
    assert rows[0]["translated"] == "Δεν ξέρω."
    assert rows[0]["translations"]["el"] == "Δεν ξέρω."
    assert scrub_rows(rows, "el", "el") == 0          # nothing left to fix
    assert rows[1]["translated"] == "Εντάξει."        # clean row untouched


def test_scrub_rows_leaves_translated_alone_for_secondary_language():
    """A secondary-language pass must not overwrite the primary 'translated' field."""
    rows = [{"original": "I don't know.", "translated": "Δεν ξέρω.",
             "translations": {"el": "Δεν ξέρω.", "es": "No lo sé."}}]
    scrub_rows(rows, "es", "el")
    assert rows[0]["translated"] == "Δεν ξέρω."


def test_flag_rows_marks_review_and_does_not_duplicate_notes():
    rows = [_row("Major!", "Ταγματάρχה!"), _row("Yes.", "Ναι.")]
    assert flag_rows(rows, "el") == 1
    assert rows[0]["needs_review"] is True
    assert "Wrong-script" in rows[0]["review_issues"]
    assert "needs_review" not in rows[1]

    flag_rows(rows, "el")
    assert rows[0]["review_issues"].count("Wrong-script") == 1


def test_flag_rows_preserves_an_existing_review_reason():
    rows = [_row("Major!", "Ταγματάρχה!")]
    rows[0]["review_issues"] = "Translation missing — batch API gap"
    flag_rows(rows, "el")
    assert "batch API gap" in rows[0]["review_issues"]
    assert "Wrong-script" in rows[0]["review_issues"]


# --------------------------------------------------------------------------
# ASS escapes and inline markup
# --------------------------------------------------------------------------

def test_strip_subtitle_markup_replaces_spans_without_merging_words():
    assert strip_subtitle_markup(r"Πρώτη\NΔεύτερη") == "Πρώτη Δεύτερη"
    assert strip_subtitle_markup(r"{\an8\pos(320,240)}<i>Γεια</i>\n<b>σου</b>\hφίλε") == "  Γεια   σου  φίλε"
    # Case-sensitive: malformed escapes like \X or \H are not stripped.
    assert r"\X" in strip_subtitle_markup(r"Πρώτη\XΔεύτερη")
    assert r"\H" in strip_subtitle_markup(r"Πρώτη\HΔεύτερη")


@pytest.mark.parametrize("text", [
    r"Πρώτη γραμμή\NΔεύτερη γραμμή",
    r"Πρώτη γραμμή\nΔεύτερη γραμμή",
    r"Μία\hλέξη",
    r"{\an8}Πρώτη\NΔεύτερη",
    r"{\an8\pos(320,240)\fs28}<i>Καλημέρα</i>\N<b>Κόσμε</b>",
])
def test_ass_escapes_and_markup_stay_intact_in_normalize_and_foreign_issues(text):
    fixed, n = normalize_confusables(text, "el")
    assert fixed == text
    assert n == 0
    # Ensure \N was not rewritten to Greek Nu (\u039D).
    assert "\\\u039d" not in fixed
    assert foreign_issues("Source line", text, "el") == []


@pytest.mark.parametrize("bad, good, expected_fixes", [
    (r"Πρώτη\NΔεv", r"Πρώτη\NΔεν", 1),
    (r"{\an8}Δεv\Nξέρω.", r"{\an8}Δεν\Nξέρω.", 1),
    (r"<i>Tόνι</i>\hΣοk!", r"<i>Τόνι</i>\hΣοκ!", 2),
    (r"Πρώτη\nΕίμαι σε έvα μέρος.", r"Πρώτη\nΕίμαι σε ένα μέρος.", 1),
])
def test_visual_twins_adjacent_to_markup_still_repair(bad, good, expected_fixes):
    fixed, n = normalize_confusables(bad, "el")
    assert fixed == good
    assert n == expected_fixes
    assert "\\\u039d" not in fixed


def test_malformed_escape_is_not_silently_hidden_by_foreign_issues():
    issues = foreign_issues("First line", r"Πρώτη\XΔεύτερη", "el")
    assert issues
    assert "mixes alphabets" in issues[0]


@pytest.mark.parametrize("bad", [
    r"{\an8}Ταγματάρχה!\NΠάμε",
    r"<i>Με ακούsheτε;</i>\NΝαι",
])
def test_wrong_script_inside_styled_cues_is_still_detected(bad):
    issues = foreign_issues("An English source line", bad, "el")
    assert issues


def test_styled_non_latin_and_markup_only_cues_pass_latin_leakage():
    styled = r"{\an8\pos(320,240)\fs28\fnArial}<i>Καλημέρα</i>\N<b>σου</b>\hφίλε"
    assert latin_ratio(styled) == 0.0
    assert detect_latin_leakage(
        r"{\an8\pos(320,240)\fs28\fnArial}<i>Good morning</i>\N<b>to you</b>\hfriend",
        styled,
        "el",
    ) is False

    # Markup-only cues with zero visible words must not trigger leakage.
    assert latin_ratio(r"{\an8\pos(320,240)}\N<i></i>\h") == 0.0
    assert detect_latin_leakage(r"{\an8}\N", r"{\an8}\N", "el") is False


def test_untranslated_styled_cue_still_fails_latin_leakage():
    src = r"{\an8}This line was\Nnot translated"
    assert latin_ratio(src) == 1.0
    assert detect_latin_leakage(src, src, "el") is True


# --------------------------------------------------------------------------
# CJK script mark normalization and dual-script Serbian Latin checks
# --------------------------------------------------------------------------

def test_script_of_normalizes_cjk_and_kana_marks():
    assert script_of("ー") == "KATAKANA"
    assert script_of("々") == "CJK"


@pytest.mark.parametrize("lang, text", [
    ("ja", "コーヒーを飲みましょう。"),
    ("ja", "人々が集まっている。"),
    ("ja", "スーパーで色々な物を買う。"),
    ("zh", "人们常常在树下聊天，偶尔也能见到々字。"),
    ("zh-Hans", "日々努力，天天向上。"),
    ("zh-Hant", "人們常說々是疊字記號。"),
    ("sr", "Čovek koji traži sreću, čuje šapat žabe kod đaka."),
    ("sr", "Ćao, šta ima novo? Želim ti srećan rođendan!"),
    ("sr", "Човек који тражи срећу."),
])
def test_cjk_marks_and_serbian_latin_are_not_falsely_flagged(lang, text):
    assert foreign_issues("An English source line", text, lang) == []


@pytest.mark.parametrize("lang, text", [
    ("ja", "コーヒーを飲む人々"),
    ("zh", "日々努力"),
    ("zh-Hans", "日々努力"),
    ("zh-Hant", "日々努力"),
    ("sr", "Čovek ćuti dok šeta žutom đakovačkom ulicom."),
])
def test_flag_rows_leaves_valid_cjk_and_serbian_latin_clean(lang, text):
    rows = [{"original": "An English source line", "translated": text, "translations": {lang: text}}]
    assert flag_rows(rows, lang) == 0
    assert "needs_review" not in rows[0]
    assert "review_issues" not in rows[0]


@pytest.mark.parametrize("lang, bad, expected_fragment", [
    ("el", "Καλημέραー", "writing system"),
    ("el", "Καλημέρα々", "writing system"),
    ("sr", "Zdravoー", "writing system"),
    ("sr", "Zdravo々", "writing system"),
    ("sr", "Човеk је дошао.", "mixes alphabets"),
    ("ru", "Привет čovek", "writing system"),
])
def test_cjk_marks_and_mixed_cyrillic_latin_still_fail_negative_cases(lang, bad, expected_fragment):
    issues = foreign_issues("An English source line", bad, lang)
    assert issues
    assert expected_fragment in issues[0]
    rows = [{"original": "An English source line", "translated": bad, "translations": {lang: bad}}]
    assert flag_rows(rows, lang) == 1
    assert rows[0]["needs_review"] is True
    assert "Wrong-script" in rows[0]["review_issues"]


# --------------------------------------------------------------------------
# Source-present Latin terms attached to non-space-delimited / Korean text
# --------------------------------------------------------------------------

@pytest.mark.parametrize("lang, original, translated", [
    ("ja", "Call the FBI!", "FBIに連絡して。"),
    ("ja", "Open the (PDF) file now.", "今すぐPDFファイルを開いて。"),
    ("ja", "The AI system is ready.", "AIシステムは準備完了です。"),
    ("ja", "The FBI sent a (PDF) about AI!", "FBIがAIに関するPDFを送った。"),
    ("zh", "Call the FBI!", "快给FBI打电话！"),
    ("zh-Hans", "Open the (PDF) file now.", "现在打开这个PDF文件。"),
    ("zh-Hant", "The AI system is ready.", "這個AI系統已經準備好了。"),
    ("zh", "The FBI sent a (PDF) about AI!", "FBI发送了一份关于AI的PDF文件。"),
    ("th", "Call the FBI!", "โทรหาFBIเดี๋ยวนี้เลย"),
    ("th", "Open the (PDF) file now.", "เปิดไฟล์PDFนี้เดี๋ยวนี้"),
    ("th", "The AI system is ready.", "ระบบAIพร้อมใช้งานแล้ว"),
    ("ko", "Call the FBI!", "FBI로부터는 이미 조사 중입니다."),
    ("ko", "Open the (PDF) file now.", "지금 PDF파일부터 열어주세요."),
    ("ko", "The AI system is ready.", "AI로부터는 아직 응답이 없습니다."),
    # Case-folded attached Latin acronyms/terms from source
    ("ja", "Call the FBI!", "fbiに連絡して。"),
    ("ja", "The ai system is ready.", "AIシステムは準備完了です。"),
    ("ko", "The ai system is ready.", "AI로부터는 아직 응답이 없습니다."),
    # Pluralized uppercase acronyms in source matched in singular form
    ("ja", "Talk to the NPCs first.", "まずNPCに話しかけて。"),
    ("ja", "I bought some CDs today.", "今日CDを買った。"),
    ("zh", "Only VIPs may enter.", "只有VIP才能进入。"),
    ("zh-Hans", "Only VIPs may enter.", "他是VIP客人。"),
    # RTL proclitic prefixes attached directly to source Latin acronyms
    ("ar", "Watch TV tonight.", "وبالTV الليلة."),
    ("ar", "Only VIPs may enter.", "وبالVIP فقط."),
    ("he", "Watch TV tonight.", "וכשהTV דולקת בלילה."),
    ("he", "Talk to the NPCs first.", "וכשהNPC מדבר איתך."),
])
def test_attached_source_latin_terms_are_accepted_in_non_space_and_korean(lang, original, translated):
    assert foreign_issues(original, translated, lang) == []
    assert validate_line(original, translated, lang) == []


@pytest.mark.parametrize("lang, original, translated", [
    # Invented / hallucinated Latin span not present in source
    ("ja", "Call the police!", "XYZに連絡して。"),
    ("zh", "Open the file now.", "现在打开这个XYZ文件。"),
    ("th", "Call the police!", "โทรหาXYZเดี๋ยวนี้เลย"),
    ("ko", "Open the file now.", "지금 XYZ파일부터 열어주세요."),
    ("ar", "Watch TV tonight.", "وبالXYZ الليلة."),
    ("he", "Watch TV tonight.", "וכשהXYZ דולקת בלילה."),
    # Mixed clause: one source-present Latin term + one hallucinated Latin term
    ("ja", "The FBI arrived.", "FBIとXYZが今日ここに来た。"),
    ("ja", "The NPCs arrived.", "NPCとXYZが今日ここに来た。"),
    ("zh", "The FBI arrived.", "FBI和XYZ今天都已经到达了。"),
    ("ar", "Watch TV tonight.", "وبالTVوالXYZ الليلة."),
    # Substring of a longer source word is not a standalone source token
    ("ja", "The artificial system is ready.", "artシステムは準備完了です。"),
    # Non-acronym English plurals must not be stemmed
    ("ja", "The cats are sleeping.", "catが寝ている。"),
    ("ja", "Cats are sleeping.", "Catが寝ている。"),
    ("ja", "Is this ready?", "Iが準備完了です。"),
    ("ja", "ALL SYSTEMS GO", "SYSTEMは正常に動作します。"),
    # Space-delimited Greek must still flag mid-word Latin splices even if 'she' is in source
    ("el", "Can she hear us?", "Με ακούsheτε;"),
    ("el", "The NPCs arrived.", "Οι ήρωεςNPCsήρθαν."),
])
def test_unallowed_or_spliced_latin_spans_are_still_flagged(lang, original, translated):
    issues = foreign_issues(original, translated, lang)
    assert issues
    assert "mixes alphabets" in issues[0]
    qc_issues = validate_line(original, translated, lang)
    assert qc_issues
    assert any("mixes alphabets" in issue for issue in qc_issues)


# --------------------------------------------------------------------------
# Unicode prefix/neutral script classification & fullwidth Latin handling
# --------------------------------------------------------------------------

def test_script_of_handles_width_ordinal_modifier_and_micro_characters():
    assert script_of("º") == "LATIN"
    assert script_of("ª") == "LATIN"
    assert script_of("ʼ") == ""
    assert script_of("\u00b5") == ""         # MICRO SIGN (µ)
    assert script_of("\u03bc") == "GREEK"    # GREEK SMALL LETTER MU (μ)
    assert script_of("Ａ") == "LATIN"
    assert script_of("ｚ") == "LATIN"
    assert script_of("ﾃ") == "KATAKANA"
    assert script_of("ｰ") == "KATAKANA"
    assert script_of("ー") == "KATAKANA"
    assert script_of("々") == "CJK"


@pytest.mark.parametrize("lang, original, translated", [
    ("es", "First floor, second door.", "1º piso, 2ª puerta."),
    ("uk", "This meat is for the family.", "Це мʼясо для сімʼї."),
    ("ja", "Rank A", "ランクＡ"),
    ("ja", "Test mode", "ﾃｽﾄﾓｰﾄﾞ"),
    ("de", "The dose is 50 micrograms.", "Die Dosis beträgt 50 \u00b5g."),
])
def test_valid_unicode_ordinals_modifiers_width_forms_and_micro_pass(lang, original, translated):
    assert foreign_issues(original, translated, lang) == []
    assert validate_line(original, translated, lang) == []


@pytest.mark.parametrize("lang, original, bad, expected_fragment", [
    # Real foreign script contamination still fails
    ("es", "Hello friend", "Hola мир", "writing system"),
    ("ja", "Hello friend", "こんにちはשלום", "writing system"),
    # Exotic Latin still fails in non-Latin targets
    ("el", "An English line", "Καλημέρα łódź", "writing system"),
    ("ja", "An English line", "こんにちは čovek", "writing system"),
    ("ru", "An English line", "Привет ậ", "writing system"),
    # Greek small letter mu (U+03BC) in German is still caught (unlike MICRO SIGN U+00B5)
    ("de", "The dose is 50 micrograms.", "Die Dosis beträgt 50 \u03bcg.", "writing system"),
    # Invented fullwidth Latin token not present in source still fails
    ("ja", "Rank A", "ランクＢ", "mixes alphabets"),
    ("ja", "Call the police!", "ＸＹＺに連絡して。", "mixes alphabets"),
])
def test_negative_unicode_script_and_invented_fullwidth_cases_still_fail(
    lang, original, bad, expected_fragment
):
    issues = foreign_issues(original, bad, lang)
    assert issues
    assert expected_fragment in issues[0]


# --------------------------------------------------------------------------
# Cleanup counting and persistence in normalize_confusables & scrub_rows
# --------------------------------------------------------------------------

def test_normalize_confusables_counts_nfc_and_zero_width_cleanups():
    # Non-Greek (no homoglyph table): NFD accent + zero-width space
    nfd_es = "No lo se\u0301\u200b."
    fixed_es, n_es = normalize_confusables(nfd_es, "es")
    assert fixed_es == "No lo sé."
    assert n_es == 2
    assert normalize_confusables(fixed_es, "es") == ("No lo sé.", 0)

    # Greek without homoglyphs: NFD accent + zero-width space + non-RTL BiDi mark
    nfd_el = "Καλημε\u0301ρα\u200b\u200f"
    fixed_el, n_el = normalize_confusables(nfd_el, "el")
    assert fixed_el == "Καλημέρα"
    assert n_el == 3
    assert normalize_confusables(fixed_el, "el") == ("Καλημέρα", 0)

    # RTL preserves BiDi marks with 0 fixes on clean text, but still strips zero-width spaces
    clean_rtl = "\u200Fمرحبا \u202Aworld\u202C\u200E"
    assert normalize_confusables(clean_rtl, "ar") == (clean_rtl, 0)
    dirty_rtl = "\u200Fمرح\u200bبا \u202Aworld\u202C\u200E"
    fixed_rtl, n_rtl = normalize_confusables(dirty_rtl, "ar")
    assert fixed_rtl == clean_rtl
    assert n_rtl == 1


def test_scrub_rows_persists_nfc_and_zero_width_cleanups_and_is_idempotent():
    # Greek primary row with zero-width space and NFD accent (no homoglyphs)
    greek_rows = [
        {"original": "Good morning", "translated": "Καλημε\u0301ρα\u200b", "translations": {"el": "Καλημε\u0301ρα\u200b"}},
    ]
    assert scrub_rows(greek_rows, "el", "el") == 2
    assert greek_rows[0]["translated"] == "Καλημέρα"
    assert greek_rows[0]["translations"]["el"] == "Καλημέρα"
    assert scrub_rows(greek_rows, "el", "el") == 0

    # Non-Greek primary row (Spanish) with zero-width space and NFD accent
    spanish_rows = [
        {"original": "I don't know.", "translated": "No lo se\u0301\u200b.", "translations": {"es": "No lo se\u0301\u200b."}},
    ]
    assert scrub_rows(spanish_rows, "es", "es") == 2
    assert spanish_rows[0]["translated"] == "No lo sé."
    assert spanish_rows[0]["translations"]["es"] == "No lo sé."
    assert scrub_rows(spanish_rows, "es", "es") == 0


def test_scrub_rows_secondary_cleanup_persists_without_touching_primary_translated():
    rows = [
        {
            "original": "I don't know.",
            "translated": "Δεν ξέρω.",
            "translations": {"el": "Δεν ξέρω.", "es": "No lo se\u0301\u200b."},
        }
    ]
    assert scrub_rows(rows, "es", "el") == 2
    assert rows[0]["translations"]["es"] == "No lo sé."
    assert rows[0]["translated"] == "Δεν ξέρω."
    assert scrub_rows(rows, "es", "el") == 0


# --------------------------------------------------------------------------
# NFC normalization and case-folding in foreign_issues pass-through checks
# --------------------------------------------------------------------------

def test_nfd_source_passes_through_after_nfc_normalization():
    """NFD Hiragana in source must match NFC translation produced by normalize_confusables."""
    nfd_src = unicodedata.normalize("NFD", "がっこう")
    assert nfd_src != unicodedata.normalize("NFC", "がっこう")

    translated_raw = f"{nfd_src} (σχολείο)"
    normalized, _ = normalize_confusables(translated_raw, "el")
    assert normalized == "がっこう (σχολείο)"
    assert foreign_issues(nfd_src, normalized, "el") == []
    assert validate_line(nfd_src, normalized, "el") == []


@pytest.mark.parametrize("original, translated", [
    ("DVOŘÁK played tonight.", "Ο Dvořák έπαιξε απόψε."),
    ("SHŌGUN is on tonight.", "Το Shōgun παίζει απόψε."),
])
def test_case_folded_extended_latin_names_pass_through(original, translated):
    assert foreign_issues(original, translated, "el") == []
    assert validate_line(original, translated, "el") == []


def test_multi_char_casefold_expansion_does_not_match_ascii_substring():
    """Ligature 'ﬁ' (casefolds to 'fi') must still be flagged against ASCII source 'find'."""
    issues = foreign_issues("We must find it.", "Πρέπει να το \ufb01 βρούμε.", "el")
    assert issues
    assert "writing system" in issues[0]





