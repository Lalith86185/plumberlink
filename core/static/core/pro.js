// NammaWork Pro app — screens over API v1. The API enforces that a
// professional only ever sees and updates their own bookings.
const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let filterStatus = '', me = null;

function show(view) {
  document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
  $('#view-' + view).classList.add('active');
  document.querySelectorAll('nav.bottom button').forEach(b =>
    b.classList.toggle('active', b.dataset.go === view));
  window.scrollTo(0, 0);
}
document.querySelectorAll('[data-go]').forEach(b =>
  b.addEventListener('click', () => show(b.dataset.go)));

function msg(text, ok) {
  const m = $('#msg'); m.textContent = text;
  m.className = 'msg ' + (ok ? 'ok' : 'error');
  if (ok) setTimeout(() => m.className = 'msg', 5000);
}
async function api(path, opts) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 60000); // Render wake-up
  let r;
  try { r = await fetch(path, {...(opts || {}), signal: ctrl.signal}); }
  catch (e) {
    if (e.name === 'AbortError') throw new Error('Server is taking too long. Please tap again.');
    throw e;
  } finally { clearTimeout(timer); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || 'Something went wrong. Try again.');
  return data;
}
const post = (path, body) => api(path, {method: 'POST',
  headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body || {})});

// Next action button(s) for each booking status.
const ACTIONS = {
  requested: [['accepted', '✅ Accept job'], ['rejected', 'Reject']],
  accepted: [['on_the_way', '🚗 I am on the way']],
  on_the_way: [['in_progress', '🔧 Start service']],
  in_progress: [['completed', '✔ Complete job']],
};
const LABEL = {requested: 'New request', accepted: 'Accepted',
  on_the_way: 'On the way', in_progress: 'Service started',
  completed: 'Completed', rejected: 'Rejected', cancelled: 'Cancelled'};

async function loadJobs() {
  $('#jobs').innerHTML = '<div class="skeleton"><div class="sk w40"></div><div class="sk w70"></div></div>'.repeat(2);
  try {
    const all = await api('/api/v1/provider/bookings/?page_size=50');
    const count = s => all.results.filter(b => b.status === s).length;
    $('#stat-new').textContent = count('requested');
    $('#stat-active').textContent =
      count('accepted') + count('on_the_way') + count('in_progress');
    $('#stat-done').textContent = count('completed');
    const list = filterStatus
      ? all.results.filter(b => b.status === filterStatus) : all.results;
    $('#jobs').innerHTML = list.length ? list.map(b => `
      <div class="card jobcard ${esc(b.status)}">
        <h3>${esc(b.service || 'Service job')}</h3>
        <div class="muted">${esc(b.ref_code)} · ${esc(b.locality || 'Bengaluru')}
          ${b.preferred_time ? '· ' + esc(b.preferred_time) : ''}</div>
        <p><span class="badge ${b.status === 'completed' ? 'done' :
          b.status === 'requested' ? 'warn' : ''}">${LABEL[b.status] || esc(b.status)}</span></p>
        ${(ACTIONS[b.status] || []).length ? `<div class="actions">
          ${ACTIONS[b.status].map(([s, label]) =>
            `<button class="${s === 'rejected' ? 'reject' : ''}"
               onclick="updateStatus('${esc(b.ref_code)}','${s}')">${label}</button>`).join('')}
        </div>` : ''}
      </div>`).join('')
      : '<div class="empty">No jobs here yet.<br>New customer bookings will appear here.</div>';
  } catch (e) { msg(e.message); }
}

window.updateStatus = async function (ref, status) {
  msg('Updating: ' + (LABEL[status] || status) + '…', true); // optimistic
  try {
    await post(`/api/v1/provider/bookings/${encodeURIComponent(ref)}/status/`, {status});
    msg('Job updated: ' + (LABEL[status] || status), true);
    loadJobs();
  } catch (e) { msg(e.message); }
};

document.querySelectorAll('#filters .chip').forEach(chip =>
  chip.addEventListener('click', () => {
    filterStatus = chip.dataset.status;
    document.querySelectorAll('#filters .chip').forEach(c =>
      c.classList.toggle('selected', c === chip));
    loadJobs();
  }));
$('#refresh-btn').addEventListener('click', loadJobs);

function enterApp(provider) {
  me = provider;
  $('#pro-subtitle').textContent =
    `${provider.display_name} · ⭐ ${provider.rating_avg || 'New'} (${provider.rating_count})`;
  $('#profile-card').innerHTML = `
    <div class="card"><div class="prohead">
    <div class="avatar">${esc((provider.display_name || 'P').trim().charAt(0).toUpperCase())}</div>
    <div><h3>${esc(provider.display_name)}</h3>
    <div class="muted">${esc(provider.business_name || 'Local professional')}</div></div></div>
    <p>${provider.categories.map(c => `<span class="badge">${esc(c)}</span>`).join(' ')}</p>
    <p class="muted">Areas: ${provider.areas.map(esc).join(', ') || 'Bengaluru'}<br>
    Experience: ${provider.experience_years} years</p></div>`;
  $('#bottom-nav').style.display = 'flex';
  show('jobs'); loadJobs();
}

$('#login-btn').addEventListener('click', async () => {
  const btn = $('#login-btn'); btn.disabled = true;
  try {
    const data = await post('/api/v1/provider/login/', {
      username: $('#login-username').value.trim(),
      password: $('#login-password').value});
    enterApp(data.provider);
  } catch (e) { msg(e.message); }
  btn.disabled = false;
});
$('#logout-btn').addEventListener('click', async () => {
  await post('/api/v1/provider/logout/').catch(() => {});
  $('#bottom-nav').style.display = 'none';
  $('#pro-subtitle').textContent =
    'For electricians, carpenters, plumbers & all trades';
  show('login');
});

// ---- Registration: phone + what work + Aadhaar (DigiLocker) ----
const selectedWork = new Set();
async function loadRegisterOptions() {
  try {
    const [cats, locs] = await Promise.all([
      api('/api/v1/categories/'), api('/api/v1/localities/')]);
    $('#reg-work').innerHTML = cats.results.map(c =>
      `<button type="button" class="chip" data-work="${esc(c.slug)}">${esc(c.icon)} ${esc(c.name)}</button>`).join('');
    document.querySelectorAll('[data-work]').forEach(chip =>
      chip.addEventListener('click', () => {
        const slug = chip.dataset.work;
        selectedWork.has(slug) ? selectedWork.delete(slug) : selectedWork.add(slug);
        chip.classList.toggle('selected', selectedWork.has(slug));
      }));
    $('#reg-area').innerHTML = locs.results.map(l =>
      `<option value="${esc(l.slug)}">${esc(l.name)}</option>`).join('');
  } catch (e) { /* options load again on next open */ }
}
loadRegisterOptions();

$('#register-btn').addEventListener('click', async () => {
  const btn = $('#register-btn'); btn.disabled = true;
  try {
    const data = await post('/api/v1/provider/register/', {
      display_name: $('#reg-name').value.trim(),
      phone: $('#reg-phone').value.trim(),
      work: [...selectedWork],
      areas: [$('#reg-area').value].filter(Boolean),
      experience_years: Number($('#reg-exp').value || 0),
      aadhaar_last4: $('#reg-aadhaar').value.trim(),
      digilocker_consent: $('#reg-consent').checked,
      username: $('#reg-username').value.trim(),
      password: $('#reg-password').value,
    });
    msg(data.message + (data.digilocker_configured
      ? '' : ' DigiLocker connection is pending, so admin will verify manually.'), true);
    show('login');
  } catch (e) { msg(e.message); }
  btn.disabled = false;
});

// Already logged in? Go straight to jobs.
api('/api/v1/provider/me/').then(d => enterApp(d.provider)).catch(() => {});
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/pro-app/sw.js');
