from app.services.fhir.recommendation_codes import (
    normalize_recommendation_text,
    plain_text_from_html,
)


def test_the_key_collapses_whitespace_and_keeps_the_words():
    assert (
        normalize_recommendation_text(
            "  Initiate therapy with recommended starting dose. \n"
        )
        == "Initiate therapy with recommended starting dose."
    )


def test_html_becomes_the_plain_sentence_the_report_carries():
    html = open("tests/fixtures/recommendation_html.html", encoding="utf-8").read()
    assert plain_text_from_html(html) == (
        '"May alter systemic concentrations." Monitor.'
    )


def test_a_contained_sentence_is_not_the_same_key():
    assert normalize_recommendation_text("Avoid use") != normalize_recommendation_text(
        "Avoid use if the patient is a child"
    )
