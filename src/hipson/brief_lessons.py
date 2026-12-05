"""Pilot: learn one fixed builder instruction from completed, independently reviewed flow tasks.

Off unless a flow spec carries a `lesson`. Ledger text never reaches a brief: evidence can only select an entry of
LESSONS, a lead has to approve it, and no query here reads finding titles, details, worker reports or logs.
See docs/LESSON_PILOT.md.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from hipson import ledger

# The controlled vocabulary: a lead labels a finding's cause with one of these keys, and only these texts can be
# added to a brief.
LESSONS = {
    'edge-cases': (
        'Visible checks can miss edge cases. Before you report completion, list the inputs the objective implies but '
        'the checks do not cover (empty, surrounding whitespace, missing or repeated separators), decide from the '
        'objective how each must behave, and run them.'),
}
CAUSE_EVENT = 'cause'  # hipson task event --type cause --summary edge-cases --ref F-0001, by the task's lead.
EVALUATION = 'evaluation'
MIN_TASKS = 3
MIN_RATE = 0.5
MAX_AGE = timedelta(days=90)
MIN_CASES = 3
RUN_FIELDS = {'case', 'objective', 'config', 'lesson_in_brief', 'correct', 'repairs'}
MIN_IMPROVED = 2  # One case with one repair less is noise.


class LessonError(ValueError):
    """A lesson may not be applied; the reason is the message."""


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode('ascii')).hexdigest()


def objective_key(objective: str) -> str:
    """Identity of a piece of work, so that a case used for discovery cannot also judge the lesson."""
    return digest(' '.join(objective.casefold().split()))


def matches(lesson_scope: Sequence[str], builder_scope: Sequence[str]) -> bool:
    """Every path the builder may write lies inside the scope the evidence came from."""
    return bool(builder_scope) and all(
        any(PurePosixPath(path).is_relative_to(PurePosixPath(allowed)) for allowed in lesson_scope)
        for path in builder_scope)


def brief_lines(spec: dict[str, Any]) -> list[str]:
    lesson = spec.get('lesson')
    if lesson is None or not matches(lesson['scope'], spec['builder']['scope']):
        return []
    return [f"Lesson ({lesson['id']}): {LESSONS[lesson['id']]}"]


def audit(spec: dict[str, Any]) -> str:
    """Recorded when the flow starts, so a task that carried a lesson never counts as baseline evidence."""
    return f" lesson={spec['lesson']['id']} approval={spec['lesson']['approval']}" if 'lesson' in spec else ''


def _task_evidence(store: ledger.Ledger, task: str, lead: str) -> dict[str, Any] | None:
    """What one accepted task shows: its scope, when it closed, and review findings its passing checks missed."""
    rows = store.connection.execute(
        """SELECT seq, actor, type, refs, timestamp,
                  CASE WHEN type IN ('lead_verified', ?) OR (type = 'flow' AND summary LIKE 'started %')
                            THEN summary ELSE '' END AS summary
           FROM events WHERE task = ? ORDER BY seq""", (CAUSE_EVENT, task)).fetchall()
    events = [{**dict(row), 'refs': json.loads(row['refs'])} for row in rows]
    if any(item['type'].endswith('_override') or (item['type'] == 'flow' and ' lesson=' in item['summary'])
           for item in events):
        return None  # A bypassed gate is not evidence, and a task that had a lesson is not baseline behaviour.
    roles = {row['id']: row for row in store.connection.execute(
        'SELECT id, role, scope FROM assignments WHERE task = ?', (task,))}
    ended = {ref: item['seq'] for item in events if item['type'] in ('finished', 'reaped')
             for ref in item['refs'][:1]}
    assigned = {ref: item['seq'] for item in events if item['type'] == 'assigned' for ref in item['refs'][:1]}
    builders = [name for name, row in roles.items() if row['role'] == 'builder']
    closed = [item['timestamp'] for item in events if item['type'] == 'status']
    if not builders or not closed:
        return None
    escaped: list[str] = []
    for row in store.connection.execute(
            """SELECT id, source_assignment, resolved_by_assignment FROM findings
               WHERE task = ? AND severity IN ('blocking', 'major') AND status = 'fixed' ORDER BY id""", (task,)):
        source, fixer = row['source_assignment'], row['resolved_by_assignment']
        if source not in assigned or roles[source]['role'] != 'reviewer' or fixer not in builders:
            continue
        before = [item for item in events if item['seq'] < assigned[source]]
        built = max((ended[name] for name in builders if ended.get(name, assigned[source]) < assigned[source]), default=0)
        checks = [item for item in before if item['type'] == 'lead_verified' and item['seq'] > built]
        if built and checks and ': exit=0;' in checks[-1]['summary']:
            escaped.append(row['id'])
    # Only the lead's labels, and only once no worker of the task could still have written them.
    causes: dict[str, set[str]] = {}
    for item in events:
        if item['type'] == CAUSE_EVENT and item['actor'] == lead and item['seq'] > max(ended.values(), default=0):
            for ref in item['refs']:
                causes.setdefault(ref, set()).add(item['summary'])
    labels = {next(iter(causes[name])) for name in escaped if len(causes.get(name, ())) == 1}
    return {'scope': sorted({path for name in builders for path in json.loads(roles[name]['scope'])}),
            'closed': datetime.fromisoformat(closed[-1].replace('Z', '+00:00')), 'escaped': escaped,
            'labeled': bool(labels), 'labels': labels & set(LESSONS)}


def propose(store: ledger.Ledger, project: str | Path, *, now: datetime) -> dict[str, Any]:
    """One candidate lesson for one project, or an explicit abstention with the counts behind it. Read-only."""
    root = str(Path(project).expanduser().resolve())
    groups: dict[tuple[str, ...], list[tuple[str, str, dict[str, Any]]]] = {}
    counts = {'reviewed_tasks': 0, 'stale': 0, 'excluded': 0, 'escaped_review': 0, 'unlabeled': 0}
    for row in store.connection.execute(
            """SELECT id, lead, objective FROM tasks
               WHERE project = ? AND status = 'done' AND review_policy = 'required' ORDER BY id""", (root,)).fetchall():
        evidence = _task_evidence(store, row['id'], row['lead'])
        if evidence is None:
            counts['excluded'] += 1
        elif now - evidence['closed'] > MAX_AGE:
            counts['stale'] += 1
        else:
            counts['reviewed_tasks'] += 1
            counts['escaped_review'] += bool(evidence['escaped'])
            counts['unlabeled'] += bool(evidence['escaped'] and not evidence['labeled'])
            groups.setdefault(tuple(evidence['scope']), []).append((row['id'], objective_key(row['objective']), evidence))
    observed = []
    for scope, tasks in sorted(groups.items()):
        comparable = len({key for _, key, _ in tasks})
        for lesson in LESSONS:
            # Distinct tasks: several findings, or the same work repeated, are one observation.
            hits = len({key for _, key, evidence in tasks if lesson in evidence['labels']})
            observed.append((hits >= MIN_TASKS and hits / comparable >= MIN_RATE, hits, comparable, lesson, scope))
    qualifies, hits, comparable, lesson, scope = max(observed, default=(False, 0, 0, '', ()))
    if not qualifies:
        return {'status': 'abstained', 'counts': counts, 'reason': (
            f'a labeled cause affected at most {hits} of {comparable} comparable tasks; at least {MIN_TASKS} tasks '
            f'and {MIN_RATE:.0%} are needed')}
    return {'status': 'candidate', 'lesson': lesson, 'instruction': LESSONS[lesson], 'scope': list(scope),
            'project_sha256': digest(root), 'counts': counts,
            'provenance': {'affected': hits, 'comparable': comparable,
                           'tasks': [name for name, _, evidence in groups[scope] if lesson in evidence['labels']],
                           'findings': [item for _, _, evidence in groups[scope] if lesson in evidence['labels']
                                        for item in evidence['escaped']]},
            'discovery': sorted({key for tasks in groups.values() for _, key, _ in tasks})}


def decide(candidate: dict[str, Any], runs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Compare paired runs of separate cases. Correctness first, then strictly fewer repair rounds."""
    if candidate['status'] != 'candidate':
        return {'decision': 'abstained', 'reasons': [candidate['reason']]}
    arms: dict[str, dict[str, dict[str, Any]]] = {'baseline': {}, 'candidate': {}}
    if any(run.get('arm') not in arms or not RUN_FIELDS <= run.keys() for run in runs):
        return {'decision': 'abstained', 'reasons': ['a run record is incomplete']}
    problems = []
    for run in runs:
        if run['case'] in arms[run['arm']]:
            problems.append(f"{run['case']}: more than one {run['arm']} run")
        arms[run['arm']][run['case']] = run
        if run['objective'] in candidate['discovery']:
            problems.append(f"{run['case']}: also a discovery case")
        if run['lesson_in_brief'] != (run['arm'] == 'candidate'):
            problems.append(f"{run['case']}: the {run['arm']} brief does not match its arm")
    before, after = arms['baseline'], arms['candidate']
    if set(before) != set(after):
        problems.append('cases without both arms: ' + ', '.join(sorted(set(before) ^ set(after))))
    problems += [f'{case}: the arms differ in more than the lesson' for case in sorted(set(before) & set(after))
                 if before[case]['config'] != after[case]['config']]
    if len({run['objective'] for run in before.values()}) < MIN_CASES:
        problems.append(f'fewer than {MIN_CASES} distinct evaluation cases')
    if problems:
        return {'decision': 'abstained', 'reasons': problems}
    totals = {arm: {'correct': sum(run['correct'] for run in cases.values()),
                    'repairs': sum(run['repairs'] for run in cases.values()), 'cases': len(cases)}
              for arm, cases in arms.items()}
    worse = [case for case in sorted(before) if before[case]['correct'] and not after[case]['correct']]
    # Giving up early also saves repairs, so only work that ended correct in both arms counts.
    saved = [before[case]['repairs'] - after[case]['repairs'] for case in before
             if before[case]['correct'] and after[case]['correct']]
    if worse:
        decision, reason = 'rejected', 'correctness got worse: ' + ', '.join(worse)
    elif sum(item > 0 for item in saved) < MIN_IMPROVED or min(saved) < 0:
        decision, reason = 'rejected', (
            f'fewer repair rounds in {sum(item > 0 for item in saved)} cases and more in '
            f'{sum(item < 0 for item in saved)}; at least {MIN_IMPROVED} and none are needed')
    else:
        decision, reason = 'qualified', 'correctness held with fewer repair rounds'
    return {'decision': decision, 'reasons': [reason], 'totals': totals}


def apply(candidate: dict[str, Any], runs: Sequence[dict[str, Any]], spec: dict[str, Any], *,
          approved_by: str) -> dict[str, Any]:
    """A copy of a flow spec with the approved lesson. The original spec is the way back."""
    verdict = decide(candidate, runs)  # Recomputed: a stored verdict is not evidence.
    if verdict['decision'] != 'qualified':
        raise LessonError(f"The candidate is {verdict['decision']}: {'; '.join(verdict['reasons'])}")
    if not approved_by.strip():
        raise LessonError('A lesson needs the name of who approved it')
    if digest(str(Path(spec.get('project', '.')).expanduser().resolve())) != candidate['project_sha256']:
        raise LessonError('The lesson was learned in another project')
    if not matches(candidate['scope'], spec['builder']['scope']):
        raise LessonError(f"The lesson only covers {', '.join(candidate['scope'])}")
    return {**spec, 'lesson': {'id': candidate['lesson'], 'scope': candidate['scope'], 'approval': (
        f'{approved_by.strip()} candidate={digest(candidate)[:12]} evaluation={digest(list(runs))[:12]}')}}
