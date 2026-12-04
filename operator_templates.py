"""Operator-reviewed reusable briefs stored with the workspace."""
from controller import read, save
from operator_actions import ID
from platform_support import FileLock
from prior_context import redact

FIELDS = ('title', 'description', 'criteria', 'constraints', 'references')


def catalog(path, project):
    return (read(path) if path.is_file() else {}).get(project, {})


def fields(value):
    result = {}
    for key in FIELDS:
        item = value.get(key, '')
        if not isinstance(item, str) or len(item) > (100 if key == 'title' else 20000):
            raise ValueError('Проверьте длину поля шаблона.')
        result[key] = item.strip()
    if not result['title'] or not result['description']:
        raise ValueError('Укажите название и результат.')
    return result


def update(path, project, key, value, version):
    if not isinstance(key, str) or not ID.fullmatch(key):
        raise ValueError('Некорректный идентификатор шаблона.')
    if value is not None:
        content = fields(value)
        if any(redact(item)[1] for item in content.values()):
            raise ValueError('В тексте шаблона обнаружены учётные данные. Уберите их перед сохранением.')
    with FileLock(path.with_suffix('.lock')):
        data = read(path) if path.is_file() else {}
        templates = data.setdefault(project, {})
        previous = templates.get(key, {})
        old_version = previous.get('version', 0)
        if version != old_version:
            if value is not None and old_version == version + 1 and all(previous.get(k) == v for k,v in content.items()):
                return previous
            raise ValueError('Шаблон обновился. Откройте его снова.')
        if value is None:
            templates.pop(key, None)
            record = {}
        else:
            record = dict(content, id=key, version=old_version + 1)
            templates[key] = record
        save(path, data)
        return record
