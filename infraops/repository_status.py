"""Build status and Azure Pipelines environment history for the project monitor."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor


ENVIRONMENTS = 'pipelines/environments'
ENVIRONMENT_API = '7.2-preview.1'


def deployment_state(record):
    result = record.get('result')
    if result:
        return {'succeeded': 'deployed', 'succeededWithIssues': 'deployedWithIssues', 'failed': 'failed',
                'canceled': 'stopped', 'abandoned': 'stopped', 'skipped': 'skipped',
                'manuallyQueued': 'queued', 'dependentOnManualQueue': 'queued'}.get(result, 'unknown')
    if record.get('finishTime'):
        return 'unknown'
    return 'running' if record.get('startTime') else 'queued'


def deployments_by_repository(devops, builds):
    try:
        envs = devops.request(ENVIRONMENTS, params={'api-version': ENVIRONMENT_API, '$top': 20})['value']
    except (ValueError, TypeError, KeyError):
        return {}, 'unavailable'
    if not envs:
        return {}, 'available'

    def load_environment(env):
        try:
            rows = devops.request(f"{ENVIRONMENTS}/{int(env['id'])}/environmentdeploymentrecords",
                                  params={'api-version': ENVIRONMENT_API, 'top': 40})['value']
            return env, rows
        except (ValueError, TypeError, KeyError):
            return env, None

    with ThreadPoolExecutor(max_workers=5) as workers:
        histories = list(workers.map(load_environment, envs))
    partial = len(envs) >= 20 or any(rows is None or len(rows) >= 40 for _, rows in histories)
    if not any(rows for _, rows in histories):
        return {}, 'partial' if partial else 'available'

    build_repos = {str(row['id']): row['repository_id'] for row in builds if row.get('repository_id')}
    try:
        definitions = devops.request('build/definitions', params={'includeAllProperties': 'true', '$top': 100})['value']
    except (ValueError, TypeError, KeyError):
        definitions = []
        partial = True
    definition_repos = {str(row['id']): (row.get('repository') or {}).get('id') for row in definitions}
    latest = defaultdict(dict)
    for env, records in histories:
        for row in records or []:
            build_id = (row.get('owner') or {}).get('id')
            pipeline_id = (row.get('definition') or {}).get('id')
            repository = build_repos.get(str(build_id)) or definition_repos.get(str(pipeline_id))
            if not repository:
                partial = True
                continue
            timestamp = row.get('queueTime') or row.get('startTime') or row.get('finishTime') or ''
            key = (timestamp, int(row.get('id') or 0))
            records_for_repo = latest[repository.casefold()]
            if env['id'] not in records_for_repo or key > records_for_repo[env['id']][0]:
                records_for_repo[env['id']] = (key, {'environment': env['name'], 'status': deployment_state(row),
                    'timestamp': timestamp, 'build_id': build_id,
                    'url': f"{devops.base}/_environments/{int(env['id'])}?view=deployments"})
    return {repo: [record for _, record in sorted(by_env.values(), key=lambda item: item[0], reverse=True)]
            for repo, by_env in latest.items()}, 'partial' if partial else 'available'


def repository_status(devops, repositories):
    if not repositories:
        return {'repositories': [], 'build_history': 'available', 'deployment_history': 'available'}
    try:
        builds = devops.list_builds(limit=100)
        build_history = 'available'
    except (ValueError, TypeError, KeyError):
        builds = []
        build_history = 'unavailable'
    by_repo = {}
    for build in builds:
        if build.get('repository_id'):
            by_repo.setdefault(build['repository_id'].casefold(), build)

    def mark_manual_approval(build):
        try:
            rows = devops.request(f"build/builds/{build['id']}/timeline").get('records', [])
        except ValueError:
            return
        if any(row.get('state') == 'inProgress' and row.get('name') in {
                'Human approval', 'Review repository build', 'Review allocation before build', 'ManualValidation'} for row in rows):
            build['status'] = 'awaitingApproval'

    active = [build for build in by_repo.values() if build['status'] in {'notStarted', 'inProgress', 'postponed'} and not build['result']]
    if active:
        with ThreadPoolExecutor(max_workers=5) as workers:
            list(workers.map(mark_manual_approval, active[:10]))
    deployments, deployment_history = deployments_by_repository(devops, builds)
    return {'repositories': [{**row, 'latest_build': by_repo.get(row['id'].casefold()),
                              'deployments': deployments.get(row['id'].casefold(), [])} for row in repositories],
            'build_history': build_history, 'deployment_history': deployment_history}
