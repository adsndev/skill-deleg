import os
import shutil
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
        self.root = Path(tempfile.mkdtemp()).resolve()
        # No Windows, um executor órfão ainda pode estar usando a pasta.
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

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
        beat = self.root / "beat"
        child = f"import time\nwhile True: open({str(beat)!r}, 'a').write('x'); time.sleep(0.05)"
        code = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
        p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             **compat.new_group())
        with self.assertRaises(subprocess.TimeoutExpired):
            compat.communicate(p, "entrada", 3)
        compat.kill_group(p)
        self.assertIsNotNone(p.poll())
        size = beat.stat().st_size
        self.assertGreater(size, 0)
        time.sleep(0.5)
        self.assertEqual(beat.stat().st_size, size, "o processo neto continua vivo")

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
