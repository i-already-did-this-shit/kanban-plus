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

## Install

The code lives in one place; Hermes only sees a symlink to it.

```bash
ln -s /mnt/work/projects/kanban-plus /opt/data/profiles/<profile>/plugins/kanban-plus
hermes -p <profile> plugins enable kanban-plus     # takes effect on the next session
```

Every crewmate needs it: each rule runs in a different process — the caller's for the assignee
guard, the dispatcher's for the claim block, the worker's for the return card.

## Usage

```
/crew list                          crews, with plugin coverage
/crew board <slug>                  who works on this board
/crew find <text>                   search boards, answered in slugs
/crew new payments
/crew profiles payments planner,worker
/crew boards payments default,matt
/crew can payments planner worker   # planner may call worker, in this crew only
/crew can payments planner -        # clear the edge
/crew return payments card reviewer # a finished card files a return card for reviewer
/crew return payments off
/crew rm payments
/crew rules payments check           # is the crew's rules file valid?
/crew rules payments test t_abc123   # what would the rules say about this real card?
/crew rules payments test --blocked  # the whole backlog at once (--board <slug> too)
/crew rules payments test --blocked --summary
/crew rounds payments [check]        # the crew's stage table
/crew doctor                         # per-profile install and coverage
```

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
caller that is not named can call nobody. A board belongs to **one** crew; a board no crew claimed
stays free.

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

Vocabulary: `kind` (token in the first five lines), `assert` (`required`, `gte`, `lte`,
`matches`, `each: nonempty|matches`, `count: running_by_assignee`), `body` (`contains`, `regex`,
`where: first-line-block`), `external`, `scope` (`crew`, `creator`, `assignee`, `when.kind`),
`because`, `fix`. Every failure `id` is the first line, because that is the part a truncated
reader still sees.

Two checks are built in, not rule vocabulary: a card whose `created_by` is neither a crew member
nor `user` is refused (`creator-known`) — a machine was never refusable and cannot be assumed to
follow the contract — and the round token below.

## Rounds

A crew that has stages writes them in `<crew home>/rounds.json`; a crew without that file behaves
as if rounds did not exist.

```json
{"require_round": true,
 "rounds": [{"round": "draft", "artifact": "post.md",
             "green": {"to": "editor", "who": "crewmate"},
             "red":   {"to": "author", "who": "crewmate"}}]}
```

A card says `round=<value>` in its body, like `kind=`. When a card finishes, the plugin leaves a
comment with both ways out and the artifact of that round — the map, never the decision: it does
not read the artifact and does not guess a verdict. `who` is free text; the plugin does not know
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

## Known limits

- A dashboard click is blocked at the claim, not at the click: preventing the click needs core
  changes.
- If the caller profile cannot be resolved, `can_call` is not applied and a warning is logged —
  failing closed there would block all work.
- Boards outside any crew are not watched, by design.

## Tests

```bash
python3 -m unittest discover -s tests -v     # 116 tests, no Hermes needed
```
