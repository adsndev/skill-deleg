import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import compat  # noqa: E402
import orchestrate  # noqa: E402

HOLD = """import sys; sys.path.insert(0, sys.argv[1]); import compat
f = open(sys.argv[2], "a"); print(compat.try_lock(f), flush=True); sys.stdin.read()"""


class T(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_yaml_is_the_vendored_one(self):
        self.assertEqual(Path(orchestrate.yaml.__file__).parent, SCRIPTS / "_vendor/yaml")

    def test_lock_between_processes(self):
        path = self.root / "x"
        path.write_text("conteúdo", encoding="utf-8")
        p = subprocess.Popen([sys.executable, "-c", HOLD, str(SCRIPTS), str(path)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.assertEqual(p.stdout.readline().strip(), "True")
        with open(path, "a") as f:
            self.assertFalse(compat.try_lock(f))
            self.assertEqual(path.read_text(encoding="utf-8"), "conteúdo")  # a leitura segue livre
            p.communicate()
            self.assertTrue(compat.try_lock(f))

    def test_timeout_and_kill_group(self):
        pid = self.root / "pid"
        child = "import time; time.sleep(60)"
        code = (f"import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', {child!r}]); "
                f"open({str(pid)!r}, 'w').write(str(p.pid)); p.wait()")
        p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             **compat.new_group())
        with self.assertRaises(subprocess.TimeoutExpired):
            compat.communicate(p, "entrada", 2)
        begin = time.monotonic()
        compat.kill_group(p)
        p.communicate(timeout=10)  # só termina se o neto, que herdou a saída, também morreu
        self.assertLess(time.monotonic() - begin, 20)

    def test_claude_command(self):
        with mock.patch.dict(os.environ, {"DELEG_CLAUDE_BIN": "x.py"}):
            self.assertEqual(compat.claude_command(), [sys.executable, "x.py"])
        shim = self.root / "claude.cmd"
        with mock.patch.dict(os.environ, {"DELEG_CLAUDE_BIN": "claude"}), \
                mock.patch.object(compat, "WINDOWS", True), \
                mock.patch.object(compat.shutil, "which", return_value=str(shim)):
            with self.assertRaises(OSError):
                compat.claude_command()
            exe = self.root / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
            exe.parent.mkdir(parents=True)
            exe.touch()
            self.assertEqual(compat.claude_command(), [str(exe)])


if __name__ == "__main__":
    unittest.main()
