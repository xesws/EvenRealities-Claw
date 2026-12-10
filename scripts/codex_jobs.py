"""Trusted local queue consumer. Only this process talks to Docker."""
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from urllib.request import Request, urlopen
import zipfile

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "gateway"))
from lens_agent.workspace import SKIP_DIRS, is_secret_path

IMAGE = "lens-codex:0.174.0"
LIMIT = 30 * 1024**2
log = logging.getLogger("codex-jobs")


def credentials():
    key = os.environ.get("LENS_CODEX_API_KEY")
    if key:
        return {"kind": "api", "token": key}
    path = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "auth.json"
    if not path.is_file():
        return None
    auth = json.loads(path.read_text())
    tokens = auth.get("tokens") or {}
    if tokens.get("access_token") and tokens.get("account_id"):
        return {"kind": "chatgpt", "token": tokens["access_token"], "account": tokens["account_id"]}
    if auth.get("OPENAI_API_KEY"):
        return {"kind": "api", "token": auth["OPENAI_API_KEY"]}
    return None


def worker_model():
    model = os.environ.get("LENS_CODEX_MODEL")
    if model:
        return model
    config = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
    if config.is_file():
        try:
            import tomllib
            model = tomllib.loads(config.read_text()).get("model")
        except ImportError:
            # On Python 3.10 only inspect the top-level model, before the first table.
            header = re.split(r"(?m)^\s*\[", config.read_text(), maxsplit=1)[0]
            match = re.search(r"""(?m)^model\s*=\s*["']([\w.-]+)["']""", header)
            model = match.group(1) if match else None
    return model if isinstance(model, str) else None


def write_credential(folder, credential):
    temporary = folder / "upstream.tmp"
    temporary.write_text(json.dumps(credential))
    temporary.chmod(0o600)
    temporary.replace(folder / "upstream.json")


def snapshot(root, project, dest):
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as archive:
        if not project:
            return
        allowed = json.loads((root / "workspace.json").read_text())["write"]
        if project not in allowed or not re.fullmatch(r"[\w-][\w. -]{0,95}", project):
            raise ValueError("Project is outside the configured workspace")
        source = root.parent / project
        if source.resolve() != source or is_secret_path(Path(project)):
            raise ValueError("Invalid source directory")
        total = count = 0
        flags = os.O_RDONLY | os.O_NOFOLLOW
        fd = os.open(source, flags | os.O_DIRECTORY)
        try:
            for folder, dirs, files, dir_fd in os.fwalk(".", dir_fd=fd):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".") and not is_secret_path(Path(d))]
                for name in files:
                    path = Path(folder, name)
                    if name.startswith(".") or is_secret_path(path):
                        continue
                    info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        continue
                    with os.fdopen(os.open(name, flags | os.O_NONBLOCK, dir_fd=dir_fd), "rb") as src:
                        actual = os.fstat(src.fileno())
                        if not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1:
                            continue
                        if actual.st_size > LIMIT - total or count >= 4096:
                            raise ValueError("Project exceeds the 30 MiB or 4096 file snapshot limit")
                        data = src.read(actual.st_size + 1)
                        if len(data) != actual.st_size:
                            raise ValueError("Project changed while taking its snapshot")
                        archive.writestr(path.as_posix(), data)
                        count += 1
                        total += len(data)
        finally:
            os.close(fd)


class Supervisor:
    def __init__(self, root, project):
        self.root = root
        self.project = project
        self.endpoint = "http://127.0.0.1:" + os.environ.get("LENS_AGENT_PORT", "18790") + "/internal/jobs"
        self.reconcile = True
        self.token = (root / "agent/jobs.secret").read_text().strip()

    def rpc(self, action, **params):
        request = Request(self.endpoint, json.dumps(dict(action=action, **params)).encode(),
                          {"Content-Type": "application/json", "Authorization": "Bearer " + self.token})
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    def create(self, name, job, dest):
        source = self.root / "job-inputs" / job["id"]
        source.mkdir(parents=True, exist_ok=True)
        dest.mkdir(parents=True, exist_ok=True)
        snapshot(self.root, job["project"], source / "project.zip")
        (source / "task.json").write_text(json.dumps({"prompt": job["prompt"],
            "model": worker_model()}))
        uid, gid = os.getuid(), os.getgid()
        output = []
        for file in ("result.txt", "delivery.zip"):
            path = dest / file
            path.write_bytes(b"")
            output += ["-v", f"{path}:/out/{file}"]
        subprocess.run(["docker", "create", "--name", name, "--label", "lens.worker=" + self.project,
            "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--security-opt", "seccomp=" + str(REPO / "deploy/codex-worker/seccomp.json"),
            "--init", "--user", f"{uid}:{gid}", "--pids-limit", "128", "--memory", "768m", "--cpus", "1",
            "--ulimit", "fsize=33554432:33554432", "--log-driver", "none", "--tmpfs", f"/work:uid={uid},gid={gid},size=256m",
            "--tmpfs", f"/tmp:uid={uid},gid={gid},size=128m", "-e", "HOME=/tmp",
            "-e", "CODEX_HOME=/tmp/codex", "-v", f"{source}:/input:ro",
            "-v", self.project + "_model-relay:/relay:ro", *output,
            IMAGE, "python", "/opt/lens-worker/run.py"], check=True, stdout=subprocess.DEVNULL, timeout=60)

    def tick(self):
        active = self.rpc("claim")["jobs"]
        if not active and not self.reconcile:
            return
        containers = subprocess.check_output(["docker", "ps", "-a", "--filter", "label=lens.worker=" + self.project,
            "--format", "{{.Names}} {{.State}}"], text=True, timeout=15)
        states = dict(line.split() for line in containers.splitlines())
        for job in active:
            jid = job["id"]
            if not re.fullmatch("[0-9a-f]{32}", jid):
                raise ValueError("Invalid job identifier")
            name = self.project + "-" + jid
            state = states.pop(name, None)
            dest = self.root / "job-deliveries" / jid
            if time.time() - job["started"] > 1800:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)
                self.rpc("finish", id=jid, status="failed", result="Codex task timed out after 30 minutes.")
            elif state in ("exited", "dead"):
                code = subprocess.check_output(["docker", "inspect", "-f", "{{.State.ExitCode}}", name], text=True).strip()
                with (dest / "result.txt").open("rb") as file:
                    result = file.read(96000).decode(errors="replace").strip()
                ok = code == "0" and bool(result)
                self.rpc("finish", id=jid, status="complete" if ok else "failed",
                         result=result or f"Worker exited with code {code}", delivered=(dest / "delivery.zip").stat().st_size > 0)
            elif not state and job["status"] == "running":
                self.rpc("finish", id=jid, status="failed", result="Worker container was removed")
            else:
                if not state:
                    try:
                        self.create(name, job, dest)
                    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
                        self.rpc("finish", id=jid, status="failed", result=str(exc)[:500] if isinstance(exc, ValueError)
                                 else "Could not prepare the Codex sandbox")
                        shutil.rmtree(self.root / "job-inputs" / jid, ignore_errors=True)
                        continue
                if not state or state == "created":
                    started = subprocess.run(["docker", "start", name], capture_output=True, timeout=30)
                    if started.returncode:
                        self.rpc("finish", id=jid, status="failed", result="Docker could not start the job container")
                        continue
                if job["status"] == "starting":
                    self.rpc("started", id=jid)
        for name in states:
            jid = name.removeprefix(self.project + "-")
            if re.fullmatch("[0-9a-f]{32}", jid):
                subprocess.run(["docker", "rm", "-f", name], check=True, stdout=subprocess.DEVNULL, timeout=30)
                shutil.rmtree(self.root / "job-inputs" / jid, ignore_errors=True)
                (self.root / "job-deliveries" / jid / "result.txt").unlink(missing_ok=True)
        self.reconcile = bool(active)

    def serve(self, credentials_dir):
        lock_path = self.root / "worker.lock"
        with lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            previous = None
            while not (self.root / "worker.stop").exists():
                try:
                    current = credentials()
                    if current != previous:
                        write_credential(credentials_dir, current or {})
                        previous = current
                    self.tick()
                except Exception as exc:
                    log.warning("Queue poll failed (%s)", type(exc).__name__)
                time.sleep(2)


if __name__ == "__main__":
    os.umask(0o077)
    Supervisor(Path(sys.argv[1]), sys.argv[2]).serve(Path(sys.argv[3]))
