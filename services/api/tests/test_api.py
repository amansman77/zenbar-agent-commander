from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
import pytest

os.environ["ZENBAR_RUNTIME_MODE"] = "mock"
os.environ["ZENBAR_DATABASE_URL"] = f"sqlite:///{Path(__file__).with_name('test_zenbar.db')}"

from app.db import Base, SessionLocal, engine, ensure_schema  # noqa: E402
from app.main import app  # noqa: E402
from app.repository import append_event, get_task  # noqa: E402
from app.schemas import RuntimeEvent  # noqa: E402
from app.streaming import broker  # noqa: E402

db_file = Path(__file__).with_name("test_zenbar.db")
if db_file.exists():
    db_file.unlink()
Base.metadata.create_all(bind=engine)

client = TestClient(app)


@pytest.fixture
def attachment_conversation(tmp_path, monkeypatch):
    monkeypatch.setenv("ZENBAR_ATTACHMENT_ROOT", str(tmp_path / "attachments"))
    monkeypatch.setenv("ZENBAR_WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    repo = init_repo(str(tmp_path))
    project = client.post("/projects", json={"name": "Attachments", "repo_path": str(repo), "default_branch": "main"}).json()
    conversation = client.post("/conversations", json={"project_id": project["id"]}).json()
    yield conversation["id"]
    client.delete(f"/conversations/{conversation['id']}", headers={"X-Zenbar-Token": os.getenv("ZENBAR_API_TOKEN", "")})

ACTIVE_STATUSES_FOR_TEST = {"queued", "starting", "running", "waiting_user_input", "waiting_result_approval"}


def upload_attachment(base: str, name: str, content: bytes):
    return client.post(base, params={"name": name}, content=content, headers={"Content-Type": "application/octet-stream"})


def test_attachment_upload_download_and_delete(attachment_conversation, tmp_path):
    base = f"/conversations/{attachment_conversation}/attachments"
    uploaded = upload_attachment(base, "요구사항.html", b"<script>alert(1)</script>")
    assert uploaded.status_code == 201
    attachment = uploaded.json()
    assert attachment == {"id": attachment["id"], "name": "요구사항.html", "size": 25}
    downloaded = client.get(f"{base}/{attachment['id']}")
    assert downloaded.content == b"<script>alert(1)</script>"
    assert downloaded.headers["content-type"] == "application/octet-stream"
    assert downloaded.headers["x-content-type-options"] == "nosniff"
    assert downloaded.headers["content-disposition"].startswith("attachment;")
    other = client.post("/conversations", json={}).json()
    assert client.get(f"/conversations/{other['id']}/attachments/{attachment['id']}").status_code == 404
    assert client.delete(f"{base}/{attachment['id']}").status_code == 204
    assert client.get(f"{base}/{attachment['id']}").status_code == 404
    assert not list((tmp_path / "attachments").rglob("*.html"))
    assert not (tmp_path / "attachments" / attachment_conversation).exists()


@pytest.mark.parametrize("name", ["../secret.txt", "folder/file.txt", "folder\\file.txt", ".", "..", " ", "bad\nname.txt"])
def test_attachment_rejects_unsafe_names(attachment_conversation, name):
    response = upload_attachment(f"/conversations/{attachment_conversation}/attachments", name, b"data")
    assert response.status_code == 400


def test_attachment_limits_and_empty_file_cleanup(attachment_conversation, monkeypatch, tmp_path):
    from app.routers import conversations as router

    monkeypatch.setattr(router, "MAX_ATTACHMENT_BYTES", 4)
    monkeypatch.setattr(router, "MAX_CONVERSATION_ATTACHMENT_BYTES", 6)
    base = f"/conversations/{attachment_conversation}/attachments"
    assert upload_attachment(base, "empty.txt", b"").status_code == 400
    assert upload_attachment(base, "large.txt", b"12345").status_code == 413
    assert upload_attachment(base, "first.txt", b"1234").status_code == 201
    assert upload_attachment(base, "second.txt", b"123").status_code == 413
    monkeypatch.setattr(router, "conversation_attachment_bytes", lambda *args: 0)
    assert upload_attachment(base, "stale-quota.txt", b"123").status_code == 413
    assert [path.name for path in (tmp_path / "attachments").rglob("*.txt")] == ["first.txt"]


def test_attachment_authorization(attachment_conversation, monkeypatch):
    base = f"/conversations/{attachment_conversation}/attachments"
    attachment = upload_attachment(base, "private.txt", b"private").json()
    monkeypatch.setenv("ZENBAR_API_TOKEN", "attachment-test-only")
    assert client.get(f"{base}/{attachment['id']}").status_code == 401
    assert upload_attachment(base, "new.txt", b"private").status_code == 401
    assert client.delete(f"{base}/{attachment['id']}").status_code == 401
    assert client.get(f"{base}/{attachment['id']}", params={"token": "attachment-test-only"}).status_code == 200


def test_attachment_message_validation(attachment_conversation):
    base = f"/conversations/{attachment_conversation}"
    attachment = upload_attachment(f"{base}/attachments", "notes.txt", b"notes").json()
    other = client.post("/conversations", json={}).json()
    foreign = upload_attachment(f"/conversations/{other['id']}/attachments", "other.txt", b"other").json()
    for ids, role, expected in [
        ([attachment["id"], attachment["id"]], "user", 400),
        ([foreign["id"]], "user", 404),
        (["unknown"], "user", 404),
        ([attachment["id"]], "assistant", 400),
        ([attachment["id"]] * 11, "user", 422),
    ]:
        response = client.post(f"{base}/messages", json={"content": "check", "role": role, "attachment_ids": ids})
        assert response.status_code == expected
    assert client.get(base).json()["messages"] == []


def test_attachment_only_message_followup_and_restart(attachment_conversation, monkeypatch, tmp_path):
    from app.main import orchestrator
    from app.repository import latest_user_message_for_task

    base = f"/conversations/{attachment_conversation}"
    first = upload_attachment(f"{base}/attachments", "first.txt", b"first").json()
    started = client.post(f"{base}/messages", json={"attachment_ids": [first["id"]]})
    assert started.status_code == 201
    body = started.json()
    task_id = body["task_id"]
    user = next(message for message in body["messages"] if message["role"] == "user")
    assert user["content"] == ""
    assert user["attachments"] == [first]
    assert body["title"] == "first.txt"
    assert client.delete(f"{base}/attachments/{first['id']}").status_code == 409
    path = next((tmp_path / "attachments").rglob("first.txt"))
    with SessionLocal() as db:
        assert str(path) in get_task(db, task_id).prompt

    second = upload_attachment(f"{base}/attachments", "second.txt", b"second").json()
    assert client.post(f"{base}/messages", json={"attachment_ids": [second["id"]]}).status_code == 409
    assert client.post(f"/tasks/{task_id}/approve", json={"actor": "pytest"}).status_code == 200
    followed = client.post(f"{base}/messages", json={"content": "두 번째 파일을 확인해줘", "attachment_ids": [second["id"]]})
    assert followed.status_code == 201
    users = [message for message in followed.json()["messages"] if message["role"] == "user"]
    assert users[0]["attachments"] == [first]
    assert users[1]["attachments"] == [second]
    latest_path = next((tmp_path / "attachments").rglob("second.txt"))
    with SessionLocal() as db:
        assert str(latest_path) in latest_user_message_for_task(db, task_id)
        task = get_task(db, task_id)
        task.status = "failed"
        task.runtime_session_id = None
        db.commit()
    captured = []
    original_start = orchestrator.adapter.start_task

    async def capture_start(request):
        captured.append(request.prompt)
        return await original_start(request)

    monkeypatch.setattr(orchestrator.adapter, "start_task", capture_start)
    assert client.post(f"/tasks/{task_id}/retry", json={"actor": "pytest"}).status_code == 200
    current_request = captured[-1].split("[현재 요청]", 1)[1]
    assert "두 번째 파일을 확인해줘" in current_request
    assert str(latest_path) in current_request
    assert client.delete(base).status_code == 204
    assert not list((tmp_path / "attachments").rglob("*.txt"))


def test_attachment_can_be_referenced_again_without_losing_history(attachment_conversation):
    base = f"/conversations/{attachment_conversation}"
    attachment = upload_attachment(f"{base}/attachments", "notes.txt", b"notes").json()
    first = client.post(f"{base}/messages", json={"content": "first", "attachment_ids": [attachment["id"]]}).json()
    assert client.post(f"/tasks/{first['task_id']}/approve", json={"actor": "pytest"}).status_code == 200
    second = client.post(f"{base}/messages", json={"content": "again", "attachment_ids": [attachment["id"]]})
    assert second.status_code == 201
    users = [message for message in second.json()["messages"] if message["role"] == "user"]
    assert [message["attachments"] for message in users] == [[attachment], [attachment]]


def test_attachment_rejects_simple_form_uploads(attachment_conversation, tmp_path):
    base = f"/conversations/{attachment_conversation}/attachments"
    response = client.post(base, params={"name": "file.txt"}, content=b"data", headers={"Content-Type": "text/plain"})
    assert response.status_code == 415
    assert not (tmp_path / "attachments").exists()


def init_repo(tmpdir: str) -> Path:
    repo = Path(tmpdir) / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Zenbar Test"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "receive.denyCurrentBranch", "updateInstead"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hello\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return repo


def init_repo_with_remote(tmpdir: str) -> Path:
    repo, _ = init_repo_with_remote_paths(tmpdir)
    return repo


def init_repo_with_remote_paths(tmpdir: str) -> tuple[Path, Path]:
    bare = Path(tmpdir) / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    repo = init_repo(tmpdir)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "remote", "set-head", "origin", "main"], cwd=repo, check=True, capture_output=True)
    return repo, bare


def test_create_project_and_task_flow():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)

        project = client.post(
            "/projects",
            json={"name": "ShipBae", "repo_path": str(repo), "default_branch": "main"},
        )
        assert project.status_code == 200
        project_id = project.json()["id"]

        task = client.post(
            "/tasks",
            json={"project_id": project_id, "title": "Fix Canonical", "prompt": "Fix canonical tags", "model": "default"},
        )
        assert task.status_code == 200
        body = task.json()
        # Branch/folder prefix is the zenbar Project's name (slugified), not
        # the generic "task", so the Codex app's own UI can show which
        # project a session belongs to at a glance.
        assert body["workspace_ref"].startswith("shipbae/fix-canonical-")
        assert body["runtime_session_id"].startswith("mock-")
        assert Path(body["workspace_path"]).exists()
        # Task workspaces default to git worktrees of the project's repo
        # (not standalone clones) so every task shares one Codex project
        # trust entry instead of accumulating one per task.
        assert body["workspace_type"] == "worktree"

        asyncio.run(asyncio.sleep(0.08))

        events = client.get(f"/tasks/{body['id']}/events")
        assert events.status_code == 200
        event_types = [item["type"] for item in events.json()]
        assert "result_approval_requested" in event_types


def test_create_project_registers_codex_trust_entry(tmp_path, monkeypatch):
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-5.5"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)

        project = client.post(
            "/projects",
            json={"name": "Trust Me", "repo_path": str(repo), "default_branch": "main"},
        )
        assert project.status_code == 200

        config_text = (codex_home / "config.toml").read_text()
        assert f'[projects."{repo}"]' in config_text
        assert 'trust_level = "trusted"' in config_text
        # Unrelated settings must survive untouched.
        assert 'model = "gpt-5.5"' in config_text


def test_create_plan_task_flow():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)

        project = client.post(
            "/projects",
            json={"name": "Planner", "repo_path": str(repo), "default_branch": "main"},
        )
        assert project.status_code == 200
        project_id = project.json()["id"]

        task = client.post(
            "/tasks",
            json={
                "project_id": project_id,
                "title": "Plan Canonical",
                "prompt": "Create an implementation plan",
                "model": "default",
                "execution_mode": "plan",
            },
        )
        assert task.status_code == 200
        body = task.json()
        assert body["execution_mode"] == "plan"

        asyncio.run(asyncio.sleep(0.08))

        events = client.get(f"/tasks/{body['id']}/events")
        assert events.status_code == 200
        event_types = [item["type"] for item in events.json()]
        assert "plan_updated" in event_types
        assert "plan_delta" in event_types
        assert "completed" in event_types


def test_approve_task():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Gokkan Keeper", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Add Dashboard", "prompt": "Add dashboard", "model": "default"},
        ).json()

        response = client.post(f"/tasks/{task['id']}/approve", json={"actor": "pytest"})
        assert response.status_code == 200
        assert response.json()["status"] == "completed"


def test_followup_turn_appends_new_run_without_mutating_previous_run():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Followup", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Session flow", "prompt": "Do work", "model": "default"},
        ).json()

        approved = client.post(f"/tasks/{task['id']}/approve", json={"actor": "pytest"})
        assert approved.status_code == 200
        before = approved.json()
        assert before["status"] == "completed"
        assert len(before["runs"]) == 1
        first_run_id = before["runs"][0]["id"]
        assert before["runs"][0]["status"] == "completed"

        followup = client.post(
            f"/sessions/{before['session_id']}/turns",
            json={"content": "Please tighten spacing."},
        )
        assert followup.status_code == 200
        body = followup.json()
        assert len(body["runs"]) == 2
        assert body["runs"][0]["id"] == first_run_id
        assert body["runs"][0]["status"] == "completed"
        assert body["runs"][1]["parent_run_id"] == first_run_id
        assert body["turns"][-1]["role"] == "user"
        assert body["turns"][-1]["content"] == "Please tighten spacing."

        events = client.get(f"/tasks/{task['id']}/events")
        assert events.status_code == 200
        assert any(
            item["payload_json"] and item["payload_json"].get("role") == "user" and item["message"] == "Please tighten spacing."
            for item in events.json()
        )


def test_followup_on_a_dead_session_resumes_instead_of_rerunning_the_original_prompt(monkeypatch):
    # The restart used to call start_task, which re-sends task.prompt and drops
    # the message the user just typed. For a task whose prompt was a deploy
    # instruction that meant a silent redeploy, so this pins the replacement
    # behaviour: the new message is what runs, the original is only history.
    # Note this goes through the conversation endpoint -- /sessions/{id}/turns
    # calls followup_task directly and has no restart path at all.
    from app.main import orchestrator

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Resume", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        conversation = client.post("/conversations", json={"project_id": project["id"]}).json()

        first = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"role": "user", "content": "스테이지에 배포해줘"},
        )
        assert first.status_code == 201

        conv = client.get(f"/conversations/{conversation['id']}").json()
        task_id = conv["task_id"]
        client.post(f"/tasks/{task_id}/approve", json={"actor": "pytest"})

        started: dict[str, str] = {}
        original_start = orchestrator.adapter.start_task

        async def dead_session_followup(*args, **kwargs):
            raise RuntimeError("Unknown codex session")

        async def capture_start(request):
            started["prompt"] = request.prompt
            return await original_start(request)

        monkeypatch.setattr(orchestrator.adapter, "followup_task", dead_session_followup)
        monkeypatch.setattr(orchestrator.adapter, "start_task", capture_start)

        response = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"role": "user", "content": "두 번째 시안으로 진행해줘"},
        )
        assert response.status_code == 201

        sent = started["prompt"]
        assert "두 번째 시안으로 진행해줘" in sent
        # The original prompt survives as background only.
        instruction = sent.split("[현재 요청]")[-1]
        assert "배포해줘" not in instruction
        assert "이전 요청을 다시 실행하지 마세요" in sent

        events = client.get(f"/tasks/{task_id}/events").json()
        assert any(item["type"] == "session_restarted" for item in events)


def test_followup_turn_rejects_while_run_is_active():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Followup active guard", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Active", "prompt": "Do work", "model": "default"},
        ).json()

        response = client.post(
            f"/sessions/{task['id']}/turns",
            json={"content": "run another pass"},
        )
        assert response.status_code == 409


def test_stop_task_success_and_invalid_transition():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Stop Guard", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Stop now", "prompt": "Do work", "model": "default"},
        ).json()

        stopped = client.post(f"/tasks/{task['id']}/stop", json={"actor": "pytest"})
        assert stopped.status_code == 200
        assert stopped.json()["status"] == "stopped"

        invalid = client.post(f"/tasks/{task['id']}/stop", json={"actor": "pytest"})
        assert invalid.status_code == 409
        assert "cannot be stopped" in invalid.json()["detail"]


def test_stream_task_404_for_missing_task():
    response = client.get("/tasks/missing-task-id/stream")
    assert response.status_code == 404
    assert response.json()["detail"] == "Task not found"


def test_stream_task_emits_sse_payload_shape():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "SSE Shape", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Stream me", "prompt": "Do work", "model": "default"},
        ).json()

        async def collect_once() -> str:
            iterator = broker.subscribe(task["id"])
            publish_task = asyncio.create_task(broker.publish(task["id"], {"event": {"type": "agent_status", "message": "hi"}}))
            try:
                line = await asyncio.wait_for(anext(iterator), timeout=0.5)
            finally:
                await iterator.aclose()
                await publish_task
            return line

        line = asyncio.run(collect_once())
        assert line.startswith("data: ")
        payload = json.loads(line.removeprefix("data: "))
        assert payload["event"]["type"] == "agent_status"
        assert payload["event"]["message"] == "hi"


def test_workspace_file_serves_image_relative_to_task_workspace():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Evidence", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Screenshot task", "prompt": "Do work", "model": "default"},
        ).json()

        evidence_dir = Path(task["workspace_path"]) / "docs" / "evidence"
        evidence_dir.mkdir(parents=True)
        image_bytes = b"\x89PNG\r\n\x1a\n" + b"fake-png-body"
        (evidence_dir / "issue-1.png").write_bytes(image_bytes)

        response = client.get(f"/tasks/{task['id']}/workspace-file", params={"path": "docs/evidence/issue-1.png"})
        assert response.status_code == 200
        assert response.content == image_bytes
        assert response.headers["content-type"] == "image/png"


def test_workspace_file_rejects_path_escaping_the_workspace():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Evidence Escape", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Escape task", "prompt": "Do work", "model": "default"},
        ).json()

        response = client.get(
            f"/tasks/{task['id']}/workspace-file", params={"path": "../../../../../../etc/hosts.png"}
        )
        assert response.status_code == 400


def test_workspace_file_serves_text_only_inside_the_workspace():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Evidence Ext", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Ext task", "prompt": "Do work", "model": "default"},
        ).json()

        response = client.get(f"/tasks/{task['id']}/workspace-file", params={"path": "README.md"})
        assert response.status_code == 200
        assert response.text == "hello\n"
        assert response.headers["content-type"].startswith("text/plain")
        assert response.headers["x-content-type-options"] == "nosniff"

        outside = Path(tmpdir) / "outside.md"
        outside.write_text("outside the workspace")
        rejected = client.get(f"/tasks/{task['id']}/workspace-file", params={"path": str(outside)})
        assert rejected.status_code == 400


def test_workspace_file_serves_html_preview_with_sandbox_headers():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Preview", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Preview task", "prompt": "Do work", "model": "default"},
        ).json()

        preview_dir = Path(task["workspace_path"]) / "test-results" / "design-previews"
        preview_dir.mkdir(parents=True)
        (preview_dir / "proposal.html").write_text("<div id='p'></div><script>1</script>")

        response = client.get(
            f"/tasks/{task['id']}/workspace-file",
            params={"path": "test-results/design-previews/proposal.html"},
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        # allow-scripts without allow-same-origin is the whole point: the
        # prototypes need their JS, but it must not run on the dashboard's
        # origin. default-src 'none' additionally stops them phoning home.
        csp = response.headers["content-security-policy"]
        assert "sandbox allow-scripts" in csp
        assert "allow-same-origin" not in csp
        assert "default-src 'none'" in csp
        assert response.headers["x-content-type-options"] == "nosniff"


def test_workspace_file_rejects_html_outside_the_workspace():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Preview Escape", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Preview escape", "prompt": "Do work", "model": "default"},
        ).json()

        outside = Path(tmpdir) / "elsewhere.html"
        outside.write_text("<p>not mine</p>")

        # An absolute path is allowed for an inert image, but HTML executes, so
        # it stays confined to the workspace the task produced it in.
        response = client.get(
            f"/tasks/{task['id']}/workspace-file", params={"path": str(outside)}
        )
        assert response.status_code == 400


def test_workspace_file_accepts_html_via_an_aliased_workspace_path():
    # The API runs in Docker while agents run on the host, so the same
    # workspace is reachable under two different absolute paths. A string
    # prefix check rejected the agent's form even though it named the very
    # same directory; a symlink reproduces that aliasing here.
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Preview Alias", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Preview alias", "prompt": "Do work", "model": "default"},
        ).json()

        workspace = Path(task["workspace_path"])
        (workspace / "proposal.html").write_text("<p>hi</p>")

        alias = Path(tmpdir) / "workspace-alias"
        alias.symlink_to(workspace)

        response = client.get(
            f"/tasks/{task['id']}/workspace-file", params={"path": str(alias / "proposal.html")}
        )
        assert response.status_code == 200


def test_workspace_file_serves_absolute_path_outside_workspace():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Evidence Abs", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Abs task", "prompt": "Do work", "model": "default"},
        ).json()

        # Agents occasionally save evidence to a scratch path outside the
        # workspace entirely (e.g. /tmp/screenshot.png) -- there's no
        # workspace to scope that against, so an absolute path is served
        # as-is (same trust level as /fs/browse).
        with TemporaryDirectory() as scratch:
            scratch_file = Path(scratch) / "evidence.jpg"
            scratch_file.write_bytes(b"\xff\xd8\xff" + b"fake-jpeg-body")
            response = client.get(f"/tasks/{task['id']}/workspace-file", params={"path": str(scratch_file)})
            assert response.status_code == 200
            assert response.content == b"\xff\xd8\xff" + b"fake-jpeg-body"


def test_workspace_file_404_for_missing_file():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Evidence Missing", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Missing task", "prompt": "Do work", "model": "default"},
        ).json()

        response = client.get(f"/tasks/{task['id']}/workspace-file", params={"path": "does-not-exist.png"})
        assert response.status_code == 404


def test_invalid_retry_transition():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Sumi", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Initial task", "prompt": "Do work", "model": "default"},
        ).json()

        response = client.post(f"/tasks/{task['id']}/retry", json={"actor": "pytest"})
        assert response.status_code == 409


def test_plan_task_starts_without_collaboration_mode_list(monkeypatch):
    from app.main import orchestrator

    async def no_modes():
        return None

    monkeypatch.setattr(orchestrator.adapter, "list_collaboration_modes", no_modes)

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "No Mode Support", "repo_path": str(repo), "default_branch": "main"},
        ).json()

        response = client.post(
            "/tasks",
            json={
                "project_id": project["id"],
                "title": "Plan task",
                "prompt": "Create a plan",
                "model": "default",
                "execution_mode": "plan",
            },
        )

        assert response.status_code == 200
        body = response.json()
        asyncio.run(asyncio.sleep(0.08))
        events = client.get(f"/tasks/{body['id']}/events")
        messages = [item["message"] for item in events.json()]
        assert any("attempting direct plan mode start" in message for message in messages)


def test_runtime_models_endpoint_uses_cache(monkeypatch):
    from app.main import model_catalog, orchestrator

    calls = {"count": 0}

    async def list_models():
        calls["count"] += 1
        return ["GPT-5.4", "GPT-5.3-Codex"]

    monkeypatch.setattr(orchestrator.adapter, "list_models", list_models)
    model_catalog.clear_cache()

    first = client.get("/runtime/models")
    second = client.get("/runtime/models")

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["models"] == [{"id": "default"}, {"id": "GPT-5.4"}, {"id": "GPT-5.3-Codex"}]
    assert second.json()["models"] == first.json()["models"]
    assert calls["count"] == 1


def test_runtime_models_endpoint_falls_back_when_runtime_unavailable(monkeypatch):
    from app.main import model_catalog, orchestrator

    async def list_models():
        raise RuntimeError("runtime unavailable")

    monkeypatch.setattr(orchestrator.adapter, "list_models", list_models)
    model_catalog.clear_cache()

    response = client.get("/runtime/models")
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "fallback"
    assert body["models"] == [{"id": "default"}]


def test_ws_subscribe_events_emits_idle_heartbeat():
    from app.runtime import AppServerWebSocketAdapter, SessionState

    async def run() -> None:
        adapter = AppServerWebSocketAdapter("ws://example.invalid")
        adapter._idle_event_heartbeat_seconds = 0.01
        adapter._sessions["s1"] = SessionState(thread_id="s1")
        adapter._reader_task = asyncio.create_task(asyncio.sleep(0.1))
        try:
            event = await asyncio.wait_for(anext(adapter.subscribe_events("s1")), timeout=0.2)
        finally:
            adapter._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await adapter._reader_task
        assert event.type == "agent_status"
        assert event.payload == {"reason": "idle_heartbeat"}

    asyncio.run(run())


def test_ws_subscribe_events_fails_when_reader_task_stopped():
    from app.runtime import AppServerWebSocketAdapter, SessionState

    async def run() -> None:
        adapter = AppServerWebSocketAdapter("ws://example.invalid")
        adapter._idle_event_heartbeat_seconds = 0.01
        adapter._sessions["s1"] = SessionState(thread_id="s1")

        async def done_reader() -> None:
            return None

        adapter._reader_task = asyncio.create_task(done_reader())
        await adapter._reader_task
        with pytest.raises(RuntimeError, match="stream reader stopped"):
            await asyncio.wait_for(anext(adapter.subscribe_events("s1")), timeout=0.2)

    asyncio.run(run())


@pytest.mark.parametrize("status_type", ["notLoaded", "systemError"])
def test_thread_status_changed_notload_or_error_emits_failed_event(status_type: str):
    # The App Server's own authoritative signal that a thread has stopped
    # being processed -- confirmed against a real stuck session where
    # `thread/status/changed` reported `notLoaded` at the very start of a
    # 10+ hour idle-heartbeat stretch, but was only ever logged as generic
    # agent_status chatter. This must now translate into a `failed` event
    # so map_status_from_event flips task.status automatically instead of
    # requiring a human to notice the task never actually progressed.
    from app.runtime import AppServerWebSocketAdapter, SessionState

    async def run() -> None:
        adapter = AppServerWebSocketAdapter("ws://example.invalid")
        adapter._sessions["thread-1"] = SessionState(thread_id="thread-1")

        await adapter._handle_notification(
            {
                "method": "thread/status/changed",
                "params": {"threadId": "thread-1", "status": {"type": status_type}},
            }
        )

        state = adapter._sessions["thread-1"]
        event = state.queue.get_nowait()
        assert event.type == "failed"
        assert status_type in event.message
        assert event.payload == {"reason": f"thread_status_{status_type}"}

    asyncio.run(run())


@pytest.mark.parametrize("status_type", ["idle", "active"])
def test_thread_status_changed_idle_or_active_stays_informational(status_type: str):
    # Healthy statuses must keep using the existing generic agent_status
    # logging -- they must never auto-fail the task.
    from app.runtime import AppServerWebSocketAdapter, SessionState

    async def run() -> None:
        adapter = AppServerWebSocketAdapter("ws://example.invalid")
        adapter._sessions["thread-1"] = SessionState(thread_id="thread-1")

        await adapter._handle_notification(
            {
                "method": "thread/status/changed",
                "params": {"threadId": "thread-1", "status": {"type": status_type}},
            }
        )

        state = adapter._sessions["thread-1"]
        event = state.queue.get_nowait()
        assert event.type == "agent_status"

    asyncio.run(run())


def test_thread_status_changed_waiting_on_approval_still_takes_priority():
    # The waitingOnApproval branch is a distinct, pre-existing behavior and
    # must be untouched by the notLoaded/systemError fail-fast addition.
    from app.runtime import AppServerWebSocketAdapter, SessionState

    async def run() -> None:
        adapter = AppServerWebSocketAdapter("ws://example.invalid")
        adapter._sessions["thread-1"] = SessionState(thread_id="thread-1")

        await adapter._handle_notification(
            {
                "method": "thread/status/changed",
                "params": {
                    "threadId": "thread-1",
                    "status": {"type": "active", "activeFlags": ["waitingOnApproval"]},
                },
            }
        )

        state = adapter._sessions["thread-1"]
        event = state.queue.get_nowait()
        assert event.type == "agent_status"
        assert "waiting on user interaction" in event.message

    asyncio.run(run())


def test_create_task_rejects_invalid_model():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Invalid Model", "repo_path": str(repo), "default_branch": "main"},
        ).json()

        response = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Bad model", "prompt": "Do work", "model": "not-a-model"},
        )
        assert response.status_code == 400
        assert "Invalid model" in response.json()["detail"]
        assert "default" in response.json()["detail"]


def test_create_task_requires_model_field():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Missing Model", "repo_path": str(repo), "default_branch": "main"},
        ).json()

        response = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "No model", "prompt": "Do work"},
        )
    assert response.status_code == 422


def test_task_workspace_commit_and_push_flow():
    with TemporaryDirectory() as tmpdir:
        # Task workspaces are git worktrees of the project's repo_path (see
        # workspace.prepare_workspace), which share repo_path's own .git/config
        # rather than getting an auto-configured "origin" the way a standalone
        # `git clone` would. Pushing therefore needs repo_path to have a real
        # origin remote, same as any real zenbar project does.
        repo, bare = init_repo_with_remote_paths(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Git Ops", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Commit push", "prompt": "Do work", "model": "default"},
        ).json()

        workspace_path = task["workspace_path"]
        assert workspace_path
        new_file = Path(workspace_path) / "NEW_FILE.md"
        new_file.write_text("new content\n")

        commit = client.post(
            f"/tasks/{task['id']}/commit",
            json={"actor": "pytest", "message": "Add NEW_FILE"},
        )
        assert commit.status_code == 200
        commit_body = commit.json()
        assert commit_body["ok"] is True
        assert commit_body["branch"].startswith("git-ops/")

        push = client.post(
            f"/tasks/{task['id']}/push",
            json={"actor": "pytest", "remote": "origin", "set_upstream": True},
        )
        assert push.status_code == 200
        push_body = push.json()
        assert push_body["ok"] is True
        branch = push_body["branch"]
        assert branch

        remote_heads = subprocess.run(
            ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads"],
            cwd=bare,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        assert branch in remote_heads


def test_task_workspace_push_uses_project_origin_remote():
    with TemporaryDirectory() as tmpdir:
        repo, bare = init_repo_with_remote_paths(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Git Ops Remote", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Commit push remote", "prompt": "Do work", "model": "default"},
        ).json()

        workspace_path = task["workspace_path"]
        assert workspace_path
        new_file = Path(workspace_path) / "REMOTE_FILE.md"
        new_file.write_text("remote content\n")

        commit = client.post(
            f"/tasks/{task['id']}/commit",
            json={"actor": "pytest", "message": "Add REMOTE_FILE"},
        )
        assert commit.status_code == 200

        push = client.post(
            f"/tasks/{task['id']}/push",
            json={"actor": "pytest", "remote": "origin", "set_upstream": True},
        )
        assert push.status_code == 200
        branch = push.json()["branch"]
        assert branch

        remote_heads = subprocess.run(
            ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads"],
            cwd=bare,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        assert branch in remote_heads


def test_task_workspace_commit_fails_without_changes():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Git Ops Empty", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "No changes", "prompt": "Do work", "model": "default"},
        ).json()

        response = client.post(
            f"/tasks/{task['id']}/commit",
            json={"actor": "pytest", "message": "Should fail"},
        )
        assert response.status_code == 409
        assert "No changes to commit" in response.json()["detail"]


def test_discover_project_uses_remote_default_branch():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo_with_remote(tmpdir)

        response = client.post("/projects/discover", json={"path": str(repo)})

        assert response.status_code == 200
        body = response.json()
        assert body["name"] == repo.name
        assert body["repo_path"] == str(repo.resolve())
        assert body["default_branch"] == "main"
        assert body["current_branch"] == "main"
        assert body["is_git_repo"] is True


def test_discover_project_rejects_non_git_directory():
    with TemporaryDirectory() as tmpdir:
        response = client.post("/projects/discover", json={"path": tmpdir})
        assert response.status_code == 400
        assert "git repository" in response.json()["detail"]


def test_discover_project_falls_back_to_current_branch_without_origin_head():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)

        subprocess.run(["git", "checkout", "-b", "feature/picker"], cwd=repo, check=True, capture_output=True)
        response = client.post("/projects/discover", json={"path": str(repo)})

        assert response.status_code == 200
        assert response.json()["default_branch"] == "feature/picker"


def test_discover_project_falls_back_to_main_on_detached_head():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)

        subprocess.run(["git", "checkout", "--detach", "HEAD"], cwd=repo, check=True, capture_output=True)
        response = client.post("/projects/discover", json={"path": str(repo)})

        assert response.status_code == 200
        assert response.json()["default_branch"] == "main"


def test_discover_project_cancelled(monkeypatch):
    from app.routers import projects as projects_router
    from app.repo_discovery import FolderSelectionCancelled

    def cancel(_: str | None = None):
        raise FolderSelectionCancelled("Folder selection was cancelled")

    monkeypatch.setattr(projects_router, "discover_repository", cancel)

    response = client.post("/projects/discover", json={})
    assert response.status_code == 409
    assert "cancelled" in response.json()["detail"].lower()


def test_user_input_request_updates_status_and_responds():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Interactive", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Need Input", "prompt": "Ask a question", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            append_event(
                db,
                current,
                RuntimeEvent(
                    type="user_input_requested",
                    message="User input requested: 1 question(s)",
                    payload={
                        "request_id": "req-1",
                        "method": "item/tool/requestUserInput",
                        "questions": [
                            {
                                "id": "q1",
                                "header": "Branch",
                                "question": "Which branch should be used?",
                                "isOther": False,
                                "isSecret": False,
                                "options": [{"label": "main", "description": "Default branch"}],
                            }
                        ],
                    },
                ),
            )

        detail = client.get(f"/tasks/{task['id']}")
        assert detail.status_code == 200
        assert detail.json()["status"] == "waiting_user_input"
        assert detail.json()["pending_questions"][0]["id"] == "q1"

        response = client.post(
            f"/tasks/{task['id']}/respond",
            json={"actor": "pytest", "answers": {"q1": ["main"]}},
        )
        assert response.status_code == 200
        assert response.json()["status"] == "running"


def test_terminal_task_status_is_not_downgraded_by_late_agent_status_event():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Terminal Status Guard", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Guard terminal", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = "completed"
            db.add(current)
            db.commit()
            append_event(
                db,
                current,
                RuntimeEvent(type="agent_status", message="Late status update"),
            )

        detail = client.get(f"/tasks/{task['id']}")
        assert detail.status_code == 200
        assert detail.json()["status"] == "completed"


def test_waiting_result_approval_is_not_downgraded_by_agent_status_event():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Waiting Approval Guard", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Keep waiting", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            append_event(
                db,
                current,
                RuntimeEvent(
                    type="result_approval_requested",
                    message="Need approval",
                    payload={"request_id": "req-approve"},
                ),
            )
            current = get_task(db, task["id"])
            assert current is not None
            append_event(
                db,
                current,
                RuntimeEvent(type="agent_status", message="Heartbeat while waiting"),
            )

        detail = client.get(f"/tasks/{task['id']}")
        assert detail.status_code == 200
        assert detail.json()["status"] == "waiting_result_approval"
        assert detail.json()["pending_interaction_type"] == "result_approval"


def test_waiting_result_approval_transitions_to_running_on_approval_granted():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Approval Resume", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Resume run", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            append_event(
                db,
                current,
                RuntimeEvent(
                    type="result_approval_requested",
                    message="Need approval",
                    payload={"request_id": "req-approve"},
                ),
            )
            current = get_task(db, task["id"])
            assert current is not None
            append_event(
                db,
                current,
                RuntimeEvent(
                    type="result_approval_granted",
                    message="Approved",
                    payload={"request_id": "req-approve"},
                ),
            )

        detail = client.get(f"/tasks/{task['id']}")
        assert detail.status_code == 200
        assert detail.json()["status"] == "running"
        assert detail.json()["pending_interaction_type"] is None


def test_approve_rejected_outside_waiting_result_approval():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Approval Gate", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Plan First", "prompt": "Do work", "model": "default", "execution_mode": "plan"},
        ).json()

        response = client.post(f"/tasks/{task['id']}/approve", json={"actor": "pytest"})
        assert response.status_code == 409


def test_get_task_diff_clears_persisted_diff_when_workspace_is_clean_and_runtime_session_is_stale():
    # Workspace git diff is ground truth (see TaskOrchestrator.refresh_diff): a
    # persisted diff from a prior run must not linger once the workspace is
    # actually clean (e.g. changes were committed), even if the runtime
    # session that produced it is no longer reachable. This used to assert
    # the opposite (persisted diff wins) before that ground-truth behavior
    # was introduced; test_get_task_diff_falls_back_to_workspace_git_diff_when_runtime_diff_is_unavailable
    # covers the complementary case where the workspace *does* have real
    # uncommitted changes.
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Stale Session", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Stale diff", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.runtime_session_id = "missing-session"
            current.latest_diff_summary = "Persisted diff"
            current.latest_diff_files_json = "[\"README.md\"]"
            current.latest_diff_raw = "diff --git a/README.md b/README.md"
            db.add(current)
            db.commit()

        response = client.get(f"/tasks/{task['id']}/diff")
        assert response.status_code == 200
        assert response.json()["summary"] == ""
        assert response.json()["files_changed"] == []


def test_get_task_diff_falls_back_to_workspace_git_diff_when_runtime_diff_is_unavailable():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Workspace Diff Fallback", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Workspace diff", "prompt": "Do work", "model": "default"},
        ).json()

        workspace_path = task["workspace_path"]
        assert workspace_path
        readme = Path(workspace_path) / "README.md"
        readme.write_text("hello\nworkspace diff change\n")

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.runtime_session_id = "missing-session"
            current.latest_diff_summary = ""
            current.latest_diff_files_json = "[]"
            current.latest_diff_raw = None
            db.add(current)
            db.commit()

        response = client.get(f"/tasks/{task['id']}/diff")
        assert response.status_code == 200
        body = response.json()
        assert body["summary"].startswith("Updated")
        assert "README.md" in body["files_changed"]


def test_task_detail_reconnect_reuses_runtime_session_stream(monkeypatch):
    from app import main

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Reconnect Detail", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Reconnect me", "prompt": "Do work", "model": "default"},
        ).json()

        calls: list[tuple[str, str | None]] = []

        def ensure_runtime_stream(task_id: str, session_id: str | None) -> None:
            calls.append((task_id, session_id))

        monkeypatch.setattr(main.orchestrator, "ensure_runtime_stream", ensure_runtime_stream)
        response = client.get(f"/tasks/{task['id']}")

        assert response.status_code == 200
        assert calls == [(task["id"], task["runtime_session_id"])]


def test_task_events_reconnect_reuses_runtime_session_stream(monkeypatch):
    from app import main

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Reconnect Events", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Reconnect events", "prompt": "Do work", "model": "default"},
        ).json()

        calls: list[tuple[str, str | None]] = []

        def ensure_runtime_stream(task_id: str, session_id: str | None) -> None:
            calls.append((task_id, session_id))

        monkeypatch.setattr(main.orchestrator, "ensure_runtime_stream", ensure_runtime_stream)
        response = client.get(f"/tasks/{task['id']}/events")

        assert response.status_code == 200
        assert calls == [(task["id"], task["runtime_session_id"])]


def test_task_detail_reconciles_stale_runtime_session_to_failed():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Reconcile Stale Session", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Reconcile me", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = "running"
            current.runtime_session_id = "missing-session"
            db.add(current)
            db.commit()

        detail = client.get(f"/tasks/{task['id']}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["status"] == "failed"
        assert body["runtime_session_id"] is None

        events = client.get(f"/tasks/{task['id']}/events")
        assert events.status_code == 200
        assert any(
            item["type"] == "failed" and (item["payload_json"] or {}).get("reason") == "stale_runtime_session"
            for item in events.json()
        )


def test_reconcile_active_tasks_marks_stale_sessions_failed():
    from app.main import orchestrator

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Reconcile Startup", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Startup reconcile", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = "running"
            current.runtime_session_id = "missing-session"
            db.add(current)
            db.commit()

        reconciled = asyncio.run(orchestrator.reconcile_active_tasks())
        assert reconciled >= 1

        detail = client.get(f"/tasks/{task['id']}")
        assert detail.status_code == 200
        assert detail.json()["status"] == "failed"
        assert detail.json()["runtime_session_id"] is None


def test_startup_reattaches_active_codex_turn_and_consumes_its_events(monkeypatch, tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app import service
    from app.repository import create_project, create_task, set_task_status, set_task_workspace
    from app.runtime import AppServerWebSocketAdapter
    from app.schemas import CreateProjectRequest, CreateTaskRequest

    test_engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=test_engine)
    session_factory = sessionmaker(bind=test_engine)
    monkeypatch.setattr(service, "SessionLocal", session_factory)

    session_id = "thread-1"
    with session_factory() as db:
        project = create_project(db, CreateProjectRequest(name="Codex Reattach", repo_path=str(tmp_path)))
        task = create_task(db, CreateTaskRequest(project_id=project.id, title="Resume", prompt="Start", model="default"))
        task_id = task.id
        set_task_workspace(db, task, str(tmp_path))
        set_task_status(db, task, "running", runtime_session_id=session_id)

    adapter = AppServerWebSocketAdapter("ws://127.0.0.1:0")
    orchestrator = service.TaskOrchestrator({"codex": adapter})
    app_server_ready = False

    async def rpc(method, params):
        assert method == "thread/resume"
        assert params["threadId"] == session_id
        if not app_server_ready:
            raise ConnectionRefusedError("App Server offline")
        await adapter._handle_server_request({
            "id": 99,
            "method": "item/tool/requestUserInput",
            "params": {"threadId": session_id, "turnId": "turn-1", "questions": []},
        })
        return {"thread": {
            "id": session_id,
            "status": {"type": "active"},
            "turns": [{"id": "turn-1", "status": "inProgress"}],
        }}

    monkeypatch.setattr(adapter, "_rpc", rpc)

    async def scenario():
        nonlocal app_server_ready
        await orchestrator.reconcile_active_tasks()
        with session_factory() as db:
            current = get_task(db, task_id)
            assert current.status == "running"
            assert current.runtime_session_id == session_id

        app_server_ready = True
        await orchestrator.reconcile_active_tasks()
        async with asyncio.timeout(2):
            while True:
                with session_factory() as db:
                    current = get_task(db, task_id)
                    if current.status == "waiting_user_input":
                        assert current.runtime_session_id == session_id
                        assert current.pending_request_id == "99"
                        break
                await asyncio.sleep(0.01)

    try:
        asyncio.run(scenario())
    finally:
        test_engine.dispose()


def _fake_claude_cli(tmp: Path) -> tuple[Path, Path]:
    """A stand-in `claude` that records its argv and prints one result line."""
    log = tmp / "claude-argv.log"
    script = tmp / "claude"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{log}"\n'
        'echo \'{"type":"result","subtype":"success","is_error":false,"result":"resumed"}\'\n'
    )
    script.chmod(0o755)
    return script, log


def _claude_task_after_restart(tmpdir: str, monkeypatch, status: str) -> tuple[dict, Path]:
    """A Claude task whose session exists on disk, seen by a fresh adapter --
    the state right after an API restart."""
    from app.claude_adapter import ClaudeCliAdapter
    from app.main import orchestrator

    tmp = Path(tmpdir)
    cli, log = _fake_claude_cli(tmp)
    monkeypatch.setenv("CLAUDE_BIN", str(cli))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp / "claude-home"))
    monkeypatch.setitem(orchestrator.adapters, "claude", ClaudeCliAdapter())

    repo = init_repo(tmpdir)
    project = client.post(
        "/projects", json={"name": "Claude Reattach", "repo_path": str(repo), "default_branch": "main"}
    ).json()
    task = client.post(
        "/tasks",
        json={"project_id": project["id"], "title": "Long session", "prompt": "Start", "model": "default"},
    ).json()
    transcripts = tmp / "claude-home" / "projects" / "-encoded-cwd"
    transcripts.mkdir(parents=True)
    (transcripts / f"{task['id']}.jsonl").write_text("{}\n")
    with SessionLocal() as db:
        current = get_task(db, task["id"])
        current.engine = "claude"
        current.model = "opus"
        current.status = status
        current.runtime_session_id = task["id"]
        current.workspace_path = str(repo)
        db.add(current)
        db.commit()
    return task, log


def test_claude_followup_after_api_restart_resumes_the_same_session(monkeypatch):
    # An API restart used to drop the adapter's in-memory session, so the next
    # message took the "session expired" path and the agent was restarted
    # from a three-message summary, although the CLI still had the whole
    # conversation on disk (2026-10-09).
    from app.main import orchestrator
    from app.models import Project

    with TemporaryDirectory() as tmpdir:
        task, log = _claude_task_after_restart(tmpdir, monkeypatch, status="completed")

        async def follow_up():
            with SessionLocal() as db:
                current = get_task(db, task["id"])
                project = db.get(Project, current.project_id)
                await orchestrator.followup_or_restart_task(db, current, project, "계속해줘")
            for _ in range(100):
                if log.exists() and log.read_text():
                    break
                await asyncio.sleep(0.02)

        asyncio.run(follow_up())

        argv = log.read_text()
        assert f"--resume {task['id']} 계속해줘" in argv
        assert "--session-id" not in argv
        events = client.get(f"/tasks/{task['id']}/events").json()
        assert not any(e["type"] == "session_restarted" for e in events)


def test_claude_turn_running_at_restart_is_failed_but_keeps_its_session(monkeypatch):
    from app.main import orchestrator

    with TemporaryDirectory() as tmpdir:
        task, _ = _claude_task_after_restart(tmpdir, monkeypatch, status="running")

        asyncio.run(orchestrator.reconcile_active_tasks())

        body = client.get(f"/tasks/{task['id']}").json()
        assert body["status"] == "failed"
        # Kept, so a retry resumes the same conversation.
        assert body["runtime_session_id"] == task["id"]
        events = client.get(f"/tasks/{task['id']}/events").json()
        assert any((e.get("payload_json") or {}).get("reason") == "turn_interrupted_by_restart" for e in events)


def test_claude_session_without_a_transcript_is_not_reattached(monkeypatch, tmp_path):
    from app.claude_adapter import ClaudeCliAdapter
    from app.schemas import RuntimeStartRequest

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    adapter = ClaudeCliAdapter()
    request = RuntimeStartRequest(
        task_id="t", title="t", prompt="", model="opus", repo_path=str(tmp_path),
        working_directory=str(tmp_path), default_branch="main", workspace_type="branch", workspace_ref="r",
    )
    assert adapter.knows_session("gone") is False
    assert asyncio.run(adapter.reattach_session("gone", request)) is False
    assert adapter.knows_session("gone") is False


def test_ensure_runtime_stream_noops_without_running_loop(monkeypatch):
    from app.main import orchestrator

    calls: list[tuple[str, str]] = []

    def fake_start_background_consumer(
        task_id: str,
        session_id: str,
        loop=None,
    ) -> None:
        calls.append((task_id, session_id))

    monkeypatch.setattr(orchestrator.adapter, "stream_in_background", True)
    monkeypatch.setattr(orchestrator, "_start_background_consumer", fake_start_background_consumer)

    orchestrator.ensure_runtime_stream("task-1", "session-1")

    assert calls == []


def test_a_new_session_replaces_a_consumer_left_on_the_old_one(monkeypatch):
    """A consumer still reading a task's previous session used to make the
    new session's consumer a no-op ("already streaming"), so a restarted
    follow-up ran unwatched: on 2026-11-30 Codex finished a commit/push/deploy
    that Zenbar never recorded, showing only the old consumer's heartbeats.
    A task read, though, must not replace a live consumer: it can carry the
    session_id from just before a restart committed the new one."""
    from app.main import orchestrator

    reading: list[str] = []
    cancelled: list[str] = []

    async def fake_consume_events(task_id: str, session_id: str) -> None:
        reading.append(session_id)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(session_id)
            raise

    monkeypatch.setattr(orchestrator, "_consume_events", fake_consume_events)
    monkeypatch.setattr(orchestrator.adapter, "stream_in_background", True)
    monkeypatch.setattr(orchestrator.adapter, "knows_session", lambda session_id: True)

    async def scenario() -> None:
        orchestrator._start_background_consumer("task-switch", "old-thread")
        await asyncio.sleep(0)
        orchestrator._start_background_consumer("task-switch", "new-thread")
        await asyncio.sleep(0)
        assert reading == ["old-thread", "new-thread"]
        assert cancelled == ["old-thread"]

        # Same session again, or a read with the pre-restart id: no change.
        orchestrator._start_background_consumer("task-switch", "new-thread")
        orchestrator.ensure_runtime_stream("task-switch", "old-thread")
        await asyncio.sleep(0)
        assert reading == ["old-thread", "new-thread"]
        assert not orchestrator._stream_tasks["task-switch"].done()

        current = orchestrator._stream_tasks["task-switch"]
        current.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await current
        await asyncio.sleep(0)  # done callbacks run on the next loop pass
        assert "task-switch" not in orchestrator._stream_tasks
        assert "task-switch" not in orchestrator._stream_sessions

    asyncio.run(scenario())


def test_followup_task_starts_background_consumer_for_streaming_adapters(monkeypatch):
    """followup_task mints a brand-new session_id on every call, so -- like
    start_task and retry_task, which it otherwise mirrors -- it must spawn a
    fresh background consumer for adapters that stream out-of-band instead of
    inline. This branch was missing entirely until 2026-08-30: a follow-up
    message on a completed/failed/stopped task ran its new turn with nothing
    subscribed to it, so it just sat "running" until an unrelated request
    happened to poll the task and trigger reconcile_and_ensure_task_runtime_stream.
    Caught live: two follow-ups sat silent for ~45 minutes before anyone
    noticed the sessions had actually gone stale.
    """
    from app.main import orchestrator
    from app.schemas import RuntimeSession

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Followup Stream", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Followup", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = "completed"
            db.add(current)
            db.commit()

        calls: list[tuple[str, str]] = []

        def fake_start_background_consumer(task_id: str, session_id: str, loop=None) -> None:
            calls.append((task_id, session_id))

        async def fake_followup_task(session_id, content, selected_skill=None, model=None):
            return RuntimeSession(session_id="new-session-id", effective_model="default")

        monkeypatch.setattr(orchestrator.adapter, "stream_in_background", True)
        monkeypatch.setattr(orchestrator.adapter, "followup_task", fake_followup_task)
        monkeypatch.setattr(orchestrator, "_start_background_consumer", fake_start_background_consumer)

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            asyncio.run(orchestrator.followup_task(db, current, "Keep going"))

        assert calls == [(task["id"], "new-session-id")]


def test_project_soft_delete_hides_project_and_blocks_project_task_endpoints():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Soft Delete", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Keep History", "prompt": "Preserve records", "model": "default"},
        ).json()

        first_delete = client.delete(f"/projects/{project['id']}")
        assert first_delete.status_code == 204

        second_delete = client.delete(f"/projects/{project['id']}")
        assert second_delete.status_code == 204

        projects = client.get("/projects")
        assert projects.status_code == 200
        assert all(item["id"] != project["id"] for item in projects.json())

        list_tasks_after_delete = client.get(f"/projects/{project['id']}/tasks")
        assert list_tasks_after_delete.status_code == 404
        assert list_tasks_after_delete.json()["detail"] == "Project not found"

        create_task_after_delete = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Blocked", "prompt": "Should fail", "model": "default"},
        )
        assert create_task_after_delete.status_code == 404
        assert create_task_after_delete.json()["detail"] == "Project not found"

        existing_task_detail = client.get(f"/tasks/{task['id']}")
        assert existing_task_detail.status_code == 200
        assert existing_task_detail.json()["id"] == task["id"]


def test_respond_marks_task_failed_when_runtime_session_is_stale():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Stale Input", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Need input", "prompt": "Ask a question", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.runtime_session_id = "missing-session"
            append_event(
                db,
                current,
                RuntimeEvent(
                    type="user_input_requested",
                    message="User input requested: 1 question(s)",
                    payload={"request_id": "9", "questions": [{"id": "q1", "header": "Branch", "question": "Which branch?"}]},
                ),
            )

        response = client.post(
            f"/tasks/{task['id']}/respond",
            json={"actor": "pytest", "answers": {"q1": ["main"]}},
        )
        assert response.status_code == 409
        assert "Retry the task" in response.json()["detail"]

        detail = client.get(f"/tasks/{task['id']}")
        assert detail.status_code == 200
        assert detail.json()["status"] == "failed"
        assert detail.json()["runtime_session_id"] is None
        assert detail.json()["pending_interaction_type"] is None


def test_retry_restarts_task_when_runtime_session_is_missing():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Retry Missing Session", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Retry task", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = "failed"
            current.runtime_session_id = None
            current.pending_interaction_type = None
            current.pending_request_id = None
            current.pending_request_payload_json = None
            db.add(current)
            db.commit()

        response = client.post(f"/tasks/{task['id']}/retry", json={"actor": "pytest"})
        assert response.status_code == 200
        body = response.json()
        assert body["status"] in {"running", "waiting_result_approval"}
        assert body["runtime_session_id"]


def test_retry_defaults_model_for_legacy_task_and_records_event():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Legacy Model", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Legacy retry", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = "failed"
            current.runtime_session_id = None
            current.model = None
            db.add(current)
            db.commit()

        response = client.post(f"/tasks/{task['id']}/retry", json={"actor": "pytest"})
        assert response.status_code == 200
        payload = response.json()
        assert payload["model"] == "default"

        events = client.get(f"/tasks/{task['id']}/events")
        assert events.status_code == 200
        fallback_event = next((item for item in events.json() if item["message"] == "Model defaulted for legacy task retry"), None)
        assert fallback_event is not None
        assert fallback_event["payload_json"]["type"] == "model_defaulted"
        assert fallback_event["payload_json"]["reason"] == "legacy_task"
        assert fallback_event["payload_json"]["model"] == "default"


def test_is_stale_session_error_recognizes_both_shapes():
    # Reproduced live: a task failed with "Codex App Server reports this
    # session as 'notLoaded'", and its subsequent retry raised
    # "thread not found: <id>" -- the App Server's own real RPC error,
    # distinct from the in-process "Unknown <X> session" every adapter's
    # local _require_session raises. Missing this shape meant retry_task
    # re-raised instead of self-healing (a real 409 in production), and
    # _consume_events treated it as a transient hiccup and reconnected
    # forever instead of ending the loop.
    from app.service import _is_stale_session_error

    assert _is_stale_session_error(RuntimeError("Unknown Codex App Server session")) is True
    assert _is_stale_session_error(RuntimeError("Unknown Claude session")) is True
    assert _is_stale_session_error(RuntimeError("thread not found: 01a04d8d-54dd-7cd2-ab72-68b03183b8cf")) is True
    assert _is_stale_session_error(RuntimeError("Unknown Codex App Server error")) is False
    assert _is_stale_session_error(RuntimeError("thread not loaded")) is False
    assert _is_stale_session_error(RuntimeError("Connection refused")) is False


def test_retry_restarts_task_when_runtime_session_is_stale():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Retry Stale Session", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Retry stale task", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = "failed"
            current.runtime_session_id = "missing-session"
            db.add(current)
            db.commit()

        response = client.post(f"/tasks/{task['id']}/retry", json={"actor": "pytest"})
        assert response.status_code == 200
        body = response.json()
        assert body["status"] in {"starting", "running", "waiting_result_approval"}
        assert body["runtime_session_id"]
        assert body["runtime_session_id"] != "missing-session"


def test_stale_runtime_session_after_completion_keeps_completed_status(monkeypatch):
    from app.main import orchestrator

    async def stale_stream(_session_id: str):
        if False:
            yield RuntimeEvent(type="agent_status", message="unused")
        raise RuntimeError("Unknown Codex App Server session")

    monkeypatch.setattr(orchestrator.adapter, "stream_in_background", True)
    monkeypatch.setattr(orchestrator.adapter, "subscribe_events", stale_stream)

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Terminal Stale Session", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Completed stale", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = "completed"
            current.runtime_session_id = "missing-session"
            db.add(current)
            db.commit()

        asyncio.run(orchestrator._consume_events(task["id"], "missing-session"))

        detail = client.get(f"/tasks/{task['id']}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["status"] == "completed"


@pytest.mark.parametrize("initial_status", ["running", "completed"])
def test_consume_events_stops_after_a_failed_event_instead_of_reconnecting(monkeypatch, initial_status):
    # Regression: a "failed" event delivered as a normal item on the stream
    # (exactly what the notLoaded handler in runtime/app_server.py does --
    # not an exception) already moved task.status to "failed" via
    # _handle_runtime_event. The loop used to reconnect anyway, producing
    # "still running" heartbeat events on an already-failed task
    # indefinitely (reproduced live, for hours, before this fix) since
    # nothing checked whether the task was still active before subscribing
    # again.
    from app.main import orchestrator

    async def one_failed_event_then_clean_end(_session_id: str):
        yield RuntimeEvent(
            type="failed",
            message="Codex App Server reports this session as 'notLoaded'",
            payload={"reason": "thread_status_notLoaded"},
        )

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Consume Events Stop Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        # Created before subscribe_events is patched below, so task
        # creation's own auto-started background consumer (a separate
        # concern from what this test targets) runs against the real mock
        # stream and finishes on its own, rather than racing the patched
        # one this test calls directly.
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Stops after failed", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = initial_status
            current.runtime_session_id = "some-session"
            db.add(current)
            db.commit()

        monkeypatch.setattr(orchestrator.adapter, "stream_in_background", True)
        monkeypatch.setattr(orchestrator.adapter, "subscribe_events", one_failed_event_then_clean_end)

        # If the terminal-status check didn't work, this keeps reconnecting
        # (subscribe_events yields, then cleanly ends, every time) until
        # asyncio.TimeoutError fires instead of _consume_events returning
        # on its own.
        asyncio.run(asyncio.wait_for(orchestrator._consume_events(task["id"], "some-session"), timeout=5))

        detail = client.get(f"/tasks/{task['id']}")
        assert detail.status_code == 200
        assert detail.json()["status"] == ("failed" if initial_status == "running" else initial_status)


def test_consume_events_auto_recovers_from_stuck_heartbeat_only_session(monkeypatch):
    # codex-rs has no idle-timeout/reaper of its own for a backgrounded
    # shell/PTY process (unified_exec) that nobody polls again -- confirmed
    # by reading process_manager.rs: only explicit terminate_process()/
    # terminate_all_processes(), no automatic one. When that happens the
    # session keeps reporting itself alive forever while producing nothing
    # but idle_heartbeat events. Reproduced live 2026-08-30/31: two tasks
    # sat "running" for 30-90 minutes on exactly this before anyone
    # noticed. _consume_events should detect a run of heartbeat-only events
    # past the configured idle threshold and self-heal (stop + retry with a
    # fresh session) instead of looping forever.
    from app.main import orchestrator

    async def heartbeats_forever(_session_id: str):
        while True:
            await asyncio.sleep(0.01)
            yield RuntimeEvent(
                type="agent_status",
                message="Runtime is still running (no new output yet).",
                payload={"reason": "idle_heartbeat"},
            )

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Stuck Heartbeat Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Stuck heartbeat", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = "running"
            current.runtime_session_id = "stuck-session"
            db.add(current)
            db.commit()

        monkeypatch.setattr(orchestrator.adapter, "stream_in_background", True)
        monkeypatch.setattr(orchestrator.adapter, "subscribe_events", heartbeats_forever)
        monkeypatch.setattr(orchestrator, "_stuck_session_idle_seconds", 0.05)

        retried: list[str] = []

        async def fake_retry_task(db, task):
            from app.repository import set_task_status

            retried.append(task.id)
            return set_task_status(db, task, "starting", runtime_session_id="fresh-session")

        monkeypatch.setattr(orchestrator, "retry_task", fake_retry_task)

        asyncio.run(asyncio.wait_for(orchestrator._consume_events(task["id"], "stuck-session"), timeout=5))

        assert retried == [task["id"]]
        events = client.get(f"/tasks/{task['id']}/events").json()
        assert any(
            event["payload_json"] and event["payload_json"].get("reason") == "auto_recovered_stuck_session"
            for event in events
        )


def test_retry_accepts_model_override_and_restarts_with_new_model(monkeypatch):
    from app.main import model_catalog, orchestrator

    async def list_models():
        return ["default", "gpt-5"]

    model_catalog.clear_cache()
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Retry Model Override", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Retry override", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = "failed"
            db.add(current)
            db.commit()

        # ensure override value is allowed under fallback/default-centric catalog
        monkeypatch.setattr(orchestrator.adapter, "list_models", list_models)
        model_catalog.clear_cache()
        response = client.post(f"/tasks/{task['id']}/retry", json={"actor": "pytest", "model": "gpt-5"})
        assert response.status_code == 200
        body = response.json()
        assert body["model"] == "gpt-5"
        assert body["runtime_session_id"]

        events = client.get(f"/tasks/{task['id']}/events").json()
        assert any(item["message"] == "Retry requested with model override: gpt-5" for item in events)


def test_retry_rejects_invalid_model_override():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Retry Invalid Model", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Retry invalid", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = "failed"
            db.add(current)
            db.commit()

        response = client.post(f"/tasks/{task['id']}/retry", json={"actor": "pytest", "model": "not-a-model"})
        assert response.status_code == 400
        assert "Invalid model" in response.json()["detail"]


def test_ensure_schema_migrates_waiting_approval_to_waiting_result_approval():
    with engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM tasks")
        connection.exec_driver_sql("DELETE FROM projects")
        connection.exec_driver_sql(
            "INSERT INTO projects (id, name, repo_path, default_branch, created_at) VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)",
            ("project-migrate", "Migration", "/tmp/repo", "main"),
        )
        connection.exec_driver_sql(
            "INSERT INTO tasks (id, project_id, title, prompt, status, execution_mode, workspace_type, workspace_ref, latest_diff_summary, latest_diff_files_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            ("task-migrate", "project-migrate", "Legacy", "Prompt", "waiting_approval", "execute", "branch", "task/legacy-a1b2", "", "[]"),
        )

    ensure_schema()

    with SessionLocal() as db:
        task = get_task(db, "task-migrate")
        assert task is not None
        assert task.status == "waiting_result_approval"


def test_general_conversation_uses_shared_directory_and_leaves_it_intact(tmp_path, monkeypatch):
    from app.runtime_registry import orchestrator
    from app.schemas import RuntimeStartRequest

    workspace = tmp_path / "Workspace"
    workspace.mkdir()
    existing_file = workspace / "notes.txt"
    existing_file.write_text("keep me")
    monkeypatch.setenv("ZENBAR_GENERAL_WORKSPACE", str(workspace))
    monkeypatch.setenv("ZENBAR_ATTACHMENT_ROOT", str(tmp_path / "attachments"))
    requests: list[RuntimeStartRequest] = []
    original_start = orchestrator.adapter.start_task

    async def capture_start(request):
        requests.append(request)
        return await original_start(request)

    monkeypatch.setattr(orchestrator.adapter, "start_task", capture_start)
    created = client.post("/conversations", json={"project_id": None})
    assert created.status_code == 201
    conversation = created.json()
    assert conversation["project_id"] is None
    conversation_url = f"/conversations/{conversation['id']}"
    upload = upload_attachment(f"{conversation_url}/attachments", "question.txt", b"What is in this folder?")
    assert upload.status_code == 201, upload.text
    started = client.post(f"{conversation_url}/messages", json={"attachment_ids": [upload.json()["id"]]})
    assert started.status_code == 201, started.text
    assert started.json()["task_workspace_ref"] is None
    task_id = started.json()["task_id"]
    task_url = f"/tasks/{task_id}"
    task = client.get(task_url).json()
    assert task["project"] is None
    assert task["workspace_type"] == "directory"
    assert task["workspace_path"] == str(workspace.resolve())
    assert requests[0].working_directory == task["workspace_path"]
    assert "question.txt" in requests[0].prompt
    assert started.json()["messages"][0]["attachments"] == [upload.json()]
    assert list(workspace.iterdir()) == [existing_file]
    assert client.post(f"{task_url}/commit", json={"message": "test"}).status_code == 409
    assert client.post(f"{task_url}/approve", json={}).status_code == 200
    followed_up = client.post(f"{conversation_url}/messages", json={"content": "Tell me more"})
    assert followed_up.status_code == 201, followed_up.text
    assert followed_up.json()["task_id"] == task_id
    assert len(requests) == 1

    with SessionLocal() as db:
        stored_task = get_task(db, task_id)
        stored_task.status = "failed"
        stored_task.runtime_session_id = None
        db.commit()
    monkeypatch.setenv("ZENBAR_GENERAL_WORKSPACE", str(tmp_path))
    retried = client.post(f"{task_url}/retry", json={})
    assert retried.status_code == 200, retried.text
    assert requests[-1].working_directory == requests[0].working_directory
    assert "[현재 요청]\nTell me more" in requests[-1].prompt

    assert client.delete(conversation_url).status_code == 204
    assert client.get(task_url).status_code == 404
    assert existing_file.read_text() == "keep me"
    assert not list((tmp_path / "attachments").rglob("*.txt"))


def test_schema_migration_keeps_existing_tasks_and_conversation_links(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app import db as app_db
    from app.models import Conversation, Project, Task

    database_url = f"sqlite:///{tmp_path / 'legacy.db'}"
    legacy_engine = create_engine(database_url)
    monkeypatch.setattr(app_db, "engine", legacy_engine)
    monkeypatch.setattr(app_db, "DATABASE_URL", database_url)
    Base.metadata.create_all(legacy_engine)
    with legacy_engine.begin() as connection:
        ddl = connection.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name = 'tasks'").scalar_one()
        connection.exec_driver_sql("DROP TABLE tasks")
        connection.exec_driver_sql(ddl.replace("project_id VARCHAR", "project_id VARCHAR NOT NULL", 1))
        connection.exec_driver_sql("CREATE INDEX legacy_tasks_project ON tasks(project_id)")
    with Session(legacy_engine) as db:
        project = Project(name="Legacy", repo_path="/tmp/repo", default_branch="main")
        task = Task(project=project, title="Legacy", prompt="Original", workspace_ref="task/legacy")
        db.add(Conversation(id="legacy-conversation", project=project, task=task))
        db.commit()

    ensure_schema()
    ensure_schema()

    with Session(legacy_engine) as db:
        conversation = db.get(Conversation, "legacy-conversation")
        assert conversation.task.prompt == "Original"
        assert conversation.task.project.name == "Legacy"
        db.add(Task(title="General", prompt="New", workspace_ref="general", workspace_type="directory"))
        db.commit()
    with legacy_engine.connect() as connection:
        assert not connection.exec_driver_sql("PRAGMA foreign_key_check").all()
        assert "legacy_tasks_project" in [row[1] for row in connection.exec_driver_sql("PRAGMA index_list(tasks)")]
    legacy_engine.dispose()


def test_get_runtime_profiles_reads_codex_home_config_profiles(tmp_path, monkeypatch):
    (tmp_path / "azure-sqlgen.config.toml").write_text(
        'model = "gpt-5.5"\nmodel_provider = "azure"\napproval_policy = "on-request"\nsandbox_mode = "workspace-write"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    response = client.get("/runtime/profiles")

    assert response.status_code == 200
    body = response.json()
    assert body["profiles"] == [
        {
            "id": "azure-sqlgen",
            "description": "gpt-5.5, approval=on-request, sandbox=workspace-write",
            "model": "gpt-5.5",
        }
    ]


def test_task_can_be_created_with_a_profile(tmp_path, monkeypatch):
    (tmp_path / "azure-sqlgen.config.toml").write_text('model = "gpt-5.5"\nmodel_provider = "azure"\n')
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Profile Task", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={
                "project_id": project["id"],
                "title": "Profile task",
                "prompt": "Do work",
                "model": "default",
                "profile": "azure-sqlgen",
            },
        ).json()
        assert task["profile"] == "azure-sqlgen"


def test_task_can_be_created_with_a_profile_whose_model_is_outside_the_generic_catalog(tmp_path, monkeypatch):
    # A profile's own declared model always wins over an explicit model pick
    # (see TaskForm's profileControlsModel on the frontend), and that model
    # may be a provider-specific deployment name -- e.g. an Azure OpenAI
    # deployment like "inoberry-amansman77-gpt-5.5" -- that isn't in the
    # generic engine-wide model catalog at all. Creating a task with such a
    # profile used to 400 with "Invalid model" because the server validated
    # the submitted model against that generic catalog regardless of the
    # profile. The frontend sends exactly the profile's model in this case
    # (matches ThreadForm's profileControlsModel behavior), so this
    # reproduces the real request shape.
    (tmp_path / "azure-sqlgen.config.toml").write_text(
        'model = "inoberry-amansman77-gpt-5.5"\nmodel_provider = "azure"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Profile Custom Model", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        response = client.post(
            "/tasks",
            json={
                "project_id": project["id"],
                "title": "Profile task",
                "prompt": "Do work",
                "model": "inoberry-amansman77-gpt-5.5",
                "profile": "azure-sqlgen",
            },
        )
        assert response.status_code == 200
        task = response.json()
        assert task["profile"] == "azure-sqlgen"
        assert task["model"] == "inoberry-amansman77-gpt-5.5"


def test_task_creation_still_rejects_invalid_model_without_a_profile():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "No Profile", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        response = client.post(
            "/tasks",
            json={
                "project_id": project["id"],
                "title": "Bad model",
                "prompt": "Do work",
                "model": "not-a-real-model",
            },
        )
        assert response.status_code == 400
        assert "Invalid model" in response.json()["detail"]


def test_task_creation_rejects_invalid_model_when_profile_has_no_declared_model(tmp_path, monkeypatch):
    # A profile that doesn't itself declare a model (e.g. it only sets
    # approval_policy/sandbox_mode) must not bypass model validation.
    (tmp_path / "careful.config.toml").write_text('approval_policy = "untrusted"\n')
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Profile No Model", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        response = client.post(
            "/tasks",
            json={
                "project_id": project["id"],
                "title": "Bad model",
                "prompt": "Do work",
                "model": "not-a-real-model",
                "profile": "careful",
            },
        )
        assert response.status_code == 400
        assert "Invalid model" in response.json()["detail"]


def _create_project_for_prompts() -> dict:
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        return client.post(
            "/projects",
            json={"name": "Prompts Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()


def test_project_prompts_crud_flow():
    project = _create_project_for_prompts()

    empty = client.get(f"/projects/{project['id']}/prompts")
    assert empty.status_code == 200
    assert empty.json() == []

    created = client.post(
        f"/projects/{project['id']}/prompts",
        json={"title": "Bug triage", "content": "Look at open issues and triage them."},
    )
    assert created.status_code == 201
    prompt = created.json()
    assert prompt["title"] == "Bug triage"
    assert prompt["content"] == "Look at open issues and triage them."
    assert prompt["project_id"] == project["id"]

    second = client.post(
        f"/projects/{project['id']}/prompts",
        json={"title": "Release notes", "content": "Draft release notes for the latest changes."},
    ).json()
    assert second["position"] > prompt["position"]

    listed = client.get(f"/projects/{project['id']}/prompts").json()
    assert [p["title"] for p in listed] == ["Bug triage", "Release notes"]

    updated = client.patch(
        f"/projects/{project['id']}/prompts/{prompt['id']}",
        json={"title": "Bug triage (updated)"},
    )
    assert updated.status_code == 200
    assert updated.json()["title"] == "Bug triage (updated)"
    assert updated.json()["content"] == prompt["content"]

    deleted = client.delete(f"/projects/{project['id']}/prompts/{prompt['id']}")
    assert deleted.status_code == 204

    remaining = client.get(f"/projects/{project['id']}/prompts").json()
    assert [p["id"] for p in remaining] == [second["id"]]


def test_project_prompts_404_for_unknown_project_or_prompt():
    project = _create_project_for_prompts()

    assert client.get("/projects/does-not-exist/prompts").status_code == 404
    assert client.post(
        "/projects/does-not-exist/prompts", json={"title": "x", "content": "y"}
    ).status_code == 404

    prompt = client.post(
        f"/projects/{project['id']}/prompts", json={"title": "x", "content": "y"}
    ).json()

    other_project = _create_project_for_prompts()
    assert client.patch(
        f"/projects/{other_project['id']}/prompts/{prompt['id']}", json={"title": "z"}
    ).status_code == 404
    assert client.delete(f"/projects/{other_project['id']}/prompts/{prompt['id']}").status_code == 404
    assert client.patch(
        f"/projects/{project['id']}/prompts/does-not-exist", json={"title": "z"}
    ).status_code == 404


def test_project_prompts_reorder():
    project = _create_project_for_prompts()
    a = client.post(f"/projects/{project['id']}/prompts", json={"title": "A", "content": "a"}).json()
    b = client.post(f"/projects/{project['id']}/prompts", json={"title": "B", "content": "b"}).json()
    c = client.post(f"/projects/{project['id']}/prompts", json={"title": "C", "content": "c"}).json()
    assert [p["title"] for p in client.get(f"/projects/{project['id']}/prompts").json()] == ["A", "B", "C"]

    reordered = client.put(
        f"/projects/{project['id']}/prompts/order",
        json={"prompt_ids": [c["id"], a["id"], b["id"]]},
    )
    assert reordered.status_code == 200
    assert [p["title"] for p in reordered.json()] == ["C", "A", "B"]

    # Persisted, not just echoed back in the response.
    listed = client.get(f"/projects/{project['id']}/prompts").json()
    assert [p["title"] for p in listed] == ["C", "A", "B"]


def test_project_prompts_reorder_rejects_partial_or_mismatched_lists():
    project = _create_project_for_prompts()
    a = client.post(f"/projects/{project['id']}/prompts", json={"title": "A", "content": "a"}).json()
    b = client.post(f"/projects/{project['id']}/prompts", json={"title": "B", "content": "b"}).json()

    # Missing one of the project's own prompts.
    assert client.put(
        f"/projects/{project['id']}/prompts/order", json={"prompt_ids": [a["id"]]}
    ).status_code == 400

    # A prompt id that isn't even in this project.
    other_project = _create_project_for_prompts()
    foreign = client.post(f"/projects/{other_project['id']}/prompts", json={"title": "X", "content": "x"}).json()
    assert client.put(
        f"/projects/{project['id']}/prompts/order",
        json={"prompt_ids": [a["id"], foreign["id"]]},
    ).status_code == 400

    # Order untouched by either rejected attempt.
    assert client.put(
        f"/projects/{project['id']}/prompts/order", json={"prompt_ids": [b["id"], a["id"]]}
    ).status_code == 200
    assert [p["title"] for p in client.get(f"/projects/{project['id']}/prompts").json()] == ["B", "A"]


def test_project_prompts_reorder_404_for_unknown_project():
    assert client.put(
        "/projects/does-not-exist/prompts/order", json={"prompt_ids": []}
    ).status_code == 404


def test_global_prompts_crud_flow():
    # Not scoped to any project -- see models.GlobalPrompt's docstring for
    # why. Cleans up everything it creates since /prompts is a single
    # shared list with no per-test isolation key.
    created = client.post("/prompts", json={"title": "Refactor", "content": "Refactor this for clarity."})
    assert created.status_code == 201
    prompt = created.json()
    assert prompt["title"] == "Refactor"
    assert "project_id" not in prompt

    try:
        listed = client.get("/prompts").json()
        assert any(item["id"] == prompt["id"] for item in listed)

        updated = client.patch(f"/prompts/{prompt['id']}", json={"content": "Refactor this for clarity and brevity."})
        assert updated.status_code == 200
        assert updated.json()["content"] == "Refactor this for clarity and brevity."

        assert client.patch("/prompts/does-not-exist", json={"title": "X"}).status_code == 404
        assert client.delete("/prompts/does-not-exist").status_code == 404
    finally:
        assert client.delete(f"/prompts/{prompt['id']}").status_code == 204

    assert not any(item["id"] == prompt["id"] for item in client.get("/prompts").json())


def test_global_prompts_reorder():
    a = client.post("/prompts", json={"title": "GA", "content": "a"}).json()
    b = client.post("/prompts", json={"title": "GB", "content": "b"}).json()
    c = client.post("/prompts", json={"title": "GC", "content": "c"}).json()
    try:
        existing = {item["id"] for item in client.get("/prompts").json()}
        # Reorder must be an exact permutation of *every* global prompt
        # currently in the DB, not just this test's three -- mirror that by
        # putting these three first, keeping any others (from other tests)
        # after them in their current relative order.
        others = [item["id"] for item in client.get("/prompts").json() if item["id"] not in {a["id"], b["id"], c["id"]}]
        reordered = client.put("/prompts/order", json={"prompt_ids": [c["id"], a["id"], b["id"], *others]})
        assert reordered.status_code == 200
        ids_in_order = [item["id"] for item in reordered.json()]
        assert ids_in_order.index(c["id"]) < ids_in_order.index(a["id"]) < ids_in_order.index(b["id"])
        assert set(ids_in_order) == existing
    finally:
        for item_id in (a["id"], b["id"], c["id"]):
            client.delete(f"/prompts/{item_id}")


def test_global_prompts_reorder_rejects_partial_or_mismatched_lists():
    a = client.post("/prompts", json={"title": "GX", "content": "x"}).json()
    b = client.post("/prompts", json={"title": "GY", "content": "y"}).json()
    try:
        # Missing one of the currently-existing global prompts.
        assert client.put("/prompts/order", json={"prompt_ids": [a["id"]]}).status_code == 400
        # An id that isn't a real prompt at all.
        assert client.put(
            "/prompts/order", json={"prompt_ids": [a["id"], b["id"], "not-a-real-id"]}
        ).status_code == 400
    finally:
        client.delete(f"/prompts/{a['id']}")
        client.delete(f"/prompts/{b['id']}")


def test_project_pipelines_crud_flow():
    project = _create_project_for_prompts()
    prompt_a = client.post(
        f"/projects/{project['id']}/prompts", json={"title": "A", "content": "Do A."}
    ).json()
    prompt_b = client.post(
        f"/projects/{project['id']}/prompts", json={"title": "B", "content": "Do B."}
    ).json()

    empty = client.get(f"/projects/{project['id']}/pipelines")
    assert empty.status_code == 200
    assert empty.json() == []

    created = client.post(
        f"/projects/{project['id']}/pipelines",
        json={"name": "A then B", "prompt_ids": [prompt_a["id"], prompt_b["id"]]},
    )
    assert created.status_code == 201
    pipeline = created.json()
    assert pipeline["name"] == "A then B"
    assert pipeline["prompt_ids"] == [prompt_a["id"], prompt_b["id"]]
    assert pipeline["project_id"] == project["id"]

    listed = client.get(f"/projects/{project['id']}/pipelines").json()
    assert [p["id"] for p in listed] == [pipeline["id"]]

    reordered = client.patch(
        f"/projects/{project['id']}/pipelines/{pipeline['id']}",
        json={"name": "B then A", "prompt_ids": [prompt_b["id"], prompt_a["id"]]},
    )
    assert reordered.status_code == 200
    assert reordered.json()["name"] == "B then A"
    assert reordered.json()["prompt_ids"] == [prompt_b["id"], prompt_a["id"]]

    deleted = client.delete(f"/projects/{project['id']}/pipelines/{pipeline['id']}")
    assert deleted.status_code == 204
    assert client.get(f"/projects/{project['id']}/pipelines").json() == []


def test_project_pipelines_reject_prompts_from_another_project():
    project = _create_project_for_prompts()
    other_project = _create_project_for_prompts()
    foreign_prompt = client.post(
        f"/projects/{other_project['id']}/prompts", json={"title": "Foreign", "content": "..."}
    ).json()

    response = client.post(
        f"/projects/{project['id']}/pipelines",
        json={"name": "Bad", "prompt_ids": [foreign_prompt["id"]]},
    )
    assert response.status_code == 400


def test_project_pipelines_404_for_unknown_project_or_pipeline():
    project = _create_project_for_prompts()

    assert client.get("/projects/does-not-exist/pipelines").status_code == 404
    prompt = client.post(
        f"/projects/{project['id']}/prompts", json={"title": "x", "content": "y"}
    ).json()
    assert client.post(
        "/projects/does-not-exist/pipelines", json={"name": "x", "prompt_ids": [prompt["id"]]}
    ).status_code == 404

    pipeline = client.post(
        f"/projects/{project['id']}/pipelines", json={"name": "x", "prompt_ids": [prompt["id"]]}
    ).json()

    other_project = _create_project_for_prompts()
    assert client.patch(
        f"/projects/{other_project['id']}/pipelines/{pipeline['id']}", json={"name": "z"}
    ).status_code == 404
    assert client.delete(f"/projects/{other_project['id']}/pipelines/{pipeline['id']}").status_code == 404
    assert client.patch(
        f"/projects/{project['id']}/pipelines/does-not-exist", json={"name": "z"}
    ).status_code == 404


def test_pipeline_execution_auto_advances_through_all_steps_and_completes():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Pipeline Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()

        prompt_specs = [
            ("Step 1", "Do the first thing."),
            ("Step 2", "Do the second thing."),
            ("Step 3", "Do the third thing."),
        ]
        prompt_ids = []
        for title, content in prompt_specs:
            prompt = client.post(
                f"/projects/{project['id']}/prompts",
                json={"title": title, "content": content},
            ).json()
            prompt_ids.append(prompt["id"])

        pipeline = client.post(
            f"/projects/{project['id']}/pipelines",
            json={"name": "Full Flow", "prompt_ids": prompt_ids},
        )
        assert pipeline.status_code == 201
        pipeline_id = pipeline.json()["id"]

        conversation = client.post(
            "/conversations",
            json={"project_id": project["id"], "title": "Pipeline run"},
        ).json()

        response = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"content": "", "pipeline_id": pipeline_id},
        )
        assert response.status_code == 201
        body = response.json()

        # Fully automatic (no per-step approval): by the time the request
        # returns, all 3 steps have run to completion via the mock adapter's
        # synchronous event consumption.
        assert body["task_pipeline_id"] == pipeline_id
        assert body["task_pipeline_name"] == "Full Flow"
        assert body["task_pipeline_step_index"] == 2
        assert body["task_pipeline_total_steps"] == 3
        assert body["task_status"] == "completed"

        # Each step's prompt content appears as its own user message, in order.
        user_messages = [m["content"] for m in body["messages"] if m["role"] == "user"]
        assert user_messages == [content for _, content in prompt_specs]

        task = client.get(f"/tasks/{body['task_id']}").json()
        assert task["status"] == "completed"
        assert task["pipeline_step_index"] == 2
        assert task["pipeline_total_steps"] == 3


def test_pipeline_start_prepends_typed_content_to_first_step_only():
    # Regression: starting a pipeline used to always send `content: ""` on
    # the frontend, and the backend fully discarded whatever was sent
    # anyway -- overwriting it outright with the first step's saved prompt.
    # That left no way to point a generic pipeline template (e.g. "Review
    # the issue and fix it.") at something specific (e.g. "Issue #123") when
    # starting it. Now typed content is prepended to step 1 only; steps 2+
    # come from pipeline_steps_json verbatim, untouched by what was typed.
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Pipeline Param Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()

        prompt_specs = [("Step 1", "Review the issue and fix it."), ("Step 2", "Open a PR.")]
        prompt_ids = []
        for title, content in prompt_specs:
            prompt = client.post(
                f"/projects/{project['id']}/prompts",
                json={"title": title, "content": content},
            ).json()
            prompt_ids.append(prompt["id"])

        pipeline_id = client.post(
            f"/projects/{project['id']}/pipelines",
            json={"name": "Parametrized Flow", "prompt_ids": prompt_ids},
        ).json()["id"]

        conversation = client.post(
            "/conversations",
            json={"project_id": project["id"], "title": "Pipeline run with param"},
        ).json()

        response = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"content": "Issue #123", "pipeline_id": pipeline_id},
        )
        assert response.status_code == 201
        body = response.json()

        user_messages = [m["content"] for m in body["messages"] if m["role"] == "user"]
        assert user_messages == [
            "Issue #123\n\nReview the issue and fix it.",
            "Open a PR.",
        ]

        task = client.get(f"/tasks/{body['task_id']}").json()
        assert task["prompt"] == "Issue #123\n\nReview the issue and fix it."


def test_pipeline_start_without_typed_content_still_works():
    # The empty-content case (pick a pipeline, send nothing) must keep
    # working exactly as before -- this is the common case for pipelines
    # whose first step needs no per-run parameter.
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Pipeline No Param Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        prompt_id = client.post(
            f"/projects/{project['id']}/prompts",
            json={"title": "Step 1", "content": "Do the thing."},
        ).json()["id"]
        pipeline_id = client.post(
            f"/projects/{project['id']}/pipelines",
            json={"name": "No Param Flow", "prompt_ids": [prompt_id]},
        ).json()["id"]
        conversation = client.post(
            "/conversations",
            json={"project_id": project["id"], "title": "Pipeline run no param"},
        ).json()

        response = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"content": "", "pipeline_id": pipeline_id},
        )
        assert response.status_code == 201
        user_messages = [m["content"] for m in response.json()["messages"] if m["role"] == "user"]
        assert user_messages == ["Do the thing."]


def test_pipeline_advances_from_a_plain_completed_status_too():
    # Regression: hit for real in production. _advance_pipeline_if_needed
    # used to only advance a pipeline from "waiting_result_approval" -- but
    # that status means the runtime paused *mid-turn* to ask permission for
    # one specific file edit or command (item/fileChange/requestApproval),
    # which most turns never trigger at all (e.g. the default
    # sandbox=workspace-write grants broad write access upfront, so there's
    # nothing to ask permission for). A real pipeline task ran a full turn
    # end to end -- ~450 events, dozens of file edits and commands -- and
    # went straight from "running" to "completed" without a single
    # approval request anywhere in it, so the pipeline silently stalled
    # after step 1 with no failure event and no visible sign anything was
    # wrong.
    #
    # Isolated on purpose rather than driven through a real pipeline start:
    # the mock adapter's own script always produces a
    # result_approval_requested event, which (via the pre-existing
    # approval branch's own cascade) runs a whole small pipeline to full
    # completion synchronously within one request -- there's no natural
    # point to catch it "paused after step 1" to exercise the new branch.
    # This constructs that state directly and checks _advance_pipeline_if_
    # needed's decision (call followup_task, not approve_task) instead.
    import app.service as service_module
    from app.main import orchestrator
    from app.repository import set_task_pipeline_step, set_task_status

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Pipeline Completed-Only Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={
                "project_id": project["id"],
                "title": "Completed-only pipeline task",
                "prompt": "Do the first thing.",
                "model": "default",
            },
        ).json()

        followup_calls: list[tuple[str, str]] = []

        async def fake_followup_task(self, db, task, content, selected_skill=None):
            followup_calls.append((task.id, content))
            return set_task_status(db, task, "running")

        original_followup = service_module.TaskOrchestrator.followup_task
        original_approve = service_module.TaskOrchestrator.approve_task

        async def failing_approve_task(self, db, task):
            raise AssertionError("approve_task must not be called when the task is already completed")

        service_module.TaskOrchestrator.followup_task = fake_followup_task
        service_module.TaskOrchestrator.approve_task = failing_approve_task
        try:
            with SessionLocal() as db:
                db_task = get_task(db, task["id"])
                db_task.pipeline_id = "fake-pipeline-id"
                db_task.pipeline_name = "Fake Pipeline"
                db_task.pipeline_steps_json = json.dumps(
                    [
                        {"prompt_id": "p1", "title": "Step 1", "content": "Do the first thing."},
                        {"prompt_id": "p2", "title": "Step 2", "content": "Do the second thing."},
                    ]
                )
                db_task = set_task_pipeline_step(db, db_task, 0)
                db_task = set_task_status(db, db_task, "completed")

                db_task = asyncio.run(orchestrator._advance_pipeline_if_needed(db, db_task))

                assert db_task.pipeline_step_index == 1
        finally:
            service_module.TaskOrchestrator.followup_task = original_followup
            service_module.TaskOrchestrator.approve_task = original_approve

        assert followup_calls == [(task["id"], "Do the second thing.")]


def test_pipeline_stops_and_reports_failure_when_a_step_fails():
    from app.main import orchestrator
    from app.schemas import RuntimeEvent, RuntimeSession

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Pipeline Failure Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()

        prompt_ids = []
        for title, content in [("Step 1", "Do the first thing."), ("Step 2", "Do the second thing.")]:
            prompt_ids.append(
                client.post(
                    f"/projects/{project['id']}/prompts", json={"title": title, "content": content}
                ).json()["id"]
            )

        pipeline_id = client.post(
            f"/projects/{project['id']}/pipelines",
            json={"name": "Will Fail", "prompt_ids": prompt_ids},
        ).json()["id"]

        conversation = client.post(
            "/conversations",
            json={"project_id": project["id"], "title": "Pipeline failure run"},
        ).json()

        original_followup = orchestrator.adapter.followup_task

        async def failing_followup(session_id: str, message: str, selected_skill: str | None = None):
            # Simulate step 2 failing instead of completing normally.
            orchestrator.adapter._events.setdefault(session_id, []).append(
                RuntimeEvent(type="failed", message="Simulated step failure")
            )
            return RuntimeSession(session_id=session_id, effective_model="default")

        orchestrator.adapter.followup_task = failing_followup
        try:
            response = client.post(
                f"/conversations/{conversation['id']}/messages",
                json={"content": "", "pipeline_id": pipeline_id},
            )
        finally:
            orchestrator.adapter.followup_task = original_followup

        assert response.status_code == 201
        body = response.json()
        assert body["task_status"] == "failed"
        # Advanced to (and failed on) step index 1 -- the pipeline did not
        # silently skip ahead or retry.
        assert body["task_pipeline_step_index"] == 1


def test_task_prompt_no_longer_auto_instructs_commit_push_or_pull_request():
    # Regression: this prompt used to unconditionally tell execute-mode
    # tasks to "commit, push, and open a GitHub pull request" once done,
    # regardless of what the user's own prompt actually asked for. Removed
    # at the user's explicit request after it caused real problems: it fired
    # even for purely informational requests with no code-change intent
    # (pushing the agent to manufacture a change just to have something to
    # commit/PR against), and it hardcoded "GitHub pull request", which
    # doesn't hold for GitLab-backed projects -- the agent adapted by
    # opening a GitLab MR on its own, via ad-hoc token-based push auth whose
    # token then ended up logged in the task's event history. The user now
    # asks for commit/push/PR explicitly in the prompt itself when wanted.
    from app.runtime.base import _prompt_with_workspace
    from app.schemas import RuntimeStartRequest

    request = RuntimeStartRequest(
        task_id="t1",
        title="Fix thing",
        prompt="Fix the thing.",
        model="default",
        reasoning_effort="medium",
        repo_path="/srv/repo",
        working_directory="/tmp/ws",
        default_branch="main",
        execution_mode="execute",
        workspace_type="worktree",
        workspace_ref="proj/fix-thing-a1b2",
    )

    prompt = _prompt_with_workspace(request)

    assert "pull request" not in prompt.lower()
    assert "commit" not in prompt.lower()
    assert "push" not in prompt.lower()
    assert "do not merge" not in prompt.lower()
    # The workspace context and the user's own prompt text are still there.
    assert "proj/fix-thing-a1b2" in prompt
    assert "main" in prompt
    assert "Fix the thing." in prompt


def test_plan_mode_prompt_does_not_ask_for_a_pull_request():
    from app.runtime.base import _prompt_with_workspace
    from app.schemas import RuntimeStartRequest

    request = RuntimeStartRequest(
        task_id="t2",
        title="Plan thing",
        prompt="Plan the thing.",
        model="default",
        reasoning_effort="medium",
        repo_path="/srv/repo",
        working_directory="/tmp/ws",
        default_branch="main",
        execution_mode="plan",
        workspace_type="worktree",
        workspace_ref="proj/plan-thing-a1b2",
    )

    prompt = _prompt_with_workspace(request)

    assert "pull request" not in prompt.lower()


def test_classify_rate_limit_windows_distinguishes_by_duration():
    # Real shape returned by the App Server's account/rateLimits/read RPC,
    # confirmed live against the actual running server: a weekly window
    # reports windowDurationMins=10080 (7*24*60). No secondary/5h example
    # was available live, so this uses a plausible 300-minute value for it.
    from app.runtime.usage import _classify_rate_limit_windows

    primary = {"usedPercent": 12, "windowDurationMins": 10080, "resetsAt": 1787844336}
    secondary = {"usedPercent": 40, "windowDurationMins": 300, "resetsAt": 1787700000}

    session, week = _classify_rate_limit_windows(primary, secondary)

    assert week is not None
    assert week.percent_used == 12
    assert session is not None
    assert session.percent_used == 40
    # resets_at is set alongside resets_label so the frontend can compute
    # its own "N일 M시간 후" countdown instead of just the absolute label.
    assert week.resets_at is not None
    assert session.resets_at is not None


def test_classify_rate_limit_windows_handles_missing_secondary():
    from app.runtime.usage import _classify_rate_limit_windows

    session, week = _classify_rate_limit_windows({"usedPercent": 0, "windowDurationMins": 10080, "resetsAt": None}, None)

    assert session is None
    assert week is not None
    assert week.percent_used == 0
    # No resetsAt -> no crash, just no label/timestamp.
    assert week.resets_label is None
    assert week.resets_at is None


def test_parse_github_remote_handles_https_and_ssh_forms():
    from app.github_pr import parse_github_remote

    assert parse_github_remote("https://github.com/yna-team/ohso.git") == ("yna-team", "ohso")
    assert parse_github_remote("https://github.com/yna-team/ohso") == ("yna-team", "ohso")
    assert parse_github_remote("git@github.com:yna-team/ohso.git") == ("yna-team", "ohso")
    assert parse_github_remote("https://x-access-token:tok@github.com/yna-team/ohso.git") == ("yna-team", "ohso")
    # Non-GitHub remotes must not be treated as GitHub.
    assert parse_github_remote("https://gitlab.example.com/team/repo.git") is None
    assert parse_github_remote("/tmp/local/bare.git") is None


def test_approve_records_merge_outcome_event_and_still_succeeds_without_a_pull_request():
    # The approval itself must never fail just because the merge couldn't
    # happen (here: the test repo's origin is a local path, not GitHub).
    with TemporaryDirectory() as tmpdir:
        repo, _ = init_repo_with_remote_paths(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Merge On Approve", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Merge me", "prompt": "Do work", "model": "default"},
        ).json()

        approved = client.post(f"/tasks/{task['id']}/approve", json={"actor": "pytest"})
        assert approved.status_code == 200
        assert approved.json()["status"] == "completed"

        events = client.get(f"/tasks/{task['id']}/events").json()
        merge_events = [
            e for e in events
            if e["payload_json"] and e["payload_json"].get("source") == "pull_request_merge"
        ]
        assert len(merge_events) == 1
        assert merge_events[0]["payload_json"]["ok"] is False


def test_approve_merges_pull_request_when_one_exists(monkeypatch):
    from app import service as service_module
    from app.github_pr import MergeResult

    calls: list[tuple[str, str]] = []

    async def fake_merge(workspace_path: str, branch: str, merge_method: str = "squash"):
        calls.append((workspace_path, branch))
        return MergeResult(True, "Merged pull request #42", 42, "https://github.com/o/r/pull/42")

    monkeypatch.setattr(service_module, "merge_pull_request_for_branch", fake_merge)

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Merge Success", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Merge me", "prompt": "Do work", "model": "default"},
        ).json()

        approved = client.post(f"/tasks/{task['id']}/approve", json={"actor": "pytest"})
        assert approved.status_code == 200

        # Merged the task's own branch, in its own workspace.
        assert len(calls) == 1
        assert calls[0][0] == task["workspace_path"]
        assert calls[0][1] == task["workspace_ref"]

        events = client.get(f"/tasks/{task['id']}/events").json()
        merge_events = [
            e for e in events
            if e["payload_json"] and e["payload_json"].get("source") == "pull_request_merge"
        ]
        assert len(merge_events) == 1
        assert merge_events[0]["payload_json"]["ok"] is True
        assert merge_events[0]["payload_json"]["pr_number"] == 42


def test_approve_does_not_attempt_merge_for_plan_mode_tasks(monkeypatch):
    from app import service as service_module

    calls: list[str] = []

    async def fake_merge(workspace_path: str, branch: str, merge_method: str = "squash"):
        calls.append(branch)
        raise AssertionError("plan-mode tasks must not attempt a merge")

    monkeypatch.setattr(service_module, "merge_pull_request_for_branch", fake_merge)

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Plan No Merge", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={
                "project_id": project["id"],
                "title": "Plan it",
                "prompt": "Plan work",
                "model": "default",
                "execution_mode": "plan",
            },
        ).json()

        asyncio.run(asyncio.sleep(0.08))
        # Plan tasks complete without a result-approval step, so there is
        # nothing to approve -- the point is simply that no merge was tried.
        assert calls == []


def test_retry_marks_task_failed_when_starting_a_fresh_session_raises(monkeypatch):
    # Regression: retry_task moves the task to "starting" before opening the
    # runtime session. If that raised, the task used to be stranded in
    # "starting" with no session -- an ACTIVE status, so the UI showed it as
    # perpetually in progress and it could never be retried again.
    from app.main import orchestrator

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Retry Stuck", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Retry me", "prompt": "Do work", "model": "default"},
        ).json()

        # Get it into a retryable terminal state first.
        client.post(f"/tasks/{task['id']}/stop", json={"actor": "pytest"})

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            current.runtime_session_id = None
            db.add(current)
            db.commit()

        async def boom(request):
            raise RuntimeError("runtime refused to start")

        monkeypatch.setattr(orchestrator.adapter, "start_task", boom)

        response = client.post(f"/tasks/{task['id']}/retry", json={"actor": "pytest"})
        assert response.status_code == 409

        after = client.get(f"/tasks/{task['id']}").json()
        assert after["status"] == "failed"
        assert after["status"] not in ACTIVE_STATUSES_FOR_TEST


def test_reconcile_heals_active_task_left_without_a_runtime_session():
    # An active status is only ever set alongside opening a session, so an
    # active task with no session means the process died in between. Nothing
    # else can heal it: reconcile's main query requires a session and
    # reconcile_task_runtime_session early-returns without one.
    from app.main import orchestrator

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Orphan Heal", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Orphan", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            current.status = "starting"
            current.runtime_session_id = None
            db.add(current)
            db.commit()

        healed = asyncio.run(orchestrator.reconcile_active_tasks())
        assert healed >= 1

        after = client.get(f"/tasks/{task['id']}").json()
        assert after["status"] == "failed"

        events = client.get(f"/tasks/{task['id']}/events").json()
        assert any(
            e["payload_json"] and e["payload_json"].get("reason") == "orphaned_active_task_no_session"
            for e in events
        )


def test_reconcile_leaves_healthy_active_tasks_alone():
    from app.main import orchestrator

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Healthy Active", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Healthy", "prompt": "Do work", "model": "default"},
        ).json()

        # Task has a live mock session and is waiting on approval -- must not
        # be swept up by the orphan healing.
        before = client.get(f"/tasks/{task['id']}").json()
        assert before["runtime_session_id"]

        asyncio.run(orchestrator.reconcile_active_tasks())

        after = client.get(f"/tasks/{task['id']}").json()
        assert after["status"] == before["status"]


def test_conversation_pr_info_attaches_each_prs_own_diff():
    # Regression: several PR/MR cards used to sit above a single flat file
    # list sourced from only the most-recently-mentioned PR/MR, with no way
    # to tell which files belonged to which card. Each PrInfoResponse now
    # carries its own `diff`, fetched by that PR/MR's own URL.
    from app.repository import add_conversation_message
    from app.schemas import AddConversationMessageRequest, TaskDiff
    from app.pr_info import PrInfo

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Multi PR Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()

        conversation = client.post(
            "/conversations",
            json={"project_id": project["id"], "title": "Multi PR conversation"},
        ).json()

        first_url = "https://github.com/acme/widgets/pull/11"
        second_url = "https://github.com/acme/widgets/pull/22"

        with SessionLocal() as db:
            add_conversation_message(
                db, conversation["id"], AddConversationMessageRequest(role="assistant", content=f"Opened PR: {first_url}")
            )
            add_conversation_message(
                db, conversation["id"], AddConversationMessageRequest(role="assistant", content=f"Opened a follow-up PR: {second_url}")
            )

        def fake_info(url: str) -> PrInfo:
            number = 11 if url == first_url else 22
            return PrInfo(
                platform="github",
                number=number,
                title=f"PR #{number}",
                description=None,
                state="open",
                url=url,
                source_branch="feature",
                target_branch="main",
                author="octocat",
                merged_at=None,
            )

        def fake_diff(url: str) -> TaskDiff:
            files = [f"file-{11 if url == first_url else 22}.py"]
            return TaskDiff(files_changed=files, summary="Updated 1 file(s).", raw_diff=f"diff --git a/{files[0]} ...")

        async def fake_fetch_pr_or_mr_info(url: str):
            return fake_info(url)

        async def fake_fetch_pr_or_mr_diff(url: str):
            return fake_diff(url)

        from app.routers import conversations as main_module

        original_info = main_module.fetch_pr_or_mr_info
        original_diff = main_module.fetch_pr_or_mr_diff
        main_module.fetch_pr_or_mr_info = fake_fetch_pr_or_mr_info
        main_module.fetch_pr_or_mr_diff = fake_fetch_pr_or_mr_diff
        try:
            response = client.get(f"/conversations/{conversation['id']}/pr-info")
        finally:
            main_module.fetch_pr_or_mr_info = original_info
            main_module.fetch_pr_or_mr_diff = original_diff

        assert response.status_code == 200
        body = response.json()
        # Most-recently-mentioned first.
        assert [item["url"] for item in body] == [second_url, first_url]
        assert body[0]["diff"]["files_changed"] == ["file-22.py"]
        assert body[1]["diff"]["files_changed"] == ["file-11.py"]
        # Regression: this list is polled every 15s while a task is active,
        # and raw_diff is where nearly all of the payload lives (measured
        # live: 95KB of a 110KB response) -- must be stripped here even
        # though the underlying fetch has one, since the collapsed
        # "변경 파일 보기 (N)" toggle only needs files_changed.
        assert body[0]["diff"]["raw_diff"] is None
        assert body[1]["diff"]["raw_diff"] is None

        # The full diff (with raw_diff) is available on demand, scoped to
        # URLs actually mentioned in this conversation.
        main_module.fetch_pr_or_mr_diff = fake_fetch_pr_or_mr_diff
        try:
            on_demand = client.get(f"/conversations/{conversation['id']}/pr-diff", params={"url": first_url})
        finally:
            main_module.fetch_pr_or_mr_diff = original_diff
        assert on_demand.status_code == 200
        assert on_demand.json()["raw_diff"] == "diff --git a/file-11.py ..."

        not_mentioned = client.get(
            f"/conversations/{conversation['id']}/pr-diff",
            params={"url": "https://github.com/acme/widgets/pull/999"},
        )
        assert not_mentioned.status_code == 404


def test_pr_reviewed_toggle_is_per_url_and_survives_relisting():
    # Marking one PR/MR reviewed must not affect a sibling one in the same
    # conversation (the "형제 레포지토리" pattern this project actually
    # hits -- a task mentioning two separate repos' PR/MRs).
    from app.repository import add_conversation_message
    from app.schemas import AddConversationMessageRequest, TaskDiff
    from app.pr_info import PrInfo

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Review Toggle Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        conversation = client.post(
            "/conversations",
            json={"project_id": project["id"], "title": "Review toggle conversation"},
        ).json()

        first_url = "https://github.com/acme/widgets/pull/11"
        second_url = "https://github.com/acme/widgets/pull/22"
        with SessionLocal() as db:
            add_conversation_message(
                db, conversation["id"], AddConversationMessageRequest(role="assistant", content=f"Opened PR: {first_url}")
            )
            add_conversation_message(
                db, conversation["id"], AddConversationMessageRequest(role="assistant", content=f"Opened PR: {second_url}")
            )

        async def fake_fetch_pr_or_mr_info(url: str):
            number = 11 if url == first_url else 22
            return PrInfo(
                platform="github", number=number, title=f"PR #{number}", description=None, state="open",
                url=url, source_branch="feature", target_branch="main", author="octocat", merged_at=None,
            )

        async def fake_fetch_pr_or_mr_diff(url: str):
            return TaskDiff(files_changed=[], summary="", raw_diff=None)

        from app.routers import conversations as main_module

        original_info = main_module.fetch_pr_or_mr_info
        original_diff = main_module.fetch_pr_or_mr_diff
        main_module.fetch_pr_or_mr_info = fake_fetch_pr_or_mr_info
        main_module.fetch_pr_or_mr_diff = fake_fetch_pr_or_mr_diff
        try:
            # Neither reviewed yet.
            listed = client.get(f"/conversations/{conversation['id']}/pr-info").json()
            assert {item["url"]: item["is_reviewed"] for item in listed} == {first_url: False, second_url: False}

            mark = client.put(
                f"/conversations/{conversation['id']}/pr-reviews", json={"url": first_url, "reviewed": True}
            )
            assert mark.status_code == 204

            listed = client.get(f"/conversations/{conversation['id']}/pr-info").json()
            assert {item["url"]: item["is_reviewed"] for item in listed} == {first_url: True, second_url: False}

            # Un-reviewing is idempotent and doesn't error even if called twice.
            for _ in range(2):
                unmark = client.put(
                    f"/conversations/{conversation['id']}/pr-reviews", json={"url": first_url, "reviewed": False}
                )
                assert unmark.status_code == 204
            listed = client.get(f"/conversations/{conversation['id']}/pr-info").json()
            assert {item["url"]: item["is_reviewed"] for item in listed} == {first_url: False, second_url: False}
        finally:
            main_module.fetch_pr_or_mr_info = original_info
            main_module.fetch_pr_or_mr_diff = original_diff


def test_pr_reviewed_404_for_unknown_conversation():
    response = client.put(
        "/conversations/does-not-exist/pr-reviews",
        json={"url": "https://github.com/acme/widgets/pull/1", "reviewed": True},
    )
    assert response.status_code == 404


def test_get_task_events_excludes_technical_types_and_reports_hidden_count():
    # Regression: command_executed/agent_status events dominate a
    # long-running task's payload (measured live: 98% of bytes on a
    # 9655-event task) while the frontend already keeps them collapsed
    # behind an "Expand"/"View technical events" toggle by default -- so
    # fetching their full bodies on every poll was pure waste. exclude_types
    # filters them out server-side; the hidden count still needs to reach
    # the frontend (for the toggle's label) without changing the response
    # shape, so it rides along as a header.
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Events Filter Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Events Filter Task", "prompt": "Do work", "model": "default"},
        ).json()

        unfiltered = client.get(f"/tasks/{task['id']}/events")
        assert unfiltered.status_code == 200
        # No filter applied -> no header, unchanged from before this feature existed.
        assert "X-Excluded-Event-Count" not in unfiltered.headers
        baseline_technical = sum(
            1 for e in unfiltered.json() if e["type"] in ("command_executed", "agent_status")
        )

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            for i in range(3):
                append_event(db, current, RuntimeEvent(type="command_executed", message=f"cmd {i}"))
            append_event(db, current, RuntimeEvent(type="agent_status", message="thinking"))
            append_event(db, current, RuntimeEvent(type="plan_updated", message="plan", payload={"plan": []}))

        filtered = client.get(f"/tasks/{task['id']}/events?exclude_types=command_executed,agent_status")
        assert filtered.status_code == 200
        filtered_types = [e["type"] for e in filtered.json()]
        assert "command_executed" not in filtered_types
        assert "agent_status" not in filtered_types
        assert "plan_updated" in filtered_types
        # 3 command_executed + 1 agent_status just added, plus whatever the
        # mock adapter's own task startup already produced.
        assert filtered.headers["X-Excluded-Event-Count"] == str(baseline_technical + 4)


def test_conversations_preview_count_limits_per_project_but_keeps_active_tasks():
    # Regression/feature: the conversations list is polled repeatedly while
    # the dashboard is open (measured live: 35KB every 8s just from this),
    # but the UI only shows the first few per project by default -- most of
    # that payload was never even rendered. preview_count caps how many
    # conversations per project come back, EXCEPT any conversation whose
    # task is still active, which must always be included regardless of
    # position -- otherwise a task that completes past the cutoff would
    # never trigger the frontend's completion-notification watcher.
    from datetime import datetime, timedelta

    from sqlalchemy import update

    from app.models import Conversation
    from app.repository import set_task_status

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Preview Count Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()

        conversation_ids: list[str] = []
        for i in range(5):
            conv = client.post(
                "/conversations",
                json={"project_id": project["id"], "title": f"Conversation {i}"},
            ).json()
            conversation_ids.append(conv["id"])
            # Space out updated_at so ordering (most-recent-first) is
            # deterministic instead of depending on same-millisecond ties.
            with SessionLocal() as db:
                db.execute(
                    update(Conversation)
                    .where(Conversation.id == conv["id"])
                    .values(updated_at=datetime(2026, 1, 1) + timedelta(minutes=i))
                )
                db.commit()

        # The oldest one (index 0, last in updated_at-desc order -- past a
        # preview_count=2 cutoff) gets an active task attached directly, to
        # prove it survives the cutoff on that basis alone.
        oldest_conv_id = conversation_ids[0]
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Still running", "prompt": "Do work", "model": "default"},
        ).json()
        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            set_task_status(db, current, "running")
            # task_id and updated_at set together in one statement: setting
            # task_id alone would trigger the column's onupdate=utcnow
            # default and silently overwrite the deliberately-old
            # updated_at back to "now" (onupdate only applies to columns
            # NOT explicitly included in values()), which would defeat the
            # point of this conversation being past the preview cutoff.
            db.execute(
                update(Conversation)
                .where(Conversation.id == oldest_conv_id)
                .values(task_id=task["id"], updated_at=datetime(2026, 1, 1))
            )
            db.commit()

        unfiltered = client.get("/conversations")
        assert unfiltered.status_code == 200
        assert len([c for c in unfiltered.json() if c["project_id"] == project["id"]]) == 5

        preview = client.get("/conversations", params={"preview_count": 2})
        assert preview.status_code == 200
        preview_ids = [c["id"] for c in preview.json() if c["project_id"] == project["id"]]
        # Newest 2 (indices 4, 3) plus the active-task one (index 0), even
        # though index 0 is otherwise well past the preview_count=2 cutoff.
        assert set(preview_ids) == {conversation_ids[4], conversation_ids[3], oldest_conv_id}

        counts = client.get("/conversations/counts")
        assert counts.status_code == 200
        assert counts.json()[project["id"]] == 5


def test_conversation_is_unread_true_only_when_newest_message_is_from_assistant():
    # A conversation should only read as "unread" when the agent actually
    # said something new -- the user's own message (e.g. what they just
    # typed, still sitting as the newest message before the agent replies)
    # must never flip it on, or every conversation would show as unread the
    # instant you sent a message in it.
    from app.repository import add_conversation_message
    from app.schemas import AddConversationMessageRequest

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Unread Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        conversation = client.post(
            "/conversations",
            json={"project_id": project["id"], "title": "Unread conversation"},
        ).json()

        # No messages at all yet -- not unread.
        listed = client.get("/conversations").json()
        assert next(c for c in listed if c["id"] == conversation["id"])["is_unread"] is False

        with SessionLocal() as db:
            add_conversation_message(
                db, conversation["id"], AddConversationMessageRequest(role="user", content="Do the thing")
            )
        # Newest message is the user's own -- still not unread.
        listed = client.get("/conversations").json()
        assert next(c for c in listed if c["id"] == conversation["id"])["is_unread"] is False

        with SessionLocal() as db:
            add_conversation_message(
                db, conversation["id"], AddConversationMessageRequest(role="assistant", content="Done.")
            )
        # Newest message is the agent's -- unread.
        listed = client.get("/conversations").json()
        assert next(c for c in listed if c["id"] == conversation["id"])["is_unread"] is True


def test_conversation_last_response_at_is_the_latest_assistant_message():
    # The list shows when the agent last replied. updated_at can't stand in
    # for that: the user's own messages (and opening the conversation) move it.
    from app.repository import add_conversation_message
    from app.schemas import AddConversationMessageRequest

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Last Response Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        conversation = client.post(
            "/conversations",
            json={"project_id": project["id"], "title": "Last response conversation"},
        ).json()

        def listed_last_response_at():
            listed = client.get("/conversations").json()
            return next(c for c in listed if c["id"] == conversation["id"])["last_response_at"]

        assert listed_last_response_at() is None

        with SessionLocal() as db:
            add_conversation_message(
                db, conversation["id"], AddConversationMessageRequest(role="user", content="Do the thing")
            )
        assert listed_last_response_at() is None

        with SessionLocal() as db:
            reply = add_conversation_message(
                db, conversation["id"], AddConversationMessageRequest(role="assistant", content="Done.")
            )
            reply_at = reply.created_at
        first = listed_last_response_at()
        assert first is not None and first.endswith("Z")
        assert datetime.fromisoformat(first.replace("Z", "+00:00")).replace(tzinfo=None) == reply_at.replace(tzinfo=None)

        with SessionLocal() as db:
            add_conversation_message(
                db, conversation["id"], AddConversationMessageRequest(role="user", content="And another")
            )
        # A newer user message doesn't count as a response.
        assert listed_last_response_at() == first


def test_conversation_read_endpoint_clears_is_unread():
    from app.repository import add_conversation_message
    from app.schemas import AddConversationMessageRequest

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Mark Read Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        conversation = client.post(
            "/conversations",
            json={"project_id": project["id"], "title": "Mark read conversation"},
        ).json()
        with SessionLocal() as db:
            add_conversation_message(
                db, conversation["id"], AddConversationMessageRequest(role="assistant", content="Done.")
            )
        listed = client.get("/conversations").json()
        before = next(c for c in listed if c["id"] == conversation["id"])
        assert before["is_unread"] is True

        mark_read = client.post(f"/conversations/{conversation['id']}/read")
        assert mark_read.status_code == 204

        listed = client.get("/conversations").json()
        after = next(c for c in listed if c["id"] == conversation["id"])
        assert after["is_unread"] is False
        # Opening a conversation is not activity: it must not move the
        # conversation up the list, which is ordered by updated_at.
        assert after["updated_at"] == before["updated_at"]

        # A later assistant message flips it back on -- reading isn't a
        # one-time flag, it's "as of last_read_at".
        with SessionLocal() as db:
            add_conversation_message(
                db, conversation["id"], AddConversationMessageRequest(role="assistant", content="One more thing.")
            )
        listed = client.get("/conversations").json()
        assert next(c for c in listed if c["id"] == conversation["id"])["is_unread"] is True


def test_conversation_message_pages_keep_order_across_timestamp_ties():
    from app.models import ConversationMessage

    conversation = client.post("/conversations", json={"title": "History"}).json()
    conversation_id = conversation["id"]
    path = f"/conversations/{conversation_id}"
    timestamp = datetime.fromisoformat("2026-10-01T12:00:00+00:00")

    def seed_messages(start, stop):
        with SessionLocal() as db:
            db.add_all(
                ConversationMessage(
                    id=f"{conversation_id}-{i:02}",
                    conversation_id=conversation_id,
                    role="assistant",
                    content=str(i),
                    created_at=timestamp,
                )
                for i in reversed(range(start, stop))
            )
            db.commit()

    seed_messages(0, 9)
    latest = client.get(path, params={"limit": 5}).json()
    assert [m["content"] for m in latest["messages"]] == ["4", "5", "6", "7", "8"]
    assert latest["has_more_messages"] is True
    before = latest["messages"][0]["id"]
    after = latest["messages"][-1]["id"]

    idle = client.get(path, params={"limit": 2, "after": after}).json()
    assert idle["messages"] == []
    assert idle["has_more_messages"] is False

    seed_messages(9, 12)
    older = client.get(path, params={"limit": 5, "before": before}).json()
    assert [m["content"] for m in older["messages"]] == ["0", "1", "2", "3"]
    assert older["has_more_messages"] is False

    newer = client.get(path, params={"limit": 2, "after": after}).json()
    assert [m["content"] for m in newer["messages"]] == ["9", "10"]
    assert newer["has_more_messages"] is True
    remaining = client.get(path, params={"limit": 2, "after": newer["messages"][-1]["id"]}).json()
    assert [m["content"] for m in remaining["messages"]] == ["11"]
    assert remaining["has_more_messages"] is False

    from_empty = client.get(path, params={"limit": 2, "after": ""}).json()
    assert [m["content"] for m in from_empty["messages"]] == ["0", "1"]

    other = client.post("/conversations", json={"title": "Other"}).json()
    assert client.get(f"/conversations/{other['id']}", params={"limit": 5, "before": before}).status_code == 422

    renamed = client.patch(path, params={"metadata_only": "true"}, json={"title": "Renamed"})
    assert renamed.json()["title"] == "Renamed"
    assert renamed.json()["messages"] == []
    sent = client.post(
        f"{path}/messages", params={"metadata_only": "true"}, json={"role": "assistant", "content": "New"}
    )
    assert sent.status_code == 201
    assert sent.json()["messages"] == []
    assert len(client.get(path).json()["messages"]) == 13


def test_conversation_history_can_count_user_turns_instead_of_messages():
    from app.models import ConversationMessage

    conversation = client.post("/conversations", json={"title": "User-turn history"}).json()
    conversation_id = conversation["id"]
    path = f"/conversations/{conversation_id}"
    timestamp = datetime.fromisoformat("2026-10-01T12:00:00+00:00")
    messages = [("assistant", "Preamble")]
    for index in range(12):
        messages.extend([("user", f"Prompt {index}"), ("assistant", "Progress"), ("assistant", "Final")])
    messages.pop()  # The last user turn is still in progress.
    with SessionLocal() as db:
        db.add_all(
            ConversationMessage(
                id=f"{conversation_id}-{index:02}",
                conversation_id=conversation_id,
                role=role,
                content=content,
                created_at=timestamp,
            )
            for index, (role, content) in enumerate(messages)
        )
        db.commit()

    query = {"limit": 5, "user_turns": True}
    cursor = {}
    for expected in (messages[22:], messages[7:22], messages[1:7], messages[:1]):
        response = client.get(path, params={**query, **cursor})
        assert response.status_code == 200
        page = response.json()
        assert [(row["role"], row["content"]) for row in page["messages"]] == expected
        assert page["has_more_messages"] is (expected != messages[:1])
        cursor = {"before": page["messages"][0]["id"]}
    assert client.get(path, params={**query, "after": ""}).status_code == 422

    page = client.get(path, params={**query, "defer_intermediates": True}).json()
    assert len(page["messages"]) == len(messages[22:])
    deferred = [row for row in page["messages"] if row["is_deferred"]]
    assert len(deferred) == 4
    assert all(row["role"] == "assistant" and row["content"] == "" for row in deferred)
    assert page["messages"][2]["content"] == "Final"
    assert page["messages"][-1]["content"] == "Progress"
    first_id = deferred[0]["id"]
    full = client.get(f"{path}/intermediate-messages", params={"first_id": first_id, "last_id": first_id})
    assert [row["content"] for row in full.json()] == ["Progress"]
    assert not full.json()[0]["is_deferred"]
    another = client.post("/conversations", json={"title": "Other"}).json()
    scoped = client.get(
        f"/conversations/{another['id']}/intermediate-messages",
        params={"first_id": first_id, "last_id": first_id},
    )
    assert scoped.status_code == 422


def test_rename_conversation_keeps_its_place_in_the_list():
    from app.repository import add_conversation_message
    from app.schemas import AddConversationMessageRequest

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Rename Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        older = client.post("/conversations", json={"project_id": project["id"], "title": "Older"}).json()
        newer = client.post("/conversations", json={"project_id": project["id"], "title": "Newer"}).json()

        def project_ids_in_order():
            return [c["id"] for c in client.get("/conversations").json() if c["project_id"] == project["id"]]

        order_before = project_ids_in_order()
        renamed = client.patch(f"/conversations/{older['id']}", json={"title": "  배포 점검  "})
        assert renamed.status_code == 200
        assert renamed.json()["title"] == "배포 점검"
        assert client.get(f"/conversations/{older['id']}").json()["title"] == "배포 점검"
        # A rename is not activity: it must not move the conversation up the
        # list, which is ordered by updated_at.
        assert renamed.json()["updated_at"] == older["updated_at"]
        assert project_ids_in_order() == order_before

        # The first message only auto-titles a conversation still called
        # "New Conversation", so a rename made before it sticks.
        fresh = client.post("/conversations", json={"project_id": project["id"]}).json()
        client.patch(f"/conversations/{fresh['id']}", json={"title": "직접 붙인 제목"})
        with SessionLocal() as db:
            add_conversation_message(db, fresh["id"], AddConversationMessageRequest(role="user", content="첫 메시지"))
        assert client.get(f"/conversations/{fresh['id']}").json()["title"] == "직접 붙인 제목"
        assert newer["id"] in order_before


def test_rename_conversation_rejects_blank_or_overlong_titles_and_unknown_ids():
    conversation = client.post("/conversations", json={"title": "Keep me"}).json()
    for title in ["", "   ", "x" * 256]:
        response = client.patch(f"/conversations/{conversation['id']}", json={"title": title})
        assert response.status_code == 422, title
    assert client.get(f"/conversations/{conversation['id']}").json()["title"] == "Keep me"
    assert client.patch("/conversations/does-not-exist", json={"title": "x"}).status_code == 404


def test_timestamps_are_sent_with_their_utc_offset():
    # SQLite returns the stored UTC timestamps without an offset. Sent as-is,
    # a browser parses "2026-10-09T12:33:08" as local time, which put every
    # time the dashboard showed 9 hours early in KST.
    from datetime import datetime

    from app.repository import add_conversation_message
    from app.schemas import AddConversationMessageRequest

    conversation = client.post("/conversations", json={"title": "Offsets"}).json()
    with SessionLocal() as db:
        add_conversation_message(db, conversation["id"], AddConversationMessageRequest(role="user", content="hi"))
    detail = client.get(f"/conversations/{conversation['id']}").json()
    for value in [detail["created_at"], detail["updated_at"], detail["messages"][0]["created_at"]]:
        assert datetime.fromisoformat(value.replace("Z", "+00:00")).utcoffset() is not None, value
    listed = next(c for c in client.get("/conversations").json() if c["id"] == conversation["id"])
    assert datetime.fromisoformat(listed["updated_at"].replace("Z", "+00:00")).utcoffset() is not None


def test_conversation_read_endpoint_404_for_unknown_conversation():
    response = client.post("/conversations/does-not-exist/read")
    assert response.status_code == 404


def test_followup_message_can_switch_model_keeping_the_same_session():
    # Confirmed via the real Codex App Server's own protocol source
    # (codex-rs/app-server-protocol): turn/start's `model` field is
    # documented as "Override the model for this turn and subsequent
    # turns" -- same thread/session/workspace/history, genuinely sticky.
    # A follow-up message can now carry an explicit model to switch to,
    # instead of being stuck with whatever the task started with.
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Model Switch Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        conversation = client.post(
            "/conversations",
            json={"project_id": project["id"], "title": "Model switch conversation"},
        ).json()

        first = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"content": "Do the first thing.", "model": "gpt-5.4"},
        )
        assert first.status_code == 201
        first_body = first.json()
        assert first_body["task_status"] == "waiting_result_approval"
        assert first_body["task_model"] == "gpt-5.4"
        approve = client.post(f"/tasks/{first_body['task_id']}/approve", json={"actor": "pytest"})
        assert approve.status_code == 200
        assert approve.json()["status"] == "completed"

        second = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"content": "Now do the second thing, but with a different model.", "model": "gpt-5.3-codex"},
        )
        assert second.status_code == 201
        second_body = second.json()
        # Same task/session the whole way -- not a new one.
        assert second_body["task_id"] == first_body["task_id"]
        assert second_body["task_model"] == "gpt-5.3-codex"
        approve = client.post(f"/tasks/{second_body['task_id']}/approve", json={"actor": "pytest"})
        assert approve.status_code == 200

        # A follow-up that doesn't specify a model keeps whatever's already running.
        third = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"content": "One more, no model override this time."},
        )
        assert third.status_code == 201
        assert third.json()["task_model"] == "gpt-5.3-codex"


def test_app_server_followup_task_passes_model_override_to_turn_start():
    # Confirmed via codex-rs/app-server-protocol's own TurnStartParams:
    # `model` is documented as "Override the model for this turn and
    # subsequent turns" -- same thread, genuinely sticky. This checks the
    # adapter actually puts an explicit model override into that RPC call.
    from app.runtime import AppServerWebSocketAdapter, SessionState
    from app.schemas import RuntimeStartRequest

    async def run() -> None:
        adapter = AppServerWebSocketAdapter("ws://example.invalid")
        request = RuntimeStartRequest(
            task_id="task-1",
            title="t",
            prompt="p",
            model="gpt-5.4",
            repo_path="/tmp/repo",
            working_directory="/tmp/repo",
            default_branch="main",
            workspace_type="branch",
            workspace_ref="task/t",
        )
        adapter._sessions["thread-1"] = SessionState(thread_id="thread-1", start_request=request)

        captured_params: dict = {}

        async def fake_rpc(method, params):
            captured_params.update(params)
            return {"turn": {"id": "turn-1"}}

        adapter._rpc = fake_rpc

        session = await adapter.followup_task("thread-1", "do the next thing", model="gpt-5.3-codex")

        assert captured_params["model"] == "gpt-5.3-codex"
        assert session.effective_model == "gpt-5.3-codex"
        # Sticky: a later followup with no override keeps using it.
        session2 = await adapter.followup_task("thread-1", "and another")
        assert session2.effective_model == "gpt-5.3-codex"

    asyncio.run(run())


def test_app_server_followup_task_lets_profile_owned_model_win():
    # Mirrors start_task's own precedent: "a profile owns the model it
    # declares; it wins over an explicit model pick" -- a followup's model
    # override must not be able to silently defeat that.
    import app.runtime.app_server as app_server_module
    from app.codex_profiles import RuntimeProfile
    from app.runtime import AppServerWebSocketAdapter, SessionState
    from app.schemas import RuntimeStartRequest

    async def run() -> None:
        adapter = AppServerWebSocketAdapter("ws://example.invalid")
        request = RuntimeStartRequest(
            task_id="task-1",
            title="t",
            prompt="p",
            model="gpt-5.4",
            profile="locked-profile",
            repo_path="/tmp/repo",
            working_directory="/tmp/repo",
            default_branch="main",
            workspace_type="branch",
            workspace_ref="task/t",
        )
        adapter._sessions["thread-1"] = SessionState(thread_id="thread-1", start_request=request)

        captured_params: dict = {}

        async def fake_rpc(method, params):
            captured_params.update(params)
            return {"turn": {"id": "turn-1"}}

        adapter._rpc = fake_rpc
        original_get_profile = app_server_module.get_profile
        app_server_module.get_profile = lambda profile_id, home=None: RuntimeProfile(
            id="locked-profile", model="profile-locked-model"
        )
        try:
            session = await adapter.followup_task("thread-1", "try to switch", model="gpt-5.3-codex")
        finally:
            app_server_module.get_profile = original_get_profile

        assert captured_params["model"] == "profile-locked-model"
        assert session.effective_model == "gpt-5.4"  # start_request.model untouched by the rejected override

    asyncio.run(run())


def test_followup_message_recovers_for_any_engines_expired_session_wording():
    # Regression, hit for real live: only Codex's own "Unknown Codex App
    # Server session" wording was recognized as "session expired, restart
    # in place" -- Claude/Grok/Antigravity's adapters raise "Unknown
    # Claude/Grok/Antigravity session" instead (same shape, different
    # name), so a follow-up to any of those after their in-memory session
    # was lost (e.g. an API process restart -- unlike Codex, which
    # reconnects to the still-running App Server, these keep session state
    # only in-process) hard-failed with a 409 instead of transparently
    # restarting like Codex already did.
    import app.service as service_module

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Session Recovery Project", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        conversation = client.post(
            "/conversations",
            json={"project_id": project["id"], "title": "Session recovery conversation"},
        ).json()

        first = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"content": "Do the first thing."},
        )
        assert first.status_code == 201
        task_id = first.json()["task_id"]
        approve = client.post(f"/tasks/{task_id}/approve", json={"actor": "pytest"})
        assert approve.status_code == 200

        for engine_error in ("Unknown Claude session", "Unknown Grok session", "Unknown Antigravity session"):
            call_count = {"n": 0}
            original_followup = service_module.TaskOrchestrator.followup_task

            async def flaky_followup_task(self, db, task, content, selected_skill=None, model=None, _msg=engine_error):
                call_count["n"] += 1
                raise RuntimeError(_msg)

            service_module.TaskOrchestrator.followup_task = flaky_followup_task
            try:
                response = client.post(
                    f"/conversations/{conversation['id']}/messages",
                    json={"content": f"Follow up after losing the {engine_error} session."},
                )
            finally:
                service_module.TaskOrchestrator.followup_task = original_followup

            assert response.status_code == 201, f"{engine_error} should have recovered, got {response.status_code}"
            assert call_count["n"] == 1
            approve = client.post(f"/tasks/{response.json()['task_id']}/approve", json={"actor": "pytest"})
            assert approve.status_code == 200

        # A genuinely different failure must still surface as a real error, not silently "recover".
        async def unrelated_failure(self, db, task, content, selected_skill=None, model=None):
            raise RuntimeError("Some unrelated runtime failure")

        service_module.TaskOrchestrator.followup_task = unrelated_failure
        try:
            response = client.post(
                f"/conversations/{conversation['id']}/messages",
                json={"content": "This one should genuinely fail."},
            )
        finally:
            service_module.TaskOrchestrator.followup_task = original_followup
        assert response.status_code == 409


def test_delete_task_cleans_up_workspace_and_removes_record():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Delete Me", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "To delete", "prompt": "delete me", "model": "default"},
        ).json()

        assert client.get(f"/tasks/{task['id']}").status_code == 200
        res = client.delete(f"/tasks/{task['id']}")
        assert res.status_code == 204
        assert client.get(f"/tasks/{task['id']}").status_code == 404
        assert client.delete(f"/tasks/{task['id']}").status_code == 404



def test_stop_recovers_task_stranded_in_starting_without_a_session():
    """A task left in "starting" with no session used to be unrecoverable.

    start_task moves a task to "starting" before it opens a runtime session,
    so a failure in between strands it there: stop refused without a session,
    can_retry rejects "starting", and reconcile_active_tasks skips tasks that
    have no session. The only fix was editing the database by hand.
    """
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Stranded Starting", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Stranded", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = "starting"
            current.runtime_session_id = None
            db.add(current)
            db.commit()

        stopped = client.post(f"/tasks/{task['id']}/stop", json={"actor": "pytest"})
        assert stopped.status_code == 200
        assert stopped.json()["status"] == "stopped"

        # And the whole point of stopping it: the task is retryable again.
        retried = client.post(f"/tasks/{task['id']}/retry", json={"actor": "pytest"})
        assert retried.status_code == 200
        assert retried.json()["runtime_session_id"]


def test_followup_that_cannot_restart_fails_the_task_instead_of_stranding_it():
    """The path that stranded a real task: a follow-up on a sessionless task.

    followup_or_restart_task falls back to start_task, which re-prepares the
    workspace -- and that fails for good when the task's branch already
    exists. The task must not be left in "starting".
    """
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Followup Restart Failure", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        conversation = client.post(
            "/conversations", json={"project_id": project["id"]}
        ).json()
        started = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"content": "Start the work", "model": "default"},
        )
        assert started.status_code == 201
        task_id = started.json()["task_id"]

        with SessionLocal() as db:
            current = get_task(db, task_id)
            assert current is not None
            current.status = "completed"
            current.runtime_session_id = None
            db.add(current)
            db.commit()

        # start_task only re-prepares a workspace that is no longer there --
        # which is what a changed ZENBAR_WORKSPACE_ROOT looks like from inside
        # the API. With the repo gone too, that re-preparation cannot succeed.
        with SessionLocal() as db:
            current = get_task(db, task_id)
            shutil.rmtree(current.workspace_path, ignore_errors=True)
        shutil.rmtree(repo)

        response = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"content": "Keep going", "model": "default"},
        )
        assert response.status_code == 409

        with SessionLocal() as db:
            stranded = get_task(db, task_id)
            assert stranded is not None
            assert stranded.status == "failed"


def test_stuck_session_watchdog_leaves_a_task_that_is_waiting_on_a_person():
    """Waiting for an answer is not being stuck.

    A turn blocked on an approval produces nothing but idle heartbeats, which
    looks exactly like a wedged background process to the watchdog. Restarting
    it throws the question away and asks it again: one real session was
    restarted 90 times over 8 hours against the same unanswered prompt.
    """
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Waiting On A Person", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        task = client.post(
            "/tasks",
            json={"project_id": project["id"], "title": "Waiting", "prompt": "Do work", "model": "default"},
        ).json()

        with SessionLocal() as db:
            current = get_task(db, task["id"])
            assert current is not None
            current.status = "waiting_result_approval"
            current.runtime_session_id = "session-waiting"
            current.pending_request_id = "7"
            current.pending_interaction_type = "result_approval"
            db.add(current)
            db.commit()

        from app.runtime_registry import orchestrator

        recovered = asyncio.run(orchestrator._auto_recover_stuck_session(task["id"], 901.0))

        assert recovered is False
        with SessionLocal() as db:
            after = get_task(db, task["id"])
            assert after.status == "waiting_result_approval"
            assert after.runtime_session_id == "session-waiting"


def test_retry_resumes_from_the_latest_request_not_the_original_prompt():
    """A restart must not re-run the request that started the task.

    A retry has no new message of its own, so it used to fall through to
    task.prompt -- the original request, which by then can be many turns old.
    Live on 2026-09-28: a task begun with "GPT-6-sol을 실험에 추가해줘" was
    restarted while the user was asking why a chart was missing, and the new
    session spent itself answering the original request again.
    """
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Resume From Latest", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        conversation = client.post("/conversations", json={"project_id": project["id"]}).json()
        started = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"content": "원래 요청: 실험 대상을 추가해줘", "model": "default"},
        )
        assert started.status_code == 201
        task_id = started.json()["task_id"]

        from app.main import orchestrator
        from app.repository import add_conversation_message
        from app.schemas import AddConversationMessageRequest

        with SessionLocal() as db:
            add_conversation_message(
                db,
                conversation["id"],
                AddConversationMessageRequest(content="그런데 차트가 안 보이네. 버그인가봐"),
            )
            current = get_task(db, task_id)
            current.status = "failed"
            current.runtime_session_id = None
            db.add(current)
            db.commit()

        sent: list[str] = []
        original_start = orchestrator.adapter.start_task

        async def capture_start(request):
            sent.append(request.prompt)
            return await original_start(request)

        try:
            orchestrator.adapter.start_task = capture_start
            response = client.post(f"/tasks/{task_id}/retry", json={"actor": "pytest"})
        finally:
            orchestrator.adapter.start_task = original_start

        assert response.status_code == 200
        assert sent, "retry should have started a fresh session"
        prompt = sent[-1]
        # The latest request is what the agent is told to do; the original is
        # only background, explicitly labelled as history.
        assert "[현재 요청]\n그런데 차트가 안 보이네. 버그인가봐" in prompt
        assert "이 작업의 최초 요청: 원래 요청: 실험 대상을 추가해줘" in prompt


def test_session_restart_is_mirrored_into_the_conversation():
    # The timeline is a separate view; a person reading the conversation has
    # to see that the agent answering next has no memory of the thread.
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Restart Notice", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        conversation = client.post("/conversations", json={"project_id": project["id"]}).json()
        started = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"content": "작업을 시작해줘", "model": "default"},
        )
        task_id = started.json()["task_id"]

        with SessionLocal() as db:
            current = get_task(db, task_id)
            current.status = "failed"
            current.runtime_session_id = None
            db.add(current)
            db.commit()

        assert client.post(f"/tasks/{task_id}/retry", json={"actor": "pytest"}).status_code == 200

        detail = client.get(f"/conversations/{conversation['id']}").json()
        assert any(
            message["role"] == "assistant" and "새 Codex 세션으로 다시 시작했습니다" in message["content"]
            for message in detail["messages"]
        )


@pytest.mark.parametrize(("engine", "label"), [
    ("claude", "Claude"), ("claude_api", "Claude (API 키)"), ("claude_oauth", "Claude (OAuth)"),
])
def test_a_conversation_can_continue_on_another_engine(engine, label):
    # A Codex conversation switched to Claude keeps its worktree and hands the
    # transcript over, with the new message as the only instruction.
    from app.main import orchestrator

    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects",
            json={"name": "Engine Switch", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        conversation = client.post("/conversations", json={"project_id": project["id"]}).json()
        started = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"content": "로그인 버그를 고쳐줘", "model": "default", "profile": "some-codex-profile"},
        )
        task_id = started.json()["task_id"]
        with SessionLocal() as db:
            before = get_task(db, task_id)
            workspace, branch = before.workspace_path, before.workspace_ref
            before.status = "completed"
            db.add(before)
            db.commit()

        switched = client.post(
            f"/conversations/{conversation['id']}/messages",
            json={"content": "테스트도 추가해줘", "engine": engine, "model": "opus"},
        )
        assert switched.status_code == 201

        with SessionLocal() as db:
            after = get_task(db, task_id)
            assert (after.engine, after.model, after.profile) == (engine, "opus", None)
            assert (after.workspace_path, after.workspace_ref) == (workspace, branch)
            session_id = after.runtime_session_id
        prompt = orchestrator.adapters[engine]._requests[session_id].prompt
        assert f"지금까지 Codex(으)로 진행됐고, 이번 요청부터 {label}(으)로 이어집니다" in prompt
        assert "로그인 버그를 고쳐줘" in prompt  # history
        assert prompt.rstrip().endswith("테스트도 추가해줘")  # the only instruction

        events = client.get(f"/tasks/{task_id}/events").json()
        switch = [e for e in events if (e.get("payload_json") or {}).get("reason") == "engine_switched"]
        assert switch and switch[0]["payload_json"]["from_engine"] == "codex"
        detail = client.get(f"/conversations/{conversation['id']}").json()
        assert any(f"엔진을 Codex에서 {label}(으)로 전환합니다" in m["content"] for m in detail["messages"])


def test_switching_engine_is_refused_mid_turn_and_for_unknown_engines():
    with TemporaryDirectory() as tmpdir:
        repo = init_repo(tmpdir)
        project = client.post(
            "/projects", json={"name": "Engine Guard", "repo_path": str(repo), "default_branch": "main"},
        ).json()
        conversation = client.post("/conversations", json={"project_id": project["id"]}).json()
        task_id = client.post(
            f"/conversations/{conversation['id']}/messages", json={"content": "시작", "model": "default"},
        ).json()["task_id"]
        with SessionLocal() as db:
            current = get_task(db, task_id)
            current.status = "completed"
            db.add(current)
            db.commit()
        unknown = client.post(f"/conversations/{conversation['id']}/messages",
                              json={"content": "이어서", "engine": "nonexistent"})
        assert unknown.status_code == 409
        with SessionLocal() as db:
            assert (get_task(db, task_id).engine or "codex") == "codex"


def test_handoff_keeps_the_most_recent_messages_within_the_budget():
    from app.resume_context import ResumeMessage, fit_to_budget

    messages = [ResumeMessage("user", "x" * 1500) for _ in range(10)] + [ResumeMessage("user", "마지막")]
    kept = fit_to_budget(messages, 4000)
    assert kept[-1].content == "마지막"
    assert len(kept) == 3
def test_scheduled_conversation_followup_runs_once_and_reports_its_status(tmp_path, monkeypatch):
    from datetime import timedelta, timezone

    from app import scheduled_actions
    from app.main import orchestrator
    from app.repository import scheduled_actions as schedule_repo

    repo = init_repo(str(tmp_path))
    project = client.post("/projects", json={"name": "Scheduled QA", "repo_path": str(repo)}).json()
    conversation_id = client.post("/conversations", json={"project_id": project["id"]}).json()["id"]
    conversation_url = f"/conversations/{conversation_id}"
    task = client.post(f"{conversation_url}/messages", json={"content": "Initial request"}).json()
    task_id = task["task_id"]
    assert task["task_status"] == "waiting_result_approval"

    now = datetime.now(timezone.utc)
    url = f"{conversation_url}/scheduled-actions"
    assert client.post(url, json={"content": "Past", "run_at": now.isoformat()}).status_code == 422
    assert client.post(url, json={"content": "Naive", "run_at": "2030-01-01T09:00:00"}).status_code == 422
    run_at = (now + timedelta(hours=1)).isoformat()
    scheduled = client.post(url, json={"content": "Inspect published listing", "run_at": run_at})
    assert scheduled.status_code == 201
    assert len(scheduled.json()["messages"]) == len(task["messages"])
    assert scheduled.json()["scheduled_actions"][0]["status"] == "pending"

    duplicate = client.post(url, json={"content": "Inspect published listing", "run_at": run_at})
    assert duplicate.status_code == 201
    assert len(duplicate.json()["scheduled_actions"]) == 1

    cancellable = client.post(url, json={"content": "Cancelled instruction", "run_at": run_at})
    cancel_id = next(a["id"] for a in cancellable.json()["scheduled_actions"] if a["content"].startswith("Cancelled"))
    assert client.delete(f"{url}/{cancel_id}").status_code == 204
    asyncio.run(scheduled_actions.run_due_scheduled_actions(orchestrator))
    assert client.get(conversation_url).json()["scheduled_actions"][0]["status"] == "pending"

    monkeypatch.setattr(schedule_repo, "utcnow", lambda: now + timedelta(hours=2))
    asyncio.run(scheduled_actions.run_due_scheduled_actions(orchestrator))
    assert client.get(conversation_url).json()["scheduled_actions"][0]["status"] == "pending"

    assert client.post(f"/tasks/{task_id}/approve", json={"actor": "user"}).status_code == 200
    asyncio.run(scheduled_actions.run_due_scheduled_actions(orchestrator))
    running = client.get(conversation_url).json()
    assert running["task_status"] == "waiting_result_approval"
    assert running["scheduled_actions"][0]["status"] == "running"
    assert client.delete(f"{url}/{running['scheduled_actions'][0]['id']}").status_code == 409
    assert client.post(f"/tasks/{task_id}/approve", json={"actor": "user"}).status_code == 200

    asyncio.run(scheduled_actions.run_due_scheduled_actions(orchestrator))
    detail = client.get(conversation_url).json()
    assert detail["task_id"] == task_id
    assert [a["status"] for a in detail["scheduled_actions"]] == ["completed"]
    actions = client.get("/conversations/scheduled-actions")
    assert actions.status_code == 200
    assert [a for a in actions.json() if a["conversation_id"] == conversation_id] == [{
        **detail["scheduled_actions"][0],
        "conversation_id": conversation_id,
        "conversation_title": detail["title"],
        "project_name": "Scheduled QA",
    }]
    contents = [message["content"] for message in detail["messages"]]
    assert sum("Inspect published listing" in content for content in contents) == 1
    assert all("Cancelled instruction" not in content for content in contents)
    summary = next(c for c in client.get("/conversations?preview_count=1").json() if c["id"] == conversation_id)
    assert summary["last_scheduled_update_at"] is not None
    assert summary["is_unread"]


def test_codex_tool_registers_a_followup_in_its_conversation(tmp_path, monkeypatch):
    from datetime import timedelta, timezone
    from unittest.mock import AsyncMock

    from app.runtime import AppServerWebSocketAdapter
    from app.schemas import RuntimeStartRequest
    from app.service import TaskOrchestrator

    repo = init_repo(str(tmp_path))
    project = client.post("/projects", json={"name": "Codex scheduling", "repo_path": str(repo)}).json()
    conversation_id = client.post("/conversations", json={"project_id": project["id"]}).json()["id"]
    other_id = client.post("/conversations", json={"project_id": project["id"]}).json()["id"]
    url = f"/conversations/{conversation_id}"
    task_id = client.post(f"{url}/messages", json={"content": "Check the release tomorrow at 9 AM KST"}).json()["task_id"]
    adapter = AppServerWebSocketAdapter("ws://127.0.0.1:0")
    TaskOrchestrator({"codex": adapter})
    rpc = AsyncMock(side_effect=[{"thread": {"id": "thread-1"}}, {"turn": {"id": "turn-1"}}])
    send = AsyncMock()
    monkeypatch.setattr(adapter, "_ensure_connection", AsyncMock())
    monkeypatch.setattr(adapter, "_rpc", rpc)
    monkeypatch.setattr(adapter, "_send_json", send)
    asyncio.run(adapter.start_task(RuntimeStartRequest(
        task_id=task_id, title="Check release", prompt="Check the release tomorrow at 9 AM KST",
        model="default", repo_path=str(repo), working_directory=str(repo), default_branch="main",
        workspace_type="worktree", workspace_ref="task/release",
    )))
    tool = rpc.await_args_list[0].args[1]["dynamicTools"][0]
    assert tool["name"] == "schedule_conversation_followup"

    def call_tool(run_at: str, *, thread: str = "thread-1", turn: str = "turn-1") -> dict:
        asyncio.run(adapter._handle_server_request({
            "id": 9, "method": "item/tool/call", "params": {
                "threadId": thread, "turnId": turn, "tool": tool["name"],
                "arguments": {"content": "Check the release", "run_at": run_at},
            },
        }))
        response = send.await_args.args[0]
        assert response["id"] == 9
        return response["result"]

    now = datetime.now(timezone(timedelta(hours=9)))
    run_at = (now + timedelta(days=1)).isoformat()
    assert not call_tool(now.isoformat())["success"]
    assert not call_tool((now + timedelta(days=1)).replace(tzinfo=None).isoformat())["success"]
    assert not call_tool(run_at, thread="missing")["success"]
    assert not call_tool(run_at, turn="old-turn")["success"]
    assert client.get(url).json()["scheduled_actions"] == []

    result = call_tool(run_at)
    assert result["success"] and run_at in result["contentItems"][0]["text"]
    assert call_tool(run_at)["success"]
    saved = client.get(url).json()["scheduled_actions"]
    assert len(saved) == 1
    assert saved[0]["content"] == "Check the release"
    assert saved[0]["status"] == "pending"
    assert datetime.fromisoformat(saved[0]["run_at"]) == datetime.fromisoformat(run_at)
    assert client.get(f"/conversations/{other_id}").json()["scheduled_actions"] == []
