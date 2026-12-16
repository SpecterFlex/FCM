package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

const usageText = `usage: CrossMarketAgent [-h] [--config CONFIG] [--launch LAUNCH] [-v]

CrossMarket agent: bridge between the FS25 CrossMarket mod and the VPS.

options:
  -h, --help         show this help message and exit
  --config CONFIG    path to config.ini
  --launch LAUNCH    launch command for the game server; the agent exits
                     together with it
  -v, --verbose      verbose logging
`

type cliArgs struct {
	configPath string
	launch     string
	verbose    bool
	showHelp   bool
}

// parseArgs mirrors the subset of argparse used by the Python agent.
// It returns (args, exitCode, errorMessage).  exitCode is -1 when parsing
// succeeded.
func parseArgs(argv []string) (*cliArgs, int, string) {
	args := &cliArgs{}
	for i := 0; i < len(argv); i++ {
		arg := argv[i]
		switch {
		case arg == "-h" || arg == "--help":
			args.showHelp = true
			return args, -1, ""
		case arg == "-v" || arg == "--verbose":
			args.verbose = true
		case arg == "--config" || strings.HasPrefix(arg, "--config="):
			var value string
			if strings.HasPrefix(arg, "--config=") {
				value = strings.TrimPrefix(arg, "--config=")
			} else {
				if i+1 >= len(argv) {
					return nil, 2, "argument --config: expected one argument"
				}
				i++
				value = argv[i]
			}
			args.configPath = value
		case arg == "--launch" || strings.HasPrefix(arg, "--launch="):
			var value string
			if strings.HasPrefix(arg, "--launch=") {
				value = strings.TrimPrefix(arg, "--launch=")
			} else {
				if i+1 >= len(argv) {
					return nil, 2, "argument --launch: expected one argument"
				}
				i++
				value = argv[i]
			}
			args.launch = value
		default:
			return nil, 2, fmt.Sprintf("unrecognized arguments: %s", arg)
		}
	}
	return args, -1, ""
}

// programDir returns the directory containing the agent executable.
func programDir() string {
	exe, err := os.Executable()
	if err != nil {
		if wd, wdErr := os.Getwd(); wdErr == nil {
			return wd
		}
		return "."
	}
	if resolved, err := filepath.EvalSymlinks(exe); err == nil {
		exe = resolved
	}
	return filepath.Dir(exe)
}

func runMain(argv []string) int {
	args, code, errMsg := parseArgs(argv)
	if code >= 0 {
		fmt.Fprint(os.Stderr, usageText)
		fmt.Fprintf(os.Stderr, "CrossMarketAgent: error: %s\n", strings.TrimSpace(errMsg))
		return code
	}
	if args.showHelp {
		fmt.Print(usageText)
		return 0
	}

	agentDir := programDir()
	configPath := args.configPath
	if configPath == "" {
		configPath = filepath.Join(agentDir, "config.ini")
	}
	config, err := LoadConfig(configPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "config error: %s\n", err)
		return 2
	}

	logPath := filepath.Join(agentDir, "agent.log")
	statePath := filepath.Join(agentDir, "agent_state.json")

	logger, err := NewLogger(logPath, os.Stdout, args.verbose)
	if err != nil {
		fmt.Fprintf(os.Stderr, "cannot open log file %s: %s\n", logPath, err)
		return 1
	}
	defer logger.close()
	if args.launch != "" {
		config.LaunchCommand = args.launch
	}

	loop := NewAgentLoop(config, statePath, logger, nil, nil)
	logger.Info("CrossMarket agent started (vps_url=%s)", config.VPSURL)
	loop.Run()
	return 0
}

func main() {
	os.Exit(runMain(os.Args[1:]))
}
