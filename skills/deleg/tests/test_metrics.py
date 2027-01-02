import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import metrics  # noqa: E402


class T(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "metrics.jsonl"
        self.log = metrics.Log(self.path)

    def test_tokens(self):
        model = {"inputTokens": 1, "outputTokens": 2, "cacheCreationInputTokens": 3,
                 "cacheReadInputTokens": 4}
        self.assertEqual(metrics.tokens_of({"modelUsage": {"a": model, "b": model}}),
                         {"input": 2, "output": 4, "cache_write": 6, "cache_read": 8})
        self.assertEqual(metrics.tokens_of({"usage": {"input_tokens": 5}})["input"], 5)
        self.assertEqual(sum(metrics.tokens_of({"total_cost_usd": 0.0}).values()), 0)
        self.assertIsNone(metrics.tokens_of({"total_cost_usd": 0.5}))
        self.assertIsNone(metrics.tokens_of({}))

    def test_incremental_and_damaged_lines(self):
        self.assertEqual(self.log.snapshot("runs"), {})
        self.log.append({"task": "a", "type": "run_start", "run": 1})
        self.assertEqual(self.log.snapshot("runs", "a")[1]["status"], "running")
        with open(self.path, "a") as f:
            f.write('[]\n{"task": "a"}\n{"task": "a", "type": "run_e')  # escrita cortada
        self.assertEqual(self.log.snapshot("runs", "a")[1]["status"], "running")
        self.log.append({"task": "a", "type": "run_end", "run": 1, "status": "done", "cost_usd": 1})
        for log in (self.log, metrics.Log(self.path)):
            self.assertEqual(log.snapshot("runs", "a")[1]["cost_usd"], 1)
            self.assertEqual(log.bad, 3)

    def test_file_replaced(self):
        self.log.append({"task": "a", "type": "task", "title": "A"},
                        {"task": "b", "type": "task", "title": "B"})
        self.assertEqual(set(self.log.snapshot("tasks")), {"a", "b"})
        other = self.path.with_name("x")
        other.write_text(self.path.read_text().splitlines()[1] + "\n")
        other.replace(self.path)
        self.assertEqual(set(self.log.snapshot("tasks")), {"b"})

    def test_paused_time(self):
        def e(minute, event, **rest):
            return {"at": f"2026-01-01T10:{minute:02d}:00-03:00", "task": "a", "type": event, **rest}
        self.log.append(e(0, "start", flow=1, playbook="p", phases=["x"]),
                        e(1, "pause", flow=1, phase="x", kind="input"),
                        e(1, "task", status="blocked"), e(5, "resume", flow=1),
                        e(7, "pause", flow=1, phase="x", kind="error"))
        cell = metrics.summarize(self.log, {"a": "A"})["cells"][0]
        self.assertEqual((cell["paused_s"], len(cell["paused_since"]), cell["pauses"]),
                         (240, 1, {"input": 1, "error": 1}))
        # Pasta apagada durante a pausa: o fim é desconhecido e não conta tempo.
        self.assertEqual(metrics.summarize(self.log, {})["cells"][0]["paused_since"], [])
        self.log.append(e(8, "task", status="done"))  # status alterado à mão encerra a pausa
        cell = metrics.summarize(self.log, {"a": "A"})["cells"][0]
        self.assertEqual((cell["paused_s"], cell["paused_since"]), (300, []))

    def test_passages(self):
        def e(event, flow=1, **rest):
            return {"task": "a", "type": event, "flow": flow, **rest}
        move = {"from": "code", "to": "build", "kind": "advance", "by": "flow", "outcome": "done"}
        back = {"from": "build", "to": "code", "kind": "return", "by": "flow", "outcome": "failed"}
        self.log.append(
            {"task": "a", "type": "run_start", "run": 1, "flow": 1, "phase": "route"},
            {"task": "a", "type": "run_end", "run": 1, "when": "regra", "playbook": "p"},
            e("start", playbook="p", phases=["code", "build"]), e("move", **move),
            e("move", **back), e("move", **move), e("pause", phase="build", kind="input"),
            e("start", 2, playbook="q", phases=["code"]))
        flows, runs = self.log.snapshot("flows"), self.log.snapshot("runs", "a")
        out = metrics.passages(flows.values(), runs.values())
        self.assertEqual(out["moves"], [{"playbook": "p", **move, "count": 2},
                                        {"playbook": "p", **back, "count": 1}])
        self.assertEqual([(s["playbook"], s["phases"], s["count"]) for s in out["starts"]],
                         [("p", ["code", "build"], 1), ("q", ["code"], 1)])
        self.assertEqual(out["pauses"],
                         [{"playbook": "p", "phase": "build", "kind": "input", "count": 1}])
        self.assertEqual(out["routes"], [{"when": "regra", "playbook": "p", "count": 1}])
        self.assertEqual(metrics.passages([{}])["moves"], [])


if __name__ == "__main__":
    unittest.main()
