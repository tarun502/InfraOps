'use strict';

const agentTitles = {
  supervisor: 'Supervisor', retrieval: 'Knowledge retrieval', infrastructure: 'Infrastructure',
  finops: 'FinOps', security: 'Security', validation: 'Validation', devops: 'DevOps', monitoring: 'Monitoring'
};
let lastAgentView = '';
let knowledgeEnabled = false;

function sourceDisclosure(sources, retrieval) {
  const content = element('div');
  if (retrieval) content.append(element('p', `Retrieval · ${retrieval}`, 'muted'));
  for (const source of sources || []) {
    const lines = source.lines ? ` (lines ${source.lines.join('–')})` : '';
    content.append(details(`${source.path}${lines}${source.block ? ` · ${source.block}` : ''}`,
      element('pre', source.content, 'build-log')));
  }
  return details(`${sources?.length || 0} retrieved sources`, content);
}

function decisionSummary(decision, sources, role) {
  const content = element('div');
  content.append(element('p', decision.summary));
  const monitoring = role === 'monitoring';
  const findings = monitoring ? decision.findings : [...new Set([
    ...(decision.findings || []), ...(decision.confirmed || []), ...(decision.suspected || [])
  ])];
  const groups = [['Findings', findings]];
  if (monitoring) groups.push(['Log observations', decision.confirmed], ['Suspected causes', decision.suspected]);
  groups.push(['Suggested remediation', decision.remediation]);
  for (const [label, rows] of groups) {
    if (!rows?.length) continue;
    const list = element('ul');
    for (const row of rows) list.append(element('li', row));
    content.append(element('strong', label), list);
  }
  for (const [workload, sku] of Object.entries(decision.preferences || {})) {
    content.append(element('p', `${workload} · ${sku}`));
  }
  if (decision.citations?.length) content.append(sourceDisclosure(
    (sources || []).filter(source => decision.citations.includes(source.id))));
  return content;
}

function agentSummary(team, approval, records) {
  const content = element('div');
  if (team.summary) content.append(element('p', team.summary));
  const graph = element('div', null, 'agent-graph');
  for (const [index, trace] of (team.trace || []).entries()) {
    const label = `${agentTitles[trace.role] || trace.role} · ${trace.status}`;
    const item = element('button', label, 'secondary agent-node');
    item.type = 'button';
    item.setAttribute('aria-pressed', 'false');
    if (index) graph.append(element('span', trace.round > team.trace[index - 1].round ? '↻' : '→', 'agent-arrow'));
    graph.append(item);
    const open = () => {
      for (const button of graph.querySelectorAll('button')) button.setAttribute('aria-pressed', 'false');
      item.setAttribute('aria-pressed', 'true');
      inspector.replaceChildren(element('p', trace.task),
        element('p', `Round ${trace.round + 1} · ${trace.duration_ms} ms`, 'muted'));
      if (trace.tools?.length) inspector.append(element('p', trace.tools.join(' · '), 'muted'));
      if (trace.issue) inspector.append(element('p', trace.issue, 'error'));
      if (trace.decision) {
        inspector.append(element('p', `Verdict · ${trace.decision.verdict}`, 'muted'),
          decisionSummary(trace.decision, team.sources, trace.role));
      }
    };
    item.addEventListener('click', open);
  }
  const inspector = element('div', null, 'agent-inspector');
  if (approval) {
    const gate = element('button', 'Human approval required', 'secondary agent-node');
    gate.type = 'button';
    gate.setAttribute('aria-pressed', 'false');
    graph.append(element('span', '→', 'agent-arrow'), gate);
    gate.addEventListener('click', () => {
      for (const button of graph.querySelectorAll('button')) button.setAttribute('aria-pressed', 'false');
      gate.setAttribute('aria-pressed', 'true');
      inspector.replaceChildren(element('p', approval, 'notice'));
    });
  }
  if (graph.children.length) {
    content.append(graph, inspector);
    graph.querySelector('button:last-of-type')?.click();
  }
  if (records?.length) content.append(details('Failures reported by Azure DevOps',
    table(['Type', 'Name', 'Parent', 'Log ID'], records.map(row => [row.type, row.name, row.parent, row.log_id]))));
  if (team.retrieval) content.append(sourceDisclosure(team.sources, team.retrieval));
  return content;
}

function capacityComparison(workloads, allocations) {
  if (!workloads?.length || !allocations?.length) return null;
  const requested = new Map(workloads.map(workload => [workload.name, workload]));
  const rows = allocations.flatMap(item => {
    const minimum = requested.get(item.workload);
    if (!minimum) return [];
    return [[item.workload, item.quantity, item.sku, `${minimum.vcpus} / ${minimum.memory_gib}`,
      `${item.vcpus_per_vm} / ${item.memory_gib_per_vm}`]];
  });
  if (!rows.length) return null;
  const content = element('div');
  content.append(element('p', 'The requested vCPU and memory are minimums per VM. Available SKUs can provide more capacity.', 'muted'),
    table(['Workload', 'VM count', 'SKU', 'Minimum vCPU / GiB', 'Selected vCPU / GiB'], rows));
  return details('Requested and selected capacity', content);
}

function showAgentWorkflow(team, approval, records) {
  if (!team) return;
  const key = JSON.stringify([team, approval, records]);
  if (key === lastAgentView) return;
  lastAgentView = key;
  byId('agent-workflow').hidden = false;
  byId('agent-workflow-context').textContent = [team.route, sentence(team.status),
    team.revisions ? `${team.revisions} revision(s)` : ''].filter(Boolean).join(' · ');
  byId('agent-workflow-results').replaceChildren(agentSummary(team, approval, records));
}

function knowledgePost(path, payload) {
  return request(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
}

function renderKnowledge(rows) {
  const docs = byId('knowledge-docs');
  docs.replaceChildren();
  if (!rows.length) {
    docs.append(element('p', 'No documents indexed. Re-index the workspace to get started.', 'muted'));
    return;
  }
  for (const row of rows) {
    const content = element('div');
    content.append(element('p', `${row.repository} · ${row.kind} · ${row.chunks} chunks · ${row.status}`),
      element('p', `Last indexed ${date(row.indexed)}`, 'muted'));
    if (row.version) content.append(element('p', `Version ${row.version}`, 'muted document-version'));
    const preview = element('button', 'Preview indexed blocks', 'secondary');
    preview.type = 'button';
    preview.disabled = !row.chunks;
    preview.addEventListener('click', () => knowledgeAction(preview, 'Loading document preview…', async () => {
      const result = await request(`/api/knowledge/preview?path=${encodeURIComponent(row.path)}`);
      const sources = sourceDisclosure(result.sources);
      sources.open = true;
      preview.replaceWith(sources);
    }));
    const remove = element('button', 'Remove from index', 'secondary');
    remove.type = 'button';
    remove.addEventListener('click', () => knowledgeAction(remove, 'Removing document…', async () => {
      renderKnowledge(await knowledgePost('/api/knowledge/remove', {path: row.path}));
      byId('knowledge-results').replaceChildren();
    }));
    const actions = element('div', null, 'detail-actions');
    actions.append(preview, remove);
    content.append(actions);
    docs.append(details(row.path, content));
  }
}

async function knowledgeAction(button, progress, operation) {
  const status = byId('knowledge-status');
  button.disabled = true;
  status.textContent = progress;
  try {
    await operation();
    status.textContent = '';
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

byId('knowledge-index').addEventListener('click', event => knowledgeAction(event.currentTarget, 'Indexing workspace…', async () => {
  renderKnowledge(await knowledgePost('/api/knowledge/index'));
  byId('knowledge-results').replaceChildren();
}));

byId('knowledge-search').addEventListener('submit', event => {
  event.preventDefault();
  const query = new FormData(event.currentTarget).get('query');
  knowledgeAction(event.submitter, 'Searching…', async () => {
    const result = await request(`/api/knowledge/search?q=${encodeURIComponent(query)}`);
    const sources = sourceDisclosure(result.sources, result.semantic === 'available' ? 'hybrid' : 'keyword and structured only');
    sources.open = true;
    byId('knowledge-results').replaceChildren(sources);
  });
});

byId('knowledge-solution').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.currentTarget;
  const {title, text, reviewed} = Object.fromEntries(new FormData(form));
  knowledgeAction(event.submitter, 'Saving reviewed solution…', async () => {
    await knowledgePost('/api/knowledge/solutions', {title, text, reviewed: Boolean(reviewed)});
    form.reset();
    renderKnowledge(await request('/api/knowledge'));
  });
});

request('/api/config').then(async config => {
  byId('knowledge-panel').hidden = !config.knowledge;
  byId('knowledge-disabled').hidden = config.knowledge;
  knowledgeEnabled = config.knowledge;
  if (config.knowledge) renderKnowledge(await request('/api/knowledge'));
}).catch(error => { byId('knowledge-status').textContent = error.message; });
