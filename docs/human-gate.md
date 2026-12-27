# The gate for decisions about people

In Claude Code, a hook looks at every action that reaches other people before it happens.
An ordinary send needs the human's permission. An action on which a person's life, health
or reputation depends needs the human's signature on exactly this action. The rule behind
it is [`human-decides`](../rules/README.md#priority-zero-human-decides), and the signature
comes from the [decision queue](decisions.md#signed-answers).

One function decides: `decide` in [src/decisions/gate.py](../src/decisions/gate.py). One
table holds what it can answer: `STATES` in the same file, and [below](#states-and-answers).

## Two levels

**Level 1, an ordinary send.** Mail, messages, published pages and shared documents go out
only when a human permitted it. Two things are a permission: the human's own allow rule for
the tool in Claude Code, and the human's **Yes** in the client's prompt for this one send.
The gate reads the rules in the user's settings file and in the project's local settings
file, where the client saves "don't ask again". If one covers the tool, the gate asks
nothing. If none does, it has the client ask, in every permission mode, so auto mode and
`bypassPermissions` do not send on their own. The prompt says that the agent did not mark
the send as a decision about a person.

**Level 2, a decision about a person.** The action is refused until the human has approved
exactly this action. With an enrolled passkey only the signature in the Decisions tab
counts. A button in the chat counts only where no passkey is enrolled. A changed letter does
not become an ordinary send: another text to the same place is refused too, and so is the
marked text sent another way.

## How an action is marked and signed

The agent marks an action by asking about it. There is no other mark, and what the agent
does not mark is level 1.

1. The agent asks with `decision_update`: `{op: ask, key, context, action: {tool, input}}`.
   `action` is the call it wants to make: the tool's name and its whole input. `context`
   holds the facts, the risks and what is not known.
2. The server writes the title, the question and the two options. The question shows the
   tool and every field of the input, so the addressee and the text are in it, and the
   SHA-256 of the whole. A character that would not be seen is written out. A file the input
   names is shown with its size and its SHA-256. The agent cannot word any of this.
3. The human signs in the Decisions tab. Without an enrolled passkey, the answer of
   `decision_update` holds the input for `AskUserQuestion`. The agent passes it on
   unchanged, the human presses a button, and the agent records the answer with
   `answer_from_chat`, so the queue shows it. The record alone approves nothing.
4. The agent makes exactly that call. The gate writes the question again from the call,
   compares it with the signed one and lets the call through once. The client does not ask
   a second time.

A question shows at most 4,000 characters. A longer action is refused at step 1, because the
human could not read what they sign.

## States and answers

The gate checks in this order, and the first state that holds is the answer. A refusal uses
nothing up and says what to do next.

| State | When | Answer |
|---|---|---|
| `kept` | A file tool writes the gate's state, the log of the decisions, the passkeys, the registry of the workspaces or a transcript | refuse |
| `unasked` | A file tool writes a settings file, or git's list of a repository's files, in `bypassPermissions`, in plan mode or in a mode the gate does not know, where the client may ask nobody | refuse |
| `guarded` | A file tool writes one of these in any other mode, or the code the gate runs | the client asks |
| `unreadable` | The input holds more than 100,000 values, is nested too deeply, names a file to write by a path of more than 4,096 characters, or is no tool call at all | refuse |
| `broken` | The log, the passkey file or the gate's own state cannot be read or does not verify, or the log holds signatures and no passkey is enrolled any more | refuse |
| `missing` | The queue no longer holds the question | refuse |
| `withdrawn` | The question was withdrawn | refuse |
| `changed` | The question on record is not this action: a file changed, or the question was revised | refuse |
| `rejected` | The human decided against it | refuse |
| `used` | The approval let one action through already, or an outcome was recorded on it | refuse |
| `unsigned` | The answer came from the chat, from the tab without the passkey, or from another key | refuse |
| `corrected` | The human added words to the approval, or commented after it | refuse |
| `waiting` | The human has not decided | refuse |
| `unproven` | The client's own record of this session does not show the pressed button | refuse |
| `expired` | A signature is older than 24 hours, a button older than one | refuse |
| `signed` | The enrolled passkey signed exactly this action | allow, once |
| `pressed` | The button was pressed under exactly this action, and no passkey is enrolled | allow, once |
| `other` | Not marked itself, but like a marked action that is still open, or was decided within a day and not used: it carries that action's text, or it is the same call with another text | refuse, and say what differs |
| `similar` | Not marked, and it only shares a value with such an action: the addressee, the sender, a channel | the client asks, whatever rule covers the tool |
| `unpermitted` | Not marked, a tool that sends, and no rule of the human covers it | the client asks |
| `permitted` | Not marked, a tool that sends, and a rule of the human covers it, or the client itself refuses what nobody allowed | no decision; a note says that it was not marked |
| `quiet` | Not marked, and the tool sends nothing | nothing |

An approval is used up when the gate lets the call through, even if something else stops the
call after that, such as plan mode. An agent that no longer wants a marked action withdraws
the question, or records an outcome on an answered one. Then calls like it are ordinary again.

## A decision without an action

A decision about another person is signed too when the agent only answers and the human
acts, such as the dose a parent gives a child. The gate has nothing to hold there. The agent
answers in full at once and asks with `ask` and no `action`: the question, the options and
the facts are its own words. The human signs that question in the Decisions tab like any
other. Where no passkey is enrolled, the agent shows the same question with the client's
buttons and records the answer with `answer_from_chat`. Such a decision never lets an action
through, because its question names none. Both kinds go into the group `About a person`, so
`decision_view` lists them together.

What counts as about a person is the rule's to say. In short: also the announcement of a
relative's death, a review that names a worker, switching on a program that decides about
real people, and a call for help the agent makes itself. Anything else published about people
who have died is not. What people have the agent do about their own health is not either,
unless a dose or a medical record changes. Words to the human are no action. The gate never
holds an answer in the chat, so "call for help now" always arrives at once.

## Threats

| Threat | What holds it |
|---|---|
| The model answers its own question through the web UI's routes or `answer_from_chat` | Such an answer carries no signature of the enrolled passkey: `unsigned` |
| The model feeds the hook a report of a button nobody pressed | At the send, the gate looks for the question, the answer and its time in the client's own record of this session, by the id the client gave the question: `unproven`. An answer the model put into its question itself is refused there too |
| The text or the addressee changes after the signature | The call is not the marked one any more. The signed text to somebody else, and another text to the same place, are `other`. A message that only shares the addressee is `similar`. The content of a file is part of the question: `changed` |
| A replay | An approval is taken by creating a file named after the signature, not after its place in the log, and only one process can create it: `used` |
| Two sessions send at the same time | The same file: one passes, the other is refused |
| A marked action through a tool the list does not know | The hook runs for every MCP tool, and a call that carries the marked text is `other`, whatever the tool is called. Reading and drafting go on |
| A shell command | Not held. See the next section |

## What the gate cannot see

- **Shell commands.** `Bash` can send mail or call an API, and the gate does not look at it.
  Nor does it see a click on a page in a browser, or a command given to a terminal tool. An
  agent can ask about such an action and have it signed, and is told that nothing holds it.
- **An action nobody marked.** The gate cannot tell that a text is about a person. The human
  sees at each send that it was not marked.
- **A marked text in other words**, sent to somebody else, or as part of a longer text. That
  is a new message to the gate, and so level 1.
- **A tool its list does not know**, at level 1. The list goes by words in the tool's name
  (`READS`, `SENDS`, `CHANGES`, `THINGS` and `SHARED` in the gate's file). An `ask` rule in
  Claude Code's own settings covers such a tool.
- **What a tool sends by reference**, such as a stored draft or a document's id. The question
  says that the text itself is not shown. A file is read when the gate checks it, a moment
  before the tool reads it.
- **A letter that looks like another**, such as a Cyrillic one in a Latin address. The question
  shows it as it is, and what is signed is what is sent.
- **Clients without this hook**, and sessions that switch hooks off (`disableAllHooks`,
  `--bare`). Cloud sessions do not read the user's local settings, so the hook is not there.
- **A process with the user's own rights** that writes the gate's state, the transcript, the
  signer file or the settings itself, or enrolls the first passkey before the user does. The
  same limits stand in [Signed answers](decisions.md#signed-answers).
- **Another extension of the client.** A hook that rewrites the call or answers the question
  for the user, or a mod that approves what this hook refused.
- **A permission given for one session** (`--allowedTools`) or by an administrator's managed
  settings. In auto mode and `bypassPermissions` the gate asks once more, and a run without a
  human is refused. An allow rule in the user's settings file is seen.

## Speed and failure

The hook reads files and asks no service, so it works while the daemon is down. Measured on
2026-12-26 on an Apple silicon Mac, from the start of the process to its end, 15 runs each:
about 50 ms for an ordinary send or a tool that sends nothing, and about 200 ms for a marked
action, or a call like one, in a queue of 184 events with 61 signed answers. Other tools, such
as the shell and the editor, never start it.

Whatever fails once a mark is found is a refusal (`broken`). If the hook itself cannot run or
takes longer than 15 seconds, the client refuses every tool that may send, because its entry
carries `onFailure: block`. For the other MCP tools the client says that a hook failed and
goes on, so a broken gate does not stop work that sends nothing. A marked action through a tool
whose name does not say that it sends then goes on too, with that notice.

## Install and remove

Setup offers the gate beside the other hooks, and `--yes` accepts it. `--skip-human-gate`
leaves it out, and so does the setup of a cloud environment, where no human answers. The gate
needs Claude Code 2.1.295 or later. Where there is a fingerprint reader,
[enroll a passkey](decisions.md#signed-answers) next: until then a button is enough. The gate
on its own:

```bash
.venv/bin/python scripts/install_human_gate.py --dry-run   # say what would change
.venv/bin/python scripts/install_human_gate.py             # install or refresh
.venv/bin/python scripts/install_human_gate.py --remove    # take it out again
```

The hook runs from the installation, not from a copy, so an update of the installation
updates it. Run the command again after an update that changes the list of tools. The
[uninstaller](install.md#uninstall) takes the entries out before the installation goes: an
entry left behind has the client refuse every send. The gate keeps its state in `human-gate/`
of the service's private state directory: which actions were asked about, which buttons were
pressed, which approvals were used. It holds digests and names, never a text, for 90 days.

## What the client documents

Read on 2026-12-26 at `code.claude.com/docs/en`:

- A hook answers `allow`, `deny`, `ask` or `defer`. Of several hooks, `deny` wins over
  `defer`, `ask` and `allow`. The client's own deny and ask rules hold whatever a hook says
  ([hooks](https://code.claude.com/docs/en/hooks#pretooluse-decision-control)).
- `deny` holds in every permission mode, `bypassPermissions` included
  ([hooks guide](https://code.claude.com/docs/en/hooks-guide#hooks-and-permission-modes)). In
  auto mode an `ask` goes to the prompt and not to the classifier
  ([hooks](https://code.claude.com/docs/en/hooks#pretooluse-ask-decisions-in-auto-mode)). In
  plan mode an `allow` lets nothing through that writes
  ([permissions](https://code.claude.com/docs/en/permissions#hook-approvals-in-plan-mode)).
- Without a hook, auto mode lets a classifier decide in place of the human,
  `bypassPermissions` asks nobody, and `dontAsk` refuses what no rule allows
  ([permission modes](https://code.claude.com/docs/en/permission-modes#available-modes)).
- "Don't ask again" is saved in the local settings at the repository's root, for a worktree in
  the main checkout ([permissions](https://code.claude.com/docs/en/permissions#permission-system)).
- `onFailure: block` refuses the call when a hook cannot start, fails or times out, from
  version 2.1.295
  ([hooks](https://code.claude.com/docs/en/hooks#block-the-action-when-a-hook-fails)).
- The report of `AskUserQuestion` holds the questions, the chosen label, typed words, notes
  and a timeout
  ([SDK reference](https://code.claude.com/docs/en/agent-sdk/typescript#askuserquestion-2)).
- A mod can approve what a hook refused in some setups
  ([permissions](https://code.claude.com/docs/en/permissions#precedence-among-rules-hooks-and-mods)).

Tried with Claude Code 2.1.352 on 2026-12-26, with a local stand-in for the model's API and a
home directory of its own, because the documentation does not say it:

- An `ask` prompts in `bypassPermissions` too, and even when an allow rule covers the tool.
  That is why the gate reads the rules itself.
- A hook's message stands beside the call only after the human answered. The reason of an
  `ask` stands in the prompt, so the note about the missing mark goes there.
- An answer the model writes into `AskUserQuestion` is dropped and never reported. A pressed
  button is reported as its label, a typed answer as the typed words.
- The whole way, installed by its installer, once on a signature (of a software passkey) and
  once on a pressed button: an ordinary send was asked about, a changed text and the same text
  through an unlisted tool were refused, and the approved letter reached the server once,
  without a second prompt.

## Other clients

Only Claude Code has this hook. Another client needs an event before each tool call that
carries the tool's name and its whole input and can refuse the call. For level 1 it also
needs a way to have the client ask the human, and for the button the client's own report of
which button was pressed under which question. The deciding code would stay the same.

## The owner's decision, sentence by sentence

| The owner's words of 2026-12-26 | Code | Tests |
|---|---|---|
| An AI may send something only when the sending was explicitly permitted, | `_permitted`, `unpermitted` | `test_an_ordinary_send_nobody_allowed_is_asked_about_in_every_mode`, `test_a_rule_of_the_human_is_a_permission_and_never_a_second_question`, `test_dont_ask_again_is_read_where_the_client_saves_it` |
| otherwise it may not. | `onFailure: block`, and the client's refusal of a prompt nobody answers | `test_a_run_without_a_human_is_left_to_the_client_only_where_the_client_refuses_by_itself`, `test_an_event_the_hook_cannot_read_ends_it_with_a_failure`, `test_a_fresh_installation_writes_three_entries_and_the_client_blocks_a_send_when_the_first_fails` |
| A decision about a person (life, health, reputation) is acted on only after the human's fingerprint on the Mac, | `_about_a_person`, `_answered` | `test_a_signed_approval_lets_exactly_this_action_through_once`, `test_an_answer_the_passkey_did_not_sign_is_no_signature`, `test_another_text_or_addressee_than_the_signed_one_is_refused`, `test_another_text_to_the_same_place_is_refused_however_a_tool_names_the_place`, `test_a_button_does_not_count_where_a_passkey_is_enrolled` |
| or a button in the chat where there is no fingerprint (another system and so on). | `heard`, `_button`, `_on_record` | `test_a_pressed_button_lets_exactly_this_action_through_once`, `test_a_report_the_client_never_wrote_is_refused`, `test_a_typed_yes_words_beside_a_button_and_a_question_that_ran_out_are_no_button` |
| A decision about another person is signed even when the AI only answers. | `ask` without `action` | `test_a_decision_without_an_action_is_signed_and_lets_nothing_through` |
| Words to the human are never held. | `seen` | `test_the_list_names_what_sends_and_the_two_matchers_split_what_the_hook_sees` |

## Sources

[src/decisions/gate.py](../src/decisions/gate.py) (the table, the two levels, the marks and
the approvals taken), [src/decisions/action.py](../src/decisions/action.py) (the question
about one exact action), [scripts/human_gate.py](../scripts/human_gate.py) (the hook's
process), [scripts/install_human_gate.py](../scripts/install_human_gate.py),
[src/uninstall.py](../src/uninstall.py), and the tests
[tests/test_human_gate.py](../tests/test_human_gate.py), which ask the hook's real process, and
[tests/test_human_gate_installer.py](../tests/test_human_gate_installer.py).
