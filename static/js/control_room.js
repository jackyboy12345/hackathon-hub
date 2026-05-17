/* ============================================================
   Control Room — operational governance front end (v2.13)
   Responsibilities:
   - Hook the process button to /api/process with a staged-reveal
     animation on the live pipeline + agent status cards
   - Render the decision graph as SVG from the case snapshot
   - Render the Why This Was Flagged drawer
   - Stream SAP traffic into the ghost terminal
   - Replay button — walks the audit log as an animation
   ============================================================ */

(() => {
  const root = document.querySelector('.control-room');
  if (!root) return;

  const $email   = document.getElementById('cr-email-input');
  const $process = document.getElementById('cr-process-btn');
  const $reset   = document.getElementById('cr-reset-btn');
  const $headers = document.getElementById('cr-email-headers');
  const $body    = document.getElementById('cr-email-body');
  const $why     = document.getElementById('cr-why-content');
  const $timeline= document.getElementById('cr-timeline');
  const $term    = document.getElementById('cr-terminal');
  const $replay  = document.getElementById('cr-replay-btn');

  let currentCaseId = root.dataset.latestCaseId || '';

  // ---------- Sample picker ----------
  document.querySelectorAll('.cr-sample').forEach(b => {
    b.addEventListener('click', () => { $email.value = b.dataset.body || ''; $email.focus(); });
  });

  // ---------- Helpers ----------
  const esc = s => String(s ?? '')
    .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;').replace(/'/g,'&#39;');

  const nowTs = () => {
    const d = new Date();
    return d.toTimeString().slice(0,8);
  };

  function setStage(name, state) {
    const el = document.querySelector(`.cr-stage[data-stage="${name}"]`);
    if (!el) return;
    el.classList.remove('active', 'done', 'blocked');
    if (state) el.classList.add(state);
    const $time = el.querySelector('.cr-stage-time');
    if ($time && state === 'done') $time.textContent = nowTs();
    if ($time && state === 'active') $time.textContent = 'running…';
  }

  // v2.22 — Rotate helper text under an active stage so the user sees motion
  // during long LLM calls. Cycles 1.4s per message. Returns a handle to stop.
  function startStageRotator(stageName, messages) {
    const el = document.querySelector(`.cr-stage[data-stage="${stageName}"]`);
    if (!el) return null;
    const $time = el.querySelector('.cr-stage-time');
    if (!$time) return null;
    let i = 0;
    $time.textContent = messages[0];
    const handle = setInterval(() => {
      i = (i + 1) % messages.length;
      $time.textContent = messages[i];
    }, 1400);
    return handle;
  }
  function stopStageRotator(handle) {
    if (handle) clearInterval(handle);
  }

  function setAgent(agent, state, task) {
    const el = document.querySelector(`.cr-agent[data-agent="${agent}"]`);
    if (!el) return;
    el.classList.remove('active', 'done');
    if (state) el.classList.add(state);
    const $task = document.getElementById(`agent-${agent}-task`);
    if ($task && task) $task.textContent = task;
  }

  function termWrite(line, cls) {
    const klass = cls ? ` class="${cls}"` : '';
    $term.innerHTML += `> <span${klass}>${esc(line)}</span>\n`;
    $term.scrollTop = $term.scrollHeight;
  }

  function termClear() { $term.innerHTML = '> SAP ECC · CLIENT 100\n> HUB_AGENT authenticated\n'; }

  function resetPipeline() {
    document.querySelectorAll('.cr-stage').forEach(s => {
      s.classList.remove('active', 'done', 'blocked');
      const t = s.querySelector('.cr-stage-time');
      if (t) t.textContent = s.dataset.stage === 'human' ? 'pending' : '';
    });
    document.querySelectorAll('.cr-agent').forEach(a => a.classList.remove('active', 'done'));
    document.querySelectorAll('.cr-agent-task').forEach(t => t.textContent = 'idle');
  }

  // ---------- Process button — staged reveal ----------
  $process.addEventListener('click', async () => {
    const body = $email.value.trim();
    if (!body) { $email.focus(); return; }

    $process.disabled = true;
    $process.textContent = '▶ PROCESSING…';
    resetPipeline();
    termClear();

    // Show email content immediately
    const fromMatch = body.match(/^From:\s*(.+)$/im);
    const subjMatch = body.match(/^Subject:\s*(.+)$/im);
    $headers.innerHTML =
      (fromMatch ? `<div><strong>From:</strong> ${esc(fromMatch[1])}</div>` : '') +
      (subjMatch ? `<div><strong>Subject:</strong> ${esc(subjMatch[1])}</div>` : '') +
      `<div><strong>Received:</strong> ${nowTs()}</div>`;
    $body.textContent = body;

    // Stage 1: Email Received
    setStage('received', 'done');
    termWrite('EMAIL INTAKE @ ' + nowTs());

    // Stage 2: Entity Extraction (Procurement Agent active) — fires the real
    // backend call. We rotate helper text under the stage row so the user sees
    // motion while Gemini works (typically 2-3s).
    setStage('extraction', 'active');
    setAgent('email', 'active', 'parsing email…');
    const extractionRotator = startStageRotator('extraction', [
      'parsing email…',
      'extracting customer + items…',
      'matching materials to SAP master…',
      'resolving vendor references…',
    ]);

    // Fire the real backend call. We'll show subsequent stages as the response lands.
    let data = null;
    try {
      const resp = await fetch('/api/process', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email_body: body }),
      });
      data = await resp.json();
      if (!resp.ok) throw new Error(data.error || data.detail || 'process failed');
    } catch (e) {
      stopStageRotator(extractionRotator);
      setStage('extraction', 'blocked');
      $process.disabled = false;
      $process.textContent = '▶ PROCESS THROUGH HUB';
      termWrite('ERROR: ' + e.message, 'err');
      $why.innerHTML = `<div class="cr-why-section"><div class="cr-why-section-label">Error</div><div class="cr-why-msg">${esc(e.message)}</div></div>`;
      return;
    }
    stopStageRotator(extractionRotator);

    // Now play out the remaining stages with the real data, paced for visual effect
    setStage('extraction', 'done');
    setAgent('email', 'done', `parsed · ${data.parsed_email?.intent || 'unknown'}`);

    const parsed = data.parsed_email || {};
    if (parsed.requester) termWrite(`REQUESTER: ${parsed.requester?.email || parsed.requester}`);
    if (parsed.intent)    termWrite(`INTENT: ${parsed.intent} (confidence ${Math.round((parsed.confidence||0)*100)}%)`);

    await new Promise(r => setTimeout(r, 200));

    // Stage 3: SAP Validation
    setStage('sap', 'active');
    setAgent('sap', 'active', 'running enrichment…');
    termWrite('EXECUTING SAP ENRICHMENT…', 'label');
    const enr = data.enrichment || {};
    if (enr.vendors_found) termWrite(`VENDOR LOOKUP · ${enr.vendors_found} matched`, 'ok');
    if (enr.materials_found) termWrite(`MATERIAL LOOKUP · ${enr.materials_found} matched`, 'ok');
    if (parsed.referenced_po) termWrite(`PO LOOKUP · ${parsed.referenced_po}`, 'ok');
    await new Promise(r => setTimeout(r, 250));
    setStage('sap', 'done');
    setAgent('sap', 'done', `${(enr.flags || []).length} enrichment flag(s)`);

    // Stage 4: Policy Check
    setStage('policy', 'active');
    setAgent('policy', 'active', 'evaluating rules…');
    await new Promise(r => setTimeout(r, 250));
    const pol = data.policy_evaluation || {};
    const flagCount = (pol.rule_evaluations || []).length;
    termWrite(`POLICY ENGINE · ${flagCount} rule(s) fired`, flagCount ? 'warn' : 'ok');
    if (pol.decision) termWrite(`DECISION · ${pol.decision.toUpperCase()}`, pol.decision === 'auto_approve' ? 'ok' : 'warn');
    setStage('policy', 'done');
    setAgent('policy', 'done', `decision: ${pol.decision || 'unknown'}`);

    await new Promise(r => setTimeout(r, 150));

    // Stage 5: Risk Scoring (compute via snapshot)
    setStage('risk', 'active');
    await new Promise(r => setTimeout(r, 200));
    setStage('risk', 'done');

    // Stage 6: Human Approval — depends on decision
    if (pol.decision === 'human_review' || pol.decision === 'kyc_required') {
      setStage('human', 'active');
      termWrite('AWAITING HUMAN APPROVAL', 'warn');
    } else if (pol.decision === 'block') {
      setStage('human', 'blocked');
      termWrite('BLOCKED · escalation logged', 'err');
    } else {
      setStage('human', 'done');
    }

    // Stage 7: Response Drafted
    const hasEmailDraft = (data.work_items || []).some(w => w.queue === 'email_draft');
    if (hasEmailDraft) {
      setStage('response', 'done');
      termWrite('RESPONSE DRAFT GENERATED', 'ok');
    }

    // Pull full snapshot now to populate Why panel, timeline, KPIs
    currentCaseId = data.case_id;
    $process.disabled = false;
    $process.textContent = '▶ PROCESS THROUGH HUB';
    $email.value = '';  // clear input — email is now shown in the display panel above
    await loadSnapshot(currentCaseId);
    // Refresh embedded inbox so the just-processed email shows new status
    if (typeof loadEmbeddedInbox === 'function') {
      try { await loadEmbeddedInbox(); } catch(e) {}
    }
  });

  $reset.addEventListener('click', async () => {
    if (!confirm('Reset all demo data?')) return;
    await fetch('/api/reset', { method: 'POST' });
    location.reload();
  });

  // ---------- Snapshot loader ----------
  async function loadSnapshot(caseId) {
    const url = caseId ? `/api/control/snapshot?case_id=${encodeURIComponent(caseId)}` : '/api/control/snapshot';
    let s = null;
    try {
      const r = await fetch(url);
      s = await r.json();
    } catch (e) { console.error(e); return; }
    if (!s || s.empty) return;
    renderRiskTiles(s);
    renderConfidenceBars(s);
    renderWhyPanel(s);
    renderTimeline(s);
  }

  // ---------- Risk tiles ----------
  function renderRiskTiles(s) {
    const conf = s.confidence_pct == null ? '—' : (s.confidence_pct + '%');
    document.getElementById('cr-confidence').textContent = conf;
    const $band = document.getElementById('cr-risk-band');
    $band.textContent = s.risk_band || '—';
    $band.className = 'cr-risk-val cr-risk-band ' + (s.risk_band || '');
    document.getElementById('cr-risk-fill').style.width = (s.risk_score || 0) + '%';
    const $reco = document.getElementById('cr-recommendation');
    $reco.textContent = s.recommendation_label || '—';
    $reco.className = 'cr-risk-val cr-reco ' + (s.recommendation_class || '');
    const $sub = document.getElementById('cr-reco-sub');
    const decision = s.policy_evaluation?.decision;
    $sub.textContent = decision === 'auto_approve'  ? 'no human required'
                    : decision === 'human_review'  ? 'L2 approval required'
                    : decision === 'block'         ? 'transaction blocked'
                    : decision === 'kyc_required'  ? 'compliance hold'
                    : '—';
  }

  // ---------- Confidence breakdown bars ----------
  function renderConfidenceBars(s) {
    const conf = s.confidence_pct || 0;
    const violations = s.policy_evaluation?.violations || [];
    const policyCount = violations.filter(v => v.source !== 'sap_enrichment').length;
    const sapCount = violations.filter(v => v.source === 'sap_enrichment').length;
    const enrMaterials = (s.enrichment?.materials || []).length;
    // Each axis is a derived score, not a stat from the LLM
    const policyPct = Math.max(0, 100 - policyCount * 18);
    const sapPct = enrMaterials > 0 ? Math.max(50, 100 - sapCount * 10) : 65;
    const riskPct = Math.max(0, 100 - (s.risk_score || 0));
    const values = [conf, sapPct, policyPct, riskPct];
    document.querySelectorAll('.cr-bar').forEach((el, i) => {
      const v = values[i] || 0;
      el.querySelector('.cr-bar-fill').style.width = v + '%';
      el.querySelector('.cr-bar-pct').textContent = v + '%';
      const fill = el.querySelector('.cr-bar-fill');
      fill.style.background = v >= 80 ? '#4d8a52' : (v >= 60 ? 'var(--teal)' : (v >= 40 ? 'var(--amber)' : 'var(--crimson)'));
    });
  }

  // ---------- Why this was flagged ----------
  function renderWhyPanel(s) {
    const violations = s.policy_evaluation?.violations || [];
    // Split violations by source — deterministic policy rules vs SAP enrichment-derived
    const policyViolations = violations.filter(v => v.source !== 'sap_enrichment');
    const sapViolations    = violations.filter(v => v.source === 'sap_enrichment');
    let html = '';

    if (!violations.length) {
      html = '<div class="cr-reco-block good"><strong>No flags.</strong> All checks passed — auto-approve recommended.</div>';
    } else {
      if (policyViolations.length) {
        html += '<div class="cr-why-section"><div class="cr-why-section-label">Policy violations</div>';
        policyViolations.forEach(r => {
          const sev = (r.severity || 'info').toLowerCase();
          html += `<div class="cr-why-item">
            <span class="cr-why-sev ${sev}">${esc(sev)}</span>
            <div class="cr-why-msg"><strong>${esc(r.name || r.rule_id || 'rule')}</strong><br>${esc(r.message || '')}</div>
            <span class="cr-why-tag">RULE</span>
          </div>`;
        });
        html += '</div>';
      }
      if (sapViolations.length) {
        html += '<div class="cr-why-section"><div class="cr-why-section-label">SAP enrichment findings</div>';
        sapViolations.slice(0, 6).forEach(f => {
          const sev = (f.severity || 'warn').toLowerCase();
          html += `<div class="cr-why-item">
            <span class="cr-why-sev ${sev}">${esc(sev)}</span>
            <div class="cr-why-msg">${esc(f.message || '')}</div>
            <span class="cr-why-tag">SAP</span>
          </div>`;
        });
        html += '</div>';
      }
    }

    // Recommendation block
    const decision = s.policy_evaluation?.decision || 'auto_approve';
    const rc = decision === 'block' ? 'bad' : decision === 'auto_approve' ? 'good' : '';
    let recoText;
    let recoAction = '';
    if (decision === 'auto_approve') recoText = 'Auto-approve. No human required.';
    else if (decision === 'block')   recoText = 'Block transaction. Escalation logged.';
    else if (decision === 'kyc_required') {
      recoText = 'Hold for compliance review.';
      const comp = (s.work_items || []).find(w => w.queue === 'compliance');
      if (comp) recoAction = `<a class="cr-reco-action" href="/queue/compliance/${comp.item_id}">Open compliance review →</a>`;
    } else {
      recoText = 'Hold for human review and approval.';
      const hum = (s.work_items || []).find(w => w.queue === 'human');
      if (hum) recoAction = `<a class="cr-reco-action" href="/queue/human/${hum.item_id}">Review & approve →</a>`;
    }
    html += `<div class="cr-reco-block ${rc}"><div><strong>Recommendation</strong></div><div>${esc(recoText)}</div>${recoAction}</div>`;

    $why.innerHTML = html;
  }

  // ---------- Audit timeline ----------
  function renderTimeline(s) {
    const evts = s.audit_events || [];
    if (!evts.length) {
      $timeline.innerHTML = '<li class="muted"><em>No events.</em></li>';
      return;
    }
    // Order ascending so the timeline reads top → bottom
    const sorted = [...evts].sort((a, b) => (a.timestamp || '').localeCompare(b.timestamp || ''));
    $timeline.innerHTML = sorted.map(e => {
      const t = (e.timestamp || '').slice(11, 19);
      const evt = (e.event || '').replace(/_/g, ' ');
      const comp = (e.component || '').replace(/_/g, ' ');
      const cls = evt.includes('block') || evt.includes('fail') ? 'bad'
                : evt.includes('flag') || evt.includes('warn') ? 'warn'
                : evt.includes('approve') || evt.includes('complete') ? 'good' : '';
      return `<li class="${cls}" data-event-id="${esc(e.entry_id || '')}">
        <span class="cr-timeline-time">${esc(t)}</span>
        <span><span class="cr-timeline-dot"></span><span class="cr-timeline-comp">${esc(comp)}</span> · <span class="cr-timeline-evt">${esc(evt)}</span></span>
      </li>`;
    }).join('');
  }

  // ---------- Decision graph (SVG) ----------

  // ---------- Replay decision animation ----------
  $replay?.addEventListener('click', async () => {
    if (!currentCaseId) return;
    const r = await fetch(`/api/control/snapshot?case_id=${encodeURIComponent(currentCaseId)}`);
    const s = await r.json();
    if (s.empty) return;

    // Reset pipeline + terminal + highlight
    resetPipeline();
    termClear();
    termWrite('REPLAY START · case ' + currentCaseId.slice(0, 8), 'label');
    document.querySelectorAll('.cr-timeline li').forEach(li => li.classList.remove('cr-replay-active'));

    const events = [...(s.audit_events || [])].sort((a, b) => (a.timestamp || '').localeCompare(b.timestamp || ''));

    // Map audit components to pipeline stages + agents
    const compToStage = {
      'inbox': 'received',
      'email_agent': 'extraction',
      'sap_agent': 'sap',
      'inbox_agent': 'sap',  // corroboration is part of SAP validation phase
      'policy_engine': 'policy',
      'orchestrator': 'risk',
      'human_review': 'human',
      'email_draft_agent': 'response',
    };
    const compToAgent = {
      'email_agent': 'email',
      'sap_agent': 'sap',
      'inbox_agent': 'sap',
      'policy_engine': 'policy',
    };

    let lastStage = null;
    for (const e of events) {
      const stage = compToStage[e.component];
      const agent = compToAgent[e.component];
      if (stage) {
        // Mark previous active stage as done, set new one active
        if (lastStage && lastStage !== stage) setStage(lastStage, 'done');
        setStage(stage, 'active');
        lastStage = stage;
      }
      if (agent) setAgent(agent, 'active', (e.event || '').replace(/_/g, ' '));

      // Highlight matching timeline row
      const $row = document.querySelector(`.cr-timeline li[data-event-id="${e.entry_id}"]`);
      if ($row) {
        document.querySelectorAll('.cr-timeline li').forEach(l => l.classList.remove('cr-replay-active'));
        $row.classList.add('cr-replay-active');
        $row.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      }
      // Trickle into the terminal
      termWrite(`[REPLAY] ${(e.component || '').toUpperCase()} · ${(e.event || '').replace(/_/g, ' ')}`);
      await new Promise(r => setTimeout(r, 220));
    }
    // Close out the last stage
    if (lastStage) setStage(lastStage, 'done');
    document.querySelectorAll('.cr-agent.active').forEach(a => a.classList.replace('active', 'done'));

    // Final pipeline state based on decision
    const decision = s.policy_evaluation?.decision;
    if (decision === 'human_review' || decision === 'kyc_required') setStage('human', 'active');
    else if (decision === 'block') setStage('human', 'blocked');
    else setStage('human', 'done');

    termWrite('REPLAY COMPLETE', 'ok');
  });

  $('.cr-why-close')?.addEventListener?.('click', () => {
    document.querySelector('.cr-panel-why').style.display = 'none';
  });
  function $(sel) { return document.querySelector(sel); }

  // ---------- Initial load + inbox handoff ----------
  // Three ways we land here:
  //   1) ?run=1 with sessionStorage.cr_pending_email → auto-fill + auto-process
  //   2) ?case_id=<id> → load that case's snapshot (replay-style view)
  //   3) plain /control → show latest case if any (existing behaviour)
  const urlParams = new URLSearchParams(window.location.search);
  const requestedRun = urlParams.get('run') === '1';
  const requestedCaseId = urlParams.get('case_id');

  if (requestedRun) {
    let pending = null;
    try { pending = sessionStorage.getItem('cr_pending_email'); } catch (e) {}
    if (pending) {
      // Clear it so refreshing doesn't re-run
      try { sessionStorage.removeItem('cr_pending_email'); } catch (e) {}
      $email.value = pending;
      // Strip the ?run=1 from the URL so a refresh doesn't loop
      try {
        const cleanUrl = window.location.pathname;
        window.history.replaceState({}, '', cleanUrl);
      } catch (e) {}
      // Defer one tick so the page paints first, then fire the process click
      setTimeout(() => $process.click(), 80);
    }
  } else if (requestedCaseId) {
    currentCaseId = requestedCaseId;
    loadSnapshot(currentCaseId);
  } else if (currentCaseId) {
    loadSnapshot(currentCaseId);
  }
  // ============================================================
  // v2.15 — Embedded inbox panel inside the Control Room.
  // Loads /api/inbox/samples, renders the list, click-to-fill the email body
  // into the preview + textarea so the user can hit Process immediately.
  // ============================================================
  const $inboxList = document.getElementById('cr-inbox-list');
  const $inboxCounter = document.getElementById('cr-inbox-counter');

  async function loadEmbeddedInbox() {
    if (!$inboxList) return;
    try {
      const r = await fetch('/api/inbox/samples');
      const data = await r.json();
      const items = data.items || [];
      const c = data.counts || {};
      if ($inboxCounter) {
        $inboxCounter.textContent =
          `${c.unread || 0} unread · ${c.in_review || 0} in review · ${c.processed || 0} done`;
      }
      if (!items.length) {
        $inboxList.innerHTML = '<div class="cr-inbox-empty">No emails. Reset demo data to repopulate.</div>';
        return;
      }
      $inboxList.innerHTML = items.map(it => {
        const senderShort = (it.sender || '—').split('<')[0].trim().slice(0, 32);
        const dot = it.status === 'unread' ? 'cr-inbox-dot-unread'
                  : it.status === 'in_review' ? 'cr-inbox-dot-review'
                  : 'cr-inbox-dot-done';
        return `
          <div class="cr-inbox-row cr-inbox-row-${it.status}" data-body="${esc(it.body)}" data-label="${esc(it.label || '')}">
            <span class="cr-inbox-dot ${dot}"></span>
            <div class="cr-inbox-main">
              <div class="cr-inbox-top">
                <span class="cr-inbox-sender">${esc(senderShort)}</span>
                <span class="cr-inbox-tag">${esc(it.tag || '')}</span>
              </div>
              <div class="cr-inbox-subject">${esc(it.subject || it.label || '')}</div>
            </div>
          </div>`;
      }).join('');

      // Wire clicks: select email → fill preview + textarea
      $inboxList.querySelectorAll('.cr-inbox-row').forEach(row => {
        row.addEventListener('click', () => {
          $inboxList.querySelectorAll('.cr-inbox-row').forEach(r => r.classList.remove('selected'));
          row.classList.add('selected');
          const body = row.dataset.body || '';
          $email.value = body;
          // Render the preview headers/body immediately
          const fromMatch = body.match(/^From:\s*(.+)$/im);
          const subjMatch = body.match(/^Subject:\s*(.+)$/im);
          $headers.innerHTML =
            (fromMatch ? `<div><strong>From:</strong> ${esc(fromMatch[1])}</div>` : '') +
            (subjMatch ? `<div><strong>Subject:</strong> ${esc(subjMatch[1])}</div>` : '') +
            `<div class="muted">click <strong>PROCESS THROUGH HUB</strong> below to begin</div>`;
          $body.textContent = body;
        });
      });
    } catch (e) {
      $inboxList.innerHTML = `<div class="cr-inbox-empty">Error: ${esc(e.message)}</div>`;
    }
  }

  loadEmbeddedInbox();
  // Refresh inbox after every successful process so status updates
  const _origLoadSnapshot = loadSnapshot;
  // We can't easily wrap; just refresh on a delay after process completes
  // (kicked from the process handler's tail by reusing loadSnapshot's flow)
  // — simpler: poll loadEmbeddedInbox after the visible result settles.

  // ============================================================
})();
