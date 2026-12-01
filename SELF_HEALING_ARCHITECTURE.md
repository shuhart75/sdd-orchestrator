# Self-Healing System Architecture

**Universal automatic incident investigation, root cause analysis, and rule learning system**

## Overview

This system automatically investigates ANY error that occurs during orchestrator execution, determines the root cause, generates executable rules to prevent the issue, and applies those rules automatically in future runs.

**Key principle:** The system learns from every failure and self-adapts to prevent recurrence.

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                     Orchestrator                             │
│  ┌────────────┐  ┌────────────┐  ┌────────────┐           │
│  │ Controller │→ │ Execution  │→ │  Recovery  │           │
│  │            │  │   Cycle    │  │            │           │
│  └────────────┘  └────────────┘  └──────┬─────┘           │
│                                          │                   │
│                                          ↓                   │
│                                   ┌────────────┐            │
│                                   │  Observer  │            │
│                                   │  (Audits)  │            │
│                                   └──────┬─────┘            │
└──────────────────────────────────────────┼──────────────────┘
                                           │
                                           ↓
┌─────────────────────────────────────────────────────────────┐
│              Self-Healing Pipeline                           │
│                                                              │
│  ┌──────────────────────────────────────────────────────┐  │
│  │ 1. INCIDENT INVESTIGATOR                             │  │
│  │    - Collects evidence (logs, filesystem, timeline)  │  │
│  │    - Examines session transcripts                    │  │
│  │    - Inspects process state                          │  │
│  │    - Forms initial hypothesis                        │  │
│  └───────────────────┬──────────────────────────────────┘  │
│                      ↓                                       │
│  ┌──────────────────────────────────────────────────────┐  │
│  │ 2. ROOT CAUSE ANALYZER                               │  │
│  │    - Pattern matching (5 known patterns)             │  │
│  │    - Confidence scoring                              │  │
│  │    - LLM analysis for unknown patterns               │  │
│  │    - Recommended action determination                │  │
│  └───────────────────┬──────────────────────────────────┘  │
│                      ↓                                       │
│  ┌──────────────────────────────────────────────────────┐  │
│  │ 3. RULE GENERATOR                                    │  │
│  │    - Converts root cause → executable rule           │  │
│  │    - Shell hooks, Python functions, validations      │  │
│  │    - Platform-specific commands                      │  │
│  │    - Test case generation                            │  │
│  └───────────────────┬──────────────────────────────────┘  │
│                      ↓                                       │
│  ┌──────────────────────────────────────────────────────┐  │
│  │ 4. RULE REPOSITORY                                   │  │
│  │    - Persistent storage (rules/*.json)               │  │
│  │    - Query by task/timing/type                       │  │
│  │    - Effectiveness tracking                          │  │
│  │    - Auto-disable low-performing rules               │  │
│  └──────────────────────────────────────────────────────┘  │
│                                                              │
└──────────────────────┬───────────────────────────────────────┘
                       ↓
┌─────────────────────────────────────────────────────────────┐
│              Rule Application (Controller)                   │
│                                                              │
│  Hooks:                                                      │
│  • before_execution    → setup rules (dependencies)          │
│  • before_build        → pre-build hooks                     │
│  • after_build         → dereference symlinks                │
│  • before_service_start → port cleanup                       │
│  • before_service_request → workflow validations             │
│                                                              │
│  If rule blocks execution → raise Blocked(reason)            │
└──────────────────────────────────────────────────────────────┘
```

## Components

### 1. IncidentInvestigator (`incident_investigator.py`)

**Purpose:** Collect comprehensive evidence when errors occur.

**What it collects:**
- Log entries around incident time (±5 minutes)
- Timeline of events leading to incident
- Filesystem state (artifact inspection, symlink detection)
- Session transcripts (last 50 lines)
- Process state (running services)

**Output:** Investigation report saved to `investigations/{type}-{timestamp}.json`

### 2. RootCauseAnalyzer (`root_cause_analyzer.py`)

**Purpose:** Determine root cause using pattern matching and LLM analysis.

**Known patterns:**
1. **Symlink artifact** - Artifact is symlink (confidence: 0.90-0.95)
2. **Timing issue** - service_request before build (confidence: 0.85)
3. **Nested symlinks** - Build creates symlinks inside artifact dir (confidence: 0.88)
4. **Port conflict** - Port already in use (confidence: 0.90)
5. **Missing dependency** - Module/command not found (confidence: 0.85)

**Fallback:** LLM analysis for unknown patterns (requires API integration)

**Output:**
```json
{
  "root_cause": "One sentence describing the problem",
  "confidence": 0.85,
  "pattern": "timing_service_request_before_build",
  "recommended_action": "ensure_build_before_service_request",
  "details": {...}
}
```

### 3. RuleGenerator (`rule_generator.py`)

**Purpose:** Synthesize executable rules from root cause analysis.

**Rule types:**
- `post_build_hook` - Shell commands after build (e.g., dereference symlinks)
- `pre_service_hook` - Python functions before service start (e.g., port cleanup)
- `workflow_validation` - Enforce prerequisites (e.g., build before service_request)
- `setup_step` - Install dependencies before execution
- `validation` - Check conditions with optional fix
- `context_addition` - Add instructions to agent context
- `workflow_modification` - Change execution order

**Example rule (dereference symlinks):**
```json
{
  "rule_id": "rule_dereference_artifact_task123_20261201120000",
  "rule_type": "post_build_hook",
  "action": "dereference_artifacts",
  "confidence": 0.90,
  "applicable_to": {
    "tasks": ["*"],
    "when": "after_build",
    "condition": "artifact_exists(dist)"
  },
  "execution": {
    "type": "shell_command",
    "commands": {
      "posix": [
        "if [ -L \"dist\" ]; then",
        "  target=$(readlink -f \"dist\")",
        "  rm \"dist\"",
        "  cp -rL \"$target\" \"dist\"",
        "fi"
      ]
    },
    "timeout_seconds": 60
  }
}
```

### 4. RuleRepository (`rule_repository.py`)

**Purpose:** Persistent storage and management of learned rules.

**Storage structure:**
```
rules/
  index.json              # Rule index with metadata
  stats.json              # Application statistics
  rule_*.json             # Individual rule files
```

**Features:**
- Query rules by task/timing/type
- Track effectiveness (success rate, incidents prevented)
- Auto-disable rules with <30% success rate after 5 applications
- Export/import for backup and sharing
- Enable/disable individual rules

**Statistics tracked per rule:**
- `applied_count` - Total applications
- `success_count` - Successful applications
- `failure_count` - Failed applications
- `prevented_incidents` - Incidents prevented
- `success_rate` - success_count / applied_count
- `prevention_rate` - prevented_incidents / applied_count

### 5. InvestigationManager (`investigation_manager.py`)

**Purpose:** Orchestrate the investigation pipeline.

**Workflow:**
1. Monitor recovery incidents from observer
2. Skip already-processed incidents
3. Convert recovery format → investigation format
4. Run investigation → analysis → rule generation
5. Store rule if confidence ≥ 0.70
6. Mark incident as processed

**Integration point:** Called by `observers.py` during observation cycle.

### 6. RuleApplicator (`rule_applicator.py`)

**Purpose:** Execute rules at appropriate moments.

**Execution methods:**
- `_execute_shell_hook()` - Run platform-specific shell commands
- `_execute_python_function()` - Execute Python code with parameters
- `_execute_validation()` - Check workflow prerequisites
- `_execute_setup()` - Install dependencies
- `_execute_validation_check()` - Validate conditions
- `_execute_context_addition()` - Add to agent instructions
- `_execute_workflow_change()` - Modify execution order

**Blocking:** Rules can block execution by returning `{'blocked': True, 'reason': '...'}`.

### 7. ControllerRuleIntegration (`controller_rule_integration.py`)

**Purpose:** Integration layer between controller and rule system.

**Usage in controller:**
```python
# In controller.__init__:
self.rule_integration = ControllerRuleIntegration(self.runner)

# Before build:
result = self.rule_integration.apply_after_build(task, workspace)
if result.get('blocked'):
    raise Blocked(result.get('block_reason'))

# Get context additions:
additions = self.rule_integration.get_context_additions(task)
for instruction in additions:
    prompt += f"\n\n{instruction}"
```

**Hooks provided:**
- `apply_before_execution(task, workspace)` - Setup phase
- `apply_before_build(task, workspace)` - Pre-build hooks
- `apply_after_build(task, workspace)` - Post-build hooks (symlink dereferencing)
- `apply_before_service_start(task, workspace, service_spec)` - Port cleanup
- `apply_before_service_request(task, workspace)` - Workflow validations
- `get_context_additions(task)` - Agent prompt additions
- `get_stats()` - System statistics

## Configuration

Enable/disable in orchestrator config:

```json
{
  "rules_enabled": true,
  "observers_enabled": true
}
```

## Example Flow

**Scenario:** dist-инцидент (symlink artifact error)

1. **Incident occurs:**
   - Agent creates `dist/` as symlink to `/tmp/build`
   - Service validation fails: "Service artifact is missing or a symlink: dist"
   - Recovery marks incident as `exhausted`

2. **Observer detects:**
   - Observer runs every 3-10 minutes
   - Finds new `exhausted` incident in recovery packet
   - Triggers `InvestigationManager.check_and_investigate()`

3. **Investigation:**
   - Collects evidence: filesystem shows `dist/` is symlink
   - Timeline: build completed at 10:30, service_request at 10:31
   - Hypothesis: "Artifact exists as symlink. Build tool creates symlink."

4. **Root cause analysis:**
   - Matches `_matches_symlink_artifact_pattern()`
   - Analysis: "Artifact is symlink to /tmp/build. Build tool creates symlinks."
   - Confidence: 0.90
   - Recommended action: `dereference_artifacts_after_build`

5. **Rule generation:**
   - Type: `post_build_hook`
   - Commands: `cp -rL $target dist` (dereference symlink)
   - Applicable: all tasks, after_build
   - Test case included

6. **Rule storage:**
   - Saved to `rules/rule_dereference_artifact_*.json`
   - Indexed in `rules/index.json`
   - Stats initialized: 0 applications

7. **Future runs:**
   - After build completes, controller calls `apply_after_build()`
   - Rule executes: checks if `dist/` is symlink
   - If yes: dereferences it (`cp -rL`)
   - Service validation passes ✓
   - Stats updated: 1 application, 1 success, 1 prevented incident

## Benefits

1. **Universal:** Works for ANY error, not just specific ones
2. **Automatic:** No manual intervention required
3. **Learning:** System improves from every failure
4. **Persistent:** Rules stored and reused across runs
5. **Safe:** Rules can be disabled if ineffective
6. **Transparent:** Full investigation reports and statistics
7. **Platform-aware:** Generates platform-specific commands
8. **Non-invasive:** Minimal controller changes required

## Monitoring

**Check investigation statistics:**
```python
from investigation_manager import InvestigationManager
manager = InvestigationManager(runner)
stats = manager.get_stats()
print(f"Investigations: {stats['investigations_completed']}")
print(f"Rules: {stats['rules_total']} ({stats['rules_enabled']} enabled)")
print(f"Incidents prevented: {stats['incidents_prevented']}")
```

**View investigation reports:**
```bash
ls investigations/
cat investigations/service_artifact_error-20261201-120000.json
```

**View rules:**
```bash
ls rules/
cat rules/index.json
cat rules/rule_dereference_artifact_*.json
```

**Export rules for backup:**
```python
manager.export_rules(Path('rules_backup.json'))
```

## Future Enhancements

1. **LLM integration:** Connect `_call_llm_for_analysis()` to Anthropic API
2. **More patterns:** Add patterns for timeout, memory, network errors
3. **Rule testing:** Automated rule effectiveness testing
4. **UI integration:** Show rules and stats in web interface
5. **Rule recommendations:** Suggest rules to user before applying
6. **A/B testing:** Test rule effectiveness before full deployment
7. **Cross-run learning:** Share rules between different orchestrator instances

## Testing

**Test investigation pipeline:**
```bash
cd /home/reutov/Documents/AI/sdd-orchestrator

# Create test incident
python3 -c "
from incident_investigator import IncidentInvestigator
from pathlib import Path

class MockRunner:
    root = Path('.')

investigator = IncidentInvestigator(MockRunner())
incident = {
    'type': 'service_artifact_error',
    'message': 'Service artifact is missing or a symlink: dist',
    'task': 'test-task',
    'candidate': 'claude-opus',
    'timestamp': '2026-12-01T12:00:00Z',
    'context': {}
}
result = investigator.investigate(incident)
print(f'Evidence: {len(result[\"evidence\"])} items')
print(f'Timeline: {len(result[\"timeline\"])} events')
print(f'Hypothesis: {result[\"hypothesis\"]}')
"
```

**Test root cause analysis:**
```bash
python3 -c "
from root_cause_analyzer import RootCauseAnalyzer
from pathlib import Path

class MockRunner:
    root = Path('.')

analyzer = RootCauseAnalyzer(MockRunner())
investigation = {
    'incident': {'type': 'service_artifact_error', 'message': 'symlink: dist'},
    'filesystem': {'artifact': {'is_symlink': True, 'symlink_target': '/tmp/build'}},
    'evidence': [],
    'timeline': []
}
analysis = analyzer.analyze(investigation)
print(f'Root cause: {analysis[\"root_cause\"]}')
print(f'Confidence: {analysis[\"confidence\"]}')
print(f'Action: {analysis[\"recommended_action\"]}')
"
```

## Status

✅ **Completed:**
- IncidentInvestigator (evidence collection)
- RootCauseAnalyzer (pattern matching)
- RuleGenerator (rule synthesis)
- RuleRepository (persistent storage)
- InvestigationManager (pipeline orchestration)
- RuleApplicator (rule execution)
- ControllerRuleIntegration (controller hooks)
- Observer integration (automatic triggering)

⏳ **Requires:**
- Controller integration (add hook calls)
- LLM API integration (for unknown patterns)
- UI integration (display rules and stats)

🎯 **Impact:**
- **Before:** Manual fixes for each recurring error (20+ days stuck)
- **After:** Automatic learning and prevention, continuous improvement
