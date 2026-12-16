"""Local, versioned hints for a specific CLI/environment profile."""
import hashlib
from pathlib import Path
import re
import sys

from controller import read, save
from platform_support import FileLock


DEFAULTS = {
    'exec': 'В GigaCode 26.11.141 на macOS удалось вернуть несколько ответов в одном exec '
            'и несколько пакетов в одной сессии. Оцени объём по сохранённым ответам. '
            'При обрыве внутри пакета могут пропасть все его данные. Уже сохранённые '
            'источники используй повторно локально. При отсутствии привязки оцени '
            'возможность прямого чтения в пределах исходных прав.',
    'mcp': 'Сохрани ID и проверенные страницы каждого чтения. При таймауте проверь, завершился ли '
           'вызов. Если чтение повторяемо, проверь один пропущенный элемент в новой сессии. '
           'При 429 учти срок ожидания сервиса. Сверь отдельные ответы внутри пакета. '
           'Отличай получение ответа от его сохранения и проверки. Если прямое чтение удалось, '
           'а посредник не видит инструмент или другой сервер вернул 401, проверь сохранённый '
           'ответ первого вызова. Не переноси отказ на остальные способы чтения.',
    'mcp_output': 'В GigaCode 26.11.141 на macOS поток headless мог обрезать выдачу внутри строки '
                  'без persisted-output. Файл tool-results того же вызова содержал полный ответ '
                  'и его текстовую копию. Учитывай версию и текущие доказательства. Число строк '
                  'само по себе не подтверждает полноту. При пригодном файле избегай сетевого повтора.',
    'monitor': 'При потере уведомления проверь inbox и события после последнего seq. '
               'Долгий вызов может оставаться активным. Проверь счётчики вызовов и ответов. '
               'Для большого ответа используй result с next_offset.',
    'agent': 'Проверь наличие agent и режим его работы. Синхронный вызов может занять весь ход. '
             'При сокращённом ответе ищи сохранённый результат того же вызова в доступных материалах.',
    'playwright': 'Уточни владельца браузера и активную вкладку. Сопоставь адрес после перехода '
                  'и свежий снимок страницы с целью. При редиректе на вход сохрани границу проверки. '
                  'Если неизвестны параметры, проверь описание через tool_search при его наличии. '
                  'Если не получен PNG, проверь, требовался ли он для приёмки.',
    'shell': 'Выясни, стартовала ли команда. При отказе до старта проверь доступные средства чтения. '
             'Сверь код выхода с отчётом программы. Последняя команда конвейера может скрыть сбой. '
             'При потере ответа после старта сначала сверь состояние и журнал конкретной попытки.',
    'session': 'Проверь версию CLI и последний подтверждённый результат. При исчерпании контекста '
               'сократи задание до недостающего факта и передай его новой сессии.',
    'evidence': 'Сверь относительный путь и буквальную выдержку по переданным строкам. '
                'Сохрани оговорки, если источник не позволяет ответить полностью.',
    'review': 'Сверь каждый критерий с исходными данными. Укажи ID части и проверяемое замечание. '
              'При сбое выдачи вердикта проверь формат ответа и состав пакета.',
}
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,47}')


def profile_key(profile):
    if not NAME.fullmatch(profile):
        raise ValueError('Укажите короткое имя профиля из латинских букв, цифр, дефисов и подчёркиваний.')
    return sys.platform + '-' + profile


def catalog(root, profile, *, edit=None):
    """Disabled overrides survive updates. Reading is optional and never creates a file."""
    key = profile_key(profile)
    directory = Path(root) / 'read-advice'
    path = directory / (key + '.json')

    def load():
        if directory.is_symlink() or path.is_symlink():
            raise ValueError('Недопустимая ссылка в каталоге советов.')
        data = read(path) if path.exists() else {}
        if not isinstance(data, dict) or any(
                not NAME.fullmatch(topic) or (value is not None and
                    (not isinstance(value, str) or not value.strip() or len(value) > 1500))
                for topic, value in data.items()):
            raise ValueError('Проверьте локальные советы.')
        return data

    if edit:
        topic, text = edit
        if not NAME.fullmatch(topic) or (text is not None and (not text.strip() or len(text) > 1500)):
            raise ValueError('Проверьте название совета и текст длиной до 1500 символов.')
        if directory.is_symlink():
            raise ValueError('Недопустимая ссылка в каталоге советов.')
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = directory / 'catalog.lock'
        if lock.is_symlink():
            raise ValueError('Недопустимая ссылка на файл блокировки.')
        with FileLock(lock):
            overrides = load()
            overrides[topic] = text
            save(path, overrides)
    else:
        overrides = load()
    return {topic: dict(profile=key, topic=topic, text=value,
                        version=hashlib.sha256(value.encode()).hexdigest() if value else None)
            for topic, value in (DEFAULTS | overrides).items()}


def hints(root, profile, topics):
    try:
        items = catalog(root, profile)
    except (ValueError, OSError):
        return []
    return [items[name] for name in dict.fromkeys(topics) if name in items and items[name]['text']]
