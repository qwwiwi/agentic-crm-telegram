// The page around the CRM screen: the password form, «Режим показа», logout.
import { endSession } from './api.js';
import { demoMode, loadDemo, saveDemo, setDemoMode } from './demo.js';
import { crmErrorHtml } from './views/crm-states.js';
import { leaveCrm, renderCrm } from './views/crm.js';

const view = document.getElementById('view');
const actions = document.getElementById('actions');
const demoButton = document.getElementById('demo-mode');

function loginHtml(error = '') {
  return `<form class="login-card" id="login"><h1>CRM</h1>
    <label for="password">Пароль владельца</label>
    <input id="password" class="ld-search" name="password" type="password" autocomplete="current-password" required autofocus>
    ${error ? `<div class="error" role="alert">${error}</div>` : ''}
    <button type="submit" class="btn">Войти</button></form>`;
}

function showLogin(error = '') {
  leaveCrm();
  actions.hidden = true;
  view.onclick = null;
  view.innerHTML = loginHtml(error);
  document.getElementById('password').focus();
}

async function showCrm() {
  actions.hidden = false;
  await renderCrm(view, {
    onAuthError: () => showLogin(),
    onUnavailable: () => {
      view.innerHTML = crmErrorHtml('CRM не отвечает: проверьте, что API запущен и ключ экрана задан.', 'data-retry-screen');
      view.onclick = event => { if (event.target.closest('[data-retry-screen]')) showCrm(); };
    },
  });
}

const LOGIN_ERRORS = { 401: 'Пароль не подошёл', 429: 'Слишком много попыток, подождите 10 минут' };
view.addEventListener('submit', async event => {
  event.preventDefault();
  const password = document.getElementById('password').value;
  let status = 0;
  try {
    const answer = await fetch('/api/v1/session', { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ password }) });
    status = answer.status;
  } catch { /* no network: the message below */ }
  if (status === 204) await showCrm();
  else showLogin(LOGIN_ERRORS[status] || 'Сервер не ответил, повторите');
});

document.getElementById('logout').addEventListener('click', async () => {
  endSession();
  await fetch('/api/v1/session', { method: 'DELETE', credentials: 'same-origin' }).catch(() => {});
  showLogin();
});

function syncDemo() {
  demoButton.setAttribute('aria-pressed', String(demoMode()));
  demoButton.classList.toggle('on', demoMode());
}
demoButton.addEventListener('click', () => {
  setDemoMode(!demoMode());
  saveDemo(demoMode());
  syncDemo();
  showCrm();
});

globalThis.addEventListener('hashchange', () => { if (!actions.hidden) showCrm(); });
setDemoMode(loadDemo());
syncDemo();
const opened = await fetch('/api/v1/session', { credentials: 'same-origin' })
  .then(answer => answer.json()).catch(() => ({}));
// The public demo (the server says so): no password, no logout, a note that the people are invented.
if (opened.public_demo === true) {
  document.getElementById('demo-note').hidden = false;
  document.getElementById('logout').hidden = true;
}
if (opened.signed_in === true) showCrm(); else showLogin();
