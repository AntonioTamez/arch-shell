# archshell

ArchShell core package: domain, render, ports, adapters, and the `archshell-engine` and `archshell` executables.

## Pattern cards

The launch pattern cards ship inside the package, one restricted-subset YAML
file per card in `archshell/catalog/<id>.yaml` (beside `archshell/schemas/`,
because only the `archshell/` package goes into the wheel). Each card follows
the closed schema `archshell/pattern-card/v1` (`archshell/schemas/pattern-card-v1.json`):

```yaml
schema: "archshell/pattern-card/v1"
id: "cqrs"                       # kebab case, equal to the file stem
title: "CQRS"
patterns: ["cqrs"]               # sorted, unique pattern ids
provenance: "02-ARQUITECTURA/CQRS"   # authoring source; never read at runtime
signals: ["read shapes differ from writes"]       # at least one, English
anti_signals: ["CRUD"]                            # at least one, English
combines_with: ["clean", "ddd"]  # sorted card ids
excludes: []                     # sorted card ids
discriminators:
  - {id: "reads_differ", driver: "read_write_asymmetry"}
weights:                         # driver -> value -> quoted decimal in -1..1
  read_write_asymmetry: {read_heavy: "0.5", balanced: "-0.3"}
```

`adapters/pattern_cards.py` loads the catalog once, ordered by id in codepoint
order, and hands the domain plain `domain.scoring.Card` data (weights as
`Decimal`). Beyond the schema it refuses, with `CardCatalogError` naming the
file and JSON path: a file stem other than `id`; unsorted `patterns`,
`combines_with` or `excludes`; a duplicate discriminator id, or one that does
not form a valid message key; a weight outside -1..1 or with surrounding
whitespace; and a link that
names a missing card, the card itself, a card that does not list it back, or
the same card in both `combines_with` and `excludes`. Weights key only driver
values other than `unknown`.

Each discriminator's question lives in the message catalogs as
`discriminator.<card>.<id>`, with any `-` in the card id written `_` (for
example `discriminator.event_driven.many_react_to_one_fact`); every key needs
an `en` and an `es` entry, and a catalog key is used only when a card names it.
