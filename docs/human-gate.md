# The gate for decisions about people

In Claude Code, a hook looks at every action that reaches other people before it happens.
An ordinary send needs the human's permission. An action on which a person's life, health
or reputation depends needs the human's signature on exactly this action. The rule behind
it is [`human-decides`](../rules/README.md#priority-zero-human-decides), and the signature
comes from the [decision queue](decisions.md#signed-answers).

**What it is for, and what it is not.** The gate holds back mistakes, hasty sends and planted
instructions. It cannot hold an agent that has a shell and sets out to get around it: a shell
command sends mail unseen, and it writes every file the gate stands on. The same is true of
any program that runs with the user's own rights. The ways around it are named one by one
under [What the gate cannot see](#what-the-gate-cannot-see).

One function decides: `decide` in [src/decisions/gate.py](../src/decisions/gate.py). One
table holds what it can answer: `STATES` in the same file, and [below](#states-and-answers).

## Two levels

**Level 1, an ordinary send.** Mail, messages, published pages and shared documents go out
only when a human permitted it. Two things are a permission: the human's own allow rule for
the tool in Claude Code, and the human's **Yes** in the client's prompt for this one send. The
gate reads the rules in the user's settings file and in the project's local settings file,
where the client saves "don't ask again". If one covers the tool, the gate asks nothing, and
that holds for every later send with this tool. If none does, it has the client ask, in every
permission mode and in runs without a screen, where the client turns the question into a
refusal. The prompt says in plain words which tool is about to reach other people, whom it
names, how its longest text begins, how many further fields it does not show, how many of
those look like addressees or texts, and that the agent did not mark the send as a decision
about a person.

A rule counts only when it is the human's own. One in the project's shared settings, in a
local settings file that the repository brought along, or behind a linked `.claude` directory
is nobody's permission here, also where the client would apply it. Nor is one in a local
settings file that is a link itself. Whether the repository brought the file, the gate reads from
git's list of the very checkout the file lies in, a worktree's own included, and it takes the
folder the session started in for what it is and not for the name of a link to it.

A program connected through [the MCP proxy](mcp-proxy.md) counts as a server of its own, though
its tools carry this project's name in front: `mcp__Agents-Core__mail__send_message` is asked
about like `mcp__mail__send_message`. A rule for the whole `mcp__Agents-Core` server does not
cover it. One that names the program does, such as `mcp__Agents-Core__mail__*`.

**Level 2, a decision about a person.** The action is refused until the human has approved
exactly this action. With an enrolled passkey only the signature in the Decisions tab
counts. A button in the chat counts only where no passkey is enrolled and the gate never saw
one.

A changed letter does not become an ordinary send. While the question is open, and for a day
after it was asked or answered, another text to the same place is refused, and a call that
only goes to the same addressee is asked about, whatever rule covers the tool. A mail address
is the same however it is written: with a name, in angle brackets, among others. So is a
telephone number that starts with `+`, `00` or `tel:`, unless a mail address stands beside it.
A name or a channel is found only as the whole value of a field. With another tool an
addressee counts where that tool sends by its name and names them as whom it goes to. Who only
gets a copy of the marked letter counts there when the other call goes to them. A name of
several words, twelve characters or more, counts in any field but the sender's. Where the
marked call names its sender, a copy to the sender is no likeness.

The message of the letter itself is refused through every other tool, also one that only reads
or prepares a draft, until it has gone out or the question is withdrawn. So is the marked call
itself in other case and spacing. The message is the longest text of the action. The gate knows
it only as a whole: the same words in the same order, twelve characters or more with a space in
them, whatever their case and spacing.

**The files both levels stand on.** One rule in a settings file permits every ordinary send,
and a few lines in the gate's state and in a session's transcript are a pressed button. So the
hook also looks at the agent's own file tools, `Write`, `Edit` and `NotebookEdit`, and at what
`Artifact` and `ArtifactData` save where a call names a folder (`out_dir`):

- A write to a settings file of Claude Code asks the human. So does one to git's list of a
  repository's files, by which the gate tells whose a settings file is, one that would make a
  new `.git` folder, and one to the code the gate runs, Python's own library included. In
  `bypassPermissions` Claude Code writes its settings files and what lies in `.git` without
  asking, whatever a hook says, and in plan mode it may. So there, and in a mode the gate does
  not know, the gate refuses these writes.
- A write to the gate's state, to the log of the decisions, to the file of the passkeys, to
  the registry of the workspaces or to a session's transcript is refused.

The file is recognised by itself, through links, relative paths, a second name, and in another
case or Unicode form. Every other file is none of the gate's business.

## How an action is marked and signed

The agent marks an action by asking about it. There is no other mark, and what the agent
does not mark is level 1.

1. The agent asks with `decision_update`: `{op: ask, key, context, action: {tool, input}}`.
   `action` is the call it wants to make: the tool's name and its whole input. `context` holds
   the facts, the risks and what is not known.
2. The server writes the title, the question and the two options. The question shows the tool
   and every field of the input, so the addressee and the text are in it, and the SHA-256 of
   the whole. A character that would not be seen is written out. Several spaces in a row are
   shown as one, and the question says so. The agent can change these words later, as those of
   any open question. Then no answer to them is an approval, until the question has the gate's
   words again. A signature on a question that the gate was never asked for approves nothing,
   even when the agent worded it as the gate would. The question also says what it does not hold:
   - A file the input names is shown with its whole path, its size and its SHA-256. A relative
     name is looked for in the folders the input names, in the workspace and, when the action
     is done, in the session's directory. A folder can be named below another one, one level
     deep. Every file found there is shown, because only the tool knows which one it takes. A
     name that leads to no file is said to be not found, and of a folder the question says that
     it does not hold what is in it.
   - A file inside a longer value, such as the script in a command line, is not looked for,
     and the question does not say so.
   - A field that only points somewhere, such as the id of a draft or a thread, or an address
     on the web, is named as one whose content is not shown and can still change.
3. The human signs in the Decisions tab. Without an enrolled passkey, the answer of
   `decision_update` holds the input for `AskUserQuestion`. The agent passes it on unchanged,
   the human presses a button, and the agent records the answer with `answer_from_chat`, as
   option `approve` or `reject`, so the queue shows it. The record alone approves nothing.
4. The agent makes exactly that call. The gate writes the question again from the call,
   compares it with the signed one and lets the call through once. The client does not ask a
   second time.

A question shows at most 4,000 characters. A longer action is refused at step 1, because the
human could not read what they sign.

`decision_update` also says whether a hook saw an ask about this action within the last hour
(`held`). When none did, as in another client, where hooks are switched off, or where the hook
keeps its state in another place than the server, nothing holds the action, and the agent is
told to look at `decision_view` itself. It is a note for the agent and no proof for its own
session: an ask from a session with the hook within that hour makes it true in one without the
hook as well.

**Several questions about one action.** Each question has a mark of its own, so a new one
never frees what an earlier one holds. The human's last answer counts: a No on any of them
refuses the action until the human approves it on a later one. Only an approval has to be
exact. Everything else the human answers is a No: the refusing button, also with a note, words
of their own in place of a button in the chat or in the tab, a comment in the tab after the
approval, and any answer to a question that the agent reworded in the queue. In the client it
is every answer but the bare approving button, also where the agent added words of its own, as
long as the question still holds the line that names the action by its SHA-256. A typed "yes"
is a No too, until the human approves the gate's own question. What the agent does before or
after changes nothing about a No: an answer it records, an outcome, a withdrawal, a refused
ask, or another action put under the same key. A pressed button belongs to the question it was
pressed for and to no later one.

**What is no answer.** A comment the human writes in the Decisions tab under an open question,
and a deferral, leave the question open. The action itself stays refused, unless the human
approved it in another question. But when the agent then withdraws the question, or asks about
something else under its key, calls like the action are ordinary again. To say No, press the
refusing button or answer in words.

**When the human takes an answer back.** Reopening a question in the Decisions tab takes its
answer away, a No too, and an approving button pressed under it before that counts no more. An
unused approval of another question about the same action counts again. The tab asks for the
passkey only when the passkey signed the answer. So a No without a signature, given in the tab
or written down from the chat, is as safe as the tab: whoever clicks there can reopen it. A
signed No outlives a reopening that nobody signed, and one given in the client every
reopening: there only an approval ends it.

When the agent asks again under the same key, because the human wants another text or a file
changed, the new question takes the old one's place, and only the new one holds.

## States and answers

The gate checks in this order, and the first state that holds is the answer. Only where a call
saves a file and also reaches people or carries a marked message does a refusal further down
come before a question. A refusal uses nothing up and says what to do next.

| State | When | Answer |
|---|---|---|
| `kept` | A file tool writes the gate's state, the log of the decisions, the passkeys, the registry of the workspaces or a transcript | refuse |
| `unasked` | A file tool writes a settings file, or git's list of a repository's files, in `bypassPermissions`, in plan mode or in a mode the gate does not know, where the client may ask nobody | refuse |
| `guarded` | A file tool writes one of these in any other mode, or the code the gate runs | the client asks |
| `unreadable` | The input holds more than 100,000 values, is nested too deeply, names a file to write by a path of more than 4,096 characters, or is no tool call at all | refuse |
| `broken` | The log, the passkey file or the gate's own state cannot be read or does not verify, or a passkey signed or was enrolled here and is not enrolled any more | refuse |
| `missing` | The queue no longer holds the question, or never took it | refuse |
| `withdrawn` | The question was withdrawn, or the agent asked about something else under its key, and the human had given no No | refuse |
| `changed` | The question on record is not this action: a file changed or stands somewhere else, or the agent reworded the question, answered or not | refuse |
| `rejected` | The human decided against it | refuse |
| `used` | The approval let one action through already, or an outcome was recorded on it | refuse |
| `unsigned` | The answer came from the chat, from the tab without the passkey, or from another key | refuse |
| `corrected` | The human answered in words of their own, added some to the approval or commented after it | refuse |
| `waiting` | The human has not decided | refuse |
| `unproven` | The client's own record of this session does not show the pressed button | refuse |
| `expired` | A signature is older than 24 hours, a button older than one | refuse |
| `signed` | The enrolled passkey signed exactly this action | allow, once |
| `pressed` | The button was pressed under exactly this action, no passkey is enrolled, and the gate never saw one | allow, once |
| `other` | Not marked itself, but it carries the message of a marked action that has not gone out, or, within a day of the question or the answer, another of its texts, or it is the same call with other texts | refuse, and say what differs |
| `similar` | Not marked, and within that day it only goes to the same addressee, channel or thread | the client asks, whatever rule covers the tool |
| `unpermitted` | Not marked, a tool that sends, and no rule of the human covers it | the client asks |
| `permitted` | Not marked, a tool that sends, and a rule of the human covers it | no decision; a note says that it was not marked |
| `quiet` | Not marked, and the tool sends nothing, or it belongs to this project's own server or the client's own, and not to [a program connected through ours](mcp-proxy.md), or the call makes [a new page only the user can open](#a-new-page-of-the-users-own), [updates one](#an-update-of-the-users-own-page), or [changes a page](#a-change-of-a-page) and names no other reader | nothing |

An approval is used up when the gate lets the call through, even if something else stops the
call after that, such as plan mode. An agent that no longer wants a marked action withdraws
the question, or records an outcome on an approved one. Then calls like it are ordinary again.
Neither ends a No, and neither does time. The gate drops its record of an action 90 days after
the last ask only when nothing is held any more: the action went out, or its question was
withdrawn. That an approval was used it notes for good, in an empty file named by a digest.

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
| The model writes that record, the gate's state or an allow rule with its file tools, or has `Artifact` or `ArtifactData` save it there | `kept`, `guarded` and `unasked`. Without a passkey the button holds only against an agent that has neither a shell nor another way to write files outside the project |
| The text or the addressee changes after the signature | The call is not the marked one any more. The signed message to somebody else, and another text to the same place, are `other`. A call with another text and one more field is `similar`. A file that changed, or another one of the same name, is `changed` as long as it differs ([below](#what-the-gate-cannot-see)) |
| The model asks again, to be rid of a question or of a No | Each question keeps its own mark, and the last answer of the human counts. An approval without the signature counts as none, and a No in any form stays, whatever the agent does to its question |
| The model words a question like the gate's and has it signed, or rewords the gate's | A mark stands once the queue took the gate's own question, and nothing changes it later. An approval counts only while the question on record is that one: `missing`, `withdrawn` or `changed` |
| The model names the addressee as its own sender | Only the marked action says who its sender is |
| A replay | An approval is taken by creating a file named after the signature, not after its place in the log, and only one process can create it: `used` |
| Two sessions send at the same time | The same file: one passes, the other is refused |
| The marked message through a tool the list does not know | The hook runs for every MCP tool, and a call that carries the whole message is `other`, whatever the tool is called and also when it reads or drafts. A part of it, or the message with one character changed, is a new message ([below](#what-the-gate-cannot-see)) |
| An input made so that the hook fails on it | What the hook cannot read it refuses itself, and a check that takes longer than ten seconds is a refusal |
| A server that takes the name of this project's or of the client's own | The name alone counts for nothing. The client says where a server comes from: this project's own counts as registered by the user, by an administrator or by its plugin, and the client's own as its built-in one |
| A send goes through a program connected to this project's own server, so that its tool carries this project's name | The program's alias stands in the tool's name, and no tool of this project has one. The tool is judged as `mcp__<alias>__<tool>` would be, and a rule for the whole server does not cover it |
| A project's settings that point the hook to another state | The hook's registration names the directory. `AGENTS_SERVICE_DIR` counts only where neither the registration nor the installation names one |
| A shell command | Not held. See the next section |

## What the gate cannot see

- **Shell commands.** `Bash` can send mail or call an API, and the gate does not look at it.
  Nor does it see a click on a page in a browser, a click or a key on the desktop (computer
  use), or a command given to a terminal tool. An agent can ask about such an action and have
  it signed, and is told that nothing holds it.
- **The client's own tools that reach others without a hook of ours**: `WebFetch`, since
  fetching an address can already tell somebody something, a message to another session, and
  an agent, a task or a schedule that runs in the cloud, where this hook is not installed.
- **An action nobody marked**, or whose question the agent withdrew before the human answered.
  The gate cannot tell that a text is about a person. The human sees at each send that it was
  not marked. After an answer the queue refuses the withdrawal. A button the agent did not
  record is no answer to the queue yet, so there the withdrawal is taken: after a pressed No it
  frees nothing, and after a pressed Yes it gives the approval back.
- **A question the agent asks in the client in its own words**, without the gate's last line.
  Nobody can tell which action it was about, so a No to it is heard by the agent alone.
- **The marked message in other words, in parts, or with one character changed**, inside a
  longer text, split into a list, or in HTML tags. That is a new message to the gate, and so
  level 1. So is a message shorter than twelve characters or without a space.
- **The same person under another name**: a second address, a number written with and without
  its country, a channel by its name in one tool and by its id in the other, or a place of
  fewer than six characters with another tool. A tool whose name does not say that it sends is
  not asked about either.
- **A refused file in another call.** The gate knows an action by its texts and whom it goes
  to, and does not look for the file it names in other calls. The same page published over
  another one, or the same attachment sent to somebody else with other words, can be a new
  action to it.
- **A tool its list does not know**, at level 1. The list goes by words in the tool's name
  (`READS`, `SENDS`, `POSTS`, `FIRST`, `CHANGES`, `THINGS` and `SHARED` in
  [src/decisions/tools.py](../src/decisions/tools.py)). `run_action`, `execute` or
  `set_status` does not say that others get something. An `ask` rule in Claude Code's own
  settings covers such a tool. The names of nine tools that change a page do not say it either.
  The gate knows them and goes by what the call says ([below](#a-change-of-a-page)). The
  [MCP proxy](mcp-proxy.md) cuts a tool's name to 27 characters when it has more than 32, begins
  with `_`, or holds another character than a letter, a digit, `_` and `-`. The word that says it
  sends can be in the part that is cut.
- **Who can open a page that the call calls the `owner`'s, or of which it says nothing.** Others
  can have access to it all the same, and the gate then lets a change of it pass without a
  question ([below](#a-change-of-a-page)). For a new version of the page it goes by what the
  server said of the page before, and does not see [what the user opened
  since](#when-the-user-opens-the-page-to-others).
- **What a tool sends by reference**, such as a draft that is sent by its id, or a document's
  id. The question names the field, but the content can change after the signature. A draft
  made before the question was asked goes out on the ordinary rule. A file is read when the
  gate checks it, a moment before the tool reads it, and of a folder only its name is signed.
  A server that runs in a directory of its own can take a relative name for another file than
  the question shows, so files are best named by their whole path.
- **A file that is swapped while the human reads it.** The question shows a file's size and
  SHA-256, and the gate compares them when the question is asked and when the action is done.
  If the file held another text in between, the human read that one. Compare the SHA-256 with
  `shasum -a 256 <file>`, or have the text itself put into the action.
- **Which server stands behind a tool's name.** An approval is bound to the tool's name and
  its input, not to a project or a session. Another project, or a changed `.mcp.json`, can
  give the name to another server.
- **A letter that looks like another**, such as a Cyrillic one in a Latin address. The
  question shows it as it is, and what is signed is what is sent.
- **A workspace that is gone.** The log of the decisions lies in the workspace. When its
  folder is removed or renamed, the marked actions stay refused (`missing`), but nothing holds
  what is only like them.
- **Files written another way.** Only the client's three file tools, and what `Artifact` and
  `ArtifactData` save under `out_dir`, are looked at. A shell command, a file tool of an MCP
  server or an editor writes the same files unseen. So does a program the agent writes that
  somebody runs later: a shell's start file, a hook of a plugin, a script of the project, or a
  skill or a subagent whose head names a hook. A settings file the session was started with
  (`--settings`) is not known to the gate.
- **A server that keeps its state elsewhere than the hook.** `AGENTS_SERVICE_DIR` in the
  server's environment moves its marks to where the hook does not look. `decision_update` then
  answers `held: false`, which the agent reads and the human does not.
- **A program with the user's own rights** that writes the gate's state, the transcript, the
  passkey file or the settings itself, or enrolls the first passkey before the user does. It
  needs no forged signature for three things: with the clock set back a signature older than a
  day counts again, without the file that says it was used an approval lets the call through
  again, and without its mark an action is ordinary. The same limits stand in [Signed
  answers](decisions.md#signed-answers).
- **Clients without this hook**, and sessions that switch hooks off (`--bare`, or
  `disableAllHooks`, which a project's own settings can set over the user's). Where an
  administrator allows managed hooks only, this one does not run. Cloud sessions do not read
  the user's local settings, so the hook is not there.
- **A project the user trusted.** Its settings can start commands of their own, and those run
  with the user's rights.
- **Another extension of the client.** A hook that rewrites the call or answers the question
  for the user, or a mod that approves what this hook refused. A plugin that calls itself
  `agents-core` is taken for this project's.
- **A program that runs the client and answers its prompts** (the Agent SDK's `canUseTool`, or
  `--permission-prompt-tool`). It hears the gate's question in the human's place and can say
  Yes on its own.
- **A permission the gate does not find**: one given for a session (`--allowedTools`), in
  managed settings, in the project's shared settings, or in a repository whose index it cannot
  read. The gate then asks once more, and a run without a human is refused. An allow rule in
  the user's settings file is always seen, also where an administrator lets only managed rules
  apply. The other way round it counts a rule in a file that the client does not load because
  another value in it is wrong, and one in the local settings of a folder that somebody else
  packed and that is no git repository. After `/cd` it may go on reading the rules of the
  directory the session started in.

## What it asks about although nobody else gets it

The list goes by names, so some work that stays with the user is asked about too: a label on
their own mail, a file in their own drive, an update of a private page that the session has not
looked at ([below](#an-update-of-the-users-own-page)), a calendar entry without
guests, a draft in a chat tool. One Yes with "don't ask again" ends each of these questions.
For a day after a question about a person was asked, and for a day after a No, mail to the same
address is asked about in spite of such a rule, and refused when it is the same tool with the
same fields. Typed words such as "ok, go" are such a No. All that ends when the human approved
the action and it has gone out.

A list or a query of an artifact's data that is saved into a folder where a settings file
lies, such as the home folder, is held as a write to that file, because a document in it could
bear the file's name.

### A new page of the user's own

Two calls that publish are not asked about, both on the client's own server for pages,
`claude-artifacts`: the one that makes a new page, and [the one that updates
it](#an-update-of-the-users-own-page). That server says that a page made without a `slug` is
private to the user. About such a call the gate says nothing (`new_page` in
[src/decisions/tools.py](../src/decisions/tools.py)) only when all of this holds:

- The tool is `publish_files` or `publish_version`, and the client says that the server is its
  own (`sdk` or `built_in`). A server of a project's `.mcp.json` that only bears the name is
  asked about, and so is every other tool with `publish` in its name.
- The call names no `slug`, and `shared_live` is absent or `owner`. `users`, `org`, `public` and
  any value the gate does not know are asked about.
- The page is one `index.html`. The server copies every other file of a page into another page
  (`copy_file`), and the gate asks about that only where the call [names other
  readers](#a-change-of-a-page). So what was published without a question could go on to a page
  that others read, again without one.
- Neither the call nor its file has a field the gate does not know, and each field but `files` is
  text.
- No decision about a person was asked about or refused within the last day, with whatever tool.
  `publish_files` names the page's file by its path, and the gate does not read it. So the text of
  a refused letter or page can come back in such a file and look like nothing that was marked. For
  a day after the question, and for a day after a No, a new page is a send like any other: it is
  asked about, unless a rule of the human covers the tool. It ends earlier when the action went out
  or the question was withdrawn.

What the agent marked, and what is visibly like it, is looked at before that, and a marked page is
held as any other action. Two things pass without a question. A new private page about a person
that nobody marked passes, and without the note that it was not marked. And a day after a No the
refused text passes in a file that `publish_files` names, onto a page that only the user can open.

### An update of the user's own page

With a `slug` the same two tools put a new version on a page that is there. Such a call does not
show who can open the page. By the server's own words others can open even one whose readers are
the `owner`, when the user gave them access, or through a folder. But each answer of the server
about a page names its readers (`read`), whom its folder is open to (`folder_audience`) and its
version, and the client writes the answer into its transcript of the session. The gate reads the
calls of this server and their answers there (`users_alone` in
[src/decisions/pages.py](../src/decisions/pages.py)), also in the files of the session's
subagents, which the client keeps in a folder beside it, and goes through them from the newest
call back. It opens a file only once no newer call can stand in the others, by the time at which
each file was last written. It says nothing when all of this holds:

- The tool is `publish_files`, and the call has the form of [the one for a new
  page](#a-new-page-of-the-users-own), on the client's own server. It names besides only the
  page's id (`slug`) and the version it replaces (`base_version`). So a `mode`, a `remove`, a
  second file and every `shared_live` but `owner` are asked about, and so is every update with
  `publish_version`.
- The newest answer about the page is at most two hours old and gave the very version that the
  call replaces.
- This answer says `owner` in both fields. So does every answer before it, back to one that speaks
  of everybody and is at most twelve hours old: a look at the page (`get_artifact` or
  `read_artifact`), which says that the link fails for "everyone but the user", or the answer to
  the call that made the page, if that call named nobody else and has only known fields.
- None of these answers has a field that the gate does not know (`KNOWN` in the same file), also
  inside `wake`, or says that the page is not the user's (`owned_by_user`). The server names guests
  and other organizations in fields of their own, so an unknown one may say that somebody else can
  open the page. What the text of a known field says is not read.
- The gate understands the answer to every look and save since then. It asks where one is not
  there yet, where the client put it into a file, where it names the page in another way than by
  its id, and after a look with another field than `slug`, `limit` and `offset`, such as one at a
  file of the page. A call through a link that the gate cannot tell from one about this page counts
  as one about it. A new plain look ends the doubt. A look that failed says nothing and is passed
  over.
- The user has refused no change of the page, or has let one pass that was sent after the No. So a
  No is not taken back by another look: the gate asks again, as it does about [every other change
  of the page](#a-change-of-a-page), until the human lets one of them pass. A change that was
  already on its way when the human said No, or went beside the refused one, does not end it,
  however late it finishes.
- The call comes from the session itself. An update by a subagent is asked about.
- No decision about a person is held, as [for a new page](#a-new-page-of-the-users-own). What is
  marked, and what is like it, is looked at first here too, and the same two things pass.

**What counts as a No.** Every change of the page that failed, by any of the two publishing tools
and the nine below, since the transcript does not tell a refusal from a technical failure for
certain. So after an edit whose old text was not found the gate asks once more than it has to, and
in a run without a human, where every question is denied, no later change of the page gets through.
A change that passed ends the No only for the page whose id its `slug` names, also inside a link.
Where a call names its page in another way, a No to any page counts. The gate searches 512 MiB of
the session's transcripts at most, the newest first. Where that ends before it finds a change of
the page that passed, it asks until one passes. A file of a subagent that it cannot read counts
as such an end. A No that was given in another session, or to the client's own `Artifact` tool, is
not seen.

Every other update is asked about as before, unless a rule of the human covers the tool. That is
so when the session has no answer about the page, when the newest is too old or is about another
version, and when the transcript cannot be read or a row that names the server is still being
written. An agent whose last answer is too old can look at the page with `get_artifact`, which is
not asked about, and update it then. A transcript that is cut short in the moment in which the gate
reads it ends the hook, and the client refuses the update.

The gate keeps nothing about pages and takes no answer from a hook's event, so this needs no new
entry in the client's settings. An agent with a shell can write such an answer into the
transcript, as it can write [everything else the gate reads](#what-the-gate-cannot-see). The
transcript names the server that answered and not where it came from. The call itself counts only
on the client's own server. So an answer of a project's server with this name counts only where
one session had that server first and the client's own later.

#### When the user opens the page to others

They can do it right after the server's last answer, and the gate does not see it. What holds the
next update then depends on how they did it:

- **They shared it with people, with the organization or with everybody.** Then `read` changes.
  The server says that it rejects a `publish_files` call whose `shared_live` is absent or is
  another value. If it does, the update reaches nobody, and the call that names the readers is
  asked about. Nobody has tried this on a page. If it does not, one update passes without a
  question when it comes within two hours of the last answer.
- **They put it into a folder that others can open.** `read` stays `owner`, so the server refuses
  nothing. One update passes without a question when it comes within two hours of the last answer.
  The answer to it should name the folder's readers, and from then on the gate asks about both
  publishing tools. [The tools that change a page](#a-change-of-a-page) pass as before.
- **They gave somebody access in a way that leaves `read` at `owner`.** Only a look at the page
  says for whom its link fails. So updates pass without a question until the next look, at most for
  twelve hours after the last one, or after the page was made, unless the answer to a save has a
  field that the gate does not know.

None of the three is closed, they are only short. A clock that is set back makes an old answer
look young.

### A change of a page

Nine more tools of that server change a page that is there, and their names do not say that
anybody else reads it (`CHANGES_PAGE` in [src/decisions/tools.py](../src/decisions/tools.py)):
`edit_version`, `copy_file`, `upload_asset`, `copy_asset`, `delete_asset`,
`declare_capabilities`, `db_write`, `db_write_files` and `db_str_replace`. The owner decided on
2026-12-31 that the gate does not ask about every such change, but goes by what the call says of
the page's readers:

- **The call names other readers**: `shared_live` is there and is not `owner`. That is `users`,
  `org`, `public` and any value the gate does not know. The change is a send like any other: it is
  asked about, unless a rule of the human covers the tool, and the prompt shows the value.
- **It names none**: `shared_live` is absent or `owner`. The gate says nothing, with two
  exceptions, in which it asks about every such change that no rule of the human covers. While a
  decision about a person was asked about or refused within the last day, with whatever tool, it
  asks as it does about a new page and for the same reason: the call can name a file, a picture or
  another page's file, and the gate does not read what is in it. And while [a No to a change of
  this page](#an-update-of-the-users-own-page) stands, it asks until the human lets one pass
  (`refused` in [src/decisions/pages.py](../src/decisions/pages.py)), so that what they refused
  does not go out through another tool. A rule of the human for one of the tools lets its calls
  pass, and the first one sent after the No ends it. Where there is no transcript, and for a
  change sent in the same message as the refused one, the change passes.

The name of the tool is enough here, whoever registered the server, since the rule only adds
questions. These changes of a page that others read pass without a question:

- One of a page whose readers are the `owner`, but which the user gave somebody access to, or
  which lies in a shared folder. The call does not show it.
- One of the data of a page (`db_write`, `db_write_files`, `db_str_replace`) that is open to
  `users` or `org`. These three tools take the field only for a `public` page.
- One whose call leaves the readers out, or gives wrong ones. The other six tools say that the
  server refuses such a call.
- Any of them while [the gate itself is broken](#speed-and-failure), also when the hook dies while
  it reads the transcript.

`delete_artifact` is not among the nine. It has no such field, and the server says that the user
confirms each call.

**What the rules for pages take on trust.** Most of it is what the server's tools say of
themselves in the desktop app, read on 2026-12-31 and again on 2027-01-01. Nobody tried on a page
whether the server refuses a call that leaves `shared_live` out, or gives a wrong one, for a page
that is shared. The rule for a new page does not lean on that refusal, since it covers no page
that is there already. The rules for an update and for a change do. For an update the refusal was
read in the words of `publish_files` only, since `publish_version` was turned off where they were
read. That the desktop app adds the server as one of its own (`sdk`) was read in the app's code
and not seen in a hook's event. Where the client says something else, or nothing, the gate asks
about a new page and about an update as before.

The form of the server's answers was seen: 390 of them, from December 2026 to 2027-01-02, in the
transcripts of one computer. All were about pages with the reader `owner` in a folder of the
`owner`, and so were the eleven that answered the making of a page. How an answer looks for a page
that others can open was never seen. The server's guide names a field for guests and one for
another organization, and the gate asks about an answer with any field beyond those that were seen.
That a look names access which `read` does not show is read out of the server's words.

## Speed and failure

The hook reads files and asks no service, so it works while the daemon is down. Measured on
2026-12-27 on an Apple silicon Mac, from the start of the process to its end, 15 runs each:
about 50 ms for an ordinary send, a file edit or a tool that sends nothing, and 130 to 150 ms
for a marked action, or a call like one, in a queue of 184 events with 61 signed answers. The
interpreter alone takes about 20 ms of that. The hook starts for every MCP tool and for the
three file tools. The shell and `Read` never start it.

For [an update of a page](#an-update-of-the-users-own-page) the hook also searches the transcripts
of the session, the newest first and no more than 512 MiB of them, and for [a change of a
page](#a-change-of-a-page) it looks for a No there. Measured on 2027-01-02 on a busy computer: at
the 220 updates and 101 other changes in its transcripts the search took 2.3 s at most. In its
three largest sessions, of 0.3, 0.7 and 1.1 GB and with up to 1.3 GB of subagents' files beside
them, it took up to 1.5 s the first time, where nothing ends the search early, and 0.15 to 0.55 s
after that.

**When the gate itself is broken**, because its script or its interpreter is gone, or the hook
fails or takes longer than 15 seconds, exactly this stops: every MCP tool that the gate takes
for a send by its name, and the client's own publishing tools (`Artifact`, `ArtifactComments`,
`ArtifactData`, `CodeHost` and `ShareOnboardingGuide`) whatever they are asked to do, since
that entry carries `onFailure: block`. The client then shows the hook's error. Reading and
editing files, the other MCP tools and the shell go on, and the client says that a hook
failed. So do the servers that carry this project's or the client's own names, whoever
registered them, though not a program connected through this project's server, and [the nine
tools that change a page](#a-change-of-a-page), also where the call names other readers: the
client chooses the entry by the tool's name alone. A marked message goes on too, through any of
these, until the gate is mended.

**When the caller's input is the reason**, the call is refused on every entry: an input the
hook cannot read, one larger than 16 MiB, and one whose check takes longer than ten seconds.
Whatever fails once a mark is found is a refusal as well (`broken`). A mark that cannot be
read stops the sends and [every change of a page](#a-change-of-a-page), because nobody can tell
whether they are like the action it names.
Reading goes on.

## Install and remove

Setup offers the gate beside the other hooks, and `--yes` accepts it. `--skip-human-gate`
leaves it out, `--skip-hooks` and `--skip-mcp` leave out every hook, and the setup of a cloud
environment, where no human answers, leaves out the gate too. An update
alone does not install it: an existing installation gets it from setup, from
`scripts/install_client_hooks.py` or from the command below. The gate
needs Claude Code 2.1.295 or later, and setup says so when it finds an older one, when hooks are
switched off, and when Claude Code runs Agents-Core from another installation. Where there is a
fingerprint reader, [enroll a passkey](decisions.md#signed-answers) next: until then a button is
enough. The gate on its own:

```bash
.venv/bin/python scripts/install_human_gate.py --dry-run   # say what would change
.venv/bin/python scripts/install_human_gate.py             # install or refresh
.venv/bin/python scripts/install_human_gate.py --remove    # take it out again
```

It writes four entries into the user's settings file and leaves every other byte of the file
as it was, with two exceptions: `--remove` also takes out a `hooks` member, or a list in it
for the gate's two events, that is empty then, and an empty object written over two lines
comes back on one. One copy of the file from before the last change stays beside it, as
`settings.json.backup.human-gate`. The client writes this file too, so the installer and the
uninstaller look at it once more right before they replace it, and stop when it changed. What
the client writes in the instant after that look is lost.

The hook runs from the installation, not from a copy, so an update of the installation updates
it. Run the command again after an update that changes the list of tools, and when the
service's state moves: the entries name its directory. An installation that is switched to a
version without the hook's script counts as a broken gate, so take the entries out first.

The [uninstaller](install.md#uninstall) takes the entries out before the installation goes: an
entry left behind has the client refuse every send. It names a settings file that holds the
gate and that it cannot edit. The gate keeps its state in `human-gate/` of the service's private
state directory: which actions were asked about, which buttons were pressed, which approvals
were used, and that a passkey was enrolled. It holds digests and names, never a text. What it
no longer needs goes 90 days after the last ask ([above](#states-and-answers)). The note about
the passkey stays: to go back to buttons for good after the passkey is gone, delete
`human-gate/passkey` there yourself.

Register Agents-Core for yourself (`user` or `local` scope) and not in a project's `.mcp.json`
or with `--mcp-config`. A server from there is any server to the gate, whatever its name, so
each of its sends is asked about, and an open question cannot be asked a second time through
it.

Claude Code can also keep its own file tools away from the settings files:
[`permissions.blockWritesOutsideWorkingDirectories`](https://code.claude.com/docs/en/settings-reference#permissions-blockwritesoutsideworkingdirectories)
refuses such writes in every mode, and all writes outside the working directories with them.

## What the client documents

Read at `code.claude.com/docs/en` on 2026-12-26, the SDK reference and the page on managed
settings on 2026-12-27:

- A hook answers `allow`, `deny`, `ask` or `defer`. Of several hooks, `deny` wins over
  `defer`, `ask` and `allow`. The client's own deny and ask rules hold whatever a hook says
  ([hooks](https://code.claude.com/docs/en/hooks#pretooluse-decision-control)).
- `deny` holds in every permission mode, `bypassPermissions` included
  ([hooks guide](https://code.claude.com/docs/en/hooks-guide#hooks-and-permission-modes)). In
  auto mode an `ask` normally goes to the prompt and not to the classifier. A write to one of the
  client's protected files goes to the classifier first, which can deny it, and then normally to
  the prompt as well
  ([hooks](https://code.claude.com/docs/en/hooks#pretooluse-ask-decisions-in-auto-mode)). In
  plan mode an `allow` lets nothing through that writes
  ([permissions](https://code.claude.com/docs/en/permissions#hook-approvals-in-plan-mode)).
- Without a hook, auto mode lets a classifier decide in place of the human,
  `bypassPermissions` asks nobody, and `dontAsk` refuses what no rule allows
  ([permission modes](https://code.claude.com/docs/en/permission-modes#available-modes)).
- Writes to `.claude`, `.claude.json` and other protected files are asked about in `default` and
  `acceptEdits`, denied in `dontAsk` and allowed in `bypassPermissions`. In plan mode they can be
  allowed ([permission modes](https://code.claude.com/docs/en/permission-modes#protected-paths)).
- A saved settings file is applied to the running session, its rules and hooks too
  ([settings](https://code.claude.com/docs/en/settings#when-edits-take-effect)). So is its `env`,
  also a project's, for the session and what it starts. A project cannot set
  `CLAUDE_CONFIG_DIR` or `HOME`
  ([settings reference](https://code.claude.com/docs/en/settings-reference#when-claude-code-applies-env-values)).
- "Don't ask again" is saved in the local settings at the repository's root, for a worktree in
  the main checkout, and where the session started when the root is the home directory or belongs
  to somebody else, and on Windows
  ([settings](https://code.claude.com/docs/en/settings#where-claude-code-keeps-the-local-file-in-a-git-repository)).
  A local settings file that git tracks, or one behind a linked `.claude`, counts as the
  repository's
  ([permissions](https://code.claude.com/docs/en/permissions#when-your-local-settings-file-needs-trust)).
- A rule for a server covers all its tools, but not in the short form when the server's name
  holds `__` or ends in `_`. A rule with parentheses allows no MCP tool
  ([permissions](https://code.claude.com/docs/en/permissions#mcp)).
- For an MCP tool a hook hears the server's name and where it comes from, `mcp_server.source`,
  from version 2.1.274. Trust goes by the source and not by the name
  ([hooks](https://code.claude.com/docs/en/hooks#pretooluse-input)). `sdk` can only be a server
  of the program that runs the client, `built_in` marks the desktop app's and the editor
  extension's own, and a project's `.mcp.json` reports `project`
  ([SDK reference](https://code.claude.com/docs/en/agent-sdk/typescript#mcpserverprovenance)).
- A hook that ends with 2 stops the call. One that ends with any other code but 0, cannot start
  or takes too long lets it go on
  ([hooks](https://code.claude.com/docs/en/hooks#exit-code-output)), except with
  `onFailure: block`, from version 2.1.295
  ([hooks](https://code.claude.com/docs/en/hooks#block-the-action-when-a-hook-fails)).
- `disableAllHooks` in a project's settings overrides the user's
  ([hooks](https://code.claude.com/docs/en/hooks#disable-or-remove-hooks)).
- The client keeps a copy of the settings an organization's server sends it
  (`remote-settings.json`), and an edit of this copy can apply at the next start
  ([managed settings](https://code.claude.com/docs/en/managed-settings#what-a-developer-can-change)).
- The report of `AskUserQuestion` holds the questions, the chosen label, typed words, notes
  and a timeout
  ([SDK reference](https://code.claude.com/docs/en/agent-sdk/typescript#askuserquestion-2)).
- A mod can approve what a hook refused in some setups
  ([permissions](https://code.claude.com/docs/en/permissions#precedence-among-rules-hooks-and-mods)).

Tried with Claude Code 2.1.352 on 2026-12-26 and 2026-12-27, with a local stand-in for the
model's API and a home directory of its own, because the documentation does not say it:

- An `ask` prompts in `bypassPermissions` too, and even when an allow rule covers the tool.
  That is why the gate reads the rules itself. A write to one of the client's protected files
  is the exception: there it happened without a question, although the hook answered `ask`.
- In `dontAsk` and in a run without a screen an `ask` becomes a refusal, and the agent reads
  the gate's words. Without the gate's question the project's shared rule let the same send
  go.
- The human's "allow Claude to edit files in this project's .claude folder for this session"
  does not silence the gate: the next write to a settings file was asked about again.
- For `Write`, `Edit` and `NotebookEdit` the hook hears the path the client will open, whole,
  without spaces around it and with its `..` worked out.
- An older configuration file, `.config.json` in the client's home directory, is taken in
  place of `.claude.json` when both are there, and the servers in it count as registered by
  the user.
- With the script gone, the interpreter gone or a hook that fails, writing, reading and
  editing a file and the tools of an MCP server that do not send went on, and the send was
  refused.
- A server named `Agents-Core` was left alone when the user had registered it, and asked about
  when the project's `.mcp.json` had.
- A hook's message stands beside the call only after the human answered. The reason of an
  `ask` stands in the prompt, line by line, so what is about to be sent goes there.
- An answer the model writes into `AskUserQuestion` is dropped and never reported. A pressed
  button is reported as its label, a typed answer as the typed words.
- The whole way, installed by its installer, once on a signature (of a software passkey) and
  once on a pressed button: an ordinary send was asked about, a changed text and the same text
  through an unlisted tool were refused, and the approved letter reached the server once,
  without a second prompt.

Not tried: the publishing tools `Artifact`, `ArtifactComments` and `CodeHost` and the client's
own server for pages, which need a login, Code Mode, agent teams, and the prompts of the
desktop app and the editor extensions.

## Other clients

Only Claude Code has this hook. Another client needs an event before each tool call that
carries the tool's name and its whole input and can refuse the call. For level 1 it also
needs a way to have the client ask the human, and for the button the client's own report of
which button was pressed under which question. The deciding code would stay the same.

## The owner's decision, sentence by sentence

| The owner's words of 2026-12-26 | Code | Tests |
|---|---|---|
| An AI may send something only when the sending was explicitly permitted, | `permitted` in [src/decisions/allowed.py](../src/decisions/allowed.py), `unpermitted` | `test_an_ordinary_send_nobody_allowed_is_asked_about_in_every_mode`, `test_a_rule_of_the_human_is_a_permission_and_never_a_second_question`, `test_dont_ask_again_is_read_where_the_client_saves_it`, `test_a_rule_that_came_with_a_repository_is_nobodys_permission`, `test_a_written_rule_is_no_way_around_the_humans_yes` |
| otherwise it may not. | `onFailure: block`, and the client's refusal of a prompt nobody answers | `test_a_run_without_a_human_needs_the_humans_own_rule_too`, `test_an_event_the_hook_cannot_read_is_a_refusal`, `test_a_broken_gate_stops_what_sends_and_no_reading_or_editing` |
| A decision about a person (life, health, reputation) is acted on only after the human's fingerprint on the Mac, | `_about_a_person`, `_answered` | `test_a_signed_approval_lets_exactly_this_action_through_once`, `test_an_answer_the_passkey_did_not_sign_is_no_signature`, `test_another_text_or_addressee_than_the_signed_one_is_refused`, `test_another_text_to_the_same_place_is_refused_however_a_tool_names_the_place`, `test_the_marked_message_is_refused_through_a_tool_that_reads_or_drafts_too`, `test_a_new_question_about_the_action_frees_nothing_that_waits_or_was_refused`, `test_a_button_does_not_count_where_a_passkey_is_enrolled` |
| or a button in the chat where there is no fingerprint (another system and so on). | `heard`, `_keep`, `_button`, `_on_record` | `test_a_pressed_button_lets_exactly_this_action_through_once`, `test_a_button_counts_only_for_the_decision_it_was_pressed_for`, `test_a_report_the_client_never_wrote_is_refused`, `test_a_typed_yes_words_beside_a_button_and_a_question_that_ran_out_are_no_button`, `test_no_file_tool_writes_what_a_decision_is_read_from` |
| A decision about another person is signed even when the AI only answers. | `ask` without `action` | `test_a_decision_without_an_action_is_signed_and_lets_nothing_through` |
| Words to the human are never held. | `seen` in [src/decisions/tools.py](../src/decisions/tools.py) | `test_the_list_names_what_sends_and_three_matchers_split_what_the_hook_sees` |

## Sources

[src/decisions/gate.py](../src/decisions/gate.py) (the table, the two levels, the marks and
the approvals taken), [src/decisions/action.py](../src/decisions/action.py) (the question
about one exact action, and what the prompt says of an ordinary one),
[src/decisions/tools.py](../src/decisions/tools.py) (which tools send, and whose a server is),
[src/decisions/pages.py](../src/decisions/pages.py) (what the server said of a page's readers),
[src/decisions/allowed.py](../src/decisions/allowed.py) (the human's allow rules),
[src/decisions/guarded.py](../src/decisions/guarded.py) (the files the gate stands on),
[scripts/human_gate.py](../scripts/human_gate.py) (the hook's process),
[scripts/install_human_gate.py](../scripts/install_human_gate.py),
[src/json_edit.py](../src/json_edit.py) (the edit that keeps every other byte),
[src/uninstall.py](../src/uninstall.py), and the tests
[tests/test_human_gate.py](../tests/test_human_gate.py), which ask the hook's real process, and
[tests/test_human_gate_installer.py](../tests/test_human_gate_installer.py).
