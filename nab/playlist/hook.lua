-- Lets Nab say what each playlist entry opens.
--
-- Before mpv opens an entry, this asks Nab about it with a `nab-open <entry>`
-- script message and holds the file back until the answer comes in as
-- `nab-opened <entry> <url> <options>`: `url` is what to open in the entry's
-- place (empty to open the entry as it is), and `options` a JSON object of
-- options to set for this file only. That gives Nab the chance to resolve an
-- entry it queued without knowing its address yet, and to follow along when
-- mpv moves through its playlist of its own accord.
--
-- `nab-playlist-ready` goes out once all of this is in place.

local utils = require "mp.utils"

-- Below ytdl_hook's, so it sees the address Nab answered with.
local PRIORITY = 5
-- How often to check whether mpv still wants the entry it is waiting on.
local ABORT_CHECK_SECONDS = 0.1

-- The {entry, hook} Nab hasn't answered for yet.
local waiting = nil
local abort_check = nil

local function release()
    local hook = waiting.hook
    waiting = nil
    abort_check:kill()
    hook:cont()
end

-- Nab may take a while over an answer. mpv can't move on to another entry, or
-- quit, until this lets go of the one it has given up on, and it doesn't
-- announce giving up: the property has to be asked for.
abort_check = mp.add_periodic_timer(ABORT_CHECK_SECONDS, function()
    if waiting and mp.get_property_bool("playback-abort") then
        release()
    end
end)
abort_check:kill()

mp.add_hook("on_load", PRIORITY, function(hook)
    local entry = mp.get_property("stream-open-filename", "")
    waiting = {entry = entry, hook = hook}
    hook:defer()
    abort_check:resume()
    mp.commandv("script-message", "nab-open", entry)
end)

mp.register_script_message("nab-opened", function(entry, url, options)
    -- An answer to a question mpv has since stopped asking.
    if not waiting or waiting.entry ~= entry then
        return
    end
    if url and url ~= "" then
        mp.set_property("stream-open-filename", url)
    end
    for name, value in pairs(utils.parse_json(options or "{}") or {}) do
        mp.set_property("file-local-options/" .. name, value)
    end
    release()
end)

mp.commandv("script-message", "nab-playlist-ready")
