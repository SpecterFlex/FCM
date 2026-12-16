package main

import (
	"bytes"
	"encoding/xml"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
)

// --------------------------------------------------------------------------
// Outbox model and parser (spec 9.3)
// --------------------------------------------------------------------------

type Farm struct {
	GameFarmID int
	Name       string
	Exports    []string
}

type PriceItem struct {
	SKU    string
	PriceC int
}

type Event struct {
	OpID       string
	Type       string
	GameFarmID int
	SKU        string
	Qty        int
	PriceC     int
	LotID      int
	Prices     []PriceItem
}

type Ack struct {
	CommandID int
	OK        bool
	Reason    string
}

type Outbox struct {
	SaveUID     string
	Tier        string
	OpCounter   int
	GameVersion string
	ModVersion  string
	Farms       []Farm
	Events      []Event
	Acks        []Ack
}

type outboxXML struct {
	XMLName     xml.Name    `xml:"outbox"`
	SaveUID     string      `xml:"saveUid,attr"`
	Tier        string      `xml:"tier,attr"`
	OpCounter   string      `xml:"opCounter,attr"`
	GameVersion string      `xml:"gameVersion,attr"`
	ModVersion  string      `xml:"modVersion,attr"`
	Farms       []farmsXML  `xml:"farms"`
	Events      []eventsXML `xml:"events"`
	Acks        []acksXML   `xml:"acks"`
}

type farmsXML struct {
	Farms []farmXML `xml:"farm"`
}

type farmXML struct {
	ID      string `xml:"id,attr"`
	Name    string `xml:"name,attr"`
	Exports string `xml:"exports,attr"`
}

type eventsXML struct {
	Events []eventXML `xml:"event"`
}

type eventXML struct {
	OpID   string     `xml:"opId,attr"`
	Type   string     `xml:"type,attr"`
	FarmID string     `xml:"farmId,attr"`
	SKU    string     `xml:"sku,attr"`
	Qty    string     `xml:"qty,attr"`
	PriceC string     `xml:"priceC,attr"`
	LotID  string     `xml:"lotId,attr"`
	Prices []priceXML `xml:"price"`
}

type priceXML struct {
	SKU    string `xml:"sku,attr"`
	PriceC string `xml:"priceC,attr"`
}

type acksXML struct {
	Acks []ackXML `xml:"ack"`
}

type ackXML struct {
	CommandID string `xml:"commandId,attr"`
	OK        string `xml:"ok,attr"`
	Reason    string `xml:"reason,attr"`
}

func parseIntAttr(raw string, def int) int {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return def
	}
	value, err := strconv.Atoi(trimmed)
	if err != nil {
		return def
	}
	return value
}

func parseBoolAttr(raw string, def bool) bool {
	if raw == "" {
		return def
	}
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "true", "1", "yes", "on":
		return true
	default:
		return false
	}
}

// FileBridge reads/writes the XML exchange files inside mod_dir.
type FileBridge struct {
	ModDir      string
	GameTimeout int
	OutboxPath  string
	InboxPath   string
	MarketPath  string
}

func NewFileBridge(modDir string, gameTimeoutSeconds int) *FileBridge {
	return &FileBridge{
		ModDir:      modDir,
		GameTimeout: gameTimeoutSeconds,
		OutboxPath:  filepath.Join(modDir, "outbox.xml"),
		InboxPath:   filepath.Join(modDir, "inbox.xml"),
		MarketPath:  filepath.Join(modDir, "market.xml"),
	}
}

// ReadOutbox parses outbox.xml.  It returns (data, "") on success or
// (nil, reason) where reason is "missing", "stale", "unparseable" or
// "unreadable".
func (b *FileBridge) ReadOutbox(now float64) (*Outbox, string) {
	info, err := os.Stat(b.OutboxPath)
	if err != nil {
		return nil, "missing"
	}
	mtime := float64(info.ModTime().UnixNano()) / 1e9
	if now-mtime > float64(b.GameTimeout) {
		return nil, "stale"
	}
	raw, err := os.ReadFile(b.OutboxPath)
	if err != nil {
		return nil, "unreadable"
	}
	raw = bytes.TrimPrefix(raw, []byte{0xEF, 0xBB, 0xBF})
	var doc outboxXML
	if err := xml.Unmarshal(raw, &doc); err != nil {
		return nil, "unparseable"
	}
	out := &Outbox{
		SaveUID:     doc.SaveUID,
		Tier:        doc.Tier,
		OpCounter:   parseIntAttr(doc.OpCounter, 0),
		GameVersion: doc.GameVersion,
		ModVersion:  doc.ModVersion,
		Farms:       make([]Farm, 0),
		Events:      make([]Event, 0),
		Acks:        make([]Ack, 0),
	}
	for _, farmsEl := range doc.Farms {
		for _, farmEl := range farmsEl.Farms {
			exports := make([]string, 0)
			for _, part := range strings.Split(farmEl.Exports, ",") {
				part = strings.TrimSpace(part)
				if part != "" {
					exports = append(exports, part)
				}
			}
			out.Farms = append(out.Farms, Farm{
				GameFarmID: parseIntAttr(farmEl.ID, 0),
				Name:       farmEl.Name,
				Exports:    exports,
			})
		}
	}
	for _, eventsEl := range doc.Events {
		for _, eventEl := range eventsEl.Events {
			prices := make([]PriceItem, 0, len(eventEl.Prices))
			for _, priceEl := range eventEl.Prices {
				prices = append(prices, PriceItem{
					SKU:    priceEl.SKU,
					PriceC: parseIntAttr(priceEl.PriceC, 0),
				})
			}
			out.Events = append(out.Events, Event{
				OpID:       eventEl.OpID,
				Type:       eventEl.Type,
				GameFarmID: parseIntAttr(eventEl.FarmID, 0),
				SKU:        eventEl.SKU,
				Qty:        parseIntAttr(eventEl.Qty, 0),
				PriceC:     parseIntAttr(eventEl.PriceC, 0),
				LotID:      parseIntAttr(eventEl.LotID, 0),
				Prices:     prices,
			})
		}
	}
	for _, acksEl := range doc.Acks {
		for _, ackEl := range acksEl.Acks {
			out.Acks = append(out.Acks, Ack{
				CommandID: parseIntAttr(ackEl.CommandID, 0),
				OK:        parseBoolAttr(ackEl.OK, false),
				Reason:    ackEl.Reason,
			})
		}
	}
	return out, ""
}

func (b *FileBridge) WriteInbox(text string) error {
	return atomicWriteText(b.InboxPath, text)
}

func (b *FileBridge) WriteMarket(text string) error {
	return atomicWriteText(b.MarketPath, text)
}

// --------------------------------------------------------------------------
// XML builders (spec 9.4 / 9.5)
// --------------------------------------------------------------------------

type xmlAttr struct {
	name  string
	value string
}

type xmlNode struct {
	name     string
	attrs    []xmlAttr
	children []*xmlNode
}

func newNode(name string, attrs ...xmlAttr) *xmlNode {
	return &xmlNode{name: name, attrs: attrs}
}

func (n *xmlNode) add(child *xmlNode) *xmlNode {
	n.children = append(n.children, child)
	return n
}

func escapeXMLAttr(text string) string {
	var b strings.Builder
	for i := 0; i < len(text); i++ {
		switch text[i] {
		case '&':
			b.WriteString("&amp;")
		case '<':
			b.WriteString("&lt;")
		case '>':
			b.WriteString("&gt;")
		case '"':
			b.WriteString("&quot;")
		case '\r':
			b.WriteString("&#13;")
		case '\n':
			b.WriteString("&#10;")
		case '\t':
			b.WriteString("&#09;")
		default:
			b.WriteByte(text[i])
		}
	}
	return b.String()
}

func (n *xmlNode) render(b *strings.Builder) {
	b.WriteByte('<')
	b.WriteString(n.name)
	for _, attr := range n.attrs {
		b.WriteByte(' ')
		b.WriteString(attr.name)
		b.WriteString(`="`)
		b.WriteString(escapeXMLAttr(attr.value))
		b.WriteByte('"')
	}
	if len(n.children) == 0 {
		b.WriteString(" />")
		return
	}
	b.WriteByte('>')
	for _, child := range n.children {
		child.render(b)
	}
	b.WriteString("</")
	b.WriteString(n.name)
	b.WriteByte('>')
}

func serializeXML(root *xmlNode) string {
	var b strings.Builder
	root.render(&b)
	b.WriteByte('\n')
	return b.String()
}

// BuildInboxXML renders inbox.xml (spec 9.4).
func BuildInboxXML(status, reason string, commands []map[string]any,
	results map[string]map[string]any, confirmed []string) string {
	root := newNode("inbox",
		xmlAttr{"version", "1"},
		xmlAttr{"status", status},
		xmlAttr{"reason", reason},
	)
	commandsEl := newNode("commands")
	sortedCommands := make([]map[string]any, len(commands))
	copy(sortedCommands, commands)
	sort.SliceStable(sortedCommands, func(i, j int) bool {
		ki := intAttrKey(sortedCommands[i]["command_id"])
		kj := intAttrKey(sortedCommands[j]["command_id"])
		if ki != kj {
			return ki < kj
		}
		return mapString(sortedCommands[i], "command_id", "") <
			mapString(sortedCommands[j], "command_id", "")
	})
	for _, command := range sortedCommands {
		orderID := ""
		if v, ok := command["order_id"]; ok && v != nil {
			orderID = pyStr(v)
		}
		lotID := ""
		if v, ok := command["lot_id"]; ok && v != nil {
			lotID = pyStr(v)
		}
		commandsEl.add(newNode("command",
			xmlAttr{"id", mapString(command, "command_id", "")},
			xmlAttr{"type", mapString(command, "type", "")},
			xmlAttr{"farmId", mapString(command, "game_farm_id", "")},
			xmlAttr{"amountC", mapString(command, "amount_c", "")},
			xmlAttr{"orderId", orderID},
			xmlAttr{"lotId", lotID},
			xmlAttr{"memo", mapStrOrEmpty(command, "memo")},
		))
	}
	root.add(commandsEl)

	resultsEl := newNode("results")
	resultKeys := make([]string, 0, len(results))
	for key := range results {
		resultKeys = append(resultKeys, key)
	}
	sort.Strings(resultKeys)
	for _, key := range resultKeys {
		result := results[key]
		attrs := []xmlAttr{
			{"opId", mapString(result, "op_id", "")},
			{"ok", boolXML(truthy(result["ok"]))},
		}
		if truthy(result["error"]) {
			attrs = append(attrs, xmlAttr{"error", pyStr(result["error"])})
		}
		for _, field := range []struct{ key, attr string }{
			{"lot_id", "lotId"},
			{"order_id", "orderId"},
			{"pending_fee_c", "pendingFeeC"},
			{"returned_to_pickup", "returnedToPickup"},
			{"left", "left"},
			{"accepted", "accepted"},
		} {
			if v, ok := result[field.key]; ok && v != nil {
				attrs = append(attrs, xmlAttr{field.attr, pyStr(v)})
			}
		}
		if truthy(result["duplicate"]) {
			attrs = append(attrs, xmlAttr{"duplicate", "true"})
		}
		resultsEl.add(newNode("result", attrs...))
	}
	root.add(resultsEl)

	ackConfirmedEl := newNode("ackConfirmed")
	for _, commandID := range confirmed {
		ackConfirmedEl.add(newNode("ack", xmlAttr{"commandId", pyStr(commandID)}))
	}
	root.add(ackConfirmedEl)
	return serializeXML(root)
}

func boolXML(v bool) string {
	if v {
		return "true"
	}
	return "false"
}

// BuildMarketXML renders market.xml (spec 9.5).
func BuildMarketXML(market map[string]any, writtenAt string) string {
	root := newNode("market",
		xmlAttr{"tier", pyStr(mapGet(market, "tier", ""))},
		xmlAttr{"feeBps", pyStr(mapGet(market, "fee_bps", 0))},
		xmlAttr{"placementFeeBps", pyStr(mapGet(market, "placement_fee_bps", 0))},
		xmlAttr{"writtenAt", writtenAt},
	)
	catalogEl := newNode("catalog")
	for _, rawCrop := range asList(market["catalog"]) {
		crop, ok := rawCrop.(map[string]any)
		if !ok {
			continue
		}
		indexPrice := ""
		if v, exists := crop["index_price_c"]; exists && v != nil {
			indexPrice = pyStr(v)
		}
		catalogEl.add(newNode("crop",
			xmlAttr{"sku", pyStr(mapGet(crop, "sku", ""))},
			xmlAttr{"unit", pyStr(mapGet(crop, "unit", "L"))},
			xmlAttr{"minLot", pyStr(mapGet(crop, "min_lot", 0))},
			xmlAttr{"minBuy", pyStr(mapGet(crop, "min_buy", 0))},
			xmlAttr{"minPriceC", pyStr(mapGet(crop, "min_price_c", 0))},
			xmlAttr{"maxPriceC", pyStr(mapGet(crop, "max_price_c", 0))},
			xmlAttr{"indexPriceC", indexPrice},
		))
	}
	root.add(catalogEl)

	lotsEl := newNode("lots")
	for _, rawLot := range asList(market["lots"]) {
		lot, ok := rawLot.(map[string]any)
		if !ok {
			continue
		}
		lotsEl.add(newNode("lot",
			xmlAttr{"id", pyStr(mapGet(lot, "lot_id", ""))},
			xmlAttr{"sku", pyStr(mapGet(lot, "sku", ""))},
			xmlAttr{"priceC", pyStr(mapGet(lot, "price_c", 0))},
			xmlAttr{"qty", pyStr(mapGet(lot, "qty_available", 0))},
			xmlAttr{"farm", pyStr(mapGet(lot, "seller_farm", ""))},
			xmlAttr{"online", boolXML(truthy(lot["seller_online"]))},
		))
	}
	root.add(lotsEl)

	pickupsEl := newNode("pickups")
	for _, rawPickup := range asList(market["pickups"]) {
		pickup, ok := rawPickup.(map[string]any)
		if !ok {
			continue
		}
		pickupsEl.add(newNode("pickup",
			xmlAttr{"farmId", pyStr(mapGet(pickup, "game_farm_id", ""))},
			xmlAttr{"sku", pyStr(mapGet(pickup, "sku", ""))},
			xmlAttr{"qty", pyStr(mapGet(pickup, "qty", 0))},
		))
	}
	root.add(pickupsEl)
	return serializeXML(root)
}

func localStamp(timestamp float64) string {
	sec, frac := math.Modf(timestamp)
	t := time.Unix(int64(sec), int64(frac*1e9)).Local()
	return t.Format("2006-01-02T15:04:05")
}

// MakeWrittenAt formats writtenAt as YYYY-MM-DDTHH:MM:SS-N (spec 9.5).
func MakeWrittenAt(timestamp float64, counter int) string {
	return fmt.Sprintf("%s-%d", localStamp(timestamp), counter)
}

// --------------------------------------------------------------------------
// Event validation / payload shaping (spec 9.3, 9.7, 10.5)
// --------------------------------------------------------------------------

// ValidateEventLocal returns a reason string when the VPS would certainly
// reject the event, or "" when it may be sent.
func ValidateEventLocal(event Event) string {
	switch event.Type {
	case "export":
		if event.GameFarmID <= 0 || event.SKU == "" || event.Qty <= 0 || event.PriceC <= 0 {
			return "bad fields"
		}
	case "pickup":
		if event.GameFarmID <= 0 || event.SKU == "" || event.Qty <= 0 {
			return "bad fields"
		}
	case "cancel_lot":
		if event.GameFarmID <= 0 || event.LotID <= 0 {
			return "bad fields"
		}
	case "prices":
		valid := 0
		for _, p := range event.Prices {
			if p.SKU == "" {
				continue
			}
			if p.PriceC > 0 {
				valid++
			}
		}
		if valid == 0 {
			return "no prices"
		}
	case "order":
		if event.GameFarmID <= 0 || event.LotID <= 0 || event.Qty <= 0 {
			return "bad fields"
		}
	default:
		return "unknown event type"
	}
	return ""
}

// EventPayload builds the /v1/events body for one event; nil for orders.
func EventPayload(event Event) map[string]any {
	switch event.Type {
	case "export":
		return map[string]any{
			"op_id": event.OpID, "type": "export",
			"game_farm_id": event.GameFarmID,
			"sku":          event.SKU, "qty": event.Qty,
			"price_c": event.PriceC,
		}
	case "pickup":
		return map[string]any{
			"op_id": event.OpID, "type": "pickup",
			"game_farm_id": event.GameFarmID,
			"sku":          event.SKU, "qty": event.Qty,
		}
	case "cancel_lot":
		return map[string]any{
			"op_id": event.OpID, "type": "cancel_lot",
			"game_farm_id": event.GameFarmID,
			"lot_id":       event.LotID,
		}
	case "prices":
		prices := make([]any, 0)
		for _, p := range event.Prices {
			if p.SKU == "" || p.PriceC <= 0 {
				continue
			}
			prices = append(prices, map[string]any{"sku": p.SKU, "price_c": p.PriceC})
		}
		return map[string]any{
			"op_id": event.OpID, "type": "prices",
			"prices": prices,
		}
	default:
		return nil
	}
}

// OrderPayload builds the /v1/orders body for one order event.
func OrderPayload(event Event) map[string]any {
	return map[string]any{
		"op_id":        event.OpID,
		"game_farm_id": event.GameFarmID,
		"lot_id":       event.LotID,
		"qty":          event.Qty,
	}
}
