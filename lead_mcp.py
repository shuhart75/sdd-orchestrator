"""Experimental local MCP stdio adapter. No socket, configuration edits or shell calls."""

import argparse
import json
import os
import sys
from pathlib import Path

from lead import command, start
from lead_control import report
from lead_dialog import progress
from lead_store import inbox, require, wait_ready
from read_advice import NAME

VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
KEY = {'type': 'string', 'pattern': '^' + NAME.pattern + '$'}
TEXT = {'type': 'string', 'minLength': 1}


def instructions(allow_run, allow_control):
    if allow_run and allow_control:
        from v2.mcp import GUIDE

        return GUIDE
    parts = [
        (
            'Ты ведёшь диалог с пользователем. Соблюдай правила текущего проекта. '
            'При продолжении найди прежнее поручение через lead_inbox, если ключ неизвестен. '
            'В новом диалоге сверь цель и ход работы через lead_status. Не запускай цикл опроса.'
        )
    ]
    if allow_run:
        parts.append(
            'Простое сделай сам. Для долгого независимого чтения, если делегирование разрешено, '
            'вызови lead_run один раз с целью, допустимыми источниками, ограничениями и критериями. '
            'Оставь за собой операции, закреплённые за ведущим. При местных правках отделяй '
            'рабочие файлы от версии в Git, не переключай ветку и не прячь изменения ради проверки. '
            'Укажи wait_ready=45. Назови ключ и этап. Только phase=autonomous подтверждает старт. '
            'При потере ответа проверь тот же ключ. Не создавай замену.'
        )
    if allow_control:
        parts.append(
            'При question задай вопрос пользователю. Передай его явный ответ через lead_answer, '
            'уточнение через lead_message. Для управления используй after=last_seq. '
            'При конфликте перечитай состояние. Отправка команды ещё не подтверждает исполнение.'
        )
    parts.append(
        'Для результата прочитай lead_report. Покажи ответ и существенные ограничения. '
        'У проверенного автономного ответа reviewed и review_passed=true. '
        'При остановке назови причину и доступный результат. Проверка чтения не разрешает запись.'
    )
    return ' '.join(parts)


def tool(name, description, properties, required):
    return {
        'name': name,
        'description': description,
        'inputSchema': {
            'type': 'object',
            'properties': properties,
            'required': required,
            'additionalProperties': False,
        },
        'annotations': {
            'readOnlyHint': name in ('lead_inbox', 'lead_report', 'lead_status'),
            'destructiveHint': name == 'lead_cancel',
            'idempotentHint': True,
            'openWorldHint': name in ('lead_run', 'lead_resume', 'lead_answer'),
        },
    }


class Server:
    def __init__(self, project, allow_run=False, allow_control=False):
        self.project = project
        self.phase = 'new'
        self.instructions = instructions(allow_run, allow_control)
        self.tools = [
            tool('lead_inbox', 'Текущие и неразобранные поручения этого проекта.', {}, []),
            tool(
                'lead_report',
                'Показать итог группы. При reviewed и review_passed=true передай answer, подробности review по запросу. Не запускает сессии.',
                {'key': KEY},
                ['key'],
            ),
        ]
        self.tools.append(
            tool(
                'lead_status',
                'Ход работы, цель, сообщения и открытый вопрос. Для черновика укажи preview=true.',
                {'key': KEY, 'preview': {'type': 'boolean'}},
                ['key'],
            )
        )
        if allow_control:
            for action, description in {
                'incident': 'Записать со слов пользователя неожиданный запрос доступа после автономного старта. Не выдаёт прав.',
                'message': 'Передать уточнение на следующий ход. Для изменения очерёдности укажи priority=true.',
                'answer': 'Передать явный ответ пользователя на открытый вопрос и продолжить ту же группу.',
                'pause': 'Запросить паузу между ходами. Текущие чтения могут завершиться.',
                'resume': 'Продолжить приостановленную группу.',
                'cancel': 'Остановить группу и отменить оставшуюся работу.',
            }.items():
                props = {'key': KEY, 'after': {'type': 'integer', 'minimum': 1}}
                if action in ('message', 'answer', 'incident'):
                    props['text'] = TEXT
                required = list(props)
                if action == 'message':
                    props['priority'] = {'type': 'boolean'}
                self.tools.append(
                    tool('lead_' + action, description + ' Передай last_seq как after.', props, required)
                )
        if allow_run:
            self.tools.append(
                tool(
                    'lead_run',
                    'Поручить длительное чтение с проверкой, если правила проекта допускают делегирование. '
                    'Включи источники и ограничения в goal. Расходует время модели. Укажи wait_ready=45. '
                    'Только phase=autonomous подтверждает старт. Сообщи ключ и этап без цикла опроса. '
                    'Повтор с тем же ключом и параметрами не дублирует работу.',
                    {
                        'key': KEY,
                        'goal': TEXT,
                        'criteria': {'type': 'array', 'minItems': 1, 'items': TEXT},
                        'budget': {'type': 'integer', 'minimum': 1, 'maximum': 86400},
                        'wait_ready': {'type': 'integer', 'minimum': 0, 'maximum': 60},
                        'jobs': {'type': 'integer', 'minimum': 1, 'maximum': 3},
                        'review': TEXT,
                    },
                    ['key', 'goal', 'criteria'],
                )
            )
        if allow_run and allow_control:
            from v2.mcp import specs

            self.tools.extend(specs(tool, KEY, TEXT))
        if os.environ.get('SDD_LEAD_CHILD'):
            self.tools = []

    def call(self, name, args):
        spec = next((item['inputSchema'] for item in self.tools if item['name'] == name), None)
        require(
            spec
            and isinstance(args, dict)
            and set(spec['required']) <= args.keys() <= spec['properties'].keys(),
            'Недоступный инструмент или неверные аргументы.',
        )
        if name.startswith('v2_'):
            from v2.mcp import call
            return call(self.project, name, args)
        if name == 'lead_inbox':
            return inbox(self.project)
        key = args['key']
        require(isinstance(key, str) and NAME.fullmatch(key), 'Проверьте ключ.')
        if name == 'lead_report':
            return report(self.project, key)
        if name == 'lead_status':
            require(type(args.get('preview', False)) is bool)
            return progress(self.project, key, args.get('preview', False))
        if name != 'lead_run':
            return command(
                self.project,
                key,
                name.removeprefix('lead_'),
                args['after'],
                args.get('text'),
                args.get('priority', False),
            )
        criteria = args['criteria']
        jobs, budget = args.get('jobs', 2), args.get('budget', 14400)
        require(
            isinstance(criteria, list)
            and criteria
            and type(jobs) is int
            and type(budget) is int
            and all(
                isinstance(t, str) and t.strip()
                for t in [args['goal'], args.get('review', 'default'), *criteria]
            ),
            'Укажите цель, критерии и целые значения jobs и budget.',
        )
        delay = args.get('wait_ready', 0)
        require(type(delay) is int and 0 <= delay <= 60, 'Недопустимый срок ожидания запуска.')
        start(
            self.project,
            key,
            args['goal'],
            (),
            criteria=criteria,
            jobs=jobs,
            budget=budget,
            review=args.get('review'),
        )
        info = wait_ready(self.project, key, delay)
        info.pop('events')
        return info

    def handle(self, request):
        if (
            not isinstance(request, dict)
            or request.get('jsonrpc') != '2.0'
            or not isinstance(request.get('method'), str)
        ):
            return error(None, -32600, 'Invalid Request')
        method = request['method']
        params = request.get('params', {})
        if 'id' not in request:
            if method == 'notifications/initialized' and self.phase == 'init':
                self.phase = 'ready'
            return None
        ident = request['id']
        if type(ident) not in (str, int):
            return error(None, -32600, 'Invalid request ID')
        if not isinstance(params, dict):
            return error(ident, -32602, 'Invalid params')
        if method == 'initialize' and self.phase == 'new':
            version = params.get('protocolVersion')
            self.phase = 'init'
            response = {
                'protocolVersion': version if version in VERSIONS else VERSIONS[0],
                'capabilities': {'tools': {'listChanged': False}},
                'serverInfo': {'name': 'sdd-lead', 'version': '0.1.0'},
            }
            if self.tools:
                response['instructions'] = self.instructions
        elif method == 'ping':
            response = {}
        elif self.phase != 'ready':
            return error(ident, -32600, 'Check initialization sequence')
        elif method == 'tools/list':
            response = {'tools': self.tools}
        elif method == 'tools/call':
            if not any(t['name'] == params.get('name') for t in self.tools):
                return error(ident, -32602, 'Tool not available')
            try:
                value = self.call(params['name'], params.get('arguments', {}))
                text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
                failed = False
            except (OSError, KeyError, TypeError, ValueError) as exc:
                failed = True
                text = (
                    str(exc)
                    if type(exc) is ValueError
                    else 'Проверьте ключ, состояние и доступность проекта.'
                )
            response = {'content': [{'type': 'text', 'text': text}], 'isError': failed}
        else:
            return error(ident, -32601, 'Method not found')
        return {'jsonrpc': '2.0', 'id': ident, 'result': response}


def error(ident, code, message):
    return {'jsonrpc': '2.0', 'id': ident, 'error': {'code': code, 'message': message}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True, type=Path)
    parser.add_argument(
        '--allow-run', action='store_true', help='Разрешить запуск фоновых групп в режиме plan'
    )
    parser.add_argument(
        '--allow-control',
        action='store_true',
        help='Позволить управлять диалогом и отменять группы проекта',
    )
    args = parser.parse_args()
    project = args.project.resolve(strict=True)
    if not project.is_dir() or not args.project.is_absolute():
        parser.error('Укажите абсолютный путь к доверенному проекту.')
    server = Server(project, args.allow_run, args.allow_control)
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line.decode('utf-8'))
        except (ValueError, RecursionError):
            response = error(None, -32700, 'Parse error')
        else:
            response = server.handle(request)
        if response is not None:
            sys.stdout.buffer.write(json.dumps(response, ensure_ascii=True).encode('ascii') + b'\n')
            sys.stdout.buffer.flush()


if __name__ == '__main__':
    main()
