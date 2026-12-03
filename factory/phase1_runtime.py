"""Explicitly scoped Phase 1 mail/task cycle for an engineering service."""
import json
import threading
from .mail_consumer import MailConsumer
from .mail_task_bridge import MailTaskBridge
from .watchdog import Watchdog


class Phase1Runtime:
    def __init__(self, service, *, task_ids, handlers, token=None):
        self.service = service
        self.task_ids = frozenset(task_ids)
        if not self.task_ids or any(not isinstance(x, str) or not x for x in self.task_ids):
            raise ValueError('explicit task IDs required')
        if not handlers:
            raise ValueError('explicit local handlers required')
        self.bridge = MailTaskBridge(service.factory.db, service.factory.events)
        self.consumer = MailConsumer(service.factory.mail, service.factory.db, service.factory.events)
        for agent, handler in handlers.items():
            self.consumer.register(agent, kind='QUESTION', handler=handler)
        self.token = token
        self._stop = threading.Event()
        self._thread = None
        self.last_error = None
        self._cycle_lock = threading.Lock()

    def start(self, *, interval=1.0):
        if interval <= 0:
            raise ValueError('interval must be positive')
        self.service._authorize_operation('task.start', self.token)
        if self.service._closing:
            raise RuntimeError('service is closing')
        if self._thread and self._thread.is_alive():
            raise RuntimeError('runtime already started')
        self._stop.clear()
        def loop():
            while not self._stop.is_set() and not self.service._closing:
                try:
                    self.run_once()
                    self.last_error = None
                except Exception as exc:
                    if self.service._closing:
                        break
                    self.last_error = f'{type(exc).__name__}: {exc}'
                    break
                if self._stop.wait(interval):
                    break
        self._thread = threading.Thread(target=loop, name='phase1-mail-runtime', daemon=True)
        self._thread.start()

    def stop(self, timeout=5.0):
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)
        return not (self._thread and self._thread.is_alive())

    def run_once(self):
        # Manual calls may overlap the managed loop. Keep scoped selection,
        # reply recovery and dispatch together; start_task owns durable CAS.
        with self._cycle_lock:
            return self._run_once()

    def _run_once(self):
        # Authorize before touching the queue. This is explicit, never started
        # on service import/construction, and never widens the task scope.
        self.service._authorize_operation('task.start', self.token)
        if self.service._closing:
            raise RuntimeError('service is closing')
        message_ids = set()
        for task_id in self.task_ids:
            task = self.service.factory.get_task(task_id)
            if task['status'] == 'WAITING_MAIL':
                payload = json.loads(task['payload'])
                if isinstance(payload, dict) and isinstance(payload.get('_mail_wait'), str):
                    with self.service.factory.db.connect() as conn:
                        row = conn.execute("SELECT correlation_id, type, body FROM messages WHERE message_id=?", (payload['_mail_wait'],)).fetchone()
                    if row is not None and row['correlation_id'] == task['correlation_id'] and row['type'] == 'QUESTION':
                        body = json.loads(row['body'])
                        if isinstance(body, dict) and body.get('task_id') == task_id:
                            message_ids.add(payload['_mail_wait'])
        self.consumer.allowed_message_ids = message_ids
        result = self.consumer.run_once()
        resumed = self.bridge.resume_answered(task_ids=self.task_ids)
        dispatched = []
        for task_id in sorted(self.task_ids):
            task = self.service.factory.get_task(task_id)
            payload = json.loads(task['payload'])
            replacement = payload.get('_external_checkpoint_dispatch')
            if replacement is not None and replacement != {
                'agent_id': task['agent_id'], 'attempts': task['attempts'],
            }:
                continue
            if (task['status'] not in ('PENDING', 'READY', 'RETRYING')
                    or task['graph_state'] != 'READY' or ('_mail_reply' not in payload and replacement is None)):
                continue
            # start_task reserves a handle before its worker claims the DB row.
            # A later cycle can therefore still see READY during that window.
            with self.service._runs_lock:
                handle = self.service._runs.get(task_id)
                if handle and (handle.status in {'QUEUED', 'RUNNING'}
                               or (handle.thread and handle.thread.is_alive())):
                    continue
            outcome = self.service.start_task(task_id, token=self.token)
            if outcome.get('status') in {'ALREADY_RUNNING', 'SHUTTING_DOWN'}:
                continue
            dispatched.append({'task_id': task_id, 'outcome': outcome})
        return {'mail': result, 'resumed': resumed, 'dispatch': dispatched}
