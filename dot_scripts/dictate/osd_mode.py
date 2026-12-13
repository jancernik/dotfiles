import fcntl
import json
import logging
import logging.handlers
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

WORKER_PATH = Path(__file__).with_name("main.py")
STATUS_KEY = "dictate"
STARTUP_TIMEOUT = 10
BUSY_TEXT = "Still working on the last dictation"

LOG = logging.getLogger("dictate")


def state_directory() -> Path:
    state_home = Path(
        os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    ).expanduser()
    if not state_home.is_absolute():
        state_home = Path.home() / ".local/state"
    directory = state_home / "dictate"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    return directory


def setup_logging() -> None:
    """Appends to $XDG_STATE_HOME/dictate/dictate.log, which survives sessions."""
    if LOG.handlers:
        return
    try:
        handler = logging.handlers.RotatingFileHandler(
            state_directory() / "dictate.log", maxBytes=512 * 1024, backupCount=1
        )
    except OSError:
        return
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(process)d %(levelname)s %(message)s")
    )
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)


def runtime_directory() -> Path:
    base = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
    directory = base / f"dictate-{os.getuid()}"
    if directory.is_symlink():
        raise PermissionError(f"Runtime directory is a symlink: {directory}")
    directory.mkdir(mode=0o700, exist_ok=True)
    mode = directory.stat()
    if mode.st_uid != os.getuid() or stat.S_IMODE(mode.st_mode) & 0o077:
        raise PermissionError(f"Runtime directory must be private: {directory}")
    return directory


def status_directory() -> Path | None:
    """minishell's status file directory, while a running shell reads it.

    The shell names itself in `.reader`; the directory outlives the shell,
    so without a live reader the readouts go through IPC.
    """
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        return None
    directory = Path(runtime) / "minishell" / "osd"
    if not directory.is_dir() or directory.is_symlink():
        return None
    try:
        pid = int(json.loads((directory / ".reader").read_text())["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return directory if is_shell(pid) else None


def is_shell(pid: int) -> bool:
    try:
        command = Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return False
    return command in ("qs", "quickshell")


def process_start_time(pid: int) -> int | None:
    """Field 22 of /proc/<pid>/stat, which tells a process from a reused PID."""
    try:
        line = Path(f"/proc/{pid}/stat").read_text()
        return int(line[line.rindex(")") + 2 :].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def lock_file(path: Path):
    fd = os.open(path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, "rb")


def request_stop(socket_path: Path) -> str | None:
    """Asks the running session to stop; returns its answer, or None."""
    deadline = time.monotonic() + 0.5
    while True:
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(0.5)
                client.connect(str(socket_path))
                client.sendall(b"stop")
                reply = client.recv(16).decode(errors="replace") or None
                LOG.info("stop requested; session answered %s", reply)
                return reply
        except (FileNotFoundError, ConnectionRefusedError):
            if time.monotonic() >= deadline:
                LOG.warning("stop requested but the session has no control socket")
                return None
            time.sleep(0.02)
        except OSError as error:
            LOG.warning("stop request failed: %s", error)
            return None


def launch_or_stop(arguments: list[str]) -> None:
    setup_logging()
    directory = runtime_directory()
    socket_path = directory / "control.sock"
    with lock_file(directory / "control.lock") as control:
        fcntl.flock(control, fcntl.LOCK_EX)
        with lock_file(directory / "session.lock") as session:
            try:
                fcntl.flock(session, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                request_stop(socket_path)
                return
            fcntl.flock(session, fcntl.LOCK_UN)

        socket_path.unlink(missing_ok=True)
        log_path = directory / "session.log"
        log_fd = os.open(
            log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
        )
        try:
            worker = subprocess.Popen(
                [sys.executable, str(WORKER_PATH), "--minishell-worker", *arguments],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_fd,
                start_new_session=True,
            )
        finally:
            os.close(log_fd)

        deadline = time.monotonic() + STARTUP_TIMEOUT
        while worker.poll() is None and time.monotonic() < deadline:
            if socket_path.exists():
                return
            time.sleep(0.02)
        exited = worker.poll() is not None
        if not exited:
            worker.terminate()
            try:
                worker.wait(timeout=2)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.wait()
        LOG.error(
            "worker %s %s; stderr:\n%s",
            worker.pid,
            "exited early" if exited else f"did not start within {STARTUP_TIMEOUT} s",
            tail(log_path),
        )
        Osd().finish("Dictation could not start", "error")
        raise RuntimeError(f"Dictation could not start; see {log_path}")


def tail(path: Path, lines: int = 20) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


class Control:
    """The session's control socket, served for the whole session.

    A stop before or during recording ends the recording. Once recording is
    over, the session answers that it is busy, and `on_busy` runs.
    """

    def __init__(
        self, socket_path: Path, on_busy: Callable[[], None] | None = None
    ) -> None:
        self.socket_path = socket_path
        self.on_busy = on_busy
        self.stop = threading.Event()
        self.recording_over = False
        self.closed = False
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(socket_path))
        self.listener.listen(4)
        self.listener.settimeout(0.2)
        self.thread = threading.Thread(
            target=self.serve, name="dictate-control", daemon=True
        )
        self.thread.start()

    def serve(self) -> None:
        while not self.closed:
            try:
                client, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with client:
                client.settimeout(0.5)
                try:
                    if client.recv(16) != b"stop":
                        continue
                    if self.recording_over:
                        client.sendall(b"busy")
                        LOG.info("toggle ignored while the last dictation is finishing")
                        if self.on_busy is not None:
                            self.on_busy()
                    else:
                        self.stop.set()
                        client.sendall(b"stopping")
                except OSError:
                    continue

    def wait_for_stop(self) -> None:
        self.stop.wait()
        self.recording_over = True

    def close(self) -> None:
        self.closed = True
        self.listener.close()
        self.thread.join(timeout=1)
        self.socket_path.unlink(missing_ok=True)


def toggle(
    job: Callable[[Callable[[], None]], None],
    on_busy: Callable[[], None] | None = None,
) -> None:
    directory = runtime_directory()
    socket_path = directory / "control.sock"
    with lock_file(directory / "session.lock") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            request_stop(socket_path)
            return

        socket_path.unlink(missing_ok=True)
        control = Control(socket_path, on_busy)
        try:
            job(control.wait_for_stop)
        finally:
            control.close()


def focused_monitor() -> str:
    try:
        result = subprocess.run(
            ["hyprctl", "-j", "activeworkspace"],
            capture_output=True,
            text=True,
            timeout=1,
            check=True,
        )
        monitor = json.loads(result.stdout).get("monitor")
        return monitor if isinstance(monitor, str) else ""
    except (
        OSError,
        ValueError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ):
        return ""


class Osd:
    """The session's minishell OSD readout.

    With a shell that reads status files, the readout lives in
    $XDG_RUNTIME_DIR/minishell/osd/dictate.json: it returns after a shell
    restart and goes away if this process dies. Older shells get the same
    readouts through IPC.
    """

    IPC_ATTEMPTS = 3
    IPC_RETRY_DELAYS = (0.15, 0.4)

    def __init__(self) -> None:
        self.monitor = focused_monitor()
        self.pid = os.getpid()
        self.pid_start = process_start_time(self.pid)
        directory = status_directory()
        self.status_path = (
            directory / f"{STATUS_KEY}.json" if directory is not None else None
        )
        self._lock = threading.Lock()
        self._held: tuple[str, str] | None = None
        self._timer: threading.Timer | None = None
        # A timed readout runs only if no readout came after it was scheduled.
        self._generation = 0
        LOG.info(
            "readouts go to %s on %s",
            self.status_path or "IPC",
            self.monitor or "the focused monitor",
        )

    def show(self, text: str, icon: str, hold_ms: int = 3000) -> bool:
        """A held readout, kept until the next one."""
        with self._lock:
            self._cancel_timer()
            self._held = (text, icon)
            return self._held_readout(text, icon, hold_ms)

    def soon(self, text: str, icon: str, delay: float) -> None:
        """Shows a held readout unless another readout comes within `delay`."""
        with self._lock:
            self._cancel_timer()
            self._timer = threading.Timer(
                delay, self._timed, args=(self._generation, text, icon, True)
            )
            self._timer.daemon = True
            self._timer.start()

    def flash(self, text: str, icon: str, seconds: float = 1.8) -> None:
        """Shows a readout briefly, then the held one again."""
        with self._lock:
            self._cancel_timer()
            self._held_readout(text, icon, 3000)
            if self._held is not None:
                self._timer = threading.Timer(
                    seconds, self._timed, args=(self._generation, *self._held, False)
                )
                self._timer.daemon = True
                self._timer.start()

    def finish(self, text: str, icon: str) -> None:
        """The last readout, which stays for its hold time."""
        with self._lock:
            self._cancel_timer()
            self._held = None
            if self.status_path is not None:
                self._write_status(text, icon, held=False, hold_ms=3000)
                return
            method, args = (
                ("unlockOn", (STATUS_KEY, self.monitor))
                if self.monitor
                else ("unlock", (STATUS_KEY,))
            )
            if self._held_readout(text, icon, 3000):
                self._call(method, *args)
            else:
                self._call("dismissOn" if self.monitor else "dismiss", *args)

    def _timed(self, generation: int, text: str, icon: str, remember: bool) -> None:
        with self._lock:
            if generation != self._generation:
                return
            if remember:
                self._held = (text, icon)
            self._timer = None
            self._held_readout(text, icon, 3000)

    def _cancel_timer(self) -> None:
        self._generation += 1
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _held_readout(self, text: str, icon: str, hold_ms: int) -> bool:
        if self.status_path is not None:
            return self._write_status(text, icon, held=True, hold_ms=hold_ms)
        payload = {
            "key": STATUS_KEY,
            "text": text,
            "icon": icon,
            "hold": True,
            "holdMs": hold_ms,
        }
        if self.monitor:
            payload["monitor"] = self.monitor
        return self._call("request", json.dumps(payload))

    def _write_status(self, text: str, icon: str, *, held: bool, hold_ms: int) -> bool:
        status = {
            "version": 1,
            "pid": self.pid,
            "held": held,
            "text": text,
            "icon": icon,
            "holdMs": hold_ms,
            "updatedAt": int(time.time() * 1000),
        }
        if self.pid_start is not None:
            status["pidStart"] = self.pid_start
        if self.monitor:
            status["monitor"] = self.monitor
        path = self.status_path
        temporary = path.with_name(f".{path.name}.{self.pid}.tmp")
        try:
            fd = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(fd, "w") as output:
                json.dump(status, output)
            os.replace(temporary, path)
            return True
        except OSError as error:
            LOG.error("could not write %s: %s", path, error)
            temporary.unlink(missing_ok=True)
            return False

    def _call(self, method: str, *args: str) -> bool:
        command = [
            "qs",
            "ipc",
            "-p",
            str(Path.home() / "minishell"),
            "call",
            "osd",
            method,
            *args,
        ]
        for attempt in range(self.IPC_ATTEMPTS):
            started = time.monotonic()
            try:
                result = subprocess.run(
                    command, capture_output=True, text=True, timeout=1, check=False
                )
                if result.returncode == 0 and result.stdout.strip() == "true":
                    return True
                problem = f"exit {result.returncode}, output {result.stdout.strip()!r} {result.stderr.strip()!r}"
            except (OSError, subprocess.TimeoutExpired) as error:
                problem = str(error)
            elapsed = round((time.monotonic() - started) * 1000)
            LOG.warning(
                "osd %s failed after %d ms (attempt %d): %s",
                method,
                elapsed,
                attempt + 1,
                problem,
            )
            if attempt < len(self.IPC_RETRY_DELAYS):
                time.sleep(self.IPC_RETRY_DELAYS[attempt])
        return False
