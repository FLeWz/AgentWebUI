//go:build !windows

package main

import (
	"os/exec"
	"syscall"
)

// own puts the command in its own process group and kills the group on timeout.
func own(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error { return syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL) }
}
