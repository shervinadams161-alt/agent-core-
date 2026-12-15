"""Numeric retrieval regressions; workflow wiring uses trusted host test adapters."""

import math
import tempfile
import unittest
from pathlib import Path

from agent_memory import HybridRetriever, Layer, SearchQuery, SQLiteMemoryStore
from agent_memory.retrieval import _cosine
from agent_workflow import (
    SQLiteWorkflowStore,
    Step,
    TaskResult,
    Workflow,
    WorkflowEngine,
)


class CosineNumericsTests(unittest.TestCase):
    def test_extreme_finite_values_preserve_angle_and_clamp(self):
        for value in (1e308, 1e-308, 5e-324):
            with self.subTest(value=value):
                self.assertAlmostEqual(
                    _cosine([value, value], [value, 0.0]), 1 / math.sqrt(2)
                )
                self.assertAlmostEqual(_cosine([value, value], [value, value]), 1.0)
                self.assertEqual(_cosine([value, 0.0], [-value, 0.0]), 0.0)
                self.assertEqual(_cosine([value, 0.0], [0.0, 0.0]), 0.0)

    def test_workflow_retrieves_only_owner_records_with_extreme_embeddings(self):
        class Provider:
            def __init__(self, magnitude):
                self.magnitude = magnitude
                self.batches = []

            def embed(self, texts):
                self.batches.append(list(texts))
                return [
                    [self.magnitude, self.magnitude]
                    if text == "probe"
                    else [self.magnitude, 0.0]
                    for text in texts
                ]

        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteMemoryStore(str(Path(tmp) / "memory.db"))
            store.create("alice", Layer.SEMANTIC, "apple record")
            store.create("bob", Layer.SEMANTIC, "orange record")
            schema = {
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "semantic": {"type": "number"},
                },
                "required": ["content", "semantic"],
            }
            empty = {"type": "object"}
            step = Step(
                "retrieve",
                target="agent:memory",
                input_schema=empty,
                output_schema=schema,
            )
            workflow = Workflow(
                "memorycheck", "1.0.0", empty, schema, (step,), {"$step": "retrieve"}
            )
            for magnitude in (1e308, 1e-308, 5e-324):
                provider = Provider(magnitude)
                retriever = HybridRetriever(store, provider)

                class HostAdapter:
                    def execute(self, request):
                        results = retriever.search(request.owner, SearchQuery("probe"))
                        if not results:
                            return TaskResult("failed")
                        return TaskResult(
                            "succeeded",
                            {
                                "content": results[0].memory.content,
                                "semantic": results[0].semantic_score,
                            },
                        )

                engine = WorkflowEngine(
                    SQLiteWorkflowStore(str(Path(tmp) / "workflow.db")), HostAdapter()
                )
                for owner, expected, other in (
                    ("alice", "apple record", "orange record"),
                    ("bob", "orange record", "apple record"),
                ):
                    with self.subTest(magnitude=magnitude, owner=owner):
                        run = engine.start(owner, workflow, {})
                        result = engine.run(owner, run)
                        self.assertEqual(result["state"], "succeeded")
                        self.assertEqual(result["output"]["content"], expected)
                        self.assertAlmostEqual(
                            result["output"]["semantic"], 1 / math.sqrt(2)
                        )
                        self.assertIn(expected, provider.batches[-1])
                        self.assertNotIn(other, provider.batches[-1])


if __name__ == "__main__":
    unittest.main()
