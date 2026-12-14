"""Export sanitized InfraOps workflow trees to the opt-in LangSmith project."""

from datetime import datetime
import logging
import os
from uuid import UUID, uuid5

from langsmith import Client
from langsmith.run_trees import RunTree

from .agents import ROLES, clean
from .workflow import STAGES


LOGGER = logging.getLogger(__name__)
TOOLS = {'ollama': ('Ollama structured inference', 'llm'), 'knowledge': ('Knowledge search', 'retriever')}
OUTCOMES = {'succeeded', 'failed', 'reviewed', 'needs_review', 'incomplete', 'routed'}
PRIVATE_FIELDS = {'authorization', 'api_key', 'password', 'client_secret', 'access_token', 'refresh_token',
                  'credentials', 'pat', 'log_evidence', 'system_prompt', 'confirmation'}


def trace_payload(value):
    """Apply the export allowlist exclusions again at the destination boundary."""
    if isinstance(value, dict):
        return {key: trace_payload(item) for key, item in value.items()
                if key.casefold().replace('-', '_') not in PRIVATE_FIELDS}
    if isinstance(value, list):
        return [trace_payload(item) for item in value]
    if isinstance(value, str):
        for name in ('LANGSMITH_API_KEY', 'AZURE_DEVOPS_EXT_PAT', 'SYSTEM_ACCESSTOKEN'):
            if secret := os.getenv(name):
                value = value.replace(secret, '[redacted]')
        return clean(value)
    return value


def export_if_enabled(studio, run_id):
    if os.getenv('INFRA_LANGSMITH_EXPORT') != '1':
        return
    key = os.getenv('LANGSMITH_API_KEY')
    if not key:
        LOGGER.warning('InfraOps LangSmith export requires LANGSMITH_API_KEY.')
        return
    try:
        entry = studio.get(run_id)
        events = []
        while page := studio.events(run_id, events[-1]['id'] if events else 0):
            events.extend(page)
        client = Client(api_key=key)
        build_trace(entry, events, client).post(exclude_child_runs=False)
    except Exception as exc:
        LOGGER.warning('InfraOps LangSmith export failed (%s).', type(exc).__name__)


def build_trace(entry, events, client):
    root_id = UUID(entry['id'])
    root = RunTree(id=root_id, name=entry['title'], start_time=datetime.fromisoformat(entry['created']),
                   project_name=os.getenv('LANGSMITH_PROJECT', 'InfraOps'), ls_client=client,
                   inputs={'mode': entry['mode']}, extra={'metadata': {'infraops_run_id': entry['id']}})
    agents, stages, tools = {}, {}, {}
    judge = None
    for event in events:
        stamp = datetime.fromisoformat(event['stamp'])
        kind = event['type']
        recipient, attempt = (event.get(key) for key in ('recipient', 'attempt'))
        child_id = uuid5(root_id, str(event['id']))
        if kind == 'delegation' and recipient in ROLES:
            agents[attempt] = root.create_child(recipient.replace('_', ' ').title(), run_id=child_id,
                                                start_time=stamp, inputs={'round': event.get('round', 0)})
        elif kind == 'tool_invocation' and recipient in TOOLS:
            name, run_type = TOOLS[recipient]
            parent = agents.get(attempt, root) if recipient == 'ollama' else root
            inputs = trace_payload(event.get('input') or {})
            if recipient == 'ollama' and parent is not root:
                parent.inputs.update(inputs)
            tools[attempt, recipient] = parent.create_child(
                name, run_type=run_type, run_id=child_id, start_time=stamp, inputs=inputs)
        elif kind == 'tool_finished' and (attempt, recipient) in tools:
            outcome = event.get('outcome')
            outputs = {'status': outcome if outcome in {'completed', 'rejected', 'unavailable'} else 'failed'}
            metrics = event.get('metrics') or {}
            for key in ('tokens', 'source_count', 'semantic_available', 'schema_valid', 'citations_valid', 'sku_preferences_valid'):
                if isinstance(metrics.get(key), (bool, int)):
                    outputs[key] = metrics[key]
            if metrics.get('verdict') in {'accept', 'revise', 'escalate'}:
                outputs['verdict'] = metrics['verdict']
            if isinstance(event.get('duration_ms'), int):
                outputs['duration_ms'] = event['duration_ms']
            outputs.update(trace_payload(event.get('output') or {}))
            tools[attempt, recipient].end(end_time=stamp, outputs=outputs,
                                          error=None if outcome == 'completed' else 'Tool failed')
        elif kind in {'agent_completed', 'agent_failed', 'recommendation', 'revision_requested'} and attempt in agents:
            trace = event.get('trace') or {}
            outputs = {'outcome': kind}
            if trace.get('decision'):
                outputs['decision'] = trace_payload(trace['decision'])
            if trace.get('issue'):
                outputs['issue'] = trace_payload(trace['issue'])
            if isinstance(trace.get('tokens'), int):
                outputs['tokens'] = trace['tokens']
            agents[attempt].end(end_time=stamp, outputs=outputs, error='Agent failed' if kind == 'agent_failed' else None)
        elif kind in {'workflow_stage', 'validation_failed'} and recipient in STAGES:
            outcome = event.get('outcome')
            if outcome == 'running':
                stages[recipient] = root.create_child(STAGES[recipient], run_id=child_id, start_time=stamp)
            elif recipient in stages:
                stages[recipient].end(end_time=stamp, outputs={'status': 'succeeded' if outcome == 'succeeded' else 'failed'},
                                      error=None if outcome == 'succeeded' else 'Workflow step failed')
        elif kind == 'stage_data' and recipient in stages:
            inputs = trace_payload(event.get('input') or {})
            stages[recipient].inputs.update(inputs)
            stages[recipient].outputs.update(trace_payload(event.get('output') or {}))
            if 'request' in inputs:
                root.inputs.setdefault('request', inputs['request'])
        elif kind == 'chat_routing':
            inputs = trace_payload(event.get('input') or {})
            root.inputs.update(inputs)
            root.create_child('Chat routing', run_id=child_id, start_time=stamp, end_time=stamp,
                              inputs=inputs, outputs=trace_payload(event.get('output') or {}),
                              error='Chat routing failed' if event.get('outcome') == 'failed' else None)
        elif kind == 'judge_started':
            judge = root.create_child('LLM judge', run_type='llm', run_id=child_id, start_time=stamp,
                                      inputs=trace_payload(event.get('input') or {}))
        elif kind == 'judge_finished' and judge is not None:
            result = event.get('output') or {}
            fields = {key: result[key] for key in ('groundedness', 'completeness', 'tokens', 'duration_ms')
                      if type(result.get(key)) is int}
            if result.get('verdict') in {'pass', 'needs_review', 'fail'}:
                fields['verdict'] = result['verdict']
            if result.get('summary'):
                fields['summary'] = trace_payload(result['summary'])
            completed = event.get('outcome') == 'completed'
            judge.end(end_time=stamp, outputs={'status': 'completed' if completed else 'unavailable', **fields},
                      error=None if completed else 'Judge unavailable')
        elif kind == 'workflow_finished':
            outcome = event.get('outcome')
            root.end(end_time=stamp, outputs={'status': outcome if outcome in OUTCOMES else 'unknown',
                                              'summary': trace_payload(event.get('summary') or '')},
                     error='Workflow failed' if outcome == 'failed' else None)
    return root
