"""Private monitor storage. Stage in the target directory for atomic rename."""
import json
import os
from pathlib import Path
import stat
import tempfile


def save_bytes(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(target.name)
    try:
        with target:
            target.write(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def save_json(path, data):
    save_bytes(path, json.dumps(data, ensure_ascii=False).encode("utf-8"))


def append_check(path, line):
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as log:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("判定履歴の保存先を確認してください。")
        print(line, file=log)


def read_photo(output, path, *, limit=8 * 1024 * 1024):
    """Open only a regular file in the output directory or its real archive."""
    if path.parent not in (output, output / "anomalies"):
        raise FileNotFoundError
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(fd, "rb") as image:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
                raise FileNotFoundError
            data = image.read(limit + 1)
            if len(data) != info.st_size:
                raise FileNotFoundError
            return data
    finally:
        os.close(directory)
