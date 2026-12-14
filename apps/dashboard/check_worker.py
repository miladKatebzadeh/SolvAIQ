"""Fixed Linux worker. Load trusted dependencies before reading any input."""
import ctypes
import json
import math
import os
import resource


def restrict():
    resource.setrlimit(resource.RLIMIT_CPU, (1, 1))
    resource.setrlimit(resource.RLIMIT_AS, (128 << 20, 128 << 20))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    lib = ctypes.CDLL('libseccomp.so.2')
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0))  # SCMP_ACT_KILL
    if not ctx.value:
        os._exit(2)
    for name in b'read write exit exit_group brk mmap munmap mremap mprotect futex rt_sigreturn'.split():
        nr = lib.seccomp_syscall_resolve_name(name)
        if nr < 0 or lib.seccomp_rule_add(ctx, 0x7fff0000, nr, 0):
            os._exit(2)
    if lib.seccomp_load(ctx):
        os._exit(2)


def summarize(kind, rows):
    if kind == 'review_evidence':
        text = rows[0].strip()
        return {'characters': len(text), 'lines': len(text.splitlines()),
                'failure_terms': sum(text.casefold().count(w) for w in ('error', 'failed', 'exited', 'timeout'))}
    if kind == 'inspect_container':
        status, oom, restarts = rows[0]
        return {'running': status.lower() == 'running', 'oom': oom, 'restarts': restarts}
    if kind == 'review_build':
        number, result, duration = rows[0]
        return {'build': number, 'success': result.upper() == 'SUCCESS', 'duration_ms': duration}
    if kind == 'observe_metrics':
        cpu, memory = zip(*rows)
        if not all(math.isfinite(v) and v >= 0 for v in cpu + memory):
            raise ValueError
        return {'samples': len(rows), 'peak_cpu_percent': max(cpu), 'peak_memory_mb': max(memory)}
    raise ValueError


if __name__ == '__main__':
    restrict()
    try:
        data = b''
        while len(data) <= 16384:
            part = os.read(0, 4096)
            if not part:
                break
            data += part
        if len(data) > 16384:
            os._exit(2)
        result = summarize(**json.loads(data))
        os.write(1, json.dumps(result, allow_nan=False).encode())
    except BaseException:
        os._exit(2)
    os._exit(0)
