"""Diferenças entre sistemas (Linux, macOS e Windows): travas, sinais, processos e texto."""
import contextlib
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

WINDOWS = os.name == "nt"
if WINDOWS:
    import msvcrt
else:
    import fcntl

# No Windows a trava vale por trecho e impede a leitura dele: usa um byte muito além do conteúdo.
LOCK_AT = 0x7FFF0000


def try_lock(f):
    """Trava o arquivo sem esperar; False se outro processo já a tem. Fechar o arquivo a libera."""
    try:
        if WINDOWS:
            os.lseek(f.fileno(), LOCK_AT, os.SEEK_SET)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        return False
    return True


def unlock(f):
    if WINDOWS:
        os.lseek(f.fileno(), LOCK_AT, os.SEEK_SET)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(f, fcntl.LOCK_UN)


@contextlib.contextmanager
def locked(f):
    """Espera a trava do arquivo e a libera no fim, já com o conteúdo gravado."""
    if WINDOWS:
        while not try_lock(f):
            time.sleep(0.02)
    else:
        fcntl.flock(f, fcntl.LOCK_EX)
    try:
        yield f
    finally:
        try:
            f.flush()
        finally:
            unlock(f)


def replace(src, dst):
    """os.replace; no Windows, insiste enquanto outro processo lê o destino."""
    for _ in range(100 if WINDOWS else 0):
        try:
            return os.replace(src, dst)
        except PermissionError:
            time.sleep(0.02)
    os.replace(src, dst)


def stop_signals():
    names = ("SIGTERM", "SIGINT", "SIGHUP", "SIGBREAK")  # os dois últimos não existem em todos
    return [getattr(signal, n) for n in names if hasattr(signal, n)]


def new_group():
    """Opções do Popen para o processo não receber os sinais do terminal."""
    if WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def kill_group(proc):
    """Encerra o processo e os que ele iniciou."""
    if proc.poll() is not None:
        return
    if WINDOWS:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        return
    os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def communicate(proc, text, timeout=None):
    """proc.communicate; no Windows espera em fatias, senão um sinal só seria visto no fim."""
    if not WINDOWS:
        return proc.communicate(text, timeout=timeout)
    end = None if timeout is None else time.monotonic() + timeout
    result = []

    def work():
        try:
            result.append((proc.communicate(text), None))
        except Exception as e:
            result.append((None, e))
    threading.Thread(target=work, daemon=True).start()
    while not result:
        if end is not None and time.monotonic() >= end:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        time.sleep(0.05)
    out, error = result[0]
    if error:
        raise error
    return out


def claude_command():
    """Início da linha de comando do executor. DELEG_CLAUDE_BIN pode ser um script .py."""
    name = os.environ.get("DELEG_CLAUDE_BIN", "claude")
    if name.endswith(".py"):
        return [sys.executable, name]
    found = shutil.which(name) if WINDOWS else None
    if not found or Path(found).suffix.lower() not in (".cmd", ".bat"):
        return [found or name]
    # Um .cmd passaria os argumentos pelo cmd.exe, que altera aspas e %: chama o programa direto.
    package = Path(found).parent / "node_modules/@anthropic-ai/claude-code"
    if (package / "bin/claude.exe").is_file():
        return [str(package / "bin/claude.exe")]
    if (package / "cli.js").is_file():
        return [shutil.which("node") or "node", str(package / "cli.js")]
    raise OSError(f"{found} é um atalho .cmd; instale o Claude Code nativo ou aponte "
                  "DELEG_CLAUDE_BIN para o claude.exe")


def utf8_output():
    """No Windows a saída redirecionada não é UTF-8 por padrão."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
