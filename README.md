# Coyote

Made with Grok

A lightweight remote administration tool for systems you own or have explicit permission to manage.

Built as a personal systems / cybersecurity learning project. Multi-host control, interactive shell, file transfer, and optional persistence — all over a simple authenticated reverse connection.

> **For authorized use only.** Do not run the agent on machines you do not own or do not have permission to administer.

---

## Features

- **Multi-host controller** — manage multiple agents from one CLI, switch targets with `use`
- **Interactive PTY shell** — real terminal (nano, vim, top, etc. work)
- **File transfer** — `upload` / `download` with SHA-256 verification and progress
- **Persistence** — optional systemd user/system service (`persist` / `unpersist`)
- **Sounds / TTS** — simple attention helpers (`beep`, `alarm`, `speak`, …)
- **Clean shutdown** — `shutdown-agent` or `nuke` (all agents)

---

## Layout

| File | Role |
|------|------|
| `coyote_controller.py` | Listener + CLI (run on your admin machine) |
| `coyoteag.py` | Agent (runs on the managed machine, connects out) |

---
<img width="456" height="557" alt="image" src="https://github.com/user-attachments/assets/3edfd00a-8f9b-4a50-ad58-3027a6f447f9" />

---

## Quick start

1. Set the same token in both files (`COYOTE_TOKEN`).
2. Set `COYOTE_SERVER_HOST` in the agent to your controller’s reachable IP.
3. Start the controller:
```bash
python3 coyote_controller.py
```

4. Start the agent on the target:
```bash
python3 coyoteag.py
```

5. Issue commands from the controller:
- coyote> list
- coyote> use 1
- coyote[hostname]> system
- coyote[hostname]> shell
- username[cwd]> whoami
- coyote[hostname]> download /etc/os-release
- coyote[hostname]> upload ./notes.txt /tmp/notes.txt

---
