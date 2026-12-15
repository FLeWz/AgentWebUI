//go:build windows

package main

import (
	"os/exec"
	"strconv"
)

// own kills the whole process tree on timeout (taskkill /T), not only PowerShell.
func own(cmd *exec.Cmd) {
	cmd.Cancel = func() error {
		return exec.Command("taskkill", "/T", "/F", "/PID", strconv.Itoa(cmd.Process.Pid)).Run()
	}
}
