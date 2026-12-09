-- CMBridge.lua (5 of 9, spec 11.1): the file exchange with the VPS agent (spec 9).
-- Per spec 9.1 the MOD WRITES outbox.xml (farms/events/acks) and READS inbox.xml and
-- market.xml written by the agent. The mod never replaces exchange files (spec 9.2 rule 2).

CM = CM or {}

-- Bridge module namespace.
CM.Bridge = {}

-- Path of outbox.xml inside the exchange directory (spec 9.1).
function CM.Bridge.outboxPath()
    return CM.Game.getSettingsDir() .. "/outbox.xml"
end

-- Path of inbox.xml inside the exchange directory (spec 9.1).
function CM.Bridge.inboxPath()
    return CM.Game.getSettingsDir() .. "/inbox.xml"
end

-- Path of market.xml inside the exchange directory (spec 9.1).
function CM.Bridge.marketPath()
    return CM.Game.getSettingsDir() .. "/market.xml"
end

-- Cached last-read documents (hash skip for market.xml via writtenAt stamp).
CM.Bridge.marketCache = nil
CM.Bridge.lastMarketStamp = nil

-- Serialize one event element (spec 9.3: unused numeric fields are written as zero).
function CM.Bridge.eventNode(ev)
    if ev.type == "prices" then
        local priceNodes = {}
        for _, p in ipairs(ev.prices or {}) do
            priceNodes[#priceNodes + 1] = CM.Util.xmlNode("price", {
                sku = p.sku or "",
                priceC = tostring(p.priceC or 0),
            })
        end
        return CM.Util.xmlNode("event", {
            opId = ev.opId or "",
            type = "prices",
            farmId = "0",
            sku = "",
            qty = "0",
            priceC = "0",
            lotId = "0",
        }, priceNodes)
    end
    return CM.Util.xmlNode("event", {
        opId = ev.opId or "",
        type = ev.type or "",
        farmId = tostring(ev.farmId or 0),
        sku = ev.sku or "",
        qty = tostring(ev.qty or 0),
        priceC = tostring(ev.priceC or 0),
        lotId = tostring(ev.lotId or 0),
    })
end

-- Rewrite outbox.xml with farms, pending events and acks (spec 9.3); direct write only.
function CM.Bridge.writeOutbox()
    local path = CM.Bridge.outboxPath()
    if not path then return false end
    local farmNodes = {}
    for _, f in ipairs(CM.Game.getFarms()) do
        farmNodes[#farmNodes + 1] = CM.Util.xmlNode("farm", {
            id = tostring(f.id),
            name = f.name or "",
            exports = table.concat(CM.State.getExports(f.id), ","),
        })
    end
    local eventNodes = {}
    for _, ev in ipairs(CM.State.eventList()) do
        eventNodes[#eventNodes + 1] = CM.Bridge.eventNode(ev)
    end
    local ackNodes = {}
    for _, a in ipairs(CM.State.ackList()) do
        ackNodes[#ackNodes + 1] = CM.Util.xmlNode("ack", {
            commandId = tostring(a.commandId),
            ok = CM.Util.boolText(a.ok),
            reason = a.reason or "",
        })
    end
    local root = CM.Util.xmlNode("outbox", {
        version = "1",
        saveUid = CM.State.ensureSaveUid(),
        tier = CM.Game.getTier(),
        opCounter = tostring(CM.State.data.opCounter),
        gameVersion = CM.Game.getGameVersion(),
        modVersion = CM.Config.modVersion,
        writtenAt = CM.Util.timestamp(),
    }, {
        CM.Util.xmlNode("farms", {}, farmNodes),
        CM.Util.xmlNode("events", {}, eventNodes),
        CM.Util.xmlNode("acks", {}, ackNodes),
    })
    return CM.Util.writeDirect(path, CM.Util.xmlSerialize(root))
end

-- Parse inbox.xml into {status, reason, commands, results, ackConfirmed} (spec 9.4).
function CM.Bridge.parseInbox(root)
    local data = {
        status = root.attrs.status or "unknown",
        reason = root.attrs.reason or "",
        commands = {},
        results = {},
        ackConfirmed = {},
    }
    for _, child in ipairs(root.children) do
        if child.name == "commands" then
            for _, c in ipairs(child.children) do
                if c.name == "command" then
                    data.commands[#data.commands + 1] = {
                        id = tonumber(c.attrs.id) or 0,
                        type = c.attrs.type or "",
                        farmId = tonumber(c.attrs.farmId) or 0,
                        amountC = tonumber(c.attrs.amountC) or 0,
                        orderId = c.attrs.orderId or "",
                        lotId = c.attrs.lotId or "",
                        memo = c.attrs.memo or "",
                        attempt = tonumber(c.attrs.attempt),
                    }
                end
            end
        elseif child.name == "results" then
            for _, r in ipairs(child.children) do
                if r.name == "result" then
                    data.results[#data.results + 1] = {
                        opId = r.attrs.opId or "",
                        ok = r.attrs.ok == "true",
                        error = r.attrs.error or "",
                        lotId = r.attrs.lotId,
                        orderId = r.attrs.orderId,
                        pendingFeeC = tonumber(r.attrs.pendingFeeC),
                        returnedToPickup = tonumber(r.attrs.returnedToPickup),
                    }
                end
            end
        elseif child.name == "ackConfirmed" then
            for _, a in ipairs(child.children) do
                if a.name == "ack" then
                    data.ackConfirmed[#data.ackConfirmed + 1] = tonumber(a.attrs.commandId) or 0
                end
            end
        end
    end
    return data
end

-- Read inbox.xml; returns the parsed document or nil when missing/broken (reader skips a tick).
function CM.Bridge.readInbox()
    local text = CM.Util.readFile(CM.Bridge.inboxPath())
    if not text then return nil end
    local ok, root = pcall(CM.Util.xmlParse, text)
    if not ok or not root or root.name ~= "inbox" then return nil end
    return CM.Bridge.parseInbox(root)
end

-- Parse market.xml into {tier, feeBps, placementFeeBps, catalog, lots, pickups} (spec 9.5).
function CM.Bridge.parseMarket(root)
    local data = {
        tier = root.attrs.tier or "normal",
        feeBps = tonumber(root.attrs.feeBps) or 0,
        placementFeeBps = tonumber(root.attrs.placementFeeBps) or 0,
        catalog = {},
        lots = {},
        pickups = {},
    }
    for _, child in ipairs(root.children) do
        if child.name == "catalog" then
            for _, c in ipairs(child.children) do
                if c.name == "item" then
                    data.catalog[#data.catalog + 1] = {
                        sku = c.attrs.sku or "",
                        unit = c.attrs.unit or "liter",
                        minLot = tonumber(c.attrs.minLot) or 0,
                        minBuy = tonumber(c.attrs.minBuy) or 0,
                        minPriceC = tonumber(c.attrs.minPriceC) or 0,
                        maxPriceC = tonumber(c.attrs.maxPriceC) or 0,
                        indexPriceC = tonumber(c.attrs.indexPriceC) or 0,
                    }
                end
            end
        elseif child.name == "lots" then
            for _, l in ipairs(child.children) do
                if l.name == "lot" then
                    data.lots[#data.lots + 1] = {
                        id = tonumber(l.attrs.id) or 0,
                        sku = l.attrs.sku or "",
                        priceC = tonumber(l.attrs.priceC) or 0,
                        qty = tonumber(l.attrs.qty) or 0,
                        farm = l.attrs.farm or "",
                        online = l.attrs.online == "true",
                    }
                end
            end
        elseif child.name == "pickups" then
            for _, p in ipairs(child.children) do
                if p.name == "cell" then
                    data.pickups[#data.pickups + 1] = {
                        farmId = tonumber(p.attrs.farmId) or 0,
                        sku = p.attrs.sku or "",
                        qty = tonumber(p.attrs.qty) or 0,
                    }
                end
            end
        end
    end
    return data
end

-- Catalog entry for a sku from the last market read, or nil (pre-checks, spec 11.5).
function CM.Bridge.catalogEntry(sku)
    local market = CM.Bridge.marketCache
    if not market then return nil end
    for _, item in ipairs(market.catalog) do
        if item.sku == sku then return item end
    end
    return nil
end

-- Lot by id from the last market read, or nil (buy pre-checks, spec 11.5).
function CM.Bridge.lotById(lotId)
    local market = CM.Bridge.marketCache
    if not market then return nil end
    for _, lot in ipairs(market.lots) do
        if lot.id == lotId then return lot end
    end
    return nil
end

-- Pickup cell quantity for farm+sku from the last market read (withdraw pre-checks).
function CM.Bridge.pickupQty(farmId, sku)
    local market = CM.Bridge.marketCache
    if not market then return 0 end
    for _, cell in ipairs(market.pickups) do
        if cell.farmId == farmId and cell.sku == sku then return cell.qty end
    end
    return 0
end

-- Read market.xml, skipping the re-parse when writtenAt is unchanged (spec 9.5).
function CM.Bridge.readMarket()
    local text = CM.Util.readFile(CM.Bridge.marketPath())
    if not text then return nil end
    local ok, root = pcall(CM.Util.xmlParse, text)
    if not ok or not root or root.name ~= "market" then return nil end
    local stamp = root.attrs.writtenAt
    if stamp and stamp == CM.Bridge.lastMarketStamp then
        return CM.Bridge.marketCache
    end
    CM.Bridge.lastMarketStamp = stamp
    CM.Bridge.marketCache = CM.Bridge.parseMarket(root)
    return CM.Bridge.marketCache
end

-- Read inbox and market and hand the data to the controller (called from the main tick).
function CM.Bridge.tick()
    local inbox = CM.Bridge.readInbox()
    if inbox then
        CM.Controller.handleInbox(inbox)
    end
    CM.Bridge.readMarket()
end