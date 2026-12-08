"""Short plans for repository procedures documented by the selected project."""
import re


CODA_SYNC = 'coda-repository-sync'
CODA_ALIASES = {
    'синкани репы', 'синхронизируй репозитории', 'обнови репы',
    'обнови репозитории', 'обнови documents из changeswork-copy',
}
CODA_SKILL = '.gigacode/skills/coda-repositories/SKILL.md'
CODA_COMMANDS = {
    'bootstrap': 'python3 scripts/workspace.py bootstrap',
    'sync': 'python3 scripts/workspace.py sync',
}


def repository_sync(cwd, brief):
    description = ' '.join(brief['description'].casefold().strip().rstrip('.!').split())
    if (description not in CODA_ALIASES
            or any(brief.get(key) for key in ('criteria', 'constraints', 'references', 'attachments'))):
        return None
    script = cwd/'scripts/workspace.py'
    skill = cwd/CODA_SKILL
    rules = cwd/'AGENTS.md'
    exchange = cwd/'core/repository-exchange.md'
    try:
        if not all(path.is_file() and path.resolve().is_relative_to(cwd)
                   for path in (script, skill, rules, exchange)):
            return None
        with skill.open(encoding='utf-8-sig', errors='replace') as stream:
            contract = stream.read(16000)
    except OSError:
        return None
    if not re.search(r'^name:\s*coda-repositories\s*$', contract, re.MULTILINE):
        return None
    sequence = (r'(?mi)^-\s*«синкани репы»:\s*`python3 scripts/workspace\.py bootstrap`,\s*затем\s*'
                r'`python3 scripts/workspace\.py sync`\s+из HARNESS_ROOT\.')
    if not re.search(sequence, contract):
        return None
    return {
        'workflow': CODA_SYNC,
        'sources': [CODA_SKILL + ' · операция «Синкани репы»',
                    'AGENTS.md · Repository exchange commands', 'core/repository-exchange.md'],
        'steps': [
            dict(id='bootstrap', mode='write', depends_on=[], title='Подготовить репозитории',
                 check='Штатный bootstrap завершился. Сверить его код выхода и отчёт о готовности ролей.'),
            dict(id='sync', mode='write', depends_on=['bootstrap'], title='Синхронизировать репозитории',
                 check=('Сверить код выхода и JSON текущего sync, включая report_message, '
                        'source_analytics_state, all_repositories_synchronized, next_action и '
                        'analytics_exchange.source_merge при наличии source. Учесть collaboration_finish '
                        'при ожидающей слияния ветке и ограничения штатного отчёта.')),
        ],
    }


def command(workflow, step):
    return CODA_COMMANDS.get(step) if workflow == CODA_SYNC else None


def execution_prompt(command):
    result = ('В этой сессии выполни ровно одну штатную команду через run_shell_command '
              'из уже выбранной рабочей папки: ' + command + '. '
              'Передай команду без cd, конвейеров, перенаправлений и дополнительных команд. '
              'Сохрани фактический вывод и код завершения. '
              'Штатная команда сама проверяет предусловия. При отказе инструмента или штатном блокере '
              'сообщи точную причину и предусмотренное процедурой следующее действие.')
    if command == CODA_COMMANDS['sync']:
        result += (' При уходе в фон дожидайся завершения по состоянию процесса с интервалом до 30 секунд '
                   'и читай конкретный вывод этой попытки. При зависимости от ручного PR/MR верни wait. '
                   'Запиши точный report_message и все ограничения. Полное совпадение подтверждается '
                   'только all_repositories_synchronized=true.')
    return result
