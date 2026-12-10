#!/usr/bin/env python3
"""Start the sandboxed Lens services and provision their local state."""
from __future__ import annotations

import argparse
import hashlib
import fcntl

import codex_jobs
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
KEYS = {
    "LENS_BOOTSTRAP_SESSIONS_KEY": ("sessions", "agent/sessions.db"),
    "LENS_BOOTSTRAP_MEMORY_KEY": ("memory", "memory/memory.db"),
    "LENS_BOOTSTRAP_MEMORY_TOKEN": ("memory-token", ""),
}


def private_directory(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"State directory cannot be a symlink: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def create_once(path: Path, value: bytes) -> bytes:
    if path.is_symlink():
        raise ValueError(f"Credential cannot be a symlink: {path}")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as file:
            file.write(value)
    return path.read_bytes()


def persistent_key(root: Path, name: str, db_file: str) -> str:
    key_id = hashlib.sha256(os.fsencode(root)).hexdigest()[:20]
    if sys.platform == "darwin":
        account = f"lens-personal/{key_id}/{name}"
        args = ["security", "find-generic-password", "-a", account, "-s", "Lens Personal Agent", "-w"]
        result = subprocess.run(args, capture_output=True, text=True)
        if result.returncode == 0:
            return result.stdout.strip()
        if result.returncode != 44 or (db_file and (root / db_file).exists()):
            raise ValueError(f"Could not read the {name} key from macOS Keychain")
        value = secrets.token_hex(32)
        subprocess.run(["security", "add-generic-password", "-a", account,
                        "-s", "Lens Personal Agent", "-w", value], check=True)
        return value
    key_parent = Path.home() / ".config/lens-personal"
    private_directory(key_parent)
    folder = key_parent / key_id
    private_directory(folder)
    path = folder / f"{name}.key"
    if not path.exists() and db_file and (root / db_file).exists():
        raise ValueError(f"Existing encrypted database has no {name} key")
    return create_once(path, secrets.token_hex(32).encode()).decode().strip()


def provision_secrets(directory: Path, env: dict) -> None:
    private_directory(directory)
    env.setdefault("LENS_GOOGLE_PLACES_KEY", "")
    names = {
        "google_places_key": "LENS_GOOGLE_PLACES_KEY",
        "llm_api_key": "LENS_BOOTSTRAP_LLM_KEY",
        "agent_token": "LENS_BOOTSTRAP_AGENT_TOKEN",
        "memory_token": "LENS_BOOTSTRAP_MEMORY_TOKEN",
        "sessions_db_key": "LENS_BOOTSTRAP_SESSIONS_KEY",
        "memory_db_key": "LENS_BOOTSTRAP_MEMORY_KEY",
    }
    for file, variable in names.items():
        fd, temporary = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(env.pop(variable))
            os.replace(temporary, directory / file)
        finally:
            Path(temporary).unlink(missing_ok=True)


def migrate(source: Path, target: Path, names: tuple[str, ...]) -> None:
    for name in names:
        old, new = source / name, target / name
        if old.is_file() and not new.exists():
            create_once(new, old.read_bytes())


def prepare(root: Path, dev: Path, env: dict, gateway_source: Path | None) -> None:
    for directory in (
        root, root / "agent", root / "memory", root / "gateway", root / "logs",
        root / "logs/agent", root / "logs/memory", root / "logs/gateway",
        root / "mask", root / "mask/empty",
    ):
        private_directory(directory)
    migrate(Path.home() / ".lens-agent", root / "agent", ("lists.json", "reminders.json"))
    if gateway_source is not None:
        migrate(gateway_source.expanduser(), root / "gateway",
                ("config.json", "devices.json", "jwt.secret", "control.secret"))
    private_directory(root / "job-deliveries")
    create_once(root / "agent/jobs.secret", secrets.token_hex(32).encode())
    token = create_once(root / "gateway/agent-auth.secret", secrets.token_hex(32).encode())
    env["LENS_BOOTSTRAP_AGENT_TOKEN"] = token.decode().strip()

    config_path = root / "workspace.json"
    config = json.loads(create_once(config_path, b'{"write": []}\n'))
    projects = config["write"]
    if not isinstance(projects, list) or any(not isinstance(p, str) for p in projects):
        raise ValueError("workspace.json write must be a list of project paths")
    mounts = []
    write_roots = []
    for project in projects:
        path = (dev / project).resolve(strict=True)
        if (not path.is_dir() or path == dev or not path.is_relative_to(dev)
                or path.is_relative_to(root) or root.is_relative_to(path)):
            raise ValueError(f"Invalid writable project: {project}")
        if any(part.startswith(".lens-personal") for part in path.relative_to(dev).parts):
            raise ValueError(f"Invalid writable project: {project}")
        container_path = "/workspace/" + path.relative_to(dev).as_posix()
        mounts.append({"type": "bind", "source": str(path), "target": container_path})
        write_roots.append(container_path)

    empty_file = root / "mask/empty-file"
    create_once(empty_file, b"")
    for candidate in dev.glob(".lens-personal*"):
        if candidate.is_dir() and not candidate.is_symlink():
            mounts.append({"type": "bind", "source": str(root / "mask/empty"),
                           "target": f"/workspace/{candidate.name}", "read_only": True})
    locations = [REPO, *((dev / project).resolve() for project in projects)]
    for location in set(locations):
        if not location.is_relative_to(dev):
            continue
        for file in location.glob(".env*"):
            if file.is_file() and file.name not in (".env.example", ".env.sample", ".env.template", ".env.dist"):
                mounts.append({"type": "bind", "source": str(empty_file),
                               "target": "/workspace/" + file.relative_to(dev).as_posix(), "read_only": True})
    env["LENS_CONTAINER_WRITE_ROOTS"] = ":".join(write_roots)
    cwd = config.get("cwd")
    if cwd is not None:
        if not isinstance(cwd, str) or not cwd.strip():
            raise ValueError("workspace.json cwd must be a writable project directory")
        path = (dev / cwd).resolve(strict=True)
        if not path.is_dir() or not path.is_relative_to(dev):
            raise ValueError(f"Invalid workspace cwd: {cwd}")
        target = Path("/workspace") / path.relative_to(dev)
        if not any(target.is_relative_to(project) for project in write_roots):
            raise ValueError(f"workspace.json cwd is outside the writable projects: {cwd}")
        env["LENS_CONTAINER_CWD"] = str(target)
    elif REPO.is_relative_to(dev):
        env.setdefault("LENS_CONTAINER_CWD", "/workspace/" + REPO.relative_to(dev).as_posix())
    override = root / "workspace.compose.json"
    temporary = override.with_suffix(".tmp")
    if temporary.is_symlink() or override.is_symlink():
        raise ValueError("Unexpected symlink in local Compose configuration")
    temporary.write_text(json.dumps({"services": {"agent": {"volumes": mounts}}}))
    temporary.replace(override)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("up", "down", "check"))
    parser.add_argument("--migrate-gateway", type=Path)
    args = parser.parse_args()

    os.umask(0o077)
    dev = (Path.home() / "dev").resolve()
    root = Path(os.environ.get("LENS_PERSONAL_ROOT", str(dev / ".lens-personal"))).expanduser()
    if root.is_symlink() or root.absolute().parent != dev or not root.name.startswith(".lens-personal"):
        raise ValueError("LENS_PERSONAL_ROOT must be a .lens-personal directory directly under ~/dev")
    env = dict(os.environ, LENS_PERSONAL_ROOT=str(root), LENS_DEV_DIR=str(dev),
               LENS_UID=str(os.getuid()), LENS_GID=str(os.getgid()))
    if "TZ" not in env:
        marker = "/zoneinfo/"
        env["TZ"] = str(Path("/etc/localtime").resolve()).partition(marker)[2] or "UTC"
    if env["LENS_UID"] == "0":
        raise ValueError("Run the launcher as your regular user")
    project = "lens-personal-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
    runtime_parent = Path(env.get("XDG_RUNTIME_DIR") or "/tmp").resolve()
    secret_dir = runtime_parent / f"{project}-{os.getuid()}"
    env["LENS_SECRET_DIR"] = str(secret_dir)
    compose = ["docker", "compose", "-p", project, "-f", str(REPO / "deploy/lens-personal.compose.yaml")]
    if args.command != "down":
        subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], check=True)
        if args.command == "up":
            prepare(root, dev, env, args.migrate_gateway)
            for variable, (name, db_file) in KEYS.items():
                if not env.get(variable):
                    env[variable] = persistent_key(root, name, db_file)
    if (override := root / "workspace.compose.json").exists():
        compose.extend(("-f", str(override)))
    env["LENS_BOOTSTRAP_LLM_KEY"] = (
        env.get("LENS_LLM_API_KEY") or env.get("OPENAI_API_KEY") or env.get("DEEPSEEK_API_KEY") or ""
    )
    if args.command == "up" and not env["LENS_BOOTSTRAP_LLM_KEY"]:
        raise ValueError("Set LENS_LLM_API_KEY or OPENAI_API_KEY before starting Lens")
    credential = codex_jobs.credentials() if args.command == "up" else None
    if args.command in ("up", "down") and root.is_dir():
        (root / "worker.stop").touch()
        with (root / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
    if args.command == "down":
        workers = subprocess.check_output(["docker", "ps", "-aq", "--filter", "label=lens.worker=" + project],
                                          text=True).split()
        if workers:
            subprocess.run(["docker", "rm", "-f", *workers], check=True)
        compose.extend(["--profile", "codex"])
    if args.command == "up":
        if not env.get("LENS_GOOGLE_PLACES_KEY"):
            profile_id = hashlib.sha256(os.fsencode(root)).hexdigest()[:20]
            default_key = Path.home() / ".config/lens-personal" / profile_id / "google_places_key"
            key_path = Path(env.get("LENS_GOOGLE_PLACES_KEY_FILE") or default_key).expanduser()
            if key_path.is_file():
                env["LENS_GOOGLE_PLACES_KEY"] = key_path.read_text().strip()
        provision_secrets(secret_dir, env)
        if credential:
            private_directory(secret_dir / "codex")
            codex_jobs.write_credential(secret_dir / "codex", credential)
            subprocess.run(["docker", "build", "-t", codex_jobs.IMAGE, str(REPO / "deploy/codex-worker")],
                           check=True)
            compose.extend(["--profile", "codex"])
            env["LENS_JOB_TOKEN_PATH"] = "/state/jobs.secret"
    commands = {
        "up": ["up", "-d", "--build", "--force-recreate", "--wait"],
        "down": ["down"],
        "check": ["config", "--quiet"],
    }
    subprocess.run(compose + commands[args.command], check=True, env=env)
    if credential:
        (root / "worker.stop").unlink(missing_ok=True)
        with (root / "logs/worker.log").open("a") as log:
            subprocess.Popen([sys.executable, str(REPO / "scripts/codex_jobs.py"), str(root), project,
                              str(secret_dir / "codex")], env=env, start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    if args.command == "down" and secret_dir.is_dir() and not secret_dir.is_symlink():
        shutil.rmtree(secret_dir)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
