import os
import sys
import threading

# A windowed (no console) exe has no stdout/stderr, and Flask/werkzeug crash if they are None.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

from backend import app  # noqa: E402
import webview  # noqa: E402


def get_file_path(filename):
    if hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, filename)
    return os.path.join(os.path.abspath("."), filename)


def run_flask():
    app.run(port=5000, debug=False, use_reloader=False)


if __name__ == "__main__":
    t = threading.Thread(target=run_flask, daemon=True)
    t.start()

    html_path = get_file_path("index.html")
    webview.create_window(
        "QuickView - Service & Network Monitor",
        f"file://{html_path}",
        width=950,
        height=750,
    )
    webview.start()
