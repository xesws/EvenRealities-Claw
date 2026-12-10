"""Background scenarios: retry a submission, saturate the queue, collect after reconnect,
reject cross-device access, and snapshot an authorized project containing sensitive files."""
import importlib.util
import json
import os
from pathlib import Path
import zipfile

import pytest

from lens_agent import jobs
from lens_agent.sessions import Sessions
from lens_agent.progress import HudProgress
from lens_gateway.device.hud import HudDevice
from lens_gateway.formatting import text_width
from tests.test_device import make_config


async def test_concurrency_retry_delivery_and_owner_after_restart(tmp_path):
    path = tmp_path / "sessions.db"
    db = Sessions(path, "ab" * 32)
    cid = db.open("lens:a")
    ids = []
    for turn in range(1, 5):
        ctx = jobs.JobContext(db, "lens:a", cid, turn, str(turn))
        task = jobs.submit(db, ctx, "Write hello.txt", "")
        assert jobs.submit(db, ctx, "Write hello.txt", "") == task
        ids.append(task["id"])
    claimed = jobs.worker(db, {"action": "claim"})["jobs"]
    assert [j["id"] for j in claimed] == ids[:3]
    for job in claimed:
        jobs.worker(db, {"action": "started", "id": job["id"]})
    assert jobs.summary(db, "lens:a")["groups"]["running"] == {"count": 3, "turn": 3}
    jobs.worker(db, {"action": "finish", "status": "complete", "result": "ok", "delivered": True, "id": ids[0]})
    await db.close()

    db = Sessions(path, "ab" * 32)
    assert {j["id"] for j in jobs.worker(db, {"action": "claim"})["jobs"]} == set(ids[1:])
    with pytest.raises(ValueError):
        jobs.detail(db, "lens:b", ids[0], True)
    assert jobs.summary(db, "lens:b")["groups"] == {}
    assert jobs.snapshot(db, "lens:a")["counts"]["complete"] == 1
    assert jobs.detail(db, "lens:a", ids[0], True)["delivered"]
    assert jobs.snapshot(db, "lens:a")["counts"]["complete"] == 0
    await db.close()


def test_source_snapshot_skips_secret_link_and_rejects_unlisted_projects(tmp_path):
    script = Path(__file__).resolve().parents[2] / "scripts/codex_jobs.py"
    spec = importlib.util.spec_from_file_location("supervisor", script)
    supervisor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(supervisor)
    root = tmp_path / ".lens-personal"
    root.mkdir()
    project = tmp_path / "demo"
    project.mkdir()
    (root / "workspace.json").write_text(json.dumps({"write": ["demo"]}))
    log = root / "core.log"
    log.write_text("private")
    (project / "link").symlink_to(log)
    os.link(log, project / "hardlink")
    (project / ".env").write_text("private")
    (project / "hello.py").write_text("print(42)")
    archive = tmp_path / "snapshot.zip"
    supervisor.snapshot(root, "demo", archive)
    with zipfile.ZipFile(archive) as files:
        assert files.namelist() == ["hello.py"]
    for denied in (".lens-personal", "../demo", "other"):
        with pytest.raises(ValueError):
            supervisor.snapshot(root, denied, archive)


def test_badges_preserve_body_and_fit_with_all_states():
    hud = HudDevice("a", make_config())
    hud.progress = HudProgress(4, 1, 1700, 1000000)
    hud.job_groups = {"running": {"turn": 1, "count": 3}, "complete": {"turn": 1, "count": 2}}
    hud.emit_idle()
    foot = hud.current_frame["containers"]["foot"]
    assert "[3]T1-RUN" in foot and "[2]T1-OK" in foot
    hud.job_groups = {status: {"turn": 20000, "count": 1000} for status in jobs.TERMINAL + ("running", "queued")}
    hud.refresh_progress()
    assert text_width(hud.current_frame["containers"]["foot"]) <= hud.layout.foot.inner_width
    assert hud.current_frame["containers"]["body"] == ""
