# rex-logger

Recreates the **Logger** plugin from
[Terminator](https://github.com/gnome-terminator/terminator) for
[Rex](https://superlogical.com/rex), natively.

Terminator's Logger adds per-terminal *Start Logger / Stop Logger* menu items
that append the terminal's **rendered plain-text content** (no ANSI escape
sequences) to a log file.

Ghostty has no plugin API, so `ghostty-logger` is a pty wrapper that parses the
terminal's own output stream and strips the escape sequences itself. Rex keeps
the rendered screen on the server and serves it through the
`com.superlogical.terminal.format` method, so there is nothing to wrap and no
parser to keep in step with the terminal: **the log is the server's own
rendering of what the operator saw.**

- **Start logging:** `rex-logger`, or the <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>L</kbd>
  keybind, or the *Rex Logger: start* command in the palette.
- **Stop:** the terminal's program exits, or *Stop* — `rex-logger stop`, or the
  *Rex Logger: stop* command. Either way the log is flushed, closed, and the
  exit code is recorded when there is one.
- **Log content:** exactly what the terminal displays, as plain text. Colors,
  titles, and control sequences are the server's business, not the logger's.
  Alternate-screen (full-screen TUI) output is skipped by default.

Only terminal *output* is logged, never raw keystrokes. Secrets typed at a
prompt that disables echo (`sudo`, `ssh` passphrases) are therefore not logged.
Note this is a consequence of echo being off, not a filter: anything a program
*prints* is logged, including a secret it echoes back itself.

## Install

Requires a Rex server and the `rex` CLI. Nothing else.

```sh
install -m755 rex-logger ~/.local/bin/rex-logger
rex-logger install        # copies logger.lua, prints the reload command
rex config reload
```

`rex-logger install` copies `logger.lua` into Rex's configuration directory
and installs the `rex-logger` command. It never overwrites an existing
`init.lua`: when there is none it adds one, and when there is one it leaves it
alone and prints the one line to add to it — `require("logger")`, which defines
the actions and binds the keys. Set `REX_CONFIG` or `REX_LOGGER_BIN` to install
somewhere else.

`rex-logger uninstall` removes what install put in place — the command,
`logger.lua`, and `init.lua` when install created it. An `init.lua` you wrote
yourself is never touched: if it requires `logger`, uninstall says so and
leaves the line for you to remove. Then run `rex config reload`.

## Usage

```sh
rex-logger                        # log this terminal until its program exits
rex-logger stop                   # close the log this terminal is being written to
rex-logger capture                # log this terminal once, then stop
rex-logger watch                  # log every terminal in the session
rex-logger status                 # list the session's terminals
rex-logger capture -o build.log   # log to a specific file
rex-logger capture --dir logs     # timestamped file inside logs/
rex-logger capture --alt-screen   # log full-screen TUI output too
```

`--alt-screen` is the one flag `watch` cannot take: it logs each terminal to its
own file, and one path for all of them would have each new terminal truncate the
logs of the ones before it. Use `--dir` there.

Default log location (first match wins):

1. `-o PATH`
2. `--dir DIR` (timestamped filename inside DIR)
3. `$REX_LOGGER_DIR` (timestamped filename inside it)
4. `~/.local/state/rex-logger/logs/rex-YYYYMMDD-HHMMSS.log`

Each log starts with `--- rex-logger: log started <timestamp> ---` and ends with
`--- rex-logger: log ended <timestamp> ---`, plus the exit code when the
terminal's program ended it.

A log holds everything the terminal displayed, so logs are created `0600` and
the timestamped log directory `0700`, regardless of your umask. Because the
timestamped filename is predictable, it is never written through: if a file or
symlink is already sitting at that name the logger picks the next free suffix
rather than writing through it. An explicit `-o PATH` is treated as your
choice, symlink and all; only files the logger creates get `0600`, so an
existing file at that path keeps its current permissions.

## Keybind

`init.lua` binds <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>L</kbd> to *start*,
<kbd>Ctrl</kbd>+<kbd>Alt</kbd>+<kbd>L</kbd> to *stop*, and
<kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Alt</kbd>+<kbd>L</kbd> to *capture*.
Ctrl rather than Cmd, so the chords work on every platform Rex runs on.
A chord that is already bound to something else is left alone: the logger skips
it and says so, rather than taking the key.

*Start* and *watch* run as detached background recorders when a key or the
palette triggers them: an action cannot keep a log open itself, so it spawns
the recording in the background and returns at once. The log is written the
same either way, and *stop* closes it as usual.

One recording per terminal: pressing *start* again for a terminal that is
already being logged is refused rather than adding a second recorder, and
*stop* closes every recording of that terminal. A recorder that crashed or was
killed leaves a marker behind; the guard checks the recorder's process, so a
dead one is cleared and never blocks a new *start*.

*Watch* is simply on: it keeps polling even when no terminal is being logged,
so a terminal that opens later is still picked up. It does not end by itself,
and *stop* closes only one terminal's log, not the watcher. To end a watch,
kill its process (`rex-logger watch` prints the pid when started from the
palette); destroying the session does not stop it.

## Why this is not a wrapper

`ghostty-logger` sits between the pty and Ghostty, so it sees the byte stream
and has to reimplement enough of a terminal to render it. Every divergence from
Ghostty's own parser is a way for the log to disagree with what the operator
saw, and the README of that project is mostly a list of them.

Rex already renders the screen. Asking the server for its text means:

- there is no parser to keep in step, so there is no divergence;
- the log includes the scrollback, not just what is on screen now;
- the log survives the terminal being closed, because the server holds it;
- nothing runs inside the session, so there is no pty to break.

The cost is that the log is the screen rather than a stream of bytes, so it holds
what the terminal shows, not every frame it showed. Terminator's Logger has the
same property: it reads the terminal, not the wire.

## Limitations vs. Terminator's Logger

- No GUI save dialog; the path comes from CLI flags, the environment, or the
  timestamped default.
- Output produced before logging starts is not captured (Terminator behaves
  the same: it starts at the current cursor row).
- The log is the screen and scrollback as the server renders it. A program that
  redraws a line in place — a clock, a progress bar, a spinner — leaves only its
  current frame: the frames before it are gone from the screen and from the
  scrollback alike, so no logger reading the screen can recover them.
- A full-screen program that clears the screen on its way in destroys what the
  primary screen held. Its own output is skipped either way; when the primary
  screen does not come back, the log says the earlier output is missing rather
  than ending as though the record were complete.
- `watch` polls once every half second, so a log can lag the terminal by that
  much. `start` and `capture` are immediate.
- A very large scrollback is read in pieces, because the server refuses a
  single reply past 1 MiB. The log is still complete; the read just takes a
  few round trips.

## Log integrity

The log records what the terminal displayed, but it is not tamper-proof against
the session being logged. The logger runs as you, the log is owned by you, and
anything running in the session can read, rewrite, or truncate it. Treat the
log as a convenience record, not as a forensic audit trail. If you need one,
ship the lines somewhere the session cannot reach.

## Development

Contributor and agent conventions live in [AGENTS.md](AGENTS.md).

```sh
python3 -m unittest test_rex_logger -v
stylua --check .        # formatting; `stylua .` to apply
```

The suite drives a real Rex server: it opens a terminal block, logs it, and
asserts on the file. It closes each block it opens and leaves no trace.

`stylua.toml` pins the formatting rules — two-space indents, one-line guards
kept on one line, Lua 5.1 syntax — because stylua's own defaults want tabs and
expand every guard into three lines.