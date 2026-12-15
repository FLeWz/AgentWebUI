# remote

Lets an AgentWebUI agent work on this PC. It dials OUT to your AgentWebUI address; no port opens, nothing to forward.
It runs every request it gets (read, write, edit, search, run commands) with no prompts and no path checks, so use
it only on a PC you want the agent to control.

1. In AgentWebUI open Remote connection (in the sidebar), create a token and download `remote.exe` or `remote`.
2. Run it. First time it asks for the AgentWebUI address and the token, and saves them in `%APPDATA%\remote\` or
   `~/.config/remote/`.
3. Pick the workspace folder: `--workspace DIR`, or a recent one by number, a typed path, or `p` for a folder
   picker (Windows, or Linux with `zenity`). Relative paths from the agent resolve against it.
4. In the console, `w` changes the workspace and `q` quits. Start a NEW agent chat and pick this PC as the *Source* in its folder picker.

It reconnects by itself, and prints `token revoked` and exits when you revoke the token. HTTPS proxies come from
`HTTPS_PROXY`/`HTTP_PROXY` (Windows system proxy settings are not read).

Build (Go, static, no CGO): `CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o dist/remote .` and the same with
`GOOS=windows` for `dist/remote.exe`. Check: `pytest tests/test_remote.py` drives the Linux binary.
