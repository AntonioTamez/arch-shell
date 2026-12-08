"""Branching flows and validated human answers (story 2.2, R3).

An `ask` result must be exactly `{"answer": <non-blank string>}` and a
`confirm` result exactly `{"confirmed": <bool>}`; any other object is refused
at once with `invalid_output` (no retry, no attempt, the state unchanged). A
declined confirm takes its declared branch (`on_decline`), else the flow's
generic declined report. One test per I/O matrix row, in-process and through
the scripted host, then flow well-formedness and reload.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from conftest import ScriptedHost, tree

from archshell.adapters import catalogs, versions
from archshell.adapters.catalogs import render
from archshell.adapters.output_schemas import validate
from archshell.domain import workflow
from archshell.domain.workflow import DECLINED, FreshIds, Outcome, Refusal, Step, Submission
from archshell.engine import cli

EN = catalogs.load("en")
ES = catalogs.load("es")

REQUEST = "A clinic system where staff schedule appointments, register patients, and bill visits."
# Drivers whose proposal passes every FR-4 criterion, so the flow reaches the confirm.
DRIVERS = {
    "domain_complexity": "medium",
    "deployment_model": "monolith",
    "integrations": "none",
    "team_size": "small",
    "modules": [
        {"name": "Appointments", "capabilities": ["schedule appointments"]},
        {"name": "Patients", "capabilities": ["register patients"]},
        {"name": "Billing", "capabilities": ["bill visits"]},
    ],
}


class Engine:
    """The engine CLI run in-process on a temporary project."""

    def __init__(self, root: Path, feature: str = "probe", lang: str = "en"):
        self.root = root
        self.feature = feature
        self.lang = lang

    def call(self, command: str, message: dict | None = None) -> tuple[int, dict]:
        stdin = io.BytesIO(json.dumps({} if message is None else message).encode("utf-8"))
        stdout = io.StringIO()
        argv = [command, "--feature", self.feature, "--lang", self.lang]
        code = cli.run(argv, stdin, stdout, self.root)
        return code, json.loads(stdout.getvalue())

    def next(self) -> dict:
        code, action = self.call("next")
        assert code == 0, action
        return action

    def submit(self, action: dict, result) -> tuple[int, dict]:
        message = {
            "schema": "archshell/submit/v1", "feature": self.feature,
            "action_id": action["action_id"], "revision": action["revision"], "result": result,
        }
        if action["type"] in ("ask", "confirm"):
            message |= {"nonce": action["nonce"], "source": "human_ui"}
        return self.call("submit", message)

    def advance(self, action: dict, result) -> dict:
        code, reply = self.submit(action, result)
        assert code == 0, reply
        return reply

    def state_path(self) -> Path:
        return self.root / ".archshell" / "state" / f"{self.feature}.yaml"

    def state_bytes(self) -> bytes:
        return self.state_path().read_bytes()

    def state(self) -> dict:
        return json.loads(self.state_bytes())

    def to(self, action_type: str) -> dict:
        """Drive the probe flow with valid results up to the first `action_type`."""
        action = self.next()
        while action["type"] != action_type:
            action = self.advance(action, good_result(action))
        return action

    def to_bootstrap_confirm(self) -> dict:
        task = self.advance(self.next(), {"answer": REQUEST})
        confirm = self.advance(task, {"text": json.dumps(DRIVERS)})
        assert confirm["type"] == "confirm", confirm
        return confirm


def good_result(action: dict) -> dict:
    return {
        "llm_task": {"text": "ok"}, "ask": {"answer": "yes"}, "confirm": {"confirmed": True},
        "instruct_agent": {"status": "done"},
    }[action["type"]]


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    return Engine(tmp_path)


@pytest.fixture
def bootstrap(tmp_path: Path, monkeypatch) -> Engine:
    monkeypatch.setattr(versions, "pins", lambda pack: ("1", {pack.distribution: "1"}))
    return Engine(tmp_path, "bootstrap")


def assert_refused(code: int, reply: dict, expected: str) -> None:
    assert code == 2, reply
    assert reply["schema"] == "archshell/error/v1"
    assert reply["code"] == expected, reply
    assert set(reply) == {"schema", "code", "message", "details"}


def assert_invalid_output(code: int, reply: dict, key: str, errors: list[dict]) -> None:
    """A human-result refusal: the shape's message, error/v1 details, no retry wording."""
    assert_refused(code, reply, "invalid_output")
    assert reply["message"] == EN[key]
    assert reply["details"] == {"error_count": len(errors), "errors": errors}
    assert "retry" not in reply["message"] and "max_retries" not in json.dumps(reply)


def scripted_host(tmp_path: Path, **script) -> ScriptedHost:
    root = tmp_path / "proj"
    root.mkdir()
    return ScriptedHost(root, log_dir=tmp_path / "host-tmp", **script)


def only_engine_bookkeeping(root: Path) -> None:
    """Nothing but the engine's gitignored state and locks was written."""
    assert all(
        path == ".archshell" or path.startswith((".archshell/state", ".archshell/locks"))
        for path in tree(root)
    ), tree(root)


def charter_untouched(root: Path) -> None:
    assert not (root / ".archshell" / "charter").exists()
    assert not (root / "architecture.yaml").exists()


# --- I/O matrix rows -----------------------------------------------------------


def test_proposal_declined_goes_to_override_and_writes_nothing(bootstrap):
    confirm = bootstrap.to_bootstrap_confirm()
    report = bootstrap.advance(confirm, {"confirmed": False})
    assert report["type"] == "report"
    assert report["summary"] == EN["flow.bootstrap.override"]
    assert bootstrap.state()["step"] == workflow.step_index("bootstrap", "override")
    charter_untouched(bootstrap.root)
    assert_refused(*bootstrap.submit(confirm, {"confirmed": True}), "no_pending_action")


def test_proposal_declined_through_the_scripted_host(tmp_path):
    host = scripted_host(
        tmp_path, answers=[REQUEST], agent_replies=[json.dumps(DRIVERS)], confirmations=[False]
    )
    flow = host.run_flow("bootstrap", records=False)
    assert [a["type"] for a in flow] == ["ask", "llm_task", "confirm", "report"]
    assert flow[-1]["summary"] == EN["flow.bootstrap.override"]
    charter_untouched(host.root)
    only_engine_bookkeeping(host.root)


def test_undeclared_decline_ends_in_the_generic_report(engine):
    confirm = engine.to("confirm")
    report = engine.advance(confirm, {"confirmed": False})
    assert report["type"] == "report"
    assert report["summary"] == EN["flow.declined"]
    assert engine.state()["action"]["type"] == "report"
    only_engine_bookkeeping(engine.root)
    assert_refused(*engine.submit(confirm, {"confirmed": True}), "no_pending_action")


def test_undeclared_decline_through_the_scripted_host_writes_no_file(tmp_path):
    host = scripted_host(tmp_path, confirmations=[False])
    flow = host.run_flow("probe", records=False)
    assert [a["type"] for a in flow] == ["llm_task", "ask", "confirm", "report"]
    assert flow[-1]["summary"] == EN["flow.declined"]
    only_engine_bookkeeping(host.root)


def test_accepted_confirm_goes_to_the_next_step(engine):
    confirm = engine.to("confirm")
    nxt = engine.advance(confirm, {"confirmed": True})
    assert nxt["type"] == "instruct_agent"


def test_empty_confirm_is_refused_and_stays_pending(engine):
    confirm = engine.to("confirm")
    before = engine.state_bytes()
    assert_invalid_output(
        *engine.submit(confirm, {}), "error.confirmed_not_boolean",
        [{"path": "$", "message": "'confirmed' is a required property"}],
    )
    assert engine.state_bytes() == before
    assert engine.state()["attempts"] == 0


@pytest.mark.parametrize("action_type", ["ask", "confirm"])
def test_bare_string_result_is_an_invalid_message(engine, action_type):
    pending = engine.to(action_type)
    before = engine.state_bytes()
    code, reply = engine.submit(pending, "yes")
    assert_refused(code, reply, "invalid_message")
    assert reply["message"] == EN["error.field_not_object"].format(field="result")
    assert engine.state_bytes() == before


def test_wrong_type_confirm_is_refused(engine):
    confirm = engine.to("confirm")
    before = engine.state_bytes()
    assert_invalid_output(
        *engine.submit(confirm, {"confirmed": "no"}), "error.confirmed_not_boolean",
        [{"path": "$.confirmed", "message": "must be true or false"}],
    )
    assert engine.state_bytes() == before


def test_non_string_answer_is_refused(engine):
    ask = engine.to("ask")
    before = engine.state_bytes()
    assert_invalid_output(
        *engine.submit(ask, {"answer": 3}), "error.answer_not_text",
        [{"path": "$.answer", "message": "must be a non-blank string"}],
    )
    assert engine.state_bytes() == before


def test_extra_key_is_refused(engine):
    ask = engine.to("ask")
    before = engine.state_bytes()
    assert_invalid_output(
        *engine.submit(ask, {"answer": "x", "n": 1}), "error.answer_not_text",
        [{"path": "$", "message": "unexpected property 'n'"}],
    )
    assert engine.state_bytes() == before


def test_extra_key_on_a_confirm_is_refused(engine):
    confirm = engine.to("confirm")
    assert_invalid_output(
        *engine.submit(confirm, {"confirmed": True, "why": "ok"}), "error.confirmed_not_boolean",
        [{"path": "$", "message": "unexpected property 'why'"}],
    )


def test_correct_resubmit_after_a_refusal_is_accepted(engine):
    confirm = engine.to("confirm")
    for bad in ({}, {"confirmed": "no"}, {"confirmed": 1}):
        assert_refused(*engine.submit(confirm, bad), "invalid_output")
    nxt = engine.advance(confirm, {"confirmed": True})
    assert nxt["type"] == "instruct_agent"
    assert nxt["revision"] == confirm["revision"] + 1
    state = engine.state()
    assert (state["attempts"], state["errors"]) == (0, [])


def test_refusal_never_reads_the_config(engine):
    """A human step uses no retries, so an invalid config cannot block or change it."""
    ask = engine.to("ask")
    (engine.root / ".archshell" / "config.yaml").write_bytes(b"max_retries: [\n")
    assert_refused(*engine.submit(ask, {"answer": 3}), "invalid_output")
    assert engine.advance(ask, {"answer": "yes"})["type"] == "confirm"


def test_spanish_generic_decline_reports_in_es(tmp_path):
    engine = Engine(tmp_path, lang="es")
    confirm = engine.to("confirm")
    code, reply = engine.submit(confirm, {"confirmed": "no"})
    assert_refused(code, reply, "invalid_output")
    assert reply["message"] == ES["error.confirmed_not_boolean"]
    report = engine.advance(confirm, {"confirmed": False})
    assert report["summary"] == ES["flow.declined"]


def test_spanish_proposal_decline_reports_in_es(tmp_path, monkeypatch):
    monkeypatch.setattr(versions, "pins", lambda pack: ("1", {pack.distribution: "1"}))
    engine = Engine(tmp_path, "bootstrap", lang="es")
    report = engine.advance(engine.to_bootstrap_confirm(), {"confirmed": False})
    assert report["summary"] == ES["flow.bootstrap.override"]
    charter_untouched(tmp_path)


# --- reload --------------------------------------------------------------------


def test_state_reloads_after_a_refusal_and_after_a_branch(engine):
    confirm = engine.to("confirm")
    assert_refused(*engine.submit(confirm, {}), "invalid_output")
    data = engine.state()
    assert workflow.CursorState.from_dict(data).to_dict() == data
    # A later `next` returns the same pending confirm, unchanged.
    assert engine.next() == confirm
    report = engine.advance(confirm, {"confirmed": False})
    data = engine.state()
    assert workflow.CursorState.from_dict(data).to_dict() == data
    assert engine.next() == report


def test_bootstrap_state_reloads_at_the_override(bootstrap):
    report = bootstrap.advance(bootstrap.to_bootstrap_confirm(), {"confirmed": False})
    data = bootstrap.state()
    assert set(data["results"]) == {
        "request", "drivers", "proposal", "selection", "confirmation"
    }
    assert data["results"]["confirmation"] == {"confirmed": False}
    assert workflow.CursorState.from_dict(data).to_dict() == data
    assert bootstrap.next() == report


# --- flow well-formedness --------------------------------------------------------


def test_every_built_in_flow_is_well_formed():
    for flow, steps in workflow.FLOWS.items():
        assert workflow.flow_problems(steps) == [], flow


def test_bootstrap_and_probe_declare_their_decline_branches():
    bootstrap = workflow.FLOWS["bootstrap"]
    confirm = next(step for step in bootstrap if step.type == "confirm")
    assert confirm.on_decline == "override"
    override = bootstrap[workflow.step_index("bootstrap", "override")]
    assert (override.type, override.text, override.effect) == (
        "report", "flow.bootstrap.override", None
    )
    probe = workflow.FLOWS["probe"]
    assert probe[-1] is DECLINED and probe[-2].type == "done"


ASK = Step("ask", "flow.probe.ask.question", header="flow.probe.ask.header",
           options=("flow.probe.ask.yes", "flow.probe.ask.no"))
CONFIRM = Step("confirm", "flow.probe.confirm.question", header="flow.probe.confirm.header",
               options=("flow.probe.confirm.confirm", "flow.probe.confirm.decline"))
DONE = Step("done", "flow.probe.done")
END = Step("report", "flow.probe_report.report", name="end")


@pytest.mark.parametrize(
    ("steps", "problem"),
    [
        (
            (Step(**{**ASK.__dict__, "branches": ((bool, "nowhere"),)}), DONE),
            "step 0 branches to 'nowhere', which is not in the flow",
        ),
        (
            (Step(**{**CONFIRM.__dict__, "on_decline": "missing"}), DONE),
            "step 0 branches to 'missing', which is not in the flow",
        ),
        ((CONFIRM, DONE), "step 0 branches to the generic declined report, which is not in the flow"),
        (
            (Step(**{**ASK.__dict__, "name": "again", "branches": ((bool, "again"),)}), DONE),
            "step 0 branches back to 'again'",
        ),
        (
            (Step(**{**ASK.__dict__, "repeats": True}), DONE),
            "step 0 repeats but keeps no result under its name",
        ),
        (
            (Step(**{**CONFIRM.__dict__, "choices": lambda results: ()}), DONE, DECLINED),
            "step 0 (confirm) declares choices",
        ),
        (
            (Step(**{**ASK.__dict__, "name": "first"}),
             Step(**{**ASK.__dict__, "branches": ((bool, "first"),)}), DONE),
            "step 1 branches back to 'first'",
        ),
        ((CONFIRM, DECLINED, DONE), "the generic declined report (step 1) follows no terminal step"),
        ((END, END), "step name 'end' is used more than once"),
        ((Step("done", "flow.probe.done", on_decline="x"),), "step 0 (done) declares on_decline"),
        (
            (Step(**{**ASK.__dict__, "branch_on": "missing", "branches": ((bool, "end"),)}),
             DONE, END),
            "step 0 branches on 'missing', which it does not keep",
        ),
    ],
)
def test_a_malformed_flow_is_reported(steps, problem):
    assert problem in workflow.flow_problems(steps)


def test_a_branch_may_pass_a_named_terminal_step():
    """A terminal step is never submitted, so its name keeps no result."""
    assert END.kept_names() == ()
    flow = (Step(**{**ASK.__dict__, "branches": ((bool, "kept"),)}), END,
            Step(**{**ASK.__dict__, "name": "kept"}), DONE)
    assert workflow.flow_problems(flow) == []


def test_a_malformed_built_in_flow_fails_at_import(monkeypatch):
    monkeypatch.setitem(workflow.FLOWS, "broken", (CONFIRM, DONE))
    with pytest.raises(ValueError, match="flow 'broken' is not well formed"):
        workflow._check_flows()


# --- a branch on any step --------------------------------------------------------


def test_any_step_branches_on_its_kept_value(monkeypatch):
    """A step's `branches` choose its next step by name from its result."""
    flow = (
        Step(**{**ASK.__dict__, "branches": ((lambda r: r["answer"] == "skip", "end"),)}),
        DONE,
        END,
    )
    assert workflow.flow_problems(flow) == []
    monkeypatch.setitem(workflow.FLOWS, "branchy", flow)
    for answer, expected in (("skip", "report"), ("go", "done")):
        first = workflow.on_next(None, "branchy", FreshIds("id-1", "n-1"), render=render)
        assert isinstance(first, Outcome)
        sub = Submission("branchy", "id-1", 1, "n-1", "human_ui", {"answer": answer})
        nxt = workflow.on_submit(first.state, sub, FreshIds("id-2", "n-2"),
                                 validate=validate, render=render)
        assert isinstance(nxt, Outcome) and nxt.action.type == expected, answer


def test_human_result_errors_cover_only_ask_and_confirm():
    assert workflow.human_result_errors("ask", {"answer": "x"}) == []
    assert workflow.human_result_errors("confirm", {"confirmed": False}) == []
    assert workflow.human_result_errors("ask", {"answer": "  "}) == [
        ("$.answer", "must be a non-blank string")
    ]
    assert workflow.human_result_errors("confirm", "yes") == [("$", "must be an object")]
    assert workflow.human_result_errors("instruct_agent", {"anything": 1}) == []
    assert workflow.human_result_errors("llm_task", {}) == []


def test_on_submit_refuses_a_wrong_shape_without_a_retry():
    first = workflow.on_next(None, "probe", FreshIds("id-1", "n-1"), render=render)
    sub = Submission("probe", "id-1", 1, None, None, {"text": "ok"})
    ask = workflow.on_submit(first.state, sub, FreshIds("id-2", "n-2"), validate=validate, render=render)
    bad = Submission("probe", "id-2", 2, "n-2", "human_ui", {"answer": 3})
    refusal = workflow.on_submit(ask.state, bad, FreshIds("id-3", "n-3"), validate=validate, render=render)
    assert isinstance(refusal, Refusal) and refusal.code == "invalid_output"
    assert refusal.details["errors"] == [{"path": "$.answer", "message": "must be a non-blank string"}]


def test_a_constrained_answer_must_be_one_of_the_options():
    options = ["One", "Two"]
    assert workflow.human_result_errors("ask", {"answer": "Two"}, options) == []
    assert workflow.human_result_errors("ask", {"answer": "Three"}, options) == [
        ("$.answer", "must be one of the offered options")
    ]
    # Exactly as offered: no trimming, no case folding.
    assert workflow.human_result_errors("ask", {"answer": "two"}, options) != []
    assert workflow.human_result_errors("ask", {"answer": " Two"}, options) != []
    # A shape error is reported as before, not as an option error.
    assert workflow.human_result_errors("ask", {"answer": " "}, options) == [
        ("$.answer", "must be a non-blank string")
    ]
    # Unconstrained, any non-blank text is an answer.
    assert workflow.human_result_errors("ask", {"answer": "Three"}) == []
