package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"encoding/xml"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"runtime"
	"sort"
	"strings"
	"testing"
	"time"
)

// --------------------------------------------------------------------------
// Outbox.xml builders (spec 9.3): the "mod" side of the tests.
// --------------------------------------------------------------------------

var xmlTestEscaper = strings.NewReplacer(
	"&", "&amp;", "<", "&lt;", ">", "&gt;", `"`, "&quot;")

func xmlEscapeText(text string) string { return xmlTestEscaper.Replace(text) }

func farmXMLText(gameFarmID int, name, exports string) string {
	return fmt.Sprintf(`    <farm id="%d" name="%s" exports="%s"/>`,
		gameFarmID, xmlEscapeText(name), xmlEscapeText(exports))
}

func exportEventXML(opID string, farmID int, sku string, qty, priceC int) string {
	return fmt.Sprintf(`    <event opId="%s" type="export" farmId="%d" sku="%s" qty="%d" priceC="%d" lotId="0"/>`,
		opID, farmID, sku, qty, priceC)
}

func pickupEventXML(opID string, farmID int, sku string, qty int) string {
	return fmt.Sprintf(`    <event opId="%s" type="pickup" farmId="%d" sku="%s" qty="%d" priceC="0" lotId="0"/>`,
		opID, farmID, sku, qty)
}

func orderEventXML(opID string, farmID, lotID, qty int) string {
	return fmt.Sprintf(`    <event opId="%s" type="order" farmId="%d" sku="" qty="%d" priceC="0" lotId="%d"/>`,
		opID, farmID, qty, lotID)
}

type pricePair struct {
	sku    string
	priceC int
}

func pricesEventXML(opID string, pairs []pricePair) string {
	var children strings.Builder
	for _, pair := range pairs {
		fmt.Fprintf(&children, "\n      <price sku=\"%s\" priceC=\"%d\"/>", pair.sku, pair.priceC)
	}
	return fmt.Sprintf("    <event opId=\"%s\" type=\"prices\" farmId=\"0\" sku=\"\" qty=\"0\" priceC=\"0\" lotId=\"0\">%s\n    </event>",
		opID, children.String())
}

func ackXMLText(commandID int, ok bool, reason string) string {
	reasonAttr := ""
	if reason != "" {
		reasonAttr = fmt.Sprintf(` reason="%s"`, xmlEscapeText(reason))
	}
	okText := "false"
	if ok {
		okText = "true"
	}
	return fmt.Sprintf(`    <ack commandId="%d" ok="%s"%s/>`, commandID, okText, reasonAttr)
}

func outboxTextFull(farms, events, acks []string, saveUID, tier string, opCounter int) string {
	lines := []string{
		fmt.Sprintf(`<outbox saveUid="%s" tier="%s" opCounter="%d" gameVersion="1.15.0.0" modVersion="1.0.0">`,
			saveUID, tier, opCounter),
		"  <farms>",
	}
	lines = append(lines, farms...)
	lines = append(lines, "  </farms>", "  <events>")
	lines = append(lines, events...)
	lines = append(lines, "  </events>", "  <acks>")
	lines = append(lines, acks...)
	lines = append(lines, "  </acks>", "</outbox>")
	return strings.Join(lines, "\n") + "\n"
}

func outboxText(farms, events, acks []string) string {
	return outboxTextFull(farms, events, acks, "save-1", "normal", 1)
}

// --------------------------------------------------------------------------
// Inbox.xml / state file readers.
// --------------------------------------------------------------------------

type parsedInbox struct {
	status    string
	reason    string
	commands  map[string]map[string]string
	results   map[string]map[string]string
	confirmed []string
}

func parseInboxFile(t *testing.T, path string) *parsedInbox {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read inbox: %v", err)
	}
	inbox := &parsedInbox{
		commands: make(map[string]map[string]string),
		results:  make(map[string]map[string]string),
	}
	dec := xml.NewDecoder(strings.NewReader(string(raw)))
	section := ""
	for {
		tok, err := dec.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatalf("parse inbox: %v", err)
		}
		switch el := tok.(type) {
		case xml.StartElement:
			attrs := make(map[string]string, len(el.Attr))
			for _, attr := range el.Attr {
				attrs[attr.Name.Local] = attr.Value
			}
			if el.Name.Local == "inbox" {
				inbox.status = attrs["status"]
				inbox.reason = attrs["reason"]
				continue
			}
			if el.Name.Local == "commands" || el.Name.Local == "results" || el.Name.Local == "ackConfirmed" {
				section = el.Name.Local
				continue
			}
			switch section {
			case "commands":
				if el.Name.Local == "command" {
					inbox.commands[attrs["id"]] = attrs
				}
			case "results":
				if el.Name.Local == "result" {
					inbox.results[attrs["opId"]] = attrs
				}
			case "ackConfirmed":
				if el.Name.Local == "ack" {
					inbox.confirmed = append(inbox.confirmed, attrs["commandId"])
				}
			}
		case xml.EndElement:
			if el.Name.Local == section {
				section = ""
			}
		}
	}
	return inbox
}

func readStateFileRaw(t *testing.T, path string) map[string]any {
	t.Helper()
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read state: %v", err)
	}
	var data map[string]any
	if err := json.Unmarshal(raw, &data); err != nil {
		t.Fatalf("parse state: %v", err)
	}
	return data
}

func intVal(v any) int {
	switch x := v.(type) {
	case float64:
		return int(x)
	case int:
		return x
	case json.Number:
		n, _ := x.Int64()
		return int(n)
	default:
		return 0
	}
}

func assertEqual(t *testing.T, got, want any) {
	t.Helper()
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %#v, want %#v", got, want)
	}
}

func assertTrue(t *testing.T, cond bool, msg string) {
	t.Helper()
	if !cond {
		t.Fatalf("assertion failed: %s", msg)
	}
}

func stateMap(t *testing.T, state map[string]any, key string) map[string]any {
	t.Helper()
	m, _ := state[key].(map[string]any)
	if m == nil {
		return map[string]any{}
	}
	return m
}

// --------------------------------------------------------------------------
// Shared harness: one fake VPS + one temp dir per test.
// --------------------------------------------------------------------------

type agentHarness struct {
	t          *testing.T
	tmpdir     string
	modDir     string
	statePath  string
	inboxPath  string
	marketPath string
	fake       *fakeVPS
}

func newAgentHarness(t *testing.T) *agentHarness {
	t.Helper()
	tmp := t.TempDir()
	modDir := filepath.Join(tmp, "mod")
	if err := os.MkdirAll(modDir, 0o755); err != nil {
		t.Fatal(err)
	}
	fake := newFakeVPS()
	fake.start()
	t.Cleanup(fake.stop)
	return &agentHarness{
		t:          t,
		tmpdir:     tmp,
		modDir:     modDir,
		statePath:  filepath.Join(tmp, "agent_state.json"),
		inboxPath:  filepath.Join(modDir, "inbox.xml"),
		marketPath: filepath.Join(modDir, "market.xml"),
		fake:       fake,
	}
}

func (h *agentHarness) makeConfig(overrides ...func(*Config)) *Config {
	cfg := &Config{
		VPSURL:             h.fake.baseURL(),
		ModDir:             h.modDir,
		Invite:             "",
		ServerName:         "Test server",
		PollSeconds:        1,
		HeartbeatSeconds:   5,
		MarketSeconds:      5,
		GameTimeoutSeconds: 3600,
		CAFile:             "",
		Insecure:           false,
		LaunchCommand:      "",
		SourcePath:         "config.ini",
	}
	for _, override := range overrides {
		override(cfg)
	}
	return cfg
}

func (h *agentHarness) makeLoop(config *Config) *AgentLoop {
	return NewAgentLoop(config, h.statePath, nil, nil, nil)
}

func (h *agentHarness) writeOutbox(text string) string {
	h.t.Helper()
	path := filepath.Join(h.modDir, "outbox.xml")
	if err := os.WriteFile(path, []byte(text), 0o644); err != nil {
		h.t.Fatal(err)
	}
	return path
}

func (h *agentHarness) writeOutboxAt(dir, text string) string {
	h.t.Helper()
	path := filepath.Join(dir, "outbox.xml")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		h.t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(text), 0o644); err != nil {
		h.t.Fatal(err)
	}
	return path
}

func (h *agentHarness) readState() map[string]any {
	h.t.Helper()
	return readStateFileRaw(h.t, h.statePath)
}

func (h *agentHarness) registerAndApprove(loop *AgentLoop, t0 float64) string {
	h.t.Helper()
	loop.Tick(t0)
	state := h.readState()
	return state["server_id"].(string)
}

func (h *agentHarness) results() map[string]any {
	h.t.Helper()
	return stateMap(h.t, h.readState(), "results")
}

func (h *agentHarness) result(opID string) map[string]any {
	h.t.Helper()
	res := h.results()
	m, _ := res[opID].(map[string]any)
	if m == nil {
		h.t.Fatalf("result %q missing from %#v", opID, res)
	}
	return m
}

// --------------------------------------------------------------------------
// 1. Registration and heartbeat.
// --------------------------------------------------------------------------

func TestRegistrationAndHeartbeat(t *testing.T) {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-TEST-1")
	h.writeOutbox(outboxText([]string{farmXMLText(1, "Alpha Farm", "wheat,barley")}, nil, nil))
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	t0 := nowSeconds()

	// First tick: registration.
	loop.Tick(t0)
	assertEqual(t, h.fake.registerAttempts, 1)
	assertEqual(t, len(h.fake.servers), 1)
	var server *fakeServer
	for _, srv := range h.fake.servers {
		server = srv
	}
	assertEqual(t, server.Status, "pending")
	assertEqual(t, server.Tier, "normal")
	assertEqual(t, server.SaveUID, "save-1")
	state := h.readState()
	serverID := state["server_id"].(string)
	key := state["key"].(string)
	assertTrue(t, serverID != "", "server_id set")
	assertTrue(t, strings.HasPrefix(key, serverID+"."), "key prefix")
	assertEqual(t, state["status"], "pending")
	assertEqual(t, parseInboxFile(t, h.inboxPath).status, "pending")
	assertEqual(t, h.fake.heartbeatCalls, 0)

	// Second tick: heartbeat while still pending.
	loop.Tick(t0 + 5)
	assertEqual(t, h.fake.heartbeatCalls, 1)
	assertEqual(t, parseInboxFile(t, h.inboxPath).status, "pending")

	// Admin approves; the next heartbeat flips the status to active.
	h.fake.approve(serverID)
	loop.Tick(t0 + 10)
	assertEqual(t, h.fake.heartbeatCalls, 2)
	assertEqual(t, parseInboxFile(t, h.inboxPath).status, "active")
	assertEqual(t, h.readState()["status"], "active")

	// The farm reported in the heartbeat reached the VPS.
	assertEqual(t, len(h.fake.farms), 1)
	var farm *fakeFarm
	for _, f := range h.fake.farms {
		farm = f
	}
	assertEqual(t, farm.Name, "Alpha Farm")
	assertEqual(t, farm.Exports, []string{"wheat", "barley"})
	assertEqual(t, h.fake.registerAttempts, 1)
}

// --------------------------------------------------------------------------
// 2. Invite rejection without retries.
// --------------------------------------------------------------------------

func TestInviteRejectionWithoutRetries(t *testing.T) {
	h := newAgentHarness(t)
	t0 := nowSeconds()
	h.writeOutbox(outboxText([]string{farmXMLText(1, "Alpha Farm", "")}, nil, nil))

	// a) No invite configured: wait 30 s, never hammer the VPS.
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = "" }))
	loop.Tick(t0)
	loop.Tick(t0 + 10)
	loop.Tick(t0 + 31)
	assertEqual(t, h.fake.registerAttempts, 0)

	// b) Invalid invite: every rejection (except 429) pauses 60 s.
	stateB := filepath.Join(h.tmpdir, "state-b.json")
	loopB := NewAgentLoop(h.makeConfig(func(c *Config) { c.Invite = "WRONG-INVITE" }),
		stateB, nil, nil, nil)
	loopB.Tick(t0)
	assertEqual(t, h.fake.registerAttempts, 1)
	loopB.Tick(t0 + 30)
	assertEqual(t, h.fake.registerAttempts, 1)
	loopB.Tick(t0 + 61)
	assertEqual(t, h.fake.registerAttempts, 2)
}

// --------------------------------------------------------------------------
// 3. Game not started: missing or stale outbox -> do nothing.
// --------------------------------------------------------------------------

func TestGameNotStarted(t *testing.T) {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-TEST-3")
	config := h.makeConfig(func(c *Config) { c.Invite = invite })
	loop := h.makeLoop(config)
	t0 := nowSeconds()

	// No outbox at all: the agent must do absolutely nothing.
	loop.Tick(t0)
	_, err := os.Stat(h.inboxPath)
	assertTrue(t, os.IsNotExist(err), "inbox must not exist")
	_, err = os.Stat(h.statePath)
	assertTrue(t, os.IsNotExist(err), "state must not exist")
	assertEqual(t, h.fake.registerAttempts, 0)

	// Stale outbox (the game closed): still nothing, no heartbeat.
	outboxPath := h.writeOutbox(outboxText(nil, nil, nil))
	stale := time.Unix(int64(t0-float64(config.GameTimeoutSeconds)-10), 0)
	if err := os.Chtimes(outboxPath, stale, stale); err != nil {
		t.Fatal(err)
	}
	loop.Tick(t0)
	_, err = os.Stat(h.inboxPath)
	assertTrue(t, os.IsNotExist(err), "inbox must not exist for stale outbox")
	assertEqual(t, h.fake.registerAttempts, 0)
	assertEqual(t, h.fake.heartbeatCalls, 0)

	// The mod starts again and rewrites the outbox: work resumes.
	h.writeOutbox(outboxText([]string{farmXMLText(1, "Alpha Farm", "")}, nil, nil))
	loop.Tick(t0)
	assertEqual(t, h.fake.registerAttempts, 1)
	_, err = os.Stat(h.inboxPath)
	assertTrue(t, err == nil, "inbox created")
}

// --------------------------------------------------------------------------
// 4. Broken outbox.xml: unparseable -> do nothing.
// --------------------------------------------------------------------------

func TestBrokenOutbox(t *testing.T) {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-TEST-4")
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	t0 := nowSeconds()

	// Garbage bytes: unparseable XML -> do nothing.
	outboxPath := filepath.Join(h.modDir, "outbox.xml")
	if err := os.WriteFile(outboxPath, []byte("<outbox><broken\x00 garbage"), 0o644); err != nil {
		t.Fatal(err)
	}
	loop.Tick(t0)
	_, err := os.Stat(h.inboxPath)
	assertTrue(t, os.IsNotExist(err), "inbox absent after garbage")
	_, err = os.Stat(h.statePath)
	assertTrue(t, os.IsNotExist(err), "state absent after garbage")
	assertEqual(t, h.fake.registerAttempts, 0)

	// Valid XML but a wrong root element: still "do nothing".
	if err := os.WriteFile(outboxPath, []byte("<notanoutbox/>"), 0o644); err != nil {
		t.Fatal(err)
	}
	loop.Tick(t0 + 1)
	_, err = os.Stat(h.inboxPath)
	assertTrue(t, os.IsNotExist(err), "inbox absent after wrong root")
	assertEqual(t, h.fake.registerAttempts, 0)

	// A valid outbox again: the agent recovers immediately.
	h.writeOutbox(outboxText([]string{farmXMLText(1, "Alpha Farm", "")}, nil, nil))
	loop.Tick(t0 + 2)
	assertEqual(t, h.fake.registerAttempts, 1)
}

// --------------------------------------------------------------------------
// 5. Events, orders, results: happy paths, rejections, cleanup.
// --------------------------------------------------------------------------

func TestEventsOrdersResultsAndCleanup(t *testing.T) {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-TEST-5")
	h.fake.allowSameServer = true
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	t0 := nowSeconds()
	farms := []string{farmXMLText(1, "Seller Farm", "wheat,barley"), farmXMLText(2, "Buyer Farm", "")}

	// Registration; the outbox already carries the first events.
	events := []string{
		exportEventXML("op-1", 1, "wheat", 5000, 42),
		exportEventXML("op-2", 1, "wheat", 5000, 99), // out of corridor
		exportEventXML("op-5", 1, "wheat", 0, 42),    // invalid locally
		pricesEventXML("op-6", []pricePair{{"wheat", 47}}),
	}
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0)
	serverID := h.readState()["server_id"].(string)
	h.fake.approve(serverID)

	// Active tick: one batch POST /v1/events.
	loop.Tick(t0 + 5)
	assertEqual(t, h.fake.eventsPosts, 1)
	res1 := h.result("op-1")
	assertEqual(t, res1["ok"], true)
	assertEqual(t, intVal(res1["lot_id"]), 1)
	res2 := h.result("op-2")
	assertEqual(t, res2["error"], "price_out_of_corridor")
	assertEqual(t, intVal(res2["returned_to_pickup"]), 5000)
	assertEqual(t, h.result("op-5")["error"], "invalid_event")
	res6 := h.result("op-6")
	assertEqual(t, res6["ok"], true)
	assertEqual(t, intVal(res6["accepted"]), 1)
	// The locally invalid event never reached the VPS.
	for key := range h.fake.processedOps {
		assertTrue(t, key.OpID != "op-5", "op-5 must not reach VPS")
	}
	// And it is answered to the mod immediately (spec 9.7).
	inbox := parseInboxFile(t, h.inboxPath)
	assertEqual(t, inbox.results["op-5"]["ok"], "false")
	assertEqual(t, inbox.results["op-5"]["error"], "invalid_event")

	// The rejected grain went back to the pickup; pick some of it up.
	events = append(events, pickupEventXML("op-7", 1, "wheat", 1000))
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0 + 10)
	res7 := h.result("op-7")
	assertEqual(t, res7["ok"], true)
	assertEqual(t, intVal(res7["left"]), 4000)

	// Orders (lot 1 exists now): one succeeds, one is rejected.
	events = append(events, orderEventXML("op-3", 2, 1, 500))
	events = append(events, orderEventXML("op-4", 2, 1, 5000)) // more than left
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0 + 15)
	assertEqual(t, h.fake.ordersPosts, 2)
	res3 := h.result("op-3")
	assertEqual(t, res3["ok"], true)
	assertEqual(t, intVal(res3["order_id"]), 1)
	assertEqual(t, h.result("op-4")["error"], "insufficient_lot_quantity")

	// Nothing is sent twice: results already exist for every op.
	beforeEvents := h.fake.eventsPosts
	beforeOrders := h.fake.ordersPosts
	loop.Tick(t0 + 20)
	assertEqual(t, h.fake.eventsPosts, beforeEvents)
	assertEqual(t, h.fake.ordersPosts, beforeOrders)

	// Cleanup (spec 9.6): the mod stops listing op-2/op-4, their
	// results disappear while the others stay.
	keptEvents := make([]string, 0)
	for _, event := range events {
		if !strings.Contains(event, `opId="op-2"`) && !strings.Contains(event, `opId="op-4"`) {
			keptEvents = append(keptEvents, event)
		}
	}
	h.writeOutbox(outboxText(farms, keptEvents, nil))
	loop.Tick(t0 + 25)
	results := h.results()
	_, has2 := results["op-2"]
	_, has4 := results["op-4"]
	assertTrue(t, !has2 && !has4, "op-2/op-4 cleaned up")
	for _, opID := range []string{"op-1", "op-3", "op-5", "op-6", "op-7"} {
		_, ok := results[opID]
		assertTrue(t, ok, "result kept: "+opID)
	}
	inbox = parseInboxFile(t, h.inboxPath)
	_, has2 = inbox.results["op-2"]
	_, has1 := inbox.results["op-1"]
	assertTrue(t, !has2 && has1, "inbox cleanup")
}

// --------------------------------------------------------------------------
// 6. farm_unknown: extra heartbeat, then retry (spec 9.7).
// --------------------------------------------------------------------------

func TestFarmUnknownRetryAfterHeartbeat(t *testing.T) {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-TEST-6")
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	t0 := nowSeconds()
	farmsOne := []string{farmXMLText(1, "Alpha Farm", "wheat")}
	farmsTwo := []string{farmXMLText(1, "Alpha Farm", "wheat"), farmXMLText(2, "Beta Farm", "")}
	events := []string{exportEventXML("op-x", 2, "wheat", 5000, 42)}

	h.writeOutbox(outboxText(farmsOne, events, nil))
	loop.Tick(t0)
	h.fake.approve(h.readState()["server_id"].(string))

	// The event references a farm the VPS does not know yet (only
	// farm 1 was reported): transient, no result is created, and an
	// extra heartbeat is sent out of cycle.
	loop.Tick(t0 + 5)
	state := h.readState()
	_, hasOpX := stateMap(t, state, "results")["op-x"]
	assertTrue(t, !hasOpX, "op-x must not have a result yet")
	assertTrue(t, h.fake.heartbeatCalls >= 2, "extra heartbeat sent")

	// The mod now reports the new farm too: the event succeeds.
	h.writeOutbox(outboxText(farmsTwo, events, nil))
	loop.Tick(t0 + 10)
	resX := h.result("op-x")
	assertEqual(t, resX["ok"], true)
	assertEqual(t, intVal(resX["lot_id"]), 1)
}

// --------------------------------------------------------------------------
// 7. Rate-limited orders (429) get no result.
// --------------------------------------------------------------------------

func TestOrdersRateLimitedGetNoResult(t *testing.T) {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-TEST-7")
	h.fake.allowSameServer = true
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	t0 := nowSeconds()
	farms := []string{farmXMLText(1, "Seller Farm", "wheat"), farmXMLText(2, "Buyer Farm", "")}

	h.writeOutbox(outboxText(farms, []string{exportEventXML("op-1", 1, "wheat", 5000, 42)}, nil))
	loop.Tick(t0)
	h.fake.approve(h.readState()["server_id"].(string))
	loop.Tick(t0 + 5) // active; lot 1 exists

	// The VPS rate-limits orders.
	h.fake.force("/v1/orders", 429, "too_many_requests", "")
	events := []string{
		exportEventXML("op-1", 1, "wheat", 5000, 42),
		orderEventXML("op-2", 2, 1, 500),
	}
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0 + 10)
	assertEqual(t, h.fake.ordersPosts, 1)
	_, hasOp2 := h.results()["op-2"]
	assertTrue(t, !hasOp2, "no result on 429")

	// Inside the 30 s pause nothing is retried.
	loop.Tick(t0 + 20)
	assertEqual(t, h.fake.ordersPosts, 1)

	// After the pause the very same order goes through.
	h.fake.clearForce("/v1/orders")
	loop.Tick(t0 + 41)
	res2 := h.result("op-2")
	assertEqual(t, res2["ok"], true)
	assertEqual(t, intVal(res2["order_id"]), 1)
	assertEqual(t, h.fake.ordersPosts, 2)
}

// --------------------------------------------------------------------------
// 7b. Order farm_unknown (buyer farm not synced yet) is transient.
// --------------------------------------------------------------------------

func TestOrderFarmUnknownIsTransient(t *testing.T) {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-TEST-7B")
	h.fake.allowSameServer = true
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	t0 := nowSeconds()
	farms := []string{farmXMLText(1, "Seller Farm", "wheat"), farmXMLText(2, "Buyer Farm", "")}

	h.writeOutbox(outboxText(farms, []string{exportEventXML("op-1", 1, "wheat", 5000, 42)}, nil))
	loop.Tick(t0)
	h.fake.approve(h.readState()["server_id"].(string))
	loop.Tick(t0 + 5) // active; lot 1 exists

	events := []string{
		exportEventXML("op-1", 1, "wheat", 5000, 42),
		orderEventXML("op-2", 2, 1, 500),
	}
	h.writeOutbox(outboxText(farms, events, nil))
	h.fake.force("/v1/orders", 404, "farm_unknown", "")
	loop.Tick(t0 + 10)
	assertEqual(t, h.fake.ordersPosts, 1)
	_, hasOp2 := h.results()["op-2"]
	assertTrue(t, !hasOp2, "no result for farm_unknown order")

	h.fake.clearForce("/v1/orders")
	loop.Tick(t0 + 15)
	res2 := h.result("op-2")
	assertEqual(t, res2["ok"], true)
	assertEqual(t, intVal(res2["order_id"]), 1)
}

// --------------------------------------------------------------------------
// 8. Command delivery and ack cycle.
// --------------------------------------------------------------------------

func TestCommandAndAckCycle(t *testing.T) {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-TEST-8")
	h.fake.allowSameServer = true
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	t0 := nowSeconds()
	farms := []string{farmXMLText(1, "Seller Farm", "wheat"), farmXMLText(2, "Buyer Farm", "")}
	events := []string{exportEventXML("op-1", 1, "wheat", 5000, 42)}

	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0)
	h.fake.approve(h.readState()["server_id"].(string))
	loop.Tick(t0 + 5) // active; lot 1

	// The buyer places an order -> a debit command is queued.
	events = append(events, orderEventXML("op-2", 2, 1, 500))
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0 + 10)
	assertEqual(t, intVal(h.result("op-2")["order_id"]), 1)

	// The next heartbeat delivers the command to the mod (inbox.xml).
	loop.Tick(t0 + 15)
	inbox := parseInboxFile(t, h.inboxPath)
	command, ok := inbox.commands["1"]
	assertTrue(t, ok, "command 1 delivered")
	assertEqual(t, command["type"], "debit")
	assertEqual(t, command["farmId"], "2")
	assertEqual(t, command["amountC"], "21000")
	assertEqual(t, command["orderId"], "1")
	assertEqual(t, command["memo"], "order 1")

	// The mod confirms the command; the ack is forwarded to the VPS.
	h.writeOutbox(outboxText(farms, events, []string{ackXMLText(1, true, "")}))
	loop.Tick(t0 + 20)
	inbox = parseInboxFile(t, h.inboxPath)
	assertEqual(t, len(inbox.commands), 0)
	assertEqual(t, inbox.confirmed, []string{"1"})
	state := h.readState()
	assertEqual(t, len(stateMap(t, state, "commands")), 0)
	assertEqual(t, state["confirmed"], []any{"1"})

	// The mod removes the ack after confirmation -> the VPS no longer
	// sees it (ackConfirmed cleared).
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0 + 25)
	inbox = parseInboxFile(t, h.inboxPath)
	assertEqual(t, len(inbox.confirmed), 0)
}

// --------------------------------------------------------------------------
// 9. market.xml: escaping and no-rewrite-when-unchanged.
// --------------------------------------------------------------------------

func TestMarketFile(t *testing.T) {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-TEST-9")
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	t0 := nowSeconds()
	weirdName := `A & B <coop> "x"`
	farms := []string{farmXMLText(1, weirdName, "wheat,barley")}
	events := []string{exportEventXML("op-1", 1, "wheat", 5000, 42)}

	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0)
	h.fake.approve(h.readState()["server_id"].(string))
	loop.Tick(t0 + 5) // active -> market.xml written

	raw1, err := os.ReadFile(h.marketPath)
	assertTrue(t, err == nil, "market.xml exists")
	text1 := string(raw1)
	assertTrue(t, strings.Contains(text1, `farm="A &amp; B &lt;coop&gt; &quot;x&quot;"`), "XML escaping")
	writtenAtPattern := regexp.MustCompile(`writtenAt="\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}-\d+"`)
	assertTrue(t, writtenAtPattern.MatchString(text1), "writtenAt format")

	var doc struct {
		Tier            string `xml:"tier,attr"`
		FeeBps          string `xml:"feeBps,attr"`
		PlacementFeeBps string `xml:"placementFeeBps,attr"`
		Catalog         struct {
			Crops []struct {
				SKU         string `xml:"sku,attr"`
				MinPriceC   string `xml:"minPriceC,attr"`
				MaxPriceC   string `xml:"maxPriceC,attr"`
				IndexPriceC string `xml:"indexPriceC,attr"`
			} `xml:"crop"`
		} `xml:"catalog"`
		Lots struct {
			Lots []struct {
				Farm string `xml:"farm,attr"`
			} `xml:"lot"`
		} `xml:"lots"`
	}
	if err := xml.Unmarshal(raw1, &doc); err != nil {
		t.Fatal(err)
	}
	assertEqual(t, doc.Tier, "normal")
	assertEqual(t, doc.FeeBps, "500")
	assertEqual(t, doc.PlacementFeeBps, "0")
	crops := make(map[string]struct{ min, max, index string })
	for _, crop := range doc.Catalog.Crops {
		crops[crop.SKU] = struct{ min, max, index string }{crop.MinPriceC, crop.MaxPriceC, crop.IndexPriceC}
	}
	assertEqual(t, crops["wheat"].min, "28")
	assertEqual(t, crops["wheat"].max, "52")
	assertEqual(t, crops["wheat"].index, "")
	assertEqual(t, len(doc.Lots.Lots), 1)
	assertEqual(t, doc.Lots.Lots[0].Farm, `A & B <coop> "x"`)

	// Unchanged data must not rewrite the file (spec 9.5 / 10.5).
	stat1, err := os.Stat(h.marketPath)
	if err != nil {
		t.Fatal(err)
	}
	loop.Tick(t0 + 10) // the market timer fires again
	stat2, err := os.Stat(h.marketPath)
	if err != nil {
		t.Fatal(err)
	}
	assertEqual(t, stat1.ModTime(), stat2.ModTime())
	rawAfter, _ := os.ReadFile(h.marketPath)
	assertEqual(t, string(rawAfter), text1)
	assertTrue(t, h.fake.marketCalls >= 2, "market polled again")

	// New data -> the file is rewritten with a fresh writtenAt.
	events = append(events, exportEventXML("op-2", 1, "barley", 2000, 38))
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0 + 15)
	raw2, err := os.ReadFile(h.marketPath)
	if err != nil {
		t.Fatal(err)
	}
	text2 := string(raw2)
	assertTrue(t, text1 != text2, "market.xml rewritten")
	assertTrue(t, writtenAtPattern.MatchString(text2), "writtenAt format after rewrite")
	var doc2 struct {
		Lots struct {
			Lots []struct{} `xml:"lot"`
		} `xml:"lots"`
	}
	if err := xml.Unmarshal(raw2, &doc2); err != nil {
		t.Fatal(err)
	}
	assertEqual(t, len(doc2.Lots.Lots), 2)
}

// --------------------------------------------------------------------------
// 10. Restart with persisted state.
// --------------------------------------------------------------------------

func TestRestartPersistedState(t *testing.T) {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-TEST-10")
	h.fake.allowSameServer = true
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	t0 := nowSeconds()
	farms := []string{farmXMLText(1, "Seller Farm", "wheat"), farmXMLText(2, "Buyer Farm", "")}
	events := []string{exportEventXML("op-1", 1, "wheat", 5000, 42)}

	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0)
	serverID := h.readState()["server_id"].(string)
	h.fake.approve(serverID)
	loop.Tick(t0 + 5) // active; op-1 -> lot 1

	events = append(events, orderEventXML("op-2", 2, 1, 500))
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0 + 10) // order -> command queued
	loop.Tick(t0 + 15) // command delivered to the mod

	beforeRegister := h.fake.registerAttempts
	beforeEvents := h.fake.eventsPosts
	beforeOrders := h.fake.ordersPosts
	stateBefore := h.readState()
	assertTrue(t, stateMap(t, stateBefore, "results")["op-1"] != nil, "op-1 persisted")
	assertTrue(t, stateMap(t, stateBefore, "commands")["1"] != nil, "command 1 persisted")

	// --- "restart": fresh agent instance, same state file and mod_dir.
	marketStat, err := os.Stat(h.marketPath)
	if err != nil {
		t.Fatal(err)
	}
	loop2 := NewAgentLoop(h.makeConfig(func(c *Config) { c.Invite = invite }),
		h.statePath, nil, nil, nil)
	loop2.Tick(t0 + 20)

	// Credentials were reused: no new registration, no duplicate sends.
	assertEqual(t, h.fake.registerAttempts, beforeRegister)
	assertEqual(t, h.fake.eventsPosts, beforeEvents)
	assertEqual(t, h.fake.ordersPosts, beforeOrders)
	stateAfter := h.readState()
	assertEqual(t, stateAfter["server_id"], serverID)
	assertTrue(t, stateMap(t, stateAfter, "results")["op-1"] != nil, "op-1 kept")
	assertTrue(t, stateMap(t, stateAfter, "commands")["1"] != nil, "command 1 kept")
	// The inbox still carries the command for the mod.
	inbox := parseInboxFile(t, h.inboxPath)
	_, hasCmd := inbox.commands["1"]
	assertTrue(t, hasCmd, "command 1 in inbox")
	assertEqual(t, inbox.status, "active")
	// Unchanged market data was not rewritten.
	marketStat2, err := os.Stat(h.marketPath)
	if err != nil {
		t.Fatal(err)
	}
	assertEqual(t, marketStat.ModTime(), marketStat2.ModTime())
}

// --------------------------------------------------------------------------
// Config loading: literal percent signs must survive and environment
// references in mod_dir must still be expanded.
// --------------------------------------------------------------------------

func TestModDirExpansionWithPercent(t *testing.T) {
	tmp := t.TempDir()
	modDir := filepath.Join(tmp, "100%mods")
	t.Setenv("CM_TEST_MOD_DIR", modDir)
	ref := "$CM_TEST_MOD_DIR"
	if runtime.GOOS == "windows" {
		ref = "%CM_TEST_MOD_DIR%"
	}
	path := filepath.Join(tmp, "config.ini")
	content := "[agent]\nvps_url = https://crossmarket.example.com\nmod_dir = " + ref +
		"\npoll_seconds = 2\n"
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	config, err := LoadConfig(path)
	if err != nil {
		t.Fatal(err)
	}
	assertEqual(t, config.ModDir, modDir)
	assertEqual(t, config.PollSeconds, 2)
}

func TestStrayPercentInValuesIsLiteral(t *testing.T) {
	tmp := t.TempDir()
	path := filepath.Join(tmp, "config.ini")
	content := "[agent]\nvps_url = https://crossmarket.example.com\nmod_dir = C:\\games\\100%mods\nserver_name = My 100% farm\npoll_seconds = 2\n"
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	config, err := LoadConfig(path)
	if err != nil {
		t.Fatal(err)
	}
	assertEqual(t, config.ModDir, "C:\\games\\100%mods")
	assertEqual(t, config.ServerName, "My 100% farm")
}

// --------------------------------------------------------------------------
// 11. Unreachable VPS.
// --------------------------------------------------------------------------

type countingVPS struct {
	client   *VpsClient
	attempts int
}

func (c *countingVPS) SetCredentials(creds *Credentials) { c.client.SetCredentials(creds) }
func (c *countingVPS) Register(payload any) (int, map[string]any, error) {
	c.attempts++
	return c.client.Register(payload)
}
func (c *countingVPS) Heartbeat(payload any) (int, map[string]any, error) {
	c.attempts++
	return c.client.Heartbeat(payload)
}
func (c *countingVPS) PostEvents(payload any) (int, map[string]any, error) {
	c.attempts++
	return c.client.PostEvents(payload)
}
func (c *countingVPS) PostOrders(payload any) (int, map[string]any, error) {
	c.attempts++
	return c.client.PostOrders(payload)
}
func (c *countingVPS) PostAcks(payload any) (int, map[string]any, error) {
	c.attempts++
	return c.client.PostAcks(payload)
}
func (c *countingVPS) GetMarket() (int, map[string]any, error) {
	c.attempts++
	return c.client.GetMarket()
}

func TestUnreachableVPS(t *testing.T) {
	h := newAgentHarness(t)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	deadPort := listener.Addr().(*net.TCPAddr).Port
	_ = listener.Close()

	invite := h.fake.addInvite("INV-TEST-11")
	vpsURL := fmt.Sprintf("http://127.0.0.1:%d", deadPort)
	config := h.makeConfig(func(c *Config) {
		c.VPSURL = vpsURL
		c.Invite = invite
	})
	client := &countingVPS{client: NewVpsClient(vpsURL, "", false)}
	loop := NewAgentLoop(config, h.statePath, nil, nil, client)
	t0 := nowSeconds()
	h.writeOutbox(outboxText([]string{farmXMLText(1, "Alpha Farm", "")}, nil, nil))

	// Registration fails at the network level: one attempt, then a
	// 60 s pause; no results are created; the inbox shows "unregistered".
	loop.Tick(t0)
	loop.Tick(t0 + 30)
	assertEqual(t, client.attempts, 1)
	_, statErr := os.Stat(h.statePath)
	assertTrue(t, os.IsNotExist(statErr), "state file not written")
	inbox := parseInboxFile(t, h.inboxPath)
	assertEqual(t, inbox.status, "unregistered")
	assertEqual(t, len(inbox.results), 0)

	// After the pause the agent tries again (still unreachable).
	loop.Tick(t0 + 61)
	assertEqual(t, client.attempts, 2)
	assertEqual(t, parseInboxFile(t, h.inboxPath).status, "unregistered")
}

// --------------------------------------------------------------------------
// 12. Revoked key -> unauthorized + pause.
// --------------------------------------------------------------------------

func TestRevokedKeyAndPause(t *testing.T) {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-TEST-12")
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	t0 := nowSeconds()
	h.writeOutbox(outboxText([]string{farmXMLText(1, "Alpha Farm", "wheat")}, nil, nil))

	loop.Tick(t0)
	serverID := h.readState()["server_id"].(string)
	h.fake.approve(serverID)
	loop.Tick(t0 + 5) // active
	assertEqual(t, parseInboxFile(t, h.inboxPath).status, "active")

	// The admin revokes the key: the next heartbeat gets 401.
	h.fake.revoke(serverID)
	loop.Tick(t0 + 10)
	state := h.readState()
	assertEqual(t, state["status"], "unauthorized")
	assertEqual(t, state["reason"], "invalid_key")
	inbox := parseInboxFile(t, h.inboxPath)
	assertEqual(t, inbox.status, "unauthorized")
	assertEqual(t, inbox.reason, "invalid_key")
	callsAfterRevoke := h.fake.heartbeatCalls

	// Inside the 60 s pause nothing happens.
	loop.Tick(t0 + 40)
	assertEqual(t, h.fake.heartbeatCalls, callsAfterRevoke)

	// After the pause the agent retries (and is still rejected).
	loop.Tick(t0 + 71)
	assertEqual(t, h.fake.heartbeatCalls, callsAfterRevoke+1)
	assertEqual(t, h.readState()["status"], "unauthorized")
}

// ==========================================================================
// Hardening tests (review findings M1-M3, m1, m3 and the two optional
// additions).
// ==========================================================================

type ackErrorSetup struct {
	h      *agentHarness
	loop   *AgentLoop
	farms  []string
	events []string
	t0     float64
}

func setupAckErrorHarness(t *testing.T) *ackErrorSetup {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-M1")
	h.fake.allowSameServer = true
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	t0 := nowSeconds()
	farms := []string{farmXMLText(1, "Seller Farm", "wheat"), farmXMLText(2, "Buyer Farm", "")}
	events := []string{exportEventXML("op-1", 1, "wheat", 5000, 42)}
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0) // register
	h.fake.approve(h.readState()["server_id"].(string))
	loop.Tick(t0 + 5) // export -> lot 1
	events = append(events, orderEventXML("op-2", 2, 1, 500))
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0 + 10) // order -> debit command 1 queued
	loop.Tick(t0 + 15) // command 1 delivered
	return &ackErrorSetup{h: h, loop: loop, farms: farms, events: events, t0: t0}
}

func TestFiveConsecutiveErrorsDropAndConfirm(t *testing.T) {
	s := setupAckErrorHarness(t)
	h := s.h
	// The VPS keeps erroring on command 1's ack (bounded run of 5).
	h.fake.forceAckError[1] = 5
	h.writeOutbox(outboxText(s.farms, s.events, []string{ackXMLText(1, true, "")}))
	for step := 0; step < 5; step++ {
		s.loop.Tick(s.t0 + 20 + 5*float64(step))
	}

	// The 5th consecutive error drops the ack: the command leaves
	// state.commands and moves into confirmed -- and it is persisted.
	state := h.readState()
	assertEqual(t, len(stateMap(t, state, "commands")), 0)
	assertTrue(t, containsAnyString(state["confirmed"], "1"), "confirmed includes 1")
	assertEqual(t, h.fake.acksPosts, 5)
	assertEqual(t, h.fake.forceAckError[1], 0)
	inbox := parseInboxFile(t, h.inboxPath)
	assertEqual(t, inbox.confirmed, []string{"1"})
	// The fake server itself never saw a successful ack: nothing was
	// committed and the command is still 'sent' on its side.
	assertEqual(t, h.fake.commands[1].Status, "sent")
	assertTrue(t, h.fake.commands[1].OK == nil, "command ok is nil")
}

func containsAnyString(raw any, want string) bool {
	list, _ := raw.([]any)
	for _, item := range list {
		if s, ok := item.(string); ok && s == want {
			return true
		}
	}
	return false
}

func TestInterleavedOkResetsErrorCounter(t *testing.T) {
	s := setupAckErrorHarness(t)
	h := s.h
	// Three consecutive errors: below the limit, the ack stays queued.
	h.fake.forceAckError[1] = 3
	h.writeOutbox(outboxText(s.farms, s.events, []string{ackXMLText(1, true, "")}))
	for step := 0; step < 3; step++ {
		s.loop.Tick(s.t0 + 20 + 5*float64(step))
	}
	state := h.readState()
	assertTrue(t, stateMap(t, state, "commands")["1"] != nil, "command 1 still queued")
	assertTrue(t, !containsAnyString(state["confirmed"], "1"), "not confirmed yet")
	assertEqual(t, s.loop.ackErrorCounts["1"], 3)

	// An ok result resets the counter and settles the command.
	h.fake.forceAckError = make(map[int]int)
	s.loop.Tick(s.t0 + 35)
	state = h.readState()
	assertTrue(t, stateMap(t, state, "commands")["1"] == nil, "command 1 removed")
	assertTrue(t, containsAnyString(state["confirmed"], "1"), "confirmed after ok")
	assertEqual(t, len(s.loop.ackErrorCounts), 0)
	assertEqual(t, h.fake.commands[1].Status, "acked")

	// The mod stops carrying the ack -> the confirmation is cleaned up,
	// so the command could be acked again with a fresh error budget.
	h.writeOutbox(outboxText(s.farms, s.events, nil))
	s.loop.Tick(s.t0 + 40)
	state = h.readState()
	assertTrue(t, !containsAnyString(state["confirmed"], "1"), "confirmation cleaned up")

	// Four more errors must NOT add up to the previous three.
	h.fake.forceAckError[1] = 4
	h.writeOutbox(outboxText(s.farms, s.events, []string{ackXMLText(1, true, "")}))
	for step := 0; step < 4; step++ {
		s.loop.Tick(s.t0 + 45 + 5*float64(step))
	}
	state = h.readState()
	assertTrue(t, !containsAnyString(state["confirmed"], "1"), "4 < 5 still queued")
	assertEqual(t, s.loop.ackErrorCounts["1"], 4)
	assertEqual(t, h.fake.acksPosts, 3+1+4)
}

type creditSetup struct {
	h      *agentHarness
	loop   *AgentLoop
	farms  []string
	events []string
	d      float64
}

func deliverCreditCommand(t *testing.T, t0 float64) *creditSetup {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-M2")
	h.fake.allowSameServer = true
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	farms := []string{farmXMLText(1, "Seller Farm", "wheat"), farmXMLText(2, "Buyer Farm", "")}
	events := []string{exportEventXML("op-1", 1, "wheat", 5000, 42)}
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0) // register
	h.fake.approve(h.readState()["server_id"].(string))
	loop.Tick(t0 + 5) // export -> lot 1
	events = append(events, orderEventXML("op-2", 2, 1, 500))
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0 + 10) // order -> command 1 queued
	loop.Tick(t0 + 15) // command 1 delivered
	// The debit ack completes the order and creates the seller credit.
	h.writeOutbox(outboxText(farms, events, []string{ackXMLText(1, true, "")}))
	loop.Tick(t0 + 20)
	// The mod stops carrying ack 1; the next heartbeat delivers credit
	// command 2 (attempts=1).
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0 + 25)
	return &creditSetup{h: h, loop: loop, farms: farms, events: events, d: t0 + 25}
}

func TestRefusedCreditIsRedeliveredWithSameID(t *testing.T) {
	t0 := nowSeconds()
	s := deliverCreditCommand(t, t0)
	h := s.h
	cmd := h.fake.commands[2]
	assertEqual(t, cmd.Kind, "credit")
	assertEqual(t, cmd.Attempts, 1)
	assertEqual(t, cmd.Status, "sent")
	assertTrue(t, cmd.OK == nil, "command ok nil initially")

	// The game refuses the payout.
	h.writeOutbox(outboxText(s.farms, s.events, []string{ackXMLText(2, false, "refused")}))
	s.loop.Tick(s.d + 5)
	// Real-server semantics: the command stays 'sent' with ok=FALSE and
	// the refusal reason -- it is NOT failed immediately.
	assertEqual(t, cmd.Status, "sent")
	assertTrue(t, cmd.OK != nil && !*cmd.OK, "command ok false")
	assertEqual(t, cmd.Reason, "refused")
	assertEqual(t, cmd.Attempts, 1)
	// The agent still received result "ok" and confirmed the ack.
	state := h.readState()
	assertTrue(t, containsAnyString(state["confirmed"], "2"), "ack 2 confirmed")

	// The mod stops carrying the ack; cleanup drops the confirmation.
	h.writeOutbox(outboxText(s.farms, s.events, nil))
	s.loop.Tick(s.d + 10)
	state = h.readState()
	assertTrue(t, !containsAnyString(state["confirmed"], "2"), "confirmation dropped")
	assertTrue(t, stateMap(t, state, "commands")["2"] == nil, "command 2 removed")
	assertEqual(t, cmd.Attempts, 1) // not stale yet

	// Past cmd_retry_s the SAME command id is redelivered.
	h.fake.advance(h.fake.cmdRetryS + 1)
	s.loop.Tick(s.d + 46)
	assertEqual(t, cmd.Attempts, 2)
	assertEqual(t, cmd.Status, "sent")
	state = h.readState()
	cmdState, _ := stateMap(t, state, "commands")["2"].(map[string]any)
	assertEqual(t, intVal(cmdState["attempt"]), 2)
	inbox := parseInboxFile(t, h.inboxPath)
	assertEqual(t, len(inbox.commands), 1)
	_, has2 := inbox.commands["2"]
	assertTrue(t, has2, "command 2 redelivered in inbox")
	// No duplicated side effects: one order, one completed sale, one
	// buyer pickup, and the results are unchanged.
	assertEqual(t, len(h.fake.orders), 1)
	assertEqual(t, h.fake.orders[1].Status, "completed")
	assertEqual(t, h.fake.lots[1].QtySold, 500)
	assertEqual(t, h.fake.lots[1].QtyReserved, 0)
	wheatPickups := 0
	for key, qty := range h.fake.pickups {
		if key.SKU == "wheat" {
			wheatPickups += qty
		}
	}
	assertEqual(t, wheatPickups, 500)
	results := stateMap(t, state, "results")
	assertEqual(t, len(results), 2)
	assertTrue(t, results["op-1"] != nil && results["op-2"] != nil, "op-1/op-2 results only")

	// The mod re-queues the ack (redelivery means "not done yet"):
	// acking again takes the same refusal path, still 'sent'.
	h.writeOutbox(outboxText(s.farms, s.events, []string{ackXMLText(2, false, "refused")}))
	acksBefore := h.fake.acksPosts
	s.loop.Tick(s.d + 51)
	assertEqual(t, h.fake.acksPosts, acksBefore+1)
	assertEqual(t, cmd.Status, "sent")
	assertEqual(t, cmd.Attempts, 2)
	inbox = parseInboxFile(t, h.inboxPath)
	assertTrue(t, containsString(inbox.confirmed, "2"), "ack 2 confirmed again")
}

func TestRefusedCreditFailsAfterAttemptBudget(t *testing.T) {
	t0 := nowSeconds()
	s := deliverCreditCommand(t, t0)
	h := s.h
	cmd := h.fake.commands[2]
	ack := ackXMLText(2, false, "refused")
	currentTime := s.d
	// Nine refusal cycles: each one stays 'sent' while attempts < 10.
	for i := 0; i < 9; i++ {
		h.writeOutbox(outboxText(s.farms, s.events, []string{ack}))
		s.loop.Tick(currentTime + 5) // refused -> stays 'sent'
		assertEqual(t, cmd.Status, "sent")
		h.writeOutbox(outboxText(s.farms, s.events, nil))
		s.loop.Tick(currentTime + 10) // cleanup drops local confirmation
		h.fake.advance(h.fake.cmdRetryS + 1)
		s.loop.Tick(currentTime + 46) // redelivery: attempts + 1
		currentTime += 46
	}
	assertEqual(t, cmd.Attempts, 10)

	// The 10th refusal exhausts the budget -> the command is failed.
	h.writeOutbox(outboxText(s.farms, s.events, []string{ack}))
	s.loop.Tick(currentTime + 5)
	assertEqual(t, cmd.Status, "failed")
	assertTrue(t, cmd.OK != nil && !*cmd.OK, "failed command ok false")

	// Exhausted credits are never re-delivered, even past the retry
	// window; the agent's local state settles too.
	h.writeOutbox(outboxText(s.farms, s.events, nil))
	s.loop.Tick(currentTime + 10)
	h.fake.advance(h.fake.cmdRetryS + 40)
	s.loop.Tick(currentTime + 90)
	assertEqual(t, cmd.Attempts, 10)
	state := h.readState()
	assertEqual(t, len(stateMap(t, state, "commands")), 0)
	inbox := parseInboxFile(t, h.inboxPath)
	_, has2 := inbox.commands["2"]
	assertTrue(t, !has2, "command 2 not in inbox")
}

// --------------------------------------------------------------------------
// M3: request-size caps.
// --------------------------------------------------------------------------

type registerHarness struct {
	h        *agentHarness
	loop     *AgentLoop
	farms    []string
	serverID string
	t0       float64
}

func registerForCaps(t *testing.T, inviteNote string) *registerHarness {
	h := newAgentHarness(t)
	invite := h.fake.addInvite(inviteNote)
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	farms := []string{farmXMLText(1, "Farm One", "wheat")}
	h.writeOutbox(outboxText(farms, nil, nil))
	t0 := nowSeconds()
	loop.Tick(t0)
	serverID := h.readState()["server_id"].(string)
	h.fake.approve(serverID)
	loop.Tick(t0 + 5) // active; no events yet
	return &registerHarness{h: h, loop: loop, farms: farms, serverID: serverID, t0: t0}
}

func Test150EventsSplitInto100And50(t *testing.T) {
	r := registerForCaps(t, "INV-M3A")
	h := r.h
	events := make([]string, 0, 150)
	for i := 0; i < 150; i++ {
		events = append(events, exportEventXML(fmt.Sprintf("op-%03d", i), 1, "wheat", 5000, 42))
	}
	h.writeOutbox(outboxText(r.farms, events, nil))
	r.loop.Tick(r.t0 + 10) // active -> both chunks go out in one tick
	assertEqual(t, h.fake.eventsPosts, 2)
	assertEqual(t, h.fake.eventsBatchSizes, []int{100, 50})
	results := h.results()
	assertEqual(t, len(results), 150)
	for _, raw := range results {
		result := raw.(map[string]any)
		assertEqual(t, result["ok"], true)
	}
}

func TestBatch422FallsBackToPerEvent(t *testing.T) {
	r := registerForCaps(t, "INV-M3B")
	h := r.h
	h.fake.maxEventsPerRequest = 10
	events := make([]string, 0, 30)
	for i := 0; i < 30; i++ {
		events = append(events, exportEventXML(fmt.Sprintf("op-%02d", i), 1, "wheat", 5000, 42))
	}
	h.writeOutbox(outboxText(r.farms, events, nil))
	r.loop.Tick(r.t0 + 10)
	// First post: batch of 30 -> 422.  Then 30 single-event posts, all
	// accepted (one per chunk of 1 <= 10).
	assertEqual(t, h.fake.eventsPosts, 31)
	assertEqual(t, h.fake.eventsBatchSizes[0], 30)
	assertEqual(t, len(h.fake.eventsBatchSizes), 31)
	for _, size := range h.fake.eventsBatchSizes[1:] {
		assertEqual(t, size, 1)
	}
	results := h.results()
	assertEqual(t, len(results), 30)
	for _, raw := range results {
		assertEqual(t, raw.(map[string]any)["ok"], true)
	}
}

func Test401MidFallbackBreaksIntoPause(t *testing.T) {
	r := registerForCaps(t, "INV-M3C")
	h := r.h
	h.fake.maxEventsPerRequest = 10
	eventsFailAfter := 3
	h.fake.eventsFailAfter = &eventsFailAfter
	events := make([]string, 0, 30)
	for i := 0; i < 30; i++ {
		events = append(events, exportEventXML(fmt.Sprintf("op-%02d", i), 1, "wheat", 5000, 42))
	}
	h.writeOutbox(outboxText(r.farms, events, nil))
	r.loop.Tick(r.t0 + 10)
	// post 1: batch 30 -> 422; posts 2-3: single events ok; post 4:
	// 401 -> the fallback loop breaks and the loop pauses.
	assertEqual(t, h.fake.eventsPosts, 4)
	results := h.results()
	keys := make([]string, 0, len(results))
	for key := range results {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	assertEqual(t, keys, []string{"op-00", "op-01"})
	state := h.readState()
	assertEqual(t, state["status"], "unauthorized")
	// Inside the pause nothing further is posted.
	callsBefore := h.fake.heartbeatCalls
	r.loop.Tick(r.t0 + 20)
	assertEqual(t, h.fake.eventsPosts, 4)
	assertEqual(t, h.fake.heartbeatCalls, callsBefore)
}

func TestAllInvalidPricesEventNeverPosted(t *testing.T) {
	r := registerForCaps(t, "INV-M3D")
	h := r.h
	// Every price is invalid (zero / unparseable): the agent refuses the
	// event locally and never posts it.
	bad := `    <event opId="op-bad" type="prices" farmId="0" sku="" qty="0" priceC="0" lotId="0">
      <price sku="wheat" priceC="0"/>
      <price sku="barley" priceC="abc"/>
    </event>`
	h.writeOutbox(outboxText(r.farms, []string{bad}, nil))
	r.loop.Tick(r.t0 + 10)
	assertEqual(t, h.fake.eventsPosts, 0)
	assertEqual(t, h.result("op-bad")["error"], "invalid_event")
	for key := range h.fake.processedOps {
		assertTrue(t, key.OpID != "op-bad", "op-bad must not reach VPS")
	}
	inbox := parseInboxFile(t, h.inboxPath)
	assertEqual(t, inbox.results["op-bad"]["error"], "invalid_event")
}

func TestOversizedHeartbeatFieldsAreTrimmedAndCapsReject(t *testing.T) {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-M3E")
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	t0 := nowSeconds()
	skuParts := make([]string, 0, 25)
	for i := 1; i <= 25; i++ {
		skuParts = append(skuParts, fmt.Sprintf("sku%02d", i))
	}
	exports25 := strings.Join(skuParts, ",")
	farms := []string{farmXMLText(1, strings.Repeat("x", 120), exports25)}
	for i := 2; i <= 501; i++ {
		farms = append(farms, farmXMLText(i, fmt.Sprintf("Farm %d", i), ""))
	}
	h.writeOutbox(outboxText(farms, nil, nil))
	loop.Tick(t0)
	serverID := h.readState()["server_id"].(string)
	h.fake.approve(serverID)
	loop.Tick(t0 + 5)
	// The agent trims (not rejects): 500 farms, 60-char name, 20 exports.
	state := h.readState()
	assertEqual(t, state["status"], "active")
	assertEqual(t, h.fake.heartbeatCalls, 1)
	assertEqual(t, len(h.fake.farms), 500)
	var stored *fakeFarm
	for _, farm := range h.fake.farms {
		if farm.GameFarmID == 1 {
			stored = farm
		}
	}
	assertTrue(t, stored != nil, "farm 1 stored")
	assertEqual(t, len([]rune(stored.Name)), 60)
	assertEqual(t, len(stored.Exports), 20)
	for _, sku := range stored.Exports {
		assertTrue(t, len([]rune(sku)) <= 100, "sku length")
	}

	// The fake rejects (never truncates) an oversized payload that the
	// agent's own trimming keeps away from it.
	server := h.fake.servers[serverID]
	status, data := h.fake.handleHeartbeat(server, map[string]any{
		"tier": "normal", "save_uid": "save-1", "op_counter": 2,
		"farms": []any{map[string]any{
			"game_farm_id": 9999, "name": strings.Repeat("x", 61), "exports": []any{},
		}},
	})
	assertEqual(t, status, 422)
	assertEqual(t, data["error"], "validation_error")
	events := make([]any, 0, 101)
	for i := 0; i < 101; i++ {
		events = append(events, map[string]any{"op_id": fmt.Sprintf("x%d", i), "type": "unknown"})
	}
	status, data = h.fake.handleEvents(server, map[string]any{"events": events})
	assertEqual(t, status, 422)
	assertEqual(t, data["error"], "validation_error")
	acks := make([]any, 0, 201)
	for i := 0; i < 201; i++ {
		acks = append(acks, map[string]any{"command_id": i, "ok": true})
	}
	status, data = h.fake.handleAcks(server, map[string]any{"acks": acks})
	assertEqual(t, status, 422)
	assertEqual(t, data["error"], "validation_error")
}

// --------------------------------------------------------------------------
// m1: only the server a command was delivered to may ack it.
// --------------------------------------------------------------------------

func TestForeignServerAcksGetUnknownCommand(t *testing.T) {
	h := newAgentHarness(t)
	t0 := nowSeconds()
	inviteA := h.fake.addInvite("INV-M1A")
	inviteB := h.fake.addInvite("INV-M1B")
	h.fake.allowSameServer = true
	loopA := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = inviteA }))
	// Server B: its own mod dir and state file, everything else shared.
	modB := filepath.Join(h.tmpdir, "mod_b")
	if err := os.MkdirAll(modB, 0o755); err != nil {
		t.Fatal(err)
	}
	stateB := filepath.Join(h.tmpdir, "state_b.json")
	loopB := NewAgentLoop(h.makeConfig(func(c *Config) {
		c.Invite = inviteB
		c.ModDir = modB
	}), stateB, nil, nil, nil)

	// Server A: export -> order -> command 1 delivered to A.
	farms := []string{farmXMLText(1, "Seller Farm", "wheat"), farmXMLText(2, "Buyer Farm", "")}
	events := []string{exportEventXML("op-1", 1, "wheat", 5000, 42)}
	h.writeOutbox(outboxText(farms, events, nil))
	loopA.Tick(t0)
	h.fake.approve(h.readState()["server_id"].(string))
	loopA.Tick(t0 + 5)
	events = append(events, orderEventXML("op-2", 2, 1, 500))
	h.writeOutbox(outboxText(farms, events, nil))
	loopA.Tick(t0 + 10)
	loopA.Tick(t0 + 15) // command 1 delivered to A ('sent')

	// Server B registers (it needs a healthy outbox of its own) and
	// tries to ack A's command 1.
	h.writeOutboxAt(modB, outboxText([]string{farmXMLText(1, "B Farm", "")}, nil, nil))
	loopB.Tick(t0)
	stateBData := readStateFileRaw(t, stateB)
	h.fake.approve(stateBData["server_id"].(string))

	h.writeOutboxAt(modB, outboxText(nil, nil, []string{ackXMLText(1, true, "")}))
	loopB.Tick(t0 + 10)
	// B's ack is rejected as unknown_command; the real command stays
	// untouched for A.
	assertEqual(t, h.fake.commands[1].Status, "sent")
	assertTrue(t, h.fake.commands[1].OK == nil, "command ok still nil")
	stateBData = readStateFileRaw(t, stateB)
	assertEqual(t, len(stateMap(t, stateBData, "commands")), 0)
	assertTrue(t, containsAnyString(stateBData["confirmed"], "1"), "B confirmed 1")
	// The optional unknown_command counter keeps counting.
	assertEqual(t, loopB.unknownCommandAcks, 1)

	// The mod stops carrying the ack; re-queueing it counts again.
	h.writeOutboxAt(modB, outboxText(nil, nil, nil))
	loopB.Tick(t0 + 15) // cleanup drops the confirmation
	h.writeOutboxAt(modB, outboxText(nil, nil, []string{ackXMLText(1, true, "")}))
	loopB.Tick(t0 + 20)
	assertEqual(t, loopB.unknownCommandAcks, 2)
}

// --------------------------------------------------------------------------
// m3: deal price index in market.xml.
// --------------------------------------------------------------------------

func TestIndexFromCompletedOrders(t *testing.T) {
	h := newAgentHarness(t)
	t0 := nowSeconds()
	invite := h.fake.addInvite("INV-MIDX")
	h.fake.allowSameServer = true
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	farms := []string{farmXMLText(1, "Seller Farm", "wheat"), farmXMLText(2, "Buyer Farm", "")}
	events := []string{exportEventXML("op-1", 1, "wheat", 5000, 42)}
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0)
	serverID := h.readState()["server_id"].(string)
	h.fake.approve(serverID)
	loop.Tick(t0 + 5) // export -> lot 1; market.xml written
	// No completed order yet: the index is empty.
	indexFor := func() string {
		raw, err := os.ReadFile(h.marketPath)
		if err != nil {
			t.Fatal(err)
		}
		var doc struct {
			Catalog struct {
				Crops []struct {
					SKU         string `xml:"sku,attr"`
					IndexPriceC string `xml:"indexPriceC,attr"`
				} `xml:"crop"`
			} `xml:"catalog"`
		}
		if err := xml.Unmarshal(raw, &doc); err != nil {
			t.Fatal(err)
		}
		for _, crop := range doc.Catalog.Crops {
			if crop.SKU == "wheat" {
				return crop.IndexPriceC
			}
		}
		t.Fatal("wheat crop missing")
		return ""
	}
	assertEqual(t, indexFor(), "")

	events = append(events, orderEventXML("op-2", 2, 1, 500))
	h.writeOutbox(outboxText(farms, events, nil))
	loop.Tick(t0 + 10)
	loop.Tick(t0 + 15) // command 1 delivered
	h.writeOutbox(outboxText(farms, events, []string{ackXMLText(1, true, "")}))
	loop.Tick(t0 + 20) // debit acked -> order completed at 42

	// The market refresh on the same tick sees the completed order.
	assertEqual(t, indexFor(), "42")
	snapshot := h.fake.marketSnapshot(h.fake.servers[serverID])
	catalog := make(map[string]map[string]any)
	for _, rawCrop := range asList(snapshot["catalog"]) {
		crop := asMap(rawCrop)
		catalog[pyStr(crop["sku"])] = crop
	}
	assertEqual(t, intVal(catalog["wheat"]["index_price_c"]), 42)
	assertEqual(t, intVal(catalog["wheat"]["index_deals"]), 1)
	assertTrue(t, catalog["barley"]["index_price_c"] == nil, "barley index null")
	assertEqual(t, intVal(catalog["barley"]["index_deals"]), 0)
	// One deal is below index_min_deals: the hard corridor stays wide.
	assertEqual(t, intVal(catalog["wheat"]["min_price_c"]), 28)
	assertEqual(t, intVal(catalog["wheat"]["max_price_c"]), 52)
}

// --------------------------------------------------------------------------
// Optional: a 429 on the heartbeat pauses the loop for 30 s.
// --------------------------------------------------------------------------

func Test429HeartbeatPausesLoop(t *testing.T) {
	h := newAgentHarness(t)
	invite := h.fake.addInvite("INV-429")
	loop := h.makeLoop(h.makeConfig(func(c *Config) { c.Invite = invite }))
	t0 := nowSeconds()
	h.writeOutbox(outboxText([]string{farmXMLText(1, "Alpha Farm", "")}, nil, nil))
	loop.Tick(t0)
	h.fake.approve(h.readState()["server_id"].(string))
	loop.Tick(t0 + 5) // active
	callsAfterActive := h.fake.heartbeatCalls

	h.fake.force("/v1/heartbeat", 429, "too_many_requests", "")
	loop.Tick(t0 + 10)
	// The 429 pauses the loop but does not change the stored status.
	assertEqual(t, h.readState()["status"], "active")
	callsAfter429 := h.fake.heartbeatCalls
	assertEqual(t, callsAfter429, callsAfterActive+1)

	// Inside the 30 s pause no further heartbeat is sent.
	loop.Tick(t0 + 20)
	assertEqual(t, h.fake.heartbeatCalls, callsAfter429)

	// After the pause the agent sends another heartbeat.
	h.fake.clearForce("/v1/heartbeat")
	loop.Tick(t0 + 41)
	assertEqual(t, h.fake.heartbeatCalls, callsAfter429+1)
}

// --------------------------------------------------------------------------
// Extra unit tests for canonical JSON parity and state quarantine.
// --------------------------------------------------------------------------

func TestCanonicalJSONMatchesPythonStyle(t *testing.T) {
	value, err := decodeJSONValue([]byte(`{"b": [1, 2.5, true, null, "x&<"], "a": {"z": 1, "y": "é"}}`))
	if err != nil {
		t.Fatal(err)
	}
	got := pythonJSONCanonical(value)
	want := `{"a": {"y": "é", "z": 1}, "b": [1, 2.5, true, null, "x&<"]}`
	assertEqual(t, got, want)
	sum := sha256.Sum256([]byte(want))
	assertEqual(t, hex.EncodeToString(sum[:]) != "", true)
}

func TestCorruptStateIsQuarantined(t *testing.T) {
	tmp := t.TempDir()
	statePath := filepath.Join(tmp, "agent_state.json")
	if err := os.WriteFile(statePath, []byte("{not json"), 0o644); err != nil {
		t.Fatal(err)
	}
	logPath := filepath.Join(tmp, "agent.log")
	logger, err := NewLogger(logPath, nil, false)
	if err != nil {
		t.Fatal(err)
	}
	defer logger.close()
	state := NewState(statePath, logger)
	state.Load()
	_, err = os.Stat(statePath)
	assertTrue(t, os.IsNotExist(err), "state moved aside")
	_, err = os.Stat(statePath + ".corrupt")
	assertTrue(t, err == nil, "corrupt copy exists")
	assertEqual(t, state.Status, localStatusUnregistered)
	rawLog, _ := os.ReadFile(logPath)
	assertTrue(t, strings.Contains(string(rawLog), "state file is unreadable"), "logged")
}

func TestParseJSONBodyRejectsTrailingData(t *testing.T) {
	valid := parseJSONBody([]byte(`{"ok": true, "n": 1}`))
	assertEqual(t, valid["ok"], true)
	invalid := parseJSONBody([]byte(`{"ok": true} trailing`))
	assertEqual(t, invalid["error"], "invalid_response")
	empty := parseJSONBody(nil)
	assertEqual(t, len(empty), 0)
}

func TestParseArgs(t *testing.T) {
	args, code, _ := parseArgs([]string{"--config", "a.ini", "--launch=run game", "-v"})
	assertEqual(t, code, -1)
	assertEqual(t, args.configPath, "a.ini")
	assertEqual(t, args.launch, "run game")
	assertEqual(t, args.verbose, true)

	helpArgs, helpCode, _ := parseArgs([]string{"--help"})
	assertEqual(t, helpCode, -1)
	assertTrue(t, helpArgs.showHelp, "help requested")

	_, badCode, msg := parseArgs([]string{"--bogus"})
	assertEqual(t, badCode, 2)
	assertTrue(t, strings.Contains(msg, "--bogus"), "error names argument")

	_, missingCode, _ := parseArgs([]string{"--config"})
	assertEqual(t, missingCode, 2)
}

func TestConfigDiagnostics(t *testing.T) {
	tmp := t.TempDir()
	write := func(name, content string) string {
		path := filepath.Join(tmp, name)
		if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
		return path
	}
	missing := filepath.Join(tmp, "missing.ini")
	if _, err := LoadConfig(missing); err == nil || !strings.Contains(err.Error(), "not found") {
		t.Fatalf("expected not found error, got %v", err)
	}
	noSection := write("no-section.ini", "[other]\nx = 1\n")
	if _, err := LoadConfig(noSection); err == nil || !strings.Contains(err.Error(), "no [agent]") {
		t.Fatalf("expected section error, got %v", err)
	}
	badInt := write("bad-int.ini", "[agent]\nvps_url = http://x\nmod_dir = /tmp\npoll_seconds = abc\n")
	if _, err := LoadConfig(badInt); err == nil || !strings.Contains(err.Error(), "invalid integer") {
		t.Fatalf("expected integer error, got %v", err)
	}
	lowInt := write("low-int.ini", "[agent]\nvps_url = http://x\nmod_dir = /tmp\npoll_seconds = 0\n")
	if _, err := LoadConfig(lowInt); err == nil || !strings.Contains(err.Error(), ">= 1") {
		t.Fatalf("expected minimum error, got %v", err)
	}
	badBool := write("bad-bool.ini", "[agent]\nvps_url = http://x\nmod_dir = /tmp\ninsecure = maybe\n")
	if _, err := LoadConfig(badBool); err == nil || !strings.Contains(err.Error(), "boolean") {
		t.Fatalf("expected boolean error, got %v", err)
	}
	badURL := write("bad-url.ini", "[agent]\nvps_url = ftp://x\nmod_dir = /tmp\n")
	if _, err := LoadConfig(badURL); err == nil || !strings.Contains(err.Error(), "http://") {
		t.Fatalf("expected url error, got %v", err)
	}
}
