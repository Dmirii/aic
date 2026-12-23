const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const html = fs.readFileSync('web/local-dashboard.html', 'utf8');
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((match) => match[1]);
const script = scripts.find((candidate) => candidate.includes('const workStatusLabels=')) || '';
const start = script.indexOf('const workStatusLabels=');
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
    this.dataset = {};
    this.hidden = false;
  }
  get firstChild() { return this.children[0] || null; }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(type, handler) { this.listeners[type] = handler; }
  reset() {}
  querySelectorAll() { return []; }
  querySelector() { return null; }
  replaceWith() {}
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
assert(text.includes('нет исполнителя — не выполнится'), 'steps without handler must be labelled');
assert(text.includes('НЕТ ИСПОЛНИТЕЛЯ'), 'steps without handler must carry a visible badge');
assert(text.includes('Результат'), 'step results must be expandable');
assert(text.includes('Одобрить'), 'pending approval must offer approve');
assert(text.includes('Отклонить'), 'pending approval must offer reject');
assert(card.find((node) => node.textContent === 'Пауза'), 'active item must offer pause');
assert(!card.find((node) => node.textContent === 'Отправить на одобрение'), 'active item must not request scope again');

const draft = { ...item, status: 'draft', pending_approvals: [] };
const draftCard = context.__render(draft);
assert(draftCard.find((node) => node.textContent === 'Отправить на одобрение'), 'draft with steps must request scope');

// Subtasks are visibly nested under their task and numbered as 1.1, 1.2 ...
const nested = card.find((node) => node.className === 'work-children');
assert(nested, 'subtasks must sit in a nested block under the task');
assert(nested.hidden === false || nested.hidden === true, 'nested block must expose its collapsed state');
assert(card.find((node) => node.className === 'work-row' && node.attributes['aria-expanded'] !== undefined), 'task row must expose aria-expanded');
assert(text.includes('1.2  Черновик главы'), 'first subtask must be numbered 1.2 under task 1 (1.1 is the task itself)');
assert(text.includes('1.3  Письмо клиенту'), 'second subtask must be numbered 1.3 under task 1');
assert(text.includes('Что дальше:'), 'every task must say what happens next in plain words');
assert(text.includes('Выполняется. Шагов использовано: 1 из 5.'), 'active task must describe progress in plain words');

const scheduled = { ...item, schedule_time: '09:00', requested_level: 3 };
const unscheduledText = context.__render({ ...item, requested_level: 1 }, 2).text();
assert(!unscheduledText.includes('Каждый день'), 'schedule must be hidden for tasks below level 3');
const scheduledText = context.__render(scheduled, 2).text();
assert(scheduledText.includes('2. Книги'), 'task number must be shown on the task');
assert(scheduledText.includes('2.2  Черновик главы'), 'subtask numbers must follow the task number');
assert(scheduledText.includes('Каждый день в 09:00'), 'schedule must be shown in plain words');
assert(scheduledText.includes('Выключить расписание'), 'an active schedule must offer to turn it off');

const paused = { ...item, status: 'paused', error_code: 'budget_exhausted' };
assert(context.__render(paused).text().includes('исчерпан лимит шагов'), 'budget stop must be explained in plain words');

const blank = { ...item, steps: [], pending_approvals: [] };
assert(context.__render(blank).text().includes('Пока нет подзадач.'), 'empty task must say it has no subtasks');

assert(card.find((node) => node.className === 'work-row'), 'task must be a clickable tree row');

console.log('Work registry DOM scenarios: 7 OK');
