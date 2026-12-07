'use strict';

function assignmentDetails(box, label) {
  const detail = node('details');
  detail.append(node('summary', label));
  box.append(detail);
  return detail;
}

function assignmentText(box, label, text) {
  if (text) box.append(node('h3',label), node('p',text,'task-text'));
}

function showBrief(box, report) {
  const brief = report.brief || {};
  assignmentText(box, 'Ожидаемый результат', brief.description);
  assignmentText(box, 'Критерии готовности', brief.criteria);
  assignmentText(box, 'Ограничения', brief.constraints);
  assignmentText(box, 'Справочные материалы', brief.references);
  for (const file of brief.attachments || [])
    assignmentDetails(box, file.name).append(node('pre',file.text));
  for (const item of report.clarifications || []) assignmentText(box,'Уточнение', item.text);
  if (report.requirements) {
    const source = assignmentDetails(box, 'Действующие требования');
    source.open = !brief.description;
    source.append(node('pre',report.requirements));
  }
  if (report.removed?.length) assignmentText(box,'Исключены из приёмки',report.removed.join(', '));
  if (!box.childElementCount) box.append(node('p','Текст постановки в этом запуске не сохранён.'));
}

function materialButton(box, target, key, path, label) {
  const output = node('div');
  box.append(button(label, async()=>{
    if (output.childElementCount) { output.replaceChildren(); return; }
    try {
      const data = await api('/api/assignment?' + new URLSearchParams({...target,section:'material',key,path}));
      if (data.image) {
        const bytes = Uint8Array.from(atob(data.image), c=>c.charCodeAt(0));
        const url = URL.createObjectURL(new Blob([bytes], {type:data.mime}));
        const image = node('img');
        image.alt = path;
        image.onload = image.onerror = ()=>URL.revokeObjectURL(url);
        image.src = url;
        output.append(image);
        return;
      }
      if (data.truncated) output.append(node('small','Показан конец журнала.'));
      output.append(node('pre',data.text,'evidence-file'));
    } catch (error) { output.append(node('p',error.message)); }
  },'link'),output);
}

function showChecks(box, target, key, checks) {
  for (const c of checks) {
    const status = c.timed_out ? 'Время истекло' : c.ok ? 'Пройдена' : 'Не пройдена';
    const cmd = c.command || {};
    box.append(node('p',[status, cmd.cwd, (cmd.argv || []).join(' ')].filter(Boolean).join(' · ')));
    if (c.log) materialButton(box,target,key,c.log,'Открыть журнал');
  }
}

function showReview(box, title, note) {
  assignmentText(box,title,note.text);
  if (note.reason && note.reason !== note.text) box.append(node('p',note.reason));
  for (const item of note.evidence) box.append(node('p',item.path),node('blockquote',item.quote));
  if (note.source) box.append(node('small','Запись ревью · '+note.source));
}

function showResults(box, report, target) {
  const goals = report.goals;
  const confirmed = goals.filter(goal=>goal.final).length;
  box.append(node('h3',report.accepted ? 'Итоговая приёмка пройдена' : 'Итоговая приёмка не подтверждена'));
  if (goals.length) {
    const partial = goals.filter(goal=>!goal.final && goal.contributions.length).length;
    box.append(node('p','Подтверждено итоговой приёмкой: '+confirmed+' из '+goals.length));
    if (!report.accepted) box.append(node('p','Есть доказательства по отдельным задачам: '+partial+
      ' · Пока без доказательств: '+(goals.length-confirmed-partial)));
  }
  else box.append(node('p','В сохранённой постановке нет перечня идентификаторов требований.'));
  if (report.summary) assignmentText(box,'Что сделано',report.summary);
  else if (report.accepted) {
    const summary = node('ul');
    for (const goal of goals) {
      if (goal.final) summary.append(node('li',goal.final.text));
    }
    box.append(node('h3','Что подтверждено на итоговой сборке'),summary);
  }
  if (report.head) box.append(node('small','Проверенный коммит · '+report.head));
  if (report.workdir) box.append(node('p','Рабочая копия · '+report.workdir));
  const findings = node('div');
  if (goals.length) box.append(node('h3','Доказательства по целям'));
  if (goals.some(goal=>goal.final || goal.contributions.length) &&
      goals.some(goal=>!goal.final && !goal.contributions.length)) {
    const label = node('label');
    const filter = node('input');
    filter.type = 'checkbox';
    filter.className = 'coverage-filter';
    label.append(filter,document.createTextNode(' Показать только цели без доказательств'));
    filter.onchange = () => {
      for (const item of findings.children) item.hidden = filter.checked && item.dataset.evidence === 'true';
    };
    box.append(label);
  }
  box.append(findings);
  for (const goal of goals) {
    const status = goal.final ? 'Подтверждено' : goal.contributions.length ? 'Есть результаты отдельных задач' : 'Подтверждений пока нет';
    const detail = assignmentDetails(findings,[goal.id,goal.title === goal.id ? '' : goal.title,status].filter(Boolean).join(' · '));
    detail.dataset.evidence = String(!!goal.final || !!goal.contributions.length);
    if (goal.final) showReview(detail,'Вывод итогового ревью',goal.final);
    for (const note of goal.contributions) {
      showReview(detail,note.task,note);
      const task = report.tasks.find(t=>t.id === note.id);
      if (task?.checks.length) showChecks(assignmentDetails(detail,'Проверки задачи'),target,task.id,task.checks);
    }
    for (const item of goal.deferred) assignmentText(detail,'Передано на проверку · '+item.owner,item.evidence);
    if (!goal.final && !goal.contributions.length) detail.append(node('p','Вывод ревью по этой цели пока не сохранён.'));
  }
  if (report.removed?.length) assignmentText(box,'Исключены из приёмки',report.removed.join(', '));
  box.append(node('h3','Принятые задачи'));
  if (!report.tasks.length) box.append(node('p','Принятых задач пока нет.'));
  for (const task of report.tasks) {
    const detail = assignmentDetails(box,task.title);
    if (task.head) detail.append(node('small','Коммит задачи · '+task.head));
    showChecks(detail,target,task.id,task.checks);
    for (const path of task.paths) materialButton(detail,target,task.id,path,path);
  }
  if (report.checks?.length) showChecks(assignmentDetails(box,'Итоговые проверки'),target,'integration',report.checks);
  if (report.final_paths?.length) {
    const files = assignmentDetails(box,'Файлы итоговой интеграции');
    for (const path of report.final_paths) materialButton(files,target,'integration',path,path);
  }
  box.append(node('h3','Как пользоваться и проверить'));
  if (report.steps?.length) {
    const instructions = node('ol');
    for (const step of report.steps) instructions.append(node('li',step));
    box.append(instructions);
  }
  const docs = new Map();
  for (const task of [...report.tasks,{id:'integration',paths:report.final_paths || []}])
    for (const path of task.paths) if (/\.(md|rst|adoc)$/i.test(path)) docs.set(path,task.id);
  for (const [path,key] of docs) materialButton(box,target,key,path,path);
  for (const {check,answer} of report.scenarios) {
    const detail = assignmentDetails(box,'Сценарий · '+check.requirements.join(', ')+' · '+check.url);
    assignmentText(detail,'Условия проверки',check.preconditions);
    assignmentText(detail,'Проверяемая сборка',check.artifact);
    const steps = node('ol');
    for (const step of check.steps) {
      const row = node('li',step.action);
      row.append(node('p','Ожидаемый результат: '+step.expected));
      steps.append(row);
    }
    detail.append(steps);
    assignmentText(detail,'Сохранённый ответ',answer);
  }
  if (!report.steps?.length && !docs.size && !report.scenarios.length)
    box.append(node('p','В материалах запуска пока нет документации или сценария с шагами проверки.'));
  for (const item of report.findings || []) assignmentText(box,'Необязательное улучшение',item.text);
}

const journalStatuses = {
  pending:'Ожидает', running:'В работе', review:'Проверка результата', done:'Завершено',
  interrupted:'Прервано', blocked:'Заблокировано', external:'Ожидает внешнего события',
  question:'Нужен ответ', reconcile:'Проверка после прерывания', unknown:'Состояние неизвестно',
  accepted:'Проверено, ожидает интеграции', 'waiting-user':'Нужен ответ',
  'waiting-retry':'Ожидает повтора', 'waiting-scope':'Уточнение области',
  failed:'Ошибка', stalled:'Приостановлено'
};
const journalPhases = {execute:'Исполнение', checks:'Проверки', review:'Независимое ревью'};

function journalTime(at) {
  return at ? chatDate.format(new Date(at*1000)) : '';
}

function showJournal(box, report, target, key) {
  box.append(node('h3',report.title),node('p',journalStatuses[report.status] || report.status));
  if (report.updated_at) box.append(node('small', 'Последнее изменение · ' + journalTime(report.updated_at)));
  if (report.description) box.append(node('p',report.description,'task-text'));
  if (report.waiting_for?.length) assignmentText(box,'Ждёт завершения',report.waiting_for.join(', '));
  else if (report.depends_on?.length) assignmentText(box,'Предыдущие шаги',report.depends_on.join(', '));
  for (const question of report.questions) {
    assignmentText(box,'Нужен ответ',question.title);
    if (question.id) box.append(button('Перейти к вопросу',()=>{
      $('assignmentPanel').close();
      const questionCard = $('question-' + question.id);
      questionCard?.scrollIntoView({block:'center'});
      questionCard?.focus({preventScroll:true});
    },'link'));
  }
  if (report.error) assignmentText(box,'Причина остановки или замечание',report.error);
  for (const item of report.operations || []) {
    const op = assignmentDetails(box,[item.title,item.model,
      Number.isFinite(item.elapsed) ? Math.floor(item.elapsed) + ' с' : ''].filter(Boolean).join(' · '));
    op.open = true;
    for (const text of item.actions) op.append(node('p',text,'task-text'));
    for (const text of item.events) op.append(node('small',text));
  }
  if (report.variants?.length) box.append(node('h3','Варианты и попытки'));
  for (const item of report.variants || []) {
    const variant = assignmentDetails(box,[item.model,journalPhases[item.phase] || item.phase,
      journalStatuses[item.status] || item.status].filter(Boolean).join(' · '));
    variant.open = report.variants.length === 1;
    if (item.attempt != null) variant.append(node('p','Попыток исполнителя: '+item.attempt));
    for (const event of item.events) variant.append(node('p',[journalTime(event.at),
      event.attempt ? 'Попытка '+event.attempt : '',journalPhases[event.stage] || event.stage,
      event.ok ? 'успешно' : 'с замечанием или ошибкой'].filter(Boolean).join(' · ')));
    for (const step of item.check_steps) {
      const details = [step.command?.argv?.join(' '),
        step.status === 'completed' ? step.ok ? 'Пройдена' : 'Не пройдена' :
          step.status === 'running' ? 'Выполняется' : 'Ожидает', step.reused ? 'Использован сохранённый результат' : ''];
      variant.append(node('p',details.filter(Boolean).join(' · '),'task-text'));
    }
    for (const entry of item.corrections) if (entry.detail) variant.append(node('p',entry.detail,'task-text'));
  }
  if (report.timeline?.length) {
    const list = node('ol');
    for (const event of report.timeline) list.append(node('li',[journalTime(event.at),
      journalStatuses[event.status] || event.status].filter(Boolean).join(' · ')));
    box.append(node('h3','История шага'),list);
  }
  if (report.recoveries?.length) {
    const recovery = assignmentDetails(box,'Восстановление шага');
    for (const event of report.recoveries)
      recovery.append(node('p',[journalTime(event.at),event.detail].filter(Boolean).join(' · ')));
  }
  if (report.result) assignmentText(box,report.status === 'done' ? 'Принятый результат' : 'Результат на проверке',report.result);
  for (const item of report.resolved_errors || [])
    assignmentText(box,['Устранённая ошибка',journalTime(item.at)].filter(Boolean).join(' · '),item.detail);
  if (report.head) box.append(node('p','Коммит шага · '+report.head));
  if (report.review) box.append(node('p','Независимое ревью · '+(report.review === 'pass' ? 'Пройдено' : 'Есть замечания')));
  if (report.checks?.length) showChecks(assignmentDetails(box,'Сохранённые проверки'),target,key.replace(/^stage:/,''),report.checks);
  if (report.changes) box.append(button('Изменения шага',()=>openAssignment('changes',key.replace(/^stage:/,''))));
}

function showChanges(box, report, target, key) {
  box.append(node('p',report.accepted ? 'Принятая версия' : 'Последняя сохранённая версия'));
  box.append(node('p',report.base.slice(0,12)+' → '+report.head.slice(0,12),'muted'));
  if (report.truncated) box.append(node('p','Показана часть списка файлов.'));
  if (!report.accepted && key === 'assignment')
    box.append(node('p','Сравнение рабочей копии. Версия отдельного стенда может отличаться.','muted'));
  if (!report.files.length) box.append(node('p','В выбранных версиях нет файлов для сравнения.'));
  const names = {A:'Добавлен',M:'Изменён',D:'Удалён',T:'Сменился тип файла'};
  for (const file of report.files) {
    const detail = assignmentDetails(box,[names[file.status] || file.status,file.path].join(' · '));
    detail.ontoggle = async () => {
      if (!detail.open || detail.childElementCount > 1) return;
      const output = node('p','Загрузка…');
      detail.append(output);
      try {
        const data = await api('/api/assignment?' + new URLSearchParams({...target,section:'changes',
          key,head:report.head,path:file.path}));
        output.replaceWith(node('pre',data.text || 'Текстовых изменений нет.','evidence-file'));
        if (data.truncated) detail.append(node('small','Показано начало изменений.'));
      } catch (error) { output.textContent = error.message; }
    };
  }
}

let assignmentRequest = 0;
async function openAssignment(section, key='') {
  const request = ++assignmentRequest;
  const dialog = $('assignmentPanel'), box = $('assignmentContents');
  const target = {project,task};
  const titles = {brief:'Постановка задачи', results:'Результат и доказательства',
    journal:'Журнал шага', changes:'Что изменилось'};
  $('assignmentTitle').textContent = titles[section];
  $('assignmentClose').onclick = ()=>dialog.close();
  $('assignmentRefresh').hidden = section !== 'journal' && section !== 'changes';
  $('assignmentRefresh').onclick = ()=>openAssignment(section,key);
  box.replaceChildren(node('p','Загрузка…'));
  if (!dialog.open) dialog.showModal();
  try {
    const report = await api('/api/assignment?' + new URLSearchParams({...target,section,key}));
    if (request !== assignmentRequest || !dialog.open) return;
    box.replaceChildren();
    if (section === 'brief') showBrief(box,report);
    else if (section === 'journal') showJournal(box,report,target,key);
    else if (section === 'changes') showChanges(box,report,target,key || 'assignment');
    else showResults(box,report,target);
  } catch (error) {
    if (request === assignmentRequest) box.replaceChildren(node('p',error.message));
  }
}
