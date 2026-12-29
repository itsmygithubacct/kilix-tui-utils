"""Follow a pane to the terminal that replaced the one it was opened in.

Kilix keeps a pane's programs running while its terminal restarts, and they
keep the exited terminal's socket, window number and public key. Kilix decides
what the current values are (``config/frontend_route.py``, which needs proof
that this process owns its pane); this module only asks, and replaces all five
in ``os.environ`` or none. With a Kilix that has no such helper, nothing
changes.

Window numbers start again with each terminal. Refresh before reading the list
of panes or opening a new tab, never before a command that names a pane from an
earlier list: after a restart that number can belong to another pane. A number
that a person or an agent supplies can be that old, too. ``number_refused`` says
why, until this pane has listed the panes of the terminal it was moved to.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

ROUTE = ("KITTY_PID", "KITTY_WINDOW_ID", "KITTY_LISTEN_ON",
         "KITTY_PUBLIC_KEY", "KILIX_RC_PASSWORD_FILE")
RETRY = 2.0     # seconds between questions while there is no answer yet
RENUMBERED = ("Kilix restarted after this pane opened, and pane numbers started again. "
              "List the panes with 'kilix panes list', then use the new number, or name "
              "the pane by its title.")
UNFOLLOWED = ("The terminal this pane was opened in has exited and its replacement was not "
              "found, so a pane number may be an old one. Use a new tab, or name the pane "
              "by its broker id.")

_PROC = Path("/proc")
_asked: dict[str, tuple[float, str]] = {}
_replaced = False       # this process was moved to a new terminal
_settled = False        # and follows it no further


def _terminal(environment: Mapping[str, str] | None = None) -> str:
    """The inherited terminal's process id; "" when the route does not say.

    Codex hands its tools the socket but not KITTY_PID, and Kilix names the
    socket after the same process.
    """
    values = os.environ if environment is None else environment
    pid = values.get("KITTY_PID", "")
    if not pid:
        named = re.fullmatch(r"unix:@kilix-([0-9]+)", values.get("KITTY_LISTEN_ON", ""))
        pid = named[1] if named else ""
    return pid if pid.isascii() and pid.isdigit() else ""


def _running(pid: str) -> bool:
    try:
        name = os.path.basename(os.readlink(_PROC / pid / "exe"))
    except OSError:
        return False
    return name in ("kitty", "kitty (deleted)")


def _exited() -> bool:
    """Whether the terminal this process was opened in is gone, followed or not.

    A connector may be started without its names. The programs that it runs find
    them in a parent process, so look there too.
    """
    pid, parent = _terminal(), str(os.getppid())
    while not pid and parent not in ("", "0", "1"):
        try:
            entries = (_PROC / parent / "environ").read_bytes().decode("utf-8", "replace")
            status = (_PROC / parent / "status").read_text()
        except OSError:
            break
        values = dict(entry.split("=", 1) for entry in entries.split("\0") if "=" in entry)
        pid = _terminal(values)
        parent = next((line.split()[1] for line in status.splitlines()
                       if line.startswith("PPid:")), "")
    return bool(pid) and not _running(pid)


def _helper() -> Path | None:
    sources = os.environ.get("GPU_TERMINAL_SOURCE_HOME") or os.path.expanduser(
        "~/.local/gpu_terminal/sources")
    homes = [os.environ.get("KILIX_HOME", ""), os.path.join(sources, "kilix")]
    if command := shutil.which("kilix"):
        homes.append(str(Path(command).resolve().parent))
    for home in homes:
        helper = Path(home) / "config/frontend_route.py"
        if os.path.isabs(home) and helper.is_file():
            return helper
    return None


def _note() -> Path | None:
    """Where this pane notes the terminal whose pane numbers it was last shown."""
    session = os.environ.get("KITTY_PTY_BROKER_SESSION", "")
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if not re.fullmatch(r"[0-9a-f]{16,64}", session) or not os.path.isabs(runtime):
        return None
    return Path(runtime) / "kilix-pane-numbers" / session


def numbering() -> str:
    """One terminal's numbers: a socket name can come back, a key does not."""
    return " ".join(os.environ.get(name, "") for name in ("KITTY_LISTEN_ON", "KITTY_PUBLIC_KEY"))


def numbers_shown() -> None:
    """The caller has just been given the current terminal's pane numbers.

    A program that lists the panes for its own use sets KILIX_PANES_UNSEEN:
    whoever holds an old number has not seen that list.
    """
    if os.environ.get("KILIX_PANES_UNSEEN") or (note := _note()) is None:
        return
    try:
        note.parent.mkdir(mode=0o700, exist_ok=True)
        fresh = note.with_name(f"{note.name}.{os.getpid()}")
        fresh.write_text(numbering())
        fresh.replace(note)
    except OSError:
        pass            # the next bare number is refused, and says what to do


def number_refused() -> str:
    """Why a bare pane number may come from a terminal that exited, or "".

    Not being able to follow the terminal is no reason to trust a number: a
    program that this one runs can still reach the replacement.
    """
    if _exited():
        return refused() or UNFOLLOWED
    if not _replaced:
        return ""
    try:
        if (note := _note()) is not None and note.read_text() == numbering():
            return ""
    except OSError:
        pass
    return RENUMBERED


def settle() -> None:
    """Follow the terminal now and never again in this process.

    For a command that runs once: the numbers it finds belong to one terminal,
    and a restart halfway makes it fail instead of naming somebody else's pane.
    """
    global _settled
    refresh()
    _settled = True


def refused() -> str:
    """Why the last refresh of this route was refused, without asking again."""
    return _asked.get(_terminal(), (0.0, ""))[1]


def refresh() -> str:
    """Replace a route whose terminal has exited; return why that was refused.

    Costs one readlink while the terminal is running. "" means that the route
    in ``os.environ`` is the best one known, not that it answers.
    """
    global _replaced
    if not os.environ.get("KITTY_LISTEN_ON"):
        return ""
    if _settled:
        return refused()
    pid = _terminal()
    if not pid or _running(pid):
        return ""
    when, reason = _asked.get(pid, (float("-inf"), ""))
    if time.monotonic() - when < RETRY:
        return reason
    helper = _helper()
    if helper is None:
        return ""
    environment = {**os.environ, "KITTY_PID": pid}
    try:
        done = subprocess.run([sys.executable, "-I", "-B", str(helper)], env=environment,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        done = subprocess.CompletedProcess([], 1, "", str(error))
    values = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
    if done.returncode == 0 and all(values.get(name) for name in ROUTE):
        os.environ.update({name: values[name] for name in ROUTE})
        # A plaintext copy of the old terminal's credential must not win.
        os.environ.pop("KILIX_RC_PASSWORD", None)
        _asked.clear()
        _replaced = True
        return ""
    reason = (done.stderr.strip().splitlines() or [""])[-1] if done.returncode else ""
    _asked[pid] = (time.monotonic(), reason)
    return reason
