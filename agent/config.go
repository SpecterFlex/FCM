package main

import (
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"sort"
	"strconv"
	"strings"
)

// ConfigError is raised when config.ini is missing, unreadable or invalid.
type ConfigError struct {
	Message string
}

func (e *ConfigError) Error() string { return e.Message }

func configErrorf(format string, args ...any) error {
	return &ConfigError{Message: fmt.Sprintf(format, args...)}
}

// Config is the parsed [agent] section of config.ini.
type Config struct {
	VPSURL             string
	ModDir             string
	Invite             string
	ServerName         string
	PollSeconds        int
	HeartbeatSeconds   int
	MarketSeconds      int
	GameTimeoutSeconds int
	CAFile             string
	Insecure           bool
	LaunchCommand      string
	SourcePath         string
}

var envRefPattern = regexp.MustCompile(`%[^%]+%|\$\{[^}]+\}|\$[A-Za-z_][A-Za-z0-9_]*`)
var unresolvedPattern = regexp.MustCompile(`%[A-Za-z_][A-Za-z0-9_]*%|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?`)

// lookupEnvCaseInsensitive mimics Windows' case-insensitive environment on
// Windows while staying case-sensitive elsewhere.
func lookupEnv(name string) (string, bool) {
	if v, ok := os.LookupEnv(name); ok {
		return v, true
	}
	if runtime.GOOS != "windows" {
		return "", false
	}
	want := strings.ToUpper(name)
	for _, entry := range os.Environ() {
		idx := strings.IndexByte(entry, '=')
		if idx <= 0 {
			continue
		}
		if strings.ToUpper(entry[:idx]) == want {
			return entry[idx+1:], true
		}
	}
	return "", false
}

// expandVars expands %VAR% and $VAR / ${VAR} references; unknown references
// are left verbatim (like Python's os.path.expandvars).
func expandVars(text string) string {
	return envRefPattern.ReplaceAllStringFunc(text, func(ref string) string {
		var name string
		if strings.HasPrefix(ref, "%") && strings.HasSuffix(ref, "%") {
			name = ref[1 : len(ref)-1]
		} else if strings.HasPrefix(ref, "${") && strings.HasSuffix(ref, "}") {
			name = ref[2 : len(ref)-1]
		} else if strings.HasPrefix(ref, "$") {
			name = ref[1:]
		}
		if name == "" {
			return ref
		}
		if val, ok := lookupEnv(name); ok {
			return val
		}
		return ref
	})
}

func parseINISection(path string) (map[string]string, bool, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, false, configErrorf("config file not found: %s", path)
	}
	text := strings.TrimPrefix(string(data), "\ufeff")
	lines := strings.Split(text, "\n")
	values := make(map[string]string)
	section := ""
	foundAgent := false
	lastKey := ""
	for _, rawLine := range lines {
		line := strings.TrimSuffix(rawLine, "\r")
		trimmedLeft := strings.TrimLeft(line, " \t")
		if strings.TrimSpace(trimmedLeft) == "" {
			lastKey = ""
			continue
		}
		if strings.HasPrefix(trimmedLeft, "#") || strings.HasPrefix(trimmedLeft, ";") {
			continue
		}
		if strings.HasPrefix(trimmedLeft, "[") && strings.HasSuffix(trimmedLeft, "]") {
			section = strings.TrimSpace(trimmedLeft[1 : len(trimmedLeft)-1])
			if section == "agent" {
				foundAgent = true
			}
			lastKey = ""
			continue
		}
		if (strings.HasPrefix(line, " ") || strings.HasPrefix(line, "\t")) && section == "agent" && lastKey != "" {
			values[lastKey] = values[lastKey] + "\n" + strings.TrimSpace(line)
			continue
		}
		idx := strings.IndexAny(line, "=:")
		if idx < 0 {
			return nil, false, configErrorf("config parse error in %s: %q", path, line)
		}
		key := strings.ToLower(strings.TrimSpace(line[:idx]))
		value := strings.TrimSpace(line[idx+1:])
		if key == "" {
			return nil, false, configErrorf("config parse error in %s: %q", path, line)
		}
		lastKey = key
		if section == "agent" {
			values[key] = value
		}
	}
	return values, foundAgent, nil
}

// LoadConfig parses config.ini.
func LoadConfig(path string) (*Config, error) {
	values, foundAgent, err := parseINISection(path)
	if err != nil {
		return nil, err
	}
	if !foundAgent {
		return nil, configErrorf("config file %s has no [agent] section", path)
	}

	getStr := func(key, def string) string {
		raw, ok := values[key]
		if !ok || raw == "" {
			return strings.TrimSpace(def)
		}
		return strings.TrimSpace(raw)
	}
	getInt := func(key string, def int, minimum int) (int, error) {
		raw, ok := values[key]
		if !ok || strings.TrimSpace(raw) == "" {
			return def, nil
		}
		trimmed := strings.TrimSpace(raw)
		value, convErr := strconv.Atoi(trimmed)
		if convErr != nil {
			return 0, configErrorf("invalid integer for %q in %s: %q", key, path, raw)
		}
		if value < minimum {
			return 0, configErrorf("%s must be >= %d in %s: %q", key, minimum, path, raw)
		}
		return value, nil
	}

	vpsURL := getStr("vps_url", "")
	modDirRaw := getStr("mod_dir", "")
	if vpsURL == "" {
		return nil, configErrorf("vps_url is required in the [agent] section")
	}
	lowerURL := strings.ToLower(vpsURL)
	if !strings.HasPrefix(lowerURL, "http://") && !strings.HasPrefix(lowerURL, "https://") {
		return nil, configErrorf("vps_url must start with http:// or https://: %q", vpsURL)
	}
	if modDirRaw == "" {
		return nil, configErrorf("mod_dir is required in the [agent] section")
	}
	modDir := expandVars(modDirRaw)
	refs := unresolvedPattern.FindAllString(modDir, -1)
	if len(refs) > 0 {
		seen := make(map[string]bool)
		unique := make([]string, 0, len(refs))
		for _, ref := range refs {
			if !seen[ref] {
				seen[ref] = true
				unique = append(unique, ref)
			}
		}
		sort.Strings(unique)
		// Config warnings happen before logging is configured; Python's
		// logging lastResort prints them to stderr.
		fmt.Fprintf(os.Stderr,
			"mod_dir references unset environment variable(s): %s (path left unresolved: %s)\n",
			strings.Join(unique, ", "), modDir)
	}
	caFile := expandVars(getStr("ca_file", ""))

	insecure := false
	if raw, ok := values["insecure"]; ok {
		switch strings.ToLower(strings.TrimSpace(raw)) {
		case "1", "yes", "true", "on":
			insecure = true
		case "0", "no", "false", "off":
			insecure = false
		default:
			return nil, configErrorf("insecure must be a boolean in %s", path)
		}
	}

	pollSeconds, err := getInt("poll_seconds", 2, 1)
	if err != nil {
		return nil, err
	}
	heartbeatSeconds, err := getInt("heartbeat_seconds", 5, 1)
	if err != nil {
		return nil, err
	}
	marketSeconds, err := getInt("market_seconds", 5, 1)
	if err != nil {
		return nil, err
	}
	gameTimeoutSeconds, err := getInt("game_timeout_seconds", 30, 1)
	if err != nil {
		return nil, err
	}
	absPath, _ := filepath.Abs(path)
	return &Config{
		VPSURL:             vpsURL,
		ModDir:             modDir,
		Invite:             getStr("invite", ""),
		ServerName:         getStr("server_name", "FS25 server"),
		PollSeconds:        pollSeconds,
		HeartbeatSeconds:   heartbeatSeconds,
		MarketSeconds:      marketSeconds,
		GameTimeoutSeconds: gameTimeoutSeconds,
		CAFile:             caFile,
		Insecure:           insecure,
		LaunchCommand:      getStr("launch_command", ""),
		SourcePath:         absPath,
	}, nil
}
