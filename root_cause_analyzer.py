"""Root Cause Analyzer - determines root cause from investigation evidence.

Uses pattern matching for known issues and LLM analysis for unknown patterns.
"""

import json
import logging
import re
from typing import Dict, List, Optional, Any


logger = logging.getLogger(__name__)


class RootCauseAnalyzer:
    """Analyzes investigation evidence to determine root cause."""

    def __init__(self, runner):
        self.runner = runner
        self.patterns = self._load_patterns()

    def analyze(self, investigation: Dict[str, Any]) -> Dict[str, Any]:
        """
        Analyze investigation evidence and determine root cause.

        Args:
            investigation: Investigation result from IncidentInvestigator

        Returns:
            {
                'root_cause': str,
                'confidence': float (0-1),
                'pattern': str or None,
                'evidence_used': [...],
                'llm_analysis': str or None,
                'recommended_action': str
            }
        """
        logger.info('Analyzing root cause for incident: %s',
                   investigation['incident'].get('type'))

        try:
            # Try pattern matching first
            pattern_result = self._try_pattern_matching(investigation)
            if pattern_result and pattern_result['confidence'] >= 0.7:
                logger.info('Root cause determined by pattern: %s (confidence: %.2f)',
                           pattern_result['pattern'], pattern_result['confidence'])
                return pattern_result

            # Fallback to LLM analysis
            llm_result = self._llm_analysis(investigation)
            if llm_result:
                logger.info('Root cause determined by LLM analysis (confidence: %.2f)',
                           llm_result['confidence'])
                return llm_result

            # If both fail, return low-confidence result
            return {
                'root_cause': 'Unknown - insufficient evidence',
                'confidence': 0.2,
                'pattern': None,
                'evidence_used': [],
                'llm_analysis': None,
                'recommended_action': 'manual_investigation_required'
            }

        except Exception as e:
            logger.exception('Root cause analysis failed: %s', e)
            return {
                'root_cause': f'Analysis failed: {e}',
                'confidence': 0.0,
                'pattern': None,
                'error': str(e),
                'recommended_action': 'retry_analysis'
            }

    def _try_pattern_matching(self, investigation: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Try to match against known patterns."""

        incident = investigation['incident']
        evidence = investigation.get('evidence', [])
        filesystem = investigation.get('filesystem', {})
        timeline = investigation.get('timeline', [])

        # Pattern: service artifact symlink
        if self._matches_symlink_artifact_pattern(incident, filesystem):
            return self._analyze_symlink_artifact(incident, filesystem, evidence)

        # Pattern: service request before build
        if self._matches_timing_pattern(incident, timeline):
            return self._analyze_timing_issue(incident, timeline, evidence)

        # Pattern: build tool creates symlink
        if self._matches_build_symlink_pattern(incident, filesystem, evidence):
            return self._analyze_build_symlink(incident, filesystem, evidence)

        # Pattern: port conflict
        if self._matches_port_conflict_pattern(incident, evidence):
            return self._analyze_port_conflict(incident, evidence)

        # Pattern: missing dependency
        if self._matches_missing_dependency_pattern(incident, evidence):
            return self._analyze_missing_dependency(incident, evidence)

        return None

    def _matches_symlink_artifact_pattern(self, incident: Dict, filesystem: Dict) -> bool:
        """Check if incident matches symlink artifact pattern."""
        message = incident.get('message', '').lower()
        artifact = filesystem.get('artifact', {})

        return ('symlink' in message and
                artifact.get('is_symlink', False))

    def _analyze_symlink_artifact(self, incident: Dict, filesystem: Dict,
                                  evidence: List) -> Dict[str, Any]:
        """Analyze symlink artifact issue."""
        artifact = filesystem.get('artifact', {})

        is_broken = artifact.get('symlink_broken', False)
        target = artifact.get('symlink_target', 'unknown')

        if is_broken:
            root_cause = f"Artifact is broken symlink (target: {target})"
            action = "fix_symlink_target"
            confidence = 0.95
        else:
            root_cause = f"Artifact is symlink to {target}. Build tool creates symlinks."
            action = "dereference_artifacts_after_build"
            confidence = 0.90

        return {
            'root_cause': root_cause,
            'confidence': confidence,
            'pattern': 'symlink_artifact',
            'evidence_used': [filesystem],
            'recommended_action': action,
            'details': {
                'artifact_name': artifact.get('name'),
                'symlink_target': target,
                'is_broken': is_broken
            }
        }

    def _matches_timing_pattern(self, incident: Dict, timeline: List) -> bool:
        """Check if incident matches timing pattern (service_request before build)."""
        message = incident.get('message', '').lower()

        if 'missing' not in message and 'not found' not in message:
            return False

        # Look for service_request before build in timeline
        service_request_time = None
        build_time = None

        for event in timeline:
            desc = event.get('description', '').lower()
            if 'service_request' in desc or 'service request' in desc:
                service_request_time = event.get('timestamp')
            if 'build' in desc or 'npm run build' in desc or 'compile' in desc:
                build_time = event.get('timestamp')

        return (service_request_time and build_time and
                service_request_time < build_time)

    def _analyze_timing_issue(self, incident: Dict, timeline: List,
                              evidence: List) -> Dict[str, Any]:
        """Analyze timing issue (service_request before build)."""

        return {
            'root_cause': 'service_request called before build completed. Artifact does not exist yet.',
            'confidence': 0.85,
            'pattern': 'timing_service_request_before_build',
            'evidence_used': [{'timeline': timeline}],
            'recommended_action': 'ensure_build_before_service_request',
            'details': {
                'issue': 'Agent requests service before building artifacts',
                'fix': 'Add workflow rule: build artifacts → then service_request'
            }
        }

    def _matches_build_symlink_pattern(self, incident: Dict, filesystem: Dict,
                                       evidence: List) -> bool:
        """Check if build tool creates symlinks."""
        artifact = filesystem.get('artifact', {})
        contains_symlinks = artifact.get('contains_symlinks', 0)

        # Check if artifact directory exists but contains symlinks
        return (artifact.get('found', False) and
                not artifact.get('is_symlink', False) and
                contains_symlinks > 0)

    def _analyze_build_symlink(self, incident: Dict, filesystem: Dict,
                               evidence: List) -> Dict[str, Any]:
        """Analyze build tool creating symlinks inside artifact directory."""
        artifact = filesystem.get('artifact', {})
        symlink_count = artifact.get('contains_symlinks', 0)
        examples = artifact.get('symlink_examples', [])

        return {
            'root_cause': f'Build output contains {symlink_count} symlinks. Build tool optimization.',
            'confidence': 0.88,
            'pattern': 'build_creates_nested_symlinks',
            'evidence_used': [filesystem],
            'recommended_action': 'dereference_nested_symlinks_after_build',
            'details': {
                'symlink_count': symlink_count,
                'examples': examples,
                'fix': 'Copy artifact with symlinks=False or use cp -rL'
            }
        }

    def _matches_port_conflict_pattern(self, incident: Dict, evidence: List) -> bool:
        """Check if incident is port conflict."""
        message = incident.get('message', '').lower()
        return 'port' in message and ('occupied' in message or 'in use' in message)

    def _analyze_port_conflict(self, incident: Dict, evidence: List) -> Dict[str, Any]:
        """Analyze port conflict."""
        message = incident.get('message', '')

        # Try to extract port number
        port_match = re.search(r'port\s+(\d+)', message, re.IGNORECASE)
        port = port_match.group(1) if port_match else 'unknown'

        return {
            'root_cause': f'Port {port} already in use. Stale process or concurrent service.',
            'confidence': 0.90,
            'pattern': 'port_conflict',
            'evidence_used': evidence,
            'recommended_action': 'kill_process_on_port',
            'details': {
                'port': port,
                'fix': 'Automatically kill stale processes on required ports'
            }
        }

    def _matches_missing_dependency_pattern(self, incident: Dict, evidence: List) -> bool:
        """Check if incident is missing dependency."""
        message = incident.get('message', '').lower()
        keywords = ['cannot find module', 'modulenotfounderror', 'importerror',
                   'command not found', 'no such file']
        return any(kw in message for kw in keywords)

    def _analyze_missing_dependency(self, incident: Dict, evidence: List) -> Dict[str, Any]:
        """Analyze missing dependency."""
        message = incident.get('message', '')

        # Try to extract module/command name
        module_match = re.search(r"(?:module|command|file)\s+'?([^'\"]+)'?", message, re.IGNORECASE)
        missing_item = module_match.group(1) if module_match else 'unknown'

        return {
            'root_cause': f'Missing dependency: {missing_item}',
            'confidence': 0.85,
            'pattern': 'missing_dependency',
            'evidence_used': evidence,
            'recommended_action': 'install_dependency',
            'details': {
                'missing': missing_item,
                'fix': 'Add installation step or verify environment setup'
            }
        }

    def _llm_analysis(self, investigation: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Use LLM to analyze unknown patterns."""
        try:
            # Prepare analysis prompt
            prompt = self._prepare_analysis_prompt(investigation)

            # Call LLM via runner's model
            analysis = self._call_llm_for_analysis(prompt)

            if not analysis:
                return None

            # Parse LLM response
            return self._parse_llm_analysis(analysis)

        except Exception as e:
            logger.exception('LLM analysis failed: %s', e)
            return None

    def _prepare_analysis_prompt(self, investigation: Dict[str, Any]) -> str:
        """Prepare prompt for LLM analysis."""
        incident = investigation['incident']
        evidence = investigation.get('evidence', [])
        filesystem = investigation.get('filesystem', {})
        timeline = investigation.get('timeline', [])
        hypothesis = investigation.get('hypothesis', '')

        prompt = f"""Analyze this incident and determine the root cause.

INCIDENT:
Type: {incident.get('type')}
Message: {incident.get('message')}
Task: {incident.get('task')}
Candidate: {incident.get('candidate')}

INITIAL HYPOTHESIS:
{hypothesis}

FILESYSTEM STATE:
{json.dumps(filesystem, indent=2)}

TIMELINE ({len(timeline)} events):
{self._format_timeline_for_prompt(timeline[-10:])}

EVIDENCE ({len(evidence)} items):
{self._format_evidence_for_prompt(evidence[:5])}

Analyze and provide:
1. ROOT_CAUSE: One sentence describing the fundamental problem
2. CONFIDENCE: 0.0-1.0 score
3. RECOMMENDED_ACTION: One of [add_context_rule, change_workflow, add_validation, install_dependency, fix_configuration]
4. DETAILS: Specific actionable information

Format response as JSON:
{{"root_cause": "...", "confidence": 0.X, "recommended_action": "...", "details": {{...}}}}
"""
        return prompt

    def _format_timeline_for_prompt(self, timeline: List[Dict]) -> str:
        """Format timeline for prompt."""
        lines = []
        for event in timeline[-10:]:
            lines.append(f"{event.get('timestamp', 'unknown')}: {event.get('description', '')[:100]}")
        return '\n'.join(lines) if lines else 'No timeline data'

    def _format_evidence_for_prompt(self, evidence: List[Dict]) -> str:
        """Format evidence for prompt."""
        lines = []
        for item in evidence[:5]:
            etype = item.get('type', 'unknown')
            content = str(item.get('content', ''))[:200]
            lines.append(f"- {etype}: {content}")
        return '\n'.join(lines) if lines else 'No evidence data'

    def _call_llm_for_analysis(self, prompt: str) -> Optional[str]:
        """Call LLM for analysis."""
        try:
            # Reuse the observer's isolated, tool-free CLI profile. Never add
            # an external API dependency or run an unrestricted model session.
            session = getattr(self.runner, 'incident_analysis_session', None)
            if session is None:
                logger.info('Isolated analysis session unavailable; preserving unknown cause')
                return None
            result = session(prompt)
            if not result.get('ok') or result.get('tool_calls'):
                return None
            return result.get('text')

        except Exception as e:
            logger.exception('LLM call failed: %s', e)
            return None

    def _parse_llm_analysis(self, analysis: str) -> Dict[str, Any]:
        """Parse LLM analysis response."""
        try:
            # Try to parse as JSON
            result = json.loads(analysis)
            confidence = float(result.get('confidence', 0))
            if not 0 <= confidence <= 1 or not isinstance(result.get('details', {}), dict):
                raise ValueError('Invalid analysis confidence/details')

            return {
                'root_cause': result.get('root_cause', 'Unknown'),
                # A model hypothesis is not authority for automatic mutation.
                'confidence': min(confidence, .69),
                'pattern': 'llm_analyzed',
                'evidence_used': [],
                'llm_analysis': analysis,
                'recommended_action': result.get('recommended_action', 'manual_review'),
                'details': result.get('details', {})
            }

        except Exception as e:
            logger.warning('Failed to parse LLM analysis: %s', e)
            return None

    def _load_patterns(self) -> Dict[str, Any]:
        """Load known patterns from configuration."""
        # Patterns can be extended via configuration file
        return {
            'symlink_artifact': {
                'keywords': ['symlink', 'artifact'],
                'confidence': 0.90
            },
            'timing_issue': {
                'keywords': ['missing', 'not found', 'before'],
                'confidence': 0.85
            },
            'port_conflict': {
                'keywords': ['port', 'occupied', 'in use'],
                'confidence': 0.90
            }
        }
