"""Opt-in v4 goal. The model chooses source batches separately from analysis tasks."""
import json

from controller import digest
import exec_reads
import headless
import managed_reads
import read_advice
import read_discovery
from read_contract import MAX_BYTES, description, require, sha, unique_fields


COLLECT = (
    'Для получения данных верни отдельное решение без add, только при пустом pending. '
    '{"via":"exec","reason":"зачем и почему такие пакеты",'
    '"collect":[[{"id":"M1","name":"точное имя из mcp_reads","arguments":{}}]]}. '
    'Внутренний список задаёт один exec, все списки выполняются последовательно в одной сессии. '
    'Для одного прямого чтения используй via=direct и один список из одного элемента. '
    'Выбирай способ, размер и порядок по цели, объёму и наблюдаемым сбоям. '
    'Учитывай reads_left и bytes_left. Ограничение jobs касается только параллельных сессий. '
    'Если задан allowed_calls, используй только перечисленные вызовы с точными аргументами. '
    'Сначала изучи необходимые правила проекта. Не придумывай права. '
    'Для каждого полученного источника назначь анализ через add с sources, включая @mcp/ID. '
    'Несколько ответов можно анализировать вместе. Нельзя повторять полученные вызовы. '
    'Для unresolved выбери способ получить недостающее под тем же ID или задай вопрос. '
    'Учитывай предыдущие причины, инструкции и замечания. Не повторяй отказ в правах. '
    'До review все назначенные чтения должны быть получены и процитированы. '
)


def request_for(project, key, goal, scopes, tools, jobs, timeout, profile, advice, calls, max_reads):
    if not 1 <= max_reads <= 128 or len(calls) > max_reads or (tools and calls):
        raise ValueError('Выберите список инструментов или точные вызовы. Лимит чтений от 1 до 128.')
    allowed = [json.loads(c, object_pairs_hook=unique_fields) for c in calls]
    for item in allowed:
        require(isinstance(item, dict) and set(item) == {'name', 'arguments'}
                and isinstance(item['name'], str) and isinstance(item['arguments'], dict)
                and len(exec_reads.canonical(item)) <= 6000)
    names = tools or list(dict.fromkeys(item['name'] for item in allowed))
    require(len({name.replace('-', '_') for name in names}) == len(names))
    req = read_discovery.request_for(project, key, goal, scopes, names, jobs, timeout, profile, advice)
    return dict(req, version=4, allowed_calls=allowed, max_reads=max_reads)


class Goal(headless.Goal):
    preparation = headless.PREPARE_START + COLLECT + headless.PREPARE_RETRY + headless.PREPARE_END
    collection_topics = ('exec', 'mcp_output')

    def __init__(self, *args):
        self.collection = None
        self.requested = {}
        self.unresolved = {}
        self.history = []
        self.used = 0
        super().__init__(*args)

    def remaining(self):
        return MAX_BYTES - sum((self.project / p).stat().st_size for p in self.local) - sum(
            r['bytes'] for r in self.receipts.values())

    def uncovered(self):
        assigned = {p for part in self.parts.values() for p in part['sources']}
        return [k for k in self.receipts if '@mcp/' + k not in assigned]

    def packet(self, role, label):
        data = super().packet(role, label)
        if role == 'prepare':
            data.update(allowed_calls=self.request['allowed_calls'], reads_left=self.request['max_reads']-self.used,
                        bytes_left=self.remaining(), requested=self.requested, unresolved=self.unresolved,
                        uncovered=self.uncovered(), last_collection=self.history[-1] if self.history else None)
        if role == 'review':
            data.update(requested=self.requested, collections=self.history)
        return data

    def prompt(self, role, label, retry):
        if role == 'collect':
            return exec_reads.prompt(self.collection, self.state['binding'], self.decision_id), {}
        return super().prompt(role, label, retry)

    def decision(self, event, value):
        if 'collect' in value:
            require(not self.pending() and self.collection is None)
            if self.remaining() <= 0:
                raise managed_reads.DecisionRejected('context_limit')
            require(set(value) == {'via', 'reason', 'collect'} and value['via'] in ('direct', 'exec')
                    and description(value['reason']) and isinstance(value['collect'], list) and value['collect'])
            planned = {}
            signatures = {exec_reads.canonical(v): k for k, v in self.requested.items()}
            allowed = {exec_reads.canonical(c) for c in self.request['allowed_calls']}
            for group in value['collect']:
                require(isinstance(group, list) and group)
                for item in group:
                    require(isinstance(item, dict) and set(item) == {'id', 'name', 'arguments'}
                            and isinstance(item['id'], str) and read_advice.NAME.fullmatch(item['id'])
                            and item['name'] in self.request['mcp_reads'] and isinstance(item['arguments'], dict))
                    label, call = item['id'], exec_reads.call(item)
                    signature = exec_reads.canonical(call)
                    require(len(signature) <= 6000 and (not allowed or signature in allowed))
                    require(label not in self.receipts and label not in planned
                            and label.casefold() not in {k.casefold() for k in [*self.requested, *planned]
                                                        if k != label}
                            and signatures.get(signature, label) == label)
                    if label in self.unresolved and self.unresolved[label]['problem'] in ('denied','context_limit'):
                        raise managed_reads.DecisionRejected('retry_not_permitted')
                    planned[label] = call
                    signatures[signature] = label
            require(self.used + len(planned) <= self.request['max_reads']
                    and (value['via'] == 'exec' or len(planned) == 1))
            self.used += len(planned)
            self.requested.update(planned)
            self.collection = value
            self.decision_id = event['attempt']
            self.next = 'all'
            self.verdict = None
            return 'scheduled'
        if 'add' in value:
            require(isinstance(value['add'], list) and all(isinstance(p, dict) and 'mcp' not in p
                                                          for p in value['add']))
            for part in value['add']:
                require(all(not p.startswith('@mcp/') or p[5:] in self.receipts
                            for p in part.get('sources', []) if isinstance(p, str)))
        if value == {'review': True} and (self.unresolved or self.uncovered()):
            raise managed_reads.DecisionRejected('sources_incomplete')
        result = super().decision(event, value)
        if self.unresolved or self.uncovered():
            self.next = 'all'
        return result

    def collect_evidence(self, log, event):
        return exec_reads.inspect(log, self.collection, self.state['binding'], self.decision_id, event)

    def evidence(self, event):
        if event['role'] != 'collect':
            return super().evidence(event)
        require(self.collection and event['task'] == 'collector')
        log = managed_reads.checked(self.folder/event['attempt'])
        prompt, _ = self.prompt('collect', 'collector', None)
        if (sha(prompt.encode()) != event['prompt_hash']
                or managed_reads.checked(log/'prompt.txt').read_bytes() != prompt.encode()
                or digest(managed_reads.checked(log/'stdout.jsonl')) != event['sha256']):
            raise managed_reads.InvalidEvidence('collection_changed')
        rows = self.collect_evidence(log, event)
        facts = {k: {field: v for field, v in row.items() if field != 'lines'} for k, row in rows.items()}
        if 'seq' in event:
            require(event['facts'] == facts)
        else:
            event['facts'] = facts
        return rows

    def apply(self, event, value):
        if event['role'] == 'review':
            require(not self.unresolved and not self.uncovered() and not self.collection)
        if event['role'] != 'collect':
            return super().apply(event, value)
        require(event['session_hash'] not in self.sessions and not self.questions)
        self.sessions.add(event['session_hash'])
        added = []
        for key, row in value.items():
            if 'problem' in row:
                self.unresolved[key] = row
                continue
            if row['bytes'] > self.remaining():
                self.unresolved[key] = dict(problem='context_limit', bytes=row['bytes'])
                continue
            self.receipts[key] = dict(call_id=row['id'], sha256=row['sha256'], bytes=row['bytes'],
                                      receipt=row['receipt'], parent=row['parent'], attempt=event['attempt'],
                                      stream_sha256=event['sha256'], via=self.collection['via'])
            self.contents['@mcp/' + key] = row['lines']
            self.unresolved.pop(key, None)
            added.append(key)
        self.history.append(dict(decision=self.decision_id, via=self.collection['via'],
                                 reason=self.collection['reason'], received=added, calls=self.collection['collect'],
                                 unresolved=[k for k in value if k not in added],
                                 transport=event['transport'], elapsed_ms=event['elapsed_ms']))
        self.collection = None
        return 'partial' if len(added) < len(value) else 'captured'

    def failure(self, event):
        if event['role'] == 'collect' and self.collection:
            for group in self.collection['collect']:
                for item in group:
                    self.unresolved[item['id']] = dict(problem=event['reason'])
            self.collection = None
        super().failure(event)

    def report(self):
        return dict(super().report(), requested=self.requested, unresolved=self.unresolved,
                    collections=self.history, uncovered=self.uncovered())
