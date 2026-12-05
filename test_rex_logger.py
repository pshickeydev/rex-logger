"""rex-logger test suite.

Rex has no test framework and the logger's whole job is to read a live
terminal's screen, so the tests drive a real Rex server: they open a terminal
block running a known command, log it, and assert on the file it wrote.

    python3 -m unittest test_rex_logger -v

Every test creates its own block and closes it afterwards, so the suite leaves
no trace in the session it runs against.
"""

import datetime
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "logger.lua")
WRAPPER = os.path.join(HERE, "rex-logger")

# The block kind the logger reads, and the flavor it opens terminals with.
TERMINAL = "com.superlogical.terminal"
SHELL = "com.superlogical.terminal.shell"


def run_lua(source, timeout=60):
    """Run a Lua snippet against the server and return its stdout."""
    proc = subprocess.run(
        ["rex", "do", "-e", source],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
    )
    return proc.stdout.decode()


def open_block(command, keep_open=False, settle=1.0):
    """Open a terminal block running COMMAND; return its block ID.

    The block is given `settle` seconds to produce its output before this
    returns, because the logger captures whatever the screen holds at the
    moment it is asked. The caller closes it through close_block.
    """
    options = {"command": command}
    if keep_open:
        options["exit"] = {"on_completion": False}
    source = f"""
    local w, err = rex.session.new_window{{
      layout = rex.layout.block{{ flavor = "{SHELL}", options = {lua_table(options)} }},
    }}
    if not w then error(err, 0) end
    rex.sleep({settle})
    print(w.block_ids[1])
    """
    out = run_lua(source).strip()
    if not out.startswith("block:"):
        raise AssertionError(f"could not open a block: {out}")
    return out.splitlines()[-1].strip()


def lua_table(value):
    """Render a Python value as a Lua table literal."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, dict):
        inner = ", ".join(f"{k} = {lua_table(v)}" for k, v in value.items())
        return "{ " + inner + " }"
    return "{ " + ", ".join(lua_table(v) for v in value) + " }"


def close_block(block_id):
    """Close BLOCK_ID itself, and nothing else.

    Closing its *window* would take every block in it with it, including the
    terminal the tests run in, so the block is closed on its own. The session
    is named explicitly because `rex.call` does not fill it in.
    """
    run_lua(f'''
    pcall(rex.call, "block.close",
      {{ block_id = "{block_id}", session_id = rex.session_id }})
    ''')


def run_command(command, args=None, timeout=60):
    """Run one of the logger's commands; return its result and the process."""
    payload = dict(args or {})
    payload["command"] = command
    proc = subprocess.run(
        ["rex", "do", SCRIPT, "--args", json.dumps(payload)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
    )
    out = proc.stdout.decode().strip()
    if not out:
        raise AssertionError(f"{command} wrote nothing: {proc.stderr.decode()}")
    return json.loads(out.splitlines()[-1]), proc


def capture(block_id, args=None, timeout=60):
    """Log BLOCK_ID once and stop; return the result and the process."""
    payload = dict(args or {})
    payload["block"] = block_id
    return run_command("capture", payload, timeout)


def start_process(block_id, args=None, timeout=60):
    """Run `start` on BLOCK_ID in the background; return (Popen, log directory).

    `start` stays alive on a handler for as long as the terminal runs, so its
    log is read while the program is still going. The caller terminates the
    process and closes its block.
    """
    tmp = tempfile.mkdtemp(prefix="rex-logger-start-")
    payload = dict(args or {})
    payload["command"] = "start"
    payload["block"] = block_id
    payload["dir"] = tmp
    proc = subprocess.Popen(
        ["rex", "do", SCRIPT, "--args", json.dumps(payload)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return proc, tmp


def newest_log(directory, timeout=20):
    """The one log in DIRECTORY, once it exists; fail the test if none appears."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        logs = sorted(f for f in os.listdir(directory) if f.endswith(".log"))
        if logs:
            return os.path.join(directory, logs[0])
        time.sleep(0.2)
    raise AssertionError(f"no log appeared in {directory}")


def wait_for(predicate, timeout=20, interval=0.2):
    """Wait for PREDICTABLE to hold; return whether it ever did."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def screen(block_id):
    """What BLOCK_ID's terminal is showing right now, as plain text."""
    out = run_lua(f'''
    local r = rex.block.call("com.superlogical.terminal", "format",
      {{ block_id = "{block_id}", format = "text", trim = true }})
    io.write(r and r.content or "")
    ''')
    return out


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


class CaptureTest(unittest.TestCase):
    """The log holds what the terminal displays, as plain text."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="rex-logger-test-")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def log_for(self, command, args=None, settle=1.0):
        block = open_block(command, keep_open=True, settle=settle)
        try:
            # Write into the class's own directory, not the real log directory:
            # otherwise every run dumps a log (and a 20k-line one) into
            # ~/.local/state/rex-logger/logs.
            payload = dict(args or {})
            payload["dir"] = self.tmp
            result, _ = capture(block, payload)
            return read(result["path"])
        finally:
            close_block(block)

    def test_output_is_logged(self):
        log = self.log_for(["sh", "-c", "printf 'line-one\\nline-two\\n'; sleep 30"])
        self.assertIn("line-one", log)
        self.assertIn("line-two", log)

    def test_large_screen_is_read_in_pieces(self):
        # The server refuses a reply past 1 MiB rather than truncating it, so
        # an unbounded read silently logs nothing on a long-lived terminal.
        # This produces well over that in one screen and asks for all of it.
        log = self.log_for([
            "sh", "-c",
            "for i in $(seq 1 20000); do "
            "printf 'filler-line-%06d-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\\n' $i; done; sleep 30",
        ], settle=3.0)
        self.assertIn("filler-line-000001", log)
        self.assertIn("filler-line-020000", log)

    def test_log_is_bracketed_by_markers(self):
        log = self.log_for(["sh", "-c", "printf 'x\\n'; sleep 30"])
        self.assertIn("--- rex-logger: log started ", log)
        self.assertIn("--- rex-logger: log ended ", log)
        self.assertLess(log.index("log started"), log.index("log ended"))

    def test_log_names_the_block_it_came_from(self):
        block = open_block(["sh", "-c", "printf 'x\\n'; sleep 30"], keep_open=True)
        try:
            result, _ = capture(block, {"dir": self.tmp})
            self.assertIn(result["block_id"], read(result["path"]))
        finally:
            close_block(block)

    def test_escape_sequences_are_not_logged(self):
        # The server renders the screen, so colors and cursor moves never reach
        # the file: this is the property ghostty-logger had to parse for.
        log = self.log_for(
            ["sh", "-c", "printf '\\033[31mred\\033[0m\\n'; sleep 30"])
        self.assertIn("red", log)
        self.assertNotIn("\033[31m", log)

    def test_carriage_return_redraw_keeps_only_what_was_displayed(self):
        # A progress bar overwrites itself; the log keeps the last state, as
        # ghostty-logger's line-based model does.
        log = self.log_for(
            ["sh", "-c", "printf 'p1\\n10\\r50\\r100\\n'; sleep 30"])
        self.assertIn("100", log)

    def test_alt_screen_output_is_skipped(self):
        # Terminator's Logger skips the alternate screen, and so does this:
        # while a full-screen program is up the log says it was skipped.
        log = self.log_for([
            "sh", "-c",
            "printf 'primary-text\\n'; sleep 1; "
            "printf '\\033[?1049h\\033[2J\\033[H" "alt-screen-text\\n'; sleep 30",
        ], settle=2.5)
        self.assertNotIn("alt-screen-text", log)

    def test_alt_screen_output_is_logged_with_the_flag(self):
        # With the flag the full-screen program's output is logged too. The
        # screen was cleared on the way in, so what remains is its own.
        log = self.log_for([
            "sh", "-c",
            "printf 'primary-text\\n'; sleep 1; "
            "printf '\\033[?1049h\\033[2J\\033[H" "alt-screen-text\\n'; sleep 30",
        ], args={"alt_screen": True}, settle=2.5)
        self.assertIn("alt-screen-text", log)


class StartTest(unittest.TestCase):
    """`start` logs a terminal as it runs and ends when its program exits."""

    def test_log_holds_output_and_ends_on_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            # The program outlives the logger's startup, so the handler is
            # armed before `terminal.child_exited` can arrive.
            block = open_block(
                ["sh", "-c", "printf 'start-output\\n'; sleep 4"], settle=0.5)
            try:
                # `start` stays alive on a handler for as long as the terminal
                # runs, so it is started in the background and its log read
                # while the program is still going.
                proc = subprocess.Popen(
                    ["rex", "do", SCRIPT, "--args", json.dumps({
                        "command": "start", "block": block, "dir": tmp})],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                deadline = time.time() + 20
                while time.time() < deadline:
                    logs = [f for f in os.listdir(tmp) if f.endswith(".log")]
                    if logs and "log ended" in read(os.path.join(tmp, logs[0])):
                        break
                    time.sleep(0.5)

                # The recorder must end itself once the log is closed. It
                # carries a `rex.on` handler that cannot be removed, so without
                # an explicit stop the process would linger in `ps` forever.
                exited = wait_for(lambda: proc.poll() is not None, timeout=10)
                self.assertTrue(exited,
                                "the recorder did not exit after its log closed")
                proc.wait(timeout=10)

                logs = [f for f in os.listdir(tmp) if f.endswith(".log")]
                self.assertEqual(len(logs), 1, "expected exactly one log")
                log = read(os.path.join(tmp, logs[0]))
                self.assertIn("start-output", log)
                self.assertIn("log ended", log)
                self.assertIn("exited 0", log)
            finally:
                close_block(block)


class StartContentTest(unittest.TestCase):
    """`start` records what the terminal displays, as it displays it.

    Terminator's Logger appends the terminal's rendered output as the session
    goes on, so a log has to keep up with a screen that changes under it: a
    line appended, a line redrawn in place, or the whole screen cleared.
    """

    def log_while_running(self, command, settle, args=None):
        """Start logging COMMAND, wait `settle` seconds, return the log so far."""
        block = open_block(command, keep_open=True, settle=0.5)
        proc, tmp = start_process(block, args)
        try:
            path = newest_log(tmp)
            time.sleep(settle)
            return read(path)
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            shutil.rmtree(tmp, ignore_errors=True)
            close_block(block)

    def test_a_redrawn_line_is_logged_as_it_now_stands(self):
        # A clock or a progress bar redraws one line at a fixed position, so the
        # screen's length never grows. The frames before the current one are
        # gone from the screen and from the scrollback alike: the server holds
        # only what is rendered, so no logger can recover them. What it can do
        # is keep the log agreeing with the screen, instead of freezing on the
        # first frame a byte cursor happened to stop after.
        block = open_block(
            ["sh", "-c",
             "i=0; while true; do i=$((i+1)); "
             "printf '\\033[Hclock-%04d\\n' $i; sleep 1; done"],
            keep_open=True, settle=0.5)
        proc, tmp = start_process(block)
        try:
            path = newest_log(tmp)
            time.sleep(6)
            log = read(path)
            shown = re.findall(r"clock-(\d{4})", screen(block))
            self.assertTrue(shown, "the terminal showed no frame at all")
            logged = re.findall(r"clock-(\d{4})", log)
            self.assertTrue(logged, "an in-place redraw was never logged at all")
            # The log must show the frame the terminal is showing, not one it
            # stopped tracking seconds ago.
            self.assertEqual(logged[-1], shown[-1],
                             f"the log shows {logged[-1]} while the terminal "
                             f"shows {shown[-1]}")
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            shutil.rmtree(tmp, ignore_errors=True)
            close_block(block)

    def test_output_after_a_clear_is_still_appended(self):
        # `clear` empties the screen, so the buffer the cursor points into is
        # shorter than the log. Content written afterwards has to reach the log
        # anyway; the logger resets its cursor and re-appends from the top.
        log = self.log_while_running(
            ["sh", "-c", "printf 'before-clear\\n'; sleep 2; "
             "printf '\\033[2J\\033[3J'; printf 'after-clear\\n'; sleep 30"],
            settle=5)
        self.assertIn("after-clear", log, "output after a clear never reached the log")

    def test_primary_output_survives_a_full_screen_program(self):
        # A full-screen program draws on the alternate screen, which replaces
        # the primary screen's content while it is up. The program's own output
        # is skipped, as Terminator's Logger skips it, but the shell's output is
        # still owed to the log: it was displayed before the program started.
        with tempfile.TemporaryDirectory() as tmp:
            block = open_block(
                ["sh", "-c",
                 "printf 'phase-one\\n'; sleep 2; "
                 "printf '\\033[?1049h'; printf 'in-the-tui\\n'; sleep 2; "
                 "printf '\\033[?1049l'; printf 'phase-three\\n'; sleep 30"],
                keep_open=True, settle=6)
            try:
                result, _ = capture(block, {"dir": tmp})
                log = read(result["path"])
                self.assertIn("phase-one", log,
                              "the primary screen's output was lost to the alt screen")
                self.assertIn("phase-three", log)
                self.assertNotIn("in-the-tui", log,
                                 "the full-screen program's output was logged anyway")
            finally:
                close_block(block)

    def test_a_cleared_screen_is_said_to_have_lost_content(self):
        # A program that clears the screen on its way in and out destroys the
        # primary screen's content: it is gone from the screen and from the
        # scrollback alike, so no logger can write it. The log has to say so
        # rather than end as though the record were complete. Only `start` sees
        # the transition, so it is the command that has to report it.
        block = open_block(
            ["sh", "-c",
             "printf 'phase-one\\n'; sleep 6; "
             "printf '\\033[?1049h\\033[2J\\033[H'; printf 'in-the-tui\\n'; "
             "sleep 6; "
             "printf '\\033[?1049l\\033[2J\\033[H'; printf 'phase-three\\n'; sleep 30"],
            keep_open=True, settle=0.5)
        proc, tmp = start_process(block)
        try:
            path = newest_log(tmp)
            # Wait on what the log holds, not on a fixed sleep: the phases above
            # are wall-clock, and a loaded server drifts against them. Each phase
            # is long enough for the logger's half-second poll to see it.
            reached = wait_for(lambda: "phase-three" in read(path), timeout=30)
            self.assertTrue(reached, "the log never reached the last phase")
            log = read(path)
            self.assertNotIn("in-the-tui", log,
                             "the full-screen program's output was logged")
            self.assertIn("missing", log,
                          "the log lost content to the full-screen program "
                          "without saying so")
            self.assertIn("phase-one", log)
            self.assertIn("phase-three", log)
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            shutil.rmtree(tmp, ignore_errors=True)
            close_block(block)

    def test_a_changing_line_does_not_repeat_the_ones_below_it(self):
        # A status line above output: the status changes every poll, the output
        # below it does not. Writing everything after the first change would put
        # that output in the log once per poll for as long as the terminal ran.
        block = open_block(
            ["sh", "-c",
             "i=0; while true; do i=$((i+1)); "
             "printf '\\033[Hstatus-%03d\\n' $i; printf 'footer\\n'; sleep 1; done"],
            keep_open=True, settle=0.5)
        proc, tmp = start_process(block)
        try:
            time.sleep(6)
            log = read(newest_log(tmp))
            self.assertEqual(log.count("footer"), 1,
                             f"the line below a changing one was written "
                             f"{log.count('footer')} times")
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            shutil.rmtree(tmp, ignore_errors=True)
            close_block(block)

    def test_a_closed_terminal_ends_its_log(self):
        # The terminal is gone, so its screen cannot be read again and its tail
        # is gone with it. The log has to end there rather than stay open for a
        # block that no longer exists.
        block = open_block(["sh", "-c", "printf 'gone-soon\\n'; sleep 60"],
                           keep_open=True)
        proc, tmp = start_process(block)
        try:
            path = newest_log(tmp)
            # The logger polls twice a second, so let it capture the screen once
            # before the terminal goes: what was displayed has to be in the log
            # even though the screen cannot be read after this.
            wait_for(lambda: "gone-soon" in read(path), timeout=8)
            close_block(block)
            ended = wait_for(lambda: "log ended" in read(path), timeout=8)
            body = read(path)
            self.assertIn("gone-soon", body,
                          "the terminal's output was lost when it closed")
            self.assertTrue(ended, "closing the terminal never ended its log")
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_stopped_log_says_so(self):
        # The end marker carries why the log ended, so a reader can tell a stop
        # from a program exiting. Without a reason it reads `log ended ()`.
        block = open_block(["sh", "-c", "printf 'stopped-log\\n'; sleep 60"],
                           keep_open=True)
        proc, tmp = start_process(block)
        try:
            path = newest_log(tmp)
            run_command("stop", {"block": block, "dir": tmp})
            ended = wait_for(lambda: "log ended" in read(path), timeout=8)
            body = read(path)
            self.assertTrue(ended, "stop did not close the log")
            self.assertNotIn("log ended  ()", body,
                             "the log ended without saying why")
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            shutil.rmtree(tmp, ignore_errors=True)
            close_block(block)


class WatchTest(unittest.TestCase):
    """`watch` logs every terminal in the session, each to its own file."""

    def run_watch(self, tmp, extra=None):
        """Run `watch` into TMP for three seconds; return the process."""
        payload = dict(extra or {})
        payload["command"] = "watch"
        payload["dir"] = tmp
        return subprocess.Popen(
            ["rex", "do", SCRIPT, "--args", json.dumps(payload)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_a_terminal_opening_later_is_logged(self):
        # Terminator's Logger is simply on: a terminal that opens after the
        # logger started is picked up too. Its output has to reach a log.
        tmp = tempfile.mkdtemp(prefix="rex-logger-watch-")
        proc = self.run_watch(tmp)
        try:
            block = open_block(["sh", "-c", "printf 'late-term\\n'; sleep 30"],
                               keep_open=True)
            try:
                time.sleep(3)
                bodies = [read(os.path.join(tmp, name))
                          for name in os.listdir(tmp) if name.endswith(".log")]
                self.assertTrue(
                    any("late-term" in body for body in bodies),
                    "a terminal opened after `watch` started was never logged")
            finally:
                close_block(block)
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_closed_terminal_loses_nothing_and_ends_its_log(self):
        # `format` fails with not_found once the block is gone, so the tail has
        # to be taken on the way out or the log ends a poll short.
        tmp = tempfile.mkdtemp(prefix="rex-logger-watch-")
        block = open_block(["sh", "-c", "printf 'closing-term\\n'; sleep 60"],
                           keep_open=True)
        proc = self.run_watch(tmp)
        try:
            time.sleep(2)
            path = self.log_for(tmp, block)
            self.assertIsNotNone(path, f"`watch` opened no log for {block}")
            close_block(block)
            ended = wait_for(lambda: "log ended" in read(path), timeout=10)
            body = read(path)
            self.assertIn("closing-term", body,
                          "the terminal's output was lost when it closed")
            self.assertTrue(ended, "closing the terminal never ended its log")
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=10)
            shutil.rmtree(tmp, ignore_errors=True)

    @staticmethod
    def log_for(directory, block_id):
        """The log in DIRECTORY that names BLOCK_ID, or None."""
        for name in sorted(os.listdir(directory)):
            if not name.endswith(".log"):
                continue
            if block_id in read(os.path.join(directory, name)):
                return os.path.join(directory, name)
        return None

    def test_output_flag_is_refused_or_gives_each_terminal_its_own_file(self):
        # `watch`'s argument schema does not declare `output`, but the code path
        # it calls honours it: every terminal opens the same file with "w", so
        # each new terminal truncates the logs of the ones before it. Either
        # refuse the flag, or give each terminal its own file.
        tmp = tempfile.mkdtemp(prefix="rex-logger-watch-")
        shared = os.path.join(tmp, "shared.log")
        blocks = [open_block(["sh", "-c", f"printf 'w{n}\\n'; sleep 30"],
                             keep_open=True) for n in (1, 2)]
        proc = self.run_watch(tmp, {"output": shared})
        try:
            time.sleep(3)
            if proc.poll() is not None:
                return  # refused the flag; that is an acceptable answer
            if not os.path.exists(shared):
                self.fail("watch accepted -o and wrote no log at all")
            self.assertEqual(read(shared).count("log started"), 1,
                             "watch pointed every terminal at one truncated file")
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=10)
            shutil.rmtree(tmp, ignore_errors=True)
            for block in blocks:
                close_block(block)


class LogLocationTest(unittest.TestCase):
    """Where the log goes, and what it is called."""

    def test_output_path_is_used_as_given(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "build.log")
            block = open_block(["sh", "-c", "printf 'x\\n'; sleep 30"], keep_open=True)
            try:
                result, _ = capture(block, {"output": path})
                self.assertEqual(result["path"], path)
                self.assertTrue(os.path.exists(path))
            finally:
                close_block(block)

    def test_missing_parent_directory_is_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "deep", "down", "build.log")
            block = open_block(["sh", "-c", "printf 'x\\n'; sleep 30"], keep_open=True)
            try:
                result, _ = capture(block, {"output": path})
                self.assertTrue(os.path.exists(path))
            finally:
                close_block(block)

    def test_timestamped_name_is_unique_per_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = set()
            for _ in range(2):
                block = open_block(["sh", "-c", "printf 'x\\n'; sleep 30"],
                                   keep_open=True)
                try:
                    result, _ = capture(block, {"dir": tmp})
                    paths.add(result["path"])
                finally:
                    close_block(block)
            self.assertEqual(len(paths), 2, "two logs reused one name")

    def test_default_dir_follows_xdg_state_home(self):
        out = run_lua(f"""
        package.path = "{HERE}/?.lua;"
        os.setenv("XDG_STATE_HOME", "/tmp/xdg-probe")
        print(require("logger").default_dir())
        """).strip()
        self.assertEqual(out.splitlines()[-1].strip(), "/tmp/xdg-probe/rex-logger/logs")


class LogFilePermissionsTest(unittest.TestCase):
    """A session log holds everything the terminal displayed, so it is private."""

    def test_generated_log_and_dir_are_owner_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            block = open_block(["sh", "-c", "printf 'x\\n'; sleep 30"], keep_open=True)
            try:
                result, _ = capture(block, {"dir": tmp})
                self.assertEqual(
                    stat.S_IMODE(os.stat(result["path"]).st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(os.stat(tmp).st_mode), 0o700)
            finally:
                close_block(block)

    def test_existing_file_keeps_its_permissions(self):
        # An explicit path is the caller's choice, symlink and all: only files
        # the logger creates are made owner-only.
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "existing.log")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("keep me")
            os.chmod(path, 0o644)
            block = open_block(["sh", "-c", "printf 'x\\n'; sleep 30"], keep_open=True)
            try:
                result, _ = capture(block, {"output": path})
                self.assertEqual(result["path"], path)
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)
            finally:
                close_block(block)


class LogPathPlantingTest(unittest.TestCase):
    """The generated name is predictable, so never write through what is there."""

    def test_planted_file_is_not_truncated(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Fill the name the logger would pick, then log elsewhere in it.
            block = open_block(["sh", "-c", "printf 'x\\n'; sleep 30"], keep_open=True)
            try:
                first, _ = capture(block, {"dir": tmp})
                with open(first["path"], "w", encoding="utf-8") as handle:
                    handle.write("IMPORTANT")
                second, _ = capture(block, {"dir": tmp})
                if second["path"] == first["path"]:
                    self.fail("the logger reused a name that was already taken")
                self.assertEqual(read(first["path"]), "IMPORTANT")
            finally:
                close_block(block)

    def candidate_names(self, directory):
        """The names the logger could pick in DIRECTORY this second."""
        now = datetime.datetime.now()
        return [f"rex-{t.strftime('%Y%m%d-%H%M%S')}.log"
                for t in (now, now + datetime.timedelta(seconds=1))]

    def test_planted_symlink_is_not_written_through(self):
        # The name is predictable, so a symlink can be sitting at it. Writing
        # through the link destroys whatever the operator pointed it at; the
        # logger has to pick the next free name instead.
        with tempfile.TemporaryDirectory() as tmp:
            victim = os.path.join(tmp, "victim.txt")
            with open(victim, "w", encoding="utf-8") as handle:
                handle.write("IMPORTANT")
            for name in self.candidate_names(tmp):
                os.symlink(victim, os.path.join(tmp, name))
            block = open_block(["sh", "-c", "printf 'x\\n'; sleep 30"], keep_open=True)
            try:
                result, _ = capture(block, {"dir": tmp})
                self.assertFalse(
                    os.path.islink(result["path"]),
                    "the logger wrote through a planted symlink")
                with open(victim, encoding="utf-8") as handle:
                    self.assertEqual(handle.read(), "IMPORTANT",
                                     "a planted symlink's target was clobbered")
            finally:
                close_block(block)


class StopTest(unittest.TestCase):
    """Terminator's Logger has Start Logger and Stop Logger; this has to stop."""

    def test_stop_ends_the_log_that_start_opened(self):
        # `start` keeps a log open for as long as the terminal runs, and there
        # is no other way to close it: the program has to exit on its own. With
        # a long-lived terminal the operator needs the menu item to work.
        block = open_block(["sh", "-c", "printf 'stop-me\\n'; sleep 60"],
                           keep_open=True)
        proc, tmp = start_process(block)
        try:
            path = newest_log(tmp)
            run_command("stop", {"block": block, "dir": tmp})
            ended = wait_for(lambda: "log ended" in read(path), timeout=6)
            self.assertTrue(ended, "stop did not close the log `start` opened")
            self.assertIn("stop-me", read(path),
                          "the tail was not captured when the log closed")
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            shutil.rmtree(tmp, ignore_errors=True)
            close_block(block)


class WrapperTest(unittest.TestCase):
    """The shell front end passes its arguments through to the script."""

    def test_capture_with_output_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "wrap.log")
            proc = subprocess.run(
                [WRAPPER, "capture", "-o", path],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode())
            self.assertTrue(os.path.exists(path))

    def test_alt_screen_flag_reaches_the_script(self):
        # The script takes alt_screen; the README documents --alt-screen. The
        # front end has to accept it, or the documented flag is unreachable.
        proc = subprocess.run(
            [WRAPPER, "capture", "--alt-screen", "-o", "/dev/null"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )
        self.assertNotIn(b"unknown option", proc.stderr,
                         "the front end refuses --alt-screen")

    def test_unknown_option_is_refused(self):
        proc = subprocess.run(
            [WRAPPER, "capture", "--bogus"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"unknown option", proc.stderr)

    def test_unknown_command_is_refused(self):
        proc = subprocess.run(
            ["rex", "do", SCRIPT, "--args", '{"command":"nope"}'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"unknown command", proc.stderr)


class InstallTest(unittest.TestCase):
    """Install adds the logger's files without touching the user's config."""

    def install(self, tmp):
        config = os.path.join(tmp, "rex")
        env = dict(os.environ, REX_CONFIG=os.path.join(config, "init.lua"),
                   REX_LOGGER_BIN=os.path.join(tmp, "bin", "rex-logger"))
        proc = subprocess.run(
            [WRAPPER, "install"], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        return config

    def test_empty_config_gets_init_and_logger(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self.install(tmp)
            self.assertTrue(os.path.exists(os.path.join(config, "init.lua")))
            self.assertTrue(os.path.exists(os.path.join(config, "logger.lua")))

    def test_existing_init_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = os.path.join(tmp, "rex")
            os.makedirs(config)
            init = os.path.join(config, "init.lua")
            with open(init, "w", encoding="utf-8") as handle:
                handle.write("-- the user's own config\n")
            self.install(tmp)
            with open(init, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "-- the user's own config\n")
            # The logger's file still lands beside it, so one require is all
            # the user has to add.
            self.assertTrue(os.path.exists(os.path.join(config, "logger.lua")))

    def test_require_defines_actions_and_binds_the_keys(self):
        # Requiring logger.lua is the whole integration: it defines the
        # actions and binds the keys, with no second file to require.
        proc = subprocess.run(
            ["rex", "config", "check", os.path.join(HERE, "init.lua")],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
        )
        out = proc.stdout.decode()
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("actions: 5", out)
        self.assertEqual(int(_field(out, "bindings")), 3)

    def test_taken_chord_is_not_stolen(self):
        # A user's own binding on one of the logger's chords must survive:
        # the logger skips that chord and binds the rest.
        script = f"""
        package.path = "{HERE}/?.lua;" .. package.path
        rex.bind("ctrl+shift+l", "user_own_key")
        require("logger")
        for _, v in pairs(rex.bindings()) do
          if v.key == "ctrl+shift+l" then print(v.action) end
        end
        """
        out = run_lua(script).strip()
        self.assertEqual(out.splitlines()[-1].strip(), "user_own_key")

    def test_free_chords_are_bound(self):
        # With no conflict, all three chords are bound to the logger's actions.
        script = f"""
        package.path = "{HERE}/?.lua;" .. package.path
        require("logger")
        local actions = {{}}
        for _, v in pairs(rex.bindings()) do actions[v.key] = v.action end
        print(table.concat({{actions["ctrl+shift+l"], actions["ctrl+alt+l"], actions["ctrl+alt+shift+l"]}}, " "))
        """
        out = run_lua(script).strip()
        self.assertEqual(out.splitlines()[-1].strip(),
                         "logger_start logger_stop logger_capture")

    def test_uninstall_removes_what_install_put_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self.install(tmp)
            binpath = os.path.join(tmp, "bin", "rex-logger")
            self.assertTrue(os.path.exists(binpath))
            proc = subprocess.run(
                [WRAPPER, "uninstall"],
                env=dict(os.environ,
                         REX_CONFIG=os.path.join(config, "init.lua"),
                         REX_LOGGER_BIN=binpath),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode())
            self.assertFalse(os.path.exists(binpath))
            self.assertFalse(os.path.exists(os.path.join(config, "logger.lua")))
            # init.lua was created by install, so uninstall removes it too.
            self.assertFalse(os.path.exists(os.path.join(config, "init.lua")))

    def test_uninstall_leaves_the_users_init_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = os.path.join(tmp, "rex")
            os.makedirs(config)
            init = os.path.join(config, "init.lua")
            with open(init, "w", encoding="utf-8") as handle:
                handle.write('package.path = "%s/?.lua;" .. package.path\n'
                             'require("logger")\n' % HERE)
            binpath = os.path.join(tmp, "bin", "rex-logger")
            env = dict(os.environ, REX_CONFIG=init, REX_LOGGER_BIN=binpath)
            subprocess.run([WRAPPER, "install"], env=env,
                           stdout=subprocess.DEVNULL, timeout=60)
            proc = subprocess.run(
                [WRAPPER, "uninstall"], env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode())
            self.assertFalse(os.path.exists(binpath))
            self.assertFalse(os.path.exists(os.path.join(config, "logger.lua")))
            # The user's own init.lua survives, with its require left in it.
            with open(init, encoding="utf-8") as handle:
                self.assertIn('require("logger")', handle.read())


class ConfigTest(unittest.TestCase):
    """init.lua loads, and defines the actions and bindings it promises."""

    def test_config_check_reports_actions_and_bindings(self):
        proc = subprocess.run(
            ["rex", "config", "check", os.path.join(HERE, "init.lua")],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
        )
        out = proc.stdout.decode()
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("actions: 5", out)
        self.assertGreaterEqual(int(_field(out, "bindings")), 1)

    def test_module_loads_and_exposes_its_commands(self):
        out = run_lua(f"""
        package.path = "{HERE}/?.lua;"
        local logger = require("logger")
        local names = {{}}
        for _, name in ipairs{{"start", "capture", "stop", "status", "watch"}} do
          names[#names + 1] = type(logger[name])
        end
        print(table.concat(names, ","))
        """).strip()
        self.assertEqual(out.splitlines()[-1].strip(), "function,function,function,function,function")


class ActionTest(unittest.TestCase):
    """A key or the palette runs the action in the configuration file's
    context, where `rex.on` is an error and timers never fire. The action
    must not try to record there; it spawns a detached background script
    that records in full script context instead."""

    def reap(self, pid):
        """Kill the recorder the action spawned, so the suite leaves none.

        The pid is the `sh -c` wrapper's. Its child is the recorder, which
        Rex re-parents when the wrapper dies, so the children are collected
        first and signalled directly, then the wrapper itself. SIGTERM first,
        then SIGKILL for anything still alive."""
        if pid is None:
            return
        children = self._children(pid)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for target in children + [pid]:
                try:
                    os.kill(target, sig)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            time.sleep(0.2)
            if not any(self._alive(t) for t in children + [pid]):
                return

    @staticmethod
    def _children(pid):
        """The direct children of PID, best effort."""
        try:
            out = subprocess.run(
                ["pgrep", "-P", str(pid)],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5,
            )
        except subprocess.SubprocessError:
            return []
        pids = []
        for line in out.stdout.decode().splitlines():
            line = line.strip()
            if line.isdigit():
                pids.append(int(line))
        return pids

    @staticmethod
    def _alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def test_start_action_spawns_a_recorder(self):
        # The regression this guards: `logger_start` used to call `rex.on`
        # directly, which is an error in the action's context, so the key
        # died with "rex.on: handlers are registered while the script loads".
        # Now it spawns a detached recorder and returns a pid.
        with tempfile.TemporaryDirectory() as tmp:
            block = open_block(
                ["sh", "-c", "printf 'action-output\\n'; sleep 8"],
                keep_open=True, settle=0.5)
            try:
                # Invoke the action the way a key does: through the action
                # name, in the configuration file's context.
                out = run_lua(f'''
                package.path = "{HERE}/?.lua;"
                require("logger")
                local r, err = rex.invoke("logger_start", {{
                  block = "{block}", dir = "{tmp}",
                }})
                if not r then error(err, 0) end
                print(rex.json.encode(r))
                ''').strip()
                result = json.loads(out.splitlines()[-1])
                self.assertTrue(result.get("started"),
                                f"the action did not start: {result}")
                self.assertIn("pid", result,
                              "the action returned no recorder pid")

                # The spawned recorder writes the log in the background.
                path = newest_log(tmp)
                reached = wait_for(lambda: "action-output" in read(path),
                                   timeout=10)
                self.assertTrue(reached,
                                "the spawned recorder never captured the output")
                self.reap(result["pid"])
            finally:
                close_block(block)

    def test_watch_action_spawns_a_recorder(self):
        # `watch` has the same problem as `start`: it polls with a timer,
        # which never fires in the action's context.
        #
        # `watch` logs every terminal in the session, one file each, so the
        # test's own block is not necessarily the only log and the first one
        # sorted is not necessarily its. Every log is searched for the marker,
        # as WatchTest does, rather than assuming one.
        with tempfile.TemporaryDirectory() as tmp:
            block = open_block(
                ["sh", "-c", "printf 'watch-output\\n'; sleep 8"],
                keep_open=True, settle=0.5)
            pid = None
            try:
                out = run_lua(f'''
                package.path = "{HERE}/?.lua;"
                require("logger")
                local r, err = rex.invoke("logger_watch", {{ dir = "{tmp}" }})
                if not r then error(err, 0) end
                print(rex.json.encode(r))
                ''').strip()
                result = json.loads(out.splitlines()[-1])
                self.assertTrue(result.get("watching"),
                                f"the action did not start: {result}")
                self.assertIn("pid", result,
                              "the action returned no recorder pid")
                pid = result["pid"]

                def any_log_has_marker():
                    for name in os.listdir(tmp):
                        if name.endswith(".log"):
                            if "watch-output" in read(os.path.join(tmp, name)):
                                return True
                    return False

                reached = wait_for(any_log_has_marker, timeout=10)
                self.assertTrue(reached,
                                "the spawned watcher never captured the output")
            finally:
                if pid is not None:
                    self.reap(pid)
                close_block(block)

    def test_start_twice_is_refused(self):
        # One recording per terminal: a second `start` for a block already
        # being logged must be refused, not spawn a second recorder for the
        # same screen. Without this guard every keypress added another
        # recorder, and `stop` closed only one of them.
        with tempfile.TemporaryDirectory() as tmp:
            block = open_block(
                ["sh", "-c", "printf 'guard-output\\n'; sleep 8"],
                keep_open=True, settle=0.5)
            pid = None
            try:
                first = run_lua(f'''
                package.path = "{HERE}/?.lua;"
                require("logger")
                local r = rex.invoke("logger_start", {{
                  block = "{block}", dir = "{tmp}",
                }})
                print(rex.json.encode(r or {{ refused = true }}))
                ''').strip()
                first = json.loads(first.splitlines()[-1])
                self.assertTrue(first.get("started"),
                                f"the first start did not start: {first}")
                pid = first["pid"]

                # Wait for the recorder to announce itself, so the guard can
                # see it, then start again WHILE it is still alive. The guard
                # checks the recorder's pid, so a reaped recorder would look
                # stale and the second start would wrongly succeed.
                newest_log(tmp)

                second = run_lua(f'''
                package.path = "{HERE}/?.lua;"
                require("logger")
                local r = rex.invoke("logger_start", {{
                  block = "{block}", dir = "{tmp}",
                }})
                print(rex.json.encode(r or {{ refused = true }}))
                ''').strip()
                second = json.loads(second.splitlines()[-1])
                self.assertNotIn("started", second,
                                 f"the second start was not refused: {second}")

                # Exactly one recorder for the block, not two.
                logs = [f for f in os.listdir(tmp) if f.endswith(".log")]
                self.assertEqual(len(logs), 1,
                                 f"expected one log, got {len(logs)}: {logs}")
            finally:
                if pid is not None:
                    self.reap(pid)
                close_block(block)

    def test_stale_marker_does_not_block_start(self):
        # A recorder that crashed or was killed leaves its `.recording` marker
        # behind. The guard checks the marker's pid, so a dead recorder's
        # marker is stale and must not block a new start: otherwise one crash
        # would disable logging for that terminal for good, and `stop` could
        # not clear it because no recorder is left to read the stop file.
        with tempfile.TemporaryDirectory() as tmp:
            block = open_block(
                ["sh", "-c", "printf 'stale-output\\n'; sleep 8"],
                keep_open=True, settle=0.5)
            try:
                # Plant a marker naming a pid that does not exist.
                marker = os.path.join(tmp, "rex-stale.log.recording")
                with open(marker, "w", encoding="utf-8") as handle:
                    handle.write(block + "\n999999999\n")

                out = run_lua(f'''
                package.path = "{HERE}/?.lua;"
                require("logger")
                local r = rex.invoke("logger_start", {{
                  block = "{block}", dir = "{tmp}",
                }})
                print(rex.json.encode(r or {{ refused = true }}))
                ''').strip()
                result = json.loads(out.splitlines()[-1])
                self.assertTrue(result.get("started"),
                                f"a stale marker blocked the start: {result}")

                # The stale marker is withdrawn and the new recorder writes.
                self.assertFalse(os.path.exists(marker),
                                 "the stale marker was not withdrawn")
                path = newest_log(tmp)
                reached = wait_for(lambda: "stale-output" in read(path),
                                   timeout=10)
                self.assertTrue(reached,
                                "the new recorder never captured the output")
                self.reap(result["pid"])
            finally:
                close_block(block)


def _field(output, name):
    """Pull a number out of a `rex config check` line like `bindings: 2`."""
    for line in output.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == name:
            return value.strip()
    raise AssertionError(f"no {name} in config check output")


if __name__ == "__main__":
    unittest.main()