"""Controlled crash fixture: exits after the running checkpoint, without completing."""
import os
import sys
from pathlib import Path
from agent_workflow import SQLiteWorkflowStore, WorkflowEngine


class CrashExecutor:
    def execute(self, request):
        Path(sys.argv[1] + '.marker').write_text(request.idempotency_key)
        os._exit(23)


if __name__ == '__main__':
    WorkflowEngine(SQLiteWorkflowStore(sys.argv[1]), CrashExecutor()).run('alice', sys.argv[2])
