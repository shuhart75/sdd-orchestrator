"""Supervise one controller and its independent readers and reviewer."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager
import json
import re
import time
import uuid

from controller import digest, save
from platform_support import FileLock
import read_advice
from read_contract import (INSTRUCTIONS, RULES, InvalidEvidence, ResponseError, decode, require, sha,
                           sources, validate_answer, validate_plan, validate_repair, validate_review)
from transport import parse_events


class DecisionRejected(ValueError):
    """A valid response requested a decision outside its current contract."""


def checked(path):
    if path.is_symlink():
        raise InvalidEvidence('Ссылка в каталоге делегирования.')
    return path


def validate_state(state, *, discovery=False, goal=False, loop=False):
    roles = set(INSTRUCTIONS)
    extra = set()
    if goal:
        roles.add('collect')
        extra.update(('scheduled', 'partial'))
    if loop:
        roles.add('confirm')
        extra.update(('revised','conclusion','blocked'))
    if discovery:
        roles.update(("prepare", "fetch", "operator"))
        extra.update(("added", "waiting", "ready", "captured", "question", "answered"))
    require(state['status'] in {'queued', 'running', 'finished', 'paused', 'failed', 'cancelled',
                                'launch_failed'} and type(state['generation']) is int
            and state['generation'] >= 1 and isinstance(state['tasks'], dict))
    for seq, event in enumerate(state['events'], 1):
        require(event['seq'] == seq and event['role'] in roles
                and read_advice.NAME.fullmatch(event['task'])
                and event['status'] in {'planned', 'candidate', 'reviewed', 'changes', 'redirected',
                                        'stopped', 'failed', 'cancelled'} | extra
                and re.fullmatch('[0-9a-f]{32}', event['attempt']))
    if state['status'] == 'finished':
        require(state['events'] and state['events'][-1]['status'] == 'reviewed')


@contextmanager
def reserve(root, cancel, timeout):
    """A slot is held by the owner for one CLI invocation, including process cleanup."""
    deadline = time.monotonic() + timeout
    with ExitStack() as stack:
        while not cancel.is_set() and time.monotonic() < deadline:
            for index in range(3):
                try:
                    stack.enter_context(FileLock(checked(root / f'slot-{index}.lock')))
                except BlockingIOError:
                    continue
                yield True
                return
            time.sleep(.1)
        yield False


def verify_inputs(project, request):
    hashes, contents = sources(project, request['sources'])
    if hashes != request['sources']:
        raise InvalidEvidence('Исходные материалы изменились.')
    return contents


class Task:
    """Reconstruct the plan from verified receipts. Only the owner appends events."""

    def __init__(self, project, folder, request, state):
        self.project, self.folder = project, folder
        self.request, self.state = request, state
        self.contents = verify_inputs(project, request)
        self.plan = None
        self.parts = {}
        self.answers = {}
        self.problems = {}
        self.instructions = {}
        self.feedback = {}
        self.verdict = None
        self.stop = None
        self.sessions = set()
        self.restore_inputs()
        for event in state['events']:
            if event['status'] in ('failed', 'cancelled'):
                self.failure(event)
                continue
            value = self.evidence(event)
            result = self.apply(event, value)
            require(result == event['status'])
        if state['status'] == 'finished' and not self.reviewed():
            raise InvalidEvidence('Итоговая проверка не подтверждена.')

    def restore_inputs(self):
        """Optional immutable starting material, loaded before replaying any decisions."""

    def packet(self, role, label):
        data = dict(goal=self.request['goal'], binding=self.state['binding'], role=role, task=label)
        if role == 'plan':
            data.update(max_jobs=self.request['jobs'], sources=list(self.contents))
        elif role == 'read':
            part = self.parts[label]
            files = {name: [[n, text] for n, text in enumerate(self.contents[name], 1)]
                     for name in part['sources']}
            data.update(part=part, files=files,
                        instructions=self.instructions.get(label), finding=self.feedback.get(label))
        elif role == 'repair':
            data.update(parts=self.parts, problems=self.problems.copy(), findings=self.feedback,
                        previous={k: self.answers[k] for k in self.problems if k in self.answers})
        else:
            data.update(parts=self.parts, files=self.contents, answers=self.answers.copy(),
                        previous_findings=self.feedback)
        return data

    def prompt(self, role, label, retry):
        packet = self.packet(role, label)
        topics = self.request['advice'].copy()
        if role == 'repair' or retry:
            topics += ['review'] if role == 'review' else ['session', 'evidence']
        advice = read_advice.hints(self.folder.parent.parent, self.request['profile'], topics)
        payload = dict(packet=packet, suggestions=advice, previous_error=retry)
        prompt = RULES + INSTRUCTIONS[role] + '\n' + json.dumps(payload, ensure_ascii=False)
        return prompt, {card['topic']: card['version'] for card in advice}

    def expected_packet(self, event):
        return self.packet(event['role'], event['task'])

    def verified_reply(self, event):
        log = checked(self.folder / event['attempt'])
        stream = checked(log / 'stdout.jsonl')
        prompt = checked(log / 'prompt.txt').read_bytes()
        if digest(stream) != event['sha256'] or sha(prompt) != event['prompt_hash']:
            raise InvalidEvidence('Изменились материалы попытки.')
        payload = json.loads(prompt.rsplit(b'\n', 1)[-1])
        if payload['packet'] != self.expected_packet(event):
            raise InvalidEvidence('Подмена входных данных или версии кандидата.')
        reply = parse_events(stream)
        if (not reply['ok'] or not reply['session_id']
                or sha(reply['session_id'].encode()) != event['session_hash']):
            raise InvalidEvidence('Нарушена привязка сессии.')
        return stream, reply

    def evidence(self, event):
        stream, reply = self.verified_reply(event)
        return self.response(event, stream, reply)

    def response(self, event, stream, reply):
        if reply['tool_calls'] or reply['tool_results']:
            raise InvalidEvidence('Непредусмотренный вызов инструмента.')
        return decode(reply['text'])

    def failure(self, event):
        if event.get('session_hash'):
            self.sessions.add(event['session_hash'])
        if event['role'] == 'read':
            self.instructions.pop(event['task'], None)
            self.problems[event['task']] = event['reason']

    def apply(self, event, value):
        role, label = event['role'], event['task']
        require(event['session_hash'] not in self.sessions)
        self.sessions.add(event['session_hash'])
        if role == 'plan':
            require(self.plan is None)
            validate_plan(value, self.request)
            self.plan = value
            self.parts = {part['id']: part for part in value['parts']}
            return 'planned'
        if role == 'read':
            validate_answer(value, self.parts[label], self.contents)
            self.answers[label] = dict(value, attempt=event['attempt'], sha256=event['sha256'])
            self.problems.pop(label, None)
            self.instructions.pop(label, None)
            self.verdict = None
            return 'candidate'
        if role == 'repair':
            validate_repair(value, self.problems)
            if 'stop' in value:
                self.stop = value['stop']
                return 'stopped'
            self.stop = None
            self.instructions = value['instructions']
            return 'redirected'
        require(self.parts and set(self.answers) == set(self.parts) and not self.problems)
        validate_review(value, self.parts)
        self.verdict = value
        for name, check in value['checks'].items():
            if not check['passed']:
                self.problems[name] = 'revision'
                self.feedback[name] = check['reason']
        return 'changes' if self.problems else 'reviewed'

    def reviewed(self):
        return bool(self.verdict and not self.problems)

    def progress(self):
        statuses = {}
        for name in self.parts:
            if name in self.problems:
                statuses[name] = 'revision' if name in self.answers else 'failed'
            elif name in self.answers:
                statuses[name] = 'reviewed' if self.state['status'] == 'finished' else 'candidate'
            else:
                statuses[name] = 'pending'
        return statuses

    def report(self):
        return dict(key=self.request['key'], status=self.state['status'], goal=self.request['goal'],
                    sources=self.request['sources'], plan=self.plan, tasks=self.progress(),
                    answers=self.answers, problems=self.problems, findings=self.feedback,
                    stop=self.stop, review=self.verdict, last_seq=len(self.state['events']))


def attempt(folder, project, request, cancel, perform, intent, prompt, queued):
    event = intent.copy()
    log = folder / event['attempt']
    try:
        with reserve(folder.parent, cancel, request['timeout']) as acquired:
            event['wait_ms'] = round((time.monotonic() - queued) * 1000)
            if cancel.is_set():
                return dict(event, status='cancelled', reason='cancelled')
            if not acquired:
                return dict(event, status='failed', reason='queue_timeout')
            verify_inputs(project, request)
            log.mkdir(mode=0o700)
            started = time.monotonic()
            event['started'] = time.time()
            outcome = perform(prompt, log)
            event['elapsed_ms'] = round((time.monotonic() - started) * 1000)
            return dict(event, **outcome)
    except InvalidEvidence:
        return dict(event, status='failed', reason='inputs_changed')
    except (OSError, ValueError, RuntimeError) as exc:
        return dict(event, status='failed', reason='worker_error', error_type=type(exc).__name__,
                    errno=getattr(exc, 'errno', None), winerror=getattr(exc, 'winerror', None))


class Runner:
    def __init__(self, task, perform, cancel):
        self.task, self.perform, self.cancel = task, perform, cancel
        self.state = task.state

    def save(self, **changes):
        self.state.update(changes)
        self.state['tasks'] = self.task.progress()
        save(self.task.folder / 'state.json', self.state)

    def record(self, event):
        if event.get('session_hash') in self.task.sessions:
            event.update(status='failed', reason='session_reused')
        if event['status'] == 'candidate' and event['role'] in ('review','confirm'):
            # Check the original packet again after the reviewer exits, before publishing a verdict.
            self.task = type(self.task)(self.task.project, self.task.folder, self.task.request, self.state)
            if self.cancel.is_set():
                event.update(status='cancelled', reason='cancelled')
        if event['status'] == 'candidate':
            try:
                value = self.task.evidence(event)
                event['status'] = self.task.apply(event, value)
            except InvalidEvidence as exc:
                event.update(status='failed', reason='evidence_changed')
                if self.task.request['version'] == 5 and re.fullmatch('[a-z_]{2,60}', str(exc)):
                    event['detail'] = str(exc)
            except DecisionRejected as exc:
                event.update(status='failed', reason=str(exc))
            except ResponseError as exc:
                event.update(status='failed', reason='invalid_response', detail=str(exc))
            except (ValueError, KeyError, TypeError, RecursionError):
                event.update(status='failed', reason='invalid_response', detail=event['role'] + '_contract')
        if event['status'] in ('failed', 'cancelled'):
            self.task.failure(event)
        event['seq'] = len(self.state['events']) + 1
        del self.state['outstanding'][event['attempt']]
        self.state['events'].append(event)
        if event['status'] == 'reviewed':
            self.state['status'] = 'finished'
        self.save()
        return event.get('reason')

    def phase(self, role, labels, jobs=1, retry=None):
        queued = time.monotonic()
        pending = []
        for label in labels:
            prompt, advice = self.task.prompt(role, label, retry)
            intent = dict(task=label, role=role, attempt=uuid.uuid4().hex, advice=advice,
                          generation=self.state['generation'], prompt_hash=sha(prompt.encode()))
            if role == 'prepare' and self.task.request['version'] == 5:
                intent['draft_protocol'] = 1
            if role == 'review' and self.task.request['version'] == 5:
                intent['review_protocol'] = 1
            pending.append((intent, prompt))
        outstanding = dict(self.state.get('outstanding', {}))
        outstanding.update({i['attempt']: i for i, _ in pending})
        self.save(stage=role, outstanding=outstanding)
        failures = []
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = []
            for intent, prompt in pending:
                futures.append(pool.submit(attempt, self.task.folder, self.task.project, self.task.request,
                                           self.cancel, self.perform, intent, prompt, queued))
            for future in as_completed(futures):
                reason = self.record(future.result())
                if reason:
                    failures.append(reason)
        if self.state['status'] == 'finished':
            return True
        if self.cancel.is_set():
            self.save(status='cancelled')
            return False
        for reason in failures:
            if reason in ('denied', 'unexpected_tool', 'inputs_changed', 'session_reused',
                          'evidence_changed', 'cli_missing', 'worker_error', 'cancelled'):
                self.save(status='failed', reason=reason)
                return False
        if self.task.request['version']==5 and role in ('review','confirm'):
            if self.state['events'][-1]['status']=='blocked':
                self.save(status='paused',reason='review_blocked')
                return False
            if failures:
                self.save(status='paused',reason=failures[0])
                return False
        if failures and role == 'collect':
            self.save(status='paused', reason=failures[0])
            return False
        if failures and role != 'read':
            if not retry:
                return self.phase(role, labels, retry=self.state['events'][-1].get('detail', failures[0]))
            self.save(status='paused', reason=failures[0])
            return False
        return True

    def run(self):
        if not self.task.plan and not self.phase('plan', ['controller']):
            return
        repair_used = False
        while True:
            if self.task.problems and not self.task.instructions:
                if repair_used:
                    self.save(status='paused', reason='unresolved')
                    return
                if not self.phase('repair', ['controller']):
                    return
                if self.task.stop:
                    self.save(status='paused', reason='controller_stop')
                    return
                repair_used = True
            pending = [name for name in self.task.parts
                       if name not in self.task.answers or name in self.task.problems]
            if pending:
                if not self.phase('read', pending, self.task.plan['jobs']):
                    return
                if self.task.problems:
                    continue
            # Rebuild before and after review, including when only review is retried.
            self.task = type(self.task)(self.task.project, self.task.folder, self.task.request, self.state)
            if not self.phase('review', ['reviewer']):
                return
            if self.task.reviewed():
                return
