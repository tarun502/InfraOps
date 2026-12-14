"""Local-only API for starting and inspecting infrastructure runs."""

import asyncio
import json
import os
from pathlib import Path
import sqlite3
from typing import Literal
from uuid import UUID

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Path as ApiPath, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .azure import DevOps
from .approved_build import allocation_manifest, manifest_bytes, queue_approved_build
from .chat import Message, ProjectConfirmations, build_summary, chat_turn, ollama_intent
from .devops_projects import DevOpsProjects
from .devops_repositories import Repositories
from .devops_sessions import COOKIE, SESSION_SECONDS, DevOpsSessions
from .diagnosis import diagnose, failed
from .planning import RunRequest
from .repository_status import repository_status
from .runs import Runs


class ProjectAccess(BaseModel):
    organization: str = Field(min_length=1, max_length=50)
    pat: SecretStr = Field(min_length=1, max_length=512)


class ProjectCreation(ProjectAccess):
    name: str = Field(min_length=1, max_length=63)
    approved: bool = False


class ChatRequest(BaseModel):
    messages: list[Message] = Field(min_length=1, max_length=12)
    credentials: ProjectAccess | None = None
    selected_run_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')
    studio_hint: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')


class ChatConfirmation(BaseModel):
    token: str = Field(pattern=r'^[a-f0-9]{32}$')
    organization: str | None = Field(default=None, min_length=1, max_length=50)
    pat: SecretStr | None = Field(default=None, min_length=1, max_length=512)
    approved: bool = True


class ApprovalDecision(BaseModel):
    decision: Literal['approved', 'rejected']


class KnowledgePath(BaseModel):
    path: str = Field(min_length=1, max_length=600)


class ReviewedSolution(BaseModel):
    title: str = Field(min_length=1, max_length=150)
    text: str = Field(min_length=1, max_length=6000)
    reviewed: bool = False


def create_app(runs=None, devops_factory=DevOps.from_env, projects_factory=DevOpsProjects, infer=ollama_intent):
    runs = runs or Runs.from_env()
    confirmations = ProjectConfirmations()
    sessions = DevOpsSessions()
    assets = Path(__file__).with_name('web')
    app = FastAPI(title='InfraOps', docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['localhost', '127.0.0.1'])
    app.mount('/assets', StaticFiles(directory=assets), name='assets')

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, error: RequestValidationError):
        # Omit original input and validation context from responses that may contain a PAT.
        return JSONResponse({'detail': [{key: item[key] for key in ('loc', 'msg', 'type')}
                                        for item in error.errors()]}, status_code=422)

    @app.middleware('http')
    async def local_headers(request, call_next):
        origin = request.headers.get('origin')
        allowed_origin = f'{request.url.scheme}://{request.headers.get("host", "")}'
        if request.method == 'POST' and origin is not None and origin != allowed_origin:
            return Response(status_code=403)
        response = await call_next(request)
        response.headers.update({'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'no-store',
                                 'Content-Security-Policy': "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"})
        return response

    @app.get('/')
    def dashboard():
        return FileResponse(assets / 'index.html')

    @app.get('/api/config')
    def config():
        return {'live': os.getenv('INFRA_ENABLE_LIVE') == '1',
                'devops': all(os.getenv(key) for key in ('INFRA_DEVOPS_ORG', 'INFRA_DEVOPS_PROJECT', 'INFRA_DEVOPS_PAT')),
                'multi_agent': runs.team is not None, 'knowledge': runs.knowledge is not None}

    def knowledge_service():
        if runs.knowledge is None:
            raise HTTPException(404, 'The local knowledge base is disabled.')
        return runs.knowledge

    @app.get('/api/knowledge')
    def knowledge_documents():
        return knowledge_service().documents()

    @app.get('/api/knowledge/preview')
    def knowledge_preview(path: str):
        service = knowledge_service()
        document = next((row for row in service.documents() if row['path'] == path), None)
        if document is None:
            raise HTTPException(404, 'The indexed document was not found.')
        return {'document': document, 'sources': service.preview(path)}

    @app.post('/api/knowledge/index')
    def knowledge_index(restore: bool = False):
        return knowledge_service().index(restore=restore)

    @app.get('/api/knowledge/search')
    def knowledge_search(q: str, repository: str | None = None, kind: str | None = None, resource: str | None = None):
        return knowledge_service().search(q, repository=repository, kind=kind, resource=resource)

    @app.post('/api/knowledge/remove')
    def knowledge_remove(item: KnowledgePath):
        service = knowledge_service()
        if not any(row['path'] == item.path for row in service.documents()):
            raise HTTPException(404, 'The indexed document was not found.')
        service.remove(item.path)
        return service.documents()

    @app.post('/api/knowledge/solutions', status_code=201)
    def knowledge_solution(item: ReviewedSolution, request: Request):
        if not item.reviewed:
            raise HTTPException(409, 'Review the solution before saving it.')
        session = session_for(request)
        secret = session.credentials.pat.get_secret_value() if session else ''
        if secret and (secret in item.title or secret in item.text):
            raise HTTPException(422, 'Remove the Azure DevOps token before saving the solution.')
        return {'path': knowledge_service().save_solution(item.title, item.text)}

    @app.get('/api/runs')
    def list_runs():
        return runs.list()

    @app.get('/api/studio/overview')
    def studio_overview(request: Request):
        model = os.getenv('INFRA_OLLAMA_MODEL', 'qwen3.5:4b')
        reachable, available = False, False
        try:
            with httpx.Client(timeout=1, trust_env=False) as client:
                response = client.get(os.getenv('INFRA_OLLAMA_URL', 'http://127.0.0.1:11434').rstrip('/') + '/api/tags')
                response.raise_for_status()
                installed = {entry.get('name') for entry in response.json()['models']}
                reachable, available = True, model in installed or f'{model}:latest' in installed
        except (ValueError, KeyError, TypeError, httpx.HTTPError):
            pass
        session = session_for(request)
        active = sum(run['status'] in {'queued', 'running'} for run in runs.list())
        return {'model': model, 'ollama_reachable': reachable, 'model_available': available, 'team': runs.team is not None,
                'knowledge': runs.knowledge is not None, 'documents': len(runs.knowledge.documents()) if runs.knowledge else 0,
                'active': active, 'azure_connected': session is not None,
                'pending': confirmations.count(session.credentials.organization) if session else 0,
                'pipeline_pending': session.observed_pending() if session else None}

    @app.get('/api/studio')
    def studio_runs():
        return runs.studio.list()

    @app.get('/api/studio/{run_id}/events')
    async def studio_events(run_id: str, request: Request, after: int = 0, wait_for: bool = False):
        current = await run_in_threadpool(runs.studio.get, run_id)
        if wait_for and current is None:
            for _ in range(30):
                if await request.is_disconnected():
                    break
                await asyncio.sleep(.2)
                current = await run_in_threadpool(runs.studio.get, run_id)
                if current:
                    break
        if current is None:
            raise HTTPException(404, 'Workflow event history was not found.')
        try:
            cursor = max(after, int(request.headers.get('last-event-id', '0')), 0)
        except ValueError:
            cursor = max(after, 0)

        async def stream():
            nonlocal cursor
            yield 'retry: 1500\n\n'
            ticks = 0
            while not await request.is_disconnected():
                events = await run_in_threadpool(runs.studio.events, run_id, cursor)
                for item in events:
                    cursor = item['id']
                    yield f"id: {cursor}\ndata: {json.dumps(item)}\n\n"
                if len(events) == 100:
                    continue
                entry = await run_in_threadpool(runs.studio.get, run_id)
                if entry['status'] in {'queued', 'running'}:
                    try:
                        local = await run_in_threadpool(runs.get, run_id)
                        if local['status'] == 'interrupted':
                            entry['status'] = local['status']
                    except KeyError:
                        pass
                if entry['status'] not in {'queued', 'running'}:
                    if not await run_in_threadpool(runs.studio.events, run_id, cursor):
                        yield f"event: closed\ndata: {json.dumps(entry)}\n\n"
                        break
                    continue
                ticks += 1
                if ticks % 24 == 0:
                    yield ': heartbeat\n\n'
                await asyncio.sleep(.5)

        return StreamingResponse(stream(), media_type='text/event-stream', headers={'X-Accel-Buffering': 'no'})

    @app.get('/api/evaluation/{dataset}')
    def evaluation(dataset: Literal['scripted', 'live']):
        directory = Path(__file__).resolve().parent.parent / 'evaluation'
        file = (directory / 'live' if dataset == 'live' else directory) / 'results.json'
        if not file.is_file():
            raise HTTPException(404, 'This benchmark has not been evaluated.')
        return FileResponse(file, media_type='application/json')

    @app.post('/api/runs', status_code=202)
    def start_run(request: RunRequest, background: BackgroundTasks):
        run = runs.create(request)
        background.add_task(runs.execute, run['id'])
        return run

    @app.get('/api/runs/{run_id}')
    def get_run(run_id: str):
        try:
            return runs.get(run_id)
        except KeyError as exc:
            raise HTTPException(404, 'Run not found') from exc

    @app.get('/api/runs/{run_id}/allocation')
    def export(run_id: str):
        run = get_run(run_id)
        allocation = run['result'].get('allocation')
        if run['status'] != 'succeeded' or not allocation:
            raise HTTPException(409, 'An allocation is available after successful validation')
        return Response(json.dumps(allocation, indent=2), media_type='application/json',
                        headers={'Content-Disposition': f'attachment; filename="allocation-{run_id}.json"'})

    @app.get('/api/runs/{run_id}/manifest')
    def export_manifest(run_id: str):
        run = get_run(run_id)
        if run['status'] != 'succeeded':
            raise HTTPException(409, 'The manifest is available after successful validation')
        snapshot = run.get('approved_build', {}).get('manifest') or allocation_manifest(run)
        return Response(manifest_bytes(snapshot), media_type='application/json',
                        headers={'Content-Disposition': f'attachment; filename="approved-input-{run_id}.json"'})

    @app.get('/api/devops/builds')
    def get_builds():
        try:
            return devops_factory().list_builds()
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.get('/api/devops/builds/{build_id}')
    def get_build(build_id: int = ApiPath(ge=1), run_id: str | None = None):
        try:
            devops = devops_factory()
            if run_id:
                pipeline = get_run(run_id)['result'].get('pipeline', {})
                if pipeline.get('project') != devops.base or pipeline.get('id') != build_id:
                    raise HTTPException(409, 'The linked build belongs to a different configured Azure DevOps project')
            return devops.get_build(build_id)
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(502, str(exc)) from exc

    def call_projects(credentials, operation):
        try:
            client = projects_factory(credentials.organization, credentials.pat.get_secret_value())
            return operation(client)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except (KeyError, TypeError, OSError) as exc:
            raise HTTPException(502, 'Azure DevOps setup or response could not be read') from exc

    def session_for(request):
        return sessions.get(request.cookies.get(COOKIE))

    def session_access(request, explicit=None):
        session = session_for(request) if explicit is None else None
        access = explicit if session is None else session.credentials
        if access is None:
            raise HTTPException(401, 'Your Azure DevOps session ended. Connect again to continue.')
        return access, session

    @app.get('/api/devops/session')
    def session_status(request: Request):
        session = session_for(request)
        if session is None:
            return {'organization': None, 'watches': []}
        return {'organization': session.credentials.organization, 'watches': session.snapshot()}

    @app.post('/api/devops/session')
    def connect_session(request: Request, credentials: ProjectAccess, response: Response):
        call_projects(credentials, lambda client: client.list_projects())
        token = sessions.replace(request.cookies.get(COOKIE), credentials)
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True, samesite='strict',
                            secure=request.url.scheme == 'https')
        return {'organization': credentials.organization, 'watches': []}

    @app.post('/api/devops/session/disconnect')
    def disconnect_session(request: Request, response: Response):
        sessions.remove(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE, httponly=True, samesite='strict')
        return {'disconnected': True}

    @app.post('/api/chat')
    def chat(request: ChatRequest, background: BackgroundTasks, http_request: Request):
        if request.messages[-1].role != 'user':
            raise HTTPException(422, 'End the conversation with a user message')
        session = session_for(http_request) if request.credentials is None else None
        access = request.credentials or (session.credentials if session else None)
        if access and any(access.pat.get_secret_value() in entry.text for entry in request.messages):
            raise HTTPException(422, 'Remove the token from the conversation. Use Connect Azure DevOps to enter it.')
        if request.studio_hint:
            try:
                runs.studio.create('Chat request', 'local', request.studio_hint)
            except sqlite3.IntegrityError as exc:
                raise HTTPException(409, 'This chat review is already recorded.') from exc

        def turn(client):
            return chat_turn(request.messages, infer=infer, start_run=lambda workflow: start_run(workflow, background),
                             runs=runs, projects=client, confirmations=confirmations, selected_run_id=request.selected_run_id,
                             studio_hint=request.studio_hint,
                             diagnose_build=lambda project, build, logs: diagnose(
                                 runs.team, project, build, logs, secrets=(access.pat.get_secret_value(),) if access else (),
                                 studio=runs.studio, studio_hint=request.studio_hint))

        try:
            if access:
                result = call_projects(access, turn)
                if session and result.get('watch_build'):
                    session.track(result)
                return result
            return turn(None)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        finally:
            if request.studio_hint and runs.studio.get(request.studio_hint)['status'] == 'queued':
                runs.studio.finish(request.studio_hint, 'routed', 'Chat request completed without a specialist review.')

    @app.post('/api/chat/confirm')
    def confirm_chat(request: ChatConfirmation, http_request: Request):
        def execute(client):
            action = confirmations.consume(request.token, client.organization)
            if action.get('studio_id'):
                runs.studio.emit(action['studio_id'], 'approval_resolved', sender='operator', recipient='approval',
                                 summary='Server consumed the single-use review decision.',
                                 outcome='approved' if request.approved else 'rejected')
            if not request.approved:
                return {'reply': 'Rejected. The server closed this approval request.'}
            if action['kind'] == 'project':
                result = client.create_project(action['name'], approved=True)
                if result['status'] != 'ready':
                    return {'reply': f"{result['step']} · {result['error']}", 'url': result.get('project', {}).get('url')}
                return {'reply': f"Created {action['name']}. Its pipeline is idle. Generate an allocation, then ask to build it in this project.",
                        'url': result['project']['url']}
            if action['kind'] in {'deployment', 'ci'}:
                target = action['target']
                build = Repositories(client).queue_reviewed_pipeline(target)
                label = 'deployment' if action['kind'] == 'deployment' else 'CI'
                reply = f"Queued {label} pipeline {target['pipeline']} as run #{build['id']}."
                if target.get('manual_validation'):
                    reply += ' The Human approval stage will appear here when Azure DevOps is ready.'
                return {'reply': reply,
                        'url': build['url'], 'project_id': target['repository']['project_id'],
                        'project_name': action['project_name'], 'build_id': build['id'], 'watch_build': True, 'show_run_logs': True}
            plan = action['plan']
            target = plan['target']
            build = queue_approved_build(runs, client, plan)
            return {'reply': f"Queued run #{build['build_id']} with approved allocation {plan['sha256']}. "
                             'The Human approval stage will appear here when Azure DevOps is ready.',
                    'url': build['build_url'], 'run_id': plan['manifest']['run_id'], 'project_id': target['project_id'],
                    'project_name': target['project'], 'build_id': build['build_id'], 'watch_build': True,
                    'show_run_logs': True}

        explicit = ProjectAccess(organization=request.organization, pat=request.pat) if request.organization is not None and request.pat is not None else None
        access, session = session_access(http_request, explicit)
        result = call_projects(access, execute)
        if session and result.get('watch_build'):
            session.track(result)
        return result

    @app.post('/api/chat/projects/{project_id}/builds/{build_id}')
    def watch_chat_build(project_id: UUID, project_name: str, http_request: Request, credentials: ProjectAccess | None = None,
                         build_id: int = ApiPath(ge=1), logs: bool = False, completed_logs: bool = False, track: bool = False):
        access, session = session_access(http_request, credentials)
        key = (str(project_id), build_id)
        if session and completed_logs and not logs:
            stored = session.terminal_result(key)
            if stored:
                return stored

        def inspect(client):
            devops = client.builds(str(project_id))
            build = devops.get_build(build_id)
            response = {'reply': build_summary(project_name, build), 'url': build['url'], 'status': build['status'],
                        'project_id': str(project_id), 'project_name': project_name, 'build_id': build_id,
                        'has_failed_stage': failed(build)}
            if track and session:
                session.track(response)
            if build['status'] != 'completed':
                try:
                    response['approvals'] = devops.pending_approvals(build)
                except ValueError:
                    response['approval_error'] = 'Azure DevOps approval details are unavailable for this connection.'
            if session:
                session.record_pending(key, len(response.get('approvals', [])) if not response.get('approval_error') else None)
            if logs or (completed_logs and build['status'] == 'completed'):
                try:
                    response['logs'] = devops.build_logs(build)
                    response['reply'] += '\nRecent log excerpts are shown below.' if response['logs'] else '\nNo logs are available yet.'
                except ValueError as exc:
                    response['reply'] += f'\n{exc}'
                if response['has_failed_stage']:
                    response.update(diagnose(runs.team, project_name, build, response.get('logs', []),
                                             secrets=(access.pat.get_secret_value(),), studio=runs.studio))
                if session and build['status'] == 'completed' and response.get('logs'):
                    session.save_terminal(key, response)
            return response

        return call_projects(access, inspect)

    @app.post('/api/devops/projects/{project_id}/builds/{build_id}/approvals/{approval_id}')
    def update_approval(project_id: UUID, approval_id: UUID, request: ApprovalDecision, http_request: Request,
                        build_id: int = ApiPath(ge=1)):
        access, _ = session_access(http_request)

        def decide(client):
            try:
                status = client.builds(str(project_id)).decide_approval(build_id, approval_id, request.decision)
            except ValueError as exc:
                raise ValueError(f'{exc} Azure DevOps requires approval permissions for this identity.') from exc
            return {'status': status}

        return call_projects(access, decide)

    @app.post('/api/devops/projects/query')
    def list_projects(http_request: Request, credentials: ProjectAccess | None = None):
        return call_projects(session_access(http_request, credentials)[0], lambda client: client.list_projects())

    @app.post('/api/devops/projects/create')
    def create_project(request: ProjectCreation):
        return call_projects(request, lambda client: client.create_project(request.name, approved=request.approved))

    @app.post('/api/devops/projects/{project_id}/query')
    def inspect_project(project_id: UUID, http_request: Request, credentials: ProjectAccess | None = None):
        key = str(project_id)

        def inspect(client):
            project = client.project(key)
            return {'project': project,
                    'builds': client.builds(key).list_builds() if project['state'] == 'wellFormed' else []}

        return call_projects(session_access(http_request, credentials)[0], inspect)

    @app.post('/api/devops/projects/{project_id}/builds/{build_id}/query')
    def inspect_project_build(project_id: UUID, http_request: Request, credentials: ProjectAccess | None = None,
                              build_id: int = ApiPath(ge=1)):
        def inspect(client):
            devops = client.builds(str(project_id))
            build = devops.get_build(build_id)
            try:
                build['approvals'] = devops.pending_approvals(build)
            except ValueError:
                build['approval_error'] = 'Azure DevOps approval details are unavailable for this connection.'
            return build
        return call_projects(session_access(http_request, credentials)[0], inspect)

    @app.post('/api/devops/projects/{project_id}/repositories/query')
    def list_project_repositories(project_id: UUID, http_request: Request, credentials: ProjectAccess | None = None):
        return call_projects(session_access(http_request, credentials)[0], lambda client: Repositories(client).list(str(project_id)))

    @app.post('/api/devops/projects/{project_id}/repository-status/query')
    def project_repository_status(project_id: UUID, http_request: Request, credentials: ProjectAccess | None = None):
        key = str(project_id)
        return call_projects(session_access(http_request, credentials)[0], lambda client: repository_status(client.builds(key), Repositories(client).list(key)))

    @app.post('/api/devops/projects/{project_id}/repositories/{repository_id}/query')
    def inspect_repository(project_id: UUID, repository_id: UUID, http_request: Request, credentials: ProjectAccess | None = None):
        def inspect(client):
            repositories = Repositories(client)
            repo = next((item for item in repositories.list(str(project_id)) if item['id'] == str(repository_id)), None)
            if repo is None:
                raise HTTPException(404, 'Repository not found in that project')
            return repositories.overview(repo)
        return call_projects(session_access(http_request, credentials)[0], inspect)

    return app
