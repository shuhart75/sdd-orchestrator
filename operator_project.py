"""Nonblocking availability checks for explicitly recorded local project URLs."""
from http.client import HTTPException
from pathlib import Path
import re
import threading
import time
import urllib.request
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit


def project_urls(records):
    # A browser checklist identifies a UI; a database port or health API does not.
    result = {}
    for record in sorted(records, key=lambda r: r.get('created_at', 0), reverse=True):
        check = record.get('manual_check') or (record.get('automation', {}).get('verification') or {}).get('check') or {}
        url = check.get('url')
        if not isinstance(url, str):
            continue
        parts = local_url(url)
        if parts is None:
            continue
        origin = (parts.scheme, parts.hostname, parts.port)
        result.setdefault(origin, quote(url, safe=":/?#[]@!$&'()*+,;=%"))
        if len(result) == 8:
            break
    return list(result.values())


def local_url(url):
    if not isinstance(url, str) or any(ord(c) < 32 for c in url):
        return None
    try:
        parts = urlsplit(url)
        if (parts.scheme in ('http', 'https') and parts.hostname in ('localhost', '127.0.0.1', '::1')
                and not parts.username and not parts.password and parts.port != 0):
            return parts
    except ValueError:
        pass
    return None


def url_port(url):
    parts = local_url(url)
    return (parts.port or (443 if parts.scheme == 'https' else 80)) if parts else None


def stand_sources(root, records, state, *, completed=False):
    """Use the selected launch receipt, or the accepted candidate's saved UI when stopped."""
    from controller import read
    folder = Path(root)/'managed-services'
    selection = folder/'selected.json'
    selected = read(selection) if selection.is_file() and not selection.is_symlink() else {}
    routes = {url_port(url): url for url in reversed(project_urls(records))}
    services = {}
    if not folder.is_symlink():
        for path in sorted(folder.glob('*/service.json')):
            identity = path.parent.name
            if not re.fullmatch(r'[0-9a-f]{64}', identity) or path.is_symlink() or path.parent.is_symlink():
                continue
            value = read(path)
            if value.get('identity') == identity and value.get('ready_at'):
                services[identity] = value
    accepted = {}
    if completed:
        finished = [value for value in state.get('tasks', {}).values() if value.get('status') == 'done']
        final = state.get('integration') or {}
        if final.get('status') == 'done':
            finished.append(final)
        for value in sorted(finished, key=lambda item: item.get('integrated_at', 0), reverse=True):
            for identity in reversed(value.get('requested_services', [])):
                if identity in services:
                    spec = services[identity]['spec']
                    accepted.setdefault(spec['id'], identity)
    # Work by service name so a later candidate on the same port does not hide
    # the retained instance used by the accepted candidate.
    chosen = dict(selected)
    for name, identity in accepted.items():
        chosen[name] = identity
    if not selected:
        for identity, value in sorted(services.items(), key=lambda pair: pair[1]['ready_at'], reverse=True):
            chosen.setdefault(value['spec']['id'], identity)
    result = {}
    claimed_ports = {port for value in services.values() for port in value['spec']['ports']}
    for name, identity in chosen.items():
        value = services.get(identity)
        if not value or value['spec']['id'] != name:
            continue
        url = value['spec'].get('health', {}).get('url')
        parts = local_url(url)
        port = url_port(url)
        if not parts or port not in value['spec']['ports']:
            continue
        target = routes.get(port) or (url if parts.path in ('', '/') else None)
        if target:
            result[port] = {'url': target, 'service': identity, 'started': value.get('ready_at'),
                            'running': value['status'] == 'ready',
                            'restartable': value['status'] in ('ready', 'stopped', 'released')}
    for port, url in routes.items():
        if port not in claimed_ports:
            result[port] = {'url': url, 'running': True, 'restartable': False}
    return list(result.values())[:8]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def reachable(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(urllib.request.Request(url, method='HEAD'), timeout=1) as response:
            code = response.status
    except HTTPError as error:
        code = error.code
    except (OSError, ValueError, HTTPException, UnicodeError):
        return False
    # Login/redirects and servers without HEAD still answer; do not follow redirects.
    return 200 <= code < 400 or code in (401, 403, 405)


class ProjectLinks:
    def __init__(self):
        self.lock = threading.Lock()
        self.cache = {}
        self.pending = set()
        self.closed = False

    def close(self):
        with self.lock:
            self.closed = True

    def view(self, key, records):
        return self.stands(key, [{'url': url, 'running': True} for url in project_urls(records)])

    def stands(self, key, sources):
        now = time.time()
        with self.lock:
            result = []
            for source in sources:
                url = source['url']
                if not source['running']:
                    result.append({**source, 'available': False, 'checking': False, 'checked_at': None})
                    continue
                identity = (key, url, source.get('service'), source.get('started'))
                item = self.cache.get(identity)
                if (not item or now-item['checked_at'] >= 10) and identity not in self.pending and len(self.pending) < 8 and not self.closed:
                    self.pending.add(identity)
                    threading.Thread(target=self._check, args=(identity,), daemon=True).start()
                result.append({**source, 'available': bool(item and now-item['checked_at'] < 30 and item['available']),
                               'checked_at': item['checked_at'] if item else None,
                               'checking': identity in self.pending})
            self.cache = {k: item for k, item in self.cache.items() if now-item['checked_at'] < 60}
            return result

    def _check(self, identity):
        try:
            available = reachable(identity[1])
            with self.lock:
                if not self.closed:
                    self.cache[identity] = {'available': available, 'checked_at': time.time()}
        finally:
            with self.lock:
                self.pending.discard(identity)
