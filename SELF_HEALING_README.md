# Self-Healing System - Quick Start

## Что это?

Универсальная система автоматического расследования инцидентов, определения первопричины и создания правил для предотвращения повторных ошибок.

**Ключевой принцип:** Система учится на КАЖДОЙ ошибке и автоматически предотвращает её повторение.

## Как работает (в 1 минуту)

```
Ошибка → Recovery не помог → Observer видит → Расследование:
  1. Собирает доказательства (логи, файлы, timing)
  2. Определяет первопричину (паттерны или LLM)
  3. Генерирует исполняемое правило
  4. Сохраняет правило в rules/

Следующий запуск → Контроллер применяет правила → Ошибка предотвращена ✓
```

## Статус интеграции

✅ **Готово:**
- Все 7 компонентов pipeline созданы
- Интеграция с observers.py (автоматический триггер)
- Интеграция с controller.py (инициализация + learned instructions)
- Интеграция с execution_cycle.py (валидация перед service_request)
- Интеграция с managed_services.py (хуки перед запуском сервиса)

🎯 **Активируется автоматически** при запуске orchestrator'а.

## Пример работы

**До системы:**
```
Агент создал dist/ как symlink → Validation failed: "symlink: dist"
Recovery exhausted → Нужен manual fix → 20+ дней застряли
```

**После системы:**
```
1-й раз: Ошибка → Investigation → Анализ → Правило создано
  Правило: "После сборки, если dist/ — symlink, выполнить cp -rL"

2-й раз: Build завершён → Правило выполнено → dist/ разыменован → ✓
```

## Файловая структура

```
investigations/          # Отчёты о расследованиях
  service_artifact_error-20261201-120000.json
  
rules/                   # Хранилище правил
  index.json            # Индекс всех правил
  stats.json            # Статистика эффективности
  rule_*.json           # Индивидуальные правила
```

## Конфигурация

По умолчанию включено. Для отключения в `config.json`:

```json
{
  "rules_enabled": false,
  "observers_enabled": true
}
```

## Мониторинг

**Просмотр статистики:**
```python
from controller_rule_integration import ControllerRuleIntegration

# Внутри контроллера:
stats = runner.rule_integration.get_stats()
print(f"Правил создано: {stats['rules_total']}")
print(f"Инцидентов предотвращено: {stats['incidents_prevented']}")
```

**Просмотр расследований:**
```bash
ls investigations/
cat investigations/service_artifact_error-*.json | jq '.hypothesis'
```

**Просмотр правил:**
```bash
ls rules/
cat rules/index.json | jq '.[] | {rule_type, confidence}'
```

## Известные паттерны

Система автоматически распознаёт и создаёт правила для:

1. **Symlink artifacts** (confidence: 0.90-0.95)
   - Артефакт — symlink
   - Правило: дереференсинг после сборки

2. **Timing issues** (confidence: 0.85)
   - service_request до завершения build
   - Правило: валидация prerequisites

3. **Port conflicts** (confidence: 0.90)
   - Порт занят
   - Правило: cleanup перед запуском

4. **Missing dependencies** (confidence: 0.85)
   - Модуль/команда не найдены
   - Правило: установка перед execution

5. **Nested symlinks** (confidence: 0.88)
   - Build создаёт symlinks внутри dist/
   - Правило: рекурсивный дереференсинг

## Ручное управление правилами

```python
from investigation_manager import InvestigationManager

manager = InvestigationManager(runner)

# Отключить правило
manager.disable_rule('rule_id', reason='not_working')

# Включить правило
manager.enable_rule('rule_id')

# Экспорт для backup
manager.export_rules(Path('rules_backup.json'))

# Импорт
manager.import_rules(Path('rules_backup.json'), merge=True)
```

## Автоматическое отключение

Правила с success_rate < 30% после 5 применений **автоматически отключаются**.

## Точки интеграции

Правила применяются в этих точках:

1. `before_execution` - Setup (установка зависимостей)
2. `before_build` - Pre-build hooks
3. `after_build` - **Дереференсинг symlinks** ← dist-инцидент решается здесь
4. `before_service_start` - **Port cleanup** ← port conflicts решаются здесь
5. `before_service_request` - **Workflow validations** ← timing issues решаются здесь
6. `agent_initialization` - Learned instructions в промпте агента

## Безопасность

- Правила **могут блокировать** выполнение при нарушении prerequisites
- Блокировка возвращает: `{'blocked': True, 'block_reason': '...'}`
- Контроллер выбрасывает: `Blocked(reason)`

## Расширение

Добавить новый паттерн в `root_cause_analyzer.py`:

```python
def _matches_your_pattern(self, incident: Dict, evidence: List) -> bool:
    """Проверить, соответствует ли инцидент новому паттерну."""
    # Ваша логика
    return True

def _analyze_your_pattern(self, incident: Dict, evidence: List) -> Dict:
    """Проанализировать и вернуть root_cause + recommended_action."""
    return {
        'root_cause': 'Your problem description',
        'confidence': 0.85,
        'pattern': 'your_pattern_name',
        'recommended_action': 'your_action',
        'details': {...}
    }
```

Добавить генератор правила в `rule_generator.py`:

```python
def _generate_your_action_rule(self, analysis: Dict, incident: Dict) -> Dict:
    """Генерировать правило для your_action."""
    # Ваша логика создания правила
    return {...}
```

## Полная документация

См. [SELF_HEALING_ARCHITECTURE.md](SELF_HEALING_ARCHITECTURE.md) для детальной архитектуры.

## Troubleshooting

**Правила не применяются:**
- Проверьте `runner.rule_integration` не None
- Проверьте `rules_enabled: true` в config
- Проверьте логи: `logs/controller.log`

**Расследования не запускаются:**
- Проверьте `observers_enabled: true`
- Проверьте recovery incidents в `observer/reports/`
- Проверьте `investigation_manager` инициализирован

**Правило не срабатывает:**
- Проверьте `rules/index.json` - правило enabled?
- Проверьте `applicable_to.when` совпадает с точкой применения
- Проверьте `rules/stats.json` - есть ли применения?

## Статус

✅ Система полностью интегрирована и готова к работе.

🚀 Автоматически активируется при следующем запуске orchestrator'а.
