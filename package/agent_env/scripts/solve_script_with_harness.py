"""Standard organizer entrypoint for the offline R2 release."""
import sys
import time
from pathlib import Path
if __name__=="__main__":
    started=time.monotonic()
    root=Path(__file__).resolve().parents[2]
    sys.path.insert(0,str(root))
    from m6_release.runner import cli
    raise SystemExit(cli(root,started))
