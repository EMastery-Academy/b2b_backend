"""Unit tests: legacy HTML → text for public B2B payloads."""

from app.modules.catalog.domain.text import to_section_text, to_text


def test_to_text_strips_tags_and_collapses_lines() -> None:
    raw = "<p>المقدمة<br/>تم تصميم هذه الدورة <strong>لأصحاب</strong> الأعمال</p>"
    assert to_text(raw) == "المقدمة تم تصميم هذه الدورة لأصحاب الأعمال"


def test_to_text_decodes_entities_and_nbsp() -> None:
    assert to_text("أهداف&nbsp;الدورة &amp; المتطلبات") == "أهداف الدورة & المتطلبات"


def test_to_text_ignores_script_and_style() -> None:
    raw = "<style>.x{color:red}</style><p>نص</p><script>alert(1)</script>"
    assert to_text(raw) == "نص"


def test_to_text_caps_with_ellipsis() -> None:
    assert to_text("ا" * 50, limit=10) == "ا" * 9 + "…"


def test_to_text_returns_none_for_blank_input() -> None:
    assert to_text(None) is None
    assert to_text("   ") is None
    assert to_text("<p></p>") is None


def test_to_section_text_keeps_paragraphs_and_lists() -> None:
    raw = "<p>الفقرة الأولى</p><ul><li>أولاً</li><li>ثانياً</li></ul>"
    assert to_section_text(raw) == "الفقرة الأولى\nأولاً\nثانياً"


def test_to_section_text_is_robust_to_broken_markup() -> None:
    assert to_section_text("<p>نص <b>غير مغلق") == "نص غير مغلق"
