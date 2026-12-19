import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .io_utils import exclusive, read, signature


def dependencies(root):
    if sys.platform != "linux" or sys.version_info[:2] != (3, 12):
        raise RuntimeError("This release requires Linux x86_64 CPython 3.12")
    lock = read(root / "wheel-lock.json")
    key = signature(lock)
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "tpc-e03" / "packages"
    target = base / key
    with exclusive(base / "install.lock"):
        if not (target / ".ready").is_file():
            wheels = []
            for row in lock:
                wheel = root / "wheels" / row["file"]
                with wheel.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if digest != row["sha256"]:
                    raise ValueError(f"Wheel digest mismatch for {wheel.name}")
                wheels.append(str(wheel))
            with tempfile.TemporaryDirectory(dir=base) as tmp:
                dest = Path(tmp) / "site"
                subprocess.run([sys.executable, "-m", "pip", "--isolated", "--disable-pip-version-check",
                                "install", "--no-index", "--no-deps", "--no-compile", "--target", str(dest),
                                *wheels], check=True)
                (dest / ".ready").write_text(key, encoding="ascii")
                dest.rename(target)
    sys.path.insert(0, str(target))
    return target
