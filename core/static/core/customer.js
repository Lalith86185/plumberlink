// NammaWork Customer app — screens over API v1. No business logic here;
// the API enforces availability, validation and privacy.
const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let selectedCategory = '', currentProvider = null;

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

async function loadHome() {
  try {
    const [cats, locs] = await Promise.all([
      api('/api/v1/categories/'), api('/api/v1/localities/')]);
    $('#categories').innerHTML = cats.results.map(c =>
      `<button class="cat" data-slug="${esc(c.slug)}">
         <span class="icon">${esc(c.icon)}</span>${esc(c.name)}</button>`).join('');
    document.querySelectorAll('.cat').forEach(b => b.addEventListener('click', () => {
      selectedCategory = selectedCategory === b.dataset.slug ? '' : b.dataset.slug;
      document.querySelectorAll('.cat').forEach(x =>
        x.classList.toggle('selected', x.dataset.slug === selectedCategory));
    }));
    $('#locality').innerHTML = '<option value="">All localities</option>' +
      locs.results.map(l => `<option value="${esc(l.slug)}">${esc(l.name)}</option>`).join('');
  } catch (e) { msg(e.message); }
}

async function findProviders() {
  const params = new URLSearchParams({page_size: 20});
  if (selectedCategory) params.set('category', selectedCategory);
  if ($('#locality').value) params.set('locality', $('#locality').value);
  if ($('#search').value.trim()) params.set('q', $('#search').value.trim());
  $('#providers').innerHTML = '<div class="skeleton"><div class="sk w40"></div><div class="sk w70"></div><div class="sk"></div></div>'.repeat(3);
  show('providers');
  try {
    const data = await api('/api/v1/providers/?' + params);
    $('#providers-title').textContent =
      `Professionals (${data.total})`;
    $('#providers').innerHTML = data.results.length ? data.results.map(p => `
      <div class="card">
        <div class="prohead">
          <div class="avatar">${esc((p.display_name || 'P').trim().charAt(0).toUpperCase())}</div>
          <div>
            <h3>${esc(p.display_name)} ${p.is_demo ? '<span class="badge warn">Demo</span>' : ''}</h3>
            <div class="muted">${esc(p.business_name || 'Local professional')}</div>
            <div style="margin-top:6px">
              <span class="rating">★ ${p.rating_avg || 'New'}</span>
              <span class="muted">${p.rating_count} reviews · ${p.experience_years} yrs</span>
            </div>
          </div>
        </div>
        <div style="margin-top:12px">${p.categories.map(c => `<span class="badge">${esc(c.replaceAll('-', ' '))}</span>`).join(' ')}
        ${p.emergency_available ? '<span class="badge warn">🚨 Emergency</span>' : ''}
        ${p.aadhaar_verified ? '<span class="badge done">🪪 Aadhaar Verified</span>' : ''}</div>
        <div class="actions">
          <a href="#" onclick="show('aicall');return false;">📞 AI Call</a>
          <button class="book" onclick="openProvider(${p.id})">Book Now</button>
        </div>
      </div>`).join('')
      : '<div class="empty">No professionals found here yet.<br>Try another locality or service.</div>';
  } catch (e) { msg(e.message); }
}
$('#find-btn').addEventListener('click', findProviders);
let _searchTimer;
$('#search').addEventListener('input', () => {
  clearTimeout(_searchTimer);
  _searchTimer = setTimeout(findProviders, 400); // debounce search
});

window.openProvider = async function (id) {
  try {
    currentProvider = await api('/api/v1/providers/' + id + '/');
    const p = currentProvider;
    $('#provider-detail').innerHTML = `
      <div class="card"><div class="prohead">
        <div class="avatar">${esc((p.display_name || 'P').trim().charAt(0).toUpperCase())}</div>
        <div><h3>${esc(p.display_name)}</h3>
        <div class="muted">${esc(p.business_name || 'Local professional')}</div>
        <div style="margin-top:6px"><span class="rating">★ ${p.rating_avg || 'New'}</span>
        <span class="muted">${p.rating_count} reviews · ${p.experience_years} yrs experience</span></div></div>
      </div>
      <p class="muted" style="margin:14px 0 0">📍 Serves: ${p.areas.map(a => esc(a.replaceAll('-', ' '))).join(', ') || 'Bengaluru'}</p></div>`;
    $('#bk-service').innerHTML = p.services.map(s =>
      `<option value="${esc(s.slug)}">${esc(s.name)}${s.price_from ? ' — from ₹' + esc(s.price_from) : ''}</option>`).join('');
    show('book');
  } catch (e) { msg(e.message); }
};

$('#book-btn').addEventListener('click', async () => {
  if (!currentProvider) return;
  const btn = $('#book-btn'); btn.disabled = true;
  try {
    const b = await api('/api/v1/bookings/', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        idempotency_key: (window.crypto && crypto.randomUUID ? crypto.randomUUID() : 'bk-' + Date.now()),
        provider_id: currentProvider.id,
        customer_name: $('#bk-name').value.trim(),
        customer_phone: $('#bk-phone').value.trim(),
        service_slug: $('#bk-service').value,
        locality_slug: $('#locality').value,
        preferred_time: $('#bk-time').value,
        area_detail: $('#bk-area').value.trim(),
        notes: $('#bk-notes').value.trim(),
      })});
    localStorage.setItem('nammawork_last_booking',
      JSON.stringify({ref: b.ref_code, phone: $('#bk-phone').value.trim()}));
    msg(`Booking requested! Your booking ID is ${b.ref_code}. ` +
        `${b.provider_name} will confirm shortly.`, true);
    $('#track-ref').value = b.ref_code;
    $('#track-phone').value = $('#bk-phone').value.trim();
    show('track'); trackBooking();
  } catch (e) { msg(e.message); }
  btn.disabled = false;
});

const FLOW = ['requested', 'accepted', 'on_the_way', 'in_progress', 'completed'];
const FLOW_LABEL = {requested: 'Requested', accepted: 'Accepted',
  on_the_way: 'Professional on the way', in_progress: 'Service started',
  completed: 'Completed', rejected: 'Rejected', cancelled: 'Cancelled'};

async function trackBooking() {
  const ref = $('#track-ref').value.trim(), phone = $('#track-phone').value.trim();
  if (!ref || !phone) { msg('Enter booking ID and mobile number.'); return; }
  try {
    const b = await api(`/api/v1/bookings/${encodeURIComponent(ref)}/?phone=${encodeURIComponent(phone)}`);
    const idx = FLOW.indexOf(b.status);
    $('#track-result').innerHTML = `
      <div class="card"><h3>${esc(b.ref_code)}</h3>
      <div class="muted">${esc(b.service || 'Service')} with ${esc(b.provider_name)}</div>
      ${idx >= 0
        ? '<ul class="timeline">' + FLOW.map((s, i) =>
            `<li class="${i <= idx ? 'done' : ''}">${FLOW_LABEL[s]}</li>`).join('') + '</ul>'
        : `<p><span class="badge warn">${FLOW_LABEL[b.status] || esc(b.status)}</span></p>`}
      </div>`;
  } catch (e) { msg(e.message); $('#track-result').innerHTML = ''; }
}
$('#track-btn').addEventListener('click', trackBooking);

const last = JSON.parse(localStorage.getItem('nammawork_last_booking') || 'null');
if (last) { $('#track-ref').value = last.ref; $('#track-phone').value = last.phone; }
loadHome();
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/app/sw.js');
