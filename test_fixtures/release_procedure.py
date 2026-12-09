"""Disposable release workflow used by the controller integration tests."""
import json
from pathlib import Path
import sys


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save(path, payload):
    path.write_text(json.dumps(payload), encoding='utf-8')


def advance(next_operation, message, cursor):
    return dict(status='advance', next=next_operation, message=message, cursor=cursor)


def main(request):
    operation = request['operation']
    assert request['mode'] == ('write' if operation in ('begin', 'apply') and
                               request['method'] == 'execute' else 'read')
    with Path('calls.txt').open('a', encoding='utf-8') as log:
        log.write(request['method'] + ' ' + operation + '\n')
    cursor = request['cursor']
    current = Path('current.json')
    if operation == 'config':
        config = read(Path('config.json'))
        if 'denied' in config:
            return dict(status='blocked', message=config['denied'])
        return advance('resolve', 'Конфигурация готова.', config['release'])
    if operation == 'resolve':
        if current.exists():
            run = read(current)
            if run['release'] != cursor:
                return dict(status='question', message='Как поступить с открытым запуском другого релиза?',
                            next='resolve-answer', cursor=cursor)
            return advance('collect', 'Продолжаю сохранённый запуск.', run)
        return advance('begin', 'Прежний запуск находится в архиве.', cursor)
    if operation == 'resolve-answer':
        assert request['answer'] == 'Сохранить открытый запуск'
        return dict(status='blocked', message='Сохранён открытый запуск другого релиза.')
    if operation == 'begin':
        if request['method'] == 'reconcile':
            if not current.exists():
                return dict(status='retry', message='Активный запуск ещё не создан.')
            run = read(current)
            assert run['release'] == cursor
        else:
            # Atomic exclusive create catches any accidental repeat of this operation.
            run = dict(release=cursor, run=request['operation_id'])
            with current.open('x', encoding='utf-8') as stream:
                json.dump(run, stream)
            if Path('interrupt-after-begin').exists():
                sys.exit('Interrupted after creating the release run')
        return advance('collect', 'Запуск релиза подтверждён.', run)
    if operation == 'collect':
        assert read(current) == cursor
        cards = read(Path('tracker-fixture.json'))
        assert cards['release'] == cursor['release']
        return advance('apply', 'Получен проверенный состав релиза.', {**cursor, 'tasks': cards['tasks']})
    if operation == 'apply':
        save(Path('actual.json'), cursor)
        return advance('verify', 'Фактические данные сохранены.', cursor)
    if operation == 'verify':
        assert read(Path('actual.json')) == cursor
        return dict(status='complete', message=f"Релиз {cursor['release']} актуализирован.")
    raise AssertionError('Unexpected fixture operation')


print(json.dumps(main(json.load(sys.stdin)), ensure_ascii=False))
