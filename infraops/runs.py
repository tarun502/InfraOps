"""Persist workflow results and coordinate explicit pipeline queue requests."""

from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit
from uuid import uuid4

from .azure import AzureCatalog, DevOps
from .agents import Team
from .knowledge import Knowledge, flag
from .planning import RunRequest
from .studio import Studio
from .workflow import STAGES, ollama_advisor, run_workflow


def now():
    return datetime.now(UTC).isoformat(timespec='milliseconds')


class Runs:
    def __init__(self, database: Path, root: Path):
        self.database = database.resolve()
        self.root = root.resolve()
        self.knowledge = None
        self.team = None
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute('CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, created TEXT NOT NULL, data TEXT NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS runs_created ON runs(created DESC)')
        self.studio = Studio(self.connection)
        if flag('INFRA_RAG_ENABLED'):
            self.knowledge = Knowledge(self)
        if flag('INFRA_MULTI_AGENT_ENABLED'):
            self.team = Team(self.knowledge)

    @classmethod
    def from_env(cls):
        return cls(Path(os.getenv('INFRA_DB', '.state/runs.sqlite3')), Path(os.getenv('INFRA_ROOT', '.')))

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.database, timeout=15)) as db, db:
            yield db

    def create(self, request):
        run = {'id': uuid4().hex, 'status': 'queued', 'created': now(), 'request': request.model_dump(mode='json'),
               'stages': [{'id': key, 'name': name, 'status': 'pending'} for key, name in STAGES.items()], 'result': {}}
        with self.connection() as db:
            db.execute('INSERT INTO runs VALUES (?, ?, ?)', (run['id'], run['created'], json.dumps(run)))
        self.studio.create('Terraform workflow', run['request']['mode'], run['id'])
        return run

    @staticmethod
    def _read(db, run_id):
        row = db.execute('SELECT data FROM runs WHERE id = ?', (run_id,)).fetchone()
        if not row:
            raise KeyError('Run not found')
        return json.loads(row[0])

    @staticmethod
    def _display(run):
        last_progress = run.get('updated', run['created'])
        if run['status'] in {'queued', 'running'} and datetime.fromisoformat(last_progress) < datetime.now(UTC) - timedelta(hours=1):
            run['status'] = 'interrupted'
            run['result']['error'] = 'The workflow stopped reporting progress. Start a new run to retry.'
        return run

    def get(self, run_id):
        with self.connection() as db:
            return self._display(self._read(db, run_id))

    def list(self):
        with self.connection() as db:
            records = db.execute('SELECT data FROM runs ORDER BY created DESC, id DESC LIMIT 100').fetchall()
        runs = [self._display(json.loads(data)) for data, in records]
        return [{key: run[key] for key in ('id', 'created', 'request', 'status')} for run in runs]

    def update(self, run_id, change):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            run = self._read(db, run_id)
            change(run)
            run['updated'] = now()
            db.execute('UPDATE runs SET data = ? WHERE id = ?', (json.dumps(run), run_id))
        return run

    def execute(self, run_id):
        def start(run):
            if run['status'] != 'queued':
                raise ValueError('This run has already started')
            run.update(status='running', started=now())

        run = self.update(run_id, start)
        self.studio.status(run_id, 'running')
        request = RunRequest.model_validate(run['request'])
        def emit(kind, **fields):
            self.studio.emit(run_id, kind, **fields)

        def progress(name, status, updates):
            def record(run):
                stage = next(stage for stage in run['stages'] if stage['id'] == name)
                stage['status'] = status
                stage['started' if status == 'running' else 'finished'] = now()
                run['result'].update(updates)
            self.update(run_id, record)
            kind = 'validation_failed' if name == 'validate' and status == 'failed' else 'workflow_stage'
            report = updates.get('validation')
            emit(kind, sender='workflow', recipient=name, summary=STAGES[name], outcome=status,
                 diagnostics=[{'severity': row['severity'], 'summary': row['summary']} for row in report['diagnostics']] if report else [])

        error = None
        completed = {}
        try:
            catalog = None
            if request.mode == 'live':
                if os.getenv('INFRA_ENABLE_LIVE') != '1':
                    raise ValueError('Live catalog access is disabled. Set INFRA_ENABLE_LIVE=1 to enable it.')
                catalog = AzureCatalog(os.getenv('INFRA_AZURE_SUBSCRIPTION', ''))
            advisor = None
            if request.advisor == 'ollama':
                url = os.getenv('INFRA_OLLAMA_URL', 'http://127.0.0.1:11434')
                parsed = urlsplit(url)
                if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password:
                    raise ValueError('Set INFRA_OLLAMA_URL to a valid HTTP(S) Ollama endpoint')
                advisor = ollama_advisor(url, os.getenv('INFRA_OLLAMA_MODEL', 'qwen3.5:4b'))
            def team_progress(trace):
                self.update(run_id, lambda record: record['result'].update(
                    team={'status': 'running', 'trace': [item.model_dump(mode='json') for item in trace]}))

            completed = run_workflow(request, self.root, terraform=os.getenv('INFRA_TERRAFORM', 'terraform'),
                                     catalog=catalog, advisor=advisor, on_stage=progress, team=self.team, on_team=team_progress, emit=emit)
            error = completed.get('error')
        except ValueError as exc:
            error = str(exc)
        except Exception as exc:
            error = f'Workflow failed unexpectedly ({type(exc).__name__})'

        def finish(run):
            run.update(status='failed' if error else 'succeeded', finished=now())
            for key in ('team', 'policy', 'allocation', 'recommendations'):
                if key in completed:
                    run['result'][key] = completed[key]
            for stage in run['stages']:
                if stage['status'] == 'pending':
                    stage['status'] = 'skipped'
                elif stage['status'] == 'running':
                    stage.update(status='failed', finished=now())
            if error:
                run['result']['error'] = error
        result = self.update(run_id, finish)
        self.studio.finish(run_id, result['status'], error or 'Terraform workflow completed.')
        return result

    def queue(self, run_id, branch, approved, devops: DevOps):
        devops.check_queue_request(branch, approved)

        def reserve(run):
            pipeline = run['result'].get('pipeline', {})
            if run['request']['mode'] != 'live' or run['status'] != 'succeeded':
                raise ValueError('Only successful live workflows can queue a pipeline')
            if pipeline.get('status') != 'not_queued':
                raise ValueError('A pipeline request already exists for this run. Check Azure DevOps before retrying.')
            pipeline.update(status='queue_requested', branch=branch, project=devops.base,
                            definition=devops.definition, requested=now())

        run = self.update(run_id, reserve)
        try:
            build = devops.queue(branch, module=run['result']['inventory'][0]['path'], approved=approved)
        except (ValueError, KeyError, TypeError):
            def mark_unknown(record):
                current = record['result']['pipeline']
                if current['status'] == 'queue_requested':
                    current['status'] = 'queue_unknown'
            self.update(run_id, mark_unknown)
            raise ValueError('Azure DevOps queue outcome is unconfirmed. Check the target pipeline before taking further action.') from None

        return self.update(run_id, lambda run: run['result']['pipeline'].update(
            status='queued', id=build['id'], url=build['url'], result=build['result']))

    def reconcile(self, run_id, build_id, devops: DevOps):
        run = self.get(run_id)
        pipeline = run['result'].get('pipeline', {})
        if pipeline.get('status') not in {'queue_requested', 'queue_unknown'} or pipeline.get('project') != devops.base:
            raise ValueError('This run has no unconfirmed queue request in the configured project')
        build = devops.get_build(build_id)
        if (build['branch'] != pipeline['branch'] or build['definition'] != pipeline['definition']
                or not build['created'] or datetime.fromisoformat(build['created']) < datetime.fromisoformat(pipeline['requested'])):
            raise ValueError('The build does not match the queue request definition, branch and time')

        def attach(record):
            current = record['result']['pipeline']
            if current.get('status') not in {'queue_requested', 'queue_unknown'}:
                raise ValueError('A build has already been linked to this run')
            current.update(status='queued', id=build['id'], url=build['url'], result=build['result'])

        return self.update(run_id, attach)
