'use strict';
const $ = id => document.getElementById(id);
const fragment = new URLSearchParams(location.hash.slice(1));
if (fragment.has('token')) {
  sessionStorage.setItem('operator-token', fragment.get('token'));
  history.replaceState(null, '', location.pathname + location.search);
}
const params = new URLSearchParams(location.search);
let project = params.get('project'), task = params.get('task');
let activeView = params.get('view') === 'active' && !project && !task;
let model, generation = 0, polling = false, busy = false, rendered = '', folder = '', pickerPath = '';
const labels = {waiting:'Нужен ответ', queued:'В очереди', running:'В работе', initialized:'Подготовка',
  planning:'Планирование', blocked:'Заблокировано', failed:'Ошибка', interrupted:'Остановлено',
  stopped:'Остановлено', complete:'Завершено', pending:'Ожидает', done:'Принято',
  accepted:'Проверено, ожидает интеграции', succeeded:'Завершено'};
let diagnosticHistoryTask = null;
let replyingTo = null;
const diagnosticTransfers = new Set();
const questionSubmissions = new Map();
const expandedMessages = new Set();
const observedTasks = new Map();
let lastTaskSample = null;
const actionNames = {new:'Создать поручение', message:'Передать уточнение', stop:'Остановить', resume:'Продолжить',
  preview:'Запустить стенд', export:'Экспортировать результат'};
const uuid = () => crypto.randomUUID().replaceAll('-','');
function node(tag,text,cls) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}
function disclosure(key, label) {
  const details = node('details');
  details.dataset.disclosure = key;
  details.append(node('summary',label));
  return details;
}
function button(label, callback, cls) {
  const b = node('button',label,cls);
  b.type = 'button';
  b.onclick = async () => {
    b.disabled = true;
    try { await callback(); } catch(error) { notice(error.message); } finally { b.disabled = false; }
  };
  return b;
}
function notice(message) { $('notice').textContent = message; }
async function api(path, payload) {
  const options = {headers:{Authorization:'Bearer ' + sessionStorage.getItem('operator-token')}, cache:'no-store'};
  if (payload) {
    options.method = 'POST';
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(payload);
  }
  const response = await fetch(path,options);
  const data = await response.json();
  if (!response.ok) throw Error(data.error || 'Запрос не выполнен.');
  return data;
}
function pendingQuestions(detail) {
  const entries = (detail?.questions || []).map(question => ({question, operation:null}));
  for (const op of detail?.operations || []) {
    if (op.status === 'waiting' && op.question) entries.push({question:op.question, operation:op.id});
  }
  return entries.map(({question,operation}) => ({
    question, operation,
    key: JSON.stringify([project,task,operation,question.id,question.revision]),
    id: 'chat-question-' + (operation ? operation + '-' : '') + question.id,
    free: !operation || ['folder','file','text'].includes(question.kind),
  }));
}
function externalWaits(detail) {
  if (!['running','waiting'].includes(detail?.general?.status)) return [];
  return (detail.general.plan?.steps || []).filter(step => step.status === 'external' && step.wait);
}
function draftKey() {
  if (replyingTo) {
    const {question,operation} = replyingTo;
    return operation ? 'wizard:' + question.id : 'answer:' + task + question.id + question.revision;
  }
  return 'sdd-draft:' + project + '/' + (task || 'project');
}
function navigate(p,t=null,showActive=false) {
  generation++; project=p; task=t; activeView=showActive; model=null; rendered='';
  replyingTo = null;
  const query = new URLSearchParams();
  if (p) query.set('project',p);
  if (t) query.set('task',t);
  if (activeView) query.set('view','active');
  history.replaceState(null,'','/?' + query);
  $('entry').value = sessionStorage.getItem(draftKey()) || '';
  $('currentAssignments').hidden=true;
  $('assignments').hidden=true;
  $('diagnosticControls').hidden = true;
  toggleChat(false); notice(''); $('view').replaceChildren(); $('messages').replaceChildren();
  $('composer').hidden = true;
  document.querySelector('main').scrollTop = 0;
  return refresh();
}
async function refresh() {
  const scope = ++generation;
  try {
    const query = new URLSearchParams();
    if (project) query.set('project',project);
    if (task) query.set('task',task);
    const data = await api('/api/workspace?' + query);
    if (scope !== generation) return;
    observeTaskCompletions(data.tasks);
    if (!activeView && !project && data.projects.length) {
      const preferred = data.tasks.find(t => t.id === data.selected);
      return navigate(preferred?.project || data.projects[0].id, preferred?.id);
    }
    model = data;
    const signature = JSON.stringify(data, (k,v) => k === 'projected_at' ? undefined : v);
    if (signature !== rendered) {
      render();
      rendered = signature;
    }
  } catch(error) {
    if (scope === generation) {
      notice(error.message + ' Данные на экране могли устареть.');
      if ($('monitorTitle')) $('monitorTitle').textContent = 'Фоновый наблюдатель · нет свежих данных';
      if ($('assignmentStatus')) {
        $('assignmentStatus').dataset.state = 'unknown';
        $('assignmentStatusLabel').textContent = 'Нет свежих данных';
        $('assignmentStatusDetail').hidden = true;
      }
      rendered = '';
    }
  }
}
async function command(action, extra={}, id) {
  if (busy) return;
  const target = {project, task};
  const payload = {...target, action, ...extra};
  if (action === 'new' && !('base' in extra) && !$('baseChoice').hidden) payload.base = $('base').value || null;
  const signature = JSON.stringify(payload);
  let pending = JSON.parse(sessionStorage.getItem('workspace-command') || 'null');
  if (!pending || pending.signature !== signature || (id && id !== pending.id)) {
    pending = {id:id || uuid(),signature};
    sessionStorage.setItem('workspace-command',JSON.stringify(pending));
  }
  busy = true;
  try {
    const receipt = await api('/api/workspace',{...payload,id:pending.id});
    sessionStorage.removeItem('workspace-command');
    if (project === target.project && task === target.task) {
      if (receipt.removed) await navigate(null);
      else if (receipt.task) await navigate(project,receipt.task);
      else if (receipt.project) await navigate(receipt.project);
      else await refresh();
    }
    return receipt;
  } finally { busy = false; }
}
function toggleChat(open) {
  document.querySelector('.shell').classList.toggle('chat-open',open);
  $('chatToggle').setAttribute('aria-expanded',String(open));
  $('chatToggle').textContent = open ? 'К работе' : 'Чат';
}
$('chatToggle').onclick = () => toggleChat($('chatToggle').getAttribute('aria-expanded') === 'false');
function focusChat(id) {
  toggleChat(true);
  const target = $(id);
  target?.focus({preventScroll:true});
  target?.scrollIntoView({block:'nearest'});
}
function goToResult() {
  if ($('assignment-result')) focusChat('assignment-result');
  else {
    toggleChat(false);
    if (model?.detail?.run) return openAssignment('results');
    $('assignment-complete')?.scrollIntoView({block:'nearest'});
  }
}
function observeTaskCompletions(tasks) {
  const notices = $('completionNotices');
  for (const row of tasks) {
    const completed = Boolean(row.completed_at);
    const before = observedTasks.get(row.id);
    observedTasks.set(row.id, completed);
    if (!completed || row.archived || lastTaskSample == null || before ||
        (before === undefined && row.completed_at < lastTaskSample)) continue;
    const entry = node('div',null,'completion-notice');
    entry.append(node('strong','Поручение завершено'),node('p',row.name));
    const actions = toolsBox();
    actions.append(button('К итогу',async()=>{
      if (project !== row.project || task !== row.id) await navigate(row.project,row.id);
      await goToResult();
      entry.remove();
    },'link'),button('Закрыть',()=>entry.remove(),'link'));
    entry.append(actions);
    notices.append(entry);
  }
  lastTaskSample = Date.now()/1000;
}
function toolsBox() { return node('div','','tools'); }
function taskCard(t) {
  const row = button('',()=>navigate(t.project,t.id),'task');
  const completed = t.completed_at;
  const status = completed ? 'Завершено' : labels[t.status] || t.status;
  const style = completed ? ' done' : t.status === 'waiting' ? ' wait' : '';
  row.append(node('strong',t.name));
  row.append(node('span',status,'pill' + style));
  if (t.attention?.length) row.append(node('span','Требует внимания · '+t.attention[0],'step-count'));
  if (t.total) row.append(node('small','Принято задач: ' + t.accepted + ' из ' + t.total,'step-count'));
  return row;
}
async function submitQuestion(entry, text, index) {
  const {question,operation,key} = entry;
  const target = {project,task};
  if (questionSubmissions.get(key)?.locked) return;
  const draft = replyingTo?.key === key ? draftKey() : null;
  questionSubmissions.set(key,{locked:true,message:'Сохраняем ответ…'});
  render();
  try {
    const payload = operation ? {action:'reply',operation,question:question.id,value:index ?? text}
                              : {action:'answer',question:question.id,revision:question.revision,text};
    const result = await api('/api/workspace',{...target,...payload});
    if (result.saved !== true) throw Error('Сервер не подтвердил сохранение ответа.');
    questionSubmissions.set(key,{locked:true,saved:true,message:'Ответ сохранён: '+text});
    if (draft) sessionStorage.removeItem(draft);
  } catch(error) {
    questionSubmissions.set(key,{locked:false,message:'Не удалось сохранить ответ. ' + error.message});
  }
  if (target.project === project && target.task === task) {
    render();
    rendered = '';
    await refresh();
  }
}
function drawSignals(container, signals) {
  const titles = {attention:'Требует внимания', watching:'Контроллер разбирается', closed:'Закрыто'};
  const archive = disclosure('closed-signals','Закрытые сигналы');
  for (const signal of signals) {
    const box = node('section','',signal.status==='attention'?'panel focus wait':'panel');
    box.append(node('small',titles[signal.status]),node('h2',signal.title),node('p',signal.detail));
    const history = disclosure('signal:'+(signal.id ?? JSON.stringify([signal.kind,signal.title])),
      'История сигнала');
    for (const item of signal.history) history.append(node('p',new Date(item.at*1000).toLocaleString()+' · '+item.detail));
    box.append(history);
    if (signal.status==='closed') archive.append(box);
    else {
      box.append(button('Обсудить с агентом',async()=>{
        const text='Объясни сигнал «'+signal.title+'». '+signal.detail+' Что уже проверено и что делать дальше?';
        if (matchMedia('(max-width: 880px)').matches) toggleChat(true);
        await command('chat',{text});
      }));
      container.append(box);
    }
  }
  if (archive.children.length>1) container.append(archive);
}
function drawConversationStatus(container, questions, waits) {
  if (!questions.length && !waits.length) return;
  const strip = node('div','','conversation-status');
  if (questions.length) {
    strip.append(node('strong','Нужен ваш ответ' + (questions.length > 1 ? ' · '+questions.length : '')),
      button('К вопросу в чате',()=>focusChat(questions[0].id),'link'));
  } else {
    strip.append(node('strong','Контроллер проверяет внешнее условие'),
      button('Посмотреть в чате',()=>focusChat('chat-wait-'+waits[0].id),'link'));
  }
  container.append(strip);
}
function assignmentStatus(row, detail, questions, waits) {
  const {general, run, runtime} = detail;
  const creation = detail.operations.find(op => op.id === row.id);
  const status = general?.status || run?.status || row.status;
  if (run ? run.ready : row.completed_at || status === 'succeeded') {
    return {state:'done', label:'Завершено'};
  }
  if (questions.length) return {state:'wait', label:'Ждёт ответа'};
  const starting = detail.operations.find(op => ['new','resume','restart'].includes(op.action)
    && ['queued','running'].includes(op.status));
  if (starting?.status === 'queued') return {state:'queued', label:'В очереди'};
  if (run) {
    if (!runtime?.active && starting) return {state:'active', label:'Запускается'};
    if (status === 'blocked') return {state:'failed', label:'Заблокировано'};
    if (status === 'failed') return {state:'failed', label:'Ошибка'};
    if (!runtime?.active) return {state:'stopped', label:'Остановлено'};
    if (detail.execution.telemetry_stale || detail.execution.telemetry_incomplete) {
      return {state:'unknown', label:'Контроллер запущен', text:'Нет свежих данных о работе'};
    }
    const current = detail.stages.find(stage => stage.status === 'running');
    const finalAcceptance = run.total_tasks > 0 && run.accepted_tasks === run.total_tasks;
    return {state:'active', label:'В работе', text:current?.title ||
      (finalAcceptance ? 'Итоговая приёмка' : 'Подготовка')};
  }
  if (status === 'blocked') return {state:'failed', label:'Проверка заблокирована'};
  if (status === 'failed') return {state:'failed', label:'Ошибка',
    text:general?.failure?.role === 'decision' ? 'Согласование плана' : ''};
  if (['stopped','interrupted'].includes(status)) return {state:'stopped', label:'Остановлено'};
  if (status === 'running') {
    const current = general?.plan?.steps.find(step => ['running','review','reconcile'].includes(step.status));
    if (waits.length && !current) return {state:'wait', label:'Ожидает внешнего условия'};
    const phases = {planning:general?.plan?.approval ? 'Согласование плана' : 'Подготовка плана',
      execution:'Выполнение плана', review:'Итоговая проверка', preparation:'Подготовка запуска'};
    return {state:'active', label:'В работе', text:current?.title || phases[creation?.phase]};
  }
  if (status === 'queued') return {state:'queued', label:'В очереди'};
  return {state:'unknown', label:'Статус уточняется'};
}
function drawAssignmentStatus(container, row, detail, questions, waits) {
  const {state, label, text} = assignmentStatus(row, detail, questions, waits);
  const status = node('div',null,'assignment-status');
  status.id = 'assignmentStatus';
  status.dataset.state = state;
  const header = node('div',null,'assignment-status-row');
  const title = node('strong',label,'assignment-status-label');
  title.id = 'assignmentStatusLabel';
  const total = detail.run?.total_tasks ?? row.total;
  const accepted = detail.run?.accepted_tasks ?? row.accepted;
  const units = detail.run ? 'задач' : 'шагов';
  header.append(title);
  if (total > 0) header.append(node('span','Принято '+units+' '+accepted+' из '+total));
  status.append(header);
  const stage = node('small',text);
  stage.id = 'assignmentStatusDetail';
  stage.hidden = !text;
  status.append(stage);
  if (total > 0 || state === 'active') {
    const bar = node('progress',null,'assignment-progress');
    bar.setAttribute('aria-label', total > 0 ? 'Принято '+units : label);
    if (total > 0) {
      bar.max = total;
      bar.value = accepted;
    }
    status.append(bar);
  }
  container.append(status);
}
function monitorSummary(d) {
  const panel = node('div','','panel');
  const monitor = d.monitor || {};
  const statuses = {active:'наблюдает', pending:'ожидает первой проверки', stale:'давно не обновлялся', error:'проверка не удалась'};
  const title=node('strong','Фоновый наблюдатель · '+(statuses[monitor.status] || 'нет данных'));
  title.id='monitorTitle'; panel.append(title);
  if (monitor.checked_at) panel.append(node('small','Последняя успешная проверка поручения · '+reportDate({created_at:monitor.checked_at}),'step-count'));
  const diagnostic = monitor.diagnostics || {};
  const report = diagnostic.report;
  const reportStatus = report?.historical ? 'предыдущая попытка' : report?.problem || 'ошибка в сводке не указана';
  let summary = report ? 'Диагностика от '+reportDate({created_at:report.at})+' · '+reportStatus
                       : 'Диагностический отчёт пока не проверен';
  if (['queued','running'].includes(diagnostic.collection)) summary += ' · идёт сбор нового отчёта';
  if (diagnostic.issue) summary += ' · '+diagnostic.issue;
  panel.append(node('small',summary,'step-count'));
  return panel;
}
function updateDiagnosticButton(detail) {
  $('diagnosticControls').hidden = !detail || !(detail.run || detail.general);
  const collecting = sessionStorage.getItem(diagnosticDownloadKey()) || detail?.operations.some(
    operation => operation.action === 'diagnostics' && ['queued', 'running', 'waiting'].includes(operation.status));
  const control = $('downloadNewDiagnostics');
  control.disabled = Boolean(collecting);
  control.textContent = collecting ? 'Готовим отчёт…' : 'Скачать новую диагностику';
}

$('downloadNewDiagnostics').onclick = async () => {
  const detail = model?.detail;
  const control = $('downloadNewDiagnostics');
  if (!detail || control.disabled) return;
  const key = diagnosticDownloadKey();
  const id = uuid();
  sessionStorage.setItem(key, id);
  updateDiagnosticButton(detail);
  try {
    await api('/api/workspace', {project, task, action:'diagnostics', revision:detail.revision, id});
    if (key === diagnosticDownloadKey()) await refresh();
  } catch (error) {
    if (sessionStorage.getItem(key) === id) sessionStorage.removeItem(key);
    if (key === diagnosticDownloadKey()) {
      updateDiagnosticButton(model?.detail);
      notice(error.message);
    }
  }
};

async function finishDiagnosticDownload(operation, key) {
  if (diagnosticTransfers.has(operation.id)) return;
  diagnosticTransfers.add(operation.id);
  try {
    await downloadArtifact(operation);
  } catch (error) {
    if (key === diagnosticDownloadKey()) notice(error.message);
  } finally {
    diagnosticTransfers.delete(operation.id);
    if (sessionStorage.getItem(key) === operation.id) sessionStorage.removeItem(key);
    if (key === diagnosticDownloadKey()) updateDiagnosticButton(model?.detail);
  }
}

function standControls(stand, revision, ready) {
  const block = node('div',null,'assignment-stand');
  const actions = toolsBox();
  const links = stand.links.filter(link=>link.available);
  for (const item of links) {
    const link = node('a','Открыть стенд ↗','stand-link');
    link.href = item.url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.title = item.url;
    actions.append(link);
  }
  if (stand.can_start) actions.append(button('Запустить стенд',()=>command('preview',{revision})));
  if (stand.can_stop) actions.append(button('Остановить стенд',()=>command('stop',{revision})));
  if (actions.childElementCount) block.append(actions);
  let status;
  if (stand.starting) status = 'Стенд запускается…';
  else if (!links.length && stand.links.some(link=>link.checking)) status = 'Проверяем доступность стенда…';
  else if (!links.length && stand.links.some(link=>link.running)) status = 'Стенд недоступен';
  else if (!actions.childElementCount && !stand.error) status = ready ? 'Веб-стенд для этого поручения не сохранён.'
    : 'Адрес стенда появится после запуска веб-сервиса.';
  if (status) block.append(node('small',status));
  if (stand.error) block.append(node('p',stand.error,'muted'));
  return block;
}

function attachStepEvidence(step) {
  const owner = {project,task};
  const input = node('input');
  input.type = 'file';
  input.accept = '.json,.txt,.md,application/json,text/plain,text/markdown';
  input.onchange = async () => {
    const file = input.files[0];
    if (!file) return;
    try {
      if (file.size > 256000) throw Error('Выберите текстовый отчёт размером до 256 КБ.');
      const text = await file.text();
      await api('/api/workspace',{...owner,action:'attach-general-evidence',step:step.id,name:file.name,text});
      if (owner.project === project && owner.task === task) {
        notice('Отчёт сохранён для проверки шага.');
        await refresh();
      }
    } catch (error) { notice(error.message); }
  };
  input.click();
}

function drawDetail(container,d,questions,waits,completedAt) {
  let materials;
  if (completedAt) {
    const result = node('section',null,'assignment-complete');
    result.id = 'assignment-complete';
    result.append(node('h2','✓ Поручение завершено'),node('small',chatDate.format(new Date(completedAt*1000))));
    if (d.general && d.operations.some(op=>op.id === task && op.result))
      result.append(button('К итогу в чате',goToResult,'link'));
    else result.append(button('Открыть результат',()=>openAssignment('results'),'link'));
    container.append(result);
  } else drawConversationStatus(container,questions,waits);
  const sections = toolsBox();
  sections.classList.add('assignment-actions');
  sections.append(button('Постановка задачи',()=>openAssignment('brief')));
  if (d.run) {
    sections.append(button('Результат и доказательства',()=>openAssignment('results')),
      button('Что изменилось',()=>openAssignment('changes')));
  }
  if (d.run?.ready || d.general?.status === 'succeeded')
    sections.append(button('Сохранить как шаблон',()=>saveAssignmentTemplate()));
  if (d.stand) container.append(standControls(d.stand,d.revision,d.run.ready));
  container.append(sections);
  const active = d.operations.filter(o=>['waiting','running','queued'].includes(o.status));
  const latest = d.operations[0];
  if (!d.general && latest && latest.action !== 'diagnostics' && (latest.error || latest.notice))
    container.append(node('p',latest.error || latest.notice,'panel'));
  if (d.run) {
    const box = node('section','','panel assignment-plan');
    box.append(node('h2', d.run.ready ? 'Этапы поручения' : (d.runtime.active ? d.summary : 'Контроллер остановлен')));
    const steps = node('ol','','steps');
    for (const stage of d.stages) {
      const li = node('li',null,
        stage.status === 'done' ? 'finished' : stage.status === 'running' && d.runtime.active ? 'current' : '');
      if (li.className === 'current') li.setAttribute('aria-current','step');
      const label = (stage.status === 'done' ? '✓ ' : '') + stage.title;
      li.append(stage.id === 'approval' ? node('span',label) :
        button(label,()=>openAssignment('journal','stage:'+stage.id),'link'));
      li.title = stage.description; steps.append(li);
    }
    const completed = d.stages.filter(s=>s.status==='done').length;
    box.append(steps,node('p','Завершено этапов: ' + completed + ' из ' + d.stages.length +
      ' · осталось ' + (d.stages.length-completed)),node('p','Принято задач: ' + d.run.accepted_tasks + ' из ' + d.run.total_tasks +
      ' · осталось ' + Math.max(0, d.run.total_tasks - d.run.accepted_tasks)));
    if (d.run.accepted_tasks && d.run.accepted_tasks === d.run.total_tasks && !d.run.ready)
      box.append(node('p','Все задачи приняты. Итоговая приёмка ещё не завершена.'));
    const operations = d.execution.operations.filter(op=>op.current && d.runtime.active && op.purpose !== 'observation');
    if (operations.length) box.append(node('h3','Что выполняется сейчас'));
    for (const op of operations) {
      const activity = op.activity || {};
      const operation = node('section');
      operation.append(node('p',[op.title,op.model].filter(Boolean).join(' · ')));
      const current = activity.pending_actions || [];
      if (current.length) operation.append(node('small',current.join(' · ')));
      else if (activity.recent_events?.length) operation.append(node('small',activity.recent_events.at(-1).action));
      box.append(operation);
    }
    if (d.runtime.active) {
      for (const item of d.tasks) {
        for (const candidate of item.candidates || []) {
          const wait = candidate.resource_wait;
          if (wait?.state === 'waiting') {
            box.append(node('p',item.title + ' · ' + candidate.model + ' ждёт ' +
              (wait.resources || []).join(', ') + (wait.holder ? ' · занято ' + wait.holder : '')));
          }
        }
      }
    }
    for (const id of new Set(d.service_retries || [])) {
      const retry = d.tasks.find(item=>item.id === id);
      const stage = retry?.status === 'running' ? 'в работе' : 'в очереди';
      box.append(node('p','Повторная проверка стенда: задача «' + (retry?.title || id) + '» ' + stage +
        '. На прежний вопрос о стенде отвечать не нужно.'));
    }
    if (d.execution.telemetry_stale || d.execution.telemetry_incomplete) box.append(node('p','Нет свежего подтверждения активности.'));
    const event = d.controller_events.at(-1);
    if (event) box.append(node('small',new Date(event.at*1000).toLocaleString() + ' · ' + event.message));
    container.append(box);
    const controls = toolsBox();
    const actions = [];
    if (d.runtime.controllable && !d.stand?.can_stop) actions.push('stop');
    if (!d.runtime.active && !active.some(op=>['new','resume','restart'].includes(op.action)) && !d.run.ready) actions.push('resume');
    if (d.run.ready) actions.push('export');
    for (const action of actions) controls.append(button(actionNames[action],()=>command(action,{revision:d.revision})));
    container.append(controls);
    if (d.run.ready) container.append(node('p','Рабочая копия результата: ' + d.workdir));
    if (d.tasks.length) {
      const list=node('ul');
      for (const t of d.tasks) {
        const acceptedAt = t.integrated_at ? ' · ' + new Date(t.integrated_at * 1000).toLocaleString('ru-RU') : '';
        const row = node('li');
        row.append(button(t.title,()=>openAssignment('journal',t.id),'link'),
          node('small',(labels[t.status] || t.status) + acceptedAt));
        if (t.error && ['blocked', 'waiting-user'].includes(t.status)) row.append(node('p', t.error));
        if (t.resolved_errors?.length) {
          const history = disclosure('resolved:'+t.id,'Устранённые ошибки');
          for (const entry of t.resolved_errors) history.append(node('p', entry.message));
          row.append(history);
        }
        list.append(row);
      }
      container.append(node('h2','План поручения'),list);
    }
  } else {
    const op=d.operations.find(op=>op.action==='new');
    if (d.general && op) {
      const panel = node('section','','panel assignment-plan');
      const names = {planning:'Планировщик',execution:'Исполнитель',research:'Исследование',decision:'Аудитор уточнений',review:'Аудитор результата'};
      const statuses = {running:'работает',finished:'сеанс завершён',succeeded:'результат принят',
        failed:'ошибка',stopped:'остановлен',started:'сеанс запускался'};
      const plan = d.general.plan;
      panel.append(node('h2',plan?.steps.length ? 'План поручения' : 'Подготовка плана'));
      if (plan?.steps.length) {
        const stages = node('ol','','general-steps');
        const states = {pending:'В очереди',running:'Выполняется',review:'Проверка результата',
          question:'Нужен ответ',external:'Ожидание внешнего события',reconcile:'Проверка после прерывания',
          blocked:'Проверка заблокирована',done:'Принято'};
        for (const step of plan.steps) {
          const row = node('li','',step.status);
          row.dataset.scrollAnchor = 'step:'+step.id;
          const working = op.status === 'running' || op.status === 'waiting';
          let title = states[step.status];
          if (!working && ['running','external','question'].includes(step.status)) title = 'Прервано';
          else if (step.status === 'question' && !questions.length) title = 'Контроллер проверяет шаг';
          row.append(button(step.title,()=>openAssignment('journal',step.id),'link'),node('small',title+' · '+(
            step.operation?'Контроллер':['review','reconcile'].includes(step.status)?'Аудитор':
              step.mode==='read'?'Исследователь':'Исполнитель')));
          if (step.parent_step) {
            const parent = plan.steps.find(item => item.id === step.parent_step);
            if (parent) row.append(node('small', 'Подшаг · ' + parent.title));
          }
          if (step.updated_at) row.append(node('small',chatDate.format(new Date(step.updated_at*1000))));
          const details = disclosure('step-details:'+step.id,'Критерий и результат');
          details.append(node('p',step.check));
          if (step.result || step.candidate) details.append(node('p',step.result || step.candidate));
          if (step.recovery_note) details.append(node('p',step.recovery_note));
          if (step.attached_evidence) details.append(node('p','Отчёт для проверки · '+step.attached_evidence.name));
          if (d.general.resume_label && step.status !== 'done')
            details.append(button('Прикрепить отчёт к шагу',()=>attachStepEvidence(step)));
          row.append(details); stages.append(row);
        }
        panel.append(stages);
        if (plan.sources.length) {
          materials = disclosure('plan-sources','Использованные материалы');
          materials.append(node('p',plan.sources.join('\n'),'task-text'));
        }
      }
      if (d.general.resume_label)
        panel.append(button(d.general.resume_label,()=>command('resume-general')));
      const problem = d.general.failure;
      if (problem) panel.append(node('p',[names[problem.role],problem.message].filter(Boolean).join(' · ')));
      else if (op.error) panel.append(node('p',op.error));
      for (const role of Object.keys(names)) {
        const state = d.general.roles[role];
        if ((!plan?.steps.length && state) || (role === 'review' && !plan?.steps.length))
          panel.append(node('p',names[role]+' · '+(statuses[state?.status] || 'ещё не запускался')));
      }
      for (const item of op.activity || []) panel.append(node('small',
        (names[item.role] || item.role)+' · ответов инструментов '+item.results+' из '+item.calls+
        ' · '+Math.floor(item.elapsed)+' с','step-count'));
      if (['queued','running','waiting'].includes(op.status))
        panel.append(button('Остановить поручение',()=>command('cancel',{operation:op.id})));
      container.append(panel);
    } else if (op) container.append(node('p',op.messages?.at(-1) || labels[op.status] || op.status));
  }
  container.append(monitorSummary(d));
  drawSignals(container,(d.signals || []).filter(signal=>!['decision','external'].includes(signal.kind)));
  const artifacts = d.operations.filter(op=>op.artifact && op.status==='succeeded');
  const reports = artifacts.filter(op=>op.action==='diagnostics');
  const key = diagnosticDownloadKey();
  const requested = d.operations.find(op=>op.id===sessionStorage.getItem(key));
  if (requested?.status === 'succeeded' && requested.artifact) {
    void finishDiagnosticDownload(requested, key);
  } else if (requested?.status === 'failed') {
    sessionStorage.removeItem(key);
    notice(requested.error || 'Сбор диагностики завершился ошибкой.');
  }
  if (reports.length) {
    const latest = reports[0]; // Operations arrive newest first.
    const downloads = toolsBox();
    downloads.append(artifactButton(latest,'Скачать последнюю диагностику'),
      node('small',reportDate(latest),'muted'));
    container.append(downloads);
    if (reports.length > 1) {
      const history = disclosure('diagnostic-history','Предыдущие снимки ('+(reports.length-1)+')');
      const owner = task;
      history.open = diagnosticHistoryTask === owner;
      history.ontoggle = () => {
        if (history.isConnected && task === owner) diagnosticHistoryTask = history.open ? owner : null;
      };
      const list = toolsBox();
      for (const report of reports.slice(1)) list.append(artifactButton(report, reportDate(report)));
      history.append(list); container.append(history);
    }
  }
  for (const op of artifacts.filter(op=>op.action!=='diagnostics')) container.append(artifactButton(op,'Скачать результат'));
  if (materials) container.append(materials);
}
function reportDate(op) {
  return new Date(op.created_at*1000).toLocaleString('ru-RU');
}
function diagnosticDownloadKey() {
  return 'sdd-diagnostic-download:' + project + '/' + task;
}
function artifactButton(op,label) {
  return button(label,()=>downloadArtifact(op));
}
async function downloadArtifact(op) {
  const response=await fetch('/api/artifact/'+op.id,{headers:{Authorization:'Bearer '+sessionStorage.getItem('operator-token')}});
  if (!response.ok) throw Error('Не удалось скачать файл.');
  const url=URL.createObjectURL(await response.blob());
  const link=node('a');
  link.href=url;
  link.download=op.action==='diagnostics'?'sdd-diagnostics-'+op.id+'.txt':'sdd-result-'+op.id+'.patch';
  link.hidden = true;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
}
const chatDate = new Intl.DateTimeFormat('ru-RU', {
  day:'2-digit', month:'2-digit', year:'numeric', hour:'2-digit', minute:'2-digit',
});
function message(who,text,stamp,key,{full=false}={}) {
  const line=node('div','','message' + (who==='Вы'?' mine':''));
  const header = node('small',who);
  const date = Number.isFinite(stamp) ? new Date(stamp*1000) : null;
  if (date && Number.isFinite(date.getTime())) {
    const time = node('time',chatDate.format(date));
    time.dateTime = date.toISOString();
    header.append(' · ',time);
  } else {
    header.append(' · время не сохранено');
  }
  line.append(header);
  const preview = text.split('\n').slice(0,4).join('\n').slice(0,320);
  const body = node('div',null,'message-body');
  const show = value => body.replaceChildren(markdownContent(value));
  line.append(body);
  if (!full && preview.length < text.length) {
    const id = JSON.stringify([project,task,key]);
    const toggle = button('',()=>{
      if (expandedMessages.has(id)) expandedMessages.delete(id);
      else expandedMessages.add(id);
      display();
    },'link chat-disclosure');
    toggle.dataset.chatFocus = 'message:'+key;
    function display() {
      const open = expandedMessages.has(id);
      show(open ? text : preview.trimEnd() + '…');
      toggle.textContent = open ? 'Свернуть' : 'Показать полностью';
      toggle.setAttribute('aria-expanded',String(open));
    }
    display();
    line.append(toggle);
  } else show(text);
  return line;
}

function drawChat(detail, questions, waits, completedAt) {
  const stream=$('messages');
  const top = stream.scrollTop;
  const pinned=stream.scrollHeight-top-stream.clientHeight<12;
  const focused = stream.contains(document.activeElement)
    ? document.activeElement.dataset.chatFocus : null;
  const entries = [];
  function add(who,text,stamp,key) {
    const line = message(who,text,stamp,key);
    entries.push({line, stamp:stamp ?? 0});
    return line;
  }
  if (detail?.brief) add('Постановка',detail.brief,detail.brief_at,'brief');
  for (const item of detail?.dialogue || []) add('Вводная',item.text,item.created_at,item.id);
  for (const q of detail?.answers || []) {
    const answered = q.text != null;
    const line = add(answered ? 'Вопрос закрыт · ответ сохранён' : 'Вопрос закрыт контроллером',
      q.title,q.asked_at,'question:'+q.id);
    if (answered) {
      const text = [q.text,q.explanation].filter(Boolean).join('\n');
      line.append(message('Сохранённый ответ',text,q.answered_at,'answer:'+q.id));
    }
  }
  for (const turn of model.chats) {
    const user = add('Вы',turn.text,turn.sent_at,turn.id);
    const result=turn.response;
    if (!result && !turn.error) {
      user.append(node('small','Готовлю ответ…'));
      continue;
    }
    const reply = add('Агент',result?.reply || turn.error || '',turn.replied_at,'reply:'+turn.id);
    if (!result || !actionNames[result.action]) continue;
    if (turn.outcome) {
      reply.append(node('small',turn.outcome));
      continue;
    }
    const extra = ['new','message'].includes(result.action) ? {text:result.text || turn.text} : {revision:detail?.revision};
    if (extra.text && extra.text !== result.reply && extra.text !== turn.text)
      reply.append(message('Предложенный текст',extra.text,turn.replied_at,'proposal:'+turn.id));
    reply.append(button(actionNames[result.action],()=>command(result.action,extra,turn.action_id)));
  }
  const result = detail?.general && detail.operations.find(op=>op.id === task && op.result)?.result;
  if (result && completedAt) {
    const line = message('Итог поручения',result,completedAt,'assignment-result',{full:true});
    line.id = 'assignment-result';
    line.tabIndex = -1;
    line.dataset.chatFocus = line.id;
    line.classList.add('chat-result');
    entries.push({line, stamp:completedAt});
  }
  entries.sort((a,b)=>a.stamp-b.stamp);
  const active = [];
  for (const step of waits) {
    const line = message('Контроллер проверяет внешнее условие',step.wait,step.updated_at,'wait:'+step.id);
    line.classList.add('chat-request');
    line.id = 'chat-wait-'+step.id;
    line.tabIndex = -1;
    line.dataset.chatFocus = line.id;
    const ask = button('Уточнить у агента',()=>command('chat',{
      text:'Какое действие требуется для шага «'+step.title+'» и как проверить результат?'
    }),'link');
    ask.dataset.chatFocus = line.id+':ask';
    line.append(ask);
    active.push(line);
  }
  for (const entry of questions) {
    const {question,id,key,free} = entry;
    const state = questionSubmissions.get(key);
    const label = state?.saved ? 'Ответ сохранён' : 'Нужен ваш ответ';
    const line = message(label,question.title,question.created_at,id);
    line.classList.add('chat-request');
    line.id = id;
    line.tabIndex = -1;
    line.dataset.chatFocus = id;
    if (!state?.saved) {
      const choices = toolsBox();
      for (const [index,option] of (question.options || []).entries()) {
        const choice = button(option,()=>submitQuestion(entry,option,index));
        choice.dataset.chatFocus = id+':option:'+index;
        choice.disabled = !!state?.locked;
        choices.append(choice);
      }
      if (free) {
        const replying = replyingTo?.key === key;
        const reply = button(replying ? 'К полю ответа' : 'Ответить',()=>{
          replyingTo = entry;
          renderComposer();
          $('entry').focus();
        },'primary');
        reply.dataset.chatFocus = id+':reply';
        reply.disabled = !!state?.locked;
        choices.append(reply);
      }
      line.append(choices);
    }
    if (state) {
      const feedback = node('small',state.message);
      feedback.setAttribute('role','status');
      line.append(feedback);
    }
    active.push(line);
  }
  stream.replaceChildren(...entries.map(item=>item.line),...active);
  stream.scrollTop = pinned ? stream.scrollHeight : top;
  if (focused) [...stream.querySelectorAll('[data-chat-focus]')].find(
    item=>item.dataset.chatFocus===focused)?.focus({preventScroll:true});
}
function needsAttention(task) {
  return !task.archived && (task.status === 'waiting' || task.attention?.length > 0);
}
function inWork(task) {
  return !task.archived && task.working;
}
function isCompleted(task) {
  return !!task.completed_at || ['complete','succeeded'].includes(task.status);
}
const stoppedStatuses = ['stopped','interrupted','blocked','failed'];
const currentFilters = [
  ['current', 'Все текущие', row => !isCompleted(row)],
  ['active', 'В работе', inWork],
  ['attention', 'Требуют внимания', row => !isCompleted(row) &&
    (needsAttention(row) || ['blocked','failed'].includes(row.status))],
  ['waiting', 'Ожидают', row => ['queued','waiting'].includes(row.status) ||
    (row.status === 'running' && !row.working)],
  ['stopped', 'Остановлены и с ошибкой', row => stoppedStatuses.includes(row.status)],
  ['done', 'Завершены', isCompleted],
];
let currentFilter = sessionStorage.getItem('sdd-current-assignment-filter') || 'current';
if (!currentFilters.some(([key]) => key === currentFilter)) currentFilter = 'current';
const currentFilterButtons = currentFilters.map(([key]) => {
  const filter = node('button');
  filter.type = 'button';
  filter.onclick = () => {
    currentFilter = key;
    sessionStorage.setItem('sdd-current-assignment-filter',key);
    drawCurrentAssignments();
  };
  $('currentAssignmentFilters').append(filter);
  return filter;
});
$('currentAssignmentSearch').oninput = drawCurrentAssignments;
$('currentAssignmentsNav').onclick = () => navigate(null, null, true);
function drawProjects() {
  if (!model) return;
  const nav=$('projects');
  nav.replaceChildren();
  const current = model.tasks.filter(row => !row.archived && !isCompleted(row)).length;
  $('currentAssignmentsNav').textContent = 'Текущие поручения' + (current ? ' · ' + current : '');
  $('currentAssignmentsNav').setAttribute('aria-current',String(activeView));
  const query = $('projectSearch').value.trim().toLocaleLowerCase('ru');
  const order = $('projectSort').value;
  const projects = model.projects.filter(item=>
    [item.name,item.source,item.kind].some(text=>text.toLocaleLowerCase('ru').includes(query)));
  projects.sort((a,b)=>{
    if (order === 'activity' && a.last_activity !== b.last_activity) return b.last_activity-a.last_activity;
    if (order === 'kind' && a.kind !== b.kind) return a.kind.localeCompare(b.kind,'ru');
    return a.name.localeCompare(b.name,'ru');
  });
  for (const item of projects) {
    const count=model.tasks.filter(row=>row.project===item.id && needsAttention(row)).length;
    const b=button(count ? item.name+' · требуют внимания: '+count : item.name,()=>navigate(item.id)); b.setAttribute('aria-current',String(item.id===project)); nav.append(b);
  }
  if (!projects.length && query) nav.append(node('small','Проекты не найдены'));
  nav.append(button('+ Создать проект',()=>$('creator').showModal()));
}
function drawCurrentAssignments() {
  if (!model || !activeView) return;
  const names = new Map(model.projects.map(item=>[item.id,item.name]));
  const query = $('currentAssignmentSearch').value.trim().toLocaleLowerCase('ru');
  const matching = model.tasks.filter(row =>
    !row.archived && [row.name, names.get(row.project) || '', row.id]
      .some(value => value.toLocaleLowerCase('ru').includes(query)));
  let rows = [];
  currentFilters.forEach(([key, label, matches], index) => {
    const filtered = matching.filter(matches);
    const selected = key === currentFilter;
    const filter = currentFilterButtons[index];
    filter.textContent = label + ' · ' + filtered.length;
    filter.setAttribute('aria-pressed',String(selected));
    if (selected) rows = filtered;
  });
  rows.sort((a,b)=>
    b.last_activity-a.last_activity || a.name.localeCompare(b.name,'ru') || a.id.localeCompare(b.id));
  const list = $('currentAssignmentRows');
  const focused = list.contains(document.activeElement) ? document.activeElement.dataset.assignment : null;
  let restoreFocus;
  list.replaceChildren(...rows.map(row => {
    const item = node('li');
    const open = button('',()=>navigate(row.project,row.id),'current-assignment');
    open.dataset.assignment = row.id;
    if (row.id === focused) restoreFocus = open;
    const description = node('span','','current-assignment-description');
    description.append(node('strong',row.name),node('small',names.get(row.project)));
    if (row.attention?.length) description.append(node('small',row.attention[0],'current-assignment-attention'));
    const details = node('span','','current-assignment-details');
    const done = isCompleted(row);
    const external = row.status === 'running' && !row.working;
    const status = done ? 'Завершено' : external ? 'Ожидает внешнего условия' : labels[row.status] || row.status;
    const style = done || inWork(row) ? ' done' : stoppedStatuses.includes(row.status) ? ' stopped' :
      row.status === 'waiting' || external ? ' wait' : '';
    details.append(node('span',status,'pill' + style));
    if (row.total) details.append(node('small','Принято '+row.accepted+' из '+row.total));
    open.append(description,details);
    item.append(open);
    return item;
  }));
  restoreFocus?.focus({preventScroll:true});
  const summary = rows.length ? 'Найдено поручений: ' + rows.length : 'Таких поручений нет.';
  if ($('currentAssignmentCount').textContent !== summary) $('currentAssignmentCount').textContent = summary;
}
$('projectSearch').oninput = drawProjects;
$('projectSort').value = localStorage.getItem('sdd-project-sort') || 'activity';
$('projectSort').onchange = ()=>{localStorage.setItem('sdd-project-sort',$('projectSort').value); drawProjects();};
function drawAssignmentRows() {
  if (!model || task || !project) return;
  const query = $('assignmentSearch').value.trim().toLocaleLowerCase('ru');
  const filter = $('assignmentFilter').value;
  const target = $('assignmentRows');
  target.replaceChildren();
  const list = model.tasks.filter(t=>t.project === project);
  const rows = list.filter(t=>{
    if (!!t.archived !== (filter === 'archived')) return false;
    if (![t.name,t.id].some(text=>text.toLocaleLowerCase('ru').includes(query))) return false;
    if (filter === 'attention') return needsAttention(t);
    if (filter === 'active') return inWork(t);
    if (filter === 'done') return ['complete','succeeded'].includes(t.status);
    if (filter === 'stopped') return stoppedStatuses.includes(t.status);
    return true;
  });
  rows.sort((a,b)=>($('assignmentSort').value === 'activity' && b.last_activity-a.last_activity) ||
                    a.name.localeCompare(b.name,'ru') || a.id.localeCompare(b.id));
  $('assignmentsTitle').textContent = (filter === 'archived' ? 'Архив поручений' : 'Поручения')+' · '+rows.length;
  for (const t of rows) {
    const row = node('div','','assignment-row');
    row.append(taskCard(t),button(t.archived ? 'Восстановить' : 'В архив',
      ()=>command(t.archived ? 'restore-task' : 'archive-task',{task:t.id}),'link'));
    target.append(row);
  }
  if (!rows.length) target.append(node('p',list.length ? 'Таких поручений нет.' : 'Опишите первое поручение в диалоге проекта.'));
}
$('assignmentSearch').oninput = drawAssignmentRows;
$('assignmentFilter').onchange = $('assignmentSort').onchange = ()=>{
  sessionStorage.setItem('sdd-assignment-filter:'+project,$('assignmentFilter').value);
  localStorage.setItem('sdd-assignment-sort',$('assignmentSort').value);
  drawAssignmentRows();
};
const templateFields = ['title','description','criteria','constraints','references'];
const templateDialog = $('templatePanel');
const templateForm = $('templateForm');
$('templateClose').onclick = ()=>templateDialog.close();

function openTemplate(item={}, run=false, steps=[]) {
  const owner = project;
  const templateId = item.id || uuid();
  const runId = uuid();
  const base = $('templateBase');
  const choices = model.tasks.filter(row=>row.project===owner && row.ready);
  base.replaceChildren(new Option('Исходный проект',''),...choices.map(row=>new Option(row.name,row.id)));
  base.value = choices.some(row=>row.id===$('base').value) ? $('base').value : '';
  base.hidden = !run || !choices.length;
  $('templateBaseLabel').hidden = base.hidden;
  $('templateError').textContent = '';
  $('templateTitle').textContent = run ? 'Новое поручение по шаблону' : item.id ? 'Изменить шаблон' : 'Новый шаблон';
  for (const key of templateFields) templateForm.elements.namedItem(key).value = item[key] || '';
  const addSteps = $('templateSteps');
  addSteps.hidden = !steps.length;
  addSteps.onclick = () => {
    const field = $('templateConstraints');
    const procedure = steps.map((step,index)=>String(index+1)+'. '+step).join('\n');
    const combined = [field.value.trim(), 'Порядок работы\n'+procedure].filter(Boolean).join('\n\n');
    if (combined.length > field.maxLength) {
      $('templateError').textContent = 'Порядок работы не помещается в поле ограничений.';
      return;
    }
    field.value = combined;
    addSteps.hidden = true;
    field.focus();
  };
  const submit = $('templateSubmit');
  submit.textContent = run ? 'Создать поручение' : 'Сохранить шаблон';
  submit.disabled = false;
  templateForm.onsubmit = async event=>{
    event.preventDefault();
    if (owner !== project) return;
    const content = Object.fromEntries(new FormData(templateForm));
    submit.disabled = true;
    try {
      if (run) {
        const receipt = await command('new',{text:content.description, base:base.value || null,
          template:{...content,id:templateId,version:item.version}},runId);
        if (!receipt) throw Error('Дождитесь завершения предыдущей команды.');
      } else {
        await api('/api/workspace',{action:'save-template',project:owner,template_id:templateId,
          version:item.version || 0,template:content});
        await refresh();
      }
      templateDialog.close();
    } catch (error) { $('templateError').textContent = error.message; }
    finally { submit.disabled = false; }
  };
  templateDialog.showModal();
}

async function saveAssignmentTemplate() {
  const target = {project,task};
  const report = await api('/api/assignment?' + new URLSearchParams({...target,section:'template'}));
  if (target.project === project && target.task === task) openTemplate(report.brief,false,report.steps);
}

function drawTemplates(view) {
  const panel = node('section','','panel');
  panel.append(node('h2','Шаблоны поручений'));
  for (const item of model.templates || []) {
    const row = toolsBox();
    row.append(button(item.title,()=>openTemplate(item,true)),
      button('Изменить',()=>openTemplate(item),'link'),
      button('Скачать JSON',()=>{
        const content = Object.fromEntries(templateFields.map(key=>[key,item[key]]));
        const data = JSON.stringify({format:'sdd-assignment-template-v1',...content},null,2);
        const url = URL.createObjectURL(new Blob([data],{type:'application/json'}));
        const link = node('a');
        link.href = url;
        link.download = 'sdd-template.json';
        link.click();
        setTimeout(()=>URL.revokeObjectURL(url),1000);
      },'link'),
      button('Удалить',async()=>{
        if (!window.confirm('Удалить шаблон «'+item.title+'»?')) return;
        await api('/api/workspace',{action:'delete-template',project,template_id:item.id,version:item.version});
        await refresh();
      },'link'));
    panel.append(row);
  }
  const picker = node('input');
  picker.type = 'file';
  picker.accept = '.json,application/json';
  picker.hidden = true;
  picker.onchange = async () => {
    const owner = project;
    const file = picker.files[0];
    if (!file) return;
    try {
      if (file.size > 800000) throw Error('Файл шаблона слишком велик.');
      const data = JSON.parse(await file.text());
      if (data?.format !== 'sdd-assignment-template-v1' ||
          !templateFields.every(key=>typeof data[key] === 'string'))
        throw Error('Файл не содержит шаблон поручения SDD.');
      if (owner === project) openTemplate(Object.fromEntries(templateFields.map(key=>[key,data[key]])));
    } catch (error) { notice(error.message); }
    finally { picker.value = ''; }
  };
  const controls = toolsBox();
  controls.append(button('Новый шаблон',()=>openTemplate(),'link'),
    button('Импортировать JSON',()=>picker.click(),'link'),picker);
  panel.append(controls);
  view.append(panel);
}

function render() {
  const main = document.querySelector('main');
  const view = $('view');
  const top = main.scrollTop;
  const bounds = main.getBoundingClientRect();
  // Keep the visible step in place when a live message changes the height above it.
  const anchor = top > 0 && [...view.querySelectorAll('[data-scroll-anchor]')].find(item => {
    const rect = item.getBoundingClientRect();
    return rect.bottom > bounds.top && rect.top < bounds.bottom;
  });
  const anchorTop = anchor && anchor.getBoundingClientRect().top;
  const disclosures = new Map([...view.querySelectorAll('details[data-disclosure]')].map(
    item => [item.dataset.disclosure, item.open]));
  const focus = document.activeElement;
  const focusedDisclosure = view.contains(focus) && focus.matches('details[data-disclosure] > summary')
    ? focus.parentElement.dataset.disclosure : null;
  const content = document.createDocumentFragment();

  const p = model.projects.find(item=>item.id===project), t = model.tasks.find(item=>item.id===task);
  const d = model.detail;
  const completedAt = t?.completed_at;
  const questions = pendingQuestions(d);
  const waits = externalWaits(d);
  drawProjects();
  document.querySelector('.shell').classList.toggle('active-view',activeView);
  $('breadcrumb').replaceChildren(t ? button('‹ '+p.name,()=>navigate(project),'link') : node('span','Рабочее пространство'));
  if (!activeView) content.append(node('small',p ? (t ? 'Поручение · '+p.name : 'Проект · '+p.kind) : 'Проекты'));
  content.append(node('h1',activeView ? 'Текущие поручения' : t?.name || p?.name || 'Ваши проекты',
    t ? 'assignment-title' : null));
  if (t && d) drawAssignmentStatus(content,t,d,questions,waits);
  if (p) content.append(node('p',p.source,t ? 'assignment-source muted' : 'muted'));
  const list=model.tasks.filter(row=>row.project===project);
  if (t && d) drawDetail(content,d,questions,waits,completedAt);
  else if (p) {
    content.append(button('Удалить из списка',async()=>{
      if (window.confirm('Удалить проект «'+p.name+'» из списка? Папка и сохранённые поручения останутся на диске.'))
        await command('delete-project');
    },'link'));
    drawTemplates(content);
    const waiting=list.filter(needsAttention);
    if (waiting.length) {
      const attention=node('section','','panel focus wait');
      attention.append(node('h2','Требует внимания'));
      for (const row of waiting) attention.append(button(row.name,()=>navigate(project,row.id)));
      content.append(attention);
    }
  } else if (!activeView) content.append(button('Создать проект',()=>$('creator').showModal(),'primary'));
  let replacementSummary;
  for (const details of content.querySelectorAll('details[data-disclosure]')) {
    const key = details.dataset.disclosure;
    details.open = disclosures.get(key) ?? details.open;
    if (key === focusedDisclosure) replacementSummary = details.querySelector('summary');
  }
  view.replaceChildren(content);
  $('currentAssignments').hidden = !activeView;
  if (activeView) drawCurrentAssignments();
  updateDiagnosticButton(t ? d : null);
  const assignments = $('assignments');
  assignments.hidden = !p || !!t;
  if (!assignments.hidden) {
    if (assignments.dataset.project !== project) {
      assignments.dataset.project = project;
      $('assignmentSearch').value = '';
      $('assignmentFilter').value = sessionStorage.getItem('sdd-assignment-filter:'+project) || 'current';
      $('assignmentSort').value = localStorage.getItem('sdd-assignment-sort') || 'activity';
    }
    drawAssignmentRows();
  }
  $('chatTitle').textContent = t ? 'Чат поручения' : 'Чат проекта';
  $('chatScope').textContent = t ? p.name+' / '+t.name : p?.name || '';
  $('composer').hidden = !p;
  $('direct').textContent = t ? 'Передать уточнение' : 'Создать поручение';
  $('direct').value = t ? 'message' : 'new';
  $('direct').disabled = !!t && !d?.revision;
  const bases = p?.kind === 'Общий' ? [] : list.filter(row=>row.ready);
  const previousBase = $('base').value;
  const baseScope = project + '/' + (task || '');
  const previousProject = $('base').dataset.project;
  $('base').replaceChildren(new Option('Исходный проект',''),...bases.map(row=>new Option(row.name,row.id)));
  const tips = bases.filter(base=>!bases.some(row=>row.parent===base.id));
  const defaultBase = t && d?.run?.ready ? t.id : tips.length===1 ? tips[0].id : '';
  $('base').value = previousProject === baseScope && [...$('base').options].some(o=>o.value===previousBase)
    ? previousBase : defaultBase;
  $('base').dataset.project = baseScope;
  $('advanced').href = d?.run_key ? '/operator?run=' + d.run_key : '/operator';
  renderComposer(questions);
  drawChat(d,questions,waits,completedAt);
  const replacementAnchor = anchor && [...view.querySelectorAll('[data-scroll-anchor]')].find(
    item => item.dataset.scrollAnchor === anchor.dataset.scrollAnchor);
  if (replacementAnchor) {
    main.scrollTop += replacementAnchor.getBoundingClientRect().top - anchorTop;
  } else {
    main.scrollTop = top;
  }
  replacementSummary?.focus({preventScroll:true});
}
function renderComposer(questions = pendingQuestions(model?.detail)) {
  const d = model?.detail;
  const general = model?.projects.find(item=>item.id===project)?.kind === 'Общий';
  if (replyingTo && (!questions.some(entry=>entry.key === replyingTo.key) ||
                    questionSubmissions.get(replyingTo.key)?.saved)) replyingTo = null;
  const input = $('entry');
  const key = draftKey();
  if (input.dataset.draft !== key) {
    const previousKey = replyingTo?.operation && d?.general
      ? 'sdd-draft:' + project + '/' + task + '/' + replyingTo.question.id : null;
    input.dataset.draft = key;
    input.value = sessionStorage.getItem(key) || (previousKey && sessionStorage.getItem(previousKey)) || '';
  }
  const state = replyingTo && questionSubmissions.get(replyingTo.key);
  $('replyContext').hidden = !replyingTo;
  $('replyTarget').textContent = replyingTo ? replyingTo.question.title.trim().split('\n')[0] : '';
  $('replyFeedback').textContent = state?.message || '';
  $('entryLabel').textContent = replyingTo ? 'Ответ контроллеру' :
    !task && general ? 'Поручение агенту' : 'Сообщение агенту';
  $('sendEntry').textContent = replyingTo ? 'Отправить ответ' : 'Отправить';
  $('sendEntry').disabled = !!state?.locked;
  input.readOnly = !!state?.locked;
  $('direct').hidden = Boolean(replyingTo) || general;
  $('baseChoice').hidden = Boolean(replyingTo) || $('base').options.length < 2 || (!!task && !d?.run?.ready);
  const followup = d?.operations.some(op=>op.id === task && op.general && op.status === 'succeeded');
  input.placeholder = replyingTo ? 'Введите ответ' : followup ? 'Продолжите работу с этим результатом' :
    task ? 'Спросите о ходе работы или уточните задачу' : 'Опишите поручение или задайте вопрос';
}
$('cancelReply').onclick = () => {
  replyingTo = null;
  renderComposer();
  $('entry').focus();
};
$('entry').oninput=()=>sessionStorage.setItem(draftKey(),$('entry').value);
$('entry').onkeydown=event=>{
  if (event.key !== 'Enter' || event.isComposing || event.shiftKey || event.altKey || event.repeat) return;
  const direct = event.ctrlKey || event.metaKey;
  if (direct && (!task || $('direct').hidden || $('direct').disabled)) return;
  event.preventDefault();
  const submitter = direct ? $('direct') : $('sendEntry');
  $('composer').requestSubmit(submitter);
};
$('composer').onsubmit=async event=>{
  event.preventDefault();
  const text=$('entry').value.trim(), key=draftKey();
  if (!text) return;
  if (replyingTo) {
    const entry = pendingQuestions(model?.detail).find(item=>item.key === replyingTo.key);
    if (entry) await submitQuestion(entry,text);
    return;
  }
  if (busy) return;
  try {
    const generalProject = !task && model.projects.find(item=>item.id===project)?.kind === 'Общий';
    const completed = model.detail?.operations?.some(op=>op.id === task && op.general && op.status === 'succeeded');
    const action = generalProject || completed ? 'new' : event.submitter?.value || 'chat';
    const receipt = await command(action,{text});
    if (receipt) {
      sessionStorage.removeItem(key);
      if (draftKey()===key && $('entry').value.trim()===text) $('entry').value='';
    }
  } catch(error) { notice(error.message); }
};
function sourceMode() { return $('kind').value === 'Общий' ? 'folder' : $('sourceMode').value==='remote' ? 'remote' : 'git'; }
function updateSource() {
  const remote=sourceMode()==='remote';
  $('sourceChoice').hidden=$('kind').value==='Общий'; $('localSource').hidden=remote;
  $('remoteSource').hidden=!remote; $('remote').disabled=!remote; $('remote').required=remote;
  $('kindHint').textContent=sourceMode()==='folder'?'Агенты работают прямо в выбранной папке и читают её правила.':'Каждое поручение получит отдельную рабочую копию.';
}
$('sourceMode').onchange=$('kind').onchange=updateSource;
let listing = 0;
async function browse(path) {
  const current=++listing; $('chooseFolder').disabled=true; $('pickerError').textContent='';
  try {
    const data=await api('/api/folders?parent='+encodeURIComponent(path || ''));
    if (current!==listing) return;
    pickerPath=data.path; $('folderPath').textContent=data.path; $('folderNav').replaceChildren();
    for (const root of data.roots) $('folderNav').append(button(root,()=>browse(root)));
    $('folderNav').append(button('На уровень выше',()=>browse(data.parent)));
    $('folders').replaceChildren(...data.children.map(child=>button(child,()=>browse(data.path+'/'+child))));
    $('chooseFolder').disabled=false;
  } catch(error) { if (current===listing) $('pickerError').textContent=error.message; }
}
$('pickFolder').onclick=async()=>{
  $('pickFolder').disabled=true;
  try {
    const choice=await api('/api/folder-picker',{});
    if (!$('creator').open) return;
    if (choice.path) { folder=choice.path; $('folderName').textContent=folder; }
    else if (choice.browse) { $('picker').showModal(); await browse(folder); }
  } catch(error) { $('folderError').textContent=error.message; }
  finally { $('pickFolder').disabled=false; }
};
$('dismissPicker').onclick=()=>$('picker').close();
$('chooseFolder').onclick=()=>{folder=pickerPath; $('folderName').textContent=folder; $('picker').close();};
$('cancel').onclick=()=>$('creator').close();
$('creator').onclose=()=>{ $('projectForm').reset(); folder=''; $('folderName').textContent='Папка не выбрана'; $('folderError').textContent=''; updateSource(); };
$('projectForm').onsubmit=async event=>{
  event.preventDefault();
  try {
    const source=sourceMode()==='remote'?$('remote').value:folder;
    if (!source) throw Error('Выберите папку проекта.');
    const receipt=await command('project',{kind:$('kind').value,name:$('name').value,source_mode:sourceMode(),source});
    if(receipt) $('creator').close();
  } catch(error) { $('folderError').textContent=error.message; }
};
$('entry').value=sessionStorage.getItem(draftKey()) || '';
updateSource(); refresh();
setInterval(async()=>{
  if (document.hidden || polling || (busy && !sessionStorage.getItem(diagnosticDownloadKey()))) return;
  polling=true;
  try { await refresh(); } finally { polling=false; }
},4000);
