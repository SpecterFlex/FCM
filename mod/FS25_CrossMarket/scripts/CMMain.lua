-- CMMain.lua (9 of 9, spec 11.1): lifecycle, engine hooks, console commands, input (spec 11.6).
-- Loaded last. Every game action has a console command, so the whole flow is testable without
-- the window (spec 11.2). Engine hooks are wrapped defensively with pcall and VERIFY markers.

CM = CM or {}

-- Lifecycle module namespace.
CM.Main = {}

-- Seed the RNG once for saveUid/opId hex generation (spec 11.3).
math.randomseed(os.time())

-- Last mission object seen, used to detect save changes (spec 11.3: state loads at save start).
CM.Main._lastMission = nil

-- Console command registry: command name -> handler(tokens), tokens[1] is the name (spec 11.6).
CM.Main.commands = {}

-- True once the console command API probe finished (success or graceful fallback).
CM.Main._consoleProbed = false

-- Time of the last periodic outbox rewrite (spec 9.3: at least every outboxIntervalSec).
CM.Main._lastOutboxAt = nil

-- Hotkey registration retry counter and cap (input components appear late; spec 11.1).
CM.Main._hotkeyAttempts = 0
CM.Main._hotkeyMaxAttempts = 30
CM.Main._hotkeyRegistered = false

-- Log a console-facing message and push it as a player notice (console commands run anywhere).
function CM.Main._say(farmId, ru, en)
    CM.Util.logMessage(ru, en)
end

-- Parse a command line and run the registered cm* handler; unknown names are logged (spec 11.6).
function CM.Main.runCommand(line)
    if type(line) ~= "string" then return end
    local tokens = CM.Util.splitTokens(line)
    local name = tokens[1]
    local handler = name and CM.Main.commands[name]
    if not handler then
        CM.Util.logMessage("Неизвестная команда: " .. tostring(line),
            "Unknown command: " .. tostring(line))
        return
    end
    local ok, err = pcall(handler, tokens)
    if not ok then
        CM.Util.logMessage("Ошибка команды " .. tostring(name) .. ": " .. tostring(err),
            "Command error in " .. tostring(name) .. ": " .. tostring(err))
    end
end

-- Build an engine-console handler that accepts bare or prefixed command lines (spec 11.6).
function CM.Main.makeConsoleHandler(name)
    return function(line)
        if type(line) ~= "string" then return end
        line = line:gsub("^%s+", "")
        if line:sub(1, #name) ~= name then
            line = name .. " " .. line
        end
        CM.Main.runCommand(line)
    end
end

-- Register every cm* command with the engine console; degrades to runCommand when unknown.
function CM.Main._registerConsoleCommands()
    if CM.Main._consoleProbed then return end
    CM.Main._consoleProbed = true
    local registered = 0
    for name in pairs(CM.Main.commands) do
        local handler = CM.Main.makeConsoleHandler(name)
        local ok = false
        -- VERIFY: confirm the FS25 console command registration API (name + line handler).
        if g_console and type(g_console.addCommand) == "function" then
            ok = pcall(g_console.addCommand, g_console, name, handler) or false
        end
        if not ok and type(registerConsoleCommand) == "function" then
            ok = pcall(registerConsoleCommand, name, handler) or false
        end
        if ok then registered = registered + 1 end
    end
    if registered < 1 then
        CM.Util.logMessage(
            "API консоли не найден; команды cm* доступны вызовом CM.Main.runCommand().",
            "Console API not found; cm* commands are available via CM.Main.runCommand().")
    end
end

-- cmAddPoint export|import [x z] [radius]: add a virtual point at the player or given coords.
function CM.Main.commands.cmAddPoint(tokens)
    local pointType = tokens[2]
    if pointType ~= "export" and pointType ~= "import" then
        return CM.Controller.reject(nil)
    end
    local x, z, radius = tonumber(tokens[3]), tonumber(tokens[4]), tonumber(tokens[5])
    if not x or not z then
        x, z = CM.Game.localPlayerPosition()
    end
    if not x or not z then
        return CM.Controller.reject(nil) -- dedicated server without coords (spec 11.6)
    end
    local index = CM.State.addPoint(pointType, x, z, radius or CM.Config.defaultPointRadius)
    CM.Main._say(0,
        string.format("Точка %s #%d добавлена: x=%.1f z=%.1f радиус=%.1f м",
            pointType, index, x, z, radius or CM.Config.defaultPointRadius),
        string.format("%s point #%d added: x=%.1f z=%.1f radius=%.1f m",
            pointType, index, x, z, radius or CM.Config.defaultPointRadius))
end

-- cmListPoints: list every export/import point with its number (spec 11.6).
function CM.Main.commands.cmListPoints()
    local points = CM.State.data.points
    if #points == 0 then
        CM.Main._say(0, "Точек нет; добавьте: cmAddPoint export|import [x z] [radius]",
            "No points; add one: cmAddPoint export|import [x z] [radius]")
        return
    end
    for i, p in ipairs(points) do
        CM.Main._say(0,
            string.format("#%d %s x=%.1f z=%.1f радиус=%.1f м", i, p.type, p.x, p.z, p.radius),
            string.format("#%d %s x=%.1f z=%.1f radius=%.1f m", i, p.type, p.x, p.z, p.radius))
    end
end

-- cmRemovePoint номер: delete point number i (spec 11.6).
function CM.Main.commands.cmRemovePoint(tokens)
    local index = tonumber(tokens[2])
    if not index or not CM.State.removePoint(math.floor(index)) then
        return CM.Controller.reject(nil)
    end
    CM.Main._say(0, "Точка #" .. tostring(math.floor(index)) .. " удалена",
        "Point #" .. tostring(math.floor(index)) .. " removed")
end

-- cmSetExports farmId sku,sku: declare the farm specialization (spec 11.6, 6.3).
function CM.Main.commands.cmSetExports(tokens)
    local farmId = tonumber(tokens[2])
    local csv = tokens[3]
    if not farmId or not csv or csv == "" then return CM.Controller.reject(nil) end
    for sku in csv:gmatch("[^,]+") do
        if not CM.Config.isKnownSku(sku) then
            CM.Main._say(farmId, "Неизвестная культура: " .. sku, "Unknown crop: " .. sku)
            return
        end
    end
    CM.State.setExports(farmId, csv)
    CM.Bridge.writeOutbox() -- farms section changed, rewrite immediately (spec 9.3)
    CM.Main._say(farmId, "Специализация фермы: " .. csv, "Farm specialization: " .. csv)
    CM.Net.markDirty()
end

-- cmMarket: show current market lots and pickup cells (spec 11.6).
function CM.Main.commands.cmMarket()
    local market = CM.MarketDialog.marketData()
    if not market then
        CM.Main._say(0, "Данные рынка пока пусты", "Market data is still empty")
        return
    end
    local lots = market.lots or {}
    if #lots == 0 then
        CM.Main._say(0, "Лотов на рынке нет", "No market lots")
    end
    for _, lot in ipairs(lots) do
        CM.Main._say(0,
            string.format("Лот %d: %s — %s — %s л — %s коп./л", lot.id, lot.sku,
                tostring(lot.farm or "?"), CM.Util.groupInt(lot.qty or 0),
                CM.Util.groupInt(lot.priceC or 0)),
            string.format("Lot %d: %s — %s — %s l — %s c/l", lot.id, lot.sku,
                tostring(lot.farm or "?"), CM.Util.groupInt(lot.qty or 0),
                CM.Util.groupInt(lot.priceC or 0)))
    end
    local pickups = market.pickups or {}
    for _, cell in ipairs(pickups) do
        CM.Main._say(0,
            string.format("Ячейка фермы %d: %s — %s л", cell.farmId, cell.sku,
                CM.Util.groupInt(cell.qty or 0)),
            string.format("Farm %d cell: %s — %s l", cell.farmId, cell.sku,
                CM.Util.groupInt(cell.qty or 0)))
    end
end

-- cmSell sku литры цена_в_центах [farmId]: open an export order (spec 11.6).
function CM.Main.commands.cmSell(tokens)
    local sku, qty, priceC = tokens[2], tonumber(tokens[3]), tonumber(tokens[4])
    local farmId = tonumber(tokens[5])
    CM.Controller.openSlot(farmId, sku, qty, priceC)
end

-- cmTransfer [farmId]: move crop from vehicles near export points into the open order.
function CM.Main.commands.cmTransfer(tokens)
    CM.Controller.transfer(tonumber(tokens[2]))
end

-- cmFinish [farmId]: close the open order and send delivered litres to the market.
function CM.Main.commands.cmFinish(tokens)
    CM.Controller.finishSlot(tonumber(tokens[2]))
end

-- cmBuy lotId литры [farmId]: place a buy order for a market lot (spec 11.6).
function CM.Main.commands.cmBuy(tokens)
    CM.Controller.buy(tonumber(tokens[4]), tonumber(tokens[2]), tonumber(tokens[3]))
end

-- cmWithdraw sku литры [farmId]: request goods from the VPS pickup cell (spec 11.6).
function CM.Main.commands.cmWithdraw(tokens)
    CM.Controller.withdraw(tonumber(tokens[4]), tokens[2], tonumber(tokens[3]))
end

-- cmLoad [farmId]: load ready goods into vehicles near import points (spec 11.6).
function CM.Main.commands.cmLoad(tokens)
    CM.Controller.load(tonumber(tokens[2]))
end

-- cmCancelLot lotId [farmId]: cancel own lot; the console form is already a confirmation.
function CM.Main.commands.cmCancelLot(tokens)
    CM.Controller.cancelLot(tonumber(tokens[3]), tonumber(tokens[2]), true)
end

-- cmStatus: status, opCounter, event/ack counts and saveUid (spec 11.6).
function CM.Main.commands.cmStatus()
    local d = CM.State.data
    CM.Main._say(0,
        string.format("Статус: %s | opCounter: %d | событий: %d | ack: %d | saveUid: %s",
            tostring(CM.Controller.lastStatus or "unknown"), d.opCounter,
            #CM.State.eventList(), #d.ackOrder, tostring(d.saveUid)),
        string.format("Status: %s | opCounter: %d | events: %d | acks: %d | saveUid: %s",
            tostring(CM.Controller.lastStatus or "unknown"), d.opCounter,
            #CM.State.eventList(), #d.ackOrder, tostring(d.saveUid)))
end

-- cmOpen: open the market window (client side; no window on dedicated servers, spec 11.6).
function CM.Main.commands.cmOpen()
    CM.MarketDialog.open()
end

-- Detect a new mission/save context: reload crossMarket.xml or start clean (spec 11.3).
function CM.Main.ensureMissionContext()
    local mission = g_currentMission
    if mission == CM.Main._lastMission then return end
    CM.Main._lastMission = mission
    CM.Net.clientState = nil
    CM.Net.lastNoticeSeq = 0
    CM.Bridge.marketCache = nil
    CM.Bridge.lastMarketStamp = nil
    CM.Controller.lastStatus = nil
    CM.Controller.cancelArm = nil
    if not CM.State.load() then
        CM.State.reset()
    end
    CM.State.ensureSaveUid()
    CM.Util.logMessage("Контекст сейва: " .. tostring(mission ~= nil and "игра" or "нет сейва"),
        "Savegame context: " .. tostring(mission ~= nil and "in game" or "no save"))
end

-- Per-frame tick: server runs the file exchange, prices and sync; clients stay event-driven.
function CM.Main.onUpdate()
    CM.Main.ensureMissionContext()
    if CM.Game.isServer() then
        CM.Bridge.tick() -- inbox -> controller, market cache refresh (spec 9.4, 9.5)
        CM.Controller.maybeSendPrices() -- hourly prices event (spec 11.5)
        CM.Net.tick() -- broadcast snapshot at most every syncIntervalSec (spec 11.7)
        local now = os.time()
        if not CM.Main._lastOutboxAt or (now - CM.Main._lastOutboxAt) >= CM.Config.outboxIntervalSec then
            CM.Main._lastOutboxAt = now
            CM.Bridge.writeOutbox() -- keep outbox.xml fresh for the agent timeout (spec 9.3)
        end
    end
    if not CM.Main._hotkeyRegistered then
        CM.Main.registerHotkey()
    end
end

-- Global dispatcher for engine network events (VERIFY: FS25 event receive API, spec 11.7).
function CM.Main._onEngineEvent(name, payload)
    if name == "CMSyncEvent" then
        CM.Net.receiveSnapshot(payload)
    elseif name == "CMRequestEvent" and CM.Game.isServer() and type(payload) == "table" then
        -- The farm comes from the network connection, not from a message field (spec 11.2).
        local farmId = CM.Game.farmIdOfConnection(payload.connection)
        CM.Net.applyAction(farmId, payload.action, payload.sku, payload.qty, payload.priceC, payload.lotId)
    end
end

-- Install global dispatcher functions in case the engine calls events by name (VERIFY).
function CM.Main._installEventDispatchers()
    if CM.Main._dispatchersInstalled then return end
    CM.Main._dispatchersInstalled = true
    -- VERIFY: confirm how FS25 delivers custom network events to Lua (global names here).
    _G.CMSyncEvent = function(payload) CM.Main._onEngineEvent("CMSyncEvent", payload) end
    _G.CMRequestEvent = function(payload, connection)
        if type(payload) == "table" then payload.connection = payload.connection or connection end
        CM.Main._onEngineEvent("CMRequestEvent", payload)
    end
    -- VERIFY: confirm a mission-level event receiver registration for FS25.
    if g_currentMission and type(g_currentMission.addEventCallback) == "function" then
        pcall(g_currentMission.addEventCallback, g_currentMission, function(name, payload)
            CM.Main._onEngineEvent(name, payload)
        end)
    end
end

-- Register the Ctrl+M hotkey action CM_OPEN_MARKET (spec 11.1, 11.9); retried until capped.
function CM.Main.registerHotkey()
    if CM.Main._hotkeyRegistered or CM.Main._hotkeyAttempts >= CM.Main._hotkeyMaxAttempts then
        return
    end
    CM.Main._hotkeyAttempts = CM.Main._hotkeyAttempts + 1
    local function onAction()
        pcall(CM.MarketDialog.toggle)
    end
    -- VERIFY: confirm PlayerInputComponent.registerGlobalPlayerActionEvents and the
    -- registerActionEvent argument order in FS25 (spec 11.10).
    if PlayerInputComponent and type(PlayerInputComponent.registerGlobalPlayerActionEvents) == "function" then
        local ok = pcall(PlayerInputComponent.registerGlobalPlayerActionEvents,
            "CM_OPEN_MARKET", onAction, false, false, true)
        if ok then CM.Main._hotkeyRegistered = true end
    end
    if not CM.Main._hotkeyRegistered and g_inputBinding
        and type(g_inputBinding.registerActionEvent) == "function" then
        local ok = pcall(g_inputBinding.registerActionEvent, g_inputBinding,
            "CM_OPEN_MARKET", nil, onAction, false, false, true)
        if ok then CM.Main._hotkeyRegistered = true end
    end
end

-- Wrap one FSBaseMission method with a pcall'd CrossMarket hook (idempotent per method).
function CM.Main._wrapMethod(className, methodName, suffix, hook)
    local cls = className
    if type(cls) ~= "table" or type(cls[methodName]) ~= "function" then return false end
    local flag = "_cmWrapped" .. suffix
    if cls[flag] then return true end
    cls[flag] = true
    local original = cls[methodName]
    cls[methodName] = function(self, ...)
        local results = { pcall(original, self, ...) }
        local hookOk, hookErr = pcall(hook, self)
        if not hookOk then
            CM.Util.logMessage("Ошибка хука CrossMarket: " .. tostring(hookErr),
                "CrossMarket hook error: " .. tostring(hookErr))
        end
        if not results[1] then error(results[2]) end
        return table.unpack(results, 2, results.n or #results)
    end
    return true
end

-- Install the mission hooks: save, initial client state and per-frame update (spec 11.3, 11.7).
function CM.Main.installHooks()
    if CM.Main._hooksInstalled then return end
    CM.Main._hooksInstalled = true
    -- VERIFY: confirm FSBaseMission.saveSavegame / sendInitialClientState / update in FS25.
    CM.Main._wrapMethod(FSBaseMission, "saveSavegame", "Save", function()
        if CM.Game.isServer() then
            CM.State.save() -- state lives in the save folder (spec 11.3)
            CM.Bridge.writeOutbox()
        end
    end)
    CM.Main._wrapMethod(FSBaseMission, "sendInitialClientState", "Initial", function()
        if CM.Game.isServer() then
            CM.Net.sendInitialSnapshot() -- snapshot for a connecting client (spec 11.7)
        end
    end)
    CM.Main._wrapMethod(FSBaseMission, "update", "Update", function()
        CM.Main.onUpdate()
    end)
    CM.Main._installEventDispatchers()
end

-- Mod entry point: console commands, engine hooks and the first hotkey attempt (spec 11.1).
function CM.Main.onLoad()
    CM.Main._registerConsoleCommands()
    CM.Main.installHooks()
    CM.Main.registerHotkey()
    CM.Util.logMessage("CrossMarket v" .. CM.Config.modVersion .. " загружен",
        "CrossMarket v" .. CM.Config.modVersion .. " loaded")
end

CM.Main.onLoad()