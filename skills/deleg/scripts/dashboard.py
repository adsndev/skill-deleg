#!/usr/bin/env python3
"""Dashboard local da skill /deleg, único para todos os projetos do índice.

Somente leitura: nunca grava em .deleg/ nem pega a trava.
"""
import argparse
import errno
import json
import sys
import unicodedata
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import compat  # noqa: E402
import metrics  # noqa: E402
import orchestrate  # noqa: E402
import task  # noqa: E402

APP = "deleg-dashboard"
PAGE = Path(__file__).resolve().parent.parent / "templates/dashboard.html"
CHECK_MARK = "**Conferência ("
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                               "script-src 'unsafe-inline'; connect-src 'self'; "
                               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}


def name_order(project):
    """Ordem alfabética pelo nome, sem diferenciar maiúsculas nem acentos; o caminho desempata."""
    name = unicodedata.normalize("NFKD", project["name"].casefold())
    return "".join(c for c in name if not unicodedata.combining(c)), project["path"]


def lock_held(store, proc_locks="/proc/locks"):
    """True/False se há um exec com a trava; None se não der para saber (fora do Linux).

    Consulta /proc/locks em vez de tentar a trava, o que faria um exec simultâneo ser recusado.
    """
    try:
        inode = str((store.dir / ".lock").stat().st_ino)
    except OSError:
        return False
    try:
        lines = Path(proc_locks).read_text().splitlines()
    except OSError:
        return None
    # "1: FLOCK ADVISORY WRITE <pid> <maj>:<min>:<inode> 0 EOF"; "->" marca quem só espera.
    return any("FLOCK" in f and "->" not in f and any(x.split(":")[2:] == [inode] for x in f)
               for f in map(str.split, lines))


def last_result(body):
    """Resultado do README ou, se houve conferência, só a última."""
    _, found, result = body.rpartition(task.RESULT_HEADING)
    if not found:
        return ""
    _, checked, tail = result.rpartition(CHECK_MARK)
    return ((checked + tail).replace("**", "", 2) if checked else result).strip()


def diagram(playbook):
    """Fases de um playbook já resolvido, com o destino de cada outcome."""
    ids = [p["id"] for p in playbook["phases"]]
    phases = []
    for i, p in enumerate(playbook["phases"]):
        following = ids[i + 1] if i + 1 < len(ids) else "end"
        phases.append({
            **{k: p.get(k) for k in ("id", "model", "approval", "max_visits", "max_retries",
                                     "timeout_min", "max_budget_usd")},
            "links": [{"outcome": k, "when": o["when"],
                       "to": following if o["goto"] == "next" else o["goto"]}
                      for k, o in p["outcomes"].items()]})
    return {"id": playbook["id"], "name": playbook.get("name") or playbook["id"],
            "max_cost_usd": playbook.get("max_cost_usd"), "phases": phases}


CONFIGS = {}  # caminho -> (versão do arquivo, conteúdo): a página consulta a cada 2 s


def read_config(store):
    """Regras e playbooks em vigor no projeto, ou o erro que impede de usá-los."""
    path = orchestrate.config_path(store)
    try:
        info = path.stat()
        version = info.st_mtime_ns, info.st_size, info.st_ino
    except OSError:
        version = None
    cached = CONFIGS.get(path)
    if version and cached and cached[0] == version:
        return path, cached[1]
    try:
        config = orchestrate.load_config(store)
        out = {"error": None, "rules": config["rules"],
               "playbooks": [diagram(p) for p in config["playbooks"].values()]}
    except task.TaskError as e:
        out = {"error": str(e), "rules": [], "playbooks": []}
    CONFIGS[path] = version, out
    return path, out


def build_flows(stores):
    """Diagramas e passagens por arquivo de configuração.

    Projetos com orchestration.yaml próprio ficam à parte: podem ter playbooks diferentes com o
    mesmo nome.
    """
    groups = {}
    for store in stores:
        path, config = read_config(store)
        group = groups.setdefault(path, {"config": config, "projects": [], "flows": [], "runs": []})
        group["projects"].append(str(store.project))
        group["flows"] += store.log.snapshot("flows").values()
        group["runs"] += [r for runs in store.log.snapshot("runs").values() for r in runs.values()]
    return {"groups": [{"path": str(path), "projects": g["projects"], **g["config"],
                        "passages": metrics.passages(g["flows"], g["runs"])}
                       for path, g in groups.items()]}


def read_flow(store, tid, full=False):
    """Situação do flow gravada por orchestrate.py; None se não há ou se está ilegível."""
    folder = store.dir / tid
    try:
        state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
        playbook = json.loads((folder / "playbook.json").read_text(encoding="utf-8"))
        flow = {"playbook": state["playbook"], "status": state["status"], "phase": state["phase"],
                "phases": [p["id"] for p in playbook["phases"]], "pause": state["pause"],
                "max_cost_usd": state["max_cost_usd"]}
        flow["timeout_min"] = next((p.get("timeout_min") for p in playbook["phases"]
                                    if p["id"] == state["phase"]), None)
        if full:
            flow["diagram"] = diagram(playbook)
            flow["passages"] = metrics.passages(
                [store.log.snapshot("flows", (tid, state.get("flow")))])
            flow["history"] = []
            for h in state["history"]:
                path = folder / "phases" / Path(h["file"]).name
                text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
                flow["history"].append({"number": h["number"], "phase": h["phase"],
                                        "outcome": h["outcome"], "text": text or h["summary"]})
        return flow
    except (OSError, ValueError, KeyError, TypeError):
        return None


def build_state(store):
    held = lock_held(store)
    loaded, _ = store.load_all()
    report, plan = task.build_report(store), task.plan(store)
    if held is False:  # um exec pode ter começado entre a consulta e a leitura
        held = lock_held(store)
    waiting = {w["id"]: w for w in plan["waiting"]}
    invalid = {tid: msg.removeprefix(f"{tid}: ") for tid, msg in plan["invalid"].items()}

    tasks = []
    for row in report["tasks"]:
        tid, status = row["task_id"], row["status"]
        full = loaded.get(tid)
        if full is None:  # surgiu durante a leitura: entra na próxima atualização
            continue
        wait = waiting.get(tid, {})
        row.update(cycle=wait.get("cycle", False),
                   missing=wait.get("missing", []), orphan=status == "running" and held is False,
                   started_at=None, agent=None, attention=None, flow=read_flow(store, tid))
        if status == "running":
            runs = store.runs(tid)
            last = runs[-1] if runs else {}
            row["started_at"] = last.get("started_at")
            if last.get("status") == "running":
                row["agent"] = {k: last.get(k) for k in ("phase", "model", "max_budget_usd")}
        if tid in invalid:
            row["attention"] = invalid[tid]
        elif row["orphan"]:
            row["attention"] = "Possivelmente interrompida: nenhum processo está com a trava."
        elif row["cycle"]:
            row["attention"] = "Faz parte de um ciclo de dependências."
        elif row["missing"]:
            row["attention"] = "Dependência inexistente: " + ", ".join(row["missing"])
        elif status == "blocked":
            row["attention"] = full["blocked_reason"] or "Sem motivo informado."
        elif status in ("review", "failed"):
            row["attention"] = last_result(full["body"]) or "Sem resultado registrado."
        if status == "pending":
            row["column"] = "todo"
        else:  # running, review, blocked e failed já começaram: ficam em doing
            row["column"] = "done" if status == "done" else "doing"
        tasks.append(row)
    broken = [{"task_id": tid, "error": msg} for tid, msg in invalid.items() if tid not in loaded]
    for item in (*tasks, *broken):  # ids se repetem entre projetos
        item["project"] = str(store.project)
    return {"summary": report["summary"], "tasks": tasks, "invalid": broken}


def merge_states(states):
    summary = dict.fromkeys(("total", *task.STATUSES, "cost_usd", "runs_with_unknown_cost",
                             "removed_tasks", "removed_cost_usd"), 0)
    for state in states:
        for k, v in state["summary"].items():
            summary[k] = round(summary[k] + v, 6)
    return {"updated_at": task.now(), "summary": summary,
            "tasks": [t for s in states for t in s["tasks"]],
            "invalid": [t for s in states for t in s["invalid"]]}


def build_metrics(store):
    return metrics.summarize(store.log, store.ids())


def build_detail(store, tid):
    if tid not in store.ids():
        old = store.removed().get(tid)
        return old and {"task_id": tid, "title": old.get("title") or "", "removed": True,
                        "status": old.get("status"), "playbook": old.get("playbook"),
                        "error": None, "readme": "", "runs": store.runs(tid), "flow": None}
    out = {"task_id": tid, "title": "", "status": None, "error": None,
           "readme": store.readme(tid).read_text(encoding="utf-8", errors="replace"),
           "runs": store.runs(tid),
           "flow": read_flow(store, tid, full=True)}
    try:
        meta = store.load(tid)
        out.update(title=meta["title"], status=meta["status"], readme=meta["body"].strip(),
                   allowed_tools=meta["allowed_tools"], playbook=meta["playbook"])
    except task.TaskError as e:
        out["error"] = str(e)
    return out


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        port = self.server.server_address[1]
        # Impede que um site externo leia os dados via DNS rebinding.
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return self.reply(403, {"error": "Host não permitido"})
        url = urlsplit(self.path)
        path = unquote(url.path)
        try:
            if path == "/":
                return self.reply(200, PAGE.read_bytes(), "text/html")
            if path == "/api/projects":
                projects = [{"path": p, "name": Path(p).name} for p in self.server.projects()]
                return self.reply(200, {"app": APP, "projects": sorted(projects, key=name_order)})
            # Sem ?project=, estado e métricas somam todos os projetos.
            stores = self.server.pick(parse_qs(url.query).get("project", [None])[0])
            if stores is None:
                return self.reply(404, {"error": "projeto não encontrado"})
            if path == "/api/state":
                return self.reply(200, merge_states([build_state(s) for s in stores]))
            if path == "/api/metrics":
                return self.reply(200, metrics.merge(
                    {str(s.project): build_metrics(s) for s in stores}))
            if path == "/api/flows":
                return self.reply(200, build_flows(stores))
            if path.startswith("/api/tasks/") and "project=" in url.query:
                detail = build_detail(stores[0], path.removeprefix("/api/tasks/"))
                if detail:
                    return self.reply(200, detail)
            return self.reply(404, {"error": "não encontrado"})
        except ConnectionError:
            pass  # o navegador fechou a página
        except Exception as e:
            self.reply(500, {"error": f"{type(e).__name__}: {e}"})

    def reply(self, code, body, kind="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8", "replace")
        self.send_response(code)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # No Windows essa opção deixaria dois servidores na mesma porta.
    allow_reuse_address = not compat.WINDOWS

    def __init__(self, address, store):
        super().__init__(address, Handler)
        self.store = store  # projeto em que foi aberto; None se fora de um
        self.stores = {str(store.project): store} if store else {}  # preserva o cache das métricas

    def projects(self):
        """Caminhos que podem ser servidos: os do índice e o projeto em que foi aberto.

        Este só faz falta se não foi possível gravar o índice.
        """
        paths = task.known_projects()
        if self.store and self.store.dir.is_dir() and str(self.store.project) not in paths:
            paths.append(str(self.store.project))
        return paths

    def pick(self, path=None):
        """O projeto pedido ou, sem `path`, todos; None se não puder ser servido."""
        paths = self.projects()
        if path is not None:
            if path not in paths:
                return None
            paths = [path]
        return [self.stores.setdefault(p, task.Store(p)) for p in paths]


def make_server(store, port):
    return Server(("127.0.0.1", port), store)


def already_serving(port, project=None):
    """True se a porta já é de um dashboard da skill que mostra `project`."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/api/projects", timeout=3) as r:
            data = json.load(r)
        return data["app"] == APP and (
            project is None or project in [p["path"] for p in data["projects"]])
    except (OSError, ValueError, KeyError, TypeError):
        return False


def open_browser(url):
    if not webbrowser.open(url):
        print(f"aviso: não foi possível abrir o navegador; acesse {url}", file=sys.stderr)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project", help="raiz do projeto (padrão: detectada a partir da pasta atual)")
    ap.add_argument("--port", type=int, default=8765, help="0 escolhe uma porta livre")
    ap.add_argument("--open", action="store_true",
                    help="abre no navegador; se a porta for de outro programa, usa uma livre")
    args = ap.parse_args(argv)
    compat.utf8_output()
    try:
        store = task.Store(args.project or task.find_project())
    except task.TaskError as e:  # fora de um projeto, mostra os que já foram usados
        if not task.known_projects():
            print(f"erro: {e}", file=sys.stderr)
            return 1
        store = None
    if store and not store.project.is_dir():
        print(f"erro: projeto não encontrado: {store.project}", file=sys.stderr)
        return 1
    project = str(store.project) if store and store.dir.is_dir() else None
    if project:
        task.register(store)
    try:
        try:
            server = make_server(store, args.port)
        except OSError as e:
            if not args.open or e.errno not in (errno.EADDRINUSE, errno.EACCES):
                raise
            if already_serving(args.port, project):
                url = f"http://127.0.0.1:{args.port}"
                print(f"Dashboard já estava rodando: {url}", flush=True)
                open_browser(url)
                return 0
            server = make_server(store, 0)
    except (OSError, OverflowError) as e:
        print(f"erro: não foi possível abrir a porta {args.port}: {e}. Tente --port.",
              file=sys.stderr)
        return 1
    url = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"Dashboard: {url}", flush=True)
    if args.open:  # a porta já aceita conexões: a página espera o serve_forever abaixo
        open_browser(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
