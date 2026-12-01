"""Rule Repository - persistent storage and management of learned rules.

Stores rules generated from incidents, tracks effectiveness, handles versioning,
and provides query interface for rule application.
"""

import json
import logging
import re
import threading
import time
from functools import wraps
from platform_support import FileLock
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Any


logger = logging.getLogger(__name__)
_LOCK = threading.RLock()
_HELD = threading.local()


def synchronized(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with _LOCK:
            held = getattr(_HELD, 'paths', set())
            key = str(self.rules_dir.resolve())
            if key in held:
                return method(self, *args, **kwargs)
            deadline = time.monotonic() + 10
            while True:
                lock = FileLock(self.rules_dir / 'repository.lock')
                try:
                    lock.__enter__()
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Rule repository is busy')
                    time.sleep(.02)
            _HELD.paths = held | {key}
            try:
                self._index, self._stats = self._load_index(), self._load_stats()
                return method(self, *args, **kwargs)
            finally:
                _HELD.paths = held
                lock.__exit__(None, None, None)
    return call


class RuleRepository:
    """Manages persistent storage and retrieval of learned rules."""

    def __init__(self, root: Path):
        self.root = root
        self.rules_dir = root / 'rules'
        self.rules_dir.mkdir(exist_ok=True)

        self.index_file = self.rules_dir / 'index.json'
        self.stats_file = self.rules_dir / 'stats.json'

        self._index = self._load_index()
        self._stats = self._load_stats()

    @synchronized
    def store(self, rule: Dict[str, Any]) -> bool:
        """
        Store a generated rule.

        Args:
            rule: Rule dictionary from RuleGenerator

        Returns:
            True if stored successfully, False otherwise
        """
        try:
            rule_id = rule.get('rule_id')
            if not isinstance(rule_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,200}', rule_id):
                logger.error('Cannot store rule without rule_id')
                return False

            # Check for duplicate
            if rule_id in self._index:
                logger.warning('Rule %s already exists, updating', rule_id)
                return self.update(rule_id, rule)

            # Store rule file
            rule_file = self.rules_dir / f'{rule_id}.json'
            from controller import save
            save(rule_file, rule)

            # Update index
            self._index[rule_id] = {
                'rule_type': rule.get('rule_type'),
                'action': rule.get('action'),
                'confidence': rule.get('confidence'),
                'applicable_to': rule.get('applicable_to', {}),
                'pattern': rule.get('pattern'),
                'stored_at': datetime.now().isoformat(),
                'enabled': True,
                'file': str(rule_file.name)
            }

            # Initialize stats
            self._stats[rule_id] = {
                'applied_count': 0,
                'success_count': 0,
                'failure_count': 0,
                'prevented_incidents': 0,
                'last_applied': None,
                'created_at': datetime.now().isoformat()
            }

            self._save_index()
            self._save_stats()

            logger.info('Rule stored: %s (type=%s, confidence=%.2f)',
                       rule_id, rule.get('rule_type'), rule.get('confidence', 0))

            return True

        except Exception as e:
            logger.exception('Failed to store rule %s: %s', rule.get('rule_id'), e)
            return False

    @synchronized
    def get(self, rule_id: str) -> Optional[Dict[str, Any]]:
        """
        Retrieve a specific rule by ID.

        Args:
            rule_id: Unique rule identifier

        Returns:
            Rule dictionary or None if not found
        """
        try:
            if rule_id not in self._index:
                return None

            rule_file = self.rules_dir / self._index[rule_id]['file']
            if rule_file.parent != self.rules_dir or rule_file.is_symlink():
                raise ValueError('Invalid rule file')
            if not rule_file.exists():
                logger.warning('Rule file missing: %s', rule_file)
                return None

            with open(rule_file, 'r', encoding='utf-8') as f:
                rule = json.load(f)

            # Attach runtime metadata
            rule['_meta'] = {
                'stored_at': self._index[rule_id].get('stored_at'),
                'enabled': self._index[rule_id].get('enabled', True),
                'stats': self._stats.get(rule_id, {})
            }

            return rule

        except Exception as e:
            logger.exception('Failed to load rule %s: %s', rule_id, e)
            return None

    @synchronized
    def query(self, task: Optional[str] = None,
              rule_type: Optional[str] = None,
              when: Optional[str] = None,
              enabled_only: bool = True) -> List[Dict[str, Any]]:
        """
        Query rules based on criteria.

        Args:
            task: Task name pattern (supports '*' wildcard)
            rule_type: Filter by rule type
            when: Filter by execution timing
            enabled_only: Only return enabled rules

        Returns:
            List of matching rules
        """
        matches = []

        for rule_id, meta in self._index.items():
            # Filter by enabled status
            if enabled_only and not meta.get('enabled', True):
                continue

            # Filter by rule type
            if rule_type and meta.get('rule_type') != rule_type:
                continue

            # Filter by timing
            if when:
                applicable_when = meta.get('applicable_to', {}).get('when')
                if applicable_when != when:
                    continue

            # Filter by task applicability
            if task:
                applicable_tasks = meta.get('applicable_to', {}).get('tasks', [])
                if not self._task_matches(task, applicable_tasks):
                    continue

            # Load full rule
            rule = self.get(rule_id)
            if rule:
                matches.append(rule)

        # Sort by confidence (descending)
        matches.sort(key=lambda r: r.get('confidence', 0), reverse=True)

        return matches

    @synchronized
    def update(self, rule_id: str, updated_rule: Dict[str, Any]) -> bool:
        """
        Update an existing rule.

        Args:
            rule_id: Rule to update
            updated_rule: New rule content

        Returns:
            True if updated successfully
        """
        try:
            if rule_id not in self._index:
                logger.error('Cannot update non-existent rule: %s', rule_id)
                return False

            # Store updated rule
            rule_file = self.rules_dir / self._index[rule_id]['file']
            if rule_file.parent != self.rules_dir or rule_file.is_symlink() or updated_rule.get('rule_id') != rule_id:
                raise ValueError('Invalid rule update')
            from controller import save
            save(rule_file, updated_rule)

            # Update index metadata
            self._index[rule_id].update({
                'rule_type': updated_rule.get('rule_type'),
                'action': updated_rule.get('action'),
                'confidence': updated_rule.get('confidence'),
                'applicable_to': updated_rule.get('applicable_to', {}),
                'updated_at': datetime.now().isoformat()
            })

            self._save_index()

            logger.info('Rule updated: %s', rule_id)
            return True

        except Exception as e:
            logger.exception('Failed to update rule %s: %s', rule_id, e)
            return False

    @synchronized
    def disable(self, rule_id: str, reason: str = '') -> bool:
        """
        Disable a rule without deleting it.

        Args:
            rule_id: Rule to disable
            reason: Reason for disabling

        Returns:
            True if disabled successfully
        """
        try:
            if rule_id not in self._index:
                return False

            self._index[rule_id]['enabled'] = False
            self._index[rule_id]['disabled_at'] = datetime.now().isoformat()
            self._index[rule_id]['disabled_reason'] = reason

            self._save_index()

            logger.info('Rule disabled: %s (reason: %s)', rule_id, reason)
            return True

        except Exception as e:
            logger.exception('Failed to disable rule %s: %s', rule_id, e)
            return False

    @synchronized
    def enable(self, rule_id: str) -> bool:
        """
        Re-enable a disabled rule.

        Args:
            rule_id: Rule to enable

        Returns:
            True if enabled successfully
        """
        try:
            if rule_id not in self._index:
                return False

            self._index[rule_id]['enabled'] = True
            self._index[rule_id]['re_enabled_at'] = datetime.now().isoformat()

            self._save_index()

            logger.info('Rule enabled: %s', rule_id)
            return True

        except Exception as e:
            logger.exception('Failed to enable rule %s: %s', rule_id, e)
            return False

    @synchronized
    def record_application(self, rule_id: str, success: bool,
                          prevented_incident: bool = False) -> bool:
        """
        Record that a rule was applied.

        Args:
            rule_id: Rule that was applied
            success: Whether application succeeded
            prevented_incident: Whether rule prevented an incident

        Returns:
            True if recorded successfully
        """
        try:
            if rule_id not in self._stats:
                self._stats[rule_id] = {
                    'applied_count': 0,
                    'success_count': 0,
                    'failure_count': 0,
                    'prevented_incidents': 0,
                    'created_at': datetime.now().isoformat()
                }

            stats = self._stats[rule_id]
            stats['applied_count'] += 1
            stats['last_applied'] = datetime.now().isoformat()

            if success:
                stats['success_count'] += 1
            else:
                stats['failure_count'] += 1

            if prevented_incident:
                stats['prevented_incidents'] += 1

            # Calculate effectiveness
            if stats['applied_count'] > 0:
                stats['success_rate'] = stats['success_count'] / stats['applied_count']
                stats['prevention_rate'] = stats['prevented_incidents'] / stats['applied_count']

            self._save_stats()

            logger.info('Rule application recorded: %s (success=%s, prevented=%s)',
                       rule_id, success, prevented_incident)

            # Auto-disable if consistently failing
            if stats['applied_count'] >= 5 and stats['success_rate'] < 0.3:
                self.disable(rule_id, reason='low_success_rate')
                logger.warning('Rule %s auto-disabled due to low success rate: %.2f',
                             rule_id, stats['success_rate'])

            return True

        except Exception as e:
            logger.exception('Failed to record application for %s: %s', rule_id, e)
            return False

    @synchronized
    def get_stats(self, rule_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Get statistics for rules.

        Args:
            rule_id: Specific rule ID, or None for all rules

        Returns:
            Statistics dictionary
        """
        if rule_id:
            return self._stats.get(rule_id, {})

        # Aggregate stats
        total_rules = len(self._index)
        enabled_rules = sum(1 for m in self._index.values() if m.get('enabled', True))
        total_applications = sum(s.get('applied_count', 0) for s in self._stats.values())
        total_prevented = sum(s.get('prevented_incidents', 0) for s in self._stats.values())

        return {
            'total_rules': total_rules,
            'enabled_rules': enabled_rules,
            'disabled_rules': total_rules - enabled_rules,
            'total_applications': total_applications,
            'total_prevented_incidents': total_prevented,
            'rules_by_type': self._count_by_type(),
            'top_performers': self._get_top_performers(5),
            'underperformers': self._get_underperformers(5)
        }

    @synchronized
    def export(self, output_file: Path) -> bool:
        """
        Export all rules to a single file for backup or sharing.

        Args:
            output_file: Path to export file

        Returns:
            True if exported successfully
        """
        try:
            export_data = {
                'exported_at': datetime.now().isoformat(),
                'rule_count': len(self._index),
                'rules': [],
                'stats': self._stats
            }

            for rule_id in self._index:
                rule = self.get(rule_id)
                if rule:
                    export_data['rules'].append(rule)

            with open(output_file, 'w', encoding='utf-8') as f:
                json.dump(export_data, f, indent=2, ensure_ascii=False)

            logger.info('Exported %d rules to %s', len(export_data['rules']), output_file)
            return True

        except Exception as e:
            logger.exception('Failed to export rules: %s', e)
            return False

    @synchronized
    def import_rules(self, input_file: Path, merge: bool = True) -> Dict[str, Any]:
        """
        Import rules from export file.

        Args:
            input_file: Path to import file
            merge: If True, merge with existing rules; if False, replace

        Returns:
            Import result summary
        """
        try:
            with open(input_file, 'r', encoding='utf-8') as f:
                import_data = json.load(f)

            imported = 0
            skipped = 0
            updated = 0

            for rule in import_data.get('rules', []):
                rule_id = rule.get('rule_id')
                if not rule_id:
                    skipped += 1
                    continue

                if rule_id in self._index:
                    if merge:
                        if self.update(rule_id, rule):
                            updated += 1
                        else:
                            skipped += 1
                    else:
                        skipped += 1
                else:
                    if self.store(rule):
                        imported += 1
                    else:
                        skipped += 1

            result = {
                'imported': imported,
                'updated': updated,
                'skipped': skipped,
                'total': imported + updated + skipped
            }

            logger.info('Import completed: %s', result)
            return result

        except Exception as e:
            logger.exception('Failed to import rules: %s', e)
            return {'error': str(e)}

    def _load_index(self) -> Dict[str, Any]:
        """Load rule index from disk."""
        if not self.index_file.exists():
            return {}

        try:
            with open(self.index_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            logger.warning('Failed to load index: %s', e)
            raise

    def _save_index(self):
        """Save rule index to disk."""
        from controller import save
        save(self.index_file, self._index)

    def _load_stats(self) -> Dict[str, Any]:
        """Load rule statistics from disk."""
        if not self.stats_file.exists():
            return {}

        try:
            with open(self.stats_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            logger.warning('Failed to load stats: %s', e)
            raise

    def _save_stats(self):
        """Save rule statistics to disk."""
        from controller import save
        save(self.stats_file, self._stats)

    def _task_matches(self, task: str, applicable_tasks: List[str]) -> bool:
        """Check if task matches any of the applicable task patterns."""
        for pattern in applicable_tasks:
            if pattern == '*':
                return True
            if pattern == task:
                return True
            # Could add regex or glob matching here
        return False

    def _count_by_type(self) -> Dict[str, int]:
        """Count rules by type."""
        counts = {}
        for meta in self._index.values():
            rule_type = meta.get('rule_type', 'unknown')
            counts[rule_type] = counts.get(rule_type, 0) + 1
        return counts

    def _get_top_performers(self, limit: int) -> List[Dict[str, Any]]:
        """Get top performing rules by prevention rate."""
        ranked = []
        for rule_id, stats in self._stats.items():
            if stats.get('applied_count', 0) >= 3:  # Minimum applications
                prevention_rate = stats.get('prevention_rate', 0)
                ranked.append({
                    'rule_id': rule_id,
                    'prevention_rate': prevention_rate,
                    'prevented_incidents': stats.get('prevented_incidents', 0),
                    'applied_count': stats.get('applied_count', 0)
                })

        ranked.sort(key=lambda r: r['prevention_rate'], reverse=True)
        return ranked[:limit]

    def _get_underperformers(self, limit: int) -> List[Dict[str, Any]]:
        """Get underperforming rules by success rate."""
        ranked = []
        for rule_id, stats in self._stats.items():
            if stats.get('applied_count', 0) >= 3:  # Minimum applications
                success_rate = stats.get('success_rate', 1.0)
                ranked.append({
                    'rule_id': rule_id,
                    'success_rate': success_rate,
                    'failure_count': stats.get('failure_count', 0),
                    'applied_count': stats.get('applied_count', 0)
                })

        ranked.sort(key=lambda r: r['success_rate'])
        return ranked[:limit]
