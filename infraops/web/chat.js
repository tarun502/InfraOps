'use strict';

const chatForm = byId('chat-form');
const chatInput = byId('chat-input');
const chatLog = byId('chat-log');
const chatProgress = byId('chat-progress');
const conversation = [];
const watching = new Set();
let proposal = null;
let chatBusy = false;
let selectedRunId = null;

function addMessage(role, text) {
  const message = element('article', null, `message ${role === 'user' ? 'user' : 'agent'}`);
  message.append(element('strong', role === 'user' ? 'You' : 'InfraOps'), element('p', text));
  chatLog.append(message);
  chatLog.scrollTop = chatLog.scrollHeight;
  conversation.push({role, text: text.slice(0, 4000)});
  if (conversation.length > 12) conversation.shift();
  return message;
}

function postChat(path, payload) {
  return request(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
}

function busy(text = '') {
  chatBusy = Boolean(text);
  chatProgress.textContent = text;
  chatForm.querySelector('[type=submit]').disabled = chatBusy;
}

function inspectRun(id) {
  if (pageName() !== 'activity-page') location.hash = 'activity-page';
  showWorkspacePage();
  if (state.source !== 'local') selectSource('local');
  state.explicitRun = id;
  state.selected = id;
  refresh();
  byId('detail').scrollIntoView({block: 'nearest'});
}

function focusChat(text) {
  location.hash = 'command';
  showWorkspacePage();
  if (text) chatInput.value = text;
  chatInput.focus();
}

function watch(key, poll) {
  if (watching.has(key)) return;
  watching.add(key);
  let failures = 0;
  async function tick() {
    try {
      if (!(await poll())) {
        failures = 0;
        window.setTimeout(tick, 4000);
        return;
      }
    } catch (error) {
      if (error.status !== 401) {
        if (++failures === 1) addMessage('assistant', `Status connection interrupted. Retrying. ${error.message}`);
        window.setTimeout(tick, Math.min(30000, 4000 * failures));
        return;
      }
      addMessage('assistant', error.message);
    }
    watching.delete(key);
  }
  window.setTimeout(tick, 1000);
}

function addRunApprovalControls(container, run) {
  const connection = projects.credentials;
  if (run.approval_error) container.append(element('p', run.approval_error, 'muted'));
  for (const approval of run.approvals || []) {
    const panel = element('div', null, 'approval-controls');
    panel.append(element('strong', approval.name));
    if (approval.instructions) panel.append(element('p', approval.instructions));
    const buttons = element('div', null, 'detail-actions');
    const message = element('p', '', 'muted');
    message.setAttribute('role', 'status');
    for (const [label, decision] of [['Approve and resume', 'approved'], ['Reject run', 'rejected']]) {
      const button = element('button', label, decision === 'approved' ? 'primary' : 'secondary');
      button.type = 'button';
      button.addEventListener('click', async () => {
        if (!connection || projects.credentials !== connection) return;
        for (const child of buttons.children) child.disabled = true;
        try {
          const path = `/api/devops/projects/${run.project_id}/builds/${run.build_id || run.id}/approvals/${approval.id}`;
          const result = await postChat(path, {decision});
          message.textContent = `Azure DevOps recorded your decision. Approval status: ${result.status}.`;
          watchAzureRun({...run, build_id: run.build_id || run.id});
          refresh();
        } catch (error) {
          message.textContent = error.message;
          for (const child of buttons.children) child.disabled = false;
        }
      });
      buttons.append(button);
    }
    panel.append(buttons, message);
    container.append(panel);
  }
}

function watchAzureRun(result) {
  const connection = projects.credentials;
  if (!connection) return;
  const {project_id: project, build_id: build, project_name: name} = result;
  const path = `/api/chat/projects/${project}/builds/${build}?project_name=${encodeURIComponent(name || 'Azure DevOps')}&completed_logs=true&track=true`;
  let previous;
  let emptyAttempts = 0;
  let failureLogsShown = false;
  watch(`${projects.generation}/${project}/${build}`, async () => {
    if (projects.credentials !== connection) return true;
    let latest = await postChat(path);
    if (projects.credentials !== connection) return true;
    if (latest.has_failed_stage && latest.status !== 'completed' && !failureLogsShown) {
      latest = await postChat(`${path}&logs=true`);
      failureLogsShown = Boolean(latest.logs?.length);
    }
    if (projects.credentials !== connection) return true;
    const current = JSON.stringify([latest.reply, latest.approvals, latest.approval_error]);
    if (current !== previous || latest.logs?.length) receive(latest, false);
    previous = current;
    return latest.status === 'completed' && (latest.logs?.length || ++emptyAttempts >= 4);
  });
}

function receive(result, refreshMonitor = true) {
  receiveStudioContext(result);
  const message = addMessage('assistant', result.reply);
  const actions = element('div', null, 'detail-actions');
  if (result.team) {
    const approval = result.remediation_approval || result.confirmation_label;
    showAgentWorkflow(result.team, approval, result.failed_records);
    message.append(details('Agent decisions and evidence', agentSummary(result.team, approval, result.failed_records)));
    if (result.remediation_approval && knowledgeEnabled) {
      const save = element('button', 'Review solution for knowledge base', 'secondary');
      save.type = 'button';
      save.addEventListener('click', () => {
        const diagnosis = result.team.trace.find(entry => entry.role === 'monitoring')?.decision;
        const form = byId('knowledge-solution');
        form.closest('details').open = true;
        form.elements.title.value = 'Azure DevOps build failure';
        form.elements.text.value = [...(diagnosis?.confirmed || []), ...(diagnosis?.remediation || [])].join('\n');
        form.elements.reviewed.checked = false;
        form.elements.text.focus();
      });
      actions.append(save);
    }
  }
  if (result.sources) message.append(sourceDisclosure(result.sources, result.retrieval));
  if (result.validation) {
    const report = element('div');
    report.append(element('p', result.validation.passed ? 'Terraform validation passed' : 'Terraform validation failed'));
    for (const diagnostic of result.validation.diagnostics || []) report.append(element('p', diagnostic.summary));
    message.append(details('Terraform validation', report));
  }
  addRunApprovalControls(message, result);
  if (result.url?.startsWith('https://dev.azure.com/')) actions.append(link('Open in Azure DevOps', result.url));
  if (result.logs?.length) {
    for (const log of result.logs) {
      const output = details(`${log.name} · log #${log.id}`, element('pre', log.text, 'build-log'));
      output.open = result.logs.length === 1 || log === result.logs[0];
      message.append(output);
    }
  }
  if (result.show_run_logs && projects.credentials) {
    const credentials = projects.credentials;
    const button = element('button', 'Get build logs', 'secondary');
    button.addEventListener('click', async () => {
      if (projects.credentials !== credentials) return;
      button.disabled = true;
      try {
        const path = `/api/chat/projects/${result.project_id}/builds/${result.build_id}?project_name=${encodeURIComponent(result.project_name)}&logs=true`;
        const latest = await postChat(path);
        if (projects.credentials === credentials) receive(latest);
      } catch (error) {
        if (projects.credentials === credentials) addMessage('assistant', error.message);
      } finally {
        button.disabled = false;
      }
    });
    actions.append(button);
  }
  if (result.connect) {
    const connect = element('button', 'Connect Azure DevOps', 'secondary');
    connect.addEventListener('click', () => byId('projects-open').click());
    actions.append(connect);
  }
  if (result.run_id) {
    const id = result.run_id;
    const inspect = element('button', 'View workflow stages', 'secondary');
    inspect.addEventListener('click', () => inspectRun(id));
    actions.append(inspect);
    if (result.watch_run) selectedRunId = id;
    if (result.watch_run) watch(id, async () => {
      const run = await request(`/api/runs/${id}`);
      if (run.result.team) showAgentWorkflow(run.result.team);
      if (['running', 'queued'].includes(run.status)) return false;
      const allocation = run.result.allocation;
      const lines = [`Workflow ${id} · ${run.status}`];
      if (run.result.error) lines.push(run.result.error);
      if (run.status === 'succeeded' && allocation) {
        for (const item of allocation.allocations) lines.push(`• ${item.workload}: ${item.quantity} × ${item.sku}`);
        if (allocation.monthly_usd !== null) lines.push(`Estimated VM compute: USD ${allocation.monthly_usd} per month (mock pricing).`);
      }
      const manifest = run.status === 'succeeded' ? await request(`/api/runs/${id}/manifest`) : null;
      receive({reply: lines.join('\n'), run_id: id, manifest, workloads: run.request.workloads,
        team: run.result.team, validation: run.result.validation});
      return true;
    });
  }
  if (result.manifest) {
    const manifest = result.manifest;
    const comparison = capacityComparison(result.workloads, manifest.allocations);
    if (comparison) message.append(comparison);
    const machineTable = table(['VM name', 'Workload', 'SKU', 'Region', 'vCPU / GiB'], manifest.virtual_machines.map(vm =>
      [vm.name, vm.workload, vm.sku, vm.region, `${vm.vcpus} / ${vm.memory_gib}`]));
    const review = details(`${manifest.virtual_machines.length} proposed Azure virtual machines`, machineTable);
    review.open = true;
    message.append(review);
    if (manifest.terraform_resources.length) {
      message.append(details(`Resource addresses extracted from ${manifest.module}`,
        table(['Module', 'Resource address'], manifest.terraform_resources.map(resource => [resource.module, resource.address]))));
    }
    if (manifest.monthly_usd !== null) message.append(element('p', `Estimated VM compute: USD ${manifest.monthly_usd} per month (mock pricing).`, 'muted'));
    if (result.sha256) message.append(element('p', `SHA-256 ${result.sha256}`, 'muted'));
    actions.append(link('Download exact allocation JSON', `/api/runs/${manifest.run_id}/manifest`));
    if (!result.confirmation) {
      const build = element('button', 'Prepare build', 'secondary');
      build.addEventListener('click', () => {
        selectedRunId = manifest.run_id;
        chatInput.value = 'Prepare a build for this allocation in Azure DevOps project ';
        chatInput.focus();
      });
      actions.append(build);
    }
  }
  if (result.watch_build) watchAzureRun(result);
  if (result.confirmation) {
    proposal = {token: result.confirmation, credentials: projects.credentials, actions,
      label: result.confirmation_label, studioId: result.studio_id};
    const approve = element('button', proposal.label, 'primary');
    const cancel = element('button', 'Reject', 'secondary');
    approve.addEventListener('click', () => { if (!chatBusy) decide(true); });
    cancel.addEventListener('click', () => { if (!chatBusy) decide(false); });
    actions.append(approve, cancel);
  }
  if (actions.childElementCount) message.append(actions);
  chatLog.scrollTop = chatLog.scrollHeight;
  if (refreshMonitor) refresh();
}

async function decide(approved) {
  const pending = proposal;
  if (!pending) return;
  proposal = null;
  pending.actions.remove();
  clearStudioApproval(pending.studioId);
  addMessage('user', approved ? pending.label : 'Reject');
  if (!projects.credentials || pending.credentials !== projects.credentials) {
    addMessage('assistant', 'The Azure DevOps connection changed. Ask me to prepare the action again.');
    return;
  }
  busy(approved ? 'Submitting the approved action to Azure DevOps…' : 'Closing the approval request…');
  try {
    receive(await postChat('/api/chat/confirm', {token: pending.token, approved}));
  } catch (error) {
    addMessage('assistant', error.message);
  } finally {
    if (studio.id === pending.studioId && studio.id) selectStudio(studio.id, true);
    refreshHealth();
    busy();
    chatInput.focus();
  }
}

chatForm.addEventListener('submit', async event => {
  event.preventDefault();
  const text = chatInput.value.trim();
  if (!text || chatBusy) return;
  if (/\b(?=[A-Za-z0-9]{84}\b)[A-Za-z0-9]+AZDO[A-Za-z0-9]{3,8}\b/.test(text)) {
    chatProgress.textContent = 'Remove the PAT from the message. Use Connect Azure DevOps for credentials.';
    chatInput.value = '';
    return;
  }
  chatInput.value = '';
  if (proposal && /^(confirm|confirm project setup|approve|approve allocation and queue build|approve and queue deployment|approve and queue ci|cancel|reject)[.!]?$/i.test(text)) {
    await decide(!/^(cancel|reject)/i.test(text));
    return;
  }
  if (proposal) {
    const prior = proposal;
    prior.actions.remove();
    clearStudioApproval(prior.studioId);
    busy('Closing the previous approval request…');
    if (projects.credentials && prior.credentials === projects.credentials) {
      try {
        await postChat('/api/chat/confirm', {token: prior.token, approved: false});
      } catch (error) {
        addMessage('assistant', error.message);
      }
    }
    if (proposal === prior) proposal = null;
  }
  addMessage('user', text);
  busy('The agent is interpreting your request…');
  try {
    const credentials = projects.credentials;
    const result = await postChat('/api/chat', {messages: conversation, selected_run_id: selectedRunId,
      studio_hint: prepareChatStream()});
    if (projects.credentials === credentials) receive(result);
    else addMessage('assistant', 'The Azure DevOps connection changed. Send the request again to use the current connection.');
  } catch (error) {
    addMessage('assistant', error.message);
  } finally {
    busy();
    chatInput.focus();
  }
});

document.addEventListener('infraops-session', event => {
  for (const run of event.detail.watches) watchAzureRun(run);
});

chatInput.addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    chatForm.requestSubmit();
  }
});

document.querySelectorAll('[data-prompt]').forEach(button => button.addEventListener('click', () => {
  chatInput.value = button.dataset.prompt;
  chatInput.focus();
}));
