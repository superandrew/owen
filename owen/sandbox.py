"""The worker-phase operating-system sandbox (macOS sandbox-exec / seatbelt).

The coding agent and every command it runs are launched under ``sandbox-exec`` with a
generated profile that confines the worker phase only (project setup and acceptance checks
run as before):

- network: outbound connections only to the local machine — seatbelt's ``localhost``
  matches loopback (127.0.0.1, ::1) and addresses assigned to this host — plus Unix
  sockets inside the task folder. Inbound only from loopback.
- reads: the user's home is denied (credential stores such as ~/.ssh, ~/.aws, ~/.gnupg,
  ~/.kube, ~/.docker/config.json, ~/.netrc, ~/.npmrc with it) except Owen's state root
  and the tool paths the worker needs to run (resolved harness executables and PATH
  directories).
- writes: denied everywhere except the task folder (workspace, worker home, per-task
  temporary directory) and a few device nodes, so nothing outside the task can be
  planted for later unconfined execution (~/.zshrc, LaunchAgents, other repositories'
  git hooks, ~/.claude, ~/.codex, ...).
- debugging of other processes (ptrace, task-for-pid) is denied.

If the sandbox cannot be prepared — another platform, no sandbox-exec, a profile that
does not compile, or enforcement that does not hold — ``wrap`` raises
``SandboxUnavailable`` and the engine fails the task with an infrastructure reason.
A task never runs unconfined.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
PROBE_NAME = ".sandbox-probe"


class SandboxUnavailable(RuntimeError):
    """The OS sandbox cannot be applied; the task must not run unconfined."""


def supported():
    """True when this machine can run workers inside the OS sandbox."""
    return sys.platform == "darwin" and Path(SANDBOX_EXEC).is_file()


def _literal(path):
    return str(path).replace("\\", "\\\\").replace('"', '\\"')


def profile_text(*, task_folder, state_root, real_home, extra_reads=()):
    """The seatbelt profile for one task; later rules win, so the allow list follows the deny.

    All paths are resolved: seatbelt does not resolve symlinks in profile strings, so an
    unresolved path (for example under the /var symlink) would silently match nothing.
    """
    task_folder = Path(task_folder).resolve()
    state_root = Path(state_root).resolve()
    real_home = Path(real_home).resolve()
    extra_reads = [Path(p).resolve() for p in extra_reads]
    lines = ["(version 1)", "(allow default)",
             ";; Network: only this machine. Seatbelt's localhost matches loopback and",
             ";; addresses assigned to this host; every other host is refused.",
             "(deny network-outbound)",
             '(allow network-outbound (remote ip "localhost:*"))',
             '(allow network-outbound (remote unix-socket (subpath "%s")))' % _literal(task_folder),
             "(deny network-inbound)",
             '(allow network-inbound (local ip "localhost:*"))',
             ";; Reads: the user's home is denied (credential stores with it), except",
             ";; Owen's state and the tool paths the worker needs to run.",
             '(deny file-read* (subpath "%s"))' % _literal(real_home)]
    for path in [state_root, task_folder, *extra_reads]:
        lines.append('(allow file-read* (subpath "%s"))' % _literal(path))
    lines += [";; Writes: only this task's folder (workspace, worker home, its temp dir)",
              ";; and a few device nodes; everything else on the machine stays read-only.",
              "(deny file-write*)",
              '(allow file-write* (subpath "%s"))' % _literal(task_folder)]
    for device in ("/dev/null", "/dev/urandom", "/dev/random", "/dev/dtracehelper"):
        lines.append('(allow file-write-data (literal "%s"))' % device)
    # Some harnesses keep a fixed scratch area outside TMPDIR (OpenCode uses /tmp/opencode);
    # that stays inside the system temp area, never in the user's home or other projects.
    lines += ['(allow file-write* (subpath "/private/tmp/opencode"))',
              '(allow file-write* (subpath "/tmp/opencode"))']
    return "\n".join(lines) + "\n"


def tool_read_paths(tool_names=(), command=()):
    """Extra readable paths the worker needs: resolved harness executables and PATH dirs.

    Tool paths may live inside the user's home (for example an fnm multishell bin
    directory), which the profile denies by default; these are the paths the harness
    provably needs to run.
    """
    paths = []
    for name in (*tool_names, *command):
        executable = shutil.which(name) if name else None
        if executable is None and name and Path(name).is_file():
            executable = name
        if not executable:
            continue
        try:
            resolved = Path(executable).resolve()
        except OSError:
            continue
        paths += [Path(executable).parent, resolved.parent, resolved]
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry:
            paths.append(Path(entry))
    seen, unique = set(), []
    for path in paths:
        if path not in seen:
            seen.add(path)
            unique.append(path)
    return unique


def wrap(command, *, folder, tool_names=(), state_root=None, home=None, probe=True):
    """The command wrapped in the OS sandbox for one task folder.

    Raises SandboxUnavailable when the sandbox cannot be applied; the caller must not
    fall back to running the worker unconfined.
    """
    if not supported():
        raise SandboxUnavailable("the worker OS sandbox needs macOS with " + SANDBOX_EXEC)
    folder = Path(folder).resolve()
    state_root = Path(state_root).resolve() if state_root else folder.parents[1]
    real_home = Path(home or os.path.expanduser("~")).resolve()
    text = profile_text(task_folder=folder, state_root=state_root, real_home=real_home,
                        extra_reads=tool_read_paths(tool_names, command))
    if probe:
        _verify(text, folder, state_root)
    return [SANDBOX_EXEC, "-p", text, *command]


def _verify(text, folder, state_root):
    """Prove the profile compiles and enforcement holds before a worker runs under it."""
    def confined(code):
        return subprocess.run([SANDBOX_EXEC, "-p", text, "/bin/sh", "-c", code],
                              capture_output=True, timeout=30)

    started = confined("true")
    if started.returncode:
        raise SandboxUnavailable("sandbox-exec could not run the generated profile: "
                                 + started.stderr.decode(errors="replace").strip()[:400])
    # The state root is readable but must not be writable from inside the sandbox.
    probe = state_root / f"{PROBE_NAME}.{os.getpid()}"
    probe.write_text("x")
    try:
        refused = confined('echo y > "%s"' % _literal(probe))
        if refused.returncode == 0:
            raise SandboxUnavailable("the worker sandbox did not refuse a write outside the task folder")
    finally:
        probe.unlink(missing_ok=True)
    allowed = confined('echo ok > "%s"' % _literal(folder / PROBE_NAME))
    (folder / PROBE_NAME).unlink(missing_ok=True)
    if allowed.returncode:
        raise SandboxUnavailable("the worker sandbox refused a write inside the task folder: "
                                 + allowed.stderr.decode(errors="replace").strip()[:400])


def describe():
    """The isolation truth for `owen doctor`."""
    if not supported():
        return {"kind": "not-applied", "available": False,
                "detail": "macOS with " + SANDBOX_EXEC + " is required; Owen tasks fail with "
                          "sandbox_unavailable instead of running a worker unconfined"}
    return {"kind": "os-sandbox", "available": True,
            "mechanism": "macOS sandbox-exec (seatbelt), worker phase only",
            "network": "outbound only to the local machine (loopback 127.0.0.1/::1 and this host's "
                       "own addresses); inbound only from loopback; Unix sockets inside the task folder",
            "reads": "the user's home is denied (credential stores included) except Owen's state root "
                     "and the resolved tool/PATH paths the worker needs to run",
            "writes": "denied except the task folder (workspace, worker home, per-task temp directory), "
                      "device nodes and the harness scratch area /tmp/opencode",
            "scope": "the worker harness and every command it runs; project setup and acceptance "
                     "checks keep their current unconfined behaviour",
            "enforcement": "each worker launch proves the profile compiles and that a write outside "
                           "the task folder is refused before the worker starts",
            "limits": "seatbelt's localhost matching also covers addresses assigned to this machine; "
                      "DNS name resolution can still succeed while the connections it would enable "
                      "are refused; processes keep the host user's other privileges"}