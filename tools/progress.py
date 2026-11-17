"""Progress and log output for the command-line tools.

Works in PowerShell, cmd and Unix terminals. In a console the progress line
is redrawn in place (carriage return, ASCII only). When the output goes to a
file or pipe, a plain line is printed every few seconds instead.
"""

import shutil
import sys
import time


def fmt_time(seconds):
    seconds = int(seconds)
    if seconds >= 3600:
        return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"
    return f"{seconds // 60}:{seconds % 60:02d}"


class Log:
    def __init__(self, quiet=False, verbose=False, stream=None):
        self.quiet = quiet
        self.verbose = verbose
        self.stream = stream or sys.stderr
        self.t0 = time.monotonic()
        self._line_open = False
        try:
            self.tty = self.stream.isatty()
        except (AttributeError, ValueError):
            self.tty = False
        self.width = max(40, shutil.get_terminal_size((80, 24)).columns - 1)

    def elapsed(self):
        return time.monotonic() - self.t0

    def _clear_line(self):
        if self._line_open:
            self.stream.write("\r" + " " * self.width + "\r")
            self._line_open = False

    def info(self, msg):
        if self.quiet:
            return
        self._clear_line()
        self.stream.write(f"[{fmt_time(self.elapsed())}] {msg}\n")
        self.stream.flush()

    def detail(self, msg):
        """Only shown with --verbose."""
        if self.verbose:
            self.info("  " + msg)

    def status(self, msg):
        """A progress line, redrawn in place in a console."""
        if self.quiet:
            return
        if self.tty:
            line = f"[{fmt_time(self.elapsed())}] {msg}"
            self.stream.write("\r" + line[:self.width].ljust(self.width))
            self._line_open = True
        else:
            self.stream.write(f"[{fmt_time(self.elapsed())}] {msg}\n")
        self.stream.flush()

    def end_status(self):
        if self._line_open:
            self.stream.write("\n")
            self.stream.flush()
            self._line_open = False

    def progress(self, total, label):
        return Progress(self, total, label)


class Progress:
    """Counts work done and shows rate and time left."""

    def __init__(self, log, total, label):
        self.log = log
        self.total = max(total, 1)
        self.label = label
        self.t0 = time.monotonic()
        self.last = 0.0
        # console: redraw often; file/pipe: a line every 5 s
        self.interval = 0.25 if log.tty else 5.0

    def update(self, done, extra="", force=False):
        now = time.monotonic()
        if not force and now - self.last < self.interval:
            return
        self.last = now
        spent = now - self.t0
        pct = 100.0 * done / self.total
        rate = done / spent if spent > 0 else 0
        left = (self.total - done) / rate if rate > 0 else 0
        msg = (f"{self.label} {done}/{self.total} ({pct:.0f}%)  "
               f"{rate:.0f}/s  left {fmt_time(left)}")
        if extra:
            msg += "  " + extra
        self.log.status(msg)

    def done(self, done=None, extra=""):
        self.update(self.total if done is None else done, extra, force=True)
        self.log.end_status()
