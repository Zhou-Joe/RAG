"""A single resumable design turn per private draft. Only the user can approve a plan."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
import logging
from time import monotonic
import uuid

from django.db import close_old_connections, connections, transaction
from django.utils import timezone

from . import access
from .db_retry import retry_on_db_lock
from .models import DigestDesignDraft

_log = logging.getLogger(__name__)
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='digest-design')
INTERRUPTED = '设计任务已中断，请重新发送。'


class Cancelled(Exception):
    pass


class Progress:
    """Record only operational metadata. Never serialize backend arguments or source rows."""
    def __init__(self, draft=None, run=None):
        self.draft = draft
        self.run = run or {}
        self.events = []
        self.model_calls = 0
        self.started = monotonic()

    @retry_on_db_lock(base_delay=0.04, message=INTERRUPTED)
    def report(self, phase):
        if not self.run:
            return
        self.run.update(phase=phase, events=self.events, model_calls=self.model_calls)
        if not _running(self.draft.pk, self.run['id']).update(active_turn=self.run, updated_at=timezone.now()):
            raise Cancelled()

    @contextmanager
    def tool(self, name, summary='Completed'):
        call = {'tool': name, 'call_id': str(len(self.events) + 1)}
        self.events.append({'kind': 'tool_start', **call})
        self.report('tools')
        start = monotonic()
        outcome = {'message': summary, 'ok': False}
        try:
            yield outcome
            outcome['ok'] = True
        finally:
            if not outcome['ok']:
                outcome['message'] = 'Failed'
            self.events.append({'kind': 'tool_end', **call, **outcome, 'seconds': round(monotonic()-start, 2)})
            self.report('tools')

    def model(self):
        self.model_calls += 1
        self.report('model')

    def summary(self):
        return {'events': self.events, 'model_calls': self.model_calls,
                'seconds': round(monotonic() - self.started, 2), 'at': timezone.now().isoformat()}


def _running(pk, key):
    return DigestDesignDraft.objects.filter(pk=pk, active_turn__id=key, active_turn__status='running')


@retry_on_db_lock(base_delay=0.04, message=INTERRUPTED)
def _finish(draft, run, status, message=''):
    state = {**run, 'status': status, 'error': message}
    if _running(draft.pk, run['id']).update(active_turn=state, updated_at=timezone.now()):
        draft.active_turn = state
        return True
    return False


def recover(draft):
    if (draft and draft.active_turn.get('status') == 'running'
            and draft.updated_at < timezone.now() - timedelta(minutes=8)):
        state = {**draft.active_turn, 'status': 'failed', 'error': INTERRUPTED}
        _running(draft.pk, state['id']).filter(updated_at=draft.updated_at).update(active_turn=state)
        draft.refresh_from_db()


def cancel(draft, key):
    return bool(draft.active_turn.get('id') == key and _finish(draft, draft.active_turn, 'cancelled'))


@transaction.atomic
def start(draft, revision, ids, message, *, document_ids=None):
    from . import digest_design as design
    current = DigestDesignDraft.objects.select_for_update(of=('self',)).select_related('plan__tracker__kb').get(pk=draft.pk)
    design.require_revision(current, revision)
    if current.active_turn.get('status') == 'running':
        raise design.StaleDesign(design.STALE)
    run = {'id': uuid.uuid4().hex, 'status': 'running', 'phase': 'queued', 'user': message,
           'sources': ids, 'events': [], 'revision': revision, 'stamp': design.stamp(current.plan)}
    if document_ids:
        run['document_ids'] = document_ids
    current.active_turn = run
    current.save(update_fields=['active_turn', 'updated_at'])
    transaction.on_commit(lambda: _pool.submit(_execute, current.pk, run['id']))


@retry_on_db_lock(base_delay=0.04, message=INTERRUPTED)
def _fetch_run(pk, key):
    return _running(pk, key).select_related('owner', 'plan__tracker__kb').first()


def _execute(pk, key):
    from . import digest_design as design
    close_old_connections()
    try:
        draft = _fetch_run(pk, key)
        if not draft:
            return
        run = draft.active_turn
        try:
            if (not draft.owner.is_active or not access.can_use_kbs(draft.owner)
                    or run['stamp'] != design.stamp(draft.plan) or run['revision'] != draft.revision):
                raise design.StaleDesign(design.STALE)
            design.talk(draft, draft.revision, run['sources'], run['user'], progress=Progress(draft, run),
                        document_ids=run.get('document_ids', {}))
        except Cancelled:
            return
        except ValueError as exc:
            _finish(draft, run, 'failed', str(exc)[:500])
        except Exception as exc:
            _log.error('Digest designer run failed (%s)', type(exc).__name__)
            _finish(draft, run, 'failed', INTERRUPTED)
    finally:
        connections.close_all()
