"""Single-process disposable disk cache; failures fall back to the provider."""
import hashlib
import logging
import os
from pathlib import Path
from time import time
from uuid import uuid4

import polars as pl

from app.models.market import Candle

log = logging.getLogger(__name__)


class ParquetCache:
    def __init__(self, directory: str, max_bytes: int = 5 * 1024**3,
                 ttl: int = 86400):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.max_bytes = max_bytes
        self.ttl = ttl
        self.hits = self.misses = 0

    def path(self, key):
        digest = hashlib.sha256(repr(("v1", key)).encode()).hexdigest()
        return self.directory / (digest + ".parquet")

    def prune(self):
        files = []
        for path in self.directory.glob("*.parquet"):
            info = path.stat()
            if time() - info.st_mtime >= self.ttl:
                path.unlink(missing_ok=True)
            else:
                files.append((info.st_mtime, info.st_size, path))
        total = sum(size for _, size, _ in files)
        for _, size, path in sorted(files):
            if total <= self.max_bytes:
                break
            path.unlink(missing_ok=True)
            total -= size

    def get(self, key):
        path = self.path(key)
        try:
            if not path.exists():
                self.misses += 1
                return None
            if time() - path.stat().st_mtime >= self.ttl:
                path.unlink(missing_ok=True)
                self.misses += 1
                return None
            rows = tuple(Candle.model_validate(row) for row in
                         pl.read_parquet(path).to_dicts())
            self.hits += 1
            return rows
        except Exception:
            log.warning("Ignoring unreadable cache block", exc_info=True)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            self.misses += 1
            return None

    def put(self, key, rows):
        if not rows:
            return
        path = self.path(key)
        temp = self.directory / (uuid4().hex + ".tmp")
        try:
            pl.DataFrame([row.model_dump(mode="json") for row in rows]).write_parquet(temp)
            os.replace(temp, path)
            self.prune()
        except Exception:
            log.warning("Disk cache write failed", exc_info=True)
        finally:
            temp.unlink(missing_ok=True)

    def clear(self):
        for path in self.directory.glob("*.parquet"):
            path.unlink(missing_ok=True)

    def stats(self):
        self.prune()
        files = list(self.directory.glob("*.parquet"))
        return dict(entries=len(files), bytes=sum(p.stat().st_size for p in files),
                    hits=self.hits, misses=self.misses, max_bytes=self.max_bytes,
                    ttl_seconds=self.ttl)
