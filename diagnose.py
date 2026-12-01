#!/usr/bin/env python3
"""SDD Orchestrator Diagnostic and Auto-Fix Script

Проверяет состояние системы и автоматически исправляет распространенные проблемы:
- Занятые порты (убивает orphaned процессы)
- Проверяет работу self-healing системы
- Проверяет инициализацию rule_integration
- Показывает статистику и рекомендации
- Автоматически перезапускает контроллер на новом коде (опция --restart)

Использование:
  python3 diagnose.py              # диагностика + рекомендации
  python3 diagnose.py --restart    # диагностика + автоматический перезапуск контроллера
  python3 diagnose.py /path/to/run # указать конкретный run
"""

import json
import subprocess
import sys
from pathlib import Path
from datetime import datetime


class Colors:
    """ANSI цвета для вывода"""
    RED = '\033[91m'
    GREEN = '\033[92m'
    YELLOW = '\033[93m'
    BLUE = '\033[94m'
    CYAN = '\033[96m'
    BOLD = '\033[1m'
    END = '\033[0m'


def print_header(text):
    print(f"\n{Colors.BOLD}{Colors.CYAN}{'='*70}{Colors.END}")
    print(f"{Colors.BOLD}{Colors.CYAN}{text.center(70)}{Colors.END}")
    print(f"{Colors.BOLD}{Colors.CYAN}{'='*70}{Colors.END}\n")


def print_ok(text):
    print(f"  {Colors.GREEN}✓{Colors.END} {text}")


def print_warning(text):
    print(f"  {Colors.YELLOW}⚠{Colors.END} {text}")


def print_error(text):
    print(f"  {Colors.RED}✗{Colors.END} {text}")


def print_info(text):
    print(f"  {Colors.BLUE}ℹ{Colors.END} {text}")


def find_app_root():
    """Найти корневую директорию приложения"""
    # Попробовать macOS путь
    macos_path = Path.home() / 'Library' / 'Application Support' / 'GigaCode SDD'
    if macos_path.exists():
        return macos_path

    # Попробовать Linux путь
    linux_path = Path.home() / '.local' / 'state' / 'gigacode-sdd'
    if linux_path.exists():
        return linux_path

    return None


def find_latest_run(app_root):
    """Найти последний активный run"""
    runs_dir = app_root / 'runs'
    if not runs_dir.exists():
        return None

    runs = sorted(runs_dir.glob('*/config.json'), reverse=True)
    if not runs:
        return None

    return runs[0].parent


def check_ports(ports_to_check=None):
    """Проверить занятые порты и вернуть список процессов"""
    if ports_to_check is None:
        ports_to_check = range(3000, 3011)

    occupied = []

    for port in ports_to_check:
        try:
            result = subprocess.run(
                ['lsof', '-ti', f':{port}'],
                capture_output=True,
                text=True,
                timeout=5
            )

            if result.returncode == 0 and result.stdout.strip():
                pids = [int(pid) for pid in result.stdout.strip().split('\n')]
                occupied.append({'port': port, 'pids': pids})
        except Exception:
            pass

    return occupied


def kill_port_processes(port_info, dry_run=False):
    """Убить процессы на указанных портах"""
    killed = []

    for info in port_info:
        port = info['port']
        for pid in info['pids']:
            try:
                if not dry_run:
                    subprocess.run(['kill', '-9', str(pid)], timeout=5)
                killed.append({'port': port, 'pid': pid})
                print_ok(f"Убит процесс PID {pid} на порту {port}")
            except Exception as e:
                print_error(f"Не удалось убить процесс PID {pid}: {e}")

    return killed


def check_self_healing(run_path):
    """Проверить состояние self-healing системы"""
    rules_dir = run_path / 'rules'
    investigations_dir = run_path / 'investigations'

    result = {
        'enabled': False,
        'rules_dir_exists': rules_dir.exists(),
        'investigations_dir_exists': investigations_dir.exists(),
        'rules_count': 0,
        'investigations_count': 0,
        'rules': [],
        'recent_investigations': []
    }

    if rules_dir.exists():
        result['enabled'] = True

        # Подсчитать правила
        rule_files = list(rules_dir.glob('rule_*.json'))
        result['rules_count'] = len(rule_files)

        # Прочитать индекс правил
        index_file = rules_dir / 'index.json'
        if index_file.exists():
            try:
                with open(index_file) as f:
                    index = json.load(f)
                    result['rules'] = [
                        {
                            'id': rule_id,
                            'type': meta.get('rule_type'),
                            'enabled': meta.get('enabled', True),
                            'confidence': meta.get('confidence')
                        }
                        for rule_id, meta in index.items()
                    ]
            except Exception:
                pass

        # Прочитать статистику
        stats_file = rules_dir / 'stats.json'
        if stats_file.exists():
            try:
                with open(stats_file) as f:
                    stats = json.load(f)
                    result['stats'] = stats
            except Exception:
                pass

    if investigations_dir.exists():
        investigation_files = sorted(
            investigations_dir.glob('*.json'),
            key=lambda p: p.stat().st_mtime,
            reverse=True
        )[:5]  # Последние 5

        result['investigations_count'] = len(list(investigations_dir.glob('*.json')))

        for inv_file in investigation_files:
            try:
                with open(inv_file) as f:
                    inv = json.load(f)
                    result['recent_investigations'].append({
                        'file': inv_file.name,
                        'type': inv.get('incident', {}).get('type'),
                        'timestamp': inv.get('timestamp')
                    })
            except Exception:
                pass

    return result


def check_recovery_incidents(run_path):
    """Проверить recovery incidents"""
    recovery_dir = run_path / 'recovery' / 'incidents'

    if not recovery_dir.exists():
        return {'exists': False, 'total': 0}

    incident_files = list(recovery_dir.glob('*.json'))

    incidents_by_status = {}
    recent_incidents = []

    for incident_file in incident_files:
        try:
            with open(incident_file) as f:
                incident = json.load(f)
                status = incident.get('status', 'unknown')

                if status not in incidents_by_status:
                    incidents_by_status[status] = 0
                incidents_by_status[status] += 1

                # Последние 5 exhausted
                if status == 'exhausted':
                    recent_incidents.append({
                        'file': incident_file.name,
                        'cause': incident.get('cause'),
                        'task': incident.get('task_id'),
                        'timestamp': incident.get('updated_at')
                    })
        except Exception:
            pass

    recent_incidents = sorted(
        recent_incidents,
        key=lambda x: x.get('timestamp', ''),
        reverse=True
    )[:5]

    return {
        'exists': True,
        'total': len(incident_files),
        'by_status': incidents_by_status,
        'recent_exhausted': recent_incidents
    }


def check_observer_health(run_path):
    """Проверить состояние observers"""
    observer_health = run_path / 'observer' / 'health.json'

    if not observer_health.exists():
        return {'exists': False}

    try:
        with open(observer_health) as f:
            health = json.load(f)
            return {'exists': True, 'health': health}
    except Exception:
        return {'exists': False}


def check_controller_logs(run_path):
    """Проверить логи контроллера на наличие rule_integration"""
    log_file = run_path / 'logs' / 'controller.log'

    if not log_file.exists():
        return {'exists': False}

    try:
        # Читать последние 1000 строк
        with open(log_file, 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 100000))  # ~100KB
            content = f.read().decode('utf-8', errors='ignore')

        lines = content.split('\n')

        result = {
            'exists': True,
            'has_rule_integration': False,
            'has_investigation_manager': False,
            'rule_applications': [],
            'errors': []
        }

        for line in lines:
            if 'rule integration' in line.lower() or 'rule_integration' in line:
                result['has_rule_integration'] = True

            if 'investigation manager' in line.lower() or 'investigation_manager' in line:
                result['has_investigation_manager'] = True

            if 'applied' in line.lower() and 'rule' in line.lower():
                result['rule_applications'].append(line.strip())

            if 'ERROR' in line or 'WARNING' in line:
                if 'rule' in line.lower() or 'investigation' in line.lower():
                    result['errors'].append(line.strip())

        return result

    except Exception as e:
        return {'exists': False, 'error': str(e)}


def restart_controller(run_path):
    """Перезапустить контроллер через механизм operator_control"""
    try:
        # Импортируем необходимые модули
        sys.path.insert(0, str(Path(__file__).parent))
        import operator_control
        from operator_actions import Actions
        import hashlib
        import uuid

        # Проверить статус
        status = operator_control.status(run_path)

        if not status['controllable']:
            print_error("Контроллер не поддерживает управление")
            print_info("Завершите процесс контроллера вручную и запустите снова")
            return False

        print_info(f"Останавливаем контроллер (instance: {status['instance'][:8]}...)")

        # Запросить остановку
        request_id = uuid.uuid4().hex
        operator_control.request_stop(run_path, status['instance'], request_id)

        # Дождаться остановки
        import time
        for _ in range(30):  # 30 секунд таймаут
            time.sleep(1)
            if not operator_control.active(run_path):
                print_ok("Контроллер остановлен")
                break
        else:
            print_warning("Контроллер не остановился за 30 секунд")
            return False

        print_info("Запускаем контроллер с новым кодом...")

        # Создать запрос на restart через Actions
        app_root_path = run_path.parent.parent
        actions = Actions(app_root_path / 'operator-control')
        config_path = run_path / 'config.json'

        from operator_actions import revision
        payload = {
            'id': uuid.uuid4().hex,
            'action': 'restart',
            'revision': revision(str(config_path))
        }

        actions.submit(config_path, payload)
        print_ok("Команда restart отправлена")

        # Дождаться запуска
        time.sleep(3)
        for _ in range(30):
            time.sleep(1)
            if operator_control.active(run_path):
                print_ok("Контроллер запущен с новым кодом")
                return True

        print_warning("Контроллер не запустился за 30 секунд")
        return False

    except Exception as e:
        print_error(f"Ошибка перезапуска: {e}")
        import traceback
        traceback.print_exc()
        return False


def main():
    print_header("SDD Orchestrator Diagnostic & Auto-Fix")

    # Проверить опцию --restart
    auto_restart = '--restart' in sys.argv
    if auto_restart:
        sys.argv.remove('--restart')

    # 1. Найти app root
    print(f"{Colors.BOLD}1. Поиск директории приложения...{Colors.END}")
    app_root = find_app_root()

    if not app_root:
        print_error("Не удалось найти директорию приложения")
        print_info("Попробуйте указать путь вручную:")
        print_info(f"  python3 {sys.argv[0]} /path/to/run")
        return 1

    print_ok(f"Найдена: {app_root}")

    # 2. Найти последний run
    print(f"\n{Colors.BOLD}2. Поиск последнего run...{Colors.END}")

    if len(sys.argv) > 1:
        run_path = Path(sys.argv[1])
        if not run_path.exists():
            print_error(f"Указанный путь не существует: {run_path}")
            return 1
    else:
        run_path = find_latest_run(app_root)

    if not run_path:
        print_error("Не найдено ни одного run")
        return 1

    print_ok(f"Run: {run_path.name}")
    print_info(f"Путь: {run_path}")

    # 3. Проверить занятые порты
    print(f"\n{Colors.BOLD}3. Проверка портов 3000-3010...{Colors.END}")
    occupied_ports = check_ports()

    if not occupied_ports:
        print_ok("Все порты свободны")
    else:
        print_warning(f"Занято портов: {len(occupied_ports)}")
        for info in occupied_ports:
            print(f"    Порт {info['port']}: PID {', '.join(map(str, info['pids']))}")

        # Спросить пользователя
        response = input(f"\n{Colors.YELLOW}Убить эти процессы? (y/N): {Colors.END}").strip().lower()
        if response == 'y':
            killed = kill_port_processes(occupied_ports)
            print_ok(f"Убито процессов: {len(killed)}")
        else:
            print_info("Пропущено (используйте 'y' для автоматической очистки)")

    # 4. Проверить self-healing систему
    print(f"\n{Colors.BOLD}4. Self-Healing система...{Colors.END}")
    sh_status = check_self_healing(run_path)

    if sh_status['enabled']:
        print_ok("Self-Healing включен")
        print_info(f"Правил создано: {sh_status['rules_count']}")

        if sh_status['rules']:
            enabled_count = sum(1 for r in sh_status['rules'] if r['enabled'])
            print_info(f"Активных правил: {enabled_count} из {len(sh_status['rules'])}")

            print(f"\n    {Colors.BOLD}Правила:{Colors.END}")
            for rule in sh_status['rules'][:5]:
                status = "✓" if rule['enabled'] else "✗"
                print(f"      {status} {rule['type']} (conf: {rule['confidence']:.2f})")

        if 'stats' in sh_status:
            total_prevented = sum(s.get('prevented_incidents', 0) for s in sh_status['stats'].values())
            if total_prevented > 0:
                print_ok(f"Предотвращено инцидентов: {total_prevented}")

        print_info(f"Расследований проведено: {sh_status['investigations_count']}")

        if sh_status['recent_investigations']:
            print(f"\n    {Colors.BOLD}Последние расследования:{Colors.END}")
            for inv in sh_status['recent_investigations'][:3]:
                print(f"      • {inv['type']} ({inv['file']})")
    else:
        print_warning("Self-Healing не обнаружен (возможно, еще не было ошибок)")
        print_info(f"Директория rules: {'создана' if sh_status['rules_dir_exists'] else 'не создана'}")

    # 5. Проверить recovery incidents
    print(f"\n{Colors.BOLD}5. Recovery Incidents...{Colors.END}")
    recovery_status = check_recovery_incidents(run_path)

    if recovery_status['exists']:
        print_info(f"Всего инцидентов: {recovery_status['total']}")

        for status, count in recovery_status['by_status'].items():
            print(f"    {status}: {count}")

        if recovery_status['recent_exhausted']:
            print(f"\n    {Colors.BOLD}Последние exhausted (кандидаты на расследование):{Colors.END}")
            for inc in recovery_status['recent_exhausted'][:3]:
                print(f"      • {inc['cause']} в задаче {inc['task']}")
    else:
        print_ok("Нет recovery incidents")

    # 6. Проверить логи контроллера
    print(f"\n{Colors.BOLD}6. Логи контроллера...{Colors.END}")
    log_status = check_controller_logs(run_path)

    if log_status['exists']:
        if log_status['has_rule_integration']:
            print_ok("rule_integration инициализирован")
        else:
            print_warning("rule_integration НЕ найден в логах")
            print_info("Возможно, контроллер запущен со старым кодом")

        if log_status['has_investigation_manager']:
            print_ok("investigation_manager инициализирован")
        else:
            print_warning("investigation_manager НЕ найден в логах")

        if log_status['rule_applications']:
            print_ok(f"Применений правил: {len(log_status['rule_applications'])}")
            if log_status['rule_applications']:
                print(f"\n    {Colors.BOLD}Последние применения:{Colors.END}")
                for app in log_status['rule_applications'][-3:]:
                    print(f"      {app[:100]}...")

        if log_status['errors']:
            print_warning(f"Ошибки/предупреждения: {len(log_status['errors'])}")
            print(f"\n    {Colors.BOLD}Последние ошибки:{Colors.END}")
            for err in log_status['errors'][-3:]:
                print(f"      {err[:100]}...")
    else:
        print_warning("Логи контроллера не найдены")

    # 7. Проверить observers
    print(f"\n{Colors.BOLD}7. Observers...{Colors.END}")
    observer_status = check_observer_health(run_path)

    if observer_status['exists']:
        print_ok("Observer health файл найден")
        if 'health' in observer_status:
            for role, data in observer_status['health'].items():
                status = data.get('status', 'unknown')
                print(f"    {role}: {status}")
    else:
        print_info("Observer health файл не найден (observers могут быть отключены)")

    # Итоговые рекомендации
    print_header("Рекомендации")

    recommendations = []
    needs_restart = False

    if occupied_ports:
        recommendations.append("⚠ Есть занятые порты - запустите скрипт снова и выберите 'y' для очистки")

    if not sh_status['enabled']:
        recommendations.append("⚠ Self-Healing система не активна - возможно нужен перезапуск контроллера")

    if log_status.get('exists') and not log_status.get('has_rule_integration'):
        needs_restart = True
        recommendations.append("⚠ rule_integration не найден в логах - контроллер использует старый код")
        recommendations.append("  → Требуется перезапуск контроллера для применения нового кода")

    if recovery_status.get('by_status', {}).get('exhausted', 0) > 0 and sh_status['investigations_count'] == 0:
        recommendations.append("⚠ Есть exhausted incidents, но нет расследований")
        recommendations.append("  → Observer может быть отключен или не запущен")

    if not recommendations:
        print_ok("Всё выглядит хорошо!")
        print_info("Система самовосстановления работает корректно")
    else:
        for rec in recommendations:
            print(f"  {rec}")

    # Автоматический рестарт если запрошен
    if needs_restart and auto_restart:
        print(f"\n{Colors.BOLD}Автоматический перезапуск контроллера...{Colors.END}")
        if restart_controller(run_path):
            print_ok("Контроллер перезапущен с новым кодом")
            print_info("Запустите диагностику снова через 10-15 секунд для проверки")
        else:
            print_error("Не удалось перезапустить автоматически")
            print_info("Перезапустите через веб-интерфейс (кнопка 'Перезапуск')")
    elif needs_restart:
        print(f"\n{Colors.YELLOW}Для автоматического перезапуска используйте:{Colors.END}")
        print(f"  python3 {sys.argv[0]} --restart")

    print()
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print(f"\n\n{Colors.YELLOW}Прервано пользователем{Colors.END}")
        sys.exit(130)
    except Exception as e:
        print(f"\n{Colors.RED}Ошибка: {e}{Colors.END}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
