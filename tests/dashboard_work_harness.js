const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const html = fs.readFileSync('web/local-dashboard.html', 'utf8');
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((match) => match[1]);
const script = scripts.find((candidate) => candidate.includes('const workKinds=')) || '';
const start = script.indexOf('const workKinds=');
const end = script.indexOf("$('work-items-refresh')", start);
assert(start >= 0 && end > start, 'work registry functions must be present');
const segment = script.slice(start, end);
assert(!segment.includes('innerHTML'), 'work registry must render with textContent/DOM APIs only');

class FakeElement {
  constructor(tagName = 'div') {
    this.tagName = tagName.toUpperCase();
    this.children = [];
    this.className = '';
    this.textContent = '';
    this.listeners = {};
    this.attributes = {};
    this.type = '';
  }
  get firstChild() { return this.children[0] || null; }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(type, handler) { this.listeners[type] = handler; }
  reset() {}
  text() { return [this.textContent, ...this.children.map((child) => child.text())].join(' '); }
  find(predicate) {
    if (predicate(this)) return this;
    for (const child of this.children) {
      const found = child.find(predicate);
      if (found) return found;
    }
    return null;
  }
}

const elements = {};
const document = {
  createElement: (tag) => new FakeElement(tag),
};
const context = {
  document,
  fetch: async () => { throw new Error('fetch must not run during render'); },
  confirm: () => true,
  console,
  $: (id) => (elements[id] = elements[id] || new FakeElement(id)),
  readJson: async (response) => response,
};
vm.createContext(context);
vm.runInContext(`${segment}\nthis.__render = renderWorkItem;`, context);

const item = {
  id: 'item-1',
  title: 'Книги',
  goal: 'Исправить главы',
  origin: 'global',
  requested_level: 1,
  approved_level: 1,
  status: 'active',
  steps_used: 1,
  step_budget: 5,
  error_code: null,
  steps: [
    { position: 1, title: 'Черновик главы', action_kind: 'draft.write_internal', status: 'authorized', handler: 'internal', result_text: 'Текст черновика' },
    { position: 2, title: 'Письмо клиенту', action_kind: 'external.send_message', status: 'pending', handler: 'none', result_text: null },
  ],
  pending_approvals: [{ id: 'approval-1', summary: 'Одобрить отправку', kind: 'action' }],
};

const card = context.__render(item);
const text = card.text();
assert(text.includes('Книги'), 'title must be rendered');
assert(text.includes('Шагов использовано: 1 из 5'), 'budget must be rendered');
assert(text.includes('нет обработчика — не выполнится'), 'steps without handler must be labelled');
assert(text.includes('НЕТ ОБРАБОТЧИКА'), 'steps without handler must carry a visible badge');
assert(text.includes('Результат черновика'), 'draft results must be expandable');
assert(text.includes('Одобрить'), 'pending approval must offer approve');
assert(text.includes('Отклонить'), 'pending approval must offer reject');
assert(card.find((node) => node.textContent === 'Пауза'), 'active item must offer pause');
assert(!card.find((node) => node.textContent === 'Запросить одобрение'), 'active item must not request scope again');

const draft = { ...item, status: 'draft', pending_approvals: [] };
const draftCard = context.__render(draft);
assert(draftCard.find((node) => node.textContent === 'Запросить одобрение'), 'draft with steps must request scope');

console.log('Work registry DOM scenarios: 4 OK');
