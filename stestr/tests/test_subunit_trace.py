# Copyright 2015 SUSE Linux GmbH
# All Rights Reserved.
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

from datetime import datetime as dt
import io
import os
import sys
from unittest.mock import patch

from ddt import data
from ddt import ddt
from ddt import unpack
from iso8601 import UTC
from subunit.v2 import StreamResultToBytes

from stestr import subunit_trace
from stestr.tests import base


@ddt
class TestSubunitTrace(base.TestCase):
    def setUp(self):
        super().setUp()
        # NOTE(mtreinish): subunit-trace relies on a global to track results
        # with the expectation that it's run once per python interpreter
        # (like per stestr run or other command). Make sure to clear those on
        # each test to isolate the tests from each other.
        subunit_trace.RESULTS = {}
        subunit_trace.FAILS = []

    @data(
        (
            [dt(2015, 4, 17, 22, 23, 14, 111111), dt(2015, 4, 17, 22, 23, 14, 111111)],
            "0.000000s",
        ),
        (
            [dt(2015, 4, 17, 22, 23, 14, 111111), dt(2015, 4, 17, 22, 23, 15, 111111)],
            "1.000000s",
        ),
        ([dt(2015, 4, 17, 22, 23, 14, 111111), None], ""),
    )
    @unpack
    def test_get_durating(self, timestamps, expected_result):
        self.assertEqual(subunit_trace.get_duration(timestamps), expected_result)

    @data(
        (
            [dt(2015, 4, 17, 22, 23, 14, 111111), dt(2015, 4, 17, 22, 23, 14, 111111)],
            0.0,
        ),
        (
            [dt(2015, 4, 17, 22, 23, 14, 111111), dt(2015, 4, 17, 22, 23, 15, 111111)],
            1.0,
        ),
        ([dt(2015, 4, 17, 22, 23, 14, 111111), None], 0.0),
    )
    @unpack
    def test_run_time(self, timestamps, expected_result):
        patched_res = {0: [{"timestamps": timestamps}]}
        with patch.dict(subunit_trace.RESULTS, patched_res, clear=True):
            self.assertEqual(subunit_trace.run_time(), expected_result)

    def test_trace(self):
        regular_stream = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "sample_streams/successful.subunit",
        )
        bytes_ = io.BytesIO()
        with open(regular_stream, "rb") as stream:
            bytes_.write(bytes(stream.read()))
        bytes_.seek(0)
        stdin = io.TextIOWrapper(io.BufferedReader(bytes_))
        returncode = subunit_trace.trace(stdin, sys.stdout)
        self.assertEqual(0, returncode)

    def test_trace_with_all_skips(self):
        regular_stream = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "sample_streams/all_skips.subunit",
        )
        bytes_ = io.BytesIO()
        with open(regular_stream, "rb") as stream:
            bytes_.write(bytes(stream.read()))
        bytes_.seek(0)
        stdin = io.TextIOWrapper(io.BufferedReader(bytes_))
        returncode = subunit_trace.trace(stdin, sys.stdout)
        self.assertEqual(1, returncode)

    def test_trace_with_failures(self):
        regular_stream = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "sample_streams/failure.subunit"
        )
        bytes_ = io.BytesIO()
        with open(regular_stream, "rb") as stream:
            bytes_.write(bytes(stream.read()))
        bytes_.seek(0)
        stdin = io.TextIOWrapper(io.BufferedReader(bytes_))
        returncode = subunit_trace.trace(stdin, sys.stdout)
        self.assertEqual(1, returncode)

    def test_trace_with_stuck_inprogress(self):
        output = io.BytesIO()
        stream = StreamResultToBytes(output)
        stream.startTestRun()
        stream.status(
            test_id="test_passes", test_status="inprogress", timestamp=dt.now(UTC)
        )
        stream.status(
            test_id="test_segfault", test_status="inprogress", timestamp=dt.now(UTC)
        )
        stream.status(
            test_id="test_passes", test_status="success", timestamp=dt.now(UTC)
        )
        stream.stopTestRun()
        output.seek(0)
        # capture stderr for test
        stderr = io.StringIO()
        sys_err = sys.stderr
        sys.stderr = stderr

        def restore_stderr():
            sys.stderr = sys_err

        self.addCleanup(restore_stderr)
        stdin = io.TextIOWrapper(io.BufferedReader(output))
        returncode = subunit_trace.trace(stdin, sys.stdout)
        self.assertEqual(1, returncode)
        stderr.seek(0)
        expected = """
The following tests exited without returning a status
and likely segfaulted or crashed Python:

\t* test_segfault
"""
        self.assertEqual(stderr.read(), expected)


class _TickClock:
    """A clock advancing by a fixed number of seconds at every call.

    The DynamicProgress of a test reads it once at its construction
    (that value is the beginning of the run) and once per rendered
    line, so the elapsed time of the first rendered line is the step,
    the one of the second line twice the step, and so on. It mimics
    time.monotonic: the values are seconds since an arbitrary origin.
    """

    def __init__(self, step):
        self.now = 0.0
        self.step = float(step)

    def __call__(self):
        value = self.now
        self.now += self.step
        return value


class TestDynamicProgress(base.TestCase):
    def test_elapsed_before_first_completion(self):
        # The elapsed time is the wall clock time of the run, displayed
        # from the start; only the ETA is unknown until a first test
        # completed.
        progress = subunit_trace.DynamicProgress(312, clock=_TickClock(5))
        self.assertEqual("[ 0/312 (0.0%) Time: 00:00:05, ETA: unknown]", str(progress))

    def test_mid_run(self):
        # 42 done tests over 312, 83s elapsed since the beginning of
        # the run: the ETA extrapolates the average wall clock duration
        # of the done tests to the 270 remaining ones.
        progress = subunit_trace.DynamicProgress(312, clock=_TickClock(83))
        for i in range(42):
            progress.record_stop()
        self.assertEqual(
            "[ 42/312 (13.5%) Time: 00:01:23, ETA: ~00:08:53]", str(progress)
        )

    def test_completion(self):
        progress = subunit_trace.DynamicProgress(312, clock=_TickClock(600))
        for i in range(312):
            progress.record_stop()
        self.assertEqual(
            "[ 312/312 (100.0%) Time: 00:10:00, ETA: ~00:00:00]", str(progress)
        )

    def test_rounds_the_percentage(self):
        progress = subunit_trace.DynamicProgress(3, clock=_TickClock(9))
        progress.record_stop()
        progress.record_stop()
        self.assertEqual("[ 2/3 (66.7%) Time: 00:00:09, ETA: ~00:00:04]", str(progress))

    def test_clamps_out_of_range_counts(self):
        # Without the scheduled ids, results for unscheduled tests
        # cannot be recognized: the total stays constant and the
        # display clamps at it.
        progress = subunit_trace.DynamicProgress(3, clock=_TickClock(4))
        for i in range(5):
            progress.record_stop()
        self.assertEqual(
            "[ 3/3 (100.0%) Time: 00:00:04, ETA: ~00:00:00]", str(progress)
        )

    def test_unknown_eta_when_the_clock_did_not_move(self):
        # A clock that did not move since the beginning of the run
        # leaves nothing to extrapolate from: the ETA is unknown
        # instead of a zero or negative value.
        progress = subunit_trace.DynamicProgress(312, clock=_TickClock(0))
        progress.record_stop()
        self.assertEqual("[ 1/312 (0.3%) Time: 00:00:00, ETA: unknown]", str(progress))

    def test_counts_the_rendered_results(self):
        # The completed tests are counted from the results rendered
        # here: the number on a line is the position of the line in the
        # output of the run, advancing by one per rendered result. It
        # is never a counter shared with the workers: the workers
        # complete tests faster than this process renders them, and
        # their count would start far into the run and repeat itself
        # across the lines of a log.
        progress = subunit_trace.DynamicProgress(3, clock=_TickClock(9))
        progress.record_stop()
        progress.record_stop()
        self.assertEqual("[ 2/3 (66.7%) Time: 00:00:09, ETA: ~00:00:04]", str(progress))

    def test_grows_the_total_on_unscheduled_results(self):
        # A test that multiplies at run time (e.g. a scenario-based
        # test) reports results for ids the scheduler never scheduled:
        # each of them extends the total by one as it is rendered, so
        # the displayed total is a live estimate of the size of the
        # suite.
        progress = subunit_trace.DynamicProgress(
            3, scheduled_ids={"a", "b", "c"}, clock=_TickClock(9)
        )
        progress.record_stop("a")
        progress.record_stop("b")
        progress.record_stop("scenario1")
        self.assertEqual("[ 3/4 (75.0%) Time: 00:00:09, ETA: ~00:00:03]", str(progress))

    def test_scheduled_results_do_not_grow_the_total(self):
        progress = subunit_trace.DynamicProgress(
            3, scheduled_ids={"a", "b", "c"}, clock=_TickClock(9)
        )
        progress.record_stop("a")
        progress.record_stop("b")
        self.assertEqual("[ 2/3 (66.7%) Time: 00:00:09, ETA: ~00:00:04]", str(progress))

    def test_ends_on_the_rendered_total(self):
        # The run ends at exactly 100% of the results the suite
        # rendered, even when it rendered more results than the tests
        # scheduled at discovery.
        progress = subunit_trace.DynamicProgress(
            3, scheduled_ids={"a", "b", "c"}, clock=_TickClock(4)
        )
        for test_id in ["a", "b", "c", "extra1", "extra2"]:
            progress.record_stop(test_id)
        self.assertEqual(
            "[ 5/5 (100.0%) Time: 00:00:04, ETA: ~00:00:00]", str(progress)
        )

    def test_a_clone_takes_the_place_of_its_scheduled_test(self):
        # A test that multiplies at run time replaces its scheduled id
        # with clone ids derived from it, and the bare id never
        # renders: the first clone takes the place of the scheduled
        # test, so the total does not grow for it.
        progress = subunit_trace.DynamicProgress(
            3, scheduled_ids={"a", "b", "c"}, clock=_TickClock(9)
        )
        progress.record_stop("a")
        progress.record_stop("b(x)")
        progress.record_stop("b(y)")
        self.assertEqual("[ 3/4 (75.0%) Time: 00:00:09, ETA: ~00:00:03]", str(progress))

    def test_the_longest_scheduled_id_is_the_replaced_one(self):
        # Several scheduled ids can be prefixes of a clone (test_foo
        # and test_foo_bar are both scheduled): the clone replaces the
        # longest one, and the shorter one still renders as itself.
        progress = subunit_trace.DynamicProgress(
            2, scheduled_ids={"test_foo", "test_foo_bar"}, clock=_TickClock(4)
        )
        progress.record_stop("test_foo_bar(x)")
        progress.record_stop("test_foo")
        self.assertEqual(
            "[ 2/2 (100.0%) Time: 00:00:04, ETA: ~00:00:00]", str(progress)
        )

    def test_a_result_that_merely_extends_an_id_grows_the_total(self):
        # A result id that merely extends a scheduled id is not a clone
        # of it (test_foobar is not a replacement of test_foo): it
        # extends the total.
        progress = subunit_trace.DynamicProgress(
            2, scheduled_ids={"test_foo"}, clock=_TickClock(4)
        )
        progress.record_stop("test_foo")
        progress.record_stop("test_foobar(x)")
        self.assertEqual("[ 2/3 (66.7%) Time: 00:00:04, ETA: ~00:00:02]", str(progress))

    def test_ends_on_the_rendered_total_with_multiplied_tests(self):
        # The end state of a suite where two of the three scheduled
        # tests multiply into two scenarios each: the run ends at
        # exactly 100% of the results it rendered.
        progress = subunit_trace.DynamicProgress(
            3, scheduled_ids={"a", "b", "c"}, clock=_TickClock(4)
        )
        for test_id in ["a", "b(x)", "c(x)", "b(y)", "c(y)"]:
            progress.record_stop(test_id)
        self.assertEqual(
            "[ 5/5 (100.0%) Time: 00:00:04, ETA: ~00:00:00]", str(progress)
        )


class TestDynamicProgressInTrace(base.TestCase):
    def setUp(self):
        super().setUp()
        subunit_trace.RESULTS = {}
        subunit_trace.FAILS = []

    @staticmethod
    def _two_test_stream():
        output = io.BytesIO()
        stream = StreamResultToBytes(output)
        stream.startTestRun()
        stream.status(
            test_id="testA",
            test_status="inprogress",
            timestamp=dt(2026, 11, 26, 10, 0, 0, tzinfo=UTC),
        )
        stream.status(
            test_id="testA",
            test_status="success",
            timestamp=dt(2026, 11, 26, 10, 0, 1, tzinfo=UTC),
        )
        stream.status(
            test_id="testB",
            test_status="inprogress",
            timestamp=dt(2026, 11, 26, 10, 0, 2, tzinfo=UTC),
        )
        stream.status(
            test_id="testB",
            test_status="fail",
            timestamp=dt(2026, 11, 26, 10, 0, 4, tzinfo=UTC),
        )
        stream.stopTestRun()
        output.seek(0)
        return output

    @staticmethod
    def _multiplied_stream():
        # A scheduled test whose run reports one extra result for a
        # scenario clone the discovery never scheduled.
        output = io.BytesIO()
        stream = StreamResultToBytes(output)
        stream.startTestRun()
        stream.status(
            test_id="testA",
            test_status="success",
            timestamp=dt(2026, 11, 26, 10, 0, 1, tzinfo=UTC),
        )
        stream.status(
            test_id="testA (scenario1)",
            test_status="success",
            timestamp=dt(2026, 11, 26, 10, 0, 2, tzinfo=UTC),
        )
        stream.stopTestRun()
        output.seek(0)
        return output

    @staticmethod
    def _multiplied_clones_stream():
        # A multiplied test reports its results for clone ids derived
        # from its scheduled id, and the scheduled id itself never
        # renders.
        output = io.BytesIO()
        stream = StreamResultToBytes(output)
        stream.startTestRun()
        stream.status(
            test_id="testA(scenario1)",
            test_status="success",
            timestamp=dt(2026, 11, 26, 10, 0, 1, tzinfo=UTC),
        )
        stream.status(
            test_id="testA(scenario2)",
            test_status="success",
            timestamp=dt(2026, 11, 26, 10, 0, 2, tzinfo=UTC),
        )
        stream.stopTestRun()
        output.seek(0)
        return output

    def test_trace_annotates_every_test_line(self):
        stdin = io.TextIOWrapper(io.BufferedReader(self._two_test_stream()))
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw)
        progress = subunit_trace.DynamicProgress(2, clock=_TickClock(2))
        returncode = subunit_trace.trace(stdin, out, progress=progress)
        out.flush()
        self.assertEqual(1, returncode)
        # The annotation stands at the beginning of the line, between
        # the worker and the test id, on passing and failing tests
        # alike, and the elapsed time of the run grows from one line to
        # the next.
        self.assertIn(
            "[ 1/2 (50.0%) Time: 00:00:02, ETA: ~00:00:02] testA",
            raw.getvalue().decode(),
        )
        self.assertIn(
            "[ 2/2 (100.0%) Time: 00:00:04, ETA: ~00:00:00] testB",
            raw.getvalue().decode(),
        )

    def test_trace_grows_the_total_on_unscheduled_results(self):
        stdin = io.TextIOWrapper(io.BufferedReader(self._multiplied_stream()))
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw)
        progress = subunit_trace.DynamicProgress(
            1, scheduled_ids={"testA"}, clock=_TickClock(2)
        )
        returncode = subunit_trace.trace(stdin, out, progress=progress)
        out.flush()
        self.assertEqual(0, returncode)
        # The first line sits at 100% of the scheduled total, and the
        # unscheduled result extends it: the run ends on the exact
        # total of the results it rendered.
        self.assertIn(
            "[ 1/1 (100.0%) Time: 00:00:02, ETA: ~00:00:00] testA",
            raw.getvalue().decode(),
        )
        self.assertIn(
            "[ 2/2 (100.0%) Time: 00:00:04, ETA: ~00:00:00] testA (scenario1)",
            raw.getvalue().decode(),
        )

    def test_trace_takes_the_place_of_the_multiplied_test(self):
        # The first clone takes the place of the scheduled test it
        # replaces, and the further one extends the total: the run ends
        # at exactly 100% of the results it rendered.
        stdin = io.TextIOWrapper(io.BufferedReader(self._multiplied_clones_stream()))
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw)
        progress = subunit_trace.DynamicProgress(
            1, scheduled_ids={"testA"}, clock=_TickClock(2)
        )
        returncode = subunit_trace.trace(stdin, out, progress=progress)
        out.flush()
        self.assertEqual(0, returncode)
        self.assertIn(
            "[ 1/1 (100.0%) Time: 00:00:02, ETA: ~00:00:00] testA(scenario1)",
            raw.getvalue().decode(),
        )
        self.assertIn(
            "[ 2/2 (100.0%) Time: 00:00:04, ETA: ~00:00:00] testA(scenario2)",
            raw.getvalue().decode(),
        )

    def test_trace_without_progress_is_not_annotated(self):
        stdin = io.TextIOWrapper(io.BufferedReader(self._two_test_stream()))
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw)
        returncode = subunit_trace.trace(stdin, out)
        out.flush()
        self.assertEqual(1, returncode)
        self.assertNotIn("ETA:", raw.getvalue().decode())

    def test_progress_reporter(self):
        # On the raw subunit stream path the same annotation is written
        # to stderr for every completed test.
        progress = subunit_trace.DynamicProgress(2, clock=_TickClock(2))
        out = io.StringIO()
        reporter = subunit_trace.DynamicProgressReporter(progress, stream=out)
        reporter.status(
            test_id="testA",
            test_status="inprogress",
            timestamp=dt(2026, 11, 26, 10, 0, 0, tzinfo=UTC),
        )
        reporter.status(
            test_id="testA",
            test_status="success",
            timestamp=dt(2026, 11, 26, 10, 0, 1, tzinfo=UTC),
        )
        reporter.status(
            test_id="testB",
            test_status="inprogress",
            timestamp=dt(2026, 11, 26, 10, 0, 2, tzinfo=UTC),
        )
        reporter.status(
            test_id="testB",
            test_status="fail",
            timestamp=dt(2026, 11, 26, 10, 0, 4, tzinfo=UTC),
        )
        self.assertEqual(
            [
                "[ 1/2 (50.0%) Time: 00:00:02, ETA: ~00:00:02] testA",
                "[ 2/2 (100.0%) Time: 00:00:04, ETA: ~00:00:00] testB",
            ],
            out.getvalue().splitlines(),
        )

    def test_progress_reporter_grows_the_total(self):
        # A result for a test the scheduler never scheduled extends the
        # total as it is rendered: the total on the line grows, and the
        # percentage follows.
        progress = subunit_trace.DynamicProgress(
            2, scheduled_ids={"testA"}, clock=_TickClock(2)
        )
        out = io.StringIO()
        reporter = subunit_trace.DynamicProgressReporter(progress, stream=out)
        reporter.status(
            test_id="testA",
            test_status="success",
            timestamp=dt(2026, 11, 26, 10, 0, 1, tzinfo=UTC),
        )
        reporter.status(
            test_id="testA (scenario_1)",
            test_status="success",
            timestamp=dt(2026, 11, 26, 10, 0, 2, tzinfo=UTC),
        )
        reporter.status(
            test_id="testA (scenario_2)",
            test_status="success",
            timestamp=dt(2026, 11, 26, 10, 0, 3, tzinfo=UTC),
        )
        self.assertEqual(
            [
                "[ 1/2 (50.0%) Time: 00:00:02, ETA: ~00:00:02] testA",
                "[ 2/3 (66.7%) Time: 00:00:04, ETA: ~00:00:02] testA (scenario_1)",
                "[ 3/4 (75.0%) Time: 00:00:06, ETA: ~00:00:02] testA (scenario_2)",
            ],
            out.getvalue().splitlines(),
        )

    def test_progress_reporter_takes_the_place_of_the_multiplied_test(self):
        # The first clone takes the place of the scheduled test it
        # replaces, and the further one extends the total.
        progress = subunit_trace.DynamicProgress(
            1, scheduled_ids={"testA"}, clock=_TickClock(2)
        )
        out = io.StringIO()
        reporter = subunit_trace.DynamicProgressReporter(progress, stream=out)
        reporter.status(
            test_id="testA(scenario_1)",
            test_status="success",
            timestamp=dt(2026, 11, 26, 10, 0, 1, tzinfo=UTC),
        )
        reporter.status(
            test_id="testA(scenario_2)",
            test_status="success",
            timestamp=dt(2026, 11, 26, 10, 0, 2, tzinfo=UTC),
        )
        self.assertEqual(
            [
                "[ 1/1 (100.0%) Time: 00:00:02, ETA: ~00:00:00] testA(scenario_1)",
                "[ 2/2 (100.0%) Time: 00:00:04, ETA: ~00:00:00] testA(scenario_2)",
            ],
            out.getvalue().splitlines(),
        )

    def test_progress_reporter_ignores_start_events(self):
        # The start event of a test arrives as "inprogress", and the one
        # of a synthetic setUpClass/tearDownClass fixture as a None
        # status: both are ignored, only the final statuses count a
        # test as done.
        progress = subunit_trace.DynamicProgress(2, clock=_TickClock(1))
        out = io.StringIO()
        reporter = subunit_trace.DynamicProgressReporter(progress, stream=out)
        reporter.status(
            test_id="setUpClass (testA)",
            test_status=None,
            runnable=True,
            timestamp=dt(2026, 11, 26, 10, 0, 0, tzinfo=UTC),
        )
        self.assertEqual([], out.getvalue().splitlines())
        reporter.status(
            test_id="setUpClass (testA)",
            test_status="skip",
            timestamp=dt(2026, 11, 26, 10, 0, 1, tzinfo=UTC),
        )
        self.assertEqual(
            ["[ 1/2 (50.0%) Time: 00:00:01, ETA: ~00:00:01] setUpClass (testA)"],
            out.getvalue().splitlines(),
        )

    def test_progress_reporter_ignores_non_test_events(self):
        # File events (e.g. the import errors of a worker) are not test
        # completions: they must not count a test as done.
        progress = subunit_trace.DynamicProgress(1, clock=_TickClock(1))
        out = io.StringIO()
        reporter = subunit_trace.DynamicProgressReporter(progress, stream=out)
        reporter.status(
            test_id=None,
            runnable=False,
            file_name="import errors",
            timestamp=dt(2026, 11, 26, 10, 0, 0, tzinfo=UTC),
        )
        reporter.status(
            test_id="testA",
            test_status="success",
            timestamp=dt(2026, 11, 26, 10, 0, 1, tzinfo=UTC),
        )
        self.assertEqual(
            ["[ 1/1 (100.0%) Time: 00:00:01, ETA: ~00:00:00] testA"],
            out.getvalue().splitlines(),
        )

    def test_trace_aligns_on_the_worker_count(self):
        stdin = io.TextIOWrapper(io.BufferedReader(self._two_test_stream()))
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw)
        progress = subunit_trace.DynamicProgress(2, clock=_TickClock(2))
        returncode = subunit_trace.trace(stdin, out, progress=progress, worker_count=12)
        out.flush()
        self.assertEqual(1, returncode)
        self.assertIn(
            "{ 0} [ 1/2 (50.0%) Time: 00:00:02, ETA: ~00:00:02] testA",
            raw.getvalue().decode(),
        )


class TestWorkerTag(base.TestCase):
    def test_unknown_worker_count_is_unpadded(self):
        self.assertEqual("{2}", subunit_trace.worker_tag(2))

    def test_workers_are_unpadded_by_default(self):
        # Without the progress annotation the prefix keeps the bare
        # format it always had: consumers match on it.
        self.assertEqual("{0}", subunit_trace.worker_tag(0, 1))
        self.assertEqual("{2}", subunit_trace.worker_tag(2, 10))
        self.assertEqual("{2}", subunit_trace.worker_tag(2, 12))
        self.assertEqual("{2}", subunit_trace.worker_tag(2, 101))

    def test_two_digit_workers_are_right_aligned(self):
        # With the progress annotation the number is right-aligned on
        # the width of the largest worker number, so the lines line up.
        self.assertEqual("{ 2}", subunit_trace.worker_tag(2, 12, pad=True))
        self.assertEqual("{19}", subunit_trace.worker_tag(19, 12, pad=True))

    def test_hundred_workers_use_three_characters(self):
        self.assertEqual("{99}", subunit_trace.worker_tag(99, 100, pad=True))
        self.assertEqual("{  2}", subunit_trace.worker_tag(2, 101, pad=True))
        self.assertEqual("{100}", subunit_trace.worker_tag(100, 101, pad=True))


class TestCatAttachments(base.TestCase):
    def test_attachment_chunks_are_echoed(self):
        raw = io.BytesIO()
        cat = subunit_trace.CatAttachments(raw)
        cat.status(file_name="stdout", file_bytes=b"._cleleue")
        cat.status(file_name="stdout", file_bytes=b"more")
        self.assertEqual(b"._cleleuemore", raw.getvalue())

    def test_unterminated_chunk_leaves_the_output_dirty(self):
        raw = io.BytesIO()
        cat = subunit_trace.CatAttachments(raw)
        cat.status(file_name="stdout", file_bytes=b"partial line")
        self.assertFalse(cat.clean)

    def test_memoryview_chunk_leaves_the_output_dirty(self):
        # The chunks of a real subunit stream arrive as memoryviews.
        raw = io.BytesIO()
        cat = subunit_trace.CatAttachments(raw)
        cat.status(file_name="stdout", file_bytes=memoryview(b"partial line"))
        self.assertFalse(cat.clean)
        self.assertEqual(b"partial line", raw.getvalue())

    def test_terminated_chunk_leaves_the_output_clean(self):
        raw = io.BytesIO()
        cat = subunit_trace.CatAttachments(raw)
        cat.status(file_name="stdout", file_bytes=b"a line\n")
        self.assertTrue(cat.clean)

    def test_empty_chunk_keeps_the_state(self):
        raw = io.BytesIO()
        cat = subunit_trace.CatAttachments(raw)
        cat.status(file_name="stdout", file_bytes=b"partial line")
        cat.status(file_name="stdout", file_bytes=b"")
        self.assertFalse(cat.clean)

    def test_test_events_are_ignored(self):
        raw = io.BytesIO()
        cat = subunit_trace.CatAttachments(raw)
        cat.status(
            test_id="testA",
            test_status="success",
            file_name=None,
            file_bytes=None,
        )
        self.assertEqual(b"", raw.getvalue())
        self.assertTrue(cat.clean)

    def test_ensure_newline_terminates_an_unterminated_chunk(self):
        raw = io.BytesIO()
        cat = subunit_trace.CatAttachments(raw)
        cat.status(file_name="stdout", file_bytes=b"partial line")
        cat.ensure_newline()
        self.assertEqual(b"partial line\n", raw.getvalue())
        self.assertTrue(cat.clean)

    def test_ensure_newline_is_a_noop_on_a_fresh_line(self):
        raw = io.BytesIO()
        cat = subunit_trace.CatAttachments(raw)
        cat.status(file_name="stdout", file_bytes=b"a line\n")
        cat.ensure_newline()
        self.assertEqual(b"a line\n", raw.getvalue())
