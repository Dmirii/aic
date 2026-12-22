const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const html = fs.readFileSync('web/local-dashboard.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const functionsStart = script.indexOf('let architectureStatus;');
const functionsEnd = script.indexOf('async function loadModelSettings()', functionsStart);
const refreshStart = script.indexOf("$('architecture-refresh').addEventListener");
const refreshEnd = script.indexOf('\n', refreshStart);
assert(functionsStart >= 0 && functionsEnd > functionsStart, 'architecture functions must be present');
assert(refreshStart >= 0 && refreshEnd > refreshStart, 'architecture refresh listener must be present');

class FakeElement {
  constructor(tagName = 'div') {
    this.tagName = tagName;
    this.children = [];
    this.parentNode = null;
    this.textContent = '';
    this.className = '';
    this.disabled = false;
    this.listeners = {};
    this.attributes = {};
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
    this.children.forEach((child) => { child.parentNode = null; });
    this.children = [];
    this.append(...children);
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
    if (name === 'class') this.className = String(value);
  }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  async click() {
    assert(this.listeners.click, 'click listener must be registered');
    await this.listeners.click();
  }
}

const connections = new FakeElement();
const models = new FakeElement();
const status = new FakeElement();
const refresh = new FakeElement('button');
const lampNames = ['browser', 'api', 'orchestrator', 'ollama', 'search', 'telegram', 'mailru', 'yandex', 'sqlite', 'tasks', 'files'];
const lamps = Object.fromEntries(lampNames.map((name) => [name, new FakeElement('span')]));
const states = Object.fromEntries(lampNames.map((name) => [name, new FakeElement('span')]));
// The real dashboard uses SVG circles/text for these two nodes.
lamps.ollama.namespaceURI = 'http://www.w3.org/2000/svg';
states.ollama.namespaceURI = 'http://www.w3.org/2000/svg';
const source = new FakeElement('text');
source.namespaceURI = 'http://www.w3.org/2000/svg';
const byId = {
  'architecture-connections': connections,
  'architecture-models': models,
  'architecture-status': status,
  'architecture-refresh': refresh,
};
let statusLoads = 0;
let modelLoads = 0;
const context = vm.createContext({
  document: {
    createElement: (tagName) => new FakeElement(tagName),
    querySelector(selector) {
      if (selector === '[data-architecture-source="api"]') return source;
      const match = /^\[data-architecture-(lamp|state)="([^"]+)"\]$/.exec(selector);
      if (!match) return null;
      return match[1] === 'lamp' ? lamps[match[2]] || null : states[match[2]] || null;
    },
  },
  $: (id) => byId[id] || null,
  loadStatus: async () => { statusLoads += 1; },
  loadModelSettings: async () => { modelLoads += 1; },
});

vm.runInContext(script.slice(functionsStart, functionsEnd), context);
vm.runInContext(script.slice(refreshStart, refreshEnd), context);

function render(statusFixture, modelFixture) {
  context.fixtureStatus = statusFixture;
  context.fixtureModel = modelFixture;
  vm.runInContext('architectureStatus=fixtureStatus;architectureModel=fixtureModel;renderArchitecture()', context);
}
function rowInfo(row) {
  const head = row.children[0];
  return {
    title: head.children[0].textContent,
    state: head.children[1].textContent,
    detail: row.children[1].textContent,
    tone: head.children[1].className,
  };
}
function rowsByTitle() {
  return Object.fromEntries(connections.children.map((row) => [rowInfo(row).title, rowInfo(row)]));
}

async function main() {
  // 1. Before the first response, the panel is explicitly in a loading state.
  render(undefined, undefined);
  assert.strictEqual(connections.children.length, 1);
  assert.strictEqual(rowInfo(connections.children[0]).state, 'ЗАГРУЗКА');
  assert(models.children[0].textContent.includes('Загружаю каталог'));
  assert.strictEqual(source.textContent, 'ЗАГРУЗКА / ЛОКАЛЬНЫЙ API');

  // 2. Live status and the installed model catalog are rendered independently.
  render({
    generated_at: '2026-12-21T10:00:00+00:00',
    model: { provider: 'ollama-local', status: 'ready' },
    remote_channels: {
      telegram: { configured: true, running: true, transport: 'bot_api_long_polling', last_result: 'connected' },
      mailru: { configured: true, running: false, transport: 'imap_ssl_smtp_ssl' },
    },
    integrations: {
      search: { enabled: true, connection: 'online' },
      yandex: {
        mail: { configured: true, running: true, last_result: 'checked' },
        disk: { configured: true },
      },
    },
  }, {
    current_model: 'llama3.2:latest',
    catalog_status: 'ready',
    available_models: ['llama3.2:latest', 'qwen2.5:latest'],
  });
  const live = rowsByTitle();
  assert.strictEqual(live['AIC · API'].state, 'РАБОТАЕТ');
  assert.strictEqual(live['Ollama · модель'].state, 'ГОТОВ');
  assert.strictEqual(live['SearXNG · веб-поиск'].state, 'РАБОТАЕТ');
  assert.strictEqual(live.Telegram.state, 'РАБОТАЕТ');
  assert.strictEqual(live['Mail.ru'].state, 'НАСТРОЕН');
  assert.strictEqual(live['Яндекс Почта'].state, 'РАБОТАЕТ');
  assert.strictEqual(live['Яндекс Диск'].state, 'ПО ЗАПРОСУ');
  assert(live['Ollama · модель'].detail.includes('llama3.2:latest'));
  assert.strictEqual(models.children.length, 3);
  assert(models.children[1].textContent.includes('[ТЕКУЩАЯ] llama3.2:latest'));
  assert(models.children[1].className.includes('architecture-current'));
  assert(models.children[2].textContent.includes('qwen2.5:latest'));
  assert.strictEqual(states.ollama.textContent, 'ГОТОВ');
  assert.strictEqual(source.textContent, 'ДАННЫЕ / ЛОКАЛЬНЫЙ API');
  assert.strictEqual(lamps.ollama.className, 'lamp ok');
  assert.strictEqual(states.ollama.className, 'node-status ok');
  assert.strictEqual(states.telegram.textContent, 'РАБОТАЕТ');
  assert.strictEqual(states.mailru.textContent, 'НАСТРОЕН');
  assert.strictEqual(lamps.mailru.className, 'architecture-lamp warn');

  // 2b. A running adapter is not a connection: the state follows the last check result.
  render({
    generated_at: '2026-12-21T10:02:00+00:00',
    model: { provider: 'ollama-local', status: 'ready' },
    remote_channels: {
      telegram: { configured: true, running: true, last_result: 'temporarily_unavailable' },
      mailru: { configured: true, running: true, last_result: 'auth_failed' },
    },
    integrations: {
      search: { enabled: false },
      yandex: { mail: { configured: true, running: true, last_result: 'checked' }, disk: { configured: false } },
    },
  }, {
    current_model: 'llama3.2:latest',
    catalog_status: 'ready',
    available_models: ['llama3.2:latest'],
  });
  const degraded = rowsByTitle();
  assert.strictEqual(degraded.Telegram.state, 'НЕТ СВЯЗИ');
  assert.strictEqual(degraded['Mail.ru'].state, 'ОШИБКА');
  assert.strictEqual(degraded['Яндекс Почта'].state, 'РАБОТАЕТ');

  // 3. Disabled and unavailable services never receive a success-looking state.
  render({
    generated_at: '2026-12-21T10:05:00+00:00',
    model: { provider: 'ollama-local', status: 'unavailable' },
    remote_channels: {
      telegram: { configured: false },
      mailru: { configured: true, running: false, transport: 'imap_ssl_smtp_ssl' },
    },
    integrations: {
      search: { enabled: false },
      yandex: { mail: { configured: false }, disk: { configured: false } },
    },
  }, {
    current_model: 'missing-model',
    catalog_status: 'unavailable',
    available_models: [],
    error: 'catalog offline',
  });
  const unavailable = rowsByTitle();
  assert.strictEqual(unavailable['Ollama · модель'].state, 'НЕДОСТУПЕН');
  assert.strictEqual(unavailable['SearXNG · веб-поиск'].state, 'ВЫКЛЮЧЕН');
  assert.strictEqual(unavailable.Telegram.state, 'ВЫКЛЮЧЕН');
  assert.strictEqual(unavailable['Mail.ru'].state, 'НАСТРОЕН');
  assert.strictEqual(unavailable['Яндекс Почта'].state, 'ВЫКЛЮЧЕН');
  assert.strictEqual(unavailable['Яндекс Диск'].state, 'ВЫКЛЮЧЕН');
  assert.strictEqual(models.children.length, 1);
  assert(models.children[0].textContent.includes('catalog offline'));
  assert.strictEqual(states.ollama.textContent, 'НЕДОСТУПЕН');
  assert.strictEqual(states.telegram.textContent, 'ВЫКЛЮЧЕН');
  assert.strictEqual(lamps.telegram.className, 'architecture-lamp off');
  assert.strictEqual(states.search.textContent, 'ВЫКЛЮЧЕН');

  // 4. A failed status/model refresh clears stale rows instead of showing them as live.
  render(null, null);
  assert.strictEqual(connections.children.length, 1);
  assert.strictEqual(rowInfo(connections.children[0]).state, 'НЕДОСТУПЕН');
  assert.strictEqual(models.children.length, 1);
  assert(models.children[0].textContent.includes('Настройки модели недоступны'));
  assert.strictEqual(states.api.textContent, 'НЕДОСТУПЕН');
  assert.strictEqual(source.textContent, 'API НЕДОСТУПЕН');
  assert.strictEqual(lamps.api.className, 'architecture-lamp warn');

  // 5. The refresh control reloads both existing owner-only endpoints.
  await refresh.click();
  assert.strictEqual(statusLoads, 1);
  assert.strictEqual(modelLoads, 1);
  assert.strictEqual(refresh.disabled, false);

  console.log('Architecture DOM scenarios: 5 OK');
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
