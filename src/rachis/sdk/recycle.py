# ----------------------------------------------------------------------------
# Copyright (c) 2016-2026, QIIME 2 development team.
#
# Distributed under the terms of the Modified BSD License.
#
# The full license is in the file LICENSE, distributed with this software.
# ----------------------------------------------------------------------------

"""Resolve reusable invocations and coordinate single-writer publication."""

from concurrent.futures import FIRST_COMPLETED, wait
from contextlib import contextmanager, suppress
from datetime import timedelta
from threading import Event, Lock, Thread
from time import time
from uuid import UUID
import warnings

import yaml

from flufl.lock import NotLockedError, TimeOutError
from flufl.lock._lockfile import CLOCK_SLOP

from rachis.core.cache import _FluflLock
from rachis.core.type import (
    CaptureHolder, HashableInvocation, IndexedCollectionElement,
    is_collection_type,
)
from rachis.core.type.util import contains_generic_base
from rachis.sdk.futures import after_settled
from rachis.sdk.proxy import Proxy, ProxyArtifact
from rachis.sdk.result import ResultCollection
from rachis.sdk.results import Results
from rachis.sdk.util import Sievable


def _invocation(action, bound_arguments):
    plugin = action.plugin_id.replace('_', '-')
    signature = action.signature
    arguments = []
    for name, value in bound_arguments.items():
        # Match provenance, including the shape of unkeyed List inputs.
        if name in signature.inputs and isinstance(value, ResultCollection):
            value = signature._shape_collection_input(
                value, signature.inputs[name])
        arguments.append({name: value})

    return HashableInvocation(f'{plugin}:{action.id}', arguments)


def _load_results(pool, outputs, cached):
    loaded = {}
    for name, spec in outputs.items():
        output = cached[name]
        if not is_collection_type(spec.qiime_type):
            loaded[name] = _load_member(pool, output)
            continue

        if not output:
            loaded[name] = ResultCollection()
            continue
        order = sorted(output, key=lambda elem: elem.idx)
        if len(order) != order[0].total or any(
            elem.total != order[0].total for elem in order
        ):
            warnings.warn("Incomplete collection found when recycling, "
                          "collection will be remade")
            return None
        try:
            loaded[name] = ResultCollection({
                elem.item_name: _load_member(pool, output[elem])
                for elem in order
            })
        except KeyError:
            warnings.warn("Incomplete collection found when recycling, "
                          "collection will be remade")
            return None

    return Results(loaded.keys(), loaded.values())


def _load_member(pool, uuid):
    if not (pool.path / uuid).exists():
        raise KeyError(uuid)
    return pool.load(uuid)


def _bind_invocation(frame, *, resolve=False):
    pool = frame.ctx.cache.named_pool
    if pool is None or not frame.output_types:
        return None
    # An automatically captured value is unknown until callable evaluation.
    if any(frame.bound_arguments[name] is None
           and contains_generic_base(CaptureHolder, spec.view_type)
           for name, spec in frame.action.signature.parameters.items()):
        return None

    proxies, rebuild = Sievable.sieve(frame.bound_arguments, isinstance=Proxy)
    inputs = []
    for proxy in proxies:
        reserved = getattr(proxy, '_reserved_uuid', None)
        index = getattr(proxy, '_coordinate_index', None)
        if (reserved is None and resolve and index is not None
                and not proxy._future_.done()):
            # The coordinator advertises the UUID before the index is ready.
            # The artifact can also complete without a reserved UUID.
            wait((index, proxy._future_), return_when=FIRST_COMPLETED)
            reserved = proxy._reserved_uuid
        if reserved is not None:
            inputs.append(str(reserved))
        elif resolve or proxy._future_.done():
            inputs.append(proxy.result())
        else:
            return None

    invocation = _invocation(frame.action, rebuild(inputs))
    directory, identity = pool._invocation_directory(
        frame.action.type, invocation, frame.output_types)
    if directory is not None:
        return RecycledInvocation(pool, identity, directory,
                                  frame.output_types)


class RecycledInvocation:
    def __init__(self, pool, identity, directory, outputs):
        self.pool = pool
        self.identity = identity
        self.directory = directory
        self.outputs = outputs
        self.manifest = directory / 'invocation.yaml'

    def lookup(self):
        with self.pool.cache.lock:
            try:
                state = yaml.safe_load(self.manifest.read_text())
                execution = state.get('execution_uuid')
                if execution is None:
                    return None
                reserved = state['uuids']
                outputs = {}
                if any(name not in reserved for name in self.outputs):
                    outputs.update(self.pool._indexed_outputs(execution))
                outputs.update(reserved)
                for name in state.get('empty_outputs', ()):
                    outputs[name] = {}
                return _load_results(self.pool, self.outputs, outputs)
            except (KeyError, FileNotFoundError):
                pass

    def lease(self):
        with self.pool.cache.lock:
            if not self.pool.path.is_dir():
                raise RuntimeError('The recycle pool was removed')
            self.directory.mkdir(parents=True, exist_ok=True)
            lease = InvocationLease(self.directory)
            lease.acquire()
            return lease


    def begin(self, frame, lease):
        with lease.guard(), self.pool.cache.lock:
            reserve = [name for name, spec in self.outputs.items()
                       if not is_collection_type(spec.qiime_type)]
            state = self.pool._begin_invocation(
                self.directory, self.identity, reserve)
        frame.execution_uuid = UUID(state['execution_uuid'])
        frame.execution_attempt = state['attempt']
        frame.output_uuids = {name: UUID(state['uuids'][name])
                              for name in reserve}
        frame.publication_claim = lease.path, lease.lock.claimfile


def _assert_owner(path, expected):
    try:
        owner = path.read_text()
        expiry = path.stat().st_mtime
    except FileNotFoundError:
        owner, expiry = None, 0
    if owner != expected or time() > expiry + CLOCK_SLOP.total_seconds():
        raise RuntimeError('Lost ownership of the recycled invocation')


class OutputPublisher:
    """Select archived outputs and supply the guard for new publications."""

    def __init__(self, frame):
        self.cache = frame.ctx.cache
        self.claim = frame.publication_claim
        self.execution = str(frame.execution_uuid)
        self.uuids = frame.output_uuids

    def lookup(self, name):
        if self.claim is None:
            return None
        with self.cache.lock:
            pool = self.cache.named_pool
            if isinstance(name, str):
                existing = self.uuids.get(name)
            else:
                output, key, position = name
                index, total = map(int, position.split('/'))
                members = pool._indexed_outputs(self.execution).get(output, {})
                member = IndexedCollectionElement(key, index, total)
                for entry in members:
                    if (entry.total != total
                            or entry.idx == index and entry != member):
                        raise ValueError(
                            'Recycled output collection shape changed')
                existing = members.get(member)
            if existing is not None and (pool.path / str(existing)).exists():
                return pool.load(str(existing))

    def _check_claim(self):
        _assert_owner(*self.claim)

    def write(self, name, create):
        uuid = self.uuids.get(name) if isinstance(name, str) else None
        if self.claim is None:
            return create(uuid=uuid)
        with self.cache.lock:
            self._check_claim()
            cached = self.lookup(name)
            if cached is not None:
                return cached
        return create(uuid=uuid, before_publish=self._check_claim)

    def record_empty(self, name):
        if self.claim is not None:
            with self.cache.lock:
                self._check_claim()
                manifest = self.claim[0].with_name('invocation.yaml')
                state = yaml.safe_load(manifest.read_text())
                names = set(state.get('empty_outputs', ()))
                if name not in names:
                    state['empty_outputs'] = sorted(names | {name})
                    self.cache.named_pool._write_invocation(manifest, state)


class InvocationLease:
    lifetime = timedelta(minutes=1)

    def __init__(self, directory):
        self.path = directory / 'LOCK'
        self.lock = _FluflLock(str(self.path), lifetime=self.lifetime)
        self.mutex = Lock()
        self.stopped = Event()

    @staticmethod
    def reject_live_owner(path):
        try:
            expiry = path.stat().st_mtime
        except FileNotFoundError:
            return
        if time() <= expiry + CLOCK_SLOP.total_seconds():
            raise RuntimeError('This invocation is already running '
                               'in the recycle pool')

    def acquire(self):
        self.reject_live_owner(self.path)
        try:
            self.lock.lock(timeout=timedelta(milliseconds=50))
        except TimeOutError as error:
            raise RuntimeError('This invocation is already running '
                               'in the recycle pool') from error
        Thread(target=self._refresh, daemon=True,
               name='rachis-invocation-lease').start()

    def _refresh(self):
        interval = self.lifetime.total_seconds() / 3
        while not self.stopped.wait(interval):
            with self.mutex:
                if self.stopped.is_set():
                    return
                try:
                    self.lock.refresh()
                except (NotLockedError, OSError):
                    self.stopped.set()

    def assert_owned(self):
        if self.stopped.is_set():
            raise RuntimeError('Lost ownership of the recycled invocation')
        _assert_owner(self.path, self.lock.claimfile)

    @contextmanager
    def guard(self):
        with self.mutex:
            self.assert_owned()
            yield

    def release(self):
        with self.mutex:
            self.stopped.set()
            with suppress(NotLockedError, FileNotFoundError):
                self.lock.unlock()


@contextmanager
def recycle_lookup_wrapper(frame):
    """Reuse completed results and reject live contenders before dispatch."""
    mapped = frame.action.signature.is_mapped
    invocation = _bind_invocation(frame, resolve=not mapped)
    if invocation is not None:
        frame.results = invocation.lookup()
        if frame.results is None:
            InvocationLease.reject_live_owner(invocation.directory / 'LOCK')

    # Mapped binding owns its claim, including on a retry with pending inputs.
    if invocation is None or frame.results is not None or mapped:
        yield
        return

    lease = invocation.lease()
    try:
        frame.results = invocation.lookup()
        if frame.results is None:
            invocation.begin(frame, lease)
            yield
            results = frame.results
            if isinstance(results, Results):
                for name, result in zip(results._fields, results):
                    if isinstance(result, ProxyArtifact):
                        result._reserved_uuid = frame.output_uuids.get(name)
                futures = Results._futures(results)
            else:
                futures = (results,)
            after_settled(futures, lambda _: lease.release())
            return
        yield
    except BaseException:
        lease.release()
        raise
    lease.release()
