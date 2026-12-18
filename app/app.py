"""Entrypoint preserving `python app/app.py` (starter, Dockerfile, and judge runner compatibility)."""
import os
import sys

# Ensure repository root is importable when executed as `python app/app.py`
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from app.config import PORT
from app.main import app  # noqa: F401, E402

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)
