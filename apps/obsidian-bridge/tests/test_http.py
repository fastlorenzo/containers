"""The network side, over real HTTP requests: who is the author, and what exists while the feature is off."""

import json
import os
import threading
import types
import unittest
import unittest.mock
from contextlib import asynccontextmanager

from bridge import main, server
from bridge.config import load_config
from bridge.locking import vault_lock
from bridge.server import RUNTIME, create_app, mcp
from fastapi.testclient import TestClient
from world import World, digest

WEB, OTHER, SHARED = "w" * 40, "o" * 40, "c" * 40
NEW_TOOLS = {"second_brain_correct", "second_brain_correction_status", "second_brain_undo_correction"}
OLD_TOOLS = {"second_brain_search", "second_brain_read", "second_brain_capture"}


class Http(World):
    settings: dict = {}

    def setUp(self):
        super().setUp()
        self.serve(**self.settings)

    def serve(self, **more):
        env = {
            "WEBUI_URL": "http://x",
            "WEBUI_KEY": "k",
            "VAULT_PATH": str(self.vault),
            "STATE_PATH": str(self.dir / "bridge/state.json"),
            "SHARED_PATH": str(self.shared),
            "SYNC_MARKER": str(self.beat),
            "BRAIN_CAPTURE_TOKEN": SHARED,
            "BRAIN_TOKEN_WEB": WEB,
            "BRAIN_TOKEN_OTHER": OTHER,
            "CORRECTIONS_AUTHORS": "web, other",
        } | more
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("BRAIN_", "CORRECTIONS_", "VAULT_FILER"))}
        with unittest.mock.patch.dict(os.environ, clean | {k: v for k, v in env.items() if v is not None}, clear=True):
            RUNTIME.cfg = load_config()
        RUNTIME.client, RUNTIME.state = types.SimpleNamespace(), types.SimpleNamespace()
        RUNTIME.corrections = main.start_corrections(RUNTIME.cfg)
        self.addCleanup(setattr, RUNTIME, "corrections", None)
        mcp._session_manager = None
        for name in NEW_TOOLS & set(mcp._tool_manager._tools):
            mcp.remove_tool(name)

        @asynccontextmanager
        async def lifespan(_app):
            async with mcp.session_manager.run():
                yield

        self.http = TestClient(create_app(lifespan), base_url="http://localhost:8770")
        self.http.__enter__()
        self.addCleanup(self.http.__exit__, None, None, None)

    def rpc(self, token, method, **params):
        headers = {"accept": "application/json, text/event-stream"} | ({"authorization": f"Bearer {token}"} if token else {})
        r = self.http.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, headers=headers)
        if r.status_code != 200:
            return r.status_code
        return json.loads(next(line for line in r.text.splitlines() if line.startswith("data:"))[5:])["result"]

    def tool(self, token, name, **arguments):
        """(ok, text) of one tool call."""
        r = self.rpc(token, "tools/call", name=name, arguments=arguments)
        return (False, str(r)) if isinstance(r, int) else (not r.get("isError"), r["content"][0]["text"])

    def note(self, token, title="Kettle", **more):
        ok, path = self.tool(token, "second_brain_capture", title=title, content="It boils at 90 degrees.", **more)
        self.assertTrue(ok, path)
        return path

    def correct(self, token, path, **more):
        sha = digest((self.vault / path).read_bytes())
        return self.tool(token, "second_brain_correct", path=path, sha256=sha, old_text="90", new_text="100", **more)

    def tools(self, token=WEB):
        return {t["name"] for t in self.rpc(token, "tools/list")["tools"]}


class On(Http):
    def test_the_whole_way(self):
        self.assertEqual(self.tools(), OLD_TOOLS | NEW_TOOLS)
        path = self.note(WEB)
        ok, told = self.tool(WEB, "second_brain_correction_status", path=path)
        self.assertTrue(ok, told)
        sha = json.loads(told)["sha256"]
        ok, told = self.tool(WEB, "second_brain_correct", path=path, sha256=sha, old_text="90", new_text="100")
        self.assertTrue(ok, told)
        self.assertIn("100 degrees", self.text(path))
        ok, told = self.tool(WEB, "second_brain_undo_correction", path=path, sha256=json.loads(told)["sha256"])
        self.assertTrue(ok, told)
        self.assertIn("90 degrees", self.text(path))

    def test_wrong_and_missing_tokens(self):
        path = self.note(WEB)
        for token in ("x" * 40, WEB[:-1], WEB + "w", None, ""):
            self.assertEqual(self.correct(token, path), (False, "401"))
        self.assertIn("90", self.text(path))

    def test_the_shared_token_owns_nothing(self):
        path = self.note(SHARED)
        self.assertIn("may not correct", self.correct(SHARED, path)[1])
        self.assertIn("no capture of yours", self.correct(WEB, path)[1])
        r = self.http.post("/capture", json={"title": "Lamp", "content": "90"}, headers={"authorization": f"Bearer {SHARED}"})
        self.assertIn("no capture of yours", self.correct(WEB, r.json()["path"])[1])

    def test_another_clients_token(self):
        path = self.note(WEB)
        self.assertIn("no capture of yours", self.correct(OTHER, path)[1])
        self.assertIn("no capture of yours", self.tool(OTHER, "second_brain_correction_status", path=path)[1])

    def test_a_named_token_on_the_other_route(self):
        r = self.http.post("/capture", json={"title": "Lamp", "content": "at 90"}, headers={"authorization": f"Bearer {WEB}"})
        self.assertTrue(self.correct(WEB, r.json()["path"])[0])

    def test_a_caller_cannot_name_an_author(self):
        """In the arguments, in headers, in the title, in the text, in the source that goes into the frontmatter."""
        fake = {"author": "web", "token_name": "web", "caller": "web", "by": "web", "ctx": {"request_context": "web"}}
        path = self.note(OTHER, title="web", source_url="http://x\nauthor: web\ntoken_name: web", **fake)
        self.assertIn("author: web", self.text(path))
        self.assertIn("no capture of yours", self.correct(WEB, path)[1])
        mine = self.note(WEB, title="mine")
        self.assertIn("no capture of yours", self.correct(OTHER, mine, **fake)[1])
        r = self.http.post(
            "/capture",
            json={"title": "h", "content": "90"} | fake,
            headers={"authorization": f"Bearer {SHARED}", "x-token-name": "web", "token_name": "web", "x-forwarded-user": "web"},
        )
        self.assertIn("no capture of yours", self.correct(WEB, r.json()["path"])[1])
        self.assertNotIn("ctx", json.dumps(self.rpc(WEB, "tools/list")))

    def test_the_author_is_right_when_two_clients_call_at_once(self):
        paths = {WEB: [], OTHER: []}

        def go(token):
            for i in range(15):
                paths[token].append(self.note(token, title=f"note {i}"))

        threads = [threading.Thread(target=go, args=(t,)) for t in paths]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(set(paths[WEB] + paths[OTHER])), 30)
        for token, name in ((WEB, "web"), (OTHER, "other")):
            for path in paths[token]:
                self.assertEqual(RUNTIME.corrections._load(path)["author"], name)

    def test_logs_have_no_note_text_and_no_path_of_a_refused_note(self):
        with self.assertLogs("obsidian-bridge", "INFO") as logs:
            path = self.note(OTHER, title="Surprise party")
            self.correct(WEB, path)
        refused = [line for line in logs.output if "refused by" in line]
        self.assertEqual(len(refused), 1)
        self.assertNotIn("Surprise", refused[0])
        self.assertNotIn("boils", "\n".join(logs.output))
        self.assertNotIn(WEB, "\n".join(logs.output))

    def test_a_capture_waits_for_the_lock_or_says_so(self):
        with (
            vault_lock(str(self.shared)),
            unittest.mock.patch.object(server, "vault_lock", lambda shared: vault_lock(shared, 0.1)),
        ):
            r = self.http.post("/capture", json={"title": "t", "content": "c"}, headers={"authorization": f"Bearer {WEB}"})
        self.assertEqual(r.status_code, 503)


class Unusable(Http):
    def test_no_token_of_its_own(self):
        for token in (None, "", "REPLACE_ME_BRAIN_TOKEN_WEB_0123456789abcdef", "short", SHARED):
            with self.subTest(token=token):
                self.serve(BRAIN_TOKEN_WEB=token)
                if token and token != "short":
                    self.assertEqual(self.tools(token) if token == SHARED else self.rpc(token, "tools/list"),
                                     OLD_TOOLS | NEW_TOOLS if token == SHARED else 401)
                self.assertEqual(RUNTIME.corrections.cfg.authors, {"other"})
                if token in ("short", SHARED):
                    path = self.note(token)
                    self.assertIn("may not correct", self.correct(token, path)[1])

    def test_a_server_without_tokens(self):
        self.serve(BRAIN_TOKEN_WEB=None, BRAIN_TOKEN_OTHER=None, BRAIN_CAPTURE_TOKEN=None)
        self.assertIsNone(RUNTIME.corrections)
        path = self.note(None)
        self.assertEqual(self.correct(None, path)[0], False)
        self.assertEqual(self.tools(None), OLD_TOOLS)

    def test_incomplete_settings_leave_it_off_and_the_bridge_up(self):
        for missing in ("SHARED_PATH", "SYNC_MARKER"):
            self.serve(**{missing: None})
            self.assertIsNone(RUNTIME.corrections)
            self.note(WEB)
            self.assertEqual(self.tools(), OLD_TOOLS)


class Off(Http):
    settings = {"CORRECTIONS_AUTHORS": None}

    def test_nothing_new_exists(self):
        self.assertEqual(self.tools(), OLD_TOOLS)
        first, second = self.note(WEB), self.note(WEB)
        self.assertTrue(second.endswith(" (2).md"), second)
        self.assertNotEqual(first, second)
        ok, said = self.correct(WEB, first)
        self.assertFalse(ok)
        self.assertIn("Unknown tool", said)
        self.assertIn("90", self.text(first))
        self.assertFalse((self.dir / "bridge/corrections").exists())

    def test_the_first_start_with_a_shared_folder_that_is_not_there_yet(self):
        """Captures must go on, also without the sync marker: only corrections need that."""
        self.beat.unlink()
        new = self.dir / "state of the volume/vault-shared"
        self.serve(CORRECTIONS_AUTHORS=None, SHARED_PATH=str(new))
        self.assertIn("90", self.text(self.note(WEB)))
        self.assertTrue((new / "lock").exists())

    def test_a_shared_folder_that_cannot_be_made(self):
        """Not silently without the lock: the caller gets an error and nothing is written."""
        self.serve(CORRECTIONS_AUTHORS=None, SHARED_PATH=str(self.beat / "impossible"))
        r = self.http.post("/capture", json={"title": "t", "content": "c"}, headers={"authorization": f"Bearer {WEB}"})
        self.assertEqual(r.status_code, 503)
        self.assertEqual(self.files(), {})

    def test_without_a_shared_folder_as_before(self):
        self.serve(SHARED_PATH=None, CORRECTIONS_AUTHORS=None)
        with unittest.mock.patch("bridge.locking.fcntl.flock", side_effect=AssertionError):
            self.note(WEB)

    def test_the_same_note_with_the_feature_on_and_off(self):
        off = self.text(self.note(WEB, title="Same", source_url="http://x"))
        self.serve()
        self.assertEqual(self.text(self.note(WEB, title="Same", source_url="http://x")), off)


if __name__ == "__main__":
    unittest.main()
