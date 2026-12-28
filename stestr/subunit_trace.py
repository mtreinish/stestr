# Copyright 2014 Hewlett-Packard Development Company, L.P.
# Copyright 2014 Samsung Electronics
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

"""Trace a subunit stream in reasonable detail and high accuracy."""
import argparse
import functools
import os
import re
import sys
import time

import subunit
import testtools

from stestr import __version__
from stestr import colorizer
from stestr import results

# NOTE(mtreinish) on python3 anydbm was renamed dbm and the python2 dbm module
# was renamed to dbm.ndbm, this block takes that into account
try:
    import anydbm as dbm
except ImportError:
    import dbm

DAY_SECONDS = 60 * 60 * 24
FAILS = []
RESULTS = {}

# The test statuses that mark the end of a test, used by the progress
# annotation of a dynamic scheduler run (see DynamicProgress).
_PROGRESS_FINAL_STATUSES = frozenset(
    ["success", "fail", "skip", "xfail", "uxsuccess", "uxfail"]
)


def _format_progress_duration(seconds):
    """Format a duration as ~HH:MM:SS for a progress display."""
    seconds = int(seconds)
    return "~%02d:%02d:%02d" % (seconds // 3600, (seconds % 3600) // 60, seconds % 60)


def _format_elapsed_seconds(seconds):
    """Format a measured duration as HH:MM:SS, without the ETA tilde."""
    seconds = int(seconds)
    return "%02d:%02d:%02d" % (seconds // 3600, (seconds % 3600) // 60, seconds % 60)


class DynamicProgress:
    """Compute the progress annotation of a dynamic scheduler run.

    With --dynamic-progress, each test line of the run output is
    annotated with the progress of the run: the number of tests already
    rendered, the corresponding percentage and a rough ETA
    extrapolating the average duration of the completed tests to the
    remaining ones, e.g.
    ``[ 42/312 (13.5%) Time: 00:00:33, ETA: ~00:08:53]``.

    The counter is incremented once per result this process renders
    (on the raw subunit path, once per completed result it sees on the
    stream): the number on a line is the position of the line in the
    output of the run, advancing by one per result, so that the output
    reads monotonically from the first to the last test. It is
    deliberately not a counter shared with the workers: the workers
    complete the tests faster than the parent renders them, and their
    count would make the annotation start far into the run and repeat
    the same number across consecutive lines of a log. A test that
    multiplies at run time (e.g. a scenario-based test) reports several
    results for one scheduled test, whose bare id never renders: the
    first clone takes its place, and every further one extends the
    total, so the displayed total is a live estimate of the size of
    the suite.

    The elapsed time is measured on the monotonic clock of the parent
    process since the beginning of the run: the completion timestamps
    the test results carry reflect the moment the workers ran the
    tests, and with many workers the tests complete much faster than
    the parent renders their results, so a timestamp-derived elapsed
    time would lag behind the wall clock. The ETA is unknown until a
    first test completed.

    :param int total_tests: The total number of tests scheduled for the
        run.
    :param scheduled_ids: The set of test ids the scheduler scheduled,
        used to recognize the results the suite renders beyond the
        schedule: the first result of a multiplied test takes over the
        place of the scheduled test it replaces, and every further one
        grows the total accordingly. Optional: without it the total
        stays constant.
    :param clock: A callable returning the current monotonic time in
        seconds, used to measure the elapsed time of the run. Defaults
        to time.monotonic. Only meant to be overridden by the tests.
    """

    def __init__(self, total_tests, scheduled_ids=None, clock=None):
        self.total_tests = total_tests
        self.done = 0
        self._scheduled_ids = (
            frozenset(scheduled_ids) if scheduled_ids is not None else None
        )
        # The scheduled ids whose result was not rendered yet: each one
        # is a slot of the total. A multiplied test never renders its
        # scheduled id, and its first clone takes over the slot.
        self._pending_ids = (
            set(self._scheduled_ids) if self._scheduled_ids is not None else None
        )
        self._clock = clock if clock is not None else time.monotonic
        self._start = self._clock()

    def record_stop(self, test_id=None):
        """Account a completed test.

        A result for a test id the scheduler never scheduled (the suite
        multiplied at run time) either takes the place of the scheduled
        test it replaces, whose bare id never renders, or, when it is a
        further result of the same multiplied test, extends the total
        as well as the count.
        """
        self.done += 1
        if self._pending_ids is None or test_id is None:
            return
        if test_id in self._pending_ids:
            self._pending_ids.discard(test_id)
            return
        if test_id in self._scheduled_ids:
            # Its slot was already transferred to a clone of it.
            return
        if not self._take_over_slot(test_id):
            self.total_tests += 1

    def _take_over_slot(self, test_id):
        """Transfer the slot of the scheduled test this result replaces.

        A test that multiplies at run time (e.g. a scenario-based test)
        replaces its scheduled id with clone ids derived from it, and
        the bare id never renders. The first clone takes over the slot
        of the scheduled test, so that the displayed total converges to
        the number of results the suite actually renders. Returns True
        when a slot was taken over.
        """
        match = None
        for scheduled_id in self._pending_ids:
            if (
                len(scheduled_id) < len(test_id)
                and test_id.startswith(scheduled_id)
                and test_id[len(scheduled_id)] in "(:"
                and (match is None or len(scheduled_id) > len(match))
            ):
                match = scheduled_id
        if match is None:
            return False
        self._pending_ids.discard(match)
        return True

    def _elapsed_seconds(self, now):
        """Return the seconds elapsed since the beginning of the run."""
        return max(now - self._start, 0.0)

    def _eta(self, now):
        elapsed = self._elapsed_seconds(now)
        # The total grows with every unscheduled result counted, so
        # done stays at or below it: the min() below is a defensive
        # guard for callers that did not provide the scheduled ids.
        done = min(max(self.done, 0), self.total_tests)
        if not self.total_tests or not done:
            return "unknown"
        if done >= self.total_tests:
            return "~00:00:00"
        if elapsed <= 0:
            # The clock did not move since the beginning of the run
            # (e.g. a test clock advancing by steps of zero): an ETA
            # cannot be extrapolated.
            return "unknown"
        return _format_progress_duration(elapsed / done * (self.total_tests - done))

    def elapsed_time(self):
        """Render the time elapsed since the beginning of the run."""
        return _format_elapsed_seconds(self._elapsed_seconds(self._clock()))

    def eta(self):
        """Render the estimated time remaining to the end of the run."""
        return self._eta(self._clock())

    def __str__(self):
        # The clock is read once per rendering, so that the elapsed
        # time and the ETA of one line agree even on a clock that
        # advances at every call.
        now = self._clock()
        # Same defensive guard as in _eta: the total grows with every
        # unscheduled result counted, so done stays at or below it.
        done = min(max(self.done, 0), self.total_tests)
        percent = 100.0 * done / self.total_tests if self.total_tests else 100.0
        return "[ %d/%d (%.1f%%) Time: %s, ETA: %s]" % (
            done,
            self.total_tests,
            percent,
            _format_elapsed_seconds(self._elapsed_seconds(now)),
            self._eta(now),
        )


class DynamicProgressReporter(testtools.StreamResult):
    """Emit the progress annotation of a run on stderr, per test.

    Used on the raw subunit stream path (--subunit): the per-test lines
    are rendered by the consumer of the stream, which stestr cannot
    annotate, so the same annotation as the subunit-trace one is written
    to stderr for every completed test, interleaved with the output of
    the pipeline.

    :param progress: The DynamicProgress instance accounting the run.
    :param stream: The stream the annotations are written to, defaults
        to sys.stderr.
    """

    def __init__(self, progress, stream=None):
        super().__init__()
        self._progress = progress
        self._stream = stream if stream is not None else sys.stderr

    def status(
        self,
        test_id=None,
        test_status=None,
        test_tags=None,
        runnable=True,
        file_name=None,
        file_bytes=None,
        eof=False,
        mime_type=None,
        route_code=None,
        timestamp=None,
    ):
        if test_status in _PROGRESS_FINAL_STATUSES:
            self._progress.record_stop(test_id)
            self._stream.write("%s %s\n" % (self._progress, test_id))
            self._stream.flush()


def total_seconds(timedelta):
    # NOTE(mtreinish): This method is built-in to the timedelta class in
    # python >= 2.7 it is here to enable it's use on older versions
    return (
        (timedelta.days * DAY_SECONDS + timedelta.seconds) * 10**6
        + timedelta.microseconds
    ) / 10**6


def cleanup_test_name(name, strip_tags=True, strip_scenarios=False):
    """Clean up the test name for display.

    By default we strip out the tags in the test because they don't help us
    in identifying the test that is run to it's result.

    Make it possible to strip out the testscenarios information (not to
    be confused with tempest scenarios) however that's often needed to
    indentify generated negative tests.
    """
    if strip_tags:
        tags_start = name.find("[")
        tags_end = name.find("]")
        if tags_start > 0 and tags_end > tags_start:
            newname = name[:tags_start]
            newname += name[tags_end + 1 :]
            name = newname

    if strip_scenarios:
        tags_start = name.find("(")
        tags_end = name.find(")")
        if tags_start > 0 and tags_end > tags_start:
            newname = name[:tags_start]
            newname += name[tags_end + 1 :]
            name = newname

    return name


def get_duration(timestamps):
    start, end = timestamps
    if not start or not end:
        duration = ""
    else:
        delta = end - start
        duration = "%d.%06ds" % (
            delta.days * DAY_SECONDS + delta.seconds,
            delta.microseconds,
        )
    return duration


def find_worker(test):
    """Get the worker number.

    If there are no workers because we aren't in a concurrent environment,
    assume the worker number is 0.
    """
    for tag in test["tags"]:
        if tag.startswith("worker-"):
            return int(tag[7:])
    return 0


def worker_tag(worker, worker_count=1, pad=False):
    """Render the worker prefix of a result line.

    By default the number is rendered bare, like it always was: a lot
    of consumers of the stestr output match on the ``{N}`` prefix. The
    pad only aligns the lines of a run that annotates them with the
    progress of the run (--dynamic-progress): the number is then
    right-aligned on the width of the largest worker number of the run,
    so that the annotations line up.
    """
    if not pad:
        return "{{{}}}".format(worker)
    width = max(len(str(max(worker_count - 1, 0))), 1)
    return "{{{}}}".format(str(worker).rjust(width))


class CatAttachments(testtools.StreamResult):
    """Cat the file attachment events without a test id to the output.

    This is the behavior the subunit-trace output always had (it used
    subunit.test_results.CatFiles): chunks of output that are not
    attached to a test (a print() at import time, output a worker wrote
    between two results) are echoed verbatim, at the position they
    occupy in the subunit stream.

    Such a chunk does not necessarily end with a newline (a test
    printing a prompt, a partial line flushed when a worker exits),
    which would make the next result line of the trace start glued to
    the echoed content. The result lines are rendered through
    show_outcome(), which separates them from an unterminated chunk
    with ensure_newline().
    """

    def __init__(self, stream):
        self.stream = subunit.make_stream_binary(stream)
        # Whether the output sits at the beginning of a line: False as
        # soon as a chunk not ending with a newline was echoed.
        self.clean = True

    def ensure_newline(self):
        """Start a fresh line if an echoed chunk left it unterminated."""
        if not self.clean:
            self.stream.write(b"\n")
            self.stream.flush()
            self.clean = True

    def status(
        self,
        test_id=None,
        test_status=None,
        test_tags=None,
        runnable=True,
        file_name=None,
        file_bytes=None,
        eof=False,
        mime_type=None,
        route_code=None,
        timestamp=None,
    ):
        if file_name is not None:
            # The chunks arrive as bytes or memoryview: normalize before
            # the comparison (writing either works).
            chunk = bytes(file_bytes)
            self.stream.write(chunk)
            self.stream.flush()
            self.clean = chunk.endswith(b"\n")


# Print out stdout/stderr if it exists, always
def print_attachments(stream, test, all_channels=False, show_binary_attachments=False):
    """Print out subunit attachments.

    Print out subunit attachments that contain content. This
    runs in 2 modes, one for successes where we print out just stdout
    and stderr, and an override that dumps all the attachments.
    """
    channels = ("stdout", "stderr")
    for name, detail in test["details"].items():
        # NOTE(sdague): the subunit names are a little crazy, and actually
        # are in the form pythonlogging:'' (with the colon and quotes)
        name = name.split(":")[0]
        if detail.content_type.type == "test":
            detail.content_type.type = "text"
        if all_channels or name in channels:
            title = "Captured %s:" % name
            stream.write("\n{}\n{}\n".format(title, ("~" * len(title))))

            # indent attachment lines 4 spaces to make them visually
            # offset
            if detail.content_type.type == "text":
                for line in detail.iter_text():
                    stream.write("    %s\n" % line)
            elif show_binary_attachments:  # binary
                for line in detail.iter_bytes():
                    stream.write("    %s\n" % line)


def find_test_run_time_diff(test_id, run_time):
    times_db_path = os.path.join(
        os.path.join(os.getcwd(), ".testrepository"), "times.dbm"
    )
    if os.path.isfile(times_db_path):
        try:
            test_times = dbm.open(times_db_path)
        except Exception:
            return False
        try:
            avg_runtime = float(test_times.get(str(test_id), False))
        except Exception:
            try:
                avg_runtime = float(test_times[str(test_id)])
            except Exception:
                avg_runtime = False

        if avg_runtime and avg_runtime > 0:
            run_time = float(run_time.rstrip("s"))
            perc_diff = ((run_time - avg_runtime) / avg_runtime) * 100
            return perc_diff
    return False


def show_outcome(
    stream,
    test,
    print_failures=False,
    failonly=False,
    enable_diff=False,
    threshold="0",
    abbreviate=False,
    enable_color=False,
    suppress_attachments=False,
    all_attachments=False,
    show_binary_attachments=True,
    progress=None,
    worker_count=1,
    pad=False,
    cat=None,
):
    global RESULTS
    status = test["status"]
    # TODO(sdague): ask lifeless why on this?
    if status == "exists":
        return

    worker = find_worker(test)
    name = cleanup_test_name(test["id"])
    duration = get_duration(test["timestamps"])

    if worker not in RESULTS:
        RESULTS[worker] = []
    RESULTS[worker].append(test)

    # don't count the end of the return code as a fail
    if name == "process-returncode":
        return

    # An echoed chunk of unattached output may have left the output in
    # the middle of a line: start the result line on a fresh line. The
    # abbreviated output writes one status character per test without
    # any newline, so the characters keep concatenating.
    if cat is not None and not abbreviate:
        cat.ensure_newline()

    # The progress annotation of a dynamic scheduler run, displayed at
    # the beginning of every test line: the test on the line is counted
    # as completed, and the elapsed time of the run is measured on the
    # clock of the parent process.
    if progress is not None:
        progress.record_stop(test["id"])
    annotation = "%s " % progress if progress is not None else ""

    for color in [colorizer.AnsiColorizer, colorizer.NullColorizer]:
        if not enable_color:
            color = colorizer.NullColorizer(stream)
            break
        if color.supported():
            color = color(stream)
            break

    if status == "fail" or status == "uxsuccess":
        FAILS.append(test)
        if abbreviate:
            color.write("F", "red")
        else:
            stream.write(
                "{} {}{} [{}] ... ".format(
                    worker_tag(worker, worker_count, pad),
                    annotation,
                    name,
                    duration,
                )
            )
            color.write("FAILED", "red")
            stream.write("\n")
            if not print_failures:
                print_attachments(
                    stream,
                    test,
                    all_channels=True,
                    show_binary_attachments=show_binary_attachments,
                )
    elif not failonly:
        if status == "success" or status == "xfail":
            if abbreviate:
                color.write(".", "green")
            else:
                out_string = "{} {}{} [{}".format(
                    worker_tag(worker, worker_count, pad), annotation, name, duration
                )
                perc_diff = find_test_run_time_diff(test["id"], duration)
                if enable_diff:
                    if perc_diff and abs(perc_diff) >= abs(float(threshold)):
                        if perc_diff > 0:
                            out_string = out_string + " +%.2f%%" % perc_diff
                        else:
                            out_string = out_string + " %.2f%%" % perc_diff
                stream.write(out_string + "] ... ")
                color.write("ok", "green")
                stream.write("\n")
                if not suppress_attachments:
                    print_attachments(
                        stream,
                        test,
                        all_channels=all_attachments,
                        show_binary_attachments=show_binary_attachments,
                    )
        elif status == "skip":
            if abbreviate:
                color.write("S", "blue")
            else:
                reason = test["details"].get("reason", "")
                if reason:
                    reason = ": " + reason.as_text()
                stream.write(
                    "{} {}{} ... ".format(
                        worker_tag(worker, worker_count, pad), annotation, name
                    )
                )
                color.write("SKIPPED", "blue")
                stream.write("%s" % (reason))
                stream.write("\n")
        else:
            if abbreviate:
                stream.write("%s" % test["status"][0])
            else:
                stream.write(
                    "{} {}{} [{}] ... {}\n".format(
                        worker_tag(worker, worker_count, pad),
                        annotation,
                        name,
                        duration,
                        test["status"],
                    )
                )
                if not print_failures:
                    print_attachments(
                        stream,
                        test,
                        all_channels=True,
                        show_binary_attachments=show_binary_attachments,
                    )

    if cat is not None and abbreviate:
        # The abbreviated output writes one status character per test,
        # without a newline: the output is left in the middle of a line.
        cat.clean = False

    stream.flush()


def print_fails(stream):
    """Print summary failure report."""
    if not FAILS:
        return
    stream.write("\n==============================\n")
    stream.write("Failed %s tests - output below:" % len(FAILS))
    stream.write("\n==============================\n")
    for f in FAILS:
        stream.write("\n%s\n" % f["id"])
        stream.write("%s\n" % ("-" * len(f["id"])))
        print_attachments(stream, f, all_channels=True)
    stream.write("\n")


def count_tests(key, value):
    count = 0
    for k, v in RESULTS.items():
        for item in v:
            if key in item:
                if re.search(value, item[key]):
                    count += 1
    return count


def get_stuck_in_progress():
    key = "status"
    match = re.compile("^inprogress$")
    in_progress = []
    for k, v in RESULTS.items():
        for item in v:
            if key in item:
                if match.search(item[key]):
                    in_progress.append(item["id"])
    return in_progress


def run_time():
    runtime = 0.0
    for k, v in RESULTS.items():
        for test in v:
            test_dur = get_duration(test["timestamps"]).strip("s")
            # NOTE(toabctl): get_duration() can return an empty string
            # which leads to a ValueError when casting to float
            if test_dur:
                runtime += float(test_dur)
    return runtime


def worker_stats(worker):
    tests = RESULTS[worker]
    num_tests = len(tests)
    stop_time = tests[-1]["timestamps"][1]
    start_time = tests[0]["timestamps"][0]
    if not start_time or not stop_time:
        delta = "N/A"
    else:
        delta = stop_time - start_time
    return num_tests, str(delta)


def print_summary(stream, elapsed_time):
    stream.write("\n======\nTotals\n======\n")
    stream.write(
        "Ran: {} tests in {:.4f} sec.\n".format(
            count_tests("status", ".*"), total_seconds(elapsed_time)
        )
    )
    stream.write(" - Passed: %s\n" % count_tests("status", "^success$"))
    stream.write(" - Skipped: %s\n" % count_tests("status", "^skip$"))
    stream.write(" - Expected Fail: %s\n" % count_tests("status", "^xfail$"))
    stream.write(" - Unexpected Success: %s\n" % count_tests("status", "^uxsuccess$"))
    stream.write(" - Failed: %s\n" % count_tests("status", "^fail$"))
    stream.write("Sum of execute time for each test: %.4f sec.\n" % run_time())

    # we could have no results, especially as we filter out the process-codes
    if RESULTS:
        stream.write("\n==============\nWorker Balance\n==============\n")

        for w in range(max(RESULTS.keys()) + 1):
            if w not in RESULTS:
                stream.write(" - WARNING: missing Worker %s!\n" % w)
            else:
                num, time = worker_stats(w)
                out_str = " - Worker {} ({} tests) => {}".format(w, num, time)
                if time.isdigit():
                    out_str += "s"
                out_str += "\n"
                stream.write(out_str)


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action="version", version="%s" % __version__)
    parser.add_argument(
        "--no-failure-debug",
        "-n",
        action="store_true",
        dest="print_failures",
        help="Disable printing failure " "debug information in realtime",
    )
    parser.add_argument(
        "--fails",
        "-f",
        action="store_true",
        dest="post_fails",
        help="Print failure debug " "information after the stream is proccesed",
    )
    parser.add_argument(
        "--failonly",
        action="store_true",
        dest="failonly",
        help="Don't print success items",
        default=(os.environ.get("TRACE_FAILONLY", False) is not False),
    )
    parser.add_argument(
        "--abbreviate",
        "-a",
        action="store_true",
        dest="abbreviate",
        help="Print one character status" "for each test",
    )
    parser.add_argument(
        "--perc-diff",
        "-d",
        action="store_true",
        dest="enable_diff",
        help="Print percent change in run time on each test ",
    )
    parser.add_argument(
        "--diff-threshold",
        "-t",
        dest="threshold",
        help="Threshold to use for displaying percent change "
        "from the avg run time. If one is not specified "
        "the percent change will always be displayed",
    )
    parser.add_argument(
        "--no-summary",
        action="store_true",
        help="Don't print the summary of the test run after " " completes",
    )
    parser.add_argument(
        "--color", action="store_true", help="Print results with colors"
    )
    return parser.parse_args()


def trace(
    stdin,
    stdout,
    print_failures=False,
    failonly=False,
    enable_diff=False,
    abbreviate=False,
    color=False,
    post_fails=False,
    no_summary=False,
    suppress_attachments=False,
    all_attachments=False,
    show_binary_attachments=False,
    progress=None,
    worker_count=1,
):
    stream = subunit.ByteStreamToStreamResult(stdin, non_subunit_name="stdout")
    # Reset the module level state so that a trace run is not polluted by
    # any previous run in the same process (e.g. when the dynamic scheduler
    # runs several tests in the same worker process).
    RESULTS.clear()
    FAILS.clear()
    # The worker prefix of the result lines is only aligned on the width
    # of the largest worker number when the lines carry the progress
    # annotation of the run: without it the output keeps the bare {N}
    # prefix it always had.
    pad = progress is not None
    # The file attachments without a test id are echoed like they always
    # were, and the result lines are separated from an unterminated echo.
    cat = CatAttachments(stdout)
    outcomes = testtools.StreamToDict(
        functools.partial(
            show_outcome,
            stdout,
            print_failures=print_failures,
            failonly=failonly,
            enable_diff=enable_diff,
            abbreviate=abbreviate,
            enable_color=color,
            suppress_attachments=suppress_attachments,
            all_attachments=all_attachments,
            show_binary_attachments=show_binary_attachments,
            progress=progress,
            worker_count=worker_count,
            pad=pad,
            cat=cat,
        )
    )
    summary = testtools.StreamSummary()
    result = testtools.CopyStreamResult([outcomes, summary])
    result = testtools.StreamResultRouter(result)
    result.add_rule(cat, "test_id", test_id=None)
    result.startTestRun()
    try:
        stream.run(result)
    finally:
        result.stopTestRun()
    start_times = []
    stop_times = []
    for worker in RESULTS:
        start_times += [
            x["timestamps"][0]
            for x in RESULTS[worker]
            if x["timestamps"][0] is not None
        ]
        stop_times += [
            x["timestamps"][1]
            for x in RESULTS[worker]
            if x["timestamps"][1] is not None
        ]
    if print_full_output(stdout, start_times, stop_times, post_fails, no_summary):
        return 1
    return 0 if results.wasSuccessful(summary) else 1


def print_full_output(stdout, start_times, stop_times, post_fails, no_summary):
    """Print output plus edge case validation"""
    if not start_times or count_tests("status", ".*") == 0:
        print("The test run didn't actually run any tests", file=sys.stderr)
        return 1

    start_time = min(start_times)
    stop_time = max(stop_times)
    elapsed_time = stop_time - start_time

    if post_fails:
        print_fails(stdout)
    if not no_summary:
        print_summary(stdout, elapsed_time)

    # NOTE(mtreinish): Ideally this should live in testtools streamSummary
    # this is just in place until the behavior lands there (if it ever does)
    if count_tests("status", "^xfail$") + count_tests("status", "^success$") == 0:
        print("\nNo tests were successful during the run", file=sys.stderr)
        return 1
    in_progress = get_stuck_in_progress()
    if in_progress:
        print(
            "\nThe following tests exited without returning a status\n"
            "and likely segfaulted or crashed Python:",
            file=sys.stderr,
        )
        for test in in_progress:
            print("\n\t* %s" % test, file=sys.stderr)
        return 1


def main():
    args = parse_args()
    exit(
        trace(
            sys.stdin,
            sys.stdout,
            args.print_failures,
            args.failonly,
            args.enable_diff,
            args.abbreviate,
            args.color,
            args.post_fails,
            args.no_summary,
        )
    )


if __name__ == "__main__":
    main()
