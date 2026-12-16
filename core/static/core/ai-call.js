// NammaWork AI call — AI picks up, asks the problem, writes it down,
// tells the caller to wait 30 minutes, note goes to team + admin.
// Voice uses the phone browser's speech recognition/synthesis when
// available; typing always works as fallback.
function initAICall(callerType) {
  const $ = s => document.querySelector(s);
  if (!$('#ai-start')) return;
  let transcript = '';

  function aiSay(text) {
    $('#ai-status').textContent = '🤖 ' + text;
    try {
      const u = new SpeechSynthesisUtterance(text);
      u.lang = 'en-IN'; u.rate = 0.98;
      speechSynthesis.cancel(); speechSynthesis.speak(u);
    } catch (e) { /* voice output optional */ }
  }

  $('#ai-start').addEventListener('click', () => {
    aiSay('Namaste, welcome to NammaWork. I am your AI assistant. ' +
          'Please tell me, what is your problem?');
    const Rec = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Rec) {
      $('#ai-status').textContent =
        '🤖 Voice listening is not supported in this browser — please type your problem below.';
      return;
    }
    const rec = new Rec();
    rec.lang = 'en-IN'; rec.interimResults = true; rec.continuous = false;
    rec.onresult = e => {
      let text = '';
      for (const r of e.results) text += r[0].transcript;
      $('#ai-problem').value = text;
      transcript = text;
    };
    rec.onerror = () => {
      $('#ai-status').textContent =
        '🤖 I could not hear clearly — please type your problem below.';
    };
    rec.onend = () => {
      if ($('#ai-problem').value.trim())
        aiSay('Thank you. I have written down your problem. ' +
              'Please check it and press Send to Team.');
    };
    try { rec.start(); $('#ai-status').textContent = '🎙️ Listening… please speak now.'; }
    catch (e) { /* already listening */ }
  });

  $('#ai-send').addEventListener('click', async () => {
    const btn = $('#ai-send'); btn.disabled = true;
    try {
      const r = await fetch('/api/v1/ai-call/', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          caller_type: callerType,
          caller_name: $('#ai-name').value.trim(),
          caller_phone: $('#ai-phone').value.trim(),
          problem: $('#ai-problem').value.trim(),
          transcript: transcript,
          booking_ref: ($('#ai-booking') || {}).value || '',
          channel: transcript ? 'app_voice' : 'app_text',
        })});
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.error || 'Could not send. Try again.');
      aiSay(data.message);
      $('#ai-result').innerHTML =
        `<div class="card"><h3>✅ Note shared with our team</h3>
         <p class="muted">Reference: <strong>${data.ref_code}</strong><br>
         Please wait for <strong>30 minutes</strong> — our team will call you back.</p></div>`;
      $('#ai-problem').value = ''; transcript = '';
    } catch (e) {
      $('#ai-status').textContent = '⚠️ ' + e.message;
    }
    btn.disabled = false;
  });
}
