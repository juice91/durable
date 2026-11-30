"""OS isolation of the extraction child before it runs native code (PDFium; docs/knowledge/images.md).

The audit hook of ``eap_knowledge.sandbox`` only sees what goes through the interpreter, so a bug in
a native decoder would pass it. ``restrict()`` asks the kernel instead, for this process and for
good: no network, no new process or program, no signals to others, no file writes or changes.
Reading files and starting threads stay possible.

- Linux (x86_64, aarch64): ``PR_SET_NO_NEW_PRIVS`` and a seccomp filter (refused calls fail EPERM;
  ``clone3`` and ``openat2``, whose arguments a filter cannot read, fail ENOSYS so libc falls back).
- macOS (development): a ``sandbox_init`` profile.

Anything else raises IsolationUnavailable, and the caller does not run the native code.

Imported by the sandbox child only, never by the worker."""

from __future__ import annotations

import ctypes
import errno
import platform
import sys

__all__ = ["IsolationUnavailable", "libc", "restrict"]

# The C library, loaded before the audit hook refuses dlopen (the isolation tests call it natively).
libc: ctypes.CDLL | None = None
# The calls those tests make: looked up here too, because a later lookup is a refused dlsym.
_PROBED = ("socket", "connect", "open", "fork")

MACOS_PROFILE = b"(version 1)(allow default)(deny network*)(deny file-write*)(deny process-fork)(deny process-exec)"

_RET_ALLOW = 0x7FFF0000
_RET_ERRNO = 0x00050000
_RET_KILL = 0x80000000
_LOAD, _JEQ, _JGE, _JSET, _RET = 0x20, 0x15, 0x35, 0x45, 0x06
# O_WRONLY | O_RDWR | O_CREAT | O_TRUNC | O_APPEND (the same values on both architectures).
_WRITE_FLAGS = 0x1 | 0x2 | 0x40 | 0x200 | 0x400
_CLONE_THREAD = 0x10000

_ARCH = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7}
# Refused outright, by name -> (x86_64, aarch64); None: the architecture has no such call.
_REFUSED: dict[str, tuple[int | None, int | None]] = {
    "socket": (41, 198), "socketpair": (53, 199), "connect": (42, 203), "bind": (49, 200), "listen": (50, 201),
    "accept": (43, 202), "accept4": (288, 242), "sendto": (44, 206), "sendmsg": (46, 211), "sendmmsg": (307, 269),
    "execve": (59, 221), "execveat": (322, 281), "fork": (57, None), "vfork": (58, None),
    "ptrace": (101, 117), "process_vm_readv": (310, 270), "process_vm_writev": (311, 271),
    "kill": (62, 129), "tkill": (200, 130), "tgkill": (234, 131), "rt_sigqueueinfo": (129, 138),
    "rt_tgsigqueueinfo": (297, 240), "pidfd_send_signal": (424, 424),
    "io_uring_setup": (425, 425), "io_uring_enter": (426, 426), "io_uring_register": (427, 427),
    "creat": (85, None), "unlink": (87, None), "unlinkat": (263, 35), "rename": (82, None),
    "renameat": (264, 38), "renameat2": (316, 276), "mkdir": (83, None), "mkdirat": (258, 34), "rmdir": (84, None),
    "symlink": (88, None), "symlinkat": (266, 36), "link": (86, None), "linkat": (265, 37),
    "chmod": (90, None), "fchmod": (91, 52), "fchmodat": (268, 53), "fchmodat2": (452, 452),
    "chown": (92, None), "fchown": (93, 55), "lchown": (94, None), "fchownat": (260, 54),
    "truncate": (76, 45), "mknod": (133, None), "mknodat": (259, 33), "utime": (132, None), "utimes": (235, None),
    "utimensat": (280, 88), "futimesat": (261, None),
    "setxattr": (188, 5), "lsetxattr": (189, 6), "fsetxattr": (190, 7), "removexattr": (197, 14),
    "lremovexattr": (198, 15), "fremovexattr": (199, 16),
    "mount": (165, 40), "umount2": (166, 39), "unshare": (272, 97), "setns": (308, 268), "chroot": (161, 51),
    "pivot_root": (155, 41), "bpf": (321, 280), "userfaultfd": (323, 282), "open_by_handle_at": (304, 265),
}
_NOT_IMPLEMENTED = {"clone3": (435, 435), "openat2": (437, 437)}
_OPEN = {"open": (2, None, 1), "openat": (257, 56, 2)}  # numbers and the index of the flags argument
_CLONE = (56, 220)


class IsolationUnavailable(RuntimeError):
    """This platform cannot restrict the process: no native code may run on untrusted input."""


class _Instruction(ctypes.Structure):
    _fields_ = [("code", ctypes.c_uint16), ("jt", ctypes.c_uint8), ("jf", ctypes.c_uint8), ("k", ctypes.c_uint32)]


class _Program(ctypes.Structure):
    _fields_ = [("len", ctypes.c_uint16), ("filter", ctypes.POINTER(_Instruction))]


def seccomp_program(machine: str) -> list[tuple[int, int, int, int]]:
    """The filter as (code, jt, jf, k). `seccomp_data`: nr at 0, arch at 4, argument i's low word at
    16 + 8 * i."""
    if machine not in _ARCH:
        raise IsolationUnavailable(f"no seccomp filter for {machine}")
    column = 0 if machine == "x86_64" else 1
    eperm = _RET_ERRNO | errno.EPERM
    program = [(_LOAD, 0, 0, 4), (_JEQ, 1, 0, _ARCH[machine]), (_RET, 0, 0, _RET_KILL), (_LOAD, 0, 0, 0)]
    if machine == "x86_64":  # the x32 call numbers would slip past the table
        program += [(_JGE, 0, 1, 0x40000000), (_RET, 0, 0, eperm)]
    for numbers in _REFUSED.values():
        if numbers[column] is not None:
            program += [(_JEQ, 0, 1, numbers[column]), (_RET, 0, 0, eperm)]
    for numbers in _NOT_IMPLEMENTED.values():
        program += [(_JEQ, 0, 1, numbers[column]), (_RET, 0, 0, _RET_ERRNO | errno.ENOSYS)]
    for entry in _OPEN.values():
        number = entry[column]
        if number is not None:
            program += [
                (_JEQ, 0, 4, number), (_LOAD, 0, 0, 16 + 8 * entry[2]), (_JSET, 0, 1, _WRITE_FLAGS),
                (_RET, 0, 0, eperm), (_RET, 0, 0, _RET_ALLOW),
            ]
    program += [  # clone: threads only
        (_JEQ, 0, 4, _CLONE[column]), (_LOAD, 0, 0, 16), (_JSET, 0, 1, _CLONE_THREAD),
        (_RET, 0, 0, _RET_ALLOW), (_RET, 0, 0, eperm),
    ]
    program.append((_RET, 0, 0, _RET_ALLOW))
    return program


def _restrict_linux() -> None:
    global libc
    program = seccomp_program(platform.machine())
    libc = ctypes.CDLL(None, use_errno=True)
    instructions = (_Instruction * len(program))(*(_Instruction(*row) for row in program))
    compiled = _Program(len(program), instructions)
    zero = ctypes.c_ulong(0)
    if libc.prctl(38, ctypes.c_ulong(1), zero, zero, zero) != 0:  # PR_SET_NO_NEW_PRIVS
        raise IsolationUnavailable(f"no_new_privs failed (errno {ctypes.get_errno()})")
    if libc.prctl(22, ctypes.c_ulong(2), ctypes.byref(compiled), zero, zero) != 0:  # PR_SET_SECCOMP, FILTER
        raise IsolationUnavailable(f"seccomp failed (errno {ctypes.get_errno()})")


def _restrict_macos() -> None:
    global libc
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    error = ctypes.c_char_p()
    libc.sandbox_init.argtypes = [ctypes.c_char_p, ctypes.c_uint64, ctypes.POINTER(ctypes.c_char_p)]
    if libc.sandbox_init(MACOS_PROFILE, 0, ctypes.byref(error)) != 0:
        raise IsolationUnavailable("sandbox_init failed")


def restrict() -> None:
    """Restrict this process (irreversible). IsolationUnavailable when the platform cannot."""
    try:
        if sys.platform.startswith("linux"):
            _restrict_linux()
        elif sys.platform == "darwin":
            _restrict_macos()
        else:
            raise IsolationUnavailable(f"no isolation for {sys.platform}")
        for name in _PROBED:
            getattr(libc, name)
    except (OSError, AttributeError) as exc:
        raise IsolationUnavailable(type(exc).__name__) from None
