"""The shipped pattern-card catalog (`archshell/pattern-card/v1`), read from package data.

Cards live in `archshell/catalog/<id>.yaml`, restricted-subset YAML, one card
per file. `load` validates every card against `schemas/pattern-card-v1.json`
plus the checks a schema cannot state, and hands the domain plain
`scoring.Card` data ordered by id in codepoint order. A broken shipped
catalog is an engine defect (`CardCatalogError`), not a host error.
"""

from __future__ import annotations

from decimal import Decimal
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

import archshell
from archshell.adapters import output_schemas
from archshell.adapters.yaml_read import YamlReadError, read
from archshell.domain import messages, scoring

CARDS_DIR = Path(archshell.__file__).resolve().parent / "catalog"
CARD_SCHEMA = "archshell/pattern-card/v1"
CARD_SUFFIX = ".yaml"
SORTED_FIELDS = ("patterns", "combines_with", "excludes")
WEIGHT_RANGE = (Decimal("-1"), Decimal("1"))


class CardCatalogError(LookupError):
    """The shipped card catalog is missing or malformed (an engine defect)."""


def _problem(source: str, path: str, message: str) -> CardCatalogError:
    return CardCatalogError(f"{source}: {path}: {message}")


def _check_card(data: Any, stem: str, source: str) -> None:
    errors = output_schemas.validate(CARD_SCHEMA, data)
    if errors:
        path, message = errors[0]
        raise _problem(source, path, message)
    if data["id"] != stem:
        raise _problem(source, "$.id", f"{data['id']!r} does not match the file stem {stem!r}")
    for name in SORTED_FIELDS:
        if data[name] != sorted(data[name]):
            raise _problem(source, f"$.{name}", "must be sorted in codepoint order")
    seen: set[str] = set()
    for index, discriminator in enumerate(data["discriminators"]):
        key = scoring.discriminator_key(data["id"], discriminator["id"])
        if messages.KEY_PATTERN.fullmatch(key) is None:
            raise _problem(source, f"$.discriminators[{index}].id", f"{key!r} is not a message key")
        if discriminator["id"] in seen:
            raise _problem(
                source, f"$.discriminators[{index}].id",
                f"duplicate discriminator {discriminator['id']!r}",
            )
        seen.add(discriminator["id"])
    for driver, values in data["weights"].items():
        for value, weight in values.items():
            low, high = WEIGHT_RANGE
            if not low <= Decimal(weight) <= high or weight != weight.strip():
                raise _problem(source, f"$.weights.{driver}.{value}", f"{weight!r} is not in -1..1")


def _check_links(documents: dict[str, dict[str, Any]], sources: dict[str, str]) -> None:
    for card_id, data in documents.items():
        source = sources[card_id]
        overlap = sorted(set(data["combines_with"]) & set(data["excludes"]))
        if overlap:
            raise _problem(
                source, "$.excludes", f"{card_id} both combines with and excludes {overlap[0]}"
            )
        for field in ("combines_with", "excludes"):
            for index, target in enumerate(data[field]):
                where = f"$.{field}[{index}]"
                if target == card_id:
                    raise _problem(source, where, f"{card_id} names itself")
                if target not in documents:
                    raise _problem(source, where, f"{card_id} names a missing card {target}")
                if card_id not in documents[target][field]:
                    raise _problem(
                        source, where,
                        f"{card_id} lists {target} but {target} does not list {card_id} back",
                    )


def _card(data: dict[str, Any]) -> scoring.Card:
    weights = MappingProxyType({
        driver: MappingProxyType({value: Decimal(weight) for value, weight in values.items()})
        for driver, values in data["weights"].items()
    })
    return scoring.Card(
        id=data["id"],
        title=data["title"],
        patterns=tuple(data["patterns"]),
        combines_with=tuple(data["combines_with"]),
        excludes=tuple(data["excludes"]),
        discriminators=tuple(
            scoring.Discriminator(item["id"], item["driver"]) for item in data["discriminators"]
        ),
        weights=weights,
    )


def load_from(directory: Path) -> tuple[scoring.Card, ...]:
    """Every card in `directory`, validated, ordered by id in codepoint order.

    Files whose names start with `.` are skipped; any other entry must be a
    `<id>.yaml` card file. Raises `CardCatalogError` naming the file and the
    JSON path (and, for a broken link, both cards).
    """
    try:
        entries = sorted(directory.iterdir(), key=lambda path: path.name)
    except FileNotFoundError:
        raise CardCatalogError(f"no card catalog: {directory}") from None
    documents: dict[str, dict[str, Any]] = {}
    sources: dict[str, str] = {}
    for entry in entries:
        if entry.name.startswith("."):
            continue
        source = f"catalog/{entry.name}"
        if entry.suffix != CARD_SUFFIX or not entry.is_file():
            raise _problem(source, "$", f"not a card file (<id>{CARD_SUFFIX})")
        try:
            data = read(entry)
        except (OSError, YamlReadError) as exc:
            raise _problem(source, "$", str(exc)) from None
        _check_card(data, entry.stem, source)
        documents[entry.stem] = data
        sources[entry.stem] = source
    if not documents:
        raise CardCatalogError(f"the card catalog is empty: {directory}")
    _check_links(documents, sources)
    return tuple(_card(documents[card_id]) for card_id in sorted(documents))


@cache
def load() -> tuple[scoring.Card, ...]:
    """The shipped cards (`archshell/catalog/`), loaded once."""
    return load_from(CARDS_DIR)
