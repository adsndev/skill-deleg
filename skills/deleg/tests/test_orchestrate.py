import copy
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

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import compat  # noqa: E402
import dashboard  # noqa: E402
import orchestrate  # noqa: E402
import task  # noqa: E402
import yaml  # noqa: E402  (o embutido: orchestrate.py acrescenta _vendor ao sys.path)

# Cada chamada consome um item de script.json e acrescenta uma linha a calls.jsonl.
FAKE = """#!/usr/bin/env python3
import json, sys, time
sys.stdin.reconfigure(encoding="utf-8")
prompt = sys.stdin.read()
argv = sys.argv[1:]
steps = json.load(open("script.json"))
step = steps.pop(0) if steps else "SEM ROTEIRO"
json.dump(steps, open("script.json", "w"))
open("calls.jsonl", "a").write(json.dumps({"argv": argv, "prompt": prompt}) + "\\n")
if step == "hang": time.sleep(60)
if step == "garbage": print("oops"); sys.exit(1)
if step == "budget":
    print(json.dumps({"type": "result", "subtype": "error_max_budget_usd", "is_error": True, "total_cost_usd": 0.5})); sys.exit(1)
schema = json.loads(argv[argv.index("--json-schema") + 1])
out = {k: k + " de teste" for k in schema["properties"]}
out["question"] = ""
if isinstance(step, dict): out.update(step)
elif "rule" in schema["properties"]: out["rule"] = step
else: out["outcome"] = step
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "total_cost_usd": 0.25, "structured_output": out,
                  "modelUsage": {"m": {"inputTokens": 10, "outputTokens": 5}}}))
"""

CONFIG = {
    "version": 1,
    "router": {"tier": "cheap"},
    "orchestration": [{"when": "É pequena", "playbook": "small"},
                      {"when": "Qualquer outra", "playbook": "full"}],
    "tiers": {"cheap": {"model": "haiku", "max_budget_usd": 0.5},
              "standard": {"model": "sonnet", "max_budget_usd": 2}},
    "defaults": {"tier": "standard", "max_visits": 2, "max_retries": 1, "outcomes": {
        "done": {"goto": "next", "when": "Concluída"},
        "failed": {"goto": "pause", "when": "Falhou"}}},
    "phases": {
        "code": {"readOnly": False, "instructions": "Implemente.",
                 "returns": {"changes": "O que mudou"}},
        "test": {"tier": "cheap", "instructions": "Teste.", "allowed_tools": ["Bash(make *)"],
                 "outcomes": {"failed": {"goto": "code", "when": "Quebrou"},
                              "skip": {"goto": "end", "when": "Nada a testar"}}},
    },
    "playbooks": {
        "small": {"max_cost_usd": 3, "phases": ["code"]},
        "full": {"max_cost_usd": 5, "phases": ["code", "test", {
            "id": "review", "uses": "test", "instructions": "Revise.", "approval": True}]},
    },
}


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
        self.config = copy.deepcopy(CONFIG)
        self.write_config()

    def write_config(self):
        (self.root / "orchestration.yaml").write_text(yaml.safe_dump(self.config, sort_keys=False))

    def cli(self, *args, ok=True, script="orchestrate.py"):
        r = subprocess.run([sys.executable, SCRIPTS / script, "--project", self.root, *args],
                           env=self.env, capture_output=True, encoding="utf-8")
        self.assertEqual(r.returncode == 0, ok, r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        return json.loads(r.stdout) if ok else r.stderr

    def script(self, *steps):
        (self.root / "script.json").write_text(json.dumps(steps))

    def calls(self):
        p = self.root / "calls.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def new(self, playbook=None, *deps):
        tid = self.cli("create", "--title", "Tarefa", "--depends-on", *deps, script="task.py")["id"]
        p = self.store.readme(tid)
        p.write_text(p.read_text().replace(task.PLACEHOLDER, "pedido"))
        if playbook:
            self.cli("route", tid, "--playbook", playbook)
        return tid

    def run_steps(self, tid, *steps, cmd=("exec",)):
        self.script(*steps)
        out = self.cli(cmd[0], tid, *cmd[1:])
        self.assertEqual(json.loads((self.root / "script.json").read_text()), [], "sobrou roteiro")
        return out

    def path(self, out):
        return [f"{h['phase']}:{h['outcome']}" for h in out["history"]]

    # ---------- configuração ----------

    def test_default_config_is_valid_and_project_overrides_it(self):
        own = self.root / "orchestration.yaml"
        self.assertEqual(self.cli("check")["config"], str(own.resolve()))
        own.unlink()
        out = self.cli("check")
        self.assertEqual(out["config"], str(orchestrate.DEFAULT_CONFIG))
        self.assertIn("code-build", out["playbooks"])

    def test_merge(self):
        review = orchestrate.load_config(self.store)["playbooks"]["full"]["phases"][2]
        self.assertEqual((review["model"], review["instructions"], review["approval"],
                          review["readOnly"], review["max_visits"]),
                         ("haiku", "Revise.", True, True, 2))
        self.assertEqual(set(review["outcomes"]), {"done", "failed", "skip"})
        self.assertEqual(review["outcomes"]["failed"]["goto"], "code")

    def test_invalid_configs(self):
        def put(*path_and_value):
            *path, last, value = path_and_value
            node = self.config
            for k in path:
                node = node[k]
            node[last] = value
        code = ("phases", "code")
        cases = [
            (("extra", 1), "chave desconhecida 'extra'"),
            ((*code, "instrutions", "x"), "phases.code: chave desconhecida"),
            (("version", 2), "versão não suportada"),
            (("orchestration", []), "orchestration: deve ser uma lista não vazia"),
            (("orchestration", 0, {"playbook": "small"}), "orchestration[1]: falta 'when'"),
            (("orchestration", 0, {"when": "x"}), "orchestration[1]: falta 'playbook'"),
            (("orchestration", 1, "playbook", "nada"), "playbook inexistente: 'nada'"),
            (("router", "tier", "nada"), "router.tier: tier inexistente"),
            ((*code, "tier", "nada"), "phases.code.tier: tier inexistente"),
            (("playbooks", "full", "phases", 2, "uses", "nada"), "fase inexistente: 'nada'"),
            (("playbooks", "full", "phases", 0, "nada"), "fase inexistente: 'nada'"),
            (("playbooks", "small", "phases", ["test"]), "test.outcomes.failed.goto: destino inexistente"),
            (("playbooks", "small", "phases", ["code", "code"]), "fase repetida"),
            (("playbooks", "small", "phases", []), "lista não vazia"),
            (("phases", "route", {"instructions": "x"}), "'route' é reservado"),
            (("playbooks", "small", "phases", [{"id": "user", "uses": "code"}]), "'user' é reservado"),
            (("phases", "a/b", {"instructions": "x"}), "id inválido 'a/b'"),
            (("phases", "x", {}), "phases.x: falta 'instructions'"),
            (("playbooks", "small", "phases", [{"id": "x"}]), "falta 'instructions'"),
            ((*code, "returns", {"summary": "x"}), "'summary' já é devolvido"),
            ((*code, "max_visits", 0), "max_visits: deve ser um número inteiro positivo"),
            ((*code, "max_retries", -1), "max_retries: deve ser"),
            ((*code, "timeout_min", True), "timeout_min: deve ser"),
            ((*code, "readOnly", "sim"), "readOnly: deve ser true ou false"),
            (("playbooks", "small", "max_cost_usd", 0), "max_cost_usd: deve ser"),
            (("tiers", "cheap", "max_budget_usd", -1), "max_budget_usd: deve ser"),
        ]
        for change, message in cases:
            with self.subTest(change=change):
                self.config = copy.deepcopy(CONFIG)
                put(*change)
                self.write_config()
                with self.assertRaises(task.TaskError) as e:
                    orchestrate.load_config(self.store)
                self.assertIn(message, str(e.exception))

    def test_retries_zero_duplicate_key_and_syntax(self):
        self.config["phases"]["code"]["max_retries"] = 0
        self.write_config()
        orchestrate.load_config(self.store)
        path = self.root / "orchestration.yaml"
        path.write_text(path.read_text() + "version: 1\n")
        self.assertIn("chave repetida: version", self.cli("check", ok=False))
        path.write_text("a: [")
        self.assertIn("orchestration.yaml", self.cli("check", ok=False))

    # ---------- roteamento ----------

    def test_route_then_run(self):
        a = self.new()
        out = self.run_steps(a, "1", "done")
        self.assertEqual((out["playbook"], out["route"]["when"], out["task_status"], out["cost_usd"]),
                         ("small", "É pequena", "review", 0.5))
        route, code = self.calls()
        self.assertEqual(route["argv"][route["argv"].index("--tools") + 1], "")
        self.assertEqual(route["argv"][route["argv"].index("--model") + 1], "haiku")
        self.assertIn("1. É pequena\n2. Qualquer outra", route["prompt"])
        self.assertNotIn("small", route["prompt"])
        self.assertEqual(sorted(p.name for p in (self.store.dir / a / "phases").iterdir()), ["02-code.md"])
        self.assertEqual(task.build_report(self.store)["tasks"][0]["cost_usd"], 0.5)

    def test_route_only_and_override(self):
        a = self.new()
        self.assertEqual(self.run_steps(a, "2", cmd=("route",))["playbook"], "full")
        self.assertEqual(self.store.load(a)["status"], "pending")
        self.assertIn("inexistente", self.cli("route", a, "--playbook", "nada", ok=False))
        self.cli("route", a, "--playbook", "small")
        self.assertEqual(self.run_steps(a, "done")["cost_usd"], 0.5)  # inclui o roteamento
        self.assertIn("já iniciou", self.cli("route", a, ok=False))

    def test_single_rule_skips_model(self):
        self.config["orchestration"] = [{"when": "Sempre", "playbook": "small"}]
        self.write_config()
        self.assertEqual(self.run_steps(self.new(), "done")["playbook"], "small")

    def test_router_failure_keeps_pending(self):
        a = self.new()
        self.script("garbage", "9")  # a segunda resposta cita uma regra que não existe
        self.assertIn("--playbook", self.cli("exec", a, ok=False))
        self.assertEqual((self.store.load(a)["status"], len(self.calls())), ("pending", 2))
        self.assertEqual(self.run_steps(a, "garbage", "1", "done")["task_status"], "review")

    def test_does_not_route_what_cannot_run(self):
        a = self.new()
        b = self.new(None, a)
        self.assertIn("aguarda", self.cli("exec", b, ok=False))
        c = self.cli("create", "--title", "C", script="task.py")["id"]
        self.assertIn("preencher", self.cli("exec", c, ok=False))
        self.assertEqual(self.calls(), [])

    def test_without_project_config_uses_default(self):
        a = self.new()
        (self.root / "orchestration.yaml").unlink()
        self.assertEqual(self.run_steps(a, "1", "done")["playbook"], "single")

    def test_project_without_tasks_is_left_untouched(self):
        for args in (("route", "1"), ("exec", "1"), ("resume", "1")):
            self.cli(*args, ok=False)
        self.assertFalse(self.store.dir.exists())

    # ---------- fases ----------

    def test_forward_back_and_approval(self):
        a = self.new("full")
        out = self.run_steps(a, "done", {"outcome": "failed", "summary": "teste X quebrou"},
                             "done", "done", "done")
        self.assertEqual(self.path(out), ["code:done", "test:failed", "code:done", "test:done", "review:done"])
        self.assertEqual((out["task_status"], out["pause"]["kind"]), ("blocked", "approval"))
        calls = self.calls()
        self.assertIn("teste X quebrou", calls[2]["prompt"])
        self.assertIn("já foi executada antes neste flow", calls[2]["prompt"])
        self.assertNotIn("já foi executada antes neste flow", calls[1]["prompt"])
        self.assertIn("changes de teste", calls[1]["prompt"])
        self.assertIn("aguarda aprovação", self.cli("resume", a, "--answer", "ok", ok=False))
        out = self.cli("resume", a, "--approve")
        self.assertEqual((out["task_status"], out["flow_status"]), ("review", "finished"))
        self.assertEqual(len(self.calls()), 5)
        self.assertIn("**code** (done)", self.store.load(a)["body"])

    def test_permissions_and_limits_per_phase(self):
        a = self.new("full")
        self.store.update(a, allowed_tools=["Bash(ls)"])
        self.run_steps(a, "done", "skip")
        code, test = (c["argv"] for c in self.calls())
        self.assertNotIn("--disallowedTools", code)
        self.assertEqual(code[code.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(code[-2:], ["--allowedTools", "Bash(ls)"])
        i = test.index("--disallowedTools")
        self.assertEqual(test[i:], ["--disallowedTools", "Edit", "Write", "NotebookEdit",
                                    "--allowedTools", "Bash(ls)", "Bash(make *)"])
        self.assertEqual(test[test.index("--permission-mode") + 1], "default")
        self.assertEqual(test[test.index("--max-budget-usd") + 1], "0.5")

    def test_skip_to_end(self):
        out = self.run_steps(self.new("full"), "done", "skip")
        self.assertEqual(out["flow_status"], "finished")

    def test_retry_then_pause(self):
        a = self.new("small")
        self.assertEqual(self.run_steps(a, "garbage", "done")["task_status"], "review")
        b = self.new("small")
        out = self.run_steps(b, "garbage", "nada")
        self.assertEqual((out["pause"]["kind"], out["runs_with_unknown_cost"]), ("error", 1))
        self.assertIn("resume", self.cli("set", b, "--status", "pending", script="task.py", ok=False))
        self.assertIn("orchestrate.py", self.cli("exec", b, script="task.py", ok=False))
        self.assertIn("resume", self.cli("exec", b, ok=False))
        self.cli("resume", b, "--budget", "9")
        self.assertEqual(self.run_steps(b, "done")["task_status"], "review")

    def test_timeout(self):
        self.config["phases"]["code"].update(timeout_min=0.01, max_retries=0)
        self.write_config()
        out = self.run_steps(self.new("small"), "hang")
        self.assertIn("Tempo esgotado", out["pause"]["reason"])

    def test_phase_budget_is_not_retried(self):
        a = self.new("small")
        self.assertEqual(self.run_steps(a, "budget")["pause"]["kind"], "budget")
        self.cli("resume", a)
        self.assertEqual(self.run_steps(a, "done")["cost_usd"], 0.75)

    def test_max_cost(self):
        self.config["playbooks"]["full"]["max_cost_usd"] = 0.4
        self.write_config()
        a = self.new("full")
        out = self.run_steps(a, "done", "budget")
        argv = self.calls()[1]["argv"]
        self.assertEqual(argv[argv.index("--max-budget-usd") + 1], "0.15")
        self.assertEqual((out["pause"]["kind"], out["phase"]), ("max_cost", "test"))
        self.assertIn("--budget", self.cli("resume", a, ok=False))
        self.assertIn("--budget", self.cli("resume", a, "--budget", "0.6", ok=False))
        self.cli("resume", a, "--budget", "2")
        self.assertEqual(self.run_steps(a, "skip")["task_status"], "review")

    def test_unknown_cost_consumes_cap(self):
        self.config["playbooks"]["small"]["max_cost_usd"] = 2
        self.write_config()
        out = self.run_steps(self.new("small"), "garbage")  # a repetição já não tem saldo
        self.assertEqual(out["pause"]["kind"], "max_cost")

    def test_max_visits(self):
        a = self.new("full")
        out = self.run_steps(a, "done", "failed", "done", "failed")
        self.assertEqual((out["pause"]["kind"], out["phase"]), ("max_visits", "code"))
        self.cli("resume", a, "--answer", "tente outra coisa")
        out = self.run_steps(a, "failed")
        self.assertIn("tente outra coisa", self.calls()[4]["prompt"])
        self.assertEqual(out["pause"]["kind"], "input")

    # ---------- pausas ----------

    def test_question_answer_goto_abort(self):
        a = self.new("full")
        out = self.run_steps(a, {"outcome": "failed", "question": "Qual banco?"})
        self.assertEqual(out["pause"], {"kind": "input", "reason": "Qual banco?"})
        self.assertIn("Qual banco?", self.store.load(a)["blocked_reason"])
        self.assertIn("aprovação", self.cli("resume", a, "--approve", ok=False))
        self.assertIn("inexistente", self.cli("resume", a, "--goto", "nada", ok=False))
        self.assertEqual(self.cli("resume", a, "--answer", "Postgres")["task_status"], "pending")
        self.run_steps(a, "failed")
        prompt = self.calls()[1]["prompt"]
        self.assertIn("Postgres", prompt)
        self.assertIn("Qual banco?", prompt)
        self.cli("resume", a, "--goto", "test")
        self.assertEqual(self.path(self.run_steps(a, "skip"))[-2:], ["user:goto test", "test:skip"])
        self.assertIn("--goto", self.cli("resume", a, ok=False))  # concluído: só com destino
        self.cli("set", a, "--status", "failed", "--reason", "faltou Y", script="task.py")
        self.cli("resume", a, "--goto", "code", "--answer", "faltou Y")
        self.assertEqual(self.run_steps(a, "failed")["task_status"], "blocked")
        out = self.cli("resume", a, "--abort")
        self.assertEqual((out["task_status"], out["flow_status"]), ("failed", "aborted"))
        self.assertIn("não está pausada", self.cli("resume", a, ok=False))
        self.assertIn("--force", self.cli("exec", a, ok=False))

    def test_force_restarts_with_new_copy(self):
        a = self.new("full")
        self.run_steps(a, "failed")
        self.config["phases"]["code"]["instructions"] = "Novo texto."
        self.write_config()
        self.cli("resume", a)
        self.run_steps(a, "failed")
        self.assertNotIn("Novo texto.", self.calls()[-1]["prompt"])
        out = self.run_steps(a, "done", cmd=("exec", "--force", "--playbook", "small"))
        self.assertIn("Novo texto.", self.calls()[-1]["prompt"])
        self.assertIn("em um flow anterior", self.calls()[-1]["prompt"])
        self.assertEqual((out["playbook"], out["cost_usd"], len(out["history"])), ("small", 0.25, 1))
        self.assertEqual(task.build_report(self.store)["tasks"][0]["cost_usd"], 0.75)

    def hang(self, tid):
        self.script("hang")
        p = subprocess.Popen([sys.executable, SCRIPTS / "orchestrate.py", "--project", self.root,
                              "exec", tid], env=self.env, stdout=subprocess.DEVNULL,
                             **compat.new_group())
        end = time.time() + 10
        while not self.calls() and time.time() < end:
            time.sleep(0.05)
        return p

    def test_sigterm_pauses(self):
        a = self.new("small")
        p = self.hang(a)
        self.assertIn("em execução", self.cli("resume", a, ok=False))
        p.send_signal(signal.CTRL_BREAK_EVENT if compat.WINDOWS else signal.SIGTERM)
        self.assertEqual(p.wait(15), 0)
        self.assertEqual(self.store.load(a)["status"], "blocked")
        self.assertEqual(self.cli("resume", a)["task_status"], "pending")
        self.assertEqual(self.run_steps(a, "done")["task_status"], "review")

    def test_sigkill_recovered(self):
        a = self.new("small")
        p = self.hang(a)
        p.kill()
        p.wait()
        plan = self.cli("plan", script="task.py")
        self.assertEqual(plan["blocked"], [{"id": a, "reason": task.INTERRUPTED}])
        self.cli("resume", a)
        self.assertEqual(self.run_steps(a, "done")["task_status"], "review")

    # ---------- métricas ----------

    def events(self, tid, *kinds):
        flows = self.store.log.snapshot("flows")
        return [e for (t, _), f in sorted(flows.items()) if t == tid
                for e in f["items"] if e["type"] in kinds]

    def moves(self, tid):
        return [(e["from"], e["to"], e["kind"], e["by"]) for e in self.events(tid, "move")]

    def test_moves_and_pauses(self):
        a = self.new("full")
        self.run_steps(a, "done", "failed", "garbage", "done", "done", "done")
        self.assertEqual(self.moves(a), [
            ("code", "test", "advance", "flow"), ("test", "code", "return", "flow"),
            ("code", "code", "retry", "flow"), ("code", "test", "advance", "flow"),
            ("test", "review", "advance", "flow")])
        self.assertNotIn("until", self.events(a, "pause")[0])
        self.cli("resume", a, "--approve")
        self.assertIn("until", self.events(a, "pause")[0])
        self.assertEqual(len(self.events(a, "finish")), 1)

    def test_skips(self):
        a = self.new("full")
        self.run_steps(a, "failed")
        self.cli("resume", a, "--goto", "review")
        self.assertEqual(self.moves(a), [("code", "review", "skip", "user")])
        self.assertEqual(self.events(a, "move")[0]["skipped"], ["test"])
        b = self.new("full")
        self.run_steps(b, "done", "skip")
        self.assertEqual(self.moves(b)[-1], ("test", "end", "skip", "flow"))
        self.assertEqual(self.events(b, "move")[-1]["skipped"], ["review"])

    def test_max_visits_records_return_and_pause(self):
        a = self.new("full")
        self.run_steps(a, "done", "failed", "done", "failed")
        self.assertEqual([m[2] for m in self.moves(a)], ["advance", "return"] * 2)
        self.assertEqual([(p["phase"], p["kind"]) for p in self.events(a, "pause")],
                         [("code", "max_visits")])

    def test_force_keeps_history_and_totals_match(self):
        a = self.new()
        self.run_steps(a, "2", "done", "failed", "failed")
        self.run_steps(a, "done", cmd=("exec", "--force", "--playbook", "small"))
        self.run_steps(self.new(), "garbage", "1", "garbage", "done")
        m = dashboard.build_metrics(self.store)
        self.assertEqual(sorted((f["playbook"], f["flow"]) for f in m["flows"]),
                         [("full", 1), ("small", 1), ("small", 2)])
        report = task.build_report(self.store)["summary"]
        for rows in (m["cells"], m["tasks"]):
            self.assertAlmostEqual(sum(c["cost_usd"] for c in rows), report["cost_usd"])
            self.assertEqual(sum(c["unknown_cost"] for c in rows), 2)
            self.assertEqual(sum(sum(c["tokens"].values()) for c in rows), 15 * 7)
        cells = {(c["playbook"], c["phase"]): c for c in m["cells"]}
        self.assertEqual(cells["full", "route"]["runs"], 1)
        self.assertEqual(cells["small", "route"]["runs"], 2)  # inclui a tentativa que falhou
        self.assertEqual(cells["full", "test"]["returns"], 1)
        self.assertEqual(cells["small", "code"]["errors"], 1)
        shutil.rmtree(self.store.dir / a)
        after = dashboard.build_metrics(self.store)
        self.assertEqual(sum(c["cost_usd"] for c in after["cells"]),
                         sum(c["cost_usd"] for c in m["cells"]))
        self.assertTrue(next(t for t in after["tasks"] if t["task"] == a)["removed"])
        self.assertTrue(dashboard.build_detail(self.store, a)["removed"])

    # ---------- dashboard ----------

    def test_dashboard(self):
        a = self.new()
        self.run_steps(a, "2", {"outcome": "failed", "question": "Qual banco?"})
        row = dashboard.build_state(self.store)["tasks"][0]
        self.assertIn("Qual banco?", row["attention"])
        self.assertEqual((row["playbook"], row["flow"]["phase"], row["flow"]["phases"]),
                         ("full", "code", ["code", "test", "review"]))
        flow = dashboard.build_detail(self.store, a)["flow"]
        self.assertIn("changes de teste", flow["history"][0]["text"])
        (self.store.dir / a / "state.json").write_text("{")
        self.assertIsNone(dashboard.build_state(self.store)["tasks"][0]["flow"])
        self.assertIn("--force", self.cli("resume", a, ok=False))


if __name__ == "__main__":
    unittest.main()
