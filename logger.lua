-- rex-logger: Terminator-style plain-text session logging, natively.
--
-- Terminator's Logger appends what a terminal displays to a file. Ghostty has
-- no plugin API, so ghostty-logger wraps the pty and strips escape sequences
-- itself. Rex keeps the rendered screen on the server and serves it through
-- the `com.superlogical.terminal.format` method, so there is nothing to wrap
-- and no parser to keep in step with the terminal: the log is the server's
-- own rendering of what the operator saw.
--
-- This file is both a module and a CLI.
--
--   require("logger")                          -- library; init.lua does this
--   rex do logger.lua start [KEY=VALUE]        -- log one terminal, now
--   rex do logger.lua watch                    -- log every terminal, keep going
--
-- Both entry points share one code path, so an action and the CLI behave the
-- same. Actions are defined only when this file is required, because
-- `rex.action` is an error inside a script.

local logger = {}

-- ---------------------------------------------------------------- constants

logger.VERSION = "0.1.0"

-- The block kind whose screen this logs, and the screen it logs from.
local TERMINAL = "com.superlogical.terminal"

-- `format` returns the whole screen and scrollback every time, so a capture
-- appends only the lines the log does not hold yet.
local FORMAT_TEXT = "text"

-- The server refuses a reply larger than 1 MiB rather than truncating it, so
-- the screen is read in bounded pieces and continued with `blob_read`. The
-- cap the server itself applies is 960 KiB; half that leaves room for the
-- reply's own framing.
local FORMAT_CHUNK = 491520

-- The screen a full-screen program draws on. While it is up, `format` returns
-- its content and nothing else, so logging it would put an editor's every
-- repaint in the log and lose the shell's output around it.
local SCREEN_ALTERNATE = "alternate"

-- Watch mode polls; a terminal's screen does not change on its own otherwise.
local POLL_INTERVAL = 0.5

-- A log holds everything the terminal displayed - tokens, keys, command
-- output - so it is created owner-only rather than inheriting the umask.
local LOG_FILE_MODE = 0600
local LOG_DIR_MODE = 0700

-- Where a log goes when nothing says otherwise: $XDG_STATE_HOME, else ~/.local/state.
local LOG_SUBDIR = "rex-logger/logs"

-- Timestamped names are predictable, so the directory holding them is made
-- private whatever the umask says, and a name already taken is never written
-- through.
local LOG_PREFIX = "rex-"
local LOG_STAMP = "%Y%m%d-%H%M%S"
local LOG_SUFFIXES = 100

-- Recorded in the log itself, so a gap is never silent.
local MARK = "--- rex-logger: %s ---"

-- The recording a key or the palette starts runs in a detached background
-- script, not in the action itself: an action has no event handlers and its
-- timers never fire, so it cannot keep a log open. The action spawns this
-- instead, and the background script does the recording in full script
-- context.
local SPAWN_BINARY = "rex"
local SPAWN_ARGS_FLAG = "--args"
local SPAWN_SESSION_FLAG = "-s"

-- The keys the logger binds when it is required. They are bound only when no
-- other binding already holds the chord; `bind_keys` reports the skipped ones.
local KEYBINDS = {
  { "ctrl+shift+l", "logger_start" },
  { "ctrl+shift+alt+l", "logger_capture" },
  { "ctrl+alt+l", "logger_stop" },
}

-- How a log starts and ends, so a reader can tell one from another.
local STARTED = "log started %s"
local ENDED = "log ended %s"

-- Why a log ended when the terminal's program did not. `stop` and a closed
-- terminal both end one; the reason goes in the end marker so a reader can tell
-- them apart.
local STOPPED = "stopped"
local TERMINAL_CLOSED = "terminal closed"

-- ------------------------------------------------------------------- helpers

-- A failed Rex call is `nil` plus a message, never an error.
local function stamp()
  return os.date("!%Y-%m-%dT%H:%M:%SZ")
end

-- One line marked as ours, for the log and for stderr alike.
local function note(message, ...)
  return MARK:format(message:format(...))
end

-- mkdir -p, and chmod the directories it made so a log directory is private
-- whatever the umask says. Rex has no mkdir of its own, and `os.execute` and
-- `io.popen` raise an error, so this goes through `rex.exec`, which takes an
-- argv table and needs no shell to read it.
local function make_dirs(path)
  local argv = { "install", "-d", "-m", tostring(LOG_DIR_MODE), path }
  local result, err = rex.exec(argv)
  if result == nil then return ("cannot create %s: %s"):format(path, tostring(err)) end
  if not result.ok then
    return ("cannot create %s: %s"):format(path, result.stderr:gsub("%s+$", ""))
  end
  return nil
end

local function exists(path)
  local file = io.open(path, "r")
  if file == nil then return false end
  file:close()
  return true
end

-- Spawn a detached background script that records, and return its pid.
--
-- A key or the palette runs the action in the configuration file's context,
-- where `rex.on` is an error and timers never fire, so the action cannot keep
-- a log open itself. It spawns this script instead, detached so it outlives
-- the action, and the script records in full script context.
--
-- The command goes through `sh -c` with its output sent to /dev/null: a
-- detached command started straight from an action is killed when the action's
-- stdout pipe closes, but a shell wrapper keeps it running.
--
-- The spawned script is pointed at the action's own session with `-s`, so it
-- hears the session the key was pressed in, not whichever session the CLI
-- would pick by default.
--
-- `script_path` is this file's own path, read from the chunk header: the
-- spawned process needs it because it runs with a different working directory.
local function spawn_recorder(script_path, command, args, ctx)
  local payload = { command = command }
  for key, value in pairs(args) do
    payload[key] = value
  end
  if args.block == nil and ctx.block_id ~= nil then payload.block = ctx.block_id end

  -- The JSON is single-quoted for the shell; a single quote inside it is
  -- written as the close-quote, an escaped quote, and the open-quote again.
  local json = rex.json.encode(payload):gsub("'", "'\\''")
  local target = ""
  if ctx.session_id ~= nil then
    target = SPAWN_SESSION_FLAG .. " " .. ctx.session_id .. " "
  end
  local line = ("%s do %s%s %s '%s' >/dev/null 2>&1"):format(
    SPAWN_BINARY,
    target,
    script_path,
    SPAWN_ARGS_FLAG,
    json
  )

  local handle, err = rex.exec.start({ "sh", "-c", line }, { detach = true })
  if handle == nil then return nil, err end
  return handle.pid
end

-- --------------------------------------------------------------- log location

-- chmod one path, through `rex.exec`. A log that could not be made private is
-- still worth writing, but it says so on stderr rather than silently.
local function rex_chmod(path, mode)
  local result = rex.exec({ "chmod", tostring(mode), path })
  if result ~= nil and not result.ok then
    io.stderr:write(
      note("cannot make %s owner-only: %s", path, result.stderr:gsub("%s+$", "")) .. "\n"
    )
  end
end

-- A recording announces itself beside its own log, so another script can find
-- and stop it: the recording runs in its own process, and the log's directory
-- is the one thing both the recorder and `stop` can agree on.
local RECORDING = ".recording"
local STOP = ".stop"

-- The sidecar a log's recording leaves next to it.
local function sidecar(path, suffix)
  local dir, name = path:match("^(.*)/[^/]+$"), path:match("/([^/]+)$")
  return (dir or ".") .. "/" .. (name or path) .. suffix
end

-- This process's pid. Rex has no getpid, and the marker needs the recorder's
-- real pid so a dead one can be told from a live one. /proc/self is the fast
-- path on Linux; where it does not exist (macOS, the BSDs) a shell's $PPID is
-- the `rex do` process that spawned it, which is this recorder.
local function self_pid()
  local file = io.open("/proc/self/stat", "r")
  if file ~= nil then
    local line = file:read("*l")
    file:close()
    local pid = line and line:match("^(%d+)")
    if pid ~= nil then return pid end
  end
  local result = rex.exec({ "sh", "-c", "echo $PPID" })
  if result ~= nil and result.ok then
    local pid = result.stdout:match("^(%d+)")
    if pid ~= nil then return pid end
  end
  return "0"
end

-- Announce that PATH is being recorded for BLOCK, so `stop` can find it and
-- the guard can tell a live recording from a stale one. The recorder's pid is
-- written on the second line: a marker whose pid is gone is a crash or a
-- kill, not a recording, and must not block a new one.
local function mark_recording(path, block_id)
  local marker = io.open(sidecar(path, RECORDING), "w")
  if marker == nil then return end
  marker:write((block_id or "") .. "\n" .. self_pid() .. "\n")
  marker:close()
end

-- Withdraw the announcement, once the log is closed.
local function unmark_recording(path)
  os.remove(sidecar(path, RECORDING))
  os.remove(sidecar(path, STOP))
end

-- Whether a process with PID is still running. `kill -0` sends no signal, it
-- only asks: a zero exit means the process exists and we may signal it.
local function process_alive(pid)
  local pid_num = tonumber(pid)
  if pid_num == nil or pid_num <= 0 then return false end
  local result = rex.exec({ "kill", "-0", tostring(pid_num) })
  return result ~= nil and result.ok
end

-- The live recordings of BLOCK: every `.recording` marker for it whose
-- recorder pid is still running. A marker whose pid is gone is left for the
-- caller to reap, so a crashed or killed recorder never blocks a new one.
--
-- Every recording in the log directories is searched, because `stop` is given a
-- block and the directory its recording chose is the one thing it cannot be
-- told. `find` answers the listing: this Lua has no directory API, and going
-- through `rex.exec` keeps it out of a shell.
local function all_recordings(block_id, dirs)
  local paths = {}
  if block_id == nil then return paths end
  for _, dir in ipairs(dirs) do
    local found = rex.exec({
      "find",
      dir,
      "-maxdepth",
      "1",
      "-name",
      "*" .. RECORDING,
      "-exec",
      "grep",
      "-lF",
      block_id,
      "{}",
      ";",
    })
    if found ~= nil and found.ok then
      -- One line per marker; take each marker's path, suffix taken back off.
      for marker in found.stdout:gmatch("[^\n]+") do
        paths[#paths + 1] = marker:sub(1, -#RECORDING - 1)
      end
    end
  end
  return paths
end

-- The pid a marker names, or nil when it names none. The second line is the
-- recorder's pid; a marker without one predates this and is treated as live
-- only by the caller's liveness check.
local function marker_pid(path)
  local file = io.open(sidecar(path, RECORDING), "r")
  if file == nil then return nil end
  file:read("*l") -- the block ID
  local pid = file:read("*l")
  file:close()
  return pid
end

-- Whether something is already recording BLOCK, so `start` does not spawn a
-- second recorder for a terminal that is already being logged. A marker whose
-- recorder has died does not count, and is removed so it cannot block again.
local function is_recording(block_id, dirs)
  local live = 0
  for _, path in ipairs(all_recordings(block_id, dirs)) do
    local pid = marker_pid(path)
    if pid ~= nil and process_alive(pid) then
      live = live + 1
    else
      -- Stale: the recorder is gone, so withdraw the marker and its stop file.
      unmark_recording(path)
    end
  end
  return live > 0
end

function logger.default_dir()
  local state = os.getenv("XDG_STATE_HOME")
  if state == nil or state == "" then
    state = (os.getenv("HOME") or ".") .. "/.local/state"
  end
  return state .. "/" .. LOG_SUBDIR
end

-- A timestamped name, and if that is taken, the next free one. The name is
-- predictable, so anything already sitting at it is left alone rather than
-- truncated: a planted file or symlink stays a planted file or symlink.
local function free_path(base)
  local stem = ("%s%s"):format(LOG_PREFIX, os.date(LOG_STAMP))
  for i = 0, LOG_SUFFIXES - 1 do
    local name = stem .. (i == 0 and "" or ("-" .. i)) .. ".log"
    local path = base .. "/" .. name
    if not exists(path) then return path end
  end
  return nil
end

-- The directories a log could have landed in, in the order `logger.open` would
-- have tried them. `stop` searches these, because the recording chose its own
-- directory and a block ID says nothing about which one that was.
local function log_dirs(args)
  local dirs = {}
  if args.output ~= nil then
    local parent = args.output:match("^(.*)/[^/]+$")
    if parent ~= nil and parent ~= "" then dirs[#dirs + 1] = parent end
  end
  dirs[#dirs + 1] = args.dir or os.getenv("REX_LOGGER_DIR") or logger.default_dir()
  return dirs
end

-- Resolve where the log goes and open it. An explicit path is the caller's
-- choice, symlink and all; a timestamped one is ours to protect.
function logger.open(args)
  local path = args.output
  local directory = args.dir

  if path == nil then
    directory = directory or os.getenv("REX_LOGGER_DIR") or logger.default_dir()
    local missing = make_dirs(directory)
    if missing then return nil, ("cannot create %s"):format(missing) end
    path = free_path(directory)
    if path == nil then return nil, ("no free log name in %s"):format(directory) end
  elseif directory ~= nil then
    local missing = make_dirs(directory)
    if missing then return nil, ("cannot create %s"):format(missing) end
  end

  -- An explicit path is the caller's choice, but a directory it names that
  -- does not exist yet is made rather than reported: `rex-logger -o
  -- logs/build.log` should work the first time it is run.
  local parent = path:match("^(.*)/[^/]+$")
  if parent ~= nil and parent ~= "" and not exists(parent) then
    local missing = make_dirs(parent)
    if missing then return nil, ("cannot create %s"):format(missing) end
  end

  -- A log is bytes, so it is opened without newline translation. This Lua
  -- offers no line buffering, so every write is flushed: a log that lost its
  -- tail to a crash would be worse than a log written a syscall at a time.
  local file, err = io.open(path, "w")
  if file == nil then return nil, err end

  -- A log holds everything the terminal displayed, so one the logger creates
  -- is owner-only rather than inheriting the umask. `io.open` cannot ask for a
  -- mode, so the file is chmodded once it exists; nothing else can reach it in
  -- that instant because the directory holding a timestamped name is already
  -- private. An explicit path is the caller's choice, symlink and all, so an
  -- existing file there keeps the permissions it has.
  if args.output == nil then pcall(rex_chmod, path, LOG_FILE_MODE) end

  return { path = path, file = file, timestamped = args.output == nil }
end

-- ------------------------------------------------------------------ recording

-- The terminal's rendered plain text, or nil and the server's message.
--
-- A screen and its scrollback can be far larger than one reply, and the server
-- refuses the whole thing past 1 MiB rather than truncating it. So the read is
-- bounded and continued with `blob_read`, which returns the rest of the same
-- result. Without this a long-lived terminal silently stops being logged.
local function capture_text(block_id)
  local parts = {}
  local offset = 0

  while true do
    local result, err = rex.block.call(TERMINAL, "format", {
      block_id = block_id,
      format = FORMAT_TEXT,
      trim = true,
      max_bytes = FORMAT_CHUNK,
    })
    if result == nil then return nil, err end

    parts[#parts + 1] = result.content
    offset = offset + #result.content
    -- An older server never sends `eof`, so `id` is what says there is more.
    if result.id == nil then break end

    local rest, rerr = rex.block.call(TERMINAL, "blob_read", {
      block_id = block_id,
      id = result.id,
      offset = offset,
      max_bytes = FORMAT_CHUNK,
    })
    if rest == nil then return nil, rerr end

    parts[#parts + 1] = rest.data
    offset = offset + #rest.data
    if rest.eof then break end
  end

  -- `format` does not end its output with a newline, so each capture adds
  -- one; without it a capture ending mid-line would join two writes.
  return table.concat(parts) .. "\n"
end

-- Which screen the terminal is showing, or nil when it cannot be read.
local function current_screen(block_id)
  local modes = rex.block.call(TERMINAL, "modes", { block_id = block_id })
  return modes and modes.screen
end

-- Why the terminal's program ended, or nil while it is still running or when
-- the terminal was closed instead. `process` outlives the block by enough to
-- be asked after `format` has stopped answering.
local function last_reason(block_id)
  local process = rex.block.call(TERMINAL, "process", { block_id = block_id })
  local exit = process and process.last_exit
  if exit == nil then return nil end
  return ("exited %s"):format(tostring(exit.exit_code))
end

local function block_label(block_id)
  local blocks = rex.session.list_blocks({})
  if blocks == nil then return nil end
  for _, block in ipairs(blocks.blocks or {}) do
    if block.block_id == block_id then return block.label end
  end
  return nil
end

-- Every terminal block in the session, by ID.
local function terminal_blocks()
  local blocks = rex.session.list_blocks({})
  if blocks == nil then return {} end
  local ids = {}
  for _, block in ipairs(blocks.blocks or {}) do
    if block.creator_name == TERMINAL then ids[#ids + 1] = block.block_id end
  end
  return ids
end

-- The lines of TEXT, without the empty one a trailing newline implies.
local function split_lines(text)
  local lines = {}
  for line in (text .. "\n"):gmatch("([^\n]*)\n") do
    lines[#lines + 1] = line
  end
  if lines[#lines] == "" then lines[#lines] = nil end
  return lines
end

-- Whether every line of HELD is still in TEXT, in order, from the top.
--
-- A restored screen has grown since it was held, so HELD is a prefix of it with
-- more after; a cleared one has lost its lines outright.
local function holds(held, text)
  local held_lines = split_lines(held)
  local now = split_lines(text)
  for i, line in ipairs(held_lines) do
    if now[i] ~= line then return false end
  end
  return true
end

-- One recorded terminal: its log, and what it has already written.
--
-- `format` returns the whole screen and scrollback every time. The log appends
-- what the screen holds that it has not written yet, which is why it compares
-- against the last capture rather than a byte cursor into a stream: a screen
-- does not only grow. A program that redraws a line in place keeps the length
-- the same, `clear` makes it shorter, and a full-screen program replaces it
-- outright. Diffing bytes misses all three.
local Recorder = {}
Recorder.__index = Recorder

function Recorder.new(block_id, label, log, opts)
  return setmetatable({
    block_id = block_id,
    label = label,
    log = log,
    opts = opts or {},
    seen = "",
    -- The primary screen as it was before a full-screen program replaced it,
    -- so its loss can be reported when the program ends.
    primary = nil,
    alt_screen = false,
    done = false,
  }, Recorder)
end

-- Append everything displayed since the last capture. Returns false when the
-- terminal is gone for good, so the caller can stop watching it.
function Recorder:capture(final)
  local text, err = capture_text(self.block_id)
  if text == nil then
    -- The block is gone, so this is the last chance for its tail. Without
    -- `final` there is nothing to be done about it but stop watching.
    if not final then return false end
    return true
  end

  local screen = current_screen(self.block_id)
  if screen == SCREEN_ALTERNATE and not self.opts.alt_screen then
    -- Skip the full-screen program, as Terminator's Logger skips the
    -- alternate screen, and say that it was skipped. Its content replaces the
    -- primary screen's, so `seen` is left alone: the shell's output is still
    -- owed to the log, and comes back when the program ends.
    if not self.alt_screen then
      self.alt_screen = true
      self:note("full-screen program started; its output is not logged")
    end
    return true
  end

  if self.alt_screen then
    self.alt_screen = false
    self:note("full-screen program ended")
    -- The program may have cleared the screen on its way out, destroying what
    -- the primary screen held. The log has what it wrote before the program
    -- started, so anything the screen no longer holds is gone for good; say so
    -- rather than end as though the record were complete.
    if self.primary ~= nil and not holds(self.primary, text) then
      self:note(
        "the screen no longer holds what it did before the "
          .. "full-screen program; earlier output is missing"
      )
    end
  end

  -- While the program is up the screen is its own, so `seen` keeps holding the
  -- primary screen and the program's output is skipped without losing the
  -- shell's. Once it ends the primary screen is back and is diffed as usual.
  self.primary = text
  self:append_new(text)
  return true
end

-- Write the lines the log does not hold yet.
--
-- Lines, not bytes. A screen is a rendering, not a stream: a program that
-- prints appends, one that redraws a clock replaces a line, and `clear` removes
-- the lot. So the log keeps the screen it last saw and writes only what differs:
-- a line appended below, a line redrawn in place, or everything after a clear.
--
-- Only the lines that differ are written. A prefix diff would rewrite every line
-- after the first change, so a screen with one line still moving — a status bar
-- above output, a clock above a prompt — would repeat that output once per poll
-- for as long as the terminal ran.
function Recorder:append_new(text)
  local lines = split_lines(text)
  local seen = split_lines(self.seen)
  for i = 1, #lines do
    if lines[i] ~= seen[i] then self:write(lines[i]) end
  end
  self.seen = text
end

-- Close the log: take the tail, end it, and forget it. Once.
function Recorder:close(reason)
  if self.done then return end
  self.done = true

  local ok, err = pcall(self.capture, self, true)
  if not ok then
    self:note("final capture failed: %s", tostring(err))
  end

  self:write(ENDED, stamp() .. (reason and (" (" .. reason .. ")") or ""))
  self.log.file:close()
  unmark_recording(self.log.path)
end

-- Whether `stop` asked for this log to be closed.
function Recorder:stop_requested()
  return exists(sidecar(self.log.path, STOP))
end

-- Append to the log. A log that cannot be written says so on stderr, because
-- a silently truncated record is worse than a noisy one.
function Recorder:write(text, ...)
  if text == nil then return end
  local line = select("#", ...) > 0 and note(text, ...) or text
  local ok, err = self.log.file:write(line, "\n")
  if not ok then
    io.stderr:write(note("cannot write to log: %s", tostring(err)) .. "\n")
  end
end

function Recorder:note(message, ...)
  local line = note(message, ...)
  self.log.file:write(line, "\n")
  io.stderr:write(line, "\n")
end

-- ------------------------------------------------------------------- commands

-- Log one terminal until its program exits, capturing as it goes. This is the
-- recording itself, run in a process that can keep it: a handler and a poll.
--
-- That exit is the moment ghostty-logger's session ends, so it is the moment
-- this log ends: the tail is captured, the file is closed, and the script is
-- done. Until then the script stays alive on a handler and a poll, because a
-- script with neither exits as soon as it reaches its last line.
local function record_start(ctx, args)
  local block_id = args.block or ctx.block_id
  if block_id == nil then
    return nil, "no block to log; run this from a terminal or pass block="
  end

  local log, err = logger.open(args)
  if log == nil then return nil, err end

  local label = block_label(block_id)
  local rec = Recorder.new(block_id, label, log, args)
  rec:write(STARTED, stamp())
  rec:write(note("block %s%s", block_id, label and (" (" .. label .. ")") or ""))

  -- `timer` is declared before `finish` and the closures below, not by them:
  -- inside its own initializer the name is not in scope yet, and a function
  -- defined before a `local` captures a different name, so `finish` must see
  -- this one to cancel it.
  local timer

  -- Close the log and end the script. Without `rex.stop` the recorder would
  -- stay in `ps` forever: `rex.on` handlers cannot be removed, so a script
  -- with one never exits on its own, and every `start` would pile up.
  local function finish(reason)
    if rec.done then return end
    rec:close(reason)
    if timer ~= nil then timer:cancel() end
    rex.stop(0)
  end

  rex.on("terminal.child_exited", function(c, ev)
    if c.block_id ~= block_id then return end
    finish(("exited %s"):format(tostring(ev.exit_code)))
  end)

  mark_recording(log.path, block_id)

  -- How long to wait for the exit event before concluding the terminal was
  -- closed instead. It is what knows the exit code, and it is due within a poll.
  local EXIT_GRACE = 3
  local gone_at

  timer = rex.every(POLL_INTERVAL, function()
    -- `stop` runs in another script, so it closes the log through a file the
    -- poll can see. Without this the log stays open until the program exits.
    if rec.done then return end
    if rec:stop_requested() then return finish(STOPPED) end

    local ok, gone = pcall(rec.capture, rec, false)
    if not ok then
      io.stderr:write(note("capture failed: %s", tostring(gone)) .. "\n")
    elseif gone == false then
      -- The terminal is gone, which is both a program exiting and a terminal
      -- closed under the logger. The exit event is the one that knows the code,
      -- and `process` still reports it after the block has gone, so ask that
      -- before settling for the vaguer reason.
      gone_at = gone_at or os.time()
      local reason = last_reason(block_id)
      if reason ~= nil or os.time() - gone_at >= EXIT_GRACE then
        finish(reason or TERMINAL_CLOSED)
      end
    end
  end)

  return { path = log.path, block_id = block_id, label = label }
end

-- The action and the CLI both reach `start` through here. Run as a script
-- (`rex do`), the recording happens in this process. Run as an action - a key
-- or the palette - the action's context has no event handlers and its timers
-- never fire, so it cannot keep a log open: spawn a detached background
-- script that records instead, and return once it is on its way.
function logger.start(ctx, args)
  local block_id = args.block or ctx.block_id
  if block_id == nil then
    return nil, "no block to log; run this from a terminal or pass block="
  end
  -- One recording per terminal: a second `start` for a block already being
  -- logged would spawn another recorder for the same screen, and `stop` would
  -- close only one of them.
  if is_recording(block_id, log_dirs(args)) then
    return nil, ("already logging %s; stop it first"):format(block_id)
  end
  if not logger.is_script then
    local pid, err = spawn_recorder(logger.script_path, "start", args, ctx)
    if pid == nil then return nil, err end
    return { started = true, pid = pid, block_id = block_id }
  end
  return record_start(ctx, args)
end

-- Log one terminal and stop, without waiting for its program to exit. This is
-- the CLI's shape: capture what is on the screen now, close the log, and let
-- `rex do` return, rather than staying alive holding a handler open.
function logger.capture(ctx, args)
  local block_id = args.block or ctx.block_id
  if block_id == nil then
    return nil, "no block to capture; run this from a terminal or pass block="
  end

  local log, err = logger.open(args)
  if log == nil then return nil, err end

  local label = block_label(block_id)
  local rec = Recorder.new(block_id, label, log, args)
  rec:write(STARTED, stamp())
  rec:write(note("block %s%s", block_id, label and (" (" .. label .. ")") or ""))

  local ok, capture_err = pcall(rec.capture, rec, true)
  if not ok then
    rec:note("capture failed: %s", tostring(capture_err))
  end
  rec:close()

  return { path = log.path, block_id = block_id, label = label }
end

-- Stop logging a terminal, the way Terminator's Logger's Stop Logger does.
--
-- The recording lives in another script, so this cannot close its file from
-- here. It leaves a stop file beside each log the recording announced, and
-- those recordings take their tail and close on their next capture. Every
-- recording of the block is stopped, not just the first, so a stray duplicate
-- cannot keep writing after a stop. A marker whose recorder has died is
-- withdrawn rather than signalled, so a crash or a kill does not leave the
-- terminal unable to start again.
function logger.stop(ctx, args)
  local block_id = args.block or ctx.block_id
  local paths = all_recordings(block_id, log_dirs(args))
  if #paths == 0 then
    local who = tostring(block_id or "this terminal")
    return nil, ("nothing is logging %s; start it first"):format(who)
  end

  local stopped
  for _, path in ipairs(paths) do
    local pid = marker_pid(path)
    if pid == nil or not process_alive(pid) then
      -- The recorder is gone; withdraw the stale marker instead of signalling
      -- a process that is not there to read the stop file.
      unmark_recording(path)
    else
      local marker = io.open(sidecar(path, STOP), "w")
      if marker ~= nil then
        marker:write(block_id or "", "\n")
        marker:close()
        stopped = path
      end
    end
  end
  if stopped == nil then
    return nil,
      ("nothing is logging %s; start it first"):format(tostring(block_id or "this terminal"))
  end
  return { stopped = true, block_id = block_id, path = stopped }
end

-- What this session is logging, for a keybind with nowhere to put an answer.
function logger.status(ctx, args)
  return {
    session_id = ctx.session_id,
    block_id = args.block or ctx.block_id,
    terminals = terminal_blocks(),
  }
end

-- Log every terminal in the session, for as long as the script runs. This is
-- the recording itself, run in a process that can keep it: a handler and a
-- poll. It is Terminator's Logger simply being on: no command to run, no
-- session to start inside, and a terminal that opens later is picked up too.
local function record_watch(ctx, args)
  -- Refused up front, before anything is opened: an explicit -o names one file,
  -- which every terminal would then open with "w" and truncate the logs of the
  -- ones before it. `--dir` is what says where a session's logs go.
  if args.output ~= nil then
    return nil,
      "watch logs each terminal to its own file; use --dir, not -o " .. tostring(args.output)
  end

  local recorders = {}
  local function recorder_for(block_id)
    local rec = recorders[block_id]
    if rec ~= nil and not rec.done then return rec end

    local log, err = logger.open(args)
    if log == nil then
      io.stderr:write(note("cannot log %s: %s", block_id, tostring(err)) .. "\n")
      return nil
    end

    rec = Recorder.new(block_id, block_label(block_id), log, args)
    rec:write(STARTED, stamp())
    rec:write(note("block %s%s", block_id, rec.label and (" (" .. rec.label .. ")") or ""))
    recorders[block_id] = rec
    mark_recording(log.path, block_id)
    return rec
  end

  -- A terminal whose program exits gets its tail captured, then its log
  -- closed. The output is already on the screen when this arrives.
  rex.on("terminal.child_exited", function(c, ev)
    local rec = recorders[c.block_id]
    if rec == nil or rec.done then return end
    rec:close(("exited %s"):format(tostring(ev.exit_code)))
    recorders[c.block_id] = nil
  end)

  -- Anything already running is logged from now on. Output before this point
  -- is not captured, exactly as Terminator's Logger starts at the cursor.
  for _, block_id in ipairs(terminal_blocks()) do
    recorder_for(block_id)
  end

  -- A terminal that is closed leaves `terminal_blocks` at once, so a poll that
  -- only walked the live ones would never revisit its recorder and would leave
  -- its log open for good. The recorders are kept, and the ones whose terminal
  -- has gone are closed here.
  local timer
  timer = rex.every(POLL_INTERVAL, function()
    local live = {}
    for _, block_id in ipairs(terminal_blocks()) do
      live[block_id] = true
      local rec = recorders[block_id] or recorder_for(block_id)
      if rec ~= nil and not rec.done then
        if rec:stop_requested() then
          rec:close(STOPPED)
          recorders[block_id] = nil
        else
          local ok, err = pcall(rec.capture, rec, false)
          if not ok then
            io.stderr:write(note("capture failed for %s: %s", block_id, tostring(err)) .. "\n")
          end
        end
      end
    end

    -- Collected first: closing a recorder withdraws its marker, and mutating the
    -- table while walking it is not defined.
    local gone = {}
    for block_id, rec in pairs(recorders) do
      if not rec.done and not live[block_id] then
        gone[#gone + 1] = { rec, block_id }
      end
    end
    for _, pair in ipairs(gone) do
      pair[1]:close(TERMINAL_CLOSED)
      recorders[pair[2]] = nil
    end
    -- Nothing left to watch: close out and end the script. Cancelling the
    -- timer alone would leave it parked on the `rex.on` handler above, which
    -- cannot be removed, so the process would never exit.
    if next(recorders) == nil then
      timer:cancel()
      return rex.stop(0)
    end
  end)

  return { watching = true, session_id = ctx.session_id }
end

-- The action and the CLI both reach `watch` through here, for the same reason
-- `start` does: an action cannot keep the polling alive, so a detached
-- background script does the watching instead.
function logger.watch(ctx, args)
  -- Refused here too, so the action says so instead of spawning a script
  -- that would refuse the same thing a moment later.
  if args.output ~= nil then
    return nil,
      "watch logs each terminal to its own file; use --dir, not -o " .. tostring(args.output)
  end
  if not logger.is_script then
    local pid, err = spawn_recorder(logger.script_path, "watch", args, ctx)
    if pid == nil then return nil, err end
    return { watching = true, pid = pid, session_id = ctx.session_id }
  end
  return record_watch(ctx, args)
end

-- The commands this file defines, and the arguments each takes. A trailing `?`
-- marks an argument optional, as an action's `args` does.
local COMMANDS = {
  start = { block = "string?", output = "string?", dir = "string?", alt_screen = "boolean?" },
  capture = { block = "string?", output = "string?", dir = "string?", alt_screen = "boolean?" },
  stop = { block = "string?", dir = "string?", output = "string?" },
  status = { block = "string?" },
  watch = { dir = "string?", alt_screen = "boolean?" },
}

local function dispatch(name, ctx, args)
  if COMMANDS[name] == nil then
    return nil, ("unknown command %q; try start, stop, status, or watch"):format(tostring(name))
  end
  return logger[name](ctx, args)
end

-- Define each command as an action, so it can be bound to a key, appear in
-- the command palette, and be run from the CLI by name. Only when required:
-- `rex.action` is an error inside a script.
function logger.define_actions()
  for name, args in pairs(COMMANDS) do
    rex.action({
      name = "logger_" .. name,
      title = ("Rex Logger: %s"):format(name),
      description = "Log the plain-text content of a terminal to a file.",
      category = "Rex Logger",
      keywords = "logger log terminal record",
      args = args,
      run = function(ctx, cmd) return dispatch(name, ctx, cmd) end,
    })
  end
end

-- Bind the logger's keys, but only the chords no other binding already holds.
-- `rex.bindings()` lists every binding in force when the module is required,
-- so a user's own keys are never taken over; a chord that is taken is skipped
-- and reported. Returns the chords that were skipped.
function logger.bind_keys()
  local taken = {}
  for _, entry in pairs(rex.bindings()) do
    if type(entry) == "table" and entry.key ~= nil then
      taken[entry.key] = true
    end
  end
  local skipped = {}
  for _, bind in ipairs(KEYBINDS) do
    local key, action = bind[1], bind[2]
    if taken[key] then
      skipped[#skipped + 1] = key
      rex.log("warn", ("rex-logger: %s is already bound; the key was not taken"):format(key))
    else
      rex.bind(key, action)
    end
  end
  return skipped
end

-- Running this file directly: `rex do logger.lua --args '{"command":"start"}'`.
-- The command is an argument rather than a positional, because `rex do` reads
-- every bare word after the script as KEY=VALUE.
local function main()
  local args = rex.args or {}
  -- The session comes from `-s`, which `rex do` resolves before the script
  -- runs; the recorder is spawned pointed at the session the action ran in.
  local ctx = { session_id = rex.session_id, block_id = rex.block_id }

  local result, err = dispatch(args.command or "watch", ctx, args)
  if result == nil then
    io.stderr:write("rex-logger: " .. tostring(err) .. "\n")
    rex.stop(1)
    return
  end
  print(rex.json.encode(result))
end

-- A module when required, a CLI when run. `arg` is nil either way, and Rex
-- prints whatever the chunk returns, which cannot encode the functions in
-- this table, so the CLI path must return before reaching that.
--
-- The two are told apart by how the chunk was entered: `rex do` runs it as
-- `main`, `require` runs it as `Lua`. This has to be read here, at the top
-- level of the chunk: inside a function the frame is always `Lua`.
local as_script = debug and debug.getinfo and debug.getinfo(1, "S")
local script = as_script ~= nil and as_script.what == "main"

-- Whether this process can keep a recording: a script run with `rex do` can,
-- an action running from the configuration file cannot. `start` and `watch`
-- read this to decide whether to record here or spawn a background script.
logger.is_script = script

-- This file's own path, so a spawned recorder can be pointed at it. Read from
-- the chunk header; `require` and `rex do` both fill it in.
logger.script_path = as_script and as_script.source:match("^@?(.+)$") or nil

if script then
  main()
  return
end

-- The keys, bound when the module is required, so one require is all a user's
-- init.lua needs. Ctrl, not Cmd, so they work on every platform. A chord that
-- is already bound is left to the user and reported.
local skipped = logger.bind_keys()
if #skipped > 0 then
  rex.log("warn", ("rex-logger: keys not bound: %s"):format(table.concat(skipped, ", ")))
end

-- `logger_watch` gets no key: it is started from the palette or `rex do`.
logger.define_actions()
return logger
