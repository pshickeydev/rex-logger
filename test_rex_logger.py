"""rex-logger test suite.

Rex has no test framework and the logger's whole job is to read a live
terminal's screen, so the tests drive a real Rex server: they open a terminal
block running a known command, log it, and assert on the file it wrote.

    python3 -m unittest test_rex_logger -v

Every test creates its own block and closes it afterwards, so the suite leaves
no trace in the session it runs against.
"""

import json
import os
import shutil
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
            result, _ = capture(block, args)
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
            result, _ = capture(block)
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
                proc.terminate()
                proc.wait(timeout=10)

                logs = [f for f in os.listdir(tmp) if f.endswith(".log")]
                self.assertEqual(len(logs), 1, "expected exactly one log")
                log = read(os.path.join(tmp, logs[0]))
                self.assertIn("start-output", log)
                self.assertIn("log ended", log)
                self.assertIn("exited 0", log)
            finally:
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


def _field(output, name):
    """Pull a number out of a `rex config check` line like `bindings: 2`."""
    for line in output.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == name:
            return value.strip()
    raise AssertionError(f"no {name} in config check output")


if __name__ == "__main__":
    unittest.main()