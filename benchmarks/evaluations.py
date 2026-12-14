"""Run the synthetic deterministic rubric suite and compare the checked-in baseline."""
import json
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent_observability import compare_baseline, run_benchmark


def main():
    directory=Path(__file__).with_name('datasets')
    report=run_benchmark(json.loads((directory/'observability.json').read_text()))
    baseline=json.loads((directory/'observability-baseline.json').read_text())
    regressions=compare_baseline(report,baseline)
    print(json.dumps({'report':report,'regressions':regressions},indent=2,sort_keys=True))
    return bool(regressions)


if __name__=='__main__': sys.exit(main())
