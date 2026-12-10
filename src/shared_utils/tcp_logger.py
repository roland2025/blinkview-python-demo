# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Roland Uuesoo

import collections
import collections.abc
import logging
import os
import socket
import sys
import threading
import time

_Mapping = collections.abc.Mapping
_time_ns = time.time_ns
_level_to_name = logging._levelToName
_get_level_name = logging.getLevelName
_LAZY_FIELDS = frozenset(("filename", "module", "msecs", "relativeCreated"))


class FastLogRecord(logging.LogRecord):
    """
    Drop-in LogRecord that skips the costly parts of LogRecord.__init__.

    filename, module, msecs and relativeCreated are computed only when something
    reads them (e.g. a Formatter using %(asctime)s or %(module)s), so standard
    formatters still work. Also stores the creation time as integer nanoseconds in
    ``created_ns``, so handlers can skip the float round-trip.
    """

    def __init__(self, name, level, pathname, lineno, msg, args, exc_info, func=None, sinfo=None, **kwargs):
        ct = _time_ns()
        self.created_ns = ct
        self.created = ct / 1e9
        self.name = name
        self.msg = msg
        # Same dict-as-sole-argument rule as LogRecord, e.g. log.info("%(a)d", {"a": 1})
        if args and len(args) == 1 and isinstance(args[0], _Mapping) and args[0]:
            args = args[0]
        self.args = args
        levelname = _level_to_name.get(level)
        self.levelname = levelname if levelname is not None else _get_level_name(level)
        self.levelno = level
        self.pathname = pathname
        self.exc_info = exc_info
        self.exc_text = None
        self.stack_info = sinfo
        self.lineno = lineno
        self.funcName = func

        if logging.logThreads:
            self.thread = threading.get_ident()
            self.threadName = threading.current_thread().name
        else:
            self.thread = None
            self.threadName = None

        self.processName = None
        if logging.logMultiprocessing:
            self.processName = "MainProcess"
            mp = sys.modules.get("multiprocessing")
            if mp is not None:
                try:
                    self.processName = mp.current_process().name
                except Exception:
                    pass

        self.process = os.getpid() if logging.logProcesses else None

        self.taskName = None
        if logging.logAsyncioTasks:
            asyncio = sys.modules.get("asyncio")
            if asyncio:
                try:
                    self.taskName = asyncio.current_task().get_name()
                except Exception:
                    pass

    def __getattr__(self, attr):
        # Only reached when normal lookup fails, i.e. for the lazy fields not yet computed.
        if attr not in _LAZY_FIELDS:
            raise AttributeError(attr)
        d = self.__dict__
        if "created_ns" not in d:
            raise AttributeError(attr)
        ct = d["created_ns"]
        pathname = d.get("pathname")
        try:
            filename = os.path.basename(pathname)
            module = os.path.splitext(filename)[0]
        except (TypeError, ValueError, AttributeError):
            filename = pathname
            module = "Unknown module"
        msecs = (ct % 1_000_000_000) // 1_000_000 + 0.0
        if msecs == 999.0 and int(d["created"]) != ct // 1_000_000_000:
            msecs = 0.0
        d.setdefault("filename", filename)
        d.setdefault("module", module)
        d.setdefault("msecs", msecs)
        d.setdefault("relativeCreated", (ct - logging._startTime) / 1e6)
        return d[attr]


def enable_fast_logrecords():
    """
    Makes every logger in the process build FastLogRecord instead of LogRecord.

    Global: affects records from all libraries. Safe with the standard Formatter
    fields, but code that replaced the record factory itself will be overridden.
    """
    logging.setLogRecordFactory(FastLogRecord)


def disable_expensive_logrecord_fields():
    """
    Disables optional LogRecord metadata that is never read by this project's
    handlers, to cut per-call overhead in the standard logging pipeline.

    Module-level flags, so this only needs to run once, before the first log call.
    """
    logging.logThreads = False
    logging.logProcesses = False
    logging.logMultiprocessing = False
    logging.logAsyncioTasks = False

    # Skip the findCaller() stack walk used to populate %(filename)s/%(lineno)d/
    # %(funcName)s. Fastest option, but any handler's formatter (e.g. a future
    # FileHandler) will see "(unknown file)"/0/"(unknown function)" instead.
    logging._srcfile = None


def enable_tcp_keepalive(sock, idle=5, interval=2, count=3):
    """
    Turns on TCP keepalive probing with an aggressive schedule.
    """
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)

    if hasattr(socket, "TCP_KEEPIDLE"):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, idle)
    elif hasattr(socket, "TCP_KEEPALIVE"):  # macOS
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPALIVE, idle)

    if hasattr(socket, "TCP_KEEPINTVL"):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, interval)

    if hasattr(socket, "TCP_KEEPCNT"):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, count)


class NullDelimitedTCPHandler(logging.Handler):
    """
    A non-blocking logging handler that hands formatted lines to a background thread,
    which batches them and streams them over a persistent TCP connection.
    Every message is terminated by a null byte (0).
    """

    def __init__(self, host, port, flush_interval=0.1, timeout=2.0, max_queue_size=100000):
        super().__init__()
        self.host = host
        self.port = port
        self.flush_interval = flush_interval
        self.timeout = timeout
        self.max_queue_size = max_queue_size

        self.sock = None

        # deque.append/popleft are atomic in CPython, so no lock is needed: the worker
        # polls on a timer and never blocks waiting for items, which is all that
        # queue.Queue's locking would buy. The size check in emit() bounds memory if
        # the network goes down permanently.
        self._pending = collections.deque()
        self._append = self._pending.append
        self._pending_len = self._pending.__len__
        self._stop_event = threading.Event()

        # Start a single, persistent background worker
        self.worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
        self.worker_thread.start()

    def _connect(self):
        """Establishes or restores the persistent TCP socket cleanly."""
        if self.sock is not None:
            return True

        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            enable_tcp_keepalive(sock)
            # Writes are already batched, so Nagle would only delay the tail of each batch.
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.connect((self.host, self.port))
            self.sock = sock
            return True
        except Exception:
            # Clean up the socket immediately if connect fails to prevent FD exhaustion
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass
            self.sock = None
            return False

    def handle(self, record):
        rv = self.filter(record)
        if rv:
            self.emit(record)
        return rv

    def emit(self, record):
        """Called by the application thread. Instantly hands off the log and returns."""
        # If the backlog is full (network dead for a long time), drop the log to save
        # the application. Optional: write to a local fallback file here instead.
        if self._pending_len() >= self.max_queue_size:
            return
        try:
            try:
                created_ns = record.created_ns  # FastLogRecord
            except AttributeError:
                created_ns = int(record.created * 1_000_000_000)
            self._append(
                f"{record.levelname} {created_ns} {record.name}: {record.getMessage() if record.args else record.msg}"
            )
        except Exception:
            self.handleError(record)

    def _worker_loop(self):
        """
        Background thread loop optimized to minimize context switches.
        Wakes up every flush_interval (or at once when close() is called), sends
        everything queued so far as one batch, and goes back to waiting.
        """
        wait = self._stop_event.wait
        while True:
            stopping = wait(self.flush_interval)
            try:
                self._flush_pending()
            except Exception as e:
                # Keep worker thread alive through unexpected glitches
                print(f"logger worker error: {e}")
            if stopping:
                break

    def _flush_pending(self):
        """Drains the backlog into one null-delimited payload and sends it. Worker thread only."""
        pending = self._pending
        n = len(pending)
        if not n:
            return
        # Take only what is queued right now, so producers that outpace the worker
        # can't keep this drain running forever.
        popleft = pending.popleft
        batch = [popleft() for _ in range(n)]
        batch.append("")  # makes join() put a null after the last message too
        # One C-level join + encode is ~4x faster than copying messages one by one.
        self._send("\0".join(batch).encode("utf-8", "replace"))

    def _send(self, payload):
        """Transmits payload over TCP in a single sendall(). Worker thread only."""
        if not self._connect():
            # Connection failed: this batch is dropped.
            return

        try:
            # One call on purpose: every send() releases the GIL and must win it back.
            # When a log-heavy thread is holding the GIL, each re-acquire can take up
            # to sys.getswitchinterval() (5 ms), so sending in small pieces starves
            # this worker and the backlog overflows.
            self.sock.sendall(payload)
        except Exception:
            # Handle socket breakages gracefully by cleaning up for a reconnect attempt
            if self.sock:
                try:
                    self.sock.close()
                except Exception:
                    pass
            self.sock = None

    def close(self):
        """Shuts down the background thread and cleans up resources cleanly."""
        # Signal the thread to stop
        self._stop_event.set()

        # Wait up to 1 second for the worker to finish its last batch
        if self.worker_thread.is_alive():
            self.worker_thread.join(timeout=1.0)

        # Close the socket
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

        super().close()


def setup_tcp_logger(
    host="127.0.0.1",
    port=5140,
    log_level=logging.DEBUG,
    flush_interval=0.1,
    logger_name="app",
    extra_modules=None,  # List of tuples: [("module_name", level), ...]
    fast_records=False,
):
    """
    Sets up a logger configured to stream null-delimited batched byte frames over TCP.

    The logger (and every extra module logger) stops propagating to the root logger,
    so its records only reach the TCP handler.

    fast_records=True installs FastLogRecord as the process-wide record factory,
    roughly halving the cost of each log call. See enable_fast_logrecords().
    """
    disable_expensive_logrecord_fields()
    if fast_records:
        enable_fast_logrecords()

    logger = logging.getLogger(logger_name)

    if isinstance(log_level, str):
        log_level = getattr(logging, log_level.upper(), logging.DEBUG)

    logger.setLevel(log_level)

    if logger.hasHandlers():
        logger.handlers.clear()

    network_handler = NullDelimitedTCPHandler(host, port, flush_interval=flush_interval)
    network_handler.setLevel(log_level)

    logger.addHandler(network_handler)
    # Skip the walk up to the root logger (and any double output from root handlers).
    logger.propagate = False

    # Attach the same handler instance to any extra requested modules
    if extra_modules:
        for mod_name, mod_level in extra_modules:
            extra_logger = logging.getLogger(mod_name)
            if mod_level is not None:
                # Convert string levels to logging constants if necessary
                if isinstance(mod_level, str):
                    mod_level = getattr(logging, mod_level.upper(), logging.INFO)

                extra_logger.setLevel(mod_level)
            extra_logger.addHandler(network_handler)
            extra_logger.propagate = False

    return logger
