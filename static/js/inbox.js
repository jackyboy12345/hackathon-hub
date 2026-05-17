// Inbox / pipeline view — v2

const samples = JSON.parse(document.getElementById('samples-data').textContent);
const $body = document.getElementById('email-body');
const $pipeline = document.getElementById('pipeline');
const $processBtn = document.getElementById('process-btn');

// Track the intake type of the currently-loaded sample. Set when a sample
// button is clicked. Defaults to 'procurement' for manual paste.
let currentIntakeType = 'procurement';

document.querySelectorAll('.sample-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    const idx = parseInt(btn.dataset.idx);
    $body.value = samples[idx].body;
    currentIntakeType = samples[idx].intake_type || 'procurement';
    $body.scrollTop = 0;
    document.querySelector('details.samples-detail').open = false;
    // Update button label so the user knows which pipeline will fire
    $processBtn.textContent = (currentIntakeType === 'sales')
      ? 'Process through Hub (sales pipeline)'
      : 'Process through Hub';
  });
});

document.getElementById('reset-btn').addEventListener('click', async () => {
  if (!confirm('Wipe all demo cases, work items, audit, and SAP records?')) return;
  await fetch('/api/reset', { method: 'POST' });
  location.reload();
});

$processBtn.addEventListener('click', processEmail);

function escapeHtml(s) {
  if (s === null || s === undefined) return '';
  return String(s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function fmtMoney(n, currency) {
  if (n === null || n === undefined || n === '') return '—';
  const num = parseFloat(n);
  if (isNaN(num)) return '—';
  return num.toLocaleString('en-US', { style: 'currency', currency: currency || 'USD' });
}

function setProcessing() {
  $pipeline.innerHTML = `
    <div class="stage">
      <div class="stage-head">
        <span class="stage-num">In progress</span>
        <span class="stage-name"><span class="spinner"></span>Hub working…</span>
      </div>
      <div class="stage-body muted">
        Email Agent → SAP enrichment → Policy Engine → spawn work items
      </div>
    </div>`;
}

async function processEmail() {
  const body = $body.value.trim();
  if (!body) { alert('Paste an email first.'); return; }
  $processBtn.disabled = true;
  setProcessing();
  const endpoint = (currentIntakeType === 'sales') ? '/api/process-sale' : '/api/process';
  try {
    const resp = await fetch(endpoint, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email_body: body }),
    });
    const data = await resp.json();
    if (data.error) {
      $pipeline.innerHTML = `<div class="stage"><div class="stage-head">
        <span class="stage-num">Error</span>
        <span class="stage-name">Pipeline failed</span>
        <span class="stage-status fail">Failed</span></div>
        <div class="stage-body">${escapeHtml(data.error)}</div></div>`;
      return;
    }
    if (currentIntakeType === 'sales') {
      renderSaleResult(data);
    } else {
      renderResult(data);
    }
    // Clear the textarea — case has been created, don't let user re-process
    $body.value = '';
    currentIntakeType = 'procurement';
    $processBtn.textContent = 'Process through Hub';
    // Refresh queue counts in the masthead
    const counts = await (await fetch('/api/queue-counts')).json();
    refreshBadges(counts);
  } catch (e) {
    alert('Request failed: ' + e.message);
  } finally {
    $processBtn.disabled = false;
  }
}

function renderSaleResult(data) {
  const decision = data.decision || 'allow';
  const decisionMap = {
    allow: { label: 'Pass-through', cls: 'ok' },
    kyc_required: { label: 'KYC required — sale blocked', cls: 'fail' },
    flag_for_review: { label: 'Flagged for monitoring', cls: 'warn' },
  };
  const d = decisionMap[decision] || { label: decision, cls: '' };
  const customer = data.enrichment?.customer || {};
  const kyc = data.enrichment?.kyc_assessment || {};
  const total = data.enrichment?.total_value_aud || 0;
  const items = data.enrichment?.items || [];
  const workItems = data.work_items || [];

  // Pick the primary actionable item (compliance > human > sap > email)
  const primaryItem = workItems.find(w => w.queue === 'compliance')
                    || workItems.find(w => w.queue === 'human')
                    || workItems.find(w => w.queue === 'sap')
                    || workItems[0]
                    || null;
  const primaryUrl = primaryItem
    ? `/queue/${primaryItem.queue === 'email_draft' ? 'email' : primaryItem.queue}/${primaryItem.item_id}`
    : null;
  const primaryLabel = primaryItem
    ? (primaryItem.queue === 'compliance' ? 'Review compliance'
      : (primaryItem.queue === 'human' ? 'Review & approve'
      : (primaryItem.queue === 'sap' ? 'Open SAP item' : 'Open draft')))
    : null;

  let html = `
    <div class="stage">
      <div class="stage-head">
        <span class="stage-num">Sales pipeline</span>
        <span class="stage-name">Compliance check complete</span>
        <span class="stage-status ${d.cls}">${escapeHtml(d.label)}</span>
      </div>
      <div class="stage-body">
        ${primaryItem ? `
          <a href="${primaryUrl}" class="action-required-banner">
            <span class="action-required-label">${escapeHtml(primaryItem.queue === 'compliance' ? 'Compliance review required' : 'Action required')}</span>
            <span class="action-required-text">${escapeHtml(d.label)} — ${customer.name ? escapeHtml(customer.name) + ' · ' : ''}${fmtMoney(total, 'AUD')}</span>
            <span class="action-required-cta">${escapeHtml(primaryLabel)} →</span>
          </a>` : ''}
        <div class="muted" style="font-size: 0.8rem; margin-bottom: 0.5rem;">
          Case <code>${escapeHtml((data.case_id || '').slice(0,8))}</code>
          · correlation <code>${escapeHtml((data.correlation_id || '').slice(0,8))}</code>
        </div>
        <p>${escapeHtml(data.decision_reason || '')}</p>
        ${customer.customer_id ? `
          <div class="facts" style="margin-top: 0.6rem;">
            <div><div class="fact-key">Customer</div><div class="fact-val">${escapeHtml(customer.name || '—')} (${escapeHtml(customer.customer_id || '—')})</div></div>
            <div><div class="fact-key">Type</div><div class="fact-val">${escapeHtml((customer.customer_type || '—').toUpperCase())}</div></div>
            <div><div class="fact-key">KYC</div><div class="fact-val">${escapeHtml((customer.kyc_status || '—').toUpperCase())}</div></div>
            <div><div class="fact-key">Total</div><div class="fact-val">${fmtMoney(total, 'AUD')}</div></div>
          </div>` : ''}
        ${workItems.length ? `
          <p class="muted" style="margin-top: 0.8rem; font-size: 0.85rem;">
            Spawned work item${workItems.length > 1 ? 's' : ''}:
            ${workItems.map(w => `<a href="/queue/${w.queue === 'email_draft' ? 'email' : w.queue}/${w.item_id}"><code>${escapeHtml(w.queue)}/${escapeHtml(w.kind)}</code></a>`).join(', ')}
          </p>` : ''}
      </div>
    </div>`;
  $pipeline.innerHTML = html;
}

function refreshBadges(counts) {
  // Update queue badges + tile counts in place — no page reload
  // (a reload would destroy the pipeline result the user just generated)
  const queueMap = { sap: 'sap', human: 'human', email_draft: 'email', compliance: 'compliance' };
  for (const [dataKey, navKey] of Object.entries(queueMap)) {
    const pending = counts?.[dataKey]?.pending || 0;
    const completed = counts?.[dataKey]?.completed || 0;
    // Update the nav badge for this queue
    const navLink = document.querySelector(`nav.nav a[href="/queue/${navKey}"]`);
    if (navLink) {
      const existingBadge = navLink.querySelector('.badge');
      if (pending > 0) {
        if (existingBadge) {
          existingBadge.textContent = pending;
        } else {
          const badge = document.createElement('span');
          badge.className = navKey === 'human' ? 'badge amber-badge' : 'badge';
          badge.textContent = pending;
          navLink.appendChild(document.createTextNode(' '));
          navLink.appendChild(badge);
        }
      } else if (existingBadge) {
        existingBadge.remove();
      }
    }
    // Update the inbox queue tile if we're on the inbox
    const tiles = document.querySelectorAll('.queue-tile');
    tiles.forEach(tile => {
      if (tile.getAttribute('href') === `/queue/${navKey}`) {
        const countEl = tile.querySelector('.queue-tile-count');
        const metaEl = tile.querySelector('.queue-tile-meta');
        if (countEl) countEl.textContent = pending;
        if (metaEl) {
          const sentLabel = navKey === 'email' ? 'sent' : 'completed';
          metaEl.textContent = `pending · ${completed} ${sentLabel}`;
        }
      }
    });
  }
}

function renderResult(r) {
  const stages = [];
  const p = r.parsed_email;
  const ev = r.policy_evaluation;
  const enr = r.enrichment || {};

  // Stage 1: Email Agent
  const itemsRows = (p.items || []).map(it => `
    <tr>
      <td>${escapeHtml(it.description)}</td>
      <td>${escapeHtml(it.category)}</td>
      <td class="num">${it.quantity}</td>
      <td class="num">${fmtMoney(it.unit_price, p.currency)}</td>
      <td class="num">${fmtMoney(it.line_total, p.currency)}</td>
      <td>${it.vendor_name ? escapeHtml(it.vendor_name) + (it.vendor_id ? ' · ' + it.vendor_id : ' · unknown') : '—'}</td>
    </tr>`).join('');

  stages.push(`
    <div class="stage">
      <div class="stage-head">
        <span class="stage-num">Stage 01</span>
        <span class="stage-name">Email Agent · extraction</span>
        <span class="stage-status ok">${(p.confidence*100).toFixed(0)}% confident</span>
      </div>
      <div class="stage-body">
        <div class="summary-quote">${escapeHtml(p.raw_summary)}</div>
        <div class="facts">
          <div><div class="fact-key">Intent</div><div class="fact-val">${escapeHtml(p.intent)}</div></div>
          <div><div class="fact-key">Requester</div><div class="fact-val">${escapeHtml(p.requester.name)}</div></div>
          <div><div class="fact-key">Total</div><div class="fact-val amount">${fmtMoney(p.total_amount, p.currency)}</div></div>
          ${p.referenced_po ? `<div><div class="fact-key">Referenced PO</div><div class="fact-val">${escapeHtml(p.referenced_po)}</div></div>` : ''}
          ${p.proposed_new_date ? `<div><div class="fact-key">Proposed date</div><div class="fact-val">${escapeHtml(p.proposed_new_date)}</div></div>` : ''}
          ${p.proposed_new_price ? `<div><div class="fact-key">Proposed price</div><div class="fact-val">${fmtMoney(p.proposed_new_price, p.currency)}</div></div>` : ''}
        </div>
        ${itemsRows ? `<table class="items-table"><thead><tr><th>Item</th><th>Category</th><th class="num">Qty</th><th class="num">Unit</th><th class="num">Line</th><th>Vendor</th></tr></thead><tbody>${itemsRows}</tbody></table>` : ''}
      </div>
    </div>`);

  // Stage 2: SAP Enrichment (if any)
  if ((enr.materials && enr.materials.length) || (enr.purchase_orders && enr.purchase_orders.length)
      || (enr.flags && enr.flags.length) || (enr.not_found && enr.not_found.length)) {
    const matRows = (enr.materials || []).map(m => `
      <tr>
        <td>${escapeHtml(m.material_id)}</td>
        <td>${escapeHtml(m.description)}</td>
        <td class="num">${m.current_year_price ? fmtMoney(m.current_year_price, 'USD') : '—'}</td>
        <td class="num">${m.next_year_price ? fmtMoney(m.next_year_price, 'USD') : '—'}</td>
        <td>${escapeHtml(m.contract_vendor || '—')}</td>
      </tr>`).join('');

    const poRows = (enr.purchase_orders || []).map(po => `
      <tr>
        <td>${escapeHtml(po.po_id)}</td>
        <td>${escapeHtml(po.vendor_name)}</td>
        <td>${escapeHtml(po.status)}</td>
        <td class="num">${fmtMoney(po.total_value, po.currency)}</td>
        <td class="num">${po.line_items.length}</td>
      </tr>`).join('');

    stages.push(`
      <div class="stage">
        <div class="stage-head">
          <span class="stage-num">Stage 02</span>
          <span class="stage-name">SAP Agent · enrichment</span>
          <span class="stage-status ok">${enr.flags.length} flag${enr.flags.length===1?'':'s'}</span>
        </div>
        <div class="stage-body">
          <div class="enrichment">
            <div class="enrichment-title">SAP findings</div>
            <div class="enrichment-summary">${escapeHtml(enr.summary || 'No data gathered')}</div>
            ${matRows ? `<table class="sap-table"><thead><tr><th>Material</th><th>Description</th><th class="num">Current contract</th><th class="num">Next year</th><th>Contract vendor</th></tr></thead><tbody>${matRows}</tbody></table>` : ''}
            ${poRows ? `<table class="sap-table"><thead><tr><th>PO</th><th>Vendor</th><th>Status</th><th class="num">Value</th><th class="num">Lines</th></tr></thead><tbody>${poRows}</tbody></table>` : ''}
            ${enr.flags.length ? `<ul class="enrichment-flags">${enr.flags.map(f => `<li>${escapeHtml(f)}</li>`).join('')}</ul>` : ''}
            ${enr.not_found.length ? `<details style="margin-top:0.6rem;"><summary style="font-family:var(--font-mono);font-size:0.7rem;text-transform:uppercase;letter-spacing:0.13em;color:var(--ink-faint);">${enr.not_found.length} informational note(s)</summary><ul class="enrichment-flags" style="margin-top:0.5rem;">${enr.not_found.map(f => `<li>${escapeHtml(f)}</li>`).join('')}</ul></details>` : ''}
          </div>
        </div>
      </div>`);
  }

  // Stage 2b: Inbox context (if anything was extracted)
  const ec = r.email_context || {};
  if ((ec.extracted_references && ec.extracted_references.length) || (ec.related_emails && ec.related_emails.length) || (ec.flags && ec.flags.length)) {
    const refChips = (ec.extracted_references || []).map(ref => {
      const isUnmatched = (ec.not_found || []).includes(ref);
      return `<code class="ref-chip ${isUnmatched ? 'unmatched' : 'matched'}">${escapeHtml(ref)}</code>`;
    }).join('');
    const relatedHtml = (ec.related_emails || []).map(re => `
      <details class="related-email">
        <summary>
          <span class="re-date">${escapeHtml(re.received_at.slice(0, 10))}</span>
          <span class="re-from">${escapeHtml(re.from_address)}</span>
          <span class="re-subject">${escapeHtml(re.subject)}</span>
          ${re.matched_references.map(ref => `<code class="ref-chip matched">${escapeHtml(ref)}</code>`).join('')}
        </summary>
        <pre class="re-body">${escapeHtml(re.body)}</pre>
      </details>`).join('');

    stages.push(`
      <div class="stage">
        <div class="stage-head">
          <span class="stage-num">Stage 02b</span>
          <span class="stage-name">Inbox Agent · corroboration</span>
          <span class="stage-status ${ec.flags.length ? 'warn' : 'ok'}">${(ec.related_emails || []).length} match${(ec.related_emails || []).length===1?'':'es'}</span>
        </div>
        <div class="stage-body">
          <div class="inbox-context">
            <div class="enrichment-title" style="color: var(--amber);">Inbox findings</div>
            <div class="enrichment-summary">${escapeHtml(ec.summary || '')}</div>
            ${refChips ? `<p class="ref-list"><span class="ref-list-label">Looked for:</span> ${refChips}</p>` : ''}
            ${ec.flags.length ? `<ul class="enrichment-flags">${ec.flags.map(f => `<li>${escapeHtml(f)}</li>`).join('')}</ul>` : ''}
            ${relatedHtml ? `<div class="related-emails">${relatedHtml}</div>` : ''}
          </div>
        </div>
      </div>`);
  }

  // Stage 3: Policy
  const ruleStatus = ev.decision === 'auto_approve' ? 'ok' : (ev.decision === 'reject' ? 'fail' : 'warn');
  const ruleHtml = (ev.matched_rules || []).map(rm => `
    <li class="rule-item">
      <span class="rule-severity ${rm.severity}">${rm.severity}</span>
      <div class="rule-content">
        <span class="rule-name">${escapeHtml(rm.name)}</span>
        <span class="rule-msg">${escapeHtml(rm.message)}</span>
      </div>
      <span class="rule-source">${rm.source === 'sap_enrichment' ? 'SAP' : (rm.source === 'email_context' ? 'Inbox' : 'Rule')}</span>
    </li>`).join('');

  stages.push(`
    <div class="stage">
      <div class="stage-head">
        <span class="stage-num">Stage ${enr.materials || enr.purchase_orders ? '03' : '02'}</span>
        <span class="stage-name">Policy Engine · adjudication</span>
        <span class="stage-status ${ruleStatus}">${escapeHtml(ev.decision.replace(/_/g,' '))}</span>
      </div>
      <div class="stage-body">
        <p class="muted" style="margin:0 0 0.4rem;">${escapeHtml(ev.reasoning)}</p>
        ${ruleHtml ? `<ul class="rule-list">${ruleHtml}</ul>` : '<p class="muted">No rules matched.</p>'}
      </div>
    </div>`);

  // Stage 4: Spawned work items
  const wis = r.work_items || [];

  // Find the actionable item (human review takes priority over email draft)
  // and surface it as a prominent CTA so the user can act in one click.
  const primaryItem = wis.find(w => w.queue === 'human')
                    || wis.find(w => w.queue === 'sap')
                    || wis.find(w => w.queue === 'compliance')
                    || null;

  const spawnedCards = wis.map(w => {
    const isPrimary = w === primaryItem;
    const queueLabel = w.queue === 'email_draft' ? 'Email Drafts'
                     : (w.queue === 'sap' ? 'SAP Queue'
                     : (w.queue === 'compliance' ? 'Compliance Queue' : 'Human Queue'));
    const queueUrl = w.queue === 'email_draft' ? 'email' : w.queue;
    const summary = summariseWorkItem(w);
    const ctaLabel = w.queue === 'human' ? 'Review & approve →'
                   : (w.queue === 'compliance' ? 'Review compliance →'
                   : (w.queue === 'sap' ? 'Open SAP item →' : 'Open draft →'));
    return `
      <div class="spawned-item ${isPrimary ? 'spawned-item-primary' : ''}">
        <div class="qkind">${escapeHtml(queueLabel)}</div>
        <div class="qsummary">${escapeHtml(summary)}</div>
        <a href="/queue/${queueUrl}/${w.item_id}" class="${isPrimary ? 'spawned-cta-primary' : 'spawned-cta'}">${escapeHtml(ctaLabel)}</a>
      </div>`;
  }).join('');

  // Action-required banner at top of stage if a human review or compliance item exists
  const needsAction = primaryItem && (primaryItem.queue === 'human' || primaryItem.queue === 'compliance');
  const actionBanner = needsAction
    ? `<a href="/queue/${primaryItem.queue}/${primaryItem.item_id}" class="action-required-banner">
         <span class="action-required-label">Action required</span>
         <span class="action-required-text">${escapeHtml(summariseWorkItem(primaryItem))}</span>
         <span class="action-required-cta">${escapeHtml(primaryItem.queue === 'human' ? 'Review & approve' : 'Review compliance')} →</span>
       </a>`
    : '';

  stages.push(`
    <div class="stage">
      <div class="stage-head">
        <span class="stage-num">Stage ${enr.materials || enr.purchase_orders ? '04' : '03'}</span>
        <span class="stage-name">Hub · routing</span>
        <span class="stage-status ${wis.length ? 'ok' : 'warn'}">${wis.length} item${wis.length===1?'':'s'} spawned</span>
      </div>
      <div class="stage-body">
        ${actionBanner}
        <p class="muted" style="margin:0 0 0.6rem;">${escapeHtml(r.summary)}</p>
        <p class="muted" style="margin:0 0 0.6rem;">Case: <a href="/case/${r.case_id}" style="font-family:var(--font-mono);font-size:0.8rem;">${escapeHtml(r.case_id.slice(0,8))}</a></p>
        ${wis.length ? `<div class="spawned-items">${spawnedCards}</div>` : ''}
      </div>
    </div>`);

  $pipeline.innerHTML = stages.join('');
}

function summariseWorkItem(w) {
  if (w.kind.startsWith('sap.write.create_pr')) {
    return `Create PR with ${(w.payload.items || []).length} item(s)`;
  }
  if (w.kind === 'sap.write.update_po_date') {
    return `Update PO ${w.payload.po_id} delivery to ${w.payload.new_date}`;
  }
  if (w.kind === 'sap.write.update_material_price') {
    return `Update price for ${w.payload.material_id} to ${w.payload.new_price}`;
  }
  if (w.kind === 'human.review') {
    const brief = w.payload.brief || {};
    return brief.headline || 'Human review needed';
  }
  if (w.kind.startsWith('email.draft')) {
    const draft = w.payload.drafted_email || {};
    return `Draft to ${draft.to || '—'}: ${draft.subject || ''}`;
  }
  return w.kind;
}
