# ----------------------------------------------------------------------------
# Copyright (c) 2016-2026, QIIME 2 development team.
#
# Distributed under the terms of the Modified BSD License.
#
# The full license is in the file LICENSE, distributed with this software.
# ----------------------------------------------------------------------------

from concurrent.futures import Future
from contextlib import contextmanager
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import dill

from rachis.core.cache import Cache
from rachis.core.type import HashableInvocation
from rachis.core.util import load_action_yaml
from rachis.core.testing.type import IntSequence1, Mapping, SingleInt
from rachis.core.testing.util import get_dummy_plugin
from rachis.sdk import Artifact, Results
from rachis.sdk.action import FramePhase
from rachis.sdk.context import AsynchronousContext, Context
from rachis.sdk.proxy import ProxyArtifact


class PendingArtifact(ProxyArtifact):
    def result(self):
        raise AssertionError('Binding tried to resolve a pending artifact')


class TestActionWrappers(unittest.TestCase):
    def setUp(self):
        self.plugin = get_dummy_plugin()

    def test_context_wrappers_enter_after_action_wrappers(self):
        events = []

        @contextmanager
        def outer(frame):
            self.assertIs(frame.current_phase, FramePhase.OUTER_BIND)
            self.assertIs(frame.next_phase, FramePhase.INNER_APPLY)
            self.assertEqual(frame.output_types,
                             frame.action.signature.outputs)
            self.assertIsNone(frame.transformed_arguments)
            events.append('outer-enter')
            yield
            self.assertIs(frame.current_phase, FramePhase.OUTER_BIND)
            self.assertEqual(frame.output_types,
                             frame.action.signature.outputs)
            self.assertIsInstance(frame.results, Results)
            self.assertIsInstance(frame.results.out, Artifact)
            events.append('outer-exit')

        @contextmanager
        def inner(frame):
            self.assertIs(frame.current_phase, FramePhase.INNER_APPLY)
            self.assertIs(frame.next_phase, FramePhase.FINISHED)
            self.assertIsNotNone(frame.provenance)
            events.append('inner-enter')
            yield
            self.assertIs(frame.current_phase, FramePhase.INNER_APPLY)
            self.assertEqual(frame.results, {'foo': 42})
            events.append('inner-exit')

        class ObservedContext(Context):
            outer_bind_wrappers = (outer, *Context.outer_bind_wrappers)
            inner_apply_wrappers = (inner,)

        action = self.plugin.methods['no_input_method']
        call = action._outer_bind(lambda: ObservedContext(action))
        results = call()

        self.assertIsInstance(results, Results)
        self.assertEqual(events, [
            'outer-enter', 'inner-enter', 'inner-exit', 'outer-exit'])

    def test_outer_exit_can_replace_returned_results(self):
        replacement = object()

        @contextmanager
        def replace_results(frame):
            yield
            self.assertIsInstance(frame.results, Results)
            frame.results = replacement

        class ReplacingContext(Context):
            outer_bind_wrappers = (replace_results,
                                   *Context.outer_bind_wrappers)

        action = self.plugin.methods['no_input_method']
        call = action._outer_bind(lambda: ReplacingContext(action))
        self.assertIs(call(), replacement)

    def test_all_outer_bind_wrappers_can_observe_a_cache_hit(self):
        observed = []

        @contextmanager
        def observe(frame):
            yield
            observed.append(frame.results)

        class ObservedContext(Context):
            outer_bind_wrappers = (*Context.outer_bind_wrappers, observe)

        with TemporaryDirectory() as directory:
            cache = Cache(os.path.join(directory, 'cache'))
            with cache.create_pool('recycle'):
                action = self.plugin.methods['no_input_method']
                first = Context().get_action('dummy_plugin', action.id)()
                with (
                    patch.object(action, 'outer_bind_wrappers',
                                 (*action.outer_bind_wrappers, observe)),
                    patch.object(ObservedContext, '_dispatch_action_',
                                 side_effect=AssertionError(
                                     'Cache hit dispatched the action')),
                ):
                    second = ObservedContext().get_action(
                        'dummy_plugin', action.id)()

        self.assertEqual(first.out.uuid, second.out.uuid)
        self.assertEqual(observed, [second, second])

    def test_older_pool_outputs_require_a_new_execution(self):
        action = self.plugin.methods['split_ints']
        data = Artifact.import_data(IntSequence1, [1, 2, 3, 4])
        with TemporaryDirectory() as directory:
            cache = Cache(os.path.join(directory, 'cache'))
            with cache:
                legacy = action(data)

            for draft in (False, True):
                with self.subTest(legacy_reservations=draft):
                    pool = cache.create_pool(f'recycle_{draft}')
                    for output in legacy:
                        pool.save(output)
                    if draft:
                        invocation = HashableInvocation(
                            'dummy-plugin:split_ints', [{'ints': data}])
                        path, identity = pool._invocation_directory(
                            action.type, invocation, action.signature.outputs)
                        path.mkdir(parents=True)
                        pool._write_invocation(path / 'invocation.yaml', {
                            'invocation': identity,
                            'uuids': {name: str(output.uuid) for name, output
                                      in legacy._asdict().items()},
                        })

                    with pool:
                        call = Context().get_action('dummy_plugin', action.id)
                        first = call(data)
                        second = call(data)
                        cache.garbage_collection()

                    for old, fresh, recycled in zip(legacy, first, second):
                        self.assertNotEqual(fresh.uuid, old.uuid)
                        self.assertEqual(recycled.uuid, fresh.uuid)
                        self.assertEqual(pool.load(str(old.uuid)).uuid,
                                         old.uuid)
                        execution = load_action_yaml(
                            fresh._archiver.path)['execution']
                        self.assertEqual(execution['attempt'], 1)

    def test_asynchronous_child_cache_hit_returns_a_completed_future(self):
        action = self.plugin.methods['no_input_method']
        with TemporaryDirectory() as directory:
            cache = Cache(os.path.join(directory, 'cache'))
            with cache.create_pool('recycle'):
                cached = Context().get_action('dummy_plugin', action.id)()
                call = AsynchronousContext().get_action('dummy_plugin',
                                                        action.id)
                with patch.object(AsynchronousContext, '_dispatch_action_',
                                  side_effect=AssertionError(
                                      'Cache hit dispatched the action')):
                    future = call()

        self.assertIsInstance(future, Future)
        self.assertTrue(future.done())
        self.assertEqual(future.result().out.uuid, cached.out.uuid)

    def test_asynchronous_preserves_dispatch_future(self):
        action = self.plugin.methods['no_input_method']
        future = Future()
        with patch.object(AsynchronousContext, '_dispatch_action_',
                          return_value=future):
            self.assertIs(action.asynchronous(), future)

    def test_scalar_recycling_does_not_scan_the_pool(self):
        action = self.plugin.methods['no_input_method']
        with TemporaryDirectory() as directory:
            cache = Cache(os.path.join(directory, 'cache'))
            pool = cache.create_pool('recycle')
            with pool:
                first = action()
            with (
                patch.object(pool, 'get_data',
                             side_effect=AssertionError('Scanned pool')),
                pool,
            ):
                second = action()
        self.assertEqual(first.out.uuid, second.out.uuid)

    def test_recycling_uses_artifact_uuids_in_sets(self):
        action = self.plugin.methods['variadic_input_method']
        data = Artifact.import_data(IntSequence1, [1])
        left = Artifact.import_data(SingleInt, 2)
        right = Artifact.import_data(SingleInt, 3)
        with TemporaryDirectory() as directory:
            cache = Cache(os.path.join(directory, 'cache'))
            with cache.create_pool('recycle'):
                first = action([data], {left, right}, {4}).output
                with patch.object(action, '_callable',
                                  side_effect=AssertionError('Cache miss')):
                    second = action([data], {right, left}, {4}).output

        self.assertEqual(first.uuid, second.uuid)

    def test_actions_reject_empty_collection_outputs(self):
        data = Artifact.import_data(SingleInt, 1)
        calls = (
            (self.plugin.methods['list_of_ints'], ([data],)),
            (self.plugin.pipelines['de_facto_list_pipeline'], ()),
        )
        for action, args in calls:
            with (
                self.subTest(action=action.id),
                patch.object(action, '_callable', return_value=[]),
                self.assertRaisesRegex(TypeError,
                                       "Output 'output'.*empty collection"),
            ):
                action(*args)

    def test_asynchronous_cache_hit_returns_a_completed_future(self):
        action = self.plugin.methods['no_input_method']
        with TemporaryDirectory() as directory:
            cache = Cache(os.path.join(directory, 'cache'))
            with cache.create_pool('recycle'):
                cached = action()
                with patch.object(AsynchronousContext, '_dispatch_action_',
                                  side_effect=AssertionError('Dispatched')):
                    future = action.asynchronous()

                self.assertIsInstance(future, Future)
                self.assertTrue(future.done())
                self.assertEqual(future.result().out.uuid, cached.out.uuid)

    def test_recycle_uses_reserved_uuid_before_artifact(self):
        artifact = Artifact.import_data(IntSequence1, [1, 2, 3])
        index = Future()
        pending = PendingArtifact(
            Future(), None, IntSequence1, coordinate_index=index,
            reserved_uuid=artifact.uuid)

        with TemporaryDirectory() as directory:
            cache = Cache(os.path.join(directory, 'cache'))
            with cache.create_pool('recycle'):
                call = Context().get_action('dummy_plugin', 'split_ints')
                cached = call(artifact)
                recycled = call(pending)

                self.assertFalse(index.done())
                self.assertFalse(pending._future_.done())
                self.assertEqual(recycled.left.uuid, cached.left.uuid)
                self.assertEqual(recycled.right.uuid, cached.right.uuid)

    def test_unreserved_pending_input_bypasses_recycling(self):
        action = self.plugin.methods['split_ints']
        pending = PendingArtifact(Future(), None, IntSequence1)
        deferred = Results._from_future(Future(), action.signature.outputs)
        with TemporaryDirectory() as directory:
            cache = Cache(os.path.join(directory, 'cache'))
            with cache.create_pool('recycle'), patch.object(
                Context, '_dispatch_action_', return_value=deferred,
            ) as dispatch:
                self.assertIs(action(pending), deferred)

        (frame,), _ = dispatch.call_args
        self.assertIs(frame.bound_arguments['ints'], pending)
        self.assertIsNone(frame.publication_claim)

    def test_invalid_input_raises_with_a_named_pool(self):
        with TemporaryDirectory() as directory:
            cache = Cache(os.path.join(directory, 'cache'))
            with cache.create_pool('recycle'):
                call = Context().get_action('dummy_plugin', 'split_ints')
                wrong_type = PendingArtifact(Future(), None, Mapping)
                for value in ('invalid input', wrong_type):
                    with (
                        self.subTest(input_type=type(value).__name__),
                        self.assertRaisesRegex(TypeError, "Parameter 'ints'"),
                    ):
                        call(value)

    def test_deferred_dispatch_binds_before_evaluating(self):
        dispatched = []

        class DeferredContext(Context):
            def _dispatch_action_(self, frame):
                future = Future()
                dispatched.append((frame, future))
                return Results._from_future(future, frame.output_types)

        action = self.plugin.methods['split_ints']
        artifact = Artifact.import_data(IntSequence1, [1, 2, 3])
        call = action._outer_bind(lambda: DeferredContext(action))
        proxy = PendingArtifact(Future(), None, IntSequence1)

        for argument in (artifact, proxy):
            with self.subTest(argument=type(argument).__name__):
                dispatched.clear()
                results = call(argument)
                (frame, future), = dispatched
                self.assertIs(frame.bound_arguments['ints'], argument)
                self.assertIsNone(frame.transformed_arguments)
                self.assertEqual(results.left.type, IntSequence1)
                self.assertFalse(future.done())

                frame.bound_arguments['ints'] = artifact
                with patch.object(
                    action.signature, 'solve_output',
                    side_effect=AssertionError(
                        'Evaluation tried to solve output types'),
                ):
                    future.set_result(frame())
                self.assertEqual(results.left.view(list), [1])
                self.assertEqual(frame.provenance.inputs['ints'],
                                 str(artifact.uuid))
                with self.assertRaisesRegex(RuntimeError, 'finished frame'):
                    frame()

    def test_visualizer_directory_is_cleaned_when_callable_fails(self):
        directories = []

        def fail(output_dir):
            directories.append(output_dir)
            self.assertTrue(os.path.isdir(output_dir))
            raise ValueError('failed')

        action = self.plugin.visualizers['no_input_viz']
        with patch.object(action, '_callable', fail):
            with self.assertRaisesRegex(ValueError, 'failed'):
                action()

        self.assertEqual(len(directories), 1)
        self.assertFalse(os.path.exists(directories[0]))

    def test_serialized_frame_resumes_application_without_rebinding(self):
        @contextmanager
        def bind_state(frame):
            frame.request_label = 'bound in the caller'
            yield

        @contextmanager
        def consume_state(frame):
            assert frame.request_label == 'bound in the caller'
            yield

        def reject_rebind(frame):
            raise AssertionError('The restored frame rebound its arguments')

        class SerializingContext(Context):
            outer_bind_wrappers = (bind_state, *Context.outer_bind_wrappers)
            inner_apply_wrappers = (consume_state,)

            def _dispatch_action_(self, frame):
                worker = dill.loads(dill.dumps(frame))
                assert worker.current_phase is FramePhase.OUTER_BIND
                assert worker.next_phase is FramePhase.INNER_APPLY
                with patch.object(worker.action, 'outer_bind_wrappers',
                                  (reject_rebind,)):
                    return Context._dispatch_action_(worker.ctx, worker)

        action = self.plugin.methods['split_ints']
        artifact = Artifact.import_data(IntSequence1, [1, 2, 3])
        call = action._outer_bind(lambda: SerializingContext(action))
        results = call(artifact)
        self.assertEqual(results.left.view(list), [1])
        self.assertEqual(results.right.view(list), [2, 3])


if __name__ == '__main__':
    unittest.main()
