"""Compare equivalent synthetic SQLite span writes with and without metric batching."""
import platform
import statistics
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent_observability import Scope, SQLiteTelemetryStore


def run(store,scope,count,batched):
    stamp=datetime(2025,1,1,tzinfo=timezone.utc).isoformat(timespec='microseconds')
    times=[]
    for _ in range(count):
        trace=uuid.uuid4().hex; span=uuid.uuid4().hex
        start={'trace_id':trace,'span_id':span,'parent_id':None,'kind':'task','operation':'execute','started_at':stamp}
        finish={'ended_at':stamp,'duration_ms':1.0,'status':'ok','failure_class':'none'}
        attrs={'kind':'task','operation':'execute','status':'ok'}
        metrics=[{'name':'execution.count','value':1,'attributes':attrs,'trace_id':trace,'span_id':span,'at':stamp},
                 {'name':'execution.duration_ms','value':1,'attributes':attrs,'trace_id':trace,'span_id':span,'at':stamp}]
        tick=time.perf_counter()
        store.begin_span(scope,start)
        if batched: store.finish_span(scope,span,finish,metrics)
        else:
            # Reconstructed unbatched reference, not a previous repository version.
            store.finish_span(scope,span,finish,[])
            for metric in metrics: store.write_metric(scope,metric)
        times.append((time.perf_counter()-tick)*1000)
    return times


def main():
    count=int(sys.argv[1]) if len(sys.argv)>1 else 200
    if count<1: raise ValueError('positive iteration count required')
    with tempfile.TemporaryDirectory() as directory:
        scope=Scope('synthetic','benchmark')
        before=SQLiteTelemetryStore(str(Path(directory)/'before.db'))
        after=SQLiteTelemetryStore(str(Path(directory)/'after.db'))
        a=run(before,scope,count,False); b=run(after,scope,count,True)
        def summary(store):
            spans=store.spans(scope); metrics=store.metrics(scope)
            return (len(spans),sorted((m['name'],m['value']) for m in metrics),sum(s['status']=='ok' for s in spans))
        equivalent=summary(before)==summary(after)
        print(f'Python {platform.python_version()} {platform.system()} {platform.machine()}, iterations={count}')
        print(f'unbatched median={statistics.median(a):.3f} ms total={sum(a):.3f} ms')
        print(f'batched   median={statistics.median(b):.3f} ms total={sum(b):.3f} ms')
        print(f'equivalent span/metric counts and values: {equivalent}')
        if not equivalent: raise SystemExit(1)


if __name__=='__main__': main()
