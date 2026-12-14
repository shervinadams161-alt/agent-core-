"""Report statically declared first-party imports and package-level cycles.

This is an AST inventory, not proof about dynamic imports or runtime initialization.
"""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = tuple(sorted(p.name for p in ROOT.glob('agent_*') if p.is_dir() and (p / '__init__.py').exists()))


def main():
    edges = {p: set() for p in PACKAGES}
    for package in PACKAGES:
        for path in sorted((ROOT / package).rglob('*.py')):
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    modules = [node.module]
                else:
                    continue
                for module in modules:
                    target = module.split('.')[0]
                    if target in edges and target != package: edges[package].add(target)
    print('Static cross-package imports:')
    for source in PACKAGES:
        print(f"  {source}: {', '.join(sorted(edges[source])) or '(none)'}")
    # Reachability per vertex, then group mutually reachable packages (SCCs).
    def reachable(start):
        seen = set(); stack = list(edges[start])
        while stack:
            item = stack.pop()
            if item in seen: continue
            seen.add(item); stack.extend(edges[item] - seen)
        return seen
    reach = {p: reachable(p) for p in PACKAGES}
    remaining = set(PACKAGES); cycles = []
    while remaining:
        start = min(remaining)
        group = {p for p in remaining if p == start or (p in reach[start] and start in reach[p])}
        remaining -= group
        if len(group) > 1: cycles.append(sorted(group))
    print('Cross-package cycles:', cycles or 'none')
    return bool(cycles)


if __name__ == '__main__': raise SystemExit(main())
