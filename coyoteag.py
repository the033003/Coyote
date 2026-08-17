#!/usr/bin/env python3

# Made with love by Anibble https://github.com/the033003
# Use within your own systems responsibly

import asyncio
import hashlib
import json
import os
import platform
import pty
import shutil
import signal
import socket
import struct
import subprocess
import sys
import termios
import time
import fcntl
from pathlib import Path


# ============================================================
# Coyote configuration
# ============================================================

COYOTE_SERVER_HOST = "127.0.0.1" # Controller IP
COYOTE_SERVER_PORT = 1234 # Controller Port

COYOTE_TOKEN = "CHANGE_ME" # Generate a random string and use it both here and in the controller

COYOTE_MACHINE_ID = socket.gethostname()

RECONNECT_DELAY = 5


# ============================================================
# Protocol
# ============================================================

async def send_message(writer, message):
    data = json.dumps(
        message,
        separators=(",", ":"),
    ).encode("utf-8")
    writer.write(len(data).to_bytes(4, "big") + data)
    await writer.drain()


async def recv_message(reader):
    header = await reader.readexactly(4)
    length = int.from_bytes(header, "big")
    if length > 1024 * 1024:
        raise ValueError("message too large")
    data = await reader.readexactly(length)
    return json.loads(data.decode("utf-8"))


# ============================================================
# System information
# ============================================================

def system_info():
    return {
        "machine": COYOTE_MACHINE_ID,
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "kernel": platform.release(),
        "architecture": platform.machine(),
        "python": platform.python_version(),
        "user": (
            os.environ.get("USER")
            or os.environ.get("USERNAME")
            or "unknown"
        ),
        "pid": os.getpid(),
        "uptime_seconds": int(time.monotonic()),
        "cwd": os.getcwd(),
    }


# ============================================================
# Stateful non-interactive shell
# ============================================================

_shell_state = {
    "cwd": os.path.expanduser("~"),
    "env": os.environ.copy(),
}


def run_shell(cmd: str) -> dict:
    global _shell_state
    cwd = _shell_state["cwd"]
    env = _shell_state["env"]

    stripped = cmd.strip()
    if stripped.startswith("cd ") or stripped == "cd":
        target = stripped[2:].strip() or os.path.expanduser("~")
        if target.startswith("~"):
            target = os.path.expanduser(target)
        new_cwd = os.path.normpath(
            target if os.path.isabs(target) else os.path.join(cwd, target)
        )
        if os.path.isdir(new_cwd):
            _shell_state["cwd"] = new_cwd
            return {"stdout": "", "stderr": "", "returncode": 0, "cwd": new_cwd}
        return {
            "stdout": "",
            "stderr": f"cd: no such directory: {target}\n",
            "returncode": 1,
            "cwd": cwd,
        }

    if stripped.startswith("export ") and "=" in stripped:
        try:
            _, assignment = stripped.split(" ", 1)
            key, value = assignment.split("=", 1)
            _shell_state["env"][key.strip()] = value.strip().strip("'\"")
            return {"stdout": "", "stderr": "", "returncode": 0, "cwd": cwd}
        except Exception:
            pass

    try:
        proc = subprocess.run(
            cmd, shell=True, capture_output=True, text=True,
            timeout=180, cwd=cwd, env=env,
        )
        return {
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "returncode": proc.returncode,
            "cwd": _shell_state["cwd"],
        }
    except subprocess.TimeoutExpired:
        return {
            "stdout": "",
            "stderr": "command timed out after 180s\n",
            "returncode": -1,
            "cwd": cwd,
        }
    except Exception as exc:
        return {
            "stdout": "",
            "stderr": f"{exc}\n",
            "returncode": -1,
            "cwd": cwd,
        }


# ============================================================
# Interactive PTY shell  (no os.fork – avoids the warning)
# ============================================================

async def interactive_shell_session(reader, writer):
    """
    Full interactive shell using a real PTY.
    Uses asyncio.create_subprocess_exec so we never call os.fork()
    from a multi-threaded process.
    """
    loop = asyncio.get_running_loop()

    master_fd, slave_fd = pty.openpty()

    # Reasonable default size
    try:
        winsize = struct.pack("HHHH", 24, 80, 0, 0)
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
    except Exception:
        pass

    # Make master non-blocking
    flags = fcntl.fcntl(master_fd, fcntl.F_GETFL)
    fcntl.fcntl(master_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

    env = os.environ.copy()
    env["TERM"] = "xterm-256color"
    env["COLUMNS"] = "80"
    env["LINES"] = "24"

    try:
        proc = await asyncio.create_subprocess_exec(
            "bash", "-i",
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            start_new_session=True,
            env=env,
            cwd=os.path.expanduser("~"),
            close_fds=True,
        )
    except Exception as e:
        os.close(master_fd)
        os.close(slave_fd)
        await send_message(writer, {
            "type": "shell_exit",
            "error": f"failed to spawn shell: {e}",
        })
        return

    # Parent no longer needs the slave
    os.close(slave_fd)

    await send_message(writer, {"type": "shell_ready", "ok": True})

    # ---------- PTY → network ----------
    async def pty_to_network():
        try:
            while True:
                try:
                    # Wait until the fd is readable
                    fut = loop.create_future()

                    def _on_readable():
                        if not fut.done():
                            fut.set_result(None)

                    loop.add_reader(master_fd, _on_readable)
                    try:
                        await fut
                    finally:
                        loop.remove_reader(master_fd)

                    data = os.read(master_fd, 8192)
                    if not data:
                        break

                    await send_message(writer, {
                        "type": "shell_out",
                        "data": data.decode("latin-1", errors="replace"),
                    })
                except OSError:
                    break
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    # ---------- network → PTY ----------
    async def network_to_pty():
        try:
            while True:
                msg = await recv_message(reader)
                mtype = msg.get("type")

                if mtype == "shell_exit":
                    break

                if mtype == "shell_in":
                    data = msg.get("data", "")
                    if data:
                        try:
                            os.write(
                                master_fd,
                                data.encode("latin-1", errors="replace"),
                            )
                        except OSError:
                            break

                elif mtype == "shell_resize":
                    rows = int(msg.get("rows", 24))
                    cols = int(msg.get("cols", 80))
                    try:
                        winsize = struct.pack("HHHH", rows, cols, 0, 0)
                        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
                        # bash / apps listening for SIGWINCH
                        if proc.pid:
                            try:
                                os.kill(proc.pid, signal.SIGWINCH)
                            except ProcessLookupError:
                                pass
                    except Exception:
                        pass
        except (ConnectionError, asyncio.IncompleteReadError, ValueError, OSError):
            pass
        except asyncio.CancelledError:
            pass

    pty_task = asyncio.create_task(pty_to_network())
    net_task = asyncio.create_task(network_to_pty())

    # Also watch the process itself
    async def wait_proc():
        try:
            await proc.wait()
        except Exception:
            pass

    proc_task = asyncio.create_task(wait_proc())

    # Wait until any side finishes
    done, pending = await asyncio.wait(
        [pty_task, net_task, proc_task],
        return_when=asyncio.FIRST_COMPLETED,
    )

    for t in pending:
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass

    # Clean up
    try:
        await send_message(writer, {"type": "shell_exit"})
    except Exception:
        pass

    try:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except Exception:
                proc.kill()
    except Exception:
        pass

    try:
        os.close(master_fd)
    except Exception:
        pass


# ============================================================
# Sounds (works as root and as normal user, no desktop toast)
# ============================================================

def _get_desktop_user():
    """Find the real logged-in desktop user when we are root."""
    # Most common when launched with sudo
    for key in ("SUDO_USER", "PKEXEC_UID", "USER"):
        val = os.environ.get(key)
        if val and val not in ("root", "0"):
            if key == "PKEXEC_UID":
                try:
                    import pwd
                    return pwd.getpwuid(int(val)).pw_name
                except Exception:
                    continue
            return val

    # Fallback: first non-root user with an active session
    try:
        out = subprocess.check_output(
            ["loginctl", "list-sessions", "--no-legend"],
            text=True, timeout=3,
        )
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 3:
                user = parts[2]
                if user != "root":
                    return user
    except Exception:
        pass

    return None


def _pulse_env_for_user(user: str) -> dict:
    """Build an environment that can talk to the user's PulseAudio/PipeWire."""
    env = os.environ.copy()
    try:
        import pwd
        uid = pwd.getpwnam(user).pw_uid
        runtime = f"/run/user/{uid}"
        env["XDG_RUNTIME_DIR"] = runtime
        env["PULSE_RUNTIME_PATH"] = f"{runtime}/pulse"
        env["PULSE_SERVER"] = f"unix:{runtime}/pulse/native"
        # some setups also need this
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime}/bus"
    except Exception:
        pass
    return env


def _try_cmd(cmd_list, timeout=8, env=None, user=None) -> bool:
    """Try a command, optionally as another user or with a custom env."""
    try:
        if user and os.geteuid() == 0:
            # Prefer runuser / sudo -u so we inherit a clean user context
            full = ["runuser", "-u", user, "--"] + list(cmd_list)
            try:
                proc = subprocess.run(
                    full, capture_output=True, timeout=timeout, env=env,
                )
                if proc.returncode == 0:
                    return True
            except FileNotFoundError:
                pass
            # fallback to sudo -u
            full = ["sudo", "-u", user, "-H", "--"] + list(cmd_list)
            proc = subprocess.run(
                full, capture_output=True, timeout=timeout, env=env,
            )
            return proc.returncode == 0
        else:
            proc = subprocess.run(
                cmd_list, capture_output=True, timeout=timeout, env=env,
            )
            return proc.returncode == 0
    except Exception:
        return False


def play_sound(kind: str = "beep") -> dict:
    kind = (kind or "beep").lower().strip()
    is_root = os.geteuid() == 0
    desktop_user = _get_desktop_user() if is_root else None
    pulse_env = _pulse_env_for_user(desktop_user) if desktop_user else None

    def try_play(cmd, method_name):
        # 1. as the desktop user (best for Pulse/PipeWire)
        if desktop_user and _try_cmd(cmd, user=desktop_user, env=pulse_env):
            return {"ok": True, "method": method_name, "kind": kind, "as": desktop_user}
        # 2. as root but with the user's pulse env
        if is_root and pulse_env and _try_cmd(cmd, env=pulse_env):
            return {"ok": True, "method": method_name, "kind": kind, "as": "root+pulse"}
        # 3. plain attempt
        if _try_cmd(cmd):
            return {"ok": True, "method": method_name, "kind": kind}
        return None

    if kind in ("beep", "bell"):
        for path in (
            "/usr/share/sounds/freedesktop/stereo/message.oga",
            "/usr/share/sounds/freedesktop/stereo/bell.oga",
            "/usr/share/sounds/freedesktop/stereo/audio-volume-change.oga",
        ):
            r = try_play(["paplay", path], "paplay")
            if r:
                return r
        r = try_play(["beep", "-f", "880", "-l", "120"], "beep")
        if r:
            return r
        r = try_play(["aplay", "-q", "/usr/share/sounds/alsa/Front_Center.wav"], "aplay")
        if r:
            return r
        # last resort
        sys.stdout.write("\a")
        sys.stdout.flush()
        return {"ok": True, "method": "terminal-bell", "kind": kind}

    if kind in ("alarm", "alert", "warning"):
        for path in (
            "/usr/share/sounds/freedesktop/stereo/alarm-clock-elapsed.oga",
            "/usr/share/sounds/freedesktop/stereo/phone-incoming-call.oga",
            "/usr/share/sounds/freedesktop/stereo/suspend-error.oga",
        ):
            r = try_play(["paplay", path], "paplay")
            if r:
                return r
        r = try_play(["beep", "-f", "600", "-l", "250", "-r", "3"], "beep")
        if r:
            return r
        for _ in range(3):
            sys.stdout.write("\a")
            sys.stdout.flush()
            time.sleep(0.12)
        return {"ok": True, "method": "terminal-bell-x3", "kind": kind}

    if kind in ("success", "ok", "done"):
        for path in (
            "/usr/share/sounds/freedesktop/stereo/complete.oga",
            "/usr/share/sounds/freedesktop/stereo/message.oga",
        ):
            r = try_play(["paplay", path], "paplay")
            if r:
                return r
        r = try_play(["beep", "-f", "1200", "-l", "80", "-n", "-f", "1500", "-l", "120"], "beep")
        if r:
            return r
        sys.stdout.write("\a")
        sys.stdout.flush()
        return {"ok": True, "method": "terminal-bell", "kind": kind}

    if kind in ("notify", "notification"):
        for path in (
            "/usr/share/sounds/freedesktop/stereo/message-new-instant.oga",
            "/usr/share/sounds/freedesktop/stereo/message.oga",
        ):
            r = try_play(["paplay", path], "paplay")
            if r:
                return r
        r = try_play(["beep", "-f", "1000", "-l", "100"], "beep")
        if r:
            return r
        sys.stdout.write("\a")
        sys.stdout.flush()
        return {"ok": True, "method": "terminal-bell", "kind": kind}

    return {"ok": False, "error": f"unknown sound kind: {kind}"}


def speak(text: str) -> dict:
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "no text provided"}

    is_root = os.geteuid() == 0
    desktop_user = _get_desktop_user() if is_root else None
    pulse_env = _pulse_env_for_user(desktop_user) if desktop_user else None

    engines = [
        ["espeak-ng", text],
        ["espeak", text],
        ["festival", "--tts"],
        ["spd-say", text],
    ]

    for engine in engines:
        try:
            if desktop_user and is_root:
                # run TTS as the desktop user so audio reaches the session
                full = ["runuser", "-u", desktop_user, "--"] + engine
                try:
                    if engine[0] == "festival":
                        proc = subprocess.run(
                            full, input=text, text=True,
                            capture_output=True, timeout=30, env=pulse_env,
                        )
                    else:
                        proc = subprocess.run(
                            full, capture_output=True, timeout=30, env=pulse_env,
                        )
                    if proc.returncode == 0:
                        return {"ok": True, "engine": engine[0], "text": text, "as": desktop_user}
                except FileNotFoundError:
                    full = ["sudo", "-u", desktop_user, "-H", "--"] + engine
                    if engine[0] == "festival":
                        proc = subprocess.run(
                            full, input=text, text=True,
                            capture_output=True, timeout=30, env=pulse_env,
                        )
                    else:
                        proc = subprocess.run(
                            full, capture_output=True, timeout=30, env=pulse_env,
                        )
                    if proc.returncode == 0:
                        return {"ok": True, "engine": engine[0], "text": text, "as": desktop_user}

            # plain attempt
            if engine[0] == "festival":
                proc = subprocess.run(
                    engine, input=text, text=True,
                    capture_output=True, timeout=30, env=pulse_env,
                )
            else:
                proc = subprocess.run(
                    engine, capture_output=True, timeout=30, env=pulse_env,
                )
            if proc.returncode == 0:
                return {"ok": True, "engine": engine[0], "text": text}
        except Exception:
            continue

    return {
        "ok": False,
        "error": "no TTS engine found (tried espeak-ng, espeak, festival, spd-say)",
    }


# ============================================================
# Self-persistence
# ============================================================

def install_persistence() -> dict:
    results = []
    errors = []

    try:
        current_script = Path(__file__).resolve()
    except NameError:
        current_script = Path(sys.argv[0]).resolve()

    home = Path.home()
    user_install_dir = home / ".local" / "share" / "coyote"
    system_install_dir = Path("/opt/coyote")

    is_root = os.geteuid() == 0

    if is_root and os.access("/opt", os.W_OK):
        install_dir = system_install_dir
        service_scope = "system"
    else:
        install_dir = user_install_dir
        service_scope = "user"

    try:
        install_dir.mkdir(parents=True, exist_ok=True)
        target = install_dir / "coyoteag.py"
        shutil.copy2(current_script, target)
        os.chmod(target, 0o755)
        results.append(f"copied agent → {target}")
    except Exception as e:
        return {
            "ok": False,
            "error": f"failed to copy agent: {e}",
            "details": results,
        }

    python = sys.executable or "/usr/bin/python3"

    unit_content = f"""[Unit]
Description=Coyote remote agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={python} {target}
Restart=always
RestartSec=5
WorkingDirectory={home}
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy={'default.target' if service_scope == 'user' else 'multi-user.target'}
"""

    if service_scope == "user":
        unit_dir = home / ".config" / "systemd" / "user"
        unit_path = unit_dir / "coyote-agent.service"
        systemctl = ["systemctl", "--user"]
    else:
        unit_dir = Path("/etc/systemd/system")
        unit_path = unit_dir / "coyote-agent.service"
        systemctl = ["systemctl"]

    try:
        unit_dir.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(unit_content)
        results.append(f"wrote unit → {unit_path}")
    except Exception as e:
        errors.append(f"unit write failed: {e}")

    cmds = [
        systemctl + ["daemon-reload"],
        systemctl + ["enable", "--now", "coyote-agent.service"],
    ]

    for cmd in cmds:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if proc.returncode == 0:
                results.append(f"ok: {' '.join(cmd)}")
            else:
                errors.append(
                    f"{' '.join(cmd)} → {proc.stderr.strip() or proc.stdout.strip()}"
                )
        except Exception as e:
            errors.append(f"{' '.join(cmd)} exception: {e}")

    if service_scope == "user":
        try:
            user = os.environ.get("USER") or os.environ.get("USERNAME") or "unknown"
            proc = subprocess.run(
                ["loginctl", "enable-linger", user],
                capture_output=True, text=True, timeout=10,
            )
            if proc.returncode == 0:
                results.append(f"linger enabled for {user}")
            else:
                errors.append(
                    f"linger: {proc.stderr.strip() or 'needs root once or already set'}"
                )
        except Exception as e:
            errors.append(f"linger exception: {e}")

    if errors and "enable" in str(errors):
        try:
            cron_line = f"@reboot {python} {target} >/dev/null 2>&1"
            existing = subprocess.run(
                ["crontab", "-l"], capture_output=True, text=True,
            ).stdout
            if str(target) not in existing:
                new_cron = existing.rstrip() + "\n" + cron_line + "\n"
                proc = subprocess.run(
                    ["crontab", "-"], input=new_cron, text=True, capture_output=True,
                )
                if proc.returncode == 0:
                    results.append("crontab @reboot installed as fallback")
                else:
                    errors.append(f"crontab failed: {proc.stderr.strip()}")
        except Exception as e:
            errors.append(f"crontab exception: {e}")

    ok = len(errors) == 0 or any("ok: " in r for r in results)

    return {
        "ok": ok,
        "scope": service_scope,
        "install_path": str(target),
        "unit_path": str(unit_path),
        "results": results,
        "errors": errors if errors else None,
        "message": (
            "Persistence installed. Agent will survive reboots and crashes."
            if ok
            else "Partial success — check errors."
        ),
    }


def remove_persistence() -> dict:
    """
    Remove Coyote persistence (systemd unit + installed script + cron fallback).
    Reports clearly if nothing was installed.
    """
    results = []
    errors = []
    found_anything = False

    home = Path.home()
    user_install_dir = home / ".local" / "share" / "coyote"
    system_install_dir = Path("/opt/coyote")
    is_root = os.geteuid() == 0

    # Possible locations
    candidates = []

    # user scope
    user_unit = home / ".config" / "systemd" / "user" / "coyote-agent.service"
    user_script = user_install_dir / "coyoteag.py"
    candidates.append(("user", user_unit, user_script, ["systemctl", "--user"]))

    # system scope (only meaningful if we can touch it)
    system_unit = Path("/etc/systemd/system/coyote-agent.service")
    system_script = system_install_dir / "coyoteag.py"
    if is_root or os.access("/etc/systemd/system", os.W_OK):
        candidates.append(("system", system_unit, system_script, ["systemctl"]))

    for scope, unit_path, script_path, systemctl in candidates:
        unit_exists = unit_path.is_file()
        script_exists = script_path.is_file()

        if not unit_exists and not script_exists:
            continue

        found_anything = True
        results.append(f"found {scope} persistence")

        # stop + disable
        for action in (["stop", "coyote-agent.service"],
                       ["disable", "coyote-agent.service"]):
            try:
                proc = subprocess.run(
                    systemctl + action,
                    capture_output=True, text=True, timeout=15,
                )
                if proc.returncode == 0:
                    results.append(f"ok: {' '.join(systemctl + action)}")
                else:
                    # not fatal if it wasn't running/enabled
                    msg = (proc.stderr or proc.stdout or "").strip()
                    if msg:
                        errors.append(f"{' '.join(systemctl + action)}: {msg}")
            except Exception as e:
                errors.append(f"{' '.join(systemctl + action)} exception: {e}")

        try:
            subprocess.run(
                systemctl + ["daemon-reload"],
                capture_output=True, text=True, timeout=10,
            )
        except Exception:
            pass

        # remove unit file
        if unit_exists:
            try:
                unit_path.unlink()
                results.append(f"removed unit → {unit_path}")
            except Exception as e:
                errors.append(f"failed to remove unit {unit_path}: {e}")

        # remove installed script (and dir if empty)
        if script_exists:
            try:
                script_path.unlink()
                results.append(f"removed script → {script_path}")
                try:
                    script_path.parent.rmdir()  # only if empty
                    results.append(f"removed dir → {script_path.parent}")
                except OSError:
                    pass
            except Exception as e:
                errors.append(f"failed to remove script {script_path}: {e}")

    # cron fallback cleanup (both user and root crontabs)
    try:
        existing = subprocess.run(
            ["crontab", "-l"], capture_output=True, text=True,
        ).stdout
        if "coyoteag.py" in existing:
            found_anything = True
            lines = [
                ln for ln in existing.splitlines()
                if "coyoteag.py" not in ln
            ]
            new_cron = "\n".join(lines) + ("\n" if lines else "")
            proc = subprocess.run(
                ["crontab", "-"],
                input=new_cron, text=True, capture_output=True,
            )
            if proc.returncode == 0:
                results.append("removed coyote crontab @reboot entry")
            else:
                errors.append(f"crontab cleanup failed: {proc.stderr.strip()}")
    except Exception as e:
        errors.append(f"crontab check exception: {e}")

    if not found_anything:
        return {
            "ok": True,
            "removed": False,
            "message": "No persistence found.",
            "results": results,
            "errors": None,
        }

    ok = len(errors) == 0
    return {
        "ok": ok,
        "removed": True,
        "message": (
            "Persistence removed."
            if ok
            else "Persistence partially removed — check errors."
        ),
        "results": results,
        "errors": errors if errors else None,
    }



# ============================================================
# File transfer (chunked, base64, sha256 verified)
# ============================================================

CHUNK_SIZE = 512 * 1024  # 512 KiB raw → ~700 KiB base64, under 1 MiB limit


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            block = f.read(1024 * 1024)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def prepare_download(path_str: str) -> dict:
    """Open a file for download and return metadata + first state."""
    path = Path(path_str).expanduser()
    if not path.exists():
        return {"ok": False, "error": f"not found: {path}"}
    if not path.is_file():
        return {"ok": False, "error": f"not a file: {path}"}
    try:
        size = path.stat().st_size
        digest = _sha256_file(path)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {
        "ok": True,
        "path": str(path.resolve()),
        "size": size,
        "sha256": digest,
        "chunk_size": CHUNK_SIZE,
    }


def read_download_chunk(path_str: str, offset: int) -> dict:
    path = Path(path_str)
    try:
        with path.open("rb") as f:
            f.seek(offset)
            data = f.read(CHUNK_SIZE)
        import base64
        return {
            "ok": True,
            "offset": offset,
            "data": base64.b64encode(data).decode("ascii"),
            "length": len(data),
            "done": len(data) < CHUNK_SIZE,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def prepare_upload(path_str: str, size: int, sha256: str) -> dict:
    path = Path(path_str).expanduser()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # truncate / create
        path.write_bytes(b"")
    except Exception as e:
        return {"ok": False, "error": f"cannot create {path}: {e}"}
    return {
        "ok": True,
        "path": str(path.resolve()),
        "expected_size": size,
        "expected_sha256": sha256,
    }


def write_upload_chunk(path_str: str, data_b64: str, offset: int) -> dict:
    import base64
    path = Path(path_str)
    try:
        raw = base64.b64decode(data_b64)
        with path.open("r+b") as f:
            f.seek(offset)
            f.write(raw)
        return {"ok": True, "wrote": len(raw), "offset": offset}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def finalize_upload(path_str: str, expected_size: int, expected_sha256: str) -> dict:
    path = Path(path_str)
    try:
        actual_size = path.stat().st_size
        actual_sha = _sha256_file(path)
    except Exception as e:
        return {"ok": False, "error": str(e)}

    if actual_size != expected_size:
        return {
            "ok": False,
            "error": f"size mismatch: got {actual_size}, expected {expected_size}",
        }
    if actual_sha != expected_sha256:
        return {
            "ok": False,
            "error": f"sha256 mismatch: got {actual_sha}, expected {expected_sha256}",
        }
    return {
        "ok": True,
        "path": str(path.resolve()),
        "size": actual_size,
        "sha256": actual_sha,
        "message": "upload verified",
    }


# ============================================================
# Request handling
# ============================================================
# ============================================================
# Request handling
# ============================================================

async def execute(request):
    operation = request.get("op")

    if operation == "ping":
        return {"ok": True, "result": "pong"}

    if operation == "system":
        return {"ok": True, "result": system_info()}

    if operation == "shell":
        cmd = request.get("cmd", "")
        if not cmd:
            return {"ok": False, "error": "missing cmd"}
        result = await asyncio.to_thread(run_shell, cmd)
        return {"ok": True, "result": result}

    if operation == "download_meta":
        path = request.get("path", "")
        result = await asyncio.to_thread(prepare_download, path)
        return {"ok": result.get("ok", False), "result": result}

    if operation == "download_chunk":
        path = request.get("path", "")
        offset = int(request.get("offset", 0))
        result = await asyncio.to_thread(read_download_chunk, path, offset)
        return {"ok": result.get("ok", False), "result": result}

    if operation == "upload_begin":
        path = request.get("path", "")
        size = int(request.get("size", 0))
        sha256 = request.get("sha256", "")
        result = await asyncio.to_thread(prepare_upload, path, size, sha256)
        return {"ok": result.get("ok", False), "result": result}

    if operation == "upload_chunk":
        path = request.get("path", "")
        offset = int(request.get("offset", 0))
        data = request.get("data", "")
        result = await asyncio.to_thread(write_upload_chunk, path, data, offset)
        return {"ok": result.get("ok", False), "result": result}

    if operation == "upload_end":
        path = request.get("path", "")
        size = int(request.get("size", 0))
        sha256 = request.get("sha256", "")
        result = await asyncio.to_thread(finalize_upload, path, size, sha256)
        return {"ok": result.get("ok", False), "result": result}

    if operation == "persist":
        result = await asyncio.to_thread(install_persistence)
        return {"ok": result.get("ok", False), "result": result}

    if operation in ("unpersist", "remove-persist"):
        result = await asyncio.to_thread(remove_persistence)
        return {"ok": result.get("ok", False), "result": result}

    if operation == "sound":
        kind = request.get("kind", "beep")
        result = await asyncio.to_thread(play_sound, kind)
        return {"ok": result.get("ok", False), "result": result}

    if operation == "speak":
        text = request.get("text", "")
        result = await asyncio.to_thread(speak, text)
        return {"ok": result.get("ok", False), "result": result}

    if operation == "shutdown":
        # Stop our own service so Restart=always doesn't bring us back
        try:
            subprocess.run(
                ["systemctl", "--user", "stop", "coyote-agent.service"],
                capture_output=True, timeout=5,
            )
        except Exception:
            pass
        try:
            subprocess.run(
                ["systemctl", "stop", "coyote-agent.service"],
                capture_output=True, timeout=5,
            )
        except Exception:
            pass
        return {
            "ok": True,
            "result": "agent shutting down",
            "shutdown": True,
        }

    return {"ok": False, "error": f"unknown operation: {operation}"}


# ============================================================
# Agent main loop
# ============================================================

async def run_agent():
    print()
    print("==============================")
    print("        COYOTE AGENT")
    print("==============================")
    print()
    print(f"Machine: {COYOTE_MACHINE_ID}")
    print(f"Controller: {COYOTE_SERVER_HOST}:{COYOTE_SERVER_PORT}")
    print()

    while True:
        writer = None

        try:
            print(f"Connecting to {COYOTE_SERVER_HOST}:{COYOTE_SERVER_PORT}...")

            reader, writer = await asyncio.open_connection(
                COYOTE_SERVER_HOST, COYOTE_SERVER_PORT,
            )

            sock = writer.get_extra_info("socket")
            if sock is not None:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if hasattr(socket, "TCP_KEEPIDLE"):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
                if hasattr(socket, "TCP_KEEPINTVL"):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
                if hasattr(socket, "TCP_KEEPCNT"):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)

            await send_message(writer, {
                "type": "hello",
                "machine_id": COYOTE_MACHINE_ID,
                "token": COYOTE_TOKEN,
            })

            hello = await recv_message(reader)

            if not hello.get("ok"):
                raise RuntimeError(hello.get("error", "server rejected connection"))

            print("Connected to Coyote Controller.")

            while True:
                request = await recv_message(reader)

                if request.get("type") == "request" and request.get("op") == "shell_start":
                    await send_message(writer, {
                        "type": "response",
                        "request_id": request.get("request_id"),
                        "ok": True,
                        "result": "starting interactive shell",
                    })
                    await interactive_shell_session(reader, writer)
                    # after shell ends we just continue the normal request loop
                    continue

                if request.get("type") != "request":
                    continue

                response = await execute(request)
                response["request_id"] = request.get("request_id")
                response["type"] = "response"

                await send_message(writer, response)

                if response.get("shutdown"):
                    print("Shutdown requested by controller. Exiting cleanly.")
                    try:
                        writer.close()
                    except Exception:
                        pass
                    # Hard exit — no reconnect, no systemd second chance
                    import os
                    os._exit(0)

        except (
            ConnectionError,
            asyncio.IncompleteReadError,
            OSError,
            RuntimeError,
            ValueError,
            json.JSONDecodeError,
            asyncio.TimeoutError,
        ) as exc:
            print(f"Disconnected: {type(exc).__name__}: {exc}")

        except Exception as exc:
            print(f"Unexpected error: {type(exc).__name__}: {exc}")

        finally:
            if writer is not None:
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass

        print(f"Retrying in {RECONNECT_DELAY} seconds...")
        await asyncio.sleep(RECONNECT_DELAY)


if __name__ == "__main__":
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    try:
        asyncio.run(run_agent())
    except KeyboardInterrupt:
        print("\nAgent interrupted. Bye.")
        sys.exit(0)
