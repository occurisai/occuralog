"""
Tests for keyword matching in occuralog.parser.classify.

These pin the word-boundary behaviour. Plain substring matching fired keywords
on fragments of longer words, which produced silent misclassification.
"""

import pytest

from occuralog.parser import classify


class TestWordBoundaryMatching:
    """Each case is a false positive that substring matching produced."""

    @pytest.mark.parametrize(
        "text, must_not_have, reason",
        [
            ("order 3500 — cutting start ho gayi", "safety_incident", "'cut' inside 'cutting'"),
            ("cutting complete. welding start ho gayi", "safety_incident", "'cut' inside 'cutting'"),
            ("MS plate nahi mil rahi market mein", "delivery_delay", "'late' inside 'plate'"),
            ("imported plates ka rate barh gaya", "delivery_delay", "'late' inside 'plates'"),
            ("15% increase kar rahe hain", "quality_rejection", "'NCR' inside 'increase'"),
            ("price 8% increase hua hai", "quality_rejection", "'NCR' inside 'increase'"),
        ],
    )
    def test_keywords_do_not_match_inside_longer_words(self, text, must_not_have, reason):
        assert must_not_have not in classify(text), reason

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("Nadeem ka haath cut gaya", "safety_incident"),
            ("material late hai abhi tak", "delivery_delay"),
            ("NCR raise karo is batch pe", "quality_rejection"),
            ("cutting complete", "production_status"),
        ],
    )
    def test_genuine_matches_still_fire(self, text, expected):
        assert expected in classify(text)

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("drawings dekh li. complex hai", "design_change"),
            ("doosre vendors try karo", "vendor_event"),
            ("rates acche hain aur Karachi mein", "vendor_event"),
            ("aa gaya bhai. unloading ho rahi hai", "dispatch_confirmation"),
        ],
    )
    def test_inflections_reached_only_by_substring_are_listed_explicitly(self, text, expected):
        """
        Word boundaries do not stem, so plurals that used to match via
        substring are now explicit entries in RULES.
        """
        assert expected in classify(text)

    def test_a_keyword_ending_in_an_emoji_still_matches(self):
        """No trailing \b is added after a non-alphanumeric character."""
        assert "dispatch_confirmation" in classify("order 3500 dispatch ✅")

    def test_attachments_are_still_detected_structurally(self):
        assert classify("[Document: punchlist_5600_final.pdf]") == ["document_attachment"]


# ---------------------------------------------------------------------------
# Delay vetoes: "nahi aaya" about money, people, or a condition is not a delay
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "order 4001 ka advance payment nahi aaya abhi tak",
        "ek welder nahi aaya. phone nahi utha raha",
        "crane driver nahi aaya",
        "aaj labour nahi aayi",
        "agar material nahi aaya to production ruk jayegi",
        "advance aayi to production. nahi aayi to rok lena",
        "client ko delay nahi kar sakte",
    ],
)
def test_nahi_aaya_about_money_people_or_a_condition_is_not_a_delay(text):
    assert "delivery_delay" not in classify(text)


@pytest.mark.parametrize(
    "text",
    [
        "order 4821 ka truck nahi aaya abhi tak",
        "material nahi aaya abhi tak",
        "steel ki delivery nahi aayi",
        # A veto blanks only its own span; a real delay elsewhere still counts.
        "payment nahi aaya, aur truck bhi late hai",
        "vendor ne material delivery miss ki",
        "container hold ho gaya hai customs mein",
        "truck ruka hua hai toll pe",
    ],
)
def test_real_delays_are_still_caught(text):
    assert "delivery_delay" in classify(text)


def test_work_stopping_is_production_status_not_a_delay():
    assert classify("heavy lifting ruki hui hai") == ["production_status"]
