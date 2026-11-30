"""Logger estruturado (JSON Lines) compartilhado pelos serviços.

Cada registro vai para o stdout (visível em ``docker compose logs``) e para
``$LOG_DIR/<serviço>.jsonl`` no volume compartilhado, de onde o dashboard lê.
"""
import json
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

MAX_BYTES = 5 * 1024 * 1024  # rotação simples: <serviço>.jsonl -> <serviço>.jsonl.1


class JsonLogger:
    def __init__(self, service: str):
        self.service = service
        self.path = Path(os.environ.get("LOG_DIR", "/runtime/logs")) / f"{service}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _write(self, level: str, msg: str, **fields):
        record = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                  "service": self.service, "level": level, "msg": msg, **fields}
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            print(line, file=sys.stdout, flush=True)
            try:
                if self.path.exists() and self.path.stat().st_size > MAX_BYTES:
                    self.path.replace(self.path.with_suffix(".jsonl.1"))
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError as exc:  # volume indisponível não derruba o serviço
                print(f"falha ao gravar log: {exc}", file=sys.stderr)

    def info(self, msg, **f):
        self._write("INFO", msg, **f)

    def warning(self, msg, **f):
        self._write("WARNING", msg, **f)

    def error(self, msg, **f):
        self._write("ERROR", msg, **f)
