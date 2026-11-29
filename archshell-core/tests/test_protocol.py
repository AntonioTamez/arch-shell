"""Subprocess tests for the action protocol I/O matrix (story 1.2).

Each test runs the engine with a temporary project root as its working
directory and asserts the stdout message, the exit code, and the state file
bytes (unchanged on every refusal).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from conftest import Project as BaseProject
from conftest import run_engine, tool_payload

from archshell.adapters.state_store import LockHeld, StateStore
from archshell.domain.workflow import FLOWS


class Project(BaseProject):
    def state_path(self, feature: str = "probe") -> Path:
        return self.root / ".archshell" / "state" / f"{feature}.yaml"

    def prompt_path(self, action: dict) -> Path:
        return self.root.joinpath(*action["prompt_file"].split("/"))

    def lock_path(self, feature: str = "probe") -> Path:
        return self.root / ".archshell" / "locks" / f"{feature}.lock"

    def lock_is_free(self, feature: str = "probe") -> bool:
        try:
            with StateStore(self.root).locked(feature):
                return True
        except LockHeld:
            return False

    def state_bytes(self, feature: str = "probe") -> bytes | None:
        path = self.state_path(feature)
        return path.read_bytes() if path.exists() else None

    def next(self, feature: str = "probe") -> tuple[int, dict]:
        return self.engine("next", "--feature", feature)

    def submit(self, message: dict, feature: str = "probe") -> tuple[int, dict]:
        return self.engine(
            "submit", "--feature", feature, stdin=json.dumps(message).encode("utf-8")
        )


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return Project(tmp_path)


# A shape-correct result per action type (an `ask`/`confirm` result is checked).
RESULTS = {"llm_task": {"text": "ok"}, "ask": {"answer": "yes"}, "confirm": {"confirmed": True}}


def submission_for(action: dict, **overrides) -> dict:
    message = {
        "schema": "archshell/submit/v1",
        "feature": action["feature"],
        "action_id": action["action_id"],
        "revision": action["revision"],
        "result": RESULTS.get(action["type"], {"status": "done"}),
    }
    if action["type"] in ("ask", "confirm"):
        message["nonce"] = action["nonce"]
        message["source"] = "human_ui"
    message.update(overrides)
    return {k: v for k, v in message.items() if v is not None}


def assert_ok(code: int, msg: dict) -> dict:
    assert code == 0, msg
    assert msg["schema"] == "archshell/action/v1"
    return msg


def assert_refused(code: int, msg: dict, expected: str) -> None:
    assert code == 2, msg
    assert msg["schema"] == "archshell/error/v1"
    assert msg["code"] == expected
    assert set(msg) == {"schema", "code", "message", "details"}
    assert isinstance(msg["message"], str) and msg["message"]


def advance_to(project: Project, action_type: str, feature: str = "probe") -> dict:
    action = assert_ok(*project.next(feature))
    while action["type"] != action_type:
        action = assert_ok(*project.submit(submission_for(action), feature))
    return action


# --- matrix rows -------------------------------------------------------------


def test_first_next_issues_first_action_and_writes_state(project):
    assert project.state_bytes() is None
    action = assert_ok(*project.next())
    assert action["type"] == "llm_task"
    assert action["feature"] == "probe"
    assert action["revision"] == 1
    assert isinstance(action["action_id"], str) and action["action_id"]
    state = json.loads(project.state_bytes())
    assert state["schema"] == "archshell/state/v1"
    assert state["revision"] == 1
    assert state["action"] == action
    assert project.lock_is_free()


def test_repeat_next_returns_same_action_without_writing(project):
    first = assert_ok(*project.next())
    before = project.state_bytes()
    again = assert_ok(*project.next())
    assert again == first
    assert project.state_bytes() == before


def test_good_submit_returns_next_action_and_bumps_revision(project):
    first = assert_ok(*project.next())
    second = assert_ok(*project.submit(submission_for(first)))
    assert second["type"] == "ask"
    assert second["revision"] == first["revision"] + 1
    assert second["action_id"] != first["action_id"]
    assert isinstance(second["nonce"], str) and second["nonce"]
    third = assert_ok(*project.submit(submission_for(second)))
    assert third["type"] == "confirm"
    assert third["revision"] == 3
    assert json.loads(project.state_bytes())["action"] == third


def test_stale_revision_is_refused(project):
    first = assert_ok(*project.next())
    second = assert_ok(*project.submit(submission_for(first)))
    before = project.state_bytes()
    stale = submission_for(second, revision=first["revision"])
    assert_refused(*project.submit(stale), "stale_action")
    assert project.state_bytes() == before


def test_unknown_action_id_is_refused(project):
    first = assert_ok(*project.next())
    before = project.state_bytes()
    wrong = submission_for(first, action_id="00000000-0000-4000-8000-000000000000")
    assert_refused(*project.submit(wrong), "stale_action")
    assert project.state_bytes() == before


def test_unknown_action_id_on_ask_is_refused(project):
    ask = advance_to(project, "ask")
    before = project.state_bytes()
    wrong = submission_for(ask, action_id="00000000-0000-4000-8000-000000000000")
    assert wrong["nonce"] == ask["nonce"]
    assert_refused(*project.submit(wrong), "stale_action")
    assert project.state_bytes() == before


@pytest.mark.parametrize("kind", ["ask", "confirm"])
@pytest.mark.parametrize("nonce", ["not-the-nonce", None])
def test_nonce_mismatch_is_refused(project, kind, nonce):
    action = advance_to(project, kind)
    before = project.state_bytes()
    message = submission_for(action)
    if nonce is None:
        del message["nonce"]
    else:
        message["nonce"] = nonce
    assert_refused(*project.submit(message), "nonce_mismatch")
    assert project.state_bytes() == before


@pytest.mark.parametrize("kind", ["ask", "confirm"])
def test_nonce_reuse_is_refused(project, kind):
    action = advance_to(project, kind)
    consumed = submission_for(action)
    assert_ok(*project.submit(consumed))
    before = project.state_bytes()
    assert_refused(*project.submit(consumed), "stale_action")
    assert project.state_bytes() == before


@pytest.mark.parametrize("kind", ["ask", "confirm"])
@pytest.mark.parametrize("source", ["agent", None])
def test_result_not_from_the_ui_is_refused(project, kind, source):
    action = advance_to(project, kind)
    before = project.state_bytes()
    message = submission_for(action)
    if source is None:
        del message["source"]
    else:
        message["source"] = source
    assert_refused(*project.submit(message), "invalid_source")
    assert project.state_bytes() == before


def test_submit_before_any_next_is_refused(project):
    message = submission_for(
        {"type": "llm_task", "feature": "probe", "action_id": "x", "revision": 1}
    )
    assert_refused(*project.submit(message), "no_pending_action")
    assert project.state_bytes() is None


def test_submit_after_done_is_refused(project):
    done = advance_to(project, "done")
    before = project.state_bytes()
    assert_refused(*project.submit(submission_for(done)), "no_pending_action")
    assert project.state_bytes() == before
    assert assert_ok(*project.next()) == done


@pytest.mark.parametrize("command", ["next", "submit"])
def test_held_lock_is_refused(project, command):
    first = assert_ok(*project.next())
    before = project.state_bytes()
    with StateStore(project.root).locked("probe"):
        if command == "next":
            result = project.next()
        else:
            result = project.submit(submission_for(first))
    assert_refused(*result, "locked")
    assert project.state_bytes() == before
    assert project.lock_path().read_bytes() == f"{os.getpid()}\n".encode("ascii")


def test_held_lock_on_first_next_writes_no_state(project):
    with StateStore(project.root).locked("probe"):
        result = project.next()
    assert_refused(*result, "locked")
    assert project.state_bytes() is None


@pytest.mark.parametrize("command", ["next", "submit"])
def test_lock_file_left_by_a_killed_engine_is_recovered(project, command):
    first = assert_ok(*project.next())
    project.lock_path().write_bytes(b"12345\n")
    if command == "next":
        assert assert_ok(*project.next()) == first
    else:
        assert assert_ok(*project.submit(submission_for(first)))["revision"] == 2
    assert project.lock_is_free()


@pytest.mark.parametrize("command", ["next", "submit"])
@pytest.mark.parametrize(
    "args",
    [
        ["--feature", "Not_A_Slug"],
        ["--feature", "-probe"],
        ["--feature", "probe-"],
        ["--feature", ""],
        ["--feature", "a" * 65],
        ["--feature"],
        [],
        ["probe"],
    ],
)
def test_bad_feature_is_refused(project, command, args):
    assert_refused(*project.engine(command, *args), "invalid_feature")
    assert not (project.root / ".archshell").exists()


def test_extra_arguments_are_refused(project):
    assert_refused(*project.engine("next", "--feature", "probe", "--x"), "invalid_arguments")
    assert not (project.root / ".archshell").exists()


# --- llm_task prompt files -------------------------------------------------


def test_llm_task_carries_prompt_file_holding_the_prompt_exactly(project):
    action = assert_ok(*project.next())
    assert action["type"] == "llm_task"
    assert set(action) == {"schema", "type", "feature", "action_id", "revision", "prompt_file"}
    assert action["prompt_file"] == f".archshell/state/prompts/{action['action_id']}.md"
    raw = project.prompt_path(action).read_bytes()
    assert raw == FLOWS["probe"][0].text.encode("utf-8")
    assert not raw.startswith(b"\xef\xbb\xbf") and b"\r" not in raw


def test_repeat_next_keeps_the_same_prompt_file(project):
    first = assert_ok(*project.next())
    path = project.prompt_path(first)
    before = path.read_bytes()
    again = assert_ok(*project.next())
    assert again["prompt_file"] == first["prompt_file"]
    assert path.read_bytes() == before


def test_repeat_next_restores_a_missing_prompt_file(project):
    first = assert_ok(*project.next())
    path = project.prompt_path(first)
    path.unlink()
    state = project.state_bytes()
    assert assert_ok(*project.next()) == first
    assert path.read_bytes() == FLOWS["probe"][0].text.encode("utf-8")
    assert project.state_bytes() == state


def test_probe_report_llm_task_has_its_own_prompt_file(project):
    first = assert_ok(*project.next("probe-report"))
    assert project.prompt_path(first).read_bytes() == FLOWS["probe-report"][0].text.encode("utf-8")


def test_tampered_prompt_file_in_state_is_invalid_state(project):
    assert_ok(*project.next())
    state = json.loads(project.state_bytes())
    state["action"]["prompt_file"] = "../outside.md"
    tampered = (json.dumps(state, sort_keys=True, indent=2) + "\n").encode("utf-8")
    project.state_path().write_bytes(tampered)
    assert_refused(*project.next(), "invalid_state")
    assert not (project.root.parent / "outside.md").exists()
    assert project.state_bytes() == tampered


# --- question text -----------------------------------------------------------


@pytest.mark.parametrize(
    ("action_type", "options"), [("ask", ["Yes", "No"]), ("confirm", ["Confirm", "Decline"])]
)
def test_questions_carry_engine_header_and_options(project, action_type, options):
    action = advance_to(project, action_type)
    assert set(action) == {
        "schema", "type", "feature", "action_id", "revision",
        "question", "header", "options", "nonce",
    }
    assert action["header"] == "Probe"
    assert action["options"] == options
    assert assert_ok(*project.next()) == action


def test_pending_question_without_options_in_state_is_invalid_state(project):
    advance_to(project, "ask")
    state = json.loads(project.state_bytes())
    del state["action"]["options"]
    tampered = (json.dumps(state, sort_keys=True, indent=2) + "\n").encode("utf-8")
    project.state_path().write_bytes(tampered)
    assert_refused(*project.next(), "invalid_state")
    assert project.state_bytes() == tampered


# --- further refusals --------------------------------------------------------


def test_unknown_feature_is_refused(project):
    assert_refused(*project.next("some-feature"), "unknown_feature")
    assert not (project.root / ".archshell").exists()


def test_submit_unknown_feature_is_refused(project):
    message = submission_for(
        {"type": "llm_task", "feature": "some-feature", "action_id": "x", "revision": 1}
    )
    assert_refused(*project.submit(message, "some-feature"), "unknown_feature")
    assert not (project.root / ".archshell").exists()


def test_submit_feature_must_match_argument(project):
    first = assert_ok(*project.next())
    before = project.state_bytes()
    message = submission_for(first, feature="probe-report")
    assert_refused(*project.submit(message), "invalid_feature")
    assert project.state_bytes() == before


@pytest.mark.parametrize(
    "overrides",
    [
        {"schema": "archshell/action/v1"},
        {"revision": "1"},
        {"revision": True},
        {"action_id": 7},
        {"result": "yes"},
        {"result": None},
        {"verdict": "pass"},
        {"anything": 1},
    ],
)
def test_malformed_submit_is_invalid_message(project, overrides):
    first = assert_ok(*project.next())
    before = project.state_bytes()
    message = submission_for(first)
    message.update(overrides)
    message = {k: v for k, v in message.items() if v is not None}
    assert_refused(*project.submit(message), "invalid_message")
    assert project.state_bytes() == before


def test_corrupt_state_is_invalid_state(project):
    assert_ok(*project.next())
    project.state_path().write_bytes(b"{not json")
    assert_refused(*project.next(), "invalid_state")
    assert project.state_bytes() == b"{not json"
    assert project.lock_is_free()


# --- llm_task output validation (story 1.5) ----------------------------------


def invalid_submit(action: dict, result: dict | None = None) -> dict:
    return submission_for(action, result={} if result is None else result)


def test_invalid_output_reissues_the_step_with_errors_in_the_prompt(project):
    first = assert_ok(*project.next())
    retry = assert_ok(*project.submit(invalid_submit(first, {"text": ""})))
    assert retry["type"] == "llm_task"
    assert retry["revision"] == first["revision"] + 1
    assert retry["action_id"] != first["action_id"]
    assert retry["prompt_file"] != first["prompt_file"]
    raw = project.prompt_path(retry).read_bytes()
    assert raw.decode("utf-8") == (
        FLOWS["probe"][0].text
        + "\n\nYour previous answer did not match archshell/llm-text/v1:\n"
        + "- $.text: '' should be non-empty\n"
    )
    state = json.loads(project.state_bytes())
    assert (state["step"], state["attempts"], state["action"]) == (0, 1, retry)


def test_repeat_next_during_retry_keeps_the_retry_prompt(project):
    first = assert_ok(*project.next())
    retry = assert_ok(*project.submit(invalid_submit(first)))
    path = project.prompt_path(retry)
    before, state = path.read_bytes(), project.state_bytes()
    path.unlink()
    assert assert_ok(*project.next()) == retry
    assert path.read_bytes() == before
    assert project.state_bytes() == state


def test_retries_exhausted_is_invalid_output_and_state_unchanged(project):
    action = assert_ok(*project.next())
    for _ in range(2):
        action = assert_ok(*project.submit(invalid_submit(action)))
        assert action["type"] == "llm_task"
    before = project.state_bytes()
    code, msg = project.submit(invalid_submit(action, {"text": ""}))
    assert_refused(code, msg, "invalid_output")
    assert msg["details"] == {
        "output_schema": "archshell/llm-text/v1",
        "error_count": 1,
        "errors": [{"path": "$.text", "message": "'' should be non-empty"}],
    }
    assert project.state_bytes() == before
    assert assert_ok(*project.next())["revision"] == action["revision"] + 1  # restarted


def exhaust_retries(project) -> dict:
    action = assert_ok(*project.next())
    for _ in range(2):
        action = assert_ok(*project.submit(invalid_submit(action)))
    assert_refused(*project.submit(invalid_submit(action)), "invalid_output")
    return action


def test_next_after_exhausted_retries_restarts_them(project):
    last = exhaust_retries(project)
    fresh = assert_ok(*project.next())
    assert fresh["type"] == "llm_task"
    assert fresh["revision"] == last["revision"] + 1
    assert fresh["action_id"] != last["action_id"]
    assert project.prompt_path(fresh).read_bytes().decode("utf-8") == FLOWS["probe"][0].text
    state = json.loads(project.state_bytes())
    assert (state["step"], state["attempts"], state["errors"], state["action"]) == (0, 0, [], fresh)
    # The restarted step is idempotent again and gets a full retry cycle.
    assert assert_ok(*project.next()) == fresh
    action = fresh
    for _ in range(2):
        action = assert_ok(*project.submit(invalid_submit(action)))
        assert action["type"] == "llm_task"
    assert_refused(*project.submit(invalid_submit(action)), "invalid_output")
    assert_refused(*project.submit(invalid_submit(last)), "stale_action")


def test_valid_output_after_a_restart_advances(project):
    exhaust_retries(project)
    fresh = assert_ok(*project.next())
    ask = assert_ok(*project.submit(submission_for(fresh)))
    assert ask["type"] == "ask"


def test_next_with_max_retries_zero_keeps_the_pending_action(project):
    project.root.joinpath(".archshell").mkdir()
    project.root.joinpath(".archshell", "config.yaml").write_bytes(
        b"schema: archshell/config/v1\nmax_retries: 0\n"
    )
    first = assert_ok(*project.next())
    assert_refused(*project.submit(invalid_submit(first)), "invalid_output")
    before = project.state_bytes()
    assert assert_ok(*project.next()) == first
    assert project.state_bytes() == before


def test_next_restarts_an_unanswered_last_retry(project):
    action = assert_ok(*project.next())
    for _ in range(2):
        action = assert_ok(*project.submit(invalid_submit(action)))
    fresh = assert_ok(*project.next())
    assert fresh["revision"] == action["revision"] + 1
    assert_refused(*project.submit(submission_for(action)), "stale_action")
    assert assert_ok(*project.submit(submission_for(fresh)))["type"] == "ask"


def test_next_during_a_retry_cycle_refuses_an_invalid_config(project):
    first = assert_ok(*project.next())
    assert_ok(*project.submit(invalid_submit(first)))
    project.root.joinpath(".archshell", "config.yaml").write_bytes(b"max_retries: nope\n")
    before = project.state_bytes()
    assert_refused(*project.next(), "invalid_config")
    assert project.state_bytes() == before
    assert project.lock_is_free()


def test_next_ignores_an_invalid_config_when_no_retry_is_pending(project):
    first = assert_ok(*project.next())
    project.root.joinpath(".archshell", "config.yaml").write_bytes(b"max_retries: nope\n")
    assert assert_ok(*project.next()) == first


def test_valid_output_after_retry_advances(project):
    first = assert_ok(*project.next())
    retry = assert_ok(*project.submit(invalid_submit(first)))
    ask = assert_ok(*project.submit(submission_for(retry)))
    assert ask["type"] == "ask" and ask["revision"] == 3
    state = json.loads(project.state_bytes())
    assert (state["step"], state["attempts"], state["errors"]) == (1, 0, [])


def test_stale_submit_after_retry_is_refused_and_not_counted(project):
    first = assert_ok(*project.next())
    retry = assert_ok(*project.submit(invalid_submit(first)))
    before = project.state_bytes()
    assert_refused(*project.submit(invalid_submit(first)), "stale_action")
    assert project.state_bytes() == before
    second = assert_ok(*project.submit(invalid_submit(retry)))
    assert second["type"] == "llm_task"


def test_ask_result_content_is_shape_checked(project):
    ask = advance_to(project, "ask")
    before = project.state_bytes()
    code, reply = project.submit(submission_for(ask, result={"anything": 1}))
    assert_refused(code, reply, "invalid_output")
    assert reply["details"]["errors"] == [
        {"path": "$", "message": "unexpected property 'anything'"},
        {"path": "$", "message": "'answer' is a required property"},
    ]
    assert project.state_bytes() == before
    confirm = assert_ok(*project.submit(submission_for(ask)))
    assert confirm["type"] == "confirm"


# --- acceptance criteria -----------------------------------------------------


def test_probe_flow_runs_every_action_type_to_done(project):
    action = assert_ok(*project.next())
    seen = [(action["type"], action["revision"])]
    while action["type"] != "done":
        action = assert_ok(*project.submit(submission_for(action)))
        seen.append((action["type"], action["revision"]))
    assert seen == [
        ("llm_task", 1),
        ("ask", 2),
        ("confirm", 3),
        ("instruct_agent", 4),
        ("done", 5),
    ]


def test_probe_report_flow_ends_with_report(project):
    first = assert_ok(*project.next("probe-report"))
    assert first["type"] == "llm_task"
    report = assert_ok(*project.submit(submission_for(first), "probe-report"))
    assert report["type"] == "report"
    assert report["revision"] == 2
    before = project.state_bytes("probe-report")
    assert_refused(*project.submit(submission_for(report), "probe-report"), "no_pending_action")
    assert project.state_bytes("probe-report") == before


def test_three_invalid_llm_task_results_end_in_invalid_output(project):
    action = assert_ok(*project.next())
    replies = []
    for _ in range(3):
        code, msg = project.submit(invalid_submit(action))
        replies.append(msg)
        if msg["schema"] == "archshell/action/v1":
            action = msg
    assert [m.get("type") for m in replies[:2]] == ["llm_task", "llm_task"]
    assert replies[2]["schema"] == "archshell/error/v1"
    assert_refused(code, replies[2], "invalid_output")


def test_state_file_is_sorted_key_json_with_lf(project):
    assert_ok(*project.next())
    raw = project.state_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n")
    state = json.loads(raw)
    assert raw.decode("utf-8") == json.dumps(state, sort_keys=True, indent=2) + "\n"


# --- project root: nearest ancestor holding .archshell/ (retro R4) ----------


def test_next_and_submit_from_a_subfolder_use_the_project_root(project):
    first = assert_ok(*project.next())
    deep = project.root / "src" / "deep"
    deep.mkdir(parents=True)
    assert assert_ok(*run_engine(deep, "next", "--feature", "probe")) == first
    second = assert_ok(
        *run_engine(
            deep, "submit", "--feature", "probe",
            stdin=json.dumps(submission_for(first)).encode("utf-8"),
        )
    )
    assert second["revision"] == 2
    assert json.loads(project.state_bytes())["revision"] == 2
    assert not (project.root / "src" / ".archshell").exists()
    assert not (deep / ".archshell").exists()


def test_first_next_with_no_archshell_above_uses_the_cwd(tmp_path):
    here = tmp_path / "fresh"
    here.mkdir()
    assert assert_ok(*run_engine(here, "next", "--feature", "probe"))["revision"] == 1
    assert (here / ".archshell" / "state" / "probe.yaml").exists()


def test_guard_write_uses_the_same_project_root(project):
    assert_ok(*project.next())
    sub = project.root / "sub"
    sub.mkdir()
    target = (project.root / ".archshell" / "state" / "probe.yaml").as_posix()
    code, output = run_engine(
        sub, "guard-write", "--host", "claude-code",
        stdin=json.dumps(tool_payload(sub, "Write", target)).encode("utf-8"),
    )
    assert code == 0
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_root_walk_stops_at_a_repository_root(tmp_path):
    # An .archshell/ in an unrelated outer folder is never adopted.
    (tmp_path / ".archshell").mkdir()
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    work = repo / "src"
    work.mkdir()
    assert assert_ok(*run_engine(work, "next", "--feature", "probe"))["revision"] == 1
    assert (work / ".archshell" / "state" / "probe.yaml").exists()
    assert not (tmp_path / ".archshell" / "state").exists()


# --- prompt file cleanup -------------------------------------------------------


def prompt_files(project) -> list[str]:
    folder = project.root / ".archshell" / "state" / "prompts"
    return sorted(f.name for f in folder.iterdir()) if folder.exists() else []


def test_accepted_submit_deletes_the_answered_prompt(project):
    first = assert_ok(*project.next())
    assert project.prompt_path(first).exists()
    assert_ok(*project.submit(submission_for(first)))
    assert prompt_files(project) == []


def test_retry_replaces_the_prompt_file(project):
    first = assert_ok(*project.next())
    retry = assert_ok(*project.submit(invalid_submit(first)))
    assert prompt_files(project) == [retry["action_id"] + ".md"]
    assert project.prompt_path(retry).read_bytes().decode("utf-8").startswith(
        FLOWS["probe"][0].text + "\n\nYour previous answer did not match"
    )


def test_restart_after_exhausted_retries_replaces_the_prompt_file(project):
    last = exhaust_retries(project)
    fresh = assert_ok(*project.next())
    assert fresh["action_id"] != last["action_id"]
    assert prompt_files(project) == [fresh["action_id"] + ".md"]


def test_refused_submit_keeps_the_pending_prompt(project):
    first = assert_ok(*project.next())
    assert_refused(*project.submit(submission_for(first, action_id="nope")), "stale_action")
    assert prompt_files(project) == [first["action_id"] + ".md"]


def test_a_full_flow_leaves_no_prompt_files(project):
    action = assert_ok(*project.next())
    while action["type"] != "done":
        action = assert_ok(*project.submit(submission_for(action)))
    assert prompt_files(project) == []


# --- config read only where it matters (retro R10) ---------------------------


def test_submit_of_a_step_without_output_schema_ignores_an_invalid_config(project):
    ask = advance_to(project, "ask")
    project.root.joinpath(".archshell", "config.yaml").write_bytes(b"max_retries: nope\n")
    assert assert_ok(*project.submit(submission_for(ask)))["type"] == "confirm"


def test_submit_of_an_llm_task_still_refuses_an_invalid_config(project):
    first = assert_ok(*project.next())
    project.root.joinpath(".archshell", "config.yaml").write_bytes(b"max_retries: nope\n")
    before = project.state_bytes()
    assert_refused(*project.submit(submission_for(first)), "invalid_config")
    assert project.state_bytes() == before


# --- nested .archshell/ is guarded too (R4 review) ----------------------------


@pytest.mark.parametrize(
    "path",
    ["sub/.archshell/state/probe.yaml", "a/b/.ARCHSHELL/x", "sub/.archshell", "sub/.archshell./x"],
)
def test_guard_write_blocks_a_nested_archshell_folder(project, path):
    code, verdict = project.engine(
        "guard-write", stdin=json.dumps({"schema": "archshell/hook/v1", "path": path}).encode("utf-8")
    )
    assert code == 0
    assert (verdict["verdict"], verdict["code"]) == ("block", "protected_path")


@pytest.mark.parametrize("path", ["src/archshell/x.py", "docs/.archshell-notes.md"])
def test_guard_write_allows_names_that_only_look_like_archshell(project, path):
    code, verdict = project.engine(
        "guard-write", stdin=json.dumps({"schema": "archshell/hook/v1", "path": path}).encode("utf-8")
    )
    assert code == 0
    assert verdict["verdict"] == "allow"


def test_submit_with_no_state_is_no_pending_action_even_with_an_invalid_config(project):
    project.root.joinpath(".archshell").mkdir()
    project.root.joinpath(".archshell", "config.yaml").write_bytes(b"max_retries: nope\n")
    message = submission_for(
        {"type": "llm_task", "feature": "probe", "action_id": "x", "revision": 1}
    )
    assert_refused(*project.submit(message), "no_pending_action")
