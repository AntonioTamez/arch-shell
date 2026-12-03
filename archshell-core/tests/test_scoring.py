"""Deterministic scoring and the FR-4 proposal policy (story 2.4) over the
shipped cards (story 2.3) and small synthetic catalogs: the score formula, the
greedy combination, one row per failed criterion, critical unknowns, ties,
determinism, and the config thresholds."""

from __future__ import annotations

import decimal
import json
import random
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

import pytest

import archshell
from archshell.adapters import pattern_cards
from archshell.adapters.layout import InvalidConfig, load_config
from archshell.domain import charter, layout, scoring
from archshell.domain.scoring import Card, Policy

SCHEMAS = Path(archshell.__file__).resolve().parent / "schemas"
CARDS = pattern_cards.load()

# Drivers whose shipped-catalog proposal (Clean + Screaming) passes every
# criterion.
CONFIDENT = {
    "domain_complexity": "medium",
    "audit_needs": "basic",
    "modules": [{"name": "Billing", "capabilities": []}],
}
# Screaming leads with every criterion holding but one: `team_size` is unknown
# and critical (`solo` or `small` would put Layered first, `large` Frontend).
CRITICAL_TEAM_SIZE = {
    "audit_needs": "none",
    "deployment_model": "monolith",
    "domain_complexity": "low",
    "integrations": "none",
    "read_write_asymmetry": "balanced",
    "scale": "small",
}

# A two-driver enum for the synthetic catalogs.
ENUMS = {"a": ("x", "y", "unknown"), "b": ("x", "y", "unknown")}


def card(card_id: str, weights: dict, combines: tuple = (), excludes: tuple = ()) -> Card:
    return Card(
        card_id, card_id.upper(), (card_id,), tuple(sorted(combines)), tuple(sorted(excludes)),
        weights=MappingProxyType({
            driver: MappingProxyType({value: Decimal(w) for value, w in values.items()})
            for driver, values in weights.items()
        }),
    )


def propose(drivers, cards=CARDS, enums=charter.DRIVERS, **options):
    return scoring.propose(drivers, cards, enums, **options)


# --- the score formula -------------------------------------------------------------


WEIGHTED = card("w", {"a": {"x": "0.4", "y": "-0.2"}, "b": {"x": "0.2", "y": "-0.5"}})


@pytest.mark.parametrize(
    ("drivers", "expected"),
    [
        ({"a": "x", "b": "x"}, Decimal("1")),  # 0.6 / (0.4 + 0.2)
        ({"a": "x"}, Decimal("0.4") / Decimal("0.6")),  # an absent driver adds 0
        ({"a": "x", "b": "unknown"}, Decimal("0.4") / Decimal("0.6")),  # so does `unknown`
        ({"a": "y", "b": "x"}, Decimal("0")),  # -0.2 + 0.2
        ({"a": "y", "b": "y"}, Decimal("0")),  # clamped at 0
        ({}, Decimal("0")),
    ],
)
def test_a_score_is_the_matched_weights_over_the_largest_positive_ones(drivers, expected):
    assert scoring.score(WEIGHTED, drivers) == expected


def test_a_card_without_positive_weights_scores_0():
    assert scoring.score(card("n", {}), {"a": "x"}) == 0
    assert scoring.score(card("m", {"a": {"x": "-0.5"}}), {"a": "x"}) == 0


def test_a_score_never_exceeds_1():
    over = card("o", {"a": {"x": "1", "y": "0.5"}})
    assert scoring.score(over, {"a": "x"}) == 1
    assert scoring.score(over, {"a": "y"}) == Decimal("0.5")


# --- the FR-4 table: one row per criterion failing alone --------------------------


P = card("p", {"a": {"x": "1"}})


@pytest.mark.parametrize(
    ("cards", "drivers", "proposed", "failed"),
    [
        # Clear proposal: one card passes all four criteria.
        ((P, card("r", {"b": {"x": "1"}})), {"a": "x", "b": "y"}, ("p",), ()),
        # Combination: two cards reach the min score and list each other.
        (
            (card("p", {"a": {"x": "1"}}, combines=("r",)),
             card("r", {"a": {"x": "1"}}, combines=("p",))),
            {"a": "x", "b": "x"}, ("p", "r"), (),
        ),
        # Low score: the top card scores 0.5 < 0.75.
        ((card("p", {"a": {"x": "0.5", "y": "1"}}), card("r", {})), {"a": "x", "b": "x"},
         ("p",), ("score",)),
        # Small margin: 1 against 0.9, which does not combine.
        ((P, card("r", {"a": {"x": "0.9", "y": "1"}})), {"a": "x", "b": "x"},
         ("p",), ("margin",)),
        # Critical unknown: `b: y` would put `o` first (a tie at 1, and "o" < "p").
        ((P, card("o", {"b": {"y": "1"}})), {"a": "x"}, ("p",), ("critical_unknown",)),
        # Non-critical unknown: `b: y` ties `q` at 1, but "p" < "q" keeps the top.
        ((P, card("q", {"b": {"y": "1"}})), {"a": "x"}, ("p",), ()),
        # Excludes conflict: `r` reaches the min score but excludes `p`.
        (
            (card("p", {"a": {"x": "1"}}, excludes=("r",)),
             card("r", {"a": {"x": "0.8", "y": "1"}}, excludes=("p",))),
            {"a": "x", "b": "x"}, ("p",), ("excludes",),
        ),
        # Excludes conflict with a card chosen later: `b` is walked (and left
        # out) before `c` joins, and `c` excludes it.
        (
            (card("a", {"a": {"x": "1"}}, combines=("c",)),
             card("b", {"a": {"x": "0.8", "y": "1"}}, excludes=("c",)),
             card("c", {"a": {"x": "0.79", "y": "1"}}, combines=("a",), excludes=("b",))),
            {"a": "x", "b": "x"}, ("a", "c"), ("excludes",),
        ),
    ],
)
def test_fr4_table(cards, drivers, proposed, failed):
    proposal = propose(drivers, cards, ENUMS)
    assert (proposal.cards, proposal.failed) == (proposed, failed)
    assert proposal.automatic is (failed == ())
    assert all(isinstance(value, Decimal) for _, value in proposal.scores)


def test_a_combination_is_the_sorted_union_titled_in_rank_order():
    cards = (
        card("z", {"a": {"x": "1"}}, combines=("b2", "m")),
        card("m", {"a": {"x": "0.9", "y": "1"}}, combines=("b2", "z")),
        card("b2", {"a": {"x": "0.8", "y": "1"}}, combines=("m", "z")),
    )
    proposal = propose({"a": "x", "b": "x"}, cards, ENUMS)
    assert proposal.card == "z"
    assert proposal.cards == ("z", "m", "b2")
    assert proposal.title == "Z + M + B2"
    assert proposal.patterns == ("b2", "m", "z")


def test_a_card_joins_only_when_every_chosen_card_lists_it():
    cards = (
        card("p", {"a": {"x": "1"}}, combines=("q", "r")),
        card("q", {"a": {"x": "1"}}, combines=("p",)),
        card("r", {"a": {"x": "1"}}, combines=("p",)),  # `q` does not list `r`
    )
    proposal = propose({"a": "x", "b": "x"}, cards, ENUMS)
    assert proposal.cards == ("p", "q")
    assert proposal.failed == ("margin",)  # `r`, left out, also scores 1


def test_every_failed_criterion_is_named_in_order():
    proposal = propose({}, (P, card("o", {"b": {"y": "1"}})), ENUMS)
    assert proposal.failed == ("score", "margin", "critical_unknown")


def test_policy_thresholds_change_the_verdict():
    cards = (P, card("r", {"a": {"x": "0.9", "y": "1"}}))
    drivers = {"a": "x", "b": "x"}
    assert propose(drivers, cards, ENUMS).failed == ("margin",)
    loose = Policy(Decimal("0.75"), Decimal("0.1"))
    assert propose(drivers, cards, ENUMS, policy=loose).failed == ()
    strict = Policy(Decimal("1.0"), Decimal("0.1"))
    low = (card("p", {"a": {"x": "0.95", "y": "1"}}),)
    assert propose(drivers, low, ENUMS, policy=strict).failed == ("score",)


# --- the shipped catalog ------------------------------------------------------------


def test_confident_drivers_propose_clean_with_screaming():
    proposal = propose(CONFIDENT)
    assert proposal.cards == ("clean", "screaming")
    assert proposal.title == "Clean + Screaming"
    assert proposal.patterns == ("clean", "screaming")
    assert proposal.failed == ()
    # Five drivers are unknown, but none is critical: Clean wins every tie at 1.
    assert scoring.critical_drivers(CONFIDENT, CARDS, charter.DRIVERS) == ()


def test_no_established_driver_gives_no_confident_proposal():
    proposal = propose({"modules": CONFIDENT["modules"]})
    assert proposal.failed == ("score", "margin", "critical_unknown")


def test_a_critical_unknown_on_the_shipped_catalog():
    drivers = CRITICAL_TEAM_SIZE
    assert propose(drivers).failed == ("critical_unknown",)
    assert scoring.critical_drivers(drivers, CARDS, charter.DRIVERS) == ("team_size",)


def test_the_ranking_is_pinned_for_every_os():
    """The same drivers give these exact scores and this ranking on Windows,
    Linux, and macOS (CI runs this on all three)."""
    ranked = [(card.id, value) for value, card in scoring.rank(CONFIDENT, CARDS)][:5]
    assert ranked == [
        ("clean", Decimal("1")),
        ("screaming", Decimal("1")),
        ("modular-monolith", Decimal("0.3") / Decimal("0.8")),
        ("clean-screaming", Decimal("0.2") / Decimal("0.6")),
        ("vertical-slice", Decimal("0.2") / Decimal("0.6")),
    ]


def test_a_low_global_decimal_precision_does_not_change_the_ranking():
    expected = scoring.rank(CONFIDENT, CARDS)
    ties = (Card("b", "B", ("screaming",)), Card("a", "A", ("clean",)))
    close = lambda card, drivers: Decimal("0.123456") if card.id == "b" else Decimal("0.123455")  # noqa: E731
    with decimal.localcontext() as ctx:
        ctx.prec = 2
        assert scoring.rank(CONFIDENT, CARDS) == expected
        assert propose(CONFIDENT) == propose(CONFIDENT)
        assert [c.id for _, c in scoring.rank({}, ties, close)] == ["b", "a"]


def test_same_drivers_give_the_same_ranking_and_verdict_in_any_card_order():
    expected = propose(CONFIDENT)
    shuffled = list(CARDS)
    rng = random.Random(24)
    for _ in range(10):
        rng.shuffle(shuffled)
        again = propose(json.loads(json.dumps(CONFIDENT)), tuple(shuffled))
        assert again == expected


def test_scores_are_reported_by_card_id():
    scores = propose(CONFIDENT).scores
    assert [card_id for card_id, _ in scores] == sorted(card.id for card in CARDS)
    assert dict(scores) == {c.id: scoring.score(c, CONFIDENT) for c in CARDS}


def test_a_tie_goes_to_the_smaller_card_id_in_codepoint_order():
    cards = (Card("b", "B", ("screaming",)), Card("B", "Upper", ("clean",)),
             Card("a", "A", ("clean",)))
    tie = lambda card, drivers: Decimal("1")  # noqa: E731
    assert propose({}, cards, ENUMS, score=tie).card == "B"  # U+0042 sorts before "a"
    assert propose({}, tuple(reversed(cards)), ENUMS, score=tie).card == "B"


def test_a_card_must_score_a_decimal():
    with pytest.raises(TypeError):
        propose({}, (Card("x", "X", ("clean",)),), ENUMS, score=lambda card, drivers: 1.0)
    with pytest.raises(ValueError):
        propose({}, (), ENUMS)


def test_no_float_reaches_a_score():
    for c in CARDS:
        for values in c.weights.values():
            assert all(isinstance(weight, Decimal) for weight in values.values())
        assert isinstance(scoring.score(c, CONFIDENT), Decimal)


# --- config thresholds ---------------------------------------------------------------


def write_config(root: Path, text: str) -> None:
    path = root / ".archshell" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def test_the_shipped_defaults_apply_without_config_fields(tmp_path):
    assert load_config(tmp_path).policy == scoring.DEFAULT_POLICY
    write_config(tmp_path, 'schema: "archshell/config/v1"\nmax_retries: 2\n')
    assert load_config(tmp_path).policy == Policy(Decimal("0.75"), Decimal("0.15"))
    # The bootstrap config document is unchanged: the fields are optional.
    assert [key for key, _ in layout.default_config()] == ["schema", "max_retries"]


def test_config_fields_override_the_thresholds(tmp_path):
    write_config(
        tmp_path,
        'schema: "archshell/config/v1"\nproposal_min_score: "0.6"\nproposal_min_margin: "0"\n',
    )
    policy = load_config(tmp_path).policy
    assert policy == Policy(Decimal("0.6"), Decimal("0"))
    cards = (P, card("r", {"a": {"x": "0.9", "y": "1"}}))
    assert propose({"a": "x", "b": "x"}, cards, ENUMS, policy=policy).failed == ()


@pytest.mark.parametrize(
    "value", ["0.75", '"1.5"', '"-0.1"', '".5"', '"0.5 "', '"1.01"', '"0.1234567"', '"abc"']
)
def test_an_invalid_threshold_is_refused(tmp_path, value):
    write_config(tmp_path, f'schema: "archshell/config/v1"\nproposal_min_score: {value}\n')
    with pytest.raises(InvalidConfig):
        load_config(tmp_path)


# --- schemas and kept proposals ---------------------------------------------------


def test_schemas_hold_the_domain_driver_enums():
    for name in ("drivers-v1.json", "charter-v1.json"):
        schema = json.loads((SCHEMAS / name).read_bytes().decode("utf-8"))
        properties = schema["properties"]
        drivers = properties if name == "drivers-v1.json" else properties["drivers"]["properties"]
        found = {key: tuple(value["enum"]) for key, value in drivers.items() if key != "modules"}
        assert found == charter.DRIVERS, name
        assert all("unknown" in values for values in found.values())


def test_every_card_pattern_is_a_charter_pattern():
    schema = json.loads((SCHEMAS / "charter-v1.json").read_bytes().decode("utf-8"))
    allowed = set(schema["properties"]["patterns"]["items"]["enum"])
    assert {p for card in CARDS for p in card.patterns} == allowed


def test_a_kept_proposal_reads_back_as_shown_without_scores():
    proposal = propose(CONFIDENT)
    kept = json.loads(json.dumps(scoring.as_result(proposal)))
    assert kept == {
        "card": "clean", "cards": ["clean", "screaming"],
        "title": "Clean + Screaming", "patterns": ["clean", "screaming"],
        "failed": [],
    }
    back = scoring.from_result(kept)
    assert back == scoring.Proposal(
        proposal.card, proposal.title, proposal.patterns, (), proposal.cards, ()
    )
    assert scoring.is_automatic(kept)
    assert not scoring.is_automatic({**kept, "failed": ["margin"]})


def test_a_proposal_kept_before_verdicts_reads_back_as_its_one_card():
    kept = {"card": "clean-screaming", "title": "Clean + Screaming",
            "patterns": ["clean", "screaming"]}
    back = scoring.from_result(kept)
    assert (back.cards, back.failed, back.automatic) == (("clean-screaming",), (), True)
