"""Atomic JSON persistence and recovery (Scope G).

Writes are serialized per FileStore instance, written to a mode-0600
same-directory temporary file, fsynced, then atomically replaced. Data is
strictly JSON-compatible and bounded; corrupt or oversized files raise
PersistenceError rather than being discarded. Locking is process-local:
separate instances/processes are last-writer-wins, although each published
file is complete JSON.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading

from agent_core.errors import PersistenceError, ValidationError

_MAX_FILE_BYTES = 100_000_000
_MAX_JSON_NODES = 1_000_000
_MAX_JSON_DEPTH = 64
_MAX_JSON_CHARS = 100_000_000
_MAX_JSON_STRING = 1_000_000


class FileStore:
    def __init__(self, path: str):
        if not isinstance(path, str) or not path.strip():
            raise ValidationError("path must be a non-empty string")
        self.path = path
        self._lock = threading.Lock()

    @staticmethod
    def _copy_json(value, *, depth: int, nodes: list[int], active: set[int]):
        nodes[0] += 1
        if nodes[0] > _MAX_JSON_NODES or depth > _MAX_JSON_DEPTH:
            raise PersistenceError("data exceeds JSON structural limits")
        if value is None or type(value) in (bool, str):
            if type(value) is str:
                nodes[1] += len(value)
                if len(value) > _MAX_JSON_STRING or nodes[1] > _MAX_JSON_CHARS:
                    raise PersistenceError("data exceeds JSON string-size limits")
            return value
        if type(value) is int:
            if value.bit_length() > 4096:
                raise PersistenceError("integer exceeds JSON size limit")
            return value
        if type(value) is float:
            if not math.isfinite(value):
                raise PersistenceError("JSON values must not contain NaN or infinity")
            return value
        if type(value) not in (dict, list):
            raise PersistenceError(f"unsupported JSON value type: {type(value).__name__}")

        identity = id(value)
        if identity in active:
            raise PersistenceError("cyclic references are not JSON-compatible")
        active.add(identity)
        try:
            if type(value) is dict:
                copied = {}
                for key, item in value.items():
                    if type(key) is not str:
                        raise PersistenceError("JSON object keys must be strings")
                    nodes[1] += len(key)
                    if len(key) > _MAX_JSON_STRING or nodes[1] > _MAX_JSON_CHARS:
                        raise PersistenceError("data exceeds JSON string-size limits")
                    copied[key] = FileStore._copy_json(
                        item, depth=depth + 1, nodes=nodes, active=active
                    )
                return copied
            return [
                FileStore._copy_json(item, depth=depth + 1, nodes=nodes, active=active)
                for item in value
            ]
        finally:
            active.remove(identity)

    def save(self, data: dict) -> None:
        if type(data) is not dict:
            raise ValidationError("data must be a plain dict")
        safe_data = self._copy_json(data, depth=0, nodes=[0, 0], active=set())
        try:
            payload = json.dumps(safe_data, indent=2, sort_keys=True, allow_nan=False)
            encoded_size = len(payload.encode("utf-8"))
            if encoded_size > _MAX_FILE_BYTES:
                raise PersistenceError("serialized data exceeds file size limit")
        except (TypeError, ValueError, RecursionError) as exc:
            raise PersistenceError(f"data is not strict JSON-serializable: {type(exc).__name__}") from exc
        directory = os.path.dirname(os.path.abspath(self.path))
        try:
            os.makedirs(directory, exist_ok=True)
        except OSError as exc:
            raise PersistenceError(f"cannot create persistence directory: {type(exc).__name__}") from exc
        with self._lock:
            fd = -1
            tmp = ""
            try:
                fd, tmp = tempfile.mkstemp(dir=directory, prefix=".agent-core-", suffix=".tmp")
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fd = -1
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)
                tmp = ""
            except OSError as exc:
                raise PersistenceError(f"cannot atomically save persistence data: {type(exc).__name__}") from exc
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if tmp:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass

    def load(self) -> dict:
        with self._lock:
            if not os.path.exists(self.path):
                return {}
            try:
                if os.path.getsize(self.path) > _MAX_FILE_BYTES:
                    raise PersistenceError("persistence file exceeds size limit")
                with open(self.path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except PersistenceError:
                raise
            except json.JSONDecodeError as exc:
                raise PersistenceError(f"corrupt persistence file: {exc.msg}") from exc
            except (OSError, UnicodeDecodeError, RecursionError) as exc:
                raise PersistenceError(f"cannot read persistence file: {type(exc).__name__}") from exc
        if type(data) is not dict:
            raise PersistenceError("persistence file must contain a JSON object")
        return self._copy_json(data, depth=0, nodes=[0, 0], active=set())

    def exists(self) -> bool:
        return os.path.exists(self.path)

    def delete(self) -> bool:
        with self._lock:
            try:
                os.unlink(self.path)
                return True
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise PersistenceError(f"cannot delete persistence file: {type(exc).__name__}") from exc
