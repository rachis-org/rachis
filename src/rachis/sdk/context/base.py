# ----------------------------------------------------------------------------
# Copyright (c) 2016-2026, QIIME 2 development team.
#
# Distributed under the terms of the Modified BSD License.
#
# The full license is in the file LICENSE, distributed with this software.
# ----------------------------------------------------------------------------
from concurrent.futures import CancelledError, Future
from contextlib import ExitStack
from types import MappingProxyType

from rachis.plugin import IContext
from rachis.core.cache import get_cache
import rachis.sdk
from rachis.sdk.futures import as_future


class Context(IContext):
    outer_bind_wrappers = ()
    inner_bind_wrappers = ()
    inner_apply_wrappers = ()
    execution_metadata = MappingProxyType({'type': 'synchronous'})

    def __init__(self, action_obj=None, parent=None):
        if parent is not None:
            self.cache = parent.cache
        else:
            self.cache = get_cache()
            # Only ever do this on the root context. We only want to index the
            # pool once before we start adding our own stuff to it.
            with self.cache.lock:
                if self.cache.named_pool is not None:
                    self.cache.named_pool.create_index()

        if action_obj is None and parent is not None:
            raise ValueError('Only parentless contexts can be instantiated '
                             'without an action_obj')

        self.action_obj = action_obj
        self._parent = parent
        self._scopes = []
        self.execution_metadata = dict(type(self).execution_metadata)

    def _dispatch_action_(self, frame):
        """Resume an owned continuation and return its exterior result."""
        return frame()._result()

    def _track_results(self, results):
        ctx = self
        while ctx is not None and not ctx._scopes:
            ctx = ctx._parent
        if ctx is None:
            return

        futures, _ = ctx._scopes[-1]
        if isinstance(results, rachis.sdk.Results):
            futures.extend(rachis.sdk.Results._futures(results))
        elif isinstance(results, Future):
            futures.append(results)

    def __enter__(self):
        """Start a scope for action results tracked through this context."""
        self._scopes.append(([], ExitStack()))
        return self

    def __exit__(self, exc_type, exc, traceback):
        futures, cleanup = self._scopes[-1]
        failure = None
        try:
            for future in futures:
                try:
                    error = future.exception()
                except CancelledError as cancelled:
                    error = cancelled
                if failure is None and error is not None:
                    failure = error
        finally:
            self._scopes.pop()
            cleanup.close()

        if exc is None and failure is not None:
            raise failure

    def __getstate__(self):
        state = self.__dict__.copy()
        state['_scopes'] = []
        return state

    def _defer_cleanup(self, cleanup):
        """Keep resources alive for consumers outside nested scopes."""
        owner = None
        ctx = self
        while ctx is not None:
            if ctx._scopes:
                _, owner = ctx._scopes[0]
            ctx = ctx._parent
        if owner is not None:
            owner.callback(cleanup.pop_all().close)

    def _dispatch_cells_(self, cells):
        """Return a future for each coordinate's settled execution outcome.

        Once work has been queued, report submission failures through the
        futures for the remaining coordinates. The caller uses the full
        mapping to keep the workspace alive until queued work finishes.
        """
        return {coord: as_future(cell) for coord, cell in cells.items()}

    def get_action(self, plugin: str, action: str):
        """Return a function matching the callable API of an action.
        This function is aware of the pipeline context and manages its own
        cleanup as appropriate.
        """
        plugin = plugin.replace('_', '-')

        pm = rachis.sdk.PluginManager()
        try:
            plugin_obj = pm.plugins[plugin]
        except KeyError:
            raise ValueError("A plugin named %r could not be found." % plugin)

        try:
            new_action_obj = plugin_obj.actions[action]
        except KeyError:
            raise ValueError(
                "An action named %r was not found for plugin %r"
                % (action, plugin))

        def context_factory():
            # Independent applications of the same callable need independent
            # Contexts and execution metadata, including parallel workers.
            return self.__class__(new_action_obj, parent=self)

        return new_action_obj._outer_bind(context_factory)


    def make_artifact(self, type, view, view_type=None):
        """Return a new artifact from a given view.

        This artifact is automatically tracked and cleaned by the pipeline
        context.
        """
        artifact = rachis.sdk.Artifact.import_data(type, view, view_type)
        self.add_reference(artifact)
        return artifact

    def make_report(self, template, collection, descriptions=None):
        """Create a report from visualizations and descriptions.

        Descriptions are plain text with the same keys as the collection.
        """
        viz = rachis.sdk.Visualization.make_report(
            # wait for any proxies via .result()
            template, {k: v.result() for k, v in collection.items()},
            descriptions=descriptions)
        self.add_reference(viz)
        return viz

    # NOTE: We end up with both the artifact and the pipeline alias of artifact
    # in the named cache in the end. We only have the pipeline alias in the
    # process pool
    def add_reference(self, ref):
        """Add a reference to something destructable that will be owned by the
           parent scope. The reason it needs to be tracked is so that on
           failure, a context can still identify what will (no longer) be
           returned.
        """
        with self.cache.lock:
            new_ref = self.cache.process_pool.save(ref)

            if self.cache.named_pool is not None:
                self.cache.named_pool.save(new_ref)

        # Return an artifact backed by the data in the cache
        return new_ref
