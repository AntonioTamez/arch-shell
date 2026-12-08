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

## Scoring and the proposal policy

`domain/scoring.py` turns the drivers into one proposal and its FR-4
verdict, in `Decimal` only (no float anywhere on the path), so the same
drivers give the same scores, ranking, and verdict on every OS. The model
takes no part.

1. **Score.** A card's score is the sum of the weights its drivers' values
   match, divided by the sum of each weighted driver's largest positive
   weight, clamped to 0..1. An `unknown` (or absent) driver adds 0; a card
   with no positive weight scores 0. For example, Clean (`domain_complexity`
   low -0.3, medium 0.4, high 0.4) scores 1 for `medium` and `high`, and
   the single `clean-screaming` card (`domain_complexity` medium 0.2, `team_size` small 0.1,
   largest positives 0.4 + 0.2) scores 0.5 for `medium` and `small`.
2. **Rank.** By score, highest first; a tie goes to the smaller card id in
   codepoint order.
3. **Combine.** Start from the top card; walk the rest in rank order and add
   each card that also reaches the min score and that every chosen card lists
   in `combines_with`. The proposal's `patterns` are the chosen cards' sorted
   union; its title joins their titles with ` + ` in rank order.
4. **Verdict.** Each FR-4 criterion that fails is named, in this order:
   `score` (the top score is below the min score), `margin` (the top score
   leads the best card left out of the combination, 0 when there is none, by
   less than the min margin), `critical_unknown` (an `unknown` driver is
   critical: re-ranking with some other value of its enum changes the top
   card; an `unknown` no value of which changes it does not block), and
   `excludes` (a card that reaches the min score excludes a chosen card, or
   is excluded by one). An empty verdict is an automatic proposal, shown in
   the `confirm`; any other goes to the discriminating questions.
5. **Questions (FR-3).** While FR-4 fails, the `bootstrap` flow asks about
   one `unknown` driver at a time, at most 5 times (`workflow.MAX_QUESTIONS`),
   and re-scores after each answer. The top two (`scoring.top_two`) are the
   top card and the best card left out of its combination. For each unknown
   driver not asked before, `scoring.separating_driver` re-scores both with
   every value other than `unknown`; its spread is the largest minus the
   smallest `score(top) - score(second)`. A driver separates them only when
   its spread is above 0 and some value puts the second card first; the
   largest spread wins, a tie going to the smaller driver name. With none,
   the questions end.
6. **Choice (FR-5).** Once the questions end with FR-4 still failing, the
   developer chooses between the two candidates (`scoring.candidates`): each
   card of the top two at the head of the greedy combination built over the
   ranking, with its tradeoffs (`scoring.tradeoffs`): every known driver
   whose value adds weight to that card (in favor) or takes weight away
   (against). The choice is written with `decision: human`.

The thresholds default to 0.75 (min score) and 0.15 (min margin). The
optional `archshell/config/v1` fields `proposal_min_score` and
`proposal_min_margin` override them; each is a quoted decimal in 0..1 with at
most 6 decimal places (`proposal_min_score: "0.8"`), and an invalid value is
refused with `invalid_config`.

The questions themselves are driver questions, not the cards'
discriminators: `flow.bootstrap.driver.<driver>.question`, with one label per
value other than `unknown` (`flow.bootstrap.driver.<driver>.<value>`), used
both as the answer options and to name the tradeoffs.

Each discriminator's question lives in the message catalogs as
`discriminator.<card>.<id>`, with any `-` in the card id written `_` (for
example `discriminator.event_driven.many_react_to_one_fact`); every key needs
an `en` and an `es` entry, and a catalog key is used only when a card names it.
