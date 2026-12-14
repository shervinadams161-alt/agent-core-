"""Synthetic, opt-in tracing example with no free-form payload logging."""
from pathlib import Path
from tempfile import TemporaryDirectory
from agent_observability import Scope, SQLiteTelemetryStore, Tracer, summarize


def main():
    with TemporaryDirectory() as directory:
        scope=Scope('synthetic-user','synthetic-project')
        store=SQLiteTelemetryStore(str(Path(directory)/'telemetry.db'))
        tracer=Tracer(store,scope)
        with tracer.span('workflow','run'):
            with tracer.span('task','execute'):
                tracer.log('INFO','diagnostic',{'kind':'task','operation':'execute','prompt':'this is filtered'})
        report=summarize(store,scope)
        print('Traced spans:',report['spans'],'success rate:',report['success_rate'])


if __name__=='__main__': main()
