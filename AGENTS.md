# AGENTS.md

Instructions for AI agents and contributors working on rex-logger.

## Project overview

rex-logger recreates Terminator's Logger plugin for Rex: it appends the
terminal's rendered plain-text output (no ANSI escape sequences) to a log file.
Lua 5.1, run by the Rex server through `rex do` or as a configuration file.
Deliberately small: one Lua module, one shell front end, one config file.

The difference from `ghostty-logger` is the whole point of this project. That
one wraps the pty and reimplements enough of a terminal to strip escape
sequences; this one asks the Rex server to render the screen and writes what it
returns. There is no parser here, and there should not become one.

## Commands

```sh
# Run the full test suite
python3 -m unittest test_rex_logger -v

# Log this terminal once, to a file
rex do logger.lua --args '{"command":"capture","dir":"/tmp/logs"}'

# Or through the front end
./rex-logger capture -o build.log

# Install, then reload so the actions and keys take effect
./rex-logger install
rex config reload

# Remove what install put in place
./rex-logger uninstall

# Check the configuration file without loading it
rex config check ./init.lua

# Check formatting without changing anything
stylua --check .

# Format in place
stylua .
```

No build step, and nothing to install beyond Rex itself; `stylua` is the one
developer tool, and only for formatting. Do not add a packaging or dependency
toolchain without being asked.

## Project structure

```text
logger.lua          The module and the CLI (see layers below)
init.lua            Rex configuration: requires logger.lua, which binds the keys
rex-logger          Shell front end; also `rex-logger install`
stylua.toml         Formatting rules (see Code style below)
test_rex_logger.py  unittest suite, stdlib only, drives a real Rex server
README.md           User-facing docs (keep in sync, see Docs below)
```

### Internal layers (control flow)

`logger.lua` is organized top-down. Each layer may only talk to the one
directly below it:

1. `main()` - CLI dispatch: read `rex.args`, call the command, print the result.
2. Commands - `start`, `capture`, `stop`, `status`, `watch`. Each owns one
   user-facing behaviour and nothing else.
3. `Recorder` - owns one log file and its cursor into the screen.
4. Helpers - `capture_text`, `current_screen`, `block_label`, `terminal_blocks`,
   `logger.open`, `make_dirs`, `rex_chmod`.
5. Constants - every bound, mode, and marker.

The same commands are exposed twice: as `rex.action`s when the file is
`require`d (so they can be bound to keys and appear in the palette), and as a
CLI when `rex do` runs it. Both go through `dispatch`, so they cannot drift.
`start` and `watch` cannot record inside an action - the action's context has
no event handlers and its timers never fire - so they spawn a detached
background script that records in full script context. A terminal holds one
recording: `start` refuses a block that is already being logged, and `stop`
closes every recording of it. The guard checks the recorder's pid, so a marker
left by a crash or a kill is stale and never blocks a new `start`.

`watch` is simply on: it keeps polling with nothing to watch, so a terminal
that opens later is still picked up. It never ends by itself: `stop` closes one
terminal's log, not the watcher, and destroying the session does not stop it
(verified: a `rex do -s` script with a handler lingers). Ending a watch means
killing its process.

## Rex APIs this depends on

Verified against a live server; re-check with `rex api describe <method>` after
a Rex upgrade, because these are the load-bearing facts:

| Fact | Why it matters |
| --- | --- |
| `com.superlogical.terminal.format` returns the screen and scrollback as plain text, and does **not** end its output with a newline | The log appends the newline itself |
| `format` with `format="text"` strips every escape sequence | There is no parser to write |
| `com.superlogical.terminal.modes` returns `screen = "primary"` or `"alternate"` | How full-screen programs are detected |
| While the alternate screen is up, `format` returns **only** its content | Skipping it is not the same as hiding it |
| `com.superlogical.terminal.clear` **wipes the screen and scrollback** | The logger must never call it |
| `format` fails with `not_found` once the block is gone | The tail is captured on `terminal.child_exited`, not after |
| `format` refuses a reply past 1 MiB with `too_large` rather than truncating | The screen is read with `max_bytes` and continued with `blob_read` |
| `io.popen` and `os.execute` raise an error | `rex.exec` is the only way to run a command |
| `package.path` starts empty | `init.lua` adds its own directory before `require` |
| `arg` is nil in both a script and a module | The two are told apart with `debug.getinfo` |
| A redrawn line leaves only its current frame: the screen holds one occurrence and no scrollback of the earlier ones | No logger can recover a frame the server no longer renders |
| A full-screen program that does **not** clear the screen restores the primary screen on the way out; one that does destroys it | The primary screen is retained across the program, and the loss reported when it does not come back |
| `com.superlogical.terminal.process` reports `last_exit`, without streaming events | A test can wait for a program to end |
| `rex.on` returns nothing, so a handler cannot be removed; `rex.every` returns a timer with `:cancel()` and `:active()` | `stop` works through a file, not a handle |
| An action's `run` has no event handlers: `rex.on` is an error there, and timers never fire | `start` and `watch` spawn a detached background script instead of recording in the action |
| A detached command started straight from an action dies when the action's stdout pipe closes; wrapped in `sh -c` with output redirected it survives | `spawn_recorder` goes through `sh -c ... >/dev/null 2>&1` |
| Events reach every script in the session, not only the one that raised them | `stop` cannot reach a recording in another process |
| This is Lua 5.1: no `string.rfind`, no `goto` | Diff and loop shapes have to work without them |

## Code style

General rules (apply to all new and modified code):

- Avoid magic numbers and strings: extract recurring or meaningful values into
  descriptive constants (`LOG_FILE_MODE`, `POLL_INTERVAL`, `SCREEN_ALTERNATE`).
  Keep self-explanatory one-off values inline.
- Reduce indentation. Avoid the arrow anti-pattern; use early return.
- Keep function names short.
- Members and helpers are `local` by default. Only what another file needs is
  on the `logger` table. Treat a new export as a design decision, not a habit.
- Program to levels of abstraction: the commands work with logs and recorders,
  not with `rex.block.call` arguments.
- Don't touch code unrelated to the feature at hand. Minimize the number of
  changed lines.

Lua-specific patterns, from the [lua-users wiki](http://lua-users.org/wiki/):

- One module per file, returning a table (the *module pattern*); no `module()`,
  which is deprecated and cannot work in 5.2+.
- Classes are tables with `__index` pointing at themselves
  ([simple classes](http://lua-users.org/wiki/SimpleLuaClasses)); instances are
  made with `setmetatable`.
- Private helpers are `local` functions declared before first use. A `local
  function` declared *after* a method is not visible to it, which is a silent
  `attempt to call a nil value` at runtime, not a load error.
- A failed Rex call returns `nil` and a message; it never raises. Check the
  second value wherever the result matters.

Checklist before finishing Lua work: helpers declared before use? errors
checked rather than assumed? anything exported actually needed outside? `stylua
--check .` clean?

### Formatting

`stylua.toml` pins the style this project uses; run `stylua --check .` before
finishing and `stylua .` to apply it. Both read that file, so there are no
command-line flags to remember.

The settings are deliberate departures from stylua's defaults, and
`stylua.toml` says so beside each one:

- `indent_type = "Spaces"`, `indent_width = 2`. The default is tabs.
- `collapse_simple_statement = "Input"`. The default expands every one-line
  `if x then return end` into three lines, undoing the early return above.
  `Input` keeps a guard on one line and collapses a multi-line `if` whose body
  is a single statement.
- `call_parentheses = "Always"`. `None` also strips the parentheses from string
  literals, turning `os.date("...")` into `os.date "..."`.
- `syntax = "Lua51"`, so stylua does not apply 5.2+ rules to this file.

One setting has no default that matches this code: stylua expands a table
constructor to one element per line, so a short `argv` table becomes a dozen
lines. Where that hurts, name the table and pass it (`local argv = { ... }`,
then `rex.exec(argv)`) rather than leaving the file unformatted.

## Testing

- Framework: stdlib `unittest`. Run with
  `python3 -m unittest test_rex_logger -v`.
- The suite drives a **real Rex server**. It opens a terminal block running a
  known command, logs it, and asserts on the file.
- **Never close a window in a test.** `close_window` takes every block in it,
  including the terminal the tests run in, which ends the session. Close the
  block itself with `block.close`, and pass `session_id` explicitly because
  `rex.call` does not fill it in.
- `start` stays alive on a handler for as long as the terminal runs, so its
  test starts it in the background and reads the log while the program is still
  going.
- A block's program must outlive the logger's startup, or `terminal.child_exited`
  arrives before the handler is armed and the test races.
- Security-sensitive behavior has dedicated test classes
  (`LogFilePermissionsTest`, `LogPathPlantingTest`). Changes to log
  permissions or name generation must extend these.

## Gotchas

- `printf "\033[Halt..."` reads `\033H` as one octal escape and eats the `H`.
  Write the escape and the text apart when a test needs a known string on
  screen.
- `rex do` prints the script's return value as JSON. A module table holds
  functions, so the CLI path must `return` before reaching `return logger`.
- `setvbuf` in this Lua accepts only `no` and `full`, not `line`.
- `REX_CONFIG` names the configuration *file*, not its directory.
- The logger never calls `com.superlogical.terminal.clear`: it wipes the
  screen and the scrollback, destroying the very record it is writing.
- Only terminal output is logged, never keystrokes. Preserve that property.
- An action's `run` runs in the configuration file's context, where `rex.on`
  is an error and timers never fire. A command that must outlive the action
  is spawned with `rex.exec.start(..., { detach = true })` through `sh -c`
  with its output redirected; started straight from the action it dies when
  the action's stdout pipe closes.

## Commits

- Conventional Commits: `feat`, `fix`, `docs`, `style`, `refactor`, `perf`,
  `test`, `build`, `ci`, `chore`. Optional scope in parentheses, e.g.
  `feat(recorder):`. Breaking changes use `!` before the colon or a
  `BREAKING CHANGE:` footer.
- Subject line under 50 characters; body wrapped at 72 characters; footers
  after a blank line.

## Docs

- Any update to AGENTS.md that is relevant to users must also be reflected in
  README.md.