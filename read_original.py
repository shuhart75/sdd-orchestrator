"""Attempt-local copies of directly observed MCP payloads, separate from extraction."""
import json
import os
import tempfile

from controller import digest, read, save
from read_contract import InvalidEvidence, sha


def check(condition):
    if not condition:
        raise InvalidEvidence('original_changed')


def preserve(path, raw):
    """Private atomic write. Never silently replace an existing observation."""
    check(not path.is_symlink() and not path.parent.is_symlink())
    if path.exists():
        check(path.is_file() and path.stat().st_size == len(raw) and path.read_bytes() == raw)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.link(f.name, path)
    except FileExistsError:
        check(not path.is_symlink() and path.is_file() and path.read_bytes() == raw)
    finally:
        os.unlink(f.name)


def archive(log, call, evidence, raw, *, source='direct', replay=False):
    """Call only after matching the root stream, arguments, session and call ID."""
    name = 'alternate' if source == 'candidate' else 'original'
    path = log / name
    receipt = log / (name + '.json')
    check(not receipt.is_symlink() and not path.is_symlink())
    canonical = json.dumps(call, ensure_ascii=True, sort_keys=True, allow_nan=False).encode()
    record = dict(schema=1, attempt=log.name, source=source, request_sha256=sha(canonical),
                  call_id=evidence['call_id'], session_hash=evidence['session_hash'],
                  stream_sha256=evidence['stream_sha256'], bytes=len(raw), sha256=sha(raw))
    if receipt.exists():
        check(read(receipt) == record and path.is_file() and path.stat().st_size == len(raw)
              and digest(path) == record['sha256'])
    else:
        check(not replay)
        preserve(path, raw)
        save(receipt, record)
    return digest(receipt)


def extraction(log, status, error=None, *, candidate=False):
    entry = dict(schema=1, extractor=1, status=status,
                 source='alternate' if candidate else 'original')
    if error:
        entry['error'] = type(error).__name__
        if isinstance(error, json.JSONDecodeError):
            entry['offset'] = error.pos
    save(log/'extraction.json', entry)
