"""Crew enforcement, tested without Hermes: the store, the guard and the slash command.

Run: python3 -m unittest discover -s tests -v
"""
import importlib.util
import os
import sys
import tempfile
import unittest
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

    def tearDown(self):
        os.environ.pop("HERMES_CREW_FILE", None)
        self.tmp.cleanup()

    def _crew(self, name="payments", profiles=("jimmy", "reviewer"), boards=("default",)):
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
        crew.guard_tool_call("kanban_create", {"assignee": "jimmy", "board": "default"})

    def test_outside_the_crew_is_refused(self):
        self._crew()
        with self.assertRaises(PermissionError) as ctx:
            crew.guard_tool_call("kanban_create", {"assignee": "outsider", "board": "default"})
        self.assertIn("not in it", str(ctx.exception))
        self.assertIn("reviewer", str(ctx.exception))  # names who IS allowed

    def test_board_without_a_crew_is_free(self):
        self._crew(boards=("default",))
        crew.guard_tool_call("kanban_create", {"assignee": "outsider", "board": "matt"})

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
            crew.guard_tool_call("kanban_create", {"assignee": "jimmy"})
        self.assertIn("board is required", str(ctx.exception))

    def test_missing_board_lists_boards_by_crew(self):
        self._crew(boards=("default",))
        with self.assertRaises(PermissionError) as ctx:
            crew.guard_tool_call("kanban_create", {"assignee": "jimmy"})
        self.assertIn("payments: default", str(ctx.exception))

    def test_env_board_is_a_real_context_not_a_default(self):
        self._crew()
        os.environ["HERMES_KANBAN_BOARD"] = "default"
        try:
            crew.guard_tool_call("kanban_create", {"assignee": "jimmy"})  # allowed
            with self.assertRaises(PermissionError):
                crew.guard_tool_call("kanban_create", {"assignee": "outsider"})
        finally:
            os.environ.pop("HERMES_KANBAN_BOARD", None)

    def test_board_falls_back_to_env(self):
        self._crew()
        os.environ["HERMES_KANBAN_BOARD"] = "default"
        try:
            with self.assertRaises(PermissionError):
                crew.guard_tool_call("kanban_create", {"assignee": "outsider"})
        finally:
            os.environ.pop("HERMES_KANBAN_BOARD", None)

    # --- the claim observer

    def test_claim_from_outside_blocks_the_card(self):
        self._crew()
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return None

        real = crew.subprocess.run
        crew.subprocess.run = fake_run
        try:
            crew.block_violating_claim(task_id="t_1", profile_name="outsider", board="default")
        finally:
            crew.subprocess.run = real
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:5], ["hermes", "kanban", "--board", "default", "block"])
        self.assertIn("t_1", calls[0])

    def test_claim_inside_the_crew_does_nothing(self):
        self._crew()
        calls = []
        real = crew.subprocess.run
        crew.subprocess.run = lambda *a, **k: calls.append(a)
        try:
            crew.block_violating_claim(task_id="t_2", profile_name="jimmy", board="default")
        finally:
            crew.subprocess.run = real
        self.assertEqual(calls, [])

    # --- the slash command

    def test_command_lifecycle(self):
        self.assertIn("nenhuma crew", crew.handle_command("list"))
        self.assertIn("criada", crew.handle_command("new payments"))
        self.assertIn("profiles = ['jimmy']", crew.handle_command("profiles payments jimmy"))
        self.assertIn("boards = ['default']", crew.handle_command("boards payments default"))
        self.assertIn("jimmy", crew.handle_command("list"))
        self.assertIn("removida", crew.handle_command("rm payments"))
        self.assertEqual(crew.load(), {})


if __name__ == "__main__":
    unittest.main()
