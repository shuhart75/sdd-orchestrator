"""User and private worker commands for the second runtime."""

import argparse
import json
import sys
import time
from pathlib import Path

from .engine import send, start, worker
from .handoff import brief, handoff, note, page
from .store import folder, inbox, load, snapshot, verify


def output(data):
    print(json.dumps(data, ensure_ascii=False, separators=(',', ':')), flush=True)


def watch(project, key, after, compact=False):
    pulse = 0
    while True:
        info = snapshot(project, key, after=after)
        if compact:
            brief(info)
        events = info.pop('events')
        for event in events:
            output(event)
            after = event['seq']
        if info['status'] not in ('queued', 'running', 'cancelling'):
            output(info)
            return
        if time.monotonic() >= pulse:
            output(info)
            pulse = time.monotonic() + 45
        time.sleep(0.5)


def main(args):
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(
        prog='sdd v2', description='Автономная работа GigaCode в режиме чтения'
    )
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('inbox')
    for name in (
        'run',
        'continue',
        'status',
        'watch',
        'report',
        'result',
        'handoff',
        'note',
        'message',
        'answer',
        'pause',
        'cancel',
        'resume',
        '_worker',
    ):
        cmd = commands.add_parser(name)
        cmd.add_argument('key')
        if name in ('run', 'continue'):
            if name == 'run':
                cmd.add_argument('--goal', required=True)
                cmd.add_argument('--criterion', dest='criteria', required=True, action='append')
                cmd.add_argument('--review')
                cmd.add_argument('--read', dest='read_tasks', action='append')
            else:
                cmd.add_argument('--from-lead', dest='source', required=True)
                cmd.add_argument('--task', dest='label', required=True)
            cmd.add_argument('--jobs', type=int, default=3)
            cmd.add_argument('--budget', type=int, default=5400)
            cmd.add_argument('--turns', type=int, default=64)
            cmd.add_argument('--profile', default='default')
            cmd.add_argument('--advice', default=[], action='append')
            cmd.add_argument('--wait-ready', type=int, default=0)
            cmd.add_argument('--follow', action='store_true')
        elif name == '_worker':
            cmd.add_argument('binding')
            cmd.add_argument('generation', type=int)
        elif name == 'result':
            cmd.add_argument('id', type=int)
            cmd.add_argument('--offset', type=int)
            cmd.add_argument('--limit', type=int)
        elif name == 'note':
            cmd.add_argument('--after', type=int, required=True)
            cmd.add_argument('--revision', type=int, required=True)
            cmd.add_argument('text')
        elif name not in ('report', 'handoff'):
            cmd.add_argument(
                '--after', type=int, default=0, required=name not in ('watch', 'status')
            )
            if name in ('message', 'answer'):
                cmd.add_argument('text')
            if name == 'message':
                cmd.add_argument('--priority', action='store_true')
        if name in ('run', 'continue', 'status', 'watch'):
            cmd.add_argument('--brief', dest='compact', action='store_true')
    values = vars(parser.parse_args(args))
    action = values.pop('action')
    project = Path.cwd().resolve()
    if action == 'inbox':
        return output(inbox(project))
    key = values.pop('key')
    if action == '_worker':
        return worker(project, key, **values)
    if action == 'watch':
        return watch(project, key, **values)
    if action == 'handoff':
        return output(handoff(project, key))
    if action == 'note':
        return output(note(project, key, **values))
    compact = values.pop('compact', False)
    if action in ('run', 'continue'):
        follow = values.pop('follow')
        info = start(project, key, **values)
        output(brief(info) if compact else info)
        if follow:
            watch(project, key, 0, compact)
    elif action == 'result':
        if values['offset'] is not None or values['limit'] is not None:
            return output(page(project, key, **{k: v for k, v in values.items() if v is not None}))
        path = folder(project, key)
        _, state = load(path)
        output(verify(path, state['receipts'][str(values['id'])]))
    elif action in ('report', 'status'):
        if compact and not values['after']:
            values['after'] = None
        info = snapshot(project, key, report=action == 'report', **values)
        output(brief(info) if compact else info)
    else:
        output(send(project, key, action, **values))


def entry(args):
    try:
        return main(args)
    except KeyboardInterrupt:
        return 130
    except (ValueError, KeyError, OSError, TypeError) as exc:
        output({'error': str(exc) if type(exc) is ValueError else type(exc).__name__})
        return 2
