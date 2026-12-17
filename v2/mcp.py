"""Thin interactive interface. Only exposed to a client with both run and control grants."""

from .engine import send, start
from .store import inbox, snapshot

NAMES = {'v2_run', 'v2_status', 'v2_control', 'v2_inbox'}
GUIDE = (
    ' Для новых автономных чтений используй v2_run. Для старой группы lead сохраняй её ключ '
    'и инструменты. Продолжай старый черновик только по запросу через v2_run с новым key, '
    'source и label. Для текущей группы v2 используй v2_status. При вопросе передай ответ '
    'пользователя через v2_control. Не создавай повторную группу.'
)


def specs(tool, key, text):
    items = [
        tool('v2_inbox', 'Найти существующие группы v2 в этом проекте.', {}, []),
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
            'source (ключ lead) и label (например control-1). Только autonomous подтверждает старт.',
            {
                'key': key,
                'goal': text,
                'criteria': {'type': 'array', 'items': text, 'minItems': 1},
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
            'v2_control',
            'Передать команду по последнему last_seq. Для answer и message нужен text.',
            {
                'key': key,
                'after': {'type': 'integer', 'minimum': 1},
                'text': text,
                'priority': {'type': 'boolean'},
                'action': {'type': 'string', 'enum': ['answer', 'message', 'pause', 'resume', 'cancel']},
            },
            ['key', 'action', 'after'],
        ),
    ]
    for spec in items:
        name = spec['name']
        spec['annotations'].update(
            readOnlyHint=name in ('v2_inbox', 'v2_status'),
            destructiveHint=name == 'v2_control',
            openWorldHint=name in ('v2_run', 'v2_control'),
        )
    return items


def call(project, name, args):
    if name == 'v2_inbox':
        return inbox(project)
    if name == 'v2_status':
        if type(args.get('report', False)) is not bool:
            raise ValueError('Проверьте report.')
        return snapshot(project, after=None, **args)
    if name == 'v2_control':
        return send(project, **args)
    if name == 'v2_run':
        return start(project, wait_ready=45, **args)
    raise ValueError('Инструмент недоступен.')
