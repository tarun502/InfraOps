"""Run the planning stages with LangGraph and bounded LangChain advice."""

from collections.abc import Callable
import json
from pathlib import Path
import subprocess
from typing import Any, TypedDict

from langchain_core.prompts import ChatPromptTemplate
from langchain_ollama import ChatOllama
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from .planning import RunRequest, Sku, allocate, eligible_skus, mock_catalog
from .policy import assess
from .terraform import extract
from .validation import validate


STAGES = {'extract': 'Extract Terraform modules', 'recommend': 'Recommend Azure VM sizes',
          'allocate': 'Build allocation plan', 'validate': 'Validate Terraform', 'pipeline': 'Check pipeline readiness'}


class Choice(BaseModel):
    sku: str
    rationale: str = Field(min_length=1, max_length=240)


class State(TypedDict, total=False):
    inventory: list[dict]
    recommendations: list[dict]
    options: dict[str, list[Sku]]
    preferences: dict[str, str]
    allocation: dict
    validation: dict
    pipeline: dict
    error: str
    team: dict
    policy: dict


def ollama_advisor(url: str, model: str) -> Callable:
    prompt = ChatPromptTemplate.from_messages([
        ('system', 'You recommend Azure virtual machine sizes. Pick one exact SKU from the supplied candidates. '
                   'Prefer the least expensive appropriate size when prices are available, or the closest fit '
                   'when pricing is unavailable. Give a short explanation based only on the provided facts.'),
        ('human', '{specification}'),
    ])
    chat = ChatOllama(base_url=url, model=model, temperature=0,
                      client_kwargs={'timeout': 120, 'trust_env': False})
    chain = prompt | chat.with_structured_output(Choice, method='json_schema')

    def advise(workload, options):
        payload = {'requirements': {'vcpus': workload.vcpus, 'memory_gib': workload.memory_gib,
                                    'quantity': workload.quantity},
                   'candidates': [sku.model_dump(mode='json') for sku in options]}
        return chain.invoke({'specification': json.dumps(payload)})

    return advise


def run_workflow(request: RunRequest, root: Path, *, terraform='terraform', catalog=None, advisor=None,
                 on_stage: Callable[[str, str, dict], Any] = lambda *_: None, team=None,
                 on_team: Callable = lambda _: None, emit: Callable = lambda *_args, **_kwargs: None) -> dict:
    def inventory(_state):
        return {'inventory': extract(root, request.module)}

    def recommend(_state):
        if request.mode == 'live' and catalog is None:
            raise ValueError('A live Azure catalog must be configured for live recommendations')
        options = eligible_skus(request, (catalog or mock_catalog)(request.region))
        preferences = {}
        recommendations = []
        for workload in request.workloads:
            candidates = options[workload.name]
            sku, rationale = candidates[0].name, 'Highest ranked eligible catalog entry.'
            if request.advisor == 'ollama':
                if advisor is None:
                    raise ValueError('Configure an Ollama server and model for AI recommendations')
                try:
                    choice = advisor(workload, candidates)
                except Exception as exc:
                    raise ValueError(f'Ollama recommendation failed ({type(exc).__name__}). Check the server and model.') from exc
                if choice.sku not in {item.name for item in candidates}:
                    raise ValueError('Ollama returned a SKU outside the eligible catalog options')
                sku, rationale = choice.sku, choice.rationale
            preferences[workload.name] = sku
            recommendations.append({'workload': workload.name, 'sku': sku, 'rationale': rationale,
                                    'options': [item.model_dump(mode='json') for item in candidates]})
        return {'options': options, 'preferences': preferences, 'recommendations': recommendations}

    def allocation(state):
        return {'allocation': allocate(request, state['options'], state['preferences'])}

    def validation(state):
        report = validate(root / state['inventory'][0]['path'], state['inventory'], request.validation, terraform)
        result = {'validation': report}
        if not report['passed']:
            result['error'] = 'Terraform validation failed'
        return result

    def review(state):
        policy = assess(request.region, state['inventory'])
        result = {'policy': policy}
        if not policy['passed']:
            result['error'] = 'Terraform allocation violates the configured infrastructure policy'
        if team is not None:
            workload_names = ', '.join(workload.name for workload in request.workloads)
            facts = {'request': request.model_dump(mode='json'), 'inventory': state['inventory'],
                     'allocation': state['allocation'], 'validation': state['validation'], 'policy': policy,
                     'eligible': {name: [sku.model_dump(mode='json') for sku in options]
                                  for name, options in state['options'].items()}}
            reviewed = team.run(
                'infrastructure', f'Terraform module {request.module}, Azure region {request.region}, workloads {workload_names}',
                facts, preview=lambda preferences: allocate(request, state['options'], {**state['preferences'], **preferences}),
                progress=on_team, emit=emit)
            result.update(team=reviewed.model_dump(mode='json', exclude={'allocation'}), allocation=reviewed.allocation)
            selected = {item['workload']: item['sku'] for item in reviewed.allocation['allocations']}
            result['recommendations'] = [
                {**row, 'sku': selected[row['workload']], 'rationale': 'Selected after agent review and deterministic budget checks.'}
                if selected[row['workload']] != row['sku'] else row for row in state['recommendations']
            ]
        return result

    def pipeline(state):
        checks = [{'name': 'Allocation artifact', 'result': 'succeeded', 'state': 'completed'},
                  {'name': 'Terraform validation', 'result': 'succeeded', 'state': 'completed'}]
        if len(state['allocation']['allocations']) != len(request.workloads):
            raise ValueError('Allocation artifact is incomplete')
        if request.mode == 'mock':
            return {'pipeline': {'source': 'mock', 'status': 'completed', 'result': 'succeeded', 'stages': checks}}
        return {'pipeline': {'source': 'azure-devops', 'status': 'not_queued', 'result': None, 'stages': []}}

    def tracked(name, operation):
        def execute(state):
            on_stage(name, 'running', {})
            fields = {
                'extract': (), 'recommend': (), 'allocate': ('preferences',),
                'validate': ('inventory',), 'pipeline': ('allocation', 'validation'),
            }
            inputs = {'request': request.model_dump(mode='json'),
                      **{key: state[key] for key in fields[name]}}
            try:
                updates = operation(state)
            except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
                updates = {'error': str(exc)}
            public = {key: value for key, value in updates.items() if key not in {'options', 'preferences'}}
            on_stage(name, 'failed' if updates.get('error') else 'succeeded', public)
            emit('stage_data', sender='workflow', recipient=name, summary=STAGES[name],
                 outcome='failed' if updates.get('error') else 'succeeded', input=inputs, output=public)
            return updates
        return execute

    graph = StateGraph(State)
    nodes = dict(zip(STAGES, [inventory, recommend, allocation, validation, pipeline]))
    for name, operation in nodes.items():
        graph.add_node(name, tracked(name, operation))
    graph.add_node('review', review)
    graph.add_edge(START, 'extract')
    for name, successor in zip(nodes, [*list(nodes)[1:], END]):
        if name == 'validate':
            graph.add_conditional_edges(name, lambda state: 'review' if state.get('validation') else END,
                                        {'review': 'review', END: END})
        else:
            graph.add_conditional_edges(name, lambda state, after=successor: END if state.get('error') else after,
                                        {END: END, successor: successor})
    graph.add_conditional_edges('review', lambda state: END if state.get('error') else 'pipeline',
                                {END: END, 'pipeline': 'pipeline'})
    result = graph.compile().invoke({})
    return {key: value for key, value in result.items() if key not in {'options', 'preferences'}}
