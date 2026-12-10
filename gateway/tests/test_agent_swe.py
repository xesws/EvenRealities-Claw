"""Mini SWE-Agent 工具体系测试：路径沙盒、文件读写检索、只读 Git、剪贴板、SSRF、联网搜索与 SWE 路由。"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from lens_agent import policy, skills, tools, web_tools, workspace
from lens_agent.audit import Audit
from lens_agent.llm.base import LLMReply, ToolCall
from lens_agent.loop import AgentLoop, ChatRequest
from tests.test_agent import FakeLLM


async def _noop_emit(state: str, payload: dict) -> None:
    return None


async def call(name: str, **kw) -> tools.ToolResult:
    return await tools.invoke(name, "call_swe", json.dumps(kw))


@pytest.fixture()
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """构造隔离工作区（dev + desktop）和一个位于沙盒之外的 outside 目录。"""
    dev = tmp_path / "dev"
    repo = dev / "myrepo"
    desktop = tmp_path / "Desktop"
    outside = tmp_path / "outside"
    repo.mkdir(parents=True)
    desktop.mkdir()
    outside.mkdir()

    (repo / "README.md").write_text("# MyRepo\nHello world\nline three\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text(
        "TIMEOUT = 10\ndef greet(name: str) -> str:\n    return f'hi {name}'\n",
        encoding="utf-8",
    )
    (repo / ".env").write_text("API_KEY=super-secret-value\n", encoding="utf-8")
    (repo / ".env.example").write_text("API_KEY=replace-me\n", encoding="utf-8")
    (repo / "private.key").write_text("-----BEGIN KEY-----\n", encoding="utf-8")
    (desktop / "notes.txt").write_text("buy coffee\n", encoding="utf-8")
    (outside / "secret.txt").write_text("outside secret\n", encoding="utf-8")

    monkeypatch.setenv("LENS_WORKSPACE_ROOTS", f"{dev}{os.pathsep}{desktop}")
    monkeypatch.setenv("LENS_WORKSPACE_CWD", str(repo))
    return {"dev": dev, "repo": repo, "desktop": desktop, "outside": outside}


# ---------------------------------------------------------------- 路径沙盒与安全拦截


class TestWorkspaceSandbox:
    def test_allows_paths_inside_roots(self, sandbox):
        assert workspace.resolve_path("README.md") == (sandbox["repo"] / "README.md").resolve()
        assert workspace.resolve_path("myrepo/src/app.py") == (sandbox["repo"] / "src/app.py").resolve()
        assert workspace.resolve_path("Desktop/notes.txt") == (sandbox["desktop"] / "notes.txt").resolve()

    def test_blocks_path_traversal_and_outside_absolute_paths(self, sandbox):
        with pytest.raises(PermissionError):
            workspace.resolve_path("../../outside/secret.txt")
        with pytest.raises(PermissionError):
            workspace.resolve_path(str(sandbox["outside"] / "secret.txt"))
        with pytest.raises(PermissionError):
            workspace.resolve_path("/etc/passwd")

    def test_blocks_symlink_escape(self, sandbox):
        link = sandbox["repo"] / "escape.txt"
        link.symlink_to(sandbox["outside"] / "secret.txt")
        with pytest.raises(PermissionError):
            workspace.resolve_path("escape.txt")
        with pytest.raises(PermissionError):
            workspace.resolve_path("escape.txt", for_write=True)

    @pytest.mark.parametrize("rel", [".env", "private.key", ".git/config", "auth.json"])
    def test_blocks_sensitive_files(self, sandbox, rel):
        with pytest.raises(PermissionError):
            workspace.resolve_path(rel)
        with pytest.raises(PermissionError):
            workspace.resolve_path(rel, for_write=True)

    def test_allows_safe_env_example_template(self, sandbox):
        p = workspace.resolve_path(".env.example")
        assert p.name == ".env.example"


# ---------------------------------------------------------------- 文件工具


class TestSweFileTools:
    async def test_list_dir_overview_and_subdir_hides_secrets(self, sandbox):
        overview = await call("list_dir")
        assert overview.ok and "myrepo/" in overview.content

        listing = await call("list_dir", path=".")
        assert listing.ok
        assert "README.md" in listing.content
        assert ".env" not in listing.content or ".env.example" in listing.content
        assert "private.key" not in listing.content

    async def test_glob_and_grep_skip_secret_files(self, sandbox):
        g = await call("glob_files", pattern="**/*.py")
        assert g.ok and "src/app.py" in g.content

        g_secret = await call("glob_files", pattern="*")
        assert "private.key" not in g_secret.content

        r = await call("grep_files", pattern="TIMEOUT")
        assert r.ok and "src/app.py:1:" in r.content

        r_secret = await call("grep_files", pattern="super-secret-value")
        assert ".env" not in r_secret.content
        assert "未搜到" in r_secret.content or "No matches" in r_secret.content

        r_env_deny = await call("read_file", path=".env")
        assert not r_env_deny.ok
        r_env_ok = await call("read_file", path=".env.example")
        assert r_env_ok.ok and "replace-me" in r_env_ok.content

    async def test_read_file_pagination_and_binary_rejection(self, sandbox):
        r = await call("read_file", path="README.md", start_line=2, max_lines=2)
        assert r.ok and "2: Hello world" in r.content and "3: line three" in r.content

        (sandbox["repo"] / "bin.dat").write_bytes(b"\x00\x01\x02\x03")
        rb = await call("read_file", path="bin.dat")
        assert "二进制" in rb.content or "binary" in rb.content

    async def test_write_file_modes_and_atomic_write(self, sandbox):
        r1 = await call("write_file", path="draft.md", content="first\n")
        assert r1.ok and (sandbox["repo"] / "draft.md").read_text() == "first\n"

        # 默认 create 模式防误覆盖
        r2 = await call("write_file", path="draft.md", content="clobber\n")
        assert (sandbox["repo"] / "draft.md").read_text() == "first\n"
        assert "已存在" in r2.content or "already exists" in r2.content

        # append 与 overwrite
        r3 = await call("write_file", path="draft.md", content="second\n", mode="append")
        assert r3.ok and (sandbox["repo"] / "draft.md").read_text() == "first\nsecond\n"

        r4 = await call("write_file", path="draft.md", content="clean\n", mode="overwrite")
        assert r4.ok and (sandbox["repo"] / "draft.md").read_text() == "clean\n"

    async def test_edit_file_surgical_and_ambiguity_guard(self, sandbox):
        r = await call("edit_file", path="src/app.py", old_text="TIMEOUT = 10", new_text="TIMEOUT = 30")
        assert r.ok
        assert "TIMEOUT = 30" in (sandbox["repo"] / "src/app.py").read_text()

        (sandbox["repo"] / "dup.txt").write_text("foo\nfoo\n", encoding="utf-8")
        r_dup = await call("edit_file", path="dup.txt", old_text="foo", new_text="bar")
        assert (sandbox["repo"] / "dup.txt").read_text() == "foo\nfoo\n"
        assert "2" in r_dup.content

        r_all = await call("edit_file", path="dup.txt", old_text="foo", new_text="bar", replace_all=True)
        assert r_all.ok and (sandbox["repo"] / "dup.txt").read_text() == "bar\nbar\n"

    async def test_tool_rejects_outside_write_cleanly(self, sandbox):
        r = await call("write_file", path=str(sandbox["outside"] / "pwn.txt"), content="nope")
        assert not r.ok
        assert not (sandbox["outside"] / "pwn.txt").exists()


# ---------------------------------------------------------------- Git 与剪贴板


class TestMacAndGitTools:
    async def test_git_info_status_and_log(self, sandbox):
        repo = sandbox["repo"]
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial commit"], check=True)

        st = await call("git_info", action="status")
        assert st.ok and "src/" in st.content

        lg = await call("git_info", action="log", limit=5)
        assert lg.ok and "initial commit" in lg.content

        bad = await call("git_info", action="push")
        assert "不支持" in bad.content or "Unsupported" in bad.content

    async def test_clipboard_read_write_mocked(self, monkeypatch):
        from lens_agent import mac_tools

        store = {"value": "hello from mac"}

        class _FakeProc:
            def __init__(self, out: bytes = b""):
                self.returncode = 0
                self._out = out

            async def communicate(self, input=None):
                if input is not None:
                    store["value"] = input.decode("utf-8")
                return self._out, b""

        async def _fake_exec(exe, *args, **kwargs):
            if "pbpaste" in exe:
                return _FakeProc(store["value"].encode("utf-8"))
            return _FakeProc(b"")

        monkeypatch.setattr(mac_tools.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

        r = await call("clipboard_read")
        assert r.ok and r.content == "hello from mac"

        w = await call("clipboard_write", text="copied reply")
        assert w.ok and store["value"] == "copied reply"


# ---------------------------------------------------------------- Web & SSRF


class TestWebToolsAndSsrf:
    @pytest.mark.parametrize("bad_url", [
        "file:///etc/passwd",
        "ftp://example.com/a",
        "http://localhost:8443/healthz",
        "http://127.0.0.1:18790/healthz",
        "http://[::1]:8443/",
        "http://10.0.0.1/admin",
        "http://192.168.1.1/",
        "http://100.64.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "https://private-gateway.tail123456.ts.net/healthz",
    ])
    async def test_validate_public_url_blocks_ssrf(self, bad_url):
        with pytest.raises(PermissionError):
            await web_tools.validate_public_url(bad_url)

    async def test_web_fetch_extracts_html_and_blocks_private_redirect(self, monkeypatch):
        async def ok_page(_req: web.Request) -> web.Response:
            return web.Response(
                text="<html><head><title>Demo</title><style>p{color:red}</style></head>"
                     "<body><script>evil()</script><p>Hello <b>Glasses</b></p></body></html>",
                content_type="text/html",
            )

        async def evil_redirect(_req: web.Request) -> web.Response:
            raise web.HTTPFound("http://127.0.0.1:18790/healthz")

        app = web.Application()
        app.router.add_get("/ok", ok_page)
        app.router.add_get("/redir", evil_redirect)
        srv = TestServer(app)
        await srv.start_server()
        try:
            # 模拟公网域名映射到本测试端口，而重定向指向 127.0.0.1 仍会被拦截
            real_validate = web_tools.validate_public_url

            async def _allow_test_server(url: str) -> str:
                if url.startswith(str(srv.make_url(""))):
                    return url
                return await real_validate(url)

            monkeypatch.setattr(web_tools, "validate_public_url", _allow_test_server)

            r = await call("web_fetch", url=str(srv.make_url("/ok")))
            assert r.ok
            assert "Title: Demo" in r.content
            assert "Hello Glasses" in r.content
            assert "evil()" not in r.content

            r_redir = await call("web_fetch", url=str(srv.make_url("/redir")))
            assert not r_redir.ok
        finally:
            await web_tools.close_http()
            await srv.close()

    async def test_web_search_falls_back_to_wikipedia_when_ddgs_fails(self, monkeypatch):
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)
        monkeypatch.delenv("BRAVE_API_KEY", raising=False)

        def _boom(_q: str, _n: int):
            raise RuntimeError("rate limited")

        async def _fake_wiki(query: str, limit: int):
            return [{"title": "Even Realities", "url": "https://en.wikipedia.org/wiki/Even", "snippet": "Smart glasses"}]

        monkeypatch.setattr(web_tools, "_search_ddgs_sync", _boom)
        monkeypatch.setattr(web_tools, "_search_wikipedia", _fake_wiki)

        r = await call("web_search", query="Even Realities")
        assert r.ok and "Even Realities" in r.content and "wikipedia" in r.content


# ---------------------------------------------------------------- SWE 路由与多步循环


class TestSweRoutingAndLoop:
    def test_swe_mode_routes_general_and_explicit_code_queries_to_swe(self, monkeypatch):
        monkeypatch.delenv("LENS_AGENT_MODE", raising=False)
        assert skills.route("Who won the Warriors game last night?").name == "swe"
        assert skills.route("Edit the weather function in tools.py").name == "swe"
        assert skills.route("看看 git status").name == "swe"
        assert skills.route("我刚才剪贴板复制了什么").name == "swe"
        assert skills.route("今天天气怎么样").name == "weather"
        assert skills.route("10 分钟后提醒我关火").name == "remind"

    @pytest.mark.parametrize("q", [
        "把 SELFTEST-ITEM 加到 selftest 清单",
        "把 SELFTEST 加到 my-long-list-name 清单",
        "add oat milk to my very long custom list name list",
    ])
    def test_long_list_names_still_route_to_list_skill(self, q):
        """回归：旧正则 `加到.{0,6}清单` 对较长清单名匹配失败，
        导致请求落到 SWE 档后模型用文件工具冒充并谎称已写入。"""
        assert skills.route(q).name == "list"

    async def test_tool_backed_skill_without_tool_call_is_marked_unverified(self):
        """★ 实测缺陷：list 档偶发不调 list_remove 却声称「已删掉」。
        零工具调用时必须在正文末尾如实标注，屏幕不许撒谎。"""
        from lens_agent.loop import UNVERIFIED_MARK

        llm = FakeLLM(LLMReply(text="已删掉。selftest 清单现在是空的。"))
        loop = AgentLoop(llm)
        text = await loop.run(ChatRequest(session_key="s", message="把 X 从清单删掉"), _noop_emit)
        assert text.endswith(UNVERIFIED_MARK), text
        assert "已删掉" in text

    async def test_tool_backed_skill_with_tool_call_is_not_marked(self):
        from lens_agent.loop import UNVERIFIED_MARK

        llm = FakeLLM(
            LLMReply(tool_calls=[ToolCall("c1", "list_show", "{}")], finish_reason="tool_calls"),
            LLMReply(text="清单上有 2 条。"),
        )
        loop = AgentLoop(llm)
        text = await loop.run(ChatRequest(session_key="s", message="清单上有什么"), _noop_emit)
        assert UNVERIFIED_MARK not in text

    async def test_swe_skill_allows_more_than_four_turns(self, sandbox, monkeypatch):
        monkeypatch.delenv("LENS_AGENT_MODE", raising=False)
        replies = [
            LLMReply(tool_calls=[ToolCall(f"c{i}", "list_dir", "{}")], finish_reason="tool_calls")
            for i in range(5)
        ] + [LLMReply(text="完成 5 步检查。")]
        llm = FakeLLM(*replies)
        loop = AgentLoop(llm)
        events: list[tuple[str, dict]] = []

        async def emit(state, payload):
            events.append((state, payload))

        out = await loop.run(ChatRequest(session_key="swe_s", message="检查一下代码目录", budget_ms=25000), emit)
        assert out == "完成 5 步检查。"
        assert len(llm.calls) == 6
        assert any(s == "tool" and p["tool"]["label"] == "看目录" for s, p in events)


class TestPersonalDispatch:
    def test_catalog_is_compact_and_independent_of_wording(self, monkeypatch):
        monkeypatch.setenv("LENS_SANDBOX", "docker")
        skill = skills.route("早上好", mode="personal")
        schemas = skill.tool_schemas()
        assert [s["function"]["name"] for s in schemas] == ["dispatch"]
        assert len(json.dumps(schemas, ensure_ascii=False).encode()) < 2048
        assert "write_file" in skill.tools and "clipboard_read" not in skill.tools
        assert "memory_recall" not in skills.route("", mode="personal", memory_available=False).tools
        for message in ("写个 TXT 文件", "照刚才商量的办", "两小时后告诉我", "看看 git status"):
            assert skills.route(message, mode="personal").tool_schemas() == schemas

    async def test_followup_can_inspect_write_and_read_without_changing_profiles(self, sandbox, monkeypatch):
        monkeypatch.setenv("LENS_AGENT_MODE", "personal")
        monkeypatch.setenv("LENS_WORKSPACE_WRITE_ROOTS", str(sandbox["repo"]))
        calls = [
            {"name": "write_file", "describe": True},
            {"name": "write_file", "arguments": {"path": "example.txt", "content": "fixture"}},
            {"name": "read_file", "arguments": {"path": "example.txt"}},
        ]
        model = FakeLLM(*(LLMReply(tool_calls=[ToolCall(str(i), "dispatch", json.dumps(call))])
                          for i, call in enumerate(calls)), LLMReply(text="已保存并回读"))
        loop = AgentLoop(model, Audit(sandbox["repo"] / "audit.jsonl"))
        await loop.run(ChatRequest("save", "按刚才说的办"), _noop_emit)
        assert (sandbox["repo"] / "example.txt").read_text() == "fixture"
        assert json.loads(model.calls[1][0][-1]["content"])["function"]["name"] == "write_file"
        assert "fixture" in model.calls[3][0][-1]["content"]
        assert all(schemas == model.calls[0][1] for _, schemas in model.calls)

    @pytest.mark.parametrize("payload", [
        {"name": "clipboard_write", "arguments": {"text": "test"}},
        {"name": "clipboard_read", "describe": True},
        {"name": "unregistered"},
        {"name": "write_file", "arguments": {"path": "no.txt"}},
        {"name": "write_file", "arguments": {"path": "no.txt", "content": 123}},
        {"name": "write_file", "arguments": {"path": "no.txt", "content": "x", "mode": "oops"}},
        {"name": "write_file", "arguments": {"path": "no.txt", "content": "x", "force": True}},
        {"name": "write_file", "arguments": "invalid"},
    ])
    async def test_invalid_calls_fail_before_execution(self, payload, sandbox, monkeypatch):
        monkeypatch.setenv("LENS_AGENT_MODE", "personal")
        monkeypatch.setenv("LENS_SANDBOX", "docker")
        path = sandbox["repo"] / "audit.jsonl"
        model = FakeLLM(LLMReply(tool_calls=[ToolCall("one", "dispatch", json.dumps(payload))]), LLMReply(text="ok"))
        req = ChatRequest("s", "试试")
        await AgentLoop(model, Audit(path)).run(req, _noop_emit)
        assert req.status == "incomplete"
        assert json.loads(path.read_text())["ok"] is False
        assert not (sandbox["repo"] / "no.txt").exists()
