# The gate for decisions about people

In Claude Code, a hook looks at every action that reaches other people before it happens.
An ordinary send needs the human's permission. An action on which a person's life, health
or reputation depends needs the human's signature on exactly this action. The rule behind
it is [`human-decides`](../rules/README.md#priority-zero-human-decides), and the signature
comes from the [decision queue](decisions.md#signed-answers).

One function decides, and one table holds what it can answer:
[States and answers](#states-and-answers).

## Two levels

**Level 1, an ordinary send.** Mail, messages, published pages and shared documents go out
only when a human permitted it. Two things are a permission: the human's own allow rule for
the tool in Claude Code, and the human's **Yes** in the client's prompt for this one send.
The gate reads the rules in the user's settings file and in the project's local settings
file. If one covers the tool, it asks nothing. If none does, it has the client ask, in every
permission mode, so auto mode and `bypassPermissions` do not send on their own. The prompt
says that the agent did not mark the send as a decision about a person.

**Level 2, a decision about a person.** The action is refused until the human has approved
exactly this action. With an enrolled passkey only the signature in the Decisions tab
counts. A button in the chat counts only where no passkey is enrolled.

## How an action is marked and signed

The agent marks an action by asking about it. There is no other mark, and what the agent
does not mark is level 1.

1. The agent asks with `decision_update`: `{op: ask, key, action: {tool, input}, context}`.
   `action` is the call it wants to make: the tool's name and its whole input. `context`
   holds the facts, the risks and what is not known.
2. The server writes the title, the question and the two options. The question shows the
   tool and every field of the input, so the addressee and the text are in it, and the
   SHA-256 of the whole. A character that would not be seen is written out. A file the input
   names is shown with its size and its SHA-256. The agent cannot word any of this.
3. The human signs in the Decisions tab. Without an enrolled passkey, the answer of
   `decision_update` holds the input for `AskUserQuestion`. The agent passes it on
   unchanged, and the human presses a button.
4. The agent makes exactly that call. The gate writes the question again from the call,
   compares it with the signed one and lets the call through once.

A question shows at most 4,000 characters. A longer action is refused at step 1, because the
human could not read what they sign.

## States and answers

The gate goes through the states in this order, and the first one that holds decides. A
refusal uses nothing up and says what to do next.

| State | When | Answer |
|---|---|---|
| `waiting` | Marked, and the human has not decided | refuse |
| `rejected` | The human decided against it | refuse |
| `unsigned` | The answer came from the chat, from the tab without the passkey, or from another key | refuse |
| `unproven` | The client's own record of this session does not show the pressed button | refuse |
| `corrected` | The human added words to the approval, or commented after it | refuse |
| `withdrawn` | The question was withdrawn | refuse |
| `expired` | A signature is older than 24 hours, a button older than one | refuse |
| `used` | The approval let one action through already, or an outcome was recorded on it | refuse |
| `changed` | The question on record is not this action: a file changed, or the question was revised | refuse |
| `other` | Not marked itself, but it shares its addressee or its text with a marked action that is still open or approved | refuse, and say what differs |
| `missing` | The queue no longer holds the question | refuse |
| `broken` | The log, the passkey file or the gate's own state cannot be read or does not verify | refuse |
| `signed` | The enrolled passkey signed exactly this action | allow, once |
| `pressed` | The button was pressed under exactly this action, and no passkey is enrolled | allow, once |
| `unpermitted` | Not marked, a tool that sends, and no rule of the human covers it | the client asks |
| `permitted` | Not marked, a tool that sends, and a rule of the human covers it, or the client itself refuses what nobody allowed | no decision; a note says that it was not marked |
| `quiet` | Not marked, and the tool sends nothing | nothing |

## A decision without an action

A decision about another person is signed too when the agent only answers and the human
acts, such as the dose a parent gives a child. The gate has nothing to hold there. The agent
answers in full at once and asks with `ask` and no `action`: the question, the options and
the facts are its own words. The human signs that question in the Decisions tab like any
other. Where no passkey is enrolled, the agent shows the same question with the client's
buttons and records the answer with `answer_from_chat`. Such a decision never lets an action
through, because its question names none. Both kinds go into the group `About a person`, so
`decision_view` lists them together.

What counts as about a person is the rule's to say. In short: also something published about
a dead person, a review that names a worker, switching on a program that decides about real
people, and a call for help the agent makes itself. What people have the agent do about
their own health is not, unless a dose or a medical record changes. Words to the human are
no action. The gate never holds an answer in the chat, so "call for help now" always arrives
at once.

## Threats

| Threat | What holds it |
|---|---|
| The model answers its own question through the web UI's routes or `answer_from_chat` | Such an answer carries no signature of the enrolled passkey: `unsigned` |
| The model feeds the hook a report of a button nobody pressed | At the send, the gate looks for the question and the answer in the client's own record of this session, by the id the client gave the question: `unproven`. An answer the model put into its question itself is refused there too |
| The text or the addressee changes after the signature | The question written from the call is not the signed one: `other` or `changed`. The content of a file is part of the question |
| A replay | An approval is taken by creating a file named after the signature, which only one process can create: `used` |
| Two sessions send at the same time | The same file: one passes, the other is refused |
| A marked action through a tool the list does not know | The hook runs for every MCP tool, and a call that carries the marked text is `other`, whatever the tool is called |
| A shell command | Not held. See the next section |

## What the gate cannot see

- **Shell commands.** `Bash` can send mail or call an API, and the gate does not look at it.
- **An action nobody marked.** The gate cannot tell that a text is about a person. The human
  sees at each send that it was not marked.
- **A tool its list does not know**, at level 1. The list goes by words in the tool's name.
  An `ask` rule in Claude Code's own settings covers such a tool.
- **What a tool sends by reference**, such as a stored draft or a document's id. The question
  says that the text itself is not shown.
- **Clients without this hook**, and sessions that switch hooks off (`disableAllHooks`,
  `--bare`). Cloud sessions do not read the user's local settings, so the hook is not there.
- **A process with the user's own rights** that writes the gate's state, the transcript, the
  signer file or the settings itself, or enrolls the first passkey before the user does. The
  same limits stand in [Signed answers](decisions.md#signed-answers).
- **Another extension of the client.** A hook that rewrites the call or answers the question
  for the user, or a mod that approves what this hook refused.
