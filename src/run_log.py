"""
Journal de chaque exécution : tout ce qui s'affiche dans le terminal
(stdout + stderr, tracebacks compris) est aussi écrit dans logs/<horodatage>_<mode>.log.

Le terminal VS Code ne garde que ~1000 lignes : sur un gros scan, le début
est perdu. Le fichier, lui, garde tout.
"""

import atexit
import sys
import threading
from pathlib import Path

from timeutil import local_now

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"


class _Tee:
    """Duplique les écritures vers le flux d'origine et vers le fichier de log."""

    def __init__(self, stream, log_file, lock):
        self._stream = stream
        self._log = log_file
        self._lock = lock

    def write(self, data):
        with self._lock:
            self._stream.write(data)
            try:
                self._log.write(data)
                self._log.flush()  # en cas de crash ou Ctrl+C, rien n'est perdu
            except ValueError:
                pass  # fichier déjà fermé (fin de process)
        return len(data)

    def flush(self):
        self._stream.flush()

    def isatty(self):
        return self._stream.isatty()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def start_run_log(mode: str = "scan") -> Path:
    """Active la copie stdout/stderr vers logs/AAAA-MM-JJ_HHMMSS_<mode>.log. Renvoie le chemin."""
    LOG_DIR.mkdir(exist_ok=True)
    path = LOG_DIR / f"{local_now():%Y-%m-%d_%H%M%S}_{mode}.log"
    log_file = open(path, "a", encoding="utf-8")
    log_file.write(f"# Commande : {' '.join(sys.argv)}\n\n")
    lock = threading.Lock()  # les 5 workers P2 écrivent en parallèle
    sys.stdout = _Tee(sys.stdout, log_file, lock)
    sys.stderr = _Tee(sys.stderr, log_file, lock)
    atexit.register(log_file.close)
    return path
