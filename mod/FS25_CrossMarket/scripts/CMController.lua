-- CMController.lua (6 of 9, spec 11.1): all game logic (spec 11.5).
-- Server-side only: singleplayer and host act as the server; clients send requests via CMNet.

CM = CM or {}

-- Controller module namespace.
CM.Controller = {}

-- Notice ring synced to clients (spec 11.7): {seq, farmId, text}; clients remember last seq.
CM.Controller.notices = {}
CM.Controller.noticeSeq = 0

-- Last inbox status seen, used to announce suspensions only on change (spec 11.5).
CM.Controller.lastStatus = nil

-- Time of the last prices event (hourly cadence, spec 11.5).
CM.Controller.lastPricesAt = 0

-- Arm state for the "confirm twice" cancel-lot UX rule (dialog flow only).
CM.Controller.cancelArm = nil

-- Push a notice into the sync ring, trimming it to the newest entries.
function CM.Controller.pushNotice(farmId, text)
    CM.Controller.noticeSeq = CM.Controller.noticeSeq + 1
    CM.Controller.notices[#CM.Controller.notices + 1] = {
        seq = CM.Controller.noticeSeq,
        farmId = farmId or 0,
        text = text,
    }
    while #CM.Controller.notices > 100 do
        table.remove(CM.Controller.notices, 1)
    end
end

-- Emit one player message: console gets RU+EN, in-game gets the localized line (spec 11.11).
function CM.Controller.notify(farmId, ru, en)
    CM.Util.logMessage(ru, en)
    local localized = CM.Util.playerText(ru, en)
    CM.Game.showMessage(localized)
    CM.Controller.pushNotice(farmId, localized)
end

-- Resolve the acting farm: explicit id, else the local player's farm (spec 11.6).
function CM.Controller.farmOf(farmId)
    if farmId then return tonumber(farmId) end
    return CM.Game.localFarmId()
end

-- Notify "wrong arguments" and return false (spec 11.11 helper for input validation).
function CM.Controller.reject(farmId)
    CM.Controller.notify(farmId or 0, CM.Util.both(CM.Util.msg.badArguments))
    return false
end

-- Open (or replace) an export slot after local pre-checks (spec 11.5, 6.3).
function CM.Controller.openSlot(farmId, sku, qty, priceC)
    farmId = tonumber(farmId)
    qty = tonumber(qty)
    priceC = tonumber(priceC)
    if not farmId or not CM.Config.isKnownSku(sku) or not qty or qty <= 0 or not priceC or priceC <= 0 then
        return CM.Controller.reject(farmId)
    end
    if not CM.State.exportsAllow(farmId, sku) then
        CM.Controller.notify(farmId,
            "Экспорт отклонён: культура не в специализации фермы",
            "Export rejected: crop not in the farm specialization")
        return false
    end
    local entry = CM.Bridge.catalogEntry(sku)
    if entry then
        if qty < entry.minLot then
            CM.Controller.notify(farmId,
                string.format("Лот отклонён: минимум %s л (мин. лот)", CM.Util.groupInt(entry.minLot)),
                string.format("Lot rejected: minimum %s litres (min lot)", CM.Util.groupInt(entry.minLot)))
            return false
        end
        if priceC < entry.minPriceC or priceC > entry.maxPriceC then
            CM.Controller.notify(farmId,
                string.format("Лот отклонён: цена вне коридора %s..%s коп./л",
                    CM.Util.groupInt(entry.minPriceC), CM.Util.groupInt(entry.maxPriceC)),
                string.format("Lot rejected: price outside corridor %s..%s c/l",
                    CM.Util.groupInt(entry.minPriceC), CM.Util.groupInt(entry.maxPriceC)))
            return false
        end
    end
    local slot = CM.State.slot(farmId)
    if slot and slot.delivered > 0 then
        CM.Controller.notify(farmId,
            "Заказ уже открыт; сначала завершите отправку",
            "An order is already open; finish the shipment first")
        return false
    end
    CM.State.setSlot(farmId, { sku = sku, target = qty, delivered = 0, priceC = priceC })
    CM.Controller.notify(farmId,
        string.format("Заказ открыт: %s, %s л по %s коп./л",
            CM.Config.skuName(sku, "ru"), CM.Util.groupInt(qty), CM.Util.groupInt(priceC)),
        string.format("Order opened: %s, %s litres at %s c/l",
            CM.Config.skuName(sku, "en"), CM.Util.groupInt(qty), CM.Util.groupInt(priceC)))
    CM.Net.markDirty()
    return true
end

-- Move missing crop litres from farm vehicles near export points into the open slot (spec 11.5).
function CM.Controller.transfer(farmId)
    farmId = CM.Controller.farmOf(farmId)
    if not farmId then return CM.Controller.reject(farmId) end
    local slot = CM.State.slot(farmId)
    if not slot then
        CM.Controller.notify(farmId, CM.Util.both(CM.Util.msg.noOpenOrder))
        return false
    end
    local points = CM.State.pointsOfType("export")
    if #points == 0 then
        CM.Controller.notify(farmId, CM.Util.both(CM.Util.msg.noPointNearby))
        return false
    end
    local fillIndex = CM.Game.getfillTypeIndex(slot.sku)
    if not fillIndex then
        CM.Controller.notify(farmId,
            "Не удалось определить тип груза для " .. tostring(slot.sku),
            "Could not resolve the fill type for " .. tostring(slot.sku))
        return false
    end
    local missing = slot.target - slot.delivered
    local moved = 0
    local seen = {}
    for _, point in ipairs(points) do
        for _, vehicle in ipairs(CM.Game.vehiclesNear(point.x, point.z, point.radius, farmId)) do
            if not seen[vehicle] then
                seen[vehicle] = true
                local removed = CM.Game.removeFill(vehicle, fillIndex, missing - moved)
                if removed > 0 then
                    slot.delivered = slot.delivered + removed
                    moved = moved + removed
                end
            end
        end
    end
    if moved <= 0 then
        CM.Controller.notify(farmId,
            "Нет груза в технике рядом с точкой отгрузки",
            "No crop in the vehicles near the export point")
        return false
    end
    CM.Controller.notify(farmId,
        string.format("Передано %s л; всего в заказе %s из %s л",
            CM.Util.groupInt(moved), CM.Util.groupInt(slot.delivered), CM.Util.groupInt(slot.target)),
        string.format("Moved %s litres; order holds %s of %s litres",
            CM.Util.groupInt(moved), CM.Util.groupInt(slot.delivered), CM.Util.groupInt(slot.target)))
    if slot.delivered >= slot.target then
        CM.Controller.finishSlot(farmId) -- auto-finish once the target is reached (spec 11.5)
    end
    CM.Net.markDirty()
    return true
end

-- Close the open slot and emit the export event for delivered litres (spec 11.5).
function CM.Controller.finishSlot(farmId)
    farmId = CM.Controller.farmOf(farmId)
    if not farmId then return CM.Controller.reject(farmId) end
    local slot = CM.State.slot(farmId)
    if not slot then
        CM.Controller.notify(farmId, CM.Util.both(CM.Util.msg.noOpenOrder))
        return false
    end
    CM.State.clearSlot(farmId)
    if slot.delivered <= 0 then
        CM.Controller.notify(farmId,
            "Пустой заказ закрыт; товар не отправлен",
            "Empty order closed; nothing was shipped")
        CM.Net.markDirty()
        return true
    end
    local event = {
        opId = CM.State.nextOpId(),
        type = "export",
        farmId = farmId,
        sku = slot.sku,
        qty = slot.delivered,
        priceC = slot.priceC,
        lotId = 0,
    }
    CM.State.addEvent(event)
    CM.Bridge.writeOutbox() -- immediate rewrite on change (spec 9.3)
    CM.Controller.notify(farmId,
        string.format("Заказ отправлен: %s л %s", CM.Util.groupInt(slot.delivered),
            CM.Config.skuName(slot.sku, "ru")),
        string.format("Order sent: %s litres of %s", CM.Util.groupInt(slot.delivered),
            CM.Config.skuName(slot.sku, "en")))
    CM.Net.markDirty()
    return true
end

-- Place a buy order event for a lot after pre-checks (spec 11.5, 6.5).
function CM.Controller.buy(farmId, lotId, qty)
    farmId = CM.Controller.farmOf(farmId)
    lotId = tonumber(lotId)
    qty = tonumber(qty)
    if not farmId or not lotId or not qty or qty <= 0 or qty ~= math.floor(qty) then
        return CM.Controller.reject(farmId)
    end
    local lot = CM.Bridge.lotById(lotId)
    if not lot then
        CM.Controller.notify(farmId,
            "Лот не найден в списке рынка",
            "Lot not found in the market list")
        return false
    end
    if qty > lot.qty then
        CM.Controller.notify(farmId,
            string.format("Запрошено больше, чем осталось в лоте: %s л", CM.Util.groupInt(lot.qty)),
            string.format("Requested more than the lot has left: %s litres", CM.Util.groupInt(lot.qty)))
        return false
    end
    local event = {
        opId = CM.State.nextOpId(),
        type = "order",
        farmId = farmId,
        sku = "",
        qty = qty,
        priceC = 0,
        lotId = lotId,
    }
    CM.State.addEvent(event)
    CM.Bridge.writeOutbox()
    CM.Controller.notify(farmId, CM.Util.both(CM.Util.msg.orderSent))
    CM.Net.markDirty()
    return true
end

-- Cancel own lot; two presses within 10 s confirm (spec 11.9, console passes confirmed=true).
function CM.Controller.cancelLot(farmId, lotId, confirmed)
    farmId = CM.Controller.farmOf(farmId)
    lotId = tonumber(lotId)
    if not farmId or not lotId or lotId <= 0 then return CM.Controller.reject(farmId) end
    local arm = CM.Controller.cancelArm
    local armed = (arm ~= nil) and (arm.farmId == farmId) and (arm.lotId == lotId)
        and ((os.time() - arm.at) <= 10)
    if not confirmed and not armed then
        CM.Controller.cancelArm = { farmId = farmId, lotId = lotId, at = os.time() }
        CM.Controller.notify(farmId,
            "Нажмите «Снять лот» ещё раз для подтверждения",
            "Press Cancel lot once more to confirm")
        return false
    end
    CM.Controller.cancelArm = nil
    local event = {
        opId = CM.State.nextOpId(),
        type = "cancel_lot",
        farmId = farmId,
        sku = "",
        qty = 0,
        priceC = 0,
        lotId = lotId,
    }
    CM.State.addEvent(event)
    CM.Bridge.writeOutbox()
    CM.Controller.notify(farmId, CM.Util.both(CM.Util.msg.orderSent))
    CM.Net.markDirty()
    return true
end

-- Total litres of unconfirmed pickup requests for farm+sku (withdraw pre-check, spec 11.5).
function CM.Controller.pendingPickup(farmId, sku)
    local pending = 0
    for _, ev in ipairs(CM.State.eventList()) do
        if ev.type == "pickup" and ev.farmId == farmId and ev.sku == sku then
            pending = pending + (ev.qty or 0)
        end
    end
    return pending
end

-- Request goods from the VPS pickup cell after the unconfirmed-requests pre-check (spec 11.5).
function CM.Controller.withdraw(farmId, sku, qty)
    farmId = CM.Controller.farmOf(farmId)
    qty = tonumber(qty)
    if not farmId or not CM.Config.isKnownSku(sku) or not qty or qty <= 0 or qty ~= math.floor(qty) then
        return CM.Controller.reject(farmId)
    end
    local cellQty = CM.Bridge.pickupQty(farmId, sku)
    local allowed = cellQty - CM.Controller.pendingPickup(farmId, sku)
    if qty > allowed then
        CM.Controller.notify(farmId,
            string.format("Недостаточно в ячейке выдачи: доступно %s л", CM.Util.groupInt(math.max(0, allowed))),
            string.format("Not enough in the pickup cell: %s litres available", CM.Util.groupInt(math.max(0, allowed))))
        return false
    end
    local event = {
        opId = CM.State.nextOpId(),
        type = "pickup",
        farmId = farmId,
        sku = sku,
        qty = qty,
        priceC = 0,
        lotId = 0,
    }
    CM.State.addEvent(event)
    CM.Bridge.writeOutbox()
    CM.Controller.notify(farmId,
        string.format("Запрошено %s л из ячейки выдачи", CM.Util.groupInt(qty)),
        string.format("Requested %s litres from the pickup cell", CM.Util.groupInt(qty)))
    CM.Net.markDirty()
    return true
end

-- Load ready goods into farm vehicles near import points within free capacity (spec 11.5).
function CM.Controller.load(farmId)
    farmId = CM.Controller.farmOf(farmId)
    if not farmId then return CM.Controller.reject(farmId) end
    local points = CM.State.pointsOfType("import")
    if #points == 0 then
        CM.Controller.notify(farmId, CM.Util.both(CM.Util.msg.noPointNearby))
        return false
    end
    local d = CM.State.data
    local loaded = 0
    for i = #d.ready, 1, -1 do
        local r = d.ready[i]
        if r.farmId == farmId and r.loadable and r.qty > 0 then
            local fillIndex = CM.Game.getfillTypeIndex(r.sku)
            if fillIndex then
                for _, point in ipairs(points) do
                    for _, vehicle in ipairs(CM.Game.vehiclesNear(point.x, point.z, point.radius, farmId)) do
                        local capacity = CM.Game.fillCapacity(vehicle, fillIndex)
                        local level = CM.Game.fillLevel(vehicle, fillIndex)
                        if capacity and level then
                            local free = capacity - level
                            if free > 0 then
                                local amount = math.min(r.qty, free)
                                local added = CM.Game.addFill(vehicle, fillIndex, amount)
                                if added > 0 then
                                    r.qty = r.qty - added
                                    loaded = loaded + added
                                end
                            end
                        end
                    end
                    if r.qty <= 0 then break end
                end
            end
            if r.qty <= 0 then table.remove(d.ready, i) end
        end
    end
    if loaded <= 0 then
        CM.Controller.notify(farmId,
            "Нечего загружать: нет техники рядом с точкой приёмки или нет места",
            "Nothing to load: no vehicles near the import point or no free capacity")
        return false
    end
    CM.Controller.notify(farmId,
        string.format("Загружено %s л в технику", CM.Util.groupInt(loaded)),
        string.format("Loaded %s litres into vehicles", CM.Util.groupInt(loaded)))
    CM.Net.markDirty()
    return true
end

-- Apply one result element from inbox.xml (spec 9.4, 11.5).
function CM.Controller.handleResult(result)
    local event = CM.State.getEvent(result.opId)
    if not event then
        CM.Util.logMessage("Результат для неизвестного события: " .. tostring(result.opId),
            "Result for unknown event: " .. tostring(result.opId))
        return
    end
    if event.type == "export" then
        if result.ok then
            if result.pendingFeeC and result.pendingFeeC > 0 then
                CM.Controller.notify(event.farmId, CM.Util.both(CM.Util.msg.lotPendingFee))
            else
                CM.Controller.notify(event.farmId, CM.Util.both(CM.Util.msg.lotCreated))
            end
        else
            CM.Controller.notify(event.farmId,
                CM.Util.both(CM.Util.msg.lotRejected, result.error or "unknown"))
            if not result.returnedToPickup then
                CM.State.addReady(event.farmId, event.sku, event.qty) -- goods come back (spec 11.5)
            end
        end
        CM.State.removeEvent(event.opId)
    elseif event.type == "order" then
        if result.ok then
            CM.Controller.notify(event.farmId, CM.Util.both(CM.Util.msg.orderAccepted))
        else
            CM.Controller.notify(event.farmId,
                CM.Util.both(CM.Util.msg.purchaseFailed, result.error or "unknown"))
        end
        CM.State.removeEvent(event.opId)
    elseif event.type == "pickup" then
        if result.ok then
            CM.State.addReady(event.farmId, event.sku, event.qty)
            CM.Controller.notify(event.farmId, CM.Util.both(CM.Util.msg.goodsReady))
        else
            CM.Controller.notify(event.farmId,
                "Выдача не удалась: " .. tostring(result.error or "unknown"),
                "Withdrawal failed: " .. tostring(result.error or "unknown"))
        end
        CM.State.removeEvent(event.opId)
    elseif event.type == "cancel_lot" then
        if result.ok then
            CM.Controller.notify(event.farmId, CM.Util.both(CM.Util.msg.lotCancelled))
        else
            CM.Controller.notify(event.farmId,
                "Не удалось снять лот: " .. tostring(result.error or "unknown"),
                "Could not cancel the lot: " .. tostring(result.error or "unknown"))
        end
        CM.State.removeEvent(event.opId)
    elseif event.type == "prices" then
        CM.State.removeEvent(event.opId) -- prices results are silent (spec 11.5)
    end
    CM.Net.markDirty()
end

-- Player notifications for one money command (spec 11.5: debit / credit / failures).
function CM.Controller.notifyCommandResult(cmd, ok, reason)
    local amountText = CM.Util.moneyText(tonumber(cmd.amountC) or 0)
    if ok then
        if cmd.type == "credit" then
            CM.Controller.notify(cmd.farmId, CM.Util.both(CM.Util.msg.moneyCredit, amountText))
        else
            CM.Controller.notify(cmd.farmId, CM.Util.both(CM.Util.msg.moneyDebit, amountText))
        end
    else
        if cmd.type == "credit" then
            CM.Controller.notify(cmd.farmId, CM.Util.both(CM.Util.msg.creditFailed, reason))
        else
            CM.Controller.notify(cmd.farmId, CM.Util.both(CM.Util.msg.debitFailed, reason))
        end
    end
end

-- Apply one money command from inbox.xml exactly once (spec 11.5).
function CM.Controller.handleCommand(cmd)
    local commandId = tonumber(cmd.id)
    if commandId == nil then return end
    if CM.State.wasApplied(commandId) then
        -- Repeat delivery: restore a missing ack, never apply the money twice (spec 11.5).
        if CM.State.ackFor(commandId) == nil then
            local ok, reason = CM.State.appliedResult(commandId)
            CM.State.queueAck(commandId, ok, reason)
            CM.Bridge.writeOutbox()
        end
        return
    end
    local amountC = tonumber(cmd.amountC) or 0
    local ok, reason = true, ""
    if not CM.Game.farmExists(cmd.farmId) then
        ok, reason = false, "farm_missing"
    else
        -- Balance check for DEBITS only (review M2): credits are money IN
        -- (order payouts, late-ack refunds, fee refunds); a seller holding
        -- goods but not cash must still be able to receive payment, and a
        -- refused credit would otherwise be retried until compensation.
        local isCredit = (cmd.type == "credit")
        if not isCredit then
            local money = CM.Game.getMoney(cmd.farmId)
            if money == nil or money < amountC then
                ok, reason = false, "insufficient_funds"
            end
        end
        if ok then
            local delta = isCredit and amountC or (-amountC)
            if CM.Game.addMoney(cmd.farmId, delta) then
                ok = true
            else
                ok, reason = false, "engine_error" -- local failure code, not a VPS code
            end
        end
    end
    CM.State.markApplied(commandId, ok, reason)
    CM.State.queueAck(commandId, ok, reason)
    CM.Bridge.writeOutbox() -- immediate rewrite on change (spec 9.3)
    CM.Controller.notifyCommandResult(cmd, ok, reason)
    CM.Net.markDirty()
end

-- React to inbox status changes; suspensions are announced with their reason (spec 11.5).
function CM.Controller.handleStatus(status, reason)
    if status == CM.Controller.lastStatus then return end
    CM.Controller.lastStatus = status
    if status == "suspended" then
        local ru, en = CM.Util.both(CM.Util.msg.suspended, reason or "")
        for _, farm in ipairs(CM.Game.getFarms()) do
            CM.Controller.notify(farm.id, ru, en)
        end
    end
    CM.Net.markDirty()
end

-- Consume one inbox.xml document: status, commands, results, ack confirmations (spec 9.4).
function CM.Controller.handleInbox(inbox)
    CM.Controller.handleStatus(inbox.status, inbox.reason)
    for _, cmd in ipairs(inbox.commands) do
        CM.Controller.handleCommand(cmd)
    end
    for _, res in ipairs(inbox.results) do
        CM.Controller.handleResult(res)
    end
    for _, commandId in ipairs(inbox.ackConfirmed) do
        CM.State.removeAck(commandId)
    end
end

-- Hourly prices event with base game prices in cents per litre (spec 11.5).
function CM.Controller.maybeSendPrices()
    local now = os.time()
    if now - CM.Controller.lastPricesAt < CM.Config.pricesIntervalSec then return end
    CM.Controller.lastPricesAt = now
    local prices = CM.Game.basePrices()
    local entries = {}
    for sku, cents in pairs(prices) do
        -- Skip zero/invalid prices (review m3): the VPS rejects price_c <= 0
        -- with 422, which would lose the whole hourly event; keep valid ones.
        local value = tonumber(cents)
        if value and value > 0 then
            entries[#entries + 1] = { sku = sku, priceC = math.floor(value) }
        end
    end
    if #entries == 0 then return end
    CM.State.addEvent({
        opId = CM.State.nextOpId(),
        type = "prices",
        farmId = 0,
        prices = entries,
    })
    CM.Bridge.writeOutbox()
end