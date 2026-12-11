# Copyright 2019 Matthew Treinish
# Copyright (c) 2009 testtools developers.
#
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

import functools
import os
import sys
import threading
import time
import unittest


def filter_by_ids(suite_or_case, test_ids):
    """Remove tests from suite_or_case where their id is not in test_ids.

    :param suite_or_case: A test suite or test case.
    :param test_ids: Something that supports the __contains__ protocol.
    :return: suite_or_case, unless suite_or_case was a case that itself
        fails the predicate when it will return a new unittest.TestSuite with
        no contents.

    For subclasses of TestSuite, filtering is done by:
        - attempting to call suite.filter_by_ids(test_ids)
        - if there is no method, iterating the suite and identifying tests to
          remove, then removing them from _tests, manually recursing into
          each entry.

    For objects with an id() method - TestCases, filtering is done by:
        - attempting to return case.filter_by_ids(test_ids)
        - if there is no such method, checking for case.id() in test_ids
          and returning case if it is, or TestSuite() if it is not.

    For anything else, it is not filtered - it is returned as-is.

    To provide compatibility with this routine for a custom TestSuite, just
    define a filter_by_ids() method that will return a TestSuite equivalent to
    the original minus any tests not in test_ids.
    Similarly to provide compatibility for a custom TestCase that does
    something unusual define filter_by_ids to return a new TestCase object
    that will only run test_ids that are in the provided container. If none
    would run, return an empty TestSuite().

    The contract for this function does not require mutation - each filtered
    object can choose to return a new object with the filtered tests. However
    because existing custom TestSuite classes in the wild do not have this
    method, we need a way to copy their state correctly which is tricky:
    thus the backwards-compatible code paths attempt to mutate in place rather
    than guessing how to reconstruct a new suite.
    """
    # Compatible objects
    if hasattr(suite_or_case, "filter_by_ids"):
        return suite_or_case.filter_by_ids(test_ids)
    # TestCase objects.
    if hasattr(suite_or_case, "id"):
        if suite_or_case.id() in test_ids:
            return suite_or_case
        else:
            return unittest.TestSuite()
    # Standard TestSuites or derived classes [assumed to be mutable].
    if isinstance(suite_or_case, unittest.TestSuite):
        filtered = []
        for item in suite_or_case:
            filtered.append(filter_by_ids(item, test_ids))
        suite_or_case._tests[:] = filtered
    # Everything else:
    return suite_or_case


def order_suite_by_ids(suite, test_ids):
    """Order the tests of a suite according to a list of test ids.

    Rebuilds the suite with the tests sorted in the order of test_ids:
    the runner honors the order of the id list it was given (--random
    feeds a shuffled list). Unknown ids are skipped, a duplicated id is
    only run once, and ids of the suite that are not in the list (which
    the discovery kept but the list did not mention) are appended at the
    end in their original order, so that no test is lost.

    :param suite: A test suite.
    :param test_ids: The ordered test ids.
    :return: A new unittest.TestSuite with the tests in order.
    """
    by_id = {}
    for test in iterate_tests(suite):
        by_id.setdefault(test.id(), test)
    ordered = []
    seen = set()
    for test_id in test_ids:
        if test_id in seen:
            continue
        seen.add(test_id)
        test = by_id.pop(test_id, None)
        if test is not None:
            ordered.append(test)
    # The tests the list did not mention keep running at the end, in
    # their original order.
    ordered.extend(by_id.values())
    return unittest.TestSuite(ordered)


def iterate_tests(test_suite_or_case):
    """Iterate through all of the test cases in 'test_suite_or_case'."""
    try:
        suite = iter(test_suite_or_case)
    except TypeError:
        yield test_suite_or_case
    else:
        for test in suite:
            for subtest in iterate_tests(test):
                yield subtest


def list_test(test):
    """Return the test ids that would be run if test() was run.

    When things fail to import they can be represented as well, though
    we use an ugly hack (see http://bugs.python.org/issue19746 for details)
    to determine that. The difference matters because if a user is
    filtering tests to run on the returned ids, a failed import can reduce
    the visible tests but it can be impossible to tell that the selected
    test would have been one of the imported ones.

    :return: A tuple of test ids that would run and error strings
        describing things that failed to import.
    """
    unittest_import_strs = {
        "unittest2.loader.ModuleImportFailure.",
        "unittest.loader.ModuleImportFailure.",
        "discover.ModuleImportFailure.",
        "unittest.loader._FailedTest.",
    }
    test_ids = []
    errors = []
    for test in iterate_tests(test):
        # Much ugly.
        for prefix in unittest_import_strs:
            if test.id().startswith(prefix):
                errors.append(test.id()[len(prefix) :])
                break
        else:
            test_ids.append(test.id())
    return test_ids, errors


class ListingProgress:
    """Report the progress of a test discovery while it runs.

    Discovering a test tree imports every test module, which for a
    large tree can stay silent for minutes when a module is slow to
    import or when a load_tests hook builds its tests. While the
    enumeration runs, the count of the tests found so far is written
    to the stream every ``interval`` seconds, one complete line per
    tick, so that line-oriented build logs (sbuild, Jenkins) show each
    count as it happens. When the discovery completes and anything was
    printed, the total and the elapsed time are written, for example::

        Discovering tests: 0
        Discovering tests: 39
        Discovering tests: 293.
        Discovered 293 tests in 42 seconds.

    A discovery that completes before the first tick prints nothing,
    so that the output of a fast project is left unchanged.
    """

    def __init__(self, interval=5.0, stream=None):
        self._interval = interval
        self._stream = sys.stderr if stream is None else stream
        self._count = 0
        self._started = time.monotonic()
        self._ticked = False
        self._stop = threading.Event()
        # The clock starts now, so that a tree whose very first module
        # is slow to import is covered too. The ticker is a daemon: a
        # child that dies without reaching done() (an interpreter
        # exiting on an error) does not wait for it.
        self._thread = threading.Thread(target=self._tick_loop, daemon=True)
        self._thread.start()

    def bump(self, count):
        """Add the tests of a loaded module to the count found so far."""
        self._count += count

    def _tick_loop(self):
        while not self._stop.wait(self._interval):
            self._write("Discovering tests: %d\n" % self._count)

    def _write(self, message):
        self._ticked = True
        self._stream.write(message)
        self._stream.flush()

    def done(self):
        """Stop ticking, and report the total if anything was printed."""
        self._stop.set()
        self._thread.join()
        if not self._ticked:
            return
        elapsed = int(time.monotonic() - self._started)
        self._write("Discovering tests: %d.\n" % self._count)
        self._stream.write(
            "Discovered %d tests in %d seconds.\n" % (self._count, elapsed)
        )
        self._stream.flush()


class ListingTestLoader(unittest.TestLoader):
    """A TestLoader that counts the tests as the discovery finds them.

    When ``report`` is true, a ListingProgress is created right away,
    so that its clock covers the import of the very first test module,
    and every module load feeds it the number of tests the module
    defines. Without ``report`` -- the child processes that run the
    tests also discover the tree -- nothing is created and nothing is
    reported.
    """

    def __init__(self, report=False, interval=5.0, stream=None):
        super().__init__()
        self.listing_progress = ListingProgress(interval, stream) if report else None

    def loadTestsFromModule(self, module, *args, **kwargs):
        suite = super().loadTestsFromModule(module, *args, **kwargs)
        if self.listing_progress is not None and suite is not None:
            # A load_tests hook may return None (gnocchi's
            # functional_live gabbi module, when GNOCCHI_ENDPOINT is not
            # set): the discovery then yields no tests for the module.
            self.listing_progress.bump(suite.countTestCases())
        return suite


class TestProgram(unittest.TestProgram):

    # defaults for testing
    module = None
    verbosity = 1
    failfast = catchbreak = buffer = progName = None
    _discovery_parser = None

    def __init__(
        self,
        module="__main__",
        defaultTest=None,
        argv=None,
        testRunner=None,
        testLoader=unittest.defaultTestLoader,
        exit=False,
        verbosity=1,
        failfast=None,
        catchbreak=None,
        buffer=None,
        warnings=None,
        tb_locals=False,
    ):
        if isinstance(module, str):
            self.module = __import__(module)
            for part in module.split(".")[1:]:
                self.module = getattr(self.module, part)
        else:
            self.module = module
        if argv is None:
            argv = sys.argv

        self.exit = exit
        self.failfast = failfast
        self.catchbreak = catchbreak
        self.verbosity = verbosity
        self.buffer = buffer
        self.tb_locals = tb_locals
        if warnings is None and not sys.warnoptions:
            # even if DeprecationWarnings are ignored by default
            # print them anyway unless other warnings settings are
            # specified by the warnings arg or the -W python flag
            self.warnings = "default"
        else:
            # here self.warnings is set either to the value passed
            # to the warnings args or to None.
            # If the user didn't pass a value self.warnings will
            # be None. This means that the behavior is unchanged
            # and depends on the values passed to -W.
            self.warnings = warnings
        self.defaultTest = defaultTest
        # XXX: Local edit (see http://bugs.python.org/issue22860)
        self.listtests = False
        self.load_list = None
        self.honor_list_order = False
        self.testRunner = testRunner
        self.testLoader = testLoader
        self.progName = os.path.basename(argv[0])
        self.parseArgs(argv)
        # XXX: Local edit (see http://bugs.python.org/issue22860)
        if self.load_list:
            # TODO(mtreinish): preserve existing suites (like testresources
            # does in OptimisingTestSuite.add, but with a standard protocol).
            # This is needed because the load_tests hook allows arbitrary
            # suites, even if that is rarely used.
            source = open(self.load_list, "rb")
            try:
                lines = source.readlines()
            finally:
                source.close()
            test_ids = {line.strip().decode("utf-8") for line in lines}
            self.test = filter_by_ids(self.test, test_ids)
            if self.honor_list_order:
                # The order of the list file is honored only when asked:
                # --random feeds the runner a shuffled list and asks for
                # that order, while the default parallel scheduler keeps
                # the tests in the discovery order (reordering them here
                # would also flatten the suites the load_tests hooks
                # built, losing their custom run()).
                self.test = order_suite_by_ids(
                    self.test, [line.strip().decode("utf-8") for line in lines]
                )
        # XXX: Local edit (see http://bugs.python.org/issue22860)
        if not self.listtests:
            self.runTests()
        else:
            runner = self._get_runner()
            if hasattr(runner, "list"):
                try:
                    runner.list(self.test, loader=self.testLoader)
                except TypeError:
                    runner.list(self.test)
            else:
                for test in iterate_tests(self.test):
                    sys.stdout.write("%s\n" % test.id())

    def _getParentArgParser(self):
        parser = super(TestProgram, self)._getParentArgParser()
        # XXX: Local edit (see http://bugs.python.org/issue22860)
        parser.add_argument(
            "-l",
            "--list",
            dest="listtests",
            default=False,
            action="store_true",
            help="List tests rather than executing them",
        )
        parser.add_argument(
            "--load-list",
            dest="load_list",
            default=None,
            help="Specifies a file containing test ids, only tests matching "
            "those ids are executed",
        )
        parser.add_argument(
            "--honor-list-order",
            dest="honor_list_order",
            default=False,
            action="store_true",
            help="Run the tests in the order of the --load-list file "
            "instead of the discovery order. Used by stestr run "
            "--random, which feeds a shuffled list",
        )
        return parser

    def _get_runner(self):
        testRunner = self.testRunner
        try:
            testRunner = self.testRunner(
                failfast=self.failfast, tb_locals=self.tb_locals
            )
        except TypeError:
            testRunner = self.testRunner()
        # If for some reason we failed to initialize the runner initialize
        # with defaults
        if isinstance(testRunner, functools.partial):
            testRunner = self.testRunner()
        return testRunner

    def runTests(self):
        if self.catchbreak:
            unittest.installHandler()
        testRunner = self._get_runner()
        self.result = testRunner.run(self.test)
