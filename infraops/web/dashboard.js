'use strict';

const byId = id => document.getElementById(id);
const activity = byId('activity');
const detail = byId('detail');
const state = {source: 'local', selected: null, selectedRepo: null, selectedBuild: null, explicitRun: null,
  config: {}, generation: 0, refreshing: false};
const snapshots = new WeakMap();

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function setContents(target, value, render) {
  const snapshot = JSON.stringify(value);
  if (snapshots.get(target) !== snapshot) {
    snapshots.set(target, snapshot);
    target.replaceChildren(...render());
  }
}

async function request(path, options) {
  const response = await fetch(path, options);
  const body = await response.json();
  if (!response.ok) {
    const message = Array.isArray(body.detail) ? body.detail.map(error => `${error.loc.slice(1).join('.')} ${error.msg}`).join('. ') : body.detail;
    const error = new Error(message || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return body;
}

function sentence(status) {
  const value = String(status ?? 'unknown').replaceAll('_', ' ').replace(/([a-z])([A-Z])/g, '$1 $2');
  return value[0].toUpperCase() + value.slice(1);
}

function badge(status) {
  const tone = {
    succeeded: 'good', failed: 'bad', interrupted: 'bad', canceled: 'bad', stopped: 'bad', partiallySucceeded: 'bad',
    running: 'running', inProgress: 'running', queued: 'running', notStarted: 'running', awaitingApproval: 'running',
    cancelling: 'running', queue_unknown: 'bad'
  }[status] || '';
  return element('span', sentence(status), `badge ${tone}`);
}

function buildBadge(build, history = 'available') {
  const status = build?.result || build?.status || (history === 'unavailable' ? 'unavailable' : 'noBuild');
  const labels = {succeeded: 'Build passed', failed: 'Build failed', notStarted: 'Queued',
                  queued: 'Queued', inProgress: 'Running', running: 'Running', postponed: 'Paused', awaitingApproval: 'Awaiting approval',
                  canceled: 'Stopped', cancelled: 'Stopped', cancelling: 'Stopping', stopped: 'Stopped', abandoned: 'Stopped',
                  partiallySucceeded: 'Passed with issues', noBuild: 'No recent build', unavailable: 'Unavailable'};
  const node = badge(status);
  node.textContent = labels[status] || sentence(status);
  return node;
}

function deploymentBadge(deployment, history) {
  const status = deployment?.status || (history === 'available' ? 'noDeployment' : 'unavailable');
  const labels = {deployed: 'Deployed', deployedWithIssues: 'Deployed with issues', running: 'Deploying',
                  failed: 'Deployment failed', stopped: 'Stopped', queued: 'Queued', skipped: 'Skipped',
                  noDeployment: 'No deployment recorded', unavailable: 'Unavailable'};
  const node = badge(status === 'deployed' ? 'succeeded' : status);
  node.textContent = labels[status] || sentence(status);
  return node;
}

function date(value) {
  return value ? new Date(value).toLocaleString(undefined, {dateStyle: 'medium', timeStyle: 'short'}) : 'Time unavailable';
}

function currency(value) {
  return value === null ? 'Unavailable' : new Intl.NumberFormat(undefined, {style: 'currency', currency: 'USD'}).format(value);
}

function section(title) {
  const block = element('section');
  block.append(element('h3', title));
  return block;
}

function link(text, href) {
  const node = element('a', text, 'button-link');
  node.href = href;
  return node;
}

function steps(rows) {
  const list = element('ul', null, 'steps');
  for (const row of rows) {
    const item = element('li');
    if (row.type) item.dataset.type = row.type.toLowerCase();
    const description = element('div');
    description.append(element('span', row.name));
    if (row.errorCount || row.warningCount) {
      description.append(element('div', `${row.errorCount || 0} errors · ${row.warningCount || 0} warnings`, 'muted'));
    }
    item.append(description, badge(row.result || row.status || row.state));
    list.append(item);
  }
  return list;
}

function table(headers, rows) {
  const wrapper = element('div', null, 'table-wrap');
  const node = element('table');
  const header = node.createTHead().insertRow();
  for (const title of headers) {
    const cell = element('th', title);
    cell.scope = 'col';
    header.append(cell);
  }
  const body = node.createTBody();
  for (const row of rows) {
    const line = body.insertRow();
    for (const value of row) {
      const cell = line.insertCell();
      if (value && typeof value === 'object') cell.append(value);
      else cell.textContent = value;
    }
  }
  wrapper.append(node);
  return wrapper;
}

function details(title, content) {
  const node = element('details');
  node.append(element('summary', title), content);
  return node;
}

function pipeline(build) {
  const block = section(build.source === 'mock' ? 'Mock pipeline' : 'Azure DevOps pipeline');
  block.append(build.source === 'mock' ? badge(build.result || build.status) : buildBadge(build));
  if (build.branch) block.append(element('p', build.branch, 'muted'));
  if (build.timeline_error) block.append(element('p', build.timeline_error, 'muted'));
  if (build.stages?.length) block.append(steps(build.stages));
  if (build.project_id && projects.connected) addRunApprovalControls(block, build);
  if (build.url?.startsWith('https://dev.azure.com/')) {
    const actions = element('div', null, 'detail-actions');
    if (build.project_id && projects.connected) {
      const follow = element('button', 'Follow run and logs in chat', 'secondary');
      follow.type = 'button';
      follow.addEventListener('click', () => {
        watchAzureRun({...build, build_id: build.id, project_name: 'Azure DevOps'});
        focusChat();
        byId('chat-log').scrollIntoView({block: 'center'});
      });
      actions.append(follow);
    }
    actions.append(link('Open in Azure DevOps', build.url));
    block.append(actions);
  }
  return block;
}

function localDetail(run, linkedBuild) {
  const result = run.result;
  const summary = section('Workflow stages');
  summary.append(steps(run.stages));
  if (result.error) summary.append(element('p', result.error, 'error'));
  const blocks = [summary];
  if (result.team) blocks.push(details('Agent decisions and evidence', agentSummary(result.team)));
  if (result.policy?.configured) {
    const policy = section('Infrastructure policy');
    policy.append(badge(result.policy.passed ? 'succeeded' : 'failed'));
    for (const violation of result.policy.violations) policy.append(element('p', violation, 'error'));
    blocks.push(policy);
  }
  if (result.allocation) {
    const allocation = section('Resource allocation');
    allocation.append(table(['Workload', 'SKU', 'VMs', 'vCPU / GiB', 'Monthly USD'], result.allocation.allocations.map(item =>
      [item.workload, item.sku, item.quantity, `${item.vcpus_per_vm} / ${item.memory_gib_per_vm}`, currency(item.monthly_usd)])));
    const comparison = capacityComparison(run.request.workloads, result.allocation.allocations);
    if (comparison) allocation.append(comparison);
    const actions = element('div', null, 'detail-actions');
    const total = result.allocation.monthly_usd;
    actions.append(element('span', total === null ? 'Pricing unavailable' : `Estimated monthly total ${currency(total)}`, 'muted'));
    if (run.status === 'succeeded') actions.append(link('Download JSON', `/api/runs/${run.id}/allocation`));
    allocation.append(actions);
    blocks.push(allocation);
  }
  if (result.validation) {
    const validation = section('Terraform validation');
    validation.append(element('p', result.validation.engine === 'terraform' ? 'Terraform CLI' : 'Static interface checks', 'muted'));
    validation.append(steps(result.validation.checks.map(check => ({name: check.name, result: check.passed ? 'succeeded' : 'failed'}))));
    for (const diagnostic of result.validation.diagnostics) {
      validation.append(element('p', `${sentence(diagnostic.severity)} · ${diagnostic.summary}`, diagnostic.severity === 'error' ? 'error' : 'muted'));
    }
    blocks.push(validation);
  }
  if (result.inventory) {
    const inventory = section('Terraform inventory');
    for (const module of result.inventory) {
      const content = element('div');
      for (const label of ['variables', 'outputs', 'resources', 'data', 'calls']) {
        const keys = Object.keys(module[label]);
        if (keys.length) content.append(element('p', `${sentence(label)} · ${keys.join(', ')}`, 'muted'));
      }
      inventory.append(details(module.path, content));
    }
    blocks.push(inventory);
  }
  if (result.recommendations) {
    const recommendations = section('Recommendations');
    for (const row of result.recommendations) {
      const content = element('div');
      content.append(element('p', row.rationale), table(['Candidate', 'vCPUs', 'Memory (GiB)'], row.options.map(sku =>
        [sku.name, sku.vcpus, sku.memory_gib])));
      recommendations.append(details(`${row.workload} · ${row.sku}`, content));
    }
    blocks.push(recommendations);
  }
  if (result.pipeline) blocks.push(pipeline(linkedBuild || result.pipeline));
  if (run.approved_build) {
    const build = run.approved_build;
    const review = section('Approved allocation build');
    review.append(badge(build.status), element('p', `${build.target.project} · ${build.target.pipeline}`, 'muted'));
    if (build.build_url?.startsWith('https://dev.azure.com/')) review.append(link('Open in Azure DevOps', build.build_url));
    blocks.push(review);
  }
  return blocks;
}

function renderCards(rows, source, selected, connected) {
  if (!rows.length) {
    const empty = source === 'local' ? (connected ? 'No live workflows yet.' : 'No workflows yet. Start a workflow to see its progress here.') : 'No Azure DevOps builds found.';
    return [element('p', empty, 'empty')];
  }
  return rows.map(run => {
    const local = source === 'local';
    const node = element('button', null, 'run-card');
    node.type = 'button';
    node.setAttribute('aria-pressed', String(run.id === selected));
    const description = element('span');
    description.append(element('strong', local ? run.request.module : `${run.name} #${run.number || run.id}`),
      element('small', `${local ? `${sentence(run.request.mode)} · ${run.request.region}` : (run.branch || 'Azure DevOps')} · ${date(run.created)}`));
    node.append(description, badge(run.result || run.status));
    node.addEventListener('click', () => {
      state.selected = run.id;
      refresh();
    });
    return node;
  });
}

async function refresh() {
  const generation = ++state.generation;
  state.refreshing = true;
  const source = state.source;
  const local = source === 'local';
  const connected = projects.connected;
  try {
    if (!local && connected) {
      await renderConnectedProjects(generation);
      return;
    }
    const history = await request('/api/runs');
    const runs = connected ? history.filter(run => run.request.mode === 'live') : history;
    if (generation !== state.generation) return;
    byId('total').textContent = runs.length;
    byId('active').textContent = runs.filter(run => ['running', 'queued'].includes(run.status)).length;
    byId('succeeded').textContent = runs.filter(run => run.status === 'succeeded').length;
    byId('failed').textContent = runs.filter(run => ['failed', 'interrupted'].includes(run.status)).length;
    if (!local && !state.config.devops) {
      setContents(activity, 'unconfigured', () => [element('p', 'Configure Azure DevOps to monitor builds from this dashboard.', 'empty')]);
      return;
    }
    const rows = local ? runs : await request('/api/devops/builds');
    if (generation !== state.generation) return;
    if (!rows.some(row => row.id === state.selected) && (!state.selected || state.explicitRun !== state.selected || !local)) {
      state.selected = rows[0]?.id;
    }
    const selected = state.selected;
    setContents(activity, [source, selected, rows, connected], () => renderCards(rows, source, selected, connected));
    if (!selected) return;
    const data = await request(local ? `/api/runs/${selected}` : `/api/devops/builds/${selected}`);
    let linkedBuild;
    if (local && data.result.pipeline?.id && state.config.devops && !connected) {
      try {
        linkedBuild = await request(`/api/devops/builds/${data.result.pipeline.id}?run_id=${selected}`);
      } catch (error) {
        linkedBuild = {...data.result.pipeline, timeline_error: error.message};
      }
    }
    if (generation !== state.generation) return;
    byId('selection').textContent = local ? `${sentence(data.status)} · ${date(data.created)}` : `${data.name} · ${date(data.created)}`;
    setContents(detail, [source, data, linkedBuild], () => local ? localDetail(data, linkedBuild) : [pipeline(data)]);
    byId('notice').textContent = '';
  } catch (error) {
    if (generation === state.generation) byId('notice').textContent = error.message;
  } finally {
    if (generation === state.generation) {
      state.refreshing = false;
      activity.setAttribute('aria-busy', 'false');
    }
  }
}

function selectSource(source) {
  state.source = source;
  state.selected = null;
  state.selectedRepo = null;
  state.selectedBuild = null;
  state.explicitRun = null;
  document.querySelectorAll('[data-source]').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.source === source)));
  byId('source-description').textContent = source === 'local'
    ? (projects.connected ? 'Recent live runs in this workspace' : 'Recent runs in this workspace')
    : (projects.connected ? `Projects in ${projects.credentials.organization}` : 'Recent builds in the configured Azure DevOps project');
  byId('workflow-metrics').hidden = source !== 'local' && projects.connected;
  byId('activity-heading').textContent = source === 'devops' && projects.connected ? 'Projects & repositories' : 'Activity';
  byId('detail-heading').textContent = source === 'devops' && projects.connected ? 'Repository status' : 'Run details';
  byId('selection').textContent = 'Select a run to inspect its stages';
  byId('notice').textContent = '';
  setContents(activity, 'loading', () => [element('p', 'Loading activity…', 'empty')]);
  setContents(detail, 'empty', () => [element('p', 'No run selected.', 'empty')]);
  refresh();
}

document.querySelectorAll('[data-source]').forEach(button => button.addEventListener('click', () => selectSource(button.dataset.source)));
byId('refresh').addEventListener('click', refresh);
window.setInterval(() => { if (!state.refreshing) refresh(); }, 8000);

const projectsDialog = byId('projects-dialog');
const accessForm = byId('projects-access');
const projectsNotice = byId('projects-notice');
const projects = {credentials: null, connected: false, generation: 0};

function projectRequest(path, body) {
  return request(`/api/devops/projects/${path}`, {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body)
  });
}

function lockProjectForms(busy) {
  for (const field of accessForm.elements) field.disabled = busy;
}

function clearProjects() {
  const wasConnected = projects.connected;
  projects.generation++;
  projects.connected = false;
  projects.credentials = null;
  accessForm.elements.pat.value = '';
  byId('projects-open').textContent = 'Connect Azure DevOps';
  byId('projects-jump').hidden = true;
  projectsNotice.textContent = '';
  lockProjectForms(false);
  if (wasConnected) selectSource('local');
}

function useSession(session) {
  projects.credentials = {organization: session.organization};
  projects.connected = true;
  byId('projects-open').textContent = `Azure DevOps · ${session.organization}`;
  byId('projects-jump').hidden = false;
  selectSource('devops');
  document.dispatchEvent(new CustomEvent('infraops-session', {detail: session}));
}

function projectCards(rows, selected, repos, repoError, onSelect, onRepo) {
  if (!rows.length) return [element('p', 'No accessible projects found in this organization.', 'empty')];
  return rows.flatMap(project => {
    const button = element('button', null, 'run-card');
    button.type = 'button';
    button.setAttribute('aria-pressed', String(project.id === selected));
    button.append(element('strong', project.name), badge(project.state));
    button.addEventListener('click', () => onSelect(project.id));
    if (project.id !== selected) return [button];
    const children = element('div', null, 'project-repos');
    children.append(element('p', 'Repositories', 'repo-label'));
    if (!repos.length) children.append(element('p', repoError || 'No accessible repositories.', 'muted'));
    for (const repo of repos) {
      const entry = element('button', repo.name, 'run-card');
      entry.type = 'button';
      entry.setAttribute('aria-pressed', String(repo.id === state.selectedRepo));
      entry.addEventListener('click', () => onRepo(repo.id));
      children.append(entry);
    }
    return [button, children];
  });
}

function projectDetails(view, build, buildId, onBuild) {
  const summary = section(view.project.name);
  const actions = element('div', null, 'detail-actions');
  actions.append(badge(view.project.state), link('Open project', view.project.url));
  summary.append(actions);
  return [summary, ...buildDetails(view.builds, build, buildId, onBuild)];
}

function buildDetails(rows, build, buildId, onBuild) {
  const builds = section('Recent pipeline runs');
  if (!rows.length) builds.append(element('p', 'No runs yet.', 'muted'));
  for (const item of rows) {
    const button = element('button', null, 'run-card');
    button.type = 'button';
    button.setAttribute('aria-pressed', String(item.id === buildId));
    button.append(element('span', `${item.name} #${item.number || item.id}`), buildBadge(item));
    button.addEventListener('click', () => onBuild(item.id));
    builds.append(button);
  }
  return [builds, ...(build ? [pipeline(build)] : [])];
}

function repositoryDetails(view, build, buildId, onBuild) {
  const definitions = section('Repository pipelines');
  if (!view.pipelines.length) definitions.append(element('p', 'No pipelines found.', 'muted'));
  else definitions.append(table(['Pipeline', 'ID', 'Latest status'], view.pipelines.map(item =>
    [item.name, item.id, buildBadge(item.latest_status ? {status: item.latest_status} : null)])));
  return [definitions, ...buildDetails(view.builds, build, buildId, onBuild)];
}

function repoStatuses(item, history) {
  const recent = item.latest_build;
  const build = element('div', null, 'status-cell');
  build.append(buildBadge(recent, history.build_history));
  if (recent) build.append(element('small', `#${recent.number || recent.id}`));
  const deployments = element('div', null, 'status-cell');
  for (const deployment of item.deployments) {
    const line = element('div', null, 'status-line');
    const environment = element('a', deployment.environment);
    environment.href = deployment.url;
    line.append(deploymentBadge(deployment, history.deployment_history), environment);
    deployments.append(line);
  }
  if (!item.deployments.length) deployments.append(deploymentBadge(null, history.deployment_history));
  return [build, deployments];
}

function repositoriesOverview(history, onRepo, repoError) {
  const block = section('Repositories');
  if (repoError || !history.repositories.length) {
    block.append(element('p', repoError || 'No accessible repositories.', 'muted'));
    return block;
  }
  const rows = history.repositories.map(repo => {
    const button = element('button', repo.name, 'repo-link');
    button.type = 'button';
    button.addEventListener('click', () => onRepo(repo.id));
    return [button, repo.branch?.replace(/^refs\/heads\//, '') || 'No default branch', ...repoStatuses(repo, history)];
  });
  block.append(table(['Repository', 'Default branch', 'Latest build', 'Latest deployment per environment'], rows));
  if (history.deployment_history !== 'available') {
    block.append(element('p', history.deployment_history === 'partial'
      ? 'Some deployment history could not be verified.'
      : 'Deployment history is unavailable for this connection.', 'muted status-note'));
  }
  return block;
}

function selectedRepoStatus(repo, history, project) {
  const block = section(repo.name);
  block.append(table(['Latest build', 'Latest deployment per environment'], [repoStatuses(repo, history)]));
  const actions = element('div', null, 'detail-actions');
  const ci = element('button', 'Prepare CI run', 'secondary');
  ci.addEventListener('click', () => {
    focusChat(`Run CI for repository "${repo.name}" in project "${project.name}"`);
  });
  const deploy = element('button', 'Prepare deployment', 'secondary');
  deploy.addEventListener('click', () => {
    focusChat(`Deploy repository "${repo.name}" in project "${project.name}"`);
  });
  actions.append(link('Open repository', repo.url), ci, deploy);
  block.append(actions);
  return block;
}

async function renderConnectedProjects(generation) {
  const rows = await projectRequest('query');
  if (generation !== state.generation) return;
  const current = rows.find(project => project.id === state.selected) || rows[0];
  if (current?.id !== state.selected) {
    state.selected = current?.id || null;
    state.selectedRepo = state.selectedBuild = null;
  }
  const onProject = id => {
    if (id === state.selected && !state.selectedRepo) return;
    state.selected = id;
    state.selectedRepo = state.selectedBuild = null;
    byId('selection').textContent = 'Loading project?';
    setContents(detail, 'loading-project', () => [element('p', 'Loading repository status?', 'empty')]);
    refresh();
  };
  const onRepo = id => {
    state.selectedRepo = id;
    state.selectedBuild = null;
    refresh();
  };
  byId('notice').textContent = '';
  if (!current) {
    setContents(activity, 'no-projects', () => projectCards(rows, null, [], null, onProject, onRepo));
    byId('selection').textContent = 'No projects';
    setContents(detail, 'no-projects', () => [element('p', 'There are no projects to display.', 'empty')]);
    return;
  }
  let history = {repositories: [], build_history: 'unavailable', deployment_history: 'unavailable'};
  let repoError;
  try {
    history = await projectRequest(`${current.id}/repository-status/query`);
  } catch (error) {
    repoError = `Repository status is unavailable. Check your Code (Read) access. ${error.message}`;
  }
  if (generation !== state.generation) return;
  const repo = history.repositories.find(item => item.id === state.selectedRepo);
  if (state.selectedRepo && !repo) state.selectedRepo = state.selectedBuild = null;
  setContents(activity, ['connected', rows, state.selected, state.selectedRepo, history.repositories.map(item => [item.id, item.name]), repoError],
    () => projectCards(rows, state.selected, history.repositories, repoError, onProject, onRepo));
  byId('selection').textContent = repo ? `${current.name} ? ${repo.name}` : current.name;
  const buildId = state.selectedBuild;
  let view, build, detailsError;
  try {
    view = await projectRequest(repo ? `${current.id}/repositories/${repo.id}/query` : `${current.id}/query`);
    if (generation !== state.generation) return;
    if (buildId) build = await projectRequest(`${current.id}/builds/${buildId}/query`);
  } catch (error) {
    detailsError = error.message;
  }
  if (generation !== state.generation) return;
  setContents(detail, ['connected', current.id, history, repoError, repo?.id, view, build, buildId, detailsError], () => {
    const summary = repo ? selectedRepoStatus(repo, history, current) : repositoriesOverview(history, onRepo, repoError);
    const onBuild = id => { state.selectedBuild = id; refresh(); };
    const blocks = view ? (repo ? repositoryDetails(view, build, buildId, onBuild) : projectDetails(view, build, buildId, onBuild)) : [];
    if (detailsError) blocks.push(element('p', detailsError, 'empty'));
    return [summary, ...blocks];
  });
}

byId('projects-open').addEventListener('click', () => projectsDialog.showModal());
byId('projects-close').addEventListener('click', () => projectsDialog.close());
byId('projects-clear').addEventListener('click', async () => {
  try {
    await request('/api/devops/session/disconnect', {method: 'POST'});
    clearProjects();
  } catch (error) { projectsNotice.textContent = error.message; }
});
projectsDialog.addEventListener('close', () => { accessForm.elements.pat.value = ''; });
byId('projects-jump').addEventListener('click', () => {
  if (state.source !== 'devops') selectSource('devops');
});
accessForm.addEventListener('submit', async event => {
  event.preventDefault();
  const credentials = {organization: accessForm.elements.organization.value.trim(), pat: accessForm.elements.pat.value.trim()};
  const generation = ++projects.generation;
  lockProjectForms(true);
  projectsNotice.textContent = 'Connecting to Azure DevOps?';
  try {
    const session = await request('/api/devops/session', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(credentials)
    });
    if (generation !== projects.generation) return;
    useSession(session);
    projectsNotice.textContent = 'Connected.';
    projectsDialog.close();
    byId('workspace-monitor').scrollIntoView({block: 'start'});
  } catch (error) {
    if (generation === projects.generation) projectsNotice.textContent = error.message;
  } finally {
    if (generation === projects.generation) lockProjectForms(false);
  }
});
document.addEventListener('DOMContentLoaded', async () => {
  try {
    const [config, session] = await Promise.all([request('/api/config'), request('/api/devops/session')]);
    state.config = config;
    if (session.organization && !projects.connected && !projects.generation) useSession(session);
    else refresh();
  } catch (error) { byId('notice').textContent = error.message; }
});
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && !state.refreshing) refresh();
});
