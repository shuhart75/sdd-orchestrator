"""Incident Investigator - collects evidence when errors occur.

Investigates incidents by examining logs, filesystem, timing, and process state
to build comprehensive evidence for root cause analysis.
"""

import json
import logging
import re
import uuid
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Any


logger = logging.getLogger(__name__)


class IncidentInvestigator:
    """Investigates incidents and collects evidence."""

    def __init__(self, runner):
        self.runner = runner
        self.root = runner.root

    def investigate(self, incident: Dict[str, Any]) -> Dict[str, Any]:
        """
        Conduct investigation of an incident.

        Args:
            incident: {
                'type': str,  # e.g., 'service_artifact_error'
                'message': str,  # error message
                'task': str,  # task name
                'candidate': str,  # agent/candidate name
                'timestamp': str,  # ISO timestamp
                'context': dict  # additional context
            }

        Returns:
            {
                'incident': original incident,
                'evidence': [...],
                'timeline': [...],
                'filesystem': {...},
                'hypothesis': str
            }
        """
        logger.info('Starting investigation: incident_type=%s task=%s',
                    incident.get('type'), incident.get('task'))

        evidence = []
        timeline = []
        filesystem = {}

        try:
            # Collect evidence from different sources
            evidence.extend(self._collect_log_evidence(incident))
            timeline.extend(self._build_timeline(incident))
            filesystem = self._examine_filesystem(incident)

            # Collect session transcript if available
            transcript_evidence = self._collect_session_transcript(incident)
            if transcript_evidence:
                evidence.extend(transcript_evidence)

            # Collect process state
            process_evidence = self._collect_process_state(incident)
            if process_evidence:
                evidence.append(process_evidence)

            # Form initial hypothesis
            hypothesis = self._form_hypothesis(incident, evidence, timeline, filesystem)

            investigation = {
                'incident': incident,
                'evidence': evidence,
                'timeline': timeline,
                'filesystem': filesystem,
                'hypothesis': hypothesis,
                'investigated_at': datetime.now().isoformat(),
                'investigator_version': '1.0'
            }

            # Save investigation report
            investigation['report_path'] = str(self._save_investigation(investigation))

            logger.info('Investigation completed: evidence_count=%d timeline_events=%d',
                       len(evidence), len(timeline))

            return investigation

        except Exception as e:
            logger.exception('Investigation failed: %s', e)
            return {
                'incident': incident,
                'evidence': evidence,
                'timeline': timeline,
                'filesystem': filesystem,
                'hypothesis': f'Investigation failed: {e}',
                'error': str(e),
                'investigated_at': datetime.now().isoformat()
            }

    def _collect_log_evidence(self, incident: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Collect relevant log entries around incident time."""
        evidence = []

        try:
            log_file = self.root / 'logs' / 'controller.log'
            if not log_file.exists():
                return evidence

            # Parse incident timestamp
            incident_time = self._parse_timestamp(incident.get('timestamp'))
            if not incident_time:
                return evidence

            # Read logs around incident time (±5 minutes)
            with open(log_file, 'r', encoding='utf-8', errors='ignore') as f:
                lines = f.readlines()

            # Find relevant log entries
            error_message = incident.get('message', '')
            task = incident.get('task', '')

            for line in lines[-1000:]:  # last 1000 lines for performance
                if error_message in line or task in line:
                    evidence.append({
                        'type': 'log_entry',
                        'content': line.strip(),
                        'source': 'controller.log'
                    })

        except Exception as e:
            logger.warning('Failed to collect log evidence: %s', e)

        return evidence

    def _build_timeline(self, incident: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Build timeline of events leading to incident."""
        timeline = []

        try:
            # Add incident itself
            timeline.append({
                'timestamp': incident.get('timestamp'),
                'event': 'incident_occurred',
                'description': incident.get('message'),
                'type': incident.get('type')
            })

            # Look for related events in progress log
            progress_log = self.root / 'logs' / 'progress.log'
            if progress_log.exists():
                with open(progress_log, 'r', encoding='utf-8', errors='ignore') as f:
                    for line in f.readlines()[-500:]:
                        if incident.get('task', '') in line or incident.get('candidate', '') in line:
                            timeline.append({
                                'timestamp': self._extract_timestamp_from_line(line),
                                'event': 'progress_entry',
                                'description': line.strip(),
                                'source': 'progress.log'
                            })

            # Sort by timestamp
            timeline.sort(key=lambda x: str(x.get('timestamp') or ''))

        except Exception as e:
            logger.warning('Failed to build timeline: %s', e)

        return timeline

    def _examine_filesystem(self, incident: Dict[str, Any]) -> Dict[str, Any]:
        """Examine filesystem state related to incident."""
        filesystem = {}

        try:
            # For service artifact errors, check the artifact
            if 'artifact' in incident.get('type', ''):
                artifact_name = self._extract_artifact_name(incident.get('message', ''))
                if artifact_name:
                    filesystem['artifact'] = self._inspect_artifact(artifact_name, incident)

            # Check workspace state
            task = incident.get('task')
            candidate = incident.get('candidate')
            if task and candidate:
                workspace = self._workspace(incident)
                if workspace and workspace.exists():
                    filesystem['workspace'] = {
                        'path': str(workspace),
                        'exists': True,
                        'structure': self._scan_directory_structure(workspace, max_depth=3)
                    }

        except Exception as e:
            logger.warning('Failed to examine filesystem: %s', e)

        return filesystem

    def _inspect_artifact(self, artifact_name: str, incident: Dict[str, Any]) -> Dict[str, Any]:
        """Inspect specific artifact mentioned in error."""
        artifact_info = {
            'name': artifact_name,
            'found': False
        }

        try:
            # Find artifact in workspace
            task = incident.get('task')
            candidate = incident.get('candidate')
            if not task or not candidate:
                return artifact_info

            workspace = self._workspace(incident)
            if not workspace or not workspace.exists():
                return artifact_info

            artifact_path = workspace / artifact_name
            if not artifact_path.parent.resolve().is_relative_to(workspace.resolve()):
                raise ValueError('Artifact outside workspace')
            if artifact_path.is_symlink() or artifact_path.exists():
                artifact_info['found'] = True
                artifact_info['path'] = str(artifact_path)
                artifact_info['is_symlink'] = artifact_path.is_symlink()

                if artifact_path.is_symlink():
                    try:
                        resolved = artifact_path.resolve()
                        artifact_info['symlink_target'] = str(resolved)
                        artifact_info['symlink_broken'] = not resolved.exists()
                    except Exception as e:
                        artifact_info['symlink_error'] = str(e)

                artifact_info['is_dir'] = artifact_path.is_dir()
                artifact_info['is_file'] = artifact_path.is_file()

                if artifact_path.is_dir():
                    # Check for symlinks inside directory
                    symlinks_inside = []
                    try:
                        for item in list(artifact_path.rglob('*'))[:100]:  # limit to 100
                            if item.is_symlink():
                                symlinks_inside.append(str(item.relative_to(artifact_path)))
                    except Exception:
                        pass
                    artifact_info['contains_symlinks'] = len(symlinks_inside)
                    artifact_info['symlink_examples'] = symlinks_inside[:5]

        except Exception as e:
            artifact_info['inspection_error'] = str(e)

        return artifact_info

    def _workspace(self, incident):
        from controller import read
        paths = []
        if incident.get('context', {}).get('workspace'):
            paths.append(incident['context']['workspace'])
        for path in (self.root / 'execution-cycles').glob('**/candidate.json'):
            try:
                value = read(path)
                if value.get('task') == incident.get('task') and value.get('model') == incident.get('candidate'):
                    paths.append(value['workspace'])
            except (OSError, ValueError, KeyError):
                continue
        for path in (self.root / 'progress').glob('*.json'):
            try:
                value = read(path)
                if value.get('task') == incident.get('task') and value.get('model') == incident.get('candidate') and value.get('workspace'):
                    paths.append(value['workspace'])
            except (OSError, ValueError, KeyError):
                continue
        unique = {Path(p).resolve() for p in paths if Path(p).is_absolute()
                  and Path(p).resolve().is_relative_to((self.root / 'workers').resolve())}
        return next(iter(unique)) if len(unique) == 1 else None

    def _scan_directory_structure(self, path: Path, max_depth: int = 3) -> Dict[str, Any]:
        """Scan directory structure up to max_depth."""
        try:
            items = []
            for item in list(path.iterdir())[:50]:  # limit to 50 items
                items.append({
                    'name': item.name,
                    'type': 'dir' if item.is_dir() else 'file',
                    'is_symlink': item.is_symlink()
                })
            return {'items': items, 'count': len(items)}
        except Exception:
            return {'error': 'failed to scan'}

    def _collect_session_transcript(self, incident: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Collect LLM session transcript if available."""
        evidence = []

        try:
            # Find session transcript
            task = incident.get('task')
            candidate = incident.get('candidate')
            if not task or not candidate:
                return evidence

            # Look for session files
            sessions_dir = self.root / 'sessions'
            if sessions_dir.exists():
                session_files = list(sessions_dir.glob(f'*{task}*{candidate}*.jsonl'))
                for session_file in session_files[:1]:  # only most recent
                    # Read last 50 lines
                    with open(session_file, 'r', encoding='utf-8') as f:
                        lines = f.readlines()[-50:]

                    evidence.append({
                        'type': 'session_transcript',
                        'source': session_file.name,
                        'last_entries': len(lines),
                        'content': ''.join(lines[-10:])  # last 10 entries
                    })

        except Exception as e:
            logger.warning('Failed to collect session transcript: %s', e)

        return evidence

    def _collect_process_state(self, incident: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Collect process state at incident time."""
        try:
            from service_inventory import inspect_services
            inventory = inspect_services()

            return {
                'type': 'process_state',
                'services': inventory.get('services', []),
                'complete': inventory.get('complete', False)
            }
        except Exception as e:
            logger.warning('Failed to collect process state: %s', e)
            return None

    def _form_hypothesis(self, incident: Dict[str, Any], evidence: List[Dict],
                        timeline: List[Dict], filesystem: Dict) -> str:
        """Form initial hypothesis about root cause."""

        # Simple pattern-based hypothesis formation
        incident_type = incident.get('type', '')
        message = incident.get('message', '')

        if 'artifact' in incident_type and 'missing or a symlink' in message:
            # Check filesystem evidence
            artifact = filesystem.get('artifact', {})
            if artifact.get('is_symlink'):
                return 'Artifact exists as symlink. Build tool likely creates symlink. Need dereferencing.'
            elif not artifact.get('found'):
                return 'Artifact not found in workspace. service_request likely called before build completed.'
            elif artifact.get('contains_symlinks', 0) > 0:
                return 'Artifact directory contains symlinks. Build output includes symlinked files.'
            else:
                return 'Artifact exists as real file/directory. Error may be from cached validation or timing issue.'

        return f'Unknown root cause for incident type: {incident_type}'

    def _parse_timestamp(self, timestamp_str: Optional[str]) -> Optional[datetime]:
        """Parse ISO timestamp string."""
        if not timestamp_str:
            return None
        try:
            return datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
        except Exception:
            return None

    def _extract_timestamp_from_line(self, line: str) -> str:
        """Extract timestamp from log line."""
        # Simple extraction - customize based on log format
        parts = line.split(' ', 2)
        if len(parts) >= 2:
            return f'{parts[0]} {parts[1]}'
        return ''

    def _extract_artifact_name(self, message: str) -> Optional[str]:
        """Extract artifact name from error message."""
        match = re.search(r'(?:symlink|missing|invalid symlink|workspace):\s*([^\s]+)', message)
        if match:
            from controller import relative
            try:
                return relative(match.group(1))
            except RuntimeError:
                return None
        return None

    def _save_investigation(self, investigation: Dict[str, Any]):
        """Save investigation report to disk."""
        from controller import save
        report_path = self.root / 'investigations' / ('incident-' + uuid.uuid4().hex + '.json')
        save(report_path, investigation)
        return report_path
