"""Minimal Linux native AIO (io_setup/io_submit/io_getevents) via raw syscalls.

Why: a plain read()/write() on a FunctionFS isochronous endpoint keeps only ONE
USB request queued. The Xbox sends a speaker packet every 1 ms; any packet that
arrives while no request is queued is dropped. Measured on 2026-12-06: we caught
only 1 packet in 45 (sequence numbers jumped by 45). Keeping many requests queued
at once -- the approach of the kernel's ffs-aio-example -- fixes that.

No dependencies: syscalls are made through ctypes (libc `syscall`), so this
needs neither libaio nor any pip package. Supports aarch64 (Pi) and x86_64.
"""

import ctypes
import errno
import os
import platform

_SYSCALLS = {
    "aarch64": {"io_setup": 0, "io_destroy": 1, "io_submit": 2,
                "io_cancel": 3, "io_getevents": 4},
    "x86_64": {"io_setup": 206, "io_destroy": 207, "io_getevents": 208,
               "io_submit": 209, "io_cancel": 210},
}
_NR = _SYSCALLS[platform.machine()]
_libc = ctypes.CDLL(None, use_errno=True)
_libc.syscall.restype = ctypes.c_long

IOCB_CMD_PREAD = 0
IOCB_CMD_PWRITE = 1


class IOCB(ctypes.Structure):
    """struct iocb from linux/aio_abi.h (little-endian layout, 64 bytes)."""
    _fields_ = [
        ("aio_data", ctypes.c_uint64),
        ("aio_key", ctypes.c_uint32),
        ("aio_rw_flags", ctypes.c_int32),
        ("aio_lio_opcode", ctypes.c_uint16),
        ("aio_reqprio", ctypes.c_int16),
        ("aio_fildes", ctypes.c_uint32),
        ("aio_buf", ctypes.c_uint64),
        ("aio_nbytes", ctypes.c_uint64),
        ("aio_offset", ctypes.c_int64),
        ("aio_reserved2", ctypes.c_uint64),
        ("aio_flags", ctypes.c_uint32),
        ("aio_resfd", ctypes.c_uint32),
    ]


class IOEvent(ctypes.Structure):
    """struct io_event (32 bytes)."""
    _fields_ = [
        ("data", ctypes.c_uint64),
        ("obj", ctypes.c_uint64),
        ("res", ctypes.c_int64),
        ("res2", ctypes.c_int64),
    ]


class _Timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]


assert ctypes.sizeof(IOCB) == 64 and ctypes.sizeof(IOEvent) == 32


def _sys(name, *args):
    r = _libc.syscall(ctypes.c_long(_NR[name]), *args)
    if r < 0:
        e = ctypes.get_errno()
        raise OSError(e, f"{name}: {os.strerror(e)}")
    return r


class AioQueue:
    """A fixed pool of `nreq` buffers on one fd, each with its own iocb.

    submit(i[, data]) queues request i (a read of `bufsize`, or a write of
    `data`); wait() returns completions as (i, res, data) where res is the byte
    count or a negative errno, and data is the bytes read (reads only). Resubmit
    each completed index to keep the queue full.
    """

    def __init__(self, fd, opcode, nreq, bufsize):
        self.fd = fd
        self.opcode = opcode
        self.n = nreq
        self.bufsize = bufsize
        self.ctx = ctypes.c_ulong(0)
        _sys("io_setup", ctypes.c_long(nreq), ctypes.byref(self.ctx))
        self.bufs = [ctypes.create_string_buffer(bufsize) for _ in range(nreq)]
        self.iocbs = [IOCB() for _ in range(nreq)]
        self._ptrs = [(ctypes.POINTER(IOCB) * 1)(ctypes.pointer(cb))
                      for cb in self.iocbs]
        self.events = (IOEvent * nreq)()

    def submit(self, i, data=None):
        cb = self.iocbs[i]
        ctypes.memset(ctypes.byref(cb), 0, ctypes.sizeof(IOCB))
        n = self.bufsize
        if data is not None:
            n = len(data)
            if n > self.bufsize:
                raise ValueError("data larger than buffer")
            ctypes.memmove(self.bufs[i], data, n)
        cb.aio_data = i
        cb.aio_lio_opcode = self.opcode
        cb.aio_fildes = self.fd
        cb.aio_buf = ctypes.addressof(self.bufs[i])
        cb.aio_nbytes = n
        _sys("io_submit", self.ctx, ctypes.c_long(1), self._ptrs[i])

    def wait(self, timeout=0.1, min_nr=1):
        ts = _Timespec(int(timeout), int((timeout % 1) * 1_000_000_000))
        try:
            got = _sys("io_getevents", self.ctx, ctypes.c_long(min_nr),
                       ctypes.c_long(self.n), self.events, ctypes.byref(ts))
        except OSError as e:
            if e.errno == errno.EINTR:
                return []
            raise
        out = []
        for k in range(got):
            ev = self.events[k]
            i = int(ev.data)
            res = int(ev.res)
            data = None
            if self.opcode == IOCB_CMD_PREAD and res > 0:
                data = self.bufs[i].raw[:res]
            out.append((i, res, data))
        return out

    def close(self):
        try:
            _sys("io_destroy", self.ctx)
        except OSError:
            pass
