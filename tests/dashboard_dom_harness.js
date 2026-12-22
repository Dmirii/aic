const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const html = fs.readFileSync('web/local-dashboard.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const functionsStart = script.indexOf('function sortConnectorCards(){');
const functionsEnd = script.indexOf('function renderConnectors', functionsStart);
const listenerStart = script.indexOf("const connectorFilterToggle=$('connector-filter-toggle');");
const listenerEnd = script.indexOf("$('speech-stop')", listenerStart);
assert(functionsStart >= 0 && functionsEnd > functionsStart, 'connector functions must be present');
assert(listenerStart >= 0 && listenerEnd > listenerStart, 'connector filter listener must be present');

class FakeElement {
  constructor(dataset = {}) {
    this.dataset = dataset;
    this.hidden = false;
    this.children = [];
    this.parentNode = null;
    this.textContent = '';
    this.attributes = {};
    this.listeners = {};
  }
  appendChild(child) {
    const index = this.children.indexOf(child);
    if (index >= 0) this.children.splice(index, 1);
    this.children.push(child);
    child.parentNode = this;
    return child;
  }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  click() { assert(this.listeners.click, 'click listener must be registered'); this.listeners.click(); }
}

const names = ['mailru', 'telegram', 'yandex-mail', 'yandex-disk', 'websearch'];
const states = { mailru: 'warning', telegram: 'online', 'yandex-mail': 'online', 'yandex-disk': 'warning', websearch: 'warning' };
const grid = new FakeElement();
const cards = names.map((name) => {
  const card = new FakeElement({ connector: name, panelRef: 'connectors', state: states[name] });
  card.configured = name === 'mailru' || name === 'yandex-disk';
  grid.appendChild(card);
  return card;
});
const blocks = names.map((name) => new FakeElement({
  connectorBlock: name,
  panelRef: name === 'mailru' ? 'mailru' : name.startsWith('yandex-') ? 'yandex' : 'connectors',
}));
const connectorsPanel = new FakeElement({ connectorPanel: 'connectors' });
const yandexPanel = new FakeElement({ connectorPanel: 'yandex' });
const mailruPanel = new FakeElement({ connectorPanel: 'mailru' });
const connectorsNav = new FakeElement({ panelNav: 'connectors' });
const yandexNav = new FakeElement({ panelNav: 'yandex' });
const mailruNav = new FakeElement({ panelNav: 'mailru' });
const toggle = new FakeElement();
const empty = new FakeElement();
empty.hidden = true;
const byId = { 'connector-filter-toggle': toggle, 'connector-filter-empty': empty };
const document = {
  querySelectorAll(selector) {
    if (selector === '[data-connector]') return [...grid.children];
    if (selector === '[data-connector-block]') return [...blocks];
    if (selector === '[data-connector], [data-connector-block]') return [...grid.children, ...blocks];
    if (selector === '[data-connector-panel]') return [connectorsPanel, yandexPanel, mailruPanel];
    if (selector === '[data-panel-nav]') return [connectorsNav, yandexNav, mailruNav];
    if (selector === '[data-connector-panel], [data-panel-nav]') return [connectorsPanel, yandexPanel, mailruPanel, connectorsNav, yandexNav, mailruNav];
    throw new Error(`Unexpected selector: ${selector}`);
  },
};
const context = vm.createContext({ document, $: (id) => byId[id] || null });
vm.runInContext(`let hideInactiveConnectors=false;let connectorInventoryVisible=false;let connectorVisibility=null;\n${script.slice(functionsStart, functionsEnd)}\n${script.slice(listenerStart, listenerEnd)}`, context);

const card = (name) => cards.find((item) => item.dataset.connector === name);
const block = (name) => blocks.find((item) => item.dataset.connectorBlock === name);
const visibleCards = () => cards.filter((item) => !item.hidden).map((item) => item.dataset.connector);
const hiddenCards = () => cards.filter((item) => item.hidden).map((item) => item.dataset.connector);
const order = () => grid.children.map((item) => item.dataset.connector);
const status = {
  ui_connectors: {
    mailru: true,
    telegram: false,
    'yandex-mail': true,
    'yandex-disk': true,
    websearch: false,
  },
};

// All Cards stay visible by default; only functional blocks use ui_connectors.
vm.runInContext('applyConnectorVisibility(status)', Object.assign(context, { status }));
assert.deepStrictEqual(order(), ['telegram', 'yandex-mail', 'mailru', 'yandex-disk', 'websearch']);
assert.deepStrictEqual(visibleCards(), names);
assert.strictEqual(block('telegram').hidden, true);
assert.strictEqual(block('mailru').hidden, false);
assert.strictEqual(block('yandex-disk').hidden, false);
assert.strictEqual(yandexPanel.hidden, false);
assert.strictEqual(yandexNav.hidden, false);
assert.strictEqual(mailruPanel.hidden, false);
assert.strictEqual(mailruNav.hidden, false);

// The actual click handler hides inactive Cards and their workspaces.
toggle.click();
assert.deepStrictEqual(hiddenCards(), ['mailru', 'yandex-disk', 'websearch']);
assert.deepStrictEqual(visibleCards(), ['telegram', 'yandex-mail']);
assert.strictEqual(block('yandex-disk').hidden, true);
assert.strictEqual(block('mailru').hidden, true);
assert.strictEqual(block('yandex-mail').hidden, false);
assert.strictEqual(yandexPanel.hidden, false);
assert.strictEqual(mailruPanel.hidden, true);
assert.strictEqual(mailruNav.hidden, true);
assert.strictEqual(toggle.textContent, 'Показать неактивные');
assert.strictEqual(toggle.attributes['aria-pressed'], 'true');

// Showing again restores every Card and the normal functional-block projection.
toggle.click();
assert.deepStrictEqual(visibleCards(), names);
assert.strictEqual(block('mailru').hidden, false);
assert.strictEqual(block('yandex-disk').hidden, false);
assert.strictEqual(block('telegram').hidden, true);
assert.strictEqual(block('websearch').hidden, true);
assert.strictEqual(mailruPanel.hidden, false);
assert.strictEqual(mailruNav.hidden, false);
assert.strictEqual(toggle.textContent, 'Скрыть неактивные');
assert.strictEqual(toggle.attributes['aria-pressed'], 'false');

// An all-inactive filtered view has an explicit, recoverable empty state.
for (const item of cards) item.dataset.state = 'warning';
vm.runInContext('hideInactiveConnectors=true;applyConnectorProjection()', context);
assert.strictEqual(visibleCards().length, 0);
assert.strictEqual(block('mailru').hidden, true);
assert.strictEqual(block('yandex-disk').hidden, true);
assert.strictEqual(yandexPanel.hidden, true);
assert.strictEqual(yandexNav.hidden, true);
assert.strictEqual(mailruPanel.hidden, true);
assert.strictEqual(mailruNav.hidden, true);
assert.strictEqual(empty.hidden, false);
toggle.click();
assert.deepStrictEqual(visibleCards(), names);
assert.strictEqual(block('yandex-mail').hidden, false);
assert.strictEqual(block('yandex-disk').hidden, false);
assert.strictEqual(yandexPanel.hidden, false);
assert.strictEqual(yandexNav.hidden, false);
assert.strictEqual(mailruPanel.hidden, false);
assert.strictEqual(mailruNav.hidden, false);
assert.strictEqual(empty.hidden, true);

// A status refresh reapplies the active filter and connected-first ordering.
for (const item of cards) item.dataset.state = 'warning';
card('mailru').dataset.state = 'online';
vm.runInContext('hideInactiveConnectors=true;applyConnectorVisibility(status)', context);
assert.deepStrictEqual(order()[0], 'mailru');
assert.deepStrictEqual(visibleCards(), ['mailru']);
assert.strictEqual(block('mailru').hidden, false);
assert.strictEqual(block('yandex-disk').hidden, true);
assert.strictEqual(yandexPanel.hidden, true);
assert.strictEqual(yandexNav.hidden, true);
assert.strictEqual(mailruPanel.hidden, false);
assert.strictEqual(mailruNav.hidden, false);

// An unavailable status fails closed even if the filter is toggled afterwards.
vm.runInContext('applyConnectorVisibility({})', context);
assert.strictEqual(visibleCards().length, 0);
toggle.click();
assert.strictEqual(visibleCards().length, 0);
assert.strictEqual(empty.hidden, true);
assert.strictEqual(mailruPanel.hidden, true);
assert.strictEqual(mailruNav.hidden, true);

console.log('Connector DOM scenarios: 6 OK');
