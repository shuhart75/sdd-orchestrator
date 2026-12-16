"""Experimental local MCP stdio adapter. No socket, configuration edits or shell calls."""

import argparse
import json
import os
import sys
from pathlib import Path

from lead import start
from lead_control import report
from lead_store import inbox, require, snapshot
from read_advice import NAME

VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
KEY = {'type': 'string', 'pattern': '^' + NAME.pattern + '$'}
TEXT = {'type': 'string', 'minLength': 1}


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
            'readOnlyHint': name != 'lead_run',
            'destructiveHint': False,
            'idempotentHint': True,
            'openWorldHint': name == 'lead_run',
        },
    }


class Server:
    def __init__(self, project, allow_run=False):
        self.project = project
        self.phase = 'new'
        self.tools = [
            tool('lead_inbox', 'Текущие и неразобранные поручения этого проекта.', {}, []),
            tool(
                'lead_report',
                'Прочитать итог или текущее состояние одной группы. Не запускает сессии.',
                {'key': KEY},
                ['key'],
            ),
        ]
        if allow_run:
            self.tools.append(
                tool(
                    'lead_run',
                    'Запустить автономное чтение с проверкой в GigaCode. Расходует время модели. Возвращает состояние сразу. Повтор с тем же ключом и параметрами не дублирует работу.',
                    {
                        'key': KEY,
                        'goal': TEXT,
                        'criteria': {'type': 'array', 'minItems': 1, 'items': TEXT},
                        'budget': {'type': 'integer', 'minimum': 1, 'maximum': 86400},
                        'jobs': {'type': 'integer', 'minimum': 1, 'maximum': 3},
                        'review': TEXT,
                    },
                    ['key', 'goal', 'criteria'],
                )
            )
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
        if name == 'lead_inbox':
            return inbox(self.project)
        key = args['key']
        require(isinstance(key, str) and NAME.fullmatch(key), 'Проверьте ключ.')
        if name == 'lead_report':
            return report(self.project, key)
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
        info = snapshot(self.project, key)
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
    args = parser.parse_args()
    project = args.project.resolve(strict=True)
    if not project.is_dir() or not args.project.is_absolute():
        parser.error('Укажите абсолютный путь к доверенному проекту.')
    server = Server(project, args.allow_run)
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
