"""Goal controller with durable criteria, explicit assessment and independent review."""
import exec_reads
import goal_reads
import headless
import loop_recovery
from managed_reads import DecisionRejected
from read_contract import description, require, validate_review


CONTROL = (
    ' Ты отвечаешь за исходную цель и все criteria. На каждом шаге оцени прогресс, '
    'выбери следующее действие и используй уже полученные материалы. '
    'observations описывают фактические действия, их параметры и результаты. '
    'Разберись в назначении, допустимости и влиянии каждого действия на данные. '
    'Если не можешь подтвердить безопасность или обнаружил неразрешённое изменение, '
    'задай вопрос либо остановись. Нельзя расширять права или менять критерии. '
    'При restricted=true или отсутствии результата нельзя начинать новый сбор и сдавать работу. '
    'Каждый @mcp/ID должен быть процитирован исполнителем. Когда pending, problems, '
    'unresolved и uncited пусты, для передачи результата на проверку используй '
    '{"review":true,"assessment":{"C1":"чем подтверждено","O1":"вывод и обоснование"}}. '
    'В assessment перечисли все ключи criteria и observations. Сошлись на конкретных '
    'материалах. Устрани замечания previous_review перед новой проверкой. '
    'При recovery используй только сохранённые источники, новые чтения MCP недоступны. '
    'В режиме recovery original_calls содержит исходный список allowed_calls для сверки. '
    'Исходное поручение описывает и уже проведённую часть работы. '
    'Если нужны дополнительные сведения из сохранённых материалов, поручай анализ через add. '
)
REVIEW = (
    ' Независимо оцени исходную цель, каждый критерий и все наблюдения. Сверь выводы '
    'контролёра с данными. Если действие недопустимо, его последствия неизвестны или '
    'доказательства недостаточны, верни отрицательный вывод. Наряду с checks и summary '
    'обязательно верни поле evaluation в формате {"C1":{"passed":true,"reason":"почему"}} '
    'по всем ID criteria и observations. Дай конкретные замечания исполнителям в checks.'
)


def configure(req, criteria, steps, recovery=None):
    items = [req['goal'], *criteria]
    require(1 <= steps <= 64 and len(items) <= 16 and all(description(v) for v in criteria))
    result = dict(req, version=5, max_steps=steps, recovery=recovery,
                  criteria={f'C{i}': text for i, text in enumerate(items, 1)})
    if recovery:
        result.update(sources=recovery['local'], max_reads=0, mcp_reads=[], allowed_calls=[],
                      original_calls=req['allowed_calls'])
    return result


class Goal(goal_reads.Goal):
    def __init__(self, *args):
        self.observations = {}
        self.assessment = None
        self.reviews = []
        self.origin_findings = {}
        self.steps = 0
        super().__init__(*args)

    @property
    def preparation(self):
        collection = '' if self.request['recovery'] else goal_reads.COLLECT
        return (headless.PLAN_PARTS + 'all для оценки после всех. ' + headless.PART_RULES
                + collection + headless.WAIT + headless.RETRY_RULES + headless.PREPARE_END)

    def uncited(self):
        cited = {ref['path'] for answer in self.answers.values() for ref in answer['references']}
        return [key for key in self.receipts if '@mcp/'+key not in cited]

    def observe(self, items):
        for item in items:
            self.observations['O'+str(len(self.observations)+1)] = item

    def restore_inputs(self):
        origin = self.request['recovery']
        if origin:
            value = loop_recovery.load(self.folder, origin)
            self.local = self.request['sources'].copy()
            self.contents.update(value['files'])
            self.receipts.update(value['receipts'])
            self.unresolved.update(value['unresolved'])
            self.requested.update(value['requested'])
            self.sessions.update(value['sessions'])
            self.history.extend(value['collections'])
            self.origin_findings = value['findings']
            self.observe(value['observations'])

    def collect_evidence(self, log, event):
        items = []
        rows = exec_reads.inspect(log, self.collection, self.state['binding'], self.decision_id, event,
                                  observations=items)
        if 'seq' in event:
            require(event['observations'] == items)
        else:
            event['observations'] = items
        self.observe(items)
        return rows

    def packet(self, role, label):
        data = super().packet(role, label)
        if role in ('prepare','review'):
            data.update(criteria=self.request['criteria'], uncited=self.uncited(), observations=self.observations,
                        previous_review=self.reviews[-1] if self.reviews else None,
                        origin_findings=self.origin_findings, recovery=bool(self.request['recovery']),
                        steps_left=self.request['max_steps']-self.steps)
            if self.request['recovery']:
                data['original_calls'] = self.request['original_calls']
            if role == 'review':
                data['assessment'] = self.assessment
        return data

    def prompt(self, role, label, retry):
        text, hints = super().prompt(role, label, retry)
        if role in ('prepare', 'review'):
            rules, packet = text.rsplit('\n', 1)
            return rules + (CONTROL if role == 'prepare' else REVIEW) + '\n' + packet, hints
        return text, hints

    def decision(self, event, value):
        if 'collect' in value and self.request['recovery']:
            raise DecisionRejected('saved_material_only')
        if ('collect' in value or 'review' in value) and any(
                v['restricted'] or v['outcome'] == 'unknown' for v in self.observations.values()):
            raise DecisionRejected('effect_requires_reconciliation')
        if 'review' in value:
            assessment = value.get('assessment')
            if (set(value) != {'review','assessment'} or value['review'] is not True
                    or not isinstance(assessment, dict) or set(assessment) != self.required()
                    or not all(description(reason) for reason in assessment.values())):
                raise DecisionRejected('assessment_incomplete')
            status = super().decision(event, {'review': True})
            self.assessment = assessment
        else:
            status = super().decision(event, value)
            # A proposed next=review never skips the controller's assessment.
            if self.next == 'review':
                self.next = 'all'
            self.assessment = None
        self.steps += 1
        return status

    def required(self):
        return set(self.request['criteria']) | set(self.observations)

    def apply(self, event, value):
        if event['role'] != 'review':
            return super().apply(event, value)
        require(self.assessment and set(self.assessment) == self.required())
        checks = value.get('evaluation')
        validate_review(dict(checks=checks, summary=value.get('summary')), self.required())
        verdict = {k:v for k,v in value.items() if k!='evaluation'}
        result = super().apply(event, verdict)
        self.reviews.append(dict(assessment=self.assessment, evaluation=checks,
                                 summary=value['summary'], checks=value['checks']))
        self.assessment = None
        if not all(v['passed'] for v in checks.values()):
            self.verdict = None
            self.next = 'all'
            return 'changes'
        return result

    def report(self):
        return dict(super().report(), uncited=self.uncited(), criteria=self.request['criteria'], observations=self.observations,
                    assessment=self.assessment, reviews=self.reviews, steps=self.steps,
                    recovered_from=(self.request['recovery'] or {}).get('key'))
