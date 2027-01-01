import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / "scripts/task.py"
spec = importlib.util.spec_from_file_location("task", SCRIPT)
task = importlib.util.module_from_spec(spec)
spec.loader.exec_module(task)
import compat  # noqa: E402  (task.py acrescenta a pasta ao sys.path)

FAKE = """#!/usr/bin/env python3
import json, os, sys, time
sys.stdin.reconfigure(encoding="utf-8")
open("args.json", "w").write(json.dumps({"argv": sys.argv[1:], "prompt": sys.stdin.read()}))
mode = os.environ.get("FAKE", "done")
if mode == "hang": time.sleep(60)
if mode == "garbage": print("oops"); sys.exit(1)
if mode == "budget":
    print(json.dumps({"type":"result","subtype":"error_max_budget_usd","is_error":True,"total_cost_usd":0.5})); sys.exit(1)
print(json.dumps({"type":"result","subtype":"success","is_error":False,"total_cost_usd":0.25,
  "structured_output":{"status":mode,"summary":"feito","blocked_reason":"falta X" if mode=="blocked" else ""}}))
"""


class T(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        # No Windows, um executor órfão ainda pode estar usando a pasta.
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        fake = self.root / "claude.py"
        fake.write_text(FAKE)
        self.store = task.Store(self.root)
        self.env = {**os.environ, "DELEG_CLAUDE_BIN": str(fake),
                    "XDG_STATE_HOME": str(self.root / "state")}

    def cli(self, *args, fake="done", ok=True):
        r = subprocess.run([sys.executable, SCRIPT, "--project", self.root, *args],
                           env={**self.env, "FAKE": fake}, capture_output=True, encoding="utf-8")
        self.assertEqual(r.returncode == 0, ok, r.stderr)
        return json.loads(r.stdout) if ok else r.stderr

    def new(self, title, *deps):
        tid = self.cli("create", "--title", title, *(["--depends-on", *deps] if deps else []))["id"]
        p = self.store.readme(tid)
        p.write_text(p.read_text().replace(task.PLACEHOLDER, "x"))
        return tid

    def status(self, tid):
        return self.store.load(tid)["status"]

    def report(self):
        return (self.root / ".deleg/report.yml").read_text()

    def test_flow_and_dependencies(self):
        a = self.new('Olá: "mundo" # 1')
        b = self.new("B", "1")
        self.assertEqual(self.store.load(a)["title"], 'Olá: "mundo" # 1')
        self.assertEqual([t["id"] for t in self.cli("plan")["ready"]], [a])
        self.assertIn("aguarda", self.cli("exec", b, ok=False))
        self.assertEqual(self.cli("exec", "1")["task_status"], "review")
        self.assertEqual(self.cli("plan")["ready"], [])
        self.cli("set", a, "--status", "done", "--reason", "ok")
        self.assertEqual([t["id"] for t in self.cli("plan")["ready"]], [b])
        self.assertIn("done", self.cli("exec", a, ok=False))
        self.cli("exec", b)
        self.assertIn("feito", json.loads((self.root / "args.json").read_text())["prompt"])

    def test_find_project(self):
        home = self.root / "home"
        dev, plain = home / "dev", home / "plain/sub"
        repo = dev / "repo"
        for p in (repo / ".git", repo / "backend", repo / "app/src", repo / "nested", plain):
            p.mkdir(parents=True)
        (repo / "nested/.git").write_text("gitdir: x")  # worktree ou submódulo
        env = {**self.env, "HOME": str(home), "USERPROFILE": str(home)}

        def cli(cwd, *args):
            return subprocess.run([sys.executable, SCRIPT, *args], cwd=cwd, env=env,
                                  capture_output=True, encoding="utf-8")

        def root(cwd):
            code = "import sys; sys.path.insert(0, sys.argv[1]); import task; print(task.find_project())"
            r = subprocess.run([sys.executable, "-c", code, SCRIPT.parent], cwd=cwd, env=env,
                               capture_output=True, encoding="utf-8")
            self.assertEqual(r.returncode, 0, r.stderr)
            return Path(r.stdout.strip())

        (home / ".deleg").mkdir()
        (dev / ".deleg").mkdir()
        self.assertEqual(root(repo / "backend"), repo)
        self.assertEqual(root(repo / "nested"), repo / "nested")
        self.assertEqual(root(plain), plain)  # ignora o .deleg/ da home
        (repo / "app/.deleg").mkdir()
        self.assertEqual(root(repo / "app/src"), repo / "app")
        self.assertEqual(root(dev), dev)
        for bad in (home, Path("/")):
            r = cli(bad, "plan")
            self.assertEqual(r.returncode, 1)
            self.assertIn("não é um projeto", r.stderr)
        self.assertEqual(cli(repo / "backend", "plan").returncode, 0)
        self.assertFalse((repo / ".deleg").exists(), "consultar não cria a pasta")
        self.assertEqual(cli(repo / "backend", "create", "--title", "A").returncode, 0)
        self.assertTrue((repo / ".deleg/001-a/README.md").exists())

    def test_index_is_automatic_and_disposable(self):
        index = self.root / "state/deleg/projects.json"
        a = self.new("A")
        self.assertEqual(list(json.loads(index.read_text())), [str(self.root.resolve())])
        index.write_text("[quebrado")
        self.cli("exec", a)
        self.assertEqual(list(json.loads(index.read_text())), [str(self.root.resolve())])
        shutil.rmtree(self.root / "state")
        (self.root / "state").write_text("")  # índice impossível de gravar
        self.new("B")

    def test_gitignore_is_created_once(self):
        self.new("A")
        ignore = self.store.dir / ".gitignore"
        self.assertEqual(ignore.read_text(), "*\n")
        ignore.write_text("")
        self.new("B")
        self.assertEqual(ignore.read_text(), "")

    def test_costs_sum_including_failures(self):
        a = self.new("A")
        self.cli("exec", a, fake="budget")
        self.assertEqual(self.status(a), "failed")
        self.cli("exec", a)
        self.assertIn("cost_usd: 0.75", self.report())
        self.cli("set", a, "--status", "pending")
        self.cli("exec", a, fake="garbage")
        self.assertIn("  runs_with_unknown_cost: 1", self.report())

    def test_blocked(self):
        a = self.new("A")
        self.cli("exec", a, fake="blocked")
        self.assertIn("falta X", self.cli("exec", a, ok=False))
        self.cli("set", a, "--status", "pending")
        self.assertEqual(self.store.load(a)["blocked_reason"], "")

    def test_cycle_missing_invalid_placeholder(self):
        a = self.new("A")
        b = self.new("B", a)
        self.assertIn("ciclo", self.cli("set", a, "--depends-on", b, ok=False))
        self.store.update(a, depends_on=[b])
        c = self.new("C")
        self.store.update(c, depends_on=["999-x"])
        d = self.new("D")
        self.store.update(d, status="nada")
        e = self.cli("create", "--title", "E")["id"]
        p = self.cli("plan")
        self.assertEqual([w["cycle"] for w in p["waiting"]], [True, True, False])
        self.assertEqual(p["waiting"][2]["missing"], ["999-x"])
        self.assertEqual(set(p["invalid"]), {d, e})
        self.assertEqual(p["ready"], [])

    def test_front_matter(self):
        self.assertEqual(task.parse_value('["Bash(a, b)", c] # x'), ["Bash(a, b)", "c"])
        self.assertEqual(task.parse_value("d'água # nota"), "d'água")
        self.assertEqual(task.parse_value("# só comentário"), "")

    def test_model_and_budget_only_when_running(self):
        a = self.new("A")
        text = self.store.readme(a).read_text()
        self.assertNotIn("model:", text)
        self.assertNotIn("max_budget_usd:", text)
        self.assertEqual(self.cli("plan")["ready"], [{"id": a, "title": "A"}])
        self.assertEqual(task.build_report(self.store)["tasks"][0]["models"], [])
        # READMEs antigos ainda têm os campos: são ignorados.
        self.store.update(a, model="opus", max_budget_usd="")
        self.cli("exec", a)
        self.assertEqual(task.build_report(self.store)["tasks"][0]["models"], ["sonnet"])

    def test_allowed_tools_passed(self):
        a = self.new("A")
        self.store.update(a, allowed_tools=["Bash(npm test *)"])
        self.cli("exec", a)
        argv = json.loads((self.root / "args.json").read_text())["argv"]
        self.assertEqual(argv[-2:], ["--allowedTools", "Bash(npm test *)"])

    def start_hang(self, tid):
        p = subprocess.Popen([sys.executable, SCRIPT, "--project", self.root, "exec", tid],
                             env={**self.env, "FAKE": "hang"}, stdout=subprocess.DEVNULL,
                             **compat.new_group())
        end = time.time() + 10
        while not (self.root / "args.json").exists() and time.time() < end:
            time.sleep(0.05)
        return p

    def test_lock_and_sigterm(self):
        a, b = self.new("A"), self.new("B")
        p = self.start_hang(a)
        self.assertIn("em execução", self.cli("exec", b, ok=False))
        self.assertEqual(self.cli("plan")["running"], [a])
        p.send_signal(signal.CTRL_BREAK_EVENT if compat.WINDOWS else signal.SIGTERM)
        p.wait(15)
        self.assertEqual(self.status(a), "failed")

    def test_orphan_recovered(self):
        a = self.new("A")
        self.store.update(a, status="running")
        self.store.log.append({"task": a, "type": "run_start", "run": 1})
        self.assertEqual(self.cli("plan")["failed"], [a])
        self.assertIn("  runs_with_unknown_cost: 1", self.report())

    def test_removed_task(self):
        a = self.new("A")
        self.cli("exec", a)
        b, c = self.new("B", a), self.new("C")
        self.cli("set", a, "--status", "done")
        shutil.rmtree(self.store.dir / c)
        shutil.rmtree(self.store.dir / a)
        self.assertEqual([t["id"] for t in self.cli("plan")["ready"]], [b])
        report = task.build_report(self.store)["summary"]
        self.assertEqual((report["total"], report["cost_usd"], report["removed_tasks"],
                          report["removed_cost_usd"]), (1, 0.25, 2, 0.25))
        self.assertEqual(self.new("D")[:3], "004")  # o número da C não é reutilizado
        self.assertEqual(self.cli("exec", b)["task_status"], "review")
        self.assertIn("foram apagados", json.loads((self.root / "args.json").read_text())["prompt"])

    def test_removed_unfinished_does_not_satisfy(self):
        a = self.new("A")
        self.new("B", a)
        shutil.rmtree(self.store.dir / a)
        self.assertEqual(self.cli("plan")["waiting"][0]["missing"], [a])

    def test_task_folder_has_no_metrics(self):
        a = self.new("A")
        self.cli("exec", a)
        self.assertEqual([p.name for p in (self.store.dir / a).iterdir()], ["README.md"])


if __name__ == "__main__":
    unittest.main()
