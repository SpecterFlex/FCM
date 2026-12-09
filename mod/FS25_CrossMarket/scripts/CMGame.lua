-- CMGame.lua (3 of 9, spec 11.1): the only module that touches FS25 engine APIs.
-- Every function below is a best-effort adapter: candidates are probed with pcall and
-- failures degrade to nil/false, never crashing the mod. VERIFY markers list the exact
-- engine calls that must be confirmed against FS25 (spec 11.10).

CM = CM or {}

-- Engine adapter namespace (contract listed in spec 11.8).
CM.Game = {}

-- True when running on the game server side; singleplayer and host count as server (spec 11.2).
function CM.Game.isServer()
    -- VERIFY: confirm FS25 API name/semantics for detecting the server side on g_currentMission.
    if not g_currentMission then return true end -- outside a save nothing needs the exchange anyway
    if g_currentMission.isServer ~= nil then return g_currentMission.isServer == true end
    if g_currentMission.isClient ~= nil then return g_currentMission.isClient == false end
    return true
end

-- Farm object by id, or nil (VERIFY: g_farmManager:getFarmById in FS25).
function CM.Game._farm(farmId)
    if g_farmManager and type(g_farmManager.getFarmById) == "function" then
        local ok, farm = pcall(g_farmManager.getFarmById, g_farmManager, farmId)
        if ok then return farm end
    end
    return nil
end

-- Farm id from a farm object (VERIFY: Farm:getId / farm.id in FS25).
function CM.Game._farmId(farm)
    if type(farm) ~= "table" and type(farm) ~= "userdata" then return nil end
    if type(farm.getId) == "function" then
        local ok, id = pcall(farm.getId, farm)
        if ok then return tonumber(id) end
    end
    return tonumber(farm.id)
end

-- Exchange directory <profile>/modSettings/FS25_CrossMarket, created if missing (spec 9.1).
function CM.Game.getSettingsDir()
    if CM.Game._settingsDir then return CM.Game._settingsDir end
    -- VERIFY: confirm the FS25 API exposing the per-mod settings directory.
    local candidates = {
        function()
            return (type(getModSettingsDirectory) == "function") and getModSettingsDirectory() or nil
        end,
        function()
            if g_currentMission and type(g_currentMission.getModSettingsDirectory) == "function" then
                return g_currentMission:getModSettingsDirectory()
            end
            return nil
        end,
        function() -- Windows fallback matching the spec 9.1 path layout.
            local up = os.getenv and os.getenv("USERPROFILE")
            if not up then return nil end
            return up .. "/Documents/My Games/FarmingSimulator2025/modSettings"
        end,
    }
    local dir = nil
    for _, fn in ipairs(candidates) do
        local ok, res = pcall(fn)
        if ok and type(res) == "string" and #res > 0 then
            local name = CM.Config.exchangeDirName
            if res:sub(-#name) == name then dir = res else dir = res .. "/" .. name end
            break
        end
    end
    if not dir then dir = "./modSettings/" .. CM.Config.exchangeDirName end
    CM.Util.makeDir(dir)
    CM.Game._settingsDir = dir
    return dir
end

-- Current savegame folder, or nil/empty before the first save (spec 11.8).
function CM.Game.getSavegameDir()
    -- VERIFY: confirm the FS25 API exposing the savegame directory.
    if type(getSavegameDirectory) == "function" then
        local ok, res = pcall(getSavegameDirectory)
        if ok and type(res) == "string" then return res end
    end
    if g_currentMission and type(g_currentMission.getSavegameDirectory) == "function" then
        local ok, res = pcall(g_currentMission.getSavegameDirectory, g_currentMission)
        if ok and type(res) == "string" then return res end
    end
    return nil
end

-- Game version string for the outbox header (spec 9.3).
function CM.Game.getGameVersion()
    -- VERIFY: confirm the FS25 API exposing the game version.
    if g_currentMission then
        if type(g_currentMission.getGameVersion) == "function" then
            local ok, res = pcall(g_currentMission.getGameVersion, g_currentMission)
            if ok and res ~= nil then return tostring(res) end
        end
        if g_currentMission.gameVersion ~= nil then return tostring(g_currentMission.gameVersion) end
    end
    if g_gameVersion ~= nil then return tostring(g_gameVersion) end
    return "unknown"
end

-- Economic difficulty of the save mapped to tier easy/normal/hard (spec 11.8).
function CM.Game.getTier()
    -- VERIFY: confirm the FS25 economicDifficulty API and its numeric values.
    local diff = nil
    if g_currentMission then
        if type(g_currentMission.getEconomicDifficulty) == "function" then
            local ok, res = pcall(g_currentMission.getEconomicDifficulty, g_currentMission)
            if ok and res ~= nil then diff = tonumber(res) end
        end
        if diff == nil and g_currentMission.economicDifficulty ~= nil then
            diff = tonumber(g_currentMission.economicDifficulty)
        end
    end
    diff = diff or 2
    return CM.Config.tierNames[diff] or "normal"
end

-- All farms as {id, name}, used for the outbox farms list (spec 11.8).
function CM.Game.getFarms()
    -- VERIFY: confirm g_farmManager:getFarms / Farm:getId / Farm:getName in FS25.
    local farms = {}
    if g_farmManager and type(g_farmManager.getFarms) == "function" then
        local ok, list = pcall(g_farmManager.getFarms, g_farmManager)
        if ok and type(list) == "table" then
            for _, farm in ipairs(list) do
                local id = CM.Game._farmId(farm)
                if id then
                    local name = nil
                    if type(farm.getName) == "function" then
                        local nOk, nRes = pcall(farm.getName, farm)
                        if nOk then name = nRes end
                    end
                    farms[#farms + 1] = { id = id, name = name or ("farm " .. tostring(id)) }
                end
            end
        end
    end
    return farms
end

-- True when the farm id exists on this server (spec 11.8).
function CM.Game.farmExists(farmId)
    -- VERIFY: confirm g_farmManager:getFarmById semantics in FS25.
    return CM.Game._farm(farmId) ~= nil
end

-- Farm balance in integer cents; the engine money value is divided by 100 only here (spec 2.2).
function CM.Game.getMoney(farmId)
    -- VERIFY: confirm Farm:getBalance signature and the FS25 MoneyType semantics.
    local farm = CM.Game._farm(farmId)
    if farm and type(farm.getBalance) == "function" then
        local ok, balance = pcall(farm.getBalance, farm)
        if ok and balance ~= nil then
            return math.floor(tonumber(balance) * 100 + 0.5)
        end
    end
    return nil
end

-- Credit (positive) or debit (negative) cents on a farm; returns true on success (spec 11.8).
function CM.Game.addMoney(farmId, deltaCents)
    -- VERIFY: confirm Farm:addMoney signature and MoneyType.OTHER in FS25.
    local farm = CM.Game._farm(farmId)
    if not farm or type(farm.addMoney) ~= "function" then return false end
    local amount = deltaCents / 100.0 -- cents -> game money units (spec 2.2)
    local mt = (type(MoneyType) == "table" and MoneyType.OTHER) or nil
    local ok = pcall(farm.addMoney, farm, amount, mt)
    if not ok then ok = pcall(farm.addMoney, farm, amount) end -- retry without the type argument
    return ok and true or false
end

-- Farm id of the local player, or nil on a dedicated server (spec 11.8).
function CM.Game.localFarmId()
    -- VERIFY: confirm how FS25 maps the local player to a farm id.
    if not g_localPlayer then return nil end
    if g_localPlayer.farmId ~= nil then return tonumber(g_localPlayer.farmId) end
    local userId = nil
    if type(g_localPlayer.getUser) == "function" then
        local ok, user = pcall(g_localPlayer.getUser, g_localPlayer)
        if ok and user then
            if type(user.getUserId) == "function" then
                local uOk, uId = pcall(user.getUserId, user)
                if uOk then userId = tonumber(uId) end
            elseif user.userId ~= nil then
                userId = tonumber(user.userId)
            end
        end
    end
    if userId ~= nil and g_farmManager and type(g_farmManager.getFarmByUserId) == "function" then
        local ok, farm = pcall(g_farmManager.getFarmByUserId, g_farmManager, userId)
        if ok and farm then return CM.Game._farmId(farm) end
    end
    return nil
end

-- Farm id owning a network connection (spec 11.8, 11.2).
function CM.Game.farmIdOfConnection(connectionId)
    -- VERIFY: confirm the FS25 API mapping connections to users/farms.
    if g_farmManager and type(g_farmManager.getFarmByConnectionId) == "function" then
        local ok, farm = pcall(g_farmManager.getFarmByConnectionId, g_farmManager, connectionId)
        if ok and farm then return CM.Game._farmId(farm) end
    end
    return nil
end

-- Show a message to the local player(s); broadcast fallback when per-farm targeting is unknown.
function CM.Game.showMessage(text)
    -- VERIFY: confirm the FS25 in-game notification API (per-farm targeting preferred).
    if g_currentMission and type(g_currentMission.addIngameNotification) == "function" then
        local level = (FSBaseMission and FSBaseMission.INGAME_NOTIFICATION_IMPORTANT) or 1
        local ok = pcall(g_currentMission.addIngameNotification, g_currentMission, level, text)
        if ok then return true end
    end
    if g_messageCenter and type(g_messageCenter.publishMessage) == "function" then
        local mt = (type(MessageType) == "table" and MessageType.Info) or nil
        local ok = pcall(g_messageCenter.publishMessage, g_messageCenter, mt, text)
        if ok then return true end
    end
    print("[CrossMarket] " .. tostring(text)) -- last resort: game log
    return true
end

-- World position (x, z) of the local player, or nil (spec 11.8).
function CM.Game.localPlayerPosition()
    -- VERIFY: confirm the FS25 player position API.
    local player = g_localPlayer
    if not player then return nil end
    if type(player.getWorldPosition) == "function" then
        local ok, x, y, z = pcall(player.getWorldPosition, player)
        if ok and x then return tonumber(x), tonumber(z) end
    end
    if type(player.getTranslation) == "function" then
        local ok, x, y, z = pcall(player.getTranslation, player)
        if ok and x then return tonumber(x), tonumber(z) end
    end
    if player.position then return tonumber(player.position[1]), tonumber(player.position[3]) end
    return nil
end

-- FillType index for a sku (mapping per spec 11.8).
function CM.Game.getfillTypeIndex(sku)
    -- VERIFY: confirm FS25 FillType enum constant names and value type.
    local constName = CM.Config.fillTypeBySku[sku]
    if not constName or type(FillType) ~= "table" then return nil end
    local value = FillType[constName]
    if type(value) == "number" then return value end
    return nil
end

-- Base game prices per sku in integer cents per litre (spec 11.5, 11.8).
function CM.Game.basePrices()
    -- VERIFY: confirm the FS25 fill price field (pricePerLiter) and its money unit.
    local prices = {}
    if type(FillType) ~= "table" then return prices end
    for _, sku in ipairs(CM.Config.skus) do
        local constName = CM.Config.fillTypeBySku[sku]
        local entry = FillType[constName]
        if type(entry) == "table" and entry.pricePerLiter ~= nil then
            local p = tonumber(entry.pricePerLiter)
            if p then prices[sku] = math.floor(p * 100 + 0.5) end -- money units -> cents
        end
    end
    return prices
end

-- All vehicles known to the engine (VERIFY: vehicle collection API in FS25).
function CM.Game._allVehicles()
    local vehicles = {}
    if type(g_vehicles) == "table" then
        for _, v in pairs(g_vehicles) do
            if type(v) == "table" or type(v) == "userdata" then vehicles[#vehicles + 1] = v end
        end
    elseif g_vehicleManager and type(g_vehicleManager.getVehicles) == "function" then
        local ok, list = pcall(g_vehicleManager.getVehicles, g_vehicleManager)
        if ok and type(list) == "table" then
            for _, v in ipairs(list) do vehicles[#vehicles + 1] = v end
        end
    end
    return vehicles
end

-- Farm id owning a vehicle (VERIFY: getFarmId / owner farm field in FS25).
function CM.Game._vehicleFarmId(v)
    if type(v) ~= "table" and type(v) ~= "userdata" then return nil end
    if type(v.getFarmId) == "function" then
        local ok, id = pcall(v.getFarmId, v)
        if ok then return tonumber(id) end
    end
    return tonumber(v.farmId)
end

-- World x/z of a vehicle, or nil (VERIFY: root node translation APIs in FS25).
function CM.Game._worldPos(v)
    if type(v.getWorldPosition) == "function" then
        local ok, x, y, z = pcall(v.getWorldPosition, v)
        if ok and x then return tonumber(x), tonumber(z) end
    end
    if type(v.getTranslation) == "function" then
        local ok, x, y, z = pcall(v.getTranslation, v)
        if ok and x then return tonumber(x), tonumber(z) end
    end
    if v.position then return tonumber(v.position[1]), tonumber(v.position[3]) end
    return nil, nil
end

-- Vehicles of a farm within radius r of (x, z) (spec 11.8).
function CM.Game.vehiclesNear(x, z, r, farmId)
    -- VERIFY: confirm vehicle enumeration and position APIs in FS25.
    local result = {}
    if x == nil or z == nil or r == nil then return result end
    for _, v in ipairs(CM.Game._allVehicles()) do
        if CM.Game._vehicleFarmId(v) == farmId then
            local vx, vz = CM.Game._worldPos(v)
            if vx and vz then
                local dx, dz = vx - x, vz - z
                if dx * dx + dz * dz <= r * r then result[#result + 1] = v end
            end
        end
    end
    return result
end

-- All units owned by a farm (spec 11.8; fill units live on these).
function CM.Game.unitsWith(farmId)
    -- VERIFY: confirm the FS25 unit enumeration API.
    local units = {}
    for _, v in ipairs(CM.Game._allVehicles()) do
        if CM.Game._vehicleFarmId(v) == farmId then units[#units + 1] = v end
    end
    return units
end

-- Current fill level (litres) of a unit's fill unit, or nil (VERIFY: getFillUnitFillLevel).
function CM.Game.fillLevel(unit, fillIndex)
    if type(unit.getFillUnitFillLevel) == "function" then
        local ok, level = pcall(unit.getFillUnitFillLevel, unit, fillIndex)
        if ok then return tonumber(level) or 0 end
    end
    return nil
end

-- Capacity (litres) of a unit's fill unit, or nil (VERIFY: getFillUnitCapacity in FS25).
function CM.Game.fillCapacity(unit, fillIndex)
    if type(unit.getFillUnitCapacity) == "function" then
        local ok, cap = pcall(unit.getFillUnitCapacity, unit, fillIndex)
        if ok then return tonumber(cap) end
    end
    return nil
end

-- Remove up to liters of a fill type from a unit; returns litres really removed.
function CM.Game.removeFill(unit, fillIndex, liters)
    -- VERIFY: confirm FS25 fill removal API and the sign of its return value.
    if not unit or not fillIndex or not liters or liters <= 0 then return 0 end
    if type(unit.removeFillUnitFillLevel) == "function" then
        local ok, removed = pcall(unit.removeFillUnitFillLevel, unit, fillIndex, liters)
        if ok then return math.max(0, math.abs(tonumber(removed) or 0)) end
    end
    local before = CM.Game.fillLevel(unit, fillIndex) -- fallback: lower the level directly
    if before == nil then return 0 end
    local target = math.max(0, before - liters)
    if type(unit.setFillUnitFillLevel) == "function" then
        local ok = pcall(unit.setFillUnitFillLevel, unit, fillIndex, target)
        if ok then return before - target end
    end
    return 0
end

-- Add up to liters to a unit within free capacity; returns litres really added.
function CM.Game.addFill(unit, fillIndex, liters)
    -- VERIFY: confirm FS25 addFillUnitFillLevel signature and the sign of its return value.
    if not unit or not fillIndex or not liters or liters <= 0 then return 0 end
    if type(unit.addFillUnitFillLevel) == "function" then
        local ok, added = pcall(unit.addFillUnitFillLevel, unit, fillIndex, liters)
        if ok then return math.max(0, math.abs(tonumber(added) or 0)) end
    end
    local before = CM.Game.fillLevel(unit, fillIndex) -- fallback: raise the level, capped by capacity
    local capacity = CM.Game.fillCapacity(unit, fillIndex)
    if before == nil or capacity == nil then return 0 end
    local target = math.min(capacity, before + liters)
    if type(unit.setFillUnitFillLevel) == "function" then
        local ok = pcall(unit.setFillUnitFillLevel, unit, fillIndex, target)
        if ok then return target - before end
    end
    return 0
end

-- Current game language code: "ru" for Russian, else "en" (spec 11.11).
function CM.Game.getLanguage()
    -- VERIFY: confirm the FS25 language API.
    if g_languageAbbr ~= nil then
        local lang = tostring(g_languageAbbr):lower()
        return (lang:sub(1, 2) == "ru") and "ru" or "en"
    end
    if g_currentMission and g_currentMission.language ~= nil then
        local lang = tostring(g_currentMission.language):lower()
        if lang:sub(1, 2) == "ru" then return "ru" end
    end
    return CM.Config.defaultLanguage
end