"""Assignment monitoring and recovery of checkpointed general workers."""
from collections import defaultdict
import logging
from pathlib import Path
import threading
import time

from check_progress import fingerprint
from controller import read, save
from platform_support import FileLock
import observer_diagnostics
import operator_control
import operator_questions

INTERVAL = 15
ATTENTION = 'attention'
WATCHING = 'watching'
CLOSED = 'closed'


def signal(kind, status, title, detail, proof):
    return dict(kind=kind, status=status, title=title, detail=detail, proof=proof)


def superseded_signal(identity, record, diagnostics, started):
    if identity == 'general-failed':
        observed = record.get('proof')
    elif identity == 'diagnostics-report':
        report = diagnostics.get('report') or {}
        if report.get('at') == record.get('proof'):
            return bool(report) and not observer_diagnostics.current_report(report, started)
        observed = record.get('proof')
    elif identity == 'diagnostics-collection':
        observed = diagnostics.get('collection_at') or record.get('proof')
    else:
        return False
    if not isinstance(observed, (int, float)):
        observed = record.get('updated_at', 0)
    return bool(observed and observed < started)


def history_reason(record):
    return ('Сбой относится к предыдущей попытке.' if record['kind'] == 'execution'
            else 'Диагностика относится к предыдущей попытке.')


def check_events(path):
    batch = read(path)
    events = []
    for step in batch.get('steps', []):
        report = step.get('report') or {}
        if step.get('reused') or step.get('status') not in ('failed', 'completed'):
            continue
        if not isinstance(report.get('ok'), bool) or not step.get('started_at'):
            continue
        check = step['check']
        key = fingerprint([batch['workspace'], batch['name'], check])
        events.append((key, step['started_at'], {
            'ok': report['ok'], 'build': step.get('workspace_sha256') or step.get('binding'),
            'name': batch['name'] + ' · ' + ' '.join(check['argv']),
            'outcome': 'тайм-аут' if report.get('timed_out') else 'код ' + str(report.get('returncode')),
            'at': step.get('finished_at') or step['started_at']}))
    return events


def repeat_signals(events, previous):
    result = {}
    for key, attempts in events.items():
        ordered = [event for _, event in sorted(attempts.items())]
        last = ordered[-1]
        if last['ok']:
            result[key] = signal('repeat', CLOSED, last['name'], 'Проверка прошла.', last['at'])
            continue
        consecutive = []
        for event in reversed(ordered):
            if event['ok'] or event['build'] != last['build']:
                break
            consecutive.append(event)
        count = len(consecutive)
        if count >= 2 or previous.get(key, {}).get('status') in (ATTENTION, WATCHING):
            detail = f'Неудачных попыток подряд: {count}. Последний результат: {last["outcome"]}.'
            if last['build']:
                detail += ' Отпечаток проверяемых входов совпадает.'
            result[key] = signal('repeat', ATTENTION if count >= 3 else WATCHING,
                                 last['name'], detail, last['at'])
            result[key]['attempts'] = list(reversed(consecutive[:6]))
    return result


def browser_signals(candidate):
    """Use persisted failure decisions, never count polls or individual browser launches."""
    failures = []
    for item in reversed(candidate.get('history', [])):
        detail = item.get('detail')
        if not isinstance(detail, dict) or not detail.get('missing_reasons'):
            break
        obligations = sorted(str(r['id']) for r in detail['missing_reasons'])
        actions = (detail.get('browser_progress') or {}).get('actions', [])
        completed = {fingerprint([a.get('tool'), a.get('url'), a.get('arguments')])
                     for a in actions if a.get('status') == 'completed'}
        progress = [obligations, detail.get('route_evidence'), sorted(detail.get('captured_urls', [])),
                    completed, item.get('checked_input')]
        if failures and progress != previous:
            break
        previous = progress
        failures.append(item)
    if len(failures) < 2:
        return {}
    count = len(failures)
    obligations = sorted(r['id'] for r in failures[0]['detail']['missing_reasons'])
    key = fingerprint(['browser',candidate['scope'],candidate['model'],obligations])
    last = failures[0]
    urls = ', '.join(str(r.get('expected_url', '')) for r in last['detail']['missing_reasons'])
    detail = f'{candidate["model"]}. Число попыток с теми же недостающими подтверждениями: {count}. Страница: {urls}'
    value = signal('repeat', ATTENTION if count >= 3 or last.get('exhausted') else WATCHING,
                   'Браузерная проверка · ' + candidate['task'], detail, last['sha256'])
    value['task_id'] = candidate['task']
    value['obligations'] = obligations
    return {key:value}


class Monitor:
    def __init__(self, workspace):
        self.workspace = workspace
        self.directory = workspace.projects_file.parent/'assignment-signals'
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self.stop = threading.Event()
        self.started_at = time.time()
        self.thread = threading.Thread(target=self.run, name='assignment-observer', daemon=True)
        self.cache = {}

    def run(self):
        while not self.stop.is_set():
            try:
                self.scan()
            except (OSError, ValueError, KeyError, TypeError):
                logging.getLogger(__name__).exception('Assignment monitor scan failed')
            self.stop.wait(INTERVAL)

    def close(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join()

    def cached(self, path, loader):
        stat = path.stat()
        version = stat.st_mtime_ns, stat.st_size
        if path.is_symlink():
            raise ValueError('Observation source cannot be a symbolic link')
        old = self.cache.get(path)
        if not old or old[0] != version:
            self.cache[path] = version, loader(path)
        return self.cache[path][1]

    def observations(self, t, previous):
        facts = {}
        for op in t['operations']:
            q = op.get('question') or {}
            if op['status'] == 'waiting' and q.get('id'):
                facts['wizard-' + q['id']] = signal('decision', ATTENTION, 'Мастер ждёт ответа',
                                                    q['title'], q['id'])
        if not t['config']:
            from general_assignment import describe
            op = next((op for op in t['operations'] if op['id'] == t['id'] and op['action'] == 'new'), None)
            if op and (op.get('workspace') or {}).get('source_mode') == 'folder':
                folder = self.workspace.server.actions.path(op['id'])
                plan_path = folder/'general-plan.json'
                if plan_path.is_file():
                    plan = read(plan_path)
                    for step in plan['steps']:
                        key = 'external-' + step['id']
                        if step['status'] == 'external' and op['status'] in ('running','waiting'):
                            facts[key] = signal('external', ATTENTION, 'Ожидается внешнее действие',
                                                step['wait'], step['id'])
                        elif key in previous:
                            facts[key] = signal('external', CLOSED, 'Ожидание завершено', step['title'], None)
                    if op['status'] == 'succeeded':
                        for key in ('general-failed','general-recovered'):
                            if key in previous:
                                facts[key] = signal('execution', CLOSED, 'Поручение завершено',
                                                    'Аудитор подтвердил результат.', None)
            if op and op['status'] in ('failed', 'blocked') and (op.get('workspace') or {}).get('source_mode') == 'folder':
                state = describe(op, self.workspace.server.actions.path(op['id']))
                if op.get('worker_missing') and state['plan']:
                    # One automatic relaunch. A repeated process loss remains visible for manual recovery.
                    result = self.workspace.server.actions.resume_general(op['workspace'], '0'*32, automatic=True)
                    if result['saved']:
                        facts['general-recovered'] = signal('execution', WATCHING, 'Возобновляем поручение',
                            'Исполнитель проверит результаты по сохранённому плану.', op.get('updated_at'))
                        return facts
                problem = (state['failure'] or {}).get('message') or op.get('error') or 'Исполнитель завершился с ошибкой.'
                title = ('Проверка поручения заблокирована' if op['status'] == 'blocked'
                         else 'Поручение остановилось с ошибкой')
                facts['general-failed'] = signal('execution', ATTENTION, title,
                                                  problem, op.get('updated_at'))
            return facts
        root = Path(t['config']).parent
        state = read(root/'state.json')
        ready = self.workspace.ready(root,state)
        for q in operator_questions.actionable(root, state):
            facts['question-' + q['id']] = signal('decision', ATTENTION,'Нужно ваше решение',
                                                  q['question'],operator_questions.question_revision(q))
        active = operator_control.active(root)
        lifecycle = any(op['action'] in ('resume','new','restart') and op['status'] in ('waiting','queued','running')
                        for op in t['operations'])
        stopped = (not ready and state.get('status') in ('initialized','running','interrupted','blocked','waiting-user','complete')
                   and not active and not lifecycle and not facts)
        if stopped:
            units = state.get('tasks', {})
            accepted = sum(u.get('status') == 'done' for u in units.values())
            facts['stopped'] = signal('stopped',ATTENTION,'Контроллер остановлен',
                f'Готовность результата не подтверждена. Принято задач: {accepted} из {len(units)}.',
                [state.get('status'), accepted, len(units)])
        elif active or ready:
            facts['stopped'] = signal('stopped',CLOSED,'Контроллер остановлен',
                                      'Результат принят.' if ready else 'Контроллер снова работает.',None)

        if not ready:
            events = defaultdict(dict)
            for path in (root/'check-progress').glob('*.json'):
                for key, stamp, event in self.cached(path,check_events):
                    events[key][stamp] = event
            facts.update(repeat_signals(events, previous))
            for path in (root/'execution-cycles').glob('*/*/candidate.json'):
                facts.update(self.cached(path, lambda p: browser_signals(read(p))))
        for key, old in {**previous, **facts}.items():
            if old['kind'] != 'repeat':
                continue
            task_done = state.get('tasks',{}).get(old.get('task_id'),{}).get('status') == 'done'
            ids = old.get('obligations',[])
            verified = bool(ids) and all(self.browser_accepted(root, qid) for qid in ids)
            if ready or task_done or verified:
                facts[key] = signal('repeat',CLOSED,old['title'],
                    'Результат принят.' if ready else 'Контроллер подтвердил завершение проверки или задачи.',None)
        return facts

    @staticmethod
    def browser_accepted(root, qid):
        if not isinstance(qid,str) or len(qid) != 24 or any(c not in '0123456789abcdef' for c in qid):
            return False
        path = root/'operator-questions'/(qid+'-resolved.json')
        return path.is_file() and not path.is_symlink() and read(path).get('review', {}).get('verdict') == 'pass'

    def scan(self):
        try:
            with FileLock(self.directory/'poll.lock'):
                ops = self.workspace.server.actions.operations(history=True)
                _, tasks = self.workspace.catalog(ops)
                path = self.directory/'monitor-status.json'
                status = read(path) if path.exists() else {}
                archive = self.workspace.archive_file
                archived = read(archive) if archive.exists() else {}
                completions = []
                for task in tasks.values():
                    if self.stop.is_set():
                        break
                    try:
                        previous = status.get(task['id'],{})
                        diagnostics = observer_diagnostics.latest(task,self,previous.get('diagnostics',{}))
                        self.update(task, diagnostics)
                        completed_at = self.workspace.completed_at(task)
                        last_completion = previous.get('completed_at')
                        observed_after = previous.get('checked_at', self.started_at)
                        is_archived = task['id'] in archived.get(task['project'], {})
                        if completed_at and not last_completion and not is_archived and completed_at >= observed_after:
                            completions.append(task['name'])
                        status[task['id']] = dict(checked_at=time.time(), diagnostics=diagnostics,
                                                  completed_at=completed_at or last_completion)
                    except (OSError,ValueError,KeyError,TypeError):
                        status.setdefault(task['id'],{})['failed_at'] = time.time()
                        logging.getLogger(__name__).exception('Assignment observation unavailable for %s', task['id'])
                save(path,status)
                if completions:
                    from desktop_notifications import deliver
                    for name in completions:
                        deliver(body='Поручение завершено: ' + name)
        except BlockingIOError:
            pass  # A second local web server already owns this observation pass.

    def signals(self, key):
        path = self.directory/(key+'.json')
        return read(path) if path.is_file() else {}

    def health_records(self):
        path = self.directory/'monitor-status.json'
        return read(path) if path.is_file() else {}

    def health(self, key, *, records=None):
        record = (self.health_records() if records is None else records).get(key,{})
        checked = record.get('checked_at')
        if record.get('failed_at'):
            status = 'error'
        elif not checked:
            status = 'pending'
        elif time.time() - checked > 3 * INTERVAL:
            status = 'stale'
        else:
            status = 'active'
        return {**record, 'status':status}

    def update(self, task, diagnostics):
        key = task['id']
        previous = self.signals(key)
        facts = self.observations(task,previous)
        report = diagnostics.get('report') or {}
        started = observer_diagnostics.attempt_started(task)
        issue = diagnostics.get('issue')
        collection_at = diagnostics.get('collection_at')
        if issue and (not collection_at or collection_at >= started):
            facts['diagnostics-collection'] = signal('diagnostics',ATTENTION,'Проблема со сбором диагностики',
                                                     issue,collection_at)
        elif diagnostics.get('collection') == 'succeeded':
            facts['diagnostics-collection'] = signal('diagnostics',CLOSED,'Сбор диагностики','Отчёт собран и прочитан.',None)
        if report:
            problem = report.get('problem')
            confirmed_ready = task['config'] and self.workspace.ready(Path(task['config']).parent,read(Path(task['config']).parent/'state.json'))
            if not task['config']:
                confirmed_ready = any(op['id'] == task['id'] and op.get('general') and op['status']=='succeeded'
                                      for op in task['operations'])
            historical = not observer_diagnostics.current_report(report, started)
            if problem and not confirmed_ready and not historical:
                facts['diagnostics-report'] = signal('diagnostics',ATTENTION,'Ошибка в последней диагностике',problem,report['at'])
            elif not historical:
                reason = 'Результат принят.' if confirmed_ready else 'В более свежем отчёте эта ошибка не указана.'
                facts['diagnostics-report'] = signal('diagnostics',CLOSED,'Последняя диагностика',reason,report['at'])
        for identity, old in previous.items():
            if identity in facts or old['status'] == CLOSED:
                continue
            if superseded_signal(identity, old, diagnostics, started):
                facts[identity] = signal(old['kind'], CLOSED, old['title'], history_reason(old), old.get('proof'))
            elif old['kind'] == 'decision':
                facts[identity] = signal('decision',CLOSED,old['title'],'Вопрос больше не ожидает ответа.',None)
        records = dict(previous)
        notify = False
        for identity, fact in facts.items():
            old = previous.get(identity,{})
            if fact['status'] == CLOSED and (not old or old['status'] == CLOSED):
                continue
            if all(old.get(k) == v for k,v in fact.items()):
                continue
            now = time.time()
            history = old.get('history',[]) + [dict(at=now, detail=fact['detail'], status=fact['status'])]
            records[identity] = {**fact, 'first_seen':old.get('first_seen',now), 'updated_at':now, 'history':history[-20:]}
            if fact['status'] == ATTENTION and old.get('status') != ATTENTION and not identity.startswith('question-'):
                notify = True  # Mailbox questions already send a desktop notification.
        if records != previous:
            save(self.directory/(key+'.json'),records)
            if notify:
                from desktop_notifications import deliver
                deliver(body='Поручение требует внимания: ' + task['name'])
