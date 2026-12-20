#!/usr/bin/env python3
"""Stdlib-only pytest-compatible runner for executing tests when pytest is not installed."""

from __future__ import annotations

import contextlib
import importlib.util
import inspect
import io
import os
import shutil
import sys
import tempfile
import traceback
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any


class SkipTest(Exception):
    pass


class _ExcInfo:
    def __init__(self) -> None:
        self.value: BaseException | None = None
        self.type: type[BaseException] | None = None
        self.tb: Any = None


@contextlib.contextmanager
def _raises(
    expected: type[BaseException] | tuple[type[BaseException], ...], match: str | None = None
):
    import re

    info = _ExcInfo()
    try:
        yield info
    except expected as exc:
        info.value = exc
        info.type = type(exc)
        info.tb = exc.__traceback__
        if match is not None and not re.search(match, str(exc)):
            raise AssertionError(f"Regex {match!r} did not match {str(exc)!r}") from exc
    else:
        raise AssertionError(f"Did not raise {expected}")


class _MonkeyPatch:
    def __init__(self) -> None:
        self._undo: list[Callable[[], None]] = []

    def setattr(self, target: Any, name: str, value: Any = ..., raising: bool = True) -> None:
        if isinstance(target, str):
            parts = target.rsplit(".", 1)
            mod = importlib.import_module(parts[0])
            attr = parts[1]
            value = name
            target, name = mod, attr
        old = getattr(target, name, None)
        existed = hasattr(target, name)
        if not existed and raising:
            raise AttributeError(name)
        setattr(target, name, value)
        self._undo.append(lambda: setattr(target, name, old) if existed else delattr(target, name))

    def setenv(self, name: str, value: str) -> None:
        existed = name in os.environ
        old = os.environ.get(name)
        os.environ[name] = value
        self._undo.append(
            lambda: os.environ.__setitem__(name, old)
            if existed and old is not None
            else os.environ.pop(name, None)
        )

    def delenv(self, name: str, raising: bool = True) -> None:
        if name not in os.environ:
            if raising:
                raise KeyError(name)
            return
        old = os.environ.pop(name)
        self._undo.append(lambda: os.environ.__setitem__(name, old))

    def undo(self) -> None:
        while self._undo:
            self._undo.pop()()


class _Capsys:
    def __init__(self, out: io.StringIO, err: io.StringIO) -> None:
        self._out = out
        self._err = err

    def readouterr(self) -> Any:
        from collections import namedtuple

        Cap = namedtuple("Capture", ["out", "err"])
        o = self._out.getvalue()
        e = self._err.getvalue()
        self._out.seek(0)
        self._out.truncate(0)
        self._err.seek(0)
        self._err.truncate(0)
        return Cap(o, e)


def _install_pytest_shim() -> dict[str, Callable[..., Any]]:
    fixtures: dict[str, Callable[..., Any]] = {}
    mod = types.ModuleType("pytest")

    def fixture(func: Callable[..., Any] | None = None, **kwargs: Any):
        def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
            fixtures[fn.__name__] = fn
            fn._is_pytest_fixture = True  # type: ignore[attr-defined]
            fn._fixture_params = kwargs.get("params")  # type: ignore[attr-defined]
            fn._fixture_autouse = bool(kwargs.get("autouse", False))  # type: ignore[attr-defined]
            return fn

        if func is not None and callable(func):
            return deco(func)
        return deco

    class _Mark:
        def skipif(self, cond: bool, reason: str = ""):
            class _SkipDeco:
                def __init__(self, c: bool, r: str) -> None:
                    self._skip_reason = (r or "skipif") if c else None

                def __call__(self, fn: Any) -> Any:
                    if self._skip_reason:
                        fn._skip_reason = self._skip_reason
                    return fn

            return _SkipDeco(cond, reason)

        def skip(self, reason: str = ""):
            def deco(fn: Any) -> Any:
                fn._skip_reason = reason or "skip"
                return fn

            return deco

        def parametrize(self, argnames: str | list[str], argvalues: list[Any], ids: Any = None):
            def deco(fn: Any) -> Any:
                existing = getattr(fn, "_parametrize", [])
                existing.append((argnames, argvalues))
                fn._parametrize = existing
                return fn

            return deco

        def __getattr__(self, name: str) -> Any:
            def deco(*args: Any, **kwargs: Any):
                def inner(fn: Any) -> Any:
                    return fn

                return inner

            return deco

    def skip(reason: str = "") -> None:
        raise SkipTest(reason)

    def fail(msg: str = "") -> None:
        raise AssertionError(msg)

    def approx(val: float, rel: float = 1e-6, abs: float = 1e-12) -> Any:
        class _Approx:
            def __eq__(self, other: object) -> bool:
                if not isinstance(other, int | float):
                    return False
                tol = max(abs, rel * max(abs_f(val), abs_f(other)))
                return abs_f(val - other) <= tol

        abs_f = __builtins__["abs"] if isinstance(__builtins__, dict) else __builtins__.abs
        return _Approx()

    mod.fixture = fixture  # type: ignore[attr-defined]
    mod.raises = _raises  # type: ignore[attr-defined]
    mod.mark = _Mark()  # type: ignore[attr-defined]
    mod.skip = skip  # type: ignore[attr-defined]
    mod.fail = fail  # type: ignore[attr-defined]
    mod.approx = approx  # type: ignore[attr-defined]
    mod.FixtureRequest = Any  # type: ignore[attr-defined]
    mod.CaptureFixture = Any  # type: ignore[attr-defined]
    sys.modules["pytest"] = mod
    return fixtures


def _resolve_fixture(
    name: str,
    fixtures: dict[str, Callable[..., Any]],
    cache: dict[str, Any],
    exit_stack: contextlib.ExitStack,
    tmp_root: Path,
    monkeypatch: _MonkeyPatch,
    capsys: _Capsys,
) -> Any:
    if name in cache:
        return cache[name]
    if name == "tmp_path":
        p = tmp_root / f"tmp_{len(cache)}"
        p.mkdir(parents=True, exist_ok=True)
        cache[name] = p
        return p
    if name == "monkeypatch":
        cache[name] = monkeypatch
        return monkeypatch
    if name == "capsys":
        cache[name] = capsys
        return capsys
    if name == "request":
        return cache.get("_request_obj")
    fn = fixtures.get(name)
    if fn is None:
        raise KeyError(f"Unknown fixture: {name}")
    sig = inspect.signature(fn)
    kwargs = {
        param: _resolve_fixture(param, fixtures, cache, exit_stack, tmp_root, monkeypatch, capsys)
        for param in sig.parameters
    }
    if inspect.isgeneratorfunction(fn):
        gen = fn(**kwargs)
        val = next(gen)

        def _cleanup() -> None:
            with contextlib.suppress(StopIteration):
                next(gen)

        exit_stack.callback(_cleanup)
    else:
        val = fn(**kwargs)
    cache[name] = val
    return val


def _load_module(path: Path, root: Path) -> types.ModuleType:
    rel = path.relative_to(root).with_suffix("")
    mod_name = ".".join(rel.parts)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    root = Path.cwd()
    sys.path.insert(0, str(root))
    fixtures = _install_pytest_shim()

    # Load root conftest
    conftest = root / "tests" / "conftest.py"
    if conftest.exists():
        _load_module(conftest, root)

    test_files = sorted(
        p for p in (root / "tests").rglob("test_*.py") if "real_gemini" not in p.parts
    )

    passed = 0
    failed = 0
    skipped = 0
    failures: list[tuple[str, str]] = []

    for tf in test_files:
        local_fixtures = dict(fixtures)
        mod = _load_module(tf, root)
        mod_skip = getattr(mod, "pytestmark", None)
        mod_skip_reason = None
        if mod_skip is not None:
            marks = mod_skip if isinstance(mod_skip, list | tuple) else [mod_skip]
            for m in marks:
                if getattr(m, "_skip_reason", None):
                    mod_skip_reason = m._skip_reason
        # Collect module-level fixtures
        for attr_name in dir(mod):
            obj = getattr(mod, attr_name)
            if getattr(obj, "_is_pytest_fixture", False):
                local_fixtures[attr_name] = obj

        # Collect test callables
        cases: list[tuple[str, Callable[..., Any], Any, dict[str, Any]]] = []
        for attr_name in dir(mod):
            obj = getattr(mod, attr_name)
            if attr_name.startswith("test_") and callable(obj):
                cases.append((f"{tf.relative_to(root)}::{attr_name}", obj, None, local_fixtures))
            elif attr_name.startswith("Test") and inspect.isclass(obj):
                inst = obj()
                cls_fixtures = dict(local_fixtures)
                for mname in dir(obj):
                    mobj = getattr(obj, mname)
                    if getattr(mobj, "_is_pytest_fixture", False):
                        cls_fixtures[mname] = getattr(inst, mname)
                for mname in dir(inst):
                    if mname.startswith("test_") and callable(getattr(inst, mname)):
                        cases.append(
                            (
                                f"{tf.relative_to(root)}::{attr_name}::{mname}",
                                getattr(inst, mname),
                                obj,
                                cls_fixtures,
                            )
                        )

        for name, fn, cls, case_fixtures in cases:
            if mod_skip_reason:
                skipped += 1
                continue
            skip_reason = getattr(fn, "_skip_reason", None) or (
                getattr(cls, "_skip_reason", None) if cls else None
            )
            if skip_reason:
                skipped += 1
                continue

            param_sets: list[dict[str, Any]] = [{}]
            for argnames, argvalues in reversed(getattr(fn, "_parametrize", [])):
                names = (
                    [a.strip() for a in argnames.split(",")]
                    if isinstance(argnames, str)
                    else list(argnames)
                )
                new_sets: list[dict[str, Any]] = []
                for ps in param_sets:
                    for val in argvalues:
                        vals = val if len(names) > 1 else (val,)
                        merged = dict(ps)
                        for k, v in zip(names, vals, strict=False):
                            merged[k] = v
                        new_sets.append(merged)
                param_sets = new_sets

            for idx, pset in enumerate(param_sets):
                case_label = f"{name}[{idx}]" if len(param_sets) > 1 else name
                tmp_dir = Path(tempfile.mkdtemp(prefix="ac_test_"))
                mp = _MonkeyPatch()
                out_buf, err_buf = io.StringIO(), io.StringIO()
                capsys = _Capsys(out_buf, err_buf)
                try:
                    # Check if any needed fixture has params
                    sig = inspect.signature(fn)
                    param_fixture_combos: list[dict[str, Any]] = [{}]
                    for pname in sig.parameters:
                        if pname not in pset and pname in case_fixtures:
                            fparams = getattr(case_fixtures[pname], "_fixture_params", None)
                            if fparams:
                                param_fixture_combos = [
                                    {**c, pname: fv} for c in param_fixture_combos for fv in fparams
                                ]
                    for fcombo in param_fixture_combos:
                        with contextlib.ExitStack() as stack:
                            cache: dict[str, Any] = {}

                            class _Req:
                                def __init__(self, pv: Any = None) -> None:
                                    self.param = pv

                            if fcombo:
                                cache["_request_obj"] = _Req(next(iter(fcombo.values())))
                            else:
                                cache["_request_obj"] = _Req(None)
                            kwargs = {}
                            for af_name, af_fn in case_fixtures.items():
                                if getattr(af_fn, "_fixture_autouse", False):
                                    _resolve_fixture(
                                        af_name, case_fixtures, cache, stack, tmp_dir, mp, capsys
                                    )
                            for p in sig.parameters:
                                if p in pset:
                                    kwargs[p] = pset[p]
                                else:
                                    kwargs[p] = _resolve_fixture(
                                        p, case_fixtures, cache, stack, tmp_dir, mp, capsys
                                    )
                            with (
                                contextlib.redirect_stdout(out_buf),
                                contextlib.redirect_stderr(err_buf),
                            ):
                                fn(**kwargs)
                        passed += 1
                except SkipTest:
                    skipped += 1
                except BaseException:
                    failed += 1
                    failures.append((case_label, traceback.format_exc()))
                finally:
                    mp.undo()
                    shutil.rmtree(tmp_dir, ignore_errors=True)

    print(f"TEST_SUMMARY: PASSED={passed} FAILED={failed} SKIPPED={skipped}")
    for label, tb in failures[:10]:
        print(f"\n--- FAIL: {label} ---\n{tb}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
