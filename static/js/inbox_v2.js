/* ============================================================
   v2.14 — Inbox rebuilt as a two-pane email client.
   - Left rail: list of inbound emails with status tag (unread/in_review/processed)
   - Right pane: full email body + Process / Open in Control Room / Mark processed
   - Counters in header; unread badge shrinks as items move to terminal states
   ============================================================ */

(() => {
  const $list    = document.getElementById('ib-list');
  const $preview = document.getElementById('ib-preview');
  const $cUnread = document.getElementById('ib-counter-unread');
  const $cReview = document.getElementById('ib-counter-review');
  const $cProc   = document.getElementById('ib-counter-processed');
  const $refresh = document.getElementById('ib-refresh');
  const $reset   = document.getElementById('ib-reset');
  const $filters = document.querySelectorAll('.ib-filter-btn');

  let items = [];
  let selectedIdx = null;
  let filter = 'all';

  const esc = s => String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');

  async function loadInbox() {
    try {
      const r = await fetch('/api/inbox/samples');
      const data = await r.json();
      items = data.items || [];
      const c = data.counts || {};
      $cUnread.textContent = `${c.unread || 0} unread`;
      $cReview.textContent = `${c.in_review || 0} in review`;
      $cProc.textContent   = `${c.processed || 0} processed`;
      renderList();
      // Re-render preview if something was selected
      if (selectedIdx !== null) {
        const it = items.find(i => i.idx === selectedIdx);
        if (it) renderPreview(it);
      }
    } catch (e) {
      $list.innerHTML = `<div class="ib-list-loading">Error loading: ${esc(e.message)}</div>`;
    }
  }

  function renderList() {
    const filtered = filter === 'all' ? items : items.filter(it => it.status === filter);
    if (!filtered.length) {
      $list.innerHTML = `<div class="ib-list-empty">No emails in this view.</div>`;
      return;
    }
    $list.innerHTML = filtered.map(it => {
      const isSelected = it.idx === selectedIdx;
      const statusClass = `ib-row-${it.status}`;
      const senderShort = (it.sender || '—').split('<')[0].trim().slice(0, 32);
      const subj = it.subject || it.label;
      return `
        <div class="ib-row ${statusClass} ${isSelected ? 'selected' : ''}" data-idx="${it.idx}">
          <div class="ib-row-status">
            ${it.status === 'unread' ? '<span class="ib-dot ib-dot-unread" title="unread"></span>'
            : it.status === 'in_review' ? '<span class="ib-dot ib-dot-review" title="in review"></span>'
            : '<span class="ib-dot ib-dot-done" title="processed">✓</span>'}
          </div>
          <div class="ib-row-main">
            <div class="ib-row-top">
              <span class="ib-row-sender">${esc(senderShort)}</span>
              <span class="ib-row-tag ib-tag-${it.tag.toLowerCase().replace(/\s/g,'-')}">${esc(it.tag)}</span>
            </div>
            <div class="ib-row-subject">${esc(subj)}</div>
            <div class="ib-row-snippet">${esc(it.summary || '').slice(0, 80)}</div>
          </div>
        </div>`;
    }).join('');

    // Wire row clicks
    $list.querySelectorAll('.ib-row').forEach(row => {
      row.addEventListener('click', () => {
        const idx = parseInt(row.dataset.idx, 10);
        selectedIdx = idx;
        const it = items.find(i => i.idx === idx);
        if (it) {
          renderPreview(it);
          renderList(); // re-render to update selected highlight
        }
      });
    });
  }

  function renderPreview(it) {
    const senderShort = (it.sender || '').split('<')[0].trim();
    const senderEmail = ((it.sender || '').match(/<([^>]+)>/) || [])[1] || '';
    const statusLabel = it.status === 'unread' ? 'Unread'
                      : it.status === 'in_review' ? 'In review · case ' + (it.case_id || '').slice(0,8)
                      : 'Processed · case ' + (it.case_id || '').slice(0,8);
    const statusClass = `ib-status-${it.status}`;

    $preview.innerHTML = `
      <div class="ib-preview-header">
        <div class="ib-preview-row">
          <div class="ib-preview-tag">${esc(it.tag)}</div>
          <div class="ib-preview-status ${statusClass}">${esc(statusLabel)}</div>
        </div>
        <h2 class="ib-preview-subject">${esc(it.subject || it.label)}</h2>
        <div class="ib-preview-meta">
          <div><span class="ib-meta-label">From</span> ${esc(senderShort)}${senderEmail ? ` &lt;${esc(senderEmail)}&gt;` : ''}</div>
          <div><span class="ib-meta-label">Hub demo note</span> <em>${esc(it.summary)}</em></div>
        </div>
      </div>

      <div class="ib-preview-body">
        <pre>${esc(it.body)}</pre>
      </div>

      <div class="ib-preview-actions">
        ${it.status === 'processed' ? `
          <a class="ib-btn ib-btn-primary" href="/case/${it.case_id}">View case →</a>
          <a class="ib-btn ib-btn-secondary" href="/control?case_id=${encodeURIComponent(it.case_id)}">Replay in Control Room</a>
          <span class="ib-action-note">This email has been resolved.</span>
        ` : it.status === 'in_review' ? `
          <a class="ib-btn ib-btn-primary" href="/queue/human">Continue review →</a>
          <a class="ib-btn ib-btn-secondary" href="/control?case_id=${encodeURIComponent(it.case_id)}">Open in Control Room</a>
          <button class="ib-btn ib-btn-ghost" data-action="reprocess">↻ Re-process</button>
        ` : `
          <button class="ib-btn ib-btn-primary" data-action="process-in-cr">▶ Process in Control Room</button>
        `}
      </div>

      <div class="ib-preview-result" id="ib-preview-result" style="display:none;"></div>
    `;

    // Wire action buttons
    $preview.querySelectorAll('[data-action]').forEach(btn => {
      btn.addEventListener('click', () => handleAction(btn.dataset.action, it, btn));
    });
  }

  async function handleAction(action, it, btn) {
    // All processing now happens in the Control Room. The inbox just hands
    // off the email body + an autorun flag. The Control Room reads the
    // handoff from sessionStorage on load and kicks off the pipeline.
    if (action === 'process-in-cr' || action === 'reprocess') {
      try {
        sessionStorage.setItem('cr_pending_email', it.body);
        sessionStorage.setItem('cr_pending_label', it.label || '');
      } catch (e) { /* sessionStorage may be unavailable; the CR handles that */ }
      window.location.href = '/control?run=1&from=inbox';
      return;
    }
  }

  // Filter buttons
  $filters.forEach(b => {
    b.addEventListener('click', () => {
      $filters.forEach(x => x.classList.remove('active'));
      b.classList.add('active');
      filter = b.dataset.filter;
      renderList();
    });
  });

  $refresh.addEventListener('click', loadInbox);
  $reset.addEventListener('click', async () => {
    if (!confirm('Reset all demo data? Cases will be deleted; samples will reset to unread.')) return;
    await fetch('/api/reset', { method: 'POST' });
    selectedIdx = null;
    $preview.innerHTML = `
      <div class="ib-preview-empty">
        <div class="ib-preview-empty-icon">✉</div>
        <div class="ib-preview-empty-text">Demo data reset. Pick an email to start over.</div>
      </div>`;
    await loadInbox();
  });

  loadInbox();
})();
