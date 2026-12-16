package main

import (
	"fmt"
	"os"
)

const localStatusUnregistered = "unregistered"

// State holds agent_state.json contents.
type State struct {
	Path                string
	Logger              *Logger
	ServerID            *string
	Key                 *string
	Status              string
	Reason              string
	Commands            map[string]map[string]any
	Results             map[string]map[string]any
	Confirmed           []string
	MarketHash          *string
	MarketWriteCounter  int
	MarketWrittenSecond string
	Dirty               bool
}

type stateJSON struct {
	ServerID            *string                   `json:"server_id"`
	Key                 *string                   `json:"key"`
	Status              string                    `json:"status"`
	Reason              string                    `json:"reason"`
	Commands            map[string]map[string]any `json:"commands"`
	Results             map[string]map[string]any `json:"results"`
	Confirmed           []string                  `json:"confirmed"`
	MarketHash          *string                   `json:"market_hash"`
	MarketWriteCounter  int                       `json:"market_write_counter"`
	MarketWrittenSecond string                    `json:"market_written_second"`
}

// NewState returns an empty unregistered state.
func NewState(path string, logger *Logger) *State {
	return &State{
		Path:      path,
		Logger:    logger,
		Status:    localStatusUnregistered,
		Commands:  make(map[string]map[string]any),
		Results:   make(map[string]map[string]any),
		Confirmed: make([]string, 0),
	}
}

func strPtr(s string) *string { return &s }

func (s *State) quarantine(err error) {
	corruptPath := s.Path + ".corrupt"
	if renameErr := os.Rename(s.Path, corruptPath); renameErr != nil {
		return
	}
	if s.Logger != nil {
		s.Logger.Error("state file is unreadable (%s); moved to %s", err, corruptPath)
	}
}

// Load reads agent_state.json, quarantining a corrupted file.
func (s *State) Load() {
	raw, err := os.ReadFile(s.Path)
	if err != nil {
		if os.IsNotExist(err) {
			return
		}
		s.quarantine(err)
		return
	}
	value, err := decodeJSONValue(raw)
	if err != nil {
		s.quarantine(err)
		return
	}
	data, ok := value.(map[string]any)
	if !ok {
		return
	}
	if truthy(data["server_id"]) {
		s.ServerID = strPtr(pyStr(data["server_id"]))
	} else {
		s.ServerID = nil
	}
	if truthy(data["key"]) {
		s.Key = strPtr(pyStr(data["key"]))
	} else {
		s.Key = nil
	}
	if truthy(data["status"]) {
		s.Status = pyStr(data["status"])
	} else {
		s.Status = localStatusUnregistered
	}
	s.Reason = mapStrOrEmpty(data, "reason")
	s.Commands = make(map[string]map[string]any)
	if commands, ok := data["commands"].(map[string]any); ok {
		for key, value := range commands {
			if cmd, ok := value.(map[string]any); ok {
				s.Commands[key] = cmd
			}
		}
	}
	s.Results = make(map[string]map[string]any)
	if results, ok := data["results"].(map[string]any); ok {
		for key, value := range results {
			if result, ok := value.(map[string]any); ok {
				s.Results[key] = result
			}
		}
	}
	s.Confirmed = make([]string, 0)
	if confirmed, ok := data["confirmed"].([]any); ok {
		for _, item := range confirmed {
			s.Confirmed = append(s.Confirmed, pyStr(item))
		}
	}
	if truthy(data["market_hash"]) {
		s.MarketHash = strPtr(pyStr(data["market_hash"]))
	} else {
		s.MarketHash = nil
	}
	if v, ok := data["market_write_counter"]; ok {
		s.MarketWriteCounter = intFromAny(v)
	} else {
		s.MarketWriteCounter = 0
	}
	s.MarketWrittenSecond = mapStrOrEmpty(data, "market_written_second")
	s.Dirty = false
}

// Save atomically writes agent_state.json.
func (s *State) Save() error {
	commands := s.Commands
	if commands == nil {
		commands = make(map[string]map[string]any)
	}
	results := s.Results
	if results == nil {
		results = make(map[string]map[string]any)
	}
	confirmed := s.Confirmed
	if confirmed == nil {
		confirmed = make([]string, 0)
	}
	data := stateJSON{
		ServerID:            s.ServerID,
		Key:                 s.Key,
		Status:              s.Status,
		Reason:              s.Reason,
		Commands:            commands,
		Results:             results,
		Confirmed:           confirmed,
		MarketHash:          s.MarketHash,
		MarketWriteCounter:  s.MarketWriteCounter,
		MarketWrittenSecond: s.MarketWrittenSecond,
	}
	raw, err := marshalJSONPretty(data)
	if err != nil {
		return fmt.Errorf("cannot encode state: %w", err)
	}
	if err := atomicWriteText(s.Path, string(raw)); err != nil {
		return err
	}
	s.Dirty = false
	return nil
}

func (s *State) HasCredentials() bool {
	return s.ServerID != nil && *s.ServerID != "" && s.Key != nil && *s.Key != ""
}

func (s *State) MarkDirty() {
	s.Dirty = true
}
