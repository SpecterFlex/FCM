package main

import (
	"crypto/rand"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// In-memory fake CrossMarket VPS for the end-to-end tests.  It mirrors the
// response shapes, HTTP status codes and error codes of the real VPS API
// closely enough to exercise the agent, and adds test-only hooks.

type fakeCommodity struct {
	Name        string
	Unit        string
	MinLot      int
	MinBuy      int
	RefPriceC   int
	CorridorPct int
}

var fakeCatalog = map[string]fakeCommodity{
	"wheat":  {Name: "Wheat", Unit: "L", MinLot: 500, MinBuy: 100, RefPriceC: 40, CorridorPct: 30},
	"barley": {Name: "Barley", Unit: "L", MinLot: 500, MinBuy: 100, RefPriceC: 38, CorridorPct: 30},
	"potato": {Name: "Potato", Unit: "L", MinLot: 500, MinBuy: 100, RefPriceC: 30, CorridorPct: 30},
}

var fakeTiers = map[string]bool{"easy": true, "normal": true, "hard": true}

const fakeMaxCreditAttempts = 10

type fakeInvite struct {
	UsedBy    string
	ExpiresAt float64
}

type fakeServer struct {
	ID            string
	Key           string
	KeyRevoked    bool
	Name          string
	Tier          string
	Status        string
	SuspendReason string
	SaveUID       string
	GameVersion   string
	ModVersion    string
	OpCounter     int
	LastHeartbeat float64
	CreatedAt     float64
}

type fakeFarm struct {
	ID         int
	ServerID   string
	Tier       string
	GameFarmID int
	Name       string
	Exports    []string
	CreatedAt  float64
}

type fakeLot struct {
	ID           int
	SellerFarmID int
	Tier         string
	SKU          string
	PriceC       int
	QtyTotal     int
	QtyAvailable int
	QtyReserved  int
	QtySold      int
	QtyReturned  int
	Status       string
	CreatedAt    float64
}

type fakeOrder struct {
	ID           int
	LotID        int
	Tier         string
	BuyerFarmID  int
	SellerFarmID int
	SKU          string
	Qty          int
	PriceC       int
	TotalC       int
	FeeC         int
	Status       string
	Reason       string
	CreatedAt    float64
	ExpiresAt    float64
	CompletedAt  *float64
}

type fakeCommand struct {
	ID        int
	ServerID  string
	FarmID    int
	Kind      string
	AmountC   int
	OrderID   *int
	LotID     *int
	Memo      string
	Status    string
	Attempts  int
	SentAt    *float64
	ExpiresAt *float64
	OK        *bool
	Reason    string
	CreatedAt float64
	AckedAt   *float64
}

type fakeForced struct {
	Status  int
	Payload map[string]any
}

type fakeOpKey struct {
	ServerID string
	OpID     string
}

type fakeFarmKey struct {
	ServerID   string
	GameFarmID int
}

type fakePickupKey struct {
	FarmID int
	SKU    string
}

type fakePriceKey struct {
	ServerID string
	SKU      string
}

type fakeVPS struct {
	mu sync.Mutex

	invites      map[string]*fakeInvite
	servers      map[string]*fakeServer
	farms        map[int]*fakeFarm
	lots         map[int]*fakeLot
	orders       map[int]*fakeOrder
	commands     map[int]*fakeCommand
	processedOps map[fakeOpKey]map[string]any
	pickups      map[fakePickupKey]int
	priceReports map[fakePriceKey]int

	nextFarmID    int
	nextLotID     int
	nextOrderID   int
	nextCommandID int

	feeBps               int
	placementFeeBps      int
	orderTtlS            float64
	cmdRetryS            float64
	newFarmCooldownS     float64
	allowSameServer      bool
	onlineWindowS        float64
	maxCommandsPerPull   int
	maxPriceReports      int
	maxEventsPerRequest  int
	maxAcksPerRequest    int
	maxFarmsPerHeartbeat int
	maxExportsPerFarm    int
	maxSKULen            int
	maxNameLen           int
	indexWindowDays      float64
	indexMinDeals        int
	indexBandPct         int

	forced          map[string]fakeForced
	forceAckError   map[int]int
	eventsFailAfter *int
	clockOffset     float64

	registerAttempts int
	heartbeatCalls   int
	eventsPosts      int
	ordersPosts      int
	acksPosts        int
	marketCalls      int
	eventsBatchSizes []int

	server *httptest.Server
}

func newFakeVPS() *fakeVPS {
	return &fakeVPS{
		invites:              make(map[string]*fakeInvite),
		servers:              make(map[string]*fakeServer),
		farms:                make(map[int]*fakeFarm),
		lots:                 make(map[int]*fakeLot),
		orders:               make(map[int]*fakeOrder),
		commands:             make(map[int]*fakeCommand),
		processedOps:         make(map[fakeOpKey]map[string]any),
		pickups:              make(map[fakePickupKey]int),
		priceReports:         make(map[fakePriceKey]int),
		nextFarmID:           1,
		nextLotID:            1,
		nextOrderID:          1,
		nextCommandID:        1,
		feeBps:               500,
		placementFeeBps:      0,
		orderTtlS:            120,
		cmdRetryS:            30,
		newFarmCooldownS:     0,
		onlineWindowS:        120,
		maxCommandsPerPull:   100,
		maxPriceReports:      50,
		maxEventsPerRequest:  100,
		maxAcksPerRequest:    200,
		maxFarmsPerHeartbeat: 500,
		maxExportsPerFarm:    20,
		maxSKULen:            100,
		maxNameLen:           60,
		indexWindowDays:      7,
		indexMinDeals:        5,
		indexBandPct:         15,
		forced:               make(map[string]fakeForced),
		forceAckError:        make(map[int]int),
	}
}

func (f *fakeVPS) now() float64 {
	return nowSeconds() + f.clockOffset
}

func (f *fakeVPS) advance(seconds float64) {
	f.clockOffset += seconds
}

func (f *fakeVPS) start() string {
	f.server = httptest.NewServer(http.HandlerFunc(f.serveHTTP))
	return f.baseURL()
}

func (f *fakeVPS) stop() {
	if f.server != nil {
		f.server.Close()
		f.server = nil
	}
}

func (f *fakeVPS) baseURL() string {
	if f.server == nil {
		panic("fakeVPS is not started")
	}
	return f.server.URL
}

func (f *fakeVPS) addInvite(code string) string {
	if code == "" {
		code = randomToken(12)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.invites[code] = &fakeInvite{ExpiresAt: f.now() + 86400}
	return code
}

func (f *fakeVPS) approve(serverID string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	srv := f.servers[serverID]
	if srv == nil {
		panic("unknown server " + serverID)
	}
	srv.Status = "active"
	srv.SuspendReason = ""
}

func (f *fakeVPS) revoke(serverID string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	srv := f.servers[serverID]
	if srv == nil {
		panic("unknown server " + serverID)
	}
	srv.Key = ""
	srv.KeyRevoked = true
}

func (f *fakeVPS) force(path string, status int, code, detail string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.forced[path] = fakeForced{Status: status, Payload: fakeError(code, detail)}
}

func (f *fakeVPS) clearForce(path string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if path == "" {
		f.forced = make(map[string]fakeForced)
		return
	}
	delete(f.forced, path)
}

func fakeError(code, detail string) map[string]any {
	return map[string]any{"ok": false, "error": code, "detail": detail}
}

func randomToken(n int) string {
	buf := make([]byte, n)
	if _, err := rand.Read(buf); err != nil {
		panic(err)
	}
	return base64.RawURLEncoding.EncodeToString(buf)
}

func randomID() string {
	buf := make([]byte, 16)
	if _, err := rand.Read(buf); err != nil {
		panic(err)
	}
	h := hex.EncodeToString(buf)
	return h[0:8] + "-" + h[8:12] + "-" + h[12:16] + "-" + h[16:20] + "-" + h[20:32]
}

func sendFakeJSON(w http.ResponseWriter, status int, payload map[string]any) {
	raw, err := marshalJSONNoEscape(payload)
	if err != nil {
		raw = []byte(`{"ok":false,"error":"internal_error"}`)
		status = 500
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_, _ = w.Write(raw)
}

func (f *fakeVPS) serveHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodGet {
		f.handleGetHTTP(w, r)
		return
	}
	if r.Method == http.MethodPost {
		f.handlePostHTTP(w, r)
		return
	}
	sendFakeJSON(w, 404, fakeError("not_found", r.URL.Path))
}

func (f *fakeVPS) handleGetHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	forced, hasForced := f.forced[r.URL.Path]
	f.mu.Unlock()
	if hasForced {
		sendFakeJSON(w, forced.Status, forced.Payload)
		return
	}
	if r.URL.Path == "/v1/market" {
		server, code := f.authenticate(r)
		if server == nil {
			sendFakeJSON(w, 401, fakeError(code, ""))
			return
		}
		f.mu.Lock()
		f.marketCalls++
		status := server.Status
		f.mu.Unlock()
		if status != "active" {
			sendFakeJSON(w, 403, fakeError("server_not_active", status))
			return
		}
		sendFakeJSON(w, 200, f.marketSnapshot(server))
		return
	}
	sendFakeJSON(w, 404, fakeError("not_found", r.URL.Path))
}

func (f *fakeVPS) countPost(path string) {
	switch path {
	case "/v1/heartbeat":
		f.heartbeatCalls++
	case "/v1/events":
		f.eventsPosts++
	case "/v1/orders":
		f.ordersPosts++
	case "/v1/acks":
		f.acksPosts++
	}
}

func (f *fakeVPS) authenticate(r *http.Request) (*fakeServer, string) {
	header := r.Header.Get("Authorization")
	if header == "" || !strings.HasPrefix(strings.ToLower(header), "bearer ") {
		return nil, "missing_key"
	}
	raw := strings.TrimSpace(header[7:])
	if raw == "" || !strings.Contains(raw, ".") {
		return nil, "invalid_key"
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, srv := range f.servers {
		if srv.Key != "" && subtle.ConstantTimeCompare([]byte(raw), []byte(srv.Key)) == 1 {
			return srv, ""
		}
	}
	return nil, "invalid_key"
}

func (f *fakeVPS) readJSONBody(r *http.Request) (map[string]any, string) {
	length := 0
	if rawLen := r.Header.Get("Content-Length"); rawLen != "" {
		parsed, err := strconv.Atoi(rawLen)
		if err != nil {
			return nil, "malformed content length"
		}
		length = parsed
	}
	var raw []byte
	if length > 0 {
		raw = make([]byte, length)
		if _, err := io.ReadFull(r.Body, raw); err != nil {
			return nil, "malformed json body"
		}
	}
	if len(raw) == 0 {
		return nil, "empty body"
	}
	value, err := decodeJSONValue(raw)
	if err != nil {
		return nil, "malformed json body"
	}
	obj, ok := value.(map[string]any)
	if !ok {
		return nil, "expected a JSON object"
	}
	return obj, ""
}

func (f *fakeVPS) handlePostHTTP(w http.ResponseWriter, r *http.Request) {
	path := r.URL.Path
	f.mu.Lock()
	f.countPost(path)
	forced, hasForced := f.forced[path]
	f.mu.Unlock()
	if hasForced {
		sendFakeJSON(w, forced.Status, forced.Payload)
		return
	}
	body, errCode := f.readJSONBody(r)
	if errCode != "" {
		sendFakeJSON(w, 422, fakeError("validation_error", errCode))
		return
	}
	var status int
	var payload map[string]any
	switch path {
	case "/v1/register":
		status, payload = f.handleRegister(body)
	case "/v1/heartbeat", "/v1/events", "/v1/orders", "/v1/acks":
		server, authErr := f.authenticate(r)
		if server == nil {
			status, payload = 401, fakeError(authErr, "")
			break
		}
		switch path {
		case "/v1/heartbeat":
			status, payload = f.handleHeartbeat(server, body)
		case "/v1/events":
			status, payload = f.handleEvents(server, body)
		case "/v1/orders":
			status, payload = f.handleOrder(server, body)
		case "/v1/acks":
			status, payload = f.handleAcks(server, body)
		}
	default:
		status, payload = 404, fakeError("not_found", path)
	}
	sendFakeJSON(w, status, payload)
}

// -- /v1/register ----------------------------------------------------------

func (f *fakeVPS) handleRegister(body map[string]any) (int, map[string]any) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.registerAttempts++
	tier := mapStrOrEmpty(body, "tier")
	if !fakeTiers[tier] {
		return 422, fakeError("bad_tier", tier)
	}
	invite := mapStrOrEmpty(body, "invite")
	inv := f.invites[invite]
	if inv == nil {
		return 404, fakeError("invite_invalid", "")
	}
	if inv.UsedBy != "" {
		return 409, fakeError("invite_used", "")
	}
	if inv.ExpiresAt <= f.now() {
		return 410, fakeError("invite_expired", "")
	}
	serverID := randomID()
	key := serverID + "." + randomToken(32)
	now := f.now()
	f.servers[serverID] = &fakeServer{
		ID:            serverID,
		Key:           key,
		Name:          mapStrOrEmpty(body, "name"),
		Tier:          tier,
		Status:        "pending",
		SaveUID:       mapStrOrEmpty(body, "save_uid"),
		GameVersion:   mapStrOrEmpty(body, "game_version"),
		ModVersion:    mapStrOrEmpty(body, "mod_version"),
		LastHeartbeat: now,
		CreatedAt:     now,
	}
	inv.UsedBy = serverID
	return 200, map[string]any{"server_id": serverID, "key": key, "status": "pending"}
}

// -- /v1/heartbeat ---------------------------------------------------------

func (f *fakeVPS) handleHeartbeat(server *fakeServer, body map[string]any) (int, map[string]any) {
	farms := asList(body["farms"])
	if len(farms) > f.maxFarmsPerHeartbeat {
		return 422, fakeError("validation_error", "too many farms")
	}
	for _, rawFarm := range farms {
		farm := asMap(rawFarm)
		if farm == nil {
			continue
		}
		if nameVal, ok := farm["name"]; ok && nameVal != nil {
			if runeLen(pyStr(nameVal)) > f.maxNameLen {
				return 422, fakeError("validation_error", "farm name too long")
			}
		}
		exports := asList(farm["exports"])
		if len(exports) > f.maxExportsPerFarm {
			return 422, fakeError("validation_error", "too many exports")
		}
		for _, sku := range exports {
			if runeLen(pyStr(sku)) > f.maxSKULen {
				return 422, fakeError("validation_error", "sku too long")
			}
		}
	}
	now := f.now()
	f.mu.Lock()
	defer f.mu.Unlock()
	server.LastHeartbeat = now
	server.GameVersion = mapStrOrEmpty(body, "game_version")
	server.ModVersion = mapStrOrEmpty(body, "mod_version")
	status := server.Status
	result := map[string]any{
		"status":      status,
		"reason":      server.SuspendReason,
		"commands":    []any{},
		"server_time": time.Unix(int64(now), 0).UTC().Format(time.RFC3339),
	}
	if status == "pending" || status == "suspended" {
		return 200, result
	}
	tier := mapStrOrEmpty(body, "tier")
	if tier == "" {
		tier = server.Tier
	}
	saveUID := strings.TrimSpace(mapStrOrEmpty(body, "save_uid"))
	opCounter := intFromAny(body["op_counter"])
	violation := ""
	if tier != server.Tier {
		violation = "tier_changed"
	} else if saveUID != "" && server.SaveUID != "" && saveUID != server.SaveUID {
		violation = "save_uid_changed"
	} else if opCounter < server.OpCounter {
		violation = "save_rollback"
	}
	if violation != "" {
		server.Status = "suspended"
		server.SuspendReason = violation
		result["status"] = "suspended"
		result["reason"] = violation
		return 200, result
	}
	if opCounter > server.OpCounter {
		server.OpCounter = opCounter
	}
	for _, rawFarm := range asList(body["farms"]) {
		farm := asMap(rawFarm)
		if farm == nil {
			continue
		}
		gameFarmID := intFromAny(farm["game_farm_id"])
		if gameFarmID <= 0 {
			continue
		}
		name := strings.TrimSpace(mapStrOrEmpty(farm, "name"))
		if name == "" {
			name = fmt.Sprintf("farm %d", gameFarmID)
		}
		existing := f.farmOfServerLocked(server, gameFarmID)
		if existing == nil {
			farmID := f.nextFarmID
			f.nextFarmID++
			exports := make([]string, 0)
			for _, item := range asList(farm["exports"]) {
				exports = append(exports, pyStr(item))
			}
			f.farms[farmID] = &fakeFarm{
				ID: farmID, ServerID: server.ID, Tier: server.Tier,
				GameFarmID: gameFarmID, Name: name, Exports: exports,
				CreatedAt: now,
			}
		} else {
			existing.Name = name
		}
	}
	result["commands"] = f.fetchCommandsLocked(server.ID, now)
	return 200, result
}

func (f *fakeVPS) farmOfServerLocked(server *fakeServer, gameFarmID int) *fakeFarm {
	for _, farm := range f.farms {
		if farm.ServerID == server.ID && farm.GameFarmID == gameFarmID {
			return farm
		}
	}
	return nil
}

func (f *fakeVPS) fetchCommandsLocked(serverID string, now float64) []any {
	retryBefore := now - f.cmdRetryS
	ids := make([]int, 0, len(f.commands))
	for id := range f.commands {
		ids = append(ids, id)
	}
	sort.Ints(ids)
	commands := make([]any, 0)
	for _, commandID := range ids {
		cmd := f.commands[commandID]
		if cmd.ServerID != serverID {
			continue
		}
		deliverable := cmd.Status == "pending" ||
			(cmd.Status == "sent" && cmd.SentAt != nil && *cmd.SentAt < retryBefore)
		if !deliverable {
			continue
		}
		if cmd.ExpiresAt != nil && *cmd.ExpiresAt <= now {
			continue
		}
		if cmd.Kind == "credit" && cmd.Status == "sent" && cmd.OK != nil && !*cmd.OK &&
			cmd.Attempts >= fakeMaxCreditAttempts {
			continue
		}
		cmd.Status = "sent"
		cmd.Attempts++
		sentAt := now
		cmd.SentAt = &sentAt
		gameFarmID := 0
		if farm := f.farms[cmd.FarmID]; farm != nil {
			gameFarmID = farm.GameFarmID
		}
		var orderID any
		if cmd.OrderID != nil {
			orderID = *cmd.OrderID
		}
		var lotID any
		if cmd.LotID != nil {
			lotID = *cmd.LotID
		}
		commands = append(commands, map[string]any{
			"command_id":   commandID,
			"type":         cmd.Kind,
			"game_farm_id": gameFarmID,
			"amount_c":     cmd.AmountC,
			"order_id":     orderID,
			"lot_id":       lotID,
			"memo":         cmd.Memo,
			"attempt":      cmd.Attempts,
		})
		if len(commands) >= f.maxCommandsPerPull {
			break
		}
	}
	return commands
}

// -- /v1/events ------------------------------------------------------------

func (f *fakeVPS) handleEvents(server *fakeServer, body map[string]any) (int, map[string]any) {
	f.mu.Lock()
	defer f.mu.Unlock()
	events := asList(body["events"])
	f.eventsBatchSizes = append(f.eventsBatchSizes, len(events))
	if len(events) > f.maxEventsPerRequest {
		return 422, fakeError("validation_error", "too many events")
	}
	if f.eventsFailAfter != nil && f.eventsPosts > *f.eventsFailAfter {
		return 401, fakeError("invalid_key", "forced unauthorized")
	}
	if server.Status != "active" {
		return 403, fakeError("server_not_active", server.Status)
	}
	results := make([]any, 0, len(events))
	for _, rawEvent := range events {
		event := asMap(rawEvent)
		if event == nil {
			event = map[string]any{}
		}
		results = append(results, f.handleOneEventLocked(server, event))
	}
	return 200, map[string]any{"results": results}
}

func (f *fakeVPS) handleOneEventLocked(server *fakeServer, ev map[string]any) map[string]any {
	now := f.now()
	etype := mapStrOrEmpty(ev, "type")
	opID := mapStrOrEmpty(ev, "op_id")
	var farm *fakeFarm
	var commodity fakeCommodity
	var hasCommodity bool
	switch etype {
	case "export", "pickup":
		gameFarmID := intFromAny(ev["game_farm_id"])
		sku := strings.TrimSpace(mapStrOrEmpty(ev, "sku"))
		qty := intFromAny(ev["qty"])
		priceC := intFromAny(ev["price_c"])
		if gameFarmID <= 0 || sku == "" || qty <= 0 || (etype == "export" && priceC <= 0) {
			return map[string]any{"op_id": opID, "ok": false, "error": "missing_field", "detail": etype}
		}
		farm = f.farmOfServerLocked(server, gameFarmID)
		if farm == nil {
			return map[string]any{"op_id": opID, "ok": false, "error": "farm_unknown", "detail": strconv.Itoa(gameFarmID)}
		}
		commodity, hasCommodity = fakeCatalog[sku]
		if !hasCommodity {
			return map[string]any{"op_id": opID, "ok": false, "error": "unknown_sku", "detail": sku}
		}
	case "cancel_lot":
		if intFromAny(ev["lot_id"]) <= 0 {
			return map[string]any{"op_id": opID, "ok": false, "error": "missing_field", "detail": etype}
		}
	case "prices":
		prices := make([]any, 0)
		if rawPrices := ev["prices"]; truthy(rawPrices) {
			list, ok := rawPrices.([]any)
			if !ok {
				return map[string]any{"op_id": opID, "ok": false, "error": "missing_field", "detail": "prices"}
			}
			prices = list
		}
		if len(prices) > f.maxPriceReports {
			return map[string]any{"op_id": opID, "ok": false, "error": "missing_field", "detail": "prices"}
		}
		for _, rawItem := range prices {
			item := asMap(rawItem)
			if item == nil {
				return map[string]any{"op_id": opID, "ok": false, "error": "missing_field", "detail": "prices"}
			}
			if strings.TrimSpace(mapStrOrEmpty(item, "sku")) == "" || intFromAny(item["price_c"]) <= 0 {
				return map[string]any{"op_id": opID, "ok": false, "error": "missing_field", "detail": "prices"}
			}
		}
	default:
		return map[string]any{"op_id": opID, "ok": false, "error": "missing_field", "detail": "type"}
	}
	key := fakeOpKey{ServerID: server.ID, OpID: opID}
	if existing, ok := f.processedOps[key]; ok {
		result := copyStringMap(existing)
		result["duplicate"] = true
		return result
	}
	var result map[string]any
	switch etype {
	case "export":
		result = f.doExportLocked(server, farm, commodity, ev, now)
	case "pickup":
		result = f.doPickupLocked(farm, ev)
	case "cancel_lot":
		result = f.doCancelLotLocked(server, ev)
	case "prices":
		result = f.doPricesLocked(server, ev)
	}
	f.processedOps[key] = result
	return result
}

func copyStringMap(m map[string]any) map[string]any {
	c := make(map[string]any, len(m)+1)
	for k, v := range m {
		c[k] = v
	}
	return c
}

func (f *fakeVPS) addPickupLocked(farmID int, sku string, qty int) {
	f.pickups[fakePickupKey{FarmID: farmID, SKU: sku}] += qty
}

func (f *fakeVPS) doExportLocked(server *fakeServer, farm *fakeFarm, commodity fakeCommodity,
	ev map[string]any, now float64) map[string]any {
	opID := mapStrOrEmpty(ev, "op_id")
	sku := strings.TrimSpace(mapStrOrEmpty(ev, "sku"))
	qty := intFromAny(ev["qty"])
	priceC := intFromAny(ev["price_c"])
	reject := func(code string) map[string]any {
		f.addPickupLocked(farm.ID, sku, qty)
		return map[string]any{"op_id": opID, "ok": false, "error": code, "returned_to_pickup": qty}
	}
	if len(farm.Exports) > 0 && !containsString(farm.Exports, sku) {
		return reject("sku_not_in_exports")
	}
	if now-farm.CreatedAt < f.newFarmCooldownS {
		return reject("farm_cooldown")
	}
	if qty < commodity.MinLot {
		return reject("lot_too_small")
	}
	lo := commodity.RefPriceC * (100 - commodity.CorridorPct) / 100
	hi := commodity.RefPriceC * (100 + commodity.CorridorPct) / 100
	if priceC < lo || priceC > hi {
		return reject("price_out_of_corridor")
	}
	placementC := qty * priceC * f.placementFeeBps / 10000
	lotStatus := "active"
	if placementC > 0 {
		lotStatus = "pending_fee"
	}
	lotID := f.nextLotID
	f.nextLotID++
	f.lots[lotID] = &fakeLot{
		ID: lotID, SellerFarmID: farm.ID, Tier: server.Tier, SKU: sku,
		PriceC: priceC, QtyTotal: qty, QtyAvailable: qty, Status: lotStatus,
		CreatedAt: now,
	}
	result := map[string]any{"op_id": opID, "ok": true, "lot_id": lotID}
	if placementC > 0 {
		result["pending_fee_c"] = placementC
		commandID := f.nextCommandID
		f.nextCommandID++
		lotRef := lotID
		f.commands[commandID] = &fakeCommand{
			ID: commandID, ServerID: server.ID, FarmID: farm.ID, Kind: "debit",
			AmountC: placementC, LotID: &lotRef, Memo: fmt.Sprintf("placement fee lot %d", lotID),
			Status: "pending", CreatedAt: now,
		}
	}
	return result
}

func (f *fakeVPS) doPickupLocked(farm *fakeFarm, ev map[string]any) map[string]any {
	opID := mapStrOrEmpty(ev, "op_id")
	sku := strings.TrimSpace(mapStrOrEmpty(ev, "sku"))
	qty := intFromAny(ev["qty"])
	key := fakePickupKey{FarmID: farm.ID, SKU: sku}
	available := f.pickups[key]
	if available < qty {
		return map[string]any{
			"op_id": opID, "ok": false, "error": "not_enough_in_pickup",
			"detail": fmt.Sprintf("sku=%s qty=%d", sku, qty),
		}
	}
	f.pickups[key] = available - qty
	return map[string]any{"op_id": opID, "ok": true, "left": f.pickups[key]}
}

func (f *fakeVPS) doCancelLotLocked(server *fakeServer, ev map[string]any) map[string]any {
	opID := mapStrOrEmpty(ev, "op_id")
	lotID := intFromAny(ev["lot_id"])
	lot := f.lots[lotID]
	if lot == nil || lot.Tier != server.Tier {
		return map[string]any{"op_id": opID, "ok": false, "error": "lot_not_found", "detail": strconv.Itoa(lotID)}
	}
	farm := f.farms[lot.SellerFarmID]
	if farm == nil || farm.ServerID != server.ID {
		return map[string]any{"op_id": opID, "ok": false, "error": "lot_not_found", "detail": strconv.Itoa(lotID)}
	}
	if lot.Status != "active" {
		return map[string]any{"op_id": opID, "ok": false, "error": "lot_not_active", "detail": lot.Status}
	}
	returned := lot.QtyAvailable
	lot.QtyReturned += returned
	lot.QtyAvailable = 0
	lot.Status = "cancelled"
	f.addPickupLocked(farm.ID, lot.SKU, returned)
	return map[string]any{"op_id": opID, "ok": true, "returned_to_pickup": returned}
}

func (f *fakeVPS) doPricesLocked(server *fakeServer, ev map[string]any) map[string]any {
	opID := mapStrOrEmpty(ev, "op_id")
	accepted := 0
	for _, rawItem := range asList(ev["prices"]) {
		item := asMap(rawItem)
		if item == nil {
			continue
		}
		sku := strings.TrimSpace(mapStrOrEmpty(item, "sku"))
		priceC := intFromAny(item["price_c"])
		if priceC <= 0 {
			continue
		}
		if _, ok := fakeCatalog[sku]; !ok {
			continue
		}
		f.priceReports[fakePriceKey{ServerID: server.ID, SKU: sku}] = priceC
		accepted++
	}
	return map[string]any{"op_id": opID, "ok": true, "accepted": accepted}
}

// -- /v1/orders ------------------------------------------------------------

func (f *fakeVPS) handleOrder(server *fakeServer, body map[string]any) (int, map[string]any) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if server.Status != "active" {
		return 403, fakeError("server_not_active", server.Status)
	}
	opID := mapStrOrEmpty(body, "op_id")
	key := fakeOpKey{ServerID: server.ID, OpID: opID}
	if existing, ok := f.processedOps[key]; ok {
		result := copyStringMap(existing)
		result["duplicate"] = true
		return 200, result
	}
	status, result := f.createOrderLocked(server, opID,
		intFromAny(body["game_farm_id"]), intFromAny(body["lot_id"]),
		intFromAny(body["qty"]), f.now())
	if status == 200 {
		f.processedOps[key] = result
	}
	return status, result
}

func (f *fakeVPS) createOrderLocked(server *fakeServer, opID string,
	gameFarmID, lotID, qty int, now float64) (int, map[string]any) {
	buyer := f.farmOfServerLocked(server, gameFarmID)
	if buyer == nil {
		return 404, fakeError("farm_unknown", strconv.Itoa(gameFarmID))
	}
	lot := f.lots[lotID]
	if lot == nil {
		return 404, fakeError("lot_not_found", strconv.Itoa(lotID))
	}
	if lot.Tier != server.Tier {
		return 403, fakeError("tier_mismatch", "")
	}
	if lot.Status != "active" {
		return 409, fakeError("lot_not_active", lot.Status)
	}
	seller := f.farms[lot.SellerFarmID]
	if seller == nil {
		return 404, fakeError("lot_not_found", strconv.Itoa(lotID))
	}
	sellerServer := f.servers[seller.ServerID]
	if sellerServer == nil || sellerServer.Status != "active" {
		detail := "unknown"
		if sellerServer != nil {
			detail = sellerServer.Status
		}
		return 409, fakeError("seller_unavailable", detail)
	}
	if seller.ID == buyer.ID {
		return 409, fakeError("own_lot", "")
	}
	if !f.allowSameServer && sellerServer.ID == server.ID {
		return 409, fakeError("same_server", "")
	}
	sku := lot.SKU
	if len(buyer.Exports) > 0 && containsString(buyer.Exports, sku) {
		return 409, fakeError("sku_blocked_by_specialization", sku)
	}
	if now-buyer.CreatedAt < f.newFarmCooldownS {
		return 409, fakeError("farm_cooldown", "")
	}
	if qty > lot.QtyAvailable {
		return 409, fakeError("insufficient_lot_quantity", fmt.Sprintf("available=%d", lot.QtyAvailable))
	}
	commodity := fakeCatalog[sku]
	if qty < commodity.MinBuy && qty != lot.QtyAvailable {
		return 422, fakeError("below_min_buy", fmt.Sprintf("min_buy=%d", commodity.MinBuy))
	}
	totalC := qty * lot.PriceC
	feeC := totalC * f.feeBps / 10000
	lot.QtyAvailable -= qty
	lot.QtyReserved += qty
	expiresAt := now + f.orderTtlS
	orderID := f.nextOrderID
	f.nextOrderID++
	f.orders[orderID] = &fakeOrder{
		ID: orderID, LotID: lotID, Tier: lot.Tier, BuyerFarmID: buyer.ID,
		SellerFarmID: seller.ID, SKU: sku, Qty: qty, PriceC: lot.PriceC,
		TotalC: totalC, FeeC: feeC, Status: "reserved", CreatedAt: now,
		ExpiresAt: expiresAt,
	}
	commandID := f.nextCommandID
	f.nextCommandID++
	orderRef := orderID
	expRef := expiresAt
	f.commands[commandID] = &fakeCommand{
		ID: commandID, ServerID: server.ID, FarmID: buyer.ID, Kind: "debit",
		AmountC: totalC, OrderID: &orderRef, Memo: fmt.Sprintf("order %d", orderID),
		Status: "pending", ExpiresAt: &expRef, CreatedAt: now,
	}
	return 200, map[string]any{
		"op_id": opID, "ok": true, "order_id": orderID,
		"total_c": totalC, "fee_c": feeC, "expires_at": expiresAt,
	}
}

// -- /v1/acks --------------------------------------------------------------

func (f *fakeVPS) handleAcks(server *fakeServer, body map[string]any) (int, map[string]any) {
	f.mu.Lock()
	defer f.mu.Unlock()
	acks := asList(body["acks"])
	if len(acks) > f.maxAcksPerRequest {
		return 422, fakeError("validation_error", "too many acks")
	}
	results := make([]any, 0, len(acks))
	for _, rawAck := range acks {
		ack := asMap(rawAck)
		if ack == nil {
			ack = map[string]any{}
		}
		results = append(results, f.handleOneAckLocked(server, ack))
	}
	return 200, map[string]any{"results": results}
}

func (f *fakeVPS) handleOneAckLocked(server *fakeServer, ack map[string]any) map[string]any {
	commandID := intFromAny(ack["command_id"])
	ok := truthy(ack["ok"])
	reason := mapStrOrEmpty(ack, "reason")
	now := f.now()
	cmd := f.commands[commandID]
	if cmd == nil || cmd.ServerID != server.ID {
		return map[string]any{"command_id": commandID, "result": "unknown_command"}
	}
	if forced := f.forceAckError[commandID]; forced > 0 {
		f.forceAckError[commandID] = forced - 1
		return map[string]any{"command_id": commandID, "result": "error", "detail": "forced"}
	}
	if cmd.Status == "acked" || cmd.Status == "failed" {
		return map[string]any{"command_id": commandID, "result": "duplicate"}
	}
	if cmd.Status != "sent" && cmd.Status != "expired" {
		return map[string]any{"command_id": commandID, "result": "unknown_command"}
	}
	if !ok {
		f.ackFailedLocked(cmd, reason, now)
		return map[string]any{"command_id": commandID, "result": "ok"}
	}
	if cmd.Kind == "credit" {
		cmd.Status = "acked"
		trueVal := true
		cmd.OK = &trueVal
		cmd.AckedAt = &now
	} else if cmd.OrderID != nil {
		f.ackDebitOrderLocked(cmd, now)
	} else if cmd.LotID != nil {
		f.ackDebitPlacementLocked(cmd, now)
	}
	return map[string]any{"command_id": commandID, "result": "ok"}
}

func (f *fakeVPS) ackFailedLocked(cmd *fakeCommand, reason string, now float64) {
	if reason == "" {
		reason = "ack_rejected"
	}
	if len(reason) > 200 {
		reason = reason[:200]
	}
	if cmd.Kind == "credit" {
		if cmd.Attempts < fakeMaxCreditAttempts {
			falseVal := false
			cmd.OK = &falseVal
			cmd.Reason = reason
			return
		}
	} else if cmd.Kind == "debit" && cmd.OrderID != nil {
		order := f.orders[*cmd.OrderID]
		if order != nil && order.Status == "reserved" {
			lot := f.lots[order.LotID]
			if lot != nil && lot.Status == "active" {
				lot.QtyAvailable += order.Qty
				lot.QtyReserved -= order.Qty
			}
			order.Status = "rejected"
			order.Reason = reason
		}
	} else if cmd.Kind == "debit" && cmd.LotID != nil {
		lot := f.lots[*cmd.LotID]
		if lot != nil && lot.Status == "pending_fee" {
			returned := lot.QtyAvailable
			lot.QtyReturned += returned
			lot.QtyAvailable = 0
			lot.Status = "cancelled"
			f.addPickupLocked(lot.SellerFarmID, lot.SKU, returned)
		}
	}
	cmd.Status = "failed"
	falseVal := false
	cmd.OK = &falseVal
	cmd.Reason = reason
	cmd.AckedAt = &now
}

func (f *fakeVPS) ackDebitOrderLocked(cmd *fakeCommand, now float64) {
	order := f.orders[*cmd.OrderID]
	if order == nil {
		cmd.Status = "acked"
		trueVal := true
		cmd.OK = &trueVal
		cmd.AckedAt = &now
		return
	}
	if order.Status == "reserved" {
		lot := f.lots[order.LotID]
		if lot != nil {
			lot.QtyReserved -= order.Qty
			lot.QtySold += order.Qty
			remaining := lot.QtyAvailable + lot.QtyReserved - order.Qty
			if lot.Status == "active" && remaining == 0 {
				lot.Status = "sold"
			}
		}
		order.Status = "completed"
		completedAt := now
		order.CompletedAt = &completedAt
		f.addPickupLocked(order.BuyerFarmID, order.SKU, order.Qty)
		seller := f.farms[order.SellerFarmID]
		if seller != nil {
			commandID := f.nextCommandID
			f.nextCommandID++
			orderRef := order.ID
			f.commands[commandID] = &fakeCommand{
				ID: commandID, ServerID: seller.ServerID, FarmID: seller.ID,
				Kind: "credit", AmountC: order.TotalC - order.FeeC, OrderID: &orderRef,
				Memo: fmt.Sprintf("payout order %d", order.ID), Status: "pending",
				CreatedAt: now,
			}
		}
	} else {
		order.Status = "refunded"
		order.Reason = "late_ack"
	}
	cmd.Status = "acked"
	trueVal := true
	cmd.OK = &trueVal
	cmd.AckedAt = &now
}

func (f *fakeVPS) ackDebitPlacementLocked(cmd *fakeCommand, now float64) {
	lot := f.lots[*cmd.LotID]
	if lot != nil && lot.Status == "pending_fee" {
		lot.Status = "active"
	} else {
		farm := f.farms[cmd.FarmID]
		if farm != nil {
			commandID := f.nextCommandID
			f.nextCommandID++
			f.commands[commandID] = &fakeCommand{
				ID: commandID, ServerID: farm.ServerID, FarmID: farm.ID,
				Kind: "credit", AmountC: cmd.AmountC,
				Memo:   fmt.Sprintf("refund placement fee command %d", cmd.ID),
				Status: "pending", CreatedAt: now,
			}
		}
	}
	cmd.Status = "acked"
	trueVal := true
	cmd.OK = &trueVal
	cmd.AckedAt = &now
}

// -- /v1/market ------------------------------------------------------------

func (f *fakeVPS) marketSnapshot(server *fakeServer) map[string]any {
	f.mu.Lock()
	defer f.mu.Unlock()
	now := f.now()
	tier := server.Tier
	onlineCutoff := now - f.onlineWindowS
	lotIDs := make([]int, 0, len(f.lots))
	for id := range f.lots {
		lotIDs = append(lotIDs, id)
	}
	sort.Ints(lotIDs)
	lots := make([]any, 0)
	for _, lotID := range lotIDs {
		lot := f.lots[lotID]
		if lot.Tier != tier || lot.Status != "active" || lot.QtyAvailable <= 0 {
			continue
		}
		farm := f.farms[lot.SellerFarmID]
		if farm == nil {
			continue
		}
		srv := f.servers[farm.ServerID]
		if srv == nil || srv.Status != "active" {
			continue
		}
		lots = append(lots, map[string]any{
			"lot_id":        lotID,
			"sku":           lot.SKU,
			"price_c":       lot.PriceC,
			"qty_available": lot.QtyAvailable,
			"seller_farm":   farm.Name,
			"seller_server": srv.Name,
			"seller_online": srv.Status == "active" && srv.LastHeartbeat > onlineCutoff,
		})
	}
	type pickupEntry struct {
		farmID int
		sku    string
		qty    int
	}
	pickupEntries := make([]pickupEntry, 0)
	for key, qty := range f.pickups {
		farm := f.farms[key.FarmID]
		if farm == nil || farm.ServerID != server.ID || qty <= 0 {
			continue
		}
		pickupEntries = append(pickupEntries, pickupEntry{farmID: farm.GameFarmID, sku: key.SKU, qty: qty})
	}
	sort.Slice(pickupEntries, func(i, j int) bool {
		if pickupEntries[i].farmID != pickupEntries[j].farmID {
			return pickupEntries[i].farmID < pickupEntries[j].farmID
		}
		return pickupEntries[i].sku < pickupEntries[j].sku
	})
	pickups := make([]any, 0, len(pickupEntries))
	for _, entry := range pickupEntries {
		pickups = append(pickups, map[string]any{
			"game_farm_id": entry.farmID,
			"sku":          entry.sku,
			"qty":          entry.qty,
		})
	}
	since := now - f.indexWindowDays*86400
	deals := make(map[fakePriceKey][]int)
	orderIDs := make([]int, 0, len(f.orders))
	for id := range f.orders {
		orderIDs = append(orderIDs, id)
	}
	sort.Ints(orderIDs)
	for _, orderID := range orderIDs {
		order := f.orders[orderID]
		if order.Status == "completed" && order.CompletedAt != nil && *order.CompletedAt > since {
			key := fakePriceKey{ServerID: order.Tier, SKU: order.SKU}
			deals[key] = append(deals[key], order.PriceC)
		}
	}
	skus := make([]string, 0, len(fakeCatalog))
	for sku := range fakeCatalog {
		skus = append(skus, sku)
	}
	sort.Strings(skus)
	catalog := make([]any, 0, len(skus))
	for _, sku := range skus {
		commodity := fakeCatalog[sku]
		lo := commodity.RefPriceC * (100 - commodity.CorridorPct) / 100
		hi := commodity.RefPriceC * (100 + commodity.CorridorPct) / 100
		var indexPriceC any
		indexDeals := 0
		prices := deals[fakePriceKey{ServerID: tier, SKU: sku}]
		if len(prices) > 0 {
			sort.Ints(prices)
			indexPriceC = prices[(len(prices)+1)/2-1]
			indexDeals = len(prices)
			if indexDeals >= f.indexMinDeals {
				indexVal := indexPriceC.(int)
				bandLo := indexVal * (100 - f.indexBandPct) / 100
				bandHi := indexVal * (100 + f.indexBandPct) / 100
				newLo := lo
				if bandLo > newLo {
					newLo = bandLo
				}
				newHi := hi
				if bandHi < newHi {
					newHi = bandHi
				}
				if newLo <= newHi {
					lo, hi = newLo, newHi
				}
			}
		}
		catalog = append(catalog, map[string]any{
			"sku": sku, "name": commodity.Name, "unit": commodity.Unit,
			"min_lot": commodity.MinLot, "min_buy": commodity.MinBuy,
			"ref_price_c": commodity.RefPriceC, "corridor_pct": commodity.CorridorPct,
			"min_price_c": lo, "max_price_c": hi,
			"index_price_c": indexPriceC, "index_deals": indexDeals,
		})
	}
	return map[string]any{
		"tier":              tier,
		"fee_bps":           f.feeBps,
		"placement_fee_bps": f.placementFeeBps,
		"catalog":           catalog,
		"lots":              lots,
		"pickups":           pickups,
	}
}
