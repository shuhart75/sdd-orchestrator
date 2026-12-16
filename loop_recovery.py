"""Import a failed v4 collection under a new key. All extraction runs on private copies."""
import re

from controller import digest, read, save
import exec_reads
import goal_reads
from managed_reads import checked
from read_contract import require, InvalidEvidence
from read_original import preserve


def recover(project, folder, request, state, dest):
    require(request['version'] == 4 and state['status'] in ('failed', 'paused') and state['events'])
    event = state['events'][-1].copy()
    require(event['role'] == 'collect' and event['status'] == 'failed'
            and event.get('transport') in ('complete', 'interrupted', 'timeout')
            and event['reason'] not in ('denied', 'session_reused', 'cancelled'))
    prior = dict(state, events=state['events'][:-1], status='running')
    task = goal_reads.Goal(project, folder, request, prior)
    require(task.collection and task.collection['via'] == 'exec' and not task.questions
            and event['session_hash'] not in task.sessions)
    source = checked(folder/event['attempt'])
    dest.mkdir(mode=0o700)
    log = dest/event['attempt']
    log.mkdir(mode=0o700)
    for path in source.iterdir():
        if path.name in ('stdout.jsonl', 'prompt.txt', exec_reads.DETAILS) or re.fullmatch(
                r'(packet|spill)-[0-9]+', path.name):
            require(checked(path).is_file())
            preserve(log/path.name, path.read_bytes())
    prompt = task.prompt('collect', 'collector', None)[0].encode()
    if (exec_reads.sha(prompt) != event['prompt_hash'] or (log/'prompt.txt').read_bytes() != prompt
            or digest(log/'stdout.jsonl') != event['sha256']):
        raise InvalidEvidence('collection_changed')
    if event.get('observer') and digest(log/exec_reads.DETAILS) != event['observer']:
        raise InvalidEvidence('journal_changed')
    event.pop('seq')
    observations = []
    rows = exec_reads.inspect(log, task.collection, state['binding'], task.decision_id, event,
                              observations=observations)
    task.apply(event, rows)
    # The original goal, input hashes, previous findings and all approved calls remain bound.
    bundle = dict(requested=task.requested, receipts=task.receipts, unresolved=task.unresolved,
                  files={k:v for k,v in task.contents.items() if k.startswith('@mcp/')},
                  observations=observations, collections=task.history, sessions=sorted(task.sessions),
                  findings=task.feedback, decision=task.decision_id, attempt=event['attempt'],
                  previous_reason=event['reason'], stream_sha256=event['sha256'])
    save(dest/'bundle.json', bundle)
    manifest = {p.relative_to(dest).as_posix():digest(p) for p in dest.rglob('*') if p.is_file()}
    return dict(key=request['key'], binding=state['binding'], state_sha256=digest(folder/'state.json'),
                local=task.local, files=manifest)


def install(source, folder, recovery):
    dest = checked(folder/'import')
    dest.mkdir(mode=0o700, exist_ok=True)
    for name, stamp in recovery['files'].items():
        path = dest/name
        require(path.resolve().is_relative_to(dest.resolve()) and path.resolve() == path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        preserve(path, (source/name).read_bytes())
        require(digest(path) == stamp)


def load(folder, recovery):
    dest = checked(folder/'import')
    for name, stamp in recovery['files'].items():
        path = dest/name
        if (not path.resolve().is_relative_to(dest.resolve()) or path.resolve() != path
                or not path.is_file() or digest(path) != stamp):
            raise InvalidEvidence('import_changed')
    return read(dest/'bundle.json')
