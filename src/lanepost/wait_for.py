#!/usr/bin/env python3
"""wait_for: one blocking call instead of a polling loop of model turns (stdlib only).

  wait_for.py --file LOG --pattern '^EXIT=' [--fail-pattern 'FAILED|Traceback'] [--pid N]
              [--timeout 270] [--tail 5]

Blocks until the pattern appears in the file, the process exits, or the timeout passes, then prints
ONE short digest (state, seconds, the matching line, the last lines, each cut to 200 characters).
Exit: 0 matched or process exited | 1 fail pattern matched | 75 timed out (report HELD) | 2 usage.

The 270 s default is a local waiting convention, not a provider-cache guarantee.
No measured token-saving effect has been established. After three timeouts, report
what remains pending; the caller must enforce that limit.
"""
import argparse
import codecs
import os
import re
import sys
import time


PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
ERROR_ACCESS_DENIED = 5


_KERNEL32 = None


def _kernel32():
    """kernel32 with real HANDLE/DWORD signatures (the int default would truncate 64-bit handles),
    loaded once with use_last_error so GetLastError reads the error of *our* failed call."""
    global _KERNEL32
    if _KERNEL32 is None:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.GetExitCodeProcess.restype = wintypes.BOOL
        k.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        k.GetLastError = ctypes.get_last_error
        _KERNEL32 = k
    return _KERNEL32


def _pid_alive_nt(pid, kernel32=None):
    """Windows: os.kill(pid, 0) would terminate the process there, so ask the kernel instead."""
    import ctypes
    from ctypes import wintypes
    if kernel32 is None:
        kernel32 = _kernel32()
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return kernel32.GetLastError() == ERROR_ACCESS_DENIED  # exists, owned by someone else
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid):
    if pid is None or pid <= 0:
        return False
    if os.name == "nt":
        return _pid_alive_nt(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def tail_lines(path, n, width=200):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 16384))
            lines = fh.read().decode(errors="replace").splitlines()
    except OSError:
        return []
    return [l[:width] for l in lines[-n:]] if n > 0 else []


def wait(path=None, pattern=None, fail_pattern=None, pid=None, timeout=270.0, interval=1.0,
         clock=time.monotonic, sleep=time.sleep):
    """(state, seconds, matching line). state: MATCHED | FAILED | EXITED | TIMEOUT."""
    ok = re.compile(pattern) if pattern else None
    bad = re.compile(fail_pattern) if fail_pattern else None
    start, offset, carry = clock(), 0, ""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")  # keeps split UTF-8 intact

    def check(line):
        if bad and bad.search(line):
            return "FAILED", clock() - start, line
        if ok and ok.search(line):
            return "MATCHED", clock() - start, line
        return None

    def poll_file(final=False):
        """Match complete lines only. The unterminated tail (carry) is matched only on the final
        pass, so `^EXIT=0$` cannot match a partial `EXIT=0` that is about to become `EXIT=01`."""
        nonlocal offset, carry
        if not path or not os.path.exists(path):
            return None
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size < offset:  # log was truncated or rotated
                offset = 0
                carry = ""
                decoder.reset()
            fh.seek(offset)
            chunk = fh.read()
            offset += len(chunk)
        lines = (carry + decoder.decode(chunk, final=final)).split("\n")
        carry = lines.pop()
        if final and carry:
            lines.append(carry)
            carry = ""
        for line in lines:
            hit = check(line[:-1] if line.endswith("\r") else line)
            if hit is not None:
                return hit
        return None

    while True:
        hit = poll_file()
        if hit is not None:
            return hit
        if pid is not None and not pid_alive(pid):
            return poll_file(final=True) or ("EXITED", clock() - start, "")
        if clock() - start >= timeout:
            return poll_file(final=True) or ("TIMEOUT", clock() - start, "")
        sleep(interval)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--file")
    ap.add_argument("--pattern")
    ap.add_argument("--fail-pattern")
    ap.add_argument("--pid", type=int)
    ap.add_argument("--timeout", type=float, default=270.0)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--tail", type=int, default=5)
    a = ap.parse_args(argv)
    if a.pid is not None and a.pid <= 0:
        ap.error("--pid must be a positive process ID")
    if not (a.file and a.pattern) and a.pid is None:
        ap.error("give --file with --pattern, or --pid, or both")
    if a.timeout > 290:
        print("wait_for: note: long wait requested; provider cache retention is not guaranteed", file=sys.stderr)
    state, secs, line = wait(a.file, a.pattern, a.fail_pattern, a.pid, a.timeout, a.interval)
    print(f"WAIT {state} after {secs:.0f} s" + (f": {line[:200]}" if line else ""))
    for l in tail_lines(a.file, a.tail) if a.file else []:
        print("  " + l)
    if state == "TIMEOUT":
        print("  still running: wait again (at most 3 times), then return HELD with this line")
    return {"MATCHED": 0, "EXITED": 0, "FAILED": 1, "TIMEOUT": 75}[state]


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # a non-ASCII log line must not crash a cp1252 pipe on Windows
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(errors="replace")
    sys.exit(main())
