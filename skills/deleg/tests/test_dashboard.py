import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import compat  # noqa: E402
import dashboard  # noqa: E402
import orchestrate  # noqa: E402
import task  # noqa: E402


LINUX = sys.platform.startswith("linux")


class T(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        # No Windows, um executor órfão ainda pode estar usando a pasta.
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")})
        env.start()
        self.addCleanup(env.stop)
        self.store = task.Store(self.root)
        self.server = dashboard.make_server(self.store, 0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def get(self, path, host=None):
        url = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
        req = urllib.request.Request(url, headers={"Host": host} if host else {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode()

    def state(self):
        code, body = self.get("/api/state")
        self.assertEqual(code, 200, body)
        return json.loads(body)

    def new(self, tid, status="pending", body="x", run=None, **fields):
        meta = {"title": tid, **fields}
        d = self.store.dir / tid
        d.mkdir(parents=True)
        head = "\n".join(f"{k}: {task.dump(v)}" for k, v in meta.items())
        (d / "README.md").write_text(f"---\nstatus: {status}\n{head}\n---\n{body}\n")
        if run is not None:
            self.store.log.append({"task": tid, "type": "run_start", "run": 1})
            if run.get("status") != "running":
                self.store.log.append({"task": tid, "type": "run_end", "run": 1, **run})

    def snapshot(self):
        return {str(p): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in [self.root, *self.root.rglob("*")]}

    def populate(self):
        run = {"status": "done", "cost_usd": 0.25, "duration_s": 3}
        self.new("001-done", "done", run=run)
        self.new("002-ready", depends_on=["001-done"])
        self.new("003-wait", depends_on=["002-ready"])
        self.new("004-review", "review", "## Resultado\n\nfeito", run=run)
        self.new("005-failed", "failed", "## Resultado\n\nfeito\n\n**Conferência (failed):** faltou X",
                 run={"status": "failed", "cost_usd": None, "error": "sem saída"})
        self.new("006-blocked", "blocked", blocked_reason="falta senha")
        self.new("007-bad", "nada")
        self.new("008-todo", body=task.PLACEHOLDER)
        self.new("009-missing", depends_on=["999-x"])
        self.new("010-running", "running", run={"status": "running", "started_at": task.now()})

    def test_no_task_dir(self):
        s = self.state()
        self.assertEqual((s["tasks"], s["invalid"], s["summary"]["total"]), ([], [], 0))
        self.assertFalse(self.store.dir.exists())

    def test_all_statuses(self):
        self.populate()
        s = self.state()
        t = {x["task_id"][:3]: x for x in s["tasks"]}
        self.assertEqual({k: v["column"] for k, v in t.items()}, {
            "001": "done", "002": "todo", "003": "todo", "004": "doing", "005": "doing",
            "006": "doing", "008": "todo", "009": "todo", "010": "doing"})
        self.assertEqual([k for k, v in t.items() if not v["attention"]], ["001", "002", "003"])
        self.assertEqual(t["005"]["attention"], "Conferência (failed): faltou X")
        self.assertEqual(t["006"]["attention"], "falta senha")
        self.assertEqual([x["task_id"] for x in s["invalid"]], ["007-bad"])
        self.assertEqual(s["summary"]["cost_usd"], 0.5)
        self.assertEqual(s["summary"]["runs_with_unknown_cost"], 1)

    @unittest.skipUnless(LINUX, "só o Linux tem /proc/locks")
    def test_orphan_depends_on_lock(self):
        self.new("001-a", "running", run={"status": "running", "started_at": task.now()})
        self.assertTrue(self.state()["tasks"][0]["orphan"])
        with self.store.lock() as f:
            self.assertFalse(self.state()["tasks"][0]["orphan"])
            compat.unlock(f)
        self.assertTrue(self.state()["tasks"][0]["orphan"])
        self.assertIsNone(dashboard.lock_held(self.store, "/nao/existe"))

    def test_never_writes(self):
        self.populate()
        before = self.snapshot()
        self.get("/")
        self.state()
        self.assertEqual(self.get("/api/metrics")[0], 200)
        for tid in self.store.ids():
            self.assertEqual(self.get(f"/api/tasks/{tid}" + self.of(self.store))[0], 200)
        self.assertEqual(self.snapshot(), before)

    def test_running_agent(self):
        self.new("001-a", "running", run={"status": "running"})
        with self.store.lock():
            row = self.state()["tasks"][0]
        self.assertEqual(row["column"], "doing")
        self.assertEqual(set(row["agent"]), {"phase", "model", "max_budget_usd"})
        self.assertTrue(row["started_at"])

    def test_metrics_without_data(self):
        m = json.loads(self.get("/api/metrics")[1])
        self.assertEqual(m["cells"], [])

    def test_detail_and_unknown_paths(self):
        self.populate()
        d = json.loads(self.get("/api/tasks/005-failed" + self.of(self.store))[1])
        self.assertEqual(d["runs"][0]["error"], "sem saída")
        self.assertIn("status inválido", json.loads(self.get("/api/tasks/007-bad" + self.of(self.store))[1])["error"])
        (self.root / "README.md").write_text("segredo")
        for path in ("/api/tasks/..", "/api/tasks/%2e%2e", "/api/tasks/", "/api/tasks/x", "/x"):
            self.assertEqual(self.get(path + self.of(self.store))[0], 404, path)

    def test_host_and_binding(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertEqual(self.get("/api/state", host="evil.example")[0], 403)
        self.assertEqual(self.get("/")[0], 200)

    def run_open(self, project, port):
        """Roda a CLI com um navegador falso; devolve (processo, URL aberta)."""
        log = self.root / "opened"
        log.unlink(missing_ok=True)
        fake = self.root / "browser.py"
        fake.write_text("import os, sys\n"
                        f"open({str(log) + '.tmp'!r}, 'w').write(sys.argv[1])\n"
                        f"os.replace({str(log) + '.tmp'!r}, {str(log)!r})\n")
        browser = f'"{Path(sys.executable).as_posix()}" "{fake.as_posix()}" %s'
        p = subprocess.Popen([sys.executable, dashboard.__file__, "--project", project,
                              "--port", str(port), "--open"], stdout=subprocess.PIPE, encoding="utf-8",
                             env={**os.environ, "BROWSER": browser})
        self.addCleanup(p.communicate)
        self.addCleanup(p.kill)
        end = time.time() + 10
        while not log.exists() and time.time() < end:
            time.sleep(0.05)
        return p, log.read_text().strip()

    def other(self, name="outro"):
        store = task.Store(self.root / name)
        (store.dir / "001-b").mkdir(parents=True)
        (store.dir / "001-b/README.md").write_text("---\ntitle: B\nstatus: pending\n---\nx\n")
        return store

    def paths(self):
        return [p["path"] for p in json.loads(self.get("/api/projects")[1])["projects"]]

    def of(self, store):
        return "?project=" + quote(str(store.project))

    def test_only_indexed_projects_are_served(self):
        self.new("001-a")
        other = self.other()
        self.assertEqual(self.get("/api/state" + self.of(other))[0], 404)
        task.register(other)
        self.assertEqual(self.paths(), [str(other.project), str(self.store.project)])
        s = json.loads(self.get("/api/state" + self.of(other))[1])
        self.assertEqual([(t["project"], t["title"]) for t in s["tasks"]], [(str(other.project), "B")])
        self.assertEqual(self.get("/api/tasks/001-b")[0], 404)  # o id sozinho é ambíguo
        self.assertEqual(self.get("/api/tasks/001-b" + self.of(self.store))[0], 404)
        self.assertEqual(self.get("/api/tasks/001-b" + self.of(other))[0], 200)
        shutil.rmtree(other.dir)
        self.assertEqual(self.get("/api/state" + self.of(other))[0], 404)
        self.assertEqual(self.paths(), [str(self.store.project)])

    def test_projects_are_listed_alphabetically(self):
        for name in ("beta", "zeta", "Árvore", "Casa"):
            task.register(self.other(name))
        names = [p["name"] for p in json.loads(self.get("/api/projects")[1])["projects"]]
        self.assertEqual(names, ["Árvore", "beta", "Casa", "zeta"])

    def test_selector_has_no_all_projects_option(self):
        self.assertNotIn("Todos os projetos", self.get("/")[1])

    def test_all_projects_are_summed(self):
        other = self.other()
        task.register(other)
        self.new("001-b")  # mesmo id nos dois projetos
        for store, cost in ((self.store, 0.25), (other, 0.5)):
            store.log.append(
                {"task": "001-b", "type": "run_start", "run": 1, "flow": 1, "phase": "code"},
                {"task": "001-b", "type": "start", "flow": 1, "playbook": "p", "phases": ["code"]},
                {"task": "001-b", "type": "run_end", "run": 1, "status": "done", "cost_usd": cost})
        s = self.state()
        self.assertEqual((s["summary"]["total"], s["summary"]["pending"], s["summary"]["cost_usd"]),
                         (2, 2, 0.75))
        both = {str(self.store.project), str(other.project)}
        self.assertEqual({t["project"] for t in s["tasks"]}, both)
        m = json.loads(self.get("/api/metrics")[1])
        self.assertEqual(len(m["cells"]), 1)
        self.assertEqual((m["cells"][0]["cost_usd"], len(m["cells"][0]["tasks"])), (0.75, 2))
        self.assertEqual(set(m["cells"][0]["tasks"]), {f"{p}/001-b" for p in both})
        m = json.loads(self.get("/api/metrics" + self.of(other))[1])
        self.assertEqual((m["cells"][0]["cost_usd"], len(m["cells"][0]["tasks"])), (0.5, 1))

    def flows(self, query=""):
        code, body = self.get("/api/flows" + query)
        self.assertEqual(code, 200, body)
        return json.loads(body)["groups"]

    def start_flow(self, store, tid, playbook):
        flow = orchestrate.Flow.start(
            store, tid, orchestrate.load_config(store)["playbooks"][playbook])
        flow.go("next")
        flow.go("code", "failed")
        flow.save()

    def test_flow_diagram(self):
        self.new("001-a")
        task.register(self.store)
        before = self.snapshot()
        group, = self.flows()  # sem execuções, a configuração já aparece
        self.assertEqual(self.snapshot(), before)
        self.assertIsNone(group["error"])
        self.assertEqual(group["passages"]["starts"], [])
        book = next(p for p in group["playbooks"] if p["id"] == "code-build")
        self.assertEqual([{x["outcome"]: x["to"] for x in p["links"]} for p in book["phases"]],
                         [{"done": "build", "failed": "pause", "needs_input": "pause"},
                          {"done": "end", "failed": "code", "needs_input": "pause"}])
        self.start_flow(self.store, "001-a", "code-build")
        moves = [(m["from"], m["to"], m["count"]) for m in self.flows()[0]["passages"]["moves"]]
        self.assertEqual(moves, [("code", "build", 1), ("build", "code", 1)])
        flow = json.loads(self.get("/api/tasks/001-a" + self.of(self.store))[1])["flow"]
        self.assertEqual(flow["diagram"], book)
        self.assertEqual([m["to"] for m in flow["passages"]["moves"]], ["build", "code"])

    def test_flows_are_grouped_by_config(self):
        self.new("001-a")
        task.register(self.store)
        other = self.other()
        task.register(other)
        self.assertEqual([len(g["projects"]) for g in self.flows()], [2])
        own = other.project / orchestrate.CONFIG
        text = orchestrate.DEFAULT_CONFIG.read_text(encoding="utf-8")
        own.write_text(text, encoding="utf-8")
        self.start_flow(self.store, "001-a", "code-build")
        groups = {g["path"]: g for g in self.flows()}
        self.assertEqual(groups[str(own)]["projects"], [str(other.project)])
        self.assertEqual(groups[str(own)]["passages"]["moves"], [])
        self.assertEqual(len(groups[str(orchestrate.DEFAULT_CONFIG)]["passages"]["moves"]), 2)
        own.write_text("version: 1\n", encoding="utf-8")  # a edição invalida o cache
        group, = self.flows(self.of(other))
        self.assertIn("falta", group["error"])
        self.assertEqual(group["playbooks"], [])

    def test_open_reuses_server_for_any_project(self):
        port, other = self.server.server_address[1], self.other("outro projeto")
        empty = self.root / "vazio"
        empty.mkdir()
        for project in (other.project, empty):
            p, url = self.run_open(project, port)
            self.assertEqual((url, p.wait(5)), (f"http://127.0.0.1:{port}", 0))
        self.assertEqual(self.paths(), [str(other.project)])
        self.assertFalse((empty / ".deleg").exists())

    def test_open_uses_free_port_if_taken_by_another_program(self):
        class Alien(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_error(404)

            def log_message(self, *_args):
                pass

        alien = ThreadingHTTPServer(("127.0.0.1", 0), Alien)
        self.addCleanup(alien.server_close)
        self.addCleanup(alien.shutdown)
        threading.Thread(target=alien.serve_forever, daemon=True).start()
        port, other = alien.server_address[1], self.other()
        p, url = self.run_open(other.project, port)
        self.assertNotEqual(url, f"http://127.0.0.1:{port}")
        with urllib.request.urlopen(url + "/api/projects", timeout=5) as r:
            self.assertEqual([x["path"] for x in json.load(r)["projects"]], [str(other.project)])
        self.assertIsNone(p.poll())

    def test_outside_a_project_shows_the_indexed_ones(self):
        server = dashboard.make_server(None, 0)
        self.addCleanup(server.server_close)
        self.assertEqual(server.pick(), [])
        self.assertEqual(dashboard.merge_states([])["summary"]["total"], 0)
        other = self.other()
        task.register(other)
        self.assertEqual([s.project for s in server.pick()], [other.project])


if __name__ == "__main__":
    unittest.main()
