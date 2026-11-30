"""The shipped pattern-card catalog (story 2.3): schema, links, order, wording."""

from __future__ import annotations

import json
import shutil
from decimal import Decimal
from pathlib import Path

import pytest

import archshell
from archshell.adapters import catalogs, pattern_cards
from archshell.adapters.pattern_cards import CardCatalogError, load_from
from archshell.adapters.yaml_read import read
from archshell.domain import charter, scoring
from archshell.domain.messages import LANGUAGES

SCHEMAS = Path(archshell.__file__).resolve().parent / "schemas"


def schema_patterns(name: str) -> list[str]:
    schema = json.loads((SCHEMAS / name).read_bytes().decode("utf-8"))
    if name == "pattern-card-v1.json":
        return schema["$defs"]["pattern"]["enum"]
    return schema["properties"]["patterns"]["items"]["enum"]


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    """A writable copy of the shipped catalog."""
    target = tmp_path / "catalog"
    shutil.copytree(pattern_cards.CARDS_DIR, target)
    return target


def edit(catalog: Path, card: str, old: str, new: str) -> None:
    path = catalog / f"{card}.yaml"
    text = path.read_text("utf-8")
    assert old in text, (card, old)
    path.write_text(text.replace(old, new, 1), "utf-8", newline="\n")


def refusal(catalog: Path) -> str:
    with pytest.raises(CardCatalogError) as caught:
        load_from(catalog)
    return str(caught.value)


# --- load ---------------------------------------------------------------------


def test_load_gives_the_18_cards_in_codepoint_order():
    cards = pattern_cards.load()
    ids = [card.id for card in cards]
    assert len(cards) == 18
    assert ids == sorted(ids)
    assert ids[:2] == ["clean", "clean-screaming"]
    assert pattern_cards.load() is cards  # loaded once


def test_loaded_cards_are_plain_domain_data_with_decimal_weights():
    cards = {card.id: card for card in pattern_cards.load()}
    cqrs = cards["cqrs"]
    assert isinstance(cqrs, scoring.Card)
    assert cqrs.title == "CQRS" and cqrs.patterns == ("cqrs",)
    assert cqrs.discriminators == (scoring.Discriminator("reads_differ", "read_write_asymmetry"),)
    assert cqrs.weights["read_write_asymmetry"]["read_heavy"] == Decimal("0.5")
    assert cards["clean-screaming"].title == "Clean + Screaming"
    assert cards["clean-screaming"].patterns == ("clean", "screaming")
    for card in cards.values():
        for driver, values in card.weights.items():
            assert set(values) <= set(charter.DRIVERS[driver]) - {charter.UNKNOWN}, card.id
            assert all(isinstance(w, Decimal) and -1 <= w <= 1 for w in values.values()), card.id


def test_links_are_symmetric_and_the_decided_excludes_hold():
    cards = {card.id: card for card in pattern_cards.load()}
    for card in cards.values():
        assert not set(card.combines_with) & set(card.excludes), card.id
        for target in card.combines_with:
            assert card.id in cards[target].combines_with, (card.id, target)
        for target in card.excludes:
            assert card.id in cards[target].excludes, (card.id, target)
    excluded = {(card.id, target) for card in cards.values() for target in card.excludes}
    assert excluded == {
        pair
        for a, b in [("layered", "clean"), ("layered", "hexagonal"), ("layered", "onion"),
                     ("layered", "clean-screaming"), ("modular-monolith", "microservices")]
        for pair in ((a, b), (b, a))
    }


def test_every_card_file_is_named_by_its_id_and_quotes_its_weights():
    for path in sorted(pattern_cards.CARDS_DIR.glob("*.yaml")):
        data = read(path)
        assert data["id"] == path.stem
        for values in data["weights"].values():
            assert all(isinstance(weight, str) for weight in values.values()), path.name


def test_the_card_charter_and_architecture_schemas_name_the_same_17_patterns():
    card = schema_patterns("pattern-card-v1.json")
    assert len(card) == 17 and card == sorted(card)
    assert schema_patterns("charter-v1.json") == card
    assert schema_patterns("architecture-v1.json") == card
    assert {p for c in pattern_cards.load() for p in c.patterns} == set(card)


# --- bad card -------------------------------------------------------------------


def test_a_card_that_fails_the_schema_is_refused_naming_file_and_path(catalog):
    edit(catalog, "cqrs", 'title: "CQRS"\n', 'title: "CQRS"\ncolor: "blue"\n')
    message = refusal(catalog)
    assert "catalog/cqrs.yaml" in message and "$:" in message and "color" in message


def test_a_bad_weight_is_refused_naming_its_json_path(catalog):
    edit(catalog, "cqrs", 'read_heavy: "0.5"', 'read_heavy: "1.5"')
    message = refusal(catalog)
    assert "catalog/cqrs.yaml" in message
    assert "$.weights.read_write_asymmetry.read_heavy" in message


def test_a_weight_on_unknown_is_refused(catalog):
    edit(catalog, "cqrs", 'read_heavy: "0.5"', 'unknown: "0.5"')
    message = refusal(catalog)
    assert "catalog/cqrs.yaml" in message and "$.weights.read_write_asymmetry" in message


def test_a_card_whose_file_stem_is_not_its_id_is_refused(catalog):
    edit(catalog, "cqrs", 'id: "cqrs"', 'id: "cqrs-two"')
    message = refusal(catalog)
    assert "catalog/cqrs.yaml" in message and "$.id" in message and "cqrs-two" in message


def test_an_unsorted_link_list_is_refused(catalog):
    edit(catalog, "cqrs", '["clean", "ddd",', '["ddd", "clean",')
    message = refusal(catalog)
    assert "catalog/cqrs.yaml" in message and "$.combines_with" in message


def test_a_non_card_file_is_refused_and_dot_files_are_skipped(catalog):
    (catalog / ".cqrs.yaml.tmp").write_text("not yaml: [", "utf-8")
    assert len(load_from(catalog)) == 18
    (catalog / "notes.txt").write_text("hello", "utf-8")
    assert "catalog/notes.txt" in refusal(catalog)


# --- dangling or one-sided link ----------------------------------------------------


def test_a_link_to_a_missing_card_is_refused_naming_both_cards(catalog):
    edit(catalog, "serverless", 'excludes: []', 'excludes: ["mainframe"]')
    message = refusal(catalog)
    assert "catalog/serverless.yaml" in message and "$.excludes[0]" in message
    assert "serverless" in message and "mainframe" in message


def test_a_one_sided_link_is_refused_naming_both_cards(catalog):
    edit(catalog, "microkernel", '["frontend", "hexagonal"]', '["frontend"]')
    message = refusal(catalog)
    assert "catalog/hexagonal.yaml" in message and "$.combines_with[2]" in message
    assert "hexagonal" in message and "microkernel" in message
    assert "does not list" in message


def test_a_card_that_names_itself_is_refused(catalog):
    edit(catalog, "pipes-and-filters", '["serverless"]', '["pipes-and-filters", "serverless"]')
    message = refusal(catalog)
    assert "catalog/pipes-and-filters.yaml" in message and "names itself" in message


def test_a_card_that_both_combines_with_and_excludes_a_card_is_refused(catalog):
    edit(catalog, "layered", '["ddd", "modular-monolith", "mvc-mvvm"]',
         '["clean", "ddd", "modular-monolith", "mvc-mvvm"]')
    edit(catalog, "clean", '"hexagonal", "microservices",', '"hexagonal", "layered", "microservices",')
    message = refusal(catalog)
    assert "catalog/clean.yaml" in message and "$.excludes" in message
    assert "both combines with and excludes layered" in message


# --- missing wording ----------------------------------------------------------------


def missing_wording(cards, catalog_for) -> list[str]:
    return [
        f"{lang}: {scoring.discriminator_key(card.id, item.id)}"
        for lang in LANGUAGES
        for card in cards
        for item in card.discriminators
        if scoring.discriminator_key(card.id, item.id) not in catalog_for(lang)
    ]


def test_every_discriminator_has_en_and_es_wording():
    assert set(LANGUAGES) >= {"en", "es"}
    assert missing_wording(pattern_cards.load(), catalogs.load) == []


def test_missing_wording_names_the_key():
    card = scoring.Card("event-driven", "Event-Driven", ("event-driven",),
                        discriminators=(scoring.Discriminator("new_question", "integrations"),))
    assert missing_wording((card,), catalogs.load) == [
        f"{lang}: discriminator.event_driven.new_question" for lang in LANGUAGES
    ]
