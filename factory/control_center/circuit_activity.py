"""Read-only UI projection of actual director events; never a Runtime work queue."""
import json
import re
import threading
import uuid
from datetime import datetime, timezone


def boot(service):
    if not hasattr(service, '_circuit_boot'):
        service._circuit_boot = uuid.uuid4().hex
    return service._circuit_boot


def path(service, task_id):
    if not re.fullmatch(r'director-msg-[a-zA-Z0-9_-]+', task_id):
        raise ValueError('Invalid director task ID')
    directory = service.root / 'director-activity'
    directory.mkdir(exist_ok=True)
    return directory / (task_id + '.json')


_LOCK = threading.RLock()  # updates are read-modify-write; parallel steps and council members emit at once


def write(service, record):
    target = path(service, record['task_id'])
    temp = target.with_suffix('.' + uuid.uuid4().hex + '.tmp')
    temp.write_text(json.dumps(record, ensure_ascii=False))
    temp.replace(target)


def start(service, task_id, text, conversation):
    write(service, {'task_id': task_id, 'title': text, 'conversation_id': conversation,
        'status': 'RUNNING', 'graph_state': 'RUNNING', 'agent_id': 'director',
        'agent_role': 'director', 'attempts': 1, 'depends_on': [],
        'correlation_id': task_id, 'models': [], 'model': None,
        'operation': 'Выбор директора', 'boot': boot(service), 'source': 'director-circuit',
        'updated_at': datetime.now(timezone.utc).isoformat()})


def update(service, task_id, kind, detail):
    with _LOCK:
        _update(service, task_id, kind, detail)


def _update(service, task_id, kind, detail):
    record = json.loads(path(service, task_id).read_text())
    record['updated_at'] = datetime.now(timezone.utc).isoformat()
    record['last_event'] = kind
    if kind == 'director.model.started':
        record.update(model=detail['model'], agent_id=detail['role'], agent_role=detail['role'], operation='Ожидается ответ модели')
    elif kind == 'director.workload.assessed':
        record.update(model=None, agent_id=None, agent_role=detail['role'], operation='Подбор модели для роли')
    elif kind == 'director.model.responded':
        record['operation'] = 'Обработка ответа модели'
    elif kind == 'director.image.selected':
        record.update(model=detail['model'], agent_id='image-producer', agent_role='image-producer', operation='Создание изображения')
    elif kind == 'director.image.generated':
        record['operation'] = 'Изображение доставлено; завершение задачи'
    elif kind in ('chat.director.result_ready', 'chat.director.assignments_ready'):
        record.update(status='COMPLETED', graph_state='COMPLETED', operation='Результат доставлен в чат')
    elif kind == 'chat.director.blocked':
        record.update(status='STOPPED', graph_state='BLOCKED', operation=detail.get('reason', 'Ошибка'))
    elif kind in ('director.review.escalated', 'director.plan.escalated'):
        record.update(status='AWAITING_OWNER', graph_state='AWAITING_OWNER', operation='Ожидается решение владельца')
    if kind in ('director.model.started', 'director.image.selected'):
        if detail['model'] not in record['models']: record['models'].append(detail['model'])
    agents = record.setdefault('agents', {})
    if kind in ('director.model.started', 'director.image.selected'):
        for agent in agents.values(): agent['status'] = 'IDLE'
        agents[record['agent_role']] = {'model': detail['model'], 'status': 'RUNNING'}
    elif kind in ('director.model.responded', 'director.image.generated', 'chat.director.blocked', 'chat.director.result_ready', 'director.workload.assessed'):
        for agent in agents.values(): agent['status'] = 'IDLE'
    # Money: every paid call and every image is summed per task (and per step below).
    if kind == 'director.model.responded' and _num(detail.get('cost')) is not None:
        record['cost_usd'] = round(record.get('cost_usd', 0) + _num(detail['cost']), 6)
        record['text_cost_usd'] = round(record.get('text_cost_usd', 0) + _num(detail['cost']), 6)
    if kind == 'director.image.selected':
        record['image_choice'] = {'model': detail.get('model'), 'reason': detail.get('reason')}
    if kind == 'director.image.generated':
        cost = _num((detail.get('usage') or {}).get('cost'))
        choice = record.get('image_choice') or {}
        record.setdefault('images', []).append({'model': detail.get('model'), 'cost_usd': cost,
            'reason': choice.get('reason') if choice.get('model') == detail.get('model') else None,
            'filename': detail.get('filename')})
        if cost is not None:
            record['cost_usd'] = round(record.get('cost_usd', 0) + cost, 6)
            record['image_cost_usd'] = round(record.get('image_cost_usd', 0) + cost, 6)
    if kind == 'council.convened':
        record.update(operation='Совет: модели отвечают независимо', models=list(detail.get('members') or []) + [detail.get('judge')])
    if kind == 'council.member.answered' and _num(detail.get('cost_usd')) is not None:
        record['cost_usd'] = round(record.get('cost_usd', 0) + _num(detail['cost_usd']), 6)
        record['text_cost_usd'] = round(record.get('text_cost_usd', 0) + _num(detail['cost_usd']), 6)
    if kind == 'council.decided':
        record['cost_usd'] = _num(detail.get('cost_usd')) or record.get('cost_usd', 0)
        record['operation'] = 'Совет: судья вынес решение'
    step_update(record, kind, detail)
    write(service, record)


def _num(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def step_update(record, kind, detail):
    """Per-step projection of the director plan; still events only, never a work queue."""
    steps = record.setdefault('steps', {})
    sid = detail.get('step_id')
    if kind == 'director.plan.ready':
        for st in detail.get('steps', []):
            old = steps.get(st['id'], {})
            steps[st['id']] = {'id': st['id'], 'role': st['role'], 'instruction': st['instruction'],
                'depends_on': st['depends_on'], 'status': old.get('status', 'WAITING'),
                'model': old.get('model'), 'selection_source': old.get('selection_source'),
                'reason': old.get('reason'), 'director_models': st.get('models', []),
                'factory_role': st.get('factory_role'), 'cost_usd': old.get('cost_usd', 0),
                'calls': old.get('calls', 0), 'failures': old.get('failures', [])}
        return
    if not sid:
        return
    base = next((k for k in sorted(steps, key=len, reverse=True) if sid == k or str(sid).startswith(k + '-')), None)
    if base is None:
        return
    step = steps[base]
    if kind == 'director.step.started':
        step['status'] = 'RUNNING'
    elif kind == 'director.model.selected':
        step.update(model=detail.get('selected'), selection_source=detail.get('selection_source'), reason=detail.get('reason'))
    elif kind in ('director.step.completed', 'director.step.restored'):
        step['status'] = 'DONE'
        if detail.get('model'): step['model'] = detail['model']
    elif kind == 'director.executor.reassigned':
        step.update(model=detail.get('model'), replaced=True)
    elif kind == 'director.model.responded':
        step['calls'] = step.get('calls', 0) + 1
        if _num(detail.get('cost')) is not None:
            step['cost_usd'] = round(step.get('cost_usd', 0) + _num(detail['cost']), 6)
        step['prices'] = {'prompt': detail.get('prompt_price'), 'completion': detail.get('completion_price')}
    elif kind == 'director.model.below_floor':
        step.setdefault('failures', []).append({'model': detail.get('model'), 'reason': 'ниже планки роли: ' + str(detail.get('reason'))})
    elif kind == 'director.model.unavailable':
        step.setdefault('failures', []).append({'model': detail.get('model'),
            'reason': detail.get('reason') or detail.get('finish_reason') or detail.get('http_status')})


def step_tasks(record):
    """Director steps as child tasks: one shared state for chat, map and counters."""
    parent = record['task_id']
    stopped = record['status'] != 'RUNNING'
    result = []
    for st in record.get('steps', {}).values():
        status = st['status']
        if stopped and status in ('WAITING', 'RUNNING'):
            status = 'STOPPED'
        result.append({'task_id': parent + '.' + st['id'], 'parent_task_id': parent,
            'title': st['role'] + ': ' + st['instruction'][:120], 'status': status,
            'graph_state': {'WAITING': 'PENDING', 'RUNNING': 'RUNNING', 'DONE': 'COMPLETED'}.get(status, 'BLOCKED'),
            'agent_id': st['role'], 'agent_role': st['role'], 'model': st.get('model'),
            'selection_source': st.get('selection_source'), 'selection_reason': st.get('reason'),
            'director_models': st.get('director_models', []), 'factory_role': st.get('factory_role'),
            'cost_usd': st.get('cost_usd', 0), 'calls': st.get('calls', 0), 'failures': st.get('failures', []),
            'prices': st.get('prices'),
            'depends_on': [parent + '.' + d for d in st['depends_on']], 'attempts': 1,
            'correlation_id': parent, 'operation': {'WAITING': 'Ждёт зависимостей', 'RUNNING': 'Выполняется',
                'DONE': 'Готово'}.get(status, 'Остановлено'), 'source': 'director-circuit-step'})
    return result


def records(service):
    result = []
    for file in sorted((service.root / 'director-activity').glob('director-msg-*.json')):
        try:
            record = json.loads(file.read_text())
            if record['status'] == 'RUNNING' and record.get('boot') != boot(service):
                record.update(status='STOPPED', graph_state='BLOCKED', operation='Запуск прерван перезапуском сервера')
            if record['status'] != 'RUNNING':
                for agent in record.get('agents', {}).values(): agent['status'] = 'IDLE'
            record['payload'] = json.dumps({'execution_mode': 'director-circuit',
                'operation': record['operation'], 'model': record['model'],
                'conversation_id': record['conversation_id']}, ensure_ascii=False)
            result.append(record)
        except (ValueError, KeyError, OSError):
            continue
    return result
