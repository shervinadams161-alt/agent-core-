# Development

Python 3.10+; no external package installation is required for the deterministic suite. From the repository root:

```sh
python scripts/audit_imports.py
python -m unittest discover -s tests -v
python -m examples.basic
python -m examples.tools
python -m examples.workflows
python -m examples.knowledge
python -m examples.models
python -m examples.observability
python benchmarks/evaluations.py
git diff --check
```

CI runs the import inventory, tests, examples and evaluation benchmark on Python 3.10–3.13. The import script checks statically declared *cross-package* edges and fails on package-level cycles, not internal or dynamic cycles. Tests use deterministic local fixtures and mocks and do not test deployment, live providers or adversarial multi-tenant authentication. Add regression tests for each fixed defect, keep secrets and generated stores out of Git, and preserve existing data formats and APIs.
