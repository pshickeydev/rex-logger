-- rex-logger: log the plain-text content of terminals to files.
--
-- Add to ~/.config/rex/init.lua, or require this file from it:
--
--   require("/path/to/rex-logger")
--
-- This defines five actions, bound below and reachable from the command
-- palette and `rex do`:
--
--   logger_start    log the focused terminal until its program exits
--   logger_capture  log the focused terminal once, then stop
--   logger_stop     stop logging the terminal, and close its log
--   logger_status   list the session's terminals
--   logger_watch    log every terminal in the session, and keep going
--
-- The implementation lives in logger.lua beside this file. It is both a module
-- and a CLI, so `rex do logger.lua --args '{"command":"capture"}'` runs the
-- same code as the `logger_capture` action.

-- `require` searches package.path, which starts out empty in Rex, so the
-- directory holding logger.lua is added here. REX_LOGGER_DIR overrides where
-- this file looks, which is how a checkout is moved without editing it.
local here = debug.getinfo(1, "S").source:match("^@?(.*)[/\\][^/\\]*$")
package.path = (here or ".") .. "/?.lua;" .. (package.path or "")

local logger = require("logger")

-- Start logging the focused terminal. Bound to Cmd+Shift+L, the same chord
-- ghostty-logger's keybind uses, so the two feel alike.
rex.bind("cmd+shift+l", "logger_start")

-- Log the focused terminal once and stop: the shape of `rex capture`, written
-- to a file instead of to stdout.
rex.bind("cmd+shift+alt+l", "logger_capture")

-- Stop logging the focused terminal, the other half of Terminator's Logger's
-- Start/Stop pair. Bound to the same chord with Shift dropped, so stopping is
-- the same reach as starting.
rex.bind("cmd+alt+l", "logger_stop")

-- Log every terminal in the session. No key: this one is started deliberately,
-- from the command palette or `rex do logger_watch`.