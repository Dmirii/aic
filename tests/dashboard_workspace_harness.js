const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const html = fs.readFileSync('web/local-dashboard.html', 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const functionsStart = script.indexOf('const taskStatusLabels=');
const functionsEnd = script.indexOf('async function loadStatus()', functionsStart);
const refreshStart = script.indexOf("$('tasks-refresh').addEventListener('click',loadTasks);");
const refreshEnd = script.indexOf('\n', refreshStart);
const reindexStart = script.indexOf("$('queue-reindex').addEventListener");
const reindexEnd = script.indexOf('\n', reindexStart);
assert(functionsStart >= 0 && functionsEnd > functionsStart, 'task functions must be present');
assert(refreshStart >= 0 && refreshEnd > refreshStart, 'task refresh listener must be present');
assert(reindexStart >= 0 && reindexEnd > reindexStart, 'reindex listener must be present');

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
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  async click() {
    assert(this.listeners.click, 'click listener must be registered');
    await this.listeners.click();
  }
}

const tasksList = new FakeElement();
const tasksStatus = new FakeElement();
const tasksRefresh = new FakeElement('button');
const queueReindex = new FakeElement('button');
const byId = {
  'tasks-list': tasksList,
  'tasks-status': tasksStatus,
  'tasks-refresh': tasksRefresh,
  'queue-reindex': queueReindex,
};
const requests = [];
let fetchHandler;
let confirmHandler = () => true;
let statusRefreshes = 0;
let journalRefreshes = 0;

const jsonResponse = (body, ok = true, status = 200) => ({
  ok,
  status,
  json: async () => body,
});
const readJson = async (response) => {
  if (!response.ok) {
    let detail = `HTTP ${response.status}`;
    try {
      const body = await response.json();
      if (body && body.detail) detail = body.detail;
    } catch (_) {}
    throw new Error(detail);
  }
  return response.json();
};

const context = vm.createContext({
  document: { createElement: (tagName) => new FakeElement(tagName) },
  $: (id) => byId[id] || null,
  fetch: (url, options = {}) => {
    requests.push({ url, options });
    return fetchHandler(url, options);
  },
  readJson,
  confirm: (message) => confirmHandler(message),
  loadStatus: async () => { statusRefreshes += 1; },
  loadJournal: async () => { journalRefreshes += 1; },
});

const makeTask = (id, status, title, priority = 0) => ({
  id,
  title,
  task_type: 'maintenance.rebuild_knowledge_index',
  status,
  priority,
  created_at: '2026-12-21T10:00:00+00:00',
  updated_at: '2026-12-21T10:00:00+00:00',
  error_code: null,
});
let taskRows = [
  makeTask('task/1', 'queued', 'Queued task', 10),
  makeTask('running-1', 'running', 'Running task', 5),
  makeTask('paused-1', 'paused', 'Paused task', 1),
  makeTask('completed-1', 'completed', 'Completed task', 0),
];
let failList = false;
let createdTask = null;

fetchHandler = async (url, options = {}) => {
  if (url === '/v1/tasks?limit=200') {
    if (failList) return jsonResponse({ detail: 'queue offline' }, false, 503);
    return jsonResponse(taskRows);
  }
  if (url === '/v1/tasks' && options.method === 'POST') {
    createdTask = JSON.parse(options.body);
    const task = makeTask('new-task', 'queued', createdTask.title, createdTask.priority);
    task.task_type = createdTask.task_type;
    taskRows.push(task);
    return jsonResponse(task, true, 201);
  }
  const match = /^\/v1\/tasks\/(.+)\/(pause|resume|cancel)$/.exec(url);
  if (match && options.method === 'POST') {
    const id = decodeURIComponent(match[1]);
    const action = match[2];
    const task = taskRows.find((item) => item.id === id);
    if (!task) return jsonResponse({ detail: 'missing task' }, false, 409);
    task.status = action === 'pause' ? 'paused' : action === 'resume' ? 'queued' : 'cancelled';
    return jsonResponse(task);
  }
  throw new Error(`Unexpected fetch: ${options.method || 'GET'} ${url}`);
};

vm.runInContext([
  script.slice(functionsStart, functionsEnd),
  script.slice(refreshStart, refreshEnd),
  script.slice(reindexStart, reindexEnd),
].join('\n'), context);

const rows = () => tasksList.children;
const actionsFor = (row) => {
  const actions = row.children.find((child) => child.className === 'task-actions');
  return actions ? actions.children.map((button) => button.textContent) : [];
};
const button = (row, label) => {
  const actions = row.children.find((child) => child.className === 'task-actions');
  assert(actions, 'task row must have actions');
  const result = actions.children.find((item) => item.textContent === label);
  assert(result, `missing task action: ${label}`);
  return result;
};

async function main() {
// 1. The real API list is rendered in its existing order with state-specific controls.
await vm.runInContext('loadTasks()', context);
assert.strictEqual(requests[0].url, '/v1/tasks?limit=200');
assert.strictEqual(requests[0].options.cache, 'no-store');
assert.strictEqual(rows().length, 4);
assert.deepStrictEqual(actionsFor(rows()[0]), ['Приостановить', 'Отменить']);
assert.deepStrictEqual(actionsFor(rows()[1]), ['Приостановить']);
assert.deepStrictEqual(actionsFor(rows()[2]), ['Продолжить', 'Отменить']);
assert.deepStrictEqual(actionsFor(rows()[3]), []);
assert(rows()[0].children[1].textContent.includes('В очереди'));
assert(rows()[0].children[1].textContent.includes('приоритет 10'));
assert(tasksStatus.textContent.includes('Показано задач: 4'));

// 2. The manual refresh button uses the same bounded queue endpoint.
requests.length = 0;
await tasksRefresh.click();
assert.strictEqual(requests.length, 1);
assert.strictEqual(requests[0].url, '/v1/tasks?limit=200');

// 3. Pause calls the exposed API action and refreshes the workspace.
requests.length = 0;
await button(rows()[0], 'Приостановить').click();
assert.strictEqual(requests[0].url, '/v1/tasks/task%2F1/pause');
assert.strictEqual(requests[0].options.method, 'POST');
assert.strictEqual(taskRows[0].status, 'paused');
assert.strictEqual(statusRefreshes, 1);
assert.strictEqual(journalRefreshes, 1);

// 4. Resume is available for a paused task and returns it to the queue.
requests.length = 0;
await button(rows()[0], 'Продолжить').click();
assert.strictEqual(requests[0].url, '/v1/tasks/task%2F1/resume');
assert.strictEqual(taskRows[0].status, 'queued');

// 5. Cancellation requires confirmation and uses the exposed cancel action.
requests.length = 0;
confirmHandler = () => false;
await button(rows()[0], 'Отменить').click();
assert.strictEqual(requests.length, 0);
confirmHandler = () => true;
await button(rows()[0], 'Отменить').click();
assert.strictEqual(requests[0].url, '/v1/tasks/task%2F1/cancel');
assert.strictEqual(taskRows[0].status, 'cancelled');

// 6. A failed queue request clears stale rows and reports the API error.
failList = true;
await vm.runInContext('loadTasks()', context);
assert.strictEqual(rows().length, 0);
assert(tasksStatus.textContent.includes('queue offline'));
failList = false;
await tasksRefresh.click();
assert.strictEqual(rows().length, 4);

// 7. The existing reindex action creates only the registered local task type.
requests.length = 0;
createdTask = null;
await queueReindex.click();
assert.deepStrictEqual(createdTask, {
  task_type: 'maintenance.rebuild_knowledge_index',
  title: 'Перестроить локальный индекс знаний',
  priority: 1,
});
assert.strictEqual(taskRows.length, 5);
assert.strictEqual(queueReindex.disabled, false);
assert(!tasksStatus.textContent.includes('не добавлена'));

// 8. An empty queue has an explicit, recoverable state.
taskRows = [];
await vm.runInContext('loadTasks()', context);
assert.strictEqual(rows().length, 1);
assert.strictEqual(rows()[0].textContent, 'Задач пока нет.');
assert(tasksStatus.textContent.includes('Локальная очередь пуста'));

console.log('Task workspace DOM scenarios: 8 OK');
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
