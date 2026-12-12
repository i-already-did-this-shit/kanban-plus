"""Crew enforcement, tested without Hermes: the store, the guard and the slash command.

Run: python3 -m unittest discover -s tests -v
"""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("hermes_crew", ROOT / "__init__.py")
crew = importlib.util.module_from_spec(spec)
sys.modules["hermes_crew"] = crew
spec.loader.exec_module(crew)


class CrewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["HERMES_CREW_FILE"] = str(Path(self.tmp.name) / "crews.json")
        # The boards, the crew homes and the hook/update caches all derive from the data home.
        # Isolating only the store made the suite read the host's boards — it passed here and
        # failed on a machine with none.
        os.environ["HERMES_REAL_HOME"] = self.tmp.name

    def tearDown(self):
        os.environ.pop("HERMES_CREW_FILE", None)
        self.tmp.cleanup()

    def _crew(self, name="payments", profiles=("worker", "reviewer"), boards=("default",)):
        crew.save({name: {"profiles": list(profiles), "boards": list(boards)}})
        return name

    # --- the store

    def test_missing_file_is_no_crews_not_a_crash(self):
        self.assertEqual(crew.load(), {})

    def test_roundtrip(self):
        self._crew()
        self.assertIn("payments", crew.load())

    def test_store_is_0600(self):
        self._crew()
        self.assertEqual(crew.store_path().stat().st_mode & 0o777, 0o600)

    def test_broken_file_is_no_crews(self):
        Path(os.environ["HERMES_CREW_FILE"]).write_text("{not json", encoding="utf-8")
        self.assertEqual(crew.load(), {})

    # --- the guard: raise = block (pre_tool_call is fail-closed)

    def test_inside_the_crew_passes(self):
        self._crew()
        crew.guard_tool_call("kanban_create", {"assignee": "worker", "board": "default"})

    def test_outside_the_crew_is_refused(self):
        self._crew()
        with self.assertRaises(PermissionError) as ctx:
            crew.guard_tool_call("kanban_create", {"assignee": "outsider", "board": "default"})
        self.assertIn("is not a member of it", str(ctx.exception))
        self.assertIn("reviewer", str(ctx.exception))  # names who IS allowed

    # --- who executes: a member that only addresses work is not a worker

    def test_member_that_does_not_execute_is_refused(self):
        crew.save({"pay": {"profiles": ["lead", "exec"], "boards": ["default"],
                           "workers": ["exec"]}})
        with self.assertRaises(PermissionError) as ctx:
            crew.guard_tool_call("kanban_create", {"board": "default", "assignee": "lead"})
        msg = str(ctx.exception)
        self.assertIn("is a member but does not execute", msg)
        self.assertIn("Who executes in 'pay': exec", msg)

    def test_worker_passes_even_when_the_crew_lists_workers(self):
        crew.save({"pay": {"profiles": ["lead", "exec"], "boards": ["default"],
                           "workers": ["exec"]}})
        crew.guard_tool_call("kanban_create", {"board": "default", "assignee": "exec"})

    def test_absent_workers_means_every_member_executes(self):
        """Back-compat: a crew that never names workers behaves exactly as before."""
        self._crew()
        crew.guard_tool_call("kanban_create", {"board": "default", "assignee": "reviewer"})

    def test_claim_blocks_a_card_addressed_to_a_non_worker(self):
        crew.save({"pay": {"profiles": ["lead", "exec"], "boards": ["default"],
                           "workers": ["exec"]}})
        calls = []

        class _Done:
            returncode = 0
            stderr = ""

        real = crew.subprocess.run
        crew.subprocess.run = lambda cmd, **kw: (calls.append(cmd), _Done())[1]
        try:
            crew.block_violating_claim(task_id="t_1", assignee="lead", board="default")
        finally:
            crew.subprocess.run = real
        self.assertTrue(any("block" in c for c in calls), calls)
        self.assertIn("does not execute", " ".join(" ".join(c) for c in calls))

    def test_claim_lets_a_worker_through(self):
        crew.save({"pay": {"profiles": ["lead", "exec"], "boards": ["default"],
                           "workers": ["exec"]}})
        calls = []
        real = crew.subprocess.run
        crew.subprocess.run = lambda cmd, **kw: calls.append(cmd)
        try:
            crew.block_violating_claim(task_id="t_1", assignee="exec", board="default")
        finally:
            crew.subprocess.run = real
        self.assertEqual(calls, [])

    def test_command_sets_lists_and_clears_workers(self):
        self._crew()
        self.assertIn("workers = ['worker']", crew.handle_command("workers payments worker"))
        self.assertIn("workers=[worker]", crew.handle_command("list"))
        self.assertIn("every member executes", crew.handle_command("workers payments -"))
        self.assertNotIn("workers", crew.load()["payments"])

    def test_command_refuses_a_worker_who_is_not_a_member(self):
        self._crew()
        out = crew.handle_command("workers payments ghost")
        self.assertIn("not members of 'payments': ghost", out)
        self.assertNotIn("workers", crew.load()["payments"])

    def test_board_without_a_crew_may_not_take_work(self):
        self._crew(boards=("default",))
        with self.assertRaises(PermissionError) as ctx:
            crew.guard_tool_call("kanban_create", {"assignee": "worker", "board": "matt"})
        self.assertIn("belongs to no crew", str(ctx.exception))
        self.assertIn("/crew boards", str(ctx.exception))  # names the fix

    def test_unassigned_card_passes(self):
        self._crew()
        crew.guard_tool_call("kanban_create", {"board": "default"})

    def test_other_tools_are_untouched(self):
        self._crew()
        crew.guard_tool_call("kanban_list", {"assignee": "outsider"})

    def test_missing_board_is_refused(self):
        """No board and no card context: the call dies instead of landing on a default."""
        self._crew()
        with self.assertRaises(PermissionError) as ctx:
            crew.guard_tool_call("kanban_create", {"assignee": "worker"})
        self.assertIn("board is required", str(ctx.exception))

    def test_missing_board_lists_boards_by_crew(self):
        self._crew(boards=("default",))
        with self.assertRaises(PermissionError) as ctx:
            crew.guard_tool_call("kanban_create", {"assignee": "worker"})
        self.assertIn("payments: default", str(ctx.exception))

    def test_env_board_is_a_real_context_not_a_default(self):
        self._crew()
        os.environ["HERMES_KANBAN_BOARD"] = "default"
        try:
            # A chat session's "current board" alone must NOT satisfy the requirement.
            with self.assertRaises(PermissionError) as ctx:
                crew.guard_tool_call("kanban_create", {"assignee": "worker"})
            self.assertIn("board is required", str(ctx.exception))
            # A worker acting on its own card carries BOTH variables, and that is a real context.
            os.environ["HERMES_KANBAN_TASK"] = "t_1"
            crew.guard_tool_call("kanban_create", {"assignee": "worker"})
            with self.assertRaises(PermissionError):
                crew.guard_tool_call("kanban_create", {"assignee": "outsider"})
        finally:
            os.environ.pop("HERMES_KANBAN_BOARD", None)
            os.environ.pop("HERMES_KANBAN_TASK", None)

    # --- the claim observer

    def test_claim_from_outside_blocks_the_card(self):
        self._crew()
        calls = []

        class _Done:
            returncode = 0
            stderr = ""

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return _Done()

        real = crew.subprocess.run
        crew.subprocess.run = fake_run
        try:
            crew.block_violating_claim(task_id="t_1", profile_name="outsider", board="default")
        finally:
            crew.subprocess.run = real
        block_calls = [c for c in calls if "block" in c]
        self.assertEqual(len(block_calls), 1, calls)
        self.assertTrue(block_calls[0][0].endswith("hermes"), block_calls[0][0])
        self.assertEqual(block_calls[0][1:5], ["kanban", "--board", "default", "block"])
        self.assertIn("t_1", block_calls[0])

    def test_claim_inside_the_crew_does_nothing(self):
        self._crew()
        calls = []
        real = crew.subprocess.run
        crew.subprocess.run = lambda *a, **k: calls.append(a)
        try:
            crew.block_violating_claim(task_id="t_2", profile_name="worker", board="default")
        finally:
            crew.subprocess.run = real
        self.assertEqual(calls, [])

    # --- the slash command

    def test_command_lifecycle(self):
        self.assertIn("no crews yet", crew.handle_command("list"))
        self.assertIn("created", crew.handle_command("new payments"))
        self.assertIn("profiles = ['worker']", crew.handle_command("profiles payments worker"))
        (Path(self.tmp.name) / "kanban.db").touch()      # a real install always has the default board
        self.assertIn("boards = ['default']", crew.handle_command("boards payments default"))
        self.assertIn("worker", crew.handle_command("list"))
        self.assertIn("removed", crew.handle_command("rm payments"))
        self.assertEqual(crew.load(), {})


class BoardsTest(unittest.TestCase):
    """The read-only board view and the two ambiguity rules."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.environ["HERMES_CREW_FILE"] = str(self.root / "crews.json")
        os.environ["HERMES_BOARDS_ROOT"] = str(self.root / "boards")
        for slug, name, workdir in (
            ("alpha", "Payments", "/work/pay"),
            ("beta", "Payments", "/work/pay"),      # same display name AND same dir as alpha
            ("gamma", "Reports", "/work/rep"),
        ):
            d = self.root / "boards" / slug
            d.mkdir(parents=True)
            (d / "board.json").write_text(
                json.dumps({"slug": slug, "name": name, "default_workdir": workdir}),
                encoding="utf-8")

    def tearDown(self):
        for key in ("HERMES_CREW_FILE", "HERMES_BOARDS_ROOT"):
            os.environ.pop(key, None)
        self.tmp.cleanup()

    def test_board_meta_is_read_only_view(self):
        self.assertEqual(crew.board_meta("gamma")["name"], "Reports")
        self.assertEqual(crew.board_meta("nope"), {})

    def test_archived_board_is_not_listed(self):
        """Archiving leaves the directory and its board.json behind; it is still gone."""
        meta = json.loads((self.root / "boards" / "gamma" / "board.json").read_text())
        meta["archived"] = True
        (self.root / "boards" / "gamma" / "board.json").write_text(json.dumps(meta))
        self.assertNotIn("gamma", crew.all_boards())
        self.assertIn("alpha", crew.all_boards())

    def test_describe_board_answers_crew_and_crewmates(self):
        crew.save({"pay": {"profiles": ["worker", "reviewer"], "boards": ["gamma"]}})
        out = crew.describe_board("gamma", crew.load())
        self.assertIn("pay | crewmates", out)
        self.assertIn("crewmates: worker, reviewer", out)
        self.assertIn("/work/rep", out)

    def test_describe_board_flags_shared_workdir(self):
        out = crew.describe_board("alpha", {})
        self.assertIn("same workdir as board 'beta'", out)

    def test_assignment_refused_when_two_boards_share_a_directory(self):
        with self.assertRaises(PermissionError) as ctx:
            crew.guard_tool_call("kanban_create", {"board": "alpha", "assignee": "worker"})
        self.assertIn("shares its workdir", str(ctx.exception))

    def test_assignment_fine_on_a_board_with_its_own_directory(self):
        crew.save({"pay": {"profiles": ["worker"], "boards": ["gamma"]}})
        crew.guard_tool_call("kanban_create", {"board": "gamma", "assignee": "worker"})

    def test_claim_on_a_crewless_board_is_blocked(self):
        calls = []

        class _Done:
            returncode = 0
            stderr = ""

        real = crew.subprocess.run
        crew.subprocess.run = lambda cmd, **kw: (calls.append(cmd), _Done())[1]
        try:
            crew.block_violating_claim(task_id="t_9", assignee="worker", board="gamma")
        finally:
            crew.subprocess.run = real
        self.assertTrue(any("block" in c for c in calls), calls)
        self.assertIn("belongs to no crew", " ".join(" ".join(c) for c in calls))

    def test_crew_boards_refuses_shared_workdir(self):
        crew.handle_command("new pay")
        out = crew.handle_command("boards pay alpha,beta")
        self.assertIn("REFUSED", out)
        self.assertEqual(crew.load()["pay"]["boards"], [])

    def test_crew_boards_refuses_duplicate_names_inside_the_crew(self):
        crew.handle_command("new pay")
        # alpha and gamma: different dirs, so only the name rule can stop them
        (self.root / "boards" / "alpha" / "board.json").write_text(
            json.dumps({"slug": "alpha", "name": "Payments", "default_workdir": "/work/a2"}),
            encoding="utf-8")
        (self.root / "boards" / "gamma" / "board.json").write_text(
            json.dumps({"slug": "gamma", "name": "payments", "default_workdir": "/work/g2"}),
            encoding="utf-8")
        out = crew.handle_command("boards pay alpha,gamma")
        self.assertIn("REFUSED", out)
        self.assertIn("share the name", out)

    def test_find_returns_slugs_and_flags_ambiguity(self):
        out = crew.find_boards("payments", {})
        self.assertIn("alpha", out)
        self.assertIn("beta", out)
        self.assertIn("address it by SLUG", out)

    def test_find_single_hit(self):
        out = crew.find_boards("reports", {})
        self.assertIn("gamma", out)
        self.assertNotIn("address it by SLUG", out)


class CrewRulesTest(unittest.TestCase):
    """`can_call` and `return`: rules of a crew, never of a profile."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["HERMES_CREW_FILE"] = str(self.tmp.name + "/crews.json")
        os.environ["HERMES_BOARDS_ROOT"] = str(self.tmp.name + "/boards")
        d = Path(self.tmp.name) / "boards" / "b1"
        d.mkdir(parents=True)
        (d / "board.json").write_text(json.dumps(
            {"slug": "b1", "name": "B1", "default_workdir": "/work/b1"}), encoding="utf-8")
        crew.save({"pay": {"profiles": ["lead", "exec", "rev"], "boards": ["b1"],
                           "can_call": {"lead": ["exec", "rev"], "exec": ["rev"]},
                           "return": {"mode": "card", "to": "lead"}}})

    def tearDown(self):
        for key in ("HERMES_CREW_FILE", "HERMES_BOARDS_ROOT"):
            os.environ.pop(key, None)
        self.tmp.cleanup()

    def _as(self, profile):
        return mock.patch.object(crew, "caller_profile", lambda **_: profile)

    def test_allowed_edge_passes(self):
        with self._as("lead"):
            crew.guard_tool_call("kanban_create", {"board": "b1", "assignee": "exec"})

    def test_missing_edge_is_refused(self):
        with self._as("exec"):
            with self.assertRaises(PermissionError) as ctx:
                crew.guard_tool_call("kanban_create", {"board": "b1", "assignee": "lead"})
        self.assertIn("may not route work to", str(ctx.exception))

    def test_caller_not_named_can_call_nobody(self):
        crew.save({"pay": {"profiles": ["lead", "exec"], "boards": ["b1"],
                           "can_call": {"lead": ["exec"]}}})
        with self._as("exec"):
            with self.assertRaises(PermissionError):
                crew.guard_tool_call("kanban_create", {"board": "b1", "assignee": "lead"})

    def test_no_can_call_means_free(self):
        crew.save({"pay": {"profiles": ["lead", "exec"], "boards": ["b1"]}})
        with self._as("exec"):
            crew.guard_tool_call("kanban_create", {"board": "b1", "assignee": "lead"})

    def test_same_profile_differs_per_crew(self):
        """The same profile is a lead in one crew and a leaf in the other: the crew decides."""
        d2 = Path(self.tmp.name) / "boards" / "b2"
        d2.mkdir(parents=True)
        (d2 / "board.json").write_text(json.dumps(
            {"slug": "b2", "name": "B2", "default_workdir": "/work/b2"}), encoding="utf-8")
        crew.save({
            "pay": {"profiles": ["lead", "exec"], "boards": ["b1"],
                    "can_call": {"lead": ["exec"]}},                      # exec is a leaf
            "ops": {"profiles": ["exec", "lead"], "boards": ["b2"],
                    "can_call": {"exec": ["lead"]}},                      # exec is the lead
        })
        with self._as("exec"):
            crew.guard_tool_call("kanban_create", {"board": "b2", "assignee": "lead"})  # ok in ops
            with self.assertRaises(PermissionError):
                crew.guard_tool_call("kanban_create", {"board": "b1", "assignee": "lead"})  # no in pay

    def test_return_card_is_filed_for_the_receiver(self):
        crew.save({"pay": {"profiles": ["lead", "exec", "rev"], "boards": ["b1"],
                           "can_call": {"exec": ["rev"]},
                           "return": {"mode": "card", "to": "rev"}}})
        calls = []

        class _Done:
            returncode = 0
            stderr = ""

        real = crew.subprocess.run
        crew.subprocess.run = lambda cmd, **kw: (calls.append(cmd), _Done())[1]
        try:
            crew.hand_answer_back(task_id="t_9", profile_name="exec", board="b1",
                                  summary="feito, 3 arquivos")
        finally:
            crew.subprocess.run = real
        self.assertEqual(len(calls), 1)
        self.assertIn("create", calls[0])
        self.assertIn("rev", calls[0])
        self.assertIn("feito, 3 arquivos", calls[0])

    def test_return_happens_even_without_a_call_edge(self):
        """'Everyone returns to the lead' is the reverse of 'only the lead may call'."""
        crew.save({"pay": {"profiles": ["lead", "exec"], "boards": ["b1"],
                           "can_call": {"lead": ["exec"]},
                           "return": {"mode": "card", "to": "lead"}}})
        calls = []

        class _Done:
            returncode = 0
            stderr = ""

        real = crew.subprocess.run
        crew.subprocess.run = lambda cmd, **kw: (calls.append(cmd), _Done())[1]
        try:
            crew.hand_answer_back(task_id="t_9", assignee="exec", board="b1", summary="x")
        finally:
            crew.subprocess.run = real
        self.assertEqual(len(calls), 1)

    def test_return_skips_a_self_return(self):
        """The lead's own card must not file a card for the lead, or the loop never ends."""
        crew.save({"pay": {"profiles": ["lead", "exec"], "boards": ["b1"],
                           "return": {"mode": "card", "to": "lead"}}})
        calls = []
        real = crew.subprocess.run
        crew.subprocess.run = lambda cmd, **kw: calls.append(cmd)
        try:
            crew.hand_answer_back(task_id="t_9", assignee="lead", board="b1", summary="x")
        finally:
            crew.subprocess.run = real
        self.assertEqual(calls, [])

    def test_return_off_does_nothing(self):
        crew.save({"pay": {"profiles": ["lead", "exec"], "boards": ["b1"],
                           "return": {"mode": "off"}}})
        calls = []
        real = crew.subprocess.run
        crew.subprocess.run = lambda cmd, **kw: calls.append(cmd)
        try:
            crew.hand_answer_back(task_id="t_9", profile_name="exec", board="b1", summary="x")
        finally:
            crew.subprocess.run = real
        self.assertEqual(calls, [])

    def test_command_sets_can_call(self):
        out = crew.handle_command("can pay lead exec,rev")
        self.assertIn("lead -> exec, rev", out)
        self.assertEqual(crew.load()["pay"]["can_call"]["lead"], ["exec", "rev"])

    def test_command_refuses_a_non_crewmate_edge(self):
        out = crew.handle_command("can pay lead outsider")
        self.assertIn("not members of", out)

    def test_coverage_reports_missing_plugin(self):
        root = Path(self.tmp.name) / "profiles"
        (root / "has").mkdir(parents=True)
        (root / "has" / "config.yaml").write_text(
            "plugins:\n  enabled:\n    - kanban-plus\n", encoding="utf-8")
        (root / "hasnt").mkdir(parents=True)
        (root / "hasnt" / "config.yaml").write_text(
            "plugins:\n  enabled:\n    - other\n", encoding="utf-8")
        os.environ["HERMES_PROFILES_ROOT"] = str(root)
        try:
            self.assertTrue(crew.plugin_enabled("has"))
            self.assertFalse(crew.plugin_enabled("hasnt"))
            self.assertFalse(crew.plugin_enabled("missing-profile"))
            self.assertEqual(crew.coverage({"profiles": ["has", "hasnt"]}), ["hasnt"])
        finally:
            os.environ.pop("HERMES_PROFILES_ROOT", None)

    def test_disabled_entry_wins_over_enabled(self):
        root = Path(self.tmp.name) / "profiles"
        (root / "p").mkdir(parents=True)
        (root / "p" / "config.yaml").write_text(
            "plugins:\n  enabled:\n    - kanban-plus\n  disabled:\n    - kanban-plus\n",
            encoding="utf-8")
        os.environ["HERMES_PROFILES_ROOT"] = str(root)
        try:
            self.assertFalse(crew.plugin_enabled("p"))
        finally:
            os.environ.pop("HERMES_PROFILES_ROOT", None)

    def test_command_sets_return(self):
        out = crew.handle_command("return pay card rev")
        self.assertIn("files a return card for 'rev'", out)
        self.assertEqual(crew.load()["pay"]["return"], {"mode": "card", "to": "rev"})


class DoctorTest(unittest.TestCase):
    """The install audit: what the doctor says about a profile that is broken, and why."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.environ["HERMES_REAL_HOME"] = str(self.root)
        os.environ["HERMES_CREW_FILE"] = str(self.root / "crews.json")
        self.profiles = self.root / "profiles"
        self.profiles.mkdir()

    def tearDown(self):
        for key in ("HERMES_REAL_HOME", "HERMES_CREW_FILE"):
            os.environ.pop(key, None)
        self.tmp.cleanup()

    def _profile(self, name, plugins_enabled=("kanban-plus",), plugin_dir=True, manifest_name="kanban-plus"):
        home = self.profiles / name
        home.mkdir(parents=True, exist_ok=True)
        enabled = "".join(f"    - {p}\n" for p in plugins_enabled)
        (home / "config.yaml").write_text(f"plugins:\n  enabled:\n{enabled}", encoding="utf-8")
        if plugin_dir:
            target = home / "plugins" / "kanban-plus"
            target.mkdir(parents=True)
            (target / "plugin.yaml").write_text(f"name: {manifest_name}\nversion: 0.1.0\n",
                                                encoding="utf-8")
            (target / "__init__.py").write_text("def register(ctx): pass\n", encoding="utf-8")
        return home

    def test_ok(self):
        self._profile("good")
        self.assertEqual(crew.install_state("good")["verdict"], "ok")

    def test_installed_but_disabled(self):
        self._profile("off", plugins_enabled=("other",))
        self.assertEqual(crew.install_state("off")["verdict"], "installed, disabled")

    def test_not_installed(self):
        self._profile("bare", plugin_dir=False)
        self.assertEqual(crew.install_state("bare")["verdict"], "not installed")

    def test_dangling_symlink(self):
        home = self._profile("dangle", plugin_dir=False)
        (home / "plugins").mkdir(exist_ok=True)
        (home / "plugins" / "kanban-plus").symlink_to(self.root / "gone")
        self.assertEqual(crew.install_state("dangle")["verdict"], "broken: dangling symlink")

    def test_manifest_of_another_plugin(self):
        self._profile("wrong", manifest_name="hermes-crew")
        self.assertIn("manifest names 'hermes-crew'", crew.install_state("wrong")["verdict"])

    def test_missing_init(self):
        home = self._profile("noinit")
        (home / "plugins" / "kanban-plus" / "__init__.py").unlink()
        self.assertEqual(crew.install_state("noinit")["verdict"], "broken: no __init__.py")

    def test_doctor_reports_profiles_crews_boards_and_verdict(self):
        self._profile("good")
        self._profile("off", plugins_enabled=("other",))
        crew.save({"pay": {"profiles": ["good", "off"], "boards": []}})
        out = crew.doctor()
        self.assertIn("kanban-plus doctor", out)
        self.assertIn("good", out)
        self.assertIn("installed, disabled", out)
        self.assertIn("pay", out)
        self.assertIn("1 without the plugin", out)
        self.assertIn("issue(s)", out)

    def test_doctor_is_clean_when_everything_is_right(self):
        self._profile("good")
        crew.save({"pay": {"profiles": ["good"], "boards": []}})
        out = crew.doctor()
        self.assertIn("verdict:  ok", out)

    def test_command_routes_to_doctor(self):
        self._profile("good")
        self.assertIn("kanban-plus doctor", crew.handle_command("doctor"))


class LocateBoardTest(unittest.TestCase):
    """Which board a card is on, read from the databases instead of a payload that omits it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.environ["HERMES_REAL_HOME"] = str(self.root)
        os.environ["HERMES_BOARDS_ROOT"] = str(self.root / "kanban" / "boards")
        os.environ["HERMES_CREW_FILE"] = str(self.root / "crews.json")
        (self.root / "kanban").mkdir(parents=True, exist_ok=True)
        self._db(self.root / "kanban.db", "t_default_card")
        board = self.root / "kanban" / "boards" / "other"
        board.mkdir(parents=True)
        (board / "board.json").write_text(json.dumps({"slug": "other", "name": "Other"}),
                                          encoding="utf-8")
        self._db(board / "kanban.db", "t_other_card")

    def _db(self, path, task_id):
        con = sqlite3.connect(path)
        con.execute("create table tasks (id text primary key)")
        con.execute("insert into tasks (id) values (?)", (task_id,))
        con.commit()
        con.close()

    def tearDown(self):
        for key in ("HERMES_REAL_HOME", "HERMES_BOARDS_ROOT", "HERMES_CREW_FILE"):
            os.environ.pop(key, None)
        self.tmp.cleanup()

    def test_finds_the_default_board(self):
        self.assertEqual(crew.locate_board("t_default_card"), "default")

    def test_finds_a_secondary_board(self):
        """The claim payload omits the board; before this, every card was judged as 'default'."""
        self.assertEqual(crew.locate_board("t_other_card"), "other")

    def test_unknown_card_is_none(self):
        self.assertIsNone(crew.locate_board("t_nope"))

    def test_empty_id_is_none(self):
        self.assertIsNone(crew.locate_board(""))


class RulesTest(unittest.TestCase):
    """Declarative rules: refused at create, blocked at claim, validated before they bite."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.environ["HERMES_CREW_FILE"] = str(self.root / "crews.json")
        os.environ["HERMES_REAL_HOME"] = str(self.root)
        os.environ["HERMES_BOARDS_ROOT"] = str(self.root / "kanban" / "boards")
        self.rules = crew.crew_home("pay") / "rules.json"

    def tearDown(self):
        for key in ("HERMES_CREW_FILE", "HERMES_REAL_HOME", "HERMES_BOARDS_ROOT"):
            os.environ.pop(key, None)
        self.tmp.cleanup()

    def _crew(self, rules=None, workers=None):
        crew_data = {"profiles": ["lead", "exec"], "boards": ["default"]}
        if workers:
            crew_data["workers"] = workers
        crew.save({"pay": crew_data})
        if rules is not None:
            self.rules.parent.mkdir(parents=True, exist_ok=True)
            self.rules.write_text(json.dumps({"rules": rules}), encoding="utf-8")

    def _rule(self, **over):
        rule = {"id": "runtime-required", "scope": {"crew": "pay"},
                "assert": [{"arg": "max_runtime_seconds", "gte": 600}],
                "because": "0 kills the worker mid-run", "fix": "set 7200"}
        rule.update(over)
        return rule

    def _create(self, **card):
        base = {"board": "default", "assignee": "exec", "title": "t", "body": "b"}
        base.update(card)
        crew.guard_tool_call("kanban_create", base)

    # --- the create seam

    def test_no_rules_file_is_todays_behaviour(self):
        self._crew(rules=None)
        self._create(max_runtime_seconds=0)

    def test_a_satisfied_rule_lets_the_card_through(self):
        self._crew([self._rule()])
        self._create(max_runtime_seconds=7200)

    def test_a_violated_rule_refuses_with_id_reason_and_fix(self):
        self._crew([self._rule()])
        with self.assertRaises(PermissionError) as ctx:
            self._create(max_runtime_seconds=0)
        msg = str(ctx.exception)
        self.assertIn("rule 'runtime-required'", msg)
        self.assertIn("0 kills the worker mid-run", msg)
        self.assertIn("fix: set 7200", msg)
        self.assertIn("max_runtime_seconds is 0", msg)

    def test_a_missing_value_says_missing(self):
        """A CLI card leaves max_runtime NULL, not 0 — the refusal should say which it is."""
        self._crew([self._rule()])
        with self.assertRaises(PermissionError) as ctx:
            self._create()
        self.assertIn("max_runtime_seconds is missing (must be >= 600)", str(ctx.exception))

    def test_every_failure_is_reported_at_once(self):
        self._crew([
            self._rule(),
            {"id": "needs-workspace", "scope": {"crew": "pay"},
             "assert": [{"arg": "workspace_path", "required": True}],
             "because": "no workspace", "fix": "set it"},
        ])
        with self.assertRaises(PermissionError) as ctx:
            self._create(max_runtime_seconds=0)
        msg = str(ctx.exception)
        self.assertIn("rule 'runtime-required'", msg)
        self.assertIn("rule 'needs-workspace'", msg)
        self.assertIn("2 rule(s)", msg)

    def test_the_first_line_names_every_rule_that_fired(self):
        """It arrives truncated on the other side: the ids have to be the visible part."""
        self._crew([self._rule(),
                    {"id": "needs-workspace", "scope": {"crew": "pay"},
                     "assert": [{"arg": "workspace_path", "required": True}],
                     "because": "x", "fix": "y"}])
        with self.assertRaises(PermissionError) as ctx:
            self._create(max_runtime_seconds=0)
        first = str(ctx.exception).splitlines()[1]
        self.assertTrue(first.startswith("refused by rules: "), first)
        self.assertIn("runtime-required", first)
        self.assertIn("needs-workspace", first)

    # --- scoping

    def test_when_kind_scopes_the_rule(self):
        self._crew([self._rule(when={"kind": "phase"})])
        self._create(max_runtime_seconds=0, body="kind=research")   # untouched
        with self.assertRaises(PermissionError):
            self._create(max_runtime_seconds=0, body="kind=phase")

    def test_creator_scope_only_bites_its_creator(self):
        self._crew([self._rule(scope={"crew": "pay", "creator": "lead"})])
        self._create(max_runtime_seconds=0)  # caller unresolved in tests -> never 'lead'

    def test_a_rule_scoped_to_another_crew_is_untouched(self):
        self._crew([self._rule(scope={"crew": "other"})])
        self._create(max_runtime_seconds=0)

    def test_body_first_line_block_is_the_first_non_empty_line(self):
        self._crew([{"id": "header", "scope": {"crew": "pay"},
                     "assert": [{"body": "regex", "pattern": r"^plans=1",
                                 "where": "first-line-block"}],
                     "because": "one plan per card", "fix": "write plans=1"}])
        self._create(body="\n\nplans=1 · base=abc\nrest")
        with self.assertRaises(PermissionError):
            self._create(body="\n\nnotes first\nplans=1")

    # --- the claim seam

    def _board_db(self, **row):
        board = self.root / "kanban" / "boards" / "default"
        board.mkdir(parents=True, exist_ok=True)
        (board / "board.json").write_text(json.dumps({"slug": "default", "name": "d"}))
        db = self.root / "kanban.db"
        con = sqlite3.connect(db)
        con.execute("create table tasks (id text primary key, title text, body text, assignee text,"
                    " created_by text, workspace_kind text, workspace_path text, branch_name text,"
                    " max_runtime_seconds int, skills text, status text)")
        card = {"id": "t_1", "title": "t", "body": "b", "assignee": "exec", "created_by": "lead",
                "workspace_kind": "dir", "workspace_path": "/w", "branch_name": "",
                "max_runtime_seconds": 0, "skills": "", "status": "ready"}
        card.update(row)
        con.execute(f"insert into tasks ({','.join(card)}) values "
                    f"({','.join('?' for _ in card)})", tuple(card.values()))
        con.commit()
        con.close()

    def _claim(self):
        calls = []

        class _Done:
            returncode = 0
            stderr = ""

        real = crew.subprocess.run
        crew.subprocess.run = lambda cmd, **kw: (calls.append(cmd), _Done())[1]
        try:
            crew.block_violating_claim(task_id="t_1", assignee="exec", board="default")
        finally:
            crew.subprocess.run = real
        return calls

    def test_claim_blocks_a_card_from_an_unknown_creator(self):
        """A machine that never passes through tool or CLI was never refusable."""
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"], "workers": ["exec"]}})
        self._board_db(created_by="auto-decomposer")
        calls = self._claim()
        joined = " ".join(" ".join(c) for c in calls)
        self.assertIn("creator-known", joined)
        self.assertIn("auto-decomposer", joined)

    def test_claim_lets_a_card_from_the_user_through(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"], "workers": ["exec"]}})
        self._board_db(created_by="user")
        self.assertEqual(self._claim(), [])

    def test_external_is_told_which_seam_it_runs_in(self):
        """The check must not have to guess which door it stands in."""
        self._crew([])
        home = crew.crew_home("pay")
        home.mkdir(parents=True, exist_ok=True)
        script = home / "seam.sh"
        python = "import json,sys; print(json.load(sys.stdin)['seam']); sys.exit(1)"
        script.write_text("#!/bin/sh\npython3 -c " + json.dumps(python) + "\n")
        script.chmod(0o755)
        spec = {"cmd": "./seam.sh", "timeout_seconds": 5}
        card = {"id": "t_1", "body": "x"}
        self.assertIn("claim", crew.run_external(spec, card, "default", "pay", "claim")[0])
        self.assertIn("create", crew.run_external(spec, card, "default", "pay", "create")[0])

    def test_claim_blocks_when_the_worker_cannot_load_the_plugin(self):
        """A real profile without the plugin runs the card and loses its findings."""
        self._crew([])
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"], "workers": ["exec"]}})
        crew.home_of("exec").mkdir(parents=True, exist_ok=True)
        self._board_db(created_by="exec")
        joined = " ".join(" ".join(c) for c in self._claim())
        self.assertIn("does not carry kanban-plus", joined)
        self.assertIn("plugins enable kanban-plus", joined)

    def test_warnings_name_states_that_look_like_protection_and_are_not(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"], "workers": []}})
        joined = " ".join(crew.crew_warnings("pay", crew.load()["pay"]))
        self.assertIn("no card contract", joined)
        self.assertIn("no member executes cards", joined)

        self._crew([{"id": "only-creator", "scope": {"crew": "pay", "creator": "lead"},
                     "assert": [{"arg": "max_runtime_seconds", "gte": 600}],
                     "because": "x"}])
        crew.save({**{k: v for k, v in crew.load().items()},
                   "pay": {**crew.load()["pay"], "workers": ["exec"]}})
        joined = " ".join(crew.crew_warnings("pay", crew.load()["pay"]))
        self.assertIn("scoped by creator", joined)
        self.assertIn("without a fix", joined)

    def test_card_template_assembles_the_tokens_the_rules_demand(self):
        self._crew([{"id": "hdr", "scope": {"crew": "pay"},
                     "assert": [{"body": "regex", "pattern": "^kind=(a|b)"},
                                {"body": "contains", "text": "gate="},
                                {"body": "contains", "text": "delivery="}],
                     "because": "x", "fix": "y"}])
        self._rounds(draft={})
        out = crew.handle_command("card pay --round draft")
        line = [l for l in out.splitlines() if " · " in l][1]
        self.assertEqual(line, "kind= · round=draft · gate= · delivery=")
        self.assertIn("round= accepts: draft", out)

    def test_a_new_crew_says_what_to_do_next(self):
        out = crew.handle_command("new pay")
        self.assertIn("crew 'pay' created", out)
        self.assertIn("next: /crew profiles pay", out)
        crew.handle_command("profiles pay exec")
        self.assertIn("next: /crew boards pay", crew.handle_command("profiles pay exec"))

    def test_a_board_that_has_only_a_database_still_counts(self):
        """A fresh install may have the DB before it has board.json."""
        (crew.boards_root() / "dbonly").mkdir(parents=True, exist_ok=True)
        (crew.boards_root() / "dbonly" / "kanban.db").touch()
        self.assertIn("dbonly", crew.all_boards())

    def test_rules_init_and_rm_both_say_what_remains(self):
        crew.handle_command("new pay")
        crew.handle_command("profiles pay exec")
        crew.handle_command("boards pay default")
        out = crew.handle_command("rules pay init")
        self.assertIn("next:", out)
        gone = crew.handle_command("rm pay")
        self.assertIn("the crew's home stays at", gone)
        self.assertIn("remove it yourself", gone)

    def test_a_workers_refusal_says_the_full_list_to_write(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        out = crew.handle_command("workers pay lead")
        self.assertIn("not members of 'pay': lead", out)
        self.assertIn("/crew profiles pay exec,lead", out)
        self.assertIn("the full list, it replaces", out)

    def test_round_is_not_promised_when_the_contract_has_none(self):
        self._crew([{"id": "aceite", "scope": {"crew": "pay"},
                     "assert": [{"body": "contains", "text": "aceite="}],
                     "because": "x", "fix": "y"}])
        out = crew.handle_command("card pay --round execute")
        self.assertIn("no round= token", out)
        self.assertIn("was ignored", out)
        self.assertNotIn("with round=execute filled in", out)

    def test_membership_is_a_full_list_and_says_so(self):
        crew.save({"pay": {"profiles": [], "boards": ["default"]}})
        out = crew.handle_command("profiles pay exec")
        self.assertIn("the full list", out)

    def test_a_board_slug_that_does_not_exist_is_refused(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": []}})
        out = crew.handle_command("boards pay nao-existe")
        self.assertIn("REFUSED — no board called nao-existe", out)
        self.assertIn("/crew find", out)

    def test_a_profile_that_does_not_exist_is_named(self):
        crew.save({"pay": {"profiles": [], "boards": ["default"]}})
        out = crew.handle_command("profiles pay fantasma")
        self.assertIn("no such profile on this machine: fantasma", out)
        self.assertIn("hermes profile create", out)

    def test_a_refusal_points_at_the_command_that_produces_the_fix(self):
        self._crew([{"id": "hdr", "scope": {"crew": "pay"},
                     "assert": [{"body": "contains", "text": "aceite="}],
                     "because": "x", "fix": "y"}])
        out = crew.handle_command("rules pay test " + self._card_file(
            {"title": "t", "body": "sem nada", "assignee": "exec", "board": "default"}) + " refuse")
        self.assertIn("/crew card pay", out)
        self.assertIn("prints the first line", out)

    def test_status_adds_up_the_board(self):
        self._crew([])
        self._board_db(status="blocked", body="kind=fix · round=execute")
        out = crew.handle_command("status pay")
        self.assertIn("1 card(s): 1 blocked", out)
        self.assertIn("by round: execute 1", out)

    def test_the_test_command_proves_a_completion_rule(self):
        """The crew proves its completion gate through the plugin's own door, not its script."""
        self._crew([{"id": "needs-artifact", "scope": {"crew": "pay"},
                     "when": {"seam": "complete"},
                     "assert": [{"arg": "body", "matches": "ARTIFACT"}],
                     "because": "x", "fix": "y"}])
        self._board_db(body="kind=fix", status="running")
        out = crew.handle_command("rules pay test t_1 --seam complete")
        self.assertIn("would be REFUSED", out)
        self.assertIn("needs-artifact", out)
        self.assertIn("would be created", crew.handle_command("rules pay test t_1 --seam create"))

    def test_completion_is_refused_before_the_tool_call_records_it(self):
        self._crew([{"id": "needs-artifact", "scope": {"crew": "pay"},
                     "when": {"seam": "complete"},
                     "assert": [{"arg": "body", "matches": "ARTIFACT"}],
                     "because": "done without the artifact is not done", "fix": "write ARTIFACT"}])
        self._board_db(body="kind=fix · round=execute", status="running")
        with self.assertRaises(PermissionError) as caught:
            crew.guard_tool_call("kanban_complete", {"task_id": "t_1", "board": "default"})
        self.assertIn("does not accept this card as done", str(caught.exception))
        self.assertIn("needs-artifact", str(caught.exception))

    def test_a_completion_rule_does_not_refuse_creation(self):
        self._crew([{"id": "needs-artifact", "scope": {"crew": "pay"},
                     "when": {"seam": "complete"},
                     "assert": [{"arg": "body", "matches": "ARTIFACT"}],
                     "because": "x", "fix": "y"}])
        out = crew.handle_command("rules pay test " + self._card_file(
            {"title": "t", "body": "kind=fix", "assignee": "exec", "board": "default"}) + " create")
        self.assertIn("would be created", out)

    def test_a_rewritten_body_is_blocked_with_the_seam_named(self):
        self._crew([{"id": "hdr", "scope": {"crew": "pay"},
                     "assert": [{"body": "contains", "text": "aceite="}],
                     "because": "x", "fix": "y"}])
        self._board_db(body="ROLE: exec. Run /gsd-execute-phase")
        calls = []
        real = crew.subprocess.run
        crew.subprocess.run = lambda cmd, **kw: (calls.append(cmd), type("D", (), {"returncode": 0, "stdout": "", "stderr": ""})())[1]
        try:
            crew.on_task_updated(task_id="t_1", board="default", changed_fields=["body"])
        finally:
            crew.subprocess.run = real
        joined = " ".join(" ".join(c) for c in calls)
        self.assertIn("rewritten by something outside the crew", joined)
        self.assertIn("aceite=", joined)

    def test_a_declared_exit_code_blocks_instead_of_retrying(self):
        self._crew([])
        home = crew.crew_home("pay")
        home.mkdir(parents=True, exist_ok=True)
        (home / "failures.json").write_text(json.dumps(
            {"on_exit": {"78": {"kind": "capability", "note": "quota exhausted"}}}))
        calls = []
        real = crew.subprocess.run
        crew.subprocess.run = lambda cmd, **kw: (calls.append(cmd), type("D", (), {"returncode": 0, "stdout": "", "stderr": ""})())[1]
        try:
            crew.on_worker_exited(task_id="t_1", board="default", exit_code=78,
                                  exit_kind="nonzero_exit")
            crew.on_worker_exited(task_id="t_1", board="default", exit_code=1,
                                  exit_kind="nonzero_exit")
        finally:
            crew.subprocess.run = real
        block = [c for c in calls if "block" in c]
        self.assertEqual(len(block), 1, calls)
        self.assertIn("capability", block[0])
        self.assertIn("quota exhausted", " ".join(block[0]))

    def test_a_crashing_check_is_not_a_verdict(self):
        self._crew([{"id": "ext", "scope": {"crew": "pay"},
                     "external": {"cmd": "./boom.sh", "timeout_seconds": 5},
                     "because": "x", "fix": "y"}])
        home = crew.crew_home("pay")
        home.mkdir(parents=True, exist_ok=True)
        script = home / "boom.sh"
        script.write_text("#!/bin/sh\npython3 -c \"raise RuntimeError('boom')\"\n")
        script.chmod(0o755)
        out = crew.evaluate_rules("pay", crew.load()["pay"],
                                  {"id": "t_1", "body": "x"}, "default", "claim")
        self.assertIn("CRASHED", " ".join(out[0].get("problems") or []))

    def test_recent_measures_a_rules_file_against_real_cards(self):
        self._crew([self._rule()])
        self._board_db(max_runtime_seconds=0)
        out = crew.handle_command("rules pay test --recent 5")
        self.assertIn("1 card(s), 1 would be refused", out)
        self.assertIn("t_1", out)

    def test_update_reports_behind_and_applies_a_fast_forward(self):
        """A real checkout against a real (local, file://) origin — no network."""
        import subprocess as sp
        base = Path(self.tmp.name)

        def git(*args, cwd):
            return sp.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})

        origin = base / "origin.git"
        sp.run(["git", "init", "--bare", "-q", str(origin)], capture_output=True)
        first = base / "first"
        git("clone", "-q", str(origin), str(first), cwd=base)
        (first / "a.txt").write_text("1")
        git("add", "a.txt", cwd=first)
        git("commit", "-qm", "first", cwd=first)
        branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=first).stdout.strip()
        git("push", "-q", "origin", branch, cwd=first)

        install = base / "install"
        git("clone", "-q", str(origin), str(install), cwd=base)
        self.assertIn("up to date", crew.update_status(directory=install))

        (first / "b.txt").write_text("2")
        git("add", "b.txt", cwd=first)
        git("commit", "-qm", "second commit", cwd=first)
        git("push", "-q", "origin", branch, cwd=first)

        behind = crew.update_status(directory=install)
        self.assertIn("behind by 1 commit", behind)
        self.assertIn("second commit", behind)
        self.assertIn("/crew update apply", behind)

        applied = crew.update_status(apply=True, directory=install)
        self.assertIn("updated:", applied)
        self.assertIn("--force --enable", applied)
        self.assertIn("every message keeps the old revision", applied)
        self.assertIn("up to date", crew.update_status(directory=install))

    def test_update_refuses_to_pull_over_local_changes(self):
        import subprocess as sp
        base = Path(self.tmp.name)
        sp.run(["git", "init", "-q", str(base)], capture_output=True)
        crew.update_status(directory=base)          # no origin: says so, changes nothing
        out = crew.update_status(apply=True, directory=base)
        self.assertIn("no 'origin' remote", out)

    def test_a_normal_command_repeats_the_last_update_verdict(self):
        """The notice comes from the cache: no command pays for the network twice."""
        crew.write_update_cache({"checked_at": __import__("time").time(), "branch": "main",
                                 "running": "abc1234", "remote": "def5678", "behind": 3})
        out = crew.handle_command("list")
        self.assertIn("3 commit(s) behind origin", out)
        self.assertIn("/crew update apply", out)
        self.assertIn("behind origin", crew.update_notice())

    def test_an_up_to_date_cache_says_nothing(self):
        crew.write_update_cache({"checked_at": __import__("time").time(), "branch": "main",
                                 "running": "abc1234", "remote": "abc1234", "behind": 0})
        self.assertEqual(crew.update_notice(), "")
        self.assertNotIn("behind origin", crew.handle_command("list"))

    def test_a_stale_cache_asks_for_a_check(self):
        crew.write_update_cache({"checked_at": __import__("time").time() - 8 * 86400,
                                 "branch": "main", "running": "abc", "remote": "abc", "behind": 0})
        self.assertIn("last update check 8 day(s) ago", crew.update_notice())

    def test_a_revision_that_no_longer_exists_carries_the_load_time(self):
        """After a history rewrite, an old revision resolves to nothing — say when it loaded."""
        crew._REV_RESOLVES = False
        try:
            text = crew.signed("refused")
        finally:
            crew._REV_RESOLVES = None
        self.assertIn("not in this checkout", text)
        self.assertIn("loaded", text)

    def test_a_dirty_worktree_is_named_and_a_clean_one_is_not(self):
        """A profile pointing at a checkout runs whatever is in it, committed or not."""
        import subprocess as sp
        base = Path(self.tmp.name) / "repo"
        base.mkdir()
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        sp.run(["git", "init", "-q", str(base)], capture_output=True, env=env)
        (base / "a.txt").write_text("1")
        sp.run(["git", "add", "a.txt"], cwd=str(base), capture_output=True, env=env)
        sp.run(["git", "commit", "-qm", "x"], cwd=str(base), capture_output=True, env=env)
        self.assertEqual(crew.worktree_state(base), "")
        (base / "a.txt").write_text("2")
        line = crew.worktree_state(base)
        self.assertIn("uncommitted", line)
        self.assertIn("a.txt", line)

    def test_revision_note_flags_a_process_older_than_the_checkout(self):
        """A plugin update moves files; a live gateway keeps the module it imported."""
        self.assertEqual(crew.revision_note("abc1234", "abc1234"), "revision: abc1234")
        self.assertEqual(crew.revision_note("abc1234", ""), "revision: abc1234")
        stale = crew.revision_note("abc1234", "def5678")
        self.assertIn("abc1234 (running)", stale)
        self.assertIn("on disk: def5678", stale)
        self.assertIn("--force --enable", stale)

    def test_update_names_the_way_out_when_the_upstream_rewrote_history(self):
        import subprocess as sp
        base = Path(self.tmp.name)

        def git(*args, cwd):
            return sp.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})

        origin = base / "o.git"
        sp.run(["git", "init", "--bare", "-q", str(origin)], capture_output=True)
        a = base / "a"
        git("clone", "-q", str(origin), str(a), cwd=base)
        (a / "f").write_text("1")
        git("add", "f", cwd=a); git("commit", "-qm", "base", cwd=a)
        branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=a).stdout.strip()
        git("push", "-q", "origin", branch, cwd=a)
        install = base / "i"
        git("clone", "-q", str(origin), str(install), cwd=base)
        (install / "mine").write_text("local")
        git("add", "mine", cwd=install); git("commit", "-qm", "local work", cwd=install)

        (a / "f").write_text("2"); git("commit", "-qam", "rewritten", cwd=a)
        git("push", "-q", "--force", "origin", branch, cwd=a)

        out = crew.update_status(apply=True, directory=install)
        self.assertIn("not a fast-forward", out)
        self.assertIn("hermes plugins install", out)
        self.assertIn("Nothing was changed", out)

    def test_update_says_when_the_install_is_not_a_checkout(self):
        out = crew.update_status(directory=Path(self.tmp.name) / "nothing")
        self.assertIn("not a git checkout", out)

    def test_files_state_line_says_whether_the_crew_files_are_valid(self):
        self._crew([self._rule()])
        self._rounds(draft={})
        self.assertEqual(crew.files_state("pay", crew.load()["pay"]),
                         "files: rules: 1 ok · rounds: 1 ok")

    def test_a_blocked_card_says_the_round_did_not_advance_and_both_exits(self):
        self._crew([{"id": "runtime", "scope": {"crew": "pay"},
                     "assert": [{"arg": "max_runtime_seconds", "gte": 600}],
                     "because": "x", "fix": "y"}])
        self._rounds(execute={"artifact": "SUMMARY",
                              "green": {"to": "reviewer", "who": "crewmate"},
                              "red": {"to": "executor", "who": "crewmate"}})
        self._board_db(max_runtime_seconds=0, body="kind=fix · round=execute")
        joined = " ".join(" ".join(c) for c in self._claim())
        self.assertIn("this round did not advance", joined)
        self.assertIn("round=execute", joined)
        self.assertIn("green → reviewer (crewmate)", joined)

    def test_claim_block_carries_the_file_state_and_the_context_hint(self):
        self._crew([self._rule()])
        self._board_db(max_runtime_seconds=0)
        joined = " ".join(" ".join(c) for c in self._claim())
        self.assertIn("files: rules: 1 ok", joined)
        self.assertIn("hermes kanban context t_1", joined)

    def test_claim_blocks_a_card_that_violates_a_rule(self):
        self._crew([self._rule()])
        self._board_db()
        calls = self._claim()
        joined = " ".join(" ".join(c) for c in calls)
        self.assertTrue(any("block" in c for c in calls), calls)
        self.assertIn("rule 'runtime-required'", joined)
        self.assertIn("max_runtime_seconds is 0", joined)

    def test_claim_lets_a_card_that_satisfies_the_rules(self):
        self._crew([self._rule()])
        self._board_db(max_runtime_seconds=7200)
        self.assertEqual(self._claim(), [])

    # --- editing the file changes behaviour on the next call

    def test_no_cache_between_calls(self):
        self._crew([self._rule()])
        with self.assertRaises(PermissionError):
            self._create(max_runtime_seconds=0)
        self.rules.write_text(json.dumps({"rules": []}), encoding="utf-8")
        self._create(max_runtime_seconds=0)

    # --- the contract an external check reads

    def test_contract_has_the_same_keys_from_both_seams(self):
        from_args = crew.card_contract({"body": "kind=phase", "assignee": "exec",
                                        "skills": ["a", "b"]})
        self.assertEqual(set(from_args), set(crew.CARD_FIELDS))
        self.assertEqual(from_args["skills"], ["a", "b"])
        self.assertEqual(from_args["workspace_path"], None)
        from_row = crew.card_contract({"id": "t_1", "body": "kind=phase", "assignee": "exec",
                                       "skills": None, "max_runtime_seconds": None})
        self.assertEqual(set(from_row), set(crew.CARD_FIELDS))
        self.assertEqual(from_row["skills"], [])

    def test_skills_text_from_the_database_becomes_a_list(self):
        self.assertEqual(crew.card_contract({"skills": '["x", "y"]'})["skills"], ["x", "y"])
        self.assertEqual(crew.card_contract({"skills": "x,y"})["skills"], ["x", "y"])

    def test_external_receives_the_contract(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        home = crew.crew_home("pay")
        home.mkdir(parents=True, exist_ok=True)
        (home / "lint.sh").write_text("#!/bin/sh\nexit 0\n")
        (home / "lint.sh").chmod(0o755)
        seen = {}

        def fake_run(argv, **kw):
            seen["card"] = json.loads(kw["input"])

            class _Done:
                returncode = 0
                stdout = ""
                stderr = ""
            return _Done()

        real = crew.subprocess.run
        crew.subprocess.run = fake_run
        try:
            crew.run_external({"cmd": "./lint.sh", "timeout_seconds": 2},
                              crew.card_contract({"body": "kind=phase", "assignee": "exec"}),
                              "default", "pay")
        finally:
            crew.subprocess.run = real
        self.assertEqual(seen["card"]["kind"], "phase")

    # --- the crew's home: rules and lint live in the store, not in the project

    def _home_rules(self, rules, lint_body=None):
        home = crew.crew_home("pay")
        home.mkdir(parents=True, exist_ok=True)
        (home / "rules.json").write_text(json.dumps({"rules": rules}), encoding="utf-8")
        if lint_body is not None:
            script = home / "lint.sh"
            script.write_text(lint_body, encoding="utf-8")
            script.chmod(0o755)
        return home

    def test_rules_at_the_crew_home_need_no_configuration(self):
        crew.save({"pay": {"profiles": ["lead", "exec"], "boards": ["default"]}})
        self._home_rules([self._rule()])
        with self.assertRaises(PermissionError) as ctx:
            self._create(max_runtime_seconds=0)
        self.assertIn("rule 'runtime-required'", str(ctx.exception))

    def test_describe_points_at_the_crew_home_when_there_are_no_rules(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        out = crew.handle_command("rules pay")
        self.assertIn(str(crew.default_rules_path("pay")), out)

    def test_external_runs_from_the_crew_home_by_default(self):
        crew.save({"pay": {"profiles": ["lead", "exec"], "boards": ["default"]}})
        self._home_rules(
            [{"id": "card-lint", "scope": {"crew": "pay"},
              "external": {"cmd": "./lint.sh", "timeout_seconds": 3},
              "because": "a crew lint", "fix": "run it locally"}],
            lint_body="#!/bin/sh\necho 'premissa sem bloco de codigo'\nexit 1\n")
        with self.assertRaises(PermissionError) as ctx:
            self._create(max_runtime_seconds=7200)
        msg = str(ctx.exception)
        self.assertIn("rule 'card-lint'", msg)
        self.assertIn("premissa sem bloco de codigo", msg)

    def test_external_that_exits_zero_lets_the_card_through(self):
        crew.save({"pay": {"profiles": ["lead", "exec"], "boards": ["default"]}})
        self._home_rules(
            [{"id": "card-lint", "scope": {"crew": "pay"},
              "external": {"cmd": "./lint.sh", "timeout_seconds": 3},
              "because": "a crew lint", "fix": "run it locally"}],
            lint_body="#!/bin/sh\nexit 0\n")
        self._create(max_runtime_seconds=7200)

    def test_external_cmd_may_not_leave_the_crew_home(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        home = crew.crew_home("pay")
        home.mkdir(parents=True, exist_ok=True)
        (home / "rules.json").write_text(json.dumps({"rules": [
            {"id": "lint", "scope": {"crew": "pay"},
             "external": {"cmd": "/bin/sh", "timeout_seconds": 3},
             "because": "x", "fix": "y"}]}), encoding="utf-8")
        problems = crew.check_rules_file("pay", crew.load()["pay"])
        self.assertTrue(any("must stay inside the crew's home" in p for p in problems), problems)
        argv, errors = crew.resolve_external_cmd("/bin/sh", "pay")
        self.assertEqual(argv, [])
        self.assertIn("must stay inside", errors[0])

    def test_external_cmd_relative_resolves_against_the_crew_home(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        home = crew.crew_home("pay")
        home.mkdir(parents=True, exist_ok=True)
        (home / "lint.sh").write_text("#!/bin/sh\nexit 0\n")
        argv, errors = crew.resolve_external_cmd("./lint.sh", "pay")
        self.assertEqual(errors, [])
        self.assertEqual(argv, [str((home / "lint.sh").resolve())])

    def test_check_flags_an_external_script_that_is_not_there(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        home = crew.crew_home("pay")
        home.mkdir(parents=True, exist_ok=True)
        (home / "rules.json").write_text(json.dumps({"rules": [
            {"id": "lint", "scope": {"crew": "pay"},
             "external": {"cmd": "./missing.sh", "timeout_seconds": 3},
             "because": "x", "fix": "y"}]}), encoding="utf-8")
        problems = crew.check_rules_file("pay", crew.load()["pay"])
        self.assertTrue(any("not found inside the crew home" in p for p in problems), problems)

    # --- validating the file itself

    def test_check_flags_the_kind_hole(self):
        """`when.kind` protects only the cards that declare kind — the hole he named."""
        self._crew([self._rule(when={"kind": "phase"})])
        problems = crew.check_rules_file("pay", crew.load()["pay"])
        self.assertTrue(any("escapes them all" in p for p in problems), problems)

    def test_check_accepts_a_file_that_closes_the_kind_hole(self):
        self._crew([
            {"id": "kind-required", "scope": {"crew": "pay"},
             "assert": [{"body": "regex", "pattern": r"kind=\w+", "where": "first-line-block"}],
             "because": "every card declares its kind", "fix": "add kind=<type>"},
            self._rule(when={"kind": "phase"}),
        ])
        self.assertEqual(crew.check_rules_file("pay", crew.load()["pay"]), [])

    def test_an_invalid_rules_file_refuses_every_card(self):
        """The next create says the file is broken — nobody has to remember to run `check`."""
        self._crew([{"id": "k", "scope": {"crew": "pay"},
                     "assert": [{"body": "regex", "pattern": "[[:space:]]x",
                                 "where": "first-line-block"}],
                     "because": "x", "fix": "y"}])
        with self.assertRaises(PermissionError) as ctx:
            self._create(max_runtime_seconds=7200, body="nada a ver com a regra")
        msg = str(ctx.exception)
        self.assertIn("(rules file)", msg)
        self.assertIn("POSIX character class", msg)
        self.assertIn("/crew rules pay check", msg)

    def test_a_wrong_command_names_the_form_of_that_verb(self):
        out = crew.handle_command("can pay lead")
        self.assertIn("needs a crew, a caller", out)
        self.assertIn("usage: /crew can pay <caller>", out.replace("<crew>", "pay"))
        self.assertIn("/crew help", out)

    def test_a_typo_suggests_the_nearest_verb(self):
        out = crew.handle_command("profles pay a,b")
        self.assertIn("did you mean 'profiles'", out)

    def test_an_unknown_crew_says_how_to_see_and_create(self):
        out = crew.handle_command("rules ghost check")
        self.assertIn("does not exist", out)
        self.assertIn("/crew list", out)
        self.assertIn("/crew new ghost", out)

    def test_crew_help_says_what_is_enforced_and_where(self):
        out = crew.handle_command("help")
        for token in ("creator-known", "workers", "files: rules:", "[kanban-plus",
                      "/crew rounds", "doctor"):
            self.assertIn(token, out)
        self.assertIn("CREWS", out)

    def test_rounds_help_is_the_rules_page_not_an_unknown_crew(self):
        out = crew.handle_command("rounds help")
        self.assertIn("CARD RULES", out)
        self.assertNotIn("does not exist", out)

    def test_rules_help_documents_the_vocabulary_and_the_traps(self):
        out = crew.handle_command("rules help")
        for token in ("not_contains", "first-line-block", "running_by_assignee",
                      "seam", "--seam claim", "POSIX", "rounds.json"):
            self.assertIn(token, out)
        self.assertIn("RULES", crew.handle_command("rules help"))
        self.assertIn("CREWS", crew.handle_command("help"))

    def test_not_contains_forbids_what_contains_requires(self):
        """`contains` demands the text; a prohibition written with it demands the forbidden thing."""
        self._crew([{"id": "no-dot", "scope": {"crew": "pay"},
                     "assert": [{"body": "not_contains", "text": "git add ."}],
                     "because": "x", "fix": "y"}])
        bad = self._card_file({"title": "t", "body": "rode git add .", "assignee": "exec",
                               "board": "default"})
        good = self._card_file({"title": "t", "body": "rode git add src/a.py", "assignee": "exec",
                                "board": "default"})
        self.assertIn("forbids", crew.handle_command("rules pay test " + bad + " refuse"))
        self.assertIn("would be created", crew.handle_command("rules pay test " + good + " create"))

    def test_a_body_assert_with_the_wrong_key_is_refused_not_ignored(self):
        """`{"body": "contains", "value": ...}` used to pass in silence: it looked like a rule."""
        self._crew([{"id": "no-git-add", "scope": {"crew": "pay"},
                     "assert": [{"body": "contains", "value": "git add ."}],
                     "because": "x", "fix": "y"}])
        problems = crew.check_rules_file("pay", crew.load()["pay"])
        self.assertTrue(any("cannot fire" in p for p in problems), problems)
        out = crew.handle_command(
            "rules pay test " + self._card_file(
                {"title": "t", "body": "git add .", "assignee": "exec", "board": "default"})
            + " refuse")
        self.assertIn("cannot fire", out)

    def test_check_flags_a_posix_character_class(self):
        """[[:space:]] is POSIX; in Python re it silently matches the wrong thing."""
        self._crew([{"id": "kind-required", "scope": {"crew": "pay"},
                     "assert": [{"body": "regex", "pattern": "[[:space:]]kind=x",
                                 "where": "first-line-block"}],
                     "because": "x", "fix": "y"}])
        problems = crew.check_rules_file("pay", crew.load()["pay"])
        self.assertTrue(any("POSIX character class" in p for p in problems), problems)

    def test_check_flags_duplicates_unknown_asserts_and_non_members(self):
        self._crew([self._rule(), self._rule(),
                    {"id": "weird", "scope": {"crew": "pay", "assignee": "ghost"},
                     "assert": [{"nonsense": True}]}])
        problems = crew.check_rules_file("pay", crew.load()["pay"])
        self.assertTrue(any("duplicate rule id" in p for p in problems), problems)
        self.assertTrue(any("unsupported assert" in p for p in problems), problems)
        self.assertTrue(any("is not a member" in p for p in problems), problems)

    def test_external_without_timeout_is_flagged(self):
        self._crew([{"id": "lint", "scope": {"crew": "pay"},
                     "external": {"cmd": "true"}, "because": "x", "fix": "y"}])
        problems = crew.check_rules_file("pay", crew.load()["pay"])
        self.assertTrue(any("timeout_seconds" in p for p in problems), problems)

    # --- the commands

    def test_test_runs_a_dry_run(self):
        self._crew([self._rule()])
        card = self.root / "card.json"
        card.write_text(json.dumps({"board": "default", "assignee": "exec",
                                    "max_runtime_seconds": 0}))
        out = crew.handle_command(f"rules pay test {card}")
        self.assertIn("would be REFUSED", out)
        self.assertIn("rule 'runtime-required'", out)

    def test_help_prints_the_vocabulary(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        out = crew.handle_command("rules pay help")
        self.assertIn("first-line-block", out)
        self.assertIn("running_by_assignee", out)
        self.assertIn("Python re", out)

    def test_init_writes_a_valid_file_and_refuses_a_second_time(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        self.assertIn("wrote", crew.handle_command("rules pay init"))
        self.assertIn("rules file ok", crew.handle_command("rules pay check"))
        self.assertIn("already has", crew.handle_command("rules pay init"))

    def test_each_matches_checks_every_entry(self):
        self._crew([{"id": "skills-prefix", "scope": {"crew": "pay"},
                     "assert": [{"arg": "skills", "each": {"matches": "^agent-"}}],
                     "because": "x", "fix": "y"}])
        self._create(skills=["agent-a", "agent-b"])
        with self.assertRaises(PermissionError) as ctx:
            self._create(skills=["agent-a", "outra"])
        self.assertIn("do not match", str(ctx.exception))

    def test_skills_from_the_database_are_a_list_for_each(self):
        """The claim path hands `skills` as the database's JSON text, not a list."""
        self._crew([{"id": "skills-prefix", "scope": {"crew": "pay"},
                     "assert": [{"arg": "skills", "each": {"matches": "^agent-"}}],
                     "because": "x", "fix": "y"}])
        self._board_db(skills='["agent-executor"]')
        self.assertEqual(self._claim(), [])

    def _card_file(self, card):
        path = Path(self.tmp.name) / ("card-%d.json" % len(os.listdir(self.tmp.name)))
        path.write_text(json.dumps(card), encoding="utf-8")
        return str(path)

    def _rounds(self, require=True, **stages):
        home = crew.crew_home("pay")
        home.mkdir(parents=True, exist_ok=True)
        entries = []
        for stage, spec in stages.items():
            entries.append({"round": stage,
                            "artifact": spec.get("artifact", "out.txt"),
                            "green": spec.get("green", {"to": "next-green"}),
                            "red": spec.get("red", {"to": "next-red"}),
                            **{k: v for k, v in spec.items() if k == "because"}})
        table = {"require_round": require, "rounds": entries}
        (home / "rounds.json").write_text(json.dumps(table), encoding="utf-8")

    def test_unknown_round_is_refused_with_the_accepted_values(self):
        self._crew([])
        self._rounds(draft={"green": {"to": "editor", "who": "crewmate"}})
        card = {"title": "x", "body": "round=review", "assignee": "exec", "board": "default"}
        out = crew.handle_command("rules pay test " + self._card_file(card) + " refuse")
        self.assertIn("round-known", out)
        self.assertIn("accepted: draft", out)

    def test_round_is_required_only_when_the_crew_says_so(self):
        self._crew([])
        card = {"title": "x", "body": "no round here", "assignee": "exec", "board": "default"}
        path = self._card_file(card)
        self._rounds(require=False, draft={})
        self.assertIn("would be created", crew.handle_command("rules pay test " + path + " create"))
        self._rounds(require=True, draft={})
        self.assertIn("round-known", crew.handle_command("rules pay test " + path + " refuse"))

    def test_a_crew_without_a_round_table_is_untouched(self):
        self._crew([])
        card = {"title": "x", "body": "no round here", "assignee": "exec", "board": "default"}
        out = crew.handle_command("rules pay test " + self._card_file(card) + " create")
        self.assertIn("would be created", out)

    def test_completed_card_states_both_exits(self):
        self._rounds(draft={"artifact": "post.md",
                            "green": {"to": "editor", "who": "crewmate"},
                            "red": {"to": "author"}})
        text = crew.round_exits("pay", {"round": "draft"})
        self.assertIn("round=draft", text)
        self.assertIn("green → editor (crewmate)", text)
        self.assertIn("red → author", text)
        self.assertIn("artifact of this round: post.md", text)

    def test_rounds_check_reports_a_missing_exit(self):
        self._crew([])
        home = crew.crew_home("pay")
        home.mkdir(parents=True, exist_ok=True)
        (home / "rounds.json").write_text(json.dumps({"rounds": [
            {"round": "draft", "artifact": "post.md", "green": {"to": "editor"}}]}))
        out = crew.handle_command("rounds pay check")
        self.assertIn("INVALID", out)
        self.assertIn("'red' is missing", out)

    def test_rounds_check_reports_an_unknown_key_and_a_duplicate(self):
        self._crew([])
        home = crew.crew_home("pay")
        home.mkdir(parents=True, exist_ok=True)
        (home / "rounds.json").write_text(json.dumps({"rounds": [
            {"round": "draft", "artifact": "a", "green": {"to": "x"}, "red": {"to": "y"},
             "owner": "jimmy"},
            {"round": "draft", "artifact": "b", "green": {"to": "x"}, "red": {"to": "y"}}]}))
        out = crew.handle_command("rounds pay check")
        self.assertIn("unknown key 'owner'", out)
        self.assertIn("declared twice", out)

    def test_rounds_check_says_ok_for_a_good_table(self):
        self._crew([])
        self._rounds(draft={"artifact": "post.md", "green": {"to": "editor"},
                            "red": {"to": "author"}})
        self.assertIn("rounds file ok — 1 stage(s)", crew.handle_command("rounds pay check"))

    def test_rounds_check_without_a_table_is_not_an_error(self):
        self._crew([])
        self.assertIn("Not an error", crew.handle_command("rounds pay check"))

    def test_rounds_command_lists_the_table(self):
        self._crew([])
        self._rounds(draft={"artifact": "post.md", "green": {"to": "editor"}})
        out = crew.handle_command("rounds pay")
        self.assertIn("1 stage(s), round= required", out)
        self.assertIn("draft", out)
        self.assertIn("green → editor", out)

    def test_batch_board_lists_every_card_and_its_verdict(self):
        self._crew([self._rule()])
        self._board_db(max_runtime_seconds=0)
        out = crew.handle_command("rules pay test --board default")
        self.assertIn("t_1", out)
        self.assertIn("REFUSED: runtime-required", out)
        self.assertIn("1 card(s) checked, 1 would be refused", out)

    def test_batch_summary_is_one_line_per_card(self):
        self._crew([self._rule()])
        self._board_db(max_runtime_seconds=0)
        out = crew.handle_command("rules pay test --board default --summary")
        lines = [l for l in out.splitlines() if l.strip().startswith("t_")]
        self.assertEqual(len(lines), 1)
        self.assertIn("runtime-required", lines[0])
        self.assertNotIn("must be >=", out)  # no per-problem detail

    def test_batch_blocked_only_looks_at_blocked(self):
        self._crew([self._rule()])
        self._board_db(max_runtime_seconds=0)     # status ready
        self.assertIn("0 card(s) checked", crew.handle_command("rules pay test --blocked"))

    def test_batch_board_without_cards_says_zero(self):
        self._crew([self._rule()])
        self.assertIn("0 card(s) checked", crew.handle_command("rules pay test --board nope"))

    def test_test_accepts_a_real_card_from_the_board(self):
        """A card the author invented carries the author's blind spots; the board's does not."""
        self._crew([self._rule()])
        self._board_db(max_runtime_seconds=0)
        out = crew.handle_command("rules pay test t_1")
        self.assertIn("rule 'runtime-required'", out)
        self.assertIn("max_runtime_seconds is 0", out)

    def test_test_on_an_unknown_card_says_so(self):
        self._crew([self._rule()])
        self.assertIn("no card t_nope", crew.handle_command("rules pay test t_nope"))

    def test_test_flags_a_wrong_expectation(self):
        self._crew([self._rule()])
        card = self.root / "c.json"
        card.write_text(json.dumps({"board": "default", "assignee": "exec",
                                    "max_runtime_seconds": 7200}))
        self.assertIn("WRONG EXPECTATION", crew.handle_command(f"rules pay test {card} refuse"))
        self.assertIn("would be created", crew.handle_command(f"rules pay test {card} create"))

    def test_rules_listing_names_the_file_and_order(self):
        self._crew([self._rule()])
        out = crew.handle_command("rules pay")
        self.assertIn(str(self.rules), out)
        self.assertIn("1. runtime-required", out)



    # --- bundles: export and import

    def _packed_crew(self):
        """A crew with everything that travels: rules, rounds and the script a rule calls."""
        name = "payments"
        store = {name: {"profiles": ["worker", "reviewer"], "boards": ["default"]}}
        crew.save(store)
        store = crew.load()
        store[name]["can_call"] = {"worker": ["reviewer"]}
        store[name]["return"] = {"mode": "card", "to": "worker"}
        store[name]["workers"] = ["reviewer"]
        crew.save(store)
        home = crew.crew_home(name)
        home.mkdir(parents=True, exist_ok=True)
        (home / "rules.json").write_text(json.dumps({"rules": [
            {"id": "kind-required", "assert": [{"body": "contains", "text": "kind="}],
             "because": "a card says what it is", "fix": "add kind="},
            {"id": "reviewer-says-what", "scope": {"assignee": "reviewer"},
             "assert": [{"body": "contains", "text": "round="}], "because": "the reviewer needs a stage"},
        ]}))
        (home / "rounds.json").write_text(json.dumps({"require_round": True, "rounds": [
            {"round": "review", "artifact": "REVIEW.md",
             "green": {"to": "owner"}, "red": {"to": "author"}}]}))
        (home / "check.sh").write_text("#!/bin/sh\nexit 0\n")
        (home / "rules.json").write_text(json.dumps({"rules": [
            {"id": "kind-required", "assert": [{"body": "contains", "text": "kind="}],
             "because": "a card says what it is", "fix": "add kind="},
            {"id": "reviewer-says-what", "scope": {"assignee": "reviewer"},
             "assert": [{"body": "contains", "text": "round="}], "because": "the reviewer needs a stage"},
            {"id": "scripted", "external": {"cmd": "./check.sh", "cwd": "crew_home", "timeout_seconds": 5},
             "because": "the crew's own script"},
        ]}))
        return name

    def test_export_then_import_brings_the_crew_back(self):
        name = self._packed_crew()
        out = Path(self.tmp.name) / "bundles"
        said = crew.handle_command(f"export {name} --to {out}")
        self.assertIn("exported", said)
        bundle = out / name
        for entry in ("bundle.json", "crew.json", "rules.json", "rounds.json", "check.sh"):
            self.assertTrue((bundle / entry).is_file(), entry)
        crew.save({})
        (crew.crew_home(name) / "rules.json").unlink()
        (crew.crew_home(name) / "rounds.json").unlink()
        said = crew.handle_command(f"import {bundle}")
        self.assertIn("imported", said)
        back = crew.load()[name]
        self.assertEqual(back["profiles"], ["worker", "reviewer"])
        self.assertEqual(back["can_call"], {"worker": ["reviewer"]})
        self.assertEqual(back["return"], {"mode": "card", "to": "worker"})
        self.assertEqual(back["workers"], ["reviewer"])
        home = crew.crew_home(name)
        self.assertEqual(len(json.loads((home / "rules.json").read_text())["rules"]), 3)
        self.assertTrue((home / "rounds.json").is_file())
        self.assertTrue((home / "check.sh").is_file())

    def test_import_refuses_a_board_that_belongs_to_another_crew(self):
        name = self._packed_crew()
        out = Path(self.tmp.name) / "bundles"
        crew.handle_command(f"export {name} --to {out}")
        crew.save({"other": {"profiles": ["x"], "boards": ["default"]}})
        said = crew.handle_command(f"import {out / name} --into {name} --force")
        self.assertIn("REFUSED", said)
        self.assertIn("already belongs to crew 'other'", said)

    def test_import_refuses_an_existing_crew_without_force(self):
        name = self._packed_crew()
        out = Path(self.tmp.name) / "bundles"
        crew.handle_command(f"export {name} --to {out}")
        said = crew.handle_command(f"import {out / name}")
        self.assertIn("REFUSED", said)
        self.assertIn("--force", said)

    def test_import_refuses_invalid_rules_before_writing(self):
        name = self._packed_crew()
        out = Path(self.tmp.name) / "bundles"
        crew.handle_command(f"export {name} --to {out}")
        (out / name / "rules.json").write_text(json.dumps({"rules": [{"assert": {}}]}))
        crew.save({})
        said = crew.handle_command(f"import {out / name}")
        self.assertIn("REFUSED", said)
        self.assertIn("no id", said)
        self.assertEqual(crew.load(), {})

    def test_bundle_in_another_format_is_refused_with_the_reason(self):
        target = Path(self.tmp.name) / "x"
        target.mkdir()
        (target / "bundle.json").write_text(json.dumps({"format": "nope", "version": 1}))
        said = crew.handle_command(f"import {target}")
        self.assertIn("REFUSED", said)
        self.assertIn("format is 'nope'", said)

    def test_a_member_bundle_carries_its_edges_and_its_rules(self):
        name = self._packed_crew()
        out = Path(self.tmp.name) / "bundles"
        said = crew.handle_command(f"export {name} reviewer --to {out}")
        self.assertIn("exported", said)
        member = json.loads((out / f"{name}-reviewer" / "member.json").read_text())
        self.assertEqual(member["profile"], "reviewer")
        self.assertTrue(member["worker"])
        self.assertEqual(member["can_call"], {"worker": ["reviewer"]})
        rules = json.loads((out / f"{name}-reviewer" / "rules.json").read_text())["rules"]
        self.assertEqual([r["id"] for r in rules], ["reviewer-says-what"])

    def test_importing_a_member_adds_it_to_an_existing_crew(self):
        name = self._packed_crew()
        out = Path(self.tmp.name) / "bundles"
        crew.handle_command(f"export {name} reviewer --to {out}")
        crew.save({name: {"profiles": ["worker"], "boards": ["default"]}})
        said = crew.handle_command(f"import {out / f'{name}-reviewer'} --into {name}")
        self.assertIn("added", said)
        store = crew.load()[name]
        self.assertEqual(store["profiles"], ["worker", "reviewer"])
        self.assertEqual(store["workers"], ["reviewer"])

    def test_export_without_a_destination_names_the_way_out(self):
        name = self._packed_crew()
        said = crew.handle_command(f"export {name}")
        self.assertIn("--to", said)
        self.assertIn("--push", said)

    def test_source_is_declared_read_and_cleared(self):
        said = crew.handle_command("source")
        self.assertIn("no source declared", said)
        crew.handle_command("source https://github.com/org/crews --branch main")
        said = crew.handle_command("source")
        self.assertIn("https://github.com/org/crews", said)
        self.assertIn("main", said)
        crew.handle_command("source off")
        self.assertIn("no source declared", crew.handle_command("source"))

    def test_source_refuses_something_that_is_not_a_url(self):
        said = crew.handle_command("source ./local-dir")
        self.assertIn("does not look like a git URL", said)

    def test_push_and_pull_through_a_real_repository(self):
        """The whole promise: export pushes, a fresh machine pulls and imports."""
        name = self._packed_crew()
        remote = Path(self.tmp.name) / "remote.git"
        seed = Path(self.tmp.name) / "seed"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True)
        for key, value in (("user.name", "t"), ("user.email", "t@localhost")):
            subprocess.run(["git", "-C", str(seed), "config", key, value], check=True)
        (seed / "README.md").write_text("bundles\n")
        subprocess.run(["git", "-C", str(seed), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(seed), "commit", "-qm", "start"], check=True)
        subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "HEAD:main"], check=True)

        crew.handle_command(f"source file://{remote} --branch main")
        identity = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@localhost",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@localhost"}
        with mock.patch.dict(os.environ, identity):
            said = crew.handle_command(f"export {name} --push")
        self.assertIn("pushed", said, said)

        # a second machine: same plugin, empty store, its own data home
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        with mock.patch.dict(os.environ, {"HERMES_CREW_FILE": str(other / "crews.json"),
                                          "HERMES_REAL_HOME": str(other)}):
            crew.save({})
            # the source is declared per machine, so the second one declares it too
            crew.handle_command(f"source file://{remote} --branch main")
            said = crew.handle_command(f"import --pull {name}")
            self.assertIn("imported", said, said)
            self.assertEqual(crew.load()[name]["profiles"], ["worker", "reviewer"])
            self.assertTrue((crew.crew_home(name) / "rules.json").is_file())

    def test_export_to_a_file_path_says_where_it_went(self):
        name = self._packed_crew()
        out = Path(self.tmp.name) / "b"
        said = crew.handle_command(f"export {name} --to {out}")
        self.assertIn(str(out / name), said)
        self.assertIn("import it anywhere", said)



    # --- the token is the caller's, and it is used per action

    def test_a_token_rides_only_the_command_that_needs_it(self):
        url = "https://github.com/org/crews.git"
        self.assertEqual(crew.authenticated(url, "abc123"),
                         "https://x-access-token:abc123@github.com/org/crews.git")
        self.assertEqual(crew.authenticated(url, ""), url)
        self.assertEqual(crew.authenticated("file:///tmp/x.git", "abc123"), "file:///tmp/x.git")

    def test_what_the_plugin_prints_never_carries_the_token(self):
        said = crew.redact("fatal: https://x-access-token:abc123@github.com/x", "abc123")
        self.assertNotIn("abc123", said)
        self.assertIn("***", said)

    def test_a_failed_push_names_the_permission_that_action_needs(self):
        said = crew.git_error("push", "remote: Permission denied", "")
        self.assertIn("write access", said)
        self.assertIn("Permission denied", said)
        said = crew.git_error("pull", "remote: Repository not found", "")
        self.assertIn("read access", said)

    def test_the_source_takes_a_named_token_and_shows_whether_it_is_set(self):
        said = crew.handle_command("source https://github.com/org/crews --token-env CREWS_TOKEN")
        self.assertIn("CREWS_TOKEN", said)
        self.assertIn("NOT set", said)
        with mock.patch.dict(os.environ, {"CREWS_TOKEN": "secret-value"}):
            said = crew.handle_command("source")
            self.assertIn("(set)", said)
            self.assertNotIn("secret-value", said)
            self.assertEqual(crew.token_for(crew.load_source()), "secret-value")

    def test_the_source_can_store_a_token_without_printing_it(self):
        crew.handle_command("source https://github.com/org/crews --token tok-xyz")
        said = crew.handle_command("source")
        self.assertNotIn("tok-xyz", said)
        self.assertIn("0600", said)
        self.assertEqual(crew.token_for(crew.load_source()), "tok-xyz")

    def test_a_named_token_wins_over_a_stored_one(self):
        crew.handle_command("source https://github.com/org/crews --token stored --token-env T")
        with mock.patch.dict(os.environ, {"T": "fromenv"}):
            self.assertEqual(crew.token_for(crew.load_source()), "fromenv")
        self.assertEqual(crew.token_for(crew.load_source()), "stored")

    def test_the_token_never_lands_in_the_clone_remote(self):
        name = self._packed_crew()
        remote = Path(self.tmp.name) / "remote.git"
        seed = Path(self.tmp.name) / "seed"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True)
        for key, value in (("user.name", "t"), ("user.email", "t@localhost")):
            subprocess.run(["git", "-C", str(seed), "config", key, value], check=True)
        (seed / "README.md").write_text("x\n")
        subprocess.run(["git", "-C", str(seed), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(seed), "commit", "-qm", "start"], check=True)
        subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "HEAD:main"], check=True)
        crew.handle_command(f"source file://{remote} --branch main --token sekrit")
        identity = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@localhost",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@localhost"}
        with mock.patch.dict(os.environ, identity):
            said = crew.handle_command(f"export {name} --push")
        self.assertIn("pushed", said, said)
        clone = crew.source_dir(crew.load_source())
        config = (clone / ".git" / "config").read_text()
        self.assertNotIn("sekrit", config)
        # the push went by URL: the tracking ref must be brought up, or status lies "ahead"
        status = subprocess.run(["git", "-C", str(clone), "status", "-sb"],
                                capture_output=True, text=True).stdout
        self.assertNotIn("[ahead", status)



    # --- getting the command wrong says what to type instead

    def test_a_mistyped_crew_is_answered_with_the_closest_name(self):
        self._packed_crew()
        said = crew.handle_command("export payment")
        self.assertIn("did you mean 'payments'?", said)

    def test_a_flag_without_a_value_is_named_not_guessed(self):
        self._packed_crew()
        for command, expected in (
            ("export payments --to", "--to needs a value"),
            ("export payments --to --push", "--to needs a value"),
            ("import x --into", "--into needs a value"),
            ("source https://github.com/o/r --branch", "--branch needs a value"),
            ("source https://github.com/o/r --token-env", "--token-env needs a value"),
        ):
            said = crew.handle_command(command)
            self.assertIn(expected, said, command)
            self.assertIn("usage:", said, command)

    def test_an_unknown_verb_suggests_the_real_one(self):
        for wrong, real in (("expot", "export"), ("inport", "import"), ("sourc", "source")):
            said = crew.handle_command(f"{wrong} x")
            self.assertIn(f"did you mean '{real}'?", said)



    # --- gh, when the machine is signed in with it

    def _fake_gh(self, body: str) -> str:
        binary = Path(self.tmp.name) / "bin"
        binary.mkdir(exist_ok=True)
        script = binary / "gh"
        script.write_text("#!/bin/sh\n" + body)
        script.chmod(0o755)
        return str(binary)

    def test_gh_is_used_when_nothing_else_is_declared(self):
        path = self._fake_gh("echo tok-from-gh\n")
        with mock.patch.dict(os.environ, {"PATH": path + os.pathsep + os.environ.get("PATH", "")}):
            self.assertEqual(crew.gh_token(), "tok-from-gh")
            self.assertEqual(crew.token_for({}), "tok-from-gh")

    def test_a_declared_token_wins_over_gh(self):
        path = self._fake_gh("echo tok-from-gh\n")
        with mock.patch.dict(os.environ, {"PATH": path + os.pathsep + os.environ.get("PATH", "")}):
            self.assertEqual(crew.token_for({"token": "stored"}), "stored")
            with mock.patch.dict(os.environ, {"T": "fromenv"}):
                self.assertEqual(crew.token_for({"token": "stored", "token_env": "T"}), "fromenv")

    def test_a_failing_gh_is_silence_not_an_error(self):
        path = self._fake_gh("echo 'not logged in' >&2\nexit 1\n")
        with mock.patch.dict(os.environ, {"PATH": path + os.pathsep + os.environ.get("PATH", "")}):
            self.assertEqual(crew.gh_token(), "")
            self.assertEqual(crew.token_for({}), "")

    def test_no_gh_on_the_machine_is_not_a_crash(self):
        with mock.patch.dict(os.environ, {"PATH": str(Path(self.tmp.name) / "empty-bin")}):
            self.assertEqual(crew.gh_token(), "")

    def test_the_clone_never_keeps_the_token_from_the_url_it_cloned(self):
        calls = []

        def fake_git(args, cwd, timeout=None):
            calls.append(list(args))
            return (0, "")

        with mock.patch.object(crew, "run_git", fake_git):
            directory, error = crew.ensure_clone({"url": "https://github.com/o/r.git",
                                                  "branch": "main", "token": "sekrit"})
        self.assertEqual(error, "")
        cloned = [c for c in calls if c and c[0] == "clone"]
        self.assertEqual(len(cloned), 1)
        self.assertIn("x-access-token:sekrit@github.com", cloned[0][-2])
        self.assertTrue(any(c[:3] == ["remote", "set-url", "origin"] and c[-1].endswith("o/r.git")
                            and "sekrit" not in c[-1] for c in calls), calls)



    def test_a_fine_grained_token_in_the_crews_files_is_refused(self):
        name = self._packed_crew()
        rules = json.loads((crew.crew_home(name) / "rules.json").read_text())
        rules["rules"][0]["fix"] = "run with github_pat_11ABCDEFG0abcdefghij_KLMNOPQRSTUV"
        (crew.crew_home(name) / "rules.json").write_text(json.dumps(rules))
        said = crew.handle_command(f"export {name} --to {self.tmp.name}/out")
        self.assertIn("REFUSED", said)
        self.assertIn("credential", said)
        self.assertNotIn("github_pat_11ABCDEFG", said)



    def test_check_compares_each_crew_with_its_bundle(self):
        name = self._packed_crew()
        remote = Path(self.tmp.name) / "remote.git"
        seed = Path(self.tmp.name) / "seed"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True)
        for key, value in (("user.name", "t"), ("user.email", "t@localhost")):
            subprocess.run(["git", "-C", str(seed), "config", key, value], check=True)
        (seed / "README.md").write_text("crews\n")
        subprocess.run(["git", "-C", str(seed), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(seed), "commit", "-qm", "start"], check=True)
        subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "HEAD:main"], check=True)

        crew.handle_command(f"source file://{remote} --branch main")
        with mock.patch.dict(os.environ, {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@localhost",
                                          "GIT_COMMITTER_NAME": "t",
                                          "GIT_COMMITTER_EMAIL": "t@localhost"}):
            self.assertIn("pushed", crew.handle_command(f"export {name} --push"))

        # the crew here still matches its bundle
        said = crew.handle_command("check")
        self.assertIn("in sync", said, said)

        # a local change the source does not have
        store = crew.load()
        store[name]["profiles"] = ["worker"]
        crew.save(store)
        said = crew.handle_command("check")
        self.assertIn("differs: profiles differs", said, said)

        # a crew here with no bundle, and a bundle with no crew here
        crew.save({**crew.load(), "local-only": {"profiles": ["x"], "boards": []}})
        target = seed / "from-source"
        target.mkdir()
        (target / "bundle.json").write_text(json.dumps(
            {"format": crew.BUNDLE_FORMAT, "version": crew.BUNDLE_VERSION,
             "kind": "crew", "crew": "from-source"}))
        (target / "crew.json").write_text(json.dumps({"profiles": ["x"], "boards": []}))
        # the plugin pushed a bundle meanwhile: the seed has to catch up before adding to main
        subprocess.run(["git", "-C", str(seed), "pull", "-q", "--ff-only", "origin", "main"], check=True)
        subprocess.run(["git", "-C", str(seed), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(seed), "commit", "-qm", "second"], check=True)
        subprocess.run(["git", "-C", str(seed), "push", "-q", "origin", "HEAD:main"], check=True)
        said = crew.handle_command("check")
        self.assertIn("not in the source", said, said)
        self.assertIn("not imported here", said, said)



    # --- a card that lands in blocked: was it us, or outside the crew?

    def _crew_with_a_rule(self):
        crew.save({"pay": {"profiles": ["exec", "lead"], "boards": ["default"]}})
        home = crew.crew_home("pay")
        home.mkdir(parents=True, exist_ok=True)
        (home / "rules.json").write_text(json.dumps({"rules": [
            {"id": "kind-required", "assert": [{"body": "contains", "text": "kind="}],
             "because": "a card says what it is", "fix": "add kind="},
        ]}))

    def _updated(self, **row):
        calls = []
        real = crew._run_kanban
        crew._run_kanban = lambda argv, what: calls.append(list(argv))
        try:
            self._board_db(status="blocked", **row)
            crew.on_task_updated(task_id="t_1", board="default", changed_fields=["status"])
        finally:
            crew._run_kanban = real
        return calls

    def test_a_blocked_card_a_rule_refuses_names_the_rule(self):
        self._crew_with_a_rule()
        calls = self._updated(body="no header here")
        self.assertTrue(calls, "the thread should carry the reason")
        comment = calls[0][-1]
        self.assertIn("refused by rules: kind-required", comment)
        self.assertIn("add kind=", comment)

    def test_a_blocked_card_no_rule_refuses_says_it_came_from_outside(self):
        self._crew_with_a_rule()
        calls = self._updated(body="kind=fix · round=execute")
        self.assertTrue(calls, calls)
        comment = calls[0][-1]
        self.assertIn("held outside the crew's rules", comment)
        self.assertIn("no rule of 'pay' refuses this card now", comment)
        self.assertNotIn("refused by rules", comment)

    def test_the_boundary_note_is_written_once(self):
        self._crew_with_a_rule()
        self._board_db(status="blocked", body="no header here")
        db = self.root / "kanban.db"
        con = sqlite3.connect(db)
        con.execute("create table task_comments (id integer primary key, task_id text, body text)")
        con.commit()
        con.close()
        calls = []
        real = crew._run_kanban
        crew._run_kanban = lambda argv, what: calls.append(list(argv))
        try:
            crew.on_task_updated(task_id="t_1", board="default", changed_fields=["status"])
            con = sqlite3.connect(db)
            con.execute("insert into task_comments (task_id, body) values (?, ?)",
                        ("t_1", "refused by rules: kind-required"))
            con.commit()
            con.close()
            crew.on_task_updated(task_id="t_1", board="default", changed_fields=["status"])
        finally:
            crew._run_kanban = real
        self.assertEqual(len(calls), 1, calls)



    # --- the body template, and proving it before the card exists

    def _crew_with_template(self, template=None):
        crew.save({"pay": {"profiles": ["exec", "lead"], "boards": ["default"]}})
        home = crew.crew_home("pay")
        home.mkdir(parents=True, exist_ok=True)
        (home / "rules.json").write_text(json.dumps({"rules": [
            {"id": "kind-required", "assert": [{"body": "contains", "text": "kind="}],
             "because": "a card says what it is", "fix": "add kind="},
        ]}))
        (home / "rounds.json").write_text(json.dumps({"require_round": True, "rounds": [
            {"round": "execute", "artifact": "SUMMARY.md",
             "green": {"to": "reviewer"}, "red": {"to": "author"}}]}))
        if template is not None:
            (home / "card.md").write_text(template)

    def test_the_template_is_filled_with_what_the_plugin_knows(self):
        self._crew_with_template(
            "kind={{kind}} · round={{round}} · base={{base}}\n---\n{{artifact}}\n")
        said = crew.handle_command("card pay --round execute --kind phase --base abc1234 "
                                   "--assignee exec --board default")
        self.assertIn("from the crew's own template", said)
        self.assertIn("kind=phase · round=execute · base=abc1234", said)
        self.assertIn("SUMMARY.md", said)

    def test_an_unknown_placeholder_is_named(self):
        self._crew_with_template("kind={{kind}} · {{premise}}\n")
        said = crew.handle_command("card pay --round execute --kind phase --base abc")
        self.assertIn("unknown placeholder {{premise}}", said)
        self.assertIn("known: kind, round, artifact, board, assignee, base", said)

    def test_a_placeholder_without_a_value_is_named(self):
        self._crew_with_template("{{artifact}}\n")
        # no --round: the template asks for an artifact the crew has no stage for
        said = crew.handle_command("card pay --kind phase --base abc")
        self.assertIn("{{artifact}} is in the template but has no value", said)

    def test_without_a_template_the_first_line_still_comes(self):
        self._crew_with_template()
        said = crew.handle_command("card pay --round execute")
        self.assertIn("first line of the body", said)

    def test_check_proves_a_body_before_the_card_exists(self):
        self._crew_with_template("kind={{kind}} · round={{round}}\n")
        said = crew.handle_command("card pay --round execute --kind phase --base abc --check")
        self.assertIn("would be created", said)
        self.assertNotIn("REFUSED", said)

    def test_check_refuses_a_body_that_breaks_a_rule(self):
        self._crew_with_template("nothing useful here\n")
        said = crew.handle_command("card pay --round execute --kind phase --base abc --check")
        self.assertIn("would be REFUSED", said)
        self.assertIn("kind-required", said)
        self.assertIn("add kind=", said)

    # --- retention, on demand

    def _board_with_done(self, ages_days):
        board = self.root / "kanban" / "boards" / "default"
        board.mkdir(parents=True, exist_ok=True)
        (board / "board.json").write_text(json.dumps({"slug": "default", "name": "d"}))
        con = sqlite3.connect(self.root / "kanban.db")
        con.execute("create table tasks (id text primary key, title text, body text, assignee text,"
                    " created_by text, workspace_kind text, workspace_path text, branch_name text,"
                    " max_runtime_seconds int, skills text, status text, created_at int,"
                    " completed_at int)")
        now = int(__import__("time").time())
        for index, age in enumerate(ages_days):
            con.execute("insert into tasks (id, title, body, status, created_at, completed_at)"
                        " values (?, 't', 'b', 'done', ?, ?)",
                        (f"t_{index}", now - age * 86400, now - age * 86400))
        con.commit()
        con.close()

    def test_archive_dry_run_counts_what_it_would_move(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        self._board_with_done([1, 20, 40])
        said = crew.handle_command("archive --older-than 14 --dry-run")
        self.assertIn("would archive 2 card(s) older than 14 day(s)", said)
        self.assertIn("default: 2 card(s)", said)

    def test_archive_asks_for_the_window(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        said = crew.handle_command("archive")
        self.assertIn("--older-than", said)
        self.assertIn("usage:", said)

    def test_archive_with_nothing_old_says_so(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        self._board_with_done([1, 2])
        said = crew.handle_command("archive --older-than 14 --dry-run")
        self.assertIn("nothing to archive", said)



    def test_a_dry_run_never_needs_a_decision(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        home = crew.crew_home("pay"); home.mkdir(parents=True, exist_ok=True)
        (home / "rules.json").write_text(json.dumps({"rules": []}))
        crew.handle_command(f"export pay --to {self.root / 'bundles'}")
        target = self.root / "bundles" / "pay" / "rules.json"
        target.write_text('{"rules": [{"id": "kept"}]}')
        said = crew.handle_command(f"export pay --to {self.root / 'bundles'} --dry-run")
        self.assertNotIn("REFUSED", said)
        self.assertIn("would", said.lower())
        self.assertIn("kept", target.read_text())

    def test_a_rehearsal_right_after_an_export_finds_nothing(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        home = crew.crew_home("pay"); home.mkdir(parents=True, exist_ok=True)
        (home / "rules.json").write_text(json.dumps({"rules": []}))
        target = self.root / "bundles"
        crew.handle_command(f"export pay --to {target}")
        said = crew.handle_command(f"export pay --to {target} --dry-run")
        self.assertIn("nothing would change", said, said)

    def test_export_refuses_to_overwrite_a_bundle_without_force(self):
        crew.save({"pay": {"profiles": ["exec"], "boards": ["default"]}})
        home = crew.crew_home("pay"); home.mkdir(parents=True, exist_ok=True)
        (home / "rules.json").write_text(json.dumps({"rules": []}))
        first = crew.handle_command(f"export pay --to {self.root / 'bundles'}")
        self.assertNotIn("REFUSED", first)
        target = self.root / "bundles" / "pay" / "rules.json"
        target.write_text('{"rules": [{"id": "local-edit"}]}')
        said = crew.handle_command(f"export pay --to {self.root / 'bundles'}")
        self.assertIn("REFUSED", said)
        self.assertIn("--force", said)
        self.assertIn("local-edit", target.read_text())
        crew.handle_command(f"export pay --to {self.root / 'bundles'} --force")
        self.assertNotIn("local-edit", target.read_text())

if __name__ == "__main__":
    unittest.main()
