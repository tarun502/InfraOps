"""Append-only local workflow audit records and an ordered SSE representation."""

from datetime import UTC, datetime
import json
from uuid import uuid4

from .agents import clean
from .trace_export import export_if_enabled


class Studio:
    def __init__(self, connection):
        self.connection = connection
        with connection() as db:
            db.execute('CREATE TABLE IF NOT EXISTS studio_runs (id TEXT PRIMARY KEY, title TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL, created TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS studio_events (id INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT NOT NULL, stamp TEXT NOT NULL, data TEXT NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS studio_events_run ON studio_events(run,id)')

    def create(self, title, mode, run_id=None):
        key = run_id or uuid4().hex
        stamp = datetime.now(UTC).isoformat(timespec='milliseconds')
        with self.connection() as db:
            db.execute('INSERT INTO studio_runs VALUES (?, ?, ?, ?, ?)', (key, title, mode, 'queued', stamp))
        self.emit(key, 'workflow_queued', summary=title, outcome='queued')
        return key

    def status(self, run_id, status):
        with self.connection() as db:
            db.execute('UPDATE studio_runs SET status=? WHERE id=?', (status, run_id))

    def begin(self, run_id, title, mode):
        with self.connection() as db:
            db.execute('UPDATE studio_runs SET title=?, mode=?, status=? WHERE id=? AND status=?',
                       (title, mode, 'running', run_id, 'queued'))

    def finish(self, run_id, outcome, summary):
        stamp = datetime.now(UTC).isoformat(timespec='milliseconds')
        with self.connection() as db:
            db.execute('INSERT INTO studio_events (run,stamp,data) VALUES (?,?,?)', (run_id, stamp, json.dumps({
                'type': 'workflow_finished', 'summary': clean(summary), 'outcome': outcome})))
            db.execute('UPDATE studio_runs SET status=? WHERE id=?', (outcome, run_id))
        export_if_enabled(self, run_id)

    def emit(self, run_id, kind, **fields):
        stamp = datetime.now(UTC).isoformat(timespec='milliseconds')
        with self.connection() as db:
            db.execute('INSERT INTO studio_events (run,stamp,data) VALUES (?,?,?)',
                       (run_id, stamp, json.dumps({'type': kind, **clean(fields)})))

    def get(self, run_id):
        with self.connection() as db:
            row = db.execute('SELECT id,title,mode,status,created FROM studio_runs WHERE id=?', (run_id,)).fetchone()
        return self._entry(row) if row else None

    @staticmethod
    def _entry(row):
        return dict(zip(('id', 'title', 'mode', 'status', 'created'), row))

    def list(self):
        with self.connection() as db:
            return [self._entry(row) for row in db.execute(
                "SELECT id,title,mode,status,created FROM studio_runs WHERE status!='routed' ORDER BY created DESC,id DESC LIMIT 50")]

    def events(self, run_id, after):
        with self.connection() as db:
            return [{'id': number, 'stamp': stamp, **json.loads(data)} for number, stamp, data in db.execute(
                'SELECT id,stamp,data FROM studio_events WHERE run=? AND id>? ORDER BY id LIMIT 100', (run_id, after))]

    def review(self, team, route, objective, facts, *, run_id=None):
        title = f'{route.capitalize()} review'
        mode = 'live' if route in {'devops', 'monitoring'} else 'local'
        key = run_id or self.create(title, mode)
        self.begin(key, title, mode)
        try:
            result = team.run(route, objective, facts, emit=lambda kind, **fields: self.emit(key, kind, **fields))
        except Exception:
            self.finish(key, 'failed', 'Review could not finish.')
            raise
        self.finish(key, result.status, result.summary)
        return result, key
