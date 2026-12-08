"""Pure cursor transitions for the `next`/`submit` loop.

(state, submission, fresh ids) -> new state + next action, or a typed refusal.
No IO, clock, randomness, or environment (AD-4): the adapter reads and writes
state and supplies fresh ids.
"""

from __future__ import annotations

import hmac
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from archshell.domain.actions import (
    Action,
    ActionError,
    Ask,
    Confirm,
    Done,
    InstructAgent,
    LlmTask,
    Report,
    action_from_message,
)
from archshell.domain import charter, scoring
from archshell.domain.layout import DEFAULT_MAX_RETRIES, PROMPTS_DIR
from archshell.domain.messages import DEFAULT_LANG, LANGUAGES, Message, Renderer, msg

STATE_SCHEMA = "archshell/state/v1"
STATE_FIELDS = frozenset(
    {"schema", "feature", "flow", "step", "revision", "action", "attempts", "errors", "lang"}
)
# `results` (the kept results of earlier steps) is optional (AD-11): it is
# written only once a step has kept one, and a state without it has none.
RESULTS_FIELD = "results"
# Older state shapes, read with defaults: before message catalogs (no `lang`),
# and before retries (no `attempts`/`errors`, and no `lang` either).
PRE_CATALOG_STATE_FIELDS = STATE_FIELDS - {"lang"}
PRE_RETRY_STATE_FIELDS = STATE_FIELDS - {"attempts", "errors", "lang"}
SUBMIT_SCHEMA = "archshell/submit/v1"
HUMAN_SOURCE = "human_ui"
SUBMIT_FIELDS = frozenset(
    {"schema", "feature", "action_id", "revision", "nonce", "source", "result"}
)

SLUG_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
SLUG_MAX_LENGTH = 64

# An action id names its `llm_task` prompt file (`prompt_file_for`).
ACTION_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,127}")

# Schema errors kept in state, retry prompts, and `invalid_output` details.
MAX_REPORTED_ERRORS = 10
MAX_ERROR_MESSAGE_LENGTH = 200

# (schema id, result) -> schema errors as (path, message); empty when valid.
# Supplied by an adapter, so the domain stays free of files and libraries.
OutputValidator = Callable[[str, Any], Sequence[tuple[str, str]]]
# An `llm_task` result -> (the value its `text` parses to, errors); errors are
# empty when it parses. Supplied by the engine for `json_text` steps.
TextDecoder = Callable[[Any], tuple[Any, Sequence[tuple[str, str]]]]

# The kept results of earlier steps, by step name (`Step.name`).
Results = Mapping[str, Any]
NO_RESULTS: Results = MappingProxyType({})


def is_valid_slug(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= SLUG_MAX_LENGTH
        and SLUG_PATTERN.fullmatch(value) is not None
    )


@dataclass(frozen=True)
class FreshIds:
    """Ids minted by an adapter for the action a transition may issue."""

    action_id: str
    nonce: str


@dataclass(frozen=True)
class Step:
    """One flow step. `text` is the prompt itself for an `llm_task` (written to
    the prompt file, never localized) and a catalog message key for every other
    type; `header` and `options` (`ask`/`confirm` only) are catalog keys too."""

    type: str
    text: str
    # `ask`/`confirm` only: engine-written question header and option labels.
    header: str = ""
    options: tuple[str, ...] = ()
    # `llm_task` only: the core schema id its result must match.
    output_schema: str = ""
    # A named step keeps its accepted result in state under this name, for the
    # steps after it; branches (`branches`, `on_decline`) go to a step by name.
    name: str = ""
    # The catalog args of the step's main text (question, instruction, or
    # summary), built from the earlier results. An arg that is a `Message` is
    # rendered in the same language; a tuple of messages, each rendered and
    # joined with `, `.
    args: Callable[[Results], Mapping[str, Any]] | None = None
    # `llm_task` only: the prompt built from the earlier results, instead of `text`.
    prompt: Callable[[Results], str] | None = None
    # `llm_task` only: the result's `text` is JSON; its parsed value is what the
    # output schema checks and what the step keeps.
    json_text: bool = False
    # `llm_task` only: checks of the (parsed) result the schema cannot state.
    check: Callable[[Any], Sequence[tuple[str, str]]] | None = None
    # `confirm` only: the step a `{"confirmed": false}` goes to. Empty: the
    # flow's generic declined report (`DECLINED`), which writes nothing.
    on_decline: str = ""
    # The step's branch on its kept value (for a `json_text` step, the parsed
    # value; with `branch_on`, that kept result instead): (predicate, step
    # name) pairs, the first that holds names the next step; when none holds,
    # the next step in order. Every target is a later step of the same flow
    # with no step that keeps a result before it (`flow_problems`).
    branches: tuple[tuple[Callable[[Any], bool], str], ...] = ()
    # The name of a result this step keeps (its own name or one of its
    # `derives`) whose value the `branches` predicates read. Empty: the step's
    # own value.
    branch_on: str = ""
    # Issuing this step hands the engine shell this effect (built from the
    # earlier results) to execute before the new state is written.
    effect: Callable[[Results], Any] | None = None
    # Further results kept when this step's result is accepted, each built
    # from the results kept so far (this step's own included, and the derives
    # listed before it), the pattern cards, and the proposal policy the engine
    # shell loaded (`on_submit(cards=..., policy=...)`): (name, builder) pairs.
    # A later step may derive a name an earlier step derived; the newer value
    # replaces it.
    derives: tuple[
        tuple[str, Callable[[Results, Sequence[scoring.Card], scoring.Policy], Any]], ...
    ] = ()
    # `ask` only: the options built from the earlier results, as (label
    # message, kept value) pairs; they replace `options`. The answer must be
    # one of the labels as issued, else it is refused with `invalid_output`,
    # and the step keeps the label's value instead of the `{"answer"}` object.
    choices: Callable[[Results], Sequence[tuple[Message, Any]]] | None = None
    # A repeating step may name itself as a branch target: its kept result
    # is the list of its values, one more per pass, oldest first.
    repeats: bool = False

    def prompt_text(self, results: Results) -> str:
        """An `llm_task`'s prompt: built from the results, else `text` itself."""
        return self.prompt(results) if self.prompt is not None else self.text

    def kept_names(self) -> tuple[str, ...]:
        """The results names this step adds once its result is accepted. A
        terminal step is never submitted, so it keeps nothing: its name is
        only a branch target."""
        if self.type in TERMINAL_STEP_TYPES:
            return ()
        return ((self.name,) if self.name else ()) + tuple(name for name, _ in self.derives)


LLM_TEXT_SCHEMA = "archshell/llm-text/v1"

# `done` and `report` are terminal (AD-2).
TERMINAL_STEP_TYPES = frozenset({"done", "report"})

_PROBE_TASK = Step(
    "llm_task",
    "Probe: reply with one short sentence confirming you received this task.",
    output_schema=LLM_TEXT_SCHEMA,
)

def _request(results: Results) -> str:
    return results["request"]["answer"]


# At most this many discriminating questions per selection (FR-3).
MAX_QUESTIONS = 5


def driver_question_key(driver: str) -> str:
    """The catalog key of the question about `driver` (`charter.DRIVERS`)."""
    return f"flow.bootstrap.driver.{driver}.question"


def driver_value_key(driver: str, value: str) -> str:
    """The catalog key of the label of one of `driver`'s values (not `unknown`)."""
    return f"flow.bootstrap.driver.{driver}.{value}"


def _answers(results: Results) -> Sequence[Mapping[str, str]]:
    """The answered questions, oldest first: none before the first one."""
    return results.get("questions", ())


def _drivers(results: Results) -> dict[str, Any]:
    """The accepted drivers with each answered question applied: an answer
    sets its driver, and "not sure" leaves it `unknown`."""
    drivers = dict(results["drivers"])
    for answer in _answers(results):
        if answer["value"] != charter.UNKNOWN:
            drivers[answer["driver"]] = answer["value"]
    return drivers


def _proposal(results: Results) -> scoring.Proposal:
    """The proposal scored when the drivers (or the latest answer) were
    accepted, as kept in state: the confirm shows it and the write records
    it, never a re-scoring (FR-7)."""
    return scoring.from_result(results["proposal"])


def _proposal_args(results: Results) -> dict[str, str]:
    return {
        "patterns": _proposal(results).title,
        "modules": ", ".join(charter.module_names(results["drivers"])),
    }


def _charter_write(results: Results) -> charter.CharterWrite:
    return charter.CharterWrite(_request(results), _drivers(results), _proposal(results))


def _chosen_write(results: Results) -> charter.CharterWrite:
    """The write of the candidate the developer chose (FR-5): `decision: human`."""
    chosen = results["choice"]
    proposal = scoring.Proposal(
        chosen["card"], chosen["title"], tuple(chosen["patterns"]), (), tuple(chosen["cards"])
    )
    return charter.CharterWrite(_request(results), _drivers(results), proposal, charter.HUMAN)


def _score(results: Results, cards: Sequence[scoring.Card], policy: scoring.Policy) -> Any:
    """The proposal for the drivers as answered so far and its FR-4 verdict, as kept."""
    return scoring.as_result(scoring.propose(_drivers(results), cards, charter.DRIVERS, policy))


def _candidate(candidate: scoring.Candidate) -> dict[str, Any]:
    """A candidate of the human choice as kept in state (JSON data)."""
    return {
        "card": candidate.card,
        "cards": list(candidate.cards),
        "title": candidate.title,
        "patterns": list(candidate.patterns),
        "favors": [list(pair) for pair in candidate.side(scoring.FAVORS)],
        "against": [list(pair) for pair in candidate.side(scoring.AGAINST)],
    }


def _select(results: Results, cards: Sequence[scoring.Card], policy: scoring.Policy) -> Any:
    """What follows the latest scoring, as kept: the confirm when the
    proposal is automatic; else, while fewer than `MAX_QUESTIONS` were asked,
    a question about the driver that best separates the top two (never one
    asked before); else the developer's choice between the top two."""
    if scoring.is_automatic(results["proposal"]):
        return {"next": "confirmation"}
    answers = _answers(results)
    drivers = _drivers(results)
    if len(answers) < MAX_QUESTIONS:
        asked = {answer["driver"] for answer in answers}
        enums = {name: values for name, values in charter.DRIVERS.items() if name not in asked}
        driver = scoring.separating_driver(drivers, cards, enums, policy=policy)
        if driver is not None:
            return {"next": "questions", "question": driver}
    pair = scoring.candidates(drivers, cards, policy)
    return {"next": "choice", "candidates": [_candidate(c) for c in pair]}


def _goes_to(name: str) -> Callable[[Any], bool]:
    return lambda selection: isinstance(selection, Mapping) and selection.get("next") == name


# Every scoring step branches on its `selection` to the step it names.
_SELECTION_BRANCHES = tuple(
    (_goes_to(name), name) for name in ("confirmation", "choice", "questions")
)
_SCORING = (("proposal", _score), ("selection", _select))


def _question_args(results: Results) -> dict[str, Any]:
    return {
        "number": len(_answers(results)) + 1,
        "limit": MAX_QUESTIONS,
        "question": Message(driver_question_key(results["selection"]["question"])),
    }


def _question_choices(results: Results) -> list[tuple[Message, Any]]:
    """Each value of the asked driver, then "not sure" (it stays `unknown`)."""
    driver = results["selection"]["question"]
    choices = [
        (Message(driver_value_key(driver, value)), {"driver": driver, "value": value})
        for value in charter.DRIVERS[driver]
        if value != charter.UNKNOWN
    ]
    choices.append(
        (Message("flow.bootstrap.questions.not_sure"), {"driver": driver, "value": charter.UNKNOWN})
    )
    return choices


def _tradeoff_list(pairs: Sequence[Sequence[str]]) -> Any:
    """The labels of a candidate's tradeoffs, or the catalog's "none"."""
    labels = tuple(Message(driver_value_key(driver, value)) for driver, value in pairs)
    return labels or Message("flow.bootstrap.choice.none")


def _choice_args(results: Results) -> dict[str, Any]:
    first, second = results["selection"]["candidates"]
    return {
        "first": first["title"],
        "first_favors": _tradeoff_list(first["favors"]),
        "first_against": _tradeoff_list(first["against"]),
        "second": second["title"],
        "second_favors": _tradeoff_list(second["favors"]),
        "second_against": _tradeoff_list(second["against"]),
    }


def _choice_options(results: Results) -> list[tuple[Message, Any]]:
    return [
        (Message("flow.bootstrap.choice.option", {"patterns": candidate["title"]}), candidate)
        for candidate in results["selection"]["candidates"]
    ]


# The selection flow: the developer's request, its drivers, and the scored
# proposal. An automatic proposal (every FR-4 criterion holds) goes to the
# confirm, and on confirmation the charter is written (`decision:
# automatic`). Any other asks about the driver that best separates the top
# two candidates, one question at a time, each answer re-scored, at most
# `MAX_QUESTIONS` times (FR-3); once no question is left, the developer
# chooses between the top two, and the choice is written (`decision: human`,
# FR-5). Nothing is written before that confirmation or choice (FR-7).
_BOOTSTRAP: tuple[Step, ...] = (
    Step(
        "ask",
        "flow.bootstrap.ask.question",
        header="flow.bootstrap.ask.header",
        options=("flow.bootstrap.ask.example_modules", "flow.bootstrap.ask.example_single"),
        name="request",
    ),
    Step(
        "llm_task",
        "",
        output_schema=charter.DRIVERS_SCHEMA,
        name="drivers",
        prompt=lambda results: charter.drivers_prompt(_request(results)),
        json_text=True,
        check=charter.drivers_problems,
        derives=_SCORING,
        branch_on="selection",
        branches=_SELECTION_BRANCHES,
    ),
    Step(
        "ask",
        "flow.bootstrap.questions.question",
        header="flow.bootstrap.questions.header",
        name="questions",
        args=_question_args,
        choices=_question_choices,
        repeats=True,
        derives=_SCORING,
        branch_on="selection",
        branches=_SELECTION_BRANCHES,
    ),
    Step(
        "ask",
        "flow.bootstrap.choice.question",
        header="flow.bootstrap.choice.header",
        name="choice",
        args=_choice_args,
        choices=_choice_options,
    ),
    Step(
        "done",
        "flow.bootstrap.done",
        args=lambda results: {"patterns": results["choice"]["title"]},
        effect=_chosen_write,
    ),
    Step(
        "confirm",
        "flow.bootstrap.confirm.question",
        header="flow.bootstrap.confirm.header",
        options=("flow.bootstrap.confirm.accept", "flow.bootstrap.confirm.decline"),
        name="confirmation",
        args=_proposal_args,
        on_decline="override",
    ),
    Step(
        "done",
        "flow.bootstrap.done",
        args=lambda results: {"patterns": _proposal(results).title},
        effect=_charter_write,
    ),
    # A declined proposal goes to the override path. Story 2.6 fills it; for
    # now it ends the flow and writes nothing.
    Step("report", "flow.bootstrap.override", name="override"),
)

# The generic end of a declined `confirm` that declares no `on_decline`: a
# report that writes nothing. It follows a flow's terminal steps, so only a
# decline reaches it.
DECLINED = Step("report", "flow.declined")

# The feature slug selects the flow: `bootstrap` (story 2.1) and the built-in
# diagnostic flows. `done` and `report` are terminal (AD-2).
FLOWS: dict[str, tuple[Step, ...]] = {
    "bootstrap": _BOOTSTRAP,
    "probe": (
        _PROBE_TASK,
        Step(
            "ask",
            "flow.probe.ask.question",
            header="flow.probe.ask.header",
            options=("flow.probe.ask.yes", "flow.probe.ask.no"),
        ),
        Step(
            "confirm",
            "flow.probe.confirm.question",
            header="flow.probe.confirm.header",
            options=("flow.probe.confirm.confirm", "flow.probe.confirm.decline"),
        ),
        Step("instruct_agent", "flow.probe.instruct"),
        Step("done", "flow.probe.done"),
        DECLINED,
    ),
    "probe-report": (
        _PROBE_TASK,
        Step("report", "flow.probe_report.report"),
    ),
}


def _declined(value: Any) -> bool:
    return isinstance(value, dict) and value.get("confirmed") is False


def _branch_targets(steps: Sequence[Step], index: int) -> list[tuple[str, int | None]]:
    """Every branch target of `steps[index]` (the generic declined report
    included) as (description, its index, or None when it is not in `steps`)."""
    names = {step.name: i for i, step in reversed(list(enumerate(steps))) if step.name}
    step = steps[index]
    targets = [(repr(name), names.get(name)) for _, name in step.branches]
    if step.type == "confirm":
        if step.on_decline:
            targets.append((repr(step.on_decline), names.get(step.on_decline)))
        else:
            found = [i for i, s in enumerate(steps) if s is DECLINED]
            targets.append(("the generic declined report", found[0] if found else None))
    return targets


def flow_problems(steps: Sequence[Step]) -> list[str]:
    """Why `steps` is not a well-formed flow; empty when it is.

    Every branch names a later step of the same flow, or, for a repeating
    step (which keeps the list of its values under its name), the step
    itself. The results kept in state are those of the steps on some path
    from the first step to the cursor (`kept_name_sets`). The generic
    declined report follows a terminal step, so no step advances into it in
    order.
    """
    problems = []
    names = [step.name for step in steps if step.name]
    for name in sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"step name {name!r} is used more than once")
    for index, step in enumerate(steps):
        if step.branch_on and step.branch_on not in step.kept_names():
            problems.append(f"step {index} branches on {step.branch_on!r}, which it does not keep")
        if step.on_decline and step.type != "confirm":
            problems.append(f"step {index} ({step.type}) declares on_decline")
        if step.repeats and (not step.name or step.type in TERMINAL_STEP_TYPES):
            problems.append(f"step {index} repeats but keeps no result under its name")
        if step.choices is not None and step.type != "ask":
            problems.append(f"step {index} ({step.type}) declares choices")
        if step is DECLINED and (index == 0 or steps[index - 1].type not in TERMINAL_STEP_TYPES):
            problems.append(f"the generic declined report (step {index}) follows no terminal step")
        for described, target in _branch_targets(steps, index):
            if target is None:
                problems.append(f"step {index} branches to {described}, which is not in the flow")
            elif target < index or (target == index and not step.repeats):
                problems.append(f"step {index} branches back to {described}")
    return problems


def kept_name_sets(steps: Sequence[Step]) -> dict[int, frozenset[frozenset[str]]]:
    """For each step a flow can reach, every set of result names the steps on
    a path from the first step to it keep: in order, along its branches, its
    `on_decline` (or the generic declined report), and a repeating step's
    branch to itself. A terminal step ends a path."""
    found: dict[int, set[frozenset[str]]] = {}
    pending: list[tuple[int, frozenset[str]]] = [(0, frozenset())] if steps else []
    while pending:
        index, names = pending.pop()
        if names in found.setdefault(index, set()):
            continue
        found[index].add(names)
        step = steps[index]
        if step.type in TERMINAL_STEP_TYPES:
            continue
        kept = names | frozenset(step.kept_names())
        targets = {target for _, target in _branch_targets(steps, index) if target is not None}
        if index + 1 < len(steps):
            targets.add(index + 1)
        pending.extend((target, kept) for target in sorted(targets))
    return {index: frozenset(sets) for index, sets in found.items()}


def _check_flows() -> None:
    for flow, steps in FLOWS.items():
        problems = flow_problems(steps)
        if problems:
            raise ValueError(f"flow {flow!r} is not well formed: {'; '.join(problems)}")


_check_flows()


def next_step(flow: str, index: int, value: Any) -> int:
    """The step after `FLOWS[flow][index]` once it keeps `value`: its first
    branch that holds, for a declined `confirm` its `on_decline` or the generic
    declined report, else the next step in order."""
    step = FLOWS[flow][index]
    for holds, name in step.branches:
        if holds(value):
            return step_index(flow, name)
    if step.type == "confirm" and _declined(value):
        if step.on_decline:
            return step_index(flow, step.on_decline)
        return next(i for i, s in enumerate(FLOWS[flow]) if s is DECLINED)
    return index + 1


def is_valid_action_id(value: Any) -> bool:
    """An action id is safe to use as a file name (it names the prompt file)."""
    return isinstance(value, str) and ACTION_ID_PATTERN.fullmatch(value) is not None


def prompt_file_for(action_id: str) -> str:
    """The project-relative POSIX path of an `llm_task`'s prompt file."""
    if not is_valid_action_id(action_id):
        raise ValueError(f"action id is not usable as a file name: {action_id!r}")
    return f"{PROMPTS_DIR}/{action_id}.md"


def flow_has_effects(flow: str) -> bool:
    """True when a step of `flow` hands the engine shell an effect (a file write)."""
    return any(step.effect is not None for step in FLOWS[flow])


def step_index(flow: str, name: str) -> int:
    """The index of the step called `name` in `flow`."""
    for index, step in enumerate(FLOWS[flow]):
        if step.name == name:
            return index
    raise ValueError(f"flow {flow!r} has no step named {name!r}")


def retry_prompt(
    step: Step, errors: Sequence[tuple[str, str]], results: Results = NO_RESULTS
) -> str:
    """The step's prompt, then the errors its previous answer had."""
    lines = "".join(f"- {path}: {message}\n" for path, message in errors)
    return (
        f"{step.prompt_text(results)}\n\n"
        f"Your previous answer did not match {step.output_schema}:\n{lines}"
    )


def cap_errors(errors: Sequence[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    return tuple(
        (path[:MAX_ERROR_MESSAGE_LENGTH], message[:MAX_ERROR_MESSAGE_LENGTH])
        for path, message in errors[:MAX_REPORTED_ERRORS]
    )


def error_entries(errors: Sequence[tuple[str, str]]) -> list[dict[str, str]]:
    """Errors as the `{path, message}` objects of state files and refusal details."""
    return [{"path": path, "message": message} for path, message in errors]


def render_message(message: Message, lang: str, render: Renderer) -> str:
    """`message` in `lang`; an arg that is a `Message` is rendered first in
    the same language, and a tuple of messages joined with `, `."""

    def arg(value: Any) -> Any:
        if isinstance(value, Message):
            return render_message(value, lang, render)
        if isinstance(value, tuple) and value and all(isinstance(v, Message) for v in value):
            return ", ".join(render_message(v, lang, render) for v in value)
        return value

    return render(Message(message.key, {k: arg(v) for k, v in message.args.items()}), lang)


def offered_choices(
    step: Step, lang: str, render: Renderer, results: Results = NO_RESULTS
) -> tuple[tuple[str, Any], ...]:
    """An `ask` step's options as (label in `lang`, kept value) pairs: its
    `choices` built from the results, or else its fixed `options`, each
    keeping the `{"answer"}` object."""
    if step.choices is None:
        return tuple(
            (label, {"answer": label})
            for label in (render(Message(key), lang) for key in step.options)
        )
    return tuple(
        (render_message(label, lang, render), value) for label, value in step.choices(results)
    )


def option_labels(
    step: Step, lang: str, render: Renderer, results: Results = NO_RESULTS
) -> tuple[str, ...]:
    return tuple(label for label, _ in offered_choices(step, lang, render, results))


def step_texts(
    step: Step, lang: str, render: Renderer, results: Results = NO_RESULTS
) -> dict[str, Any]:
    """The step's developer-facing action fields, rendered in `lang`. The main
    text (question, instruction, or summary) takes the args the step builds
    from the earlier results."""

    def text(key: str, args: Mapping[str, Any] | None = None) -> str:
        return render_message(Message(key, dict(args or {})), lang, render)

    def main() -> str:
        return text(step.text, step.args(results) if step.args is not None else None)

    match step.type:
        case "llm_task":
            return {}
        case "ask" | "confirm":
            return {
                "question": main(),
                "header": text(step.header),
                "options": option_labels(step, lang, render, results),
            }
        case "instruct_agent":
            return {"instruction": main()}
        case "report" | "done":
            return {"summary": main()}
    raise ValueError(f"unknown step type: {step.type}")


def build_action(
    step: Step, feature: str, revision: int, ids: FreshIds, lang: str, render: Renderer,
    results: Results = NO_RESULTS,
) -> Action:
    common = {"feature": feature, "action_id": ids.action_id, "revision": revision}
    texts = step_texts(step, lang, render, results)
    match step.type:
        case "llm_task":
            return LlmTask(**common, prompt_file=prompt_file_for(ids.action_id))
        case "ask":
            return Ask(**common, **texts, nonce=ids.nonce)
        case "confirm":
            return Confirm(**common, **texts, nonce=ids.nonce)
        case "instruct_agent":
            return InstructAgent(**common, **texts)
        case "report":
            return Report(**common, **texts)
        case "done":
            return Done(**common, **texts)
    raise ValueError(f"unknown step type: {step.type}")


class StateError(ValueError):
    """A serialized cursor state is not a valid `archshell/state/v1` document."""


@dataclass(frozen=True)
class PromptFile:
    """A prompt the engine must hold on disk before it returns an `llm_task`."""

    path: str
    text: str


@dataclass(frozen=True)
class CursorState:
    """Gitignored, reconstructible cursor: which step is current, at which revision.

    `action` is the pending action rendered in English (the state file is never
    localized); `lang` is the conversation language it was issued in, so a
    repeated `next` keeps that language (`issued`), with the wording of the
    current catalog.
    """

    feature: str
    flow: str
    step: int
    revision: int
    action: Action
    # Retries issued for the current step, and the errors that caused the
    # latest one (its prompt states them). Both reset when the cursor advances.
    attempts: int = 0
    errors: tuple[tuple[str, str], ...] = ()
    lang: str = DEFAULT_LANG
    # The kept results of the earlier named steps (`Step.name`).
    results: Results = NO_RESULTS

    @property
    def ended(self) -> bool:
        return self.action.terminal

    @property
    def pending_step(self) -> Step:
        """The flow step the pending action was issued for."""
        return FLOWS[self.flow][self.step]

    def issued(self, render: Renderer) -> Action:
        """The pending action in the language it was issued in.

        The stored action is the English record; the host's texts are rendered
        from the current catalog in every language alike, so a catalog change
        (an engine upgrade mid-flow) shows the same way in English and Spanish.
        """
        return replace(
            self.action, **step_texts(self.pending_step, self.lang, render, self.results)
        )

    def pending_prompt(self) -> PromptFile | None:
        """The prompt file the pending action points at, or None if it has none."""
        if not isinstance(self.action, LlmTask):
            return None
        step = self.pending_step
        if self.attempts:
            text = retry_prompt(step, self.errors, self.results)
        else:
            text = step.prompt_text(self.results)
        return PromptFile(self.action.prompt_file, text)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema": STATE_SCHEMA,
            "feature": self.feature,
            "flow": self.flow,
            "step": self.step,
            "revision": self.revision,
            "action": self.action.to_message(),
            "attempts": self.attempts,
            "errors": error_entries(self.errors),
            "lang": self.lang,
        }
        if self.results:
            data[RESULTS_FIELD] = dict(self.results)
        return data

    @staticmethod
    def from_dict(data: Any) -> CursorState:
        if not isinstance(data, dict):
            raise StateError("state must be an object")
        if data.get("schema") != STATE_SCHEMA:
            raise StateError(f"state schema must be {STATE_SCHEMA}")
        results = data.get(RESULTS_FIELD, {})
        data = {key: value for key, value in data.items() if key != RESULTS_FIELD}
        if set(data) == PRE_RETRY_STATE_FIELDS:
            # Written before retries existed: no retry is in progress, issued in English.
            data = {**data, "attempts": 0, "errors": [], "lang": DEFAULT_LANG}
        elif set(data) == PRE_CATALOG_STATE_FIELDS:
            # Written before message catalogs existed: issued in English.
            data = {**data, "lang": DEFAULT_LANG}
        if set(data) != STATE_FIELDS:
            raise StateError("state has missing or unknown fields")
        lang = data["lang"]
        if lang not in LANGUAGES:
            raise StateError(f"lang must be one of {', '.join(LANGUAGES)}")
        feature, flow, step, revision = (
            data["feature"], data["flow"], data["step"], data["revision"]
        )
        if not is_valid_slug(feature):
            raise StateError("state feature is not a valid slug")
        if flow not in FLOWS:
            raise StateError(f"unknown flow: {flow!r}")
        attempts = data["attempts"]
        for name, value in (("step", step), ("revision", revision), ("attempts", attempts)):
            if not isinstance(value, int) or isinstance(value, bool):
                raise StateError(f"{name} must be an integer")
        if not 0 <= step < len(FLOWS[flow]) or revision < 1 or attempts < 0:
            raise StateError("step, revision, or attempts out of range")
        errors = parse_state_errors(data["errors"])
        if bool(attempts) != bool(errors) or (attempts and not FLOWS[flow][step].output_schema):
            raise StateError("attempts and errors do not match the cursor")
        try:
            action = action_from_message(data["action"])
        except ActionError as exc:
            raise StateError(f"invalid pending action: {exc}") from None
        if (
            action.feature != feature
            or action.revision != revision
            or action.type != FLOWS[flow][step].type
        ):
            raise StateError("pending action does not match the cursor")
        if isinstance(action, LlmTask) and (
            not is_valid_action_id(action.action_id)
            or action.prompt_file != prompt_file_for(action.action_id)
        ):
            raise StateError("pending llm_task prompt_file does not match its action id")
        kept = parse_state_results(results, flow, step)
        return CursorState(feature, flow, step, revision, action, attempts, errors, lang, kept)


def parse_state_results(value: Any, flow: str, step: int) -> Results:
    """`results`: an object keyed by exactly the names the steps on some path
    from the first step to the cursor keep (`kept_name_sets`; a pending
    step's texts and prompt are built from them)."""
    if not isinstance(value, dict):
        raise StateError("results must be an object")
    expected = kept_name_sets(FLOWS[flow]).get(step, frozenset())
    if frozenset(value) not in expected:
        allowed = " or ".join(str(sorted(names)) for names in sorted(expected, key=sorted))
        raise StateError(
            f"results must hold exactly {allowed or 'nothing reachable'},"
            f" found {sorted(map(str, value))}"
        )
    return MappingProxyType(dict(value))


def parse_state_errors(value: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, list) or len(value) > MAX_REPORTED_ERRORS:
        raise StateError(f"errors must be a list of at most {MAX_REPORTED_ERRORS} entries")
    errors = []
    for entry in value:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"path", "message"}
            or not all(isinstance(entry[k], str) for k in ("path", "message"))
        ):
            raise StateError("each error must be {path, message} strings")
        errors.append((entry["path"], entry["message"]))
    return tuple(errors)


@dataclass(frozen=True)
class Submission:
    feature: str
    action_id: str
    revision: int
    nonce: str | None
    source: str | None
    result: dict[str, Any]


@dataclass(frozen=True)
class Refusal:
    """A typed refusal. `message` is a catalog message the adapter renders."""

    code: str
    message: Message
    details: dict[str, Any] = field(default_factory=dict)


NO_PENDING_ACTION = Refusal("no_pending_action", msg("error.no_pending_action"))


def unknown_feature(feature: str) -> Refusal:
    """The refusal for a feature slug that selects no flow."""
    return Refusal(
        "unknown_feature",
        msg("error.unknown_feature", feature=feature),
        {"features": sorted(FLOWS)},
    )


@dataclass(frozen=True)
class Outcome:
    """The action to return (in the request's language), the state to hold
    (in English), and whether it must be written."""

    state: CursorState
    action: Action
    changed: bool
    # What the issued step hands the engine shell to execute (`Step.effect`).
    effect: Any = None


def parse_submission(message: dict[str, Any]) -> Submission | Refusal:
    def invalid(key: str, **args: Any) -> Refusal:
        return Refusal("invalid_message", msg(key, **args))

    if message.get("schema") != SUBMIT_SCHEMA:
        return invalid("error.submit_schema", schema=SUBMIT_SCHEMA)
    unknown = sorted(set(message) - SUBMIT_FIELDS)
    if unknown:
        return Refusal(
            "invalid_message", msg("error.submit_unknown_fields"), {"fields": unknown}
        )
    feature = message.get("feature")
    action_id = message.get("action_id")
    revision = message.get("revision")
    nonce = message.get("nonce")
    source = message.get("source")
    result = message.get("result")
    if not isinstance(feature, str):
        return invalid("error.field_not_string", field="feature")
    if not isinstance(action_id, str):
        return invalid("error.field_not_string", field="action_id")
    if not isinstance(revision, int) or isinstance(revision, bool):
        return invalid("error.field_not_integer", field="revision")
    if nonce is not None and not isinstance(nonce, str):
        return invalid("error.field_not_string", field="nonce")
    if source is not None and not isinstance(source, str):
        return invalid("error.field_not_string", field="source")
    if not isinstance(result, dict):
        return invalid("error.field_not_object", field="result")
    return Submission(feature, action_id, revision, nonce, source, result)


def issue(
    flow: str,
    feature: str,
    step: int,
    revision: int,
    ids: FreshIds,
    lang: str,
    render: Renderer,
    attempts: int = 0,
    errors: tuple[tuple[str, str], ...] = (),
    results: Results = NO_RESULTS,
) -> Outcome:
    """Issue `step` of `flow`: the state holds it in English, the host gets it in `lang`."""
    target = FLOWS[flow][step]
    kept: Results = MappingProxyType(dict(results))
    stored = build_action(target, feature, revision, ids, DEFAULT_LANG, render, kept)
    state = CursorState(feature, flow, step, revision, stored, attempts, errors, lang, kept)
    effect = target.effect(kept) if target.effect is not None else None
    return Outcome(state, state.issued(render), changed=True, effect=effect)


def on_next(
    state: CursorState | None,
    feature: str,
    ids: FreshIds,
    *,
    render: Renderer,
    lang: str = DEFAULT_LANG,
    max_retries: int = DEFAULT_MAX_RETRIES,
) -> Outcome | Refusal:
    """Return the pending action, starting the feature's flow when there is no state.

    A pending action comes back as it was issued, in the language it was issued
    in, whatever `lang` this call carries (a new language takes effect from the
    next action on); its texts follow the current catalog. The one
    exception is an `llm_task` that has used every retry (`attempts > 0` and
    `attempts >= max_retries`): a new `next` is a rerun, so it re-issues the
    step as a fresh first attempt with a new retry cycle.
    """
    if state is not None:
        if state.attempts and state.attempts >= max_retries:
            return issue(
                state.flow, state.feature, state.step, state.revision + 1, ids, lang, render,
                results=state.results,
            )
        return Outcome(state, state.issued(render), changed=False)
    if feature not in FLOWS:
        return unknown_feature(feature)
    return issue(feature, feature, 0, 1, ids, lang, render)


def _check_human(pending: Action, submission: Submission) -> Refusal | None:
    """Refuse a submit for a human-only action without its nonce or human source."""
    if not pending.requires_human:
        return None
    expected: str = pending.nonce  # type: ignore[union-attr]
    if submission.nonce is None or not hmac.compare_digest(
        submission.nonce.encode("utf-8"), expected.encode("utf-8")
    ):
        return Refusal("nonce_mismatch", msg("error.nonce_mismatch", type=pending.type))
    if submission.source != HUMAN_SOURCE:
        return Refusal(
            "invalid_source",
            msg("error.invalid_source", type=pending.type),
            {"expected_source": HUMAN_SOURCE},
        )
    return None


def _invalid_output(
    output_schema: str, error_count: int, errors: Sequence[tuple[str, str]], max_retries: int
) -> Refusal:
    """The refusal once an `llm_task` step has used up its retries."""
    return Refusal(
        "invalid_output",
        msg("error.invalid_output", output_schema=output_schema, max_retries=max_retries),
        {
            "output_schema": output_schema,
            "error_count": error_count,
            "errors": error_entries(errors),
        },
    )


def _checked_output(
    step: Step, result: dict[str, Any], validate: OutputValidator, decode: TextDecoder | None
) -> tuple[Any, list[tuple[str, str]]]:
    """An `llm_task` result's value (parsed, for a `json_text` step) and its errors."""
    value: Any = result
    if step.json_text:
        if decode is None:
            raise ValueError(f"step {step.name!r} needs a text decoder")
        value, found = decode(result)
        if found:
            return None, list(found)
    found = list(validate(step.output_schema, value))
    if not found and step.check is not None:
        found = list(step.check(value))
    return value, found


# Each human result's one property, its check, the error that check reports,
# and the catalog message naming the shape: `ask` -> `{"answer": <non-blank
# string>}`, `confirm` -> `{"confirmed": <bool>}`.
_HUMAN_RESULTS: dict[str, tuple[str, Callable[[Any], bool], str, str]] = {
    "ask": (
        "answer", lambda v: isinstance(v, str) and bool(v.strip()),
        "must be a non-blank string", "error.answer_not_text",
    ),
    "confirm": (
        "confirmed", lambda v: isinstance(v, bool),
        "must be true or false", "error.confirmed_not_boolean",
    ),
}


# The error of an `ask` answer that is not one of the options a step with
# `choices` offered.
NOT_AN_OPTION = ("$.answer", "must be one of the offered options")


def human_result_errors(
    step_type: str, result: Any, options: Sequence[str] | None = None
) -> list[tuple[str, str]]:
    """The shape errors of an `ask`/`confirm` result as (path, message): empty
    when it is exactly its one property with a valid value, and for any other
    step type. With `options` (an `ask` whose answer is constrained), a
    well-formed answer must also be one of them, verbatim."""
    if step_type not in _HUMAN_RESULTS:
        return []
    key, valid, problem, _ = _HUMAN_RESULTS[step_type]
    if not isinstance(result, dict):
        return [("$", "must be an object")]
    errors = [
        ("$", f"unexpected property {extra!r}")
        for extra in sorted(str(k) for k in result if k != key)
    ]
    if key not in result:
        errors.append(("$", f"{key!r} is a required property"))
    elif not valid(result[key]):
        errors.append((f"$.{key}", problem))
    elif options is not None and step_type == "ask" and result[key] not in options:
        errors.append(NOT_AN_OPTION)
    return errors


def _invalid_human_result(step: Step, errors: Sequence[tuple[str, str]]) -> Refusal:
    """The refusal of an `ask`/`confirm` result of the wrong shape, or of an
    answer outside a constrained `ask`'s options. No retry is issued and no
    attempt counted: the action stays pending as it was."""
    key = "error.answer_not_an_option" if list(errors) == [NOT_AN_OPTION] else (
        _HUMAN_RESULTS[step.type][3]
    )
    return Refusal(
        "invalid_output",
        msg(key),
        {"error_count": len(errors), "errors": error_entries(cap_errors(errors))},
    )


def on_submit(
    state: CursorState | None,
    submission: Submission,
    ids: FreshIds,
    *,
    validate: OutputValidator,
    render: Renderer,
    lang: str = DEFAULT_LANG,
    max_retries: int = DEFAULT_MAX_RETRIES,
    decode: TextDecoder | None = None,
    cards: Sequence[scoring.Card] = (),
    policy: scoring.Policy = scoring.DEFAULT_POLICY,
) -> Outcome | Refusal:
    """Accept a result for the pending action and advance, or refuse it.

    An `llm_task` result that does not match its step's output schema re-issues
    the same step as a new `llm_task` (fresh id, next revision) whose prompt
    states the errors, at most `max_retries` times; the next invalid result is
    refused with `invalid_output` and the state stays as it is.

    An `ask`/`confirm` result must be exactly `{"answer": <non-blank
    string>}` / `{"confirmed": <bool>}`, and the answer of an `ask` with
    `choices` one of its options as issued (in the state's language); any
    other result is refused with `invalid_output` at once (no retry, no
    attempt counted, the state as it is), so a corrected submit is still
    accepted.

    A named step's accepted result (for a `json_text` step, the parsed value;
    for an `ask` with `choices`, the chosen option's value) is kept in state
    for the steps after it; a repeating step appends it to the list it keeps.
    The next step is the step's branch on that value (`next_step`): a
    `{"confirmed": false}` goes to the confirm's `on_decline`, or else to the
    flow's generic declined report.

    `cards` are the pattern cards a step's `derives` score, and `policy` the
    FR-4 thresholds they apply; the engine shell loads both (the domain reads
    no files) and need pass them only when the pending step has derives.
    """
    if state is None or state.ended:
        return NO_PENDING_ACTION
    pending = state.action
    if submission.action_id != pending.action_id or submission.revision != state.revision:
        return Refusal(
            "stale_action",
            msg("error.stale_action"),
            {"action_id": pending.action_id, "revision": state.revision},
        )
    refusal = _check_human(pending, submission)
    if refusal is not None:
        return refusal
    current = FLOWS[state.flow][state.step]
    revision = state.revision + 1
    value: Any = submission.result
    if current.output_schema:
        value, found = _checked_output(current, submission.result, validate, decode)
        if found:
            errors = cap_errors(found)
            if state.attempts >= max_retries:
                return _invalid_output(current.output_schema, len(found), errors, max_retries)
            return issue(
                state.flow, state.feature, state.step, revision, ids, lang, render,
                state.attempts + 1, errors, state.results,
            )
    offered = (
        offered_choices(current, state.lang, render, state.results)
        if current.choices is not None
        else None
    )
    labels = None if offered is None else [label for label, _ in offered]
    found = human_result_errors(current.type, submission.result, labels)
    if found:
        return _invalid_human_result(current, found)
    if offered is not None:
        value = next(kept for label, kept in offered if label == submission.result["answer"])
    results: Results = state.results
    if current.name:
        kept = [*results.get(current.name, ()), value] if current.repeats else value
        results = {**results, current.name: kept}
    for name, build in current.derives:
        results = {**results, name: build(results, cards, policy)}
    branch_value = results[current.branch_on] if current.branch_on else value
    target = next_step(state.flow, state.step, branch_value)
    return issue(state.flow, state.feature, target, revision, ids, lang, render, results=results)
