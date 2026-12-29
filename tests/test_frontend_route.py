"""The pane tools after their terminal was replaced by a new one."""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from kilix_tui import frontend_route, kitty_rc  # noqa: E402

_spec = importlib.util.spec_from_file_location("switcher_route_test", ROOT / "tools/switcher/main.py")
switcher = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = switcher
_spec.loader.exec_module(switcher)

NEW = {"KITTY_PID": "20", "KITTY_WINDOW_ID": "4", "KITTY_LISTEN_ON": "unix:@kilix-20",
       "KITTY_PUBLIC_KEY": "1:a=b==", "KILIX_RC_PASSWORD_FILE": "/new pass=word"}
LISTING = json.dumps([{"id": 1, "tabs": [{"id": 1, "windows": [
    {"id": 4, "title": "mine"}, {"id": 34, "title": "theirs"}]}]}])


class RouteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        (self.home / "config").mkdir()
        password = self.home / "password"
        password.write_text("fixture")
        self.kitten = self.home / "kitten"
        # Answers with its own address, so a test sees which terminal it asked.
        self.kitten.write_text(
            "#!" + sys.executable + "\nimport os, sys\n"
            "open(os.environ['CALLS'], 'a').write(os.environ['KITTY_LISTEN_ON'] + ' ' + "
            "' '.join(sys.argv[4:]) + '\\n')\n"
            "sys.exit('refused') if os.environ['KITTY_LISTEN_ON'] != 'unix:@kilix-20' else None\n"
            f"print({LISTING!r} if 'ls' in sys.argv else '9')\n")
        self.kitten.chmod(0o700)
        exited = subprocess.Popen(["/bin/true"])
        exited.wait()
        self.pid = str(exited.pid)
        self.old = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "KILIX_HOME": str(self.home),
                    "CALLS": str(self.home / "calls"), "KILIX_KITTEN": str(self.kitten),
                    "KITTY_PID": self.pid, "KITTY_WINDOW_ID": "34",
                    "KITTY_LISTEN_ON": f"unix:@kilix-{self.pid}", "KITTY_PUBLIC_KEY": "1:old",
                    "KILIX_RC_PASSWORD_FILE": str(password),
                    "XDG_RUNTIME_DIR": str(self.home), "KITTY_PTY_BROKER_SESSION": "a" * 32}
        self.new = {**NEW, "KILIX_RC_PASSWORD_FILE": str(password)}
        patch = mock.patch.dict(os.environ, self.old, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.forget()
        self.addCleanup(self.forget)
        patch = mock.patch.object(frontend_route, "_running", side_effect=NEW["KITTY_PID"].__eq__)
        patch.start()
        self.addCleanup(patch.stop)

    def forget(self):
        """The state of a process that has just started."""
        frontend_route._asked.clear()
        frontend_route._replaced = frontend_route._settled = False
        kitty_rc._listed = ""

    def command(self, *argv, **environment):
        """One kilix-panes command, in a process that still has the old route."""
        self.forget()
        os.environ.update({**self.old, **environment})
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            status = switcher.main(list(argv))
        return status, errors.getvalue()

    def sent(self):
        path = self.home / "calls"
        calls = path.read_text().splitlines() if path.exists() else []
        return [call.split(" ", 1)[1] for call in calls if not call.endswith(" ls")]

    def helper(self, source):
        (self.home / "config/frontend_route.py").write_text(
            "open(%r, 'a').write('x')\n" % str(self.home / "asked") + source)

    def answers(self, values=None):
        lines = "\n".join(f"{k}={v}" for k, v in (values or self.new).items())
        self.helper(f"print({lines!r})")

    def asked(self):
        path = self.home / "asked"
        return len(path.read_text()) if path.exists() else 0

    def route(self):
        return {name: os.environ.get(name) for name in frontend_route.ROUTE}

    def test_the_listing_comes_from_the_new_terminal_and_knows_this_pane(self):
        self.answers()
        os.environ["KILIX_RC_PASSWORD"] = "the old terminal's"
        tree = kitty_rc.tree()
        self.assertEqual(kitty_rc.self_pane_id(), 4)
        self.assertEqual(tree.home_page(), tree.page_of(4))
        self.assertEqual(self.route(), self.new)
        self.assertNotIn("KILIX_RC_PASSWORD", os.environ)
        kitty_rc.tree()
        self.assertEqual(self.asked(), 1)

    def test_a_new_tab_opens_in_the_new_terminal(self):
        self.answers()
        self.assertEqual(kitty_rc.launch_tab(["/bin/true"], title="t"), 9)

    def test_a_number_from_an_old_listing_never_reaches_the_new_terminal(self):
        self.answers()
        for command in (lambda: kitty_rc.close_pane(4), lambda: kitty_rc.close_page(1),
                        lambda: kitty_rc.focus_pane(4), lambda: kitty_rc.rename_page(1, "x"),
                        lambda: kitty_rc.launch_pane(["/bin/true"], page_id=1),
                        lambda: kitty_rc.send_text(kitty_rc.Pane(id=4), "x")):
            with self.assertRaises(kitty_rc.Unavailable):
                command()
        self.assertEqual(self.asked(), 0)
        self.assertNotIn("kilix-20", (self.home / "calls").read_text()
                         if (self.home / "calls").exists() else "")

    def test_a_remembered_number_is_refused_until_the_panes_are_listed(self):
        # Pane 34 was the caller's neighbour. Now it is somebody else's pane.
        self.answers()
        commands = (["close", "34"], ["close", "34", "--page"], ["focus", "34"], ["dump", "34"],
                    ["send", "34", "text"], ["wait", "34", "--for", "idle", "--timeout", "0"])
        for argv in commands:
            with self.subTest(argv=argv):
                status, errors = self.command(*argv)
                self.assertEqual(status, 1)
                self.assertIn("List the panes", errors)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.command("close", "theirs"), (0, ""))      # a title is not a number
        # A program that listed them for its own use showed them to nobody.
        self.assertEqual(self.command("list", KILIX_PANES_UNSEEN="1"), (0, ""))
        del os.environ["KILIX_PANES_UNSEEN"]
        self.assertEqual(self.command("focus", "34")[0], 1)
        self.assertEqual(self.command("list"), (0, ""))
        self.assertEqual(self.command("focus", "34"), (0, ""))
        self.assertEqual(self.sent(), ["close-window --match id:34", "focus-window --match id:34"])
        # Another pane has not listed them, and a further restart counts again.
        self.assertEqual(self.command("focus", "34", KITTY_PTY_BROKER_SESSION="b" * 32)[0], 1)
        self.answers({**self.new, "KITTY_PUBLIC_KEY": "1:next"})
        self.assertEqual(self.command("focus", "34")[0], 1)
        self.assertEqual(len(self.sent()), 2)

    def test_a_number_is_refused_when_the_replacement_was_not_found(self):
        # A program that this one runs can still find it, and reach that pane.
        self.helper("")
        frontend_route.refresh()
        self.assertEqual(frontend_route.number_refused(), frontend_route.UNFOLLOWED)
        self.helper("import sys\nprint('run codex --no-daemon', file=sys.stderr)\nsys.exit(3)")
        with mock.patch.object(frontend_route, "RETRY", 0):
            frontend_route.refresh()
        self.assertEqual(frontend_route.number_refused(), "run codex --no-daemon")
        # A connector that was started without the names: its parent has them.
        ask = (f"import sys; sys.path.insert(0, {str(ROOT / 'src')!r}); "
               "from kilix_tui import frontend_route as r; print(r.number_refused())")
        start = ("import os, subprocess, sys; subprocess.run([sys.executable, '-B', '-c', sys.argv[1]], "
                 "env={'PATH': os.environ['PATH']})")
        for names, refused in ((self.old, frontend_route.UNFOLLOWED),
                               ({"PATH": self.old["PATH"]}, "")):
            done = subprocess.run([sys.executable, "-B", "-c", start, ask], env=names, text=True,
                                  capture_output=True, timeout=30, check=True)
            self.assertEqual((done.stdout.strip(), done.stderr), (refused, ""))

    def test_numbers_work_where_the_terminal_was_not_replaced(self):
        self.old = {**self.old, **self.new}
        with mock.patch.object(frontend_route, "_running", return_value=True):
            self.assertEqual(self.command("focus", "34"), (0, ""))

    def test_numbers_of_an_open_list_do_not_move_to_a_newer_terminal(self):
        # The interactive list keeps its rows while "new page" follows a restart.
        self.answers()
        kitty_rc.tree()
        os.environ.update(self.old)
        kitty_rc.launch_tab(["/bin/true"], title="t")
        before = self.sent()
        kitty_rc._listed = "the exited terminal"
        for command in (lambda: kitty_rc.close_pane(34), lambda: kitty_rc.close_page(1),
                        lambda: kitty_rc.focus_pane(34), lambda: kitty_rc.focus_page(1),
                        lambda: kitty_rc.rename_page(1, "x"), lambda: kitty_rc.pane_text(34),
                        lambda: kitty_rc.launch_pane(["/bin/true"], page_id=1)):
            with self.assertRaisesRegex(kitty_rc.Unavailable, "list them again"):
                command()
        self.assertEqual(self.sent(), before)

    def test_one_command_does_not_go_on_in_a_newer_terminal(self):
        # `new --initial-prompt` polls for the pane that it opened by number.
        self.answers()
        self.assertEqual(self.command("list"), (0, ""))
        os.environ.update(self.old)
        with self.assertRaises(kitty_rc.Unavailable):
            kitty_rc.tree()
        self.assertEqual(self.asked(), 1)

    def test_codex_passes_the_socket_without_the_process_id(self):
        del os.environ["KITTY_PID"]
        self.answers()
        frontend_route.refresh()
        self.assertEqual(self.route(), self.new)

    def test_a_partial_or_failed_answer_changes_nothing(self):
        partial = {k: v for k, v in self.new.items() if k != "KITTY_PUBLIC_KEY"}
        for source in (None, "", "raise SystemExit(1)"):
            with self.subTest(source=source):
                frontend_route._asked.clear()
                self.answers(partial) if source is None else self.helper(source)
                frontend_route.refresh()
                self.assertEqual(self.route(), {n: self.old[n] for n in frontend_route.ROUTE})

    def test_a_refusal_is_the_reason_given_and_is_not_asked_for_every_time(self):
        self.helper("import sys\nprint('run codex --no-daemon', file=sys.stderr)\nsys.exit(3)")
        for _ in range(3):
            with self.assertRaisesRegex(kitty_rc.Unavailable, "exited: run codex --no-daemon"):
                kitty_rc.tree()
        self.assertEqual(self.asked(), 1)

    def test_a_replacement_that_appears_later_is_found(self):
        self.helper("")
        frontend_route.refresh()
        self.answers()
        with mock.patch.object(frontend_route, "RETRY", 0):
            frontend_route.refresh()
        self.assertEqual(self.route(), self.new)

    def test_a_running_terminal_and_an_older_kilix_ask_nothing(self):
        self.answers()
        with mock.patch.object(frontend_route, "_running", return_value=True):
            frontend_route.refresh()
        (self.home / "config/frontend_route.py").unlink()
        frontend_route.refresh()
        self.assertEqual((self.asked(), self.route()["KITTY_WINDOW_ID"]), (0, "34"))


if __name__ == "__main__":
    unittest.main()
