"""Local MCP tools for playing a DOSBox-X QA session and observing it read-only."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zlib
from typing import Literal

from mcp.server.fastmcp import FastMCP, Image
from PIL import Image as Raster
from pydantic import BaseModel, Field

mcp = FastMCP("DOSBox-X QA")
LOCK = threading.RLock()
CONFIG = None
if getattr(sys, "frozen", False):
    KEYS = json.loads(Path(__file__).with_name("keycodes.json").read_text("utf-8"))
else:
    from build_server import keycodes

    KEYS = keycodes(Path(__file__).resolve().parents[2])


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory(folder):
    return {
        p.relative_to(folder).as_posix(): digest(p)
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def safe_id(value):
    if (
        not value
        or len(value) > 64
        or not all(c.isascii() and (c.isalnum() or c in "-_") for c in value)
    ):
        raise ValueError(
            "Expected a 1–64 character identifier using letters, digits, hyphens or underscores"
        )
    return value


def require_tree(folder):
    if not folder.is_dir():
        raise ValueError(f"Missing directory: {folder}")
    for p in [folder, *folder.rglob("*")]:
        if p.is_symlink() or (os.name == "nt" and p.lstat().st_file_attributes & 0x400):
            raise ValueError(f"Profile includes a filesystem link: {p}")


class Session:
    def __init__(self):
        self.process = self.peer = self.reader = self.folder = None
        self.serial = 0
        self.baseline = {}

    def close(self):
        if self.reader:
            self.reader.close()
        if self.peer:
            self.peer.close()
        self.reader = self.peer = None
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process = None

    def command(self, cmd, timeout=15):
        if not self.peer or self.process.poll() is not None:
            raise RuntimeError("No connected QA session")
        self.serial += 1
        tag = str(self.serial)
        self.peer.settimeout(timeout)
        try:
            self.peer.sendall(f"REQ {tag} {cmd}\n".encode("ascii"))
            lines = []
            status = None
            count = 0
            while True:
                raw = self.reader.readline(16385)
                if not raw or len(raw) > 16384:
                    raise ConnectionError("Invalid control frame")
                count += len(raw)
                if count > 36 * 1024 * 1024:
                    raise ConnectionError("Oversized control response")
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if status is None:
                    if line in (f"BEGIN {tag} OK", f"BEGIN {tag} ERR"):
                        status = line.endswith(" OK")
                elif line == f"END {tag}":
                    break
                else:
                    lines.append(line)
        except (OSError, ValueError):
            # A timed-out line-oriented stream cannot safely be reused.
            self.close()
            raise
        if not status:
            raise RuntimeError("DOSBox-X: " + " ".join(lines))
        return lines

    def connect(self):
        nonce = secrets.token_hex(24)
        listener = socket.socket()
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(CONFIG.startup_timeout)
            conf = self.folder / "dosbox.conf"
            args = [
                str(CONFIG.emulator),
                "-conf",
                str(conf),
                "-savedir",
                str(self.folder / "slots"),
                "-set",
                f"dosbox mcp_server={listener.getsockname()[1]}",
                "-set",
                "dosbox saveremark=false",
                "-set",
                "dosbox forceloadstate=false",
                "-set",
                "render frameskip=0",
            ]
            with (self.folder / "emulator.log").open("ab") as log:
                self.process = subprocess.Popen(
                    args,
                    cwd=self.folder,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    env={**os.environ, "DOSBOX_X_QA_SESSION": nonce},
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            self.peer, _ = listener.accept()
            self.reader = self.peer.makefile("rb")
            if self.command("PING") != ["PONG"] or self.command("EXEC QA IDENT") != [nonce]:
                raise ConnectionError("Wrong DOSBox-X instance or missing QA port")
            self.status()
        except BaseException:
            self.close()
            raise
        finally:
            listener.close()

    def context(self):
        parts = self.command("EXEC QA CONTEXT")[0].split()
        return {
            "kernel": parts[0],
            "drives": parts[1],
            "images": parts[2],
            "program_hex": parts[3] if len(parts) > 3 else "",
        }

    def status(self):
        version, machine, frame, w, h, state = self.command("EXEC QA STATUS")[0].split()
        if version != "QA1":
            raise RuntimeError("Unsupported QA protocol")
        return dict(
            machine=machine,
            frame=int(frame),
            width=int(w),
            height=int(h),
            state=state,
            run=self.folder.name,
        )

    def pause(self):
        was_running = self.status()["state"] == "running"
        if was_running:
            self.command("BREAK")
            self.wait_state("paused")
        return was_running

    def wait_state(self, state):
        deadline = time.monotonic() + 5
        while self.status()["state"] != state:
            if time.monotonic() > deadline:
                raise TimeoutError(f"Guest did not reach {state}")
            time.sleep(0.01)

    def issue(self, cmd, timeout):
        ticket = self.command("EXEC QA " + cmd)[0]
        deadline = time.monotonic() + timeout
        while True:
            reply = self.command("EXEC QA RESULT " + ticket)[0].split()
            if reply[0] == "done":
                return dict(
                    first_frame=int(reply[1]),
                    end_frame=int(reply[2]),
                    applied_frames=list(map(int, reply[3:])),
                )
            if reply[0] != "pending":
                raise RuntimeError("QA operation: " + reply[0])
            if cmd.startswith("TIMELINE ") and self.status()["state"] == "paused":
                self.command("EXEC QA CANCEL")
                raise RuntimeError(
                    "Timeline interrupted by a debugger stop; the guest remains paused for inspection"
                )
            if time.monotonic() >= deadline:
                self.command("EXEC QA CANCEL")
                raise TimeoutError("QA operation timed out; queued input cancelled")
            time.sleep(0.02)


session = Session()


@mcp.tool()
def qa_start() -> dict:
    """Boot a fresh copy of the operator-selected local profile. One instance per server."""
    with LOCK:
        if session.process:
            raise RuntimeError("Close the current session first")
        if not CONFIG.profile:
            raise ValueError("Configure --profile to start a session")
        profile = CONFIG.profile
        require_tree(profile / "guest")
        if not (profile / "dosbox.conf").is_file():
            raise ValueError("Profile needs dosbox.conf")
        if CONFIG.runs.is_relative_to(profile / "guest"):
            raise ValueError("Output must be outside the source guest")
        session.folder = CONFIG.runs / ("run-" + uuid.uuid4().hex)
        session.folder.mkdir(parents=True)
        shutil.copytree(profile / "guest", session.folder / "guest")
        shutil.copyfile(profile / "dosbox.conf", session.folder / "dosbox.conf")
        (session.folder / "slots").mkdir()
        session.baseline = dict(
            emulator=digest(CONFIG.emulator),
            config=digest(session.folder / "dosbox.conf"),
            guest=inventory(session.folder / "guest"),
        )
        (session.folder / "baseline.json").write_text(
            json.dumps(session.baseline, indent=2), "utf-8"
        )
        session.connect()
        return session.status()


@mcp.tool()
def qa_close() -> str:
    """Close this server's owned emulator. Evidence stays in the run directory."""
    with LOCK:
        session.close()
        return "closed"


@mcp.tool()
def qa_status() -> dict:
    """Inspect the session, guest machine, run state and latest completed native frame."""
    with LOCK:
        return session.status()


@mcp.tool(structured_output=False)
def qa_screenshot() -> list:
    """Capture the most recent complete guest renderer frame as PNG, retaining a local copy."""
    with LOCK:
        lines = session.command("EXEC QA FRAME", timeout=30)
        number, w, h, bpp, dw, dh = map(int, lines[0].split())
        if bpp not in (8, 15, 16, 32) or min(w, h) <= 0:
            raise ValueError("Unsupported frame")
        expected = w * h * ((bpp + 7) // 8)
        if expected > 16 * 1024 * 1024:
            raise ValueError("Frame exceeds limit")
        stream = zlib.decompressobj()
        pixels = stream.decompress(bytes.fromhex("".join(lines[2:])), expected + 1)
        if len(pixels) != expected or not stream.eof or stream.unused_data:
            raise ValueError("Invalid pixel payload")
        if bpp == 8:
            img = Raster.frombytes("P", (w, h), pixels)
            pal = bytes.fromhex(lines[1])
            if len(pal) != 768:
                raise ValueError("Invalid frame palette")
            img.putpalette(pal)
        else:
            img = Raster.frombytes(
                "RGB", (w, h), pixels, "raw", {15: "BGR;15", 16: "BGR;16", 32: "BGRX"}[bpp]
            )
        # Return native coordinates, even when the display doubles rows/columns.
        out = io.BytesIO()
        img.save(out, format="PNG")
        data = out.getvalue()
        path = session.folder / f"frame-{number}-{hashlib.sha256(data).hexdigest()[:12]}.png"
        path.write_bytes(data)
        return [
            f"frame={number} native={w}x{h} double_width={dw} double_height={dh} png={path}",
            Image(data=data, format="png"),
        ]


@mcp.tool()
def qa_wait(state: Literal["paused", "next_frame"], timeout_seconds: int = 10) -> dict:
    """Wait for a real debugger stop or a newer complete frame. Timeout is explicit."""
    if not 1 <= timeout_seconds <= 600:
        raise ValueError("Timeout must be 1..600 seconds")
    with LOCK:
        start = session.status()
        deadline = time.monotonic() + timeout_seconds
        current = start
        while time.monotonic() < deadline:
            if (state == "paused" and current["state"] == "paused") or (
                state == "next_frame" and current["frame"] > start["frame"] and current["width"] > 0
            ):
                return {"matched": True, **current}
            time.sleep(0.02)
            current = session.status()
        return {"matched": False, "reason": "timeout", **current}


class InputEvent(BaseModel):
    at: int = Field(
        ge=0, le=36000, description="Frame offset from the first frame after acceptance"
    )
    kind: Literal["key", "button", "move", "relative", "mark"]
    key: str | None = None
    down: bool | None = None
    button: Literal["left", "right", "middle"] | None = None
    x: int | None = None
    y: int | None = None


def encode_event(event):
    if event.kind == "key":
        if event.key not in KEYS or event.down is None:
            raise ValueError("Unknown key or missing down state")
        a, b = KEYS[event.key], int(event.down)
    elif event.kind == "button":
        if event.button is None or event.down is None:
            raise ValueError("button and down are required")
        a, b = ("left", "right", "middle").index(event.button), int(event.down)
    elif event.kind in ("move", "relative"):
        if event.x is None or event.y is None:
            raise ValueError("Both coordinates are required")
        a, b = event.x, event.y
    else:
        a = b = 0
    return f"{event.at} {event.kind} {a} {b}"


def run_events(events, timeout):
    if not 1 <= len(events) <= 1024 or not 1 <= timeout <= 600:
        raise ValueError("Expected 1–1024 events and a 1–600 second timeout")
    if session.status()["state"] != "running":
        raise RuntimeError("Guest is paused")
    text = " ".join(encode_event(e) for e in events)
    record = dict(
        events=[e.model_dump(exclude_none=True) for e in events], baseline=session.baseline
    )
    trace = uuid.uuid4().hex
    folder = CONFIG.runs / "timelines"
    folder.mkdir(exist_ok=True)
    path = folder / (trace + ".json")
    try:
        record["result"] = session.issue("TIMELINE " + text, timeout)
    except Exception as exc:
        record["failure"] = str(exc)
        raise RuntimeError(f"Timeline {trace}: {exc}") from exc
    finally:
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), "utf-8")
    return dict(trace=trace, **record["result"])


@mcp.tool()
def qa_timeline(events: list[InputEvent], timeout_seconds: int = 30) -> dict:
    """Schedule a frame-relative input sequence. Equal-frame events preserve order.
    move uses native screenshot pixels; relative is a signed mouse delta. Keys/buttons
    are released at the end, so put a later release/mark after a held input."""
    with LOCK:
        return run_events(events, timeout_seconds)


@mcp.tool()
def qa_press(key: str, hold_frames: int = 2) -> dict:
    """Press and release a named guest key with a measured hold interval."""
    if not 1 <= hold_frames <= 600:
        raise ValueError("hold_frames must be 1..600")
    with LOCK:
        return run_events(
            [
                InputEvent(at=0, kind="key", key=key, down=True),
                InputEvent(at=hold_frames, kind="key", key=key, down=False),
            ],
            30,
        )


@mcp.tool()
def qa_click(x: int, y: int, button: Literal["left", "right", "middle"] = "left") -> dict:
    """Move to a native pixel and click. For a relative-only guest use relative timeline events."""
    with LOCK:
        return run_events(
            [
                InputEvent(at=0, kind="move", x=x, y=y),
                InputEvent(at=1, kind="button", button=button, down=True),
                InputEvent(at=3, kind="button", button=button, down=False),
            ],
            30,
        )


@mcp.tool()
def qa_replay(trace: str, timeout_seconds: int = 30) -> dict:
    """Replay a recorded sequence on the same build/profile after restoring its starting state."""
    with LOCK:
        path = CONFIG.runs / "timelines" / (safe_id(trace) + ".json")
        record = json.loads(path.read_text("utf-8"))
        if record["baseline"] != session.baseline:
            raise ValueError("Replay build or source profile differs")
        return run_events([InputEvent.model_validate(e) for e in record["events"]], timeout_seconds)


@mcp.tool()
def qa_keys() -> list[str]:
    """List the key names accepted by this build, including the PC-98 keys."""
    return list(KEYS)


@mcp.tool()
def qa_execution(action: Literal["pause", "resume", "cpu", "step", "breakpoints"]) -> dict:
    """Pause/resume the guest or inspect its CPU and execution breakpoints."""
    with LOCK:
        if action == "pause":
            session.pause()
        if action == "resume" and session.status()["state"] == "paused":
            session.command("EXEC RUN")
        if action in ("cpu", "step", "breakpoints"):
            session.pause()
            cmd = {"cpu": "CPU", "step": "STEPIN", "breakpoints": "BPLIST"}[action]
            return {"output": session.command("EXEC " + cmd)}
        return session.status()


@mcp.tool()
def qa_breakpoint(segment: int, offset: int) -> list[str]:
    """Set an execution breakpoint at a verified guest real-mode address, leaving the guest paused."""
    with LOCK:
        if not 0 <= segment <= 65535 or not 0 <= offset <= 65535:
            raise ValueError("Invalid segment or offset")
        session.pause()
        return session.command(f"EXEC BP {segment:04X}:{offset:04X}")


@mcp.tool()
def qa_read_memory(segment: int, offset: int, length: int) -> list[str]:
    """Read 1–256 real-mode conventional RAM bytes with the guest paused."""
    with LOCK:
        if not 0 <= segment <= 65535 or not 0 <= offset <= 65535 or not 1 <= length <= 256:
            raise ValueError("Invalid memory range")
        session.pause()
        return session.command(f"EXEC MEMREAD {segment:04X}:{offset:04X} {length:X}")


@mcp.tool()
def qa_save(name: str) -> dict:
    """Save machine state and a verified copy of guest/ while execution is paused."""
    with LOCK:
        dest = CONFIG.runs / "checkpoints" / safe_id(name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            raise ValueError("Choose a new checkpoint name")
        run = session.pause()
        try:
            session.issue("SAVE 1", 90)
            if session.status()["state"] != "paused":
                raise RuntimeError("Guest resumed during save")
            with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
                staged = Path(temp) / "checkpoint"
                shutil.copytree(session.folder / "guest", staged / "guest")
                shutil.copytree(session.folder / "slots", staged / "slots")
                if not (staged / "slots/1.sav").is_file():
                    raise RuntimeError("Missing machine snapshot")
                written = inventory(staged)
                if inventory(session.folder / "guest") != {
                    k[6:]: v for k, v in written.items() if k.startswith("guest/")
                }:
                    raise RuntimeError("Guest media changed during save")
                (staged / "manifest.json").write_text(
                    json.dumps(
                        {
                            "baseline": session.baseline,
                            "files": written,
                            "context": session.context(),
                            "workspace": str(session.folder),
                        },
                        indent=2,
                    ),
                    "utf-8",
                )
                staged.rename(dest)
        finally:
            if run and session.peer:
                session.command("EXEC RUN")
        return {"checkpoint": name, "files": len(written)}


@mcp.tool()
def qa_load(name: str) -> dict:
    """Start an owned emulator on private checkpoint media and restore the selected machine state."""
    with LOCK:
        dest = CONFIG.runs / "checkpoints" / safe_id(name)
        meta = json.loads((dest / "manifest.json").read_text("utf-8"))
        if meta["baseline"] != session.baseline or not session.folder:
            raise ValueError("Start the matching profile first")
        if meta["workspace"] != str(session.folder):
            raise ValueError(
                "This machine snapshot requires the original run's absolute mount paths"
            )
        with tempfile.TemporaryDirectory(dir=CONFIG.runs) as temp:
            staged = Path(temp) / "stage"
            for part in ("guest", "slots"):
                shutil.copytree(dest / part, staged / part)
            if inventory(staged) != meta["files"]:
                raise ValueError("Checkpoint contents changed")
            # Retain the same absolute mount paths encoded in the DOSBox-X state.
            # Moving the old files aside also permits rollback after a partial swap.
            session.close()
            old = Path(temp) / "old"
            old.mkdir()
            swapped = []
            try:
                for part in ("guest", "slots"):
                    (session.folder / part).rename(old / part)
                    swapped.append(part)
                    (staged / part).rename(session.folder / part)
                session.connect()
                deadline = time.monotonic() + CONFIG.startup_timeout

                def mounted():
                    current = session.context()
                    return all(
                        current[k] == meta["context"][k] for k in ("kernel", "drives", "images")
                    )

                while True:
                    if mounted():
                        session.pause()
                        if mounted():
                            break
                        session.command("EXEC RUN")
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            "Restored media did not reach the saved mount and kernel configuration"
                        )
                    time.sleep(0.02)
                if inventory(session.folder / "guest") != {
                    k[6:]: v for k, v in meta["files"].items() if k.startswith("guest/")
                }:
                    raise RuntimeError(
                        "Boot modified checkpoint media before machine state could be restored"
                    )
                session.issue("LOAD 1", 90)
                session.command("EXEC RUN")
                return session.status()
            except BaseException:
                session.close()
                for part in reversed(swapped):
                    if (session.folder / part).exists():
                        (session.folder / part).rename(Path(temp) / ("failed-" + part))
                    (old / part).rename(session.folder / part)
                raise


def main():
    global CONFIG
    here = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--emulator", type=Path, default=here / "dosbox-x.exe")
    parser.add_argument(
        "--profile", type=Path, help="Trusted profile containing dosbox.conf and guest/"
    )
    parser.add_argument(
        "--runs",
        type=Path,
        default=Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "DOSBox-X-QA",
    )
    parser.add_argument("--startup-timeout", type=int, default=40)
    CONFIG = parser.parse_args()
    CONFIG.runs = CONFIG.runs.resolve()
    CONFIG.emulator = CONFIG.emulator.resolve()
    if CONFIG.profile:
        CONFIG.profile = CONFIG.profile.resolve()
    try:
        mcp.run(transport="stdio")
    finally:
        session.close()


if __name__ == "__main__":
    main()
