-- Samples the playing video for Nab's ambient lighting.
--
-- Nab sets `user-data/nab/ambient/rate` to the number of samples it wants per
-- second (0 or unset turns sampling off) and observes
-- `user-data/nab/ambient/frame`, where each sample lands as a coarse grid of
-- the picture: {w, h, rgb}, `rgb` being w*h pixels in row order, hex encoded.
-- `frame` is false while there is no picture to sample. All colour work
-- happens on Nab's side; this only has to be cheap.

local msg = require "mp.msg"

local RATE = "user-data/nab/ambient/rate"
local FRAME = "user-data/nab/ambient/frame"
local GRID_W, GRID_H = 32, 18
-- A grab copies the whole picture out of the renderer, which stalls it for the
-- duration. Waiting this many times longer than the grab took before the next
-- one keeps big pictures from costing playback its smoothness.
local REST_FACTOR = 4

local rate = 0
local paused = false
local timer = nil

-- Publishes one sample and returns how long the grab took, in seconds.
local function sample()
    -- Audio-only files have nothing to grab, and asking anyway logs an error.
    if not mp.get_property_native("video-params/w") then
        mp.set_property_native(FRAME, false)
        return 0
    end
    local started = mp.get_time()
    -- "video" leaves subtitles and the OSD out. The renderer hands back what
    -- it would show on an SDR screen (HDR already tone-mapped), as bgr0.
    local shot = mp.command_native({"screenshot-raw", "video"})
    if not shot then
        return 0
    end
    local data, stride = shot.data, shot.stride
    local cells = {}
    for gy = 0, GRID_H - 1 do
        local row = math.floor((gy + 0.5) * shot.h / GRID_H) * stride
        for gx = 0, GRID_W - 1 do
            local offset = row + math.floor((gx + 0.5) * shot.w / GRID_W) * 4 + 1
            local b, g, r = data:byte(offset, offset + 2)
            cells[#cells + 1] = string.format("%02x%02x%02x", r, g, b)
        end
    end
    mp.set_property_native(FRAME, {w = GRID_W, h = GRID_H, rgb = table.concat(cells)})
    local took = mp.get_time() - started
    msg.trace(string.format("sampled %dx%d in %.1f ms", shot.w, shot.h, took * 1000))
    return took
end

local function schedule(delay)
    if timer then
        timer:kill()
        timer = nil
    end
    -- A paused picture doesn't change; `playback-restart` covers seeks.
    if rate > 0 and not paused then
        timer = mp.add_timeout(delay, function()
            schedule(math.max(1 / rate, sample() * REST_FACTOR))
        end)
    end
end

mp.observe_property(RATE, "native", function(_, value)
    rate = tonumber(value) or 0
    -- Sample right away, so switching the lights on while paused shows.
    schedule(rate > 0 and math.max(1 / rate, sample() * REST_FACTOR) or 0)
end)

mp.observe_property("pause", "bool", function(_, value)
    paused = value
    schedule(0)
end)

mp.register_event("playback-restart", function()
    if rate > 0 then
        sample()
    end
end)
