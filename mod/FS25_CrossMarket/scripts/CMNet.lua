-- CMNet.lua (7 of 9, spec 11.1): multiplayer networking (spec 11.7) + client cache.
-- Server-side logic stays local (singleplayer and host are the server). Clients receive
-- CMSyncEvent snapshots and send CMRequestEvent actions. NOTE: file-protocol retry/backoff
-- bookkeeping is the agent's job (spec 9.7, 10), so CMNet has no file duties at all.
-- The FS25 network transport for custom events could not be confirmed offline: every
-- candidate is pcall'd and logged once, degrading to "server console only" (see VERIFY).

CM = CM or {}

-- Network module namespace.
CM.Net = {}

-- Client-side cache of the last received snapshot (spec 11.1 "client cache").
CM.Net.clientState = nil

-- Last notice seq shown on this client (spec 11.7: remember the last seq).
CM.Net.lastNoticeSeq = 0

-- Snapshot dirty flag: a broadcast goes out on the next tick when set.
CM.Net.dirty = false

-- Time of the last broadcast; broadcasts are capped to once per syncIntervalSec (spec 11.7).
CM.Net.lastSyncAt = 0

-- Signature of the last broadcast; unchanged signatures suppress re-broadcasts.
CM.Net.lastSig = nil

-- Transport resolution cache: nil = not tried, false = none available, table = resolver.
CM.Net._transport = nil
CM.Net._transportLogged = false

-- Mark the snapshot dirty so the next sync tick (cap 3 s) goes out (spec 11.7).
function CM.Net.markDirty()
    CM.Net.dirty = true
end

-- Build the CMSyncEvent snapshot from market, inbox and local state (spec 11.7).
function CM.Net.buildSnapshot()
    local market = CM.Bridge.readMarket() or { catalog = {}, lots = {}, pickups = {} }
    local inbox = CM.Bridge.readInbox()
    local notices = {}
    for i = math.max(1, #CM.Controller.notices - 20), #CM.Controller.notices do
        notices[#notices + 1] = CM.Controller.notices[i]
    end
    local slots = {}
    for farmId, s in pairs(CM.State.data.slots) do
        slots[#slots + 1] = { farmId = farmId, sku = s.sku, target = s.target,
                              delivered = s.delivered, priceC = s.priceC }
    end
    return {
        tier = CM.Game.getTier(),
        status = (inbox and inbox.status) or CM.Controller.lastStatus or "unknown",
        reason = (inbox and inbox.reason) or "",
        feeBps = market.feeBps or 0,
        placementFeeBps = market.placementFeeBps or 0,
        catalog = market.catalog,
        lots = market.lots,
        pickups = market.pickups,
        slots = slots,
        ready = CM.State.data.ready,
        notices = notices,
    }
end

-- Cheap signature of a snapshot to detect "nothing changed" (spec 11.7).
function CM.Net.signature(snap)
    local parts = { tostring(snap.status), tostring(snap.reason), tostring(snap.feeBps),
                    tostring(snap.placementFeeBps), tostring(#snap.lots), tostring(#snap.catalog),
                    tostring(#snap.pickups), tostring(#snap.slots), tostring(#snap.ready) }
    for _, lot in ipairs(snap.lots) do
        parts[#parts + 1] = string.format("%d:%s:%d:%d", lot.id, lot.sku, lot.priceC, lot.qty)
    end
    for _, n in ipairs(snap.notices) do
        parts[#parts + 1] = tostring(n.seq)
    end
    return table.concat(parts, "|")
end

-- Broadcast a snapshot to clients at most every syncIntervalSec, only when changed (spec 11.7).
function CM.Net.tick()
    if not CM.Game.isServer() then return end
    local now = os.time()
    if not CM.Net.dirty then return end
    if CM.Net.lastSyncAt and (now - CM.Net.lastSyncAt) < CM.Config.syncIntervalSec then return end
    local snap = CM.Net.buildSnapshot()
    local sig = CM.Net.signature(snap)
    CM.Net.dirty = false
    if sig == CM.Net.lastSig then return end
    CM.Net.lastSig = sig
    CM.Net.lastSyncAt = now
    CM.Net.broadcast(snap)
end

-- Log the missing transport once so console players learn why networking is idle.
function CM.Net.logTransportIssue()
    if CM.Net._transportLogged then return end
    CM.Net._transportLogged = true
    CM.Util.logMessage(
        "Сетевой транспорт CrossMarket не найден; используйте консоль сервера для команд.",
        "CrossMarket network transport not found; use the server console for commands.")
end

-- Send a snapshot through the best available transport (VERIFY: FS25 event API).
function CM.Net.broadcast(snapshot)
    -- VERIFY: confirm the FS25 API for broadcasting a custom event (CMSyncEvent) to clients.
    if CM.Net._transport == false then
        CM.Net.logTransportIssue()
        return false
    end
    if CM.Net._transport == nil then
        local candidates = {
            function()
                if type(sendEvent) == "function" then
                    return function(name, payload) return sendEvent(name, payload) end
                end
                return nil
            end,
            function()
                if g_multiplayerManager and type(g_multiplayerManager.sendEvent) == "function" then
                    return function(name, payload) return g_multiplayerManager:sendEvent(name, payload) end
                end
                return nil
            end,
            function()
                if g_currentMission and type(g_currentMission.sendToClients) == "function" then
                    return function(name, payload) return g_currentMission:sendToClients(name, payload) end
                end
                return nil
            end,
        }
        for _, make in ipairs(candidates) do
            local ok, fn = pcall(make)
            if ok and type(fn) == "function" then
                CM.Net._transport = fn
                break
            end
        end
        if CM.Net._transport == nil then CM.Net._transport = false end
    end
    if CM.Net._transport == false then
        CM.Net.logTransportIssue()
        return false
    end
    local ok = pcall(CM.Net._transport, "CMSyncEvent", snapshot)
    if not ok then CM.Net._transport = false; CM.Net.logTransportIssue() end
    return ok
end

-- Send a client request action to the server (spec 11.7; VERIFY: FS25 event API).
function CM.Net.sendRequest(action, sku, qty, priceC, lotId)
    if CM.Game.isServer() then
        CM.Net.applyAction(CM.Game.localFarmId(), action, sku, qty, priceC, lotId)
        return true
    end
    -- VERIFY: confirm the FS25 API for sending a custom event (CMRequestEvent) to the server.
    if CM.Net._transport == false then
        CM.Net.logTransportIssue()
        return false
    end
    if CM.Net._transport == nil then
        local candidates = {
            function()
                if type(sendEvent) == "function" then
                    return function(name, payload) return sendEvent(name, payload) end
                end
                return nil
            end,
            function()
                if g_multiplayerManager and type(g_multiplayerManager.sendToServer) == "function" then
                    return function(name, payload) return g_multiplayerManager:sendToServer(name, payload) end
                end
                return nil
            end,
        }
        for _, make in ipairs(candidates) do
            local ok, fn = pcall(make)
            if ok and type(fn) == "function" then
                CM.Net._transport = fn
                break
            end
        end
        if CM.Net._transport == nil then CM.Net._transport = false end
    end
    if CM.Net._transport == false then
        CM.Net.logTransportIssue()
        return false
    end
    local payload = { action = action, sku = sku, qty = qty, priceC = priceC, lotId = lotId }
    local ok = pcall(CM.Net._transport, "CMRequestEvent", payload)
    if not ok then CM.Net._transport = false; CM.Net.logTransportIssue() end
    return ok
end

-- Map a CMRequestEvent action to controller calls (spec 11.7).
-- The acting farm is taken from the network connection on the server (spec 11.2).
function CM.Net.applyAction(farmId, action, sku, qty, priceC, lotId)
    if action == "open_slot" then
        CM.Controller.openSlot(farmId, sku, qty, priceC)
    elseif action == "transfer" then
        CM.Controller.transfer(farmId)
    elseif action == "finish_slot" then
        CM.Controller.finishSlot(farmId)
    elseif action == "buy" then
        CM.Controller.buy(farmId, lotId, qty)
    elseif action == "pickup" then
        CM.Controller.withdraw(farmId, sku, qty)
    elseif action == "load" then
        CM.Controller.load(farmId)
    elseif action == "cancel_lot" then
        CM.Controller.cancelLot(farmId, lotId, true)
    else
        CM.Util.logMessage("Неизвестное действие запроса: " .. tostring(action),
            "Unknown request action: " .. tostring(action))
    end
end

-- Client: apply a received snapshot to the cache and show own-farm notices (spec 11.7).
function CM.Net.receiveSnapshot(snapshot)
    CM.Net.clientState = snapshot
    if not snapshot or not snapshot.notices then return end
    local myFarmId = CM.Game.localFarmId()
    for _, notice in ipairs(snapshot.notices) do
        if notice.seq > CM.Net.lastNoticeSeq and (notice.farmId == 0 or notice.farmId == myFarmId) then
            CM.Game.showMessage(tostring(notice.text))
            CM.Net.lastNoticeSeq = notice.seq
        end
    end
end

-- Server: send the initial snapshot to a connecting client (spec 11.7, sendInitialClientState).
function CM.Net.sendInitialSnapshot()
    CM.Net.dirty = true
    CM.Net.lastSyncAt = 0
    CM.Net.tick()
end