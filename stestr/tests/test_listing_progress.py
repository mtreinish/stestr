# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

import io
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time

from stestr.subunit_runner import program
from stestr import testlist
from stestr.tests import base


MODULE_A = """\
    import unittest

    class TestA(unittest.TestCase):
        pass

    for _i in range(2):
        setattr(TestA, "test_a_%d" % _i, lambda self: None)
"""

# A load_tests hook generates tests at load time, like gabbi does: the
# discovery only sees them through loadTestsFromModule.
MODULE_B_LOAD_TESTS = """\
    import unittest

    def _make(_i):
        class TestGenerated(unittest.TestCase):
            def test_x(self):
                pass

        return TestGenerated()

    def load_tests(loader, tests, pattern):
        return unittest.TestSuite([_make(_i) for _i in range(3)])
"""

# A load_tests hook returning None is legitimate: the discovery then
# yields no tests for the module (gnocchi's functional_live gabbi
# module, when GNOCCHI_ENDPOINT is not set).
MODULE_C_LOAD_TESTS_NONE = """\
    def load_tests(loader, tests, pattern):
        return None
"""


class TestListingProgress(base.TestCase):
    def setUp(self):
        super().setUp()
        self.tempdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tempdir, True)

    def _write_tree(self, modules):
        for name, content in modules.items():
            with open(os.path.join(self.tempdir, name), "w") as module_file:
                module_file.write(textwrap.dedent(content))
            # A previous test may have imported a module of the same
            # name from its own tree: drop it, so that the discovery
            # imports the file just written.
            sys.modules.pop(name[:-3], None)
            self.addCleanup(sys.modules.pop, name[:-3], None)

    def _discover(self, loader):
        return loader.discover(self.tempdir, "test*.py", self.tempdir)

    def _run_child(self, extra_args):
        repo_root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = repo_root + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "stestr.subunit_runner.run",
                "discover",
                "-t",
                self.tempdir,
                self.tempdir,
            ]
            + extra_args,
            cwd=self.tempdir,
            env=env,
            capture_output=True,
        )

    def test_loader_counts_the_tests_of_every_module(self):
        self._write_tree({"test_a.py": MODULE_A, "test_b.py": MODULE_B_LOAD_TESTS})
        stream = io.StringIO()
        loader = program.ListingTestLoader(report=True, interval=60.0, stream=stream)
        self._discover(loader)
        self.assertIsNotNone(loader.listing_progress)
        self.assertEqual(5, loader.listing_progress._count)
        # The listing was faster than the interval: nothing was printed,
        # not even by done().
        loader.listing_progress.done()
        self.assertEqual("", stream.getvalue())

    def test_loader_tolerates_a_none_returning_load_tests(self):
        self._write_tree({"test_a.py": MODULE_A, "test_c.py": MODULE_C_LOAD_TESTS_NONE})
        stream = io.StringIO()
        loader = program.ListingTestLoader(report=True, interval=60.0, stream=stream)
        suite = self._discover(loader)
        self.assertIsNotNone(loader.listing_progress)
        # Only the tests of the module whose hook returned a suite.
        self.assertEqual(2, loader.listing_progress._count)
        self.assertEqual(2, suite.countTestCases())
        loader.listing_progress.done()
        self.assertEqual("", stream.getvalue())

    def test_loader_does_not_report_when_not_listing(self):
        self._write_tree({"test_a.py": MODULE_A})
        stream = io.StringIO()
        loader = program.ListingTestLoader(interval=0.01, stream=stream)
        self._discover(loader)
        self.assertIsNone(loader.listing_progress)
        time.sleep(0.05)
        self.assertEqual("", stream.getvalue())

    def test_progress_prints_the_running_count(self):
        stream = io.StringIO()
        progress = program.ListingProgress(interval=0.01, stream=stream)
        progress.bump(39)
        deadline = time.monotonic() + 2
        while not progress._ticked and time.monotonic() < deadline:
            time.sleep(0.005)
        progress.done()
        output = stream.getvalue()
        self.assertTrue(output.startswith("Discovering tests: 39\n"))
        self.assertIn("Discovering tests: 39.\n", output)
        self.assertRegex(output, r"Discovered 39 tests in \d+ seconds\.\n$")

    def test_progress_is_silent_when_the_listing_is_fast(self):
        stream = io.StringIO()
        progress = program.ListingProgress(interval=60.0, stream=stream)
        progress.bump(293)
        progress.done()
        self.assertEqual("", stream.getvalue())

    def test_progress_is_silent_without_tests(self):
        # The interval is far longer than any realistic scheduling
        # delay, so that a slow runner cannot fire a tick (which would
        # print "Discovering tests: 0") between the construction and
        # the done() call: the test must not depend on wall-clock
        # timing.
        stream = io.StringIO()
        progress = program.ListingProgress(interval=1000, stream=stream)
        progress.done()
        self.assertEqual("", stream.getvalue())

    def test_child_listing_leaves_stderr_silent_when_fast(self):
        self._write_tree({"test_a.py": MODULE_A, "test_b.py": MODULE_B_LOAD_TESTS})
        proc = self._run_child(["--list"])
        self.assertEqual(0, proc.returncode, proc.stderr)
        # The enumeration on stdout is subunit v2: decode it the same
        # way the parent process does.
        listed = testlist.parse_enumeration(proc.stdout)
        self.assertEqual(5, len(listed))
        # A fast discovery must not report a listing progress. The
        # stderr is not asserted empty: a child interpreter is free to
        # print its own warnings, and only the progress lines are this
        # test's subject.
        self.assertNotIn(b"Discovering tests", proc.stderr)

    def test_child_run_does_not_report(self):
        # The children that run the tests discover the tree with a
        # --load-list run: none of them may report a listing progress.
        self._write_tree({"test_a.py": MODULE_A})
        with open(os.path.join(self.tempdir, "ids.txt"), "w") as ids_file:
            ids_file.write("test_a.TestA.test_a_0\ntest_a.TestA.test_a_1\n")
        proc = self._run_child(["--load-list", "ids.txt"])
        self.assertEqual(0, proc.returncode)
        # The run path already writes an unrelated RuntimeWarning to
        # stderr on Python 3.13 (TestResult has no addDuration method):
        # the invariant is that no discovery progress is reported.
        self.assertNotIn("Discovering tests:", proc.stderr.decode())
