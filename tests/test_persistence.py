"""Scope G: atomic persistence and recovery paths."""
import os
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_core.errors import PersistenceError, ValidationError
from agent_core.memory import MemoryManager
from agent_core.persistence import FileStore


class TestFileStore(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp.name, "nested", "state.json")
        self.store = FileStore(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def test_missing_file_empty_and_save_load(self):
        self.assertEqual(self.store.load(), {})
        data = {"version": 1, "items": ["a", "b"], "nested": {"x": 5}}
        self.store.save(data)
        self.assertTrue(self.store.exists())
        self.assertEqual(self.store.load(), data)
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode & 0o077, 0, "persistence file is accessible to group/other")

    def test_atomic_replace_failure_preserves_old_file_and_cleans_temp(self):
        self.store.save({"state": "old"})
        with patch("agent_core.persistence.os.replace", side_effect=OSError("simulated")):
            with self.assertRaises(PersistenceError):
                self.store.save({"state": "new"})
        self.assertEqual(self.store.load(), {"state": "old"})
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["state.json"])

    def test_invalid_data_and_corrupt_files_raise(self):
        with self.assertRaises(ValidationError):
            self.store.save([])
        with self.assertRaises(PersistenceError):
            self.store.save({"bad": float("nan")})
        with self.assertRaises(PersistenceError):
            self.store.save({1: "non-string-key"})
        cycle = []
        cycle.append(cycle)
        with self.assertRaises(PersistenceError):
            self.store.save({"cycle": cycle})
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        with self.assertRaises(PersistenceError):
            self.store.load()
        with open(self.path, "wb") as fh:
            fh.write(b"\xff\xfe")
        with self.assertRaises(PersistenceError):
            self.store.load()
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("[]")
        with self.assertRaises(PersistenceError):
            self.store.load()

    def test_delete(self):
        self.assertFalse(self.store.delete())
        self.store.save({"x": 1})
        self.assertTrue(self.store.delete())
        self.assertFalse(self.store.exists())

    def test_concurrent_saves_publish_complete_documents(self):
        failures = []

        def save(index):
            try:
                self.store.save({"index": index, "payload": [index] * 100})
            except BaseException as exc:
                failures.append(exc)

        threads = [threading.Thread(target=save, args=(i,)) for i in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        data = self.store.load()
        self.assertIn(data["index"], range(12))
        self.assertEqual(data["payload"], [data["index"]] * 100)

    def test_memory_snapshot_recovery(self):
        memory = MemoryManager(max_entries=10)
        memory.store("agent", "user", "Warsaw")
        memory.store("agent", "topic", "audit")
        self.store.save(memory.snapshot())
        restored = MemoryManager(max_entries=10)
        restored.restore(self.store.load())
        self.assertEqual(restored.recall_all("agent"), {"user": "Warsaw", "topic": "audit"})


if __name__ == "__main__":
    unittest.main()
