"""kanban-plus — crews for the native kanban.

A **crew** is a name, the profiles that belong to it, and the boards it owns. Boards already
carry their own DB, workspaces directory and dispatcher loop, so "a crew has its own list of
boards" needs no new storage: the crew only says WHICH boards are its own and WHO may work them.

Three enforcement points, all mechanical, no audit pass and no visual change:

1. ``pre_tool_call`` — assigning a card on a crew board to a profile outside the crew, or to a
   profile the caller may not call, makes the tool call FAIL. Hermes documents ``pre_tool_call``
   as fail-closed: raising blocks the call, so this is a refusal, not a warning.
2. ``kanban_task_claimed`` — fires in the dispatcher right before the worker spawns and carries
   ``task_id`` + ``profile_name``. It covers the paths no tool hook sees (the CLI and a click in
   the dashboard): the card is BLOCKED with the reason before any work happens.
3. ``kanban_task_completed`` — fires in the worker and files the crew's return card, so the
   answer goes to the profile the crew named, subject to the same allowlist.

Crews live in their own JSON file. Nothing here writes to ``kanban.db`` or any other core file:
the board schema is core-owned, and a plugin that pokes it is one upgrade away from silently
disagreeing. Everything read from core state is read-only.

Every path is derived in one place — ``data_home()`` (``HERMES_REAL_HOME``, else the user's
home) plus the per-path env override documented next to each resolver. No absolute path is
hardcoded as a default.
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_BOARD = "default"

# The only tool that carries both an assignee and a board, so the only one an agent uses to
# route work. Reassigning afterwards goes through the CLI or the dashboard, where the claim
# hook is the brake.
ASSIGN_TOOLS = ("kanban_create",)


# ---------------------------------------------------------------- paths


def data_home() -> Path:
    """The install's data home: ``HERMES_REAL_HOME``, else the user's home.

    Not ``HOME`` alone: a shell, a chat session and a dispatcher-spawned worker resolve it
    differently, and a crew file the guard cannot find is a guard that silently allows
    everything (measured: the first end-to-end run passed a bad assignee because the store
    landed under a different home).
    """
    return Path(os.environ.get("HERMES_REAL_HOME") or "~").expanduser()


def tool_home() -> Path:
    """Everything this plugin keeps, in one directory — never inside the board\'s or the engine\'s."""
    return data_home() / "kanban-plus"


def _first(new: Path, old: Path) -> Path:
    """New location when it exists, else the old one when that does, else the new one."""
    if new.exists():
        return new
    return old if old.exists() else new


def store_path() -> Path:
    """The crew store: ``HERMES_CREW_FILE``, else ``<data home>/kanban-plus/crews.json``."""
    explicit = os.environ.get("HERMES_CREW_FILE")
    if explicit:
        return Path(explicit).expanduser()
    return _first(tool_home() / "crews.json", data_home() / "crews.json")


def boards_root() -> Path:
    """Board directories: ``HERMES_BOARDS_ROOT``, else ``<data home>/kanban/boards``."""
    explicit = os.environ.get("HERMES_BOARDS_ROOT")
    return Path(explicit).expanduser() if explicit else data_home() / "kanban" / "boards"


def profiles_root() -> Path:
    """Profile directories: ``HERMES_PROFILES_ROOT``, else ``<data home>/profiles``."""
    explicit = os.environ.get("HERMES_PROFILES_ROOT")
    return Path(explicit).expanduser() if explicit else data_home() / "profiles"


def profile_home() -> Optional[Path]:
    """The home of the profile this process belongs to, or None when it cannot be told.

    ``HERMES_PROFILE_HOME`` wins. Otherwise the plugin's own location decides: it is loaded from
    ``<profile home>/plugins/<name>/``, so two levels up is that home — accepted only when a
    ``config.yaml`` is actually there.

    The unresolved path is tried first and the resolved one second: an install that symlinks the
    plugin into the profile keeps the profile in the unresolved path, while a copied install has
    no symlink at all. Resolving first would follow the symlink out of the profile entirely.
    """
    explicit = os.environ.get("HERMES_PROFILE_HOME")
    if explicit:
        return Path(explicit).expanduser()
    for candidate in (Path(__file__).parents[2], Path(__file__).resolve().parents[2]):
        if (candidate / "config.yaml").exists():
            return candidate
    return None


def state_db() -> Optional[Path]:
    """The caller's session DB: ``HERMES_STATE_DB``, else ``<profile home>/state.db``."""
    explicit = os.environ.get("HERMES_STATE_DB")
    if explicit:
        return Path(explicit).expanduser()
    home = profile_home()
    return (home / "state.db") if home else None


# ---------------------------------------------------------------- the crew store


def load() -> dict[str, dict[str, Any]]:
    """The crews, or ``{}``. A broken or missing file means no crews, never a crash."""
    try:
        data = json.loads(store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    crews = data.get("crews") if isinstance(data, dict) else None
    return crews if isinstance(crews, dict) else {}


def save(crews: dict[str, dict[str, Any]]) -> None:
    """Write the store atomically at mode 0600: it names profiles and boards, nothing secret."""
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps({"crews": crews}, indent=2, ensure_ascii=False) + "\n",
                   encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def crew_for_board(board: Optional[str],
                   crews: dict[str, dict[str, Any]]) -> Optional[tuple[str, dict]]:
    """The (name, crew) that owns ``board``, or None. First match wins; a board has one crew."""
    if not board:
        return None
    for name, crew in crews.items():
        if board in (crew.get("boards") or []):
            return name, crew
    return None


# ---------------------------------------------------------------- boards (read-only)


def board_meta(slug: str) -> dict[str, Any]:
    """``board.json`` for one board, or ``{}``. Core owns the file; we only read it."""
    try:
        data = json.loads((boards_root() / slug / "board.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def all_boards() -> dict[str, dict[str, Any]]:
    """Every LIVE board, keyed by slug — the only identity that cannot be ambiguous.

    Archiving keeps the directory and its ``board.json`` behind (``archived: true``), so a reader
    that stops at "the file exists" reports boards that no longer exist for every other purpose.
    """
    boards: dict[str, dict[str, Any]] = {}
    try:
        entries = list(boards_root().iterdir())
    except OSError:
        entries = []
    for path in entries:
        # A board is its database. `board.json` is metadata that a fresh install may not have
        # written yet, and requiring it made `/crew boards` refuse a board the dispatcher was
        # already using (measured on a machine whose only board is the default one).
        if not ((path / "board.json").exists() or (path / "kanban.db").exists()):
            continue
        meta = board_meta(path.name)
        if not meta.get("archived"):
            boards[path.name] = meta
    if (data_home() / "kanban.db").exists():
        boards.setdefault(DEFAULT_BOARD, board_meta(DEFAULT_BOARD))
    return boards


def board_dbs() -> list[tuple[str, Path]]:
    """Every live board with the database that holds its tasks.

    ``default`` keeps its tasks in ``<data home>/kanban.db``; every other board owns
    ``boards/<slug>/kanban.db``. Knowing both is what lets a hook answer "which board is this card
    on?" without trusting a payload that does not carry the board.
    """
    dbs = [(DEFAULT_BOARD, data_home() / "kanban.db")]
    dbs += [(slug, boards_root() / slug / "kanban.db") for slug in sorted(all_boards())
            if slug != DEFAULT_BOARD]
    return dbs


def locate_board(task_id: str) -> Optional[str]:
    """The board a card lives on, read from the databases — None when no board has it.

    The ``kanban_task_claimed`` payload does not carry the board; falling back to ``default`` made
    the claim hook judge and block a card against another board's crew, and the block itself ran
    against the wrong database ("kanban: unknown task"). The card id is the one fact the payload
    always gets right, so the board is derived from it. Read-only, one query per board.
    """
    if not task_id:
        return None
    for slug, db in board_dbs():
        if not db.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                found = con.execute("select 1 from tasks where id = ? limit 1",
                                    (task_id,)).fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            continue
        if found:
            return slug
    return None


def workdir_clash(slug: str, boards: dict[str, dict[str, Any]]) -> Optional[str]:
    """The other board sharing this board's workdir, or None.

    Two boards in one directory means two dispatchers spawning workers into the same checkout:
    the same work written twice. Crew membership is irrelevant to that risk, so this is checked
    for every board, crewed or not.
    """
    mine = (boards.get(slug) or {}).get("default_workdir")
    if not mine:
        return None
    for other, meta in boards.items():
        if other != slug and (meta or {}).get("default_workdir") == mine:
            return other
    return None


def name_clashes(slugs: list[str], boards: dict[str, dict[str, Any]]) -> list[str]:
    """Display names that collide among ``slugs`` — the ambiguity a reader actually hits."""
    seen: dict[str, str] = {}
    clashes: list[str] = []
    for slug in slugs:
        name = (boards.get(slug) or {}).get("name") or slug
        key = name.strip().lower()
        if key in seen:
            clashes.append(f"{seen[key]} and {slug} share the name '{name}'")
        else:
            seen[key] = slug
    return clashes


def describe_board(slug: str, crews: dict[str, dict[str, Any]]) -> str:
    """Answer 'who works on this board?'. The slug leads, because it is the identity."""
    meta = board_meta(slug)
    if not meta:
        return f"board '{slug}' not found under {boards_root()}"
    match = crew_for_board(slug, crews)
    if match:
        crew_name, crew = match
        crew_line = (f"crew:     {crew_name} | crewmates: "
                     f"{', '.join(crew.get('profiles') or []) or '(none)'}")
    else:
        crew_line = "crew:     none (free board)"
    lines = [
        f"slug:     {slug}",
        f"name:     {meta.get('name') or slug}",
        crew_line,
        f"workdir:  {meta.get('default_workdir') or '(inherited from the profile)'}",
    ]
    clash = workdir_clash(slug, all_boards())
    if clash:
        lines.append(f"WARNING:  same workdir as board '{clash}' — two dispatchers on one checkout")
    return "\n".join(lines)


def find_boards(text: str, crews: dict[str, dict[str, Any]]) -> str:
    """Search by slug or display name; every hit is reported BY SLUG, never by name."""
    needle = text.strip().lower()
    if not needle:
        return wrong("find", "what text?")
    hits = []
    for slug, meta in sorted(all_boards().items()):
        if needle in slug.lower() or needle in (meta.get("name") or "").lower():
            match = crew_for_board(slug, crews)
            hits.append(f"{slug}  | {meta.get('name') or slug}  | crew: {match[0] if match else '-'}")
    if not hits:
        return f"nothing matches '{text}'"
    if len(hits) > 1:
        return "more than one board matched — address it by SLUG:\n" + "\n".join(hits)
    return "\n".join(hits)


# ---------------------------------------------------------------- who is calling


def caller_profile(session_id: str = "", **_: Any) -> str:
    """Which profile is making this call, or ``""`` when it cannot be told.

    ``pre_tool_call`` carries no profile field (measured: tool_name, args, task_id, session_id,
    conversation_id, tool_call_id, turn_id, api_request_id), so the caller is read from the
    session row — read-only, never inferred. A worker is unambiguous: ``HERMES_KANBAN_TASK`` is
    set, and the profile running that process is the card's assignee.
    """
    if os.environ.get("HERMES_KANBAN_TASK"):
        return os.environ.get("HERMES_PROFILE") or ""
    db = state_db()
    if not session_id or db is None:
        return ""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return ""
    try:
        row = con.execute("select profile_name from sessions where id=?", (session_id,)).fetchone()
    except sqlite3.Error:
        return ""
    finally:
        con.close()
    return row[0] if row and isinstance(row[0], str) else ""


# ---------------------------------------------------------------- crew rules


def crew_workers(crew: dict[str, Any]) -> list[str]:
    """Who in this crew may EXECUTE a card.

    Absent ``workers`` keeps the default: every member executes. Present, it is the strict list,
    so a member that only addresses work — the lead that reads notifications and delegates — can
    be routed to by nobody. That knowledge then lives in the crew instead of in the lead's SOUL,
    which is the whole point: an agent must be stopped mechanically, not by having read the rules.
    """
    if "workers" in crew:
        # An EMPTY list is a decision ("nobody executes now"), not an absence: a crew paused this
        # way must block every card, which is the safe reading of a pause.
        return list(crew.get("workers") or [])
    workers = crew.get("workers")
    if isinstance(workers, list) and workers:
        return [str(w) for w in workers]
    return [str(p) for p in (crew.get("profiles") or [])]


def can_call(crew: dict[str, Any], caller: str, callee: str) -> bool:
    """May ``caller`` route work to ``callee`` inside this crew?

    Absent ``can_call`` keeps the default: any crewmate may assign to any crewmate. Present, it
    is a strict allowlist — a caller that is not named can call nobody, the only reading that
    cannot be argued about.
    """
    edges = crew.get("can_call")
    if not isinstance(edges, dict):
        return True
    return callee in (edges.get(caller) or [])


def return_target(crew: dict[str, Any]) -> tuple[str, str]:
    """(mode, to) for handing a finished card's answer back. Modes: ``card`` and ``off``."""
    spec = crew.get("return")
    if not isinstance(spec, dict):
        spec = {}
    return str(spec.get("mode") or "off").strip().lower(), str(spec.get("to") or "").strip()


def home_of(profile: str) -> Path:
    """The home of an arbitrary profile. ``default`` keeps its home at the data home."""
    return data_home() if profile == "default" else profiles_root() / profile


def profile_config(profile: str) -> Path:
    """The ``config.yaml`` of one profile.

    ``default`` is the odd one: its home IS the data home, so its config is
    ``<data home>/config.yaml`` and not ``<data home>/profiles/default/config.yaml`` — a reader
    that assumes the second form reports the dispatcher's profile as unconfigured.
    """
    return home_of(profile) / "config.yaml"


def install_state(profile: str) -> dict[str, Any]:
    """What this profile's install of kanban-plus looks like — one verdict, with the reason.

    The checks are the ones that actually fail in practice: the plugin directory missing, a
    symlink whose target was moved, a manifest that belongs to another plugin, and a plugin that
    is on disk but not in ``plugins.enabled`` (which looks installed and does nothing).
    """
    path = home_of(profile) / "plugins" / "kanban-plus"
    if not os.path.lexists(path):
        return {"profile": profile, "verdict": "not installed", "path": str(path)}
    if not path.exists():
        return {"profile": profile, "verdict": "broken: dangling symlink", "path": str(path)}
    manifest = path / "plugin.yaml"
    try:
        name = next((line.split(":", 1)[1].strip().strip("'\"")
                     for line in manifest.read_text(encoding="utf-8").splitlines()
                     if line.startswith("name:")), "")
    except OSError:
        return {"profile": profile, "verdict": "broken: no plugin.yaml", "path": str(path)}
    if name != "kanban-plus":
        return {"profile": profile, "verdict": f"broken: manifest names '{name}'", "path": str(path)}
    if not (path / "__init__.py").is_file():
        return {"profile": profile, "verdict": "broken: no __init__.py", "path": str(path)}
    if not plugin_enabled(profile):
        return {"profile": profile, "verdict": "installed, disabled", "path": str(path)}
    return {"profile": profile, "verdict": "ok", "path": str(path.resolve())}


def all_profile_names() -> list[str]:
    """Every profile that exists, ``default`` first — the set a doctor has to look at."""
    names = ["default"]
    root = profiles_root()
    try:
        names += sorted(p.name for p in root.iterdir() if (p / "config.yaml").exists())
    except OSError:
        pass
    return names


def doctor() -> str:
    """Audit where kanban-plus is installed and whether each install can work."""
    lines = ["kanban-plus doctor"]
    store = store_path()
    try:
        store.read_text(encoding="utf-8")
        mode = oct(store.stat().st_mode & 0o777)
        lines.append(f"store:    {store} readable ({mode})")
    except OSError:
        lines.append(f"store:    {store} missing or unreadable (no crews can be enforced)")

    state_line = worktree_state(plugin_dir())
    if state_line:
        lines.append(state_line)
    code, disk = _git(["rev-parse", "--short", "HEAD"], plugin_dir())
    lines.append(revision_note(PLUGIN_REV, disk if code == 0 else "")
                 + ("" if code == 0
                    else "  (not a git checkout: /crew update cannot pull it)"))
    if code == 0:
        cache = read_update_cache()
        seen = str(cache.get("seen") or "")
        if seen and seen != PLUGIN_REV:
            since, _ = _git(["rev-list", "--count", f"{seen}..HEAD"], plugin_dir())
            subjects, _ = _git(["log", "--oneline", "--no-decorate", f"{seen}..HEAD"],
                               plugin_dir())
            if since.isdigit() and int(since):
                lines.append(f"new:      {since} commit(s) since you last looked ({seen}):")
                for subject in subjects.splitlines()[:5]:
                    lines.append(f"    {subject}")
        write_update_cache({**cache, "seen": PLUGIN_REV})
        # doctor is a diagnostic and is run on purpose: this is where the update check is paid
        # for, so every ordinary command can repeat the answer without touching the network.
        verdict = update_status()
        state = update_notice() or ("up to date" if "up to date" in verdict
                                    else verdict.splitlines()[-1].strip())
        lines.append(f"update:   {state}")
    lines.append(hooks_report())
    lines.append("profiles:")
    verdicts = [install_state(p) for p in all_profile_names()]
    for state in verdicts:
        lines.append(f"  {state['profile']:32s} {state['verdict']:28s} {state['path']}")

    crews = load()
    if crews:
        lines.append("crews:")
        for name, crew in sorted(crews.items()):
            missing = coverage(crew)
            lines.append(f"  {name:20s} {len(crew.get('profiles') or [])} members, "
                         f"{len(missing)} without the plugin")
            for warning in crew_warnings(name, crew):
                lines.append(f"    note: {warning}")
            if missing:
                lines.append(f"    note: without the plugin (their hooks cannot run): "
                             f"{', '.join(missing)}")
            if rules_path(name, crew):
                problems = check_rules_file(name, crew)
                lines.append(f"  {'':20s} rules: " + (str(len(problems)) + " problem(s)"
                                                      if problems else "ok"))

    broken = [s for s in verdicts if not s["verdict"].startswith(("ok", "not installed"))]
    issues = len(broken) + sum(len(coverage(c)) for c in crews.values())
    lines.append(f"verdict:  {'ok' if issues == 0 else str(issues) + ' issue(s)'}")
    return "\n".join(lines)


def plugin_enabled(profile: str) -> bool:
    """Is kanban-plus in this profile's ``plugins.enabled`` and not in ``plugins.disabled``?

    A two-list reader, not a YAML parser: PyYAML is not installed in this runtime, and the only
    fact needed is which names sit under those two keys of the top-level ``plugins`` block.
    """
    try:
        text = profile_config(profile).read_text(encoding="utf-8")
    except OSError:
        return False
    enabled: set[str] = set()
    disabled: set[str] = set()
    section = ""
    current: Optional[set[str]] = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line or line.lstrip().startswith("#"):
            continue
        if not line.startswith(" ") and line.endswith(":"):
            section, current = line[:-1], None
            continue
        if section != "plugins":
            continue
        stripped = line.strip()
        if stripped == "enabled:":
            current = enabled
        elif stripped == "disabled:":
            current = disabled
        elif stripped.startswith("- ") and current is not None:
            current.add(stripped[2:].strip().strip("'\""))
    return "kanban-plus" in enabled and "kanban-plus" not in disabled


def coverage(crew: dict[str, Any]) -> list[str]:
    """Crewmates without the plugin — each one is a hole in one of the three rules."""
    return [p for p in (crew.get("profiles") or []) if not plugin_enabled(p)]


# ---------------------------------------------------------------- declarative rules


def board_db(slug: str) -> Path:
    """The database that holds one board's tasks."""
    if slug == DEFAULT_BOARD:
        return data_home() / "kanban.db"
    return boards_root() / slug / "kanban.db"


def crew_home(name: str) -> Path:
    """Where a crew keeps its own files: ``<data home>/kanban/crews/<slug>/``.

    A crew's contract belongs to the crew, not to the project it happens to work on: the same
    crew works several projects, and rules living in one project's repo disappear — or worse,
    get rewritten — the day that project is archived or its branch moves.
    """
    return _first(tool_home() / "crews" / name, data_home() / "kanban" / "crews" / name)


def default_rules_path(name: str) -> Path:
    """The rules file a crew gets without configuring anything."""
    return crew_home(name) / "rules.json"


def rules_path(name: str, crew: dict[str, Any]) -> Optional[Path]:
    """The crew's rules file — one location, always the crew's own home.

    Not configurable on purpose: a path in the store would be a second way to say where the
    rules are, and the first symptom of a wrong one is silence (the file is not found and no
    rule applies). The crew home is derived, so it cannot point anywhere else.
    """
    path = default_rules_path(name)
    return path if path.exists() else None


def load_rules(name: str, crew: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """The crew's rules and the errors that prevented them from loading. Read on every call."""
    path = rules_path(name, crew)
    if path is None:
        return [], []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], [f"{path}: {exc}"]
    rules = data.get("rules") if isinstance(data, dict) else None
    if not isinstance(rules, list):
        return [], [f"{path}: expected an object with a 'rules' list"]
    return [r for r in rules if isinstance(r, dict)], []


def card_kind(body: str) -> str:
    """The ``kind=<value>`` token in the first non-empty lines of the body, or ''."""
    for line in (body or "").splitlines()[:5]:
        for token in line.replace("·", " ").split():
            if token.startswith("kind="):
                return token[len("kind="):].strip()
    return ""


def card_view(args: Optional[dict] = None, row: Optional[dict] = None,
              board: str = "") -> dict[str, Any]:
    """One dict of card facts, from tool args (create) or from a kanban.db row (claim)."""
    if row is not None:
        card = dict(row)
        card["board"] = board
        card["kind"] = card_kind(str(card.get("body") or ""))
        card["round"] = card_round(str(card.get("body") or ""))
        return card
    args = dict(args or {})
    card = {k: args.get(k) for k in ("board", "title", "body", "assignee", "created_by",
                                     "workspace_path", "branch_name", "skills",
                                     "max_runtime_seconds", "workspace_kind")}
    # The tool takes `workspace` as "dir:<path>" / "worktree:<path>"; split it into the two
    # fields the asserts talk about so a rule does not have to know the CLI's syntax.
    workspace = str(args.get("workspace") or "")
    if ":" in workspace:
        kind, _, path = workspace.partition(":")
        card["workspace_kind"] = card.get("workspace_kind") or kind
        card["workspace_path"] = card.get("workspace_path") or path
    card["kind"] = card_kind(str(card.get("body") or ""))
    card["round"] = card_round(str(card.get("body") or ""))
    return card


CARD_FIELDS = ("id", "board", "title", "body", "assignee", "created_by", "status",
               "workspace_kind", "workspace_path", "branch_name", "skills",
               "max_runtime_seconds", "kind", "round")


def rounds_path(name: str) -> Path:
    """The crew's round table: ``<crew home>/rounds.json`` — one place, like the rules."""
    return crew_home(name) / "rounds.json"


def load_rounds(name: str) -> tuple[dict[str, Any], list[str]]:
    """The round table and the errors that stopped it loading. Read on every call."""
    path = rounds_path(name)
    if not path.exists():
        return {}, []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, [f"{path}: {exc}"]
    if not isinstance(data, dict) or not isinstance(data.get("rounds"), list):
        return {}, [f"{path}: expected an object with a 'rounds' list"]
    table: dict[str, Any] = {"require": bool(data.get("require_round")), "rounds": {}}
    for entry in data["rounds"]:
        if isinstance(entry, dict) and str(entry.get("round") or "").strip():
            table["rounds"][str(entry["round"]).strip()] = entry
    return table, []


ROUND_KEYS = {"round": str, "artifact": str, "green": None, "red": None, "because": str}
ROUND_SHAPE = ('{"require_round": true,\n'
               ' "rounds": [{"round": "draft", "artifact": "post.md",\n'
               '             "green": {"to": "editor", "who": "crewmate"},\n'
               '             "red":   {"to": "author", "who": "crewmate"},\n'
               '             "because": "why this stage exists"}]}')


def validate_rounds(name: str) -> list[str]:
    """Every way the round table can be wrong, named with the stage it is wrong in.

    An absent table is not an error: a crew without stages behaves as if rounds never existed.
    """
    path = rounds_path(name)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{path}: not readable as JSON — {exc}"]
    if not isinstance(data, dict):
        return [f"{path}: the top level must be an object, not {type(data).__name__}"]
    errors: list[str] = []
    for key in data:
        if key not in {"require_round", "rounds"}:
            errors.append(f"unknown key '{key}' at the top level — accepted: require_round, rounds")
    if "require_round" in data and not isinstance(data["require_round"], bool):
        errors.append("'require_round' must be true or false")
    rounds = data.get("rounds")
    if not isinstance(rounds, list) or not rounds:
        return errors + [f"'rounds' must be a non-empty list — shape: {ROUND_SHAPE}"]
    seen: set[str] = set()
    for index, entry in enumerate(rounds):
        if not isinstance(entry, dict):
            errors.append(f"rounds[{index}] must be an object")
            continue
        stage = str(entry.get("round") or "").strip()
        where = f"rounds[{index}]" + (f" '{stage}'" if stage else "")
        if not stage:
            errors.append(f"{where}: 'round' is missing — it is the token a card writes as round=<value>")
        elif not re.fullmatch(r"[A-Za-z0-9_-]+", stage):
            errors.append(f"{where}: 'round' may only use letters, digits, '-' and '_'")
        elif stage in seen:
            errors.append(f"{where}: declared twice")
        else:
            seen.add(stage)
        for key, kind in ROUND_KEYS.items():
            if key not in entry:
                if key in {"green", "red"}:
                    errors.append(f"{where}: '{key}' is missing — a stage with one exit is a dead end")
                elif key == "artifact":
                    errors.append(f"{where}: 'artifact' is missing — say what this stage produces")
                continue
            if kind is str and not isinstance(entry[key], str):
                errors.append(f"{where}: '{key}' must be a string")
            elif kind is str and key in {"round", "artifact"} and not entry[key].strip():
                errors.append(f"{where}: '{key}' is empty")
        for exit_name in ("green", "red"):
            exit_spec = entry.get(exit_name)
            if exit_spec is None:
                continue
            if isinstance(exit_spec, str):
                if not exit_spec.strip():
                    errors.append(f"{where}: '{exit_name}' is empty")
                continue
            if not isinstance(exit_spec, dict):
                errors.append(f"{where}: '{exit_name}' must be a name or an object with 'to'")
                continue
            for key in exit_spec:
                if key not in {"to", "who"}:
                    errors.append(f"{where}: unknown key '{key}' in '{exit_name}' — accepted: to, who")
            if not str(exit_spec.get("to") or "").strip():
                errors.append(f"{where}: '{exit_name}' has no 'to' — say where that verdict leads")
            if "who" in exit_spec and not isinstance(exit_spec["who"], str):
                errors.append(f"{where}: '{exit_name}.who' must be a string (free text)")
        for key in entry:
            if key not in ROUND_KEYS:
                errors.append(f"{where}: unknown key '{key}' — accepted: "
                              f"{', '.join(sorted(ROUND_KEYS))}")
    return errors


def card_round(body: str) -> str:
    """The ``round=<value>`` token in the first non-empty lines of the body, or ''."""
    for line in (body or "").splitlines()[:5]:
        for token in line.replace("·", " ").split():
            if token.startswith("round="):
                return token[len("round="):].strip()
    return ""


def check_round(name: str, card: dict[str, Any]) -> list[str]:
    """Is the card's round a known one, and present when the crew demands it?

    The vocabulary is the crew's, not the plugin's: the table names the rounds, and the
    refusal lists them. Nothing here decides which round comes next — that is the table's job
    and the orchestrator's judgement.
    """
    errors = validate_rounds(name)
    if errors:
        return [f"the round table is invalid, so round= cannot be checked — {len(errors)} "
                f"problem(s), first: {errors[0]}. Run /crew rounds {name} check"]
    table, _ = load_rounds(name)
    if not table:
        return []
    known = sorted(table["rounds"])
    value = str(card.get("round") or "")
    if not value:
        return ([f"round is missing — this crew declares its rounds; accepted: "
                 f"{', '.join(known)}"] if table["require"] else [])
    if value not in table["rounds"]:
        return [f"round '{value}' is not one of this crew's rounds — accepted: "
                f"{', '.join(known)}"]
    return []


def card_contract(card: dict[str, Any]) -> dict[str, Any]:
    """The exact dict handed to an ``external`` check: same keys from both seams.

    A crew writing its own lint has to be able to read the card without guessing field names,
    and the two seams see different things — the tool passes the create args, the claim reads a
    database row. Both are normalized here, and an absent value is ``null`` rather than missing,
    so the script tests one thing instead of two.
    """
    out: dict[str, Any] = {name: card.get(name) for name in CARD_FIELDS}
    out["kind"] = str(card.get("kind") or card_kind(str(card.get("body") or "")))
    out["round"] = str(card.get("round") or card_round(str(card.get("body") or "")))
    skills = out.get("skills")
    if isinstance(skills, str):
        try:
            parsed = json.loads(skills)
        except ValueError:
            parsed = [s.strip() for s in skills.split(",") if s.strip()]
        skills = parsed
    if skills is None:
        skills = []
    elif not isinstance(skills, list):
        skills = [skills]
    out["skills"] = [str(s) for s in skills]
    return out


def rule_matches(rule: dict[str, Any], card: dict[str, Any], crew_name: str,
                 seam: str = "create") -> bool:
    """Does this rule apply to this card? Scope first, then the card predicate."""
    scope = rule.get("scope") if isinstance(rule.get("scope"), dict) else {}
    if scope.get("crew") not in (None, "", crew_name):
        return False
    for field in ("creator", "assignee", "board"):
        wanted = scope.get(field)
        if wanted in (None, ""):
            continue
        value = card.get({"creator": "created_by"}.get(field, field))
        if str(value or "") != str(wanted):
            return False
    when = rule.get("when") if isinstance(rule.get("when"), dict) else {}
    for field, wanted in when.items():
        if field == "seam":
            # A rule can belong to one door: "the artifact exists" is a completion rule, and
            # applying it at create would refuse every card that has not run yet.
            if seam != str(wanted):
                return False
        elif field == "kind":
            if card.get("kind") != wanted:
                return False
        elif str(card.get(field) or "") != str(wanted):
            return False
    return True


def count_cards(board: str, assignee: str, statuses: tuple[str, ...]) -> int:
    """How many cards this assignee holds in these statuses — one read-only query."""
    db = board_db(board)
    if not db.exists():
        return 0
    marks = ",".join("?" for _ in statuses)
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = con.execute(
                f"select count(*) from tasks where assignee = ? and status in ({marks})",
                (assignee, *statuses)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return 0
    return int(row[0]) if row else 0


def first_line_block(body: str) -> str:
    """The first non-empty line of the body — the card header by definition, not by hope."""
    for line in (body or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _assert_failures(spec: dict[str, Any], card: dict[str, Any], board: str) -> list[str]:
    """The reasons one assert is not satisfied. Empty list means it holds."""
    if "arg" in spec:
        name = str(spec["arg"])
        value = card.get(name)
        if spec.get("required") and value in (None, "", [], {}):
            return [f"{name} is missing or empty"]
        if value is None and ("gte" in spec or "lte" in spec):
            bound = spec.get("gte", spec.get("lte"))
            op = ">=" if "gte" in spec else "<="
            return [f"{name} is missing (must be {op} {bound})"]
        if "gte" in spec or "lte" in spec:
            try:
                number = float(str(value))
            except (TypeError, ValueError):
                return [f"{name} is not a number ({value!r})"]
            if "gte" in spec and number < float(spec["gte"]):
                return [f"{name} is {number:g}, must be >= {float(spec['gte']):g}"]
            if "lte" in spec and number > float(spec["lte"]):
                return [f"{name} is {number:g}, must be <= {float(spec['lte']):g}"]
        if "matches" in spec and not re.search(str(spec["matches"]), str(value or "")):
            return [f"{name} does not match /{spec['matches']}/"]
        if "each" in spec:
            items = value if isinstance(value, list) else ([value] if value else [])
            each = spec["each"]
            if each == "nonempty":
                if not items or any(not str(i).strip() for i in items):
                    return [f"{name} has an empty entry"]
            elif isinstance(each, dict) and "matches" in each:
                pattern = str(each["matches"])
                bad = [str(i) for i in items if not re.search(pattern, str(i))]
                if bad:
                    return [f"{name} has entries that do not match /{pattern}/: {', '.join(bad)}"]
            else:
                return [f"unsupported 'each' {each!r} — use \"nonempty\" or {{\"matches\": \"...\"}}"]
        return []
    if "body" in spec:
        body = str(card.get("body") or "")
        mode = str(spec["body"])
        # A rule that cannot fire is worse than no rule: it looks like protection. A body assert
        # with the wrong key name used to pass in silence, so a misspelt rule was indistinguishable
        # from a satisfied one — the exact failure this mechanism exists to remove.
        if mode in {"contains", "not_contains"}:
            text = str(spec.get("text") or "")
            if not text:
                return [f"assert 'body: {mode}' has no 'text' — this rule cannot fire; "
                        f"write {{\"body\": \"{mode}\", \"text\": \"...\"}}"]
            present = text in body
            # `contains` REQUIRES the text; `not_contains` FORBIDS it. They read as opposites and
            # are the opposite of each other — a prohibition written with `contains` is a rule
            # that demands the very thing it was meant to stop, and it fires on nothing.
            if mode == "contains" and not present:
                return [f"body does not contain {text!r}"]
            if mode == "not_contains" and present:
                return [f"body contains {text!r}, which this rule forbids"]
        elif mode == "regex":
            pattern = str(spec.get("pattern") or "")
            if not pattern:
                return ["assert 'body: regex' has no 'pattern' — this rule cannot fire"]
            where = str(spec.get("where") or "anywhere")
            target = first_line_block(body) if where == "first-line-block" else body
            if not re.search(pattern, target):
                where_text = "the first non-empty line" if where == "first-line-block" else "the body"
                return [f"{where_text} does not match /{pattern}/"]
        else:
            return [f"unsupported body assert {mode!r} — use \"contains\" or \"regex\""]
        for key in spec:
            if key not in {"body", "text", "pattern", "where"}:
                return [f"unknown key {key!r} in a body assert — accepted: body, text, pattern, where"]
        return []
    if "count" in spec and str(spec["count"]) == "running_by_assignee":
        assignee = str(card.get("assignee") or "")
        # running AND ready: a card waiting in the queue already occupies the slot this rule is
        # about. Counted per board, read-only, best effort — two creates in the same instant can
        # both see the old number, so this is a coarse brake and the rule's own text should say so.
        total = count_cards(board, assignee, ("running", "ready"))
        if "lt" in spec and total >= int(spec["lt"]):
            return [f"{assignee} already holds {total} card(s) in running/ready (limit < {spec['lt']})"]
        if "gte" in spec and total < int(spec["gte"]):
            return [f"{assignee} holds {total} card(s) in running/ready (needs >= {spec['gte']})"]
        return []
    return [f"unsupported assert {spec!r} — the plugin cannot evaluate it"]


EXTERNAL_CWD = ("crew_home", "board_workdir")


def external_workdir(spec: dict[str, Any], board: str, name: str) -> Optional[Path]:
    """Where an external check runs: the crew's own home by default, the board's dir on request.

    The crew's script lives next to its rules, so that is where a relative ``cmd`` has to
    resolve. ``board_workdir`` exists for a lint that inspects the checkout itself.
    """
    choice = str(spec.get("cwd") or "crew_home")
    if choice == "crew_home":
        home = crew_home(name)
        return home if home.is_dir() else None
    directory = str(board_meta(board).get("default_workdir") or "")
    return Path(directory) if directory and Path(directory).is_dir() else None


def resolve_external_cmd(cmd: str, name: str) -> tuple[list[str], list[str]]:
    """The argv to run, and the problems that stop it. The executable must live in the crew home.

    A crew's check runs on every card and the machinery grants it nothing over the host: letting
    `cmd` point anywhere would turn "a rule the crew wrote" into "any binary this file names".
    Relative paths resolve against the crew home, never against the caller's cwd.
    """
    parts = shlex.split(cmd)
    if not parts:
        return [], ["external rule has no cmd"]
    home = crew_home(name)
    try:
        home = home.resolve()
    except OSError:
        return [], [f"crew home {crew_home(name)} cannot be resolved"]
    target = Path(parts[0]).expanduser()
    target = target if target.is_absolute() else home / target
    try:
        resolved = target.resolve()
    except OSError:
        return [], [f"external cmd {parts[0]!r} cannot be resolved"]
    try:
        resolved.relative_to(home)
    except ValueError:
        return [], [f"external cmd must stay inside the crew's home ({home}): {resolved} is outside"]
    if not resolved.is_file():
        return [], [f"external cmd not found inside the crew home: {resolved}"]
    return [str(resolved), *parts[1:]], []


def run_external(spec: dict[str, Any], card: dict[str, Any], board: str,
                 name: str = "", seam: str = "create") -> list[str]:
    """Run the crew's own check. Non-zero, timeout or launch error all refuse.

    The card on stdin carries ``seam``: ``create`` or ``claim``. The claim hands over a shape the
    core has rewritten (a branch name, a workspace path), so a check that measures those fields
    needs to know which door it is standing in. The plugin does not interpret the field and does
    not try to make one seam look like the other — it only says where the check is running.
    """
    cmd = str(spec.get("cmd") or "").strip()
    if not cmd:
        return ["external rule has no cmd"]
    argv, problems = resolve_external_cmd(cmd, name)
    if problems:
        return problems
    try:
        timeout = float(spec.get("timeout_seconds") or 5)
    except (TypeError, ValueError):
        timeout = 5.0
    workdir = external_workdir(spec, board, name)
    try:
        payload = dict(card)
        payload["seam"] = seam
        board_name = str(card.get("board") or board or "")
        if card.get("id") and board_name:
            payload["parents"] = parents_of(board_name, str(card["id"]))
        result = subprocess.run(argv, input=json.dumps(payload, ensure_ascii=False),
                                capture_output=True, text=True, timeout=timeout,
                                cwd=str(workdir) if workdir else None,
                                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                     "HOME": str(data_home())})
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"external check could not run: {exc}"]
    if result.returncode != 0:
        said = (getattr(result, "stdout", "") or "").strip()
        err = (getattr(result, "stderr", "") or "").strip()
        # A crash is not a verdict: a check that dies says nothing about the card, and the
        # traceback read as "the card is wrong" sends the reader to fix the wrong thing.
        crashed = ("Traceback (most recent call last)" in (said + err)) or (err and not said)
        if crashed:
            first = (err or said).splitlines()[0][:300]
            return [f"the crew's own check CRASHED (exit {result.returncode}) — a bug in the "
                    f"check, not a verdict on the card. {first}"]
        return [f"external check refused (rc={result.returncode}): {(said or err)[:800]}"]
    return []


def parents_of(board: str, task_id: str) -> list[dict[str, Any]]:
    """The parent cards of this one, as their own contracts — read-only, from task_links.

    The plugin does not know what a parent means to a crew: it hands over the same fields it
    hands over for the card itself, and the crew's own check decides what to compare.
    """
    db = board_db(board)
    if not db.exists() or not task_id:
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            ids = [row[0] for row in con.execute(
                "select parent_id from task_links where child_id = ? order by parent_id", (task_id,))]
        finally:
            con.close()
    except sqlite3.Error:
        return []
    out = []
    for pid in ids:
        row = task_row(board, str(pid))
        if row:
            out.append(card_contract(card_view(row=row, board=board)))
    return out


def cards_in(board: str, statuses: tuple[str, ...], limit: Optional[int] = None,
             newest_first: bool = False) -> list[dict[str, Any]]:
    """Every card on one board in these statuses, read-only — the input to a batch check."""
    db = board_db(board)
    if not db.exists():
        return []
    marks = ",".join("?" for _ in statuses)
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            order = "order by rowid desc" if newest_first else "order by id"
            tail = f" limit {int(limit)}" if limit else ""
            rows = con.execute(
                f"select * from tasks where status in ({marks}) {order}{tail}",
                statuses).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    return [dict(r) for r in rows]


def task_row(board: str, task_id: str) -> dict[str, Any]:
    """One card, read-only, from the board's database — what the claim payload does not carry."""
    db = board_db(board)
    if not db.exists():
        return {}
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            row = con.execute("select * from tasks where id = ?", (task_id,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return {}
    return dict(row) if row else {}


def evaluate_rules(crew_name: str, crew: dict[str, Any], card: dict[str, Any],
                   board: str, seam: str = "create") -> list[dict[str, Any]]:
    """Every rule that refuses this card, all of them, in file order.

    All at once on purpose: one refusal per attempt turns a seven-line header into seven round
    trips. The point of the mechanism is that the agent reads a list instead of remembering.
    """
    # The file is validated on every call, not only when someone remembers to run `check`. A
    # rule that silently stops applying is a hole nobody sees, so an invalid file refuses every
    # card on the crew's boards — loudly, with the list — until it is fixed.
    broken = check_rules_file(crew_name, crew, strict=False)
    if broken:
        return [{"id": "(rules file)",
                 "because": "the crew's rules file is invalid, so no rule is being applied "
                            "until it is fixed",
                 "fix": f"run `/crew rules {crew_name} check` and fix what it lists",
                 "problems": broken}]
    rules, errors = load_rules(crew_name, crew)
    failures: list[dict[str, Any]] = []
    for error in errors:
        failures.append({"id": "(rules file)", "because": error, "fix": "fix the rules file",
                         "problems": [error]})
    # Asserts and `external` see the SAME normalized card: in the claim path `skills` arrives as
    # the database's JSON text, and a list assert tested against that text matches nothing.
    normalized = card_contract(card)
    for rule in rules:
        if not rule_matches(rule, normalized, crew_name, seam):
            continue
        problems: list[str] = []
        for spec in (rule.get("assert") or []):
            if isinstance(spec, dict):
                problems += _assert_failures(spec, normalized, board)
        external = rule.get("external")
        if isinstance(external, dict):
            problems += run_external(external, normalized, board, crew_name, seam)
        if problems:
            failures.append({"id": str(rule.get("id") or "(no id)"),
                             "because": str(rule.get("because") or ""),
                             "fix": str(rule.get("fix") or ""),
                             "problems": problems})
    return failures


def format_failures(failures: list[dict[str, Any]], board: str) -> str:
    """The refusal body: starts with ``rule <id>:``, numbered, every failure at once."""
    # First line is the ids and nothing else: the reader on the other end sees a truncated
    # message, and with four rules of because+fix the part that gets cut is exactly the list of
    # what fired. It still says "refused", so the source is not mistaken for a premise or a slot.
    lines = ["refused by rules: " + ", ".join(f["id"] for f in failures)]
    for index, failure in enumerate(failures):
        # Numbered from 1 for every rule: a list that starts at 2 makes the reader think a
        # rule went missing.
        head = f"{index + 1}. rule '{failure['id']}': " + (failure.get("because") or "refused")
        lines.append(head)
        for problem in failure.get("problems") or []:
            lines.append(f"   - {problem}")
        if failure.get("fix"):
            lines.append(f"   fix: {failure['fix']}")
    return "\n".join(lines)


def check_rules_file(crew_name: str, crew: dict[str, Any], *,
                     strict: bool = True) -> list[str]:
    """Validate the rules file itself, before it starts refusing real cards.

    ``strict`` adds the design warnings — the `when.kind` hole — which `check` and the doctor
    report, but which must NOT refuse cards: a crew can legitimately scope rules by kind while
    it is still writing the rule that makes kind mandatory.
    """
    path = rules_path(crew_name, crew)
    if path is None:
        return []  # no file means no rules, not a broken install
    rules, errors = load_rules(crew_name, crew)
    if errors:
        return errors
    return check_rules_file_content(crew_name, crew, rules, strict=strict)


def check_rules_file_content(crew_name: str, crew: dict[str, Any], rules: list[dict[str, Any]],
                             *, strict: bool = True) -> list[str]:
    """The same validation over rules already in memory — used when refusing a write."""
    problems: list[str] = []
    seen: set[str] = set()
    declares_kind = False
    uses_kind_scope: list[str] = []
    members = crew.get("profiles") or []
    for rule in rules:
        rid = str(rule.get("id") or "")
        if not rid:
            problems.append("a rule has no id")
        elif rid in seen:
            problems.append(f"duplicate rule id '{rid}'")
        seen.add(rid)
        scope_raw, when_raw = rule.get("scope"), rule.get("when")
        scope = scope_raw if isinstance(scope_raw, dict) else {}
        for field in ("creator", "assignee"):
            if scope.get(field) and str(scope[field]) not in members:
                problems.append(f"rule '{rid}': {field} '{scope[field]}' is not a member")
        when = when_raw if isinstance(when_raw, dict) else {}
        if when.get("seam") and str(when["seam"]) not in {"create", "claim", "complete", "update"}:
            problems.append(f"rule '{rid}': when.seam must be create, claim, complete or update")
        if when.get("kind"):
            uses_kind_scope.append(rid)
        for spec in (rule.get("assert") or []):
            if not isinstance(spec, dict) or not ({"arg", "body", "count"} & set(spec)):
                problems.append(f"rule '{rid}': unsupported assert {spec!r}")
            elif "body" in spec:
                # Caught here as well as at evaluation: `check` must say a rule cannot fire
                # BEFORE a card is created, not after the rule has been trusted for a day.
                mode = spec.get("body")
                needed = {"contains": "text", "not_contains": "text",
                          "regex": "pattern"}.get(str(mode))
                if needed is None:
                    problems.append(f"rule '{rid}': unsupported body assert {mode!r}")
                elif not str(spec.get(needed) or "").strip():
                    problems.append(f"rule '{rid}': body assert {mode!r} has no '{needed}' — "
                                    f"it cannot fire")
                else:
                    # A body assert is still how a crew makes kind= mandatory, so it counts for
                    # the `when.kind` check below — and a POSIX class hides there too.
                    value = str(spec.get(needed))
                    if "kind=" in value:
                        declares_kind = True
                    if "[[" in value:
                        problems.append(
                            f"rule '{rid}': pattern uses a POSIX character class ({value!r}); "
                            f"Python re does not read it as you do — use a real class")
            else:
                pattern = str(spec.get("pattern") or spec.get("matches") or "")
                if "kind=" in pattern or "kind=" in str(spec.get("text") or ""):
                    declares_kind = True
                if "[[" in pattern:
                    # The engine is Python `re`. A POSIX class like [[:space:]] is not a space
                    # here — it is a character set that silently matches the wrong thing, so the
                    # rule stops applying and the card is refused for a reason nobody can read.
                    problems.append(
                        f"rule '{rid}': pattern uses a POSIX character class ({pattern!r}); "
                        f"this engine runs Python re — write \\s, \\d, \\w instead")
        external = rule.get("external")
        if external is not None:
            if not isinstance(external, dict) or not str(external.get("cmd") or "").strip():
                problems.append(f"rule '{rid}': external has no cmd")
            elif "timeout_seconds" not in external:
                problems.append(f"rule '{rid}': external has no timeout_seconds")
            elif str(external.get("cwd") or "crew_home") not in EXTERNAL_CWD:
                problems.append(f"rule '{rid}': cwd {external.get('cwd')!r} is not one of "
                                f"{', '.join(EXTERNAL_CWD)}")
            else:
                workdir = external_workdir(external, str((crew.get("boards") or [""])[0]),
                                           crew_name)
                if workdir is None:
                    problems.append(f"rule '{rid}': cwd "
                                    f"{external.get('cwd') or 'crew_home'!r} does not exist")
                else:
                    problems += [f"rule '{rid}': {p}"
                                 for p in resolve_external_cmd(str(external.get("cmd")), crew_name)[1]]
    if strict and uses_kind_scope and not declares_kind:
        # The hole the orchestrator named: `when: {kind: x}` only protects the cards that declare
        # their kind, and forgetting the declaration is exactly the failure it is there to catch.
        problems.append(
            f"rules {', '.join(uses_kind_scope)} are scoped by `when.kind`, but no rule requires "
            f"the card to declare kind= — a card that omits it escapes them all. Add a rule that "
            f"asserts the body contains `kind=`.")
    return problems


def describe_rules(crew_name: str, crew: dict[str, Any]) -> str:
    """`/crew rules <crew>` — what is loaded, in evaluation order."""
    path = rules_path(crew_name, crew)
    if path is None:
        return (f"crew '{crew_name}': no rules yet. Put them at {default_rules_path(crew_name)} "
                f"— the crew's own home, next to its lint.")
    rules, errors = load_rules(crew_name, crew)
    out = [f"crew '{crew_name}' rules: {path}" + ("" if rules else "  (empty)")]
    for error in errors:
        out.append(f"  ERROR: {error}")
    for index, rule in enumerate(rules, start=1):
        scope_raw, when_raw = rule.get("scope"), rule.get("when")
        scope = (", ".join(f"{k}={v}" for k, v in scope_raw.items())
                 if isinstance(scope_raw, dict) else "crew")
        when = (", ".join(f"{k}={v}" for k, v in when_raw.items())
                if isinstance(when_raw, dict) else "")
        assertives = len(rule.get("assert") or []) + (1 if rule.get("external") else 0)
        out.append(f"  {index}. {rule.get('id')}: [{scope}]" + (f" when {when}" if when else "")
                   + f" — {assertives} check(s)")
    return "\n".join(out)


# ---------------------------------------------------------------- enforcement helpers


def _refusal(crew_name: str, board: str, crew: dict, reason: str, fix: str) -> PermissionError:
    allowed = ", ".join(crew.get("profiles") or []) or "(no profiles)"
    return PermissionError(
        f"crew '{crew_name}' owns board '{board}': {reason}\n"
        f"Allowed profiles: {allowed}\n"
        f"Fix: {fix}"
    )


def _board_required_message(crews: dict[str, dict[str, Any]]) -> str:
    head = ("board is required: pass `board` explicitly. A crew is derived from the board and "
            "never passed alongside it — two fields that can disagree is a bug, not a control.")
    if not crews:
        return head + "\nNo crews are defined yet, so any existing board is accepted."
    listing = "\n".join(f"  {name}: {', '.join(crew.get('boards') or []) or '(no boards)'}"
                        for name, crew in sorted(crews.items()))
    return head + "\nBoards by crew:\n" + listing


def _hermes_bin() -> str:
    """Absolute, never bare `hermes`: a dispatcher or worker may not have it on PATH, and a
    block that silently does nothing is worse than no rule at all."""
    return os.environ.get("HERMES_BIN") or shutil.which("hermes") or "/opt/hermes/bin/hermes"


def _run_kanban(argv: list[str], what: str) -> None:
    """Run one board command and make a failure loud instead of silent."""
    try:
        result = subprocess.run(argv, check=False, timeout=60, capture_output=True, text=True)
        if result.returncode != 0:
            logger.error("kanban-plus: %s FAILED (rc=%s): %s", what, result.returncode,
                         (result.stderr or "").strip()[:300])
    except (OSError, subprocess.SubprocessError):
        logger.exception("kanban-plus: could not run %s", what)


# ---------------------------------------------------------------- enforcement


COMPLETE_TOOLS = {"kanban_complete", "kanban_task_complete"}


def guard_completion(args: dict[str, Any], **kw: Any) -> None:
    """Refuse a completion that the crew's rules do not accept — before it is recorded.

    A refusal written after the fact is decoration: the worker believes it finished. Raising
    from ``pre_tool_call`` is the only place where "done" can still be prevented.
    """
    task_id = str(args.get("task_id") or args.get("id") or "").strip()
    if not task_id:
        return
    board = locate_board(task_id) or str(args.get("board") or "")
    if not board:
        return
    match = crew_for_board(board, load())
    if match is None:
        return
    crew_name, crew = match
    row = task_row(board, task_id)
    if not row:
        return
    card = card_view(row=row, board=board)
    failures = card_failures(crew_name, crew, card, board, seam="complete")
    if not failures:
        return
    raise PermissionError(
        signed(f"refused on board '{board}' — the crew does not accept this card as done:\n")
        + format_failures(failures, board) + "\n" + files_state(crew_name, crew))


def guard_tool_call(tool_name: str = "", args: Optional[dict] = None, **kw: Any) -> None:
    note_hook("pre_tool_call")
    if str(tool_name or "") in COMPLETE_TOOLS:
        guard_completion(dict(args or {}), **kw)
        return
    """Refuse an assignment that names no board, an outsider, or a profile the caller may not call.

    Raises ``PermissionError``: ``pre_tool_call`` is fail-closed, so raising IS the block.
    """
    if tool_name not in ASSIGN_TOOLS or not isinstance(args, dict):
        return
    crews = load()

    board = args.get("board")
    if not isinstance(board, str) or not board.strip():
        # Only a real card context may inherit the board: a worker acting on its own card has
        # BOTH HERMES_KANBAN_TASK and HERMES_KANBAN_BOARD set. HERMES_KANBAN_BOARD alone is the
        # chat session's "current board", and accepting it is what made this rule inert in
        # exactly the case it exists to catch (measured: a card with no `board` landed on
        # `default` because the env carried it).
        if os.environ.get("HERMES_KANBAN_TASK"):
            board = os.environ.get("HERMES_KANBAN_BOARD")
    if not isinstance(board, str) or not board.strip():
        raise PermissionError(_board_required_message(crews))
    board = board.strip()

    clash = workdir_clash(board, all_boards())
    if clash:
        raise PermissionError(
            f"board '{board}' shares its workdir with board '{clash}'. Two boards on one "
            f"directory spawn two workers into the same checkout — separate them with "
            f"`hermes kanban boards set-default-workdir` before assigning work."
        )

    assignee = args.get("assignee")
    if not isinstance(assignee, str) or not assignee.strip():
        return
    assignee = assignee.strip()

    match = crew_for_board(board, crews)
    if match is None:
        # A board belongs to a crew before it may take work. Board creation itself is a CLI and
        # dashboard verb — no tool call, no board-lifecycle hook — so this is where it can be
        # enforced mechanically: a crewless board stays inert until someone claims it.
        raise PermissionError(
            f"board '{board}' belongs to no crew, so it may not take work.\n"
            f"Fix: put it in a crew first — `/crew boards <crew> {board}`."
        )
    crew_name, crew = match
    if assignee not in (crew.get("profiles") or []):
        raise _refusal(crew_name, board, crew,
                       f"profile '{assignee}' is not a member of it.",
                       f"assign a member, or add '{assignee}' to crew '{crew_name}'.")
    workers = crew_workers(crew)
    if assignee not in workers:
        raise PermissionError(
            f"crew '{crew_name}' owns board '{board}': profile '{assignee}' is a member but does "
            f"not execute cards.\n"
            f"Who executes in '{crew_name}': {', '.join(workers)}\n"
            f"Fix: assign to one of those, or make '{assignee}' execute with "
            f"`/crew workers {crew_name} <the full list, including it>`."
        )

    # "Who may call whom" is a rule OF THE CREW, not of the profile: the same profile can be a
    # lead in one crew and a leaf in another.
    caller = caller_profile(session_id=str(kw.get("session_id") or ""))
    if caller and not can_call(crew, caller, assignee):
        edges = crew.get("can_call") or {}
        allowed = ", ".join(edges.get(caller) or []) or "(nobody)"
        raise PermissionError(
            f"crew '{crew_name}': profile '{caller}' may not route work to '{assignee}'.\n"
            f"What '{caller}' may call in this crew: {allowed}\n"
            f"Fix: assign to one of those, or add the edge with "
            f"`/crew can {crew_name} {caller} {assignee}`."
        )
    if not caller:
        logger.warning("kanban-plus: caller unknown on board '%s' (crew '%s'); can_call not "
                       "enforced on this call", board, crew_name)

    card = card_view(args)
    card["created_by"] = caller
    failures = card_failures(crew_name, crew, card, board)
    if failures:
        raise PermissionError(
            signed(f"refused on board '{board}' — {len(failures)} rule(s):\n")
            + format_failures(failures, board) + "\n" + files_state(crew_name, crew)
            + (("\n" + hint) if (hint := template_hint(crew_name, crew, card)) else ""))


def failures_path(name: str) -> Path:
    return crew_home(name) / "failures.json"


def exit_policy(name: str, code: Any) -> dict[str, Any]:
    """What this crew says a given worker exit code means. Absent file: the harness default.

    The codes live in the crew's file, never in the plugin: an exit code is a fact of a
    deployment, not of a plugin.
    """
    try:
        data = json.loads(failures_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    on_exit = data.get("on_exit") if isinstance(data, dict) else None
    if not isinstance(on_exit, dict):
        return {}
    entry = on_exit.get(str(code))
    return entry if isinstance(entry, dict) else {}


def on_worker_exited(task_id: str = "", board: str = "", exit_code: Any = None,
                     exit_kind: str = "", retry_status: str = "", **_: Any) -> None:
    """A declared exit code stops the retry loop instead of feeding it.

    The dispatcher retries a failed card until it gives up; a crew that knows an exit code is
    terminal (a quota, a missing capability) says so once, and the card is blocked instead of
    spending the day being retried.
    """
    note_hook("on_kanban_worker_exited")
    board = board or locate_board(task_id) or ""
    if not board or not task_id:
        return
    match = crew_for_board(board, load())
    if match is None:
        return
    crew_name, _ = match
    policy = exit_policy(crew_name, exit_code)
    if not policy:
        return
    kind = str(policy.get("kind") or "capability")
    if kind not in {"capability", "dependency", "needs_input", "transient"}:
        kind = "capability"
    note = str(policy.get("note") or "")
    block_and_tell(board, task_id,
                   signed(f"worker exited {exit_code} ({exit_kind or 'unknown'}); crew "
                          f"'{crew_name}' declares this exit terminal — the card is blocked "
                          f"instead of retried.")
                   + (f"\n  {note}" if note else "")
                   + f"\n  to retry anyway: hermes kanban --board {board} unblock {task_id}",
                   f"block of {task_id} after exit {exit_code}", kind=kind)


def comments_for(board: str, task_id: str, limit: int = 8) -> list[str]:
    """The last comments on one card, read-only — used to say a thing once."""
    db = board_db(board)
    if not db.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "select body from task_comments where task_id = ? order by id desc limit ?",
                (task_id, int(limit))).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    return [str(row[0] or "") for row in rows]


def explain_block(crew_name: str, crew: dict[str, Any], board: str, task_id: str,
                  row: dict[str, Any]) -> None:
    """A card landed in blocked: say whether a crew rule still refuses it, or that none does.

    The plugin cannot know what blocked a card and must not pretend to. It can ask the only
    question it owns — do this crew's rules refuse the card as it stands? — and say the answer.
    When a rule refuses, the thread carries the crew's own reason and fix. When none does, the
    thread says the state came from outside the crew, which stops the reader from hunting a rule
    that never fired. No vocabulary of projects, ports or rounds: the sentence is the same for
    every crew, and it is true by construction, because it was just measured.
    """
    card = card_view(row=row, board=board)
    failures = card_failures(crew_name, crew, card, board, seam="claim")
    if failures:
        ids = ", ".join(str(entry.get("id")) for entry in failures)
        text = signed(f"refused by rules: {ids}\n" + format_failures(failures, board))
        marker = f"refused by rules: {ids}"
    else:
        text = signed(
            f"held outside the crew's rules: no rule of '{crew_name}' refuses this card now.\n"
            f"  the state came from outside the crew — /crew doctor names the config, and the "
            f"card's own events say what happened")
        marker = "held outside the crew's rules"
    if any(marker in comment for comment in comments_for(board, task_id)):
        return
    _run_kanban([_hermes_bin(), "kanban", "--board", board, "comment", task_id, text],
                f"boundary note on {task_id}")


def on_task_updated(task_id: str = "", board: str = "", changed_fields: Any = None,
                    **_: Any) -> None:
    """A body rewritten by something else is re-judged, and named when it no longer fits.

    The write has already committed when this fires, so the refusal cannot prevent it — what it
    can do is stop the card before a worker runs on a body that lost its contract.
    """
    note_hook("on_kanban_task_updated")
    fields = list(changed_fields or [])
    if not fields:
        return
    board = board or locate_board(task_id) or ""
    if not board or not task_id:
        return
    match = crew_for_board(board, load())
    if match is None:
        return
    crew_name, crew = match
    row = task_row(board, task_id)
    if not row:
        return
    if "status" in fields and str(row.get("status") or "") == "blocked":
        explain_block(crew_name, crew, board, task_id, row)
    if "body" not in fields:
        return
    card = card_view(row=row, board=board)
    failures = card_failures(crew_name, crew, card, board, seam="update")
    if not failures:
        return
    block_and_tell(board, task_id,
                   signed("the body was rewritten by something outside the crew "
                          f"({', '.join(fields)}), and it no longer satisfies the rules:\n")
                   + format_failures(failures, board) + "\n" + files_state(crew_name, crew),
                   f"block of {task_id} after an external body rewrite")


def block_and_tell(board: str, task_id: str, reason: str, what: str,
                   kind: str = "needs_input") -> None:
    """Block the card and leave the refusal as a comment on it.

    A block is only a status change: the person or agent reading the card sees `blocked` and
    nothing else. The reason has to travel with the card, in the same shape as the create-time
    refusal — otherwise the only way to learn which rule fired is opening the database.
    """
    signed_reason = signed(reason)
    _run_kanban([_hermes_bin(), "kanban", "--board", board, "block", task_id,
                 "--kind", kind, signed_reason], what)
    _run_kanban([_hermes_bin(), "kanban", "--board", board, "comment", task_id,
                 "--author", "kanban-plus", "--max-len", "2000", signed_reason],
                f"comment of {task_id}")


def block_violating_claim(task_id: str = "", profile_name: str = "", board: str = "",
                          assignee: str = "", **_: Any) -> None:
    note_hook("kanban_task_claimed")
    """Block a card that reached the dispatcher with a profile outside its crew.

    Covers the CLI and the dashboard, where no tool hook fires. Runs in the dispatcher right
    before the spawn, so the block lands on a card that has not worked yet.
    """
    if not task_id:
        return
    board = locate_board(task_id) or board or os.environ.get("HERMES_KANBAN_BOARD") or DEFAULT_BOARD
    match = crew_for_board(board, load())
    if match is None:
        # Same rule on the path no tool hook sees (CLI assign, dashboard click): a board with no
        # crew is inert, so a card that reached the dispatcher is stopped here instead of running.
        block_and_tell(board, task_id,
                       f"board '{board}' belongs to no crew, so it may not take work. "
                       f"Put it in a crew first: `/crew boards <crew> {board}`.",
                       f"block of {task_id} on crewless board {board}")
        return
    crew_name, crew = match
    # A card can also be born from a machine that never passes through the tool or the CLI: the
    # auto-decomposer, a cron, a swarm. Such a card was never refusable, so it cannot be assumed
    # to follow the crew's contract — it is stopped and the crew decides, instead of a worker
    # discovering it mid-run.
    row = task_row(board, task_id)
    creator = str(row.get("created_by") or "")
    known = set(crew.get("profiles") or []) | {"user", ""}
    if creator not in known:
        block_and_tell(board, task_id,
                       f"refused by rules: creator-known\n"
                       f"rule 'creator-known': card created by '{creator}', which does not pass "
                       f"through the card rules — a tool call or a CLI from a profile can be "
                       f"refused, a machine cannot. Review the card and recreate it from a "
                       f"profile of '{crew_name}', or adopt it deliberately.",
                       f"block of {task_id} on board {board} (unknown creator)")
        return
    # The rule is about the profile that will EXECUTE the card, so the assignee decides. The
    # payload's `profile_name` is the dispatching profile, which is a different thing and is what
    # made the first live run block for the wrong reason (it named `default`, not the assignee).
    who = assignee or profile_name
    if who and who in (crew.get("profiles") or []):
        if who in crew_workers(crew):
            # The worker's own process writes the round map and the return card. Without the
            # plugin there the card runs and its findings are lost in silence, so it is refused
            # here — at the moment it would matter, not discovered later.
            state = install_state(who)
            # A profile with no directory at all cannot be spawned by the dispatcher, and that
            # failure is the core's to report; what this gate owns is a REAL profile that would
            # run the card without the hook that carries its findings back.
            exists = home_of(who).is_dir()
            if exists and state.get("verdict") not in {"ok", "installed, disabled"}:
                block_and_tell(board, task_id,
                               f"crew '{crew_name}': profile '{who}' would execute this card, but "
                               f"it does not carry kanban-plus here ({state.get('verdict')} at "
                               f"{state.get('path')}). Its completion hook would not run: the "
                               f"round map and any return card would be lost.\n"
                               f"  fix: install and enable it — ln -s <checkout> "
                               f"<profile>/plugins/kanban-plus && hermes -p {who} plugins "
                               f"enable kanban-plus — then reclaim the card.",
                               f"block of {task_id} on board {board} (worker without the plugin)")
                return
            # The card arrived as the crew allows; the crew's own rules get the last word, and
            # here they are evaluated against what the card ACTUALLY carries in the database,
            # because this hook is handed only the id.
            card_now = card_view(row=row, board=board)
            failures = card_failures(crew_name, crew, card_now, board, seam="claim")
            if not failures:
                # The worker should know the stage before it starts, not when it ends.
                exits = round_exits(crew_name, card_now)
                if exits:
                    _run_kanban([_hermes_bin(), "kanban", "--board", board, "comment", task_id,
                                 "--author", "kanban-plus", "--max-len", "2000", signed(exits)],
                                f"round note on claim of {task_id}")
                return
            if failures:
                # A blocked card says the round did not advance, and where each verdict would
                # have led — the same map a finished card gets, at the moment it matters most.
                exits = round_exits(crew_name, card_now)
                seen = prior_refusals(board, task_id, [f["id"] for f in failures])
                repeat = [f"'{rid}' {n} time(s)" for rid, n in seen.items() if n >= 2]
                hint = template_hint(crew_name, crew, card_now)
                note = (format_failures(failures, board) + "\n"
                        + (f"this card was already refused for {', '.join(repeat)} — when the "
                           f"same rule keeps refusing the same card, check whether the rule or "
                           f"the card is wrong before trying again.\n" if repeat else "")
                        + (f"this round did not advance.\n{exits}\n" if exits else "")
                        + files_state(crew_name, crew) + "\n"
                        + f"the shape the claim hands this card: "
                          f"hermes kanban context {task_id}"
                        + (("\n" + hint) if hint else ""))
                block_and_tell(board, task_id, note, f"block of {task_id} on board {board}")
            return
        workers = crew_workers(crew)
        block_and_tell(board, task_id,
                       f"crew '{crew_name}': profile '{who}' is a member but does not execute "
                       f"cards. Who executes: {', '.join(workers)}. Assign to one of those and "
                       f"reclaim the card.",
                       f"block of {task_id} on board {board} (not a worker)")
        return

    reason = _refusal(crew_name, board, crew,
                      f"profile '{who or '(unknown)'}' is not a member of it.",
                      f"assign a member of '{crew_name}' and reclaim the card.")
    block_and_tell(board, task_id, str(reason), f"block of {task_id} on board {board}")


def _plugin_rev() -> str:
    """Short git revision of the running plugin, read once at import.

    A live session cannot tell an old module from a fixed one, and that doubt costs a debugging
    round: the refusal says which revision refused it.
    """
    try:
        out = subprocess.run(["git", "-C", str(Path(__file__).resolve().parent),
                              "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=3)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


PLUGIN_REV = _plugin_rev()
PLUGIN_LOADED_AT = time.time()


RULES_HELP = """\
CARD RULES — how to write one that actually fires

WHERE
  <HERMES_REAL_HOME>/kanban/crews/<crew>/rules.json   (this plugin never reads another path)

SHAPE
  {"rules": [
     {"id": "header-required",                      // unique; it is what the refusal lists first
      "scope": {"crew": "content",                 // crew  — every card of the crew
                "creator": "lead",      // creator — only cards this profile created
                "assignee": "writer"},  // assignee — only cards for this profile
      "when": {"kind": "example"},                  // only cards whose body declares kind=
      "assert": [ ... ],                            // all of them must hold
      "external": {"cmd": "./lint.sh", "timeout_seconds": 5, "cwd": "crew_home"},
      "because": "why this rule exists",            // shown to the agent
      "fix": "what to write instead"}]}             // shown to the agent

  The values above are examples, not vocabulary: `kind` is whatever your crew writes in the
  body, and the texts are whatever your cards must or must not say. The plugin knows none of it.

  scope fields combine as AND. `scope` and `when` absent means the rule applies to the crew.
  creator/assignee must be members of the crew (check refuses otherwise).

ASSERTS — every one of these is "the card must satisfy this"

  {"arg": "<field>", "required": true}                  field must be present and non-empty
  {"arg": "<field>", "gte": 600}                        number must be >= 600
  {"arg": "<field>", "lte": 7200}                       number must be <= 7200
  {"arg": "<field>", "matches": "^agent-"}              string must match the regex (re.search)
  {"arg": "skills", "each": "nonempty"}                 every list entry non-empty
  {"arg": "skills", "each": {"matches": "^agent-"}} every list entry matches

  {"body": "contains", "text": "aceite="}               the body MUST contain this text
  {"body": "not_contains", "text": "TODO"}              the body MUST NOT contain this text
  {"body": "regex", "pattern": "^kind=[a-z]+",          the body must match;
   "where": "first-line-block"}                         "anywhere" (default) or the first non-empty line

  {"count": "running_by_assignee", "lt": 2}             cards in running+ready for this assignee

  Fields you can name in "arg": id, board, title, body, assignee, created_by, status,
  workspace_kind, workspace_path, branch_name, skills, max_runtime_seconds, kind, round.

EXTERNAL — your own script, for what the vocabulary cannot say
  stdin: the card as JSON, plus "seam": "create" or "claim"
         (the claim hands a shape core has rewritten: branch_name wt/<id>, the worktree path)
  stdout: the refusal text. exit != 0, a timeout or a launch error all refuse.
  cmd resolves inside the crew home; cwd is "crew_home" (default) or "board_workdir".

THE FOUR WAYS A RULE LIES TO YOU — all of them measured
  1. contains vs not_contains: `contains` REQUIRES the text. A prohibition written with
     `contains` demands the forbidden string and fires on nothing.
  2. A body assert with no "text"/"pattern", or an unknown key: it cannot fire. check says so.
  3. A POSIX class like [[:space:]]: Python re reads it as a character set, not as a space.
     Use \\s.
  4. `when: {kind: x}` protects only cards that declare kind= — keep a rule that requires it.

TEST BEFORE TRUSTING IT
  /crew rules <crew> check                     the file, field by field
  /crew rules <crew> test t_<id>               what the rules say about a REAL card
  /crew rules <crew> test t_<id> --seam claim  the same, with the shape the claim hands over
  --seam takes create | claim | complete | update: one door, the same rules
  /crew rules <crew> test --blocked --summary  the whole backlog at once
  /crew rules <crew> test --recent 20          the last 20 real cards: what would be refused
  A rule proved only with a card you wrote yourself proves what you already believe.

ROUNDS (optional, per crew)
  <crew home>/rounds.json: {"require_round": true,
    "rounds": [{"round": "draft", "artifact": "post.md",
                "green": {"to": "editor", "who": "crewmate"},
                "red":   {"to": "author", "who": "crewmate"}}]}
  A card writes round=<value> in its body. On completion the card gets a comment with both
  exits and the artifact. /crew rounds <crew> check  validates the table.
"""


def prior_refusals(board: str, task_id: str, ids: list[str]) -> dict[str, int]:
    """How many times this card was already refused, per rule id — read from its own thread."""
    db = board_db(board)
    if not db.exists() or not ids:
        return {}
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = con.execute("select body from task_comments where task_id = ?",
                               (task_id,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return {}
    counts: dict[str, int] = {}
    for (body,) in rows:
        text = str(body or "")
        if "refused by rules" not in text:
            continue
        for rid in ids:
            if f"rule '{rid}'" in text:
                counts[rid] = counts.get(rid, 0) + 1
    return counts


CARD_PLACEHOLDERS = ("kind", "round", "artifact", "board", "assignee", "base")


def card_template_path(name: str) -> Path:
    """The crew's own body template: ``<crew home>/card.md``. Prose and placeholders, nothing else."""
    return crew_home(name) / "card.md"


def card_base(board: str) -> str:
    """The base a card should name now: the board's workdir, measured. Empty when it is not a repo."""
    workdir = str((board_meta(board) or {}).get("default_workdir") or "").strip()
    if not workdir or not Path(workdir).is_dir():
        return ""
    for ref in ("origin/master", "origin/main", "HEAD"):
        code, out = _git(["rev-parse", "--short", ref], Path(workdir))
        if code == 0 and out:
            return out.strip().splitlines()[0]
    return ""


def render_card_body(name: str, crew: dict[str, Any], values: dict[str, str]) -> tuple[str, list[str]]:
    """Fill the crew's template with what the plugin already knows. It substitutes; it invents nothing."""
    path = card_template_path(name)
    if not path.is_file():
        return "", [f"this crew has no card template — write {path} with placeholders "
                    f"({', '.join('{{' + p + '}}' for p in CARD_PLACEHOLDERS)})"]
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return "", [f"{path}: {exc}"]

    problems: list[str] = []
    known = set(CARD_PLACEHOLDERS)
    for token in re.findall(r"\{\{([a-z_]+)\}\}", text):
        if token not in known:
            problems.append(f"{path}: unknown placeholder {{{{{token}}}}} — known: "
                            f"{', '.join(CARD_PLACEHOLDERS)}")
    for token in CARD_PLACEHOLDERS:
        if "{{" + token + "}}" in text and not str(values.get(token) or "").strip():
            problems.append(f"{{{{{token}}}}} is in the template but has no value here — "
                            f"give it with --{token}"
                            + (" (or a round that declares an artifact)" if token == "artifact" else ""))
    if problems:
        return "", problems
    rendered = text
    for token in CARD_PLACEHOLDERS:
        rendered = rendered.replace("{{" + token + "}}", str(values.get(token) or ""))
    return rendered, []


def card_with_body(name: str, crew: dict[str, Any], *, stage: str, kind: str, board: str,
                   assignee: str, base: str) -> str:
    """`/crew card`: the first line from the rules, then the crew's own template rendered."""
    header = card_template(name, crew, stage)
    table, _ = load_rounds(name)
    artifact = ""
    if stage and stage in table.get("rounds", {}):
        artifact = str((table["rounds"][stage] or {}).get("artifact") or "")
    values = {"kind": kind, "round": stage, "artifact": artifact, "board": board,
              "assignee": assignee, "base": base}
    body, problems = render_card_body(name, crew, values)
    if problems:
        lines = [header, "", "the body could not be assembled:"]
        lines += [f"  - {problem}" for problem in problems]
        lines += ["", f"  write the template: {card_template_path(name)}"]
        return "\n".join(lines)
    lines = [header, "", "body, from the crew's own template:"]
    lines.append(body.rstrip())
    return "\n".join(lines)


def render_and_check(name: str, crew: dict[str, Any], *, stage: str, kind: str, board: str,
                     assignee: str, base: str, created_by: str) -> str:
    """`/crew card --check`: render, then run the crew's rules on the result before any card exists."""
    table, _ = load_rounds(name)
    artifact = str(((table.get("rounds", {}).get(stage) or {}) if stage else {}).get("artifact") or "")
    values = {"kind": kind, "round": stage, "artifact": artifact, "board": board,
              "assignee": assignee, "base": base}
    body, problems = render_card_body(name, crew, values)
    if problems:
        return "the drafts cannot be checked:\n" + "\n".join(f"  - {p}" for p in problems)
    card = {"id": "", "board": board, "title": "", "body": body, "assignee": assignee,
            "created_by": created_by, "status": "ready", "workspace_kind": "", "workspace_path": "",
            "branch_name": "", "skills": [], "max_runtime_seconds": None}
    card["kind"] = card_kind(body)
    card["round"] = card_round(body)
    failures = card_failures(name, crew, card, board, seam="create")
    if not failures:
        return ("would be created on board '" + board + "': no rule refuses this body\n"
                f"  the body this card would carry:\n\n{body.rstrip()}")
    return ("would be REFUSED on board '" + board + "':\n"
            + format_failures(failures, board) + "\n" + files_state(name, crew))


def _cmd_archive(crews: dict[str, dict[str, Any]], parts: list[str]) -> str:
    """`/crew archive --older-than <days> [--board <slug>] [--dry-run]` — done cards out of the way."""
    days, problem = flag_value(parts, "--older-than")
    if problem or not days:
        return wrong("archive", "--older-than needs a number of days — e.g. --older-than 14")
    try:
        window = int(days)
    except ValueError:
        return wrong("archive", f"--older-than takes a number of days, not '{days}'")
    if window < 0:
        return wrong("archive", "--older-than takes a positive number of days")
    board_flag, problem = flag_value(parts, "--board")
    if problem:
        return wrong("archive", problem + " — e.g. --board default")
    dry = "--dry-run" in parts

    boards = [board_flag] if board_flag else sorted({b for crew in crews.values()
                                                     for b in (crew.get("boards") or [])})
    if board_flag and board_flag not in boards:
        known = sorted({b for crew in crews.values() for b in (crew.get("boards") or [])})
        return wrong("archive", f"no crew of this machine owns board '{board_flag}' — "
                                f"boards: {', '.join(known) or '(none)'}")

    cutoff = time.time() - window * 86400
    plan: dict[str, list[str]] = {}
    for board in boards:
        stale = [str(row.get("id")) for row in cards_in(board, ("done",), newest_first=False)
                 if float(row.get("completed_at") or row.get("created_at") or 0) < cutoff]
        if stale:
            plan[board] = stale

    total = sum(len(ids) for ids in plan.values())
    if not total:
        return f"nothing to archive: no done card older than {window} day(s)"
    listing = "\n".join(f"  {board}: {len(ids)} card(s) — {', '.join(ids[:6])}"
                         + (" …" if len(ids) > 6 else "") for board, ids in plan.items())
    if dry:
        return f"would archive {total} card(s) older than {window} day(s):\n{listing}\n" \
               f"  run it: /crew archive --older-than {window}" + (f" --board {board_flag}" if board_flag else "")
    done = 0
    for board, ids in plan.items():
        for start in range(0, len(ids), 50):
            chunk = ids[start:start + 50]
            _run_kanban([_hermes_bin(), "kanban", "--board", board, "archive", *chunk],
                        f"archive of {len(chunk)} done card(s) on {board}")
            done += len(chunk)
    return f"archived {done} card(s) older than {window} day(s):\n{listing}"


def card_template(name: str, crew: dict[str, Any], round_value: str = "") -> str:
    """The body's first line, assembled from what the crew's own rules require.

    The plugin knows no field of any domain, so it does not invent the header: it reads which
    tokens the rules demand (`body: contains "x="`) and prints exactly those, in rule order — the
    shape that will pass, instead of a refusal that only says what is missing.
    """
    rules, errors = load_rules(name, crew)
    if errors:
        return "the rules file does not load — /crew rules %s check" % name
    tokens: list[str] = []
    needs_kind = False
    for rule in rules:
        for spec in (rule.get("assert") or []):
            if not isinstance(spec, dict):
                continue
            text = str(spec.get("text") or "")
            if spec.get("body") == "contains" and text.endswith("=") and text not in tokens:
                tokens.append(text)
            blob = f"{spec.get('pattern') or ''}{spec.get('matches') or ''}{text}"
            if "kind=" in blob:
                needs_kind = True
    table, _ = load_rounds(name)
    # What the card is, then which stage it is in: the two tokens a reader looks for first.
    head = (["kind="] if needs_kind else []) + (["round="] if table else [])
    tokens = head + [t for t in tokens if t not in head]
    if not tokens:
        return (f"crew '{name}': no rule requires a body token, so this crew has no header shape. "
                f"Nothing to assemble.")
    first = " · ".join(tokens)
    lines = [f"crew '{name}' — first line of the body, as its own rules demand:", "", first, ""]
    if round_value and "round=" in tokens:
        lines.append(f"with round={round_value} filled in:")
        lines.append("")
        lines.append(" · ".join(f"{t}{round_value}" if t == "round=" else t for t in tokens))
        lines.append("")
    elif round_value:
        # Saying "filled in" over a line that does not contain it is a false promise.
        lines.append(f"note: this contract has no round= token — --round {round_value} was "
                     f"ignored.")
        lines.append("")
    if table:
        accepted = ", ".join(sorted(table["rounds"]))
        lines.append(f"round= accepts: {accepted}")
        if round_value and round_value not in table["rounds"]:
            lines.append(f"  note: '{round_value}' is NOT one of them")
    lines.append("Fill the values, keep the tokens and the separators. "
                 f"/crew rules {name} test t_<id> --seam claim proves it before you create.")
    return "\n".join(line for line in lines if line != "" or True)


def crew_status(name: str, crew: dict[str, Any]) -> str:
    """One screen: what is on the crew's boards, by status and by stage.

    Everything here is already in the board databases; the only thing missing was someone
    adding it up.
    """
    boards = list(crew.get("boards") or [])
    if not boards:
        return f"crew '{name}': no boards. /crew boards {name} <b1,b2>"
    statuses = ("todo", "ready", "running", "blocked", "review", "done", "triage", "scheduled")
    lines = [f"crew '{name}' — {len(boards)} board(s)"]
    for board in boards:
        rows = cards_in(board, statuses)
        if not rows:
            lines.append(f"  {board}: no cards")
            continue
        counts: dict[str, int] = {}
        stages: dict[str, int] = {}
        for row in rows:
            status = str(row.get("status") or "?")
            counts[status] = counts.get(status, 0) + 1
            stage = card_round(str(row.get("body") or "")) or "(no round=)"
            stages[stage] = stages.get(stage, 0) + 1
        summary = " · ".join(f"{n} {s}" for s, n in sorted(counts.items(), key=lambda kv: -kv[1]))
        lines.append(f"  {board}: {len(rows)} card(s): {summary}")
        by_stage = " · ".join(f"{s} {n}" for s, n in sorted(stages.items(), key=lambda kv: -kv[1]))
        lines.append(f"    by round: {by_stage}")
        blocked = [str(r["id"]) for r in rows if r.get("status") == "blocked"]
        if blocked:
            lines.append(f"    blocked: {', '.join(blocked[:8])}"
                         + (f" (+{len(blocked) - 8})" if len(blocked) > 8 else ""))
    return "\n".join(lines)


def template_hint(name: str, crew: dict[str, Any], card: dict[str, Any]) -> str:
    """The command that would have produced what the rule just refused, when there is one."""
    rules, errors = load_rules(name, crew)
    if errors or not rules:
        return ""
    wants_tokens = any(
        isinstance(spec, dict) and spec.get("body") in {"contains", "regex"}
        for rule in rules for spec in (rule.get("assert") or []))
    if not wants_tokens:
        return ""
    stage = str(card.get("round") or "")
    cmd = f"/crew card {name}" + (f" --round {stage}" if stage else "")
    return f"  or: {cmd}   (prints the first line these rules demand)"


def next_step(name: str, crew: dict[str, Any]) -> str:
    """The one command that moves this crew forward, from the state it is actually in.

    Guided by state, never by a script: a crew with no members needs members, a crew with no
    contract needs a contract, and a crew that has both needs a card. One line, at the end of
    whatever just changed.
    """
    members = crew.get("profiles") or []
    boards = crew.get("boards") or []
    if not members:
        return f"next: /crew profiles {name} <p1,p2,...>"
    if not boards:
        return f"next: /crew boards {name} <board-slug>   (/crew find <text> searches slugs)"
    rules, errors = load_rules(name, crew)
    if errors:
        return f"next: /crew rules {name} check   (the file does not load)"
    if not rules:
        return (f"next: /crew rules {name} init   (no card contract yet: every shape is accepted)"
                f"  ·  or write {default_rules_path(name)}")
    if not crew_workers(crew):
        return f"next: /crew workers {name} <who executes>"
    if not card_template_path(name).is_file():
        return (f"next: /crew card {name}   (the first line your rules demand)\n"
                f"  then make it yours: write {card_template_path(name)} — the body, in your "
                f"vocabulary, with {{{{kind}}}}, {{{{round}}}}, {{{{artifact}}}}, {{{{base}}}}")
    return (f"next: /crew card {name} --check   (renders your template and proves it against "
            f"the rules before the card exists)")


def crew_warnings(name: str, crew: dict[str, Any]) -> list[str]:
    """States that are legal and still leave the crew unprotected — said plainly.

    Nothing here refuses work: these are the observations a person would make after reading the
    files, made for them. Each one names what is weaker than it looks.
    """
    out: list[str] = []
    rules, errors = load_rules(name, crew)
    if errors:
        out.append(f"the rules file does not load, so no rule is being applied: {errors[0]}")
    elif not rules:
        out.append("no card contract: only the structural checks apply (board, creator, member, "
                   "worker) — every card shape is accepted")
    members = crew.get("profiles") or []
    if members and not crew_workers(crew):
        out.append("no member executes cards: every card assigned here is blocked at the claim")
    if rules:
        creators = {str((r.get("scope") or {}).get("creator") or "") for r in rules}
        creators.discard("")
        if len(creators) == len({str((r.get("scope") or {}).get("creator") or "all")
                                 for r in rules}) and creators:
            out.append("every rule is scoped by creator, so a card written by anyone else is "
                       "judged by nothing but the structural checks")
        blind = [str(r.get("id")) for r in rules if not r.get("fix")]
        if blind:
            out.append(f"rule(s) without a fix, so the refusal says what is wrong but not what "
                       f"to write: {', '.join(blind)}")
        kinds = {str((r.get("when") or {}).get("kind") or "") for r in rules}
        kinds.discard("")
        if kinds:
            declares = any("kind=" in str(s.get("text") or s.get("pattern") or "")
                           for r in rules for s in (r.get("assert") or [])
                           if isinstance(s, dict))
            if not declares:
                out.append("rules are scoped by kind=, but nothing makes a card declare it — a "
                           "card that omits the token escapes them all")
    for board in (crew.get("boards") or []):
        rows = cards_in(board, ("done", "blocked", "ready", "running", "review", "triage"))
        blocked = [r for r in rows if r.get("status") == "blocked"]
        if len(blocked) >= 5 and len(blocked) * 2 >= len(rows):
            out.append(f"board '{board}': {len(blocked)} of {len(rows)} cards are blocked — if "
                       f"they look legitimate, a rule may be refusing work it should not "
                       f"(/crew rules {name} test --recent 20)")
    return out


def hooks_path() -> Path:
    return data_home() / "kanban" / "hooks.json"


def note_hook(hook: str, error: str = "") -> None:
    """Record that a hook ran in THIS process, and what it failed at.

    A hook that never fires and a hook that fires and fails look identical from outside: nothing
    happens. This is the difference, written where `/crew doctor` can read it.
    """
    path = hooks_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[hook] = {"at": time.time(), "pid": os.getpid(), "error": error[:300]}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def hooks_report() -> str:
    try:
        data = json.loads(hooks_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "hooks:    no hook has run on this machine yet"
    if not isinstance(data, dict) or not data:
        return "hooks:    no hook has run on this machine yet"
    now = time.time()
    parts = []
    for hook in ("pre_tool_call", "kanban_task_claimed", "kanban_task_completed"):
        entry = data.get(hook) or {}
        if not entry.get("at"):
            parts.append(f"{hook.replace('kanban_task_', '')}: never")
            continue
        age = int(now - float(entry["at"]))
        when = (f"{age}s" if age < 60 else f"{age // 60}m" if age < 3600
                else f"{age // 3600}h" if age < 86400 else f"{age // 86400}d")
        line = f"{hook.replace('kanban_task_', '')}: {when} ago (pid {entry.get('pid')})"
        if entry.get("error"):
            line += f" — LAST ERROR: {entry['error']}"
        parts.append(line)
    return "hooks:    " + " · ".join(parts)


def update_cache_path() -> Path:
    return _first(tool_home() / "update.json", data_home() / "kanban" / "update.json")


def read_update_cache() -> dict[str, Any]:
    try:
        data = json.loads(update_cache_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_update_cache(entry: dict[str, Any]) -> None:
    path = update_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entry, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def update_notice() -> str:
    """One line when the last check found this install behind — the cache, never the network.

    A card is never slowed down or made to depend on a remote: the check happens when someone
    runs `/crew update` or `/crew doctor`, and its result is what ordinary commands repeat.
    """
    data = read_update_cache()
    try:
        behind = int(data.get("behind") or 0)
        checked = float(data.get("checked_at") or 0)
    except (TypeError, ValueError):
        return ""
    if not data:
        return ""
    if behind <= 0:
        age = int((time.time() - checked) // 86400) if checked else 0
        if checked and age >= 7:
            return f"kanban-plus: last update check {age} day(s) ago — /crew update"
        return ""
    age = int(time.time() - checked) if checked else 0
    when = "just now" if age < 3600 else (f"{age // 3600}h ago" if age < 86400
                                          else f"{age // 86400}d ago")
    return (f"⚠ kanban-plus is {behind} commit(s) behind origin (checked {when}) — "
            f"/crew update apply")


def worktree_state(directory: Path) -> str:
    """One line when the running code is an uncommitted working tree.

    A profile that points at a checkout runs whatever is in the directory — including an edit
    made five minutes ago. That is fine while someone is working on it and wrong the moment it
    is called production, so the diagnostic says which one it is.
    """
    if _git(["rev-parse", "--git-dir"], directory)[0] != 0:
        return ""
    _, dirty = _git(["status", "--porcelain"], directory)
    lines = [line for line in str(dirty).splitlines() if line.strip()]
    if not lines:
        return ""
    files = ", ".join(line[2:].strip() for line in lines[:5])
    return (f"state:    {len(lines)} uncommitted change(s) — this machine runs a working tree, "
            f"not a revision: {files}")


def revision_note(running: str, on_disk: str) -> str:
    """The revision in this process against the one on disk.

    A plugin update moves the checkout; it does not rewire a live gateway, which keeps serving
    the module it imported. Comparing the two turns "why is my fix not here?" into one line.
    """
    if not on_disk or running == on_disk:
        return f"revision: {running}"
    return (f"revision: {running} (running) · on disk: {on_disk} — this process still has the "
            f"old module. Re-enable it to rewire: `hermes plugins install <url> --force "
            f"--enable`, or restart the gateway.")


def plugin_dir() -> Path:
    """Where the running plugin actually lives — the symlink resolved."""
    return Path(__file__).resolve().parent


def _git(args: list[str], directory: Path) -> tuple[int, str]:
    try:
        done = subprocess.run(["git", *args], cwd=str(directory), capture_output=True,
                              text=True, timeout=20)
        text = getattr(done, "stdout", None) or getattr(done, "stderr", None) or ""
        return done.returncode, str(text).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)


def update_status(apply: bool = False, directory: Optional[Path] = None) -> str:
    """Compare the installed checkout with its origin, and pull it when asked.

    Reading the code here would be a lie the moment it changes; the revision plus the distance
    from origin is what a person can act on. The plugin touches the network only in this
    function, and only when someone runs `/crew update` — never on a card.
    """
    home = directory or plugin_dir()
    if _git(["rev-parse", "--git-dir"], home)[0] != 0:
        return (f"{home} is not a git checkout, so it cannot be compared or pulled.\n"
                f"  update it the way it was installed: hermes plugins update <name>")
    _, branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], home)
    _, local = _git(["rev-parse", "--short", "HEAD"], home)
    code, origin = _git(["remote", "get-url", "origin"], home)
    if code != 0:
        return (f"kanban-plus {local} on {branch} — no 'origin' remote, so there is nothing to "
                f"compare against.")
    code, listing = _git(["ls-remote", "origin", f"refs/heads/{branch}"], home)
    if code != 0:
        return (f"kanban-plus {local} on {branch}\n  cannot reach origin ({origin}): "
                f"{listing}\n  nothing was changed.")
    remote_sha = listing.split()[0] if listing else ""
    if not remote_sha:
        return f"kanban-plus {local} on {branch} — origin has no branch '{branch}'"
    _git(["fetch", "--quiet", "origin", branch], home)
    _, count = _git(["rev-list", "--count", f"HEAD..origin/{branch}"], home)
    behind = int(count) if count.isdigit() else 0
    write_update_cache({"checked_at": time.time(), "branch": branch, "running": local,
                        "remote": remote_sha[:7], "behind": behind})
    head = f"kanban-plus {local} on {branch}  ({origin})"
    if behind == 0:
        return head + "\n  up to date."
    _, log = _git(["log", "--oneline", "--no-decorate", f"HEAD..origin/{branch}"], home)
    newest = "\n".join("    " + line for line in log.splitlines()[:15])
    if not apply:
        return (f"{head}\n  behind by {behind} commit(s):\n{newest}\n"
                f"  apply with: /crew update apply")
    _, dirty = _git(["status", "--porcelain"], home)
    if dirty.strip():
        return (f"{head}\n  REFUSED: the checkout has local changes — a pull would mix them with\n"
                f"  incoming work. Commit or discard first:\n"
                + "\n".join("    " + line for line in dirty.splitlines()[:10]))
    code, pulled = _git(["pull", "--ff-only", "origin", branch], home)
    if code != 0:
        _, ahead = _git(["rev-list", "--count", f"origin/{branch}..HEAD"], home)
        return (f"{head}\n  REFUSED: not a fast-forward — local history diverged from origin "
                f"({ahead or '0'} commit(s) here that origin does not have).\n"
                f"  Nothing was changed. If this checkout holds no work of its own, the way out "
                f"is to reinstall from the same source:\n"
                f"    hermes plugins install <same url> --force\n"
                f"  If it does hold work, keep it: the divergence is upstream's, and a pull here "
                f"would drop local commits.")
    _, now = _git(["rev-parse", "--short", "HEAD"], home)
    return (f"{head}\n  updated: {local} → {now} ({behind} commit(s)):\n{newest}\n"
            f"  The files are current; a running process is not. `hermes plugins update` moves "
            f"the checkout\n  without rewiring a live gateway, so re-enable it to load the new "
            f"module:\n"
            f"    hermes plugins install <url> --force --enable   (or restart the gateway)\n"
            f"  Until then, every message keeps the old revision — which is how you can tell.")


def files_state(name: str, crew: dict[str, Any]) -> str:
    """One line on the state of the crew's own files, appended to what the plugin says.

    The crew's agent writes rules.json and rounds.json by hand and cannot run the check
    commands itself. Telling it, on every refusal, whether the files it just wrote are valid
    turns "I edited in the dark" into a fact it reads in place.
    """
    rules, rules_errors = load_rules(name, crew)
    round_errors = validate_rounds(name)
    parts = []
    if rules_errors:
        parts.append(f"rules: INVALID — {rules_errors[0]}")
    elif not rules:
        parts.append("rules: none (no card contract)")
    else:
        parts.append(f"rules: {len(rules)} ok")
    if round_errors:
        parts.append(f"rounds: INVALID — {round_errors[0]} (run /crew rounds {name} check)")
    else:
        table, _ = load_rounds(name)
        parts.append("rounds: none" if not table else f"rounds: {len(table['rounds'])} ok")
    return "files: " + " · ".join(parts)


def revision_in_checkout(rev: str) -> bool:
    """Does this revision still exist here? After a history rewrite, old ones do not.

    A signature printing a revision nobody can resolve answers nothing, so an unresolvable one
    carries the moment the module was loaded instead — which is the fact that matters.
    """
    code, _ = _git(["cat-file", "-e", f"{rev}^{{commit}}"], plugin_dir())
    return code == 0


_REV_RESOLVES: Optional[bool] = None


def signed(text: str) -> str:
    """Every message the plugin authors carries the revision that authored it."""
    global _REV_RESOLVES
    if _REV_RESOLVES is None:            # one `git cat-file` per process, never per message
        _REV_RESOLVES = revision_in_checkout(PLUGIN_REV)
    if _REV_RESOLVES:
        return f"[kanban-plus {PLUGIN_REV}] {text}"
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(PLUGIN_LOADED_AT))
    return f"[kanban-plus {PLUGIN_REV} loaded {stamp} — not in this checkout] {text}"


def card_failures(name: str, crew: dict[str, Any], card: dict[str, Any],
                  board: str, seam: str = "create") -> list[dict[str, Any]]:
    """Everything that refuses this card, in one place: the crew's rules and the round check.

    Every seam calls this — create, claim, dry-run and batch — so a card is judged by the same
    code wherever it is measured.
    """
    failures = evaluate_rules(name, crew, card, board, seam)
    round_problems = check_round(name, card)
    if round_problems:
        failures.insert(0, {"id": "round-known",
                            "because": "the round names the artifact this card produces and the "
                                       "two ways out of it",
                            "fix": "write round=<value> in the body, using a value this crew "
                                   "declared in its round table",
                            "problems": round_problems})
    return failures


def round_exits(name: str, card: dict[str, Any]) -> str:
    """Both ways out of this round, as the crew declared them — the map, not the decision.

    The plugin never reads the artifact and never guesses the verdict: it says which round this
    was, what it was supposed to produce, and where each verdict leads.
    """
    table, _ = load_rounds(name)
    value = str(card.get("round") or "")
    if not table or not value or value not in table["rounds"]:
        return ""
    entry = table["rounds"][value]

    def who(exit_spec: Any) -> str:
        # Deliberately untyped: the plugin does not know what a profile, a flow or an owner is,
        # and must not learn. Whatever the crew writes here is printed back to the agent.
        if isinstance(exit_spec, str):
            return exit_spec
        if not isinstance(exit_spec, dict) or not exit_spec.get("to"):
            return "nothing declared"
        kind = str(exit_spec.get("who") or "").strip()
        return f"{exit_spec['to']} ({kind})" if kind else str(exit_spec["to"])

    lines = [f"round={value} · green → {who(entry.get('green'))} · "
             f"red → {who(entry.get('red'))}"]
    if entry.get("artifact"):
        lines.append(f"artifact of this round: {entry['artifact']}")
    if entry.get("because"):
        lines.append(str(entry["because"]))
    return "\n".join(lines)


def hand_answer_back(task_id: str = "", profile_name: str = "", board: str = "",
                     assignee: str = "", summary: str = "", **_: Any) -> None:
    """Hand a finished card's answer back inside the crew, as the crew declared.

    Fires in the WORKER process, so the worker's profile must carry this plugin; without it the
    crew's return rule does not run at all (measured limitation, not an assumption). ``card``
    files a new card for the recipient, which the dispatcher then executes like any other. No
    allowlist edge is required: "only the lead may call, everyone returns to the lead" has edges in
    one direction only, so demanding one would make the declared return impossible. The loop brake
    is that a card is never returned to its own assignee.
    """
    if not task_id:
        return
    board = locate_board(task_id) or board or os.environ.get("HERMES_KANBAN_BOARD") or DEFAULT_BOARD
    note_hook("kanban_task_completed")
    match = crew_for_board(board, load())
    if match is None:
        return
    crew_name, crew = match
    # Before any return logic: a finished card says which round it was and where each verdict
    # leads. The plugin gives the map; reading the artifact and choosing the exit stays human.
    note = round_exits(crew_name, card_view(row=task_row(board, task_id), board=board))
    if note:
        _run_kanban([_hermes_bin(), "kanban", "--board", board, "comment", task_id,
                     "--author", "kanban-plus", "--max-len", "2000", signed(note)],
                    f"round note on {task_id}")
    mode, to = return_target(crew)
    if mode != "card" or not to:
        return
    if to not in (crew.get("profiles") or []):
        logger.warning("kanban-plus: crew '%s' returns to '%s', who is not a member; skipped",
                       crew_name, to)
        return
    author = assignee or profile_name
    # No self-return. That is the loop brake: the recipient's own completed card would otherwise
    # file a card for itself for ever. An edge is NOT required here — "everyone returns to the
    # lead" is the reverse of "only the lead may call", so demanding the call edge would make the
    # declared return impossible.
    if author and author == to:
        logger.debug("kanban-plus: crew '%s' would return %s to itself; skipped", crew_name, to)
        return
    _run_kanban([_hermes_bin(), "kanban", "--board", board, "create",
                 f"return of {task_id}: {author or 'worker'}", "--assignee", to,
                 "--body", summary or "(the original card closed without a summary)"],
                f"return card for {task_id}")


# ---------------------------------------------------------------- /crew


CREW_HELP = """\
CREWS — what a crew is, and what is enforced where

A crew is a name, the profiles that belong to it, and the boards it owns. It adds no new
structure: a Hermes board already is a project (its own DB, workspaces, dispatcher). A crew
states which boards are its own and who may work them.

WHO WRITES WHAT
  The plugin lends the syntax: the seams (create, claim, complete, update), the rule shape, the
  round table, the card template. The crew writes every value — its kinds, its stages, what an
  artifact is called, what a card must say. Nothing here knows your project: two crews can want
  opposite things and both be right, which is the point of a crew.

STORE  <HERMES_REAL_HOME>/crews.json (0600) — never inside kanban.db, never inside a project.
  A board belongs to ONE crew. A board no crew claimed is inert: it takes no work.

WHAT IS ENFORCED, AND WHERE
  create    the board must belong to a crew; the assignee must be a member; `can_call` decides
            who may route work to whom (strict allowlist when present)
  claim     runs in the dispatcher, before any worker spawns. Covers what no tool hook sees
            (a CLI assign, a dashboard click). In order:
              1. board without a crew              → blocked
              2. creator is neither a member nor `user` → blocked (`creator-known`): a machine
                 was never refusable, so its card is not assumed to follow the contract
              3. assignee is not a member          → blocked
              4. assignee is a member but not a worker → blocked, naming who executes
              5. the crew's rules, and round=      → blocked, all failures at once
  completed runs in the worker: files the crew's return card, if the crew declared one.

READING A REFUSAL
  First line is the rule ids and nothing else — a truncated message still names what fired.
  Then, per rule: its `because`, the problems found, and the `fix`.
  Then `files: rules: N ok · rounds: N ok` — the state of the crew's own files.
  Then, on a claim block, where to see the shape the claim hands over.
  Every message is signed `[kanban-plus <rev>]`: a refusal that does not arrive is a session
  running an older module, not a bug.

COMMANDS
  /crew list                          crews, with plugin coverage
  /crew board <slug>                  who works on this board
  /crew find <text>                   search boards, answered in slugs
  /crew new <name>
  /crew profiles <name> <p1,p2,...>   membership
  /crew boards <name> <b1,b2,...>     which boards it owns
  /crew can <name> <caller> <callee,callee> | -     routing allowlist
  /crew workers <name> <p1,p2,...> | -              who executes; `-` means every member
  /crew return <name> card <profile> | off          a finished card files a return card
  /crew rules <name> [help|init|check|test ...]     the card contract — see /crew rules help
  /crew rounds <name> [check]                       the stage table
  /crew doctor                        install per profile, coverage, inert boards
  /crew update [apply]                is this checkout behind origin? `apply` pulls it
  /crew rm <name>

EVERY CREWMATE NEEDS THE PLUGIN
  Each check runs in a different process: the caller's for create, the dispatcher's for the
  claim, the worker's for the return card. A profile without it is a hole, and `/crew doctor`
  names it.
"""


USAGE = (
    "crew — kanban crews\n"
    "  /crew list                          crews, with plugin coverage\n"
    "  /crew board <slug>                  who works on this board\n"
    "  /crew find <text>                   search boards, answered in slugs\n"
    "  /crew new <name>\n"
    "  /crew profiles <name> <p1,p2,...>\n"
    "  /crew boards <name> <b1,b2,...>\n"
    "  /crew can <name> <caller> <callee,callee> | - to clear\n"
    "  /crew workers <name> <p1,p2,...> | - to let every member execute\n"
    "  /crew return <name> card <profile> | off\n"
    "  /crew rules <name> [help | init | check | test <card.json|t_xxx> [--seam] ]\n"
    "  /crew rounds <name> [check]         the crew's stage table\n"
    "  /crew card <name> [--round <x>] [--check]   the body: first line + the crew's card.md\n"
    "  /crew archive --older-than <days> [--dry-run]   done cards out of the way\n"
    "  /crew status <name>                 its boards, by status and by stage\n"
    "  /crew help                          what a crew is, and what is enforced where\n"
    "  /crew doctor                        where the plugin is installed, and whether it works\n"
    "  /crew update [apply]                is this checkout behind origin? `apply` pulls it\n"
    "  /crew source [<git-url> [--branch <name>] | off]\n"
    "  /crew check                         is the clone behind the source?\n"
    "  /crew export <crew> [<member>] [--to <dir> | --push]\n"
    "  /crew import <dir> [--into <crew>] [--force]  |  /crew import --pull [<crew>]\n"
    "  /crew rm <name>"
)


VERB_USAGE = {
    "list": "/crew list",
    "board": "/crew board <slug>",
    "find": "/crew find <text>",
    "new": "/crew new <name>",
    "profiles": "/crew profiles <crew> <p1,p2,...>",
    "boards": "/crew boards <crew> <b1,b2,...>",
    "can": "/crew can <crew> <caller> <callee,callee>   (or: /crew can <crew> <caller> -)",
    "workers": "/crew workers <crew> <p1,p2,...>        (or: /crew workers <crew> -)",
    "return": "/crew return <crew> card <profile>       (or: /crew return <crew> off)",
    "rules": "/crew rules <crew> [check | test t_<id> [--seam create|claim]]  ·  /crew rules help",
    "rounds": "/crew rounds <crew> [check]  ·  /crew rounds help",
    "doctor": "/crew doctor",
    "update": "/crew update [apply]                 ·  is the checkout behind origin?",
    "card": "/crew card <crew> [--round <stage>] [--kind x] [--base sha] [--assignee p] "
            "[--board b] [--check]",
    "archive": "/crew archive --older-than <days> [--board <slug>] [--dry-run]",
    "status": "/crew status <crew>                    ·  what is on its boards, by status and stage",
    "rm": "/crew rm <crew>",
    "source": "/crew source [<git-url> [--branch <name>] | off]",
    "check": "/crew check        ·  is the clone behind the source?",
    "export": "/crew export <crew> [<member>] [--to <dir> | --push] [--dry-run] [--force]",
    "import": "/crew import <dir> [--into <crew>] [--force]  ·  /crew import --pull [<crew>] "
              "(no name: every bundle)",
    "help": "/crew help",
}


def wrong(verb: str, problem: str) -> str:
    """A command that was called wrong: what is wrong, the exact form, and where to read more.

    A bare usage list makes the reader find the verb again; naming the form of THAT verb, with
    the help pointer, is the difference between a correction and a search.
    """
    usage = VERB_USAGE.get(verb) or "/crew help"
    pointer = ("/crew rules help" if verb in {"rules", "rounds"} else "/crew help")
    return f"{problem}\n  usage: {usage}\n  → {pointer}"


def _cmd_can(crews: dict[str, dict[str, Any]], parts: list[str]) -> str:
    """`/crew can <crew> <caller> <callee,callee>` — set one caller's allowlist. `-` clears it."""
    if len(parts) < 4:
        return wrong("can", "a can edge needs a crew, a caller and at least one callee")
    name, caller = parts[1], parts[2]
    if name not in crews:
        return f"crew '{name}' does not exist\n  crews: /crew list  ·  create: /crew new {name}"
    crew = crews[name]
    people = crew.get("profiles") or []
    if caller not in people:
        return f"'{caller}' is not a member of '{name}'. Members: {', '.join(people) or '-'}"
    edges = crew.get("can_call")
    if not isinstance(edges, dict):
        edges = {}
    targets = [t.strip() for t in ",".join(parts[3:]).split(",") if t.strip()]
    if targets == ["-"]:
        edges.pop(caller, None)
    else:
        outsiders = [t for t in targets if t not in people]
        if outsiders:
            return (f"not members of '{name}': {', '.join(outsiders)}. "
                    f"Members: {', '.join(people)}")
        edges[caller] = targets
    crew["can_call"] = edges
    save(crews)
    if not edges:
        return f"crew '{name}': can_call is empty — any member may call any member"
    return "crew '{}' can_call: {}".format(
        name, "; ".join(f"{k} -> {', '.join(v)}" for k, v in sorted(edges.items())))


def _cmd_return(crews: dict[str, dict[str, Any]], parts: list[str]) -> str:
    """`/crew return <crew> card <profile> | off` — how a finished card hands its answer back."""
    if len(parts) < 3:
        return wrong("return", "a return needs a crew, the mode and the profile")
    name, mode = parts[1], parts[2].lower()
    if name not in crews:
        return f"crew '{name}' does not exist\n  crews: /crew list  ·  create: /crew new {name}"
    crew = crews[name]
    if mode in {"off", "none"}:
        crew["return"] = {"mode": "off", "to": ""}
        save(crews)
        return f"crew '{name}': return is off"
    if mode != "card" or len(parts) < 4:
        return wrong("return", "a return needs a crew, the mode and the profile")
    to = parts[3]
    if to not in (crew.get("profiles") or []):
        return f"'{to}' is not a member of '{name}'"
    crew["return"] = {"mode": "card", "to": to}
    save(crews)
    return f"crew '{name}': a finished card files a return card for '{to}'"


def _cmd_boards(crews: dict[str, dict[str, Any]], name: str, items: list[str]) -> str:
    """`/crew boards <crew> <b1,b2,...>` — refuses a shared workdir or a duplicate name."""
    boards = all_boards()
    # A slug nobody has is not a board: without this, a typo becomes a crew that owns nothing and
    # looks configured.
    unknown = [b for b in items if b not in boards]
    if unknown:
        near = ", ".join(sorted(boards)[:8]) or "(none)"
        return (f"REFUSED — no board called {', '.join(unknown)}.\n"
                f"  boards here: {near}\n  search: /crew find <text>")
    shared = [f"{b} and {workdir_clash(b, boards)}" for b in items if workdir_clash(b, boards)]
    if shared:
        return ("REFUSED — shared workdir: " + "; ".join(shared) +
                "\nSeparate the directories with `hermes kanban boards set-default-workdir`.")
    dupes = name_clashes(items, boards)
    if dupes:
        return (f"REFUSED — duplicate names inside '{name}': " + "; ".join(dupes) +
                "\nRename one board with `hermes kanban boards rename`: the slug routes, but a "
                "repeated name is what makes a person or an agent pick the wrong board.")
    others = {b: n for n, c in crews.items() if n != name for b in (c.get("boards") or [])}
    taken = [b for b in items if b in others]
    crews[name]["boards"] = items
    save(crews)
    note = (f"\nnote: {', '.join(taken)} already belong(s) to another crew; first match wins"
            if taken else "")
    return f"crew '{name}': boards = {items}{note}\n{next_step(name, crews[name])}"


def _cmd_rules(crews: dict[str, dict[str, Any]], parts: list[str]) -> str:
    """`/crew rules <crew> [help | init | check | test <card.json> [create|refuse]]`."""
    if len(parts) < 2:
        return wrong("rules", "a rules command needs a crew")
    name = parts[1]
    if name not in crews:
        return f"crew '{name}' does not exist\n  crews: /crew list  ·  create: /crew new {name}"
    crew = crews[name]
    sub = parts[2] if len(parts) > 2 else ""
    if sub in {"help", "-h", "--help"}:
        return RULES_HELP
    if sub == "init":
        path = default_rules_path(name)
        if path.exists():
            return (f"crew '{name}' already has {path} — edit it, or delete it to start over")
        starter = {"rules": [
            {"id": "kind-required", "scope": {"crew": name},
             "assert": [{"body": "regex", "pattern": "^kind=(plan|feature|fix)",
                         "where": "first-line-block"}],
             "because": "todo card diz o que e; sem isso uma regra escopada por kind nao o alcanca",
             "fix": "comece o corpo com kind=plan, kind=feature ou kind=fix"},
            {"id": "aceite-required", "scope": {"crew": name},
             "assert": [{"body": "contains", "text": "aceite="}],
             "because": "trabalho sem criterio de aceite nao tem como ser julgado",
             "fix": "escreva aceite=<como se sabe que esta pronto>"},
            {"id": "runtime-required", "scope": {"crew": name},
             "assert": [{"arg": "max_runtime_seconds", "gte": 600}],
             "because": "0 mata o worker no meio e o relatorio se perde",
             "fix": "defina max_runtime_seconds=1800"},
        ]}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(starter, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
        problems = check_rules_file(name, crew)
        return (f"crew '{name}': wrote {path}" + ("" if not problems
                else "\nBUT: " + "; ".join(problems))
                + f"\n{next_step(name, crews[name])}")
    if sub in {"check", "validate"}:
        problems = check_rules_file(name, crew)
        if not problems:
            return f"crew '{name}': rules file ok"
        return (f"crew '{name}': rules file is INVALID — {len(problems)} problem(s):\n"
                + "\n".join(f"  - {p}" for p in problems))
    if sub == "test":
        if len(parts) < 4:
            return ("usage: /crew rules test <crew> <card.json | t_xxx> [create|refuse]\n"
                    "       /crew rules test <crew> --blocked\n"
                    "       /crew rules test <crew> --board <slug>")
        if "--recent" in parts:
            index = parts.index("--recent")
            try:
                how_many = int(parts[index + 1])
            except (IndexError, ValueError):
                return wrong("rules", "--recent needs a number, e.g. --recent 20")
            statuses = ("done", "blocked", "ready", "running", "review", "triage")
            out, refused, total = [f"crew '{name}' — the last {how_many} card(s) on its boards:"], 0, 0
            for board in (crew.get("boards") or []):
                for row in cards_in(board, statuses, limit=how_many, newest_first=True):
                    total += 1
                    failures = card_failures(name, crew, card_view(row=row, board=board),
                                             board, seam="claim")
                    if not failures:
                        continue
                    refused += 1
                    ids = ", ".join(f["id"] for f in failures)
                    out.append(f"  {row['id']}  {row.get('status'):8s} REFUSED: {ids}")
            out.append(f"{total} card(s), {refused} would be refused")
            if refused:
                out.append(f"  A rule that refuses cards it should not is the failure this file "
                           f"cannot see by itself. Read a few and decide: /crew rules {name} test "
                           f"t_<id> --seam claim")
            return "\n".join(out)

        if "--blocked" in parts or "--board" in parts:
            summary = "--summary" in parts
            if len(parts) > 3 and parts[3] == "--board":
                if len(parts) < 5 or parts[4].startswith("--"):
                    return wrong("rules", "--board needs a board slug")
                boards = [parts[4]]
            else:
                boards = list(crew.get("boards") or [])
            statuses = ("blocked",) if "--blocked" in parts else ("blocked", "ready", "todo")
            out, refused = ["crew '%s' — cards in %s:" % (name, ", ".join(statuses))], 0
            total = 0
            for board in boards:
                for row in cards_in(board, statuses):
                    total += 1
                    failures = card_failures(name, crew, card_view(row=row, board=board), board)
                    if not failures:
                        out.append(f"  {row['id']}  ok" if summary
                                   else f"  {row['id']}  {board}  ok")
                        continue
                    refused += 1
                    ids = ", ".join(f["id"] for f in failures)
                    out.append(f"  {row['id']}  {ids}" if summary
                               else f"  {row['id']}  {board}  REFUSED: {ids}")
                    if summary:
                        continue
                    for failure in failures:
                        for problem in failure.get("problems") or []:
                            out.append(f"      - {problem}")
            out.append(f"{total} card(s) checked, {refused} would be refused")
            return "\n".join(out)
        target = parts[3]
        if target.startswith("t_"):
            # A real card beats a card the author invented: the invented one carries the author's
            # blind spots, and a rule that only fails on the blind spots is not proven.
            row, found = {}, ""
            for candidate in (crew.get("boards") or []):
                row = task_row(candidate, target)
                if row:
                    found = candidate
                    break
            if not row:
                return f"no card {target} on the boards of crew '{name}'"
            card, board = card_view(row=row, board=found), found
        else:
            try:
                card = json.loads(Path(target).expanduser().read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                return f"cannot read {target}: {exc}"
            board = str(card.get("board") or next(iter(crew.get("boards") or []), DEFAULT_BOARD))
            card = card_view(args=card)
        seam = "create"
        if "--seam" in parts:
            index = parts.index("--seam")
            seam = parts[index + 1] if len(parts) > index + 1 else "create"
            if seam not in {"create", "claim", "complete", "update"}:
                return wrong("rules", "--seam takes create, claim, complete or update")
        failures = card_failures(name, crew, card, board, seam)
        expected = parts[4].strip().lower() if len(parts) > 4 else ""
        verdict = ("refuse" if failures else "create")
        if expected in {"create", "refuse"} and expected != verdict:
            return (f"WRONG EXPECTATION — you expected '{expected}' and the rules say "
                    f"'{verdict}'.\n" + (format_failures(failures, board) if failures
                                          else "no rule refuses it"))
        if not failures:
            return f"would be created on board '{board}': no rule refuses it"
        hint = template_hint(name, crew, card)
        return (f"would be REFUSED on board '{board}':\n" + format_failures(failures, board)
                + (("\n" + hint) if hint else ""))
    return describe_rules(name, crew)


def _cmd_workers(crews: dict[str, dict[str, Any]], name: str, values: str) -> str:
    """`/crew workers <crew> <p1,p2,...> | -` — who in the crew may execute a card."""
    if name not in crews:
        return f"crew '{name}' does not exist\n  crews: /crew list  ·  create: /crew new {name}"
    crew = crews[name]
    if values.strip() in {"-", "all", "everyone"}:
        crew.pop("workers", None)
        save(crews)
        return f"crew '{name}': every member executes cards"
    items = [v.strip() for v in values.split(",") if v.strip()]
    outsiders = [p for p in items if p not in (crew.get("profiles") or [])]
    if outsiders:
        members = crew.get("profiles") or []
        return (f"REFUSED — not members of '{name}': {', '.join(outsiders)}\n"
                f"Members: {', '.join(members) or '(none)'}\n"
                f"  fix: add them to the crew first — /crew profiles {name} "
                f"{','.join(members + outsiders)}   (the full list, it replaces)")
    crew["workers"] = items
    save(crews)
    return f"crew '{name}': workers = {items}\n{next_step(name, crews[name])}"


def handle_command(command: str = "", args: Optional[dict] = None, **_: Any) -> str:
    """The `/crew` command, with the one-line update notice attached to ordinary answers.

    A person using the tool should learn that it is behind without going to look; a diagnostic
    (`update`, `doctor`, `help`) is where that question is asked and answered in full.
    """
    text = (command or "").strip()
    if args and isinstance(args, dict):
        text = text or str(args.get("args") or "")
    verb = text.split()[0] if text.split() else ""
    out = _dispatch(command=command, args=args)
    if verb in {"update", "upgrade", "doctor", "help", "?"}:
        return out
    note = update_notice()
    return out if not note or note in out else f"{out}\n\n{note}"


def _dispatch(command: str = "", args: Optional[dict] = None, **_: Any) -> str:
    """The ``/crew`` slash command. Mutations write the store; the hooks re-read it."""
    text = (command or "").strip()
    if args and isinstance(args, dict):
        text = text or str(args.get("args") or "")
    parts = text.split()
    if not parts:
        return USAGE
    crews = load()

    if parts[0] in {"list", "ls"}:
        if not crews:
            return "no crews yet. Use: /crew new <name>"
        out = []
        for name, crew in sorted(crews.items()):
            missing = coverage(crew)
            state = (f"  WARNING: without kanban-plus: {', '.join(missing)}" if missing
                     else "  ok: full coverage")
            out.append(f"{name}: profiles=[{', '.join(crew.get('profiles') or []) or '-'}] "
                       f"boards=[{', '.join(crew.get('boards') or []) or '-'}]"
                       + (f" workers=[{', '.join(crew.get('workers') or [])}]"
                          if crew.get("workers") else "")
                       + f"\n{state}"
                       + "".join(f"\n  note: {w}" for w in crew_warnings(name, crew)))
        return "\n".join(out)
    if parts[0] in {"board", "who"}:
        if len(parts) < 2:
            return wrong("board", "which board? give a slug")
        return describe_board(parts[1], crews)
    if parts[0] in {"find", "search"}:
        return find_boards(" ".join(parts[1:]), crews)
    if parts[0] == "can":
        return _cmd_can(crews, parts)
    if parts[0] == "return":
        return _cmd_return(crews, parts)
    if parts[0] in {"help", "?"}:
        return CREW_HELP
    if parts[0] in {"rules", "rounds"} and len(parts) > 1 and parts[1] in {"help", "?"}:
        return RULES_HELP

    if parts[0] == "rounds":
        if len(parts) < 2:
            return wrong("rounds", "a rounds command needs a crew")
        name = parts[1]
        if name not in crews:
            return f"crew '{name}' does not exist\n  crews: /crew list  ·  create: /crew new {name}"
        errors = validate_rounds(name)
        checking = len(parts) > 2 and parts[2] == "check"
        if errors:
            head = (f"crew '{name}': rounds file INVALID — {len(errors)} problem(s):"
                    if checking else f"crew '{name}': the round table is invalid, so round= "
                                     f"cannot be checked. Run /crew rounds {name} check")
            return head + "\n" + "\n".join(f"  - {e}" for e in errors)
        if checking:
            table, _ = load_rounds(name)
            if not table:
                return (f"crew '{name}': no round table at {rounds_path(name)} — this crew "
                        f"behaves as if rounds did not exist. Not an error.")
            return (f"crew '{name}': rounds file ok — {len(table['rounds'])} stage(s), round= "
                    f"{'required' if table['require'] else 'optional'}")
        table, errors = load_rounds(name)
        if errors:
            return "REFUSED — " + errors[0]
        if not table:
            return (f"crew '{name}': no round table. This crew behaves as if rounds did not "
                    f"exist.\nWrite {rounds_path(name)} to declare stages.")
        head = (f"crew '{name}': {len(table['rounds'])} stage(s), round= "
                + ("required" if table["require"] else "optional"))
        lines = [head]
        for stage, entry in table["rounds"].items():
            green = entry.get("green")
            red = entry.get("red")
            fmt = lambda x: (x if isinstance(x, str) else
                             (f"{x.get('to')}" + (f" ({x['who']})" if x.get("who") else "")
                              if isinstance(x, dict) and x.get("to") else "nothing declared"))
            lines.append(f"  {stage:<16} {entry.get('artifact') or '—':<14} "
                         f"green → {fmt(green):<32} red → {fmt(red)}")
        return "\n".join(lines)

    if parts[0] == "rules":
        return _cmd_rules(crews, parts)
    if parts[0] == "workers":
        if len(parts) < 3:
            return wrong("workers", "which crew, and who executes?")
        return _cmd_workers(crews, parts[1], parts[2])
    if parts[0] == "archive":
        return _cmd_archive(crews, parts)
    if parts[0] in {"status", "where"}:
        if len(parts) < 2:
            return wrong("status", "which crew? /crew status <crew>")
        if parts[1] not in crews:
            return f"crew '{parts[1]}' does not exist\n  crews: /crew list"
        return crew_status(parts[1], crews[parts[1]])

    if parts[0] in {"card", "template"}:
        if len(parts) < 2:
            return wrong("card", "which crew? /crew card <crew> [--round <stage>] [--check]")
        name = parts[1]
        if name not in crews:
            return suggest_crew(name, crews)
        crew = crews[name]
        flags = {}
        for flag in ("--round", "--kind", "--base", "--assignee", "--board", "--created-by"):
            value, problem = flag_value(parts, flag)
            if problem:
                return wrong("card", problem + f" — e.g. {flag} <value>")
            flags[flag] = value
        board = flags["--board"] or str((crew.get("boards") or ["default"])[0])
        assignee = flags["--assignee"] or ""
        base = flags["--base"] or card_base(board)
        if "--check" in parts:
            return render_and_check(name, crew, stage=flags["--round"], kind=flags["--kind"],
                                    board=board, assignee=assignee, base=base,
                                    created_by=flags["--created-by"] or assignee)
        if not card_template_path(name).is_file():
            return card_template(name, crew, flags["--round"])
        return card_with_body(name, crew, stage=flags["--round"], kind=flags["--kind"],
                              board=board, assignee=assignee, base=base)

    if parts[0] in {"update", "upgrade"}:
        return update_status(apply=len(parts) > 1 and parts[1] in {"apply", "now", "do"})

    if parts[0] == "doctor":
        return doctor()

    if parts[0] == "source":
        return _cmd_source(parts)
    if parts[0] in {"check", "fetch"}:
        return check_source()
    if parts[0] == "export":
        return _cmd_export(crews, parts)
    if parts[0] == "import":
        return _cmd_import(crews, parts)

    verb, rest = parts[0], parts[1:]
    if verb not in VERB_USAGE:
        close = difflib.get_close_matches(verb, list(VERB_USAGE), n=1)
        hint = f" — did you mean '{close[0]}'?" if close else ""
        return f"unknown command '{verb}'{hint}\n\n" + USAGE
    if verb == "new":
        if not rest:
            return wrong("new", "which crew? /crew new needs a name")
        name = rest[0]
        if name in crews:
            return f"crew '{name}' already exists"
        crews[name] = {"profiles": [], "boards": []}
        save(crews)
        return f"crew '{name}' created\n{next_step(name, crews[name])}"
    if verb in {"profiles", "boards"}:
        if len(rest) < 2:
            return USAGE
        name, values = rest[0], rest[1]
        if name not in crews:
            return f"crew '{name}' does not exist (use /crew new {name})"
        items = [v.strip() for v in values.split(",") if v.strip()]
        if verb == "boards":
            return _cmd_boards(crews, name, items)
        crews[name]["profiles"] = items
        save(crews)
        missing = coverage(crews[name])
        ghosts = [p for p in items if not home_of(p).is_dir()]
        if ghosts:
            note = (f"\nWARNING: no such profile on this machine: {', '.join(ghosts)} — a card "
                    f"assigned to it never runs.\n  create it: hermes profile create <name>")
            return (f"crew '{name}': profiles = {items}   (the full list — it replaces the "
                f"previous membership){note}\n{next_step(name, crews[name])}")
        note = (f"\nWARNING: without kanban-plus (the rules do not apply there): "
                f"{', '.join(missing)}\n  install: ln -s <checkout> <profile>/plugins/kanban-plus "
                f"&& hermes -p <profile> plugins enable kanban-plus" if missing else "")
        return (f"crew '{name}': profiles = {items}   (the full list — it replaces the "
                f"previous membership){note}\n{next_step(name, crews[name])}")
    if verb in {"rm", "remove", "delete"}:
        if not rest:
            return wrong("rm", "which crew? /crew rm needs a name")
        if rest[0] not in crews:
            return wrong("rm", f"crew '{rest[0]}' does not exist") + "\n  crews: /crew list"
        crews.pop(rest[0])
        save(crews)
        home = crew_home(rest[0])
        left = (f"\nthe crew's home stays at {home} — remove it yourself when you are sure: "
                f"rm -rf {home}") if home.is_dir() else ""
        return f"crew '{rest[0]}' removed{left}"
    return USAGE


# ---------------------------------------------------------------- bundles: moving a crew


BUNDLE_FORMAT = "kanban-plus/crew"
BUNDLE_VERSION = 1
CREW_FIELDS = ("profiles", "boards", "can_call", "return", "workers")
DEFAULT_BRANCH = "main"
GIT_TIMEOUT = 120

# Fine-grained tokens start with github_pat_, not ghp_ — that prefix is the one a user is most
# likely to be handed today, and leaving it out makes any credential scan blind where it matters.
SECRET = re.compile(r"(github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{16,}"
                    r"|gh[pousr]_[A-Za-z0-9]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)")


def source_path() -> Path:
    """Where the cloud source is declared: ``<data home>/kanban/crews-source.json``.

    One file, one place, like the rules. It holds the repository and the branch — never a
    token: the plugin calls git, and git uses the credential helper this machine already has.
    """
    return _first(tool_home() / "source.json", data_home() / "kanban" / "crews-source.json")


def load_source() -> dict[str, str]:
    """The declared source, or ``{}``. A broken file means no source, never a crash."""
    try:
        data = json.loads(source_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_source(data: dict[str, str]) -> None:
    path = source_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def source_dir(source: dict[str, str]) -> Path:
    """The clone this machine keeps of the source. Derived, so it cannot point elsewhere."""
    declared = str(source.get("dir") or "").strip()
    if declared:
        return Path(declared).expanduser()
    return _first(tool_home() / "crews-repo", data_home() / "kanban" / "crews-repo")


def gh_token() -> str:
    """The token ``gh`` is signed in with, when the GitHub CLI is here and authenticated.

    Optional by design: a machine without gh falls through to whatever git already uses, and a
    machine with it gets the same token the person already gave the CLI — no second secret.
    """
    try:
        done = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    if getattr(done, "returncode", 1) != 0:
        return ""
    return (getattr(done, "stdout", "") or "").strip()


def token_for(source: dict[str, str]) -> str:
    """The token this source runs with: the named environment variable first, then the store.

    Whoever uses the plugin says which token it is. Naming an environment variable is the
    shape that keeps it out of files; storing one is allowed because some machines have no
    environment to put it in, and the file is 0600.
    """
    variable = str(source.get("token_env") or "").strip()
    if variable:
        value = os.environ.get(variable, "").strip()
        if value:
            return value
    stored = str(source.get("token") or "").strip()
    if stored:
        return stored
    return gh_token()


def authenticated(url: str, token: str) -> str:
    """The same URL carrying credentials, for one command only. Nothing is written to disk."""
    if not token or not url.startswith(("http://", "https://")):
        return url
    scheme, _, rest = url.partition("://")
    if "@" in rest.split("/", 1)[0]:
        return url
    return f"{scheme}://x-access-token:{token}@{rest}"


def redact(text: str, token: str) -> str:
    """Nothing this plugin prints may carry the token back out."""
    return text.replace(token, "***") if token else text


def git_error(action: str, output: str, token: str) -> str:
    """What failed, which permission that action needs, and what git said."""
    needs = ("read access (Contents: read) to clone or pull a crew"
             if action in {"clone", "pull"}
             else "write access (Contents: write) to push a crew")
    said = redact(output.strip(), token).splitlines()
    detail = f"\n  git said: {said[0]}" if said else ""
    hint = ("\n  what supplies the token: --token-env <NAME>, --token <VALUE>, a signed-in "
            "`gh auth login`, or this machine's git credential — an import needs read, "
            "an export needs write")
    return f"REFUSED — git {action} failed. It needs {needs}.{detail}{hint}"


def run_git(args: list[str], cwd: Path, timeout: int = GIT_TIMEOUT) -> tuple[int, str]:
    """Run git and hand back what it said. The plugin never holds a credential itself."""
    try:
        done = subprocess.run(["git", "-c", "credential.helper=", *args], cwd=str(cwd),
                              capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    text = (getattr(done, "stdout", "") or getattr(done, "stderr", "") or "").strip()
    return getattr(done, "returncode", 1), str(text)


def crew_record(crew: dict[str, Any]) -> dict[str, Any]:
    """The part of a crew that travels: membership and wiring, never its cards."""
    return {field: crew[field] for field in CREW_FIELDS if crew.get(field)}


def crew_scripts(name: str) -> list[str]:
    """Files the crew's rules call by bare name, so they travel with the rules."""
    path = crew_home(name) / "rules.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rules = document.get("rules") if isinstance(document, dict) else None
    found: set[str] = set()
    for rule in rules or []:
        external = rule.get("external") if isinstance(rule, dict) else None
        command = external.get("cmd") if isinstance(external, dict) else None
        if not isinstance(command, str):
            continue
        first = command.strip().split(" ")[0].lstrip("./")
        if first and "/" not in first and (crew_home(name) / first).is_file():
            found.add(first)
    return sorted(found)


def member_rules(name: str, member: str) -> dict[str, Any]:
    """The rules that name this member in their scope — a crewmate travels with its own rules."""
    path = crew_home(name) / "rules.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    rules = document.get("rules") if isinstance(document, dict) else None
    chosen = []
    for rule in rules or []:
        scope = rule.get("scope") if isinstance(rule, dict) else None
        if isinstance(scope, dict) and member in {str(value) for value in scope.values()}:
            chosen.append(rule)
    if not chosen:
        return {}
    return {**document, "rules": chosen}


def bundle_files(name: str, crews: dict[str, dict[str, Any]], member: str = "") -> dict[str, str]:
    """Every file of a bundle, by name, ready to be written anywhere."""
    crew = crews[name]
    files: dict[str, str] = {}
    meta: dict[str, Any] = {
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "kind": "crewmate" if member else "crew",
        "crew": name,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "plugin": PLUGIN_REV,
    }
    if member:
        people = crew.get("profiles") or []
        if member not in people:
            raise ValueError(f"'{member}' is not a member of '{name}'. "
                             f"Members: {', '.join(people) or '-'}")
        edges = {caller: targets for caller, targets in (crew.get("can_call") or {}).items()
                 if caller == member or member in (targets or [])}
        returned = crew.get("return") or {}
        files["member.json"] = json.dumps({
            "profile": member,
            "worker": member in (crew.get("workers") or []),
            "can_call": edges,
            "return": returned if str(returned.get("to") or "") == member else {},
        }, indent=2) + "\n"
        rules = member_rules(name, member)
        if rules:
            files["rules.json"] = json.dumps(rules, indent=2) + "\n"
        meta["member"] = member
    else:
        files["crew.json"] = json.dumps(crew_record(crew), indent=2) + "\n"
        for extra in ("rules.json", "rounds.json"):
            path = crew_home(name) / extra
            if path.is_file():
                files[extra] = path.read_text(encoding="utf-8")
    for script in crew_scripts(name):
        files[script] = (crew_home(name) / script).read_text(encoding="utf-8")
    files["bundle.json"] = json.dumps(meta, indent=2) + "\n"
    return files


def write_bundle(files: dict[str, str], directory: Path) -> None:
    """Write a bundle where it was asked to go, replacing what was there."""
    if directory.is_dir():
        for entry in directory.iterdir():
            if entry.is_file():
                entry.unlink()
    directory.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (directory / name).write_text(text, encoding="utf-8")


def read_bundle(directory: Path) -> tuple[dict[str, Any], dict[str, str]]:
    """A bundle from disk: its manifest and its files. Raises ValueError with the reason."""
    manifest = directory / "bundle.json"
    if not manifest.is_file():
        raise ValueError(f"{directory} is not a bundle: no bundle.json inside")
    try:
        meta = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{manifest}: not readable as JSON — {exc}") from exc
    if not isinstance(meta, dict):
        raise ValueError(f"{manifest}: the top level must be an object")
    if meta.get("format") != BUNDLE_FORMAT:
        raise ValueError(f"{manifest}: format is '{meta.get('format')}', not '{BUNDLE_FORMAT}'")
    if meta.get("version") != BUNDLE_VERSION:
        raise ValueError(f"{manifest}: version {meta.get('version')} — this plugin reads "
                         f"version {BUNDLE_VERSION}")
    if meta.get("kind") not in {"crew", "crewmate"}:
        raise ValueError(f"{manifest}: kind must be 'crew' or 'crewmate', not '{meta.get('kind')}'")
    files = {path.name: path.read_text(encoding="utf-8")
             for path in directory.iterdir() if path.is_file()}
    return meta, files


def _member_document(files: dict[str, str]) -> dict[str, Any]:
    if "member.json" not in files:
        raise ValueError("the bundle has no member.json")
    try:
        data = json.loads(files["member.json"])
    except ValueError as exc:
        raise ValueError(f"member.json: not readable as JSON — {exc}") from exc
    if not isinstance(data, dict) or not str(data.get("profile") or "").strip():
        raise ValueError("member.json: it needs a 'profile' name")
    return data


def import_crew(name: str, files: dict[str, str], crews: dict[str, dict[str, Any]],
                force: bool = False) -> str:
    """Take a crew bundle into this machine, validating before writing anything."""
    if "crew.json" not in files:
        return f"REFUSED — the bundle for '{name}' has no crew.json"
    try:
        record = json.loads(files["crew.json"])
    except ValueError as exc:
        return f"REFUSED — crew.json is not readable as JSON: {exc}"
    if not isinstance(record, dict):
        return "REFUSED — crew.json: the top level must be an object"
    people = record.get("profiles")
    boards = record.get("boards") or []
    if not isinstance(people, list) or not all(isinstance(p, str) for p in people):
        return "REFUSED — crew.json: 'profiles' must be a list of names"
    if not isinstance(boards, list) or not all(isinstance(b, str) for b in boards):
        return "REFUSED — crew.json: 'boards' must be a list of slugs"

    for board in boards:
        owner = crew_for_board(board, {k: v for k, v in crews.items() if k != name})
        if owner:
            return (f"REFUSED — board '{board}' already belongs to crew '{owner[0]}'.\n"
                    f"  a board has one crew: remove it from '{owner[0]}' first, or import into "
                    f"a crew that does not claim it")
    if name in crews and not force:
        return (f"REFUSED — crew '{name}' already exists on this machine.\n"
                f"  import replaces it: /crew import <path> --force\n"
                f"  or import beside it: /crew import <path> --into {name}-copy")

    rules = None
    if "rules.json" in files:
        try:
            rules = json.loads(files["rules.json"]).get("rules")
        except (ValueError, AttributeError) as exc:
            return f"REFUSED — rules.json is not usable: {exc}"
        if not isinstance(rules, list):
            return "REFUSED — rules.json: expected an object with a 'rules' list"

    rounds = None
    if "rounds.json" in files:
        try:
            rounds = json.loads(files["rounds.json"])
        except ValueError as exc:
            return f"REFUSED — rounds.json is not readable as JSON: {exc}"
        if not isinstance(rounds, dict) or not isinstance(rounds.get("rounds"), list):
            return "REFUSED — rounds.json: expected an object with a 'rounds' list"

    # Write, then validate against the written home: a rule's cwd is the crew's own directory,
    # and it cannot be judged before the files that directory will hold are there.
    home = crew_home(name)
    home.mkdir(parents=True, exist_ok=True)
    written = []
    for entry, text in files.items():
        if entry in {"crew.json", "member.json"}:
            continue          # crew.json is the store's copy; member.json belongs to a crewmate
        (home / entry).write_text(text, encoding="utf-8")
        written.append(home / entry)

    if rules is not None:
        problems = check_rules_file_content(name, {"profiles": people, **record}, rules)
        if problems:
            for path in written:
                path.unlink(missing_ok=True)
            head = f"REFUSED — the bundle's rules are invalid ({len(problems)} problem(s)):"
            return head + "\n" + "\n".join(f"  - {p}" for p in problems[:6])

    crews[name] = {**crew_record(record)}
    save(crews)

    ghosts = [p for p in people if not home_of(p).is_dir()]
    lines = [f"crew '{name}' imported · {len(people)} member(s), "
             f"{len(boards)} board(s), {len(rules or [])} rule(s)"]
    if ghosts:
        lines.append(f"WARNING: no such profile on this machine: {', '.join(ghosts)} — a card "
                     f"assigned to it never runs.")
        lines.append(f"  create it: hermes profile create {ghosts[0]}")
    lines.append(f"  its files are in {home}")
    return "\n".join(lines)


def import_member(name: str, files: dict[str, str], crews: dict[str, dict[str, Any]]) -> str:
    """Take one crewmate into a crew that already exists here."""
    if name not in crews:
        known = ", ".join(sorted(crews)) or "(none yet)"
        return (f"REFUSED — no crew called '{name}' on this machine.\n"
                f"  crews here: {known}\n"
                f"  import the whole crew first: /crew import <path> --into <crew>")
    member = _member_document(files)
    profile = str(member["profile"]).strip()
    crew = crews[name]
    people = crew.setdefault("profiles", [])
    added = profile not in people
    if added:
        people.append(profile)
    if member.get("worker") and profile not in (crew.setdefault("workers", []) or []):
        crew["workers"] = sorted(set(crew.get("workers") or []) | {profile})
    edges = crew.get("can_call") or {}
    for caller, targets in (member.get("can_call") or {}).items():
        merged = sorted(set(edges.get(caller) or []) | {str(t) for t in targets or []})
        edges[caller] = [target for target in merged if target in people]
    if edges:
        crew["can_call"] = {k: v for k, v in edges.items() if v}
    returned = member.get("return") or {}
    if isinstance(returned, dict) and returned.get("to") == profile:
        crew["return"] = returned

    incoming = []
    if "rules.json" in files:
        try:
            incoming = json.loads(files["rules.json"]).get("rules") or []
        except (ValueError, AttributeError) as exc:
            return f"REFUSED — rules.json is not usable: {exc}"
        problems = check_rules_file_content(name, crew, incoming)
        if problems:
            head = f"REFUSED — the bundle's rules do not fit this crew ({len(problems)} problem(s)):"
            return head + "\n" + "\n".join(f"  - {p}" for p in problems[:6])

    path = crew_home(name) / "rules.json"
    existing: list[dict[str, Any]] = []
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8")).get("rules") or []
        except (OSError, ValueError) as exc:
            return f"REFUSED — the crew's own rules are unreadable: {exc}"
    known = {str(rule.get("id")) for rule in existing if isinstance(rule, dict)}
    fresh = [rule for rule in incoming if str(rule.get("id")) not in known]
    if fresh:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"rules": existing + fresh}, indent=2) + "\n", encoding="utf-8")

    save(crews)
    lines = [f"crew '{name}': crewmate '{profile}' "
             + ("added" if added else "already a member, wiring updated")]
    if fresh:
        lines.append(f"  {len(fresh)} rule(s) imported: {', '.join(str(r.get('id')) for r in fresh)}")
    if not home_of(profile).is_dir():
        lines.append(f"WARNING: no such profile on this machine: {profile}")
        lines.append(f"  create it: hermes profile create {profile}")
    return "\n".join(lines)


def fetch_branch(directory: Path, url: str, branch: str, token: str) -> tuple[int, str]:
    """Fetch one branch with this source's credential, and move origin/<branch> with it.

    `git fetch origin` reads the remote's clean URL, and this plugin disables the credential
    helper — so a fetch by remote name carries no credential. The URL carries it, and the
    tracking ref is moved explicitly, because fetching a URL does not move it.
    """
    code, out = run_git(["fetch", authenticated(url, token), branch], directory)
    if code == 0:
        run_git(["update-ref", f"refs/remotes/origin/{branch}", "FETCH_HEAD"], directory)
    return code, out


def ensure_clone(source: dict[str, str]) -> tuple[Path, str]:
    """The local clone of the source, cloning it once when needed. (path, error)."""
    url = str(source.get("url") or "").strip()
    if not url:
        return Path("."), ("no source declared\n"
                           f"  declare one: /crew source <git-url>\n"
                           f"  or export to a directory: /crew export <crew> --to <dir>")
    directory = source_dir(source)
    branch = str(source.get("branch") or DEFAULT_BRANCH).strip() or DEFAULT_BRANCH
    if (directory / ".git").is_dir():
        return directory, ""
    directory.parent.mkdir(parents=True, exist_ok=True)
    token = token_for(source)
    code, out = run_git(["clone", "--branch", branch, authenticated(url, token), str(directory)],
                        directory.parent)
    if code != 0:
        return directory, git_error("clone", out, token)
    # git clone writes the URL it was given into .git/config, credentials and all. Put the
    # clean one back: the token rides the command, never the clone.
    if token and authenticated(url, token) != url:
        run_git(["remote", "set-url", "origin", url], directory)
    return directory, ""


def flag_value(parts: list[str], flag: str) -> tuple[str, str]:
    """(value, problem). A flag with nothing after it is said out loud, never guessed."""
    if flag not in parts:
        return "", ""
    index = parts.index(flag)
    if index + 1 >= len(parts) or parts[index + 1].startswith("--"):
        return "", f"{flag} needs a value right after it"
    return parts[index + 1], ""


def suggest_crew(name: str, crews: dict[str, dict[str, Any]]) -> str:
    """A crew that is not here: the closest name, the list, and how to create it."""
    near = difflib.get_close_matches(name, list(crews), n=1)
    hint = f" — did you mean '{near[0]}'?" if near else ""
    return (f"crew '{name}' does not exist{hint}\n"
            f"  crews: /crew list  ·  create: /crew new {name}")


def crew_differences(name: str, files: dict[str, str], crews: dict[str, dict[str, Any]]) -> list[str]:
    """What differs between a bundle and the crew this machine holds, named one by one."""
    problems: list[str] = []
    try:
        record = json.loads(files.get("crew.json") or "{}")
    except ValueError:
        return ["crew.json in the bundle is not readable"]
    current = crew_record(crews.get(name) or {})
    for field in CREW_FIELDS:
        if record.get(field) != current.get(field):
            problems.append(f"{field} differs")
    for entry, text in files.items():
        if entry in {"bundle.json", "crew.json", "member.json"}:
            continue
        path = crew_home(name) / entry
        if not path.is_file():
            problems.append(f"{entry} is missing here")
        elif path.read_text(encoding="utf-8") != text:
            problems.append(f"{entry} differs")
    return problems


def check_source() -> str:
    """Does the source hold a newer version of the crews this machine runs?

    Reads only: it pulls the clone (so the comparison is against what the source has now) and
    compares each bundle with the crew here — membership, wiring, rules, rounds, scripts. A crew
    with no bundle of the same name did not come from the source.
    """
    source = load_source()
    if not source.get("url"):
        return ("no source declared\n"
                "  set it: /crew source <git-url> [--branch main]\n"
                "  or export to a directory: /crew export <crew> --to <dir>")
    directory, error = ensure_clone(source)
    if error:
        return "REFUSED — " + error
    token = token_for(source)
    branch = str(source.get("branch") or DEFAULT_BRANCH)
    code, out = run_git(["pull", "--ff-only", authenticated(str(source.get("url")), token), branch],
                        directory)
    if code != 0 and "up to date" not in out.lower():
        return git_error("pull", out, token)

    crews = load()
    bundles = sorted(path for path in directory.iterdir()
                     if path.is_dir() and (path / "bundle.json").is_file())
    rows: list[tuple[str, str, str]] = []
    for path in bundles:
        try:
            meta, files = read_bundle(path)
        except ValueError as exc:
            rows.append((path.name, "broken bundle", str(exc)))
            continue
        name = str(meta.get("crew") or path.name)
        if meta.get("kind") == "crewmate":
            continue
        if name not in crews:
            rows.append((name, "not imported here", f"/crew import --pull {name}"))
            continue
        problems = crew_differences(name, files, crews)
        rows.append((name, "in sync" if not problems else f"differs: {', '.join(problems)}", ""))
    for name in sorted(set(crews) - {row[0] for row in rows}):
        rows.append((name, "not in the source", ""))

    if not rows:
        return f"nothing to compare: {directory} holds no bundle"
    width = max(len(name) for name, _, _ in rows)
    lines = [f"source: {source['url']} · origin/{branch}"]
    for name, state, hint in rows:
        lines.append(f"  {name:{width}s}  {state}" + (f"   → {hint}" if hint else ""))
    pending = [name for name, state, _ in rows if state != "in sync"]
    lines.append("")
    lines.append(f"{len(rows)} crew(s) · " + ("everything in sync with the source"
                 if not pending else f"{len(pending)} need attention: {', '.join(pending)}"))
    return "\n".join(lines)


def _cmd_source(parts: list[str]) -> str:
    """`/crew source [<git-url> [--branch <name>] | off]` — where crews are exported to."""
    if len(parts) == 1:
        source = load_source()
        if not source.get("url"):
            return ("no source declared. Export and import work with directories until you set "
                    "one.\n"
                    f"  set it:  /crew source https://github.com/<owner>/<repo> [--branch main]\n"
                    f"  <owner> is whoever owns the repository: your user or an organization —\n"
                    f"  any https, ssh:// or git@ URL works\n"
                    f"  file:    {source_path()}\n"
                    f"  auth:    none declared — git uses this machine's credential, or name a "
                    f"token with --token-env <NAME>")
        directory = source_dir(source)
        cloned = (directory / ".git").is_dir()
        variable = str(source.get("token_env") or "").strip()
        if variable:
            auth = (f"token from ${variable} "
                    + ("(set)" if os.environ.get(variable) else "(NOT set on this machine)"))
        elif source.get("token"):
            auth = f"token stored in {source_path()} (0600)"
        elif gh_token():
            auth = "gh — the token `gh auth` is signed in with (read or write, as it has)"
        else:
            auth = ("nothing declared and gh is not signed in — git uses this machine's "
                    "credential")
        return (f"source: {source['url']} · branch {source.get('branch') or DEFAULT_BRANCH}\n"
                f"  auth:  {auth}\n"
                f"  clone: {directory} ({'cloned' if cloned else 'cloned on first use'})\n"
                f"  export: /crew export <crew> --push  (needs write) · "
                f"import: /crew import --pull <crew>  (needs read)")
    value = parts[1]
    if value in {"off", "none", "-"}:
        save_source({})
        return ("source cleared. Export and import work with directories only.\n"
                "  export: /crew export <crew> --to <dir>")
    if not (value.startswith(("http://", "https://", "ssh://", "git@")) or value.endswith(".git")):
        return wrong("source", f"'{value}' does not look like a git URL (https://…, ssh://…, git@…)")
    branch, problem = flag_value(parts, "--branch")
    if problem:
        return wrong("source", problem + " — e.g. --branch main")
    branch = branch or DEFAULT_BRANCH
    data: dict[str, str] = {"url": value, "branch": branch}
    for flag, field in (("--token-env", "token_env"), ("--token", "token")):
        value_or_empty, problem = flag_value(parts, flag)
        if problem:
            return wrong("source", problem + f" — e.g. {flag} <{'NAME' if field == 'token_env' else 'TOKEN'}>")
        if value_or_empty:
            data[field] = value_or_empty
    save_source(data)
    clone = source_dir(data)
    lines = [f"source: {value} · branch {branch}", f"  it is cloned on first use into {clone}"]
    if data.get("token_env"):
        set_now = "set" if os.environ.get(data["token_env"]) else "NOT set on this machine"
        lines.append(f"  auth: token from ${data['token_env']} ({set_now})")
    elif data.get("token"):
        lines.append(f"  auth: token stored in {source_path()} (0600) — prefer --token-env, "
                     f"which keeps it out of files")
    else:
        lines.append("  auth: none declared — git will use this machine's credential")
    lines.append("  export needs write · import needs read")
    return "\n".join(lines)


def _cmd_export(crews: dict[str, dict[str, Any]], parts: list[str]) -> str:
    """`/crew export <crew> [<member>] [--to <dir> | --push]` — write a bundle."""
    if len(parts) < 2:
        return wrong("export", "which crew? /crew export <crew> [<member>] [--to <dir> | --push]")
    name = parts[1]
    if name not in crews:
        return suggest_crew(name, crews)
    member = ""
    if len(parts) > 2 and not parts[2].startswith("--"):
        member = parts[2]
    push = "--push" in parts
    force = "--force" in parts
    dry = "--dry-run" in parts
    target, problem = flag_value(parts, "--to")
    if problem:
        return wrong("export", problem + " — e.g. --to ~/bundles")

    try:
        files = bundle_files(name, crews, member)
    except ValueError as exc:
        return f"REFUSED — {exc}"
    # A crew's rules can carry a command line, and a command line can carry a token. The bundle
    # is configuration that will be pushed to a repository — scan it the way memories are scanned.
    for entry, text in files.items():
        if SECRET.search(text):
            return (f"REFUSED — the bundle would publish a credential in {entry}\n"
                    f"  remove it from the crew's file first\n"
                    f"  look in {crew_home(name)}")
    slug = f"{name}-{member}" if member else name

    existing = None
    if push:
        source = load_source()
        directory, error = ensure_clone(source)
        if error:
            return "REFUSED — " + error
        existing = directory / slug
    elif target:
        existing = Path(target).expanduser() / slug
    if (existing is not None and existing.is_dir() and any(existing.iterdir())
            and not force and not dry):
        count = sum(1 for item in existing.rglob("*") if item.is_file())
        return (f"REFUSED — a bundle for '{slug}' is already at {existing} ({count} file(s)).\n"
                f"  exporting over it replaces it: /crew export {name}"
                + (f" {member}" if member else "") + (" --push" if push else f" --to {target}")
                + " --force\n"
                + ("  or move the old one out of the source first — git keeps its history"
                   if push else "  or write somewhere else: --to <another dir>"))

    if dry:
        label = f"{slug} ({existing})" if existing else slug
        present = (sorted(str(item.relative_to(existing)) for item in existing.rglob("*")
                          if item.is_file()) if existing and existing.is_dir() else [])
        added = [name for name in files if name not in present]
        def same(name: str) -> bool:
            """Compare without the fields an export renews on purpose.

            bundle.json carries exported_at, so a byte comparison would report a change on every
            rehearsal — and a rehearsal that always finds something is not a rehearsal.
            """
            there = (existing / name).read_bytes()
            if name != "bundle.json":
                return there == files[name].encode()
            try:
                before, after = json.loads(there), json.loads(files[name])
            except ValueError:
                return there == files[name].encode()
            for field in ("exported_at", "plugin"):     # provenance, renewed by every export
                before.pop(field, None)
                after.pop(field, None)
            return before == after

        changed = [name for name in files if name in present and not same(name)]
        removed = [name for name in present if name not in files]
        lines = [f"{label}: {len(files)} file(s) · would write {len(added)}, change "
                 f"{len(changed)}, remove {len(removed)}"]
        lines += [f"  add    {name}" for name in added]
        lines += [f"  change {name}" for name in changed]
        lines += [f"  remove {name}" for name in removed]
        if not (added or changed or removed):
            lines.append("  nothing would change")
        return "\n".join(lines)

    if push:
        write_bundle(files, directory / slug)
        code, out = run_git(["add", "-A"], directory)
        if code != 0:
            return f"REFUSED — git add failed: {out}"
        code, out = run_git(["commit", "-m", f"crew bundle: {slug}"], directory)
        if code != 0 and "nothing to commit" not in out.lower():
            return (f"REFUSED — git commit failed: {out}\n"
                    f"  git needs an identity here:\n"
                    f"  git -C {directory} config user.name \"...\" && "
                    f"git -C {directory} config user.email \"...\"")
        token = token_for(source)
        branch = str(source.get("branch") or DEFAULT_BRANCH)
        code, out = run_git(["push", authenticated(str(source.get("url")), token), f"HEAD:{branch}"],
                            directory)
        if code != 0:
            return git_error("push", out, token)
        # The push went by URL, so the clone's own tracking ref did not move with it: fetch, or
        # the next `git status` claims the work is still local.
        fetch_branch(directory, str(source.get("url")), branch, token)
        return (f"crew '{slug}' exported to {directory / slug} and pushed\n"
                f"  branch {source.get('branch') or DEFAULT_BRANCH} · {len(files)} file(s)")

    if not target:
        return wrong("export", "where? give --to <dir>, or declare a source with "
                               "/crew source <url> and use --push")
    destination = Path(target).expanduser() / slug
    write_bundle(files, destination)
    return (f"crew '{slug}' exported to {destination} · {len(files)} file(s)\n"
            f"  import it anywhere with: /crew import {destination}")


def import_all_from_source(crews: dict[str, dict[str, Any]]) -> str:
    """Pull the source once, then import every crew bundle it holds."""
    source = load_source()
    directory, error = ensure_clone(source)
    if error:
        return "REFUSED — " + error
    token = token_for(source)
    branch = str(source.get("branch") or DEFAULT_BRANCH)
    code, out = run_git(["pull", "--ff-only", authenticated(str(source.get("url")), token), branch],
                        directory)
    if code != 0 and "up to date" not in out.lower():
        return git_error("pull", out, token)
    bundles = sorted(path for path in directory.iterdir()
                     if path.is_dir() and (path / "bundle.json").is_file())
    if not bundles:
        return f"the source holds no bundle: {directory}"
    lines, failed = [], 0
    for path in bundles:
        said = _import_from(path, crews, "", True)   # --force: the source is the truth
        lines.append(said.splitlines()[0])
        if said.startswith("REFUSED"):
            failed += 1
    head = f"{len(bundles)} bundle(s) from the source"
    if failed:
        head += f" · {failed} refused"
    return "\n".join([head, *[f"  {line}" for line in lines]])


def _import_from(directory: Path, crews: dict[str, dict[str, Any]], into: str,
                 force: bool) -> str:
    try:
        meta, files = read_bundle(directory)
    except ValueError as exc:
        return (f"REFUSED — {exc}\n"
                f"  a bundle is a directory holding bundle.json (make one with "
                f"/crew export <crew> --to <dir>)")
    name = into or str(meta.get("crew") or "")
    if not name:
        return "REFUSED — the bundle does not name a crew; say where it goes: --into <crew>"
    if meta.get("kind") == "crewmate":
        return import_member(name, files, crews)
    return import_crew(name, files, crews, force)


def _cmd_import(crews: dict[str, dict[str, Any]], parts: list[str]) -> str:
    """`/crew import <dir> [--into <crew>] [--force]` or `/crew import --pull <crew>`."""
    if len(parts) < 2:
        return wrong("import", "from where? /crew import <dir> [--into <crew>] [--force]  ·  "
                               "/crew import --pull <crew>")
    force = "--force" in parts
    into, problem = flag_value(parts, "--into")
    if problem:
        return wrong("import", problem + " — e.g. --into payments")

    if parts[1] in {"--pull", "pull"}:
        if len(parts) < 3 or parts[2].startswith("--"):
            return import_all_from_source(crews)
        wanted = parts[2]
        source = load_source()
        directory, error = ensure_clone(source)
        if error:
            return "REFUSED — " + error
        token = token_for(source)
        branch = str(source.get("branch") or DEFAULT_BRANCH)
        code, out = run_git(["pull", "--ff-only", authenticated(str(source.get("url")), token),
                             branch], directory)
        if code != 0:
            return git_error("pull", out, token)
        target = directory / wanted
        if not target.is_dir():
            here = sorted(p.name for p in directory.iterdir()
                          if (p / "bundle.json").is_file()) or ["(none)"]
            return (f"'{wanted}' is not in the source\n"
                    f"  bundles there: {', '.join(here)}")
        return _import_from(target, crews, into, force)

    return _import_from(Path(parts[1]).expanduser(), crews, into, force)


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", guard_tool_call)
    ctx.register_hook("kanban_task_claimed", block_violating_claim)
    ctx.register_hook("kanban_task_completed", hand_answer_back)
    ctx.register_hook("on_kanban_task_updated", on_task_updated)
    ctx.register_hook("on_kanban_worker_exited", on_worker_exited)
    ctx.register_command("crew", handler=handle_command,
                         description="Kanban crews: profiles, boards, who may call whom, returns.")
