"""A local deterministic mock provider. No network or real model is used."""
from pathlib import Path
from tempfile import TemporaryDirectory
from agent_models import (BudgetLimits, Capabilities, InMemoryBudgetLedger, ModelInfo, ModelRegistry,
                          ModelRequest, ModelResponse, ModelRouter, ProviderInfo, ProviderOutcome,
                          RoutingPolicy, SQLitePerformanceStore, Usage)


class SyntheticProvider:
    def generate(self, model_id, request, *, timeout, cancel):
        return ProviderOutcome('ok', ModelResponse(text='Synthetic response', usage=Usage(4, 2), finish_reason='stop'))


def main():
    registry = ModelRegistry()
    registry.register_provider(ProviderInfo('synthetic', version='test-v1', available=True))
    registry.register_model(ModelInfo('synthetic','model-a',Capabilities(text_generation=True),
                                      context_window=1000,available=True))
    ledger = InMemoryBudgetLedger(); ledger.configure('example', BudgetLimits(max_requests=5,max_tokens=1000))
    with TemporaryDirectory() as directory:
        metrics = SQLitePerformanceStore(str(Path(directory) / 'metrics.db'))
        router = ModelRouter(registry, {'synthetic':SyntheticProvider()}, ledger, metrics,
                             {'example':RoutingPolicy(max_output_tokens=100)})
        result = router.route('example','task-1',ModelRequest('example','Hello.',input_tokens_upper_bound=20,max_output_tokens=10))
        print('Status:',result.status,'provider:',result.provider_id,'response:',result.response.text)
        print('Reported tokens:',ledger.snapshot('example').spent_tokens,'; pricing: unknown')


if __name__ == '__main__': main()
