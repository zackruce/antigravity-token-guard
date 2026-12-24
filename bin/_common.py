"""Shared stdlib-only primitives for Antigravity Token Guard scripts."""

import json
import os
import stat
import tempfile
import time

SURFACE_DIRS = ("antigravity", "antigravity-cli", "antigravity-ide", "antigravity-acp")


def is_safe_conv_id(conv_id: str) -> bool:
    """Return True if conv_id is a single safe path segment without traversal or separators."""
    if not isinstance(conv_id, str):
        return False
    cid = conv_id.strip()
    if not cid or cid != conv_id or cid in (".", ".."):
        return False
    if any(ch in cid for ch in ("/", "\\", "\x00", ":")):
        return False
    return True


def safe_brain_conv_dir(brain_dir: str, conv_id: str) -> str | None:
    """Join brain_dir and conv_id safely, rejecting traversal or symlink escapes outside brain_dir."""
    if not brain_dir or not is_safe_conv_id(conv_id):
        return None
    try:
        brain_real = os.path.realpath(brain_dir)
        cand_real = os.path.realpath(os.path.join(brain_real, conv_id))
        norm_brain = os.path.normcase(brain_real)
        norm_cand = os.path.normcase(cand_real)
        if norm_cand == norm_brain:
            return None
        if os.path.commonpath([norm_brain, norm_cand]) != norm_brain:
            return None
        return cand_real
    except (OSError, ValueError):
        return None


def spill_log_dir(create: bool = True) -> str:
    """Return an isolated per-user spill log directory with 0o700 permissions on POSIX."""
    base_tmp = tempfile.gettempdir()
    if os.name == "nt":
        log_dir = os.path.join(base_tmp, "agy_cmd_logs")
        if create:
            os.makedirs(log_dir, exist_ok=True)
        return log_dir

    uid = os.getuid()
    log_dir = os.path.join(base_tmp, f"agy_cmd_logs_{uid}")
    if not os.path.lexists(log_dir):
        if not create:
            return log_dir
        try:
            os.makedirs(log_dir, mode=0o700, exist_ok=True)
            os.chmod(log_dir, 0o700)
        except OSError:
            return tempfile.mkdtemp(prefix=f"agy_cmd_logs_{uid}_")

    try:
        st = os.lstat(log_dir)
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode) or st.st_uid != uid:
            if not create:
                return ""
            return tempfile.mkdtemp(prefix=f"agy_cmd_logs_{uid}_")
        if create and stat.S_IMODE(st.st_mode) != 0o700:
            os.chmod(log_dir, 0o700)
        return log_dir
    except OSError:
        if not create:
            return ""
        return tempfile.mkdtemp(prefix=f"agy_cmd_logs_{uid}_")


def gemini_root() -> str:
    raw = (os.environ.get("GEMINI_HOME") or "").strip() or os.path.join(
        os.path.expanduser("~"), ".gemini"
    )
    return os.path.abspath(os.path.expanduser(raw))


def env_int(primary: str, fallback: str | None, default: int, min_val: int = 1) -> int:
    for name in (primary, fallback):
        if name:
            val = os.environ.get(name)
            if val is not None and val.strip() != "":
                try:
                    return max(min_val, int(val.strip()))
                except ValueError:
                    pass
    return default


def env_bool(primary: str, fallback: str | None, default: bool = True) -> bool:
    for name in (primary, fallback):
        if name:
            val = os.environ.get(name)
            if val is not None and val.strip() != "":
                low = val.strip().lower()
                if low in ("0", "false", "no", "off"):
                    return False
                if low in ("1", "true", "yes", "on"):
                    return True
    return default


class FileLock:
    """Lightweight cross-platform advisory file lock with fail-open timeout."""

    def __init__(self, lock_path: str, timeout_s: float = 0.25) -> None:
        self._lock_path = lock_path
        self._timeout = timeout_s
        self._fh = None
        self.acquired: bool = False

    def __enter__(self):
        self.acquired = False
        try:
            parent = os.path.dirname(os.path.abspath(self._lock_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            self._fh = open(self._lock_path, "a+b")
            deadline = time.monotonic() + self._timeout
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        self._fh.seek(0)
                        msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.01)
        except Exception:
            self.acquired = False
        if not self.acquired and self._fh is not None:
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.acquired and self._fh is not None:
            try:
                if os.name == "nt":
                    import msvcrt

                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        if self._fh is not None:
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None
        self.acquired = False


def atomic_write_text(path: str, text: str, mode: int | None = None) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    target_mode: int | None = None
    if os.name != "nt":
        if mode is not None:
            target_mode = mode
        else:
            try:
                target_mode = stat.S_IMODE(os.stat(path).st_mode)
            except OSError:
                target_mode = None
    tmp_path = f"{path}.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        if os.name != "nt" and target_mode is not None:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, target_mode)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
            try:
                os.chmod(tmp_path, target_mode)
            except OSError:
                pass
        else:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
        for attempt in range(4):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.015 * (attempt + 1))
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def atomic_write_json(path: str, data, indent: int | None = None, mode: int | None = None) -> None:
    text = json.dumps(data, indent=indent)
    if indent is not None:
        text += "\n"
    atomic_write_text(path, text, mode=mode)
