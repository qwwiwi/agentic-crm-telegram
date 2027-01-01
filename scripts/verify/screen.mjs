// Walk the CRM screen in a headless browser over the DevTools protocol, without packages (Node 22+).
// Usage: node screen.mjs PAGE_WS_URL CONFIG_JSON ; the password comes in VERIFY_PASSWORD.
// Prints one line of JSON: [[rule, ok, detail], ...].
import { writeFileSync } from 'node:fs';

const [wsUrl, rawConfig] = process.argv.slice(2);
const config = JSON.parse(rawConfig);
const results = [];
const problems = [];
const pending = new Map();
let nextId = 0;

const socket = new WebSocket(wsUrl);
await new Promise((resolve, reject) => {
  socket.onopen = resolve;
  socket.onerror = () => reject(new Error('the browser does not accept the connection'));
});
socket.onmessage = ({ data }) => {
  const message = JSON.parse(data);
  if (message.id) {
    const waiter = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) waiter.reject(new Error(message.error.message));
    else waiter.resolve(message.result);
    return;
  }
  const { method, params } = message;
  if (method === 'Runtime.exceptionThrown') {
    problems.push(`ошибка скрипта: ${params.exceptionDetails.exception?.description ?? params.exceptionDetails.text}`);
  } else if (method === 'Runtime.consoleAPICalled' && params.type === 'error') {
    problems.push(`console.error: ${params.args.map(a => a.value ?? a.description).join(' ')}`);
  } else if (method === 'Log.entryAdded' && params.entry.level === 'error') {
    problems.push(`${params.entry.text} ${params.entry.url ?? ''}`);
  } else if (method === 'Network.responseReceived' && params.response.status >= 400) {
    problems.push(`ответ ${params.response.status}: ${new URL(params.response.url).pathname}`);
  }
};

function send(method, params = {}) {
  const id = ++nextId;
  socket.send(JSON.stringify({ id, method, params }));
  return new Promise((resolve, reject) => pending.set(id, { resolve, reject }));
}

async function evaluate(expression) {
  const answer = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
  if (answer.exceptionDetails) throw new Error(answer.exceptionDetails.exception?.description ?? 'evaluate failed');
  return answer.result.value;
}

const pause = ms => new Promise(resolve => setTimeout(resolve, ms));

async function until(expression, what, seconds = 15) {
  const end = Date.now() + seconds * 1000;
  while (Date.now() < end) {
    if (await evaluate(expression).catch(() => false)) return;
    await pause(100);
  }
  const seen = await evaluate('document.body.innerText.slice(0, 300)').catch(() => '');
  throw new Error(`не дождались: ${what}; на странице: ${seen.replace(/\s+/g, ' ')}`);
}

const text = JSON.stringify;
const has = (selector, words) =>
  `[...document.querySelectorAll(${text(selector)})].some(e => e.innerText.includes(${text(words)}))`;

// The page is never wider than the screen, and nothing visible sticks out of it
// unless it lives in a box that scrolls or clips by itself.
const OVERFLOW = `(() => {
  const width = document.documentElement.clientWidth;
  if (document.documentElement.scrollWidth > width) return 'страница шириной ' + document.documentElement.scrollWidth;
  const clipped = e => { for (let p = e.parentElement; p && p !== document.body; p = p.parentElement) {
    if (['auto', 'scroll', 'hidden', 'clip'].includes(getComputedStyle(p).overflowX)) return true; } return false; };
  const out = [...document.body.querySelectorAll('*')].find(e => {
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && (r.right > width + 1 || r.left < -1) && !clipped(e);
  });
  return out ? 'за краем ' + out.tagName.toLowerCase() + '.' + out.className : '';
})()`;

async function look(size, name) {
  const wrong = await evaluate(OVERFLOW);
  results.push([`${size}: ${name} не шире экрана`, wrong === '', wrong]);
  const shot = await send('Page.captureScreenshot', { format: 'png' });
  writeFileSync(`${config.out}/screen-${size}-${name}.png`, Buffer.from(shot.data, 'base64'));
}

async function walk(width, height) {
  const size = String(width);
  await send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: width < 700 });
  await send('Network.clearBrowserCookies');
  await send('Page.navigate', { url: 'about:blank' });
  await send('Page.navigate', { url: `${config.url}/` });
  await until(`!!document.querySelector('#password')`, 'форму входа');
  await evaluate(`localStorage.clear()`);
  await look(size, 'вход');
  await evaluate(`(() => { document.querySelector('#password').value = ${text(process.env.VERIFY_PASSWORD)};
    document.querySelector('#login').requestSubmit(); })()`);
  for (const person of config.people) {
    await until(has('.ld-list', person), `«${person}» в списке`);
  }
  results.push([`${size}: после входа в списке демо-люди`, true, '']);
  await look(size, 'список');

  const [name, words] = config.waiting;
  await evaluate(`[...document.querySelectorAll('button.crm-row-open')]
    .find(b => b.innerText.includes(${text(name)})).click()`);
  await until(has('.crm-card', name), `карточку «${name}»`);
  await look(size, 'карточка');
  await until(`(() => { const open = [...document.querySelectorAll('.crm-card button')]
    .find(b => b.innerText.includes('Переписка')); open?.click(); return !!open; })()`, 'кнопку «Переписка»');
  await until(has('.crm-dm-panel', words), `неотвеченное сообщение в переписке`);
  results.push([`${size}: в переписке видно неотвеченное сообщение`, true, '']);
  await look(size, 'переписка');
  await evaluate(`document.querySelector('[data-crm-dm-close]').click()`);
  if (!config.full) return;

  await evaluate(`document.querySelector('[data-crm-close]')?.click()`);
  await evaluate(`document.querySelector('[data-crm-mode="debts"]').click()`);
  await until(has('.ld-list', name), `«${name}» в долгах`);
  results.push([`${size}: в долгах есть ждущий ответа`, true, '']);
  await look(size, 'долги');
  await until(has('#view', 'demo-agent'), 'агентов');
  results.push([`${size}: агенты показаны`, true, '']);
  await evaluate(`document.querySelector('[data-agent-name="demo-agent"]').click()`);
  await until(`!!document.querySelector('.crm-agent-card [aria-label="Последние действия"]')`, 'карточку агента с лентой действий');
  results.push([`${size}: карточка агента открывается`, true, '']);
  await evaluate(`document.querySelector('.crm-agent-layer').scrollIntoView()`);
  await look(size, 'карточка-агента');
  await evaluate(`document.querySelector('[data-agent-close]').click()`);

  await evaluate(`document.querySelector('[data-crm-mode="persons"]').click()`);
  await until(has('.ld-list', name), `«${name}» в списке`);
  await evaluate(`document.querySelector('#demo-mode').click()`);
  await until(has('.ld-list', 'Лид 1'), 'заглушки вместо имён');
  const leaked = await evaluate(`${text([...config.people, '@demo_anna'])}
    .filter(word => document.body.innerHTML.includes(word))`);
  results.push([`${size}: «Режим показа» прячет имена и ники`, leaked.length === 0, leaked.join(', ')]);
  await look(size, 'режим-показа');
  await evaluate(`document.querySelector('#demo-mode').click()`);
}

for (const domain of ['Page', 'Runtime', 'Log', 'Network']) await send(`${domain}.enable`);
for (const [width, height] of [[390, 844], [1366, 768]]) {
  problems.length = 0;
  try {
    await walk(width, height);
  } catch (error) {
    results.push([`${width}: путь по экрану пройден`, false, error.message]);
    await look(String(width), 'сбой').catch(() => {});
  }
  results.push([`${width}: без ошибок браузера и ответов 4xx/5xx`, problems.length === 0, problems.slice(0, 5).join(' | ')]);
}
process.stdout.write(`${JSON.stringify(results)}\n`);
socket.close();
