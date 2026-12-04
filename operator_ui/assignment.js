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
  if (goals.length) box.append(node('p','Подтверждено итоговой приёмкой: '+confirmed+' из '+goals.length));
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
  if (goals.length) box.append(node('h3','Доказательства по целям'));
  for (const goal of goals) {
    const status = goal.final ? 'Подтверждено' : goal.contributions.length ? 'Есть результаты отдельных задач' : 'Подтверждений пока нет';
    const detail = assignmentDetails(box,[goal.id,goal.title === goal.id ? '' : goal.title,status].filter(Boolean).join(' · '));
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

let assignmentRequest = 0;
async function openAssignment(section) {
  const request = ++assignmentRequest;
  const dialog = $('assignmentPanel'), box = $('assignmentContents');
  const target = {project,task};
  $('assignmentTitle').textContent = section === 'brief' ? 'Постановка задачи' : 'Результат и доказательства';
  $('assignmentClose').onclick = ()=>dialog.close();
  box.replaceChildren(node('p','Загрузка…'));
  if (!dialog.open) dialog.showModal();
  try {
    const report = await api('/api/assignment?' + new URLSearchParams({...target,section}));
    if (request !== assignmentRequest || !dialog.open) return;
    box.replaceChildren();
    if (section === 'brief') showBrief(box,report);
    else showResults(box,report,target);
  } catch (error) {
    if (request === assignmentRequest) box.replaceChildren(node('p',error.message));
  }
}
