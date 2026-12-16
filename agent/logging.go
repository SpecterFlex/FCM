package main

import (
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sync"
	"time"
)

const (
	logMaxBytes    = 1024 * 1024 // agent.log rotates at 1 MB
	logBackupCount = 3           // keep 3 backups
)

// Logger is a small rotating logger that mirrors the old Python agent's
// format: "YYYY-MM-DD HH:MM:SS,mmm LEVEL message" on both stdout and
// agent.log.  A Logger without a path or output simply drops its records.
type Logger struct {
	mu       sync.Mutex
	path     string
	file     *os.File
	fileSize int64
	out      io.Writer
	verbose  bool
}

// NewLogger creates a logger writing to w (may be nil for a quiet logger).
// If path is not empty, records are also appended to a rotating file.
func NewLogger(path string, w io.Writer, verbose bool) (*Logger, error) {
	l := &Logger{path: path, out: w, verbose: verbose}
	if path != "" {
		if err := l.openFile(); err != nil {
			return nil, err
		}
	}
	return l, nil
}

// NewQuietLogger returns a logger that discards all records.
func NewQuietLogger() *Logger {
	return &Logger{}
}

func (l *Logger) openFile() error {
	f, err := os.OpenFile(l.path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return err
	}
	l.file = f
	if st, err := f.Stat(); err == nil {
		l.fileSize = st.Size()
	} else {
		l.fileSize = 0
	}
	return nil
}

func (l *Logger) close() {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.file != nil {
		_ = l.file.Close()
		l.file = nil
	}
}

func (l *Logger) rotateIfNeededLocked(incoming int) {
	if l.file == nil || l.fileSize+int64(incoming) < logMaxBytes {
		return
	}
	_ = l.file.Close()
	l.file = nil
	for i := logBackupCount - 1; i >= 1; i-- {
		oldPath := fmt.Sprintf("%s.%d", l.path, i)
		newPath := fmt.Sprintf("%s.%d", l.path, i+1)
		_ = os.Remove(newPath)
		_ = os.Rename(oldPath, newPath)
	}
	first := l.path + ".1"
	_ = os.Remove(first)
	_ = os.Rename(l.path, first)
	_ = l.openFile()
}

func (l *Logger) log(level, format string, args ...any) {
	if l == nil {
		return
	}
	if level == "DEBUG" && !l.verbose {
		return
	}
	msg := format
	if len(args) > 0 {
		msg = fmt.Sprintf(format, args...)
	}
	now := time.Now()
	stamp := now.Format("2006-01-02 15:04:05") + fmt.Sprintf(",%03d", now.Nanosecond()/1_000_000)
	line := fmt.Sprintf("%s %s %s\n", stamp, level, msg)

	l.mu.Lock()
	defer l.mu.Unlock()
	if l.file != nil {
		l.rotateIfNeededLocked(len(line))
		if l.file != nil {
			if n, err := l.file.WriteString(line); err == nil {
				l.fileSize += int64(n)
			}
		}
	}
	if l.out != nil {
		_, _ = io.WriteString(l.out, line)
	}
}

func (l *Logger) Debug(format string, args ...any)   { l.log("DEBUG", format, args...) }
func (l *Logger) Info(format string, args ...any)    { l.log("INFO", format, args...) }
func (l *Logger) Warning(format string, args ...any) { l.log("WARNING", format, args...) }
func (l *Logger) Error(format string, args ...any)   { l.log("ERROR", format, args...) }

// atomicWriteText writes text to a temporary file in the target directory and
// replaces path atomically (os.Rename replaces an existing file on Windows).
func atomicWriteText(path, text string) error {
	absPath, err := filepath.Abs(path)
	if err != nil {
		absPath = path
	}
	dir := filepath.Dir(absPath)
	tmp, err := os.CreateTemp(dir, ".cm-tmp-*.tmp")
	if err != nil {
		return err
	}
	tmpPath := tmp.Name()
	cleanup := true
	defer func() {
		if cleanup {
			_ = os.Remove(tmpPath)
		}
	}()
	if _, err := tmp.WriteString(text); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(tmpPath, path); err != nil {
		return err
	}
	cleanup = false
	return nil
}

func nowSeconds() float64 {
	return float64(time.Now().UnixNano()) / 1e9
}
