"""同一客户端数据目录的转码/画面查重共用一个工作槽，不限制网络下载。"""

from __future__ import annotations

import errno
import os
from contextlib import contextmanager
from pathlib import Path
import tempfile
import threading
import time


_thread_slot = threading.RLock()
_state = threading.local()


@contextmanager
def file_work_slot(name: str):
    if Path(name).name != name:
        raise ValueError("工作锁必须使用单个文件名")
    root = Path(os.environ.get("TOUGUANG_DATA_DIR") or (Path(tempfile.gettempdir()) / "touguang-media-work"))
    root.mkdir(parents=True, exist_ok=True)
    # 保留锁文件，避免删除后不同进程锁到不同文件；异常退出由操作系统释放锁。
    with (root / name).open("a+b") as handle:
        os.set_inheritable(handle.fileno(), False)
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                        raise
                    time.sleep(0.05)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def media_work_slot():
    # 同线程嵌套不会重复锁同一个文件，其他线程仍串行。
    with _thread_slot:
        if getattr(_state, "active", False):
            yield
            return
        with file_work_slot("media-work.lock"):
            _state.active = True
            try:
                yield
            finally:
                _state.active = False
