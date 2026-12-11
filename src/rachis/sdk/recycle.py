# ----------------------------------------------------------------------------
# Copyright (c) 2016-2026, QIIME 2 development team.
#
# Distributed under the terms of the Modified BSD License.
#
# The full license is in the file LICENSE, distributed with this software.
# ----------------------------------------------------------------------------

"""Look up finished results during action binding."""

from contextlib import contextmanager
import warnings

from rachis.core.type import HashableInvocation, is_collection_type
from rachis.sdk.proxy import contains_proxy
from rachis.sdk.result import ResultCollection
from rachis.sdk.results import Results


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


def _load_results(pool, outputs, invocation):
    cached = pool.index[invocation]
    loaded = {}
    for name, spec in outputs.items():
        output = cached[name]
        if not is_collection_type(spec.qiime_type):
            loaded[name] = pool.load(output)
            continue

        order = sorted(output, key=lambda elem: elem.idx)
        if len(order) != order[0].total or any(
            elem.total != order[0].total for elem in order
        ):
            warnings.warn("Incomplete collection found when recycling, "
                          "collection will be remade")
            return None
        loaded[name] = ResultCollection({
            elem.item_name: pool.load(output[elem]) for elem in order
        })

    return Results(loaded.keys(), loaded.values())


@contextmanager
def recycle_lookup_wrapper(frame):
    """Reuse finished results from the active named pool."""
    if frame.results is None and frame.ctx._parent is not None:
        pool = frame.ctx.cache.named_pool
        if pool is not None and not contains_proxy(frame.bound_arguments):
            invocation = _invocation(frame.action, frame.bound_arguments)
            try:
                frame.results = _load_results(
                    pool, frame.action.signature.outputs, invocation)
            except KeyError:
                # The index may be stale if the pool was removed.
                pass
    yield
