from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any


def find_or_build_poller(root_dir: Path, logger: logging.Logger | None = None) -> list[str] | None:
    """Finds the compiled C# TelegramFastPoller binary or builds it once if dotnet is installed."""
    proj_dir = root_dir / "dotnet" / "TelegramFastPoller"
    csproj = proj_dir / "TelegramFastPoller.csproj"
    if not csproj.exists():
        return None

    release_dir = proj_dir / "bin" / "Release" / "net10.0"
    exe = release_dir / ("TelegramFastPoller.exe" if os.name == "nt" else "TelegramFastPoller")
    dll = release_dir / "TelegramFastPoller.dll"

    if not exe.exists() and not dll.exists():
        dotnet = shutil.which("dotnet")
        if not dotnet:
            return None
        try:
            if logger:
                logger.info("Building C# HTTP/2 TelegramFastPoller...")
            subprocess.run(
                [dotnet, "build", str(csproj), "-c", "Release", "--nologo", "-v", "q"],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except Exception as exc:
            if logger:
                logger.warning("Could not build TelegramFastPoller (falling back to Python poller): %s", exc)
            return None

    if exe.exists():
        return [str(exe)]
    if dll.exists() and shutil.which("dotnet"):
        return [shutil.which("dotnet") or "dotnet", str(dll)]
    return None


class CSharpTelegramBridge:
    """Manages the persistent C# HTTP/2 Telegram poller & multiplexed RPC helper."""

    def __init__(
        self,
        cmd: list[str],
        token: str,
        chat_id: str,
        offset: int = 0,
        poll_timeout: int = 25,
        logger: logging.Logger | None = None,
    ) -> None:
        self.logger = logger or logging.getLogger("yt_auto")
        env = os.environ.copy()
        env["TELEGRAM_BOT_TOKEN"] = token
        env["TELEGRAM_CHAT_ID"] = str(chat_id)
        env["TG_OFFSET"] = str(offset)
        env["TG_POLL_TIMEOUT"] = str(poll_timeout)

        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self.updates: queue.Queue[dict[str, Any]] = queue.Queue()
        self._ready = threading.Event()
        self._closed = threading.Event()
        self.ready_info: dict[str, Any] = {}

        self._reader_thread = threading.Thread(target=self._read_stdout, daemon=True, name="cs-tg-stdout")
        self._reader_thread.start()

        if not self._ready.wait(timeout=10.0):
            if self._proc.poll() is not None:
                self.close()
                raise RuntimeError("TelegramFastPoller exited before signaling ready")

    def is_alive(self) -> bool:
        return not self._closed.is_set() and self._proc.poll() is None

    def _read_stdout(self) -> None:
        assert self._proc.stdout is not None
        try:
            for raw in self._proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue

                mtype = msg.get("type")
                if mtype == "ready":
                    self.ready_info = msg
                    self._ready.set()
                elif mtype == "update":
                    upd = msg.get("update")
                    if isinstance(upd, dict):
                        self.updates.put(upd)
                elif mtype == "rpc":
                    rid = str(msg.get("id") or "")
                    with self._pending_lock:
                        entry = self._pending.get(rid)
                    if entry:
                        ev, box = entry
                        box["resp"] = msg
                        ev.set()
                elif mtype == "error":
                    self.logger.warning("C# Telegram poll notice: %s", msg.get("message"))
                elif mtype == "fatal":
                    self.logger.error("C# Telegram fatal: %s", msg.get("error"))
                    self._ready.set()
                    break
        finally:
            self._closed.set()
            self._ready.set()
            with self._pending_lock:
                for ev, box in self._pending.values():
                    box.setdefault("resp", {"ok": False, "error": "C# bridge disconnected"})
                    ev.set()

    def _send_rpc(self, body: dict[str, Any], timeout: float = 40.0) -> Any:
        if not self.is_alive() or not self._proc.stdin:
            raise RuntimeError("C# Telegram bridge is not running")
        rid = uuid.uuid4().hex
        body["id"] = rid
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._pending_lock:
            self._pending[rid] = (ev, box)
        try:
            line = json.dumps(body, ensure_ascii=False)
            with self._write_lock:
                self._proc.stdin.write(line + "\n")
                self._proc.stdin.flush()
            if not ev.wait(timeout=timeout):
                raise TimeoutError(f"C# Telegram RPC timed out after {timeout}s")
            resp = box.get("resp") or {}
            if not resp.get("ok"):
                raise RuntimeError(resp.get("error") or "Telegram RPC failed")
            return resp.get("result")
        finally:
            with self._pending_lock:
                self._pending.pop(rid, None)

    def call_json(self, method: str, payload: dict[str, Any], timeout: float = 35.0) -> Any:
        return self._send_rpc({"method": "call_json", "api_method": method, "payload": payload}, timeout=timeout)

    def send_photo(
        self,
        chat_id: str,
        caption: str,
        photo_path: Path,
        reply_markup: dict[str, Any] | None = None,
        timeout: float = 40.0,
    ) -> dict[str, Any]:
        req: dict[str, Any] = {
            "method": "send_photo",
            "chat_id": chat_id,
            "caption": caption,
            "photo_path": str(photo_path),
        }
        if reply_markup:
            req["reply_markup"] = reply_markup
        return self._send_rpc(req, timeout=timeout)

    def drain_updates(self, wait_seconds: float = 0.5, max_batch: int = 50) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        try:
            first = self.updates.get(timeout=wait_seconds)
            out.append(first)
        except queue.Empty:
            return out
        while len(out) < max_batch:
            try:
                out.append(self.updates.get_nowait())
            except queue.Empty:
                break
        return out

    def close(self) -> None:
        self._closed.set()
        if self._proc.poll() is None and self._proc.stdin:
            try:
                with self._write_lock:
                    self._proc.stdin.write('{"method":"quit"}\n')
                    self._proc.stdin.flush()
            except Exception:
                pass
            try:
                self._proc.wait(timeout=2.0)
            except Exception:
                self._proc.terminate()
