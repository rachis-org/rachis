# ----------------------------------------------------------------------------
# Copyright (c) 2016-2026, QIIME 2 development team.
#
# Distributed under the terms of the Modified BSD License.
#
# The full license is in the file LICENSE, distributed with this software.
# ----------------------------------------------------------------------------

from contextlib import contextmanager, nullcontext
from concurrent.futures import Future
import csv
import json
from datetime import datetime, timedelta, timezone
from functools import partial
import os
from tempfile import TemporaryDirectory
from threading import Event, current_thread
from types import SimpleNamespace
from typing import Annotated
from unittest.mock import patch
from uuid import uuid4

from parsl import Config
from parsl.dataflow.errors import DependencyError
from parsl.executors import ThreadPoolExecutor
from parsl.serialize import (
    deserialize, pack_apply_message, serialize, unpack_apply_message,
)
import pandas as pd
import pytest
import dill
import yaml

from rachis import Artifact, Coord, ForEach, Metadata
from rachis.core.archive import Archiver, ImportProvenanceCapture
from rachis.core.cache import Cache
from rachis.core.testing.format import OldMappingDirFmt
from rachis.core.testing.type import AssignmentScores, Mapping
from rachis.core.testing.util import get_dummy_plugin
from rachis.core.util import load_action_yaml
from rachis.plugin import CaptureHolder, Int, Str
from rachis.plugin import Metadata as MetadataType
from rachis.plugin.plugin import TransformerRecord
from rachis.sdk import MappedMethod, PluginManager, Results
from rachis.sdk.action import FramePhase
from rachis.sdk.context import Context, ParallelContext
from rachis.sdk.context.parallel import _submit_app
from rachis.sdk.futures import after_all, as_future
from rachis.sdk.mapped import ProxyCell, coordinate_index
from rachis.sdk.parallel_config import ParallelConfig
from rachis.sdk.proxy import ProxyArtifact
from rachis.sdk.recycle import InvocationLease, OutputPublisher, _invocation


class SerializingExecutor(ThreadPoolExecutor):
    def submit(self, func, resource_specification, *args, **kwargs):
        message = pack_apply_message(func, args, kwargs)
        func, args, kwargs = unpack_apply_message(message)

        def execute():
            # A thread executor returns Python objects directly. A remote
            # Parsl worker serializes its return value for the coordinator.
            # Round-trip it here to check that staged view openers and
            # provenance can cross that boundary too.
            return deserialize(serialize(func(*args, **kwargs)))

        return super().submit(execute, resource_specification)


class ObservedParallelContext(ParallelContext):
    @classmethod
    @contextmanager
    def observe(cls, config, wrapper):
        # Child contexts and serialized frames look up the hook on this class.
        with (patch.object(cls, 'inner_apply_wrappers', (wrapper,)),
              ParallelConfig(config), cls() as ctx):
            yield ctx


def _coordinate_records(artifact, *axes):
    records = (artifact._archiver.provenance_dir / 'action'
               / 'cell-coordinates.tsv')
    with records.open() as stream:
        return [
            tuple(row[column] for column in (*axes, 'attempt', 'outcome'))
            for row in csv.DictReader(stream, delimiter='\t')
        ]


@pytest.mark.parametrize('capture_type', [CaptureHolder, CaptureHolder[int]])
def test_mapped_method_rejects_capture_holder_parameters(capture_type):
    def capture_seed(
        data: Annotated[str, ForEach['sample']], seed: capture_type = None,
    ) -> Annotated[str, ForEach['sample']]:
        return data

    plugin = get_dummy_plugin()
    with pytest.raises(TypeError, match='Mapped methods.*CaptureHolder.*seed'):
        plugin.methods.register_function(
            capture_seed, inputs={'data': Mapping}, parameters={'seed': Int},
            outputs={'output': Mapping}, name='Capture a seed', description='',
        )


def test_mapped_output_coverage_defaults_to_matched():
    def copy_samples(
        data: Annotated[str, ForEach['sample':]],
    ) -> Annotated[str, ForEach['sample']]:
        return data

    plugin = get_dummy_plugin()
    with patch.dict(plugin.methods):
        plugin.methods.register_function(
            copy_samples, inputs={'data': Mapping}, parameters={},
            outputs={'output': Mapping}, name='Copy samples', description='',
        )
        method = plugin.methods['copy_samples']
        assert method.signature.input_patterns['data'] == ForEach['sample':]
        assert method.signature.output_patterns['output'] == ForEach['sample']
        data = Artifact.import_data('Mapping', {'s1': '4'})
        assert method(data).output.view(dict) == {'s1': '4'}


def test_per_output_filtering():
    plugin = get_dummy_plugin()
    data = Artifact.import_data('Mapping', {'s1': '4', 's2': '-5'})
    method = plugin.methods['filter_samples']
    assert isinstance(method, MappedMethod)
    offset = timedelta(hours=5, minutes=30)
    with patch('rachis.core.archive.provenance.tzlocal.get_localzone',
               return_value=timezone(offset)):
        before = datetime.now(timezone.utc)
        retained, all_samples = method(data)
        after = datetime.now(timezone.utc)
    assert retained.view(dict) == {'s1': '4'}
    assert all_samples.view(dict) == {'s1': '4', 's2': '-5'}
    action_dir = retained._archiver.provenance_dir / 'action'
    records = action_dir / 'cell-coordinates.tsv'
    header, *rows = records.read_text().splitlines()
    assert header == 'sample\tattempt\toutcome\tstart\tend'
    assert [row.split('\t')[:3] for row in rows] == [
        ['s1', '1', 'completed'], ['s2', '1', 'filtered'],
    ]
    all_records = (all_samples._archiver.provenance_dir / 'action'
                   / 'cell-coordinates.tsv')
    assert [row.split('\t')[3:] for row in rows] == [
        row.split('\t')[3:] for row in all_records.read_text().splitlines()[1:]
    ]
    for row in rows:
        start, end = map(datetime.fromisoformat, row.split('\t')[3:])
        assert start.utcoffset() == end.utcoffset() == offset
        assert before <= start <= end <= after


def test_cell_coordinates_do_not_overwrite_coordinates_metadata(tmp_path):
    def copy_samples(
        data: Annotated[str, ForEach['sample']], coordinates: Metadata,
    ) -> Annotated[str, ForEach['sample']]:
        return data

    source = tmp_path / 'metadata.tsv'
    source.write_text('sample-id\tlocation\ns1\tnorth\n')
    metadata = Metadata.load(source)
    data = Artifact.import_data(Mapping, {'s1': '4'})
    plugin = get_dummy_plugin()
    with patch.dict(plugin.methods):
        plugin.methods.register_function(
            copy_samples, inputs={'data': Mapping},
            parameters={'coordinates': MetadataType},
            outputs={'output': Mapping}, name='Copy samples', description='',
        )
        output = plugin.methods['copy_samples'](data, metadata).output

    action_dir = output._archiver.provenance_dir / 'action'
    assert Metadata.load(action_dir / 'coordinates.tsv') == metadata
    action = load_action_yaml(output._archiver.path)
    records = action['execution']['coordinates']['records']
    assert records == 'cell-coordinates.tsv'
    header, row = (action_dir / records).read_text().splitlines()
    assert header == 'sample\tattempt\toutcome\tstart\tend'
    assert row.split('\t')[:3] == ['s1', '1', 'completed']


@pytest.mark.parametrize('parallel', [False, True])
def test_filtered_metadata_joins_composite_coordinates(tmp_path, parallel):
    def label_scores(
        scores: Annotated[str, ForEach['student', 'assignment']],
        metadata: Annotated[Metadata, ForEach['id':'assignment']],
    ) -> Annotated[str, ForEach['student', 'assignment']]:
        assignment, = metadata.ids
        label = metadata.get_column('label').to_series().loc[assignment]
        return f'{scores}:{label}'

    def select_scores(ctx, scores, metadata, where):
        select = ctx.get_action('dummy_plugin', 'label_scores')
        selected = metadata.filter_ids(metadata.get_ids(where=where))
        (result,) = select(scores, selected)
        return result

    metadata = Metadata(pd.DataFrame(
        {'label': ['keep', 'drop', 'keep']},
        index=pd.Index(['a1', 'a2', 'unused'], name='id'),
    ))
    scores = Artifact.import_data(
        AssignmentScores, {'s1/a1': '4', 's1/a2': '5', 's2/a1': '6'},
    )
    plugin = get_dummy_plugin()
    with patch.dict(plugin.methods), patch.dict(plugin.pipelines):
        plugin.methods.register_function(
            label_scores, inputs={'scores': AssignmentScores},
            parameters={'metadata': MetadataType},
            outputs={'output': AssignmentScores}, name='Label scores',
            description='',
        )
        plugin.pipelines.register_function(
            select_scores, inputs={'scores': AssignmentScores},
            parameters={'metadata': MetadataType, 'where': Str},
            outputs={'output': AssignmentScores}, name='Select scores',
            description='',
        )
        pipeline = plugin.pipelines['select_scores']
        where = "label = 'keep'"
        if parallel:
            executor = SerializingExecutor(label='default', max_threads=2)
            config = Config(
                executors=[executor],
                run_dir=str(tmp_path),
            )
            with ParallelConfig(config):
                output = pipeline.parallel(scores, metadata, where).output
                observed = output.view(dict)
        else:
            observed = pipeline(scores, metadata, where).output.view(dict)

    assert observed == {'s1/a1': '4:keep', 's2/a1': '6:keep'}


def test_mapped_provenance_appends_axis_and_cell_transformations():
    def read_score(score: str) -> int:
        return int(score)

    def write_score(score: int) -> str:
        return str(score)

    def increment(
        data: Annotated[int, ForEach['sample']],
    ) -> Annotated[int, ForEach['sample']]:
        return data + 1

    old = OldMappingDirFmt()
    old.mapping.write_data({'s1': '4', 's2': '5'}, dict)
    data = Artifact._from_archiver(Archiver.from_data(
        Mapping, OldMappingDirFmt, data_initializer=old.path._move_or_copy,
        provenance_capture=ImportProvenanceCapture()))
    plugin = get_dummy_plugin()
    transformers = {
        str: {int: TransformerRecord(read_score, plugin, ())},
        int: {str: TransformerRecord(write_score, plugin, ())},
    }
    with (
        patch.dict(plugin.methods),
        patch.dict(PluginManager().transformers, transformers),
        patch.object(Artifact, '_axis', autospec=True,
                     side_effect=Artifact._axis) as open_axis,
    ):
        plugin.methods.register_function(
            increment, inputs={'data': Mapping}, parameters={},
            outputs={'output': Mapping}, name='Increment', description='')
        output = plugin.methods['increment'](data).output
    assert open_axis.call_count == 1
    assert output.view(dict) == {'s1': '5', 's2': '6'}
    action = output._archiver.provenance_dir / 'action' / 'action.yaml'
    provenance = action.read_text().split('transformers:', 1)[1]
    assert provenance.index('from: OldMappingDirFmt') < provenance.index(
        'from: builtins:str')
    assert provenance.index('from: builtins:int') < provenance.index(
        'from: MappingDirectoryFormat')


def test_transformer_recorders_append_and_forks_own_their_lists():
    capture = ImportProvenanceCapture()
    record = capture.transformation_recorder('return')
    record(None, 'outer', None, 'axis', None)
    first = capture.fork()
    second = capture.fork()
    first.transformation_recorder('return')(None, 'axis', None, 'cell', None)
    assert [record['to'] for record in first.transformers['return']] == [
        'axis', 'cell']
    assert [record['to'] for record in second.transformers['return']] == [
        'axis']


@pytest.mark.parametrize('binding', ['student', 'assignment'])
@pytest.mark.parametrize('coverage', ['matched', 'optional', 'required'])
@pytest.mark.parametrize('score_coverage', ['matched', 'required'])
def test_subset_input_broadcasts_over_composite_coordinates(
    binding, coverage, score_coverage,
):
    observed = []

    def add_offset(
        offset: Annotated[str | None, ForEach['sample':binding:coverage]],
        data: Annotated[str, ForEach[
            'student'::score_coverage, 'assignment'::score_coverage]],
    ) -> Annotated[str, ForEach['student', 'assignment']]:
        observed.append((data, offset))
        return str(int(data) + (0 if offset is None else int(offset)))

    plugin = get_dummy_plugin()
    scores = {'s1/a1': '4', 's1/a2': '5', 's2/a1': '6'}
    offsets = {'s1' if binding == 'student' else 'a1': '10', 'unused': '99'}
    index = 0 if binding == 'student' else 1
    with patch.dict(plugin.methods):
        plugin.methods.register_function(
            add_offset, inputs={'offset': Mapping, 'data': AssignmentScores},
            parameters={}, outputs={'output': AssignmentScores},
            name='Broadcast an offset', description='',
        )
        method = plugin.methods['add_offset']
        data = Artifact.import_data('AssignmentScores', scores)
        offset = Artifact.import_data('Mapping', offsets)
        if coverage == 'required':
            with pytest.raises(ValueError, match='Required inputs.*offset'):
                method(offset, data)
            assert observed == []
            offsets['s2' if binding == 'student' else 'a2'] = '20'
            offset = Artifact.import_data('Mapping', offsets)
        output = method(offset, data).output

    expected = {}
    expected_calls = []
    for coordinate, value in scores.items():
        amount = offsets.get(coordinate.split('/')[index])
        if amount is None and coverage == 'matched':
            continue
        expected[coordinate] = str(
            int(value) + (0 if amount is None else int(amount)))
        expected_calls.append((value, amount))
    assert output.view(dict) == expected
    assert observed == expected_calls


def test_disjoint_input_bindings_still_form_a_product():
    def add_offsets(
        data: Annotated[str, ForEach['sample':'student']],
        offset: Annotated[str, ForEach['sample':'assignment']],
    ) -> Annotated[str, ForEach['student', 'assignment']]:
        return str(int(data) + int(offset))

    plugin = get_dummy_plugin()
    with patch.dict(plugin.methods):
        plugin.methods.register_function(
            add_offsets, inputs={'data': Mapping, 'offset': Mapping},
            parameters={}, outputs={'output': AssignmentScores},
            name='Add independent offsets', description='',
        )
        data = Artifact.import_data('Mapping', {'s1': '4', 's2': '5'})
        offset = Artifact.import_data('Mapping', {'a1': '10', 'a2': '20'})
        output = plugin.methods['add_offsets'](data, offset).output
    assert output.view(dict) == {
        's1/a1': '14', 's1/a2': '24', 's2/a1': '15', 's2/a2': '25',
    }


def test_empty_product_still_checks_required_coverage():
    def join_scores(
        assignments: Annotated[int, ForEach['assignment']],
        left: Annotated[str, ForEach['sample':'student':'required']],
        right: Annotated[str, ForEach['sample':'student':'required']],
    ) -> Annotated[str, ForEach['student', 'assignment']]:
        pytest.fail('an empty product should have no cells')

    plugin = get_dummy_plugin()
    with patch.dict(plugin.methods):
        plugin.methods.register_function(
            join_scores, inputs={'left': Mapping, 'right': Mapping},
            parameters={'assignments': Int},
            outputs={'output': AssignmentScores},
            name='Join scores', description='',
        )
        left = Artifact.import_data('Mapping', {'s1': '4'})
        right = Artifact.import_data('Mapping', {'s2': '5'})
        method = plugin.methods['join_scores']
        with pytest.raises(ValueError, match=r"Required inputs .*right.*s1"):
            method(0, left, right)
        assert method(0, left, left).output.view(dict) == {}


def test_mapped_method_runs_in_parallel_without_a_pipeline(tmp_path):
    data = Artifact.import_data('Mapping', {'s1': '4', 's2': '-5'})
    method = get_dummy_plugin().methods['increment_samples']
    config = Config(
        executors=[SerializingExecutor(label='default', max_threads=2)],
        run_dir=str(tmp_path),
    )

    with ParallelConfig(config):
        result = method.parallel(data, 2)._result()

    assert result.output.view(dict) == {'s1': '6', 's2': '-3'}


def test_cell_context_exits_before_staging_outputs():
    plugin = get_dummy_plugin()
    method = plugin.methods['increment_samples']
    observed = []
    events = []

    @contextmanager
    def observe(frame):
        assert frame.current_phase is FramePhase.INNER_APPLY
        assert frame.next_phase is FramePhase.FINISHED
        yield
        assert frame.current_phase is FramePhase.INNER_APPLY
        assert all(not path.exists() for path in frame.staging_paths.values())
        observed.append(frame.results)
        events.append(frame.coordinate.sample)

    @contextmanager
    def observe_invocation(frame):
        assert frame.current_phase is FramePhase.INNER_BIND
        assert all(coord is cell.coordinate
                   for coord, cell in frame.cells.items())
        assert all(cell.current_phase is None
                   and cell.next_phase is FramePhase.INNER_APPLY
                   for cell in frame.cells.values())
        events.append('mapped-enter')
        yield
        assert frame.current_phase is FramePhase.INNER_BIND
        assert len(frame.cell_futures) == 2
        assert all(future.done() for future in frame.cell_futures.values())
        events.append('mapped-exit')

    class ObservedContext(Context):
        inner_bind_wrappers = (observe_invocation,)
        inner_apply_wrappers = (observe,)

    data = Artifact.import_data('Mapping', {'s1': '4', 's2': '5'})
    call = method._outer_bind(lambda: ObservedContext(method))
    result = call(data, 1)
    assert result.output.view(dict) == {'s1': '5', 's2': '6'}
    assert observed == ['5', '6']
    assert events == ['mapped-enter', 's1', 's2', 'mapped-exit']


def test_synchronous_child_owns_its_mapped_workspace():
    method = get_dummy_plugin().methods['increment_samples']
    data = Artifact.import_data('Mapping', {'s1': '4'})
    directories = []

    @contextmanager
    def observe_workspace(frame):
        directories.append(frame.directory)
        yield

    call = Context().get_action('dummy_plugin', 'increment_samples')
    with patch.object(method, 'inner_bind_wrappers',
                      (*method.inner_bind_wrappers, observe_workspace)):
        result = call(data, 1)

    assert result.output.view(dict) == {'s1': '5'}
    directory, = directories
    assert not directory.exists()


def test_deferred_cells_gather_locally_and_keep_their_workspace():
    method = get_dummy_plugin().methods['increment_samples']
    data = Artifact.import_data('Mapping', {'s1': '4', 's2': '5'})
    pending = []

    class DeferredContext(Context):
        def _dispatch_action_(self, frame):
            return frame()

        def _dispatch_cells_(self, cells):
            futures = {}
            for coord, cell in cells.items():
                future = futures[coord] = Future()
                pending.append((cell, future))
            return futures

    with DeferredContext() as ctx:
        with DeferredContext(method, parent=ctx) as child:
            result = method._outer_bind(lambda: child)(data, 1)
            completion, = Results._futures(result)
            try:
                assert not completion.done()
                staged, = pending[0][0].staging_paths.values()
                directory = staged.parent
                assert directory.is_relative_to(ctx.cache.get_tmp_path())
                assert directory.parent.parent.name == 'attempts'
                assert directory.is_dir()
            finally:
                for cell, future in reversed(pending):
                    outcome = as_future(cell)
                    if outcome.exception() is not None:
                        future.set_exception(outcome.exception())
                    else:
                        future.set_result(outcome.result())
        completed = completion.result(timeout=5)
        assert completed.output.view(dict) == {'s1': '5', 's2': '6'}
        assert directory.parents[2].name == str(completed.output.uuid)
        assert directory.is_dir()
    assert not directory.exists()


@pytest.mark.parametrize('recycle', [False, True])
def test_serialized_cells_resume_at_evaluation(tmp_path, recycle):
    def run_cell(cell):
        worker = dill.loads(dill.dumps(cell))
        return dill.loads(dill.dumps(worker()))

    class SerializingContext(Context):
        def _dispatch_cells_(self, cells):
            return {coord: as_future(partial(run_cell, cell))
                    for coord, cell in cells.items()}

    method = get_dummy_plugin().methods['increment_samples']
    old = OldMappingDirFmt()
    old.mapping.write_data({'s1': '4', 's2': '5'}, dict)
    data = Artifact._from_archiver(Archiver.from_data(
        Mapping, OldMappingDirFmt, data_initializer=old.path._move_or_copy,
        provenance_capture=ImportProvenanceCapture()))
    cache = Cache(tmp_path / 'cache')
    pool = cache.create_pool('recycle') if recycle else nullcontext()
    with pool:
        call = method._outer_bind(lambda: SerializingContext(method))
        assert call(data, 1).output.view(dict) == {'s1': '5', 's2': '6'}


@pytest.mark.parametrize('named_pool', [False, True])
def test_parsl_plans_ready_coordinates_before_broadcast_inputs_arrive(
    tmp_path, named_pool,
):
    source = Future()
    broadcast = Future()
    planned = Event()
    planning_threads = []
    cell_threads = []

    def add_offsets(
        data: Annotated[str, ForEach['sample']], offsets: dict,
    ) -> Annotated[str, ForEach['sample']]:
        cell_threads.append(current_thread())
        return str(int(data) + int(offsets['amount']))

    @contextmanager
    def observe_plan(frame):
        assert source.done()
        planning_threads.append(current_thread())
        planned.set()
        yield

    plugin = get_dummy_plugin()
    data = Artifact.import_data(Mapping, {'s1': '4', 's2': '5'})
    offsets = Artifact.import_data(Mapping, {'amount': '10'})
    with patch.dict(plugin.methods):
        plugin.methods.register_function(
            add_offsets, inputs={'data': Mapping, 'offsets': Mapping},
            parameters={}, outputs={'output': Mapping},
            name='Add offsets to samples', description='',
        )
        method = plugin.methods['add_offsets']
        pool = (Cache(tmp_path / 'cache').create_pool('recycle')
                if named_pool else nullcontext())
        with (
            patch.object(method, 'inner_bind_wrappers',
                         (*method.inner_bind_wrappers, observe_plan)),
            pool,
            ParallelConfig(),
            ParallelContext(None) as ctx,
        ):
            try:
                call = ctx.get_action('dummy_plugin', method.id)
                result = call(ProxyArtifact(source, None, Mapping),
                              ProxyArtifact(broadcast, None, Mapping))
                assert not planned.is_set()
                source.set_result(data)
                assert planned.wait(timeout=5)
                assert not cell_threads
            finally:
                if not source.done():
                    source.set_result(data)
                broadcast.set_result(offsets)

        assert result.output.view(dict) == {'s1': '14', 's2': '15'}
        assert len(cell_threads) == 2
        planner, = planning_threads
        assert planner not in cell_threads


def test_cell_workspace_is_removed_when_evaluation_fails():
    method = get_dummy_plugin().methods['increment_samples']
    data = Artifact.import_data('Mapping', {'s1': '4'})
    workspaces = []

    @contextmanager
    def observe(frame):
        workspaces.extend(path.parent for path in frame.staging_paths.values())
        yield

    class ObservedContext(Context):
        inner_apply_wrappers = (observe,)

    with patch.object(method, '_callable', side_effect=ValueError('failure')):
        with pytest.raises(RuntimeError, match='Mapped cell.*s1.*failure'):
            method._outer_bind(lambda: ObservedContext(method))(data, 1)
    assert workspaces
    assert all(not path.exists() for path in workspaces)


@pytest.mark.parametrize('through_pipeline', [False, True])
def test_parsl_streams_cells_through_the_dag(through_pipeline):
    plugin = get_dummy_plugin()
    pipeline = plugin.pipelines['mapped_sample_pipeline']
    data = Artifact.import_data('Mapping', {'s1': '4', 's2': '-5', 's3': '8'})
    downstream_committed = Event()
    order = []
    invocations = []

    def retain_samples(ctx, data):
        filter_samples = ctx.get_action('dummy_plugin', 'filter_samples')
        return filter_samples(data).all_samples

    def increment_retained(ctx, data):
        if through_pipeline:
            retained, = ctx.get_action('dummy_plugin', 'retain_samples')(data)
        else:
            retained = retain_samples(ctx, data)
        increment = ctx.get_action('dummy_plugin', 'increment_samples')
        intermediate, = increment(retained, 1)
        return increment(intermediate, 2).output

    @contextmanager
    def observe_invocation(frame):
        yield
        results = frame.results
        assert isinstance(results, Results)
        for output in results:
            assert isinstance(output, ProxyArtifact)
        invocations.append(frame.action.id)
        if (frame.action.id == 'increment_samples'
                and frame.bound_arguments['amount'] == 2):
            index = results.output._coordinate_index.result()[1]
            ready = index[Coord(sample='s1')].future
            ready.add_done_callback(mark_committed)

    def mark_committed(future):
        future.result()
        order.append('third-stage s1')
        downstream_committed.set()

    @contextmanager
    def observe_cell(frame):
        if (frame.action.id == 'filter_samples'
                and frame.coordinate.sample == 's3'):
            # Hold s3 at the producer until the third stage finishes s1.
            assert downstream_committed.wait(timeout=10), (
                'downstream s1 waited for producer s3')
            order.append('producer s3')
        yield

    with patch.dict(plugin.pipelines), TemporaryDirectory() as run_dir:
        plugin.pipelines.register_function(
            retain_samples, inputs={'data': Mapping}, parameters={},
            outputs={'retained': Mapping}, name='Retain samples',
            description='',
        )
        config = Config(
            executors=[SerializingExecutor(label='default', max_threads=3)],
            run_dir=run_dir,
        )
        with (patch.object(pipeline, '_callable', increment_retained),
              patch.object(MappedMethod, 'inner_bind_wrappers',
                           (observe_invocation,
                            *MappedMethod.inner_bind_wrappers)),
              ObservedParallelContext.observe(config, observe_cell) as ctx):
            result = ctx.get_action('dummy_plugin', pipeline.id)(data).output

    assert order == ['third-stage s1', 'producer s3']
    assert invocations == [
        'filter_samples', 'increment_samples', 'increment_samples']
    assert result.view(dict) == {'s1': '7', 's2': '-2', 's3': '11'}


@pytest.mark.parametrize('through_alias', [False, True])
def test_mapped_recycle_reuses_cells_with_pending_inputs(tmp_path,
                                                       through_alias):
    cache = Cache(tmp_path / 'cache')
    data = Artifact.import_data(Mapping, {'s1': '4', 's2': '-5', 's3': '6'})
    plugin = get_dummy_plugin()
    filter_samples = plugin.methods['filter_samples']
    increment_samples = plugin.methods['increment_samples']
    filter_cell = filter_samples._callable
    increment_cell = increment_samples._callable
    produced = []
    consumed = []
    release = Event()
    fail = True

    def select(data):
        produced.append(data)
        if data == '6' and fail:
            assert release.wait(timeout=10)
            raise ValueError('retry s3')
        return filter_cell(data)

    def increment(data, amount):
        consumed.append(data)
        return increment_cell(data, amount)

    def relay_samples(ctx, data):
        select = ctx.get_action('dummy_plugin', 'filter_samples')
        return select(data).all_samples

    def bind(ctx):
        if through_alias:
            relay = ctx.get_action('dummy_plugin', 'relay_samples')
            source = relay(data).output
        else:
            select = ctx.get_action('dummy_plugin', 'filter_samples')
            source = select(data).all_samples
        increment = ctx.get_action('dummy_plugin', 'increment_samples')
        return source, increment(source, 1).output

    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=4)],
        run_dir=str(tmp_path / 'parsl'),
    )
    with (patch.dict(plugin.pipelines),
          patch.object(filter_samples, '_callable', select),
          patch.object(increment_samples, '_callable', increment),
          ParallelConfig(config)):
        plugin.pipelines.register_function(
            relay_samples, inputs={'data': Mapping}, parameters={},
            outputs={'output': Mapping}, name='Relay samples', description='',
        )
        with cache.create_pool('recycle'):
            with (pytest.raises(RuntimeError, match='retry s3'),
                  ParallelContext() as ctx):
                source, output = bind(ctx)
                try:
                    _, cells, _ = output._coordinate_index.result(timeout=5)
                    uuids = source._reserved_uuid, output._reserved_uuid
                    assert all(uuids)
                    for sample in ('s1', 's2'):
                        cells[Coord(sample=sample)].future.result(timeout=5)
                    assert not source._future_.done()
                finally:
                    release.set()

        assert sorted(produced) == ['-5', '4', '6']
        assert sorted(consumed) == ['-5', '4']
        cache.garbage_collection()
        produced.clear()
        consumed.clear()
        fail = False

        with (cache.create_pool('recycle', reuse=True),
              ParallelContext() as ctx):
            source, output = bind(ctx)
            assert (source.uuid, output.uuid) == uuids
            incremented = output.result()
            assert incremented.view(dict) == {
                's1': '5', 's2': '-4', 's3': '7',
            }
            select = ctx.get_action('dummy_plugin', 'filter_samples')
            selected = select(data)
            retained = selected.retained.result()
            assert retained.view(dict) == {
                's1': '4', 's3': '6',
            }
            assert _coordinate_records(retained, 'sample') == [
                ('s1', '1', 'completed'),
                ('s2', '1', 'filtered'),
                ('s3', '2', 'completed'),
            ]
            assert _coordinate_records(
                selected.all_samples.result(), 'sample',
            ) == [
                ('s1', '1', 'completed'),
                ('s2', '1', 'completed'),
                ('s3', '2', 'completed'),
            ]
            # The failed dependency stopped the first downstream s3 from
            # evaluating its cell, so its successful evaluation is attempt 1.
            assert _coordinate_records(incremented, 'sample') == [
                ('s1', '1', 'completed'),
                ('s2', '1', 'completed'),
                ('s3', '1', 'completed'),
            ]

        assert produced == ['6']
        assert consumed == ['6']
        cache.remove('recycle')
        assert not (cache.path / 'mapped' / 'recycle').exists()


def test_recycle_starts_a_new_journal_for_an_unrecorded_execution(tmp_path):
    cache = Cache(tmp_path / 'cache')
    data = Artifact.import_data(Mapping, {'s1': '4'})
    action = get_dummy_plugin().methods['increment_samples']
    arguments = {'data': data, 'amount': 1}
    pool = cache.create_pool('recycle')
    directory, identity = pool._invocation_directory(
        action.type, _invocation(action, arguments),
        action.signature.solve_output(**arguments))
    directory.mkdir(parents=True)
    pool._write_invocation(directory / 'invocation.yaml', {
        'invocation': identity, 'uuids': {'output': str(data.uuid)},
    })
    old_journal = directory / 'cell-commits.jsonl'
    old_journal.write_text(json.dumps({'cells': []}) + '\n')

    with pool:
        call = Context().get_action('dummy_plugin', 'increment_samples')
        result = call(data, 1)
        assert call(data, 1).output.uuid == result.output.uuid

    assert result.output.view(dict) == {'s1': '5'}
    assert old_journal.read_text() == json.dumps({'cells': []}) + '\n'
    execution = load_action_yaml(result.output._archiver.path)['execution']
    journal = directory / f"cell-commits.{execution['uuid']}.jsonl"
    assert json.loads(journal.read_text())['cells'][0]['attempt'] == 1


def test_recycle_commits_numbered_payloads(tmp_path):
    cache = Cache(tmp_path / 'cache')
    data = Artifact.import_data(
        Mapping, {f's{i:02}': str(i) for i in range(12)})
    method = get_dummy_plugin().methods['increment_samples']
    original = method._callable
    attempted = []
    fail = True

    def increment(data, amount):
        attempted.append(data)
        if fail and data == '11':
            raise ValueError('retry the final cell')
        return original(data, amount)

    def batches(ctx, cells):
        coordinates = list(cells)
        yield coordinates[:10]
        yield coordinates[10:]

    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=2)],
        run_dir=str(tmp_path / 'parsl'),
    )
    with (patch.object(method, '_callable', increment),
          patch.object(ParallelContext, '_batches', batches)):
        with (cache.create_pool('recycle'), ParallelConfig(config),
              pytest.raises(RuntimeError, match='retry the final cell'),
              ParallelContext() as ctx):
            ctx.get_action('dummy_plugin', method.id)(data, 1).output.result()

        manifest, = (cache.path / 'mapped').rglob('invocation.yaml')
        info = yaml.safe_load(manifest.read_text())
        assert info['slots'][-1]['coordinate'] == [['sample', 's11']]
        output_uuid = info['uuids']['output']
        output = manifest.parent / output_uuid
        attempt, = (output / 'attempts').iterdir()
        blobs = attempt / 'cells'
        expected = {f'{i:02}.blob' for i in range(1, 12)}
        assert {p.name for p in blobs.iterdir()} == expected
        journal = manifest.with_name('cell-commits.jsonl')
        records = [json.loads(line)
                   for line in journal.read_text().splitlines()]
        assert {entry['attempt_id'] for entry in records} == {attempt.name}
        assert sum(len(entry['cells']) for entry in records) == 11
        assert [failed for batch in records for failed in batch['failed']
                ] == [[12, 1]]

        # A late payload and an incomplete journal entry carry no commit.
        (blobs / '12.blob').write_bytes(b'uncommitted')
        with journal.open('ab') as stream:
            stream.write(b'{"cells":')
        attempted.clear()
        fail = False
        with cache.create_pool('recycle', reuse=True):
            result = Context().get_action('dummy_plugin', method.id)(data, 1)

        assert attempted == ['11']
        assert str(result.output.uuid) == output_uuid
        assert result.output.view(dict)['s11'] == '12'
        assert _coordinate_records(result.output, 'sample')[-1] == (
            's11', '2', 'completed')
        updated = journal.read_text().splitlines()
        assert updated[:len(records)] == [
            json.dumps(record, separators=(',', ':')) for record in records]
        assert len(updated) == len(records) + 1
        retry = json.loads(updated[-1])
        assert retry['attempt_id'] != attempt.name
        retry_blobs = output / 'attempts' / retry['attempt_id'] / 'cells'
        assert {p.name for p in retry_blobs.iterdir()} == {'12.blob'}
        assert {p.name for p in blobs.iterdir()} == expected | {'12.blob'}
        assert (blobs / '12.blob').read_bytes() == b'uncommitted'
        payload = retry_blobs / '12.blob'
        committed = payload.read_bytes()
        (blobs / '12.blob').write_bytes(b'late overwrite in the old attempt')
        assert payload.read_bytes() == committed


def test_mapped_reservation_is_visible_to_the_next_pipeline_call(tmp_path):
    plugin = get_dummy_plugin()
    data = Artifact.import_data(Mapping, {'s1': '4'})
    relay_calls = []

    def relay(ctx, data):
        relay_calls.append(data)
        return data

    def feed_relay(ctx, data, run):
        increment = ctx.get_action('dummy_plugin', 'increment_samples')
        source = increment(data, 1).output
        if isinstance(source, ProxyArtifact):
            assert not source._future_.done()
            assert source._reserved_uuid is not None
        return ctx.get_action('dummy_plugin', 'relay')(source).output

    cache = Cache(tmp_path / 'cache')
    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=2)],
        internal_tasks_max_threads=1,
        run_dir=str(tmp_path / 'parsl'),
    )
    with (patch.dict(plugin.pipelines), cache.create_pool('recycle'),
          ParallelConfig(config)):
        for pipeline, parameters in ((relay, {}), (feed_relay, {'run': Int})):
            plugin.pipelines.register_function(
                pipeline, inputs={'data': Mapping}, parameters=parameters,
                outputs={'output': Mapping}, name=pipeline.__name__,
                description='',
            )
        action = plugin.pipelines['feed_relay']
        assert action.parallel(data, 1).output.view(dict) == {'s1': '5'}
        # Change the outer key so only the child calls can be recycled.
        assert action.parallel(data, 2).output.view(dict) == {'s1': '5'}

    assert len(relay_calls) == 1


@pytest.mark.parametrize('mapped', [False, True])
def test_duplicate_invocations_fail_before_dispatch(tmp_path, mapped):
    cache = Cache(tmp_path / 'cache')
    if mapped:
        data = Artifact.import_data(Mapping, {'s1': '1'})
        other = Artifact.import_data(Mapping, {'s1': '5'})
        method = get_dummy_plugin().methods['increment_samples']
        params = (1,)
    else:
        data = Artifact.import_data('IntSequence1', [1, 2, 3, 4])
        other = Artifact.import_data('IntSequence1', [5, 6, 7, 8])
        method = get_dummy_plugin().methods['split_ints']
        params = ()
    original = method._callable
    started, release = Event(), Event()
    calls = []

    def record_invocation(**kwargs):
        first = int(kwargs['data'] if mapped else kwargs['ints'][0])
        calls.append(first)
        if first == 1:
            started.set()
            assert release.wait(timeout=10)
        return original(**kwargs)

    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=2)],
        run_dir=str(tmp_path / 'parsl'),
    )
    with (patch.object(method, '_callable', record_invocation),
          cache.create_pool('recycle'), ParallelConfig(config),
          ParallelContext() as ctx):
        action = ctx.get_action('dummy_plugin', method.id)
        first = action(data, *params)
        try:
            assert started.wait(timeout=5)
            with (patch.object(ParallelContext, '_dispatch_action_',
                               side_effect=AssertionError('dispatched')),
                  pytest.raises(RuntimeError, match='already running')):
                action(data, *params)
            independent = action(other, *params)
            Results._futures(independent)[0].result(timeout=5)
            assert set(calls) == {1, 5}
        finally:
            release.set()
        uuids = tuple(value.uuid for value in first)
        with patch.object(ParallelContext, '_dispatch_action_',
                          side_effect=AssertionError('dispatched')):
            cached = action(data, *params)
            assert tuple(value.uuid for value in cached) == uuids
        assert calls.count(1) == 1


def test_expired_invocation_owner_cannot_publish(tmp_path):
    old = InvocationLease(tmp_path)
    new = InvocationLease(tmp_path)
    old.acquire()
    try:
        os.utime(old.path, (1, 1))
        new.acquire()
        try:
            with pytest.raises(RuntimeError, match='Lost ownership'):
                with old.guard():
                    pytest.fail('Expired owner entered publication')
            old.release()
            with new.guard():
                pass
        finally:
            new.release()
    finally:
        old.release()


def test_lost_publication_claim_cleans_only_its_staging(tmp_path):
    cache = Cache(tmp_path / 'cache')
    pool = cache.create_pool('recycle')
    old = InvocationLease(tmp_path)
    new = InvocationLease(tmp_path)
    output_uuid = uuid4()
    format = PluginManager().get_directory_format(Mapping)
    staging = []

    def stage_stale_output(destination):
        staging.append(destination.parent.parent)
        (destination / 'mapping.tsv').write_text('s1\tstale\n')
        with cache.lock:
            os.utime(old.path, (1, 1))
            new.acquire()
        with cache.lock.require_claim((new.path, new.lock.claimfile)):
            Artifact._from_view(
                Mapping, {'s1': 'replacement'}, dict,
                ImportProvenanceCapture(), uuid=output_uuid,
            )

    def create(uuid):
        return Archiver.from_data(
            Mapping, format, stage_stale_output,
            ImportProvenanceCapture(), uuid=uuid,
        )

    with pool:
        with cache.lock:
            old.acquire()
        try:
            publisher = OutputPublisher(SimpleNamespace(
                ctx=Context(),
                publication_claim=(old.path, old.lock.claimfile),
                execution_uuid=uuid4(),
                output_uuids={'output': output_uuid},
            ))
            with pytest.raises(RuntimeError, match='Lost ownership'):
                publisher.write('output', create)

            staged, = staging
            assert not staged.exists()
            assert (pool.path / str(output_uuid)).is_symlink()
            assert pool.load(str(output_uuid)).view(dict) == {
                's1': 'replacement'}
        finally:
            old.release()
            new.release()


@pytest.mark.parametrize('wait_for_child', [False, True])
def test_pipeline_can_explicitly_join_an_unreturned_child(tmp_path,
                                                          wait_for_child):
    data = Artifact.import_data('Mapping', {'s1': '4'})
    plugin = get_dummy_plugin()
    method = plugin.methods['increment_samples']
    started, release = Event(), Event()

    def increment(data, amount):
        started.set()
        assert release.wait(timeout=10)
        raise ValueError('child failed')

    def return_input(ctx, data):
        child = ctx.get_action('dummy_plugin', method.id)(data, 1)
        if wait_for_child:
            child._result()
        return data

    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=2)],
        run_dir=str(tmp_path),
    )
    with (patch.dict(plugin.pipelines),
          patch.object(method, '_callable', increment),
          ParallelConfig(config)):
        plugin.pipelines.register_function(
            return_input, inputs={'data': Mapping}, parameters={},
            outputs={'output': Mapping}, name='Return input', description='',
        )
        outcome = (pytest.raises(RuntimeError, match='child failed')
                   if wait_for_child else nullcontext())
        with outcome, ParallelContext() as ctx:
            result = ctx.get_action('dummy_plugin', 'return_input')(data)
            try:
                assert started.wait(timeout=5)
                if wait_for_child:
                    assert not result.output._future_.done()
                else:
                    result.output._future_.result(timeout=5)
                    assert result.output.view(dict) == {'s1': '4'}
            finally:
                release.set()
            result.output.result()


def test_pipeline_resumes_published_outputs_from_its_execution(tmp_path):
    cache = Cache(tmp_path / 'cache')
    data = Artifact.import_data(Mapping, {'s1': '4'})
    plugin = get_dummy_plugin()
    method = plugin.methods['increment_samples']
    evaluate = method._callable
    release, started = Event(), Event()
    attempts = []
    calls = []
    fail = True

    def increment(data, amount):
        calls.append(amount)
        if fail and amount == 2:
            started.set()
            assert release.wait(timeout=10)
            raise ValueError('right child failed')
        return evaluate(data, amount)

    def paired(ctx, data):
        attempts.append(data.uuid)
        call = ctx.get_action('dummy_plugin', method.id)
        return call(data, 1).output, call(data, 2).output

    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=4)],
        run_dir=str(tmp_path / 'parsl'),
    )
    with (patch.dict(plugin.pipelines), patch.object(method, '_callable',
                                                     increment),
          ParallelConfig(config)):
        plugin.pipelines.register_function(
            paired, inputs={'data': Mapping}, parameters={},
            outputs={'left': Mapping, 'right': Mapping}, name='Pair',
            description='',
        )
        with (cache.create_pool('recycle'),
              pytest.raises(RuntimeError, match='right child failed'),
              ParallelContext() as ctx):
            results = ctx.get_action('dummy_plugin', 'paired')(data)
            try:
                assert started.wait(timeout=5)
                left = results.left._future_.result(timeout=5)
                reserved = results.right._reserved_uuid
                old_execution = load_action_yaml(
                    left._archiver.path)['execution']
                assert old_execution['attempt'] == 1
                assert not results.right._future_.done()
            finally:
                release.set()
            results._result()

        fail = False
        with (cache.create_pool('recycle', reuse=True),
              ParallelContext() as ctx):
            call = ctx.get_action('dummy_plugin', 'paired')
            second = call(data)._result()
            right_execution = load_action_yaml(
                second.right._archiver.path)['execution']
            assert second.left.uuid == left.uuid
            assert second.right.uuid == reserved
            assert right_execution['uuid'] == old_execution['uuid']
            assert right_execution['attempt'] == 2
            assert second.left.view(dict) == {'s1': '5'}
            assert second.right.view(dict) == {'s1': '6'}
            with patch.object(ParallelContext, '_dispatch_action_',
                              side_effect=AssertionError('Cache hit ran')):
                repeated = call(data)
                assert repeated.left.uuid == second.left.uuid
                assert repeated.right.uuid == second.right.uuid

    assert len(attempts) == 2
    assert sorted(calls) == [1, 2, 2]
    assert not list((cache.path / 'mapped').rglob('result.json'))


def test_two_mapped_producers_supply_a_cell_before_either_artifact(tmp_path):
    left_data = Artifact.import_data(Mapping, {'s1': '4', 's2': '5'})
    right_data = Artifact.import_data(Mapping, {'s1': '10', 's2': '20'})
    release_right = Event()
    release_other_cells = Event()

    @contextmanager
    def hold_producer_cells(frame):
        if frame.action.id == 'increment_samples':
            if frame.coordinate.sample == 's2':
                assert release_other_cells.wait(timeout=10)
            elif frame.bound_arguments['amount'] == 2:
                assert release_right.wait(timeout=10)
        yield

    config = Config(
        executors=[SerializingExecutor(label='default', max_threads=4)],
        run_dir=str(tmp_path),
    )
    with ObservedParallelContext.observe(config, hold_producer_cells) as ctx:
        try:
            increment = ctx.get_action('dummy_plugin', 'increment_samples')
            add = ctx.get_action('dummy_plugin', 'add_samples')
            left = increment(left_data, 1).output
            right = increment(right_data, 2).output
            output = add(left, right).output
            sample = Coord(sample='s1')
            _, left_cells, _ = left._coordinate_index.result(timeout=5)
            _, right_cells, _ = right._coordinate_index.result(timeout=5)
            _, cells, _ = output._coordinate_index.result(timeout=5)
            left_cells[sample].future.result(timeout=5)
            assert not right_cells[sample].future.done()
            assert not cells[sample].future.done()

            release_right.set()
            with cells[sample].future.result(timeout=5).open() as value:
                assert value == '17'
            assert not cells[Coord(sample='s2')].future.done()
            assert not left._future_.done()
            assert not right._future_.done()
        finally:
            release_right.set()
            release_other_cells.set()

    assert output.view(dict) == {'s1': '17', 's2': '28'}


def test_mapped_recycle_across_a_prefix(tmp_path):
    cache = Cache(tmp_path / 'cache')
    data = Artifact.import_data(AssignmentScores, {
        's1/a1': '4', 's1/a2': '-1', 's2/a1': '5', 's2/a2': '6',
        's3/a1': '-7',
    })
    plugin = get_dummy_plugin()
    filter_scores = plugin.methods['filter_scores']
    sum_scores = plugin.methods['sum_scores']
    filter_cell = filter_scores._callable
    sum_cell = sum_scores._callable
    filtered_values = []
    summed_values = []
    fail = True

    def filter_once_failing(data):
        filtered_values.append(data)
        if fail and data == '6':
            raise ValueError('retry assignment')
        return filter_cell(data)

    def observe_sum(data):
        summed_values.append(data)
        return sum_cell(data)

    def bind(ctx):
        filter_scores = ctx.get_action('dummy_plugin', 'filter_scores')
        sum_scores = ctx.get_action('dummy_plugin', 'sum_scores')
        filtered = filter_scores(data).retained
        return filtered, sum_scores(filtered).totals

    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=3)],
        run_dir=str(tmp_path / 'parsl'),
    )
    with (patch.object(filter_scores, '_callable', filter_once_failing),
          patch.object(sum_scores, '_callable', observe_sum),
          ParallelConfig(config)):
        with (cache.create_pool('recycle'),
              pytest.raises(RuntimeError, match='retry assignment'),
              ParallelContext() as ctx):
            filtered, totals = bind(ctx)
            _, cells, _ = totals._coordinate_index.result(timeout=5)
            uuids = filtered._reserved_uuid, totals._reserved_uuid
            assert all(uuids)
            assert set(cells) == {Coord(sample='s1'), Coord(sample='s2')}
            cell = cells[Coord(sample='s1')].future.result(timeout=5)
            with cell.open() as value:
                assert value == '4'

        assert sorted(filtered_values) == ['-1', '-7', '4', '5', '6']
        assert summed_values == [{'a1': '4'}]
        cache.garbage_collection()
        filtered_values.clear()
        summed_values.clear()
        fail = False

        with (cache.create_pool('recycle', reuse=True),
              ParallelContext() as ctx):
            filtered, totals = bind(ctx)
            assert (filtered.uuid, totals.uuid) == uuids
            assert totals.view(dict) == {'s1': '4', 's2': '11'}
            assert set(_coordinate_records(
                filtered.result(), 'student', 'assignment',
            )) == {
                ('s1', 'a1', '1', 'completed'),
                ('s1', 'a2', '1', 'filtered'),
                ('s2', 'a1', '1', 'completed'),
                ('s2', 'a2', '2', 'completed'),
                ('s3', 'a1', '1', 'filtered'),
            }
            assert _coordinate_records(totals.result(), 'sample') == [
                ('s1', '1', 'completed'),
                ('s2', '1', 'completed'),
            ]

        assert filtered_values == ['6']
        assert summed_values == [{'a1': '5', 'a2': '6'}]


@pytest.mark.parametrize('filtered', [False, True])
def test_recycle_resolves_join_again_after_failed_coordinate(tmp_path,
                                                             filtered):
    cache = Cache(tmp_path / 'cache')
    value = '-5' if filtered else '6'
    data = Artifact.import_data(Mapping, {'s1': '4', 's2': value})
    plugin = get_dummy_plugin()
    select = plugin.methods['filter_samples']
    increment = plugin.methods['increment_samples']
    filter_cell, increment_cell = select._callable, increment._callable
    consumed = []
    fail = True

    def select_once_failing(data):
        if fail and data == value:
            raise ValueError('transient failure')
        return filter_cell(data)

    def observe_increment(data, amount):
        consumed.append(data)
        return increment_cell(data, amount)

    def run():
        with ParallelContext() as ctx:
            source = ctx.get_action('dummy_plugin', 'filter_samples')(data)
            call = ctx.get_action('dummy_plugin', 'increment_samples')
            return call(source.retained, 1).output.view(dict)

    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=2)],
        run_dir=str(tmp_path / 'parsl'),
    )
    with (patch.object(select, '_callable', select_once_failing),
          patch.object(increment, '_callable', observe_increment),
          ParallelConfig(config)):
        with cache.create_pool('recycle'), pytest.raises(
            RuntimeError, match='transient failure',
        ):
            run()
        assert consumed == ['4']

        fail = False
        with cache.create_pool('recycle', reuse=True):
            expected = {'s1': '5'} if filtered else {'s1': '5', 's2': '7'}
            assert run() == expected

    assert consumed == (['4'] if filtered else ['4', '6'])


def test_pending_optional_broadcast_streams_before_producer_finishes():
    plugin = get_dummy_plugin()
    downstream_committed = Event()
    order = []

    def broadcast_offset(
        offset: Annotated[str | None, ForEach['sample':'student':'optional']],
        data: Annotated[str, ForEach['student', 'assignment']],
    ) -> Annotated[str, ForEach['student', 'assignment']]:
        return str(int(data) + (0 if offset is None else int(offset)))

    def broadcast_pipeline(ctx, offsets, scores):
        retained, _ = ctx.get_action('dummy_plugin', 'filter_samples')(offsets)
        return ctx.get_action('dummy_plugin', 'broadcast_offset')(
            retained, scores).output

    def mark_committed(future):
        future.result()
        order.append('consumer s1')
        if len(order) == 2:
            downstream_committed.set()

    @contextmanager
    def observe_invocation(frame):
        yield
        if frame.action.id == 'broadcast_offset':
            cells = frame.results.output._coordinate_index.result()[1]
            for assignment in ('a1', 'a2'):
                cell = cells[Coord(student='s1', assignment=assignment)]
                cell.future.add_done_callback(mark_committed)

    @contextmanager
    def observe_cell(frame):
        if (frame.action.id == 'filter_samples'
                and frame.coordinate.sample == 's2'):
            assert downstream_committed.wait(timeout=10), (
                'broadcast consumers waited for producer s2')
            order.append('producer s2')
        yield

    with (patch.dict(plugin.methods), patch.dict(plugin.pipelines),
          TemporaryDirectory() as run_dir):
        plugin.methods.register_function(
            broadcast_offset,
            inputs={'offset': Mapping, 'data': AssignmentScores},
            parameters={}, outputs={'output': AssignmentScores},
            name='Broadcast a pending offset', description='',
        )
        plugin.pipelines.register_function(
            broadcast_pipeline,
            inputs={'offsets': Mapping, 'scores': AssignmentScores},
            parameters={}, outputs={'output': AssignmentScores},
            name='Broadcast through a pipeline', description='',
        )
        offsets = Artifact.import_data('Mapping', {'s1': '10', 's2': '-5'})
        scores = Artifact.import_data(
            'AssignmentScores', {'s1/a1': '4', 's1/a2': '5', 's2/a1': '6'})
        config = Config(
            executors=[SerializingExecutor(label='default', max_threads=3)],
            run_dir=run_dir,
        )
        with (patch.object(MappedMethod, 'inner_bind_wrappers',
                           (observe_invocation,
                            *MappedMethod.inner_bind_wrappers)),
              ObservedParallelContext.observe(config, observe_cell) as ctx):
            broadcast = ctx.get_action('dummy_plugin', 'broadcast_pipeline')
            result = broadcast(offsets, scores).output

    assert order == ['consumer s1', 'consumer s1', 'producer s2']
    assert result.view(dict) == {'s1/a1': '14', 's1/a2': '15', 's2/a1': '6'}


@pytest.mark.parametrize('through_pipeline', [False, True])
def test_nested_axis_prefix_streams_after_its_own_cells(
    through_pipeline, tmp_path,
):
    producer_can_finish = Event()
    attempts = {}
    plugin = get_dummy_plugin()
    data = Artifact.import_data('AssignmentScores', {
        's1/a1': '4', 's1/a2': '5', 's2/a1': '7',
    })

    def copy_scores(
        data: Annotated[str, ForEach['student', 'assignment']],
    ) -> Annotated[str, ForEach['student', 'assignment']]:
        return data

    def copy_scores_pipeline(ctx, data):
        return ctx.get_action('dummy_plugin', 'copy_scores')(data).output

    @contextmanager
    def observe_cell(frame):
        action = frame.action.id
        if action == 'copy_scores' and frame.coordinate.student == 's2':
            assert producer_can_finish.wait(timeout=10)
        if action == 'sum_scores':
            assert frame.output_coordinates['totals'] == Coord(
                sample=frame.coordinate.student)
        yield
        if action == 'copy_scores':
            staged, = frame.staging_paths.values()
            attempts[frame.coordinate] = staged.parent

    config = Config(
        executors=[SerializingExecutor(label='default', max_threads=3)],
        run_dir=str(tmp_path),
    )
    with patch.dict(plugin.methods), patch.dict(plugin.pipelines):
        plugin.methods.register_function(
            copy_scores, inputs={'data': AssignmentScores}, parameters={},
            outputs={'output': AssignmentScores}, name='Copy scores',
            description='',
        )
        plugin.pipelines.register_function(
            copy_scores_pipeline, inputs={'data': AssignmentScores},
            parameters={}, outputs={'output': AssignmentScores},
            name='Copy scores in a pipeline', description='',
        )
        with ObservedParallelContext.observe(config, observe_cell) as ctx:
            name = ('copy_scores_pipeline' if through_pipeline
                    else 'copy_scores')
            scores = ctx.get_action('dummy_plugin', name)(data).output
            try:
                totals = ctx.get_action('dummy_plugin', 'sum_scores')(scores)
                output = ctx.get_action('dummy_plugin', 'increment_samples')(
                    totals.totals, 1).output
                _, index, _ = output._coordinate_index.result(timeout=5)
                cell = index[Coord(sample='s1')].future.result(timeout=5)
                with cell.open() as value:
                    assert value == '10'
                assert set(attempts) == {
                    Coord(student='s1', assignment='a1'),
                    Coord(student='s1', assignment='a2'),
                }
                assert all(path.is_dir() for path in attempts.values())
                assert not scores._future_.done()
            finally:
                producer_can_finish.set()

    assert output.view(dict) == {'s1': '10', 's2': '8'}
    assert totals.totals._archiver.provenance_dir.joinpath(
        'artifacts', str(scores.uuid)).is_dir()
    assert all(not path.exists() for path in attempts.values())


@contextmanager
def _pending_scores(data, publication, *,
                    pattern=ForEach['student', 'assignment']):
    prepared = coordinate_index(data, pattern, ctx=Context()).result()
    cells = {
        coord: ProxyCell(as_future(lambda view=view: view))
        for coord, view in prepared.cells.items()
    }
    index = as_future(lambda: (pattern, cells, False))
    try:
        yield ProxyArtifact(publication, None, data.type,
                            coordinate_index=index)
    finally:
        prepared.close()


def test_filterable_prefix_uses_realized_range_before_artifact(tmp_path):
    source_ready = Future()

    data = Artifact.import_data('AssignmentScores', {
        's1/a1': '4', 's1/a2': '-1', 's2/a1': '-5',
    })
    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=2)],
        run_dir=str(tmp_path),
    )
    with (_pending_scores(data, source_ready) as source,
          ParallelConfig(config), ParallelContext(None) as ctx):
        scores = ctx.get_action('dummy_plugin', 'filter_scores')(
            source).retained
        try:
            sum_scores = ctx.get_action('dummy_plugin', 'sum_scores')
            totals = sum_scores(scores).totals
            _, index, _ = totals._coordinate_index.result(timeout=5)
            assert tuple(index) == (Coord(sample='s1'),)
            cell = index[Coord(sample='s1')].future.result(timeout=5)
            with cell.open() as value:
                assert value == '4'
            assert not scores._future_.done()
            assert not totals._future_.done()
        finally:
            source_ready.set_result(data)

    assert totals.view(dict) == {'s1': '4'}


def test_incompatible_axis_path_waits_for_artifact():
    artifact = Artifact.import_data('AssignmentScores', {'s1/a1': '4'})
    published = Future()
    index = as_future(lambda: (ForEach['assignment', 'student'], {}, False))
    proxy = ProxyArtifact(
        published, None, AssignmentScores, coordinate_index=index)

    ready = coordinate_index(proxy, ForEach['student'], ctx=Context())
    assert not ready.done()
    published.set_result(artifact)
    cells = ready.result(timeout=5).cells
    assert tuple(cells) == (Coord(student='s1'),)
    with cells[Coord(student='s1')].open() as view:
        assert view == {'a1': '4'}


@pytest.mark.parametrize('has_assignment_axis', [True, False])
def test_mapped_axis_switch_waits_for_artifact(tmp_path, monkeypatch,
                                               has_assignment_axis):
    data = Artifact.import_data(AssignmentScores, {
        's1/a1': '4', 's1/a2': '5', 's2/a1': '6',
    })
    missing_axis = "AssignmentScores has no axis ('assignment',)"
    if not has_assignment_axis:
        monkeypatch.delitem(PluginManager().axes,
                            (AssignmentScores, ForEach['assignment']))

    source_ready = Future()
    assignment_reads = []
    open_axis = Artifact._axis

    def observe_axis(artifact, pattern, recorder=None):
        if pattern.axes == ('assignment',):
            assert students._future_.done()
            assignment_reads.append(artifact.uuid)
        return open_axis(artifact, pattern, recorder)

    config = Config(
        executors=[SerializingExecutor(label='default', max_threads=2)],
        run_dir=str(tmp_path),
    )
    expected = (nullcontext() if has_assignment_axis
                else pytest.raises(DependencyError))
    # Both actions run normally. Gate the original input's publication to
    # hold the student's archive open after its coordinate futures settle.
    with (_pending_scores(data, source_ready, pattern=ForEach['student'])
          as pending_input, patch.object(Artifact, '_axis', observe_axis),
          ParallelConfig(config), expected, ParallelContext() as ctx):
        try:
            copy_students = ctx.get_action(
                'dummy_plugin', 'copy_student_scores')
            sum_assignments = ctx.get_action(
                'dummy_plugin', 'sum_assignment_scores')
            students = copy_students(pending_input).output
            totals = sum_assignments(students).totals
            _, cells, _ = students._coordinate_index.result(timeout=5)
            assert set(cells) == {Coord(student='s1'), Coord(student='s2')}
            for cell in cells.values():
                cell.future.result(timeout=5)
            assert not students._future_.done()
            assert not totals._coordinate_index.done()
            assert not assignment_reads
        finally:
            source_ready.set_result(data)

    assert assignment_reads == [students.uuid]
    if has_assignment_axis:
        assert totals.view(dict) == {'a1': '10', 'a2': '5'}
    else:
        with pytest.raises(DependencyError) as error:
            totals.result()
        cause = error.value.__cause__
        assert isinstance(cause, ValueError)
        assert str(cause) == missing_axis


@pytest.mark.parametrize('coverage', ['optional', 'required'])
def test_optional_broadcast_does_not_restore_filtered_composite_cells(
    coverage, tmp_path,
):
    filtering = Event()
    release_filter = Event()
    source_ready = Future()
    dispatched = []
    dispatch_cells = ParallelContext._dispatch_cells_

    def observe_dispatch(ctx, cells):
        if ctx.action_obj.id == 'add_offset':
            dispatched.extend(cells)
        return dispatch_cells(ctx, cells)
    observed = []

    def filter_scores(
        data: Annotated[str, ForEach['student', 'assignment']],
    ) -> Annotated[str | None, ForEach['student', 'assignment']]:
        if int(data) < 0:
            filtering.set()
            assert release_filter.wait(timeout=5)
            return None
        return data

    def add_offset(
        data: Annotated[str | None, ForEach[
            'student'::coverage, 'assignment'::coverage]],
        offset: Annotated[str | None, ForEach['sample':'student':'optional']],
    ) -> Annotated[str, ForEach['student', 'assignment']]:
        observed.append((data, offset))
        return str(int(data or 0) + int(offset or 0))

    plugin = get_dummy_plugin()
    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=3)],
        run_dir=str(tmp_path),
    )
    with patch.dict(plugin.methods):
        plugin.methods.register_function(
            filter_scores, inputs={'data': AssignmentScores}, parameters={},
            outputs={'retained': AssignmentScores},
            name='Filter scores', description='',
        )
        plugin.methods.register_function(
            add_offset, inputs={'data': AssignmentScores, 'offset': Mapping},
            parameters={}, outputs={'output': AssignmentScores},
            name='Add an optional offset', description='',
        )
        scores = Artifact.import_data(
            'AssignmentScores', {'s1/a1': '4', 's1/a2': '-5', 's2/a1': '6'})
        offsets = Artifact.import_data('Mapping', {'s1': '10'})
        with (patch.object(ParallelContext, '_dispatch_cells_',
                           observe_dispatch),
              _pending_scores(scores, source_ready) as source,
              ParallelConfig(config), ParallelContext(None) as ctx):
            retained = ctx.get_action('dummy_plugin', 'filter_scores')(
                source).retained
            output = ctx.get_action('dummy_plugin', 'add_offset')(
                retained, offsets).output
            try:
                assert filtering.wait(timeout=5)
                assert not dispatched
                release_filter.set()
                _, index, _ = output._coordinate_index.result(timeout=5)
                assert set(index) == {
                    Coord(student='s1', assignment='a1'),
                    Coord(student='s2', assignment='a1'),
                }
                cell = index[Coord(student='s1', assignment='a1')]
                cell = cell.future.result(timeout=5)
                with cell.open() as value:
                    assert value == '14'
                assert not retained._future_.done()
            finally:
                release_filter.set()
                source_ready.set_result(scores)

    assert [(key.student, key.assignment) for key in dispatched] == [
        ('s1', 'a1'), ('s2', 'a1'),
    ]

    assert sorted(observed, key=repr) == [('4', '10'), ('6', None)]
    assert output.view(dict) == {'s1/a1': '14', 's2/a1': '6'}
    action_dir = output._archiver.provenance_dir / 'action'
    records = action_dir / 'cell-coordinates.tsv'
    header, *rows = records.read_text().splitlines()
    assert header == 'student\tassignment\tattempt\toutcome\tstart\tend'
    assert [row.split('\t')[:4] for row in rows] == [
        ['s1', 'a1', '1', 'completed'],
        ['s2', 'a1', '1', 'completed'],
    ]


def test_parallel_root_cleans_up_mapped_work_after_pipeline_error(tmp_path):
    pipeline = get_dummy_plugin().pipelines['mapped_sample_pipeline']
    data = Artifact.import_data('Mapping', {'s1': '4', 's2': '5'})
    attempts = []

    def fail_after_dispatch(ctx, data):
        ctx.get_action('dummy_plugin', 'filter_samples')(data)
        raise ValueError('pipeline failed after dispatch')

    @contextmanager
    def observe_attempt(frame):
        yield
        if frame.action.id == 'filter_samples':
            for path in frame.staging_paths.values():
                assert path.parent.is_dir()
                attempts.append(path.parent)

    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=2)],
        run_dir=str(tmp_path),
    )
    with (patch.object(pipeline, '_callable', fail_after_dispatch),
          pytest.raises(ValueError, match='pipeline failed after dispatch'),
          ObservedParallelContext.observe(config, observe_attempt) as ctx):
        ctx.get_action('dummy_plugin', pipeline.id)(data)

    assert len(attempts) == 4
    assert all(not path.exists() for path in attempts)


def test_range_alignment_excludes_failed_cells_before_dispatch(tmp_path):
    observed = []

    def align_samples(
        data: Annotated[str, ForEach['sample']],
        roster: Annotated[str, ForEach['sample']],
    ) -> Annotated[str, ForEach['sample']]:
        observed.append((data, roster))
        return data

    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=2)],
        run_dir=str(tmp_path),
    )
    plugin = get_dummy_plugin()
    with patch.dict(plugin.methods), ParallelConfig(config):
        plugin.methods.register_function(
            align_samples, inputs={'data': Mapping, 'roster': Mapping},
            parameters={}, outputs={'output': Mapping}, name='Align samples',
            description='',
        )
        data = Artifact.import_data(
            'Mapping', {'s1': '4', 's2': '-5', 's3': 'invalid'})
        roster = Artifact.import_data('Mapping', {'s1': 'yes', 's2': 'yes'})
        failure = 'Mapped cell.*s3.*failed'
        with (pytest.raises(RuntimeError, match=failure),
              ParallelContext(None) as ctx):
            filter_samples = ctx.get_action('dummy_plugin', 'filter_samples')
            producer = filter_samples(data).retained
            align = ctx.get_action('dummy_plugin', 'align_samples')
            consumer = align(producer, roster).output
            _, index, _ = consumer._coordinate_index.result(timeout=5)
            assert tuple(index) == (Coord(sample='s1'),)
            cell = index[Coord(sample='s1')].future.result(timeout=5)
            with cell.open() as value:
                assert value == '4'

            with pytest.raises(RuntimeError, match=failure):
                consumer._future_.result(timeout=5)
            increment = ctx.get_action('dummy_plugin', 'increment_samples')
            final = increment(consumer, 1).output
            _, index, _ = final._coordinate_index.result(timeout=5)
            assert tuple(index) == (Coord(sample='s1'),)
            cell = index[Coord(sample='s1')].future.result(timeout=5)
            with cell.open() as value:
                assert value == '5'

        for output in (producer, consumer, final):
            with pytest.raises(RuntimeError, match=failure):
                output.result()
    assert observed == [('4', 'yes')]


def test_partial_cell_submission_drains_worker_before_workspace_cleanup(
    tmp_path,
):
    data = Artifact.import_data('Mapping', {'s1': '4', 's2': '5', 's3': '6'})
    release_worker = Event()
    submitted = []
    completed = []

    def fail_second_submission(frame, executor):
        if submitted:
            raise ValueError('second cell failed to submit')
        path, = frame.staging_paths.values()
        submitted.append(path.parent)

        def observe_staged_output(outcomes):
            assert path.is_file()
            assert set(path.parent.glob('*.blob')) == {path}
            completed.append(path.parent)
            return outcomes[0]

        job = _submit_app(frame, executor)
        return after_all((job,), observe_staged_output)

    @contextmanager
    def finish_after_submission_fails(frame):
        yield
        assert release_worker.wait(timeout=5)

    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=2)],
        run_dir=str(tmp_path),
    )
    with (patch('rachis.sdk.context.parallel._submit_app',
                fail_second_submission),
          pytest.raises(ValueError, match='second cell failed to submit'),
          ObservedParallelContext.observe(
              config, finish_after_submission_fails) as ctx):
        output = ctx.get_action('dummy_plugin', 'increment_samples')(
            data, 1).output
        try:
            _, cells, _ = output._coordinate_index.result(timeout=5)
            for sample in ('s2', 's3'):
                with pytest.raises(ValueError, match='failed to submit'):
                    cells[Coord(sample=sample)].future.result(timeout=5)
            assert not cells[Coord(sample='s1')].future.done()
            assert not output._future_.done()
            assert submitted[0].is_dir()
        finally:
            release_worker.set()

    assert completed == submitted
    directory, = submitted
    assert not directory.exists()


def test_parallel_proxy_surfaces_mapped_finalization_error(tmp_path):
    data = Artifact.import_data('Mapping', {'s1': 'invalid'})
    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=2)],
        run_dir=str(tmp_path),
    )
    with ParallelConfig(config):
        with (pytest.raises(RuntimeError, match='Mapped cell .* failed'),
              ParallelContext(None) as ctx):
            action = ctx.get_action('dummy_plugin', 'filter_samples')
            result = action(data)
        with pytest.raises(RuntimeError, match='Mapped cell .* failed'):
            result.retained.result()


def test_cell_app_failure_invalidates_artifacts_after_another_cell(tmp_path):
    data = Artifact.import_data('Mapping', {'s1': '4', 's2': '5'})
    failure = 'producer app failed'
    producer_staged = Future()
    producer_exit = Future()

    def hold_producer_cell_open(frame, executor):
        job = _submit_app(frame, executor)
        if (frame.action.id == 'filter_samples'
                and frame.coordinate.sample == 's2'):
            after_all((job,), lambda _: None, into=producer_staged)
            return after_all((job, producer_exit), lambda values: values[0])
        return job

    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=2)],
        run_dir=str(tmp_path),
    )
    with (patch('rachis.sdk.context.parallel._submit_app',
                hold_producer_cell_open),
          ParallelConfig(config)):
        with (pytest.raises(RuntimeError, match=failure),
              ParallelContext(None) as ctx):
            producer = ctx.get_action('dummy_plugin', 'filter_samples')(
                data).all_samples
            consumer = ctx.get_action('dummy_plugin', 'increment_samples')(
                producer, 1).output
            try:
                producer_staged.result(timeout=5)
                _, consumer_cells, _ = consumer._coordinate_index.result(
                    timeout=5)
                consumer_cells[Coord(sample='s1')].future.result(timeout=5)
                _, cells, _ = producer._coordinate_index.result(timeout=5)
                assert not cells[Coord(sample='s2')].future.done()
            finally:
                producer_exit.set_exception(RuntimeError(failure))

        for output in (producer, consumer):
            with pytest.raises(RuntimeError, match=failure):
                output.result()


def test_cell_failure_does_not_prevent_other_cells_from_succeeding(tmp_path):
    data = Artifact.import_data('Mapping', {'s1': 'invalid', 's2': '4'})

    config = Config(
        executors=[ThreadPoolExecutor(label='default', max_threads=2)],
        run_dir=str(tmp_path),
    )
    with ParallelConfig(config):
        failure = 'Mapped cell.*s1.*failed'
        with (pytest.raises(RuntimeError, match=failure),
              ParallelContext(None) as ctx):
            output = ctx.get_action('dummy_plugin', 'filter_samples')(
                data).all_samples
            _, cells, _ = output._coordinate_index.result(timeout=5)
            with pytest.raises(RuntimeError, match=failure):
                cells[Coord(sample='s1')].future.result(timeout=5)
            cell = cells[Coord(sample='s2')].future.result(timeout=5)
            with cell.open() as value:
                assert value == '4'


def test_cell_cleans_up_after_evaluation_wrapper_fails():
    method = get_dummy_plugin().methods['increment_samples']
    data = Artifact.import_data('Mapping', {'s1': '4'})
    workspaces = []

    @contextmanager
    def fail_on_exit(frame):
        yield
        workspaces.extend(frame.staging_paths.values())
        for path in frame.staging_paths.values():
            path.write_text('partially staged')
        raise ValueError('failed during unwind')

    class ObservedContext(Context):
        inner_apply_wrappers = (fail_on_exit,)

    with pytest.raises(RuntimeError, match='failed during unwind') as error:
        method._outer_bind(lambda: ObservedContext(method))(data, 1)
    assert isinstance(error.value.__cause__, ValueError)
    workspace, = workspaces
    assert not workspace.exists()


def test_filtered_output_records_a_completed_call():
    def filter_every_sample(
        data: Annotated[str, ForEach['sample']],
    ) -> Annotated[str | None, ForEach['sample']]:
        return None

    plugin = get_dummy_plugin()
    data = Artifact.import_data('Mapping', {'s1': '4'})
    with patch.dict(plugin.methods):
        plugin.methods.register_function(
            filter_every_sample, inputs={'data': Mapping}, parameters={},
            outputs={'output': Mapping}, name='Filter samples', description='',
        )
        result = plugin.methods['filter_every_sample'](data).output
    assert result.view(dict) == {}
    action_dir = result._archiver.provenance_dir / 'action'
    records = action_dir / 'cell-coordinates.tsv'
    header, row = records.read_text().splitlines()
    assert header == 'sample\tattempt\toutcome\tstart\tend'
    assert row.split('\t')[:3] == ['s1', '1', 'filtered']
