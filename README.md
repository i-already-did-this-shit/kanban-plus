# kanban-plus

Crews for the native Hermes kanban: a name, the profiles that belong to it, and the boards it
owns.

A board in Hermes **already is** a project: its own DB, its own workspaces directory, its own
dispatcher loop. So a crew creates no new structure — it states **which boards are its own** and
**who may work them**.

## What is mechanical here

Three enforcement points, none of them an audit:

1. **`pre_tool_call`** — when an agent calls `kanban_create` with a profile outside the crew that
   owns the board, or with a profile the caller may not call, the hook raises. Hermes documents
   `pre_tool_call` as fail-closed: raising blocks the call. It is a refusal, not a warning.
2. **`kanban_task_claimed`** — fires in the dispatcher right before the worker spawns, carrying
   `task_id` + `profile_name`. It covers the paths no tool hook sees (`hermes kanban assign`, a
   click in the dashboard): the card is **blocked** with the reason before any work happens.
3. **`kanban_task_completed`** — fires in the worker and files the crew's return card, so the
   answer reaches the profile the crew named, subject to the same allowlist.

Nothing is written to `kanban.db` or any other core file: the board schema is core-owned, and a
plugin that pokes it is one upgrade away from silently disagreeing. Core state is read-only here.

The plugin owns exactly three things of its own, all under the data home: `crews.json` (the
store), `<crew home>/` (rules, rounds, the crew's check), and `kanban/{hooks.json,update.json}`
(the last hook seen, the last update verdict). Nothing else is created or modified.

## Install

Installing is an act from outside a profile: the code has to reach every profile that will run it,
and each one has its own switch. `bin/kanban-plus` does that, and it is the only thing that does:

```bash
git clone <repo url> && cd kanban-plus
./bin/kanban-plus                      # what this machine has, and what to do next
./bin/kanban-plus install --profiles all
./bin/kanban-plus doctor
./bin/kanban-plus update
```

`install` defaults to **link** mode: one checkout at `<data home>/plugins/kanban-plus` and a symlink
per profile, so `update` pulls once and every profile follows. `--mode clone` delegates to
`hermes -p <profile> plugins install <repo> --enable` instead — independent copies, each aging on
its own. The default profile lives at the data home, so its plugins directory *is* that shared
checkout: there is nothing to link there, only a switch.

Machines that already have the plugin as one independent copy per profile are normalised with
`install --mode link --convert`: a copy is replaced by a link only when it is clean and has no
commit that never left it — otherwise it is kept, named, and left alone. Nothing is deleted by
guessing.

`doctor` reads a machine without touching it — layout, switch, revision and last hook activity per
profile — and exits non-zero when something is installed but not working. The runtime side (hooks,
crews, cards) is `/crew doctor` inside a session; this one cannot see it, and says so.

Doing it by hand still works, and is what the CLI automates:

```bash
ln -s <checkout> <data home>/plugins/kanban-plus
for p in <the profiles>; do
  ln -sfn <data home>/plugins/kanban-plus <data home>/profiles/$p/plugins/kanban-plus
  hermes -p "$p" plugins enable kanban-plus
done
```

Removal comes in three depths, because three kinds of thing are involved: `uninstall` takes the
code and the switch (recoverable from git), `uninstall --purge` also takes `hooks.json` and the
checkout nothing points at anymore, and `purge --crews` deletes `crews.json` and `kanban/crews/` —
the rules, rounds and templates people wrote, which nothing can rebuild. Each asks first, by typed
word; with no terminal (an agent calling it) they refuse unless `--yes` says it meant it.
`reset --crew <name>` removes one crew's `rules.json` and says what that really means: not a
return to a default, but every card accepted from then on.

Every crewmate needs it: each rule runs in a different process — the caller's for the assignee
guard, the dispatcher's for the claim block, the worker's for the return card.

## Usage

`/crew help` is the command surface, with what each verb takes; these are the ones you will use
most:

```
/crew new payments
/crew profiles payments planner,worker
/crew boards payments default,matt
/crew can payments planner worker   # planner may call worker, in this crew only
/crew return payments card reviewer # a finished card files a return card for reviewer
/crew card payments --round execute  # the body's first line, assembled from the rules
/crew status payments                # its boards, by status and by stage
/crew rules payments check          # is the crew's rules file valid?
/crew rules payments test t_abc123  # what would the rules say about this real card?
/crew doctor                        # per-profile install and coverage
```

## Moving a crew between machines

A crew is exported as a bundle — a directory the plugin reads back, holding `bundle.json`, the
crew's membership and wiring, its rules, its round table, and the scripts its rules call by name.
Cards never travel: a bundle is configuration.

```
/crew source https://github.com/<owner>/crews --branch main   # where bundles live (optional)
/crew source                                                # what is declared
/crew source off                                            # back to directories only

/crew export payments --to ~/bundles                        # → ~/bundles/payments/
/crew export payments reviewer --to ~/bundles               # one crewmate: its edges, its rules
/crew export payments --push                                # into the declared repository

/crew import ~/bundles/payments                             # create a crew that is not here
/crew import ~/bundles/payments --force                     # replace a crew that is
/crew import ~/bundles/payments-reviewer --into payments     # add a crewmate to a crew
/crew import --pull payments                                # from the declared repository
```

The source holds a repository and a branch. The token is the caller's, and it is looked for in
this order:

1. `--token-env CREWS_TOKEN` — the name of an environment variable (the shape that keeps it out of files);
2. `--token …` — stored in the source file, mode 0600;
3. **`gh`** — if the GitHub CLI is signed in (`gh auth login`), its token is used;
4. otherwise git's own credential (a helper, a deploy key, an SSH agent).

Whichever it is, it needs the permission of the action being taken:

| action | permission on that repository |
|---|---|
| `/crew import --pull` | Contents: **read** |
| `/crew export --push` | Contents: **write** |

The token rides only the git command that needs it — as credentials in an ephemeral URL — and the
clone is put back to its clean URL right after, so `.git/config` never keeps it. No message prints
it: they redact it, and when GitHub refuses, the refusal names what that action required and
quotes what git said.

Import validates before it registers anything: a bundle in another format, a rule that cannot
fire, a board that already belongs to another crew, or a crew that exists without `--force` is
refused with the reason and the way out. The scripts a bundle carries are written, never run —
they only execute when a card is evaluated, long after the import.

## The store

`$HERMES_CREW_FILE`, else `<HERMES_REAL_HOME>/crews.json`, mode 0600:

```json
{"crews": {"payments": {
  "profiles": ["lead", "exec", "rev"],
  "boards": ["default"],
  "can_call": {"lead": ["exec", "rev"], "exec": ["rev"]},
  "return": {"mode": "card", "to": "lead"}
}}}
```

Rules belong to the **crew**, never to the profile: the same profile can be a lead in one crew and
a leaf in another. `can_call` absent means free (as before); present, it is a strict allowlist — a
caller that is not named can call nobody. A board belongs to **one** crew.

A board that belongs to no crew is **inert**: a card can be created on it (that path has no crew
to consult) and is blocked at the claim, so nothing ever runs unattended. Assign the board to a
crew to make it take work.

## Also enforced

- **`board` is required** on `kanban_create`: the silent "current board" is what lets a card land
  on the wrong queue. A crew is derived from the board and never passed alongside it — two fields
  that can disagree are a bug, not a control.
- **One directory, one board**: two boards sharing a `default_workdir` mean two dispatchers
  spawning workers into the same checkout. Refused at assign time and when a board joins a crew.
- **Duplicate display names inside a crew** are refused. Slugs are the identity; a repeated name
  is what makes a person or an agent pick the wrong board.

## Card rules

A crew states its contract in `<HERMES_REAL_HOME>/kanban/crews/<crew>/rules.json`, and the plugin
only evaluates it — it knows no field of any domain. One place, derived from the crew's home;
there is no configurable path, because a second way to say the same thing fails silently.

The file is read on **every** call, at both seams, and every failing rule is reported at once:

```
refused by rules: kind-required, header-fields
1. rule 'kind-required': <because>
   - the first non-empty line does not match /^kind=(plan|fix)/
   fix: <fix>
```

Vocabulary, file shape and every field name live in **one** place: `/crew rules help` inside a
session. This page states the concept; that page is the reference, and it is read from the same
code that evaluates the rules, so it cannot drift from them.

Two checks are built into the plugin and are not rule vocabulary: a card whose `created_by` is
neither a crew member nor `user` is refused (`creator-known`) — a machine was never refusable and
cannot be assumed to follow the contract — and the round token below.

## Rounds

A crew that has stages writes them in `<crew home>/rounds.json`; a crew without that file behaves
as if rounds did not exist.

```json
{"require_round": true,
 "rounds": [{"round": "draft", "artifact": "post.md",
             "green": {"to": "editor", "who": "crewmate"},
             "red":   {"to": "author", "who": "crewmate"}}]}
```

A card says `round=<value>` in its body, like `kind=`. When a card finishes, and when it is
blocked at the claim, the plugin leaves a comment with both ways out and the artifact of that
round — the map, never the decision: it does not read the artifact and does not guess a verdict.
A blocked card says the round did not advance, which is the one thing a reader needs to know
before deciding whether to fix the card or the rule. `who` is free text; the plugin does not know
what a profile, a flow or an owner is and must not learn.

## The external check

`external` runs the crew's own script with the card on stdin and `cwd` `board_workdir`
or `crew_home`. `timeout_seconds` is mandatory. Non-zero, a timeout or a launch error all refuse,
and the script's stdout is the refusal text.

The payload is the card contract — `id`, `board`, `title`, `body`, `assignee`, `created_by`,
`status`, `workspace_kind`, `workspace_path`, `branch_name`, `skills`, `max_runtime_seconds`,
`kind`, `round` — plus one envelope field:

- `seam`: `create` or `claim`. The claim hands over a shape core has rewritten (a branch name,
  a workspace path), so a check that measures those fields has to know which door it stands in.
  The plugin never simulates one seam in the other.

## Staying current

`/crew update` compares the installed checkout with its own `origin` and lists the commits it is
behind. `/crew update apply` fast-forwards it, refusing when the working tree has local changes
or the histories diverged — never `reset --hard`, never a silent merge.

It reads the remote from the checkout, so a fork or a mirror needs no configuration. The network
is touched only here, only when the command runs; no card and no hook ever does.

`/crew doctor` states the running revision, which is also what every refusal is signed with:
a message that does not arrive is an old module, not a bug. Doctor also performs the update
check and reports it (`update: up to date` / the distance from origin).

That answer is cached, and every ordinary `/crew` command repeats it as one line when the
install is behind — so using the tool tells you it is behind without anyone going to look. The
cache is fed by `doctor` and `update` only: no hook and no card ever touches the network.

## Porting to another harness

The three enforcement points above are the portable core: `guard_tool_call` (1),
`block_violating_claim` (2), `hand_answer_back` (3). All three take `(board, card|task_id,
caller|assignee)` and read the same two things — `crews.json` and `<crew home>/{rules.json,
rounds.json}` — and nothing else.

What is Hermes-specific, and the only parts to replace: hook registration (`register`), the
`/crew` command surface, and the calls that read or block a card (`hermes kanban ...`). The
evaluation, the store and the refusal format come along unchanged.

## Known limits

- A dashboard click is blocked at the claim, not at the click: preventing the click needs core
  changes.
- If the caller profile cannot be resolved, `can_call` is not applied and a warning is logged —
  failing closed there would block all work.

## Tests

```bash
python3 -m unittest discover -s tests -v     # no Hermes needed
```
