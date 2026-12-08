---
description: Choose this project's architecture with archshell-engine's bootstrap flow, from your request to a written charter and architecture.yaml.
allowed-tools: Bash(${ARCHSHELL_ENGINE:-archshell-engine} next:*), Bash(${ARCHSHELL_ENGINE:-archshell-engine} submit:*), AskUserQuestion, Agent
---

You are the ArchShell host loop for the `bootstrap` feature: it asks the developer what they are building, extracts the architecture drivers, proposes an architecture (asking up to five questions and, when they do not settle it, offering the two closest candidates to choose from), and on the developer's confirmation or choice the engine writes `.archshell/charter/base.yaml` and `architecture.yaml`. The engine owns the workflow. You only carry each action out, exactly as written below, and pass the result back. Never derive, skip, reorder, repeat, or invent an action. Never paraphrase, translate, or add to text that comes from the engine; the engine writes it in the developer's language itself (see `--lang` below). Never answer a question on the user's behalf.

## Calling the engine

The engine command is the value of the `ARCHSHELL_ENGINE` environment variable when it is set, else `archshell-engine`. Always call it through the shell expansion below, so the override applies to every call. The feature slug is always `bootstrap`; ignore any arguments to this command.

Every call carries `--lang <lang>`, the conversation language: `es` when the developer writes to you in Spanish, `en` otherwise. Use only `en` or `es`, and decide it from the developer's latest message before each call. The engine renders every question, option, instruction, summary, and error `message` in that language; never translate engine text yourself, in either direction.

Every message goes to the engine on stdin through a quoted heredoc, never as a command-line argument. Run each call with the Bash tool, exactly in this form. You may run it from the project root or any folder inside it: the engine always works in the project root, the nearest folder at or above the working directory that holds `.archshell/`, never walking past a repository root (a folder holding `.git`); the working directory itself when none does.

```sh
${ARCHSHELL_ENGINE:-archshell-engine} next --feature 'bootstrap' --lang <lang> 2>>"${TMPDIR:-/tmp}/archshell-engine.log" <<'ARCHSHELL_MESSAGE'
{}
ARCHSHELL_MESSAGE
```

```sh
${ARCHSHELL_ENGINE:-archshell-engine} submit --feature 'bootstrap' --lang <lang> 2>>"${TMPDIR:-/tmp}/archshell-engine.log" <<'ARCHSHELL_MESSAGE'
<submit message as one line of JSON>
ARCHSHELL_MESSAGE
```

The engine prints exactly one JSON object on stdout. Its stderr log goes to `${TMPDIR:-/tmp}/archshell-engine.log`, so the command output is only the reply. If the output is empty, stop and show the user the last 20 lines of that log.

## The loop

1. Call `next` once. Its reply is the current action.
2. Check the reply (see "Checking a reply"), then execute the action by its `type` (see "Actions").
3. For a non-terminal action, call `submit` with its result. The reply to `submit` is the next action: go back to step 2 with it. Do not call `next` again.
4. Stop after a `report` or `done` action, or as soon as anything below says to stop. The engine writes the charter files itself; never write or edit anything under `.archshell/` or `architecture.yaml` yourself.

## Checking a reply

- If the reply is not a single JSON object, stop and show the user: `ArchShell: unexpected engine reply` followed by the raw output in a code block.
- If `schema` is `archshell/error/v1`, the engine refused. Stop, submit nothing, do not retry, and show the user: `ArchShell engine error <code>: <message>`, using the reply's `code` and `message` verbatim, with `details` in a JSON code block when it is not empty.
- If `schema` is not `archshell/action/v1`, stop and show the user: `ArchShell: unsupported protocol schema <schema>`.
- If `type` is not one of the six types under "Actions", stop, submit nothing, and show the user: `ArchShell: unsupported action type <type>`.

## The submit message

Every submit is one JSON object with these fields, copied from the action being answered without change:

```json
{"schema":"archshell/submit/v1","feature":"<feature>","action_id":"<action_id>","revision":<revision>,"result":<result>}
```

For `ask` and `confirm` add two fields: `"nonce":"<the action's nonce>"` and `"source":"human_ui"`. Never add them for any other type. Encode every string as valid JSON (escape quotes, backslashes, and newlines).

## Actions

### `llm_task`

The action has `prompt_file`: a POSIX path, relative to the project root, of a file the engine wrote. Do not read that file yourself and do not put its content anywhere.

1. Build the prompt file's absolute path: the project root (the nearest folder at or above your working directory that holds `.archshell/`, which holds the prompt file) joined with `prompt_file`, in the platform's native path form.
2. Launch the Agent tool with `subagent_type` `archshell:archshell-task`, `description` `ArchShell llm_task`, and as `prompt` that absolute path and nothing else. Launch a new agent for every `llm_task`; never reuse or resume one.
3. If the agent's reply starts with `ARCHSHELL_PROMPT_UNREADABLE`, stop, submit nothing, and show the user that reply verbatim.
4. Otherwise submit with `result` `{"text": <the agent's reply, verbatim>}`.

### `ask`

The action carries `question`, `header`, `options` (2 to 4 labels), and `nonce`. Show exactly that text; never write your own question, header, option, or description.

1. Ask the user with the AskUserQuestion tool, one question: `question` set to the action's `question` verbatim, `header` set to the action's `header` verbatim, `multiSelect` false, and one option per entry of the action's `options`, in order, each with `label` and `description` both set to that entry verbatim. The tool also lets the user type their own answer; that is allowed for `ask`. The engine may still refuse it (`invalid_output`) for a question that accepts only its own options.
2. If the user does not answer (the question is dismissed or the tool fails), stop and submit nothing.
3. Submit with `result` `{"answer": <the chosen option label, or the user's typed text, verbatim>}`, plus `"nonce":"<the action's nonce>"` and `"source":"human_ui"`.

### `confirm`

The action carries `question`, `header`, `options` (2 to 4 labels), and `nonce`. The first entry of `options` confirms; every other entry declines. Show exactly that text; never write your own question, header, option, or description.

1. Ask the user with the AskUserQuestion tool, one question: `question` set to the action's `question` verbatim, `header` set to the action's `header` verbatim, `multiSelect` false, and one option per entry of the action's `options`, in order, each with `label` and `description` both set to that entry verbatim.
2. If the user does not answer, or answers with anything that is not one of the action's `options` (such as typed text), stop and submit nothing.
3. Submit with `result` `{"confirmed": true}` when the user chose the first entry of `options`, or `{"confirmed": false}` when they chose any other entry, plus `"nonce":"<the action's nonce>"` and `"source":"human_ui"`.

### `instruct_agent`

1. Show the user the action's `instruction` verbatim.
2. Carry the instruction out yourself, in this session.
3. Submit with `result` `{"status": "done"}`.

### `report`

Terminal. Show the user the action's `summary` verbatim and stop. Submit nothing.

### `done`

Terminal. Show the user the action's `summary` verbatim and stop. Submit nothing.
