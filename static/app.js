/* Live application behavior for the supplied meeting-agent prototype. */
const state = {meetings: [], approvals: [], current: null, detailCache: {}, focusIndex: 0};
const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

const ICONS = {
  email: '<svg viewBox="0 0 24 24" fill="none"><rect x="3" y="5" width="18" height="14" rx="2" stroke="currentColor" stroke-width="1.7"/><path d="M4 7l8 6 8-6" stroke="currentColor" stroke-width="1.7"/></svg>',
  calendar_event: '<svg viewBox="0 0 24 24" fill="none"><rect x="3" y="5" width="18" height="16" rx="2" stroke="currentColor" stroke-width="1.7"/><path d="M3 9h18M8 3v4M16 3v4" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>',
  memory: '<svg viewBox="0 0 24 24" fill="none"><path d="M12 3a4 4 0 0 0-4 4 3 3 0 0 0-1 5.8V17a3 3 0 0 0 6 0M12 3a4 4 0 0 1 4 4 3 3 0 0 1 1 5.8V17a3 3 0 0 1-6 0" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>',
  task: '<svg viewBox="0 0 24 24" fill="none"><path d="M5 12l4 4L19 6" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><rect x="3" y="3" width="18" height="18" rx="3" stroke="currentColor" stroke-width="1.6"/></svg>'
};
const TYPE_CLASS = {email: 'type-email', calendar_event: 'type-cal', memory: 'type-mem', task: 'type-email'};

bindNavigation();
bindUpload();
bindFocus();
renderChart(0);
refreshAll();
setInterval(() => {
  if (state.meetings.some(meeting => ['created', 'queued', 'processing', 'transcribed', 'summarizing', 'creating_actions'].includes(meeting.status))) {
    refreshAll();
  }
}, 5000);

function bindNavigation() {
  $$('[data-view]').forEach(button => button.addEventListener('click', () => go(button.dataset.view)));
  $('#toApprovals').addEventListener('click', () => go('approvals'));
  $('#crumbBack').addEventListener('click', () => go('meetings'));
}

function go(view) {
  const map = {dash: 'v-dash', meetings: 'v-meetings', approvals: 'v-approvals', history: 'v-history', detail: 'v-detail'};
  $$('.nav-item').forEach(item => item.classList.toggle('on', item.dataset.view === view || (view === 'detail' && item.dataset.view === 'meetings')));
  $$('.view').forEach(section => section.classList.remove('on'));
  $(`#${map[view]}`).classList.add('on');
  if (view === 'approvals') loadApprovals();
  if (view === 'history') renderSeriesList('historyList', true);
  window.scrollTo({top: 0, behavior: 'smooth'});
}

async function api(path, options = {}) {
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Request failed (${response.status})`);
  return data;
}

async function refreshAll() {
  await Promise.all([loadDashboard(), loadMeetings(), loadApprovals()]);
}

async function loadDashboard() {
  try {
    const data = await api('/dashboard');
    $('#summaryCount').textContent = data.meetings_summarized;
    $('#suggestedCount').textContent = data.suggested_actions;
    $('#dashCount').textContent = data.awaiting_approval;
    $('#urgencyText').textContent = data.awaiting_approval
      ? `${data.awaiting_approval} action${data.awaiting_approval === 1 ? '' : 's'} ${data.awaiting_approval === 1 ? 'is' : 'are'} waiting on you. Nothing sends without your approval.`
      : 'Queue clear. Nothing sends without your individual approval.';
    renderChart(data.suggested_actions);
    $('#activityFeed').innerHTML = data.recent_activity.length
      ? data.recent_activity.map(activityRow).join('')
      : '<div class="empty" style="padding:24px 8px"><p>Approved tool activity appears here.</p></div>';
  } catch (error) {
    toast(error.message, true);
  }
}

function activityRow(entry) {
  const type = String(entry.payload?.type || 'action').replaceAll('_', ' ');
  return `<div class="feed-item"><span class="dot ok"></span><div><p><b>${escapeHtml(type)}</b> created after approval</p><small>${formatDateTime(entry.ts)} · ${shortId(entry.item_id)}</small></div></div>`;
}

function renderChart(total) {
  const chart = $('#chart');
  const values = [Math.max(0, total - 2), Math.max(0, total - 1), total, Math.max(0, total - 3), Math.max(0, total - 1)];
  const max = Math.max(1, ...values);
  chart.innerHTML = '';
  values.forEach(value => {
    const bar = element(`<div class="bar"><b>${value}</b><i style="height:0%"></i></div>`);
    chart.appendChild(bar);
    requestAnimationFrame(() => setTimeout(() => $('i', bar).style.height = `${value / max * 100}%`, 60));
  });
}

async function loadMeetings() {
  try {
    const previousStatuses = Object.fromEntries(
      state.meetings.map(meeting => [meeting.id, meeting.status])
    );
    const data = await api('/meetings');
    state.meetings = data.meetings;
    state.meetings.forEach(meeting => {
      // A detail opened while processing may contain an empty transcript.
      // Drop it as soon as the backend advances to another processing stage.
      if (previousStatuses[meeting.id] && previousStatuses[meeting.id] !== meeting.status) {
        delete state.detailCache[meeting.id];
      }
      if (['created', 'queued', 'processing', 'transcribed', 'summarizing', 'creating_actions'].includes(meeting.status)) {
        delete state.detailCache[meeting.id];
      }
      if (!meeting.meeting_summary) return;
      const cached = state.detailCache[meeting.id] || {};
      state.detailCache[meeting.id] = {...cached, summary: meeting.meeting_summary};
    });
    renderSeriesList('meetingList', false);
    renderSeriesList('historyList', true);
  } catch (error) {
    $('#meetingList').innerHTML = errorState(error.message);
  }
}

function renderSeriesList(targetId, completedOnly) {
  const target = $(`#${targetId}`);
  if (!target) return;
  const meetings = completedOnly ? state.meetings.filter(meeting => meeting.status === 'extracted') : state.meetings;
  if (!meetings.length) {
    target.innerHTML = `<div class="empty"><h3>${completedOnly ? 'No history yet' : 'No meetings yet'}</h3><p>${completedOnly ? 'Summarised sessions will appear here.' : 'Upload a recording or transcript to begin.'}</p></div>`;
    return;
  }
  const groups = meetings.reduce((result, meeting) => {
    const name = meeting.series || meeting.title;
    (result[name] ||= []).push(meeting);
    return result;
  }, {});
  target.innerHTML = '';
  Object.entries(groups).forEach(([name, sessions], index) => {
    const row = element(`<button class="row"><div><div class="title">${escapeHtml(name)}</div><div class="meta">${sessions.length} session${sessions.length === 1 ? '' : 's'} in this series</div></div><div class="spacer"></div><span class="pill series">Series</span><span class="chev">${chevron()}</span></button>`);
    const sub = element('<div class="sub-list"></div>');
    sub.hidden = index !== 0;
    sessions.forEach(meeting => {
      const retryable = meeting.status.startsWith('failed') || meeting.status.startsWith('analysis_failed') || meeting.status === 'transcribed' || meeting.needs_diarization;
      const retryLabel = meeting.needs_diarization && meeting.status === 'extracted' ? 'Diarize speakers' : 'Retry';
      const retryButton = retryable ? `<button class="retry-meeting" type="button" data-retry-meeting="${meeting.id}">${retryLabel}</button>` : '';
      const session = element(`<div class="row" role="button" tabindex="0" style="box-shadow:none"><div><div class="title" style="font-size:13px;font-family:var(--mono);font-weight:500">${escapeHtml(meeting.title)}_${escapeHtml(meeting.meeting_date)}</div><div class="meta">${escapeHtml(meeting.meeting_date)} · ${meeting.action_count} action${meeting.action_count === 1 ? '' : 's'} · ${escapeHtml(meeting.source_filename || 'No file')}</div></div><div class="spacer"></div><span class="pill ${meeting.status === 'processing' ? 'live' : 'done'}">${statusLabel(meeting.status)}</span>${retryButton}<button class="delete-meeting" type="button" aria-label="Delete ${escapeHtml(meeting.title)}" title="Delete uploaded meeting" data-delete-meeting="${meeting.id}">${trashIcon()}</button><span class="chev">${chevron()}</span></div>`);
      session.addEventListener('click', event => { event.stopPropagation(); openMeeting(meeting.id); });
      session.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); openMeeting(meeting.id); }});
      $('[data-delete-meeting]', session).addEventListener('click', event => {
        event.stopPropagation();
        deleteMeeting(meeting.id, meeting.title);
      });
      $('[data-retry-meeting]', session)?.addEventListener('click', event => {
        event.stopPropagation();
        retryMeeting(meeting.id);
      });
      sub.appendChild(session);
    });
    row.addEventListener('click', () => {
      sub.hidden = !sub.hidden;
      $('.chev', row).style.transform = sub.hidden ? '' : 'rotate(90deg)';
    });
    target.append(row, sub);
  });
}

async function openMeeting(meetingId) {
  const meeting = state.meetings.find(item => item.id === meetingId);
  if (!meeting) return;
  go('detail');
  const cached = state.detailCache[meetingId] || {};
  if (!cached.transcript) {
    $('#transcript').innerHTML = '<div class="loading-state">Loading grounded transcript…</div>';
  }
  if (!cached.summary) {
    $('#summary').innerHTML = '<div class="loading-state">Loading summary…</div>';
  }
  try {
    // Render the transcript independently. A summary/extraction failure must
    // never hide an ASR result that was already saved successfully.
    const transcript = cached.transcript || await api(`/meetings/${meetingId}/transcript`);
    const itemsPromise = cached.items || api(`/meetings/${meetingId}/items`);
    const summaryPromise = cached.summary || meeting.meeting_summary || api(`/meetings/${meetingId}/summary`);
    state.current = {meeting, transcript, items: {actions: [], decisions: []}, summary: null};
    $('#detailTitle').textContent = meeting.title;
    $('#detailMeta').textContent = `${meeting.meeting_date} · ${formatDuration(meeting.duration)} · ${meeting.participants.length} participants · ${meeting.source_kind || 'source pending'}`;
    $('#crumbSeries').textContent = meeting.series || meeting.title;
    $('#crumbMeeting').textContent = meeting.meeting_date;
    renderTranscript(transcript.units, []);

    const [itemsResult, summaryResult] = await Promise.allSettled([itemsPromise, summaryPromise]);
    const items = itemsResult.status === 'fulfilled' ? itemsResult.value : {actions: [], decisions: []};
    const summary = summaryResult.status === 'fulfilled' ? summaryResult.value : {summary: '', topics: []};
    state.detailCache[meetingId] = {transcript, items, summary};
    state.current = {meeting, transcript, items, summary};
    renderTranscript(transcript.units, items.actions);
    renderSummary(summary, items.decisions, items.actions);
    renderRecommendations(items.actions);
    if (itemsResult.status === 'rejected' || summaryResult.status === 'rejected') {
      toast('Transcript loaded; some meeting analysis is unavailable.', true);
    }
  } catch (error) {
    $('#transcript').innerHTML = errorState(error.message);
    $('#summary').innerHTML = errorState('Analysis is not ready yet.');
  }
}

function renderTranscript(units, actions) {
  const actionIds = new Set(actions.flatMap(action => action.evidence_ids));
  const turns = [];
  units.forEach(unit => {
    let turn = turns[turns.length - 1];
    if (!turn || turn.speaker !== unit.speaker) {
      turn = {speaker: unit.speaker, start: unit.start, words: []};
      turns.push(turn);
    }
    turn.words.push(unit);
  });
  $('#transMeta').textContent = `${turns.length} turns · ${state.current.meeting.source_kind === 'text' ? 'imported text' : 'word-aligned audio'}`;
  $('#transcript').innerHTML = turns.length ? turns.map((turn, index) => {
    const hasAction = turn.words.some(word => actionIds.has(word.id));
    return `<div class="utt" id="utt-${index}"><div class="who">${escapeHtml(turn.speaker)}<small>${clock(turn.start)}</small></div><div class="said">${turn.words.map(word => `<span class="word" id="word-${word.id}">${escapeHtml(word.text)}</span>`).join(' ')}${hasAction ? '<span class="src-tag">⚡ action</span>' : ''}</div></div>`;
  }).join('') : '<div class="empty"><h3>Transcript pending</h3><p>Words appear here when processing finishes.</p></div>';
}

function renderSummary(meetingSummary, decisions, actions) {
  const summaryText = meetingSummary?.summary || '';
  const topics = meetingSummary?.topics || [];
  $('#summary').innerHTML = `<h4>Meeting summary</h4><p class="meeting-summary-copy">${summaryText ? escapeHtml(summaryText) : 'A summary will appear when transcription is complete.'}</p><h4>Topics discussed</h4><ul>${topics.length ? topics.map(topic => `<li>${escapeHtml(topic)}</li>`).join('') : '<li>No discussion topics available yet.</li>'}</ul><h4>Decisions & discussion</h4><ul>${decisions.length ? decisions.map(decision => `<li>${escapeHtml(decision.text)}</li>`).join('') : '<li>No validated decisions found.</li>'}</ul><h4>Action items</h4><ul>${actions.length ? actions.map(action => `<li>${escapeHtml(action.title || action.text)}</li>`).join('') : '<li>No action required.</li>'}</ul>`;
}

function renderRecommendations(actions) {
  const target = $('#actionRecs');
  $('#actCount').textContent = `${actions.length} found`;
  target.innerHTML = actions.length ? actions.map(action => `<div class="act ${TYPE_CLASS[action.kind] || 'type-email'}"><div class="act-top"><div class="type-ico">${icon(action.kind)}</div><div><div class="a-title">${escapeHtml(action.title || action.text)}</div><div class="a-sub">${escapeHtml(action.owner_resolved || action.owner_raw || 'Unassigned')} · ${escapeHtml(action.due_resolved || action.due_raw || 'No due date')}</div></div><button class="cite-btn" data-source="${action.evidence_ids.join(',')}">${sourceIcon()}Show source</button></div><div class="conf"><span>Model confidence</span><div class="track"><div class="fill" style="width:${action.confidence * 100}%"></div></div><b style="color:var(--ink-700)">${Math.round(action.confidence * 100)}%</b></div></div>`).join('') : '<div class="empty" style="padding:30px"><p>The agent found no action that needs review.</p></div>';
  $$('[data-source]', target).forEach(button => button.addEventListener('click', () => highlightSource(button.dataset.source.split(',').filter(Boolean).map(Number))));
}

function highlightSource(ids) {
  $$('.word.cited').forEach(word => word.classList.remove('cited'));
  $$('.utt.cited,.utt.flash').forEach(turn => turn.classList.remove('cited', 'flash'));
  ids.forEach(id => $(`#word-${id}`)?.classList.add('cited'));
  const first = $(`#word-${ids[0]}`);
  const turn = first?.closest('.utt');
  turn?.classList.add('cited', 'flash');
  turn?.scrollIntoView({behavior: 'smooth', block: 'center'});
  setTimeout(() => turn?.classList.remove('flash'), 1600);
}

async function loadApprovals() {
  try {
    const data = await api('/approvals');
    state.approvals = data.actions;
    renderQueue();
    updateCounts();
  } catch (error) {
    $('#approvalQueue').innerHTML = errorState(error.message);
  }
}

function renderQueue() {
  const target = $('#approvalQueue');
  target.innerHTML = state.approvals.map(approvalCard).join('');
  $('#queueEmpty').style.display = state.approvals.length ? 'none' : 'block';
  $('#openFocus').style.display = state.approvals.length ? '' : 'none';
  $$('.appcard', target).forEach(card => {
    $('[data-action="approve"]', card).addEventListener('click', () => reviewAction(card.dataset.id, 'approve', card));
    $('[data-action="edit"]', card).addEventListener('click', () => toggleEdit(card));
    $('[data-action="reject"]', card).addEventListener('click', () => reviewAction(card.dataset.id, 'reject', card));
  });
}

function approvalCard(action) {
  const evidence = action.evidence || {};
  const fields = Object.entries(action.content_fields || {});
  const status = action.state === 'edited' ? 'Edited — needs approval' : action.state === 'approved' ? 'Approved — retry tool' : 'Awaiting approval';
  return `<div class="appcard" id="card-${action.id}" data-id="${action.id}"><div class="appcard-h"><div class="type-ico" style="width:38px;height:38px;border-radius:10px;display:grid;place-items:center;background:var(--teal-050);color:var(--teal-600)">${icon(action.kind)}</div><div><div class="a-title">${escapeHtml(action.title || action.text)}</div><div class="a-sub">${escapeHtml(action.meeting?.title || 'Meeting')} · ${escapeHtml(action.owner_resolved || action.owner_raw || 'Unassigned')}</div></div><span class="status">${status}</span></div><div class="appcard-b"><div class="field"><label>Why the agent suggested this</label><div class="src-quote"><small>${escapeHtml(evidence.speaker || 'Source')} · ${clock(evidence.start || 0)}</small>“${escapeHtml(evidence.text || action.rationale || 'Source unavailable')}”</div></div>${fields.map(([key, value], index) => `<div class="field"><label>${escapeHtml(prettyKey(key))}</label><div class="val" data-value="${index}">${withBreaks(value || '—')}</div>${isLongField(key) ? `<textarea data-edit="${index}" data-key="${escapeHtml(key)}" hidden>${escapeHtml(value || '')}</textarea>` : `<input data-edit="${index}" data-key="${escapeHtml(key)}" value="${escapeHtml(value || '')}" hidden>`}</div>`).join('')}</div><div class="appcard-f"><button class="b-app" data-action="approve">${approveIcon()}${approvalLabel(action)}<span class="kbd">A</span></button><button class="b-edit" data-action="edit">${sourceIcon()}Edit<span class="kbd">E</span></button><button class="b-rej" data-action="reject">${closeIcon()}Reject<span class="kbd">R</span></button></div></div>`;
}

function toggleEdit(card) {
  const button = $('[data-action="edit"]', card);
  const saving = button.dataset.editing === 'true';
  $$('[data-value]', card).forEach(value => value.hidden = !saving);
  $$('[data-edit]', card).forEach(input => input.hidden = saving);
  if (!saving) {
    button.dataset.editing = 'true';
    button.childNodes.forEach(node => { if (node.nodeType === Node.TEXT_NODE && node.textContent.includes('Edit')) node.textContent = 'Save changes'; });
    return;
  }
  saveEdits(card, button);
}

async function saveEdits(card, button) {
  const contentFields = {};
  $$('[data-edit]', card).forEach(input => contentFields[input.dataset.key] = input.value);
  setBusy(card, true);
  try {
    await api(`/items/${card.dataset.id}/review`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({verdict: 'edit', actor: 'Elif Yılmaz', edits: {content_fields: contentFields}})});
    const action = state.approvals.find(item => item.id === card.dataset.id);
    if (action && state.detailCache[action.meeting_id]) delete state.detailCache[action.meeting_id].items;
    toast('Changes saved. You are now the author — approve to execute.');
    await loadApprovals();
  } catch (error) {
    setBusy(card, false); toast(error.message, true);
  }
}

async function reviewAction(id, verdict, card = null) {
  let rejectionReason = null;
  if (verdict === 'reject') rejectionReason = window.prompt('Optional rejection reason (stored in the audit log):') || null;
  if (card) setBusy(card, true);
  try {
    const result = await api(`/items/${id}/review`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({verdict, actor: 'Elif Yılmaz', rejection_reason: rejectionReason})});
    const action = state.approvals.find(item => item.id === id);
    if (action && state.detailCache[action.meeting_id]) delete state.detailCache[action.meeting_id].items;
    if (card) card.classList.add('gone');
    const message = verdict === 'approve'
      ? performHandoff(result.execution)
      : 'Rejected and archived with its audit record.';
    toast(message);
    await Promise.all([loadApprovals(), loadDashboard(), loadMeetings()]);
    if ($('#focusOverlay').classList.contains('on')) renderFocus();
  } catch (error) {
    if (card) setBusy(card, false); toast(error.message, true);
  }
}

async function deleteMeeting(meetingId, title) {
  const confirmed = window.confirm(`Delete "${title}" and its uploaded file? This also removes its transcript, suggestions, and approval history.`);
  if (!confirmed) return;
  try {
    await api(`/meetings/${meetingId}`, {method: 'DELETE'});
    if (state.current?.meeting?.id === meetingId) {
      state.current = null;
      go('meetings');
    }
    delete state.detailCache[meetingId];
    toast('Uploaded meeting deleted.');
    await refreshAll();
  } catch (error) {
    toast(error.message, true);
  }
}

async function retryMeeting(meetingId) {
  try {
    const speakerOnly = state.meetings.some(meeting =>
      meeting.id === meetingId && meeting.status === 'extracted' && meeting.needs_diarization);
    await api(`/meetings/${meetingId}/retry`, {method: 'POST'});
    delete state.detailCache[meetingId];
    toast(speakerOnly
      ? 'Speaker diarization queued from the saved recording and transcript.'
      : 'Retry queued from the saved transcript and recording.');
    await loadMeetings();
  } catch (error) {
    toast(error.message, true);
  }
}

function updateCounts() {
  const count = state.approvals.length;
  $('#navCount').textContent = count;
  $('#navCount').style.display = count ? 'grid' : 'none';
  $('#dashCount').textContent = count;
}

function bindFocus() {
  $('#openFocus').addEventListener('click', () => {state.focusIndex = 0; $('#focusOverlay').classList.add('on'); renderFocus();});
  $('#closeFocus').addEventListener('click', closeFocus);
  $('#focusOverlay').addEventListener('click', event => {if (event.target === $('#focusOverlay')) closeFocus();});
  document.addEventListener('keydown', event => {
    if (!$('#focusOverlay').classList.contains('on') || !state.approvals.length) return;
    const action = state.approvals[state.focusIndex];
    if (event.key.toLowerCase() === 'a') reviewAction(action.id, 'approve');
    if (event.key.toLowerCase() === 'r') reviewAction(action.id, 'reject');
    if (event.key.toLowerCase() === 'e') {closeFocus(); go('approvals'); toast('Edit inline to keep the source visible.');}
    if (event.key === 'Escape') closeFocus();
  });
}

function renderFocus() {
  if (!state.approvals.length) {closeFocus(); return;}
  if (state.focusIndex >= state.approvals.length) state.focusIndex = state.approvals.length - 1;
  const action = state.approvals[state.focusIndex];
  const evidence = action.evidence || {};
  $('#focusProgress').textContent = `Reviewing ${state.focusIndex + 1} of ${state.approvals.length} · one at a time`;
  $('#focusBar').style.width = `${state.focusIndex / state.approvals.length * 100}%`;
  $('#focusBody').innerHTML = `<div class="appcard-h" style="border:none"><div class="type-ico" style="width:38px;height:38px;border-radius:10px;display:grid;place-items:center;background:var(--teal-050);color:var(--teal-600)">${icon(action.kind)}</div><div><div class="a-title">${escapeHtml(action.title || action.text)}</div><div class="a-sub">${escapeHtml(action.meeting?.title || '')}</div></div></div><div class="appcard-b" style="padding-top:0"><div class="field"><label>Source</label><div class="src-quote"><small>${escapeHtml(evidence.speaker || 'Source')} · ${clock(evidence.start || 0)}</small>“${escapeHtml(evidence.text || action.rationale || '')}”</div></div>${Object.entries(action.content_fields || {}).map(([key, value]) => `<div class="field"><label>${escapeHtml(prettyKey(key))}</label><div class="val">${withBreaks(value)}</div></div>`).join('')}</div><div class="appcard-f"><button class="b-app" id="focusApprove">${approveIcon()}${approvalLabel(action)}<span class="kbd">A</span></button><button class="b-edit" id="focusEdit">${sourceIcon()}Edit<span class="kbd">E</span></button><button class="b-rej" id="focusReject">${closeIcon()}Reject<span class="kbd">R</span></button></div>`;
  $('#focusApprove').addEventListener('click', () => reviewAction(action.id, 'approve'));
  $('#focusReject').addEventListener('click', () => reviewAction(action.id, 'reject'));
  $('#focusEdit').addEventListener('click', () => {closeFocus(); go('approvals'); toast('Edit inline to keep the source visible.');});
}

function closeFocus() { $('#focusOverlay').classList.remove('on'); }

function bindUpload() {
  const dialog = $('#uploadDialog');
  ['#newMeeting', '#newMeetingFromList'].forEach(selector => $(selector).addEventListener('click', () => dialog.showModal()));
  $('#closeUpload').addEventListener('click', () => dialog.close());
  $('#sourceFile').addEventListener('change', event => $('#fileName').textContent = event.target.files[0]?.name || 'TXT, MD, VTT and SRT go directly to the transcript.');
  $('#uploadForm').addEventListener('submit', uploadMeeting);
}

async function uploadMeeting(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = $('button[type="submit"]', form);
  const values = new FormData(form);
  submit.disabled = true; submit.textContent = 'Uploading and queuing…';
  try {
    const meeting = await api('/meetings', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({title: values.get('title'), series: values.get('series') || null, meeting_date: values.get('meeting_date'), participants: String(values.get('participants') || '').split(',').map(value => value.trim()).filter(Boolean), consent_recorded: true})});
    const source = new FormData(); source.append('file', values.get('file'));
    const queued = await api(`/meetings/${meeting.meeting_id}/source`, {method: 'POST', body: source});
    $('#uploadDialog').close(); form.reset();
    $('#fileName').textContent = 'TXT, MD, VTT and SRT go directly to the transcript.';
    toast(queued.source_kind === 'text' ? 'Transcript imported directly. Analysis is running.' : 'Recording uploaded. Transcription is running.');
    go('meetings');
    await loadMeetings();
    setTimeout(refreshAll, 900);
  } catch (error) {
    toast(error.message, true);
  } finally {
    submit.disabled = false; submit.textContent = 'Create and analyze meeting';
  }
}

let toastTimer;
function toast(message, error = false) {
  const target = $('#toast');
  $('#toastMsg').textContent = message;
  target.style.background = error ? 'var(--bad)' : '';
  target.classList.add('show'); clearTimeout(toastTimer);
  toastTimer = setTimeout(() => target.classList.remove('show'), 3000);
}

function setBusy(card, busy) {$$('button,input,textarea', card).forEach(control => control.disabled = busy);}
function element(html) {const template = document.createElement('template'); template.innerHTML = html.trim(); return template.content.firstElementChild;}
function icon(kind) {return ICONS[kind] || ICONS.task;}
function prettyKey(key) {return key.replaceAll('_', ' ').replace(/\b\w/g, letter => letter.toUpperCase());}
function isLongField(key) {return ['message', 'body', 'note', 'description'].includes(key);}
function withBreaks(value = '') {return escapeHtml(value).replaceAll('\n', '<br>');}
function shortId(value = '') {return `#${value.slice(0, 8)}`;}
function clock(seconds = 0) {const whole = Math.max(0, Math.floor(seconds)); return `${String(Math.floor(whole / 60)).padStart(2, '0')}:${String(whole % 60).padStart(2, '0')}`;}
function formatDuration(seconds = 0) {const minutes = Math.round(seconds / 60); return minutes >= 60 ? `${Math.floor(minutes / 60)}h ${minutes % 60}m` : `${minutes} min`;}
function formatDateTime(value) {return new Date(value).toLocaleString([], {dateStyle: 'medium', timeStyle: 'short'});}
function statusLabel(status = '') {if (status.startsWith('failed') || status.startsWith('analysis_failed')) return 'Transcript ready · analysis issue'; return {created: 'Created', queued: 'Queued', processing: 'Transcribing', transcribed: 'Summarising', summarizing: 'Summarising', creating_actions: 'Creating actions', extracted: 'Complete'}[status] || status;}
function approvalLabel(action) {return ['email', 'calendar_event'].includes(action.kind) ? 'Approve & open' : 'Approve';}
function performHandoff(execution = {}) {
  const handoff = execution.handoff;
  if (handoff?.method === 'uri') {
    const link = document.createElement('a');
    link.href = handoff.uri;
    document.body.appendChild(link);
    link.click();
    link.remove();
    return 'Approved. Your email app is opening a prefilled draft; you stay in control of Send.';
  }
  if (handoff?.method === 'calendar_file') {
    const file = new Blob([handoff.content], {type: handoff.mime_type || 'text/calendar;charset=utf-8'});
    const url = URL.createObjectURL(file);
    const link = document.createElement('a');
    link.href = url;
    link.download = handoff.filename || 'meeting-event.ics';
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    return 'Approved. Open the downloaded calendar event to review and add it.';
  }
  if (handoff?.method === 'unavailable') return handoff.reason;
  return executionMessage(execution.payload?.type);
}
function executionMessage(type = '') {return ({email_draft: 'Email draft created.', calendar_event_draft: 'Calendar draft created.', memory_write_draft: 'Memory saved.', task_draft: 'Task saved.'})[type] || 'Approved action executed.';}
function errorState(message) {return `<div class="error-state">${escapeHtml(message)}</div>`;}
function escapeHtml(value = '') {return String(value).replace(/[&<>'"]/g, character => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;'}[character]));}
function chevron() {return '<svg width="18" height="18" viewBox="0 0 24 24" fill="none"><path d="M9 6l6 6-6 6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';}
function sourceIcon() {return '<svg viewBox="0 0 24 24" fill="none"><path d="M15 4l5 5M4 20l5-1L20 8l-4-4L5 15l-1 5Z" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/></svg>';}
function approveIcon() {return '<svg viewBox="0 0 24 24" fill="none"><path d="M5 12l4 4L19 6" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>';}
function closeIcon() {return '<svg viewBox="0 0 24 24" fill="none"><path d="M6 6l12 12M18 6L6 18" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>';}
function trashIcon() {return '<svg viewBox="0 0 24 24" fill="none"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 14h10l1-14M9 7V4h6v3" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';}
