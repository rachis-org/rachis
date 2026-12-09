# ----------------------------------------------------------------------------
# Copyright (c) 2016-2026, QIIME 2 development team.
#
# Distributed under the terms of the Modified BSD License.
#
# The full license is in the file LICENSE, distributed with this software.
# ----------------------------------------------------------------------------

from concurrent.futures import Future
from contextlib import ExitStack
from copy import copy
from dataclasses import dataclass
from types import MappingProxyType

from parsl.app.app import join_app, python_app
from parsl.dataflow.errors import JoinError

from rachis.sdk.action import Pipeline
from rachis.sdk.futures import after_all, result_as_future
from rachis.sdk.mapped import MappedMethod, ProxyCell
from rachis.sdk.proxy import Proxy, ProxyArtifact, output_proxy
from rachis.sdk.parallel_config import PARALLEL_CONFIG
from rachis.sdk.results import Results
from rachis.sdk.util import Sievable

from .base import Context


@dataclass(frozen=True)
class _ResultDependency:
    index: int


def _sieve_inputs(frame, types):
    arguments = frame.bound_arguments
    inputs = frame.action.signature.inputs
    selected, rebuild = Sievable.sieve(
        {name: value for name, value in arguments.items() if name in inputs},
        isinstance=types,
    )
    return selected, lambda replacements: arguments | rebuild(replacements)


def _map_arguments(frame, futures):
    """Encode references as indexes into the app's dependency list."""
    references, rebuild = _sieve_inputs(frame, (Proxy, ProxyCell))

    def encode(reference):
        index = len(futures)
        future = (reference.future if isinstance(reference, ProxyCell)
                  else result_as_future(reference))
        futures.append(future)
        return _ResultDependency(index)

    return rebuild(map(encode, references))


def _unmap_arguments(frame, inputs):
    """Select the worker's inputs from Parsl's resolved dependencies."""
    dependencies, rebuild = _sieve_inputs(frame, _ResultDependency)
    return rebuild(inputs[dependency.index] for dependency in dependencies)


def _submit_app(frame, executor):
    futures = []
    frame.bound_arguments = _map_arguments(frame, futures)

    def worker(frame, inputs=()):
        with frame.ctx.cache:
            frame.bound_arguments = _unmap_arguments(frame, inputs)
            return frame()

    frame.action._set_wrapper_name(worker, frame.action.id)
    return python_app(executors=[executor])(worker)(frame, inputs=futures)


def _submit_batch(cells, executor):
    futures = []
    frames = tuple(cells)
    for frame in frames:
        frame.bound_arguments = _map_arguments(frame, futures)

    def worker(frames, inputs=()):
        outcomes = {}
        with frames[0].ctx.cache:
            for frame in frames:
                frame.bound_arguments = _unmap_arguments(frame, inputs)
                try:
                    outcome = frame()
                except Exception as error:
                    outcome = error
                outcomes[frame.coordinate] = outcome
        return outcomes

    frames[0].action._set_wrapper_name(worker, frames[0].action.id)
    return python_app(executors=[executor])(worker)(frames, inputs=futures)


def _batch_cell(results, coordinate):
    outcomes, = results
    outcome = outcomes[coordinate]
    if isinstance(outcome, Exception):
        raise outcome
    return outcome


def _join_exception(job):
    error = job.exception()
    if isinstance(error, JoinError):
        # Surface the invocation's original error at scope exit.
        error, _ = error.dependent_exceptions_tids[0]
    return error


def _submit_coordinator(body, coordinate_indexes=None):
    results = Results(body.output_types, (
        output_proxy(Future(), None, spec.qiime_type,
                     coordinate_index=Future())
        for spec in body.output_types.values()
    ))
    outputs = Results._futures(results)
    completion = Future()
    caller_ctx = body.ctx
    body.ctx = copy(caller_ctx)
    body.ctx._parent = caller_ctx

    def fail_outputs(error):
        for output in results:
            if not output._future_.done():
                output._future_.set_exception(error)
            if (isinstance(output, ProxyArtifact)
                    and not output._coordinate_index.done()):
                output._coordinate_index.set_exception(error)

    def run(indexes):
        # Child work belongs to the body, which can submit more actions after
        # the caller has started waiting on its own scope.
        children = []
        body.coordinate_indexes = indexes
        with ExitStack() as cleanup:
            body.ctx._scopes.append((children, cleanup))
            try:
                with body.ctx.cache:
                    returned = body()
            except BaseException as error:
                fail_outputs(error)
            else:
                for value, output in zip(returned, results):
                    if isinstance(output, ProxyArtifact):
                        index = (value._coordinate_index
                                 if isinstance(value, ProxyArtifact) else None)
                        if index is None:
                            output._coordinate_index.set_result(None)
                        else:
                            after_all((index,), lambda values: values[0],
                                      into=output._coordinate_index)
                    result_as_future(value, into=output._future_)
            finally:
                body.ctx._scopes.pop()
                body.ctx._defer_cleanup(cleanup)

        return [*outputs, *children]

    def finish(job):
        error = _join_exception(job)
        if error is None:
            completion.set_result(None)
        else:
            # A launch failure leaves nobody to settle the outputs.
            fail_outputs(error)
            completion.set_exception(error)

    body.action._set_wrapper_name(run, body.action.id)
    join_app(run)(coordinate_indexes).add_done_callback(finish)
    caller_ctx._track_results(completion)
    return results


class ParallelContext(Context):
    execution_metadata = MappingProxyType({'type': 'parsl'})

    def __init__(self, action_obj=None, parent=None):
        super(ParallelContext, self).__init__(action_obj, parent=parent)

        if parent is not None:
            self.action_executor_mapping = parent.action_executor_mapping
            self.executor_name_type_mapping = parent.executor_name_type_mapping
        else:
            self.action_executor_mapping = \
                PARALLEL_CONFIG.action_executor_mapping
            self.executor_name_type_mapping = \
                None if PARALLEL_CONFIG.parallel_config is None \
                else {v.label: v.__class__.__name__
                      for v in PARALLEL_CONFIG.parallel_config.executors}

    def _dispatch_action_(self, frame):
        if self.executor_name_type_mapping is None:
            raise ValueError('You must load a parallel config before '
                             'running in parallel.')

        if isinstance(frame.action, Pipeline):
            self.execution_metadata = {'type': 'parsl', 'parsl_type': 'DFK'}
            return _submit_coordinator(frame)

        executor = self._get_executor(frame.action)
        self.execution_metadata = {
            'type': 'parsl',
            'parsl_type': self.executor_name_type_mapping[executor],
        }

        if isinstance(frame.action, MappedMethod):
            indexes = frame.action._prepare_coordinate_indexes(frame)
            return _submit_coordinator(frame, indexes)

        # Parsl resolves upstream dependencies before the worker applies them.
        return Results._from_future(
            _submit_app(frame, executor), frame.output_types,
        )

    def _get_executor(self, action):
        return self.action_executor_mapping.get(
            action.plugin_id, {}).get(action.id, 'default')

    def _dispatch_cells_(self, cells):
        if not cells:
            return {}
        batches = tuple(tuple(batch) for batch in self._batches(cells))
        scheduled = [coord for batch in batches for coord in batch]
        if len(scheduled) != len(cells) or set(scheduled) != cells.keys():
            raise ValueError('Batches must partition the planned cells')
        futures = {coord: Future() for coord in cells}
        executor = self._get_executor(next(iter(cells.values())).action)
        submitted = set()
        for batch in batches:
            if not batch:
                continue
            try:
                job = _submit_batch(
                    (cells[coord] for coord in batch),
                    executor)
            except BaseException as error:
                for coord in cells.keys() - submitted:
                    futures[coord].set_exception(error)
                break
            for coord in batch:
                after_all((job,), lambda values, coord=coord:
                          _batch_cell(values, coord), into=futures[coord])
            submitted.update(batch)
        return futures

    def _batches(self, cells):
        for coord in cells:
            yield (coord,)
