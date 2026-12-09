-- CMUtil.lua (2 of 9, spec 11.1): XML parser/serializer, file IO, formatting, messages.
-- NOTE (VERIFY): FS25 Lua is assumed to expose io/os; the exchange contract (spec 9)
-- only works if file IO is available inside mod scripts. Every call site degrades gracefully.

CM = CM or {}

-- Namespace for generic helpers (XML, files, text, messages).
CM.Util = {}

-- VERIFY: confirm the FS25 Lua version; support both 5.1 (unpack) and 5.2+ (table.unpack).
if table.unpack == nil and type(unpack) == "function" then
    table.unpack = unpack
end

-- Decode the five XML named entities; numeric character references are left as-is.
local function decodeEntities(s)
    s = s:gsub("&lt;", "<")
    s = s:gsub("&gt;", ">")
    s = s:gsub("&quot;", '"')
    s = s:gsub("&apos;", "'")
    s = s:gsub("&amp;", "&") -- last, so earlier decodings are not re-processed
    return s
end

-- Trim leading and trailing whitespace from a string.
local function trimText(s)
    return (s:gsub("^%s+", ""):gsub("%s+$", ""))
end

-- Parse "name=value" pairs from the inside of an open tag; returns attrs or nil+err.
local function parseAttrs(str)
    local attrs = {}
    local i, n = 1, #str
    while true do
        while i <= n and str:sub(i, i):match("%s") do i = i + 1 end
        if i > n then break end
        if str:sub(i, i) == "/" then break end -- trailing self-closing slash
        local nameEnd = i
        while nameEnd <= n do
            local ch = str:sub(nameEnd, nameEnd)
            if ch:match("[%s=%/<>]") then break end
            nameEnd = nameEnd + 1
        end
        local name = str:sub(i, nameEnd - 1)
        if #name == 0 then return nil, "bad attribute name" end
        while nameEnd <= n and str:sub(nameEnd, nameEnd):match("%s") do nameEnd = nameEnd + 1 end
        local val = ""
        if str:sub(nameEnd, nameEnd) == "=" then
            nameEnd = nameEnd + 1
            while nameEnd <= n and str:sub(nameEnd, nameEnd):match("%s") do nameEnd = nameEnd + 1 end
            local q = str:sub(nameEnd, nameEnd)
            if q == '"' or q == "'" then
                local close = str:find(q, nameEnd + 1, true)
                if not close then return nil, "unquoted attribute value" end
                val = str:sub(nameEnd + 1, close - 1)
                nameEnd = close + 1
            else
                local start = nameEnd
                while nameEnd <= n and not str:sub(nameEnd, nameEnd):match("%s") do nameEnd = nameEnd + 1 end
                val = str:sub(start, nameEnd - 1)
            end
        end
        attrs[name] = decodeEntities(val)
        i = nameEnd
    end
    return attrs
end

-- Parse one element starting at the '<' at position i; returns node, posAfter or nil+err.
local function parseElement(s, i)
    local n = #s
    local j, quote, tagEnd = i + 1, nil, nil
    while j <= n do
        local ch = s:sub(j, j)
        if quote then
            if ch == quote then quote = nil end
        elseif ch == '"' or ch == "'" then
            quote = ch
        elseif ch == ">" then
            tagEnd = j
            break
        end
        j = j + 1
    end
    if not tagEnd then return nil, "unterminated open tag" end
    local inner = s:sub(i + 1, tagEnd - 1)
    local name = inner:match("^%s*([:%a_][%w:_.%-]*)")
    if not name then return nil, "bad element name" end
    local afterName = inner:find(name, 1, true) + #name
    local attrs = parseAttrs(inner:sub(afterName))
    if not attrs then return nil end
    local selfClosing = inner:sub(-1) == "/"
    local node = { name = name, attrs = attrs, children = {}, text = "" }
    if selfClosing then return node, tagEnd + 1 end
    j = tagEnd + 1
    local textParts = {}
    while true do
        if j > n then return nil, "unexpected end of document in <" .. name .. ">" end
        local ch = s:sub(j, j)
        if ch == "<" then
            local two = s:sub(j, j + 1)
            if two == "</" then
                local closeEnd = s:find(">", j, true)
                if not closeEnd then return nil, "unterminated close tag" end
                local closeName = s:match("^</%s*([:%a_][%w:_.%-]*)", j)
                if closeName ~= name then
                    return nil, "mismatched close tag: </" .. tostring(closeName) .. "> vs <" .. name .. ">"
                end
                node.text = trimText(table.concat(textParts, ""))
                return node, closeEnd + 1
            elseif two == "<!--" then
                local closeEnd = s:find("-->", j, true)
                if not closeEnd then return nil, "unterminated comment" end
                j = closeEnd + 3
            elseif two == "<?" then
                local closeEnd = s:find("?>", j, true)
                if not closeEnd then return nil, "unterminated declaration" end
                j = closeEnd + 2
            elseif two == "<!" then
                local closeEnd = s:find(">", j, true)
                if not closeEnd then return nil, "unterminated declaration" end
                j = closeEnd + 1
            else
                local child, nextPos = parseElement(s, j)
                if not child then return nil end
                node.children[#node.children + 1] = child
                j = nextPos
            end
        else
            local k = s:find("<", j, true) or (n + 1)
            textParts[#textParts + 1] = decodeEntities(s:sub(j, k - 1))
            j = k
        end
    end
end

-- Parse an XML document into a node tree {name, attrs, children, text}; nil on error.
function CM.Util.xmlParse(text)
    if type(text) ~= "string" then return nil end
    if text:sub(1, 3) == "\239\187\191" then text = text:sub(4) end -- strip UTF-8 BOM
    local n, i = #text, 1
    while true do
        while i <= n and text:sub(i, i):match("%s") do i = i + 1 end
        if text:sub(i, i + 3) == "<!--" then
            local e = text:find("-->", i, true)
            if not e then return nil end
            i = e + 3
        elseif text:sub(i, i + 1) == "<?" then
            local e = text:find("?>", i, true)
            if not e then return nil end
            i = e + 2
        elseif text:sub(i, i + 1) == "<!" then
            local e = text:find(">", i, true)
            if not e then return nil end
            i = e + 1
        else
            break
        end
    end
    if text:sub(i, i) ~= "<" then return nil end
    local root = parseElement(text, i)
    if not root then return nil end
    return root
end

-- Build a node {name, attrs, children, text} for serialization.
function CM.Util.xmlNode(name, attrs, children, text)
    return { name = name, attrs = attrs or {}, children = children or {}, text = text or "" }
end

-- Escape a string for use inside XML attribute values or text content.
function CM.Util.xmlEscape(s)
    s = tostring(s or "")
    s = s:gsub("&", "&amp;"):gsub("<", "&lt;"):gsub(">", "&gt;"):gsub('"', "&quot;")
    return s
end

-- Serialize a node tree back to XML text (attributes escaped, children first order).
function CM.Util.xmlSerialize(node)
    local parts = {}
    local function ser(n)
        parts[#parts + 1] = "<" .. tostring(n.name)
        for k, v in pairs(n.attrs or {}) do
            parts[#parts + 1] = string.format(' %s="%s"', tostring(k), CM.Util.xmlEscape(v))
        end
        local kids = n.children or {}
        if #kids == 0 and not (n.text and n.text ~= "") then
            parts[#parts + 1] = "/>"
        else
            parts[#parts + 1] = ">"
            if n.text and n.text ~= "" then parts[#parts + 1] = CM.Util.xmlEscape(n.text) end
            for _, c in ipairs(kids) do ser(c) end
            parts[#parts + 1] = "</" .. tostring(n.name) .. ">"
        end
    end
    ser(node)
    return table.concat(parts)
end

-- "true"/"false" text for boolean XML attributes (spec 9.3 style).
function CM.Util.boolText(v)
    return v and "true" or "false"
end

-- Read a whole file; returns nil when it cannot be opened.
function CM.Util.readFile(path)
    local f = io.open(path, "rb")
    if not f then return nil end
    local data = f:read("*a")
    f:close()
    return data
end

-- Write text directly in place (spec 9.2 rule 2: the mod never replaces exchange files).
function CM.Util.writeDirect(path, text)
    local f = io.open(path, "wb")
    if not f then return false end
    f:write(text)
    f:close()
    return true
end

-- Write text atomically (tmp + rename); used for crossMarket.xml only (spec 11.3).
function CM.Util.writeAtomic(path, text)
    local tmp = path .. ".tmp"
    local f = io.open(tmp, "wb")
    if not f then return CM.Util.writeDirect(path, text) end
    f:write(text)
    f:close()
    os.remove(path) -- Windows refuses rename over an existing file
    local ok = pcall(os.rename, tmp, path)
    if not ok then
        os.remove(tmp)
        return CM.Util.writeDirect(path, text)
    end
    return true
end

-- Create a directory if missing (best effort; the VPS agent creates it if absent).
function CM.Util.makeDir(path)
    pcall(os.execute, string.format('mkdir "%s" 2>NUL', path))
end

-- Current local timestamp for writtenAt attributes (spec 9.3 format).
function CM.Util.timestamp()
    return os.date("%Y-%m-%dT%H:%M:%S")
end

-- Random hex string of n characters (used inside opIds, spec 9.3).
function CM.Util.randomHex(n)
    local digits = "0123456789abcdef"
    local out = {}
    for i = 1, n do
        local r = math.random(1, 16)
        out[i] = digits:sub(r, r)
    end
    return table.concat(out)
end

-- Format cents as a decimal money string like "1234.56" (spec 2.2: 1 unit = 100 cents).
function CM.Util.moneyText(cents)
    cents = tonumber(cents) or 0
    local sign = (cents < 0) and "-" or ""
    local abs = math.floor(math.abs(cents) + 0.5)
    return string.format("%s%d.%02d", sign, math.floor(abs / 100), abs % 100)
end

-- Format an integer with space thousands separators ("12 345").
function CM.Util.groupInt(n)
    n = tonumber(n) or 0
    local s = tostring(math.floor(math.abs(n) + 0.5))
    local out = s:reverse():gsub("(%d%d%d)", "%1 "):reverse()
    out = out:gsub("^%s+", "")
    return (n < 0 and "-" or "") .. out
end

-- Split a string on one or more whitespace characters; returns a list of tokens.
function CM.Util.splitTokens(s)
    local tokens = {}
    for tok in tostring(s or ""):gmatch("%S+") do
        tokens[#tokens + 1] = tok
    end
    return tokens
end

-- Player-facing message table (spec 11.11: RU + EN for every player message).
CM.Util.msg = {
    lotCreated     = { ru = "Лот создан", en = "Lot created" },
    lotPendingFee  = { ru = "Лот ждёт оплаты сбора за размещение", en = "Lot awaits the placement fee" },
    lotRejected    = { ru = "Лот отклонён: %s", en = "Lot rejected: %s" },
    orderAccepted  = { ru = "Заказ принят", en = "Order accepted" },
    purchaseFailed = { ru = "Покупка не удалась: %s", en = "Purchase failed: %s" },
    goodsReady     = { ru = "Товар готов к загрузке", en = "Goods are ready to load" },
    moneyDebit     = { ru = "Списание: %s", en = "Debited: %s" },
    debitFailed    = { ru = "Списание не удалось: %s", en = "Debit failed: %s" },
    moneyCredit    = { ru = "Поступление: %s", en = "Credited: %s" },
    creditFailed   = { ru = "Поступление не удалось: %s", en = "Credit failed: %s" },
    lotCancelled   = { ru = "Лот снят", en = "Lot cancelled" },
    suspended      = { ru = "Рынок приостановлен: %s", en = "Market suspended: %s" },
    noPointNearby  = { ru = "Нет точки рядом", en = "No point nearby" },
    noOpenOrder    = { ru = "Нет открытого заказа", en = "No open order" },
    badArguments   = { ru = "Неверные аргументы", en = "Wrong arguments" },
    orderSent      = { ru = "Заказ отправлен", en = "Order sent" },
}

-- Render a message entry into a (ru, en) pair with optional string.format arguments.
function CM.Util.both(msg, ...)
    local ru, en = msg.ru, msg.en
    if select("#", ...) > 0 then
        ru = string.format(ru, ...)
        en = string.format(en, ...)
    end
    return ru, en
end

-- Localized single line: Russian when the game language is Russian, else English (spec 11.11).
function CM.Util.playerText(ru, en)
    local lang = (CM.Game and CM.Game.getLanguage) and CM.Game.getLanguage() or CM.Config.defaultLanguage
    return (lang == "ru") and ru or en
end

-- Print both language lines to the game console (players debugging see the full pair).
function CM.Util.logMessage(ru, en)
    print("[CrossMarket] " .. tostring(ru))
    if en and en ~= ru then print("[CrossMarket] " .. tostring(en)) end
end