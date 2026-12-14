"""Plan contract tests: step ids, step dependencies and ``$from`` references."""

from __future__ import annotations

import pytest

from agent_core.errors import ValidationError
from agent_core.tasks.plan import (
    MAX_DEPENDENCIES_PER_STEP,
    UnresolvedReferenceError,
    collect_references,
    is_reference,
    parse_task_input,
    resolve_arguments,
)


class TestStepIdsAndDependencies:
    def test_parses_ids_and_dependencies(self) -> None:
        plan = parse_task_input(
            {
                "steps": [
                    {"id": "fetch", "tool": "echo", "arguments": {"message": "hi"}},
                    {
                        "id": "use",
                        "tool": "echo",
                        "depends_on": ["fetch"],
                        "arguments": {"message": {"$from": "fetch", "path": "message"}},
                    },
                ]
            }
        )
        assert [step.id for step in plan] == ["fetch", "use"]
        assert plan[1].depends_on == ("fetch",)
        assert plan[0].depends_on == ()
        assert plan[1].to_dict()["depends_on"] == ["fetch"]

    def test_dependencies_must_reference_earlier_steps(self) -> None:
        with pytest.raises(ValidationError) as exc:
            parse_task_input(
                {
                    "steps": [
                        {"id": "a", "tool": "echo", "depends_on": ["b"], "arguments": {}},
                        {"id": "b", "tool": "echo", "arguments": {}},
                    ]
                }
            )
        assert exc.value.details["unknown"] == ["b"]

    def test_unknown_dependency_rejected(self) -> None:
        with pytest.raises(ValidationError):
            parse_task_input(
                {"steps": [{"id": "a", "tool": "echo", "depends_on": ["nope"], "arguments": {}}]}
            )

    def test_duplicate_id_rejected(self) -> None:
        with pytest.raises(ValidationError, match="duplicates"):
            parse_task_input(
                {
                    "steps": [
                        {"id": "a", "tool": "echo", "arguments": {}},
                        {"id": "a", "tool": "echo", "arguments": {}},
                    ]
                }
            )

    def test_self_dependency_rejected(self) -> None:
        with pytest.raises(ValidationError, match="itself"):
            parse_task_input(
                {"steps": [{"id": "a", "tool": "echo", "depends_on": ["a"], "arguments": {}}]}
            )

    def test_depends_on_requires_an_id(self) -> None:
        with pytest.raises(ValidationError, match="requires an id"):
            parse_task_input({"steps": [{"tool": "echo", "depends_on": ["x"], "arguments": {}}]})

    def test_duplicate_dependency_rejected(self) -> None:
        with pytest.raises(ValidationError, match="duplicate"):
            parse_task_input(
                {
                    "steps": [
                        {"id": "a", "tool": "echo", "arguments": {}},
                        {"id": "b", "tool": "echo", "depends_on": ["a", "a"], "arguments": {}},
                    ]
                }
            )

    def test_dependency_count_is_bounded(self) -> None:
        steps: list[dict[str, object]] = [
            {"id": f"s{i}", "tool": "echo", "arguments": {}}
            for i in range(MAX_DEPENDENCIES_PER_STEP + 1)
        ]
        steps.append(
            {
                "id": "last",
                "tool": "echo",
                "depends_on": [f"s{i}" for i in range(MAX_DEPENDENCIES_PER_STEP + 1)],
                "arguments": {},
            }
        )
        with pytest.raises(ValidationError, match="at most"):
            parse_task_input({"steps": steps})

    def test_unknown_step_keys_rejected(self) -> None:
        with pytest.raises(ValidationError, match="unknown keys"):
            parse_task_input({"steps": [{"tool": "echo", "arguments": {}, "retries": 3}]})

    def test_step_id_pattern_enforced(self) -> None:
        for bad in ("", "has space", "-leading", "x" * 65, "a/b"):
            with pytest.raises(ValidationError):
                parse_task_input({"steps": [{"id": bad, "tool": "echo", "arguments": {}}]})

    def test_reference_must_be_declared_in_depends_on(self) -> None:
        with pytest.raises(ValidationError) as exc:
            parse_task_input(
                {
                    "steps": [
                        {"id": "a", "tool": "echo", "arguments": {}},
                        {"id": "b", "tool": "echo", "arguments": {"m": {"$from": "a"}}},
                    ]
                }
            )
        assert exc.value.details["undeclared"] == ["a"]

    def test_reference_may_only_target_declared_dependencies(self) -> None:
        with pytest.raises(ValidationError):
            parse_task_input(
                {
                    "steps": [
                        {"id": "a", "tool": "echo", "arguments": {}},
                        {"id": "b", "tool": "echo", "arguments": {}},
                        {
                            "id": "c",
                            "tool": "echo",
                            "depends_on": ["a"],
                            "arguments": {"m": {"$from": "b"}},
                        },
                    ]
                }
            )

    def test_single_step_task_cannot_use_references(self) -> None:
        with pytest.raises(ValidationError, match="single-step"):
            parse_task_input({"tool": "echo", "arguments": {"m": {"$from": "x"}}})

    def test_reference_shape_is_validated(self) -> None:
        with pytest.raises(ValidationError, match="non-empty step id"):
            parse_task_input(
                {
                    "steps": [
                        {"id": "a", "tool": "echo", "arguments": {}},
                        {
                            "id": "b",
                            "tool": "echo",
                            "depends_on": ["a"],
                            "arguments": {"m": {"$from": 1}},
                        },
                    ]
                }
            )
        with pytest.raises(ValidationError, match="path"):
            parse_task_input(
                {
                    "steps": [
                        {"id": "a", "tool": "echo", "arguments": {}},
                        {
                            "id": "b",
                            "tool": "echo",
                            "depends_on": ["a"],
                            "arguments": {"m": {"$from": "a", "path": 3}},
                        },
                    ]
                }
            )

    def test_reference_with_extra_keys_is_not_a_reference(self) -> None:
        # An object that merely contains "$from" alongside other keys is data,
        # not a reference, so it is validated as ordinary arguments.
        plan = parse_task_input(
            {
                "steps": [
                    {"id": "a", "tool": "echo", "arguments": {}},
                    {
                        "id": "b",
                        "tool": "echo",
                        "arguments": {"m": {"$from": "a", "note": "literal"}},
                    },
                ]
            }
        )
        assert plan[1].arguments["m"] == {"$from": "a", "note": "literal"}


class TestReferenceHelpers:
    def test_is_reference(self) -> None:
        assert is_reference({"$from": "a"}) is True
        assert is_reference({"$from": "a", "path": "x"}) is True
        assert is_reference({"$from": "a", "other": 1}) is False
        assert is_reference({"path": "x"}) is False
        assert is_reference("a") is False
        assert is_reference(None) is False

    def test_collect_references(self) -> None:
        found = collect_references(
            {"a": {"$from": "one"}, "b": [{"c": {"$from": "two", "path": "k"}}], "d": 1}
        )
        assert found == {"one", "two"}


class TestResolveArguments:
    def test_resolves_path_and_whole_output(self) -> None:
        outputs = {"fetch": {"data": {"items": [{"name": "first"}, {"name": "second"}]}}}
        resolved = resolve_arguments(
            {
                "whole": {"$from": "fetch"},
                "nested": {"$from": "fetch", "path": "data.items[1].name"},
                "negative": {"$from": "fetch", "path": "data.items[-1].name"},
                "literal": 7,
            },
            outputs,
        )
        assert resolved == {
            "whole": {"data": {"items": [{"name": "first"}, {"name": "second"}]}},
            "nested": "second",
            "negative": "second",
            "literal": 7,
        }

    def test_resolves_references_inside_lists(self) -> None:
        resolved = resolve_arguments(
            {"items": [{"$from": "a", "path": "v"}, "plain"]}, {"a": {"v": 1}}
        )
        assert resolved == {"items": [1, "plain"]}

    def test_resolution_does_not_mutate_the_source(self) -> None:
        source = {"data": {"items": [1, 2]}}
        outputs = {"fetch": source}
        resolved = resolve_arguments({"copy": {"$from": "fetch"}}, outputs)
        resolved["copy"]["data"]["items"].append(3)
        assert source == {"data": {"items": [1, 2]}}

    def test_missing_step_output_raises(self) -> None:
        with pytest.raises(UnresolvedReferenceError) as exc:
            resolve_arguments({"m": {"$from": "gone"}}, {})
        assert exc.value.details["step_id"] == "gone"

    def test_missing_key_raises(self) -> None:
        with pytest.raises(UnresolvedReferenceError, match="no key"):
            resolve_arguments({"m": {"$from": "a", "path": "missing"}}, {"a": {"v": 1}})

    def test_index_errors_raise(self) -> None:
        with pytest.raises(UnresolvedReferenceError, match="out of range"):
            resolve_arguments({"m": {"$from": "a", "path": "items[5]"}}, {"a": {"items": [1]}})
        with pytest.raises(UnresolvedReferenceError, match="not a list index"):
            resolve_arguments({"m": {"$from": "a", "path": "items[x]"}}, {"a": {"items": [1]}})

    def test_scalar_traversal_raises(self) -> None:
        with pytest.raises(UnresolvedReferenceError, match="cannot read"):
            resolve_arguments({"m": {"$from": "a", "path": "v.x"}}, {"a": {"v": 1}})

    def test_none_output_is_a_valid_checkpoint(self) -> None:
        assert resolve_arguments({"m": {"$from": "a"}}, {"a": None}) == {"m": None}
