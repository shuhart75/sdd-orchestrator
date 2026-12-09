"""Read release cards in isolated processes before one verified application."""
import json
from pathlib import Path
import sys
import time


def run(request):
    if request['operation'] == 'list':
        operation = 'apply' if Path('invalid-batch').exists() else 'read'
        return dict(status='parallel', message='Состав подтверждён.', next='apply',
                    cursor={'run_id': 'release-run'}, items=[
                        dict(id=key, operation=operation, cursor={'key': key, 'run_id': 'release-run'})
                        for key in ('A', 'B', 'C')])
    if request['operation'] == 'apply':
        assert request['mode'] == 'write'
        assert request['cursor'] == {'run_id': 'release-run'}
        items = request['items']
        assert [item['id'] for item in items] == ['A', 'B', 'C']
        cards = [json.loads((Path(item['work_dir'])/'raw.json').read_text(encoding='utf-8')) for item in items]
        assert cards == [item['result'] for item in items]
        assert all(card['run_id'] == 'release-run' for card in cards)
        with Path('actual.json').open('x', encoding='utf-8') as stream:
            json.dump(cards, stream)
        return dict(status='complete', message='Релиз актуализирован.')

    assert request['mode'] == 'read'
    key = request['item']
    assert key == request['cursor']['key']
    previous = list(Path.cwd().glob(f'{key}-attempt-*'))
    (Path.cwd()/f'{key}-attempt-{len(previous)}').touch()
    if Path('require-overlap').exists() and key == 'A' and not previous:
        deadline = time.monotonic() + 10
        while not Path('overlap-released').exists():
            if time.monotonic() > deadline:
                return dict(status='blocked', message='Не запустились одновременно.')
            time.sleep(.02)
    if key == 'B' and (not previous or Path('keep-blocked').exists()):
        return dict(status='deferred', message='Исчерпан лимит чтения.', retry_after=0)
    if key == 'C':
        assert Path('B-collected').is_file(), 'Queue opened before successful probe'
    result = request['cursor']
    (Path(request['work_dir'])/'raw.json').write_text(json.dumps(result), encoding='utf-8')
    (Path.cwd()/f'{key}-collected').touch()
    return dict(status='collected', message='Ответ сохранён.', result=result)


print(json.dumps(run(json.load(sys.stdin)), ensure_ascii=False))
