function toast(message, type='success'){
  const zone=document.getElementById('toast-zone'); if(!zone) return;
  const el=document.createElement('div');
  el.className=`toast ${type}`;
  el.textContent=message;
  el.style.opacity='0';
  el.style.transform='translate3d(0, 10px, 0)';
  el.style.transition='opacity 0.35s cubic-bezier(0.22, 1, 0.36, 1), transform 0.35s cubic-bezier(0.22, 1, 0.36, 1)';
  zone.appendChild(el);
  requestAnimationFrame(()=>{
    el.style.opacity='1';
    el.style.transform='translate3d(0, 0, 0)';
  });
  setTimeout(()=>{
    el.style.opacity='0';
    el.style.transform='translate3d(0, 8px, 0)';
  }, 2800);
  setTimeout(()=>el.remove(), 3300);
}

const csrfToken=document.querySelector('meta[name="csrf-token"]')?.content || '';
document.addEventListener('DOMContentLoaded',()=>{
  const permissionBoxes=[...document.querySelectorAll('.approval-permissions input[name="permissions"]')];
  const permissionSummary=document.querySelector('[data-permission-summary]');
  const updatePermissionSummary=()=>{
    if(!permissionSummary) return;
    const count=permissionBoxes.filter(box=>box.checked).length;
    permissionSummary.textContent=count ? `${count} permission${count===1?'':'s'} selected` : 'Select permissions to continue';
  };
  permissionBoxes.forEach(box=>box.addEventListener('change',updatePermissionSummary));
  document.querySelector('[data-select-permissions]')?.addEventListener('click',()=>{
    permissionBoxes.forEach(box=>{box.checked=['Login Code','Verification Code','Verify Email'].includes(box.value);});
    updatePermissionSummary();
  });
  window.confirmVerificationCodeAccess = function(targetName = 'this user') {
    const modal = document.getElementById('verification-permission-modal');
    if (!modal) return Promise.resolve(true);

    const targetBox = document.getElementById('verification-modal-target-name');
    if (targetBox) {
      targetBox.textContent = targetName;
    }

    return new Promise((resolve) => {
      let resolved = false;

      const proceedBtn = modal.querySelector('[data-proceed-verification]');
      const closeBtns = modal.querySelectorAll('[data-close-verification-modal]');

      const cleanup = () => {
        modal.classList.remove('open');
        modal.setAttribute('aria-hidden', 'true');
        document.body.classList.remove('modal-open');
        modal.removeEventListener('click', onBackdropClick);
        document.removeEventListener('keydown', onKeyDown);
        if (proceedBtn) proceedBtn.removeEventListener('click', onProceed);
        closeBtns.forEach(btn => btn.removeEventListener('click', onClose));
      };

      const done = (result) => {
        if (resolved) return;
        resolved = true;
        cleanup();
        resolve(result);
      };

      const onProceed = () => done(true);
      const onClose = () => done(false);
      const onBackdropClick = (e) => { if (e.target === modal) done(false); };
      const onKeyDown = (e) => {
        if (e.key === 'Escape') {
          e.preventDefault();
          done(false);
        }
      };

      if (proceedBtn) proceedBtn.addEventListener('click', onProceed);
      closeBtns.forEach(btn => btn.addEventListener('click', onClose));
      modal.addEventListener('click', onBackdropClick);
      document.addEventListener('keydown', onKeyDown);

      modal.classList.add('open');
      modal.setAttribute('aria-hidden', 'false');
      document.body.classList.add('modal-open');
      proceedBtn?.focus();
    });
  };

  const verificationForm = document.querySelector('.approval-form');

  document.querySelectorAll('form[method="post"], form[method="POST"]').forEach(form=>{
    if(!form.querySelector('input[name="_csrf_token"]')){
      const input=document.createElement('input'); input.type='hidden'; input.name='_csrf_token'; input.value=csrfToken; form.appendChild(input);
    }
    form.addEventListener('submit',(event)=>{
      if(form===verificationForm && !form.dataset.confirmed && permissionBoxes.some(box=>box.checked && box.value==='Verification Code')){
        event.preventDefault();
        const userInput = form.querySelector('input[name="username"]')?.value || 'Pending Account';
        confirmVerificationCodeAccess(userInput).then(ok => {
          if (ok) {
            form.dataset.confirmed = 'true';
            form.requestSubmit();
          }
        });
        return;
      }
      const submit=form.querySelector('button[type="submit"],button:not([type])');
      if(submit){submit.dataset.originalText=submit.textContent;submit.textContent='Working…';submit.disabled=true;}
    });
  });
  const selectAll=document.getElementById('select-all-emails');
  const selects=[...document.querySelectorAll('.email-select')];
  const countLabel=document.querySelector('.bulk-toolbar .muted');
  const updateSelection=()=>{
    const count=selects.filter(item=>item.checked).length;
    if(countLabel) countLabel.textContent=count ? `${count} email${count===1?'':'s'} selected.` : 'Select emails from the table below.';
    if(selectAll) selectAll.checked=selects.length>0 && count===selects.length;
  };
  selectAll?.addEventListener('change',()=>{selects.forEach(item=>item.checked=selectAll.checked);updateSelection();});
  selects.forEach(item=>item.addEventListener('change',updateSelection));
});

function prependActivity(payload){
  const feed=document.getElementById('live-feed'); if(!feed) return;
  const el=document.createElement('div'); el.className='activity-item';
  const time=(payload.created_at||'').slice(11,19);
  el.innerHTML=`<span>${time}</span>${payload.message}`;
  feed.prepend(el);
  while(feed.children.length>20){feed.lastElementChild.remove();}
}

async function refreshStats(){
  if(!window.enableDashboardRefresh) return;
  try{
    const res=await fetch('/api/dashboard/stats'); if(!res.ok) return;
    const data=await res.json();
    document.querySelectorAll('[data-stat]').forEach(el=>{const k=el.dataset.stat;if(k in data) el.textContent=data[k];});
    if(data.recent_events && data.recent_events.length){
      const feed=document.getElementById('live-feed');
      if(feed && data.recent_events.length > 0){
        feed.innerHTML = data.recent_events.map(e => `
          <div class="activity-item"><span>${(e.created_at||'').slice(11,19) || e.created_at}</span>${escapeHtml(e.message)}</div>
        `).join('');
      }
    }
    if(data.recent_searches && data.recent_searches.length){
      const tbody=document.getElementById('dashboard-recent-searches');
      if(tbody && data.recent_searches.length > 0){
        tbody.innerHTML = data.recent_searches.map(s => `
          <tr>
            <td><strong>${escapeHtml(s.display_name)}</strong><br><small class="muted">@${escapeHtml(s.username || 'web')}</small></td>
            <td><code>${escapeHtml(s.email)}</code></td>
            <td><span class="category-pill">${escapeHtml(s.category)}</span></td>
            <td><span class="badge ${escapeHtml(s.status)}">${escapeHtml(s.status)}</span></td>
            <td>${parseFloat(s.fetch_time || 0).toFixed(2)}s</td>
            <td>${escapeHtml(s.created_at)}</td>
          </tr>
        `).join('');
      }
    }
  }catch(e){}
}

const searchForm=document.getElementById('search-form');
if(searchForm){
  searchForm.addEventListener('submit', async (e)=>{
    e.preventDefault();
    const submit=searchForm.querySelector('button[type="submit"],button:not([type])');
    const originalSubmitText=submit?.dataset.originalText || submit?.textContent || 'Execute Search';
    const scanner=document.getElementById('scanner');
    const results=document.getElementById('results');
    scanner?.classList.remove('hidden');
    results.innerHTML='';
    const fd=new FormData(searchForm);
    const payload={category:fd.get('category'), emails:fd.get('emails')};
    try{
      const res=await fetch('/api/search',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':csrfToken},body:JSON.stringify(payload)});
      const contentType=res.headers.get('content-type') || '';
      const data=contentType.includes('application/json')
        ? await res.json()
        : {ok:false,error:res.status===401 ? 'Please log in again.' : `Server returned ${res.status}.`};
      if(!res.ok || !data.ok){toast(data.error || 'Search failed','error'); return;}
      if(data.denied && data.denied.length){toast(`${data.denied.length} email(s) denied/not assigned`,'error');}
      for(const item of data.results){
        const card=document.createElement('article');
        card.className=`result-card ${item.status}`;
        const firstItem=(item.items && item.items[0]) ? item.items[0] : '';
        card.innerHTML=`
          <div class="panel-head"><h2>${item.status==='found'?'✅':item.status==='not_found'?'⚠️':'❌'} ${item.email}</h2><span class="badge ${item.status}">${item.status}</span></div>
          <pre>${escapeHtml(item.result)}</pre>
          <div class="actions">
            <button class="btn btn-small" data-copy="${escapeAttr(firstItem || item.result)}">Copy</button>
            ${firstItem && firstItem.startsWith('http') ? `<a class="btn btn-small btn-primary" href="${escapeAttr(firstItem)}" target="_blank" rel="noopener">Open Link</a>`:''}
            <span class="muted">${item.fetch_time}s</span>
          </div>`;
        results.appendChild(card);
      }
      toast('Search completed','success');
    }catch(err){toast('Search error: '+err.message,'error')}
    finally{
      scanner?.classList.add('hidden');
      if(submit){
        submit.textContent=originalSubmitText;
        submit.disabled=false;
        delete submit.dataset.originalText;
      }
      refreshStats();
    }
  });
}

document.addEventListener('click', async (e)=>{
  const btn=e.target.closest('[data-copy]');
  if(btn){ await navigator.clipboard.writeText(btn.dataset.copy || ''); toast('Copied'); }
});

function escapeHtml(str){return String(str||'').replace(/[&<>"]/g, s=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[s]));}
function escapeAttr(str){return escapeHtml(str).replace(/'/g,'&#39;')}

document.querySelectorAll('.perm-toggle').forEach(t=>{
  t.addEventListener('change', async ()=>{
    const enabling=t.checked;
    let confirmDanger=false;
    if(t.dataset.key === 'Verification Code' && enabling){
      const nameEl = document.querySelector('.page-head h1 span.muted') || document.querySelector('.page-head h1');
      const targetUser = nameEl ? nameEl.textContent.trim() : (t.dataset.user || 'this user');
      const ok = await (window.confirmVerificationCodeAccess ? window.confirmVerificationCodeAccess(targetUser) : Promise.resolve(true));
      if(!ok){ t.checked=false; return; }
      confirmDanger=true;
    }
    const body=new URLSearchParams();
    body.append('permission_key',t.dataset.key);
    body.append('enabled',enabling?'1':'0');
    if(confirmDanger) body.append('confirm_danger','1');
    const res=await fetch('/users/'+encodeURIComponent(t.dataset.user)+'/permission',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded','X-CSRF-Token':csrfToken},body});
    if(res.ok){
      toast('Permission updated');
    }else{
      let data={};
      try{data=await res.json()}catch(e){}
      toast(data.error || 'Permission update failed','error');
      t.checked=!t.checked;
    }
  });
});

setInterval(refreshStats, 10000);

document.addEventListener('change', (e)=>{
  if(e.target && e.target.id === 'select-all-emails'){
    document.querySelectorAll('.email-select').forEach(cb=>{cb.checked=e.target.checked;});
  }
});

// API guide: copy buttons and language tabs
async function copyText(text, button){
  try{
    await navigator.clipboard.writeText(text);
    const original=button?.innerHTML;
    if(button){
      button.innerHTML='Copied ✓';
      setTimeout(()=>{button.innerHTML=original;},1600);
    }
    if(typeof toast === 'function') toast('Copied to clipboard');
  }catch(e){
    if(typeof toast === 'function') toast('Copy failed — please copy it manually','error');
  }
}

document.querySelectorAll('[data-copy-text]').forEach(button=>{
  button.addEventListener('click',()=>copyText(button.dataset.copyText || '',button));
});
document.querySelectorAll('[data-copy-target]').forEach(button=>{
  button.addEventListener('click',()=>{
    const target=document.getElementById(button.dataset.copyTarget);
    copyText(target?.innerText || '',button);
  });
});
document.querySelectorAll('[data-code-tab]').forEach(tab=>{
  tab.addEventListener('click',()=>{
    const name=tab.dataset.codeTab;
    document.querySelectorAll('[data-code-tab]').forEach(item=>item.classList.toggle('active',item===tab));
    document.querySelectorAll('[data-code-pane]').forEach(pane=>pane.classList.toggle('active',pane.dataset.codePane===name));
    const copyButton=document.querySelector('[data-copy-target]');
    const activePane=document.querySelector(`[data-code-pane="${name}"]`);
    if(copyButton && activePane) copyButton.dataset.copyTarget=activePane.id || '';
  });
});

// Responsive mobile menu
const menuBtn=document.querySelector('.mobile-menu-btn');
const sidebar=document.querySelector('.sidebar');
const sidebarBackdrop=document.querySelector('.sidebar-backdrop');
function setMenu(open){
  if(!sidebar) return;
  sidebar.classList.toggle('open',open);
  sidebarBackdrop?.classList.toggle('open',open);
  document.body.classList.toggle('menu-open',open);
  menuBtn?.setAttribute('aria-expanded',open?'true':'false');
  if(menuBtn) menuBtn.textContent=open?'×':'☰';
}
menuBtn?.addEventListener('click',()=>setMenu(!sidebar?.classList.contains('open')));
sidebarBackdrop?.addEventListener('click',()=>setMenu(false));
document.querySelectorAll('.sidebar .nav-link,.sidebar .logout').forEach(a=>a.addEventListener('click',()=>setMenu(false)));
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && sidebar?.classList.contains('open')) {
    setMenu(false);
  }
});

// User expiry calendar: click any date and inspect emails for that date
const calendarModal=document.getElementById('calendar-modal');
const calendarTitle=document.getElementById('calendar-modal-title');
const calendarBody=document.getElementById('calendar-modal-body');
function openCalendarModal(date,mails){
  if(!calendarModal || !calendarTitle || !calendarBody) return;
  calendarTitle.textContent=date;
  if(!Array.isArray(mails) || mails.length===0){
    calendarBody.innerHTML='<div class="empty-state">No email is expiring on this date.</div>';
  }else{
    calendarBody.innerHTML=mails.map(mail=>`
      <div class="modal-mail">
        <code>${escapeHtml(mail.email)}</code>
        <span class="badge ${mail.status==='Expired'?'expired':'active'}">${escapeHtml(mail.status)}</span>
      </div>`).join('');
  }
  calendarModal.classList.add('open');
  calendarModal.setAttribute('aria-hidden','false');
}
function closeCalendarModal(){
  calendarModal?.classList.remove('open');
  calendarModal?.setAttribute('aria-hidden','true');
}
document.querySelectorAll('.calendar-day-btn').forEach(btn=>{
  btn.addEventListener('click',()=>{
    let mails=[];
    try{mails=JSON.parse(btn.dataset.mails||'[]')}catch(e){mails=[]}
    openCalendarModal(btn.dataset.date || 'Selected date',mails);
  });
});
document.querySelector('[data-close-calendar]')?.addEventListener('click',closeCalendarModal);
calendarModal?.addEventListener('click',(e)=>{if(e.target===calendarModal) closeCalendarModal();});
document.addEventListener('keydown',(e)=>{if(e.key==='Escape') {closeCalendarModal(); setMenu(false);}});

// Tap/click safety: never let the mobile backdrop trap the page.
document.addEventListener('DOMContentLoaded', () => {
  // Clear stale menu state after browser bfcache/refresh quirks.
  if (document.body.classList.contains('menu-open') && !document.querySelector('.sidebar.open')) {
    document.body.classList.remove('menu-open');
  }
});

// Password visibility toggle handler
document.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-password-toggle]');
  if (!btn) return;
  const wrap = btn.closest('.password-wrap');
  if (!wrap) return;
  const input = wrap.querySelector('input');
  if (!input) return;

  const isPassword = input.type === 'password';
  input.type = isPassword ? 'text' : 'password';

  const eyeOpen = btn.querySelector('.eye-open');
  const eyeClosed = btn.querySelector('.eye-closed');
  if (eyeOpen && eyeClosed) {
    eyeOpen.style.display = isPassword ? 'none' : 'block';
    eyeClosed.style.display = isPassword ? 'block' : 'none';
  }
  btn.setAttribute('aria-label', isPassword ? 'Hide password' : 'Show password');
});

// Quick Expiry Presets (+30d, +60d, +90d)
document.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-quick-days]');
  if (!btn) return;
  const days = parseInt(btn.dataset.quickDays, 10);
  if (isNaN(days)) return;
  const targetSelector = btn.dataset.targetInput;
  const input = targetSelector ? document.querySelector(targetSelector) : btn.closest('label')?.querySelector('input[type="date"]');
  if (!input) return;

  const targetDate = new Date();
  targetDate.setDate(targetDate.getDate() + days);
  const yyyy = targetDate.getFullYear();
  const mm = String(targetDate.getMonth() + 1).padStart(2, '0');
  const dd = String(targetDate.getDate()).padStart(2, '0');
  input.value = `${yyyy}-${mm}-${dd}`;
  input.dispatchEvent(new Event('change', { bubbles: true }));
  toast(`Expiry set to +${days} days (${input.value})`, 'success');
});

// ==========================================================================
// INTERACTIVE DASHBOARD DRILL-DOWN DRAWER & SYSTEM MODALS
// ==========================================================================
document.addEventListener('DOMContentLoaded', () => {
  const drawer = document.getElementById('drilldown-drawer');
  const backdrop = document.getElementById('drilldown-backdrop');
  if (!drawer || !backdrop) return;

  const titleEl = document.getElementById('drilldown-title');
  const subtitleEl = document.getElementById('drilldown-subtitle');
  const countEl = document.getElementById('drilldown-count');
  const bodyEl = document.getElementById('drilldown-body');
  const fullLinkEl = document.getElementById('drilldown-full-page-btn');
  const searchInput = document.getElementById('drilldown-search-input');
  const searchClearBtn = document.getElementById('drilldown-search-clear');
  const closeBtn = document.getElementById('drilldown-close-btn');

  let currentData = null;
  let currentFilter = '';
  let searchFocusTimeout = null;

  function openDrawer() {
    // Blur any active element (like the clicked card) to avoid outline retention or viewport jumps
    if (document.activeElement && typeof document.activeElement.blur === 'function') {
      try { document.activeElement.blur(); } catch (e) {}
    }

    drawer.classList.add('open');
    drawer.setAttribute('aria-hidden', 'false');
    backdrop.classList.add('open');
    backdrop.setAttribute('aria-hidden', 'false');
    document.body.classList.add('drawer-open');
    document.body.classList.add('modal-open');

    // CRITICAL: NEVER call searchInput.focus() immediately while the drawer is offscreen!
    // In Chromium and modern browsers, calling .focus() on an element translated offscreen
    // causes the browser to forcefully auto-scroll window.scrollLeft to bring it into view,
    // which produces a violent horizontal screen jerk ("earthquake").
    // We only focus with { preventScroll: true } strictly AFTER the entrance transition finishes.
    if (searchFocusTimeout) clearTimeout(searchFocusTimeout);
    searchFocusTimeout = setTimeout(() => {
      if (drawer.classList.contains('open') && searchInput) {
        try {
          searchInput.focus({ preventScroll: true });
        } catch (e) {
          // If preventScroll is unsupported, do not force scroll
        }
      }
    }, 450);
  }

  function closeDrawer() {
    if (searchFocusTimeout) {
      clearTimeout(searchFocusTimeout);
      searchFocusTimeout = null;
    }

    // Unfocus anything inside drawer so browser doesn't try to track offscreen element
    if (document.activeElement && drawer.contains(document.activeElement)) {
      try { document.activeElement.blur(); } catch (e) {}
    }

    drawer.classList.remove('open');
    drawer.setAttribute('aria-hidden', 'true');
    backdrop.classList.remove('open');
    backdrop.setAttribute('aria-hidden', 'true');
    document.body.classList.remove('drawer-open');
    document.body.classList.remove('modal-open');

    if (searchInput) {
      searchInput.value = '';
      currentFilter = '';
      if (searchClearBtn) searchClearBtn.style.display = 'none';
    }
  }

  closeBtn?.addEventListener('click', closeDrawer);
  backdrop?.addEventListener('click', closeDrawer);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && drawer.classList.contains('open')) {
      closeDrawer();
    }
  });

  async function loadDrilldown(metricType, fallbackHref) {
    openDrawer();
    bodyEl.innerHTML = '<div class="drilldown-loading"><span class="scanner-dot"></span> Loading live data...</div>';
    titleEl.textContent = 'Loading...';
    countEl.textContent = '...';
    if (fullLinkEl && fallbackHref) fullLinkEl.href = fallbackHref;

    try {
      const res = await fetch(`/api/dashboard/details?type=${encodeURIComponent(metricType)}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      currentData = await res.json();
      titleEl.textContent = currentData.title || 'Details';
      countEl.textContent = currentData.count || (currentData.items ? currentData.items.length : 0);
      if (fullLinkEl && currentData.full_url) {
        fullLinkEl.href = currentData.full_url;
      }
      renderItems();
    } catch (err) {
      bodyEl.innerHTML = `<div class="empty-state" style="padding:2rem;text-align:center;color:#ef4444;">Failed to load data: ${escapeHtml(err.message)}</div>`;
    }
  }

  function renderItems() {
    if (!currentData || !currentData.items) return;
    const items = currentData.items;
    const filter = (currentFilter || '').toLowerCase().trim();

    const filtered = items.filter(item => {
      if (!filter) return true;
      const haystack = [
        item.email, item.username, item.full_name, item.display_name,
        item.role, item.status, item.category, item.web_id, item.id
      ].filter(Boolean).join(' ').toLowerCase();
      return haystack.includes(filter);
    });

    countEl.textContent = filtered.length;

    if (filtered.length === 0) {
      bodyEl.innerHTML = '<div class="empty-state" style="padding: 3rem 1rem; text-align: center; color: #94a3b8;">No matching records found.</div>';
      return;
    }

    if (currentData.data_type === 'users') {
      bodyEl.innerHTML = filtered.map(u => `
        <div class="drilldown-item-card" id="user-card-${escapeAttr(u.id)}">
          <div class="drilldown-item-main">
            <div class="drilldown-item-title">
              <span>👤 ${escapeHtml(u.full_name || u.username)}</span>
              <span class="badge ${u.status === 'approved' ? 'active' : 'warn'}">${escapeHtml(u.status)}</span>
            </div>
            <div class="drilldown-item-meta">
              <span>@${escapeHtml(u.username)}</span>
              ${u.web_id ? `<span>• Web ID: <code>${escapeHtml(u.web_id)}</code></span>` : ''}
              ${u.telegram_id ? `<span>• TG: <code>${escapeHtml(u.telegram_id)}</code></span>` : ''}
              <span>• Role: <strong>${escapeHtml(u.role)}</strong></span>
              <span>• Emails: <strong>${u.email_count}</strong></span>
            </div>
          </div>
          <div class="drilldown-actions">
            ${u.can_quick_approve ? `
              <button type="button" class="btn-quick-approve" data-quick-approve="${escapeAttr(u.id)}">✓ Quick Approve</button>
            ` : ''}
            <a class="btn btn-small" href="${escapeAttr(u.manage_url)}">Manage →</a>
          </div>
        </div>
      `).join('');
    } else if (currentData.data_type === 'emails') {
      bodyEl.innerHTML = filtered.map(m => `
        <div class="drilldown-item-card" id="email-card-${escapeAttr(m.assignment_id)}">
          <div class="drilldown-item-main">
            <div class="drilldown-item-title">
              <code>${escapeHtml(m.email)}</code>
              <span class="badge ${m.status === 'expired' ? 'expired' : 'active'}" data-email-badge="${escapeAttr(m.assignment_id)}">${escapeHtml(m.status)}</span>
            </div>
            <div class="drilldown-item-meta">
              <span>User: <a href="${escapeAttr(m.user_url)}" style="color: #38bdf8; text-decoration: underline;">@${escapeHtml(m.username)}</a> (${escapeHtml(m.full_name)})</span>
              <span>• Expiry: <strong data-email-expiry="${escapeAttr(m.assignment_id)}">${escapeHtml(m.expiry_date || 'N/A')}</strong></span>
            </div>
          </div>
          <div class="drilldown-actions">
            ${m.can_quick_renew ? `
              <button type="button" class="btn-quick-renew" data-quick-renew="${escapeAttr(m.assignment_id)}">⟳ +30d Renew</button>
            ` : ''}
          </div>
        </div>
      `).join('');
    } else if (currentData.data_type === 'searches') {
      bodyEl.innerHTML = filtered.map(s => `
        <div class="drilldown-item-card">
          <div class="drilldown-item-main">
            <div class="drilldown-item-title">
              <code>${escapeHtml(s.email)}</code>
              <span class="category-pill">${escapeHtml(s.category)}</span>
            </div>
            <div class="drilldown-item-meta">
              <span>User: <strong>${escapeHtml(s.display_name)}</strong></span>
              <span>• Latency: ${escapeHtml(s.fetch_time)}</span>
              <span>• Time: ${escapeHtml(s.created_at)}</span>
            </div>
          </div>
        </div>
      `).join('');
    }
  }

  // Real-time search in drawer
  searchInput?.addEventListener('input', (e) => {
    currentFilter = e.target.value;
    if (searchClearBtn) searchClearBtn.style.display = currentFilter ? 'block' : 'none';
    renderItems();
  });

  searchClearBtn?.addEventListener('click', () => {
    if (searchInput) searchInput.value = '';
    currentFilter = '';
    searchClearBtn.style.display = 'none';
    renderItems();
    searchInput?.focus();
  });

  // Click on any .clickable-card opens the drawer
  document.querySelectorAll('.stat-card.clickable-card').forEach(card => {
    card.addEventListener('click', (e) => {
      e.preventDefault();
      const metric = card.dataset.metric;
      const href = card.dataset.href;
      if (metric) loadDrilldown(metric, href);
    });
    card.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        const metric = card.dataset.metric;
        const href = card.dataset.href;
        if (metric) loadDrilldown(metric, href);
      }
    });
  });

  // Quick action delegator for buttons in drawer
  drawer.addEventListener('click', async (e) => {
    // Quick Renew
    const renewBtn = e.target.closest('[data-quick-renew]');
    if (renewBtn) {
      const assignmentId = renewBtn.dataset.quickRenew;
      const originalText = renewBtn.textContent;
      renewBtn.disabled = true;
      renewBtn.textContent = 'Renewing...';
      try {
        const res = await fetch('/api/dashboard/quick-renew', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken },
          body: JSON.stringify({ assignment_id: assignmentId })
        });
        const data = await res.json();
        if (data.ok) {
          toast(data.message || 'Email renewed successfully!', 'success');
          const badge = drawer.querySelector(`[data-email-badge="${CSS.escape(assignmentId)}"]`);
          const expiryEl = drawer.querySelector(`[data-email-expiry="${CSS.escape(assignmentId)}"]`);
          if (badge) {
            badge.className = 'badge active';
            badge.textContent = 'active';
          }
          if (expiryEl && data.new_expiry) {
            expiryEl.textContent = data.new_expiry;
          }
          renewBtn.textContent = '✓ Renewed';
          renewBtn.style.background = 'rgba(34, 197, 94, 0.4)';
          refreshStats();
        } else {
          toast(data.error || 'Failed to renew email', 'error');
          renewBtn.disabled = false;
          renewBtn.textContent = originalText;
        }
      } catch (err) {
        toast(`Error: ${err.message}`, 'error');
        renewBtn.disabled = false;
        renewBtn.textContent = originalText;
      }
      return;
    }

    // Quick Approve
    const approveBtn = e.target.closest('[data-quick-approve]');
    if (approveBtn) {
      const userId = approveBtn.dataset.quickApprove;
      const originalText = approveBtn.textContent;
      approveBtn.disabled = true;
      approveBtn.textContent = 'Approving...';
      try {
        const res = await fetch('/api/dashboard/quick-approve', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken },
          body: JSON.stringify({ user_id: userId })
        });
        const data = await res.json();
        if (data.ok) {
          toast(data.message || 'User approved!', 'success');
          approveBtn.textContent = '✓ Approved';
          approveBtn.style.background = 'rgba(56, 189, 248, 0.4)';
          refreshStats();
        } else {
          toast(data.error || 'Approval failed', 'error');
          approveBtn.disabled = false;
          approveBtn.textContent = originalText;
        }
      } catch (err) {
        toast(`Error: ${err.message}`, 'error');
        approveBtn.disabled = false;
        approveBtn.textContent = originalText;
      }
      return;
    }
  });

  // IMAP Diagnostic Modal Handlers
  const imapTrigger = document.getElementById('btn-open-imap-diag');
  const imapModal = document.getElementById('imap-modal');
  const imapClose = document.getElementById('imap-modal-close');
  const imapOk = document.getElementById('imap-modal-ok');

  function openImapModal() {
    if (!imapModal) return;
    imapModal.classList.add('open');
    imapModal.setAttribute('aria-hidden', 'false');
    document.body.classList.add('modal-open');
  }

  function closeImapModal() {
    if (!imapModal) return;
    imapModal.classList.remove('open');
    imapModal.setAttribute('aria-hidden', 'true');
    document.body.classList.remove('modal-open');
  }

  imapTrigger?.addEventListener('click', openImapModal);
  imapTrigger?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      openImapModal();
    }
  });
  imapClose?.addEventListener('click', closeImapModal);
  imapOk?.addEventListener('click', closeImapModal);
  imapModal?.addEventListener('click', (e) => {
    if (e.target === imapModal) closeImapModal();
  });
});

