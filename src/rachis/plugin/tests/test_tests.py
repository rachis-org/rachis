# ----------------------------------------------------------------------------
# Copyright (c) 2016-2026, QIIME 2 development team.
#
# Distributed under the terms of the Modified BSD License.
#
# The full license is in the file LICENSE, distributed with this software.
# ----------------------------------------------------------------------------

import unittest
import tempfile

import pytest

from rachis.core.testing.examples import concatenate_ints_simple
from rachis.core.testing.format import SingleIntFormat
from rachis.core.testing.util import get_dummy_plugin
from rachis.plugin.testing import TestPluginBase, usage_test


class TestTesting(TestPluginBase):
    package = 'rachis.sdk.tests'

    def setUp(self):
        self.plugin = get_dummy_plugin()

        # TODO standardize temporary directories created by QIIME 2
        # create a temporary data_dir for sample Visualizations
        self.test_dir = tempfile.TemporaryDirectory(prefix='rachis-test-temp-')

    def tearDown(self):
        self.test_dir.cleanup()

    def test_transformer_in_other_plugin(self):
        _, obs = self.transform_format(SingleIntFormat, str,
                                       filename='singleint.txt')

        self.assertEqual('42', obs)

    def test_examples(self):
        self.execute_examples()

    @concatenate_ints_simple.create_assertions
    def test_usage_test_method(self, results):
        self.assertEqual(str(results.ints_d.type), 'IntSequence1')


@concatenate_ints_simple.create_assertions
def test_usage_test_runs_action(tmp_path, results):
    assert results.ints_d.view(list) == [0, 1, 2, 3, 4, 5, 6, 7, 8, 4, 2]
    assert tmp_path.is_dir()


def test_usage_test_rejects_unregistered_example_with_same_name():
    @usage_test
    def concatenate_ints_simple(use):
        pytest.fail('An unregistered example must not execute')

    @concatenate_ints_simple.create_assertions
    def assert_example(results):
        pytest.fail('Assertions require a registered example')

    with pytest.raises(AssertionError, match='not registered'):
        assert_example()


if __name__ == '__main__':
    unittest.main()
