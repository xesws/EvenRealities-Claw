"""One Docker job. The only outgoing model connection uses the mounted Unix socket."""
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import zipfile

WORK = Path("/work")
OUTPUT = Path("/out")
MAX_BYTES = 30 * 1024**2


def deliver():
    files = []
    size = 0
    for folder, dirs, names in os.walk(WORK):
        dirs[:] = [name for name in dirs if not name.startswith(".") and name not in
                   {"node_modules", "__pycache__", "venv"}]
        for name in names:
            path = Path(folder, name)
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or name.startswith(".") or info.st_nlink != 1:
                continue
            size += info.st_size
            if size > MAX_BYTES or len(files) >= 4096:
                raise ValueError("Delivery exceeds the 30 MiB or 4096 file limit")
            files.append(path)
    if files:
        with zipfile.ZipFile(OUTPUT / "delivery.zip", "w", zipfile.ZIP_DEFLATED) as archive:
            for path in files:
                archive.write(path, path.relative_to(WORK))


def main():
    task = json.loads(Path("/input/task.json").read_text())
    with zipfile.ZipFile("/input/project.zip") as archive:
        archive.extractall(WORK)
    Path(os.environ["CODEX_HOME"]).mkdir(exist_ok=True)
    bridge = subprocess.Popen(["socat", "TCP4-LISTEN:8000,bind=127.0.0.1,reuseaddr,fork",
                               "UNIX-CONNECT:/relay/model.sock"])
    try:
        cmd = ["codex", "exec", "--ephemeral", "--ignore-user-config", "--ignore-rules",
               "--skip-git-repo-check", "--sandbox", "danger-full-access", "--json",
               *(["-m", task["model"]] if task.get("model") else []),
               "-c", 'model_provider="lens"', "-c", 'model_providers.lens.name="Lens relay"',
               "-c", 'model_providers.lens.base_url="http://127.0.0.1:8000/v1"',
               "-c", 'model_providers.lens.wire_api="responses"',
               "-c", 'model_reasoning_effort="medium"', "-o", "/tmp/answer", "-"]
        with tempfile.TemporaryFile() as events:
            result = subprocess.run(cmd, input=task["prompt"].encode(), stdout=events)
            if result.returncode:
                message = f"Codex CLI exited with status {result.returncode}"
                events.seek(max(0, events.tell() - 16000))
                for line in events:
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if event.get("type") == "turn.failed":
                        message = event.get("error", {}).get("message") or message
                raise ValueError(message[:1000])
        with open("/tmp/answer") as answer:
            summary = answer.read(24000).strip()
        if not summary:
            raise ValueError("Codex CLI returned an empty result")
        deliver()
        (OUTPUT / "result.txt").write_text(summary)
    finally:
        bridge.terminate()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        (OUTPUT / "result.txt").write_text(str(exc)[:1000])
        raise SystemExit(1)
