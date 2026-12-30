"""The chats, history and send commands for a user who cannot read the
pairing store: the real CLI, the real daemon, an in-memory Muse."""

import asyncio
import io
import json
import os
from contextlib import asynccontextmanager

import pytest

from muselinux import cli, link
from muselinux.daemon import Daemon
from muselinux.index import ChatIndex
from muselinux.testing import FakeMuse, FakeSession, fake_doctor


@pytest.fixture()
async def setup(tmp_path, monkeypatch, capsys):
    """(muse, index, run) with a daemon up; run(argv, stdin) returns
    (exit code, stdout)."""
    muse = FakeMuse()
    index = ChatIndex(tmp_path / "chats.json")
    sock = str(tmp_path / "d.sock")
    monkeypatch.setenv("MUSE_LINUX_SOCKET", sock)
    # an unprivileged user: no pairing, and an index that must stay unread
    monkeypatch.setattr(link, "find_state_dir", lambda: None)
    monkeypatch.setattr(cli, "ChatIndex", None)
    daemon = Daemon(sock, index, connect=muse.connect, doctor=fake_doctor,
                    idle_s=0.3, backoff_base_s=0.05)
    stop = asyncio.Event()
    task = asyncio.create_task(daemon.run(stop))
    for _ in range(100):
        if os.path.exists(sock):
            break
        await asyncio.sleep(0.01)

    async def run(*argv, stdin=""):
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = await asyncio.to_thread(cli.main, list(argv))
        return code, capsys.readouterr().out

    yield muse, index, run
    stop.set()
    await asyncio.wait_for(task, 5)


async def test_history_prints_the_same_lines_as_before(setup):
    muse, index, run = setup
    muse.add_history(None, "user", "one\ntwo")
    muse.add_history(None, "assistant", "three")
    assert await run("history", "main", "--limit", "5") == (
        0, "you: one\ntwo\nmuse: three\n")


async def test_history_json_carries_ids_and_order(setup):
    muse, index, run = setup
    first = muse.add_history(None, "user", "one")
    muse.history[None][0]["seq"] = 41
    code, out = await run("history", "--json")
    result = json.loads(out)
    assert code == 0 and result["has_more"] is False
    assert [(m["role"], m["text"], m["message_id"], m["seq"])
            for m in result["messages"]] == [("user", "one", first, 41)]


async def test_send_reads_stdin_and_prints_a_receipt(setup):
    muse, index, run = setup
    chat = index.add_known("chat-a", "A")["id"]
    muse.start_chat(chat)
    code, out = await run("send", "--chat", chat, stdin="line 1\nline 2\n")
    receipt = json.loads(out)
    assert code == 0 and receipt["ok"] is True
    assert receipt["session_id"] == chat and receipt["message_id"]
    assert muse.sent == [("line 1\nline 2\n", chat)]


async def test_empty_message_is_refused_and_nothing_is_sent(setup):
    muse, index, run = setup
    code, out = await run("send", "--chat", "main", stdin=" \n")
    assert code == 1 and json.loads(out)["error"] == "empty message"
    assert muse.sent == []


async def test_unknown_chat_fails_without_a_label(setup):
    muse, index, run = setup
    code, out = await run("send", "--chat", "chat-x", stdin="hi")
    receipt = json.loads(out)
    assert code == 1 and receipt["ok"] is False
    assert receipt["message_id"] is None and "unknown chat" in receipt["error"]
    assert muse.sent == []
    with pytest.raises(SystemExit, match="unknown chat"):
        await run("history", "chat-x")


async def test_label_adds_an_unknown_chat_and_keeps_a_known_one(setup):
    muse, index, run = setup
    muse.start_chat("chat-x")
    for text, label in (("hi", "New name"), ("again", "Other name")):
        code, _ = await run("send", "--chat", "chat-x", "--label", label,
                            stdin=text)
        assert code == 0
    assert index.get("chat-x")["label"] == "New name"
    assert muse.sent == [("hi", "chat-x"), ("again", "chat-x")]


async def test_a_refused_send_is_reported(setup, monkeypatch):
    muse, index, run = setup

    async def refuse(self, message, session_id=None, **kwargs):
        return {"ok": False, "status": 409, "response": "busy"}

    monkeypatch.setattr(FakeSession, "send_chat", refuse)
    code, out = await run("send", "--chat", "main", stdin="hi")
    receipt = json.loads(out)
    assert code == 1 and receipt["ok"] is False
    assert "409" in receipt["error"]


async def test_chats_commands_use_the_daemons_list(setup):
    muse, index, run = setup
    assert (await run("chats", "add", "chat-a", "Alpha")) == (
        0, "added chat-a (Alpha)\n")
    assert (await run("chats", "rename", "chat-a", "Beta")) == (0, "renamed\n")
    code, out = await run("chats", "new", "Gamma")
    assert code == 0 and "(Gamma)" in out
    code, out = await run("chats")
    assert code == 0 and [line.split(None, 1)[1] for line in
                          out.splitlines()] == ["Main chat", "Beta", "Gamma"]


def test_no_daemon_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MUSE_LINUX_SOCKET", str(tmp_path / "none.sock"))
    monkeypatch.setattr(link, "find_state_dir", lambda: None)
    monkeypatch.setattr("sys.stdin", io.StringIO("hi"))
    assert cli.main(["send", "--chat", "main"]) == 1
    assert "not running" in json.loads(capsys.readouterr().out)["error"]


def test_a_user_with_a_pairing_keeps_the_direct_route(
        tmp_path, monkeypatch, capsys):
    """Root, or a user paired in their own home, does not need a daemon."""
    muse = FakeMuse()
    muse.add_history("chat-a", "user", "one")

    @asynccontextmanager
    async def open_session(*args, **kwargs):
        async with muse.connect() as conn:
            yield conn.session

    monkeypatch.setenv("MUSE_LINUX_HOME", str(tmp_path))
    monkeypatch.setenv("MUSE_LINUX_SOCKET", str(tmp_path / "none.sock"))
    monkeypatch.setattr(link, "find_state_dir", lambda: tmp_path)
    monkeypatch.setattr(link, "open_session", open_session)
    monkeypatch.setattr("sys.stdin", io.StringIO("two"))
    assert cli.main(["send", "--chat", "chat-a", "--label", "A"]) == 0
    assert json.loads(capsys.readouterr().out)["message_id"]
    assert muse.sent == [("two", "chat-a")]
    assert cli.main(["history", "chat-a"]) == 0
    assert capsys.readouterr().out == "you: one\nyou: two\n"
