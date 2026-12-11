"""Controller decisions for technical failures of ordinary read steps."""
import re
import time
import uuid

from project_checks import CRITERIA, MODES, TITLES
import project_reads


DECIDE = """Определи, как завершить текущий шаг чтения. Сверь исходную задачу, правила проекта,
критерий и требования следующих шагов (consumers). Используй сохранённые ответы и квитанции.
Установи, какие факты действительно нужны. Выбери один исход:
{"operation":"id из read_operations","arguments":{...}} для получения недостающих данных.
Используй точные параметры из постановки или источника. Контроллер выполнит разрешённое чтение.
{"result":"все требуемые факты с проверяемыми источниками"}, если уже можешь ответить.
{"scope":"какое условие шага добавлено сверх задачи","basis":"ссылка на постановку или правило и обоснование",
"result":"что установлено по остальным условиям и по каким источникам"}, если план требует лишнего.
Такое решение отдельно проверит аудитор. Недоступность данных сама по себе не обосновывает исключение.
{"question":"конкретный недостающий факт, выбор или доступ и для чего он нужен"},
если доступные источники исчерпаны и продолжение действительно зависит от человека.
Изучай известные файлы средствами чтения. Не запускай команды и не повторяй отклонённый вызов."""

SCOPE_REVIEW = """Проверь предложение scope по исходной постановке, указанному основанию,
правилам проекта и требованиям зависимых шагов (consumers). Проверь доказательства по всей
оставшейся части критерия. Требования пользователя, разрешения, обязательные проверки проекта
и предусловия дальнейших действий должны быть выполнены. При недостатке доказательств верни
{"correction":"какое условие осталось и почему"}. Только при подтверждении всех этих условий
верни {"scope_accepted":true}. Внешние факты, исключённые из проверки, остаются неподтверждёнными."""

MAX_FAILED_READS = 3


def sources_exhausted(step):
    recent = step.get('evidence_reads', [])[-MAX_FAILED_READS:]
    return len(recent) == MAX_FAILED_READS and all(probe['status'] == 'failed' for probe in recent)


def unanswered_technical_read(folder, step):
    if (step['status'] != 'question' or step.get('resume_phase') != 'read'
            or step.get('operation') or step['mode'] != 'read'):
        return False
    decision = step.get('decision')
    if decision and decision == step.get('resolved_read_question'):
        return False
    question = step.get('question')
    if (not isinstance(decision, str) or not re.fullmatch('[a-f0-9]{32}', decision)
            or not question or (folder/('reply-' + decision + '.json')).exists()):
        return False
    # Older workers could clear recovery_note while polling an unanswered question.
    return question == step.get('recovery_note') or any(
        item.get('phase') == 'read' and item.get('detail') == question
        for item in step.get('recovery_history', []))


def available(checks):
    reads = {}
    for name, config in (checks.plan_operations() if checks else {}).items():
        if config:
            reads[name] = {key: config[key] for key in ('title', 'check', 'parameters')}
        elif MODES[name] == 'read':
            reads[name] = dict(title=TITLES[name], check=CRITERIA[name], parameters={})
    return reads


def propose_read(step, verdict, checks):
    operation, arguments = verdict['operation'], verdict['arguments']
    reads = available(checks)
    if not isinstance(operation, str) or operation not in reads:
        raise ValueError('Выберите операцию из реестра чтения этого проекта.')
    config = reads[operation]
    project_reads.validate_arguments(config['parameters'], arguments)
    probes = step.get('evidence_reads', [])
    if sources_exhausted(step) or any(
            item['operation'] == operation and item.get('arguments', {}) == arguments for item in probes):
        raise ValueError('Эта операция уже использована или исчерпаны попытки. Изучите полученные данные и файлы.')
    probe = dict(id='evidence-' + uuid.uuid4().hex, title=config['title'], check=config['check'],
                 mode='read', operation=operation, depends_on=[], status='pending')
    entry = checks.plan_operations()[operation]
    if entry:
        probe.update(arguments=arguments, operation_revision=entry['revision'])
    step.setdefault('evidence_reads', []).append(probe)


def apply(step, verdict, checks):
    fields = set(verdict)
    if fields == {'operation', 'arguments'}:
        propose_read(step, verdict, checks)
        step.update(status='pending')
        step.setdefault('resolving_read', 'Сверить критерий по запрошенному источнику.')
        history = step.setdefault('recovery_history', [])
        history.append(dict(at=time.time(), phase='read', detail='Выбран источник «' + verdict['operation'] + '».'))
        del history[:-8]
    else:
        if fields not in ({'scope', 'basis', 'result'}, {'result'}, {'question'}) or not all(
                isinstance(value, str) and value.strip() for value in verdict.values()):
            raise ValueError('Требуется один обоснованный исход разбора чтения.')
        if 'question' in verdict:
            step.update(status='question', question=verdict['question'], decision=uuid.uuid4().hex, resume_phase='read')
            step['resolved_read_question'] = step['decision']
        else:
            candidate = verdict['result']
            if 'scope' in verdict:
                step['scope_proposal'] = dict(scope=verdict['scope'], basis=verdict['basis'])
                candidate += '\nВне объёма поручения: ' + verdict['scope'] + '\nОснование: ' + verdict['basis']
            step.update(status='review', candidate=candidate)
        step.pop('resolving_read', None)
    if 'question' not in verdict:
        step.pop('question', None)
        step.pop('resume_phase', None)
    step.pop('recovery_note', None)
    step['updated_at'] = time.time()
