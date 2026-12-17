"""宿主指定的本地 JSON 文件，限制大小，拒绝文件重定向及读取期间替换。"""

import os
import stat
from pathlib import Path


def read_snapshot(path: Path, max_bytes: int) -> bytes:
    if path.resolve() != path.absolute():
        raise OSError("快照路径不能经过链接")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > max_bytes:
        raise OSError("快照文件不可用")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(info, opened) or opened.st_nlink != 1:
            raise OSError("快照文件已更换")
        raw = stream.read(info.st_size + 1)
        if len(raw) != info.st_size:
            raise OSError("读取期间快照文件已更改")
    return raw
