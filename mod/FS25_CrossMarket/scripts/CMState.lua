-- CMState.lua (4 of 9, spec 11.1): in-memory state + persistence to crossMarket.xml.
-- Prices events are deliberately NOT persisted (spec 11.3); everything else survives saves.

CM = CM or {}

-- State module namespace.
CM.State = {}

-- Replace all collections with empty ones; keeps nothing between saves.
function CM.State.reset()
    CM.State.data = {
        saveUid = nil,       -- 16 hex chars identifying this save (spec 11.3)
        opCounter = 0,       -- increments per event opId (spec 9.3)
        applied = {},        -- commandId -> {ok, reason}, bounded history
        appliedOrder = {},   -- commandIds in insertion order for eviction
        events = {},         -- opId -> pending event (awaiting inbox result)
        eventOrder = {},     -- opIds in insertion order
        acks = {},           -- commandId -> {commandId, ok, reason}, until ackConfirmed
        ackOrder = {},       -- commandIds in insertion order
        pricesQueue = {},    -- prices events pending in the outbox (memory only)
        slots = {},          -- farmId -> {sku, target, delivered, priceC} (spec 11.5)
        ready = {},          -- {farmId, sku, qty, loadable} pickup cells ready to load
        points = {},         -- {type, x, z, radius} export/import points (spec 11.4)
        exports = {},        -- farmId -> "sku1,sku2" specialization lists
    }
end
CM.State.reset()

-- Ensure a saveUid exists: 16 hex chars created on first use (spec 11.3).
function CM.State.ensureSaveUid()
    if CM.State.data.saveUid then return CM.State.data.saveUid end
    local uid = CM.Util.randomHex(8) .. CM.Util.randomHex(8)
    CM.State.data.saveUid = uid
    return uid
end

-- Allocate a fresh op_id: first 8 chars of saveUid + counter + 4 random hex (spec 9.3).
function CM.State.nextOpId()
    CM.State.data.opCounter = CM.State.data.opCounter + 1
    local uid = CM.State.ensureSaveUid()
    return uid:sub(1, 8) .. tostring(CM.State.data.opCounter) .. CM.Util.randomHex(4)
end

-- Internal: record an applied command, evicting the oldest beyond the history limit.
function CM.State._addApplied(commandId, ok, reason)
    if commandId == nil then return end
    local d = CM.State.data
    if not d.applied[commandId] then
        d.appliedOrder[#d.appliedOrder + 1] = commandId
    end
    d.applied[commandId] = { ok = ok, reason = reason or "" }
    while #d.appliedOrder > CM.Config.appliedHistoryLimit do
        local old = table.remove(d.appliedOrder, 1)
        d.applied[old] = nil
    end
end

-- Public: mark a money command applied exactly once (spec 11.5).
function CM.State.markApplied(commandId, ok, reason)
    CM.State._addApplied(commandId, ok, reason)
end

-- True when the command id was already applied (money idempotency, spec 11.5).
function CM.State.wasApplied(commandId)
    return CM.State.data.applied[commandId] ~= nil
end

-- Stored result of an applied command: (ok, reason) or nil when unknown.
function CM.State.appliedResult(commandId)
    local a = CM.State.data.applied[commandId]
    if a then return a.ok, a.reason end
    return nil
end

-- Queue an ack until the VPS confirms it via ackConfirmed (spec 11.3).
function CM.State.queueAck(commandId, ok, reason)
    local d = CM.State.data
    if d.acks[commandId] then return end
    d.acks[commandId] = { commandId = commandId, ok = ok, reason = reason or "" }
    d.ackOrder[#d.ackOrder + 1] = commandId
end

-- Remove an ack after the VPS confirmed it (spec 9.6 cleanup).
function CM.State.removeAck(commandId)
    local d = CM.State.data
    if d.acks[commandId] then
        d.acks[commandId] = nil
        for i, id in ipairs(d.ackOrder) do
            if id == commandId then
                table.remove(d.ackOrder, i)
                break
            end
        end
    end
end

-- Ack record for a command, or nil.
function CM.State.ackFor(commandId)
    return CM.State.data.acks[commandId]
end

-- Ordered ack list for outbox.xml.
function CM.State.ackList()
    local d = CM.State.data
    local list = {}
    for _, id in ipairs(d.ackOrder) do list[#list + 1] = d.acks[id] end
    return list
end

-- Store a pending event (prices events go to the memory-only queue, spec 11.3).
function CM.State.addEvent(event)
    if event.type == "prices" then
        CM.State.data.pricesQueue[#CM.State.data.pricesQueue + 1] = event
        return event.opId
    end
    local d = CM.State.data
    if d.events[event.opId] then return event.opId end -- idempotent per opId
    d.events[event.opId] = event
    d.eventOrder[#d.eventOrder + 1] = event.opId
    return event.opId
end

-- Drop an event once its inbox result arrived (or a prices event was delivered).
function CM.State.removeEvent(opId)
    local d = CM.State.data
    if d.events[opId] then
        d.events[opId] = nil
        for i, id in ipairs(d.eventOrder) do
            if id == opId then
                table.remove(d.eventOrder, i)
                break
            end
        end
    end
    for i, ev in ipairs(d.pricesQueue) do
        if ev.opId == opId then
            table.remove(d.pricesQueue, i)
            break
        end
    end
end

-- Event record by opId (pending or prices), or nil.
function CM.State.getEvent(opId)
    return CM.State.data.events[opId] or CM.State._pricesEvent(opId)
end

-- Prices event by opId from the memory queue, or nil.
function CM.State._pricesEvent(opId)
    for _, ev in ipairs(CM.State.data.pricesQueue) do
        if ev.opId == opId then return ev end
    end
    return nil
end

-- All events to list in outbox.xml: pending events plus the memory prices queue.
function CM.State.eventList()
    local d = CM.State.data
    local list = {}
    for _, opId in ipairs(d.eventOrder) do list[#list + 1] = d.events[opId] end
    for _, ev in ipairs(d.pricesQueue) do list[#list + 1] = ev end
    return list
end

-- The farm's open export slot, or nil (one slot per farm, spec 11.5).
function CM.State.slot(farmId)
    return CM.State.data.slots[farmId]
end

-- Set or replace the farm's export slot {sku, target, delivered, priceC}.
function CM.State.setSlot(farmId, slot)
    CM.State.data.slots[farmId] = slot
end

-- Close (remove) the farm's export slot.
function CM.State.clearSlot(farmId)
    CM.State.data.slots[farmId] = nil
end

-- Add litres to a farm's ready cell, merging entries with the same farm+sku.
function CM.State.addReady(farmId, sku, qty)
    if not qty or qty <= 0 then return end
    local d = CM.State.data
    for _, r in ipairs(d.ready) do
        if r.farmId == farmId and r.sku == sku then
            r.qty = r.qty + qty
            return
        end
    end
    d.ready[#d.ready + 1] = { farmId = farmId, sku = sku, qty = qty, loadable = true }
end

-- Total ready litres for a farm+sku (0 when none).
function CM.State.readyQty(farmId, sku)
    local total = 0
    for _, r in ipairs(CM.State.data.ready) do
        if r.farmId == farmId and r.sku == sku then total = total + r.qty end
    end
    return total
end

-- Remove the ready entry for a farm+sku entirely (when the cell is exhausted).
function CM.State.removeReady(farmId, sku)
    local d = CM.State.data
    for i, r in ipairs(d.ready) do
        if r.farmId == farmId and r.sku == sku then
            table.remove(d.ready, i)
            return
        end
    end
end

-- Append an export/import point {type, x, z, radius} (spec 11.4); returns its number.
function CM.State.addPoint(pointType, x, z, radius)
    local d = CM.State.data
    d.points[#d.points + 1] = {
        type = pointType,
        x = x,
        z = z,
        radius = radius or CM.Config.defaultPointRadius,
    }
    return #d.points
end

-- Remove point number i (1-based); returns true on success.
function CM.State.removePoint(i)
    local d = CM.State.data
    if i >= 1 and i <= #d.points then
        table.remove(d.points, i)
        return true
    end
    return false
end

-- Points of one type ("export" or "import"), order preserved.
function CM.State.pointsOfType(pointType)
    local list = {}
    for _, p in ipairs(CM.State.data.points) do
        if p.type == pointType then list[#list + 1] = p end
    end
    return list
end

-- Declare the farm's specialization as a comma-separated sku list (spec 11.3).
function CM.State.setExports(farmId, skuCsv)
    CM.State.data.exports[farmId] = skuCsv or ""
end

-- Specialization list for a farm; empty list means "unrestricted" (spec 6.3).
function CM.State.getExports(farmId)
    local list = {}
    local csv = CM.State.data.exports[farmId]
    if csv then
        for sku in csv:gmatch("[^,]+") do list[#list + 1] = sku end
    end
    return list
end

-- True when sku is allowed for the farm (empty exports list allows any sku).
function CM.State.exportsAllow(farmId, sku)
    local list = CM.State.getExports(farmId)
    if #list == 0 then return true end
    for _, s in ipairs(list) do
        if s == sku then return true end
    end
    return false
end

-- Path of crossMarket.xml inside the save folder, or nil before the first save.
function CM.State.path()
    local dir = CM.Game.getSavegameDir()
    if not dir or dir == "" then return nil end
    return dir .. "/crossMarket.xml"
end

-- Serialize the whole state to XML text (crossMarket.xml format, spec 11.3).
function CM.State.toXml()
    local d = CM.State.data
    local appliedNodes = {}
    for _, commandId in ipairs(d.appliedOrder) do
        local a = d.applied[commandId]
        appliedNodes[#appliedNodes + 1] = CM.Util.xmlNode("entry", {
            commandId = tostring(commandId),
            ok = CM.Util.boolText(a.ok),
            reason = a.reason or "",
        })
    end
    local eventNodes = {}
    for _, opId in ipairs(d.eventOrder) do
        local ev = d.events[opId]
        eventNodes[#eventNodes + 1] = CM.Util.xmlNode("event", {
            opId = ev.opId,
            type = ev.type,
            farmId = tostring(ev.farmId or 0),
            sku = ev.sku or "",
            qty = tostring(ev.qty or 0),
            priceC = tostring(ev.priceC or 0),
            lotId = tostring(ev.lotId or 0),
        })
    end
    local ackNodes = {}
    for _, a in ipairs(CM.State.ackList()) do
        ackNodes[#ackNodes + 1] = CM.Util.xmlNode("ack", {
            commandId = tostring(a.commandId),
            ok = CM.Util.boolText(a.ok),
            reason = a.reason or "",
        })
    end
    local slotNodes = {}
    for farmId, s in pairs(d.slots) do
        slotNodes[#slotNodes + 1] = CM.Util.xmlNode("slot", {
            farmId = tostring(farmId),
            sku = s.sku or "",
            target = tostring(s.target or 0),
            delivered = tostring(s.delivered or 0),
            priceC = tostring(s.priceC or 0),
        })
    end
    local readyNodes = {}
    for _, r in ipairs(d.ready) do
        readyNodes[#readyNodes + 1] = CM.Util.xmlNode("ready", {
            farmId = tostring(r.farmId),
            sku = r.sku or "",
            qty = tostring(r.qty or 0),
            loadable = CM.Util.boolText(r.loadable),
        })
    end
    local pointNodes = {}
    for _, p in ipairs(d.points) do
        pointNodes[#pointNodes + 1] = CM.Util.xmlNode("point", {
            type = p.type,
            x = tostring(p.x),
            z = tostring(p.z),
            radius = tostring(p.radius),
        })
    end
    local exportNodes = {}
    for farmId, csv in pairs(d.exports) do
        exportNodes[#exportNodes + 1] = CM.Util.xmlNode("export", {
            farmId = tostring(farmId),
            skus = csv or "",
        })
    end
    return CM.Util.xmlSerialize(CM.Util.xmlNode("crossMarket", { version = "1" }, {
        CM.Util.xmlNode("meta", {
            saveUid = CM.State.ensureSaveUid(),
            opCounter = tostring(d.opCounter),
        }),
        CM.Util.xmlNode("applied", {}, appliedNodes),
        CM.Util.xmlNode("events", {}, eventNodes),
        CM.Util.xmlNode("acks", {}, ackNodes),
        CM.Util.xmlNode("slots", {}, slotNodes),
        CM.Util.xmlNode("ready", {}, readyNodes),
        CM.Util.xmlNode("points", {}, pointNodes),
        CM.Util.xmlNode("exports", {}, exportNodes),
    }))
end

-- Load crossMarket.xml from the save folder into memory; false when absent/broken.
function CM.State.load()
    local path = CM.State.path()
    if not path then return false end
    local text = CM.Util.readFile(path)
    if not text then return false end
    local ok, root = pcall(CM.Util.xmlParse, text)
    if not ok or not root or root.name ~= "crossMarket" then return false end
    CM.State.reset()
    for _, child in ipairs(root.children) do
        if child.name == "meta" then
            CM.State.data.saveUid = child.attrs.saveUid
            CM.State.data.opCounter = tonumber(child.attrs.opCounter) or 0
        elseif child.name == "applied" then
            for _, e in ipairs(child.children) do
                if e.name == "entry" then
                    CM.State._addApplied(tonumber(e.attrs.commandId), e.attrs.ok == "true", e.attrs.reason or "")
                end
            end
        elseif child.name == "events" then
            for _, e in ipairs(child.children) do
                if e.name == "event" then
                    local opId = e.attrs.opId
                    CM.State.data.events[opId] = {
                        opId = opId,
                        type = e.attrs.type or "",
                        farmId = tonumber(e.attrs.farmId) or 0,
                        sku = e.attrs.sku or "",
                        qty = tonumber(e.attrs.qty) or 0,
                        priceC = tonumber(e.attrs.priceC) or 0,
                        lotId = tonumber(e.attrs.lotId) or 0,
                    }
                    CM.State.data.eventOrder[#CM.State.data.eventOrder + 1] = opId
                end
            end
        elseif child.name == "acks" then
            for _, a in ipairs(child.children) do
                if a.name == "ack" then
                    CM.State.queueAck(tonumber(a.attrs.commandId) or 0, a.attrs.ok == "true", a.attrs.reason or "")
                end
            end
        elseif child.name == "slots" then
            for _, s in ipairs(child.children) do
                if s.name == "slot" then
                    CM.State.data.slots[tonumber(s.attrs.farmId) or 0] = {
                        sku = s.attrs.sku or "",
                        target = tonumber(s.attrs.target) or 0,
                        delivered = tonumber(s.attrs.delivered) or 0,
                        priceC = tonumber(s.attrs.priceC) or 0,
                    }
                end
            end
        elseif child.name == "ready" then
            for _, r in ipairs(child.children) do
                if r.name == "ready" then
                    CM.State.data.ready[#CM.State.data.ready + 1] = {
                        farmId = tonumber(r.attrs.farmId) or 0,
                        sku = r.attrs.sku or "",
                        qty = tonumber(r.attrs.qty) or 0,
                        loadable = r.attrs.loadable == "true",
                    }
                end
            end
        elseif child.name == "points" then
            for _, p in ipairs(child.children) do
                if p.name == "point" then
                    CM.State.data.points[#CM.State.data.points + 1] = {
                        type = p.attrs.type or "export",
                        x = tonumber(p.attrs.x) or 0,
                        z = tonumber(p.attrs.z) or 0,
                        radius = tonumber(p.attrs.radius) or CM.Config.defaultPointRadius,
                    }
                end
            end
        elseif child.name == "exports" then
            for _, e in ipairs(child.children) do
                if e.name == "export" then
                    CM.State.data.exports[tonumber(e.attrs.farmId) or 0] = e.attrs.skus or ""
                end
            end
        end
    end
    if not CM.State.data.saveUid then CM.State.ensureSaveUid() end
    return true
end

-- Persist the state with an atomic-ish write (tmp + rename, spec 11.3).
function CM.State.save()
    local path = CM.State.path()
    if not path then return false end
    return CM.Util.writeAtomic(path, CM.State.toXml())
end