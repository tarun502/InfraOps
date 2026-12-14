"""Local document index. Retrieved content is evidence, never executable input."""

from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from threading import RLock
from uuid import NAMESPACE_URL, uuid5

import hcl2
import yaml
from pydantic import BaseModel
from langchain_ollama import OllamaEmbeddings
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from .terraform import blocks


SECRET = re.compile(r'(?i)(?<![A-Za-z0-9])(?:password|passwd|secret|token|api[_ -]?key|client[_ -]?secret|authorization|account[_ -]?key|connection[_ -]?string|sas|credential|pat|bearer|private[_ -]?key)(?![A-Za-z0-9])')
OPAQUE = re.compile(r'(?<!\w)[A-Za-z0-9_+/=-]{40,}(?!\w)|\b(?:gh[pousr]_|sk-|AKIA)[A-Za-z0-9_-]{12,}')
PRIVATE_KEY = re.compile(r'-----BEGIN [^\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^\n]*PRIVATE KEY-----|\Z)')
BLOCKED = {'.git', '.terraform', '.state', '.tools', '.venv', 'node_modules', '__pycache__', 'private', 'secrets', 'logs'}
VECTOR_LOCK = RLock()
INDEX_SCHEMA = 3


def sanitize(text, secrets=()):
    for value in secrets:
        if value:
            text = text.replace(value, '[redacted]')
    text = PRIVATE_KEY.sub(lambda match: '[redacted private key]' + '\n' * match[0].count('\n'), text)
    text = re.sub(r'(?i)https?://[^\s/]+@[^\s]+', '[redacted credential URL]', text)
    return '\n'.join('[redacted sensitive line]' if SECRET.search(line) else OPAQUE.sub('[redacted identifier]', line)
                     for line in text.splitlines())


def flag(name, default=False):
    return os.getenv(name, '1' if default else '0').lower() in {'1', 'true', 'on', 'yes'}


def setting(name, default, lower, upper):
    try:
        return max(lower, min(upper, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


class Source(BaseModel):
    id: str
    document_id: str
    workspace: str
    repository: str
    path: str
    kind: str
    resource: str = ''
    block: str = ''
    lines: tuple[int, int] | None = None
    hash: str
    version: str
    indexed: str
    content: str


def fingerprint(text):
    return sha256(text.encode()).hexdigest()


def terraform_chunks(path, raw):
    document = json.loads(raw) if path.name.endswith('.json') else hcl2.loads(raw, with_meta=True)
    for group in blocks(document, 'terraform'):
        start, end = group.get('__start_line__'), group.get('__end_line__')
        lines = (start, end) if isinstance(start, int) and isinstance(end, int) else None
        version = group.get('required_version')
        if isinstance(version, str) and re.fullmatch(r'[0-9.,<>=~ !-]+', version):
            yield 'terraform', 'required_version', lines, f'terraform required_version {version}'
        for backend in blocks(group, 'backend'):
            for name in backend:
                if not name.startswith('__'):
                    yield 'backend', name, lines, f'backend {name}'
        for providers in blocks(group, 'required_providers'):
            for name in providers:
                if not name.startswith('__'):
                    yield 'provider', name, lines, f'required provider {name}'
    for kind in ('resource', 'data', 'variable', 'output', 'provider', 'module'):
        for group in blocks(document, kind):
            for name, body in group.items():
                if name.startswith('__'):
                    continue
                if kind in {'resource', 'data'}:
                    definitions = [(name, f'{name}.{label}', fields) for label, fields in body.items()]
                else:
                    definitions = [(kind, name, body)]
                for resource, label, fields in definitions:
                    keys = sorted(key for key in fields if not key.startswith('__')) if isinstance(fields, dict) else []
                    details = {'attributes': keys}
                    lines = None
                    if isinstance(fields, dict):
                        start, end = fields.get('__start_line__'), fields.get('__end_line__')
                        if isinstance(start, int) and isinstance(end, int):
                            lines = (start, end)
                        if kind == 'module':
                            src = fields.get('source')
                            if isinstance(src, str) and re.fullmatch(r'\.{1,2}/[A-Za-z0-9_./-]+', src):
                                details['local_source'] = src
                        if kind == 'variable':
                            details.update(required='default' not in fields, sensitive=fields.get('sensitive') is True)
                            if fields.get('type') in ('string', 'number', 'bool', 'any'):
                                details['type'] = fields['type']
                        for key in ('required_version', 'version'):
                            value = fields.get(key)
                            if isinstance(value, str) and re.fullmatch(r'[0-9.,<>=~ !-]+', value):
                                details[key] = value
                    yield resource, label, lines, f'{kind} {label}\n{json.dumps(details)}'


def text_chunks(text):
    start, lines = 1, []
    length = 0
    for number, line in enumerate(text.splitlines(), 1):
        if lines and (line.startswith('# ') or line.startswith('## ') or length + len(line) > 1400):
            yield '', '', (start, number - 1), '\n'.join(lines)
            start, lines = number, []
            length = 0
        lines.append(line[:1400])
        length += min(len(line), 1400) + 1
    if lines:
        yield '', '', (start, start + len(lines) - 1), '\n'.join(lines)


def pipeline_chunks(text):
    """Index pipeline structure and task names while eliding scripts and variable values."""
    structure = {'stages', 'jobs', 'steps', 'strategy', 'runOnce', 'deploy', 'pool', 'environment'}
    identifiers = {'stage', 'job', 'deployment', 'task', 'pool', 'vmImage', 'environment', 'name', 'trigger', 'pr'}
    seen = set()

    def visit(node):
        if id(node) in seen:
            return
        seen.add(id(node))
        if isinstance(node, SequenceNode):
            for child in node.value:
                yield from visit(child)
        elif isinstance(node, MappingNode):
            for key, value in node.value:
                if not isinstance(key, ScalarNode):
                    continue
                kind = key.value
                if kind in identifiers and isinstance(value, ScalarNode) and re.fullmatch(r'[\w./@-]{1,120}', value.value):
                    number = key.start_mark.line + 1
                    yield kind, value.value, (number, number), f'{kind} {value.value}'
                if kind in structure:
                    yield from visit(value)

    yield from visit(yaml.compose(text, Loader=yaml.SafeLoader))


class Knowledge:
    def __init__(self, runs, *, root=None, vectors=None, embeddings=None):
        self.runs = runs
        self.root = (runs.root / Path(root or os.getenv('INFRA_KNOWLEDGE_ROOT', '.'))).resolve()
        if not self.root.is_relative_to(runs.root):
            raise ValueError('Knowledge root must be inside the authorized workspace')
        self.workspace = fingerprint(str(runs.root))[:24]
        self.scope = fingerprint(str(self.root))[:24]
        self.model = os.getenv('INFRA_EMBEDDING_MODEL', 'bge-m3')
        self.vector_path = str(Path(vectors or os.getenv('INFRA_VECTOR_DB_PATH', str(runs.database.parent / 'qdrant'))).resolve())
        self.embeddings = embeddings if embeddings is not None else OllamaEmbeddings(
            model=self.model, base_url=os.getenv('INFRA_OLLAMA_URL', 'http://127.0.0.1:11434'),
            client_kwargs={'timeout': setting('INFRA_AGENT_TIMEOUT', 60, 1, 300), 'trust_env': False})
        self.lock = VECTOR_LOCK
        self.collection = f'infraops_{self.scope}_{fingerprint(self.model)[:12]}_v{INDEX_SCHEMA}'
        self.index_signature = fingerprint(f'{self.vector_path}/{self.collection}')
        with runs.connection() as db:
            db.execute('CREATE TABLE IF NOT EXISTS kb_documents (scope TEXT, path TEXT, version TEXT, indexed TEXT, status TEXT, chunks INTEGER, repository TEXT, kind TEXT, PRIMARY KEY (scope,path))')
            db.execute('CREATE VIRTUAL TABLE IF NOT EXISTS kb_search USING fts5(id UNINDEXED, scope UNINDEXED, path, repository, kind UNINDEXED, resource, body, metadata UNINDEXED)')
            db.execute('CREATE TABLE IF NOT EXISTS kb_removed (scope TEXT, path TEXT, PRIMARY KEY(scope,path))')
            db.execute('CREATE TABLE IF NOT EXISTS kb_index (scope TEXT PRIMARY KEY, signature TEXT)')

    def _client(self):
        from qdrant_client import QdrantClient
        return QdrantClient(path=self.vector_path, force_disable_check_same_thread=True)

    def files(self):
        for directory, dirs, names in os.walk(self.root):
            dirs[:] = sorted(name for name in dirs if not name.startswith('.') and name.casefold() not in BLOCKED
                             and not Path(directory, name).is_symlink() and Path(directory, name).resolve().is_relative_to(self.root))
            for name in sorted(names):
                path = Path(directory, name)
                lower = name.casefold()
                if (name.startswith('.') or re.search(r'(?:secret|credential|password|tfstate|tfvars|\.pem|\.key)', lower)
                        or not lower.endswith(('.tf', '.tf.json', '.md', '.yaml', '.yml')) or path.is_symlink()
                        or not path.resolve().is_relative_to(self.root)):
                    continue
                yield path

    def documents(self):
        with self.runs.connection() as db:
            return [dict(zip(('path', 'version', 'indexed', 'status', 'chunks', 'repository', 'kind'), row)) for row in
                    db.execute('SELECT path,version,indexed,status,chunks,repository,kind FROM kb_documents WHERE scope=? ORDER BY path', (self.scope,))]

    def preview(self, path):
        with self.runs.connection() as db:
            return [Source.model_validate_json(row[0]) for row in db.execute(
                'SELECT metadata FROM kb_search WHERE scope=? AND path=? ORDER BY rowid LIMIT 80', (self.scope, path))]

    def _replace(self, path, version, stamp, status, repository, kind, chunks):
        with self.runs.connection() as db:
            db.execute('DELETE FROM kb_search WHERE scope=? AND path=?', (self.scope, path))
            db.executemany('INSERT INTO kb_search VALUES (?,?,?,?,?,?,?,?)', [
                (c.id, self.scope, c.path, c.repository, c.kind, c.resource, c.content, c.model_dump_json()) for c in chunks])
            db.execute('INSERT OR REPLACE INTO kb_documents VALUES (?,?,?,?,?,?,?,?)',
                       (self.scope, path, version, stamp, status, len(chunks), repository, kind))

    def _vectors(self, chunks):
        from contextlib import closing
        from qdrant_client import models
        values = self.embeddings.embed_documents([chunk.content for chunk in chunks])
        with closing(self._client()) as client:
            if not client.collection_exists(self.collection):
                client.create_collection(self.collection, vectors_config=models.VectorParams(size=len(values[0]), distance=models.Distance.COSINE))
            client.upsert(self.collection, [models.PointStruct(id=c.id, vector=v, payload=c.model_dump(mode='json'))
                                            for c, v in zip(chunks, values, strict=True)])

    def _delete_vectors(self, path, keep=()):
        from contextlib import closing
        from qdrant_client import models
        with closing(self._client()) as client:
            for entry in client.get_collections().collections:
                if not entry.name.startswith(f'infraops_{self.scope}_'):
                    continue
                client.delete(entry.name, models.FilterSelector(filter=models.Filter(
                    must=[models.FieldCondition(key='path', match=models.MatchValue(value=path))],
                    must_not=[models.HasIdCondition(has_id=list(keep))] if keep and entry.name == self.collection else None)))

    def remove(self, path, *, exclude=True):
        with self.lock:
            with self.runs.connection() as db:
                db.execute('DELETE FROM kb_search WHERE scope=? AND path=?', (self.scope, path))
                db.execute('DELETE FROM kb_documents WHERE scope=? AND path=?', (self.scope, path))
                if exclude:
                    db.execute('INSERT OR IGNORE INTO kb_removed VALUES (?,?)', (self.scope, path))
            self._delete_vectors(path)

    def index(self, *, restore=False):
        with self.lock:
            existing = {row['path']: row for row in self.documents()}
            with self.runs.connection() as db:
                if restore:
                    db.execute('DELETE FROM kb_removed WHERE scope=?', (self.scope,))
                excluded = {row[0] for row in db.execute('SELECT path FROM kb_removed WHERE scope=?', (self.scope,))}
                same_index = db.execute('SELECT 1 FROM kb_index WHERE scope=? AND signature=?',
                                        (self.scope, self.index_signature)).fetchone()
            seen = set()
            for path in self.files():
                relative = path.relative_to(self.root).as_posix()
                if relative in excluded:
                    continue
                seen.add(relative)
                stamp = datetime.now(UTC).isoformat()
                kind = 'terraform' if path.name.endswith(('.tf', '.tf.json')) else ('pipeline' if path.suffix in {'.yml', '.yaml'} else 'documentation')
                version = ''
                repository = self.root.name
                for parent in [path.parent, *path.parents]:
                    if not parent.is_relative_to(self.root):
                        break
                    if (parent / '.git').exists():
                        repository = parent.name
                        break
                try:
                    if path.stat().st_size > 300_000:
                        raise ValueError('size')
                    raw = path.read_text(encoding='utf-8-sig')
                    version = fingerprint(raw)
                    old = existing.get(relative, {})
                    if same_index and old.get('version') == version and old.get('status') == f'indexed ({self.model})':
                        continue
                    if kind == 'terraform':
                        parts = terraform_chunks(path, raw)
                    elif kind == 'pipeline':
                        parts = pipeline_chunks(raw)
                    else:
                        parts = text_chunks(sanitize(raw))
                    document_id = str(uuid5(NAMESPACE_URL, f'{self.scope}/{relative}'))
                    chunks = []
                    for number, (resource, block, lines, body) in enumerate(parts):
                        body = sanitize(body)
                        digest = fingerprint(body)
                        chunks.append(Source(id=str(uuid5(NAMESPACE_URL, f'{document_id}/{number}/{digest}')), document_id=document_id,
                            workspace=self.workspace, repository=repository, path=relative, kind=kind, resource=resource,
                            block=block, lines=lines, hash=digest, version=version, indexed=stamp, content=body))
                except Exception:
                    self._replace(relative, version, stamp, 'skipped', repository, kind, [])
                    if relative in existing:
                        try:
                            self._delete_vectors(relative)
                        except (OSError, RuntimeError):
                            pass
                    continue
                status = f'indexed ({self.model})'
                try:
                    if chunks:
                        self._vectors(chunks)
                    self._delete_vectors(relative, [c.id for c in chunks])
                except Exception:
                    status = 'keyword only'
                self._replace(relative, version, stamp, status, repository, kind, chunks)
            for path in existing.keys() - seen:
                if existing[path]['kind'] != 'solution':
                    self.remove(path, exclude=False)
            with self.runs.connection() as db:
                db.execute('INSERT OR REPLACE INTO kb_index VALUES (?,?)', (self.scope, self.index_signature))
            return self.documents()

    def save_solution(self, title, text):
        with self.lock:
            clean = sanitize(text)
            version = fingerprint(clean)
            path = f'reviewed-solutions/{version[:16]}.md'
            if any(doc['path'] == path for doc in self.documents()):
                return path
            stamp = datetime.now(UTC).isoformat()
            key = str(uuid5(NAMESPACE_URL, f'{self.scope}/{path}'))
            chunks = [Source(id=key, document_id=key, workspace=self.workspace, repository=self.root.name, path=path,
                             kind='solution', hash=version, version=version, indexed=stamp, content=f'{sanitize(title)}\n{clean}')]
            status = f'indexed ({self.model})'
            try:
                self._vectors(chunks)
            except Exception:
                status = 'keyword only'
            self._replace(path, version, stamp, status, self.root.name, 'solution', chunks)
            return path

    def search(self, query, *, repository=None, kind=None, resource=None):
        limit = setting('INFRA_RETRIEVAL_TOP_K', 6, 1, 20)
        filters = {k: v for k, v in {'repository': repository, 'kind': kind, 'resource': resource}.items() if v}
        query = sanitize(query)[:1000]
        terms = list(dict.fromkeys(re.findall(r'[\w-]+', query)))[:25]
        where = ' AND '.join(f'{key}=?' for key in filters)
        suffix = f' AND {where}' if where else ''
        rankings = []
        with self.lock, self.runs.connection() as db:
            if terms:
                match = ' OR '.join('"' + term + '"' for term in terms)
                rankings.append([row[0] for row in db.execute(
                    'SELECT id FROM kb_search WHERE kb_search MATCH ? AND scope=?' + suffix +
                    ' ORDER BY bm25(kb_search,0,0,2,1,0,4,1,0) LIMIT ?', (match, self.scope, *filters.values(), limit * 3))])
                exact = set(re.findall(r'[A-Za-z0-9_./-]+', query.casefold()))
                structured = [Source.model_validate_json(row[0]) for row in db.execute(
                    "SELECT metadata FROM kb_search WHERE scope=? AND kind='terraform'" + suffix, (self.scope, *filters.values()))]
                rankings.append([source.id for source in structured
                                 if exact & {source.resource.casefold(), source.block.casefold(), source.path.casefold()}][:limit * 3])
            semantic = 'available'
            try:
                from contextlib import closing
                from qdrant_client import models
                with closing(self._client()) as client:
                    if client.collection_exists(self.collection):
                        config = models.Filter(must=[models.FieldCondition(key=key, match=models.MatchValue(value=value))
                                                      for key, value in {'workspace': self.workspace, **filters}.items()])
                        points = client.query_points(self.collection, query=self.embeddings.embed_query(query),
                                                     query_filter=config, limit=limit * 3).points
                        rankings.append([point.id for point in points])
                    else:
                        semantic = 'unavailable'
            except Exception:
                semantic = 'unavailable'
            scores = {}
            for ranked in rankings:
                for rank, key in enumerate(ranked, 1):
                    scores[key] = scores.get(key, 0) + 1 / (60 + rank)
            hits = []
            for key in sorted(scores, key=scores.get, reverse=True):
                row = db.execute('SELECT metadata FROM kb_search WHERE id=? AND scope=?' + suffix, (key, self.scope, *filters.values())).fetchone()
                if row:
                    hits.append(Source.model_validate_json(row[0]))
                if len(hits) >= limit:
                    break
        return {'semantic': semantic, 'sources': hits}
