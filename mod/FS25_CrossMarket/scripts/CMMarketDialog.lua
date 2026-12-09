-- CMMarketDialog.lua (8 of 9, spec 11.1): the market window (spec 11.9 draft).
-- One window: status line, lot list with quantity presets and Buy, sell block (crop, quantity,
-- price in 11 corridor steps, open order / transfer / send to market), pickup block (farm cells,
-- withdraw all, load into vehicles) and Close. Every action calls the same CM.Controller
-- functions as the console commands (spec 11.2, 11.9). Engine GUI calls are pcall'd candidates
-- marked VERIFY (spec 11.10); without widgets the console flow still covers everything.

CM = CM or {}

-- Market dialog module namespace.
CM.MarketDialog = {}

-- True while the window is shown (also the "instance exists" flag).
CM.MarketDialog.isOpen = false

-- Selection state of the window (spec 11.9): lot, buy quantity, sell crop/quantity/price step.
CM.MarketDialog.selLot = 1       -- 1-based index into the market lot list
CM.MarketDialog.selQty = 3       -- 1-based index into CM.Config.buyQtyPresets (2000 l default)
CM.MarketDialog.selSku = 1       -- 1-based index into CM.Config.skus
CM.MarketDialog.selSellQty = 3   -- 1-based index into CM.Config.buyQtyPresets
CM.MarketDialog.sellPriceStep = 6 -- 1..CM.Config.priceStepCount (middle step default)

-- True once the "no widgets found" notice was logged (spam guard).
CM.MarketDialog._noWidgetsLogged = false

-- Market data source: the server reads market.xml, a client uses the last snapshot (spec 11.7).
function CM.MarketDialog.marketData()
    if CM.Game.isServer() then
        return CM.Bridge.readMarket()
    end
    return CM.Net.clientState
end

-- Catalog entry for a sku from the current market data, or nil.
function CM.MarketDialog.catalogEntry(sku)
    local market = CM.MarketDialog.marketData()
    if not market or not market.catalog then return nil end
    for _, item in ipairs(market.catalog) do
        if item.sku == sku then return item end
    end
    return nil
end

-- Price of the current sell selection in cents per litre (11 steps inside the corridor).
function CM.MarketDialog.sellPrice()
    local sku = CM.Config.skus[CM.MarketDialog.selSku]
    if not sku then return 0 end
    local entry = CM.MarketDialog.catalogEntry(sku)
    if entry and entry.maxPriceC and entry.maxPriceC > entry.minPriceC then
        local steps = CM.Config.priceStepCount
        local span = entry.maxPriceC - entry.minPriceC
        return math.floor(entry.minPriceC + (CM.MarketDialog.sellPriceStep - 1) * span / (steps - 1) + 0.5)
    end
    if entry and entry.minPriceC then return entry.minPriceC end
    return 0
end

-- Resolve a dialog widget by id through candidate engine APIs (VERIFY: spec 11.10 window section).
function CM.MarketDialog._widget(id)
    if g_gui == nil then return nil end
    local candidates = {
        function() return g_gui.elements and g_gui.elements[id] end,
        function()
            if type(g_gui.getElement) == "function" then return g_gui:getElement(id) end
            return nil
        end,
        function()
            if type(g_gui.findElementById) == "function" then return g_gui:findElementById(id) end
            return nil
        end,
    }
    for _, fn in ipairs(candidates) do
        local ok, widget = pcall(fn)
        if ok and widget ~= nil then return widget end
    end
    return nil
end

-- Set a widget's text through candidate APIs; returns false when the widget is unknown.
function CM.MarketDialog._setText(id, text)
    local widget = CM.MarketDialog._widget(id)
    if widget == nil then return false end
    if type(widget.setText) == "function" then
        local ok = pcall(widget.setText, widget, text)
        if ok then return true end
    end
    if type(widget.setTextString) == "function" then
        local ok = pcall(widget.setTextString, widget, text)
        if ok then return true end
    end
    widget.text = text -- last resort: plain field assignment
    return true
end

-- Rebuild every text block of the window from the current market data and state (spec 11.9).
function CM.MarketDialog.refresh()
    if not CM.MarketDialog.isOpen then return end
    local market = CM.MarketDialog.marketData()
    local myFarmId = CM.Game.localFarmId()
    local lang = CM.Game.getLanguage()

    -- Status line: tier, fees and inbox status with its reason (spec 11.9).
    local status = "unknown"
    local reason = ""
    if market then
        status = tostring(market.status or "unknown")
        reason = tostring(market.reason or "")
    end
    local feeBps = (market and market.feeBps) or 0
    local placementFeeBps = (market and market.placementFeeBps) or 0
    local statusLine = string.format("Уровень: %s | Комиссия: %d б.п. | Размещение: %d б.п. | Статус: %s",
        tostring(market and market.tier or CM.Game.getTier()), feeBps, placementFeeBps, status)
    if reason ~= "" then
        statusLine = statusLine .. " (" .. reason .. ")"
    end
    CM.MarketDialog._setText("statusText", statusLine)

    -- Lot list: crop, farm, remaining litres and price; the selected lot is marked with "> ".
    local lotLines = {}
    local lots = (market and market.lots) or {}
    if CM.MarketDialog.selLot > #lots then CM.MarketDialog.selLot = math.max(1, #lots) end
    for i, lot in ipairs(lots) do
        local marker = (i == CM.MarketDialog.selLot) and "> " or "  "
        local name = CM.Config.skuName(lot.sku, lang == "ru" and "ru" or "en")
        lotLines[#lotLines + 1] = string.format("%s%d. %s — %s — %s л — %s коп./л",
            marker, lot.id, name, tostring(lot.farm or "?"),
            CM.Util.groupInt(lot.qty or 0), CM.Util.groupInt(lot.priceC or 0))
    end
    if #lotLines == 0 then
        lotLines[1] = (market == nil) and "Ожидание данных рынка..." or "Лотов на рынке нет"
    end
    CM.MarketDialog._setText("lotsList", table.concat(lotLines, "\n"))

    -- Sell block text: current crop, quantity and corridor price step (spec 11.9).
    local sellSku = CM.Config.skus[CM.MarketDialog.selSku]
    local sellQty = CM.Config.buyQtyPresets[CM.MarketDialog.selSellQty]
    local sellPrice = CM.MarketDialog.sellPrice()
    local sellLine = string.format("Продажа: %s | %s л | %s коп./л (шаг %d/%d)",
        CM.Config.skuName(sellSku, lang == "ru" and "ru" or "en"),
        tostring(sellQty), tostring(sellPrice),
        CM.MarketDialog.sellPriceStep, CM.Config.priceStepCount)
    local slot = myFarmId and CM.State.slot(myFarmId)
    if slot then
        sellLine = sellLine .. string.format(" | Заказ: %s/%s л",
            CM.Util.groupInt(slot.delivered), CM.Util.groupInt(slot.target))
    end
    CM.MarketDialog._setText("sellText", sellLine)

    -- Pickup block text: the farm's cells in the VPS pickup area (spec 11.9).
    local pickupLines = {}
    local pickups = (market and market.pickups) or {}
    for _, cell in ipairs(pickups) do
        if myFarmId == nil or cell.farmId == myFarmId then
            local name = CM.Config.skuName(cell.sku, lang == "ru" and "ru" or "en")
            local pending = myFarmId and CM.Controller.pendingPickup(myFarmId, cell.sku) or 0
            pickupLines[#pickupLines + 1] = string.format("%s — %s л (в пути: %s л)",
                name, CM.Util.groupInt(cell.qty or 0), CM.Util.groupInt(pending))
        end
    end
    if #pickupLines == 0 then
        pickupLines[1] = (market == nil) and "Ожидание данных рынка..." or "Ячеек выдачи нет"
    end
    CM.MarketDialog._setText("pickupsList", table.concat(pickupLines, "\n"))

    if not CM.MarketDialog._noWidgetsLogged and not CM.MarketDialog._widget("statusText") then
        CM.MarketDialog._noWidgetsLogged = true
        CM.Util.logMessage(
            "Виджеты окна не найдены; действия доступны через консольные команды cm*.",
            "Window widgets not found; actions remain available via the cm* console commands.")
    end
end

-- Open the market window; no window exists on a dedicated server (spec 11.9, 11.10).
function CM.MarketDialog.open()
    if g_localPlayer == nil then
        CM.Util.logMessage(
            "Окно рынка недоступно на выделенном сервере; используйте консольные команды cm*.",
            "The market window is not available on a dedicated server; use the cm* console commands.")
        return false
    end
    -- VERIFY: confirm g_gui:loadGui / showDialog signatures and the custom dialog class (spec 11.10).
    if not CM.MarketDialog._guiLoaded then
        CM.MarketDialog._guiLoaded = false
        if g_gui and type(g_gui.loadGui) == "function" then
            local candidates = {
                { "gui/CMMarketDialog.xml", "CMMarketDialog" },
                { "CMMarketDialog" },
            }
            for _, args in ipairs(candidates) do
                local ok = pcall(g_gui.loadGui, g_gui, table.unpack(args))
                if ok then
                    CM.MarketDialog._guiLoaded = true
                    break
                end
            end
        end
    end
    if g_gui and type(g_gui.showDialog) == "function" and CM.MarketDialog._guiLoaded then
        pcall(g_gui.showDialog, g_gui, "CMMarketDialog")
    end
    CM.MarketDialog.isOpen = true
    CM.MarketDialog.refresh()
    return true
end

-- Hide the market window (Close button / hotkey toggle).
function CM.MarketDialog.close()
    -- VERIFY: confirm the hide/close API for custom dialogs in FS25.
    if g_gui then
        if type(g_gui.hideDialog) == "function" then pcall(g_gui.hideDialog, g_gui, "CMMarketDialog") end
        if type(g_gui.hide) == "function" then pcall(g_gui.hide, g_gui) end
    end
    CM.MarketDialog.isOpen = false
end

-- Toggle the window for the Ctrl+M hotkey (spec 11.1).
function CM.MarketDialog.toggle()
    if CM.MarketDialog.isOpen then
        CM.MarketDialog.close()
    else
        CM.MarketDialog.open()
    end
end

-- Cycle the selected market lot backwards (list selection, spec 11.9).
function CM.MarketDialog.onLotPrev()
    local market = CM.MarketDialog.marketData()
    local count = market and market.lots and #market.lots or 0
    if count > 0 then
        CM.MarketDialog.selLot = (CM.MarketDialog.selLot - 2) % count + 1
    end
    CM.MarketDialog.refresh()
end

-- Cycle the selected market lot forwards (list selection, spec 11.9).
function CM.MarketDialog.onLotNext()
    local market = CM.MarketDialog.marketData()
    local count = market and market.lots and #market.lots or 0
    if count > 0 then
        CM.MarketDialog.selLot = CM.MarketDialog.selLot % count + 1
    end
    CM.MarketDialog.refresh()
end

-- Build one quantity-preset handler for the window (presets per spec 11.9).
local function makeQtyHandler(index)
    return function()
        CM.MarketDialog.selQty = index
        CM.MarketDialog.refresh()
    end
end
for i = 1, #CM.Config.buyQtyPresets do
    CM.MarketDialog["onQty" .. i] = makeQtyHandler(i)
end

-- Buy the selected lot for the selected preset quantity (same path as cmBuy, spec 11.6).
function CM.MarketDialog.onBuy()
    local market = CM.MarketDialog.marketData()
    local lot = market and market.lots and market.lots[CM.MarketDialog.selLot]
    if not lot then
        CM.Controller.reject(CM.Game.localFarmId())
        return
    end
    local qty = CM.Config.buyQtyPresets[CM.MarketDialog.selQty]
    CM.Controller.buy(CM.Game.localFarmId(), lot.id, qty)
    CM.MarketDialog.refresh()
end

-- Cycle the sell crop selection (spec 11.9 sell block).
function CM.MarketDialog.onSellSkuPrev()
    CM.MarketDialog.selSku = (CM.MarketDialog.selSku - 2) % #CM.Config.skus + 1
    CM.MarketDialog.refresh()
end

-- Cycle the sell crop selection forwards (spec 11.9 sell block).
function CM.MarketDialog.onSellSkuNext()
    CM.MarketDialog.selSku = CM.MarketDialog.selSku % #CM.Config.skus + 1
    CM.MarketDialog.refresh()
end

-- Cycle the sell quantity through the shared presets (spec 11.9 sell block).
function CM.MarketDialog.onSellQtyPrev()
    local count = #CM.Config.buyQtyPresets
    CM.MarketDialog.selSellQty = (CM.MarketDialog.selSellQty - 2) % count + 1
    CM.MarketDialog.refresh()
end

-- Cycle the sell quantity forwards (spec 11.9 sell block).
function CM.MarketDialog.onSellQtyNext()
    CM.MarketDialog.selSellQty = CM.MarketDialog.selSellQty % #CM.Config.buyQtyPresets + 1
    CM.MarketDialog.refresh()
end

-- Cycle the sell price step inside the catalog corridor (11 steps, spec 11.9).
function CM.MarketDialog.onSellPricePrev()
    local steps = CM.Config.priceStepCount
    CM.MarketDialog.sellPriceStep = (CM.MarketDialog.sellPriceStep - 2) % steps + 1
    CM.MarketDialog.refresh()
end

-- Cycle the sell price step forwards (spec 11.9 sell block).
function CM.MarketDialog.onSellPriceNext()
    CM.MarketDialog.sellPriceStep = CM.MarketDialog.sellPriceStep % CM.Config.priceStepCount + 1
    CM.MarketDialog.refresh()
end

-- Open the export order for the current sell selection (same path as cmSell, spec 11.6).
function CM.MarketDialog.onSellOpen()
    local sku = CM.Config.skus[CM.MarketDialog.selSku]
    local qty = CM.Config.buyQtyPresets[CM.MarketDialog.selSellQty]
    CM.Controller.openSlot(CM.Game.localFarmId(), sku, qty, CM.MarketDialog.sellPrice())
    CM.MarketDialog.refresh()
end

-- Move crop from vehicles into the open order (same path as cmTransfer, spec 11.6).
function CM.MarketDialog.onTransfer()
    CM.Controller.transfer(CM.Game.localFarmId())
    CM.MarketDialog.refresh()
end

-- Close the open order and send the delivered litres to the market (cmFinish path).
function CM.MarketDialog.onFinish()
    CM.Controller.finishSlot(CM.Game.localFarmId())
    CM.MarketDialog.refresh()
end

-- Request every available litre from the farm's pickup cells (cmWithdraw path, spec 11.6).
function CM.MarketDialog.onWithdrawAll()
    local market = CM.MarketDialog.marketData()
    local myFarmId = CM.Game.localFarmId()
    local pickups = (market and market.pickups) or {}
    local requested = false
    for _, cell in ipairs(pickups) do
        if cell.farmId == myFarmId then
            local allowed = (cell.qty or 0) - CM.Controller.pendingPickup(myFarmId, cell.sku)
            if allowed > 0 then
                CM.Controller.withdraw(myFarmId, cell.sku, allowed)
                requested = true
            end
        end
    end
    if not requested then
        CM.Controller.reject(myFarmId)
    end
    CM.MarketDialog.refresh()
end

-- Load ready goods into vehicles near import points (cmLoad path, spec 11.6).
function CM.MarketDialog.onLoad()
    CM.Controller.load(CM.Game.localFarmId())
    CM.MarketDialog.refresh()
end

-- Close button handler (spec 11.9).
function CM.MarketDialog.onClose()
    CM.MarketDialog.close()
end