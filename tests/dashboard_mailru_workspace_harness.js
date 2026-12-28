const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const html = fs.readFileSync('web/local-dashboard.html', 'utf8');
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((match) => match[1]);
const workspaceScript = scripts.find((script) => script.includes('sectionStorageKey'));
assert(workspaceScript, 'Mail.ru workspace and section controls must be present');
assert(html.includes('<div id="mailru-panel" class="connector-subpanel"'), 'Mail.ru must have a functional workspace');
assert(html.includes("fetch('/v1/mailru/search'"), 'Mail.ru workspace must call the owner API');

const collapseStart = workspaceScript.indexOf('const compactStatus =');
const collapseEnd = workspaceScript.indexOf('  const sections =', collapseStart);
const mailruStart = workspaceScript.indexOf('  const readResponse =');
const mailruEnd = workspaceScript.lastIndexOf('})();');
assert(collapseStart >= 0 && collapseEnd > collapseStart, 'section collapse helper must be present');
assert(mailruStart >= 0 && mailruEnd > mailruStart, 'Mail.ru search handler must be present');

class FakeElement {
  constructor(tagName = 'div') {
    this.tagName = tagName.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.className = '';
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.attributes = {};
    this.listeners = {};
    this._textContent = '';
  }
  get textContent() {
    return this._textContent + this.children.map((child) => child.textContent).join('');
  }
  set textContent(value) {
    this.children.forEach((child) => { child.parentNode = null; });
    this.children = [];
    this._textContent = String(value);
  }
  appendChild(child) {
    if (child.parentNode) {
      const index = child.parentNode.children.indexOf(child);
      if (index >= 0) child.parentNode.children.splice(index, 1);
    }
    this.children.push(child);
    child.parentNode = this;
    return child;
  }
  append(...children) { children.forEach((child) => this.appendChild(child)); }
  replaceChildren(...children) {
    this._textContent = '';
    this.children.forEach((child) => { child.parentNode = null; });
    this.children = [];
    this.append(...children);
  }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  async click() {
    assert(this.listeners.click, 'click listener must be registered');
    await this.listeners.click();
  }
}

const byId = {
  'mailru-query': new FakeElement('input'),
  'mailru-search': new FakeElement('button'),
  'mailru-results': new FakeElement('div'),
};
const document = {
  createElement: (tagName) => new FakeElement(tagName),
  getElementById: (id) => byId[id] || null,
};
const requests = [];
let mailruMode = 'success';
let statusRefreshes = 0;
const jsonResponse = (body, ok = true) => ({ ok, json: async () => body });
const fetch = async (url, options = {}) => {
  requests.push({ url, options });
  if (mailruMode === 'error') {
    return jsonResponse({ detail: 'Mail.ru временно недоступен. Письма не изменялись.' }, false);
  }
  if (mailruMode === 'empty') return jsonResponse({ count: 0, results: [], read_only: true });
  return jsonResponse({
    count: 1,
    read_only: true,
    results: [{
      date: '21.12.2026',
      subject: '<img src=x onerror=alert(1)>',
      text: 'Квитанция 4815',
      password: 'must-not-be-rendered',
    }],
  });
};

const context = vm.createContext({
  document,
  fetch,
  loadStatus: async () => { statusRefreshes += 1; },
});

// Exercise the real collapse helper without requiring a browser or jsdom.
const body = new FakeElement();
body.className = 'section-body';
body.classList = { contains: (name) => name === 'section-body' };
const liveStatus = new FakeElement();
liveStatus.textContent = 'Поиск не выполнялся.';
body.querySelectorAll = (selector) => selector.includes('aria-live') ? [liveStatus] : [];
const statusLine = new FakeElement();
statusLine.className = 'section-collapsed-status small';
statusLine.hidden = true;
const toggle = new FakeElement('button');
toggle.className = 'section-collapse-toggle';
const classes = new Set();
const section = {
  id: 'mailru-panel',
  children: [body],
  classList: {
    contains: (name) => classes.has(name),
    toggle: (name, enabled) => { if (enabled) classes.add(name); else classes.delete(name); },
  },
  querySelector: (selector) => ({
    '.section-collapse-toggle': toggle,
    '.section-collapsed-status': statusLine,
  })[selector] || null,
};
vm.runInContext(`
  let persisted = [];
  const collapsedSections = new Set();
  const saveCollapsedSections = () => { persisted = [...collapsedSections]; };
  ${workspaceScript.slice(collapseStart, collapseEnd)}
`, Object.assign(context, { section }));
vm.runInContext('setSectionCollapsed(section, true)', context);
assert.strictEqual(body.hidden, true);
assert.strictEqual(statusLine.hidden, false);
assert(statusLine.textContent.includes('РАЗДЕЛ СВЁРНУТ'));
assert(statusLine.textContent.includes('Поиск не выполнялся.'));
assert.strictEqual(toggle.attributes['aria-expanded'], 'false');
assert.strictEqual(toggle.textContent, 'Развернуть');
assert.deepStrictEqual(Array.from(vm.runInContext('persisted', context)), ['mailru-panel']);
vm.runInContext('setSectionCollapsed(section, false)', context);
assert.strictEqual(body.hidden, false);
assert.strictEqual(statusLine.hidden, true);
assert.strictEqual(toggle.attributes['aria-expanded'], 'true');
assert.deepStrictEqual(Array.from(vm.runInContext('persisted', context)), []);

// Exercise the real Mail.ru search listener and its result rendering.
vm.runInContext(`
  const byId = (id) => document.getElementById(id);
  ${workspaceScript.slice(mailruStart, mailruEnd)}
`, context);

async function main() {
  byId['mailru-query'].value = '  квитанция  ';
  await byId['mailru-search'].click();
  assert.strictEqual(requests.length, 1);
  assert.strictEqual(requests[0].url, '/v1/mailru/search');
  assert.strictEqual(requests[0].options.method, 'POST');
  assert.deepStrictEqual(JSON.parse(requests[0].options.body), { query: 'квитанция' });
  assert.strictEqual(statusRefreshes, 1);
  assert.strictEqual(byId['mailru-search'].disabled, false);
  assert(byId['mailru-results'].textContent.includes('Найдено: 1'));
  assert(byId['mailru-results'].textContent.includes('Квитанция 4815'));
  assert(byId['mailru-results'].textContent.includes('<img src=x onerror=alert(1)>'));
  assert(!byId['mailru-results'].textContent.includes('must-not-be-rendered'));
  assert(!byId['mailru-results'].children.some((row) => row.tagName === 'IMG'));

  for (const query of ['   ', 'x'.repeat(121)]) {
    byId['mailru-query'].value = query;
    await byId['mailru-search'].click();
    assert.strictEqual(requests.length, 1, 'invalid queries must not reach the API');
    assert(byId['mailru-results'].textContent.includes('Введите поисковую фразу'));
  }

  mailruMode = 'empty';
  byId['mailru-query'].value = 'квитанция';
  await byId['mailru-search'].click();
  assert(byId['mailru-results'].textContent.includes('совпадений нет'));

  mailruMode = 'error';
  await byId['mailru-search'].click();
  assert(byId['mailru-results'].textContent.includes('Mail.ru не прочитан'));
  assert(byId['mailru-results'].textContent.includes('Письма не изменялись'));
  assert.strictEqual(byId['mailru-search'].disabled, false);

  console.log('Mail.ru workspace and collapsible sections: 7 OK');
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
