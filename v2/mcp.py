"""Thin interactive interface. Only exposed to a client with both run and control grants."""

from .engine import combine, revise, send, start
from .handoff import handoff, note, page
from .store import inbox, snapshot

NAMES = {
    'v2_run',
    'v2_revise',
    'v2_combine',
    'v2_status',
    'v2_control',
    'v2_inbox',
    'v2_handoff',
    'v2_note',
    'v2_result',
}
GUIDE = (
    'Ты ведущий. Соблюдай правила проекта. Простое делай сам. Оставь за собой действия, '
    'закреплённые за ведущим. При местных правках различай рабочие файлы и версию в Git, '
    'не переключай ветку и не прячь изменения ради проверки. '
    'Если разрешено делегирование, для нового долгого чтения один раз вызови v2_run с целью, '
    'границами, источниками и критериями. Известные независимые части передай в read_tasks. '
    'Запреты укажи в restrictions, подтверждённые сведения в facts. Подтверждение факта '
    'не отменяет запретов и не разрешает запись. Перед новым этапом сверь boundaries '
    'и явные разрешения пользователя. Не переноси разрешения на другой этап или систему. '
    'Если важна выполнимость, задай preflight для проверки до раздачи заданий. '
    'Для поручения на подготовку патча передай список разрешённых файлов propose '
    'и источников references. Это работа с копиями без применения к проекту. '
    'Проверяй делегирование по execution в v2_handoff, затем читай ответ по частям. '
    'Назови ключ и фазу. Только autonomous подтверждает старт. При потере ответа проверь '
    'тот же ключ через v2_handoff. Не запускай цикл опроса или повторную группу. '
    'Для доработки уже проверенного результата по просьбе пользователя вызови v2_revise '
    'с новым key, прежним ключом source и замечаниями feedback. Границы остаются прежними. '
    'По поручению согласовать несколько проверенных предложений используй v2_combine '
    'с новым key, списком sources и замечаниями feedback. Итог требует нового ревью. '
    'Для v2 используй v2_control с after=last_seq. При question получи недостающее '
    'свидетельство в пределах прав или спроси пользователя. Его решение передавай явно. '
    'При конфликте перечитай состояние. Проверь reviewed, review_passed=true, ответ и '
    'ограничения. Полный отчёт доступен через v2_status с report=true. Проверка не даёт прав записи. '
    'Старые группы lead_run веди через lead_inbox, lead_status, lead_answer и lead_report. '
    'Переноси старый черновик только по запросу через v2_run с новым key, source и label. '
    'Перед сменой диалога сохрани в v2_note краткий итог, проверенные источники, открытые '
    'вопросы и следующий шаг. В новом диалоге начни с v2_inbox и v2_handoff, ответы читай '
    'через v2_result. Заметка не даёт разрешений. Проверь актуальность источников.'
)


def specs(tool, key, text):
    items = [
        tool('v2_inbox', 'Найти существующие группы v2 в этом проекте.', {}, []),
        tool(
            'v2_handoff',
            'Краткая передача работы новой сессии без запуска. Вернёт revision, last_seq, '
            'заметку ведущего и номера сохранённых ответов.',
            {'key': key},
            ['key'],
        ),
        tool(
            'v2_note',
            'Сохранить сводку для следующего ведущего. Передай revision и after=last_seq '
            'из v2_handoff. Не включай секреты. Заметка не уходит исполнителям.',
            {
                'key': key,
                'revision': {'type': 'integer', 'minimum': 0},
                'after': {'type': 'integer', 'minimum': 1},
                'text': dict(text, maxLength=3000),
            },
            ['key', 'revision', 'after', 'text'],
        ),
        tool(
            'v2_result',
            'Читать фрагмент ответа по id из v2_handoff. Продолжай с next_offset. '
            'Решение группы проверяй по review_passed в v2_handoff.',
            {
                'key': key,
                'id': {'type': 'integer', 'minimum': 0},
                'offset': {'type': 'integer', 'minimum': 0},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 8000},
            },
            ['key', 'id'],
        ),
        tool(
            'v2_status',
            'Ход работы и вопрос. Для проверенного ответа укажи report=true.',
            {'key': key, 'report': {'type': 'boolean'}},
            ['key'],
        ),
        tool(
            'v2_run',
            'Запустить разрешённое автономное чтение с независимой проверкой. '
            'Нужны key, goal и criteria. Для переноса старого черновика укажи вместо цели и критериев '
            'source (ключ lead) и label. Для независимых чтений укажи read_tasks, они начнутся '
            'после необязательной проверки preflight, до jobs одновременно, затем контролёр и ревью. '
            'Ограничения restrictions и факты facts сохраняются на всю группу. Только autonomous подтверждает старт.',
            {
                'key': key,
                'goal': text,
                'criteria': {'type': 'array', 'items': text, 'minItems': 1},
                'read_tasks': {'type': 'array', 'items': text, 'minItems': 1},
                'propose': {
                    'type': 'array',
                    'items': text,
                    'minItems': 1,
                    'description': 'Точные пути для предложений без изменения проекта.',
                },
                'references': {
                    'type': 'array',
                    'items': text,
                    'description': 'Дополнительные текстовые источники для копий.',
                },
                'preflight': text,
                'restrictions': {'type': 'array', 'items': text, 'minItems': 1},
                'facts': {'type': 'array', 'items': text, 'minItems': 1},
                'review': text,
                'source': key,
                'label': key,
                'jobs': {'type': 'integer', 'minimum': 1, 'maximum': 3},
                'budget': {'type': 'integer', 'minimum': 1, 'maximum': 86400},
                'turns': {'type': 'integer', 'minimum': 1, 'maximum': 1000},
            },
            ['key'],
        ),
        tool(
            'v2_revise',
            'Новая редакция проверенной группы v2. Сохраняет цель, критерии и ограничения. '
            'Не меняет предыдущую группу и файлы проекта. Нужны новый key и исходный source.',
            {
                'key': key,
                'source': key,
                'feedback': dict(text, maxLength=16000),
                'jobs': {'type': 'integer', 'minimum': 1, 'maximum': 3},
                'budget': {'type': 'integer', 'minimum': 1, 'maximum': 86400},
                'turns': {'type': 'integer', 'minimum': 2, 'maximum': 1000},
            },
            ['key', 'source', 'feedback'],
        ),
        tool(
            'v2_combine',
            'Объединить проверенные предложения этого проекта в копии под новым ключом. '
            'Готовит общий патч без применения. Укажи ключи исходных групп и замечания.',
            {
                'key': key,
                'sources': {'type': 'array', 'items': key, 'minItems': 2, 'uniqueItems': True},
                'feedback': dict(text, maxLength=16000),
                'jobs': {'type': 'integer', 'minimum': 1, 'maximum': 3},
                'budget': {'type': 'integer', 'minimum': 1, 'maximum': 86400},
                'turns': {'type': 'integer', 'minimum': 4, 'maximum': 1000},
            },
            ['key', 'sources', 'feedback'],
        ),
        tool(
            'v2_control',
            'Передать команду по последнему last_seq. Для answer и message нужен text.',
            {
                'key': key,
                'after': {'type': 'integer', 'minimum': 1},
                'text': text,
                'priority': {'type': 'boolean'},
                'action': {
                    'type': 'string',
                    'enum': ['answer', 'message', 'pause', 'resume', 'cancel'],
                },
            },
            ['key', 'action', 'after'],
        ),
    ]
    for spec in items:
        name = spec['name']
        spec['annotations'].update(
            readOnlyHint=name in ('v2_inbox', 'v2_status', 'v2_handoff', 'v2_result'),
            destructiveHint=name == 'v2_control',
            openWorldHint=name in ('v2_run', 'v2_revise', 'v2_combine', 'v2_control'),
        )
    return items


def call(project, name, args):
    if any(k in args for k in (
        'native_edit', 'from_proposal', 'analysis_from', 'role_model', 'guarded_tools', 'review_batches',
    )):
        raise ValueError('Штатное редактирование доступно только из CLI.')
    if name == 'v2_inbox':
        return inbox(project)
    if name == 'v2_handoff':
        return handoff(project, **args)
    if name == 'v2_note':
        return note(project, **args)
    if name == 'v2_result':
        return page(project, **args)
    if name == 'v2_status':
        if type(args.get('report', False)) is not bool:
            raise ValueError('Проверьте report.')
        return snapshot(project, after=None, **args)
    if name == 'v2_control':
        return send(project, **args)
    if name == 'v2_revise':
        return revise(project, wait_ready=45, **args)
    if name == 'v2_combine':
        return combine(project, wait_ready=45, **args)
    if name == 'v2_run':
        return start(project, wait_ready=45, **args)
    raise ValueError('Инструмент недоступен.')
