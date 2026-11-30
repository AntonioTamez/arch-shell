"""Pattern cards and provisional scoring: drivers -> one proposal.

Pure (AD-4), `Decimal` only. A `Card` is plain data: the engine shell loads
the shipped `archshell/pattern-card/v1` catalog (`adapters.pattern_cards`)
and hands the cards in; the domain never reads files. Scoring is still the
story 2.1 tracer rule (`provisional_score`); story 2.4 replaces it with the
cards' weights. Ties break by card id in codepoint order, so the same drivers
always give the same proposal.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType
from typing import Any

# A driver-establishing request needs at least this many business modules for
# the module-per-folder (Screaming) layout to pay off.
SCREAMING_MIN_MODULES = 2

DISCRIMINATOR_PREFIX = "discriminator"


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
class Proposal:
    card: str
    title: str
    patterns: tuple[str, ...]
    scores: tuple[tuple[str, Decimal], ...]


def discriminator_key(card_id: str, discriminator_id: str) -> str:
    """The message key of a card's discriminator question (`-` becomes `_`,
    as catalog keys allow no `-`)."""
    return f"{DISCRIMINATOR_PREFIX}.{card_id.replace('-', '_')}.{discriminator_id}"


def as_result(proposal: Proposal) -> dict[str, Any]:
    """The proposal as kept in cursor state (JSON data; scores are not kept)."""
    return {"card": proposal.card, "title": proposal.title, "patterns": list(proposal.patterns)}


def from_result(result: Mapping[str, Any]) -> Proposal:
    """A proposal kept with `as_result`, as it was scored and shown."""
    return Proposal(result["card"], result["title"], tuple(result["patterns"]), ())


def _module_count(drivers: Mapping[str, Any]) -> int:
    modules = drivers.get("modules")
    return len(modules) if isinstance(modules, list) else 0


def provisional_score(card: Card, drivers: Mapping[str, Any]) -> Decimal:
    """The story 2.1 tracer rule: Clean + Screaming scores 1 when the drivers
    name two or more modules (else 0), Clean 0.5, every other card 0."""
    if card.id == "clean-screaming":
        return Decimal("1") if _module_count(drivers) >= SCREAMING_MIN_MODULES else Decimal("0")
    if card.id == "clean":
        return Decimal("0.5")
    return Decimal("0")


Scorer = Callable[[Card, Mapping[str, Any]], Decimal]


def propose(
    drivers: Mapping[str, Any], cards: Sequence[Card], score: Scorer = provisional_score
) -> Proposal:
    """The highest-scoring card; a tie goes to the smaller card id (codepoints)."""
    if not cards:
        raise ValueError("no pattern cards to score")
    scored = [(score(card, drivers), card) for card in cards]
    for value, card in scored:
        if not isinstance(value, Decimal):
            raise TypeError(f"card {card.id} scored a {type(value).__name__}, not a Decimal")
    scored.sort(key=lambda pair: (-pair[0], pair[1].id))
    best = scored[0][1]
    scores = tuple(sorted((card.id, value) for value, card in scored))
    return Proposal(best.id, best.title, best.patterns, scores)
