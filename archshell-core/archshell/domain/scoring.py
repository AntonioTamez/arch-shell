"""Pattern cards and deterministic scoring: drivers -> one proposal and its verdict.

Pure (AD-4), `Decimal` only: no float anywhere on the path. A `Card` is plain
data: the engine shell loads the shipped `archshell/pattern-card/v1` catalog
(`adapters.pattern_cards`) and hands the cards in; the domain never reads
files. The model takes no part in scoring (FR-2).

Order of evaluation: score every card (`score`) -> rank by `(-score, id)`, so
a tie goes to the smaller card id in codepoint order -> build the combination
greedily from the top card (`combination`) -> the FR-4 verdict (`verdict`):
every criterion that fails, empty when the proposal is automatic.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Context, Decimal
from types import MappingProxyType
from typing import Any

DISCRIMINATOR_PREFIX = "discriminator"

UNKNOWN = "unknown"

# The FR-4 criteria a verdict names when they fail, in this order.
SCORE = "score"
MARGIN = "margin"
CRITICAL_UNKNOWN = "critical_unknown"
EXCLUDES = "excludes"
CRITERIA = (SCORE, MARGIN, CRITICAL_UNKNOWN, EXCLUDES)

ZERO = Decimal("0")
ONE = Decimal("1")

# A fixed arithmetic context, so no process-wide `decimal` setting can change
# a score: the same drivers give the same scores on every OS.
_CONTEXT = Context(prec=28, rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True)
class Discriminator:
    """A question that tells the card apart, about the driver it is closest to."""

    id: str
    driver: str


@dataclass(frozen=True)
class Card:
    """A pattern card: the patterns it proposes, its links, and its weights.

    `weights` maps a driver to its values' weights in -1..1 (only values other
    than `unknown`). `combines_with` and `excludes` are sorted card ids.
    """

    id: str
    title: str
    patterns: tuple[str, ...]
    combines_with: tuple[str, ...] = ()
    excludes: tuple[str, ...] = ()
    discriminators: tuple[Discriminator, ...] = ()
    weights: Mapping[str, Mapping[str, Decimal]] = field(
        default_factory=lambda: MappingProxyType({})
    )


@dataclass(frozen=True)
class Policy:
    """The FR-4 thresholds: the top score must reach `min_score`, and beat the
    best card left out of the combination by at least `min_margin`."""

    min_score: Decimal
    min_margin: Decimal


DEFAULT_MIN_SCORE = Decimal("0.75")
DEFAULT_MIN_MARGIN = Decimal("0.15")
DEFAULT_POLICY = Policy(DEFAULT_MIN_SCORE, DEFAULT_MIN_MARGIN)


@dataclass(frozen=True)
class Proposal:
    """The proposed combination. `card` is the top card's id and `cards` every
    card in the combination in rank order; `patterns` is their sorted union and
    `title` their titles joined with ` + ` in rank order. `failed` names the
    FR-4 criteria that fail (`CRITERIA` order), empty when it is automatic.
    `scores` are every card's score by card id (not kept in state)."""

    card: str
    title: str
    patterns: tuple[str, ...]
    scores: tuple[tuple[str, Decimal], ...]
    cards: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()

    @property
    def automatic(self) -> bool:
        """True when every FR-4 criterion holds: the proposal goes to the confirm."""
        return not self.failed


def discriminator_key(card_id: str, discriminator_id: str) -> str:
    """The message key of a card's discriminator question (`-` becomes `_`,
    as catalog keys allow no `-`)."""
    return f"{DISCRIMINATOR_PREFIX}.{card_id.replace('-', '_')}.{discriminator_id}"


def as_result(proposal: Proposal) -> dict[str, Any]:
    """The proposal as kept in cursor state (JSON data; scores are not kept)."""
    return {
        "card": proposal.card,
        "cards": list(proposal.cards),
        "title": proposal.title,
        "patterns": list(proposal.patterns),
        "failed": list(proposal.failed),
    }


def from_result(result: Mapping[str, Any]) -> Proposal:
    """A proposal kept with `as_result`, as it was scored and shown. A proposal
    kept before combinations and verdicts (no `cards`, no `failed`) is its one
    card, accepted as shown."""
    return Proposal(
        result["card"],
        result["title"],
        tuple(result["patterns"]),
        (),
        tuple(result.get("cards", (result["card"],))),
        tuple(result.get("failed", ())),
    )


def is_automatic(result: Any) -> bool:
    """True when a proposal kept with `as_result` fails no FR-4 criterion."""
    return isinstance(result, Mapping) and not result.get("failed")


def _value(drivers: Mapping[str, Any], driver: str) -> Any:
    return drivers.get(driver, UNKNOWN)


def score(card: Card, drivers: Mapping[str, Any]) -> Decimal:
    """The card's score in 0..1: the sum of the weights its drivers' values
    match, divided by the sum of each weighted driver's largest positive
    weight, clamped to 0..1. An `unknown` (or absent) driver adds 0; a card
    with no positive weight scores 0."""
    matched = ZERO
    best = ZERO
    for driver, values in card.weights.items():
        best = _CONTEXT.add(best, max((w for w in values.values() if w > ZERO), default=ZERO))
        value = _value(drivers, driver)
        if value != UNKNOWN and value in values:
            matched = _CONTEXT.add(matched, values[value])
    if best == ZERO or matched <= ZERO:
        return ZERO
    return min(_CONTEXT.divide(matched, best), ONE)


Scorer = Callable[[Card, Mapping[str, Any]], Decimal]


def rank(
    drivers: Mapping[str, Any], cards: Sequence[Card], scorer: Scorer = score
) -> list[tuple[Decimal, Card]]:
    """Every card with its score, best first; a tie goes to the smaller card
    id in codepoint order."""
    if not cards:
        raise ValueError("no pattern cards to score")
    scored = [(scorer(card, drivers), card) for card in cards]
    for value, card in scored:
        if not isinstance(value, Decimal):
            raise TypeError(f"card {card.id} scored a {type(value).__name__}, not a Decimal")
    # Two stable sorts and no arithmetic (Decimal comparison is exact), so no
    # `decimal` context setting can reorder the ranking.
    scored.sort(key=lambda pair: pair[1].id)
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored


@dataclass(frozen=True)
class Combination:
    """The greedy combination over a ranking: the chosen cards in rank order,
    the best score among the cards left out (0 when none is), and whether a
    card that reached the min score excludes a chosen card."""

    chosen: tuple[Card, ...]
    runner_up: Decimal
    conflict: bool


def combination(ranked: Sequence[tuple[Decimal, Card]], min_score: Decimal) -> Combination:
    """Start from the top card; walk the rest in rank order and add each card
    that also reaches `min_score` and that every chosen card lists in
    `combines_with`. A left-out card that reaches `min_score` but excludes a
    card of the final combination (or is excluded by one) is the excludes
    conflict, checked once the walk is over so a card chosen later counts."""
    chosen = [ranked[0][1]]
    left_out: list[tuple[Decimal, Card]] = []
    for value, card in ranked[1:]:
        if value >= min_score and all(card.id in c.combines_with for c in chosen):
            chosen.append(card)
        else:
            left_out.append((value, card))
    conflict = any(
        value >= min_score and (c.id in card.excludes or card.id in c.excludes)
        for value, card in left_out
        for c in chosen
    )
    runner_up = max((value for value, _ in left_out), default=ZERO)
    return Combination(tuple(chosen), runner_up, conflict)


def critical_drivers(
    drivers: Mapping[str, Any],
    cards: Sequence[Card],
    enums: Mapping[str, Sequence[str]],
    scorer: Scorer = score,
) -> tuple[str, ...]:
    """The `unknown` (or absent) drivers for which some value of their enum,
    other than `unknown`, changes the top card: each is re-ranked with every
    such value (PRD glossary, FR-4). Sorted by driver name."""
    top = rank(drivers, cards, scorer)[0][1].id
    critical = []
    for driver in sorted(enums):
        if _value(drivers, driver) != UNKNOWN:
            continue
        for value in enums[driver]:
            if value == UNKNOWN:
                continue
            if rank({**drivers, driver: value}, cards, scorer)[0][1].id != top:
                critical.append(driver)
                break
    return tuple(critical)


def top_two(
    drivers: Mapping[str, Any],
    cards: Sequence[Card],
    policy: Policy = DEFAULT_POLICY,
    scorer: Scorer = score,
) -> tuple[Card, Card]:
    """The two cards a proposal that fails FR-4 hesitates between: the top
    card, and the best card left out of its combination (the card the FR-4
    margin is measured against; the second card in rank order when the
    combination leaves none out)."""
    ranked = rank(drivers, cards, scorer)
    if len(ranked) < 2:
        raise ValueError("fewer than two pattern cards to choose between")
    combo = combination(ranked, policy.min_score)
    chosen = {card.id for card in combo.chosen}
    second = next((card for _, card in ranked if card.id not in chosen), ranked[1][1])
    return ranked[0][1], second


def _ahead(first: Card, second: Card, drivers: Mapping[str, Any], scorer: Scorer) -> bool:
    """True when `first` ranks before `second` for `drivers` (`rank` order)."""
    a, b = scorer(first, drivers), scorer(second, drivers)
    return a > b or (a == b and first.id < second.id)


def separating_driver(
    drivers: Mapping[str, Any],
    cards: Sequence[Card],
    enums: Mapping[str, Sequence[str]],
    scorer: Scorer = score,
    policy: Policy = DEFAULT_POLICY,
) -> str | None:
    """The `unknown` (or absent) driver of `enums` that best separates the
    two cards of `top_two`, or None when no driver separates them.

    Each such driver is re-scored with every value of its enum other than
    `unknown`; its spread is the largest minus the smallest `score(A) -
    score(B)` over those values. A driver separates the two only when its
    spread is above 0 and some value puts B before A (its resolution can
    change their order). The largest spread wins; a tie goes to the smaller
    driver name."""
    first, second = top_two(drivers, cards, policy, scorer)
    best: tuple[Decimal, str] | None = None
    for driver in sorted(enums):
        if _value(drivers, driver) != UNKNOWN:
            continue
        diffs = []
        flips = False
        for value in enums[driver]:
            if value == UNKNOWN:
                continue
            resolved = {**drivers, driver: value}
            diffs.append(
                _CONTEXT.subtract(scorer(first, resolved), scorer(second, resolved))
            )
            flips = flips or _ahead(second, first, resolved, scorer)
        if not diffs or not flips:
            continue
        spread = _CONTEXT.subtract(max(diffs), min(diffs))
        if spread > ZERO and (best is None or spread > best[0]):
            best = (spread, driver)
    return None if best is None else best[1]


# A tradeoff's sign: the known driver's value adds weight to the card, or takes it away.
FAVORS = 1
AGAINST = -1


@dataclass(frozen=True)
class Candidate:
    """One side of the human choice (FR-5): a card at the head of the greedy
    combination built over the ranking, and the tradeoffs of that card, each
    `(driver, value, sign)` for a known driver whose value weighs on it, by
    driver name."""

    card: str
    title: str
    patterns: tuple[str, ...]
    cards: tuple[str, ...]
    tradeoffs: tuple[tuple[str, str, int], ...]

    def side(self, sign: int) -> tuple[tuple[str, str], ...]:
        """The `(driver, value)` tradeoffs of one sign (`FAVORS`, `AGAINST`)."""
        return tuple((driver, value) for driver, value, s in self.tradeoffs if s == sign)


def tradeoffs(card: Card, drivers: Mapping[str, Any]) -> tuple[tuple[str, str, int], ...]:
    """`(driver, value, sign)` for each known driver whose value adds weight to
    the card (`FAVORS`) or takes weight away (`AGAINST`), by driver name. A
    zero weight, an unweighted value, and an `unknown` driver are left out."""
    found = []
    for driver in sorted(card.weights):
        value = _value(drivers, driver)
        weight = card.weights[driver].get(value) if value != UNKNOWN else None
        if weight is None or weight == ZERO:
            continue
        found.append((driver, value, FAVORS if weight > ZERO else AGAINST))
    return tuple(found)


def candidates(
    drivers: Mapping[str, Any],
    cards: Sequence[Card],
    policy: Policy = DEFAULT_POLICY,
    scorer: Scorer = score,
) -> tuple[Candidate, Candidate]:
    """The two candidates of the human choice: each card of `top_two` with
    the combination the greedy rule builds with that card at the head."""
    ranked = rank(drivers, cards, scorer)
    found = []
    for head in top_two(drivers, cards, policy, scorer):
        reordered = [pair for pair in ranked if pair[1] is head]
        reordered += [pair for pair in ranked if pair[1] is not head]
        chosen = combination(reordered, policy.min_score).chosen
        found.append(Candidate(
            card=head.id,
            title=" + ".join(card.title for card in chosen),
            patterns=tuple(sorted({p for card in chosen for p in card.patterns})),
            cards=tuple(card.id for card in chosen),
            tradeoffs=tradeoffs(head, drivers),
        ))
    first, second = found
    # The developer picks a candidate by its title, and the pick is written
    # by its patterns: two candidates alike in either cannot be told apart.
    if first.patterns == second.patterns or first.title == second.title:
        raise ValueError(
            f"candidates {first.card!r} and {second.card!r} share their patterns or title"
        )
    return first, second


def propose(
    drivers: Mapping[str, Any],
    cards: Sequence[Card],
    enums: Mapping[str, Sequence[str]],
    policy: Policy = DEFAULT_POLICY,
    score: Scorer = score,
) -> Proposal:
    """The proposed combination for `drivers` and its FR-4 verdict.

    `enums` are every driver's values (`charter.DRIVERS`), enumerated by the
    critical-driver check. `score` is injectable for tests.
    """
    ranked = rank(drivers, cards, score)
    top_score, top = ranked[0]
    combo = combination(ranked, policy.min_score)
    failed = []
    if top_score < policy.min_score:
        failed.append(SCORE)
    if _CONTEXT.subtract(top_score, combo.runner_up) < policy.min_margin:
        failed.append(MARGIN)
    if critical_drivers(drivers, cards, enums, score):
        failed.append(CRITICAL_UNKNOWN)
    if combo.conflict:
        failed.append(EXCLUDES)
    chosen = combo.chosen
    return Proposal(
        card=top.id,
        title=" + ".join(card.title for card in chosen),
        patterns=tuple(sorted({p for card in chosen for p in card.patterns})),
        scores=tuple(sorted((card.id, value) for value, card in ranked)),
        cards=tuple(card.id for card in chosen),
        failed=tuple(failed),
    )
