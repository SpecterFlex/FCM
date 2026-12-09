-- CMConfig.lua (1 of 9, spec 11.1): tunables for the CrossMarket mod.
-- Every path, interval, limit and colour lives here; no magic numbers elsewhere.

CM = CM or {}

-- All configurable values of the mod (loaded first, used by every module).
CM.Config = {
    -- Mod identity (reported in outbox.xml, spec 9.3).
    modVersion = "0.1.0",

    -- Folder name under <profile>/modSettings (spec 9.1).
    exchangeDirName = "FS25_CrossMarket",

    -- File protocol intervals (seconds).
    outboxIntervalSec = 5,    -- rewrite outbox.xml at least this often (spec 9.3)
    pricesIntervalSec = 3600, -- hourly prices event (spec 11.5)
    syncIntervalSec = 3,      -- CMSyncEvent broadcast cap (spec 11.7)

    -- State limits (spec 11.3).
    appliedHistoryLimit = 5000, -- applied command ids kept (oldest evicted first)

    -- Export/import points (spec 11.4).
    defaultPointRadius = 25,    -- metres

    -- Buy quantity presets for the market dialog (spec 11.9).
    buyQtyPresets = { 500, 1000, 2000, 5000, 10000, 20000, 50000 },
    priceStepCount = 11,        -- price steps inside the catalog corridor (spec 11.9)

    -- Economic difficulty -> tier mapping (spec 11.8: 1 easy, 2 normal, 3 hard).
    tierNames = { [1] = "easy", [2] = "normal", [3] = "hard" },

    -- Bulk crops handled by mod v1 (spec 4: bales are reserved, not implemented).
    skus = { "wheat", "barley", "canola", "corn", "soybean", "sunflower", "potato", "sugarbeet" },

    -- sku -> FillType constant name (mapping per spec 11.8, VERIFY in game).
    fillTypeBySku = {
        wheat = "WHEAT", barley = "BARLEY", canola = "CANOLA", corn = "MAIZE",
        soybean = "SOYBEAN", sunflower = "SUNFLOWER", potato = "POTATO", sugarbeet = "SUGARBEET",
    },

    -- Commodity display names (RU per spec 12.1 wording, EN fallback).
    skuNamesRu = {
        wheat = "Пшеница", barley = "Ячмень", canola = "Рапс", corn = "Кукуруза",
        soybean = "Соя", sunflower = "Подсолнечник", potato = "Картофель", sugarbeet = "Сахарная свёкла",
        bale_hay_round = "Рулон сена", bale_straw_round = "Рулон соломы",
    },
    skuNamesEn = {
        wheat = "Wheat", barley = "Barley", canola = "Canola", corn = "Corn",
        soybean = "Soybean", sunflower = "Sunflower", potato = "Potato", sugarbeet = "Sugar beet",
        bale_hay_round = "Hay round bale", bale_straw_round = "Straw round bale",
    },

    -- Market dialog colours (RGBA 0..1), used by CMMarketDialog.lua.
    colors = {
        text = { 1, 1, 1, 1 },
        accent = { 0.60, 0.42, 0.08, 1 },
        ok = { 0.20, 0.75, 0.30, 1 },
        bad = { 0.85, 0.25, 0.20, 1 },
        warn = { 0.90, 0.65, 0.15, 1 },
    },

    -- Fallback language when the game language cannot be detected (spec 11.11).
    defaultLanguage = "en",
}

-- Return the display name of a sku in the requested language ("ru" or other).
function CM.Config.skuName(sku, lang)
    local names = (lang == "ru") and CM.Config.skuNamesRu or CM.Config.skuNamesEn
    return names[sku] or sku
end

-- True when the sku is one of the bulk crops supported by mod v1 (spec 4).
function CM.Config.isKnownSku(sku)
    for _, s in ipairs(CM.Config.skus) do
        if s == sku then return true end
    end
    return false
end