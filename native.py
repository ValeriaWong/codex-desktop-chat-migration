"""Local Codex app-server stdio client for migration verification."""

import json
import os
import queue
import subprocess
import threading

from history import MigrationError


class Server:
    def __init__(self, executable, codex_dir, db_dir):
        self.command = [executable, "app-server"]
        self.env = {**os.environ, "CODEX_HOME": str(codex_dir), "CODEX_SQLITE_HOME": str(db_dir)}
        self.replies = queue.Queue()
        self.seq = 0

    def _receive(self):
        try:
            for raw in self.process.stdout:
                message = json.loads(raw)
                if "id" in message:
                    self.replies.put(message)
        finally:
            self.replies.put(None)

    def __enter__(self):
        self.process = subprocess.Popen(self.command, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, encoding="utf-8", text=True)
        threading.Thread(target=self._receive, daemon=True).start()
        try:
            self.call("initialize", {"clientInfo": {"name": "codex_project_migration", "version": "1"},
                                     "capabilities": {"experimentalApi": True}})
            self.send({"method": "initialized"})
        except BaseException:
            self.close()
            raise
        return self

    def send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def call(self, method, params):
        self.seq += 1
        self.send({"id": self.seq, "method": method, "params": params})
        try:
            while True:
                reply = self.replies.get(timeout=60)
                if reply is None:
                    raise MigrationError(f"Local Codex exited while handling {method}")
                if reply.get("id") == self.seq:
                    if "error" in reply:
                        raise MigrationError(f"{method}: {reply['error'].get('message')}")
                    return reply["result"]
        except queue.Empty as exc:
            raise MigrationError(f"Local Codex timed out on {method}") from exc

    def pages(self, method, params):
        cursor, used = None, set()
        while True:
            result = self.call(method, {**params, "limit": 100, "cursor": cursor})
            yield from result["data"]
            cursor = result.get("nextCursor")
            if not cursor:
                return
            if cursor in used:
                raise MigrationError(f"Repeated native pagination cursor on {method}")
            used.add(cursor)

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=5)

    def __exit__(self, *exc):
        self.close()
