"""Documentation must describe the implementation, not a plan.

These tests read the Markdown in ``docs/`` (and ``.env.example``) and compare
it with the code: the route table, the environment variables the runtime
names, the settings defaults, the lifecycle state machines and the tool
tables.  A documented endpoint that does not exist, a variable the code never
names, a default that has drifted or a transition table that no longer
matches the state machine fails here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from agent_core.api.openapi import ROUTES
from agent_core.config import Settings
from agent_core.lifecycle import machines
from agent_core.tools.base import RiskLevel, ToolSpec
from agent_core.tools.builtin import make_default_registry
from agent_core.tools.memory import MemoryRecallTool, MemoryRememberTool

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
API_MD = (DOCS / "API.md").read_text()
CONFIG_MD = (DOCS / "CONFIGURATION.md").read_text()
LIFECYCLE_MD = (DOCS / "LIFECYCLE.md").read_text()
TOOLS_MD = (DOCS / "TOOLS.md").read_text()
ENV_EXAMPLE = (ROOT / ".env.example").read_text()

VERBS = "GET|POST|PUT|PATCH|DELETE"


def _normalise(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path.rstrip("/") or "/")


def _expand(method: str, path: str) -> list[tuple[str, str]]:
    """Expand ``{activate|idle|close|fail}`` shorthands; normalise parameters."""
    path = path.rstrip(".,;:)")
    shorthand = re.search(r"\{([A-Za-z_]+(?:\|[A-Za-z_]+)+)\}", path)
    if shorthand:
        return [
            item
            for alternative in shorthand.group(1).split("|")
            for item in _expand(
                method, path[: shorthand.start()] + alternative + path[shorthand.end() :]
            )
        ]
    path = path.replace("[id]", "{x}").replace("{id}", "{x}").replace("{…}", "{x}")
    return [(method, _normalise(path))]


def _documented_routes(text: str) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for method, path in re.findall(rf"\b({VERBS})\s+(/[A-Za-z0-9_./{{}}|…-]*)", text):
        if path == "/" or path.startswith("/v1/"):
            found.update(_expand(method, path))
    return found


def _names(folder: Path) -> set[str]:
    names: set[str] = set()
    for path in folder.rglob("*.py"):
        names.update(re.findall(r"[\"'](AGENT_CORE_[A-Z0-9_]+)[\"']", path.read_text()))
    return names


def _same_default(actual: object, documented: str) -> bool:
    if str(actual).lower() == documented.lower():
        return True
    try:
        return float(str(actual)) == float(documented)
    except ValueError:
        return False


_FIELD_ALIASES = {"AGENT_CORE_PROVIDER_FALLBACKS": "model_fallbacks"}
_DEFAULTS = Settings.from_env({})


def _field_of(name: str) -> str | None:
    if name in _FIELD_ALIASES:
        return _FIELD_ALIASES[name]
    if not name.startswith("AGENT_CORE_"):
        return None
    field = name[len("AGENT_CORE_") :].lower()
    return field if hasattr(_DEFAULTS, field) else None


def _transition_table(heading: str) -> dict[str, set[str]]:
    """The ``| From | Allowed to |`` table that follows ``heading``."""
    rows: dict[str, set[str]] = {}
    for line in LIFECYCLE_MD[LIFECYCLE_MD.index(heading) :].splitlines()[1:]:
        if line.startswith(("## ", "### ")):
            break
        if not line.startswith("| `"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 2 or cells[0] == "From":
            continue
        targets = {
            target.strip().strip("`")
            for target in cells[1].split(",")
            if target.strip() and target.strip() != "—"
        }
        rows[cells[0].strip("`")] = targets
    return rows


def _tool_row(text: str, name: str) -> list[str]:
    for line in text.splitlines():
        if line.startswith(f"| `{name}` |"):
            return [cell.strip() for cell in line.strip().strip("|").split("|")]
    raise AssertionError(f"no table row for {name}")


def _clean(cell: str) -> str:
    return cell.replace("*", "").replace("`", "").strip().lower()


def _assert_row(spec: ToolSpec, row: list[str]) -> None:
    assert _clean(row[1]) == ("yes" if spec.sensitive else "no"), f"{spec.name}: sensitive"
    assert _clean(row[2]) == spec.risk.value, f"{spec.name}: risk"


ALL_DOCUMENTS = [*sorted(path.name for path in DOCS.glob("*.md")), "README.md"]


def _read(name: str) -> str:
    return (ROOT / name if name == "README.md" else DOCS / name).read_text()


BUILTIN_SPECS = make_default_registry().list_specs()
MEMORY_SPECS = [MemoryRememberTool().spec, MemoryRecallTool().spec]


class TestEndpoints:
    def test_every_route_is_mentioned_in_the_api_reference(self) -> None:
        missing = [f"{route.method} {route.path}" for route in ROUTES if route.path not in API_MD]
        assert missing == []

    def test_the_api_reference_describes_no_route_that_does_not_exist(self) -> None:
        real = {(route.method, _normalise(route.path)) for route in ROUTES}
        phantom = sorted(_documented_routes(API_MD) - real)
        assert phantom == []

    @pytest.mark.parametrize("name", ALL_DOCUMENTS)
    def test_no_document_invents_a_route(self, name: str) -> None:
        real = {(route.method, _normalise(route.path)) for route in ROUTES}
        assert sorted(_documented_routes(_read(name)) - real) == []

    @pytest.mark.parametrize("name", ALL_DOCUMENTS)
    def test_no_document_invents_a_variable(self, name: str) -> None:
        known = _names(ROOT / "agent_core") | _names(ROOT / "tests") | {"GEMINI_API_KEY"}
        assert sorted(set(re.findall(r"AGENT_CORE_[A-Z0-9_]+", _read(name))) - known) == []


class TestConfiguration:
    def test_every_variable_the_runtime_names_is_documented(self) -> None:
        runtime = _names(ROOT / "agent_core") | {"GEMINI_API_KEY"}
        documented = set(re.findall(r"AGENT_CORE_[A-Z0-9_]+", CONFIG_MD)) | {"GEMINI_API_KEY"}
        assert sorted(runtime - documented) == []

    def test_every_documented_variable_is_named_by_the_runtime_or_the_tests(self) -> None:
        known = _names(ROOT / "agent_core") | _names(ROOT / "tests") | {"GEMINI_API_KEY"}
        documented = set(re.findall(r"AGENT_CORE_[A-Z0-9_]+", CONFIG_MD)) | {"GEMINI_API_KEY"}
        assert sorted(documented - known) == []

    def test_every_variable_the_runtime_names_is_in_the_env_example(self) -> None:
        runtime = _names(ROOT / "agent_core") | {"GEMINI_API_KEY"}
        listed = set(re.findall(r"AGENT_CORE_[A-Z0-9_]+", ENV_EXAMPLE)) | {"GEMINI_API_KEY"}
        assert sorted(runtime - listed) == []

    def test_env_example_defaults_match_the_settings_defaults(self) -> None:
        mismatches = []
        for line in ENV_EXAMPLE.splitlines():
            match = re.match(r"^(AGENT_CORE_[A-Z0-9_]+)=(.*)$", line.strip())
            if not match:
                continue
            field = _field_of(match.group(1))
            if field is None:
                continue
            actual = getattr(_DEFAULTS, field)
            if not _same_default(actual, match.group(2).strip()):
                mismatches.append(
                    f"{match.group(1)}={match.group(2).strip()!r} (default {actual!r})"
                )
        assert mismatches == []

    def test_configuration_reference_defaults_match_the_settings_defaults(self) -> None:
        mismatches = []
        for name, cell in re.findall(
            r"^\| `(AGENT_CORE_[A-Z0-9_]+|GEMINI_API_KEY)` \| `([^`]*)` \|", CONFIG_MD, re.M
        ):
            field = _field_of(name)
            if field is None or cell.strip() in (
                "unset",
                "empty",
                "built-in defaults",
                "catalogue default",
            ):
                continue
            actual = getattr(_DEFAULTS, field)
            if not _same_default(actual, cell.strip()):
                mismatches.append(f"{name} default {cell.strip()!r} (actual {actual!r})")
        assert mismatches == []


class TestLifecycle:
    @pytest.mark.parametrize(
        ("heading", "table"),
        [
            ("## Agent\n", machines.AGENT_TRANSITIONS),
            ("## Session\n", machines.SESSION_TRANSITIONS),
            ("## Task\n", machines.TASK_TRANSITIONS),
        ],
        ids=["agent", "session", "task"],
    )
    def test_transition_table_matches_the_state_machine(self, heading: str, table: object) -> None:
        documented = _transition_table(heading)
        actual = {
            str(state): {str(target) for target in targets} for state, targets in table.items()
        }  # type: ignore[attr-defined]
        assert documented == actual


class TestToolTables:
    @pytest.mark.parametrize("spec", BUILTIN_SPECS + MEMORY_SPECS, ids=lambda spec: spec.name)
    def test_api_reference_rows_match_the_specs(self, spec: ToolSpec) -> None:
        _assert_row(spec, _tool_row(API_MD, spec.name))

    @pytest.mark.parametrize("spec", BUILTIN_SPECS, ids=lambda spec: spec.name)
    def test_tools_reference_rows_match_the_specs(self, spec: ToolSpec) -> None:
        _assert_row(spec, _tool_row(TOOLS_MD, spec.name))

    @pytest.mark.parametrize("spec", MEMORY_SPECS, ids=lambda spec: spec.name)
    def test_memory_tools_are_described_with_their_risk(self, spec: ToolSpec) -> None:
        assert f"`{spec.name}` (risk `{spec.risk.value}`)" in TOOLS_MD
        assert _tool_row(TOOLS_MD, spec.name)[0] == f"`{spec.name}`"

    def test_the_approval_rule_is_stated_the_way_the_code_computes_it(self) -> None:
        for spec in BUILTIN_SPECS + MEMORY_SPECS:
            assert spec.requires_approval == (
                spec.sensitive or spec.risk in (RiskLevel.HIGH, RiskLevel.CRITICAL)
            )
        assert "sensitive or risk >= high" in TOOLS_MD


class TestLinks:
    def test_relative_links_resolve(self) -> None:
        broken = []
        for name in ALL_DOCUMENTS:
            for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", _read(name)):
                if target.startswith(("http://", "https://", "mailto:")):
                    continue
                base = ROOT if name == "README.md" else DOCS
                if not (base / target).exists() and not (ROOT / target).exists():
                    broken.append(f"{name} -> {target}")
        assert broken == []

    def test_the_readme_links_every_document(self) -> None:
        readme = (ROOT / "README.md").read_text()
        missing = [path.name for path in sorted(DOCS.glob("*.md")) if path.name not in readme]
        assert missing == []


class TestOperatorRouteCountClaims:
    """Documents that state the operator-route count must match the OpenAPI spec.

    The count was stale ("thirteen") while 28 routes are operator-gated. These checks derive
    the number from the spec and fail if a live document drifts from it again.
    """

    def _operator_count(self) -> int:
        from agent_core.api.openapi import ROUTES

        return sum(1 for route in ROUTES if route.auth == "operator")

    @pytest.mark.parametrize("name", ["README.md", "SECURITY.md"])
    def test_no_document_keeps_the_stale_thirteen_claim(self, name: str) -> None:
        text = _read(name)
        assert "thirteen operator" not in text.lower()
        assert "thirteen operator routes" not in text.lower()

    def test_readme_states_the_source_derived_operator_count(self) -> None:
        expected = f"{self._operator_count()} operator-only routes"
        assert expected in _read("README.md")

    def test_multi_agent_acceptance_states_the_source_derived_non_public_count(self) -> None:
        from agent_core.api.openapi import ROUTES

        public = {"/", "/ui/agent-core-control-panel-fa.html", "/v1/health", "/v1/version"}
        non_public = sum(1 for route in ROUTES if route.path not in public)
        assert f"All {non_public} non-public routes" in _read("MULTI_AGENT_ACCEPTANCE.md")
