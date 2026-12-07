"""Durable plans for assignments executed in the user's project folder."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import time
import uuid

from controller import Blocked, Interrupted, parse_json, read, save
from platform_support import FileLock


PLANNING = """Сначала прочитай применимые инструкции LLM (AGENTS.md, GIGACODE.md и ссылки из них),
затем нужные материалы проекта. Найди зарегистрированную процедуру и используй её как есть.
Спланируй только запрошенную работу. Раздели независимые исследования на шаги read.
Изменения и штатные команды, способные менять состояние, относятся к write.
Для каждого шага укажи проверяемый результат. Приведи реальные источники (путь и найденное правило).
Верни JSON {"sources":["источник и правило"],"steps":[{"id":"a","title":"действие",
"mode":"read|write","depends_on":[],"check":"как проверить результат"}]}.
Если источников нет, верни пустой список. Для простого запроса достаточно одного шага.
Если без выбора человека нельзя построить даже частичный план, верни {"question":"конкретный вопрос"}.
Локальный выбор, от которого зависят отдельные шаги, оставь этим шагам.
Только при явно запрошенном согласовании плана или существенном выборе подхода добавь
"approval":"причина и что именно нужно согласовать". Применение известной процедуры, инструмента
или разрешённого MCP само по себе согласования не требует."""

STEP = """Выполни только указанный шаг, проверь критерий и приведи доказательство в {"result":"итог и источник"}.
Учитывай сохранённые ответы и уже выполненные действия. Если нужен человек, верни {"question":"выбор и причина"}.
Если продолжение зависит от внешнего события, например принятия PR, верни
{"wait":"какое действие требуется, ссылка или номер и как проверить наступление события"}.
Не объявляй ожидание успешным результатом. Верни ровно один из этих исходов одним JSON-объектом.
Доказательства и оговорки включай в его строковое значение."""
DECISION = """Найди ответ в инструкциях, материалах и исходном запросе. Верни {"answer":"ответ с источником"}
или {"needs_user":true}, если необходимы выбор, сведения или разрешение самого пользователя.
Явную просьбу согласовать план обязан выполнить человек."""
RECONCILE = """Предыдущая попытка записи могла выполниться частично. Проверь фактическое состояние
только чтением. Верни {"result":"доказанный готовый результат"}, {"retry":"что именно осталось безопасно
выполнить, на основании какой проверки"} или {"question":"что нельзя установить и какое решение требуется"}.
Если результат зависит от внешнего события, верни {"wait":"что ожидается и как проверить"}.
Верни ровно один из этих исходов одним JSON-объектом."""
FINAL = """Независимо проверь исходную постановку, правила проекта и доказательства всех шагов.
Верни {"result":"итог для пользователя, что сделано и чем подтверждено"} только при достижении цели.
Иначе верни {"step":"id шага, нуждающегося в доработке","correction":"что исправить и почему"}."""


def string(value):
    return isinstance(value, str) and bool(value.strip())


def validate_plan(value):
    steps = value.get('steps')
    sources = value.get('sources')
    if (not isinstance(steps, list) or not steps or not isinstance(sources, list)
            or not all(string(s) for s in sources) or ('approval' in value and not string(value['approval']))):
        raise ValueError('План должен содержать шаги и список использованных источников.')
    known = set()
    normalized = []
    for step in steps:
        if not isinstance(step, dict) or not all(string(step.get(k)) for k in ('id','title','mode','check')):
            raise ValueError('У шага отсутствуют идентификатор, название, режим или критерий.')
        deps = step.get('depends_on')
        if (step['id'] in known or step['mode'] not in ('read','write') or not isinstance(deps,list)
                or not all(string(dep) for dep in deps) or len(set(deps)) != len(deps)):
            raise ValueError('Некорректные зависимости, режим или идентификатор шага.')
        known.add(step['id'])
        normalized.append({k:step[k] for k in ('id','title','mode','depends_on','check')})
    ordered = set()
    while ordered != known:
        ready = {s['id'] for s in normalized if set(s['depends_on']) <= ordered} - ordered
        if not ready:
            raise ValueError('В плане есть цикл или ссылка на отсутствующий шаг.')
        ordered.update(ready)
    return [{**s, 'status':'pending'} for s in normalized]


class PermissionDenied(ValueError):
    pass


class GeneralPlan:
    def __init__(self, ui, session, cancel, binding):
        self.ui, self.session, self.cancel = ui, session, cancel
        self.path = ui.folder/'general-plan.json'
        self.project_lock = ui.folder.parent/('general-write-' + binding['project'] + '.lock')
        self.resuming = self.path.exists()
        self.state = read(self.path) if self.resuming else dict(steps=[], sources=[], answers=[])
        self.persist()

    def persist(self):
        now = time.time()
        self.state['updated_at'] = now
        history = self.state.setdefault('step_journal', {})
        for step in self.state['steps']:
            journal = history.setdefault(step['id'], [])
            if not journal or journal[-1]['status'] != step['status']:
                journal.append(dict(at=now, status=step['status']))
                del journal[:-80]
        save(self.path, self.state)

    def ask_model(self, role, prompt, data, mode='plan'):
        instruction = prompt + '\n' + json.dumps(data, ensure_ascii=False)
        raw = self.session(role, instruction, mode)
        try:
            return parse_json(raw)
        except Blocked as exc:
            raise ValueError('Агент вернул ответ без однозначного JSON-объекта.') from exc

    def check_cancel(self):
        if self.cancel.is_set():
            raise Interrupted('Поручение остановлено.')

    def answer(self, owner, question, *, blocking=True):
        if 'decision' not in owner:
            verdict = self.ask_model('decision', DECISION, dict(question=question, plan=self.state))
            if string(verdict.get('answer')):
                answer = dict(question=question, auditor=verdict['answer'])
            elif verdict.get('needs_user') is True:
                owner['decision'] = uuid.uuid4().hex
                self.persist()
            else:
                raise ValueError('Аудитор не подтвердил необходимость вопроса.')
        if 'decision' in owner:
            if blocking:
                response = self.ui.ask('text', question, question_id=owner['decision'])
            else:
                response = self.ui.poll_answer(owner['decision'], 'text', question)
                if response is None:
                    return None
            answer = dict(question=question, operator=response)
        if answer in self.state['answers']:
            raise ValueError('Повторился вопрос с уже сохранённым ответом: ' + question)
        self.state['answers'].append(answer)
        owner.pop('decision', None)
        owner.pop('question', None)
        self.ui.write(answers=[a for a in self.state['answers'] if 'operator' in a])
        return answer

    def plan(self):
        while not self.state['steps']:
            if self.state.get('question'):
                self.answer(self.state, self.state['question'])
                self.persist()
            proposal = self.ask_model('planning', PLANNING, self.state['answers'])
            if string(proposal.get('question')):
                self.state['question'] = proposal['question']
            else:
                self.state.update(steps=validate_plan(proposal), sources=proposal['sources'])
                if proposal.get('approval'):
                    self.state['approval'] = proposal['approval']
            self.persist()
        if self.state.get('approval'):
            reason = self.state['approval']
            if 'decision' not in self.state:
                verdict = self.ask_model('decision', DECISION, dict(question=reason, plan=self.state))
                if string(verdict.get('answer')):
                    self.state['answers'].append(dict(question=reason,auditor=verdict['answer']))
                    del self.state['approval']
                    self.persist()
                    return
                if verdict.get('needs_user') is not True:
                    raise ValueError('Не определено основание для согласования.')
                self.state['decision'] = uuid.uuid4().hex
                self.persist()
            titles = '\n'.join(s['title'] for s in self.state['steps'])
            choice = self.ui.ask('choose', reason + '\n' + titles, ['Выполнить план','Изменить план'],
                                 question_id=self.state['decision'])
            if choice == 1:
                self.state['question'] = 'Что изменить в плане?'
                self.state['steps'] = []
                self.state.pop('step_journal', None)
                self.state['decision'] = uuid.uuid4().hex
            else:
                del self.state['decision']
            del self.state['approval']
            self.persist()

    def data(self, step):
        return dict(step=step, sources=self.state['sources'], answers=self.state['answers'],
                    dependencies={s['id']:s.get('result') for s in self.state['steps'] if s['id'] in step['depends_on']})

    def invalidate(self, step_id, reason):
        changed = {step_id}
        for _ in self.state['steps']:
            changed.update(s['id'] for s in self.state['steps'] if set(s['depends_on']) & changed)
        for step in self.state['steps']:
            if step['id'] in changed:
                step['status'] = 'reconcile' if step['mode'] == 'write' else 'pending'
                step['correction'] = reason
                step.pop('candidate', None)
                step.pop('response_details', None)
                step.pop('wait', None)
                step.pop('question', None)
                step.pop('decision', None)
        self.persist()

    def accept_output(self, step, output):
        transitions = {
            'result': ('candidate', 'review'),
            'question': ('question', 'question'),
            'wait': ('wait', 'external'),
            'retry': ('remaining', 'pending'),
        }
        # Null placeholders are common in otherwise usable structured replies.
        actions = [field for field in transitions if field in output and output[field] is not None]
        if len(actions) != 1:
            fields = ', '.join(actions) if actions else 'нет допустимого исхода'
            raise ValueError('Неоднозначный ответ исполнителя шага. Исходы: ' + fields)
        action, = actions
        value = output[action]
        if not string(value):
            raise ValueError('Ожидается непустое строковое значение поля ' + action + '.')
        details = {key: item for key, item in output.items() if key != action and item is not None}
        if action == 'retry' and (step['status'] != 'reconcile' or details):
            raise ValueError('Повтор записи требует однозначного результата сверки предыдущей попытки.')
        if details:
            # Keep qualifications available for review and follow-up decisions.
            step['response_details'] = details
        else:
            step.pop('response_details', None)
        key, status = transitions[action]
        step.update({key:value, 'status':status, 'updated_at':time.time()})
        self.persist()

    def read_batch(self, steps):
        for step in steps:
            step.update(status='running', updated_at=time.time())
        self.persist()
        errors = []
        with ThreadPoolExecutor(max_workers=len(steps)) as pool:
            futures = {pool.submit(self.ask_model,'research',STEP,self.data(s)):s for s in steps}
            for future in as_completed(futures):
                try:
                    self.accept_output(futures[future], future.result())
                except Exception as exc:
                    errors.append(exc)
        if errors:
            raise errors[0]

    def write_step(self, step):
        # Two assignments may target the same registered project.
        while True:
            self.check_cancel()
            lock = FileLock(self.project_lock)
            try:
                lock.__enter__()
                break
            except BlockingIOError:
                time.sleep(.5)
        try:
            step.update(status='running', updated_at=time.time())
            self.persist()
            output = self.ask_model('execution',STEP,self.data(step),'auto-edit')
            self.accept_output(step, output)
        finally:
            lock.__exit__(None,None,None)

    def advance(self):
        steps = self.state['steps']
        done = {s['id'] for s in steps if s['status'] == 'done'}
        eligible = [s for s in steps if s['status'] != 'done' and set(s['depends_on']) <= done]
        for step in eligible:
            if step['status'] == 'review':
                verdict = self.ask_model('review','Проверь критерий шага и результат по фактам. '
                    'Учитывай все факты и оговорки из response_details, если это поле есть. '
                    'Верни {"accepted":true} или {"correction":"конкретное замечание"}.', self.data(step))
                if verdict == {'accepted':True}:
                    step.update(status='done',result=step.pop('candidate'),updated_at=time.time())
                    self.persist()
                else:
                    self.correct(step, verdict)
                return
            if step['status'] == 'reconcile':
                output = self.ask_model('review',RECONCILE,self.data(step))
                self.accept_output(step, output)
                return
        reads = [s for s in eligible if s['status']=='pending' and s['mode']=='read']
        if reads:
            self.read_batch(reads[:3])
            return
        for step in eligible:
            if step['status'] == 'pending':
                self.write_step(step)
                return
        for step in eligible:
            if step['status'] == 'question':
                if self.answer(step, step['question'], blocking=False) is None:
                    break
                step['status'] = 'reconcile' if step['mode']=='write' else 'pending'
                self.persist()
                return
        for step in eligible:
            if step['status'] == 'external' and time.time() >= step.get('next_check',0):
                reply = self.ask_model('research','Только проверь указанное внешнее событие. '
                    'Если оно произошло, верни {"ready":"фактическое доказательство"}, иначе {"pending":true}.',
                    self.data(step))
                if string(reply.get('ready')):
                    step.update(status='reconcile' if step['mode']=='write' else 'pending', evidence=reply['ready'])
                    del step['wait']
                elif reply.get('pending') is True:
                    step['next_check'] = time.time()+120
                else:
                    raise ValueError('Не получен результат проверки внешнего события.')
                step['updated_at'] = time.time()
                self.persist()
                return
        if any(s['status'] in ('question','external') for s in eligible):
            time.sleep(.5)
            return
        raise ValueError('В плане нет доступного шага.')

    def correct(self, step, verdict):
        reason = verdict.get('correction')
        if not string(reason) or reason in step.get('corrections', []):
            raise ValueError('Аудитор не подтвердил исправление: ' + str(reason))
        step.setdefault('corrections', []).append(reason)
        self.invalidate(step['id'],reason)

    def run(self):
        # Persist the evidence before a retry. Interrupted writes always go through reconciliation.
        for attempt in range(2):
            try:
                return self.execute()
            except PermissionDenied:
                raise
            except (ValueError, OSError) as exc:
                if attempt:
                    raise
                self.check_cancel()
                self.state['recovery'] = str(exc)
                self.persist()
                self.ui.notify('Восстановление после ошибки: ' + str(exc))
                self.ui.write(failure=None)
                self.resuming = True

    def execute(self):
        self.ui.write(phase='planning')
        while not self.state['steps'] or self.state.get('approval'):
            self.plan()
        if self.resuming:
            for step in self.state['steps']:
                if step['status'] == 'running':
                    step['status'] = 'reconcile' if step['mode']=='write' else 'pending'
                elif step['status'] == 'done':
                    step.update(status='review', candidate=step['result'])
            self.persist()
        self.ui.write(phase='execution')
        while True:
            self.check_cancel()
            if all(step['status']=='done' for step in self.state['steps']):
                self.ui.write(phase='review')
                plan = {key:value for key, value in self.state.items() if key != 'step_journal'}
                verdict = self.ask_model('review', FINAL, plan)
                if set(verdict) == {'result'} and string(verdict['result']):
                    return verdict['result']
                step = next((s for s in self.state['steps'] if s['id']==verdict.get('step')), None)
                if step is None:
                    raise ValueError('Аудитор не указал шаг для исправления.')
                self.correct(step, verdict)
                self.ui.write(phase='execution')
            else:
                self.advance()
