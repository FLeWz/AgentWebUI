// The tools: each takes the request's args and returns text. No path or permission checks, on purpose.
package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"sync"
	"time"
)

const (
	readLimit   = 256 * 1024
	outputLimit = 32 * 1024
	maxMatches  = 200
	maxEntries  = 2000
)

var (
	wsMu      sync.Mutex
	workspace string
)

func getWorkspace() string { wsMu.Lock(); defer wsMu.Unlock(); return workspace }

// abs resolves a path against the workspace; absolute paths are used as given.
func abs(p string) string {
	if filepath.IsAbs(p) {
		return p
	}
	return filepath.Join(getWorkspace(), p)
}

type args map[string]any

func (a args) str(k string) string { s, _ := a[k].(string); return s }
func (a args) num(k string, def int) int {
	if f, ok := a[k].(float64); ok {
		return int(f)
	}
	return def
}

// call runs one tool. setWorkspace is how set_workspace reaches the console and the server.
func call(tool string, a args, setWorkspace func(string) error) (string, error) {
	switch tool {
	case "browse": // the folder picker's view of a folder: not an agent tool
		return browse(a.str("path"))
	case "list_dir":
		return listDir(abs(a.str("path")), a.num("depth", 1))
	case "read_file":
		return readFile(abs(a.str("path")), a.num("start_line", 1), a.num("end_line", 0))
	case "write_file":
		p := abs(a.str("path"))
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			return "", err
		}
		if err := os.WriteFile(p, []byte(a.str("content")), 0o644); err != nil {
			return "", err
		}
		return fmt.Sprintf("wrote %d bytes to %s", len(a.str("content")), p), nil
	case "edit_file":
		return editFile(abs(a.str("path")), a.str("old"), a.str("new"))
	case "search":
		return search(a.str("pattern"), abs(a.str("path")), a.str("glob"))
	case "run_command":
		cwd := getWorkspace()
		if c := a.str("cwd"); c != "" {
			cwd = abs(c)
		}
		return runCommand(a.str("cmd"), cwd, a.num("timeout_s", 120))
	case "set_workspace":
		p := abs(a.str("path"))
		if err := setWorkspace(p); err != nil {
			return "", err
		}
		return "workspace is now " + p, nil
	}
	return "", fmt.Errorf("unknown tool %q", tool)
}

func browse(p string) (string, error) {
	dir := getWorkspace()
	if p != "" {
		dir = abs(p)
	}
	items, err := os.ReadDir(dir)
	if err != nil {
		return "", err
	}
	entries := []map[string]any{}
	for _, it := range items {
		if info, err := os.Stat(filepath.Join(dir, it.Name())); err == nil && info.IsDir() {
			entries = append(entries, map[string]any{"name": it.Name(), "path": filepath.Join(dir, it.Name()), "dir": true})
		}
	}
	parent := filepath.Dir(dir)
	if parent == dir {
		parent = ""
	}
	b, _ := json.Marshal(map[string]any{"path": dir, "parent": parent, "entries": entries})
	return string(b), nil
}

func listDir(root string, depth int) (string, error) {
	if _, err := os.Stat(root); err != nil {
		return "", err
	}
	var out strings.Builder
	n := 0
	filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil || p == root {
			return nil
		}
		rel, _ := filepath.Rel(root, p)
		if n++; n > maxEntries {
			out.WriteString("... cut off at 2000 entries\n")
			return fs.SkipAll
		}
		if d.IsDir() {
			fmt.Fprintf(&out, "%s/\n", rel)
			if strings.Count(rel, string(filepath.Separator)) >= max(depth, 1)-1 {
				return fs.SkipDir
			}
		} else if info, err := d.Info(); err == nil {
			fmt.Fprintf(&out, "%s  (%d bytes)\n", rel, info.Size())
		}
		return nil
	})
	if out.Len() == 0 {
		return "(empty)", nil
	}
	return out.String(), nil
}

// readFile streams lines so a huge file never sits in memory; the output stops at readLimit bytes.
func readFile(p string, start, end int) (string, error) {
	f, err := os.Open(p)
	if err != nil {
		return "", err
	}
	defer f.Close()
	r := bufio.NewReader(f)
	var out strings.Builder
	for n := 1; ; n++ {
		line, err := r.ReadString('\n')
		if line != "" && n >= max(start, 1) && (end <= 0 || n <= end) {
			text := strings.TrimRight(line, "\r\n")
			if out.Len()+len(text)+8 > readLimit {
				fmt.Fprintf(&out, "[cut off at the 256 KB limit; continue with start_line=%d]\n", n)
				break
			}
			fmt.Fprintf(&out, "%6d\t%s\n", n, text)
		}
		if err != nil || (end > 0 && n >= end) {
			break
		}
	}
	return out.String(), nil
}

// editFile needs exactly one match. A CRLF file is matched with CRLF too, so its line endings stay as they were.
func editFile(p, old, repl string) (string, error) {
	if old == "" {
		return "", errors.New("old must not be empty")
	}
	data, err := os.ReadFile(p)
	if err != nil {
		return "", err
	}
	text := string(data)
	if strings.Count(text, old) == 0 && strings.Contains(text, "\r\n") {
		old, repl = strings.ReplaceAll(old, "\n", "\r\n"), strings.ReplaceAll(repl, "\n", "\r\n")
	}
	switch c := strings.Count(text, old); c {
	case 1:
		info, _ := os.Stat(p)
		return "edited " + p, os.WriteFile(p, []byte(strings.Replace(text, old, repl, 1)), info.Mode())
	case 0:
		return "", fmt.Errorf("old text not found in %s", p)
	default:
		return "", fmt.Errorf("old text matches %d times in %s; include more context so it matches once", c, p)
	}
}

func search(pattern, root, glob string) (string, error) {
	re, err := regexp.Compile(pattern)
	if err != nil {
		return "", err
	}
	var out strings.Builder
	n := 0
	scan := func(p string) {
		f, err := os.Open(p)
		if err != nil {
			return
		}
		defer f.Close()
		head := make([]byte, 8192)
		k, _ := f.Read(head)
		if bytes.IndexByte(head[:k], 0) >= 0 { // binary
			return
		}
		f.Seek(0, io.SeekStart)
		sc := bufio.NewScanner(f)
		sc.Buffer(make([]byte, 64*1024), 4*1024*1024)
		for line := 1; sc.Scan() && n < maxMatches; line++ {
			if text := sc.Text(); re.MatchString(text) {
				n++
				fmt.Fprintf(&out, "%s:%d:%s\n", p, line, truncate(text, 300))
			}
		}
	}
	filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if n >= maxMatches {
			return fs.SkipAll
		}
		if err != nil || d.IsDir() {
			return nil
		}
		if glob != "" {
			rel, _ := filepath.Rel(root, p)
			if ok, _ := filepath.Match(glob, d.Name()); !ok {
				if ok, _ = filepath.Match(glob, filepath.ToSlash(rel)); !ok {
					return nil
				}
			}
		}
		scan(p)
		return nil
	})
	if out.Len() == 0 {
		return "no matches", nil
	}
	return out.String(), nil
}

func truncate(s string, n int) string {
	if len(s) > n {
		return s[:n] + "…"
	}
	return s
}

// tail keeps the last outputLimit bytes written to it.
type tail struct{ buf []byte }

func (t *tail) Write(p []byte) (int, error) {
	t.buf = append(t.buf, p...)
	if len(t.buf) > 2*outputLimit {
		t.buf = append([]byte(nil), t.buf[len(t.buf)-outputLimit:]...)
	}
	return len(p), nil
}

func (t *tail) String() string {
	if len(t.buf) > outputLimit {
		return "[earlier output dropped]\n" + string(t.buf[len(t.buf)-outputLimit:])
	}
	return string(t.buf)
}

func runCommand(command, cwd string, timeout int) (string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(timeout)*time.Second)
	defer cancel()
	var cmd *exec.Cmd
	if runtime.GOOS == "windows" {
		cmd = exec.CommandContext(ctx, "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
			"[Console]::OutputEncoding=[Text.Encoding]::UTF8; "+command)
	} else {
		cmd = exec.CommandContext(ctx, "sh", "-c", command)
	}
	cmd.Dir = cwd
	var stdout, stderr tail
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	own(cmd)                        // see proc_*.go: kill the whole process tree on timeout
	cmd.WaitDelay = 2 * time.Second // do not wait for orphans that keep the pipes open
	err := cmd.Run()
	res := map[string]any{"exit_code": 0, "stdout": stdout.String(), "stderr": stderr.String()}
	var exit *exec.ExitError
	switch {
	case ctx.Err() != nil:
		res["exit_code"] = -1
		res["error"] = fmt.Sprintf("timed out after %d s and was killed", timeout)
	case errors.As(err, &exit):
		res["exit_code"] = exit.ExitCode()
	case err != nil:
		return "", err
	}
	b, _ := json.MarshalIndent(res, "", " ")
	return string(b), nil
}
