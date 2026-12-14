"""Opt-in integration with Agent Core's structured RAG answer interface."""
from __future__ import annotations

import json
from agent_knowledge import AnswerClaim, Citation, DraftAnswer, EvidenceExcerpt
from .contracts import ModelRequest
from .router import ModelRouter

_SCHEMA = {
    'type':'object', 'properties': {
        'claims': {'type':'array', 'minItems':1, 'maxItems':100, 'items': {
            'type':'object', 'properties': {
                'text': {'type':'string', 'minLength':1, 'maxLength':10000},
                'citations': {'type':'array', 'minItems':1, 'maxItems':50, 'items': {
                    'type':'object', 'properties': {'citation_id': {'type':'string','minLength':1,'maxLength':20},
                                                    'quote': {'type':'string','minLength':1,'maxLength':20000}},
                    'required':['citation_id','quote']}}}, 'required':['text','citations']}}}, 'required':['claims']}


class RoutedAnswerGenerator:
    """Bridge for RAG; the host must set a safe bound and authorize provider data access."""
    def __init__(self, router: ModelRouter, *, account: str, task_id: str, task_type: str,
                 input_tokens_upper_bound: int, max_output_tokens: int):
        self.router,self.account,self.task_id,self.task_type = router,account,task_id,task_type
        self.input_tokens_upper_bound,self.max_output_tokens = input_tokens_upper_bound,max_output_tokens

    def generate(self, question: str, evidence: tuple[EvidenceExcerpt,...]) -> DraftAnswer:
        context = tuple(json.dumps({'citation_id':e.citation_id,'text':e.text},ensure_ascii=True) for e in evidence)
        request = ModelRequest(self.task_type,question,self.input_tokens_upper_bound,self.max_output_tokens,
                               context=context,output_schema=_SCHEMA)
        result = self.router.route(self.account,self.task_id,request)
        if result.status != 'ok' or result.response is None: raise RuntimeError('model routing failed')
        data = result.response.structured
        return DraftAnswer(tuple(AnswerClaim(c['text'],tuple(Citation(x['citation_id'],x['quote']) for x in c['citations'])) for c in data['claims']))
