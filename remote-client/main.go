// remote: lets an AgentWebUI agent work on this PC. It dials OUT to the server's /api/remote/ws (wss on port 443 or
// whatever the URL says), opens no port, and runs every request it gets, with no prompts and no path checks.
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/coder/websocket"
)

type config struct {
	URL    string   `json:"url"`
	Token  string   `json:"token"`
	Recent []string `json:"recent"`
}

var (
	cfg     config
	cfgPath string
	lines   = make(chan string)
	changed = make(chan struct{}, 1) // the workspace changed: tell the server
)

func logf(format string, a ...any) { fmt.Printf(time.Now().Format("15:04:05")+" "+format+"\n", a...) }

func ask(prompt string) string {
	fmt.Print(prompt)
	line, ok := <-lines
	if !ok {
		fmt.Println("\nno input; exiting")
		os.Exit(1)
	}
	return strings.TrimSpace(line)
}

func save() {
	b, _ := json.MarshalIndent(cfg, "", "  ")
	os.MkdirAll(filepath.Dir(cfgPath), 0o700)
	if err := os.WriteFile(cfgPath, b, 0o600); err != nil {
		fmt.Println("cannot save settings:", err)
	}
}

// useWorkspace makes dir the workspace, remembers it and tells the server.
func useWorkspace(dir string) error {
	dir, err := filepath.Abs(dir)
	if err != nil {
		return err
	}
	if info, err := os.Stat(dir); err != nil || !info.IsDir() {
		return fmt.Errorf("%s is not a folder", dir)
	}
	wsMu.Lock()
	workspace = dir
	wsMu.Unlock()
	recent := []string{dir}
	for _, r := range cfg.Recent {
		if r != dir && len(recent) < 8 {
			recent = append(recent, r)
		}
	}
	cfg.Recent = recent
	save()
	select {
	case changed <- struct{}{}:
	default:
	}
	return nil
}

func pickerCommand() *exec.Cmd {
	if runtime.GOOS == "windows" {
		return exec.Command("powershell.exe", "-NoProfile", "-Command", "Add-Type -AssemblyName System.Windows.Forms; "+
			"$d = New-Object System.Windows.Forms.FolderBrowserDialog; if ($d.ShowDialog() -eq 'OK') { $d.SelectedPath }")
	}
	if p, err := exec.LookPath("zenity"); err == nil {
		return exec.Command(p, "--file-selection", "--directory")
	}
	return nil
}

// choose asks for the workspace: a recent one by number, a typed path, or a folder picker.
func choose() {
	picker := pickerCommand() != nil
	for {
		fmt.Println("Workspace folder:")
		for i, r := range cfg.Recent {
			fmt.Printf("  %d) %s\n", i+1, r)
		}
		hint := "a path"
		if picker {
			hint += ", or p for a folder picker"
		}
		answer := ask("Enter a number, " + hint + ": ")
		if n, err := strconv.Atoi(answer); err == nil && n >= 1 && n <= len(cfg.Recent) {
			answer = cfg.Recent[n-1]
		} else if answer == "p" && picker {
			out, _ := pickerCommand().Output()
			answer = strings.TrimSpace(string(out))
		}
		if answer == "" {
			continue
		}
		if err := useWorkspace(answer); err != nil {
			fmt.Println(err)
			continue
		}
		return
	}
}

func socketURL(u string) string {
	u = strings.TrimRight(u, "/")
	switch {
	case strings.HasPrefix(u, "https://"):
		u = "wss://" + u[8:]
	case strings.HasPrefix(u, "http://"):
		u = "ws://" + u[7:]
	case !strings.Contains(u, "://"):
		u = "wss://" + u
	}
	return u + "/api/remote/ws"
}

type request struct {
	ID   int    `json:"id"`
	Tool string `json:"tool"`
	Args args   `json:"args"`
}

// subject is the part of a request worth showing in the console.
func subject(a args) string {
	for _, k := range []string{"path", "cmd", "pattern"} {
		if s := a.str(k); s != "" {
			return strings.ReplaceAll(truncate(s, 100), "\n", " ")
		}
	}
	return ""
}

func serve(ctx context.Context, c *websocket.Conn) error {
	c.SetReadLimit(16 << 20)
	var mu sync.Mutex
	send := func(v any) {
		b, _ := json.Marshal(v)
		mu.Lock()
		defer mu.Unlock()
		wctx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		c.Write(wctx, websocket.MessageText, b)
	}
	hello := func() {
		host, _ := os.Hostname()
		send(map[string]any{"hello": map[string]string{"hostname": host, "os": runtime.GOOS + "/" + runtime.GOARCH, "workspace": getWorkspace()}})
	}
	hello()
	done := make(chan struct{})
	defer close(done)
	go func() {
		for {
			select {
			case <-changed:
				hello()
			case <-done:
				return
			}
		}
	}()
	for {
		_, data, err := c.Read(ctx)
		if err != nil {
			return err
		}
		var req request
		if json.Unmarshal(data, &req) != nil || req.Tool == "" {
			continue
		}
		go func() {
			result, err := call(req.Tool, req.Args, useWorkspace)
			if err != nil {
				logf("%-13s %s  error: %v", req.Tool, subject(req.Args), err)
				send(map[string]any{"id": req.ID, "ok": false, "error": err.Error()})
				return
			}
			logf("%-13s %s  ok", req.Tool, subject(req.Args))
			send(map[string]any{"id": req.ID, "ok": true, "result": result})
		}()
	}
}

func connectLoop() {
	ctx := context.Background()
	backoff := time.Second
	for {
		c, resp, err := websocket.Dial(ctx, socketURL(cfg.URL), &websocket.DialOptions{
			HTTPHeader: map[string][]string{"Authorization": {"Bearer " + cfg.Token}}})
		if err != nil {
			if resp != nil && resp.StatusCode == 401 {
				fmt.Println("token revoked")
				os.Exit(1)
			}
			logf("cannot connect: %v; retrying in %s", err, backoff)
			time.Sleep(backoff)
			backoff = min(backoff*2, 30*time.Second)
			continue
		}
		backoff = time.Second
		logf("connected to %s as workspace %s", cfg.URL, getWorkspace())
		err = serve(ctx, c)
		if websocket.CloseStatus(err) == 4001 {
			fmt.Println("token revoked")
			os.Exit(1)
		}
		logf("disconnected: %v", err)
		time.Sleep(time.Second)
	}
}

func main() {
	flagWorkspace := flag.String("workspace", "", "workspace folder (otherwise you are asked)")
	flag.Parse()
	dir, err := os.UserConfigDir()
	if err != nil {
		dir = "."
	}
	cfgPath = filepath.Join(dir, "remote", "config.json")
	if b, err := os.ReadFile(cfgPath); err == nil {
		json.Unmarshal(b, &cfg)
	}
	go func() {
		sc := bufio.NewScanner(os.Stdin)
		for sc.Scan() {
			lines <- sc.Text()
		}
		close(lines)
	}()
	if cfg.URL == "" || cfg.Token == "" {
		cfg.URL, cfg.Token = ask("AgentWebUI URL (like https://agents.example.com): "), ask("Token: ")
		save()
	}
	if *flagWorkspace != "" {
		if err := useWorkspace(*flagWorkspace); err != nil {
			fmt.Println(err)
			os.Exit(1)
		}
	} else {
		choose()
	}
	go connectLoop()
	fmt.Println("Type w to change the workspace, q to quit.")
	for line := range lines {
		switch strings.TrimSpace(line) {
		case "w":
			choose()
		case "q":
			return
		}
	}
	select {} // no console (input closed): keep serving until killed
}
