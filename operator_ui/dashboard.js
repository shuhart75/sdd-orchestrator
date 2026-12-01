/* Dashboard JavaScript - Modern compact UI */
'use strict';

// Utilities
const $ = id => document.getElementById(id);
const $$ = selector => document.querySelectorAll(selector);
const node = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
};

const storage = {
  get(k) { try { return sessionStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { sessionStorage.setItem(k, v); } catch {} },
  remove(k) { try { sessionStorage.removeItem(k); } catch {} }
};

// Get token from URL or storage
const fragment = new URLSearchParams(location.hash.slice(1));
let token = fragment.get('token') || storage.get('operator-token') || '';
if (fragment.has('token')) {
  storage.set('operator-token', token);
  history.replaceState(null, '', location.pathname);
}

let latest = null;
let refreshInterval = null;
let notifications = [];

// API client
async function api(path, body, runKey) {
  const headers = { Authorization: 'Bearer ' + token };
  const options = { headers, cache: 'no-store' };

  if (path === '/api/answers' || path === '/api/messages') {
    headers['X-Operator-Run'] = runKey || latest?.run?.key || '';
  }

  if (body !== undefined) {
    options.method = 'POST';
    headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }

  const response = await fetch(path, options);
  const value = await response.json();

  if (!response.ok) {
    const error = new Error(value.error || 'Request failed');
    error.status = response.status;
    throw error;
  }

  return value;
}

// Utility functions
const duration = value => {
  if (!Number.isFinite(value)) return '—';
  const n = Math.max(0, Math.floor(value));
  return [Math.floor(n / 3600), Math.floor(n / 60) % 60, n % 60]
    .map(v => String(v).padStart(2, '0')).join(':');
};

const date = stamp =>
  typeof stamp === 'number' ? new Date(stamp * 1000).toLocaleString('ru-RU') :
  'Время неизвестно';

function toast(text) {
  $('toast').textContent = text;
  $('toast').hidden = false;
  setTimeout(() => $('toast').hidden = true, 5000);
}

// Notification system
function addNotification(type, message) {
  const notif = { type, message, timestamp: Date.now() };
  notifications.push(notif);
  updateNotificationBadge();

  // Auto-clear info notifications after 1 minute
  if (type === 'info') {
    setTimeout(() => {
      const index = notifications.indexOf(notif);
      if (index > -1) {
        notifications.splice(index, 1);
        updateNotificationBadge();
      }
    }, 60000);
  }
}

function updateNotificationBadge() {
  const count = notifications.length;
  $('notification-count').textContent = count;
  $('notification-count').style.display = count > 0 ? 'inline' : 'none';
}

// Tab system
function initTabs() {
  $$('.tab').forEach(tab => {
    tab.addEventListener('click', () => {
      const tabName = tab.dataset.tab;

      $$('.tab').forEach(t => t.classList.remove('active'));
      $$('.tab-pane').forEach(p => p.classList.remove('active'));

      tab.classList.add('active');
      $(`tab-${tabName}`).classList.add('active');
    });
  });
}

// Question panel
function renderQuestions(questions) {
  const panel = $('question-panel');

  if (!questions || questions.length === 0) {
    panel.hidden = true;
    return;
  }

  const question = questions[0]; // Show first question
  panel.hidden = false;

  $('question-title').textContent = 'ВОПРОС:';
  $('question-body').textContent = question.question || 'Загрузка...';

  const actions = $('question-actions');
  actions.replaceChildren();

  for (const option of question.options || []) {
    const btn = node('button', 'btn btn-primary', option);
    btn.addEventListener('click', () => answerQuestion(question.id, option));
    actions.append(btn);
  }

  // Add details button
  const detailsBtn = node('button', 'btn btn-secondary', 'Подробности');
  detailsBtn.addEventListener('click', () => showQuestionDetails(question));
  actions.append(detailsBtn);

  // Add notification
  if (!notifications.find(n => n.message.includes(question.question))) {
    addNotification('question', 'Требуется ответ: ' + question.question);
  }
}

async function answerQuestion(questionId, answer) {
  try {
    const question = latest.questions.find(q => q.id === questionId);
    const receipt = await api('/api/answers', { id: questionId, revision: question.revision, text: answer, explanation: '' });
    if (!receipt.saved || receipt.question_id !== questionId) throw new Error('Ответ не подтверждён сервером');
    toast('Ответ отправлен');
    refresh();
  } catch (err) {
    toast('Ошибка: ' + err.message);
  }
}

function showQuestionDetails(question) {
  alert(JSON.stringify(question.context || question, null, 2));
}

// Hero section
function renderHero(value) {
  const run = value.run;
  const accepted = run.accepted_tasks || 0;
  const total = run.total_tasks || 0;
  const percentage = total ? Math.floor((accepted / total) * 100) : 0;

  // Status title
  const status = run.status || 'unknown';
  const statusLabels = {
    running: 'В работе',
    done: 'Завершено',
    idle: 'Ожидание',
    interrupted: 'Остановлено',
    blocked: 'Заблокировано',
    'waiting-user': 'Ожидает ответа'
  };

  $('status-title').textContent = value.summary || statusLabels[status] || 'Инициализация...';

  // Progress
  $('progress-fill').style.width = percentage + '%';
  $('progress-text').textContent = `${accepted} / ${total} задач выполнено (${percentage}%)`;

  // Run ID
  $('run-id').textContent = run.name || 'Loading...';

  // Project link
  const projectLinks = value.project_links || [];
  const availableLink = projectLinks.find(link => link.available);

  const btn = $('btn-open-project');
  if (availableLink) {
    btn.disabled = false;
    btn.onclick = () => window.open(availableLink.url, '_blank');
  } else {
    btn.disabled = true;
  }
}

// Current task
function renderCurrentTask(value) {
  const tasks = value.tasks || [];
  const currentTask = tasks.find(t => t.status === 'running' || t.status === 'pending');

  const container = $('current-task-content');
  container.replaceChildren();

  if (!currentTask) {
    container.append(node('p', 'empty-state', 'Нет активной задачи'));
    return;
  }

  // Task header
  const header = node('div', 'task-header');
  const taskName = node('div', 'task-name', currentTask.title || currentTask.id);
  header.append(taskName);

  // Task meta
  const meta = node('div', 'task-meta');

  const candidates = currentTask.candidates || [];
  const activeCandidates = candidates.filter(c => c.status === 'running' || c.status === 'pending');

  if (activeCandidates.length > 0) {
    const candidate = activeCandidates[0];
    meta.append(
      node('div', 'task-meta-item', `👤 ${candidate.model || 'Unknown'}`),
      node('div', 'task-meta-item', `📍 ${candidate.stage || 'Unknown'}`)
    );
  }

  header.append(meta);
  container.append(header);

  // Task steps
  if (activeCandidates.length > 0) {
    const candidate = activeCandidates[0];
    const stepsContainer = node('div', 'task-steps');
    const stepsTitle = node('h4', null, 'Шаги выполнения');
    stepsContainer.append(stepsTitle);

    // Determine steps based on stage
    const allSteps = [
      { id: 'planning', label: 'Планирование решения', stage: 'planning' },
      { id: 'execution', label: 'Разработка кода', stage: 'execute' },
      { id: 'checks', label: 'Запуск проверок', stage: 'checks' },
      { id: 'review', label: 'Независимое ревью', stage: 'review' },
      { id: 'acceptance', label: 'Приёмка задачи', stage: 'accepted' }
    ];

    const currentStageIndex = allSteps.findIndex(s => s.stage === candidate.stage);

    allSteps.forEach((step, index) => {
      const stepEl = node('div', 'step');

      let icon, cls;
      if (index < currentStageIndex) {
        icon = '✓';
        cls = 'completed';
      } else if (index === currentStageIndex) {
        icon = '⟳';
        cls = 'active';
      } else {
        icon = '○';
        cls = 'pending';
      }

      stepEl.classList.add(cls);
      stepEl.append(
        node('span', 'step-icon', icon),
        node('span', 'step-text', step.label)
      );

      stepsContainer.append(stepEl);
    });

    container.append(stepsContainer);
  }
}

// System health
async function renderSystemHealth(value) {
  // Observers
  const observers = value.observers || {};
  renderObservers(observers);

  // Self-healing
  await renderSelfHealing();

  // Controller
  renderController(value);

  // Services
  renderServices(value);
}

function renderObservers(observers) {
  const statusEl = $('observers-status');
  const detailsEl = $('observers-details');

  const results = observers.results || {};
  const progress = results.progress;
  const scope = results.scope;

  let status = 'OK';
  let statusClass = 'ok';

  if (!progress || !scope) {
    status = '—';
    statusClass = '';
  } else if (progress.status === 'unavailable' || scope.status === 'unavailable') {
    status = 'Error';
    statusClass = 'error';
  } else if (progress.status === 'concern' || scope.status === 'concern') {
    status = 'Warning';
    statusClass = 'warning';
  }

  statusEl.textContent = status;
  statusEl.className = 'health-status ' + statusClass;

  detailsEl.replaceChildren();

  if (progress && scope) {
    detailsEl.append(
      node('p', null, `Прогресс: ${progress.status}`),
      node('p', null, `Соответствие: ${scope.status}`)
    );

    // Count sessions from execution
    const operations = latest?.execution?.operations || [];
    const llmSessions = operations.filter(op => op.kind === 'llm' && op.current !== false);
    detailsEl.append(node('p', 'muted', `📊 ${llmSessions.length} активных сессий`));
  } else {
    detailsEl.append(node('p', 'muted', 'Нет подтверждённых результатов аудиторов'));
  }
}

async function renderSelfHealing() {
  const statusEl = $('selfheal-status');
  const detailsEl = $('selfheal-details');

  try {
    // Try to fetch self-healing stats
    const stats = await api('/api/self-healing-stats');

    if (stats.enabled) {
      statusEl.textContent = 'Active';
      statusEl.className = 'health-status ok';

      detailsEl.replaceChildren();
      detailsEl.append(
        node('p', null, `Правил: ${stats.rules_enabled || 0} активных`),
        node('p', null, `Предотвращено: ${stats.incidents_prevented || 0} инцидентов`)
      );
    } else {
      statusEl.textContent = 'Disabled';
      statusEl.className = 'health-status';
      detailsEl.replaceChildren();
      detailsEl.append(node('p', 'muted', 'Система отключена'));
    }
  } catch (err) {
    // Endpoint doesn't exist yet or error
    statusEl.textContent = '—';
    statusEl.className = 'health-status';
    detailsEl.replaceChildren();
    detailsEl.append(node('p', 'muted', 'Данные недоступны'));
  }
}

function renderController(value) {
  const statusEl = $('controller-status');
  const detailsEl = $('controller-details');

  const run = value.run || {};
  const operations = value.execution?.operations || [];

  const runtime = value.management?.runtime || {};
  let status = runtime.active ? 'Работает' : 'Остановлен';
  let statusClass = runtime.active ? 'ok' : '';

  if (run.status === 'blocked') {
    status = 'Blocked';
    statusClass = 'warning';
  }

  statusEl.textContent = status;
  statusEl.className = 'health-status ' + statusClass;

  detailsEl.replaceChildren();
  detailsEl.append(
    node('p', null, `Операций: ${operations.length}`),
    node('p', 'muted', `Статус: ${run.status || 'unknown'}`)
  );
  if (runtime.runtime_revision) detailsEl.append(node('p', 'muted', 'Ревизия: ' + runtime.runtime_revision.slice(0, 12)));
}

function renderServices(value) {
  const statusEl = $('services-status');
  const detailsEl = $('services-details');

  const projectLinks = value.project_links || [];
  const activeServices = projectLinks.filter(link => link.available);

  if (activeServices.length > 0) {
    statusEl.textContent = `${activeServices.length}`;
    statusEl.className = 'health-status ok';

    detailsEl.replaceChildren();
    activeServices.forEach(service => {
      const serviceEl = node('p', null);
      const link = node('a', null, service.url);
      link.href = service.url;
      link.target = '_blank';
      link.style.color = 'var(--accent)';
      serviceEl.append(link);
      detailsEl.append(serviceEl);
    });
  } else {
    statusEl.textContent = '0';
    statusEl.className = 'health-status';
    detailsEl.replaceChildren();
    detailsEl.append(node('p', 'muted', 'Нет запущенных сервисов'));
  }
}

// Task list
function renderTaskList(value) {
  const tasks = value.tasks || [];
  const container = $('task-list');
  container.replaceChildren();

  if (tasks.length === 0) {
    container.append(node('p', 'empty-state', 'Нет задач'));
    return;
  }

  tasks.forEach(task => {
    const item = node('div', 'task-item');

    let icon = '○';
    if (task.accepted) icon = '✓';
    else if (task.status === 'running') icon = '⟳';
    else if (task.status === 'blocked') icon = '!';

    const iconEl = node('span', 'task-status-icon', icon);
    const info = node('div', 'task-info');
    info.append(
      node('h4', null, task.title || task.id),
      node('p', null, `Статус: ${task.status || 'unknown'}`)
    );

    item.append(iconEl, info);
    container.append(item);
  });
}

// Project brief
function renderProjectBrief(value) {
  const container = $('project-brief');
  container.replaceChildren();

  const run = value.run || {};

  if (value.task_brief) {
    container.append(node('pre', null, JSON.stringify(value.task_brief, null, 2)));
  } else {
    container.append(node('p', 'empty-state', 'Постановка задачи недоступна'));
  }
}

// Chat
function renderChat(value) {
  const container = $('chat-messages');
  container.replaceChildren();
  for (const message of value.dialogue || []) {
    const item = node('article', 'chat-message');
    item.append(node('p', null, message.text || ''), node('p', 'muted', message.status || 'unknown'));
    container.append(item);
  }
  if (!container.childElementCount) container.append(node('p', 'empty-state', 'Нет сохранённых сообщений'));
}

function initChat() {
  const form = $('chat-form');
  form.addEventListener('submit', async (e) => {
    e.preventDefault();

    const text = $('chat-input').value;
    const kind = $('chat-kind').value;

    if (!text.trim()) return;

    try {
      const draft = { id: crypto.randomUUID().replaceAll('-', ''), text, kind };
      const receipt = await api('/api/messages', draft);
      if (!receipt.saved || receipt.id !== draft.id) throw new Error('Сообщение не подтверждено сервером');
      $('chat-input').value = '';
      toast('Сообщение отправлено');
      refresh();
    } catch (err) {
      toast('Ошибка: ' + err.message);
    }
  });
}

// Control actions
function initControls() {
  $('btn-stop').addEventListener('click', () => controlAction('stop'));
  $('btn-diagnostics').addEventListener('click', () => controlAction('diagnostics'));
  $('action-resume').addEventListener('click', () => controlAction('resume'));
  $('action-stop').addEventListener('click', () => controlAction('stop'));
  $('action-restart').addEventListener('click', () => controlAction('restart'));
  $('action-new').addEventListener('click', () => controlAction('new'));
  $('action-export').addEventListener('click', () => controlAction('export'));
}

async function controlAction(action) {
  try {
    if (!confirm('Отправить команду: ' + action + '?')) return;
    const payload = { id: crypto.randomUUID().replaceAll('-', ''), action, revision: latest.management.revision };
    const result = await api('/api/actions', payload);
    if (!result.accepted || result.id !== payload.id) throw new Error('Команда не подтверждена сервером');
    toast('Команда принята; результат смотрите в основном интерфейсе');
    refresh();
  } catch (err) {
    toast('Ошибка: ' + err.message);
  }
}

// Logs
function initLogs() {
  $('btn-show-logs').addEventListener('click', async () => {
    try {
      const logs = await api('/api/log');  // Use /api/log
      $('log-display').textContent = logs.text || 'Нет данных';
      $('log-display').hidden = false;
    } catch (err) {
      toast('Ошибка загрузки логов: ' + err.message);
    }
  });
}

// Main refresh
async function refresh() {
  if (refresh.pending) return;
  refresh.pending = true;
  try {
    const value = await api('/api/state');  // Use /api/state instead of /api/status
    latest = value;

    renderQuestions(value.questions);
    renderHero(value);
    renderCurrentTask(value);
    await renderSystemHealth(value);
    renderTaskList(value);
    renderProjectBrief(value);
    renderChat(value);

  } catch (err) {
    console.error('Refresh error:', err);
    toast('Ошибка обновления: ' + err.message);
  } finally {
    refresh.pending = false;
  }
}

// Notification toggle
$('notification-bell').addEventListener('click', () => {
  const dropdown = $('notification-dropdown');
  dropdown.hidden = !dropdown.hidden;
});

// Initialize
document.addEventListener('DOMContentLoaded', () => {
  initTabs();
  initChat();
  initControls();
  initLogs();

  refresh();
  refreshInterval = setInterval(refresh, 3000);
});
