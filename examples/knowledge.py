"""Local-only synthetic research and citation example."""
from pathlib import Path
from tempfile import TemporaryDirectory
from agent_knowledge import (AnswerClaim, Citation, DraftAnswer, HybridKnowledgeRetriever, RAGPipeline,
                             ResearchOrchestrator, SQLiteKnowledgeIndex, SQLiteResearchStore, Scope, SearchQuery)


class ExampleAnswer:
    def generate(self, question, evidence):
        # A deterministic fixture, not a factual verifier or a language model.
        first = evidence[0]
        return DraftAnswer((AnswerClaim('The source states a synthetic measurement.',
                                        (Citation(first.citation_id, first.text),)),))


def main():
    with TemporaryDirectory() as directory:
        scope = Scope('example-user', 'example-project')
        index = SQLiteKnowledgeIndex(str(Path(directory) / 'knowledge.db'))
        index.ingest(scope, 'synthetic-note', b'The synthetic reef temperature is 20 C.', 'text',
                     source_uri='local:synthetic-note', metadata={'type':'synthetic'})
        retriever = HybridKnowledgeRetriever(index)
        research = ResearchOrchestrator(SQLiteResearchStore(index), retriever)
        plan = research.plan(scope, 'What is the synthetic reef temperature?')
        print('Open research questions:', research.progress(scope, plan)['gaps'])
        result = RAGPipeline(retriever, ExampleAnswer()).answer(scope, SearchQuery('reef temperature'), max_context_chars=200)
        print('Citation valid:', result.evaluation.citation_valid, '; factuality verified:', result.evaluation.factuality_verified)
        print('Source:', result.sources[0].document.source_uri)


if __name__ == '__main__': main()
