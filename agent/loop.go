package main

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"runtime"
	"time"
)

const (
	eventBatchLimit    = 100 // POST /v1/events carries at most 100 events
	ackBatchLimit      = 200 // POST /v1/acks carries at most 200 acks
	heartbeatFarmsMax  = 500 // farms per heartbeat
	heartbeatNameMax   = 60  // farm name length (1..60 chars)
	heartbeatExportMax = 20  // export entries per farm
	heartbeatSKUMax    = 100 // sku string length
	ackErrorLimit      = 5   // consecutive ack result="error" before giving up

	pauseNoInvite     = 30
	pauseRegisterFail = 60
	pauseUnauthorized = 60
	pauseRateLimit    = 30
)

var transientErrorCodes = map[string]bool{
	"server_not_active": true,
	"too_many_requests": true,
	"invalid_key":       true,
	"missing_key":       true,
	"farm_unknown":      true,
}

// AgentLoop drives one agent tick.
type AgentLoop struct {
	Config *Config
	State  *State
	Logger *Logger
	Bridge *FileBridge
	VPS    VPSAPI

	LastHeartbeat  float64
	LastMarket     float64
	NextRegisterAt float64
	PauseUntil     float64

	skipReason          *string
	lastNetworkError    string
	hasLastNetworkError bool
	lastOutbox          *Outbox
	trimWarned          map[string]bool
	opCounterZeroWarned bool
	ackErrorCounts      map[string]int
	unknownCommandAcks  int
}

// NewAgentLoop builds a loop, loading the persisted state.
func NewAgentLoop(config *Config, statePath string, logger *Logger,
	bridge *FileBridge, vps VPSAPI) *AgentLoop {
	if logger == nil {
		logger = NewQuietLogger()
	}
	if bridge == nil {
		bridge = NewFileBridge(config.ModDir, config.GameTimeoutSeconds)
	}
	if vps == nil {
		vps = NewVpsClient(config.VPSURL, config.CAFile, config.Insecure)
	}
	state := NewState(statePath, logger)
	state.Load()
	loop := &AgentLoop{
		Config:         config,
		State:          state,
		Logger:         logger,
		Bridge:         bridge,
		VPS:            vps,
		trimWarned:     make(map[string]bool),
		ackErrorCounts: make(map[string]int),
	}
	loop.syncCredentials()
	return loop
}

func (a *AgentLoop) syncCredentials() {
	if a.State.HasCredentials() {
		a.VPS.SetCredentials(&Credentials{
			ServerID: *a.State.ServerID,
			Key:      *a.State.Key,
		})
	} else {
		a.VPS.SetCredentials(nil)
	}
}

func (a *AgentLoop) setPause(seconds int, reason string, now float64) {
	until := now + float64(seconds)
	if until > a.PauseUntil {
		a.PauseUntil = until
	}
	a.Logger.Warning("%s (pausing %d s)", reason, seconds)
}

// Tick runs a single loop iteration at the given timestamp. It never panics
// out.
func (a *AgentLoop) Tick(now float64) {
	if a.PauseUntil != 0 && now < a.PauseUntil {
		return
	}
	defer func() {
		if r := recover(); r != nil {
			a.Logger.Error("loop error: %v", r)
		}
		if a.State.Dirty {
			a.saveState()
		}
	}()
	a.tickInner(now)
}

func (a *AgentLoop) tickInner(now float64) {
	// Step 1: outbox health (spec 10.4.1).
	outbox, skipReason := a.Bridge.ReadOutbox(now)
	if outbox == nil {
		if a.skipReason == nil || *a.skipReason != skipReason {
			switch skipReason {
			case "missing":
				a.Logger.Info("outbox.xml not found; game is not running, skipping")
			case "stale":
				a.Logger.Info("outbox.xml is older than %d s; game is not running, skipping (no heartbeat sent)",
					a.Config.GameTimeoutSeconds)
			default:
				a.Logger.Warning("outbox.xml cannot be read (%s); skipping", skipReason)
			}
			reason := skipReason
			a.skipReason = &reason
		}
		return
	}
	if a.skipReason != nil {
		a.Logger.Info("outbox.xml is healthy again (%s)", *a.skipReason)
		a.skipReason = nil
	}
	a.lastOutbox = outbox

	// Step 2: registration (spec 10.4.2).
	if !a.State.HasCredentials() {
		if now >= a.NextRegisterAt {
			a.doRegister(outbox, now)
		}
		a.writeInboxIfChanged()
		return
	}

	// Step 3: heartbeat, events/orders, acks, cleanup, market.
	heartbeatResult := a.doHeartbeat(outbox, now, false)
	if heartbeatResult == "unauthorized" {
		a.writeInboxIfChanged()
		return
	}
	if heartbeatResult == "paused" {
		return
	}
	if heartbeatResult == "error" {
		return
	}
	if a.State.Status == "active" {
		a.sendEvents(outbox, now)
		a.sendOrders(outbox, now)
	}
	a.sendAcks(outbox, now)
	a.cleanup(outbox)
	if a.State.Status == "active" &&
		now-a.LastMarket >= float64(a.Config.MarketSeconds) {
		a.updateMarket(now)
	}
	// Step 4: inbox + state (spec 10.4.4).
	a.writeInboxIfChanged()
}

// --------------------------------------------------------------------------
// Registration
// --------------------------------------------------------------------------

func (a *AgentLoop) doRegister(outbox *Outbox, now float64) {
	if a.Config.Invite == "" {
		a.NextRegisterAt = now + pauseNoInvite
		a.Logger.Info("no invite configured; waiting %d s before retrying", pauseNoInvite)
		return
	}
	payload := map[string]any{
		"invite":       a.Config.Invite,
		"name":         a.Config.ServerName,
		"tier":         outbox.Tier,
		"save_uid":     outbox.SaveUID,
		"game_version": outbox.GameVersion,
		"mod_version":  outbox.ModVersion,
	}
	status, data, err := a.VPS.Register(payload)
	if err != nil {
		a.logNetworkError("register", err)
		a.NextRegisterAt = now + pauseRegisterFail
		return
	}
	if status == 200 {
		serverID := mapGet(data, "server_id", nil)
		key := mapGet(data, "key", nil)
		if !truthy(serverID) || !truthy(key) {
			a.Logger.Error("register response lacks server_id/key")
			a.NextRegisterAt = now + pauseRegisterFail
			return
		}
		a.State.ServerID = strPtr(pyStr(serverID))
		a.State.Key = strPtr(pyStr(key))
		if truthy(data["status"]) {
			a.State.Status = pyStr(data["status"])
		} else {
			a.State.Status = "pending"
		}
		a.State.Reason = ""
		a.State.MarkDirty()
		a.syncCredentials()
		a.Logger.Info("registered as %s; status %s; waiting for admin approval",
			*a.State.ServerID, a.State.Status)
		return
	}
	errorCode := mapStrOrEmpty(data, "error")
	if errorCode == "" {
		errorCode = fmt.Sprintf("http_%d", status)
	}
	if status == 429 {
		a.NextRegisterAt = now + pauseRateLimit
	} else {
		a.NextRegisterAt = now + pauseRegisterFail
	}
	a.Logger.Warning("registration rejected: HTTP %d %s", status, errorCode)
}

// --------------------------------------------------------------------------
// Heartbeat
// --------------------------------------------------------------------------

type farmPayload struct {
	GameFarmID int      `json:"game_farm_id"`
	Name       string   `json:"name"`
	Exports    []string `json:"exports"`
}

type heartbeatPayload struct {
	Tier        string        `json:"tier"`
	SaveUID     string        `json:"save_uid"`
	OpCounter   int           `json:"op_counter"`
	GameVersion string        `json:"game_version"`
	ModVersion  string        `json:"mod_version"`
	Farms       []farmPayload `json:"farms"`
}

func (a *AgentLoop) doHeartbeat(outbox *Outbox, now float64, force bool) string {
	if !force && now-a.LastHeartbeat < float64(a.Config.HeartbeatSeconds) {
		return "skipped"
	}
	opCounter := outbox.OpCounter
	if opCounter == 0 {
		if !a.opCounterZeroWarned {
			a.Logger.Warning("outbox opCounter reads 0 while credentials exist; the " +
				"VPS may see this as a save rollback and suspend the " +
				"server (check that the mod writes opCounter)")
			a.opCounterZeroWarned = true
		}
	} else {
		a.opCounterZeroWarned = false
	}
	farms := make([]farmPayload, 0)
	for _, farm := range outbox.Farms {
		if len(farms) >= heartbeatFarmsMax {
			a.warnTrimOnce("farms_cap", fmt.Sprintf(
				"heartbeat carries at most %d farms; skipping the remaining %d (outbox had more)",
				heartbeatFarmsMax, len(outbox.Farms)-heartbeatFarmsMax))
			break
		}
		farmID := farm.GameFarmID
		name := farm.Name
		if name == "" {
			name = fmt.Sprintf("farm %d", farmID)
		}
		if runeLen(name) > heartbeatNameMax {
			a.warnTrimOnce(fmt.Sprintf("farm_name:%d", farmID), fmt.Sprintf(
				"farm %d name longer than %d chars; truncated", farmID, heartbeatNameMax))
			name = truncateRunes(name, heartbeatNameMax)
		}
		exports := make([]string, 0)
		for _, sku := range farm.Exports {
			if len(exports) >= heartbeatExportMax {
				a.warnTrimOnce(fmt.Sprintf("exports_cap:%d", farmID), fmt.Sprintf(
					"farm %d has more than %d exports; keeping the first %d",
					farmID, heartbeatExportMax, heartbeatExportMax))
				break
			}
			if runeLen(sku) > heartbeatSKUMax {
				a.warnTrimOnce("sku:"+sku, fmt.Sprintf(
					"sku longer than %d chars (starts '%s', farm %d); truncated",
					heartbeatSKUMax, truncateRunes(sku, 40), farmID))
				sku = truncateRunes(sku, heartbeatSKUMax)
			}
			exports = append(exports, sku)
		}
		farms = append(farms, farmPayload{
			GameFarmID: farmID,
			Name:       name,
			Exports:    exports,
		})
	}
	body := heartbeatPayload{
		Tier:        outbox.Tier,
		SaveUID:     outbox.SaveUID,
		OpCounter:   opCounter,
		GameVersion: outbox.GameVersion,
		ModVersion:  outbox.ModVersion,
		Farms:       farms,
	}
	status, data, err := a.VPS.Heartbeat(body)
	if err != nil {
		a.logNetworkError("heartbeat", err)
		a.LastHeartbeat = now
		return "error"
	}
	a.LastHeartbeat = now
	if status == 401 {
		a.handleUnauthorized(data, now)
		return "unauthorized"
	}
	if status == 429 {
		a.setPause(pauseRateLimit, "rate limited (429)", now)
		return "paused"
	}
	if status != 200 {
		a.Logger.Warning("heartbeat failed: HTTP %d %s", status, mapStrOrEmpty(data, "error"))
		return "error"
	}
	newStatus := a.State.Status
	if truthy(data["status"]) {
		newStatus = pyStr(data["status"])
	}
	a.State.Status = newStatus
	a.State.Reason = mapStrOrEmpty(data, "reason")
	a.State.MarkDirty()
	for _, rawCommand := range asList(data["commands"]) {
		if command, ok := rawCommand.(map[string]any); ok {
			a.rememberCommand(command)
		}
	}
	return "ok"
}

func (a *AgentLoop) rememberCommand(command map[string]any) {
	rawID, hasID := command["command_id"]
	if !hasID || rawID == nil {
		a.Logger.Warning("heartbeat command without command_id: %v", command)
		return
	}
	commandID := pyStr(rawID)
	if _, exists := a.State.Commands[commandID]; exists {
		return
	}
	if containsString(a.State.Confirmed, commandID) {
		return
	}
	stored := map[string]any{
		"command_id":   rawID,
		"type":         mapGet(command, "type", ""),
		"game_farm_id": mapGet(command, "game_farm_id", nil),
		"amount_c":     mapGet(command, "amount_c", nil),
		"order_id":     mapGet(command, "order_id", nil),
		"lot_id":       mapGet(command, "lot_id", nil),
		"memo":         mapStrOrEmpty(command, "memo"),
		"attempt":      mapGet(command, "attempt", 1),
	}
	a.State.Commands[commandID] = stored
	a.State.MarkDirty()
}

func (a *AgentLoop) handleUnauthorized(data map[string]any, now float64) {
	a.State.Status = "unauthorized"
	reason := data["detail"]
	if !truthy(reason) {
		reason = data["error"]
	}
	if !truthy(reason) {
		reason = "key rejected"
	}
	a.State.Reason = pyStr(reason)
	a.State.MarkDirty()
	a.setPause(pauseUnauthorized, "key rejected (401)", now)
}

// --------------------------------------------------------------------------
// Events
// --------------------------------------------------------------------------

func (a *AgentLoop) pendingEvents(outbox *Outbox) ([]Event, []Event) {
	pending := make([]Event, 0)
	invalid := make([]Event, 0)
	for _, event := range outbox.Events {
		if event.OpID == "" {
			continue
		}
		if _, exists := a.State.Results[event.OpID]; exists {
			continue
		}
		if reason := ValidateEventLocal(event); reason != "" {
			invalid = append(invalid, event)
			continue
		}
		if event.Type == "order" {
			continue
		}
		pending = append(pending, event)
	}
	return pending, invalid
}

func (a *AgentLoop) sendEvents(outbox *Outbox, now float64) {
	pending, invalid := a.pendingEvents(outbox)
	for _, event := range invalid {
		a.createResult(event.OpID, map[string]any{
			"op_id": event.OpID, "ok": false, "error": "invalid_event",
		})
	}
	for start := 0; start < len(pending); start += eventBatchLimit {
		end := start + eventBatchLimit
		if end > len(pending) {
			end = len(pending)
		}
		batch := pending[start:end]
		a.sendEventBatch(batch, now)
		if a.PauseUntil > now || a.State.Status == "unauthorized" {
			return
		}
	}
}

func (a *AgentLoop) sendEventBatch(batch []Event, now float64) {
	payloads := make([]any, 0, len(batch))
	for _, event := range batch {
		if payload := EventPayload(event); payload != nil {
			payloads = append(payloads, payload)
		}
	}
	if len(payloads) == 0 {
		return
	}
	status, data, err := a.VPS.PostEvents(map[string]any{"events": payloads})
	if err != nil {
		a.logNetworkError("events", err)
		return
	}
	if status == 401 {
		a.handleUnauthorized(data, now)
		return
	}
	if status == 429 {
		a.setPause(pauseRateLimit, "rate limited (429)", now)
		return
	}
	if status == 422 {
		for _, event := range batch {
			if a.PauseUntil > now || a.State.Status == "unauthorized" {
				return
			}
			single := EventPayload(event)
			if single == nil {
				continue
			}
			oneStatus, oneData, err := a.VPS.PostEvents(map[string]any{"events": []any{single}})
			if err != nil {
				a.logNetworkError("events", err)
				continue
			}
			a.applyEventResponse(event, single, oneStatus, oneData, now)
		}
		return
	}
	if status != 200 {
		errorCode := mapStrOrEmpty(data, "error")
		if transientErrorCodes[errorCode] || status >= 500 {
			a.Logger.Warning("events rejected temporarily: HTTP %d %s", status, errorCode)
			if errorCode == "farm_unknown" {
				a.forceHeartbeatAndRetry(batch, now)
			}
			return
		}
		a.Logger.Warning("events failed: HTTP %d %s", status, errorCode)
		return
	}
	resultsByOp := make(map[string]map[string]any)
	for _, rawResult := range asList(data["results"]) {
		result, ok := rawResult.(map[string]any)
		if !ok || !truthy(result["op_id"]) {
			continue
		}
		resultsByOp[pyStr(result["op_id"])] = result
	}
	needHeartbeat := false
	for _, event := range batch {
		result, ok := resultsByOp[event.OpID]
		if !ok {
			continue
		}
		a.applyEventResult(event, result, now)
		if !truthy(result["ok"]) && mapStrOrEmpty(result, "error") == "farm_unknown" {
			needHeartbeat = true
		}
	}
	if needHeartbeat {
		a.forceHeartbeatAndRetry(batch, now)
	}
}

func (a *AgentLoop) applyEventResponse(event Event, single map[string]any,
	status int, data map[string]any, now float64) {
	if status == 401 {
		a.handleUnauthorized(data, now)
		return
	}
	if status == 429 {
		a.setPause(pauseRateLimit, "rate limited (429)", now)
		return
	}
	opID := event.OpID
	if opID == "" {
		opID = mapString(single, "op_id", "")
	}
	if status == 200 {
		for _, rawResult := range asList(data["results"]) {
			result, ok := rawResult.(map[string]any)
			if ok && mapString(result, "op_id", "") == opID {
				a.applyEventResult(Event{OpID: opID}, result, now)
				return
			}
		}
		return
	}
	if status == 422 {
		a.createResult(opID, map[string]any{
			"op_id": opID, "ok": false, "error": "invalid_event",
		})
		return
	}
	errorCode := mapStrOrEmpty(data, "error")
	if transientErrorCodes[errorCode] || status >= 500 {
		if errorCode == "farm_unknown" {
			a.forceHeartbeatAndRetry([]Event{event}, now)
		}
		return
	}
	if status == 404 || status == 409 || status == 403 {
		code := errorCode
		if code == "" {
			code = fmt.Sprintf("http_%d", status)
		}
		a.createResult(opID, map[string]any{
			"op_id": opID, "ok": false, "error": code,
		})
		return
	}
	a.createResult(opID, map[string]any{
		"op_id": opID, "ok": false, "error": fmt.Sprintf("http_%d", status),
	})
}

func (a *AgentLoop) applyEventResult(event Event, result map[string]any, now float64) {
	opID := event.OpID
	if truthy(result["ok"]) {
		stored := map[string]any{"op_id": opID, "ok": true}
		for _, field := range []string{"lot_id", "order_id", "pending_fee_c",
			"returned_to_pickup", "left", "accepted"} {
			if v, ok := result[field]; ok && v != nil {
				stored[field] = v
			}
		}
		if truthy(result["duplicate"]) {
			stored["duplicate"] = true
		}
		a.createResult(opID, stored)
		return
	}
	errorCode := mapStrOrEmpty(result, "error")
	if errorCode == "farm_unknown" {
		return
	}
	if transientErrorCodes[errorCode] {
		return
	}
	stored := map[string]any{"op_id": opID, "ok": false, "error": errorCode}
	if detail, ok := result["detail"]; ok && truthy(detail) {
		stored["detail"] = pyStr(detail)
	}
	for _, field := range []string{"lot_id", "order_id", "pending_fee_c",
		"returned_to_pickup", "left", "accepted"} {
		if v, ok := result[field]; ok && v != nil {
			stored[field] = v
		}
	}
	a.createResult(opID, stored)
}

func (a *AgentLoop) createResult(opID string, result map[string]any) {
	if opID == "" {
		return
	}
	if _, exists := a.State.Results[opID]; exists {
		return
	}
	a.State.Results[opID] = result
	a.State.MarkDirty()
}

func (a *AgentLoop) forceHeartbeatAndRetry(batch []Event, now float64) {
	outbox := a.lastOutbox
	if outbox == nil {
		outbox = &Outbox{}
	}
	if result := a.doHeartbeat(outbox, now, true); result != "ok" {
		return
	}
	for _, event := range batch {
		if _, exists := a.State.Results[event.OpID]; exists {
			continue
		}
		single := EventPayload(event)
		if single == nil {
			continue
		}
		status, data, err := a.VPS.PostEvents(map[string]any{"events": []any{single}})
		if err != nil {
			continue
		}
		if status == 200 {
			for _, rawItem := range asList(data["results"]) {
				item, ok := rawItem.(map[string]any)
				if ok && mapString(item, "op_id", "") == event.OpID {
					a.applyEventResult(event, item, now)
					break
				}
			}
		}
	}
}

// --------------------------------------------------------------------------
// Orders
// --------------------------------------------------------------------------

func (a *AgentLoop) sendOrders(outbox *Outbox, now float64) {
	for _, event := range outbox.Events {
		if event.OpID == "" || event.Type != "order" {
			continue
		}
		if _, exists := a.State.Results[event.OpID]; exists {
			continue
		}
		if reason := ValidateEventLocal(event); reason != "" {
			a.createResult(event.OpID, map[string]any{
				"op_id": event.OpID, "ok": false, "error": "invalid_event",
			})
			continue
		}
		status, data, err := a.VPS.PostOrders(OrderPayload(event))
		if err != nil {
			a.logNetworkError("orders", err)
			return
		}
		if status == 401 {
			a.handleUnauthorized(data, now)
			return
		}
		if status == 429 {
			a.setPause(pauseRateLimit, "rate limited (429)", now)
			return
		}
		if status == 200 {
			result := map[string]any{
				"op_id":      event.OpID,
				"ok":         true,
				"order_id":   data["order_id"],
				"total_c":    data["total_c"],
				"fee_c":      data["fee_c"],
				"expires_at": data["expires_at"],
			}
			a.createResult(event.OpID, result)
			continue
		}
		errorCode := mapStrOrEmpty(data, "error")
		if status >= 500 {
			a.logNetworkError("orders", &VpsNetworkError{Message: fmt.Sprintf("HTTP %d", status)})
			return
		}
		if transientErrorCodes[errorCode] ||
			(status == 403 && errorCode != "tier_mismatch") {
			a.Logger.Warning("order rejected temporarily: HTTP %d %s", status, errorCode)
			return
		}
		var code string
		if status == 422 {
			code = "invalid_order"
		} else if errorCode != "" {
			code = errorCode
		} else {
			code = fmt.Sprintf("http_%d", status)
		}
		a.createResult(event.OpID, map[string]any{
			"op_id": event.OpID, "ok": false, "error": code,
		})
	}
}

// --------------------------------------------------------------------------
// Acks
// --------------------------------------------------------------------------

func (a *AgentLoop) sendAcks(outbox *Outbox, now float64) {
	confirmed := make(map[string]bool, len(a.State.Confirmed))
	for _, id := range a.State.Confirmed {
		confirmed[id] = true
	}
	acks := make([]Ack, 0)
	seen := make(map[string]bool)
	for _, ack := range outbox.Acks {
		commandID := fmt.Sprintf("%d", ack.CommandID)
		if commandID == "" || confirmed[commandID] || seen[commandID] {
			continue
		}
		seen[commandID] = true
		acks = append(acks, ack)
	}
	for start := 0; start < len(acks); start += ackBatchLimit {
		end := start + ackBatchLimit
		if end > len(acks) {
			end = len(acks)
		}
		chunk := acks[start:end]
		ackPayloads := make([]any, 0, len(chunk))
		for _, ack := range chunk {
			ackPayloads = append(ackPayloads, map[string]any{
				"command_id": ack.CommandID,
				"ok":         ack.OK,
				"reason":     ack.Reason,
			})
		}
		status, data, err := a.VPS.PostAcks(map[string]any{"acks": ackPayloads})
		if err != nil {
			a.logNetworkError("acks", err)
			return
		}
		if status == 401 {
			a.handleUnauthorized(data, now)
			return
		}
		if status == 429 {
			a.setPause(pauseRateLimit, "rate limited (429)", now)
			return
		}
		if status != 200 {
			a.Logger.Warning("acks failed: HTTP %d %s", status, mapStrOrEmpty(data, "error"))
			return
		}
		for _, rawResult := range asList(data["results"]) {
			result, ok := rawResult.(map[string]any)
			if !ok {
				continue
			}
			commandID := mapString(result, "command_id", "")
			outcome := mapString(result, "result", "")
			if outcome == "error" {
				detail := mapStrOrEmpty(result, "detail")
				if detail == "" {
					detail = "no detail"
				}
				a.Logger.Warning("VPS ack error for command %s: %s", commandID, detail)
				count := a.ackErrorCounts[commandID] + 1
				if count >= ackErrorLimit {
					delete(a.ackErrorCounts, commandID)
					a.Logger.Error("command %s failed with %d consecutive VPS ack "+
						"errors (last: %s); dropping the ack and confirming it locally "+
						"so the mod stops redelivering it", commandID, count, detail)
					delete(a.State.Commands, commandID)
					if !containsString(a.State.Confirmed, commandID) {
						a.State.Confirmed = append(a.State.Confirmed, commandID)
					}
					a.State.MarkDirty()
				} else {
					a.ackErrorCounts[commandID] = count
				}
				continue
			}
			delete(a.ackErrorCounts, commandID)
			if outcome == "ok" || outcome == "duplicate" || outcome == "unknown_command" {
				delete(a.State.Commands, commandID)
				if !containsString(a.State.Confirmed, commandID) {
					a.State.Confirmed = append(a.State.Confirmed, commandID)
				}
				if outcome == "unknown_command" {
					a.unknownCommandAcks++
					a.Logger.Warning("VPS does not know command %s (unknown_command, "+
						"occurrence #%d); treating it as confirmed",
						commandID, a.unknownCommandAcks)
				} else {
					a.Logger.Info("command %s acked (%s)", commandID, outcome)
				}
				a.State.MarkDirty()
			}
		}
	}
}

// --------------------------------------------------------------------------
// Cleanup (spec 9.6)
// --------------------------------------------------------------------------

func (a *AgentLoop) cleanup(outbox *Outbox) {
	liveOps := make(map[string]bool)
	for _, event := range outbox.Events {
		if event.OpID != "" {
			liveOps[event.OpID] = true
		}
	}
	liveAcks := make(map[string]bool)
	for _, ack := range outbox.Acks {
		commandID := fmt.Sprintf("%d", ack.CommandID)
		if commandID != "" {
			liveAcks[commandID] = true
		}
	}
	changed := false
	for opID := range a.State.Results {
		if !liveOps[opID] {
			delete(a.State.Results, opID)
			changed = true
		}
	}
	kept := make([]string, 0, len(a.State.Confirmed))
	for _, commandID := range a.State.Confirmed {
		if liveAcks[commandID] {
			kept = append(kept, commandID)
		}
	}
	if len(kept) != len(a.State.Confirmed) {
		a.State.Confirmed = kept
		changed = true
	}
	if changed {
		a.State.MarkDirty()
	}
}

// --------------------------------------------------------------------------
// Market
// --------------------------------------------------------------------------

func (a *AgentLoop) updateMarket(now float64) {
	a.LastMarket = now
	status, data, err := a.VPS.GetMarket()
	if err != nil {
		a.logNetworkError("market", err)
		return
	}
	if status != 200 {
		a.Logger.Debug("market not updated: HTTP %d %s", status, mapStrOrEmpty(data, "error"))
		return
	}
	canonical := pythonJSONCanonical(data)
	sum := sha256.Sum256([]byte(canonical))
	digest := hex.EncodeToString(sum[:])
	if a.State.MarketHash != nil && digest == *a.State.MarketHash {
		if _, err := os.Stat(a.Bridge.MarketPath); err == nil {
			return
		}
	}
	second := localStamp(now)
	counter := 0
	if second == a.State.MarketWrittenSecond {
		counter = a.State.MarketWriteCounter + 1
	}
	writtenAt := MakeWrittenAt(now, counter)
	if err := a.Bridge.WriteMarket(BuildMarketXML(data, writtenAt)); err != nil {
		a.Logger.Warning("cannot write market.xml: %s", err)
		return
	}
	a.State.MarketHash = strPtr(digest)
	a.State.MarketWriteCounter = counter
	a.State.MarketWrittenSecond = second
	a.State.MarkDirty()
	a.Logger.Info("market.xml updated (writtenAt=%s)", writtenAt)
}

// --------------------------------------------------------------------------
// Inbox / state
// --------------------------------------------------------------------------

func (a *AgentLoop) writeInboxIfChanged() {
	commands := make([]map[string]any, 0, len(a.State.Commands))
	for _, command := range a.State.Commands {
		commands = append(commands, command)
	}
	text := BuildInboxXML(
		a.State.Status,
		a.State.Reason,
		commands,
		a.State.Results,
		a.State.Confirmed,
	)
	current, err := os.ReadFile(a.Bridge.InboxPath)
	if err == nil {
		if string(current) == text {
			return
		}
	} else if !os.IsNotExist(err) {
		a.Logger.Warning("cannot write inbox.xml: %s", err)
		return
	}
	if err := a.Bridge.WriteInbox(text); err != nil {
		a.Logger.Warning("cannot write inbox.xml: %s", err)
	}
}

func (a *AgentLoop) saveState() {
	if err := a.State.Save(); err != nil {
		a.Logger.Error("cannot save state: %s", err)
	}
}

// --------------------------------------------------------------------------
// Logging helpers
// --------------------------------------------------------------------------

func (a *AgentLoop) warnTrimOnce(key, message string) {
	if a.trimWarned[key] {
		return
	}
	a.trimWarned[key] = true
	a.Logger.Warning("%s", message)
}

func (a *AgentLoop) logNetworkError(what string, err error) {
	message := err.Error()
	if !a.hasLastNetworkError || message != a.lastNetworkError {
		a.Logger.Warning("VPS unreachable (%s): %s", what, message)
		a.lastNetworkError = message
		a.hasLastNetworkError = true
	} else {
		a.Logger.Debug("VPS unreachable (%s): %s", what, message)
	}
}

// --------------------------------------------------------------------------
// Run loop
// --------------------------------------------------------------------------

func (a *AgentLoop) Run() {
	var process *exec.Cmd
	var processDone chan error
	if a.Config.LaunchCommand != "" {
		process, processDone = a.startGame()
	}
	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, os.Interrupt)
	defer signal.Stop(sigCh)

	for {
		if process != nil && processDone != nil {
			select {
			case <-processDone:
				a.Logger.Info("launched game finished; shutting down")
				if a.State.Dirty {
					a.saveState()
				}
				return
			default:
			}
		}
		started := nowSeconds()
		a.Tick(started)
		elapsed := nowSeconds() - started
		delay := float64(a.Config.PollSeconds) - elapsed
		if delay > 0 {
			timer := time.NewTimer(time.Duration(delay * float64(time.Second)))
			select {
			case <-sigCh:
				timer.Stop()
				a.Logger.Info("interrupted; saving state")
				if a.State.Dirty {
					a.saveState()
				}
				return
			case <-timer.C:
			}
		} else {
			select {
			case <-sigCh:
				a.Logger.Info("interrupted; saving state")
				if a.State.Dirty {
					a.saveState()
				}
				return
			default:
			}
		}
	}
}

func (a *AgentLoop) startGame() (*exec.Cmd, chan error) {
	var cmd *exec.Cmd
	if runtime.GOOS == "windows" {
		cmd = exec.Command("cmd", "/c", a.Config.LaunchCommand)
	} else {
		cmd = exec.Command("/bin/sh", "-c", a.Config.LaunchCommand)
	}
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	cmd.Stdin = os.Stdin
	if err := cmd.Start(); err != nil {
		a.Logger.Error("cannot start launch_command: %s", err)
		return nil, nil
	}
	a.Logger.Info("launched game process: %s", a.Config.LaunchCommand)
	done := make(chan error, 1)
	go func() {
		done <- cmd.Wait()
	}()
	return cmd, done
}
