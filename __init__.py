"""kanban-plus — crews for the native kanban.

A **crew** is a name, the profiles that belong to it, and the boards it owns. Boards already
carry their own DB, workspaces directory and dispatcher loop, so "a crew has its own list of
boards" needs no new storage: the crew only says WHICH boards are his and WHO may work them.

Two enforcement points, both mechanical, no audit pass and no visual change:

1. ``pre_tool_call`` — the agent assigning a card on a crew board to a profile outside the
   crew makes the tool call FAIL. Hermes documents ``pre_tool_call`` as fail-closed: raising
   blocks the call, so this is a refusal, not a warning.
2. ``kanban_task_claimed`` — fires in the dispatcher, immediately before the worker spawns,
   and carries ``task_id`` + ``profile_name``. It covers the paths no tool hook sees (the
   CLI and a click in the dashboard): the card is BLOCKED with the reason before any work.

Crews live in their own JSON file. Nothing here writes to ``kanban.db``: the board schema is
core-owned and a plugin that pokes it is one upgrade away from silently disagreeing.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

STORE_ENV = "HERMES_CREW_FILE"
DEFAULT_BOARD = "default"

# Tools that carry an assignee and a board: the only ones the agent uses to route work.
ASSIGN_TOOLS = ("kanban_create",)


# ---------------------------------------------------------------- the crew store


def store_path() -> Path:
    """Where the crews live: ``HERMES_CREW_FILE``, else beside the kanban DB.

    HOME is not trustworthy here — a shell, a chat session and a dispatcher-spawned worker
    each resolve it differently, and a crew file the guard cannot find is a guard that
    silently lets everything through (measured: the first end-to-end test passed a bad
    assignee because the store landed in a different home). So the default is the kanban
    root, which is where every other board file already is.
    """
    explicit = os.environ.get(STORE_ENV)
    if explicit:
        return Path(explicit).expanduser()
    db = os.environ.get("HERMES_KANBAN_DB")
    root = Path(db).expanduser().parent if db else Path("/opt/data")
    return root / "crews.json"


def load() -> dict[str, dict[str, Any]]:
    """The crews, or ``{}``. A broken or missing file is no crews, never a crash."""
    try:
        data = json.loads(store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    crews = data.get("crews") if isinstance(data, dict) else None
    return crews if isinstance(crews, dict) else {}


def save(crews: dict[str, dict[str, Any]]) -> None:
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps({"crews": crews}, indent=2, ensure_ascii=False) + "\n",
                   encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def crew_for_board(board: Optional[str], crews: dict[str, dict[str, Any]]) -> tuple[str, dict] | None:
    """The (name, crew) that owns ``board``, or None. First match wins; a board has one crew."""
    if not board:
        return None
    for name, crew in crews.items():
        if board in (crew.get("boards") or []):
            return name, crew
    return None


# ---------------------------------------------------------------- enforcement


def _refusal(tool: str, assignee: str, crew_name: str, board: str, crew: dict) -> str:
    allowed = ", ".join(crew.get("profiles") or []) or "(nenhum profile)"
    return (
        f"crew '{crew_name}' owns board '{board}': profile '{assignee}' is not in it.\n"
        f"Allowed profiles: {allowed}\n"
        f"Fix: assign one of those, or add '{assignee}' to the crew, or create the card on a "
        f"board that belongs to another crew. This call was refused by the hermes-crew plugin "
        f"({tool})."
    )


def board_required(refusal: str) -> PermissionError:
    return PermissionError(refusal)


def _board_required_message(crews: dict[str, dict[str, Any]]) -> str:
    if not crews:
        return (
            "board is required: pass `board` explicitly (e.g. board='default'). There is no "
            "silent 'current board' any more — that is how a card ends up on the wrong queue.\n"
            "No crews are defined yet, so any existing board is accepted."
        )
    lines = [f"  {name}: {', '.join(crew.get('boards') or []) or '(no boards)'}"
             for name, crew in sorted(crews.items())]
    return ("board is required: pass `board` explicitly. A crew is derived from the board, "
            "never passed alongside it — two fields that can disagree is a bug, not a control.\n"
            "Boards by crew:\n" + "\n".join(lines))


# ---------------------------------------------------------------- boards (read-only)


BOARDS_ENV = "HERMES_BOARDS_ROOT"


def boards_root() -> Path:
    """Where the board directories live. Read-only: nothing here writes core state."""
    explicit = os.environ.get(BOARDS_ENV)
    if explicit:
        return Path(explicit).expanduser()
    return Path("/opt/data/kanban/boards")


def board_meta(slug: str) -> dict[str, Any]:
    """``board.json`` for one board, or ``{}``. Core owns the file; we only read it."""
    try:
        data = json.loads((boards_root() / slug / "board.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def all_boards() -> dict[str, dict[str, Any]]:
    """Every board on disk, keyed by slug (the only identity that cannot be ambiguous)."""
    root = boards_root()
    try:
        slugs = [p.name for p in root.iterdir() if (p / "board.json").exists()]
    except OSError:
        return {}
    return {slug: board_meta(slug) for slug in slugs}


def workdir_clash(slug: str, boards: dict[str, dict[str, Any]]) -> str | None:
    """The other board that shares this board's workdir, or None.

    Two boards in one directory means two dispatchers spawning workers into the same
    checkout: the same work, written twice. Crew membership is irrelevant to that risk.
    """
    mine = (board_meta(slug) or {}).get("default_workdir")
    if not mine:
        return None
    for other, meta in boards.items():
        if other != slug and (meta or {}).get("default_workdir") == mine:
            return other
    return None


def _name_clash(crew: dict[str, Any], boards: dict[str, dict[str, Any]]) -> list[str]:
    """Boards inside ONE crew whose display names collide — the ambiguity a reader hits."""
    seen: dict[str, str] = {}
    clashes: list[str] = []
    for slug in crew.get("boards") or []:
        name = (boards.get(slug) or {}).get("name") or slug
        key = name.strip().lower()
        if key in seen:
            clashes.append(f"{seen[key]} e {slug} têm o mesmo nome ('{name}')")
        else:
            seen[key] = slug
    return clashes


def describe_board(slug: str, crews: dict[str, dict[str, Any]]) -> str:
    """Everything needed to answer 'who works on this board?', with the slug always shown."""
    meta = board_meta(slug)
    if not meta:
        return f"board '{slug}' não encontrado em {boards_root()}"
    match = crew_for_board(slug, crews)
    if match:
        crew_name, crew = match
        crew_line = (f"crew: {crew_name} | crewmates: "
                     f"{', '.join(crew.get('profiles') or []) or '(nenhum)'}")
    else:
        crew_line = "crew: nenhuma (board livre)"
    workdir = meta.get("default_workdir") or "(herdado do perfil)"
    lines = [
        f"slug:    {slug}",
        f"nome:    {meta.get('name') or slug}",
        crew_line,
        f"workdir: {workdir}",
    ]
    clash = workdir_clash(slug, all_boards())
    if clash:
        lines.append(f"AVISO:   mesmo workdir do board '{clash}' — dois dispatchers no mesmo checkout")
    return "\n".join(lines)


def find_boards(text: str, crews: dict[str, dict[str, Any]]) -> str:
    """Search by slug or display name; every hit is reported BY SLUG, never by name."""
    needle = text.strip().lower()
    if not needle:
        return "uso: /crew find <texto>"
    hits = []
    for slug, meta in sorted(all_boards().items()):
        name = (meta.get("name") or "").lower()
        if needle in slug.lower() or needle in name:
            match = crew_for_board(slug, crews)
            owner = match[0] if match else "-"
            hits.append(f"{slug}  | {meta.get('name') or slug}  | crew: {owner}")
    if not hits:
        return f"nada casando com '{text}'"
    if len(hits) > 1:
        return ("mais de um board casou — use o SLUG:\n" + "\n".join(hits))
    return "\n".join(hits)


def guard_tool_call(tool_name: str = "", args: Optional[dict] = None, **_: Any) -> None:
    """Refuse an assignment that does not name a board, or names one whose crew the
    assignee is not in.

    Raises ``PermissionError``: Hermes' ``pre_tool_call`` hooks are fail-closed, so raising IS
    the block. Never returns a value — the contract is "raise or let it through".
    """
    if tool_name not in ASSIGN_TOOLS or not isinstance(args, dict):
        return
    crews = load()

    board = args.get("board")
    if not isinstance(board, str) or not board.strip():
        # A real card context (a worker acting on its own card) may inherit the board; a
        # global default may not. Nothing else counts as naming the board.
        board = os.environ.get("HERMES_KANBAN_BOARD")
    if not isinstance(board, str) or not board.strip():
        raise board_required(_board_required_message(crews))
    board = board.strip()

    # One directory, one board: two boards sharing a workdir means two dispatchers spawning
    # workers into the same checkout. That risk does not care about crews, so the rule is
    # checked for every board, crewed or not.
    clash = workdir_clash(board, all_boards())
    if clash:
        raise PermissionError(
            f"board '{board}' shares its workdir with board '{clash}'. Two boards on one "
            f"directory spawn two workers into the same checkout. Give one of them its own "
            f"directory (hermes kanban boards set-default-workdir) before assigning work."
        )

    assignee = args.get("assignee")
    if not isinstance(assignee, str) or not assignee.strip():
        return
    match = crew_for_board(board, crews)
    if match is None:
        return  # a board nobody claimed is free, exactly as today
    crew_name, crew = match
    if assignee.strip() in (crew.get("profiles") or []):
        return
    raise PermissionError(_refusal(tool_name, assignee.strip(), crew_name, board, crew))


def block_violating_claim(task_id: str = "", profile_name: str = "", board: str = "", **_: Any) -> None:
    """Block a card that reached the dispatcher with a profile outside its crew.

    Covers the CLI and the dashboard, where ``pre_tool_call`` never fires. Runs in the
    dispatcher right before the spawn, so the block lands on a card that has not worked yet.
    """
    if not task_id:
        return
    board = board or os.environ.get("HERMES_KANBAN_BOARD") or DEFAULT_BOARD
    crews = load()
    match = crew_for_board(board, crews)
    if match is None:
        return
    crew_name, crew = match
    if profile_name and profile_name in (crew.get("profiles") or []):
        return
    reason = _refusal("kanban_task_claimed", profile_name or "(unknown)", crew_name, board, crew)
    # Absolute path first: a dispatcher or worker may run with a PATH that does not include
    # /opt/hermes/bin, and a block that silently fails is worse than no rule at all.
    hermes = os.environ.get("HERMES_BIN") or shutil.which("hermes") or "/opt/hermes/bin/hermes"
    try:
        result = subprocess.run([hermes, "kanban", "--board", board, "block", task_id, "--kind",
                                 "needs_input", reason], check=False, timeout=30,
                                capture_output=True, text=True)
        if result.returncode != 0:
            logger.error("kanban-plus: block of %s on board %s FAILED (rc=%s): %s",
                         task_id, board, result.returncode, (result.stderr or "").strip()[:300])
    except (OSError, subprocess.SubprocessError):
        logger.exception("kanban-plus: could not block %s on board %s", task_id, board)


# ---------------------------------------------------------------- /crew


def _usage() -> str:
    return (
        "crew — tripulações do kanban\n"
        "  /crew list\n"
        "  /crew board <slug>          quem trabalha neste board\n"
        "  /crew find <texto>          procura board por nome/slug (responde em slug)\n"
        "  /crew new <name>\n"
        "  /crew profiles <name> <p1,p2,...>\n"
        "  /crew boards <name> <b1,b2,...>\n"
        "  /crew rm <name>\n"
    )


def handle_command(command: str = "", args: Optional[dict] = None, **_: Any) -> str:
    """The ``/crew`` slash command. Mutations go straight to the store; the plugin re-reads it."""
    text = (command or "").strip()
    if args and isinstance(args, dict):
        text = text or str(args.get("args") or "")
    parts = text.split()
    if not parts:
        return _usage()
    crews = load()
    if parts[0] in {"board", "who"}:
        if len(parts) < 2:
            return "uso: /crew board <slug>"
        return describe_board(parts[1], crews)
    if parts[0] in {"find", "search"}:
        return find_boards(" ".join(parts[1:]), crews)
    if parts[0] in {"list", "ls"}:
        if not crews:
            return "nenhuma crew. Use: /crew new <nome>"
        lines = []
        for name, crew in sorted(crews.items()):
            lines.append(
                f"{name}: profiles=[{', '.join(crew.get('profiles') or []) or '-'}] "
                f"boards=[{', '.join(crew.get('boards') or []) or '-'}]"
            )
        return "\n".join(lines)
    verb, rest = parts[0], parts[1:]
    if verb == "new":
        if not rest:
            return _usage()
        name = rest[0]
        if name in crews:
            return f"crew '{name}' já existe"
        crews[name] = {"profiles": [], "boards": []}
        save(crews)
        return f"crew '{name}' criada"
    if verb in {"profiles", "boards"}:
        if len(rest) < 2:
            return _usage()
        name, values = rest[0], rest[1]
        if name not in crews:
            return f"crew '{name}' não existe (use /crew new {name})"
        items = [v.strip() for v in values.split(",") if v.strip()]
        if verb == "profiles":
            clashes = [b for b in crews[name].get("boards") or [] if b in items]
            crews[name]["profiles"] = items
        else:
            owned = {b: n for n, c in crews.items() if n != name for b in (c.get("boards") or [])}
            clashes = [b for b in items if b in owned]
            # One directory, one board — refused here, not just warned: a second board on a
            # checkout is the failure that costs work, and it is cheap to prevent at this seam.
            dir_clashes = [f"{b} e {workdir_clash(b, all_boards())}" for b in items
                           if workdir_clash(b, all_boards())]
            if dir_clashes:
                return ("RECUSADO — workdir compartilhado: " + "; ".join(dir_clashes) +
                        "\nSepare os diretórios (hermes kanban boards set-default-workdir) antes.")
            crews[name]["boards"] = items
            by_name = {b: (all_boards().get(b) or {}).get("name") or b for b in items}
            name_clashes = _name_clash({"boards": items}, {b: {"name": n} for b, n in by_name.items()})
            if name_clashes:
                return (f"RECUSADO — nomes iguais dentro de '{name}': " + "; ".join(name_clashes) +
                        "\nRenomeie um dos boards (hermes kanban boards rename) — slug é o que roteia, "
                        "mas nome repetido faz humano e agente escolherem errado.")
        if clashes:
            return (f"atenção: {', '.join(clashes)} já pertencem a outra crew — "
                    f"gravado mesmo assim em '{name}', mas o primeiro match vence na checagem")
        save(crews)
        return f"crew '{name}': {verb} = {items}"
    if verb in {"rm", "remove", "delete"}:
        if not rest or rest[0] not in crews:
            return _usage()
        crews.pop(rest[0])
        save(crews)
        return f"crew '{rest[0]}' removida"
    return _usage()


# ---------------------------------------------------------------- registration


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", guard_tool_call)
    ctx.register_hook("kanban_task_claimed", block_violating_claim)
    ctx.register_command("crew", handler=handle_command,
                         description="Crews do kanban: profiles + boards por tripulação.")
