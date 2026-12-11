# ----------------------------------------------------------------------------
# Copyright (c) 2016-2026, QIIME 2 development team.
#
# Distributed under the terms of the Modified BSD License.
#
# The full license is in the file LICENSE, distributed with this software.
# ----------------------------------------------------------------------------

"""Bind coordinate calls before dispatch and assemble their outputs locally.

Each worker enters the ordinary callable runner and stages its outcome after
the evaluation wrappers unwind. The context determines when cell futures
resolve. Assembly also waits for the input artifacts needed for provenance.
"""

import copy
import csv
from base64 import b64encode
from concurrent.futures import Future, wait
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from functools import partial
from itertools import chain
import json
from pathlib import Path
import shutil
import tempfile
import time
from types import SimpleNamespace
from typing import Callable, get_args
from uuid import uuid4

import dill
import yaml

from rachis.core import transform
from rachis.core.archive.provenance import ActionProvenanceCapture, _ts_to_date
from rachis.core.axis import Coord
from rachis.core.path import OutPath
from rachis.core.util import get_view_name
from rachis.metadata import Metadata
from rachis.plugin.model.base import FormatBase
from rachis.sdk.action import (
    Frame, FramePhase, Method, checked_return_values,
    prepare_artifact_argument, prepare_callable_arguments_wrapper,
    provenance_wrapper,
)
from rachis.sdk.plugin_manager import PluginManager
from rachis.sdk.futures import after_all, after_settled, join, result_as_future
from rachis.sdk.proxy import ProxyArtifact
from rachis.sdk.recycle import (
    OutputPublisher, _assert_owner, recycle_lookup_wrapper,
)
from rachis.sdk.result import Artifact
from rachis.sdk.results import Results


@dataclass(frozen=True)
class CellView:
    """A cell view whose backing resources survive through output staging."""

    opener: Callable | None
    start: str | None = None
    end: str | None = None
    transformers: tuple = ()
    attempt: int = 1

    @property
    def present(self):
        return self.opener is not None

    @contextmanager
    def open(self, recorder=None):
        if self.present:
            with self.opener(recorder=recorder) as value:
                yield value
        else:
            yield None


class CellError(RuntimeError):
    """A cell that entered evaluation and failed there."""


@dataclass(frozen=True)
class StagedView:
    path: Path
    view_type: type | None

    @contextmanager
    def __call__(self, recorder=None):
        if self.view_type is None:
            yield _read_record(self.path)
        else:
            yield self.view_type(self.path, mode='r')


@dataclass
class PreparedIndex:
    """Input cells, their directory owner, and the preparation trace."""

    cells: dict
    transforms: tuple = ()
    directory: Path | None = None

    def close(self):
        """Release the driver's ownership of the directory."""
        self.directory = None


@dataclass(frozen=True)
class ProxyCell:
    """A future for one output cell or its absence."""

    future: Future

    def result(self):
        return self.future.result()


@contextmanager
def _open_axis_cell(reader, directory, coord, recorder=None):
    axis = reader(directory, mode='r')
    yield axis[coord]


def _stage_view(value, path):
    if isinstance(value, FormatBase):
        if Path(value.path).is_dir():
            shutil.copytree(value.path, path)
        else:
            shutil.copyfile(value.path, path)
        return StagedView(path, type(value))
    _write_record(path, value)
    return StagedView(path, None)


class CellFrame(Frame):
    def __init__(self, parent, coordinate, inputs, outputs,
                 output_view_types):
        super().__init__(parent.action, parent.ctx, inputs,
                         next_phase=FramePhase.INNER_APPLY)
        self.output_coordinates = outputs
        self.coordinate = coordinate
        self.output_view_types = output_view_types


def _read_record(path):
    with path.open('rb') as stream:
        return dill.load(stream)


def _write_record(path, value):
    with path.open('wb') as stream:
        dill.dump(value, stream)


def _realized_index(cells, *, into):
    def retain_present(settled):
        # A failed value still occupies its coordinate. Alignment can exclude
        # it, or leave its failed future as a dependency of a downstream call.
        pairs = zip(cells.items(), settled, strict=True)
        present = {key: cell for (key, cell), future in pairs
                   if (future.cancelled() or future.exception() is not None
                       or future.result().present)}
        return PreparedIndex(present)

    after_settled((cell.future for cell in cells.values()), retain_present,
                  into=into)


def _index_for_path(semantic_type, source, target, cells):
    """Use the same path or group its cells by a registered prefix.

    Writing just the surviving descendants must give the same prefix view
    and presence as writing the complete artifact.
    """
    if source.axes == target.axes:
        return cells
    length = len(target.axes)
    if source.axes[:length] != target.axes:
        return None
    axes = PluginManager().get_axes(semantic_type)
    reader = axes.get(target.as_unbound())
    if reader is None:
        return None
    writer = axes[source.as_unbound()].axis
    groups = {}
    for coord, cell in cells.items():
        prefix = coord.project(target.axes)
        groups.setdefault(prefix, []).append((coord, cell))

    return {
        coord: _prefix_cell(coord, writer, reader.axis,
                            reader.directory_format, members)
        for coord, members in groups.items()
    }


def _prefix_cell(coordinate, writer, reader, reader_format, members):
    def collect(views):
        pairs = zip(members, views, strict=True)
        chunks = tuple((coord, view) for (coord, _), view in pairs
                       if view.present)
        if chunks:
            return CellView(partial(
                _open_prefix, coordinate, writer, reader, reader_format, chunks
            ))
        return CellView(None)

    return ProxyCell(after_all((cell.future for _, cell in members), collect))


@contextmanager
def _open_prefix(coordinate, writer, reader, reader_format, chunks,
                 recorder=None):
    with ExitStack() as resources:
        directory = writer.write(
            (coord, resources.enter_context(view.open(recorder)))
            for coord, view in chunks
        )
        readable = directory
        if type(directory) is not reader_format:
            source = transform.ModelType.from_view_type(type(directory))
            target = transform.ModelType.from_view_type(reader_format)
            readable = source.make_transformation(
                target, recorder=recorder)(directory)
        yield reader(readable.path, mode='r')[coordinate]


def coordinate_index(value, pattern, *, ctx, need_presence=True):
    """Resolve the keys needed for coverage, with values possibly pending."""
    if not isinstance(value, ProxyArtifact):
        return _index_argument(value, pattern, ctx=ctx)
    index = value._coordinate_index
    artifact = value._future_
    if (index is None or (artifact.done() and not artifact.cancelled()
                          and artifact.exception() is None)):
        return _index_argument(value, pattern, ctx=ctx)

    ready = Future()

    def reveal(done):
        try:
            info = done.result()
            if info is not None:
                source, cells, filterable = info
                cells = _index_for_path(value.type, source, pattern, cells)
                if cells is not None:
                    if filterable and need_presence:
                        _realized_index(cells, into=ready)
                    else:
                        ready.set_result(PreparedIndex(cells))
                    return
            _index_argument(value, pattern, ctx=ctx, into=ready)
        except BaseException as error:
            ready.set_exception(error)

    index.add_done_callback(reveal)
    return ready


class MappedProvenance(ActionProvenanceCapture):
    def make_execution_section(self):
        execution = super().make_execution_section()
        execution['coordinates'] = self.coordinates
        return execution


def _input_index(value, pattern):
    if value is None:
        return PreparedIndex({})
    if isinstance(value, int):
        if value < 0:
            raise ValueError('A mapped integer must be nonnegative')
        axis, = pattern.axes
        return PreparedIndex({Coord(**{axis: i}): i for i in range(value)})
    if isinstance(value, Metadata):
        axis, = pattern.axes
        return PreparedIndex({Coord(**{axis: id_}): row
                              for id_, row in value._iter_rows()})
    if not isinstance(value, Artifact):
        raise TypeError('ForEach requires an artifact with registered axes, '
                        'an integer, or Metadata')
    index = {}
    transforms = []
    with value._axis(pattern, _transform_recorder(transforms.append)) as (
        axis, directory,
    ):
        # The driver keeps the owned path. Workers receive just its address.
        path = Path(str(directory))
        for coord in axis:
            if coord in index:
                raise ValueError(f'Duplicate axis coordinate {coord!r}')
            index[coord] = CellView(partial(
                _open_axis_cell, type(axis), path, coord))
    return PreparedIndex(index, tuple(transforms), directory)


def _index_argument(value, pattern, *, ctx, into=None):
    def build(values):
        with ctx.cache:
            return _input_index(values[0], pattern)

    return after_all((result_as_future(value),), build, into=into)


def plan_cells(frame, indexes):
    signature = frame.action.signature
    broadcast = {
        name: value for name, value in frame.bound_arguments.items()
        if name not in signature.input_patterns
    }
    axes = output_axes(frame)
    output_view_types = {name: axis.view_type for name, axis in axes.items()}
    cells = {}
    rows = signature.solve_coordinates(
        {name: index.cells for name, index in indexes.items()}
    )
    for coordinate, selected in rows:
        outputs = {
            name: pattern.to_axis_coord(coordinate)
            for name, pattern in signature.output_patterns.items()
        }
        cell = cells[coordinate] = CellFrame(
            frame, coordinate, {**broadcast, **selected}, outputs,
            output_view_types,
        )
        cell.input_coordinates = {
            name: (None if value is None else
                   signature.input_patterns[name].to_axis_coord(coordinate))
            for name, value in selected.items()
        }
    return cells, axes


def _as_view(value, annotation, recorder):
    candidates = get_args(annotation) if type(None) in get_args(annotation) \
        else (annotation,)
    source = transform.ModelType.from_view_type(type(value))
    for view_type in candidates:
        if view_type is type(None):
            continue
        target = transform.ModelType.from_view_type(view_type)
        if source.has_transformation(target):
            return source.make_transformation(target, recorder=recorder)(value)
    raise TypeError(
        f'No cell transformation from {type(value)} to {annotation}')


@contextmanager
def cell_workspace_wrapper(frame):
    """Return a view for each output after its payload has been staged."""
    try:
        yield
    except BaseException as error:
        for path in frame.staging_paths.values():
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        if not isinstance(error, Exception):
            raise
        raise CellError(
            f'Mapped cell {frame.coordinate!r} failed: {error}') from error
    frame.results = {
        name: CellView(opener, frame.start, frame.end, frame.transformers)
        for name, opener in frame.results.items()
    }


@contextmanager
def cell_provenance_wrapper(frame):
    frame.start = _ts_to_date(time.time()).isoformat()
    transforms = []

    def recorder(name):
        return _transform_recorder(
            lambda record: transforms.append((name, *record)))

    frame.provenance = SimpleNamespace(transformation_recorder=recorder)
    yield
    frame.end = _ts_to_date(time.time()).isoformat()
    frame.transformers = tuple(transforms)


def _transform_recorder(append):
    def record(transformer_record, input_name, input_record, output_name,
               output_record):
        # Identify the transformer's registered types, even when the model
        # wrapped it to adapt a single-file directory format.
        key = None
        if transformer_record is not None:
            annotations = transformer_record.transformer.__annotations__.copy()
            target = annotations.pop('return')
            source, = annotations.values()
            key = (source, target)
        append((input_name, output_name, key))

    return record


@contextmanager
def cell_views_wrapper(frame):
    signature = frame.action.signature
    recorder_for = frame.provenance.transformation_recorder
    with ExitStack() as views:
        frame.transformed_arguments = {}
        for name, spec in signature.signature_order.items():
            value = frame.bound_arguments[name]
            if name in signature.input_patterns:
                recorder = recorder_for(name)
                if isinstance(value, CellView):
                    value = views.enter_context(value.open(recorder))
                if value is not None:
                    value = _as_view(value, spec.view_type, recorder)
                elif type(None) not in get_args(spec.view_type):
                    raise TypeError(f'Input {name!r} does not accept None')
            elif name in signature.inputs:
                value = prepare_artifact_argument(signature, name, value)
                value = signature._transform_input(name, value, recorder_for)
            frame.transformed_arguments[name] = value

        yield

        returned_views = checked_return_values(
            frame.results, len(signature.outputs))
        outputs = {}
        for (name, spec), value in zip(signature.outputs.items(),
                                       returned_views, strict=True):
            args = get_args(spec.view_type)
            if value is None and type(None) in args:
                outputs[name] = None
                continue
            view_type = spec.view_type
            if type(None) in args:
                view_type = next(t for t in args if t is not type(None))
            if type(value) is not view_type:
                raise TypeError(f'Output {name!r} expected {view_type!r}, '
                                f'received {type(value)!r}')
            axis_view = frame.output_view_types[name]
            if axis_view is not view_type:
                value = _as_view(
                    value, axis_view, recorder_for(('return', name)))
            outputs[name] = _stage_view(value, frame.staging_paths[name])
        frame.results = outputs


def output_axes(frame):
    manager = PluginManager()
    return {
        name: manager.get_axis(
            frame.output_types[name].qiime_type, pattern)
        for name, pattern in frame.action.signature.output_patterns.items()
    }


def _record_transforms(provenance, name, records):
    if records:
        recorder = provenance.transformation_recorder(name)
        manager = PluginManager()
        for source, target, key in records:
            transformer = (None if key is None else
                           manager.transformers[key[0]][key[1]])
            recorder(transformer, source, manager.views.get(source),
                     target, manager.views.get(target))


@contextmanager
def mapped_transforms_wrapper(frame):
    provenance = frame.provenance
    frame.transforms = {
        name: dict.fromkeys(index.transforms)
        for name, index in frame.coordinate_indexes.items()
        if index.transforms
    }
    for views in frame.attempts.values():
        view = next(iter(views.values()))
        for name, source, target, key in view.transformers:
            frame.transforms.setdefault(name, {})[source, target, key] = None
    for name in frame.action.signature.inputs:
        _record_transforms(provenance, name, frame.transforms.get(name))
    yield


def _write_outputs(frame):
    outputs = []
    for name in frame.output_types:
        selected = [
            (frame.cells[coord].output_coordinates[name], views[name])
            for coord, views in frame.attempts.items()
        ]
        with ExitStack() as resources:
            chunks = ((coord, resources.enter_context(view.open()))
                      for coord, view in selected if view.present)
            outputs.append((frame.axes[name].axis.write(chunks), selected))
    return outputs


@contextmanager
def mapped_workspace_wrapper(frame):
    with ExitStack() as cleanup:
        frame.workspace_cleanup = cleanup
        for index in frame.coordinate_indexes.values():
            cleanup.callback(index.close)
        try:
            yield
        finally:
            frame.ctx._defer_cleanup(cleanup)


def _archive_outputs(frame, written):
    provenance = frame.ready_provenance.result()
    records = 'cell-coordinates.tsv'
    publisher = OutputPublisher(frame)
    artifacts = []
    for (name, spec), (directory, selected) in zip(
        frame.output_types.items(), written, strict=True
    ):
        capture = provenance.fork(name)
        _record_transforms(
            capture, 'return', frame.transforms.get(('return', name)))
        pattern = frame.action.signature.output_patterns[name]
        capture.coordinates = {
            'axes': list(pattern.axes), 'records': records}
        with (capture.action_dir / records).open('w') as stream:
            writer = csv.writer(stream, delimiter='\t', lineterminator='\n')
            writer.writerow((*pattern.axes, 'attempt', 'outcome', 'start',
                             'end'))
            for coord, view in selected:
                outcome = 'completed' if view.present else 'filtered'
                writer.writerow((*coord.values(), view.attempt, outcome,
                                 view.start, view.end))
        def write(**options):
            # The writer has assembled the registered directory format.
            artifact = Artifact._from_view(
                spec.qiime_type, directory, type(directory), capture,
                duplicate_data=isinstance(directory.path, OutPath),
                **options)
            return frame.ctx.add_reference(artifact)

        artifacts.append(publisher.write(name, write))
    return Results(frame.output_types, artifacts)


@contextmanager
def mapped_cells_wrapper(frame):
    frame.cells, frame.axes = plan_cells(frame, frame.coordinate_indexes)
    yield
    futures = frame.cell_futures
    if futures.keys() != frame.cells.keys():
        raise ValueError('Cell dispatch must return each coordinate once')

    # Assembly owns its state while dispatch retains the exterior result.
    completed = copy.copy(frame)

    def assemble(inputs, attempts):
        completed.bound_arguments = inputs
        completed.attempts = dict(zip(completed.cells, attempts, strict=True))
        with (
            prepare_callable_arguments_wrapper(completed),
            provenance_wrapper(completed),
            mapped_transforms_wrapper(completed),
        ):
            written = _write_outputs(completed)
        return _archive_outputs(completed, written)

    inputs_ready = result_as_future(frame.bound_arguments)
    attempts = {coord: futures[coord] for coord in frame.cells}
    cells_ready = after_all(attempts.values(), tuple)
    future = join((inputs_ready, cells_ready), assemble, ctx=frame.ctx)
    frame.workspace_cleanup.callback(wait, (future,))
    outputs = []
    signature = frame.action.signature
    for name, spec in frame.output_types.items():
        cells = {
            cell.output_coordinates[name]: ProxyCell(
                after_all((attempts[coord],), lambda values, name=name:
                          values[0][name]))
            for coord, cell in frame.cells.items()
        }
        filterable = type(None) in get_args(signature.outputs[name].view_type)
        # Archive conversion must preserve the advertised coordinate keys.
        index = (signature.output_patterns[name], cells, filterable)
        outputs.append(ProxyArtifact(
            future, name, spec.qiime_type,
            coordinate_index=after_all((), lambda _: index),
            reserved_uuid=frame.output_uuids.get(name),
        ))
    frame.results = Results(frame.output_types, outputs)


@contextmanager
def mapped_store_wrapper(frame):
    """Allocate cell paths and publish their outcomes on the driver."""
    store = CellStore(frame)
    pending = {}
    cached = {}
    for coord, cell in frame.cells.items():
        views = store.committed.get(store.slots[coord])
        if views is None:
            cell.staging_paths = store.staging_paths(coord)
            pending[coord] = cell
        else:
            future = Future()
            future.set_result(views)
            cached[coord] = future

    if pending:
        store.create_attempt()
    frame.pending_cells = pending
    yield
    dispatched = frame.cell_futures
    if dispatched.keys() != pending.keys():
        raise ValueError('Cell dispatch must return each coordinate once')
    if store.claim is not None:
        # A synchronous dispatcher has already completed its cells. Commit
        # those together, then publish each remaining cell as it settles.
        ready = {coord for coord, future in dispatched.items()
                 if future.done()}
        groups = chain(
            (tuple(coord for coord in dispatched if coord in ready),)
            if ready else (),
            ((coord,) for coord in dispatched if coord not in ready),
        )
        committed = {}
        for group in groups:
            batch = after_settled((dispatched[coord] for coord in group),
                                  partial(store.commit, group))
            for coord in group:
                committed[coord] = after_all(
                    (batch,), partial(_committed_cell, coordinate=coord))
        dispatched = committed
    frame.cell_futures = cached | dispatched


def _coordinate_value(value):
    if type(value) in (str, int, float, bool, type(None)):
        return value
    if type(value) is tuple:
        return {'tuple': [_coordinate_value(item) for item in value]}
    # Axis values can also be user-defined hashable Python objects.
    return {'pickle': b64encode(dill.dumps(value)).decode('ascii')}


def _coordinate_record(coordinate):
    return [[name, _coordinate_value(value)]
            for name, value in coordinate.items()]


def _slot_key(record):
    return json.dumps(record, sort_keys=True, separators=(',', ':'))


class CellStore:
    """Numbered payloads scoped to one attempt, with a journal for reuse."""

    def __init__(self, frame):
        self.cache = frame.ctx.cache
        self.claim = frame.publication_claim
        self.axes = frame.axes
        self.attempt_id = str(uuid4())
        self.attempts = {}
        self.committed = {}
        self.slots = {coord: slot for slot, coord
                      in enumerate(frame.cells, start=1)}
        self.width = len(str(len(self.slots)))

        if self.claim is None:
            parent = Path(self.cache.get_tmp_path()) / 'mapped'
            parent.mkdir(exist_ok=True)
            self.root = Path(frame.workspace_cleanup.enter_context(
                tempfile.TemporaryDirectory(dir=parent)))
            frame.output_uuids = {name: uuid4() for name in frame.output_types}
        else:
            self.root = self.claim[0].parent
        frame.directory = self.root
        self.output_uuids = frame.output_uuids
        if self.claim is not None:
            with self.cache.lock:
                _assert_owner(*self.claim)
                self._initialize_recycle(frame)

    def _initialize_recycle(self, frame):
        plan = {
            coord: {
                'coordinate': _coordinate_record(coord),
                'outputs': {name: _coordinate_record(output)
                            for name, output in cell.output_coordinates.items()
                            if output != coord},
                'inputs': {name: None if source is None
                           else _coordinate_record(source)
                           for name, source in cell.input_coordinates.items()},
            }
            for coord, cell in frame.cells.items()
        }
        manifest_path = self.root / 'invocation.yaml'
        loader = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)
        manifest = yaml.load(manifest_path.read_text(), Loader=loader)
        journal = 'cell-commits.jsonl'
        if manifest.get('isolate_cell_journal'):
            journal = f'cell-commits.{frame.execution_uuid}.jsonl'
        self.journal = self.root / journal
        records = manifest.setdefault('slots', [])
        self.legacy_width = manifest.setdefault(
            'legacy_slot_width', len(str(len(records))))
        if all('optional' not in pattern.coverage for pattern in
               frame.action.signature.input_patterns.values()):
            # The old plans omitted input selections. With matched and
            # required inputs those selections are fixed by the coordinate.
            inferred = {
                _slot_key({k: v for k, v in record.items() if k != 'inputs'}):
                    record['inputs']
                for record in plan.values()
            }
            for record in records:
                if 'inputs' not in record and _slot_key(record) in inferred:
                    record['inputs'] = inferred[_slot_key(record)]

        slots = {_slot_key(record): slot for slot, record
                 in enumerate(records, start=1)}
        for coord, record in plan.items():
            key = _slot_key(record)
            if key not in slots:
                records.append(record)
                slots[key] = len(records)
            self.slots[coord] = slots[key]
        self.width = len(str(len(records)))
        manifest.setdefault('views', {
            name: {'uuid': str(self.output_uuids[name]),
                   'type': get_view_name(axis.view_type)}
            for name, axis in self.axes.items()
        })
        self.cache.named_pool._write_invocation(manifest_path, manifest)
        if self.journal.exists():
            self._recover()

    def _cell_directory(self, name, attempt_id):
        return (self.root / str(self.output_uuids[name])
                / 'attempts' / attempt_id / 'cells')

    def create_attempt(self):
        for name in self.output_uuids:
            self._cell_directory(name, self.attempt_id).mkdir(
                parents=True, exist_ok=True)

    def _path(self, name, slot, attempt_id, width):
        return (self._cell_directory(name, attempt_id)
                / f'{slot:0{width}d}.blob')

    def staging_paths(self, coord):
        return {
            name: self._path(name, self.slots[coord], self.attempt_id,
                             self.width)
            for name in self.output_uuids
        }

    def _views(self, slot, attempt_id, width, metadata, filtered):
        return {
            name: replace(
                metadata, opener=None if name in filtered else StagedView(
                    self._path(name, slot, attempt_id, width),
                    axis.view_type if issubclass(axis.view_type, FormatBase)
                    else None),
            )
            for name, axis in self.axes.items()
        }

    def _recover(self):
        types = {get_view_name(view): view
                 for source, targets in PluginManager().transformers.items()
                 for view in (source, *targets)}
        with self.journal.open('r+b') as stream:
            while line := stream.readline():
                if not line.endswith(b'\n'):
                    stream.truncate(stream.tell() - len(line))
                    break
                batch = json.loads(line)
                self.attempts.update(batch['failed'])
                attempt_id = batch['attempt_id']
                width = batch.get('slot_width', self.legacy_width)
                for record in batch['cells']:
                    slot = record['slot']
                    metadata = CellView(
                        None, record['start'], record['end'],
                        tuple((tuple(name) if isinstance(name, list) else name,
                               source, target,
                               tuple(types[t] for t in key) if key else None)
                              for name, source, target, key
                              in batch['traces'][record['trace']]),
                        record['attempt'],
                    )
                    self.attempts[slot] = metadata.attempt
                    views = self._views(
                        slot, attempt_id, width, metadata, record['filtered'])
                    if all(not view.present or view.opener.path.exists()
                           for view in views.values()):
                        self.committed[slot] = views

    @staticmethod
    def _record(slot, view, filtered):
        return {
            'slot': slot, 'attempt': view.attempt,
            'start': view.start, 'end': view.end, 'filtered': filtered,
            'transformers': tuple(
                (name, source, target,
                 tuple(map(get_view_name, key)) if key else None)
                for name, source, target, key in view.transformers
            ),
        }

    def _append(self, records, failed):
        if records or failed:
            traces = {}
            for record in records:
                trace = record.pop('transformers')
                record['trace'] = traces.setdefault(trace, len(traces))
            _assert_owner(*self.claim)
            batch = json.dumps({
                'attempt_id': self.attempt_id, 'slot_width': self.width,
                'cells': records,
                'failed': failed, 'traces': list(traces),
            }, separators=(',', ':'))
            with self.journal.open('a', encoding='utf-8') as stream:
                stream.write(batch + '\n')

    def commit(self, coordinates, futures):
        outcomes = {}
        records = []
        failed = []
        with self.cache.lock:
            _assert_owner(*self.claim)
            for coord, future in zip(coordinates, futures, strict=True):
                slot = self.slots[coord]
                attempt = self.attempts.get(slot, 0) + 1
                try:
                    views = future.result()
                except BaseException as error:
                    outcomes[coord] = error
                    if isinstance(error, CellError):
                        failed.append((slot, attempt))
                    continue
                numbered = {name: replace(view, attempt=attempt)
                            for name, view in views.items()}
                metadata = next(iter(numbered.values()))
                filtered = [name for name, view in views.items()
                            if not view.present]
                outcomes[coord] = numbered
                records.append(self._record(slot, metadata, filtered))
            self._append(records, failed)
        return outcomes


def _committed_cell(values, coordinate):
    outcomes, = values
    outcome = outcomes[coordinate]
    if isinstance(outcome, BaseException):
        raise outcome
    return outcome


class MappedMethod(Method):
    """Bind a map, dispatch its cells, and gather their exterior outputs."""

    _ProvCaptureCls = MappedProvenance
    _supports_parallel = True
    _first_inner_phase = FramePhase.INNER_BIND
    inner_bind_wrappers = (
        mapped_workspace_wrapper,
        recycle_lookup_wrapper,
        mapped_cells_wrapper,
        mapped_store_wrapper,
    )
    inner_apply_wrappers = (
        cell_workspace_wrapper,
        cell_provenance_wrapper,
        cell_views_wrapper,
    )

    def _prepare_coordinate_indexes(self, frame):
        """Resolve the mapped arguments' indexes in their declared axes."""
        signature = self.signature
        coverage_inputs = signature.coordinate_coverage_inputs
        indexes = {
            name: coordinate_index(
                frame.bound_arguments[name], pattern, ctx=frame.ctx,
                need_presence=name in coverage_inputs)
            for name, pattern in signature.input_patterns.items()
        }
        ready = after_all(indexes.values(), lambda values:
                          dict(zip(indexes, values, strict=True)))

        def close_on_failure(completed):
            if completed.cancelled() or completed.exception() is not None:
                for future in indexes.values():
                    future.add_done_callback(_close_ready_index)

        ready.add_done_callback(close_on_failure)
        return ready

    def _inner_bind(self, frame):
        if frame.coordinate_indexes is None:
            frame.coordinate_indexes = self._prepare_coordinate_indexes(
                frame).result()
        wrappers = chain(self.inner_bind_wrappers,
                         frame.ctx.inner_bind_wrappers)
        with ExitStack() as stack:
            for wrapper in wrappers:
                stack.enter_context(wrapper(frame))
                if frame.results is not None:
                    return frame.results
            frame.cell_futures = frame.ctx._dispatch_cells_(
                frame.pending_cells)
            # Drain dispatched cells before removing their workspace if
            # binding fails before assembly is wired up.
            frame.workspace_cleanup.callback(
                wait, tuple(frame.cell_futures.values()))
        return frame.results

    def _inner_apply(self, frame):
        frame.bound_arguments = {
            name: value.result() if isinstance(value, ProxyCell) else value
            for name, value in frame.bound_arguments.items()
        }
        return super()._inner_apply(frame)


def _close_ready_index(future):
    if not future.cancelled() and future.exception() is None:
        future.result().close()
