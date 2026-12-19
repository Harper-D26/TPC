import contextlib
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

FIELDS = ("uid", "nature_language", "days", "people_number", "start_city", "target_city")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def signature(value):
    return hashlib.sha256(encode(value)).hexdigest()


def atomic(path, data, staging=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.parent if staging is None else staging
    staging.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", dir=staging)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


def write(path, value):
    atomic(path, encode(value) + b"\n")


@contextlib.contextmanager
def exclusive(path):
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def identifier(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", value):
        raise ValueError("Invalid split or method identifier")
    return value


def queries(root, split):
    split = identifier(split)
    ids = (root / "chinatravel/evaluation/default_splits" / (split + ".txt")).read_text("utf-8-sig").splitlines()
    ids = [u.strip() for u in ids if u.strip()]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("Empty split or duplicate UID")
    data = root / "chinatravel/data/en"
    rows = []
    for uid in ids:
        identifier(uid)
        # Organizers stage the English split under its name, sometimes with an _EN suffix.
        choices = [data / name / (uid + ".json") for name in dict.fromkeys((split, split + "_EN"))]
        files = [p for p in choices if p.is_file()]
        if not files:
            files = sorted(data.glob("*/" + uid + ".json"))
        if len(files) != 1 or not files[0].resolve().is_relative_to(data.resolve()):
            raise ValueError(f"Missing or ambiguous visible input for {uid}")
        source = read(files[0])
        q = {key: source[key] for key in FIELDS}
        if q["uid"] != uid or not isinstance(q["nature_language"], str):
            raise ValueError("Invalid visible query metadata")
        rows.append(q)
    return rows
