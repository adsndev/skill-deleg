#!/usr/bin/env python3
"""Parte determinística da skill /deleg. Só usa a stdlib (Linux, macOS e Windows)."""
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import compat  # noqa: E402
import metrics  # noqa: E402
from metrics import now  # noqa: E402

DATA_DIR = ".deleg"  # também marca a raiz do projeto
STATUSES = ["pending", "running", "review", "done", "failed", "blocked"]
DEFAULTS = {"title": "", "status": "pending", "depends_on": [], "blocked_reason": "",
            "model": "sonnet", "max_budget_usd": 2.0, "allowed_tools": [], "playbook": ""}
INTERRUPTED = "Processo interrompido"
PLACEHOLDER = "<!-- preencher -->"
RESULT_HEADING = "## Resultado"
SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["done", "failed", "blocked"]},
        "summary": {"type": "string"},
        "blocked_reason": {"type": "string"},
    },
    "required": ["status", "summary", "blocked_reason"],
}


class TaskError(Exception):
    pass


def write_atomic(path, text):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(text.encode("utf-8"))
    compat.replace(tmp, path)


# ---------- front matter: chaves simples, uma por linha ----------

def split_outside_quotes(text, sep):
    parts, cur, quote, i = [], "", None, 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < len(text):
                cur += text[i:i + 2]
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "\"'" and not cur.strip(" ["):
            quote = c
        elif text.startswith(sep, i):
            parts.append(cur)
            cur = ""
            i += len(sep)
            continue
        cur += c
        i += 1
    return parts + [cur]


def parse_value(raw):
    raw = raw.strip()
    if raw.startswith("#"):
        return ""
    raw = split_outside_quotes(raw, " #")[0].strip()
    if raw.startswith("[") and raw.endswith("]"):
        return [str(parse_value(p)) for p in split_outside_quotes(raw[1:-1], ",") if p.strip()]
    if len(raw) > 1 and raw[0] == raw[-1] == '"':
        return json.loads(raw)
    if len(raw) > 1 and raw[0] == raw[-1] == "'":
        return raw[1:-1].replace("''", "'")
    return "" if raw in ("null", "~") else raw


def dump(value):
    return json.dumps(value, ensure_ascii=False)


def split_readme(text):
    m = re.match(r"---\n(.*?)\n---[ \t]*(?:\n|$)", text, re.S)
    if not m:
        raise TaskError("front matter ausente ou malformado")
    return m.group(1), text[m.end():]


class Store:
    def __init__(self, project):
        self.project = Path(project).resolve()
        self.dir = self.project / DATA_DIR
        self.log = metrics.Log(self.dir / "metrics.jsonl")

    def ids(self):
        if not self.dir.is_dir():
            return []
        return sorted(p.parent.name for p in self.dir.glob("*/README.md"))

    def readme(self, tid):
        return self.dir / tid / "README.md"

    def load(self, tid):
        try:
            head, body = split_readme(self.readme(tid).read_text(encoding="utf-8"))
            meta = dict(DEFAULTS)
            for line in head.splitlines():
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                key, sep, raw = line.partition(":")
                if not sep or line[0] in " \t-":
                    raise TaskError(f"linha não suportada no front matter: {line!r}")
                meta[key.strip()] = parse_value(raw)
            if meta.get("id", tid) != tid:
                raise TaskError(f"id {meta['id']!r} difere do nome da pasta")
            if meta["status"] not in STATUSES:
                raise TaskError(f"status inválido: {meta['status']!r}")
            for key in ("depends_on", "allowed_tools"):
                if meta[key] == "":
                    meta[key] = []
                if not isinstance(meta[key], list):
                    raise TaskError(f"{key} deve ser uma lista: [a, b]")
            meta["max_budget_usd"] = float(meta["max_budget_usd"])
            if not 0 < meta["max_budget_usd"] < float("inf"):
                raise TaskError("max_budget_usd deve ser maior que zero")
        except (ValueError, TypeError, OSError) as e:
            raise TaskError(f"{tid}: {e}") from e
        except TaskError as e:
            raise TaskError(f"{tid}: {e}") from None
        meta["id"], meta["body"] = tid, body
        return meta

    def load_all(self):
        tasks, errors = {}, {}
        for tid in self.ids():
            try:
                tasks[tid] = self.load(tid)
            except TaskError as e:
                errors[tid] = str(e)
        return tasks, errors

    def resolve(self, ref):
        ids = self.ids()
        if ref in ids:
            return ref
        hits = [i for i in ids if i.startswith(ref)]
        if ref.isdigit():
            hits = [i for i in ids if i.split("-")[0].isdigit()
                    and int(i.split("-")[0]) == int(ref)]
        if len(hits) != 1:
            why = "ambígua: " + ", ".join(hits) if hits else "não encontrada"
            raise TaskError(f"task {ref!r} {why}")
        return hits[0]

    def update(self, tid, result=None, **fields):
        """Altera só as linhas necessárias, preservando o resto do README."""
        head, body = split_readme(self.readme(tid).read_text(encoding="utf-8"))
        lines = head.splitlines()
        for key, value in fields.items():
            new = f"{key}: {value if key == 'status' else dump(value)}"
            for i, line in enumerate(lines):
                if line.partition(":")[0].strip() == key:
                    lines[i] = new
                    break
            else:
                lines.append(new)
        if result is not None:
            before = re.split(rf"(?m)^{RESULT_HEADING}[ \t]*$", body)[0].rstrip()
            body = f"{before}\n\n{RESULT_HEADING}\n\n{result.strip()}\n"
        write_atomic(self.readme(tid), "---\n" + "\n".join(lines) + "\n---\n" + body)
        if {"status", "playbook"} & fields.keys():
            self.log_task(tid)

    def log_task(self, tid):
        """Registra o que precisa sobreviver à exclusão da pasta da task."""
        try:
            t = self.load(tid)
        except TaskError:
            return
        self.log.append({"task": tid, "type": "task", "title": t["title"], "status": t["status"],
                         "playbook": t["playbook"] or None})

    def runs(self, tid):
        runs = self.log.snapshot("runs", tid)
        return [runs[n] for n in sorted(runs)]

    def removed(self):
        """Tasks com métricas cuja pasta foi apagada: id -> último título, status e playbook."""
        ids = set(self.ids())
        return {tid: t for tid, t in self.log.snapshot("tasks").items() if tid not in ids}

    def finished(self):
        """Tasks apagadas depois de concluídas: continuam atendendo dependências."""
        return {tid for tid, t in self.removed().items() if t.get("status") == "done"}

    def lock(self):
        """Uma execução por vez. O SO libera a trava se o processo morrer."""
        if not self.dir.is_dir():  # só create() inicia um projeto
            raise TaskError(f"nenhuma task em {self.project}")
        f = open(self.dir / ".lock", "a")
        if not compat.try_lock(f):
            f.close()
            return None
        return f

    def flow_started(self, tid):
        """True se orchestrate.py já iniciou um flow; só ele lê o conteúdo de state.json."""
        return (self.dir / tid / "state.json").exists()

    def close_runs(self, tid):
        for run in self.runs(tid):
            if run.get("status") == "running":
                self.log.append({"task": tid, "type": "run_end", "run": run["run"],
                                 "status": "failed", "cost_usd": None, "tokens": None,
                                 "error_kind": "interrupted", "error": "processo interrompido"})

    def recover(self):
        """Com a trava em mãos, qualquer task `running` está órfã."""
        for tid, t in self.load_all()[0].items():
            if t["status"] != "running":
                continue
            self.close_runs(tid)
            result = "Execução interrompida: o processo terminou sem devolver resultado."
            if self.flow_started(tid):  # pode ser retomada com orchestrate.py resume
                self.update(tid, status="blocked", blocked_reason=INTERRUPTED, result=result)
            else:
                self.update(tid, status="failed", result=result)


# ---------- grafo ----------

def find_cycles(tasks):
    cyclic = set()
    for start in tasks:
        stack, seen = list(tasks[start]["depends_on"]), set()
        while stack:
            n = stack.pop()
            if n == start:
                cyclic.add(start)
                break
            if n in tasks and n not in seen:
                seen.add(n)
                stack.extend(tasks[n]["depends_on"])
    return cyclic


def waiting_on(task, tasks, finished=()):
    """Dependências não atendidas. `finished`: tasks concluídas cuja pasta foi apagada."""
    return [d for d in task["depends_on"]
            if (tasks[d]["status"] != "done" if d in tasks else d not in finished)]


def plan(store):
    tasks, errors = store.load_all()
    cyclic, finished = find_cycles(tasks), store.finished()
    out = {"ready": [], "waiting": [], "blocked": [], "review": [], "failed": [],
           "running": [], "invalid": errors}
    for tid, t in tasks.items():
        s = t["status"]
        if s == "pending":
            wait = waiting_on(t, tasks, finished)
            if wait or tid in cyclic:
                out["waiting"].append({
                    "id": tid, "waiting_on": wait, "cycle": tid in cyclic,
                    "missing": [d for d in wait if d not in tasks and d not in errors]})
            elif PLACEHOLDER in t["body"]:
                errors[tid] = f"{tid}: README ainda tem campos por preencher"
            else:
                out["ready"].append({"id": tid, "title": t["title"], "model": t["model"],
                                     "max_budget_usd": t["max_budget_usd"]})
        elif s == "blocked":
            out["blocked"].append({"id": tid, "reason": t["blocked_reason"]})
        elif s != "done":
            out[s].append(tid)
    return out


# ---------- relatório ----------

def build_report(store):
    """Calcula o relatório sem gravar nada (também usado por dashboard.py)."""
    tasks, errors = store.load_all()
    counts = {s: 0 for s in STATUSES}
    finished, rows = store.finished(), []
    for tid, t in tasks.items():
        runs = store.runs(tid)
        ended = [r for r in runs if r.get("status") != "running"]
        cost = sum(r.get("cost_usd") or 0 for r in ended)
        unknown = sum(r.get("cost_usd") is None for r in ended)
        counts[t["status"]] += 1
        rows.append({
            "task_id": tid, "title": t["title"], "status": t["status"],
            "cost_usd": round(cost, 4), "runs_with_unknown_cost": unknown,
            "runs": len(runs),
            "duration_s": round(sum(r.get("duration_s") or 0 for r in ended)),
            "model": t["model"], "playbook": t["playbook"] or None, "depends_on": t["depends_on"],
            "waiting_on": waiting_on(t, tasks, finished) if t["status"] == "pending" else [],
            "blocked_reason": t["blocked_reason"] or None,
            "finished_at": ended[-1].get("finished_at") if ended else None,
        })
    # O total cobre tudo o que já foi gasto, inclusive em tasks apagadas ou com README inválido.
    every = {tid: [r for r in runs.values() if r.get("status") != "running"]
             for tid, runs in store.log.snapshot("runs").items()}
    removed = store.removed()

    def cost_of(ids):
        return round(sum(r.get("cost_usd") or 0 for tid in ids for r in every.get(tid, [])), 4)
    summary = {"total": len(rows), **counts, "cost_usd": cost_of(every),
               "runs_with_unknown_cost": sum(r.get("cost_usd") is None
                                             for runs in every.values() for r in runs),
               "removed_tasks": len(removed), "removed_cost_usd": cost_of(removed)}
    return {"summary": summary, "tasks": rows, "invalid": errors}


def write_report(store):
    if not store.dir.is_dir():  # consultar um projeto sem tasks não cria nada
        return
    report = build_report(store)
    rows, errors = report["tasks"], report["invalid"]
    lines = ["# Gerado por task.py. Não edite: a fonte são os README.md e metrics.jsonl.",
             f"updated_at: {dump(now())}", "summary:"]
    lines += [f"  {k}: {v}" for k, v in report["summary"].items()]
    lines.append("tasks:" if rows else "tasks: []")
    for row in rows:
        lines += [f"  {'-' if i == 0 else ' '} {k}: {dump(v)}"
                  for i, (k, v) in enumerate(row.items())]
    if errors:
        lines.append("invalid:")
        lines += [f"  {dump(k)}: {dump(v)}" for k, v in errors.items()]
    write_atomic(store.dir / "report.yml", "\n".join(lines) + "\n")


# ---------- execução ----------

def split_body(body):
    """Separa o pedido da task do seu resultado."""
    parts = re.split(rf"(?m)^{RESULT_HEADING}[ \t]*$", body)
    return parts[0].strip(), parts[-1].strip() if len(parts) > 1 else ""


def dependency_results(store, task):
    ids = store.ids()
    deps = [f"### {d}\n" + ((split_body(store.load(d)["body"])[1] or "(sem resultado)")
                            if d in ids else "(concluída; a pasta e o resultado foram apagados)")
            for d in task["depends_on"]]
    return "\n".join(deps) or "(nenhuma)"


def build_prompt(store, task):
    spec = split_body(task["body"])[0]
    previous = ""
    if store.runs(task["id"]):
        previous = ("\nEsta task já foi executada antes sem ser aceita. Verifique o estado atual "
                    "dos arquivos antes de recomeçar. Resultado anterior:\n"
                    + task["body"].split(RESULT_HEADING)[-1].strip() + "\n")
    return f"""Execute a task abaixo no diretório atual, do início ao fim. Ninguém pode responder perguntas.

Regras:
- Faça só o que a task pede e verifique cada critério de aceite antes de terminar.
- Não altere nada em {DATA_DIR}/: o orquestrador cuida de status e relatório.
- Se faltar permissão, credencial ou decisão humana, não contorne: devolva "blocked" e diga em blocked_reason exatamente o que falta.
- Devolva "done" só se todos os critérios foram atendidos; senão, "failed".
- Em summary, diga o que mudou, em quais arquivos e como foi verificado. Relate o que não pôde verificar.

# {task['id']}: {task['title']}

{spec}
{previous}
# Resultados das dependências

{dependency_results(store, task)}
"""


def parse_output(stdout):
    data = json.loads(stdout)
    if isinstance(data, list):
        data = next(d for d in reversed(data) if d.get("type") == "result")
    if not isinstance(data, dict):
        raise ValueError("saída inesperada")
    return data


def interpret(data, returncode):
    out = data.get("structured_output")
    if data.get("is_error") or returncode or not isinstance(out, dict):
        why = data.get("result") or "; ".join(map(str, data.get("errors") or []))
        return {"status": "failed", "blocked_reason": "",
                "summary": f"Executor terminou com erro ({data.get('subtype', 'desconhecido')}, "
                           f"código {returncode}). {why}".strip()}
    return {k: out.get(k, "") for k in ("status", "summary", "blocked_reason")}


def raise_on_signals():
    """Faz os sinais de término virarem KeyboardInterrupt, para encerrar o executor."""
    def stop(signum, _frame):
        raise KeyboardInterrupt(f"sinal {signum}")
    for s in compat.stop_signals():
        signal.signal(s, stop)


def run_claude(store, prompt, schema, model, budget, allowed=(), extra=(),
               mode="acceptEdits", timeout=None):
    """Uma chamada ao `claude -p`.

    Devolve {data, returncode, error, message, duration_s}. `error` é None se houve saída
    legível (que ainda pode relatar uma falha) ou start, invalid, timeout ou interrupted.
    """
    cmd = ["-p",
           "--output-format", "json", "--json-schema", json.dumps(schema),
           "--model", model, "--max-budget-usd", str(budget),
           "--permission-mode", mode, "--permission-prompts", "none", *extra]
    if allowed:
        cmd += ["--allowedTools", *allowed]
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    proc, begin = None, time.monotonic()
    out = {"data": {}, "returncode": None, "error": None, "message": ""}
    try:
        proc = subprocess.Popen([*compat.claude_command(), *cmd], cwd=store.project, env=env, text=True,
                                encoding="utf-8", stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                **compat.new_group())
        stdout, stderr = compat.communicate(proc, prompt, timeout)
        out["returncode"] = proc.returncode
        try:
            out["data"] = parse_output(stdout)
        except (ValueError, StopIteration):
            out.update(error="invalid",
                       message=f"Saída inválida do executor (código {proc.returncode}): "
                               f"{(stderr or stdout)[-2000:]}")
    except OSError as e:
        out.update(error="start", data={"total_cost_usd": 0.0},
                   message=f"Não foi possível iniciar o executor: {e}")
    except subprocess.TimeoutExpired:
        compat.kill_group(proc)
        out.update(error="timeout", message=f"Tempo esgotado ({timeout:g}s).")
    except KeyboardInterrupt as e:
        if proc:
            compat.kill_group(proc)
        out.update(error="interrupted", message=f"Execução interrompida ({e}).")
    out["duration_s"] = round(time.monotonic() - begin, 1)
    return out


def denial(d):
    """Resumo de uma permissão negada, pequeno o bastante para o registro permanente."""
    if not isinstance(d, dict):
        return metrics.clip(d, 200)
    given = d.get("tool_input") or {}
    detail = given.get("command") or given.get("file_path") if isinstance(given, dict) else given
    return metrics.clip(f"{d.get('tool_name', '?')}: {detail or dump(given)}", 200)


def run_fields(call):
    """Campos de um run que vêm da chamada ao executor."""
    data = call["data"]
    out = {"cost_usd": data.get("total_cost_usd"), "tokens": metrics.tokens_of(data),
           "duration_s": call["duration_s"], "session_id": data.get("session_id"),
           "permission_denials": [denial(d) for d in (data.get("permission_denials") or [])[:20]]}
    if call["error"]:
        out.update(error_kind=call["error"], error=metrics.clip(call["message"], 500))
    return out


def check_dependencies(store, tid):
    tasks, _ = store.load_all()
    if tid in find_cycles(tasks):
        raise TaskError(f"{tid} faz parte de um ciclo de dependências")
    wait = waiting_on(tasks[tid], tasks, store.finished())
    if wait:
        raise TaskError(f"{tid} aguarda dependências: {', '.join(wait)}")


def execute(store, ref, force=False):
    lock = store.lock()
    if lock is None:
        raise TaskError("já existe uma task em execução neste projeto")
    with lock:
        store.recover()
        tid = store.resolve(ref)
        register(store)
        task = store.load(tid)
        if task["playbook"]:
            raise TaskError(f"{tid} usa o playbook {task['playbook']!r}; execute com orchestrate.py")
        check_dependencies(store, tid)
        if task["status"] == "blocked":
            raise TaskError(f"{tid} está bloqueada: {task['blocked_reason'] or 'sem motivo'}")
        if task["status"] in ("done", "review") and not force:
            raise TaskError(f"{tid} está em {task['status']}; use --force para executar de novo")
        if PLACEHOLDER in task["body"]:
            raise TaskError(f"{tid}: README ainda tem campos por preencher")

        prompt = build_prompt(store, task)
        number = max((r["run"] for r in store.runs(tid)), default=0) + 1
        store.log.append({"task": tid, "type": "run_start", "run": number, "model": task["model"],
                          "max_budget_usd": task["max_budget_usd"]})
        store.update(tid, status="running", blocked_reason="")
        write_report(store)

        raise_on_signals()
        call = run_claude(store, prompt, SCHEMA, task["model"], task["max_budget_usd"],
                          task["allowed_tools"])
        if call["error"]:
            outcome = {"status": "failed", "blocked_reason": "", "summary": call["message"]}
        else:
            outcome = interpret(call["data"], call["returncode"])
        fields = run_fields(call)
        if outcome["status"] == "failed":
            fields.setdefault("error", metrics.clip(outcome["summary"], 500))
        store.log.append({"task": tid, "type": "run_end", "run": number,
                          "status": outcome["status"], **fields})
        # "done" do executor é só uma alegação: o orquestrador ainda precisa conferir.
        status = "review" if outcome["status"] == "done" else outcome["status"]
        store.update(tid, status=status, blocked_reason=outcome["blocked_reason"]
                     if status == "blocked" else "", result=outcome["summary"] or "(sem resumo)")
        write_report(store)
        return {"id": tid, "task_status": status, "run": number, **outcome,
                "cost_usd": fields["cost_usd"],
                "permission_denials": fields["permission_denials"]}


def create(store, args):
    slug = unicodedata.normalize("NFKD", args.title).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug).strip("-")[:40].rstrip("-") or "task"
    deps = [store.resolve(d) for d in args.depends_on]
    store.dir.mkdir(exist_ok=True)
    ignore = store.dir / ".gitignore"
    if not ignore.exists():  # quem quiser versionar as tasks esvazia o arquivo, sem apagá-lo
        ignore.write_bytes(b"*\n")
    # Inclui as tasks apagadas: repetir um número misturaria as métricas das duas.
    names = [p.name for p in store.dir.iterdir()] + list(store.log.snapshot("tasks"))
    nums = [int(m.group()) for n in names if (m := re.match(r"\d+", n))]
    tid = f"{max(nums, default=0) + 1:03d}-{slug}"
    fields = {"id": tid, "title": args.title, "status": "pending", "depends_on": deps,
              "blocked_reason": "", "model": args.model, "max_budget_usd": args.budget,
              "allowed_tools": []}
    head = "\n".join(f"{k}: {v if k == 'status' else dump(v)}" for k, v in fields.items())
    body = (Path(__file__).parent.parent / "templates/task.md").read_text(encoding="utf-8")
    (store.dir / tid).mkdir()
    write_atomic(store.readme(tid), f"---\n{head}\n---\n{body}")
    store.log_task(tid)
    write_report(store)
    register(store)
    return {"id": tid, "readme": str(store.readme(tid))}


def set_fields(store, args):
    tid = store.resolve(args.id)
    task = store.load(tid)
    if task["status"] == "running":
        raise TaskError(f"{tid} está em execução")
    fields = {}
    if args.status:
        if args.status == "blocked" and not args.reason:
            raise TaskError("informe --reason ao bloquear")
        if args.status == "pending" and store.flow_started(tid):
            raise TaskError(f"{tid} tem um flow iniciado; use orchestrate.py resume "
                            "ou orchestrate.py exec --force")
        fields = {"status": args.status,
                  "blocked_reason": args.reason if args.status == "blocked" else ""}
    if args.depends_on is not None:
        deps = [store.resolve(d) for d in args.depends_on]
        tasks, _ = store.load_all()
        tasks[tid]["depends_on"] = deps
        if tid in find_cycles(tasks):
            raise TaskError("essa dependência criaria um ciclo")
        fields["depends_on"] = deps
    result = None
    if args.reason and args.status != "blocked":
        old = task["body"].split(RESULT_HEADING)[-1].strip()
        result = f"{old}\n\n**Conferência ({args.status or task['status']}):** {args.reason}"
    store.update(tid, result=result, **fields)
    write_report(store)
    return {"id": tid, **fields}


# ---------- índice de projetos, só para o seletor do dashboard ----------

def index_path():
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(base) / "deleg/projects.json"


def read_index():
    """Caminho -> último uso. Pode ser apagado: é refeito conforme o uso."""
    try:
        data = json.loads(index_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def register(store):
    """Anota o projeto no índice. Uma falha aqui não pode impedir o uso das tasks."""
    path = index_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_name(".lock"), "a") as lock, compat.locked(lock):
            data = {**read_index(), str(store.project): now()}
            write_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    except OSError as e:
        print(f"aviso: projeto fora do índice do dashboard: {e}", file=sys.stderr)


def known_projects():
    """Projetos do índice que ainda têm tasks, do uso mais recente ao mais antigo."""
    index = read_index()
    return [p for p in sorted(index, key=index.get, reverse=True) if (Path(p) / DATA_DIR).is_dir()]


def find_project():
    """Raiz do projeto: a pasta com .deleg/ ou a raiz do git, a que estiver mais perto; senão, a atual.

    Parar na raiz do git impede que um .deleg/ externo capture os repositórios abaixo dele.
    """
    here, home = Path.cwd().resolve(), Path.home().resolve()
    for p in (here, *here.parents):
        if p in (home, Path(p.anchor)):
            break
        # .git é um arquivo em worktrees e submódulos
        if (p / DATA_DIR).is_dir() or (p / ".git").exists():
            return p
    if here in (home, Path(here.anchor)):
        raise TaskError(f"{here} não é um projeto; entre na pasta de um")
    return here


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project", help="raiz do projeto (padrão: detectada a partir da pasta atual)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create", help=f"cria {DATA_DIR}/<id>/README.md")
    p.add_argument("--title", required=True)
    p.add_argument("--depends-on", nargs="*", default=[])
    p.add_argument("--model", default=DEFAULTS["model"])
    p.add_argument("--budget", type=float, default=DEFAULTS["max_budget_usd"])
    sub.add_parser("plan", help="lista prontas, em espera, bloqueadas etc.")
    p = sub.add_parser("exec", help="executa uma task e registra o custo")
    p.add_argument("id")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("set", help="altera status ou dependências")
    p.add_argument("id")
    p.add_argument("--status", choices=[s for s in STATUSES if s not in ("running", "review")])
    p.add_argument("--reason", default="")
    p.add_argument("--depends-on", nargs="*")
    sub.add_parser("report", help="regenera report.yml")
    args = ap.parse_args(argv)
    compat.utf8_output()
    try:
        store = Store(args.project or find_project())
        if args.cmd in ("plan", "report") and store.dir.is_dir():
            lock = store.lock()
            if lock:
                with lock:
                    store.recover()
        if args.cmd == "create":
            out = create(store, args)
        elif args.cmd == "exec":
            out = execute(store, args.id, args.force)
        elif args.cmd == "set":
            out = set_fields(store, args)
        elif args.cmd == "report":
            write_report(store)
            out = {"report": str(store.dir / "report.yml")}
        else:
            out = plan(store)
            write_report(store)
    except TaskError as e:
        print(f"erro: {e}", file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
