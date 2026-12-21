-- Daikin Setpoint/On-Off/Mode/Fan -> Bridge relay (v4.1)
-- Writes changes made to the Daikin devices to the bridge's pending file;
-- the bridge reads that file and pushes the change to Onecta.
--
-- PENDING below must point to the SAME file as `pending_file` in the
-- bridge's config.json (default: ~/temp/daikin-pending.jsonl, expanded
-- from the user that runs the bridge). On this Pi that is
-- /home/pi/daikin-bridge/temp/daikin-pending.jsonl — adjust both sides
-- to one shared path, NOT /tmp: Domoticz (often root/container) and the
-- bridge (regular user) may not share /tmp consistently.
--
-- MANDATORY CUSTOMIZATION: fill in your own device names below. Each
-- Onecta unit yields 4 devices in Domoticz: Setpoint, On/Off, Mode,
-- Fan. The names must match exactly what the bridge has created
-- (see README).
--
-- Device-name suffix rules: setpoint (backwards compatible: without
-- suffix = setpoint), onoff, mode (value = selector level 10..50).

local PENDING = '/home/pi/daikin-bridge/temp/daikin-pending.jsonl'

local DEVICES = {
    'Daikin Living Room Setpoint',
    'Daikin Living Room On/Off',
    'Daikin Living Room Mode',
    'Daikin Living Room Fan',
    -- add your other units here, 4 lines per unit:
    -- 'Daikin Office Setpoint',
    -- 'Daikin Office On/Off',
    -- 'Daikin Office Mode',
    -- 'Daikin Office Fan',
}

return {
    active = true,
    on = {
        devices = DEVICES
    },
    logging = { level = domoticz.LOG_INFO, marker = 'DaikinBridge' },
    execute = function(domoticz, device)
        -- The bridge updates devices via udevice (custom update): that does
        -- NOT fire this script, so there is no echo loop. Only real changes
        -- (UI/any source) are relayed here.
        local kind, value
        local n = device.name
        if n:sub(-9) == ' Setpoint' then
            kind, value = 'setpoint', device.sValue
        elseif n:sub(-7) == ' On/Off' then
            -- on/off as a JSON string (with quotes)
            kind, value = 'onoff', string.format('"%s"', device.state:lower())
        elseif n:sub(-5) == ' Mode' then
            kind, value = 'mode', device.level
        elseif n:sub(-4) == ' Fan' then
            kind, value = 'fan', device.level
        else
            return  -- not a Daikin actuator device
        end
        local f = io.open(PENDING, 'a')
        if f then
            f:write(string.format('{"kind": "%s", "name": "%s", "value": %s}\n',
                                  kind, n, value))
            f:close()
            -- chmod 666: Domoticz runs as root; the bridge (pi) must be able
            -- to read the file. Without chmod, the well-known permission race
            -- occurs that silently loses entries.
            os.execute('chmod 666 ' .. PENDING)
            domoticz.log('Change relayed: ' .. n .. ' (' .. kind .. ') = ' .. tostring(value))
        else
            domoticz.log('ERROR: could not open ' .. PENDING)
        end
    end
}
