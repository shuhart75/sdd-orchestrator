"""Route independent external findings without spending implementation retries.

An operator decision can defer work, never prove that a requirement passed.
Existing answers are referenced, not guessed from prose or asked again.
"""
import copy
import operator_questions as questions

INSTRUCTIONS = '''
EXTERNAL_ACCEPTANCE_GAPS: changes means actionable implementation defects; blocked means
only external dependencies, analyst decisions or manual verification remain. Never send an
already deferred analyst decision back as a code repair or silently count it as satisfied.
For blocked return findings:[] and list every external condition in acceptance_blockers:
{"kind":"analyst-decision|manual-check|external-dependency",
"requirements":["REQ-id"],"next_step":"specific missing input or verification, in Russian",
"answer_refs":[{"id":"existing operator answer id","quote":"exact answer excerpt"}]}.
Use answer_refs only when a recorded answer already explains why this obligation remains open.
Do not ask that same decision again. A previous decision to do a manual check is not its
result. Respect explicit deferrals; do not re-request a deferred decision.
For an outstanding browser scenario already listed in Task.browser_checks, cite its
existing_check_id instead of returning a new question or manual_check. First inspect the saved
scenario report and captured evidence for the same build. If they establish the outcome, use them
in coverage. If only technical evidence is missing, identify the exact missing step for the
executor. Ask for a human result only when a current access limitation or an explicit decision
for operator control still requires it. An earlier fallback caused by missing browser tools
does not itself require the operator to repeat an automated pass.
When no answer applies use answer_refs:[] and include
question (a concrete Russian question), unless reusing an existing_check_id.
For a new manual-check also include manual_check with
url, artifact, preconditions, requirements and steps:[{action,expected}]; use actual known
stand URL/build and observable steps, never invent them. If those are unknown ask for the
missing external information as external-dependency. Missing machine tests are not manual
checks. Do not classify implementation defects as external merely to avoid fixing them.
If both code defects and external gaps remain, return changes with only actionable code
defects in findings, retain external gaps in coverage, and re-evaluate them after repairs.
A pass still requires every mandatory proof; deferred/unknown never becomes pass.
'''


def answers(root, task):
    return questions.replies(root, None if task['id'] == 'integration' else task['id'])


def validate(root, task, report):
    from controller import RetryableSessionError
    if report.get('verdict') != 'blocked':
        if report.get('acceptance_blockers'):
            raise RetryableSessionError('External acceptance blockers require verdict=blocked')
        return []
    items = report.get('acceptance_blockers')
    saved = {a['id']: a for a in answers(root, task)}
    findings = report['findings']
    try:
        if not isinstance(items, list) or not items or (findings and len(items) != len(findings)):
            raise ValueError('blocked needs explicit acceptance_blockers; preserve all gaps')
        seen = set()
        for item in items:
            if not isinstance(item, dict):
                raise ValueError('Acceptance blocker must be an object')
            if findings or 'finding_index' in item:
                index = item.get('finding_index')
                if (type(index) is not int or index not in range(len(findings) or len(items))
                        or index in seen):
                    raise ValueError('Acceptance blocker needs a unique finding_index')
                seen.add(index)
            if item.get('kind') not in ('analyst-decision', 'manual-check', 'external-dependency'):
                raise ValueError('Unknown acceptance blocker kind')
            reqs = item.get('requirements')
            if (not isinstance(reqs, list) or not reqs or any(not isinstance(r, str)
                    or r not in task['requirements'] for r in reqs)):
                raise ValueError('Acceptance blocker must name assigned requirements')
            if (not isinstance(item.get('next_step'), str) or not item['next_step'].strip()
                    or len(item['next_step']) > 4000):
                raise ValueError('Acceptance blocker needs a concrete next_step')
            refs = item.get('answer_refs')
            if not isinstance(refs, list):
                raise ValueError('Acceptance blocker needs answer_refs, possibly empty')
            for ref in refs:
                if not isinstance(ref, dict) or not isinstance(ref.get('id'), str) or ref['id'] not in saved:
                    raise ValueError('Acceptance blocker references an unknown operator answer')
                quote = ref.get('quote')
                answer = saved[ref['id']]['answer']
                if (not isinstance(quote, str) or not quote.strip() or not any(
                        quote in answer.get(k, '') for k in ('text', 'explanation'))):
                    raise ValueError('Acceptance blocker quote does not match the recorded answer')
            if 'existing_check_id' in item:
                key = item['existing_check_id']
                if (item['kind'] != 'manual-check' or not isinstance(key, str)
                        or 'question' in item or 'manual_check' in item):
                    raise ValueError('Use existing_check_id alone to identify an existing manual-check')
                existing = next((q for q in questions.questions(root)
                    if q['id'] == key and not (q['answer'] or q['resolved'])
                    and task['id'] in ('integration', q['task'])), {})
                verification = existing.get('automation', {}).get('verification', {})
                check = existing.get('manual_check') or verification.get('check')
                if not check or set(check['requirements']) != set(reqs):
                    raise ValueError('existing_check_id must name an open check for these requirements')
                continue
            if not refs or (item['kind'] == 'manual-check' and item.get('manual_check')):
                if (not isinstance(item.get('question'), str) or not item['question'].strip()
                        or len(item['question']) > 16000):
                    raise ValueError('Unanswered acceptance blocker needs a concrete question')
                if item['kind'] == 'manual-check':
                    check = questions.validate_manual_check(item.get('manual_check'))
                    if not check or set(check['requirements']) != set(reqs):
                        raise ValueError('Manual acceptance blocker needs matching reproducible manual_check')
    except (ValueError, TypeError, KeyError) as exc:
        raise RetryableSessionError(str(exc)) from exc
    return copy.deepcopy(items)


def park(root, task, value, report, items):
    keys = []
    for item in items:
        if 'existing_check_id' in item:
            keys.append(item['existing_check_id'])
            continue
        if item['answer_refs'] and not (item['kind'] == 'manual-check' and item.get('manual_check')):
            continue
        # Same question is shared; distinct inputs for one requirement stay distinct.
        identity = {'kind': item['kind'], 'requirements': sorted(item['requirements']),
                    'question': ' '.join(item['question'].casefold().split())}
        details = item['next_step']
        if report['findings']:
            details = report['findings'][item['finding_index']] + '\n' + details
        keys.append(questions.request(root, task['id'], 'acceptance-' + questions.fingerprint(identity)[:16],
            item['question'], details=details,
            model=value['model'], manual_check=item.get('manual_check')))
    value['acceptance_wait'] = {'items': items, 'question_ids': keys,
        'answers_sha256': questions.fingerprint(answers(root, task)),
        'findings': copy.deepcopy(report['findings'])}
    value.update(status='external-blocker', stage='review')
    return summary(value)


def summary(value):
    wait = value.get('acceptance_wait', {})
    return 'Ожидается итоговая проверка или внешнее решение: ' + '; '.join(
        ', '.join(item['requirements']) + ': ' + item['next_step'] for item in wait.get('items', []))


def refresh(root, task, value):
    # Older controllers moved the whole mixed wait to history when delegating
    # a browser check. Restore the independent external part without inventing
    # an answer or reviving a wait superseded by a later accepted review.
    if not value.get('acceptance_wait') and value.get('stage') == 'execute':
        for previous in reversed(value.get('acceptance_wait_history', [])):
            if (previous.get('answers_sha256') == questions.fingerprint(answers(root, task))
                    and any(item.get('kind') != 'manual-check' for item in previous.get('items', []))
                    and value.get('review', {}).get('verdict') == 'blocked'):
                value['acceptance_wait'] = copy.deepcopy(previous)
                return True
    wait = value.get('acceptance_wait')
    if not wait:
        return False
    changed = wait['answers_sha256'] != questions.fingerprint(answers(root, task))
    # Technical work may proceed alongside an independent external obligation.
    # A stage change is not an answer and must not erase that obligation.
    if changed:
        value.setdefault('acceptance_wait_history', []).append(value.pop('acceptance_wait'))
        if value.get('status') == 'external-blocker':
            value['status'] = 'pending'
        value.pop('recovered_review', None)
        return True
    return False


def pending(root, candidates):
    keys = {key for _, v in candidates for key in v.get('acceptance_wait', {}).get('question_ids', [])}
    return [q['id'] for q in questions.questions(root, pending_only=True) if q['id'] in keys]
