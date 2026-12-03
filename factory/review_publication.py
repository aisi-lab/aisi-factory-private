"""Publish a typed model review, its artifact and owner gate in one transaction."""
from __future__ import annotations
import json
from pathlib import Path
from typing import Any
from .db import StaleVersionError
from .ids import utc_now
from .lifecycle_status import human_agent_name, label, requires_owner_decision
from .model_reviewer import ReviewerUnavailable, _check_binding
from .review import render_feedback


def finalize_typed_review(factory: Any, reviewer: Any, request: Any, *,
                          task: dict, payload: dict, passed: bool, verdict: Any,
                          tests: dict, design: dict, reasons: list[str], attempt: int,
                          artifact_path: Path, artifact_fields: dict) -> dict:
    """Compare the held VERIFYING claim and commit every publication or none.

    Models and tests run before this transaction. No callback that opens its own
    SQLite connection is invoked while the write lock is held. The existing
    ControlStore connection-aware insert and Orchestrator transition are reused.
    """
    from .control_center.store import ControlStore
    from .integrated_lifecycle import _get_hook, _record_task_memory
    task_id = task['task_id']
    owner_required = requires_owner_decision(task)
    state = dict(payload)
    state['review_last_status'] = 'REVIEWED' if passed else 'REVIEW_FAILED'
    reason = '; '.join(reasons)
    result = {'task_id':task_id, 'attempts':attempt, 'verdict':verdict.status,
              'tests':tests, 'design':design}
    memory_status = None
    try:
        _check_binding(reviewer, factory)
        with factory.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM tasks WHERE task_id=?', (task_id,)).fetchone()
            if (not row or row['status'] != 'VERIFYING'
                    or row['version'] != request.task_version
                    or row['lease_token'] != request.lease_token
                    or row['worker_id'] != request.worker_id):
                raise StaleVersionError('review publication claim changed')
            if not row['lease_expires_at'] or row['lease_expires_at'] <= utc_now():
                raise ReviewerUnavailable('parent lease expired before review publication')
            _check_binding(reviewer, factory)
            version = row['version']
            def step(status: str, *, graph_state=None, extra=None, note=''):
                nonlocal version
                updated = factory._transition_in_conn(
                    conn, task_id, status, graph_state=graph_state, extra=extra,
                    actor='integrated-lifecycle', expected_version=version,
                    detail={'status_label':label(status), 'reason':note})
                version = updated['version']
                factory.events.append_with_conn(
                    conn, 'task.lifecycle.status', task_id=task_id,
                    correlation_id=request.correlation_id,
                    detail={'status':status, 'label':label(status), 'reason':note})
            cleared = {'lease_token':None, 'lease_expires_at':None, 'worker_id':None}
            if passed:
                step('REVIEWED', extra=artifact_fields,
                     note='reviewer PASS + tests + design checks')
                if owner_required:
                    store = getattr(reviewer.service, 'store', None)
                    hook = _get_hook(factory, 'owner_decision_create')
                    if (not isinstance(store, ControlStore)
                            or Path(store.db.db_path).resolve() != Path(factory.db.db_path).resolve()
                            or getattr(hook, '__self__', None) is not store):
                        raise ReviewerUnavailable('atomic owner gate requires this service decision store')
                    title = str(state.get('task_title') or str(state.get('instruction') or 'Задача фабрики')[:100])
                    proposal = (f'Задача «{title}». Проверяющий: {verdict.status}. '
                                f'Обоснование: {verdict.reason or "не указано"}. '
                                f'Исправления: {", ".join(verdict.required_fixes) or "не требовались"}.')
                    artifacts = [str(artifact_path)]
                    if state.get('design_reference'):
                        artifacts.append(str(state['design_reference'].get('path') or ''))
                    decision = store.add_decision_in_conn(
                        conn, question=f'Одобрить результат задачи «{title}»', status='PENDING',
                        decision_text=None, source_ref=f'factory.db:tasks/{task_id}',
                        task_id=task_id, task_title=title,
                        executor=human_agent_name(task.get('agent_id'), task.get('agent_role')),
                        proposal=proposal,
                        consequences='Одобрение владельца принимает результат; отказ блокирует задачу.',
                        artifacts=[p for p in artifacts if p])
                    state['owner_decision_id'] = decision['decision_id']
                    factory.events.append_with_conn(
                        conn, 'owner.decision.prepared', task_id=task_id,
                        correlation_id=request.correlation_id,
                        detail={'decision_id':decision['decision_id'], 'status':'PENDING'})
                    state['review_last_status'] = 'AWAITING_OWNER'
                    step('AWAITING_OWNER', graph_state='PENDING', extra=cleared,
                         note='agent checks complete; real owner decision required')
                    result.update(status='AWAITING_OWNER', owner_decision_id=decision['decision_id'],
                                  agent_decisions_only=True)
                    memory_status = 'REVIEWED'
                else:
                    state['review_last_status'] = 'TECHNICALLY_COMPLETE'
                    step('TECHNICALLY_COMPLETE', graph_state='COMPLETED', extra=cleared,
                         note='technical completion without owner consent')
                    result.update(status='TECHNICALLY_COMPLETE', owner_consent=False)
                    memory_status = 'TECHNICALLY_COMPLETE'
            else:
                step('REVIEW_FAILED', extra=cleared, note=reason)
                if attempt >= int(task.get('max_attempts') or 3):
                    reason += ' - attempts exhausted'
                    step('BLOCKED', graph_state='FAILED', extra=cleared, note=reason)
                    result.update(status='BLOCKED', reason=reason)
                    memory_status = 'BLOCKED'
                else:
                    feedback = render_feedback(verdict, attempt,
                        tester_findings=[str(f) for f in (tests.get('findings') or [])])
                    state['rework_feedback'] = feedback
                    step('RETRYING', graph_state='READY', extra=cleared,
                         note='structured rework feedback attached')
                    result.update(status='RETRYING', reason=reason, feedback=feedback)
            cursor = conn.execute('UPDATE tasks SET payload=?, updated_at=? WHERE task_id=? AND version=?',
                (json.dumps(state, ensure_ascii=False, sort_keys=True), utc_now(), task_id, version))
            if cursor.rowcount != 1:
                raise StaleVersionError('review payload changed during publication')
    except StaleVersionError:
        current = factory.get_task(task_id)
        return {'task_id':task_id, 'status':current['status'],
                'note':'concurrent state preserved; review was not published'}
    except Exception as exc:
        # Publication rolled back, including the newly inserted owner decision.
        # Fail the unchanged claim honestly; a concurrent cancellation wins CAS.
        try:
            factory._transition(task_id, 'BLOCKED', graph_state='FAILED',
                extra={'lease_token':None, 'lease_expires_at':None, 'worker_id':None},
                actor='integrated-lifecycle', expected_version=request.task_version,
                detail={'reason':'review publication failed', 'error':type(exc).__name__})
        except StaleVersionError:
            pass
        current = factory.get_task(task_id)
        return {'task_id':task_id, 'status':current['status'],
                'reason':f'review publication failed: {type(exc).__name__}'}
    # Memory writes and dependency refresh happen only after committed state.
    if memory_status is not None:
        try:
            _record_task_memory(factory, task_id, state, memory_status, verdict, artifact_path, tests)
        except Exception as exc:
            result['memory_warning'] = type(exc).__name__
    if result['status'] == 'TECHNICALLY_COMPLETE':
        factory._unblock_dependents(task_id)
    return result
