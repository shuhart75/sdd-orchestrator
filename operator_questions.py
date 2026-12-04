"""Durable task-scoped mailbox. The second terminal never writes controller state."""
from __future__ import annotations
from contextlib import contextmanager
import hashlib
import json
import os
import re
from pathlib import Path
import shlex
import sys
import threading
import time

from platform_support import FileLock

_LOCK = threading.RLock()


class WaitingForOperator(RuntimeError):
    def __init__(self, message, question_ids=()):
        super().__init__(message)
        self.question_ids = list(question_ids)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@contextmanager
def locked(root):
    folder = Path(root) / 'operator-questions'
    folder.mkdir(parents=True, exist_ok=True)
    if folder.is_symlink():
        raise ValueError('Question mailbox must not be a symlink')
    with _LOCK:
        deadline = time.monotonic() + 10
        while True:
            lock = FileLock(folder / 'mailbox.lock')
            try:
                lock.__enter__()
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.05)
        try:
            yield folder
        finally:
            lock.__exit__(None, None, None)


def binding(root):
    from controller import read, digest
    root = Path(root)
    config = read(root / 'config.json')
    return {'requirements': config['requirements_sha256'],
            'plan': digest(root / 'plan.json') if (root / 'plan.json').is_file() else None}


def _acceptance_binding(root, bound):
    from controller import read
    state = Path(root) / 'state.json'
    revision = read(state).get('acceptance_revision') if state.is_file() else None
    return {**bound, 'acceptance_revision': revision['id']} if revision else bound


SERVICE_START_OPTIONS = ('Разрешить этот запуск', 'Не запускать')


def legacy_service_approval(question):
    return (question.get('topic', '').startswith('service:')
            and question.get('options') == list(SERVICE_START_OPTIONS)
            and not question.get('manual_check') and not question.get('action')
            and not any(request.get('model') for request in question.get('requests', [])))


def _scoped_binding(question, bound, acceptance):
    if (not question.get('action') and not legacy_service_approval(question)
            and (question['task'] == 'integration' or question.get('manual_check'))):
        return acceptance
    return bound


def _binding_matches(question, bound, acceptance, *, historical=False):
    recorded = question.get('binding', {})
    if historical or legacy_service_approval(question):
        # Service identity and its frozen artifacts are verified on launch.
        # Older controllers could put these same approvals in a review revision.
        return {k: v for k, v in recorded.items() if k != 'acceptance_revision'} == bound
    return recorded == _scoped_binding(question, bound, acceptance)


def command(root):
    # Use the installed launcher, not a guessed Downloads path.
    argv = [sys.executable, str(Path(__file__).resolve().with_name('bootstrap.py')),
            '--answers-config', str(Path(root).resolve() / 'config.json')]
    if os.name == 'nt':
        return '& ' + ' '.join("'" + a.replace("'", "''") + "'" for a in argv)
    return shlex.join(argv)


def _load(path):
    if path.is_symlink():
        raise ValueError('Question/answer must not be a symlink')
    return json.loads(path.read_text(encoding='utf-8'))


def validate_manual_check(value):
    """A human check is reproducible evidence, never a blanket permission."""
    if value is None:
        return None
    from urllib.parse import urlsplit
    if not isinstance(value, dict):
        raise ValueError('manual_check must be an object')
    for field in ('url', 'artifact', 'preconditions'):
        text = value.get(field)
        if not isinstance(text, str) or not text.strip() or len(text) > 4000 or any(ord(c) < 32 for c in text):
            raise ValueError('manual_check needs readable ' + field)
    try:
        url = urlsplit(value['url'])
        valid_url = url.scheme in ('http', 'https') and url.hostname and not url.username and not url.password
        url.port
    except ValueError:
        valid_url = False
    if not valid_url:
        raise ValueError('manual_check.url must be an http(s) page URL without credentials')
    requirements = value.get('requirements')
    if not isinstance(requirements, list) or not requirements or any(not isinstance(r, str) or not r.strip() for r in requirements):
        raise ValueError('manual_check needs requirement identifiers')
    steps = value.get('steps')
    if not isinstance(steps, list) or not 1 <= len(steps) <= 20:
        raise ValueError('manual_check needs 1 to 20 steps')
    for step in steps:
        if not isinstance(step, dict) or any(not isinstance(step.get(k), str) or not step[k].strip()
                                            or len(step[k]) > 4000 for k in ('action', 'expected')):
            raise ValueError('Each manual step needs action and expected result')
    return {k: value[k] for k in ('url', 'artifact', 'preconditions', 'requirements', 'steps')}


def request(root, task, topic, question, *, options=None, details=None, generation='', model=None, action=None, manual_check=None):
    from controller import read, save
    if not all(isinstance(v, str) and v.strip() for v in (task, topic, question)):
        raise ValueError('Question needs a task, topic and readable question')
    if len(question) > 16000 or len(topic) > 200:
        raise ValueError('Question is too long')
    options = options or []
    if not isinstance(options, list) or any(not isinstance(v, str) or not v.strip() for v in options):
        raise ValueError('Invalid question options')
    manual_check = validate_manual_check(manual_check)
    bound = binding(root)
    bound = _scoped_binding({'task': task, 'topic': topic, 'options': options,
                             'action': action, 'manual_check': manual_check},
                            bound, _acceptance_binding(root, bound))
    key = fingerprint({'binding': bound, 'task': task, 'topic': topic.strip().casefold(),
                       'generation': generation, **({'manual_check': manual_check} if manual_check else {})})[:24]
    with locked(root) as folder:
        path = folder / (key + '.json')
        if path.exists():
            value = _load(path)
            if action is not None and value.get('action') != action:
                raise ValueError('Question action changed; preserve the previous decision')
            variant = {'model': model, 'question': question, 'details': details}
            if variant not in value['requests']:
                value['requests'].append(variant)
                save(path, value)
        else:
            value = {'id': key, 'binding': bound, 'task': task, 'topic': topic,
                     'question': question, 'options': options, 'created_at': time.time(),
                     'requests': [{'model': model, 'question': question, 'details': details}]}
            if manual_check:
                value['manual_check'] = manual_check
            if action is not None:
                value['action'] = action
            save(path, value)
    from browser_workflow import delegate
    if delegate(root, value):
        return key
    # Delivery is best effort; the durable mailbox remains the source of truth.
    from desktop_notifications import notify_question
    state_path = Path(root) / 'state.json'
    if not state_path.is_file() or needs_operator(value, read(state_path)):
        notify_question(root, key)
    return key


def questions(root, pending_only=False, *, historical=False):
    if not (Path(root) / 'operator-questions').exists():
        return []
    bound = binding(root)
    acceptance = _acceptance_binding(root, bound)
    with locked(root) as folder:
        result = []
        for path in sorted(folder.glob('*.json')):
            if path.name.endswith(('-answer.json', '-resolved.json', '-automation.json')):
                continue
            value = _load(path)
            if not _binding_matches(value, bound, acceptance, historical=historical):
                continue
            answer_path = folder / (value['id'] + '-answer.json')
            resolution = folder / (value['id'] + '-resolved.json')
            value['answer'] = _load(answer_path) if answer_path.exists() else None
            value['resolved'] = _load(resolution) if resolution.exists() else None
            automation = folder / (value['id'] + '-automation.json')
            value['automation'] = _load(automation) if automation.exists() else {}
            from browser_workflow import enabled
            delegated = enabled(root) and value['automation'].get('status') == 'assigned'
            if not pending_only or not (value['answer'] or value['resolved'] or delegated):
                result.append(value)
        return result


def service_retry_scheduled(question, state):
    """A saved stand question follows its owning task back into the queue on resume."""
    if question.get('topic') != 'service-recovery' or question.get('action') or is_verification(question):
        return False
    task = state.get('tasks', {}).get(question['task'], {})
    return (task.get('status') in ('pending', 'running', 'waiting-scope')
            and question['id'] in task.get('question_ids', []))


def needs_operator(question, state):
    """Candidate questions become actionable once their task actually waits."""
    if (legacy_service_approval(question) or service_retry_scheduled(question, state)
            or (question['task'] == 'service-restore' and question['topic'].startswith('version:'))):
        return False
    task_id = question['task']
    record = state.get('integration') if task_id == 'integration' else state.get('tasks', {}).get(task_id)
    if record is None:
        # Planning, service handoff and other run-level decisions have no task record.
        return True
    requests = question.get('requests', [])
    if not requests or any(not request.get('model') for request in requests):
        return True
    if record.get('status') == 'done':
        return is_verification(question)
    return record.get('status') == 'waiting-user' and question['id'] in record.get('question_ids', [])


def actionable(root, state=None):
    from controller import read
    if state is None:
        path = Path(root) / 'state.json'
        state = read(path) if path.is_file() else {}
    return [q for q in questions(root, pending_only=True) if needs_operator(q, state)]


def notify_actionable(root, state, ids=None):
    from desktop_notifications import notify_question
    for question in actionable(root, state):
        if ids is None or question['id'] in ids:
            notify_question(root, question['id'])


def question_revision(question):
    """Bind browser answers to the exact decision and context displayed."""
    return fingerprint({k: question.get(k) for k in (
        'id', 'binding', 'task', 'topic', 'question', 'options', 'requests', 'action', 'manual_check')})


def answer(root, question_id, text, explanation='', *, idempotent=False, expected_revision=None):
    from controller import read, save
    if not isinstance(text, str) or not text.strip() or len(text) > 32000:
        raise ValueError('Answer must be nonempty and at most 32000 characters')
    if not isinstance(explanation, str) or len(explanation) > 32000:
        raise ValueError('Explanation must be text of at most 32000 characters')
    current = {q['id']: q for q in questions(root)}
    if question_id not in current:
        raise ValueError('Question is stale or belongs to different inputs')
    with locked(root) as folder:
        question = _load(folder / (question_id + '.json'))
        bound = binding(root)
        if not _binding_matches(question, bound, _acceptance_binding(root, bound)):
            raise ValueError('Question is stale or belongs to different inputs')
        if expected_revision is not None and question_revision(question) != expected_revision:
            raise ValueError('Question changed; refresh before answering')
        path = folder / (question_id + '-answer.json')
        if idempotent and path.exists():
            previous = _load(path)
            if (previous.get('binding') == question['binding']
                    and previous.get('text') == text.strip()
                    and previous.get('explanation', '') == explanation.strip()
                    and previous.get('action_sha256') == (
                        fingerprint(question['action']) if question.get('action') is not None else None)):
                return previous
        if path.exists() or (folder / (question_id + '-resolved.json')).exists():
            raise ValueError('Question already answered/resolved; previous decision preserved')
        state_path = Path(root) / 'state.json'
        if expected_revision and state_path.is_file():
            state = read(state_path)
            if service_retry_scheduled(question, state):
                raise ValueError('Контроллер повторно проверит стенд. Ответ на прежний вопрос уже не требуется.')
            if not needs_operator(question, state):
                raise ValueError('Контроллер продолжает задачу. Этот вопрос пока не требует ответа.')
        value = {'question': question_id, 'binding': question['binding'],
                 'text': text.strip(), 'explanation': explanation.strip(), 'answered_at': time.time()}
        if question.get('action') is not None:
            value['action_sha256'] = fingerprint(question['action'])
        save(path, value)
    return value


def replies(root, task):
    return [{'id': q['id'], 'topic': q['topic'], 'question': q['question'], 'answer': q['answer'],
             **({'manual_check': q['manual_check']} if q.get('manual_check') else {})}
            for q in questions(root) if q['answer'] and (task is None or q['task'] == task)]


def is_verification(question):
    return bool(question.get("manual_check") or question.get("automation", {}).get("verification"))


def manual_state(root, task):
    records = [{'id': q['id'], 'check': q.get('manual_check'), 'answer': q['answer'], 'automation': q.get('automation', {})}
               for q in questions(root) if is_verification(q)
               and (task == 'integration' or q['task'] == task)]
    return fingerprint(records) if records else None


def require_manual_answers(root):
    pending = [q['id'] for q in questions(root, pending_only=True) if is_verification(q)]
    if pending:
        raise WaitingForOperator('Нужны результаты ручной проверки; откройте вопросы в отдельном терминале', pending)


def response(root, key):
    return next((q['answer'] for q in questions(root) if q['id'] == key), None)


def resolve_task(root, task):
    from controller import save
    for q in questions(root, pending_only=True):
        if q['task'] == task and not is_verification(q):
            with locked(root) as folder:
                save(folder / (q['id'] + '-resolved.json'),
                     {'reason': 'Task accepted through a verified candidate', 'resolved_at': time.time()})


def resolve_service_recovery(root, key):
    from controller import save
    pending = next((q for q in questions(root, pending_only=True)
                    if q['id'] == key and q['topic'] == 'service-recovery'), None)
    if pending:
        with locked(root) as folder:
            target = folder / (key + '-resolved.json')
            if not target.exists() and not (folder / (key + '-answer.json')).exists():
                save(target, {'reason': 'Startup diagnosis returned to the executor', 'resolved_at': time.time()})


def interact(config, ui):
    root = Path(config).resolve().parent
    pending = actionable(root)
    if not pending:
        ui.notify('Вопросов без ответа нет. Работающий контроллер не запускается повторно.')
        return
    for q in pending:
        from operator_display import render_question
        ui.notify(render_question(root, q))
        if q['options']:
            choices = [*q['options'], 'Свой ответ', 'Ответить позже']
            selected = ui.choose('Ваш ответ:', choices)
            if selected == len(choices)-1:
                continue
            text = choices[selected] if selected < len(q['options']) else ui._read('Ответ: ')
        else:
            text = ui._read('Ответ (пустая строка: позже): ')
            if not text.strip():
                continue
        explanation = ui._read('Пояснение (необязательно): ')
        ui.confirm('Сохранить ответ?\n' + text + ('\n' + explanation if explanation else ''), 'Сохранить')
        answer(root, q['id'], text, explanation)
        ui.notify('Ответ сохранён. Контроллер продолжит зависимую работу и заново проверит результат. '
                  'Если запуск остановлен, выберите продолжение в обычном мастере.')


class InvalidControlRequest(ValueError):
    """An explicit request exists, but choosing an action would be ambiguous."""


def control_result(text):
    """Extract explicit control objects, independently of review verdict parsing.

    Prose and diff blocks are presentation. They never become executable actions.
    Multiple distinct requests or a malformed explicit request require clarification.
    """
    from controller import parse_json, Blocked
    kinds = ('operator_question', 'scope_request', 'service_request', 'service_action', 'isolated_check_request')
    documents, invalid = [], False
    blocks = list(re.finditer(r'^[ \t]*```([^\n`]*)\n(.*?)^[ \t]*```[ \t]*$', text, re.M | re.S))
    if blocks:
        for block in blocks:
            if block[1].strip().lower() not in ('', 'json'):
                continue
            try:
                documents.append(json.loads(block[2]))
            except ValueError:
                invalid |= any(re.search(r'"' + kind + r'"\s*:', block[2]) for kind in kinds)
    else:
        try:
            documents.append(parse_json(text))
        except (Blocked, ValueError, TypeError):
            invalid = any(re.search(r'"' + kind + r'"\s*:', text) for kind in kinds)
    requests = {}
    for document in documents:
        if not isinstance(document, dict):
            continue
        for kind in kinds:
            if kind in document:
                if not isinstance(document[kind], dict):
                    invalid = True
                else:
                    requests[fingerprint([kind, document[kind]])] = (kind, document[kind])
    if invalid or len(requests) > 1:
        raise InvalidControlRequest('Explicit request is malformed or contains competing actions')
    if not requests:
        return None
    kind, original = next(iter(requests.values()))
    if kind != 'operator_question':
        return kind, original
    value = dict(original)
    question = value.get('question') or value.get('request') or value.get('message')
    if not isinstance(question, str) or not question.strip():
        raise InvalidControlRequest('Explicit question has no readable question text')
    topic = value.get('topic') or value.get('subject')
    if not isinstance(topic, str) or not topic.strip():
        topic = 'question-' + fingerprint(question)[:20]
    try:
        validate_manual_check(value.get('manual_check'))
    except ValueError as exc:
        raise InvalidControlRequest(str(exc)) from exc
    value.update(topic=topic, question=question)
    extra = {k: v for k, v in original.items() if k not in ('question', 'request', 'message', 'topic', 'subject', 'options', 'details', 'manual_check')}
    if extra:
        value['details'] = {'details': original.get('details'), 'context': extra}
    return kind, value


def execution_control(text):
    """Protocol repair belongs to the executor, not to the human operator."""
    try:
        return control_result(text)
    except InvalidControlRequest as exc:
        return 'request_repair', {'diagnostic': str(exc),
            'instruction': 'Return one valid control object at a time, using the documented schema. '
            'Preserve all requested work; request prerequisites first. Do not ask the operator to fix JSON.'}


def control_or_question(text):
    try:
        return control_result(text)
    except InvalidControlRequest as exc:
        return 'operator_question', {
            'topic': 'clarify-control-' + fingerprint(text)[:20],
            'question': 'Модель запросила решение, но запрос неоднозначен. Как следует продолжить?',
            'details': {'diagnostic': str(exc), 'model_output': text[:32000]}}


def register(runner, task, value, control):
    """Store questions without interpreting model patches as executable code."""
    import scope_repair
    kind, request_data = control
    if scope_repair.is_request(kind, request_data):
        try:
            return scope_repair.prepare(runner, task, value, request_data)
        except ValueError as exc:
            return request(runner.root, task['id'], 'scope-unavailable-' + fingerprint(request_data)[:20],
                'Нужное исправление выходит за область задачи и не может быть автоматически разрешено. '
                'Как изменить план или устранить внешнюю причину?',
                details={'reason': str(exc), 'model_request': request_data,
                         'rule': 'Этот ответ не расширяет область записи; защищённые пути и независимые задачи сохраняют свои границы.'},
                model=value['model'])
    if request_data.get('manual_check') is not None:
        validate_manual_check(request_data['manual_check'])
    try:
        return request(runner.root, task['id'], request_data.get('topic'), request_data.get('question'),
            options=request_data.get('options'), details=request_data.get('details'),
            generation=value.get('answer_generation', ''), model=value['model'],
            manual_check=request_data.get('manual_check'))
    except (ValueError, TypeError) as exc:
        return request(runner.root, task['id'], 'clarify-question-' + fingerprint(request_data)[:20],
            'Модель запросила решение. Уточните, как следует продолжить.',
            details={'diagnostic': str(exc), 'model_request': request_data}, model=value['model'])


PROMPT = '''If a required business/environment fact needs a human answer, do not guess or spin.
First check the pinned task acceptance contract. If it explicitly permits this fact to remain
unknown without blocking this task, record the unresolved decision and its impact in the task report,
complete the permitted work and submit it for independent review. Do not invent an answer or mark
the requirement satisfied. This exception does not apply to required proof or mandatory decisions.
Otherwise finish independent permitted work, then return JSON
{"operator_question":{"topic":"stable-short-topic","question":"clear question in Russian",
"options":["choice 1","choice 2"],"details":"why this answer is needed"}}.
Use installed browser tools for reproducible UI checks before asking the operator to test.
A manual_check is assigned to the executor when automatic browser checks are enabled; it is not a human answer.
After a recorded current browser failure, use the SAME operator_question
with an additional "manual_check" object:
{"url":"http://actual-stand/page","artifact":"actual build/manifest identity",
"requirements":["actual requirement ID"],"preconditions":"role, test record and necessary setup",
"steps":[{"action":"specific action in Russian","expected":"observable expected result in Russian"}]}.
Provide the real reachable page URL from stand evidence, not a guessed route or a filesystem path.
Never fabricate build identity or test credentials. If these facts are missing, request them first.
Ask whether ALL listed results match; offer success, mismatch and unable-to-check answers.
Ask for the failing step and observation on mismatch. If screenshots are required, state exactly
which views to capture and where to save them; a yes answer does not create image evidence.
An agreement to check later is NOT a successful check. Honor an existing decision for final manual
control: finish independent work, keep the obligation open, and prepare this question at final integration.
Do not retry an actual denied action without changed conditions. A historic tooling limitation alone
does not prohibit a newly available approved browser; preserve genuine human decisions. Final review must inspect recorded manual
results and any required artifacts, retaining gaps and failures rather than treating permission as proof.
For follow-ups to a browser checklist, keep its topic and include the complete updated manual_check.
The controller routes same-task/topic verification follow-ups to the executor even if that field is omitted.
Keep business decisions and access prerequisites under their own distinct topics.
Use the same topic for the same decision across attempts. A question is not a failure or acceptance.
For a necessary repair outside task.writes, report an explicit request:
{"scope_request":{"paths":["exact/repository-relative/existing-file"],"reason":"defect and failed check"}}.
Do not edit these files yet. The controller reserves technical paths automatically, queues conflicting
tasks, preserves the pinned plan, then reruns checks of the task and affected accepted owners plus independent review.
Do not ask for permission to bypass corporate policy. Answers cannot waive requirements/checks.
For a negative test with deliberately invalid package registries or configuration, use a disposable
controller-owned check instead of weakening build policy:
{"isolated_check_request":{"reason":"what failure is tested","inputs":["tools/test.py","tests/fixtures"],
"cwd":".","argv":["python3","tools/test.py"],"local_ports":2,"timeout":120}}.
Only declared regular inputs are copied. Source and shared caches are read-only; HOME/cache are fresh.
No external network is allowed. Local mock ports are allocated by the controller and passed as the
JSON array SDD_TEST_PORTS. Do not connect to existing services. Isolation is probed before execution;
unavailable isolation is a check-level blocker, never permission to run outside the sandbox.
Output files remain in the recorded scratch directory. A failed expected operation must be asserted
by the test: the test itself returns zero only after verifying the expected failure.
For a necessary persistent local service, do NOT start it from an agent shell. Return
{"service_request":{"id":"stable-service-name","cwd":"repository-relative directory",
"argv":["installed-executable","argument"],"ports":[8082],
"health":{"url":"http://127.0.0.1:8082/health","status":200},
"artifacts":["path/to/built-artifact"],"reason":"purpose and data scope"}}.
The controller starts the local service, owns the process and reuses healthy services with matching inputs.
Return this request as soon as a service is the next prerequisite; you do not have to finish the task first.
For a Spring Java application using a controller-managed PostgreSQL instance, add "postgresql":
"approved-postgres-service-id" and pass one absolute Spring properties file in
--spring.config.additional-location=file:... . Declare the application listener port in ports.
When the controller returns a startup failure, use its evidence to correct the request.
If it returns an already ready service, verify its artifact and continue without starting a duplicate.
The controller resumes execution after handling the request. A shell launch, including a background
process started by a helper script, does not register a service and cannot replace this handoff.
An operator-confirmed existing service is externally owned: verify readiness and artifact identity,
but do not stop/restart it or overwrite the artifacts it serves. Request operator help if it needs changes.
Use foreground processes only, never daemonize. List artifacts from the repository root using canonical paths without "..".
The command runs in cwd. For cwd="frontend", argv may reference "../backend/tools/server.py",
but list that artifact as "backend/tools/server.py". The controller freezes these files before launch. Include scripts/config needed for launch in artifacts.
To restart a controller-managed service with the SAME frozen artifacts, return
{"service_action":{"id":"service-name","action":"restart","reason":"required experiment step"}}.
Use action="stop" to release an owned service before requesting a replacement; its files remain.
Never replace frozen artifacts inside a pinned no-rebuild experiment.
Do not repeat a completed action without new work/evidence. No rebuild occurs during restart.
Use only approved local tooling and isolated test data. Never propose disabling managed browser/security
policy or using an existing PoC database for destructive experiments. Use Nexus for dependencies.
'''
