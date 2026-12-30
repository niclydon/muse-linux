"""muse-linux CLI: doctor, chats, history, send, ask, chat, probe, shim,
serve, daemon, gnome.

The pairing store is readable by root only. ``chats``, ``history`` and
``send`` do not need it: when this user cannot read a pairing, they ask
the daemon over its socket instead, so scripts can use them without
root."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from . import __version__
from .index import ChatIndex


def _resolve(index: ChatIndex, ref: str) -> dict:
    chat = index.get(ref)
    if chat is None:
        raise SystemExit(f"unknown chat: {ref!r} (see: muse-linux chats)")
    return chat


# The daemon waits up to 45 s for a session and 75 s for a send; a
# shorter wait here would report a failure for a message that went out.
DAEMON_TIMEOUT_S = 130.0


def _use_daemon() -> bool:
    """True when this user has no pairing store it can read."""
    from .link import find_state_dir

    return find_state_dir() is None


class _DaemonSession:
    """One short connection to the daemon, for one command."""

    def __enter__(self):
        from .client import DaemonClient

        self._client = DaemonClient(reconnect=False).start()
        self._client.wait_connected(5)
        return self

    def __exit__(self, *exc):
        self._client.close()

    def request(self, cmd: str, **args):
        from .client import DaemonError

        try:
            return self._client.request(cmd, timeout=DAEMON_TIMEOUT_S,
                                        **args)
        except TimeoutError:
            raise DaemonError("timeout", "the daemon did not answer in "
                              f"{DAEMON_TIMEOUT_S:.0f} seconds") from None

    def chat_request(self, cmd: str, chat: str, label: str | None, **args):
        """A request about a chat, which is first added to the daemon's
        list as ``label`` if it is not there and a label was given."""
        from .client import DaemonError

        try:
            return self.request(cmd, chat=chat, **args)
        except DaemonError as exc:
            if exc.code != "unknown_chat" or not label:
                raise
        self.request("chats.add", session_id=chat, label=label)
        return self.request(cmd, chat=chat, **args)


def _resolve_or_add(ref: str, label: str | None) -> dict:
    index = ChatIndex()
    if label and index.get(ref) is None:
        return index.add_known(ref, label)
    return _resolve(index, ref)


async def _direct_history(args) -> tuple[list, bool]:
    from .history import fetch_history
    from .link import open_session

    chat = _resolve_or_add(args.chat, args.label)
    async with open_session() as session:
        return await fetch_history(session, chat["session_id"], args.limit)


def _history(args) -> int:
    from .protocol import message_public

    if _use_daemon():
        with _DaemonSession() as daemon:
            result = daemon.chat_request("history", args.chat, args.label,
                                         limit=args.limit)
        messages, has_more = result["messages"], result["has_more"]
    else:
        found, has_more = asyncio.run(_direct_history(args))
        messages = [message_public(m) for m in found]
    if args.json:
        print(json.dumps({"messages": messages, "has_more": has_more},
                         ensure_ascii=False))
        return 0
    for message in messages:
        speaker = "you" if message["role"] == "user" else "muse"
        print(f"{speaker}: {message['text']}")
    if has_more:
        print("[older history exists beyond this window]")
    return 0


async def _direct_send(args, text: str) -> str | None:
    from .daemon import _sent_message_id
    from .link import open_session

    chat = _resolve_or_add(args.chat, args.label)
    async with open_session() as session:
        result = await (session.send_chat(text, session_id=chat["session_id"])
                        if chat["session_id"] else session.send_chat(text))
    if not result.get("ok"):
        raise ConnectionError(
            f"Muse refused the message (HTTP {result.get('status')})")
    return _sent_message_id(result)


def _send(args) -> int:
    """Send stdin as one message and print a JSON receipt. Exit 0 only
    when Muse accepted it and named the message."""
    from .client import DaemonError

    receipt = {"ok": False, "message_id": None, "session_id": args.chat}
    text = sys.stdin.read()
    try:
        if not text.strip():
            raise ValueError("empty message")
        if _use_daemon():
            with _DaemonSession() as daemon:
                receipt["message_id"] = daemon.chat_request(
                    "send", args.chat, args.label, text=text)["message_id"]
        else:
            receipt["message_id"] = asyncio.run(_direct_send(args, text))
        receipt["ok"] = bool(receipt["message_id"])
        if not receipt["ok"]:
            receipt["error"] = "Muse accepted the message without an id"
    except (DaemonError, ConnectionError, RuntimeError, ValueError,
            OSError) as exc:
        receipt["error"] = str(exc)
    print(json.dumps(receipt, ensure_ascii=False))
    return 0 if receipt["ok"] else 1


def _chats(args) -> int:
    if _use_daemon():
        with _DaemonSession() as daemon:
            if args.chats_command == "add":
                chat = daemon.request("chats.add", label=args.label,
                                      session_id=args.session_id)
            elif args.chats_command == "new":
                chat = daemon.request("chats.new", label=args.label)
            elif args.chats_command == "rename":
                daemon.request("chats.rename", chat=args.chat,
                               label=args.label)
            else:
                chats = daemon.request("chats.list")["chats"]
    else:
        index = ChatIndex()
        if args.chats_command == "add":
            chat = index.add_known(args.session_id, args.label)
        elif args.chats_command == "new":
            chat = index.create(args.label)
        elif args.chats_command == "rename":
            if not index.rename(args.chat, args.label):
                raise SystemExit(f"unknown chat: {args.chat}")
        else:
            chats = index.list()
    if args.chats_command == "add":
        print(f"added {chat['id']} ({chat['label']})")
    elif args.chats_command == "new":
        print(f"created {chat['id']} ({chat['label']}); the chat "
              "itself starts on its first message")
    elif args.chats_command == "rename":
        print("renamed")
    else:
        for chat in chats:
            print(f"{chat['id']:<40} {chat['label']}")
    return 0


async def _ask_once(args) -> int:
    from .ask import ask
    from .link import open_session

    index = ChatIndex()
    chat = _resolve(index, args.chat)
    printed = {"n": 0}

    def on_reply(snapshot: str) -> None:
        sys.stdout.write(snapshot[printed["n"]:])
        sys.stdout.flush()
        printed["n"] = len(snapshot)

    def on_status(code: str) -> None:
        print(f"\n[working: {code}]", file=sys.stderr)

    async with open_session() as session:
        result = await ask(session, chat["session_id"], args.text,
                           on_status=on_status, on_reply=on_reply)
    print()
    if result.task_status:
        print(f"[task: {result.task_status}]", file=sys.stderr)
    return 0 if result.ok else 1


async def _repl(args) -> int:
    from .ask import ask
    from .link import open_session

    index = ChatIndex()
    current = _resolve(index, args.chat)
    print(f"muse-linux {__version__} - chatting in {current['label']!r}. "
          "Commands: /chats /new <label> /switch <id-or-label> /quit")
    while True:
        try:
            line = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue
        if line == "/quit":
            return 0
        if line == "/chats":
            for chat in index.list():
                marker = "*" if chat["id"] == current["id"] else " "
                print(f"{marker} {chat['id']}  {chat['label']}")
            continue
        if line.startswith("/new "):
            current = index.create(line[5:].strip() or "Untitled chat")
            print(f"new chat: {current['id']} ({current['label']})")
            continue
        if line.startswith("/switch "):
            ref = line[8:].strip()
            target = index.get(ref) or next(
                (c for c in index.list() if c["label"] == ref), None)
            if target is None:
                print(f"unknown chat: {ref}")
            else:
                current = target
                print(f"switched to {current['label']}")
            continue
        printed = {"n": 0}

        def on_reply(snapshot: str) -> None:
            sys.stdout.write(snapshot[printed["n"]:])
            sys.stdout.flush()
            printed["n"] = len(snapshot)

        async with open_session() as session:
            result = await ask(session, current["session_id"], line,
                               on_reply=on_reply)
        print()
        if not result.ok:
            print("[no reply received]", file=sys.stderr)


async def _voice_note(args) -> int:
    from pathlib import Path

    from .ask import ask
    from .index import ChatIndex
    from .link import open_session
    from .voice import send_voice_message

    index = ChatIndex()
    chat = _resolve(index, args.chat)
    wav = Path(args.wav).read_bytes()
    session_id = chat.get("session_id")

    async def _send(session):
        return await send_voice_message(session, session_id, wav)

    async with open_session() as session:
        result = await ask(session, session_id, "", sender=_send,
                           on_status=lambda code: print(
                               f"[status] {code}", file=sys.stderr))
    print(result.reply_text)
    return 0 if result.ok else 1


async def _say(args) -> int:
    from pathlib import Path

    from .link import open_session
    from .voice import fetch_tts

    async with open_session() as session:
        data = await fetch_tts(session, args.message_id)
    if not data:
        print("no audio returned for that message")
        return 1
    Path(args.out).write_bytes(data)
    print(f"wrote {args.out} ({len(data)} bytes)")
    return 0


async def _leased_vm_id() -> str | None:
    from .link import fetch_vms, find_state_dir, load_pairing

    found = find_state_dir()
    if found is None:
        return None
    pairing = load_pairing(found)
    vms, _status = await fetch_vms(pairing)
    if vms:
        vm = vms[0]
        return vm.get("vm_id") or vm.get("id")
    return None


async def _probe(args) -> int:
    from .link import open_session
    from .probe import run_probes

    index = ChatIndex()
    side = next((c for c in index.list() if c.get("session_id")), None)
    async with open_session() as session:
        results = await run_probes(
            session, side["session_id"] if side else None)
    for row in results:
        print(f"{row['probe']:<18} {row.get('status')!s:<6} "
              f"{row['classification']:<16} {row['path']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="muse-linux",
        description="Unofficial Linux client for Meta Muse")
    parser.add_argument("--version", action="version",
                        version=f"muse-linux {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="pairing and VM reachability check")

    chats = sub.add_parser("chats", help="list chats in the local index")
    chats_sub = chats.add_subparsers(dest="chats_command")
    chats_sub.add_parser("list")
    add = chats_sub.add_parser("add", help="add a known side chat id")
    add.add_argument("session_id")
    add.add_argument("label")
    new = chats_sub.add_parser("new", help="create a side chat entry")
    new.add_argument("label")
    rename = chats_sub.add_parser("rename")
    rename.add_argument("chat")
    rename.add_argument("label")

    history = sub.add_parser("history", help="print a chat's history")
    history.add_argument("chat", nargs="?", default="main")
    history.add_argument("--limit", type=int, default=20)
    history.add_argument("--json", action="store_true",
                         help="print the messages as one JSON object")
    history.add_argument("--label", help="add the chat to the list under "
                         "this name if it is not there yet")

    send = sub.add_parser(
        "send", help="send standard input as one message, without waiting "
                     "for a reply; prints a JSON receipt")
    send.add_argument("--chat", required=True)
    send.add_argument("--label", help="add the chat to the list under this "
                      "name if it is not there yet")

    ask = sub.add_parser("ask", help="send one message and print the reply")
    ask.add_argument("text")
    ask.add_argument("--chat", default="main")

    chat = sub.add_parser("chat", help="interactive terminal chat")
    chat.add_argument("--chat", default="main")

    sub.add_parser("tui", help="full-screen terminal UI")

    sub.add_parser("probe", help="run the parity-ceiling probes")

    shim = sub.add_parser("shim", help="serve the OpenAI-compatible shim")
    shim.add_argument("--host", default="127.0.0.1")
    shim.add_argument("--port", type=int, default=8765)
    shim.add_argument("--allow-host", action="append", default=[],
                      help="also accept this Host name (for a reverse "
                           "proxy); repeatable")

    serve = sub.add_parser("serve", help="serve the native GUI API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8766)
    serve.add_argument("--gui-dir",
                       help="also serve the built GUI from this directory")
    serve.add_argument("--allow-host", action="append", default=[],
                       help="also accept this Host name (for a reverse "
                            "proxy such as tailscale serve); repeatable")

    daemon = sub.add_parser(
        "daemon", help="run the credential-owning daemon for desktop "
                       "clients (normally started by systemd)")
    daemon.add_argument("--socket", default=None,
                        help="socket path (default /run/muse-linux/socket)")
    daemon.add_argument("--socket-group", default=None,
                        help="group allowed to use the socket")
    daemon.add_argument("--index", default=None,
                        help="chat index file (default: the shared index)")

    gnome = sub.add_parser("gnome", help="open the GNOME desktop client")
    gnome.add_argument("gnome_args", nargs=argparse.REMAINDER)

    voice_note = sub.add_parser(
        "voice-note", help="send a WAV file as a voice message")
    voice_note.add_argument("wav")
    voice_note.add_argument("--chat", default="main")

    say = sub.add_parser(
        "say", help="download a spoken reply (TTS MP3) for a message")
    say.add_argument("message_id")
    say.add_argument("--out", required=True)

    sub.add_parser(
        "voice-call",
        help="start a realtime voice call via the SDK (needs audio "
             "devices and the exact VM id; prints the command)")

    args = parser.parse_args(argv)

    if args.command == "doctor":
        from .link import doctor
        print(json.dumps(asyncio.run(doctor()), indent=2))
        return 0
    if args.command in ("chats", "history", "send"):
        from .client import DaemonError
        run = {"chats": _chats, "history": _history, "send": _send}
        try:
            return run[args.command](args)
        except DaemonError as exc:
            raise SystemExit(exc.message)
    if args.command == "ask":
        return asyncio.run(_ask_once(args))
    if args.command == "chat":
        return asyncio.run(_repl(args))
    if args.command == "tui":
        from .tui import run_tui
        run_tui()
        return 0
    if args.command == "probe":
        return asyncio.run(_probe(args))
    if args.command == "shim":
        from .shim import serve
        serve(args.host, args.port, allow_hosts=args.allow_host)
        return 0
    if args.command == "serve":
        from .server import serve
        serve(args.host, args.port, gui_dir=args.gui_dir,
              allow_hosts=args.allow_host)
        return 0
    if args.command == "daemon":
        from .client import default_socket_path
        from .daemon import run as run_daemon
        run_daemon(args.socket or default_socket_path(), args.index,
                   args.socket_group)
        return 0
    if args.command == "gnome":
        from .gnome import main as gnome_main
        return gnome_main(args.gnome_args)
    if args.command == "voice-note":
        return asyncio.run(_voice_note(args))
    if args.command == "say":
        return asyncio.run(_say(args))
    if args.command == "voice-call":
        vm = asyncio.run(_leased_vm_id())
        print("Realtime voice uses the SDK's own program (PCM16LE "
              "mono 24 kHz, one call per VM, audio devices required):")
        print(f"  musegadget voice-call --vm-id {vm or '<leased VM id>'}")
        print("On a headless server this connects with no audio "
              "path; run it on a machine with a microphone and "
              "speakers to hold a call.")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
