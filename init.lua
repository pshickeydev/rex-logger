-- rex-logger: log the plain-text content of terminals to files.
--
-- Add to ~/.config/rex/init.lua, or require this file from it:
--
--   require("/path/to/rex-logger")
--
-- This file is installed as Rex's init.lua only when the user has none of
-- their own. Requiring logger.lua below is all it takes: the actions are
-- defined and the keys bound by that one require.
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

-- The keys are bound by `require("logger")` itself, so this file needs only
-- the require: Ctrl+Shift+L starts, Ctrl+Alt+L stops, Ctrl+Shift+Alt+L
-- captures. `logger_watch` gets no key; it is run from the palette or CLI.
local logger = require("logger")
