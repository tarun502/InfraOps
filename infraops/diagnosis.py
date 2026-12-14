"""Convert failure telemetry into bounded, read-only model evidence."""

from .knowledge import sanitize


def failed(build):
    return build.get('result') in {'failed', 'partiallySucceeded'} or any(
        row.get('result') in {'failed', 'partiallySucceeded'} for row in build.get('stages', []))


def diagnose(team, project, build, logs, *, secrets=(), studio=None, studio_hint=None):
    if team is None or not failed(build):
        return {}
    records = build.get('stages', [])
    parents = {row.get('id'): row for row in records if row.get('id')}
    timeline = []
    for row in records:
        if row.get('result') not in {'failed', 'partiallySucceeded'}:
            continue
        parent = parents.get(row.get('parentId'), {})
        stage = parents.get(parent.get('parentId'), {})
        timeline.append({'name': sanitize(row.get('name') or '', secrets), 'type': row.get('type'),
                         'result': row.get('result'), 'log_id': row.get('log_id'),
                         'parent': sanitize(parent.get('name') or '', secrets),
                         'stage': sanitize(stage.get('name') or '', secrets)})
    excerpts = [{'id': log['id'], 'name': sanitize(log['name'], secrets),
                 'text': sanitize(log['text'], secrets)[-2200:]} for log in logs[:4]]
    objective = f'Identify the cause of Azure DevOps build {build["id"]} in {sanitize(project, secrets)}'
    facts = {
        'target': {'id': build['id'], 'result': build.get('result')},
        'timeline': timeline[-15:], 'log_evidence': excerpts,
    }
    result, key = studio.review(team, 'monitoring', objective, facts, run_id=studio_hint) if studio else (
        team.run('monitoring', objective, facts), None)
    return {'team': result.model_dump(mode='json', exclude={'allocation'}), 'failed_records': timeline, 'studio_id': key,
            'remediation_approval': 'Review any proposed change and request a fresh approval before executing it.'}
