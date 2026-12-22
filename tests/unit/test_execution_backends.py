"""Unit tests for ResourceProbe, LocalSandboxBackend, ColabBackend, and ExecutionRouter."""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_core.execution import (
    ColabBackend,
    ExecutionRequest,
    ExecutionResult,
    ExecutionRouter,
    HostResources,
    LocalSandboxBackend,
    ResourceProbe,
    ResourceRequirement,
    parse_proc_meminfo,
)


class TestResourceProbe(unittest.TestCase):
    def test_parse_proc_meminfo(self) -> None:
        sample = (
            "MemTotal:       16384000 kB\n"
            "MemFree:         2048000 kB\n"
            "MemAvailable:    8192000 kB\n"
        )
        total_mb, free_mb = parse_proc_meminfo(sample)
        self.assertAlmostEqual(total_mb, 16000.0)
        self.assertAlmostEqual(free_mb, 8000.0)

    def test_parse_proc_meminfo_empty_fallback(self) -> None:
        total_mb, free_mb = parse_proc_meminfo("GarbageLine\n")
        self.assertIsNone(total_mb)
        self.assertIsNone(free_mb)

    def test_probe_with_injected_fn(self) -> None:
        expected = HostResources(
            cpu_count=8,
            total_ram_mb=16384.0,
            free_ram_mb=8192.0,
            free_disk_mb=50000.0,
            total_disk_mb=100000.0,
            has_gpu=True,
            gpu_name="Tesla T4",
            gpu_vram_mb=15360.0,
        )
        probe = ResourceProbe(probe_fn=lambda: expected)
        self.assertEqual(probe.sample(), expected)


class TestLocalSandboxBackend(unittest.TestCase):
    def test_success_and_nonzero_exit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backend = LocalSandboxBackend(td)
            ok_res = backend.execute(
                ExecutionRequest(
                    job_id="ok-job",
                    command=(sys.executable, "-c", "print('hello-sandbox')"),
                )
            )
            self.assertTrue(ok_res.ok)
            self.assertEqual(ok_res.status, "succeeded")
            self.assertEqual(ok_res.exit_code, 0)
            self.assertIn("hello-sandbox", ok_res.stdout)

            fail_res = backend.execute(
                ExecutionRequest(
                    job_id="fail-job",
                    command=(
                        sys.executable,
                        "-c",
                        "import sys; sys.stderr.write('boom'); sys.exit(3)",
                    ),
                )
            )
            self.assertFalse(fail_res.ok)
            self.assertEqual(fail_res.status, "failed")
            self.assertEqual(fail_res.exit_code, 3)
            self.assertIn("boom", fail_res.stderr)

    def test_timeout_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backend = LocalSandboxBackend(td)
            res = backend.execute(
                ExecutionRequest(
                    job_id="slow-job",
                    command=(sys.executable, "-c", "import time; time.sleep(5)"),
                    timeout_seconds=0.2,
                )
            )
            self.assertEqual(res.status, "timed_out")
            self.assertIsNone(res.exit_code)
            self.assertIn("timed out", res.message)

    def test_output_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backend = LocalSandboxBackend(td, max_output_bytes=128)
            res = backend.execute(
                ExecutionRequest(
                    job_id="noisy-job",
                    command=(sys.executable, "-c", "print('x' * 1000)"),
                )
            )
            self.assertTrue(res.ok)
            self.assertTrue(res.truncated)
            self.assertLessEqual(len(res.stdout.encode("utf-8")), 128)

    def test_env_secret_omission(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backend = LocalSandboxBackend(td)
            with patch.dict(
                os.environ,
                {
                    "GEMINI_API_KEY": "secret-gemini-val",
                    "ANTHROPIC_API_KEY": "secret-anthropic-val",
                },
                clear=False,
            ):
                res = backend.execute(
                    ExecutionRequest(
                        job_id="env-check",
                        command=(
                            sys.executable,
                            "-c",
                            "import os, json; print(json.dumps({"
                            "'g': os.environ.get('GEMINI_API_KEY'), "
                            "'a': os.environ.get('ANTHROPIC_API_KEY'), "
                            "'c': os.environ.get('CUSTOM_OK'), "
                            "'d': os.environ.get('DB_PASSWORD')"
                            "}))",
                        ),
                        env={"CUSTOM_OK": "visible", "DB_PASSWORD": "hidden"},
                    )
                )
            self.assertTrue(res.ok)
            seen = json.loads(res.stdout.strip())
            self.assertIsNone(seen["g"])
            self.assertIsNone(seen["a"])
            self.assertIsNone(seen["d"])
            self.assertEqual(seen["c"], "visible")


class TestColabBackend(unittest.TestCase):
    def test_deferred_bundle_creation_when_no_dispatcher(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backend = ColabBackend(td)
            req = ExecutionRequest(
                job_id="heavy/job 1",
                script_content="print('running on colab')\n",
                script_filename="train.py",
                requirements=ResourceRequirement(requires_gpu=True, min_ram_mb=8192),
                artifacts=({"name": "dataset.csv", "size_bytes": 1234},),
            )
            res = backend.execute(req)
            self.assertEqual(res.backend, "colab")
            self.assertEqual(res.status, "deferred")
            self.assertIsNotNone(res.bundle_path)
            bpath = pathlib.Path(res.bundle_path)
            self.assertTrue((bpath / "train.py").exists())
            manifest = json.loads((bpath / "job_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["job_id"], "heavy/job 1")
            self.assertEqual(manifest["script_filename"], "train.py")
            self.assertTrue(manifest["requirements"]["requires_gpu"])
            self.assertEqual(manifest["artifacts"][0]["name"], "dataset.csv")

    def test_custom_dispatch_fn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            seen_paths: list[pathlib.Path] = []

            def fake_dispatch(
                bundle_path: pathlib.Path, request: ExecutionRequest
            ) -> ExecutionResult:
                seen_paths.append(bundle_path)
                return ExecutionResult(
                    job_id=request.job_id,
                    backend="colab",
                    status="succeeded",
                    exit_code=0,
                    stdout="remote-ok",
                    bundle_path=str(bundle_path),
                )

            backend = ColabBackend(td, dispatch_fn=fake_dispatch)
            res = backend.execute(ExecutionRequest(job_id="remote-job", script_content="print(1)"))
            self.assertTrue(res.ok)
            self.assertEqual(res.stdout, "remote-ok")
            self.assertEqual(len(seen_paths), 1)
            self.assertTrue((seen_paths[0] / "job_manifest.json").exists())


class TestExecutionRouter(unittest.TestCase):
    def _make_router(self, td: str, host: HostResources) -> ExecutionRouter:
        return ExecutionRouter(
            ResourceProbe(probe_fn=lambda: host),
            LocalSandboxBackend(pathlib.Path(td) / "local"),
            ColabBackend(pathlib.Path(td) / "colab"),
            ram_headroom_mb=256.0,
            disk_headroom_mb=256.0,
        )

    def test_light_task_routes_local_and_heavy_routes_colab(self) -> None:
        host = HostResources(
            cpu_count=4,
            total_ram_mb=4096.0,
            free_ram_mb=1500.0,
            free_disk_mb=1000.0,
            total_disk_mb=5000.0,
            has_gpu=False,
        )
        with tempfile.TemporaryDirectory() as td:
            router = self._make_router(td, host)

            light_req = ExecutionRequest(
                job_id="light",
                command=(sys.executable, "-c", "print('local-ok')"),
                requirements=ResourceRequirement(min_cpu_cores=2, min_ram_mb=512, min_disk_mb=128),
            )
            res, dec = router.execute(light_req)
            self.assertEqual(dec.backend, "local")
            self.assertTrue(res.ok)
            self.assertIn("local-ok", res.stdout)

            # RAM shortage (needs 1400 + 256 headroom > 1500)
            ram_dec = router.decide(ResourceRequirement(min_ram_mb=1400))
            self.assertEqual(ram_dec.backend, "colab")
            self.assertTrue(any("ram shortage" in r for r in ram_dec.reasons))

            # CPU shortage
            cpu_dec = router.decide(ResourceRequirement(min_cpu_cores=8))
            self.assertEqual(cpu_dec.backend, "colab")
            self.assertTrue(any("cpu shortage" in r for r in cpu_dec.reasons))

            # Disk shortage
            disk_dec = router.decide(ResourceRequirement(min_disk_mb=900))
            self.assertEqual(disk_dec.backend, "colab")
            self.assertTrue(any("disk shortage" in r for r in disk_dec.reasons))

            # GPU required
            gpu_res, gpu_dec = router.execute(
                ExecutionRequest(
                    job_id="gpu-job",
                    script_content="print('needs gpu')",
                    requirements=ResourceRequirement(requires_gpu=True),
                )
            )
            self.assertEqual(gpu_dec.backend, "colab")
            self.assertTrue(any("gpu required" in r for r in gpu_dec.reasons))
            self.assertEqual(gpu_res.status, "deferred")


if __name__ == "__main__":
    unittest.main()
