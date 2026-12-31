"""Métricas permanentes das tasks: .deleg/metrics.jsonl, um evento por linha, só com acréscimos.

Fica fora das pastas das tasks, que podem ser apagadas depois de concluídas. Tipos de evento:
task (título, status, playbook), run_start, run_end, start, move, pause, resume, finish e abort.
"""
import copy
import json
import os
import threading
from datetime import datetime

import compat

TOKENS = ("input", "output", "cache_write", "cache_read")
MOVES = ("advance", "return", "skip", "retry")


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def clip(text, size):
    text = str(text)
    return text if len(text) <= size else text[:size - 1] + "…"


def tokens_of(data):
    """Tokens de uma resposta do `claude`; None se ela não os informa (ex.: timeout)."""
    def pick(source, *names):
        return dict(zip(TOKENS, (source.get(n) or 0 for n in names)))
    models = data.get("modelUsage")
    if models:  # por modelo, inclui o que subagentes gastaram
        parts = [pick(m, "inputTokens", "outputTokens", "cacheCreationInputTokens",
                      "cacheReadInputTokens") for m in models.values()]
        return {k: sum(p[k] for p in parts) for k in TOKENS}
    if data.get("usage"):
        return pick(data["usage"], "input_tokens", "output_tokens",
                    "cache_creation_input_tokens", "cache_read_input_tokens")
    return dict.fromkeys(TOKENS, 0) if data.get("total_cost_usd") == 0 else None


class Log:
    """Lê só o que foi acrescentado desde a última leitura e mantém a situação em memória."""

    def __init__(self, path):
        self.path, self.mutex = path, threading.RLock()
        self.reset()

    def reset(self):
        self.offset, self.inode, self.bad = 0, None, 0
        self.tasks = {}  # id -> {title, status, playbook}
        self.runs = {}   # id -> {número: run}
        self.flows = {}  # (id, número do flow) -> {playbook, phases, items}
        self.open = {}   # id -> pausas ainda sem fim

    def append(self, *events):
        lines = "".join(json.dumps({"at": now(), **e}, ensure_ascii=False) + "\n" for e in events)
        # create e set podem gravar durante um exec
        with open(self.path, "a+b") as f, compat.locked(f):
            size = f.seek(0, os.SEEK_END)
            if size:
                f.seek(size - 1)
                if f.read(1) != b"\n":  # escrita anterior cortada: isola o dano nela
                    lines = "\n" + lines
            f.write(lines.encode("utf-8", "replace"))

    def refresh(self):
        try:
            with open(self.path, "rb") as f:
                info = os.fstat(f.fileno())
                if info.st_ino != self.inode or info.st_size < self.offset:
                    self.reset()  # arquivo trocado ou encurtado
                    self.inode = info.st_ino
                f.seek(self.offset)
                data = f.read()
        except OSError:
            self.reset()
            return
        data = data[:data.rfind(b"\n") + 1]  # uma linha pela metade fica para a próxima leitura
        self.offset += len(data)
        for line in data.splitlines():
            if line.strip():
                try:
                    self.fold(json.loads(line))
                except (ValueError, KeyError, TypeError, AttributeError):
                    self.bad += 1

    def flow(self, tid, number):
        return self.flows.setdefault((tid, number), {"playbook": None, "phases": [], "items": []})

    def fold(self, e):
        tid, kind, at = e["task"], e["type"], e["at"]
        if not isinstance(tid, str):
            raise TypeError("task")
        datetime.fromisoformat(at)
        rest = {k: v for k, v in e.items() if k not in ("task", "type", "at")}
        if kind == "task":
            self.tasks.setdefault(tid, {}).update(rest)
            if rest.get("status") != "blocked":  # também cobre status alterado à mão
                self.close_pauses(tid, at)
            return
        self.tasks.setdefault(tid, {})
        if kind == "run_start":
            run = self.runs.setdefault(tid, {})[int(e["run"])] = {
                **rest, "status": "running", "started_at": at}
            if e.get("flow"):
                self.flow(tid, int(e["flow"]))["items"].append({"type": "run", "run": run})
        elif kind == "run_end":
            run = self.runs.setdefault(tid, {}).setdefault(int(e["run"]), {"run": int(e["run"])})
            run.update({k: v for k, v in rest.items() if k != "playbook"}, finished_at=at)
            if e.get("playbook"):  # o roteamento só sabe o playbook ao terminar
                run["playbook"] = e["playbook"]
        else:
            flow = self.flow(tid, int(e["flow"]))
            if kind == "start":
                flow.update(playbook=e["playbook"], phases=list(e["phases"]))
            if kind in ("start", "resume", "abort"):
                self.close_pauses(tid, at)
            item = {**rest, "type": kind, "at": at}
            if kind == "move" and (item["kind"] not in MOVES or not item["from"]):
                raise ValueError("move")
            if kind == "pause":
                item["kind"], item["phase"]  # KeyError se faltarem: a linha é ignorada
                self.close_pauses(tid, at)
                self.open[tid] = [item]
            flow["items"].append(item)

    def close_pauses(self, tid, at):
        for item in self.open.pop(tid, []):
            item["until"] = at

    def snapshot(self, attr, *key):
        """Cópia de tasks, runs ou flows (ou de uma chave), atualizada com o arquivo."""
        with self.mutex:
            self.refresh()
            value = getattr(self, attr)
            return copy.deepcopy(value.get(key[0], {}) if key else value)

    def next_flow(self, tid):
        """Número do próximo flow. Um roteamento antecede o flow e já usa o número dele."""
        with self.mutex:
            self.refresh()
            return max((n for (owner, n), flow in self.flows.items() if owner == tid and any(
                i["type"] != "run" or i["run"].get("phase") != "route" for i in flow["items"])),
                default=0) + 1


# ---------- agregação para o dashboard ----------

def seconds(start, end):
    return max(0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())


def new_cell(**key):
    return {**key, "tasks": [], "runs": 0, "tokens": dict.fromkeys(TOKENS, 0), "unknown_tokens": 0,
            "cost_usd": 0.0, "unknown_cost": 0, "duration_s": 0, "returns": 0, "skipped": 0,
            "errors": 0, "pauses": {}, "paused_s": 0, "paused_since": []}


def add_run(cell, run):
    if run["task"] not in cell["tasks"]:
        cell["tasks"].append(run["task"])
    cell["runs"] += 1
    if run.get("status") == "running":
        return
    cell["errors"] += run.get("status") == "failed"
    cell["cost_usd"] += run.get("cost_usd") or 0
    cell["unknown_cost"] += run.get("cost_usd") is None
    cell["unknown_tokens"] += run.get("tokens") is None
    cell["duration_s"] += run.get("duration_s") or 0
    for k, v in (run.get("tokens") or {}).items():
        cell["tokens"][k] += v


def last_event(flow):
    item = flow["items"][-1]
    return datetime.fromisoformat(item.get("at") or item["started_at"])


def merge(summaries, max_flows=200):
    """Soma os resultados de summarize() de vários projetos: {projeto: resultado}.

    Ids se repetem entre projetos, então cada task passa a ser identificada também pelo projeto.
    """
    cells, tasks, flows = {}, [], []
    for project, summary in summaries.items():
        tasks += [{**t, "project": project} for t in summary["tasks"]]
        flows += [{**f, "project": project} for f in summary["flows"]]
        for c in summary["cells"]:
            key = c["playbook"], c["phase"]
            out = cells.setdefault(key, new_cell(playbook=key[0], phase=key[1]))
            out["tasks"] += [f"{project}/{tid}" for tid in c["tasks"]]
            out["paused_since"] += c["paused_since"]
            for k in ("runs", "unknown_tokens", "cost_usd", "unknown_cost", "duration_s",
                      "returns", "skipped", "errors", "paused_s"):
                out[k] += c[k]
            for k in ("tokens", "pauses"):
                for name, n in c[k].items():
                    out[k][name] = out[k].get(name, 0) + n
    for c in cells.values():
        c["cost_usd"] = round(c["cost_usd"], 6)
    flows.sort(key=last_event, reverse=True)
    return {"cells": list(cells.values()), "tasks": tasks, "flows": flows[:max_flows],
            "total_flows": sum(s["total_flows"] for s in summaries.values()),
            "bad_lines": sum(s["bad_lines"] for s in summaries.values())}


def summarize(log, live, max_flows=200):
    """Consumo e fluxo por (playbook, fase) e por task. `live`: título atual das tasks existentes."""
    with log.mutex:
        tasks, runs, flows = log.snapshot("tasks"), log.snapshot("runs"), log.snapshot("flows")
        bad = log.bad
    cells, per_task = {}, {}

    def cell(playbook, phase):
        return cells.setdefault((playbook, phase), new_cell(playbook=playbook, phase=phase))

    def name(tid):
        return {"task": tid, "title": live.get(tid) or tasks.get(tid, {}).get("title") or tid,
                "removed": tid not in live}

    for tid, numbered in runs.items():
        for run in numbered.values():
            run["task"] = tid
            # Vale o playbook que o flow usou, mesmo que o roteador tenha escolhido outro.
            started = flows.get((tid, run.get("flow")), {}).get("playbook")
            add_run(cell(started or run.get("playbook"), run.get("phase")), run)
            add_run(per_task.setdefault(tid, new_cell(**name(tid))), run)

    listed = []
    for (tid, number), flow in flows.items():
        playbook = flow["playbook"]
        for item in flow["items"]:
            touched = []
            if item["type"] == "move" and item["kind"] == "return":
                touched = [item["from"]]
                cell(playbook, item["from"])["returns"] += 1
            elif item["type"] == "move" and item["kind"] == "skip":
                touched = item.get("skipped", [])
                for phase in touched:
                    cell(playbook, phase)["skipped"] += 1
            elif item["type"] == "pause":
                touched, c = [item["phase"]], cell(playbook, item["phase"])
                c["pauses"][item["kind"]] = c["pauses"].get(item["kind"], 0) + 1
                if "until" in item:
                    c["paused_s"] += seconds(item["at"], item["until"])
                elif tid in live:  # se a pasta foi apagada durante a pausa, o fim é desconhecido
                    c["paused_since"].append(item["at"])
            for phase in touched:
                if tid not in cell(playbook, phase)["tasks"]:
                    cell(playbook, phase)["tasks"].append(tid)
        if playbook:
            items = [{"type": "run", **{k: i["run"].get(k) for k in (
                "run", "phase", "model", "status", "outcome", "error_kind", "cost_usd", "tokens",
                "duration_s", "started_at")}} if i["type"] == "run" else i for i in flow["items"]]
            listed.append({**name(tid), "flow": number, "playbook": playbook,
                           "phases": flow["phases"], "items": items})
    for c in (*cells.values(), *per_task.values()):
        c["cost_usd"] = round(c["cost_usd"], 6)
    listed.sort(key=last_event, reverse=True)
    return {"cells": list(cells.values()), "tasks": list(per_task.values()),
            "flows": listed[:max_flows], "total_flows": len(listed), "bad_lines": bad}
