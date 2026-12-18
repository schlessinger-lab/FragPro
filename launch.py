"""Start FragPro: install its packages on first use, then open the app.

The Start_FragPro_* scripts run this file with the Python of the private
``.runtime`` environment, so the packages are installed there and nowhere else.
"""

import hashlib
import os
import socket
import subprocess
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
MODEL_FILES = ("encoder.onnx", "classifier.onnx", "feature_schema.json")


def install_requirements():
    """Install the pinned packages unless this environment already has them.

    A hash of requirements.txt is stored in the environment after a successful
    install, so pip only runs again when that file changes.
    """
    requirements = APP_DIR / "requirements.txt"
    signature = hashlib.sha256(requirements.read_bytes()).hexdigest()
    marker = Path(sys.prefix) / "fragpro_requirements.sha256"
    if marker.exists() and marker.read_text(encoding="utf-8") == signature:
        return
    print(
        "Installing FragPro's packages. "
        "This first setup requires internet and may take several minutes.",
        flush=True,
    )
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "-r", str(requirements)], check=True
    )
    marker.write_text(signature, encoding="utf-8")


def free_port():
    """Ask the operating system for an unused local port."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def main():
    model = APP_DIR / "model"
    missing = [name for name in MODEL_FILES if not (model / name).is_file()]
    if missing:
        print("The model folder is missing: " + ", ".join(missing), flush=True)
        print(
            "Ask the person who supplied this download to add their exported model files."
        )
        return 1

    install_requirements()

    environment = dict(
        os.environ,
        FRAGPRO_MODEL_DIR=str(model),
        FRAGPRO_REVIEW_DIR=str(APP_DIR / "reviews"),
    )
    command = [sys.executable, "-m", "marimo", "run", str(APP_DIR / "app.py")]
    command += ["--host", "127.0.0.1", "--port", str(free_port())]
    print(
        "Opening FragPro in your browser. Keep this window open while reviewing.",
        flush=True,
    )
    return subprocess.call(command, cwd=APP_DIR, env=environment)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("FragPro closed. Saved reviews are kept in the reviews folder.")
    except Exception as error:
        print(f"FragPro could not start: {error}", file=sys.stderr)
        sys.exit(1)
