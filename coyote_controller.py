#!/usr/bin/env python3

# Made with love by Anibble https://github.com/the033003
# Use within your own systems responsibly

import asyncio
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import termios
import time
import tty
from typing import Optional


# ============================================================
# Coyote configuration
# ============================================================

COYOTE_BIND = "0.0.0.0"
COYOTE_PORT = 1234 # Controller Port

COYOTE_TOKEN = "CHANGE_ME" # Generate a random string and use it both here and in the agent


# ============================================================
# Protocol
# ============================================================

async def send_message(writer, message):
    data = json.dumps(message, separators=(",", ":")).encode("utf-8")
    writer.write(len(data).to_bytes(4, "big") + data)
    await writer.drain()


async def recv_message(reader):
    header = await reader.readexactly(4)
    length = int.from_bytes(header, "big")
    if length > 1024 * 1024:
        raise ValueError("message too large")
    data = await reader.readexactly(length)
    return json.loads(data.decode("utf-8"))


def token_matches(candidate):
    return hmac.compare_digest(
        hashlib.sha256(candidate.encode()).digest(),
        hashlib.sha256(COYOTE_TOKEN.encode()).digest(),
    )


# ============================================================
# Client / session state
# ============================================================

class Client:
    def __init__(self, reader, writer, machine_id, peer):
        self.reader = reader
        self.writer = writer
        self.machine_id = machine_id
        self.peer = peer                    # (ip, port)
        self.connected_at = time.time()
        self.lock = asyncio.Lock()
        self.cwd = "~"

    @property
    def ip(self):
        return self.peer[0] if self.peer else "?"

    @property
    def age(self):
        return int(time.time() - self.connected_at)


# All connected agents
clients: dict[str, Client] = {}          # key = unique id we assign
selected_id: Optional[str] = None        # currently selected client key
_next_id = 1


def _make_client_key(machine_id: str) -> str:
    """Generate a stable-ish unique key for this connection."""
    global _next_id
    key = f"{machine_id}-{_next_id}"
    _next_id += 1
    return key


def get_selected() -> Optional[Client]:
    if selected_id and selected_id in clients:
        return clients[selected_id]
    return None


def list_clients_sorted():
    """Return clients as a stable list sorted by connection time."""
    return sorted(clients.values(), key=lambda c: c.connected_at)


# ============================================================
# Connection handling
# ============================================================

async def handle_connection(reader, writer):
    global selected_id

    peer = writer.get_extra_info("peername")
    client = None
    client_key = None

    try:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "TCP_KEEPIDLE"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
            if hasattr(socket, "TCP_KEEPINTVL"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
            if hasattr(socket, "TCP_KEEPCNT"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)

        hello = await recv_message(reader)

        if hello.get("type") != "hello":
            await send_message(writer, {"ok": False, "error": "expected hello"})
            return

        token = str(hello.get("token", ""))
        if not token_matches(token):
            print(f"\n[!] Authentication failure from {peer}")
            await send_message(writer, {"ok": False, "error": "authentication failed"})
            return

        machine_id = str(hello.get("machine_id", "unknown"))
        client_key = _make_client_key(machine_id)
        client = Client(reader, writer, machine_id, peer)
        clients[client_key] = client

        # Auto-select if nothing is selected
        if selected_id is None or selected_id not in clients:
            selected_id = client_key

        await send_message(writer, {
            "type": "hello_ok",
            "ok": True,
            "server": socket.gethostname(),
        })

        print(f"\n[+] Coyote connected: {machine_id} ({peer[0]})  [{client_key}]")
        if selected_id == client_key:
            print(f"    (auto-selected)")

        await writer.wait_closed()

    except (
        ConnectionError,
        asyncio.IncompleteReadError,
        ValueError,
        json.JSONDecodeError,
    ) as exc:
        if str(exc) != "message too large":
            print(f"\n[!] Connection error from {peer}: {exc}")

    finally:
        if client_key and client_key in clients:
            del clients[client_key]
            print(f"\n[-] Coyote disconnected: {client.machine_id if client else client_key}")

            # If we just lost the selected one, pick another or clear
            if selected_id == client_key:
                remaining = list_clients_sorted()
                if remaining:
                    # find the key for the oldest remaining
                    for k, c in clients.items():
                        if c is remaining[0]:
                            selected_id = k
                            print(f"    → auto-switched to {c.machine_id}")
                            break
                else:
                    selected_id = None

        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


# ============================================================
# Requests
# ============================================================

async def request(client: Client, operation: str, **arguments):
    request_id = secrets.token_hex(8)
    async with client.lock:
        await send_message(client.writer, {
            "type": "request",
            "request_id": request_id,
            "op": operation,
            **arguments,
        })
        while True:
            response = await recv_message(client.reader)
            if response.get("request_id") == request_id:
                return response


def print_response(response):
    if not response.get("ok"):
        print("error:", response.get("error", "unknown error"))
        result = response.get("result")
        if isinstance(result, dict):
            for key, value in result.items():
                if key not in ("ok",):
                    print(f"  {key}: {value}")
        return

    result = response.get("result")
    if isinstance(result, dict):
        if "message" in result:
            print()
            print(result.get("message", ""))
            print()
            for key in ("scope", "install_path", "unit_path"):
                if key in result:
                    print(f"  {key}: {result[key]}")
            if result.get("results"):
                print("  results:")
                for r in result["results"]:
                    print(f"    + {r}")
            if result.get("errors"):
                print("  errors:")
                for e in result["errors"]:
                    print(f"    ! {e}")
            print()
        else:
            for key, value in result.items():
                print(f"{key}: {value}")
    elif result is not None:
        print(result)



# ============================================================
# File transfer
# ============================================================

def _sha256_local(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            block = f.read(1024 * 1024)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def _fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024
    return f"{n:.1f}TB"


async def cmd_download(client: Client, remote_path: str, local_path: str | None):
    # 1. metadata
    meta_resp = await request(client, "download_meta", path=remote_path)
    if not meta_resp.get("ok"):
        print_response(meta_resp)
        return

    meta = meta_resp["result"]
    size = meta["size"]
    remote_sha = meta["sha256"]
    resolved = meta["path"]
    chunk_size = meta.get("chunk_size", 512 * 1024)

    if local_path is None:
        local_path = Path(resolved).name
    local = Path(local_path).expanduser()

    print(f"[*] Downloading {resolved}")
    print(f"    size  {_fmt_size(size)}  sha256 {remote_sha[:16]}…")
    print(f"    → {local}")

    local.parent.mkdir(parents=True, exist_ok=True)

    offset = 0
    h = hashlib.sha256()

    try:
        with local.open("wb") as out:
            while offset < size:
                chunk_resp = await request(
                    client, "download_chunk",
                    path=resolved, offset=offset,
                )
                if not chunk_resp.get("ok"):
                    print_response(chunk_resp)
                    return

                result = chunk_resp["result"]
                raw = base64.b64decode(result["data"])
                out.write(raw)
                h.update(raw)
                offset += len(raw)

                pct = (offset / size * 100) if size else 100
                print(
                    f"\r    {pct:5.1f}%  {_fmt_size(offset)} / {_fmt_size(size)}",
                    end="", flush=True,
                )

                if result.get("done") or len(raw) == 0:
                    break
        print()

        local_sha = h.hexdigest()
        if local_sha != remote_sha:
            print(f"[!] sha256 mismatch!\n    remote {remote_sha}\n    local  {local_sha}")
            return

        print(f"[+] Download complete → {local.resolve()}")
        print(f"    sha256 {local_sha}")

    except Exception as e:
        print(f"\n[!] Download failed: {e}")


async def cmd_upload(client: Client, local_path: str, remote_path: str | None):
    local = Path(local_path).expanduser()
    if not local.is_file():
        print(f"error: not a file: {local}")
        return

    size = local.stat().st_size
    local_sha = _sha256_local(local)

    if remote_path is None:
        remote_path = f"/tmp/{local.name}"

    print(f"[*] Uploading {local}")
    print(f"    size  {_fmt_size(size)}  sha256 {local_sha[:16]}…")
    print(f"    → {remote_path}")

    begin = await request(
        client, "upload_begin",
        path=remote_path, size=size, sha256=local_sha,
    )
    if not begin.get("ok"):
        print_response(begin)
        return

    remote_resolved = begin["result"]["path"]
    offset = 0
    chunk_size = 512 * 1024

    try:
        with local.open("rb") as f:
            while offset < size:
                data = f.read(chunk_size)
                if not data:
                    break
                b64 = base64.b64encode(data).decode("ascii")
                resp = await request(
                    client, "upload_chunk",
                    path=remote_resolved,
                    offset=offset,
                    data=b64,
                )
                if not resp.get("ok"):
                    print()
                    print_response(resp)
                    return

                offset += len(data)
                pct = (offset / size * 100) if size else 100
                print(
                    f"\r    {pct:5.1f}%  {_fmt_size(offset)} / {_fmt_size(size)}",
                    end="", flush=True,
                )
        print()

        end = await request(
            client, "upload_end",
            path=remote_resolved, size=size, sha256=local_sha,
        )
        if not end.get("ok"):
            print_response(end)
            return

        print(f"[+] Upload complete → {remote_resolved}")
        print(f"    sha256 {local_sha}")

    except Exception as e:
        print(f"\n[!] Upload failed: {e}")


# ============================================================
# Interactive PTY shell
# ============================================================

async def interactive_shell(client: Client):
    print()
    print("╔════════════════════════════════════════════╗")
    print("║       COYOTE INTERACTIVE SHELL (PTY)       ║")
    print(f"║  Target: {client.machine_id:<33} ║")
    print("║  Exit remote shell normally or Ctrl-]      ║")
    print("╚════════════════════════════════════════════╝")
    print()

    stdin_fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(stdin_fd)

    try:
        tty.setraw(stdin_fd)

        request_id = secrets.token_hex(8)
        await send_message(client.writer, {
            "type": "request",
            "request_id": request_id,
            "op": "shell_start",
        })

        while True:
            msg = await recv_message(client.reader)
            if msg.get("request_id") == request_id:
                if not msg.get("ok"):
                    print("Failed to start remote shell:", msg.get("error"))
                    return
                break

        ready = await recv_message(client.reader)
        if ready.get("type") != "shell_ready":
            print("Unexpected response while starting shell:", ready)
            return

        try:
            cols, rows = os.get_terminal_size()
        except Exception:
            cols, rows = 80, 24
        await send_message(client.writer, {
            "type": "shell_resize",
            "rows": rows,
            "cols": cols,
        })

        loop = asyncio.get_running_loop()
        stop = asyncio.Event()

        async def network_to_stdout():
            try:
                while not stop.is_set():
                    msg = await recv_message(client.reader)
                    mtype = msg.get("type")
                    if mtype == "shell_out":
                        data = msg.get("data", "")
                        sys.stdout.write(data)
                        sys.stdout.flush()
                    elif mtype == "shell_exit":
                        break
            except Exception:
                pass
            finally:
                stop.set()

        async def stdin_to_network():
            try:
                while not stop.is_set():
                    data = await loop.run_in_executor(
                        None, lambda: os.read(stdin_fd, 1024)
                    )
                    if not data:
                        break
                    if b"\x1d" in data:          # Ctrl-]
                        break
                    text = data.decode("latin-1", errors="replace")
                    await send_message(client.writer, {
                        "type": "shell_in",
                        "data": text,
                    })
            except Exception:
                pass
            finally:
                stop.set()

        net_task = asyncio.create_task(network_to_stdout())
        stdin_task = asyncio.create_task(stdin_to_network())

        await stop.wait()

        try:
            await send_message(client.writer, {"type": "shell_exit"})
        except Exception:
            pass

        for t in (net_task, stdin_task):
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

    finally:
        termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_settings)
        print()
        print("[*] Dropped interactive shell. Back to controller.")
        print()


# ============================================================
# Helpers for multi-target
# ============================================================

def require_selected() -> Optional[Client]:
    client = get_selected()
    if client is None:
        if not clients:
            print("No agents connected.")
        else:
            print("No agent selected. Use 'list' then 'use <n>' or 'use <name>'.")
        return None
    return client


def resolve_target(token: str) -> Optional[Client]:
    """Resolve a user-supplied token (number, machine_id, or key) to a Client."""
    token = token.strip()
    if not token:
        return None

    ordered = list_clients_sorted()

    # numeric index (1-based)
    if token.isdigit():
        idx = int(token) - 1
        if 0 <= idx < len(ordered):
            return ordered[idx]
        return None

    # exact machine_id or key
    for c in ordered:
        if c.machine_id == token:
            return c
    for k, c in clients.items():
        if k == token or k.startswith(token):
            return c

    # partial machine_id match
    matches = [c for c in ordered if token.lower() in c.machine_id.lower()]
    if len(matches) == 1:
        return matches[0]

    return None


def print_status():
    ordered = list_clients_sorted()
    if not ordered:
        print()
        print("No agents connected.")
        print()
        return

    print()
    print(f"{'#':<4} {'MACHINE':<22} {'IP':<16} {'AGE':<8} {'KEY'}")
    print("-" * 70)
    for i, c in enumerate(ordered, 1):
        marker = " ←" if get_selected() is c else ""
        age = f"{c.age}s"
        print(f"{i:<4} {c.machine_id:<22} {c.ip:<16} {age:<8} {list(clients.keys())[list(clients.values()).index(c)]}{marker}")
    print()
    sel = get_selected()
    if sel:
        print(f"Selected: {sel.machine_id} ({sel.ip})")
    else:
        print("Selected: (none)")
    print()


# ============================================================
# CLI
# ============================================================

async def cli():
    global selected_id

    print()
    print("================================")
    print("        COYOTE CONTROLLER")
    print("================================")
    print()
    print(f"Listening on {COYOTE_BIND}:{COYOTE_PORT}")
    print("Type 'help' for commands.")
    print()

    while True:
        sel = get_selected()
        prompt = "coyote> "
        if sel:
            prompt = f"coyote[{sel.machine_id}]> "

        try:
            line = await asyncio.to_thread(input, prompt)
        except (EOFError, KeyboardInterrupt):
            print()
            print("[*] Controller shutting down...")
            for c in list(clients.values()):
                try:
                    c.writer.close()
                except Exception:
                    pass
            return

        line = line.strip()
        if not line:
            continue

        # ----- meta / multi-target commands -----
        if line in {"exit", "quit"}:
            print("[*] Controller shutting down...")
            for c in list(clients.values()):
                try:
                    c.writer.close()
                except Exception:
                    pass
            return

        if line in {"help", "?"}:
            print()
            print("  list / ls / status     Show all connected agents")
            print("  use <n|name>           Select target agent")
            print("  use                    Show current selection")
            print()
            print("  system                 Remote system info")
            print("  ping                   Test connection")
            print("  shell                  Interactive PTY shell")
            print("  download <remote> [local]  Pull file from agent")
            print("  upload <local> [remote]    Push file to agent")
            print("  persist                Install persistent service")
            print("  unpersist              Remove persistent service")
            print()
            print("  beep / alarm / success / notify")
            print("  speak <text>           Text-to-speech")
            print()
            print("  shutdown-agent         Stop the selected agent process")
            print("  nuke                   Shutdown ALL connected agents")
            print("  help                   This help")
            print("  exit                   Exit controller")
            print()
            continue

        if line in {"list", "ls", "status"}:
            print_status()
            continue

        if line == "use":
            sel = get_selected()
            if sel:
                print(f"Currently selected: {sel.machine_id} ({sel.ip})")
            else:
                print("Nothing selected.")
            continue

        if line.startswith("use "):
            token = line[4:].strip()
            target = resolve_target(token)
            if target is None:
                print(f"No agent matches '{token}'. Try 'list'.")
                continue
            # find the key
            for k, c in clients.items():
                if c is target:
                    selected_id = k
                    break
            print(f"[*] Selected: {target.machine_id} ({target.ip})")
            continue

        if line == "nuke":
            if not clients:
                print("No agents connected.")
                continue
            targets = list(clients.items())  # (key, client)
            print(f"[*] Nuking {len(targets)} agent(s)...")
            for key, c in targets:
                try:
                    print(f"  → shutdown {c.machine_id} ({c.ip})")
                    await request(c, "shutdown")
                except Exception as e:
                    print(f"  ! {c.machine_id}: {e}")
                # Drop immediately either way
                clients.pop(key, None)
                try:
                    c.writer.close()
                except Exception:
                    pass
            if selected_id not in clients:
                selected_id = next(iter(clients), None)
            print("[*] Nuke complete.")
            continue

        # ----- commands that need a selected client -----
        client = require_selected()
        if client is None:
            continue

        try:
            if line == "system":
                response = await request(client, "system")
                print_response(response)

            elif line == "ping":
                response = await request(client, "ping")
                print_response(response)

            elif line == "shell":
                await interactive_shell(client)

            elif line.startswith("download ") or line == "download":
                parts = line.split(None, 2)
                if len(parts) < 2:
                    print("usage: download <remote-path> [local-path]")
                    continue
                remote = parts[1]
                local = parts[2] if len(parts) > 2 else None
                await cmd_download(client, remote, local)

            elif line.startswith("upload ") or line == "upload":
                parts = line.split(None, 2)
                if len(parts) < 2:
                    print("usage: upload <local-path> [remote-path]")
                    continue
                local = parts[1]
                remote = parts[2] if len(parts) > 2 else None
                await cmd_upload(client, local, remote)

            elif line == "persist":
                print(f"[*] Installing persistence on {client.machine_id}...")
                response = await request(client, "persist")
                print_response(response)

            elif line in {"unpersist", "remove-persist"}:
                print(f"[*] Removing persistence on {client.machine_id}...")
                response = await request(client, "unpersist")
                print_response(response)

            elif line in {"beep", "bell"}:
                response = await request(client, "sound", kind="beep")
                print_response(response)

            elif line in {"alarm", "alert"}:
                response = await request(client, "sound", kind="alarm")
                print_response(response)

            elif line in {"success", "ok"}:
                response = await request(client, "sound", kind="success")
                print_response(response)

            elif line == "notify":
                response = await request(client, "sound", kind="notify")
                print_response(response)

            elif line.startswith("speak "):
                text = line[6:].strip()
                if not text:
                    print("usage: speak <text>")
                    continue
                response = await request(client, "speak", text=text)
                print_response(response)

            elif line == "shutdown-agent":
                print(f"[*] Sending shutdown to {client.machine_id}...")
                response = await request(client, "shutdown")
                print_response(response)
                # Agent will close the connection; the connection handler
                # cleans up the client entry. No reconnect will happen
                # because the agent process itself exits.

            else:
                print("Unknown command. Type 'help'.")

        except (
            ConnectionError,
            asyncio.IncompleteReadError,
            ValueError,
            OSError,
        ):
            print(f"Agent {client.machine_id} disconnected.")
            # the handle_connection finally block will clean up the dict


# ============================================================
# Main
# ============================================================

async def main():
    server = await asyncio.start_server(
        handle_connection, COYOTE_BIND, COYOTE_PORT,
    )
    print(f"Coyote listening on {COYOTE_BIND}:{COYOTE_PORT}")

    # cli() runs until user exits / Ctrl-C.
    # When it returns, the async-with closes the server cleanly.
    async with server:
        await cli()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[*] Controller interrupted. Bye.")
