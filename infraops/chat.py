"""Interpret chat with Ollama and route validated requests to infrastructure tools."""

from collections.abc import Callable
import os
from pathlib import Path
import re
from threading import Lock
from time import monotonic
from typing import Literal, TypedDict
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_ollama import ChatOllama
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field

from .approved_build import allocation_manifest, prepare_build
from .devops_projects import PIPELINE, PIPELINE_YAML
from .devops_repositories import Repositories, branch_ref
from .knowledge import sanitize
from .planning import RunRequest, Workload


class Message(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')
    role: Literal['user', 'assistant']
    text: str = Field(min_length=1, max_length=4000)


class Intent(BaseModel):
    action: Literal['clarify', 'sample', 'workflow', 'workflow_status', 'create_project', 'list_projects',
                    'project_status', 'prepare_build', 'list_repos', 'repo_status', 'repo_branches',
                    'deploy_repo', 'run_repo_ci', 'build_logs', 'knowledge']
    reply: str = Field(max_length=600, default='')
    project: str | None = Field(default=None, max_length=63)
    repository: str | None = Field(default=None, max_length=128)
    branch: str | None = Field(default=None, max_length=210)
    environment: str | None = Field(default=None, max_length=200)
    pipeline: str | None = Field(default=None, max_length=200)
    pipeline_id: int | None = Field(default=None, ge=1)
    build_id: int | None = Field(default=None, ge=1)
    log_id: int | None = Field(default=None, ge=1)
    run_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')
    module: str = Field(default='examples/compute', max_length=240)
    region: str = Field(default='uksouth', max_length=40)
    mode: Literal['mock', 'live'] = 'mock'
    validation: Literal['static', 'terraform'] = 'static'
    budget_usd: float | None = Field(default=None, gt=0, le=100000000)
    workloads: list[Workload] = Field(default_factory=list, max_length=20)


INSTRUCTIONS = '''You are the InfraOps automation chat. Choose exactly one action based on the latest user
message and relevant conversation. Select sample for a request to run the existing demo. Select workflow for
infrastructure sizing or validation with workloads. Extract each workload's exact CPU, memory GiB and quantity.
If CPU or memory is missing, choose clarify and ask for it. Do not invent sizing or project names.
Azure is the only provider. Default to mock mode, uksouth, and examples/compute when unspecified.
Never ask for the provider, region, or mode when sizing information is complete. Live uses Terraform CLI validation.
Select workflow_status only for a local Terraform workflow run status question. Use its ID from context if specified, else omit it.
Select create_project for creating a new Azure DevOps project with an idle validation pipeline.
If the name is missing, ask for a name. The app always shows a confirmation before creating it.
Select prepare_build when the user wants to build, queue or submit a reviewed allocation in a named Azure DevOps project.
Use the exact project name and local workflow ID from context when available. Build approval is always separate.
Select list_projects for listing Azure DevOps projects. Use project_status for questions about an existing project
or its pipeline runs. Extract the exact name and optional numeric Azure build ID. Ask for the name if missing.
Select list_repos for requests to see Git repositories, even when a project name is absent. Select repo_status
when the user wants a repository's pipelines, builds, or status. Select deploy_repo for a request to deploy
an existing Azure repository through its YAML deployment pipeline. Extract exact repository, project, branch,
pipeline name or numeric pipeline ID only when given or established in chat. Leave unspecified fields empty.
Select repo_branches to list Git branches. Select run_repo_ci to run, build, or test an existing repository
with a CI pipeline. Select build_logs to print logs, errors, or why a run failed. When a build ID is not
given, use the latest build for the repository or project. Logs come from Azure DevOps, never invent output.
When the user asks to run CI and show the logs, select run_repo_ci. The application shows logs after the run.
Capture an explicit branch (for example "on main" or "from branch release/1.2") in branch, and a requested
deployment environment (for example "to staging") in environment. A branch and a deployment environment are different.
Azure DevOps repository deployments require a reviewed confirmation and use the pipeline's configured environments.
Choose knowledge when the user asks to search the local knowledge base, find documented modules, or explain a local documented policy.
Choose clarify to explain Azure DevOps or InfraOps concepts, or request missing information.
Use actual tool actions for live facts. Do not pretend to have queried features outside the listed actions.
Arbitrary commands, secrets in chat, and modifying existing cloud projects or pipelines are unsupported.
Never claim an action has run. Use reply only for the clarify action. Never request tokens in the conversation.
For Azure DevOps actions, use null for unavailable values, omit the budget, and preserve the full project name.
Example: "Plan two web VMs with 2 vCPUs and 8 GiB each under $200" means action workflow, mode mock,
budget_usd 200, and one workload named web with vcpus 2, memory_gib 8 and quantity 2.
Example: "What is the latest pipeline status for project Alpha?" means action project_status, project Alpha.
Example: "List all repos in student" means action list_repos, project student.
Example: "Run CI for the Models repo in InfraOps Demo API Fail" means action run_repo_ci, repository Models,
project InfraOps Demo API Fail. "Show logs for build 42 in student" means action build_logs, build_id 42, project student.
Example: "Run Models in InfraOps Demo API Fail and show the logs" means action run_repo_ci, repository Models,
project InfraOps Demo API Fail.
Example: "Deploy the web repo in student using Web Release on main" means action deploy_repo, project student,
repository web, pipeline Web Release, branch main.'''


def ollama_intent(messages):
    model = ChatOllama(base_url=os.getenv('INFRA_OLLAMA_URL', 'http://127.0.0.1:11434'),
                      model=os.getenv('INFRA_OLLAMA_MODEL', 'qwen3.5:4b'), temperature=0,
                      reasoning=False, num_predict=1536, client_kwargs={'timeout': 120, 'trust_env': False})
    history = [(HumanMessage if entry.role == 'user' else AIMessage)(content=entry.text) for entry in messages]
    try:
        result = model.with_structured_output(Intent.model_json_schema(), method='json_schema').invoke([SystemMessage(INSTRUCTIONS), *history])
        if result.get('action') != 'workflow':
            result.pop('budget_usd', None)
            result.pop('workloads', None)
        for field in ('project', 'repository', 'branch', 'pipeline', 'environment', 'build_id', 'log_id', 'pipeline_id', 'run_id'):
            if result.get(field) in ('', 0):
                result[field] = None
        return Intent.model_validate(result)
    except Exception as exc:
        raise ValueError('The Ollama chat model did not respond with a valid action. Check that Ollama is running and the configured model is installed.') from exc


class ChatState(TypedDict, total=False):
    messages: list[Message]
    intent: Intent
    response: dict


class ProjectConfirmations:
    def __init__(self):
        self.pending = {}
        self.lock = Lock()

    def propose(self, organization, action):
        with self.lock:
            self.pending = {key: value for key, value in self.pending.items() if value[2] > monotonic()}
            if len(self.pending) >= 100:
                self.pending.pop(next(iter(self.pending)))
            token = uuid4().hex
            self.pending[token] = (organization.casefold(), action, monotonic() + 600)
            return token

    def consume(self, token, organization):
        with self.lock:
            plan = self.pending.get(token)
            if not plan or plan[2] <= monotonic() or plan[0] != organization.casefold():
                raise ValueError('This confirmation expired or belongs to a different organization. Ask for a new proposal.')
            del self.pending[token]
        return plan[1]

    def count(self, organization):
        with self.lock:
            return sum(owner == organization.casefold() and expires > monotonic()
                       for owner, _, expires in self.pending.values())

    def attach_review(self, token, studio_id):
        with self.lock:
            if token in self.pending:
                self.pending[token][1]['studio_id'] = studio_id


def review_target(target):
    repository = target.get('repository')
    return {'repository': repository.get('name') if isinstance(repository, dict) else repository or target.get('repository_id'),
            'branch': target.get('branch'), 'commit': target.get('commit'),
            'pipeline': target.get('pipeline'), 'environments': target.get('environments', [])}


def chat_turn(messages, *, infer: Callable, start_run, runs, projects, confirmations, selected_run_id=None,
              diagnose_build=lambda *_: {}, studio_hint=None):
    def interpret(state):
        try:
            intent = infer(state['messages'])
        except Exception as exc:
            if studio_hint:
                runs.studio.emit(studio_hint, 'chat_routing', sender='chat', recipient='workflow',
                                 summary='Interpret the chat request', outcome='failed',
                                 input={'latest_message': state['messages'][-1].text},
                                 output={'error_type': type(exc).__name__})
            raise
        if studio_hint:
            runs.studio.emit(studio_hint, 'chat_routing', sender='chat', recipient='workflow',
                             summary='Interpret the chat request', outcome='completed',
                             input={'latest_message': state['messages'][-1].text},
                             output=intent.model_dump(mode='json', exclude_none=True))
        if intent.action in {'repo_status', 'deploy_repo', 'run_repo_ci', 'build_logs'} and not intent.branch:
            text = state['messages'][-1].text
            branch = re.search(r'\bbranch\s+([A-Za-z0-9][A-Za-z0-9._/-]*)|\bon\s+(main|master)\s*[?.!]?$', text, re.IGNORECASE)
            if branch:
                intent = intent.model_copy(update={'branch': (branch.group(1) or branch.group(2)).rstrip('.')})
        if intent.action in {'workflow_status', 'project_status'} and intent.repository and not intent.run_id:
            return {'intent': intent.model_copy(update={'action': 'repo_status'})}
        if intent.action == 'workflow_status' and intent.project and not intent.run_id:
            intent = intent.model_copy(update={'action': 'project_status'})
        return {'intent': intent}

    def clarify(intent):
        return {'reply': intent.reply or 'What would you like to run or check?'}

    def workflow(intent):
        if intent.action == 'sample':
            example = Path(__file__).resolve().parent.parent / 'examples' / 'mock-run.json'
            request = RunRequest.model_validate_json(example.read_text(encoding='utf-8'))
        else:
            if not intent.workloads:
                return {'reply': 'What workloads should I size? Include vCPUs and memory in GiB for each workload.'}
            request = RunRequest(module=intent.module, region=intent.region, mode=intent.mode,
                                 validation=intent.validation, workloads=intent.workloads, budget_usd=intent.budget_usd)
        run = start_run(request)
        return {'run_id': run['id'], 'watch_run': True,
                'reply': f"Started a {request.mode} workflow for {request.module}. I’ll report the result here. Run ID {run['id']}."}

    def workflow_status(intent):
        recent = runs.list() if not intent.run_id else []
        run_id = intent.run_id or selected_run_id or (recent[0]['id'] if recent else None)
        if run_id is None:
            return {'reply': 'There are no local workflow runs yet.'}
        try:
            run = runs.get(run_id)
        except KeyError:
            return {'reply': 'I couldn’t find that local workflow run.'}
        response = {'reply': run_summary(run), 'run_id': run_id, 'watch_run': run['status'] in {'queued', 'running'}}
        if run['status'] == 'succeeded':
            response['manifest'] = allocation_manifest(run)
            response['workloads'] = run['request']['workloads']
        return response

    def repositories(intent):
        if projects is None:
            return {'reply': 'Connect Azure DevOps to access your repositories, then resend your request.', 'connect': True}
        repos = Repositories(projects)
        project = None
        if intent.project or intent.action != 'list_repos':
            available_projects = projects.list_projects()
            if intent.project:
                project = next((row for row in available_projects if row['name'].casefold() == intent.project.casefold()), None)
            if not project:
                # Prefer a real, unambiguous project name written in the latest user turn.
                text = messages[-1].text
                named = [row for row in available_projects if re.search(
                    rf'(?<![\w-]){re.escape(row["name"])}(?![\w-])', text, re.IGNORECASE)]
                if len(named) == 1:
                    project = named[0]
            if intent.project and not project:
                return {'reply': f'I couldn’t find an accessible project named “{intent.project}”.'}
        if intent.action == 'build_logs' and not intent.repository:
            if not project:
                return {'reply': 'Which Azure DevOps project or repository has the logs you want to see?'}
            return logs_for(project['id'], project['name'], intent)
        rows = repos.list(project['id'] if project else None)
        if intent.action == 'list_repos':
            if not rows:
                return {'reply': 'There are no accessible Azure Repos repositories for this selection.'}
            return {'reply': 'Accessible repositories\n' + '\n'.join(
                f"• {item['project'] or (project or {}).get('name') or item['project_id']}/{item['name']}"
                + (f" · {item['branch'].removeprefix('refs/heads/')}" if item['branch'] else '') for item in rows[:30])
                + (f'\nShowing 30 of {len(rows)} repositories. Specify a project to narrow the list.' if len(rows) > 30 else '')}
        if not intent.repository:
            return {'reply': 'Which repository should I check? You can ask me to list repositories first.'}
        matches = [row for row in rows if row['name'].casefold() == intent.repository.casefold()]
        if len(matches) != 1:
            if matches:
                options = ', '.join(sorted({row['project'] or row['project_id'] for row in matches})[:10])
                return {'reply': f'There are multiple repositories named “{intent.repository}”. Which project should I use? {options}'}
            return {'reply': f'I couldn’t find an accessible repository named “{intent.repository}”.'}
        repository = matches[0]
        project_name = repository['project'] or (project or {}).get('name') or projects.project(repository['project_id'])['name']
        if intent.action == 'repo_branches':
            branches = repos.branches(repository)
            return {'reply': f"Branches for {project_name}/{repository['name']}\n" +
                    ('\n'.join(f'• {branch}' for branch in branches[:35]) if branches else 'No branches found.'),
                    'url': repository['url']}
        if intent.action == 'build_logs':
            return logs_for(repository['project_id'], f"{project_name}/{repository['name']}", intent, repository['id'])
        if intent.action in {'deploy_repo', 'run_repo_ci'}:
            deploy = intent.action == 'deploy_repo'
            pipelines = [row for row in repos.pipelines(repository) if row['yaml'] and row['name'] != PIPELINE
                         and row['yaml'].lstrip('/') != PIPELINE_YAML and row['queue_status'] in {None, 'enabled'}]
            if intent.pipeline_id:
                choices = [row for row in pipelines if row['id'] == intent.pipeline_id]
            elif intent.pipeline:
                choices = [row for row in pipelines if row['name'].casefold() == intent.pipeline.casefold()]
            else:
                choices = pipelines
            if len(choices) != 1:
                if not pipelines:
                    return {'reply': f'{project_name}/{repository["name"]} has no accessible YAML pipeline available to run.'}
                available = '\n'.join(f"• {item['name']} · ID {item['id']}" for item in pipelines[:25])
                return {'reply': f'Which pipeline should run for {project_name}/{repository["name"]}? Provide its name or ID.\n{available}'}
            if not deploy:
                target = repos.ci_target(repository, choices[0]['id'], intent.branch)
                gate = ('Azure DevOps has a manual validation step. Review it in InfraOps before tests continue.'
                        if target['manual_validation'] else 'This run requires your approval here before it is queued.')
                return {'reply': f"Review CI for {projects.organization}/{project_name}/{repository['name']}.\n"
                                 f"Pipeline: {target['pipeline']} (#{target['pipeline_id']})\n"
                                 f"Branch: {target['branch'].removeprefix('refs/heads/')}\nCommit: {target['commit']}\n{gate}",
                        'url': repository['url'], 'confirmation_label': 'Approve and queue CI',
                        'approval_review': review_target(target),
                        'confirmation': confirmations.propose(projects.organization, {'kind': 'ci', 'target': target,
                                                                                     'project_name': project_name})}
            target = repos.deployment_target(repository, choices[0]['id'], intent.branch)
            environments = ', '.join(target['environments'])
            if intent.environment and {name.casefold() for name in target['environments']} != {intent.environment.casefold()}:
                return {'reply': f"This pipeline targets {environments}. Choose a pipeline that targets only “{intent.environment}” to deploy there."}
            return {'reply': f"Review deployment for {projects.organization}/{project_name}/{repository['name']}.\n"
                             f"Pipeline: {target['pipeline']} (#{target['pipeline_id']})\n"
                             f"Branch: {target['branch'].removeprefix('refs/heads/')}\nCommit: {target['commit']}\n"
                             f"Environments: {environments}\nApproval queues this pipeline. Azure DevOps environment checks still apply.",
                    'url': repository['url'], 'confirmation_label': 'Approve and queue deployment',
                    'approval_review': review_target(target),
                    'confirmation': confirmations.propose(projects.organization, {'kind': 'deployment', 'target': target,
                                                                                 'project_name': project_name})}
        if intent.build_id:
            build = projects.builds(repository['project_id']).get_build(intent.build_id, repository_id=repository['id'])
            return {'reply': build_summary(f"{project_name}/{repository['name']}", build), 'url': build['url'],
                    'project_id': repository['project_id'], 'project_name': project_name, 'build_id': build['id'],
                    'watch_build': build['status'] != 'completed'}
        overview = repos.overview(repository, intent.branch)
        lines = [f"{project_name}/{repository['name']}", 'Pipelines']
        lines.extend(f"• {row['name']} · ID {row['id']}" + (f" · {row['latest_status']}" if row['latest_status'] else '')
                     for row in overview['pipelines'][:15])
        if not overview['pipelines']:
            lines.append('No pipelines found.')
        lines.append('Recent builds' + (f' on {intent.branch}' if intent.branch else ''))
        lines.extend(f"• {row['name']} #{row['id']} · {row['result'] or row['status']} · {row['branch'] or 'branch unavailable'}"
                     for row in overview['builds'][:10])
        if not overview['builds']:
            lines.append('No builds found.')
        return {'reply': '\n'.join(lines), 'url': repository['url']}

    def logs_for(project_id, name, intent, repository_id=None):
        devops = projects.builds(project_id)
        build_id = intent.build_id
        if not build_id:
            builds = devops.list_builds(repository_id=repository_id, branch=branch_ref(intent.branch) if intent.branch else None)
            if not builds:
                return {'reply': f'No builds found for {name}.'}
            build_id = builds[0]['id']
        build = devops.get_build(build_id, repository_id=repository_id)
        logs = devops.build_logs(build, log_id=intent.log_id)
        reply = build_summary(name, build)
        reply += '\nRecent log excerpts are shown below.' if logs else '\nAzure DevOps has not published any logs for this run yet.'
        return {'reply': reply, 'url': build['url'], 'logs': logs, **diagnose_build(name, build, logs)}

    def knowledge(_intent):
        if runs.knowledge is None:
            return {'reply': 'The local knowledge base is disabled.'}
        objective = sanitize(messages[-1].text)
        if runs.team is not None:
            result, studio_id = runs.studio.review(runs.team, 'knowledge', objective, {}, run_id=studio_hint)
            reply = f'Retrieved {len(result.sources)} local sources.' if result.sources else 'No indexed sources matched.'
            return {'reply': reply, 'team': result.model_dump(mode='json', exclude={'allocation'}), 'studio_id': studio_id}
        found = runs.knowledge.search(objective)
        return {'reply': f"Retrieved {len(found['sources'])} local sources.",
                'sources': [source.model_dump(mode='json') for source in found['sources']],
                'retrieval': 'hybrid' if found['semantic'] == 'available' else 'keyword and structured only'}

    def azure(intent):
        if projects is None:
            return {'reply': 'Connect Azure DevOps using the password field, then resend your request.', 'connect': True}
        if intent.action == 'list_projects':
            rows = projects.list_projects()
            return {'reply': 'Accessible projects\n' + '\n'.join(f"• {row['name']} · {row['state']}" for row in rows)
                    if rows else 'There are no accessible Azure DevOps projects.'}
        if not intent.project:
            return {'reply': 'What is the exact Azure DevOps project name?'}
        if intent.action == 'create_project':
            name = projects.validate_name(intent.project)
            return {'reply': f'Set up the private project “{name}” in “{projects.organization}” with an idle allocation pipeline?',
                    'confirmation_label': 'Confirm project setup',
                    'confirmation': confirmations.propose(projects.organization, {'kind': 'project', 'name': name})}
        rows = projects.list_projects()
        project = next((row for row in rows if row['name'].casefold() == intent.project.casefold()), None)
        if not project:
            return {'reply': f'I couldn’t find an accessible project named “{intent.project}”.'}
        if intent.action == 'prepare_build':
            run_id = intent.run_id or selected_run_id
            if not run_id:
                return {'reply': 'Run or open a successful allocation in chat before requesting a build.'}
            try:
                run = runs.get(run_id)
            except KeyError:
                return {'reply': 'I couldn’t find that allocation run.'}
            if run.get('approved_build'):
                build = run['approved_build']
                return {'reply': f"A build request already exists for this allocation · {build['status']}.",
                        'url': build.get('build_url')}
            if run['status'] != 'succeeded':
                return {'reply': 'The allocation must succeed before it can be reviewed for a build.'}
            target = projects.build_target(project)
            plan = prepare_build(run, target)
            return {'reply': f"Review the {plan['manifest']['mode']} allocation for {projects.organization}/{project['name']}. "
                             f"Approval queues {target['pipeline']} at commit {target['commit'][:12]}. "
                             'Azure DevOps then waits for a reviewer before validation and artifact publishing.',
                    'confirmation_label': 'Approve allocation and queue build', 'manifest': plan['manifest'],
                    'sha256': plan['sha256'], 'run_id': run_id, 'workloads': run['request']['workloads'],
                    'approval_review': {**review_target(target), 'validation': run['result'].get('validation'),
                                        'policy': run['result'].get('policy'), 'team': run['result'].get('team'),
                                        'budget': run['request'].get('budget_usd')},
                    'confirmation': confirmations.propose(projects.organization, {'kind': 'build', 'plan': plan})}
        result = {'reply': f"{project['name']} · {project['state']}", 'url': project['url']}
        if project['state'] == 'wellFormed':
            devops = projects.builds(project['id'])
            builds = devops.list_builds() if not intent.build_id else []
            build_id = intent.build_id or (builds[0]['id'] if builds else None)
            if build_id is not None:
                build = devops.get_build(build_id)
                result.update(reply=build_summary(project['name'], build), url=build['url'],
                              project_id=project['id'], build_id=build_id, project_name=project['name'],
                              watch_build=build['status'] != 'completed')
            else:
                result['reply'] += '\nNo pipeline runs yet.'
        return result

    handlers = {'clarify': clarify, 'sample': workflow, 'workflow': workflow, 'workflow_status': workflow_status,
                'create_project': azure, 'list_projects': azure, 'project_status': azure, 'prepare_build': azure,
                'list_repos': repositories, 'repo_status': repositories, 'deploy_repo': repositories,
                'repo_branches': repositories, 'run_repo_ci': repositories, 'build_logs': repositories,
                'knowledge': knowledge}
    graph = StateGraph(ChatState)
    graph.add_node('interpret', interpret)
    graph.add_edge(START, 'interpret')
    for action, handler in handlers.items():
        graph.add_node(action, lambda state, execute=handler: {'response': execute(state['intent'])})
        graph.add_edge(action, END)
    graph.add_conditional_edges('interpret', lambda state: state['intent'].action, {action: action for action in handlers})
    completed = graph.compile().invoke({'messages': messages})
    action, response = completed['intent'].action, completed['response']
    if action in {'sample', 'workflow'} and response.get('watch_run'):
        runs.studio.emit(response['run_id'], 'chat_routing', sender='chat', recipient='workflow',
                         summary='Route the chat request to Terraform', outcome='completed',
                         input={'latest_message': messages[-1].text},
                         output=completed['intent'].model_dump(mode='json', exclude_none=True))
    review_id = studio_hint
    if response.get('confirmation'):
        review_id = review_id or runs.studio.create('DevOps approval review', 'live')
        confirmations.attach_review(response['confirmation'], review_id)
        runs.studio.emit(review_id, 'approval_requested', sender='devops', recipient='approval',
                         summary=response['confirmation_label'], outcome='awaiting')
    if runs.team is not None and projects is not None and action in {
        'create_project', 'list_projects', 'project_status', 'prepare_build', 'list_repos',
        'repo_status', 'repo_branches', 'deploy_repo', 'run_repo_ci',
    }:
        target = {'action': action, 'result': response['reply'][:3300],
                  'requires_approval': bool(response.get('confirmation'))}
        result, studio_id = runs.studio.review(runs.team, 'devops', sanitize(messages[-1].text), {'target': target},
                                               run_id=review_id)
        response['team'] = result.model_dump(mode='json', exclude={'allocation'})
        response['studio_id'] = studio_id
    if response.get('confirmation') and not response.get('studio_id'):
        runs.studio.begin(review_id, 'DevOps approval review', 'live')
        runs.studio.finish(review_id, 'reviewed', 'Azure DevOps request prepared for review.')
        response['studio_id'] = review_id
    return response


def run_summary(run):
    result = run['result']
    lines = [f"Workflow {run['id']} · {run['status']}"]
    if result.get('error'):
        lines.append(result['error'])
    if run['status'] == 'succeeded':
        allocation = result['allocation']
        lines.extend(f"• {item['workload']}: {item['quantity']} × {item['sku']}" for item in allocation['allocations'])
        if allocation['monthly_usd'] is not None:
            lines.append(f"Estimated VM compute: USD {allocation['monthly_usd']} per month (mock pricing).")
    return '\n'.join(lines)


def build_summary(project, build):
    lines = [f"{project} · {build['name']} #{build['id']} · {build['result'] or build['status']}"]
    if any(stage.get('name') in {'Review allocation before build', 'Review repository build', 'Human approval'}
           and stage.get('state') == 'inProgress'
           for stage in build['stages']):
        lines.append('Waiting for human approval.')
    lines.extend(f"• {stage['name']} · {stage['result'] or stage['state']}"
                 for stage in build['stages'] if (stage.get('type') or '').lower() == 'stage')
    return '\n'.join(lines)
