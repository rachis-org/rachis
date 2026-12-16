# ----------------------------------------------------------------------------
# Copyright (c) 2016-2026, QIIME 2 development team.
#
# Distributed under the terms of the Modified BSD License.
#
# The full license is in the file LICENSE, distributed with this software.
# ----------------------------------------------------------------------------

import os
import errno
import stat
import tempfile
import unittest
import unittest.mock as mock

import rachis.util as util

EXDEV = OSError(errno.EXDEV, "Invalid cross-device link")
EMLINK = OSError(errno.EMLINK, "Too many links")
ENOTSUP = OSError(errno.ENOTSUP, "Operation not supported")
EPERM = PermissionError(errno.EPERM, "unsafe operation e.g. using link wrong")
EACCES = PermissionError(errno.EACCES, "insufficient r/w permissions")
SECRET = "this is a secret for testing, don't tell anyone!"


class TestDuplicate(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory(prefix='rachis-test-temp-')
        self.dst1 = os.path.join(self.test_dir.name, 'dst1')
        self.dst2 = os.path.join(self.test_dir.name, 'dst2')
        self.dir = os.path.join(self.test_dir.name, 'dir')
        with open(self.dst2, 'w') as fh:
            fh.write("This is not the secret")
        os.mkdir(self.dir)

        self.src = os.path.join(self.test_dir.name, 'src')
        self.missing = os.path.join(self.test_dir.name, 'missing')
        with open(self.src, 'w') as fh:
            fh.write(SECRET)

    def tearDown(self):
        self.test_dir.cleanup()

    def test_src_not_exists(self):
        with self.assertRaisesRegex(FileNotFoundError, self.missing):
            util.duplicate(self.missing, self.dst1)

    def test_src_dir(self):
        with self.assertRaisesRegex(IsADirectoryError, self.dir):
            util.duplicate(self.dir, self.dst1)

    def test_dst_not_exists(self):
        util.duplicate(self.src, self.dst1)

        assert os.path.exists(self.dst1)
        with open(self.dst1) as fh:
            self.assertEqual(fh.read(), SECRET)

    def test_dst_exists(self):
        with self.assertRaisesRegex(FileExistsError, self.dst2):
            util.duplicate(self.src, self.dst2)

    def test_dst_dir(self):
        with self.assertRaisesRegex(IsADirectoryError, self.dir):
            util.duplicate(self.src, self.dir)

    @mock.patch('rachis.util.os.link', side_effect=EACCES)
    def test_perm_error_EACCES(self, mocked_link):
        with self.assertRaisesRegex(
                PermissionError, "insufficient r/w permissions"):
            util.duplicate(self.src, self.dst1)

        assert mocked_link.called

    @mock.patch('rachis.util.os.link', side_effect=EPERM)
    def test_perm_error_EPERM(self, mocked_link):
        util.duplicate(self.src, self.dst1)

        assert mocked_link.called
        assert os.path.exists(self.dst1)
        with open(self.dst1) as fh:
            self.assertEqual(fh.read(), SECRET)

    @mock.patch('rachis.util.os.link', side_effect=ENOTSUP)
    def test_operation_not_supported(self, mocked_link):
        util.duplicate(self.src, self.dst1)

        assert mocked_link.called
        assert os.path.exists(self.dst1)
        with open(self.dst1) as fh:
            self.assertEqual(fh.read(), SECRET)

    @mock.patch('rachis.util.os.link', side_effect=EMLINK)
    def test_hard_link_limit(self, mocked_link):
        util.duplicate(self.src, self.dst1)

        mocked_link.assert_called_once_with(self.src, self.dst1)
        with open(self.dst1) as fh:
            self.assertEqual(fh.read(), SECRET)

    def test_copy_fallback_preserves_metadata(self):
        os.chmod(self.src, 0o600)
        os.utime(self.src, (1000000000, 1000000000))
        with mock.patch('rachis.util.os.link', side_effect=EXDEV):
            util.duplicate(self.src, self.dst1)

        source = os.stat(self.src)
        destination = os.stat(self.dst1)
        self.assertEqual(stat.S_IMODE(destination.st_mode),
                         stat.S_IMODE(source.st_mode))
        self.assertEqual(destination.st_mtime, source.st_mtime)

    @mock.patch('rachis.util.os.link', side_effect=EXDEV)
    def test_cross_device_src_not_exists(self, mocked_link):
        with self.assertRaisesRegex(FileNotFoundError, self.missing):
            util.duplicate(self.missing, self.dst1)

    @mock.patch('rachis.util.os.link', side_effect=EXDEV)
    def test_cross_device_src_dir(self, mocked_link):
        with self.assertRaisesRegex(IsADirectoryError, self.dir):
            util.duplicate(self.dir, self.dst1)

    @mock.patch('rachis.util.os.link', side_effect=EXDEV)
    def test_cross_device_dst_not_exists(self, mocked_link):
        util.duplicate(self.src, self.dst1)

        assert mocked_link.called
        assert os.path.exists(self.dst1)
        with open(self.dst1) as fh:
            self.assertEqual(fh.read(), SECRET)

    @mock.patch('rachis.util.os.link', side_effect=EXDEV)
    def test_cross_device_dst_exists(self, mocked_link):
        with self.assertRaisesRegex(FileExistsError, self.dst2):
            util.duplicate(self.src, self.dst2)
        mocked_link.assert_not_called()
        with open(self.dst2) as fh:
            self.assertEqual(fh.read(), 'This is not the secret')

    @mock.patch('rachis.util.os.link', side_effect=EXDEV)
    def test_cross_device_dst_dir(self, mocked_link):
        with self.assertRaisesRegex(IsADirectoryError, self.dir):
            util.duplicate(self.src, self.dir)

    @mock.patch('rachis.util.os.link', side_effect=EXDEV)
    @mock.patch('rachis.util.shutil.copy2', side_effect=EACCES)
    def test_cross_device_perm_error(self, mocked_link, mocked_copyfile):
        with self.assertRaisesRegex(
                PermissionError, "insufficient r/w permissions"):
            util.duplicate(self.src, self.dst1)

        assert mocked_link.called
        assert mocked_copyfile.called


class GetFilepathFromPackageTests(unittest.TestCase):

    def test_success(self):
        # Note there is nothing special about this specific files targeted in
        # these tests, but rather I'm just testing that different file names in
        # different subpackages can be found, exist, and are non-empty
        # (indicating they can be opened and read). If this test fails in the
        # future because the specific file(s) referenced are no longer part of
        # the package, or have moved, we can just update this test to point to
        # other non-empty data resources in the package.

        fp = util.get_filepath_from_package('rachis', 'citations.bib')
        self.assertTrue(fp.exists(), f"Observed path does not exist: {fp}.")
        self.assertTrue(len(fp.open('r').read()) > 0,
                        f"No contents found in {fp}.")

        fp = util.get_filepath_from_package(
            'rachis.core.archive.provenance_lib', 'assets/python_howto.txt')
        self.assertTrue(fp.exists(), f"Observed path does not exist: {fp}.")
        self.assertTrue(len(fp.open('r').read()) > 0,
                        f"No contents found in {fp}.")

    def test_failure(self):
        with self.assertRaisesRegex(FileNotFoundError, "-exists.txt does not"):
            util.get_filepath_from_package(
                'rachis', 'i-hope-this-filename-never-exists.txt')


if __name__ == '__main__':
    unittest.main()
