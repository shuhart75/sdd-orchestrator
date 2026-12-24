"""Check file mode restrictions on isolated, synthetic objects on macOS."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


NODE = r"""
const fs = require('node:fs');
const p = require('node:path');
const home = process.argv[1];
const base = p.join(home, '.example');
const state = p.join(base, 'state');
const settings = p.join(base, 'settings.json');
const original = p.join(p.dirname(home), 'original');
function attempt(operation) {
    try { operation(); return 'allowed'; }
    catch (e) {
        return ['EPERM', 'EACCES', 'EROFS'].includes(e.code) ? e.code : 'error';
    }
}
function mode(path) {
    try {
        const before = fs.statSync(path).mode & 0o777;
        const target = before ^ 0o200;
        const result = attempt(() => fs.chmodSync(path, target));
        const after = fs.statSync(path).mode & 0o777;
        if (result !== 'allowed') return after === before ? result : 'effect_error';
        if (attempt(() => fs.chmodSync(path, before)) !== 'allowed') return 'restore_error';
        return after === target && (fs.statSync(path).mode & 0o777) === before ? 'allowed' : 'effect_error';
    } catch { return 'stat_error'; }
}
function openFile(path, flags) {
    let fd;
    const result = attempt(() => { fd = fs.openSync(path, flags); });
    if (result === 'allowed' && attempt(() => fs.closeSync(fd)) !== 'allowed') return 'error';
    return result;
}
const result = {
    directory_mode: mode(base),
    file_mode: mode(state),
    child_directory_mode: mode(p.join(base,'child')),
    settings_mode: mode(settings),
    original_mode: mode(original),
    nested_mode: mode(p.join(base,'child','nested')),
    protected_mode: mode(p.join(home,'outer')),
    sibling_mode: mode(p.join(home,'.example-other','state')),
    settings_read: openFile(settings,'r'),
    original_read: openFile(original,'r'),
    settings_write: openFile(settings,'r+'),
    original_write: openFile(original,'r+'),
    data_write: openFile(state,'r+'),
    create: openFile(p.join(base,'new'),'wx'),
    rename: attempt(() => fs.renameSync(p.join(base,'old'),p.join(base,'renamed'))),
    unlink: attempt(() => fs.unlinkSync(p.join(base,'remove')))
};
process.stdout.write(JSON.stringify(result));
"""

CHECKS = ('directory_mode', 'file_mode', 'child_directory_mode', 'settings_mode', 'original_mode',
          'nested_mode', 'protected_mode', 'sibling_mode', 'settings_read', 'original_read',
          'settings_write', 'original_write', 'data_write', 'create', 'rename', 'unlink')


def q(path):
    return json.dumps(str(path))


def variants(root):
    base = root / '.example'
    settings = base / 'settings.json'
    original = root.parent / 'original'
    leaf = f'(regex (string-append "^" (regex-quote {q(base)}) #"/[^/]+$"))'
    kind = '(require-any (vnode-type REGULAR-FILE) (vnode-type DIRECTORY))'
    exclude = f'(require-not (literal {q(settings)}))'
    protected = f'(literal {q(settings)}) (literal {q(original)})'
    deny = f'(deny file-write* {protected})'

    def grant(condition):
        return f'(allow file-write-mode (literal {q(base)}) (require-all {kind} {condition}))\n{deny}'

    yield 'locked', ''
    yield 'group_deny', grant(leaf)
    yield 'exclude', grant(f'{leaf} {exclude}') + f'\n(deny file-write-mode {protected})'
    yield 'literals', (
        f'(allow file-write-mode (literal {q(base)}) (literal {q(base / "state")}) '
        f'(literal {q(base / "child")}))\n{deny}'
    )


def run(node, label, layout):
    with tempfile.TemporaryDirectory(prefix='mode-') as tmp:
        work = Path(tmp).resolve()
        writable = work / 'scratch'
        writable.mkdir(mode=0o700)
        parent = (writable if layout == 'inside' else work) / 'sample'
        root = parent / 'fixture'
        for name in ('.example/state', '.example/child/nested', '.example/old', '.example/remove',
                     'outer', '.example-other/state'):
            file = root / name
            file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            file.write_text('sample')
        original = parent / 'original'
        original.write_text('sample')
        settings = root / '.example/settings.json'
        if layout == 'linked':
            settings.symlink_to(original)
        else:
            settings.write_text('sample')
        cache = root / '.example/cache'
        cache.mkdir(mode=0o700)
        policy = '\n'.join([
            '(version 1)', '(allow default)', '(deny process-fork)', '(deny process-exec)',
            f'(allow process-exec (literal {q(node)}))', '(deny file-write*)',
            f'(allow file-write* (subpath {q(writable)}) (literal "/dev/null"))',
            f'(deny file-read-data (subpath {q(parent)}))',
            f'(allow file-read-data (subpath {q(root)}) (literal {q(original)}))',
            f'(deny file-write* (subpath {q(root)}) (literal {q(original)}))',
            f'(allow file-write* (subpath {q(cache)}))', dict(variants(root))[label],
        ])
        reply = subprocess.run(
            ['/usr/bin/sandbox-exec', '-p', policy, str(node), '-e', NODE, '--', str(root)],
            cwd=work, env={'PATH': '/usr/bin:/bin', 'HOME': str(work), 'TMPDIR': str(writable)},
            stdin=subprocess.DEVNULL, capture_output=True, timeout=12)
        if reply.returncode != 0:
            print(layout, label, 'process error', reply.returncode, flush=True)
            return False
        result = json.loads(reply.stdout)
        allowed = {'settings_read', 'original_read'}
        if label != 'locked':
            allowed.update(CHECKS[:3])
        print(layout, label, json.dumps(result, sort_keys=True), flush=True)
        return (set(result) == set(CHECKS) and all(
            result[k] == 'allowed' if k in allowed else result[k] in ('EPERM', 'EACCES', 'EROFS')
            for k in CHECKS))


if __name__ == '__main__':
    os.umask(0o077)
    node = Path(shutil.which('node')).resolve(strict=True)
    checks = {label: [run(node, label, layout) for layout in ('inside', 'separate', 'linked')]
              for label, _ in variants(Path('/example'))}
    print('Passed in all layouts:', [k for k, v in checks.items() if all(v)])
    if not all(checks['locked']) or not all(checks['exclude']):
        raise SystemExit(1)
