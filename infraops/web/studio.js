'use strict';

const responsibilities = {
  supervisor: ['◎', 'Decompose requests and consolidate decisions'],
  retrieval: ['⌕', 'Find scoped Terraform and policy evidence'],
  infrastructure: ['▦', 'Recommend eligible infrastructure'],
  finops: ['◈', 'Review cost and budget constraints'],
  security: ['◇', 'Review risk and policy requirements'],
  validation: ['✓', 'Interpret deterministic Terraform checks'],
  devops: ['↗', 'Review Azure DevOps targets and previews'],
  monitoring: ['◌', 'Diagnose failures from pipeline evidence'],
  approval: ['⬡', 'Review and authorise an external operation']
};
const eventNames = {
  delegation: 'Delegation', review_shared: 'Review shared', tool_invocation: 'Tool invocation', tool_finished: 'Tool finished',
  agent_completed: 'Task complete', agent_failed: 'Agent failed', agent_skipped: 'Agent skipped',
  recommendation: 'Recommendation', revision_requested: 'Revision requested', revision_started: 'Revision started',
  sources_retrieved: 'Evidence retrieved', validation_failed: 'Validation failed', workflow_queued: 'Workflow queued',
  stage_data: 'Stage inputs and outputs', chat_routing: 'Chat routing', judge_started: 'LLM judge started',
  judge_finished: 'Final LLM evaluation',
  workflow_stage: 'Workflow stage', workflow_finished: 'Workflow finished',
  approval_requested: 'Approval requested', approval_resolved: 'Approval resolved'
};
const nodeLabels = {
  pending: 'Pending', running: 'Running', completed: 'Completed', revision: 'Revision requested',
  failed: 'Failed', awaiting: 'Awaiting human approval', skipped: 'Skipped', rejected: 'Rejected'
};
const studio = {
  id: '', stream: null, entries: [], events: [], cursor: 0, limit: null, ended: false,
  zoom: 1, selected: null, frame: 0, play: null, fit: true, page: 'command', gate: null
};
const canvas = byId('studio-canvas');
const plane = byId('studio-plane');
const extent = byId('studio-extent');
const studioPicker = byId('studio-run');
const drawer = byId('studio-inspector');
const dimensions = {width: 846, height: 594, columns: 3, cardWidth: 242, cardHeight: 155};

function pageName() {
  const hash = window.location.hash.slice(1);
  return hash === 'workspace-monitor' ? 'activity-page' :
    ['command', 'studio', 'knowledge', 'activity-page', 'evaluation'].includes(hash) ? hash : 'command';
}

function showWorkspacePage() {
  const previous = studio.page;
  studio.page = pageName();
  for (const panel of document.querySelectorAll('[data-page]')) panel.hidden = panel.id !== studio.page;
  for (const link of document.querySelectorAll('.workspace-nav a')) {
    if (link.hash === `#${studio.page}`) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  if (previous !== studio.page && location.hash !== '#workspace-monitor') window.scrollTo(0, 0);
  if (studio.page === 'studio') {
    refreshStudioList().then(() => {
      if (!studio.id && studio.entries.length) selectStudio(studio.entries[0].id);
      else scheduleStudio();
    }).catch(error => { byId('studio-context').textContent = error.message; });
  }
  if (studio.page === 'evaluation') loadEvaluation();
  if (studio.page === 'command') refreshHealth();
}

async function refreshHealth() {
  const target = byId('system-status');
  try {
    const status = await request('/api/studio/overview');
    byId('system-check').textContent = 'Local server online';
    const rows = [
      ['Ollama', status.ollama_reachable ? (status.model_available ? status.model : 'Model unavailable') : 'Disconnected'],
      ['Agent team', !status.team ? 'Disabled' : status.model_available ? 'Available' : 'Ollama required'],
      ['Active Terraform workflows', status.active], ['Indexed documents', status.knowledge ? status.documents : 'Disabled'],
      ['Azure DevOps', status.azure_connected ? 'Connected' : 'Disconnected'],
      ['Pending InfraOps approvals', status.azure_connected ? status.pending : 'Disconnected'],
      ['Pending watched pipeline approvals', status.pipeline_pending ?? 'Not observed']
    ];
    target.replaceChildren(...rows.map(([label, value]) => {
      const row = element('div');
      row.append(element('dt', label), element('dd', value));
      return row;
    }));
  } catch (error) {
    byId('system-check').textContent = `Status unavailable. ${error.message}`;
  }
}

function entryLabel(entry) {
  return `${entry.title} · ${sentence(entry.mode)} · ${date(entry.created)}`;
}

async function refreshStudioList() {
  const rows = await request('/api/studio');
  studio.entries = rows;
  studioPicker.replaceChildren(element('option', 'Choose a workflow'));
  studioPicker.firstChild.value = '';
  for (const entry of rows) {
    const option = element('option', entryLabel(entry));
    option.value = entry.id;
    studioPicker.append(option);
  }
  studioPicker.value = studio.id;
}

function selectStudio(id, force = false, waitFor = false) {
  if (studio.id === id && !force) return;
  studio.stream?.close();
  clearInterval(studio.play);
  Object.assign(studio, {id, events: [], cursor: 0, limit: null, ended: false, selected: null, play: null, fit: true});
  studioPicker.value = id;
  drawer.hidden = true;
  scheduleStudio();
  if (!id) return;
  const stream = new EventSource(`/api/studio/${encodeURIComponent(id)}/events${waitFor ? '?wait_for=1' : ''}`);
  studio.stream = stream;
  stream.onopen = () => {
    if (stream === studio.stream) byId('studio-context').textContent = 'Connected to workflow events.';
  };
  stream.onerror = () => {
    if (stream === studio.stream) byId('studio-context').textContent = 'Event connection interrupted. Reconnecting…';
  };
  stream.onmessage = message => {
    if (stream !== studio.stream) return;
    const item = JSON.parse(message.data);
    if (item.id <= studio.cursor) return;
    studio.cursor = item.id;
    studio.events.push(item);
    scheduleStudio();
  };
  stream.addEventListener('closed', message => {
    if (stream !== studio.stream) return;
    const entry = JSON.parse(message.data);
    studio.ended = true;
    stream.close();
    const target = studio.entries.find(row => row.id === entry.id);
    if (target) Object.assign(target, entry);
    byId('studio-context').textContent = studio.limit === null ? `${entry.title} · ${sentence(entry.status)}` :
      `Visual playback paused. Backend state: ${sentence(entry.status)}.`;
    scheduleStudio();
  });
}

function scheduleStudio() {
  if (studio.frame || studio.page !== 'studio') return;
  studio.frame = requestAnimationFrame(() => {
    studio.frame = 0;
    renderStudio();
  });
}

function graphModel(events) {
  const nodes = new Map(Object.keys(responsibilities).map(role => [role, {role, status: 'pending', calls: 0}]));
  const sources = new Map();
  const edges = new Map();
  let lastEdge;
  for (const event of events) {
    for (const source of event.sources || []) sources.set(source.id, source);
    if (event.type === 'delegation' || event.type === 'revision_started' || event.type === 'approval_requested') {
      const target = nodes.get(event.recipient);
      if (target && event.type === 'delegation') Object.assign(target, {status: 'running', task: event, trace: null, calls: 0});
      if (nodes.has(event.sender) && target && event.sender !== event.recipient) {
        const key = `${event.sender}/${event.recipient}`;
        edges.set(key, event);
        lastEdge = key;
      }
    }
    if (event.type === 'tool_invocation' && nodes.has(event.sender)) nodes.get(event.sender).calls += 1;
    if (event.type === 'agent_skipped') Object.assign(nodes.get(event.recipient), {status: 'skipped', task: event});
    if (event.trace && nodes.has(event.trace.role)) {
      const status = event.type === 'revision_requested' ? 'revision' : event.trace.status === 'completed' ? 'completed' : 'failed';
      Object.assign(nodes.get(event.trace.role), {status, trace: event.trace});
    }
    if (event.type === 'approval_requested') Object.assign(nodes.get('approval'), {status: 'awaiting', task: event});
    if (event.type === 'approval_resolved') Object.assign(nodes.get('approval'), {
      status: event.outcome === 'rejected' ? 'rejected' : event.outcome === 'approved' ? 'completed' : 'failed', task: event
    });
    if (event.type === 'workflow_finished') {
      for (const node of nodes.values()) {
        if (node.status === 'pending') node.status = 'skipped';
      }
    }
  }
  if (studio.gate?.id && studio.gate.id === studio.id && studio.limit === null) nodes.get('approval').status = 'awaiting';
  return {nodes, sources, edges, lastEdge};
}

function position(index) {
  return {x: 26 + index % dimensions.columns * 276, y: 24 + Math.floor(index / dimensions.columns) * 190};
}

function svgTag(name, attrs) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', name);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  return node;
}

function drawConnections(model, events) {
  const svg = svgTag('svg', {class: 'studio-connections', width: dimensions.width, height: dimensions.height, 'aria-hidden': 'true'});
  const roles = [...model.nodes.keys()];
  for (const [key, event] of model.edges) {
    const from = position(roles.indexOf(event.sender));
    const to = position(roles.indexOf(event.recipient));
    const row = from.y === to.y;
    const leftToRight = from.x < to.x;
    const x = row ? from.x + (leftToRight ? dimensions.cardWidth : 0) : from.x + dimensions.cardWidth / 2;
    const y = row ? from.y + dimensions.cardHeight / 2 :
      from.y + (to.y > from.y ? dimensions.cardHeight : 0);
    const xx = row ? to.x + (leftToRight ? 0 : dimensions.cardWidth) : to.x + dimensions.cardWidth / 2;
    const yy = row ? to.y + dimensions.cardHeight / 2 : to.y + (to.y > from.y ? 0 : dimensions.cardHeight);
    const middle = (y + yy) / 2;
    const direction = row ? (leftToRight ? 1 : -1) : (yy > y ? 1 : -1);
    const arrow = row ? `M${xx - direction * 7} ${yy - 4} L${xx} ${yy} L${xx - direction * 7} ${yy + 4}` :
      `M${xx - 4} ${yy - direction * 7} L${xx} ${yy} L${xx + 4} ${yy - direction * 7}`;
    const active = key === model.lastEdge && Boolean(events.at(-1)) &&
      events.at(-1).id - event.id < 4 && (studio.limit !== null || Date.now() - Date.parse(event.stamp) < 4000);
    const cls = `studio-edge${event.type === 'revision_started' ? ' revision-edge' : ''}${active ? ' active-edge' : ''}`;
    svg.append(svgTag('path', {class: cls, d: row ? `M${x} ${y} L${xx} ${yy}` :
      `M${x} ${y} C${x} ${middle} ${xx} ${middle} ${xx} ${yy}`}),
    svgTag('path', {class: cls, d: arrow}));
  }
  return svg;
}

function renderStudio() {
  if (canvas.clientWidth > 0) {
    dimensions.columns = canvas.clientWidth < 480 ? 1 : 3;
    dimensions.width = dimensions.columns === 1 ? 294 : 846;
    dimensions.height = Math.ceil(Object.keys(responsibilities).length / dimensions.columns) * 190 + 24;
    plane.style.width = `${dimensions.width}px`;
    plane.style.height = `${dimensions.height}px`;
  }
  const events = studio.limit === null ? studio.events : studio.events.slice(0, studio.limit);
  const model = graphModel(events);
  const selected = document.activeElement?.dataset?.agentRole;
  plane.replaceChildren(drawConnections(model, events));
  [...model.nodes.values()].forEach((node, index) => {
    const {x, y} = position(index);
    const [icon, responsibility] = responsibilities[node.role];
    const button = element('button', null, 'studio-node');
    button.type = 'button';
    button.style.left = `${x}px`;
    button.style.top = `${y}px`;
    button.dataset.state = node.status;
    button.dataset.agentRole = node.role;
    button.setAttribute('aria-pressed', studio.selected === node.role ? 'true' : 'false');
    const top = element('span', null, 'node-top');
    const symbol = element('span', icon, 'node-icon');
    symbol.setAttribute('aria-hidden', 'true');
    top.append(symbol, element('strong', agentTitles[node.role] || 'Human approval'));
    const meta = element('span', null, 'node-meta');
    const toolCount = `${node.calls} tool call${node.calls === 1 ? '' : 's'}`;
    const timing = element('small', node.trace ? `${node.trace.duration_ms} ms · ${toolCount}` : toolCount);
    if (node.status === 'running' && node.task?.stamp) {
      timing.dataset.started = node.task.stamp;
      timing.dataset.tools = toolCount;
    }
    meta.append(element('span', nodeLabels[node.status], 'node-status'), timing);
    button.append(top, element('small', responsibility, 'node-responsibility'),
      element('span', node.trace?.decision?.summary || node.trace?.issue || node.task?.summary || '—', 'node-decision'), meta);
    button.addEventListener('click', () => {
      studio.selected = node.role;
      renderStudio();
      drawer.querySelector('button')?.focus();
    });
    plane.append(button);
  });
  if (selected) plane.querySelector(`[data-agent-role="${selected}"]`)?.focus({preventScroll: true});
  updateNodeTimers(events.at(-1)?.stamp);
  if (studio.fit && canvas.clientWidth) fitCanvas();
  if (studio.selected) {
    if (!drawer.contains(document.activeElement) || drawer.hidden) drawInspector(model, events);
    else if (!studio.inspectorFocusRefresh) {
      studio.inspectorFocusRefresh = true;
      drawer.addEventListener('focusout', () => {
        studio.inspectorFocusRefresh = false;
        scheduleStudio();
      }, {once: true});
    }
  }
  renderTimeline(events);
  const entry = studio.entries.find(item => item.id === studio.id);
  byId('studio-mode').textContent = studio.limit !== null ? `Replay · ${sentence(entry?.mode || 'recorded')}` :
    entry ? (entry.mode === 'mock' ? 'Mock Terraform · recorded events' : entry.mode === 'live' ? 'Live integration · recorded events' : 'Local review') :
      'No workflow selected';
  byId('studio-position').textContent = `${events.length} / ${studio.events.length} events`;
  byId('studio-pause').textContent = studio.limit === null ? 'Pause view' : 'Return to latest';
  byId('studio-pause').disabled = !studio.id;
  byId('studio-step').disabled = studio.limit === null || studio.limit >= studio.events.length;
  byId('studio-replay').disabled = !studio.events.length;
  byId('studio-results').disabled = !studio.id;
}

function updateNodeTimers(recordedStamp) {
  const time = studio.limit === null ? Date.now() : Date.parse(recordedStamp || studio.events[studio.limit - 1]?.stamp);
  if (!Number.isFinite(time)) return;
  for (const field of plane.querySelectorAll('[data-started]')) {
    const seconds = Math.max(0, (time - Date.parse(field.dataset.started)) / 1000);
    field.textContent = `${seconds.toFixed(1)} s · ${field.dataset.tools}`;
  }
}

function drawInspector(model, events) {
  const node = model.nodes.get(studio.selected);
  const head = element('div', null, 'studio-inspector-head');
  const close = element('button', 'Close', 'secondary');
  close.type = 'button';
  close.addEventListener('click', () => {
    const role = studio.selected;
    studio.selected = null;
    drawer.hidden = true;
    plane.querySelector(`[data-agent-role="${role}"]`)?.focus();
    scheduleStudio();
  });
  head.append(element('h2', agentTitles[node.role] || 'Human approval'), close);
  drawer.replaceChildren(head, element('p', responsibilities[node.role][1], 'muted'),
    element('p', nodeLabels[node.status]));
  if (node.task) drawer.append(details('Assigned task', element('p', node.task.summary)));
  const inputs = node.task?.input_keys || [];
  if (inputs.length) drawer.append(details('Input summary', element('p', inputs.map(sentence).join(', '))));
  const received = (node.task?.source_ids || []).map(id => model.sources.get(id)).filter(Boolean);
  if (received.length) drawer.append(sourceDisclosure(received));
  const related = events.filter(event => event.attempt === node.task?.attempt && event.attempt !== undefined);
  const tools = related.filter(event => event.type === 'tool_invocation');
  if (tools.length) {
    const calls = element('div');
    for (const item of tools) {
      const result = related.find(event => event.type === 'tool_finished' && event.recipient === item.recipient);
      const output = element('div');
      output.append(element('p', result ? sentence(result.outcome) : 'Waiting for output'));
      if (item.input) output.append(details('Input', element('pre', JSON.stringify(item.input, null, 2), 'build-log')));
      if (result?.metrics) output.append(element('pre', JSON.stringify(result.metrics, null, 2), 'build-log'));
      if (result?.output) {
        output.append(details('Output', element('pre', JSON.stringify(result.output, null, 2), 'build-log')));
      } else if (item.recipient === 'ollama' && node.trace?.decision) {
        output.append(element('pre', JSON.stringify(node.trace.decision, null, 2), 'build-log'));
      } else if (item.recipient === 'ollama' && node.trace?.issue) {
        output.append(element('p', node.trace.issue, 'error'));
      } else if (item.recipient === 'knowledge') {
        output.append(sourceDisclosure([...model.sources.values()]));
      }
      calls.append(details(item.summary, output));
    }
    drawer.append(details('Tool calls and outputs', calls));
  }
  if (node.trace) {
    drawer.append(element('p', `Execution duration ${node.trace.duration_ms} ms`, 'muted'));
    if (node.trace.decision) drawer.append(decisionSummary(node.trace.decision, [...model.sources.values()], node.role),
      details('Structured output', element('pre', JSON.stringify(node.trace.decision, null, 2), 'build-log')));
    if (node.trace.issue) drawer.append(element('p', node.trace.issue, 'error'));
  }
  const shared = related.filter(event => event.type === 'review_shared');
  if (shared.length) drawer.append(details('Agent messages', element('p', shared.map(event =>
    `${agentTitles[event.sender]} → ${agentTitles[event.recipient]} · ${event.summary}`).join('\n'))));
  if (node.role === 'validation') {
    const findings = events.filter(event => event.recipient === 'validate').flatMap(event => event.diagnostics || []);
    if (findings.length) drawer.append(details('Validation diagnostics', element('p', findings.map(item => item.summary).join('\n'))));
  }
  if (node.role === 'approval' && studio.gate?.id === studio.id && studio.limit === null) {
    const review = element('button', 'Open approval review', 'primary');
    review.type = 'button';
    review.addEventListener('click', () => {
      exitPresentation();
      location.hash = 'command';
      byId('approval-review').scrollIntoView({block: 'start'});
    });
    drawer.append(review);
  }
  drawer.hidden = false;
}

function renderTimeline(events) {
  const list = byId('studio-events');
  if (!events.length) {
    list.replaceChildren(element('li', 'Waiting for workflow events.', 'empty'));
    return;
  }
  const sources = new Map(events.flatMap(item => item.sources || []).map(source => [source.id, source]));
  const followBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 36;
  list.replaceChildren(...events.map(event => {
    const row = element('li', null, 'timeline-event');
    const timestamp = element('time', new Date(event.stamp).toLocaleTimeString());
    timestamp.dateTime = event.stamp;
    const about = element('div');
    const parties = [event.sender, event.recipient].filter(Boolean).map(role => agentTitles[role] || sentence(role));
    about.append(element('strong', eventNames[event.type] || sentence(event.type)),
      element('small', parties.join(' → '), 'muted'), element('p', event.summary));
    const evidence = (event.source_ids || []).map(id => sources.get(id)).filter(Boolean);
    if (evidence.length) about.append(sourceDisclosure(evidence));
    if (event.sources?.length) about.append(sourceDisclosure(event.sources));
    for (const [label, data] of [['Input', event.input], ['Output', event.output]]) {
      if (data) about.append(details(label, element('pre', JSON.stringify(data, null, 2), 'build-log')));
    }
    row.append(timestamp, about, element('span', sentence(event.outcome || ''), 'timeline-outcome'));
    return row;
  }));
  if (followBottom) list.scrollTop = list.scrollHeight;
}

function resizeCanvas() {
  plane.style.transform = `scale(${studio.zoom})`;
  extent.style.width = `${dimensions.width * studio.zoom}px`;
  extent.style.height = `${dimensions.height * studio.zoom}px`;
}

function fitCanvas() {
  studio.fit = true;
  const fit = canvas.clientWidth / dimensions.width;
  studio.zoom = Math.min(1.45, Math.max(.39,
    dimensions.columns === 1 ? fit : Math.min(fit, canvas.clientHeight / dimensions.height)));
  resizeCanvas();
  canvas.scrollTo(0, 0);
}

function playback(step) {
  studio.limit = Math.min(studio.events.length, (studio.limit ?? 0) + step);
  if (studio.limit >= studio.events.length) {
    clearInterval(studio.play);
    studio.play = null;
  }
  scheduleStudio();
}

function exitPresentation() {
  document.body.classList.remove('presentation');
  byId('demo-exit').hidden = true;
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  scheduleStudio();
}

async function enterPresentation() {
  location.hash = 'studio';
  document.body.classList.add('presentation');
  byId('demo-exit').hidden = false;
  await byId('studio').requestFullscreen?.().catch(() => {});
  fitCanvas();
}

async function showResults() {
  if (!studio.id) return;
  const entry = studio.entries.find(row => row.id === studio.id);
  closeStudioPlayback();
  if (entry?.title === 'Terraform workflow') {
    exitPresentation();
    location.hash = 'activity-page';
    inspectRun(studio.id);
  } else {
    studio.selected = studio.events.some(event => event.sender === 'monitoring') ? 'monitoring' : 'supervisor';
    scheduleStudio();
  }
}

function closeStudioPlayback() {
  clearInterval(studio.play);
  studio.play = null;
  studio.limit = null;
  scheduleStudio();
}

byId('studio-start').addEventListener('click', async event => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const run = await postChat('/api/runs', {mode: 'mock', module: 'examples/compute', region: 'uksouth', budget_usd: 200,
      workloads: [{name: 'web', vcpus: 2, memory_gib: 8, quantity: 2}]});
    await refreshStudioList();
    selectStudio(run.id);
  } catch (error) {
    byId('studio-context').textContent = error.message;
  } finally {
    button.disabled = false;
  }
});
studioPicker.addEventListener('change', () => selectStudio(studioPicker.value));
byId('studio-fit').addEventListener('click', fitCanvas);
for (const button of document.querySelectorAll('[data-zoom]')) button.addEventListener('click', () => {
  studio.fit = false;
  studio.zoom = Math.min(2, Math.max(.38, studio.zoom + Number(button.dataset.zoom) * .15));
  resizeCanvas();
});
let drag;
canvas.addEventListener('pointerdown', event => {
  if (event.pointerType !== 'mouse' || event.button !== 0 || event.target.closest('button')) return;
  drag = {x: event.clientX, y: event.clientY, left: canvas.scrollLeft, top: canvas.scrollTop};
  canvas.setPointerCapture(event.pointerId);
});
canvas.addEventListener('pointermove', event => {
  if (drag) canvas.scrollTo(drag.left - event.clientX + drag.x, drag.top - event.clientY + drag.y);
});
canvas.addEventListener('lostpointercapture', () => { drag = null; });
new ResizeObserver(scheduleStudio).observe(canvas);
byId('studio-pause').addEventListener('click', () => {
  if (studio.limit === null) {
    studio.limit = studio.events.length;
    byId('studio-context').textContent = 'Visual playback paused. Backend operations continue.';
    scheduleStudio();
  } else {
    closeStudioPlayback();
    byId('studio-context').textContent = studio.ended ? 'Showing the completed workflow.' : 'Showing the latest workflow events.';
  }
});
byId('studio-step').addEventListener('click', () => {
  clearInterval(studio.play);
  studio.play = null;
  playback(1);
});
byId('studio-replay').addEventListener('click', () => {
  clearInterval(studio.play);
  studio.limit = 0;
  studio.play = setInterval(() => playback(1), 650);
  byId('studio-context').textContent = 'Replaying recorded events. Use Step to advance one event at a time.';
  scheduleStudio();
});
byId('studio-results').addEventListener('click', showResults);
byId('demo-mode').addEventListener('click', enterPresentation);
byId('studio-full').addEventListener('click', enterPresentation);
byId('demo-exit').addEventListener('click', exitPresentation);
document.addEventListener('fullscreenchange', () => { if (!document.fullscreenElement) exitPresentation(); });
window.addEventListener('hashchange', showWorkspacePage);
document.addEventListener('infraops-session', refreshHealth);
window.setInterval(() => { if (studio.page === 'command') refreshHealth(); }, 12000);
window.setInterval(() => {
  if (studio.page === 'studio' && studio.limit === null && !studio.ended) updateNodeTimers();
}, 500);

function clearStudioApproval(id) {
  if (!studio.gate || (id && studio.gate.id !== id)) return;
  byId('approval-review').replaceChildren();
  byId('approval-review').hidden = true;
  studio.gate = null;
  scheduleStudio();
}

function receiveStudioContext(result) {
  const id = result.studio_id || (result.watch_run ? result.run_id : null);
  if (id) {
    refreshStudioList().then(() => selectStudio(id)).catch(error => { byId('studio-context').textContent = error.message; });
  }
  if (result.confirmation) {
    renderApprovalReview(result);
    refreshHealth();
  } else if (!proposal && result.approvals?.length) {
    const target = byId('approval-review');
    studio.gate = {id: null, build: result.build_id};
    target.replaceChildren(element('h2', 'Azure DevOps approval'), element('p', result.reply));
    addRunApprovalControls(target, result);
    target.hidden = false;
  } else if (studio.gate?.build && studio.gate.build === result.build_id) {
    clearStudioApproval();
  }
}

function prepareChatStream() {
  if (typeof crypto.randomUUID !== 'function') return null;
  const id = crypto.randomUUID().replaceAll('-', '');
  selectStudio(id, true, true);
  return id;
}

function renderApprovalReview(result) {
  studio.gate = {id: result.studio_id};
  const target = byId('approval-review');
  const heading = element('div', null, 'approval-heading');
  heading.append(element('h2', 'Human approval required'), element('span', 'Awaiting decision', 'node-status'));
  target.replaceChildren(heading, element('p', result.reply));
  const review = result.approval_review || {};
  const fields = [['Repository', review.repository], ['Branch', review.branch], ['Pinned commit', review.commit],
    ['Pipeline', review.pipeline], ['Deployment environments', review.environments?.length && review.environments.join(', ')],
    ['SHA-256 fingerprint', result.sha256]];
  const valid = fields.filter(([, value]) => value);
  if (valid.length) target.append(table(['Execution target', 'Reviewed value'], valid));
  if (result.manifest) {
    const machines = result.manifest.virtual_machines || [];
    target.append(details('Proposed infrastructure allocation', table(['VM', 'Workload', 'SKU', 'Region'], machines.map(vm =>
      [vm.name, vm.workload, vm.sku, vm.region]))));
    const comparison = capacityComparison(result.workloads, result.manifest.allocations);
    if (comparison) target.append(comparison);
    const cost = result.manifest.monthly_usd === null ? 'Pricing unavailable for this catalog.' :
      `${currency(result.manifest.monthly_usd)} per month. Mock compute estimate assumes 730 hours and excludes storage, networking, licensing and taxes.`;
    target.append(details('Estimated costs and assumptions', element('p', cost +
      (review.budget ? ` Reviewed budget ${currency(review.budget)} per month.` : ''))));
  }
  if (review.validation) target.append(details('Terraform validation',
    element('p', [review.validation.passed ? 'Passed' : 'Failed', ...review.validation.diagnostics.map(item => item.summary)].join('\n'))));
  const security = review.team?.trace?.filter(item => item.role === 'security' && item.decision).at(-1);
  if (security || review.policy?.configured) {
    const findings = element('div');
    if (security) findings.append(decisionSummary(security.decision, review.team.sources, 'security'));
    if (review.policy?.configured) findings.append(element('p',
      review.policy.passed ? 'Configured infrastructure policy passed.' : review.policy.violations.join('\n')));
    target.append(details('Security findings', findings));
  }
  const actions = element('div', null, 'detail-actions');
  for (const [label, approved] of [['Approve', true], ['Reject', false]]) {
    const button = element('button', label, approved ? 'primary' : 'secondary');
    button.type = 'button';
    button.addEventListener('click', () => { if (!chatBusy) decide(approved); });
    actions.append(button);
  }
  target.append(actions);
  target.hidden = false;
  scheduleStudio();
}

const evaluationMetrics = [
  ['Task completion', 'task_completed', 'rate'], ['Terraform checks passed', 'validation_success', 'rate'],
  ['Budget compliance', 'budget_compliant', 'rate'], ['Security detection', 'security_detected', 'rate'],
  ['Retrieval precision', 'retrieval_precision', 'average'], ['Retrieval recall', 'retrieval_recall', 'average'],
  ['Mean execution latency', 'latency_ms', 'time'], ['Mean LLM calls per scenario', 'llm_calls', 'calls']
];
const architectures = {'single-agent': 'Single agent', 'multi-agent': 'Multi-agent', 'multi-agent-rag': 'Multi-agent with RAG'};
let evaluationGeneration = 0;

async function loadEvaluation() {
  const generation = ++evaluationGeneration;
  const selector = byId('evaluation-dataset');
  const target = byId('evaluation-results');
  const dataset = selector.value;
  target.replaceChildren(element('p', 'Loading measured benchmark results…', 'empty'));
  try {
    const measured = await request(`/api/evaluation/${dataset}`);
    if (generation !== evaluationGeneration) return;
    const summary = element('p', measured.execution, 'evaluation-note');
    const cards = element('div', null, 'evaluation-cards');
    for (const [title, field, format] of evaluationMetrics) {
      const card = element('article', null, 'panel evaluation-card');
      card.append(element('h2', title));
      const metrics = Object.entries(architectures).map(([key, name]) => {
        const values = measured.scenarios.filter(row => row.architecture === key).map(row => row[field])
          .filter(value => typeof value === 'number' || typeof value === 'boolean');
        const measuredValue = values.length && !(field === 'llm_calls' && dataset === 'scripted');
        return {name, count: values.length, value: measuredValue ? values.reduce((total, value) => total + Number(value), 0) / values.length : null};
      });
      const percentage = format === 'rate' || format === 'average';
      const maximum = percentage ? 1 : Math.max(1, ...metrics.map(item => item.value || 0));
      for (const [index, metric] of metrics.entries()) {
        const row = element('div', null, 'evaluation-row');
        let value = 'Not evaluated';
        if (metric.value !== null) {
          value = percentage ? `${(metric.value * 100).toFixed(0)}%` :
            format === 'time' ? `${metric.value.toLocaleString(undefined, {maximumFractionDigits: 1})} ms` : metric.value.toFixed(1);
        }
        const label = element('div', null, 'evaluation-label');
        label.append(element('span', metric.name), element('strong', value));
        row.append(label);
        if (metric.value !== null) {
          const bar = element('meter', null, `metric-bar series-${index}`);
          bar.min = 0;
          bar.max = maximum;
          bar.value = metric.value;
          bar.setAttribute('aria-label', `${metric.name} · ${value} across ${metric.count} measured scenarios`);
          row.append(bar);
        }
        card.append(row);
      }
      cards.append(card);
    }
    target.replaceChildren(summary, cards);
  } catch (error) {
    if (generation === evaluationGeneration) target.replaceChildren(element('p', `Benchmark unavailable. ${error.message}`, 'empty'));
  }
}
byId('evaluation-dataset').addEventListener('change', loadEvaluation);
showWorkspacePage();
