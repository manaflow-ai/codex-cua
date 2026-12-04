"""Unit tests for codex-cua tree parsing. Run: python3 -m unittest discover tests"""

import ctypes
import importlib.machinery
import importlib.util
import json
import os
import socket
import stat
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_loader(
    "codex_cua",
    importlib.machinery.SourceFileLoader("codex_cua", str(Path(__file__).resolve().parents[1] / "bin" / "codex-cua")),
)
cua = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cua)

# Two renderings of the same Calculator window: unfocused (terse) and focused
# (descriptions present). Element numbering differs between the snapshots, which
# is why --match resolves against a fresh tree instead of a remembered index.
UNFOCUSED = """Computer Use state
<app_state>
App=com.apple.calculator (pid 21639)
0 unknown Secondary Actions: Raise
\t1 split group main, SidebarNavigationSplitView
\t\t21 button Seven
\t\t22 button Eight
\t\t23 button Nine
"""

FOCUSED = """Computer Use state
0 standard window Calculator, ID: main
\t\t\t21 button Description: 7, ID: Seven
\t\t\t22 button Description: 8, ID: Eight
\t\t\t23 button Description: 9, ID: Nine
"""


class TreeMatchesTest(unittest.TestCase):
    def test_returns_index_and_line(self):
        self.assertEqual(cua.tree_matches(UNFOCUSED, "Nine"), [("23", "23 button Nine")])

    def test_matches_both_renderings(self):
        for tree in (UNFOCUSED, FOCUSED):
            self.assertEqual([i for i, _ in cua.tree_matches(tree, "Nine")], ["23"])

    def test_button_prefix_only_matches_terse_rendering(self):
        self.assertTrue(cua.tree_matches(UNFOCUSED, "button Nine"))
        self.assertFalse(cua.tree_matches(FOCUSED, "button Nine"))

    def test_skips_lines_without_an_element_index(self):
        self.assertEqual(cua.tree_matches(UNFOCUSED, "calculator"), [])

    def test_case_sensitivity_is_opt_in(self):
        self.assertTrue(cua.tree_matches(UNFOCUSED, "nine"))
        self.assertFalse(cua.tree_matches(UNFOCUSED, "nine", case_sensitive=True))

    def test_reports_every_hit_so_ambiguity_can_be_detected(self):
        self.assertEqual(len(cua.tree_matches(UNFOCUSED, "button")), 3)

    def test_bad_pattern_fails_loudly(self):
        with self.assertRaises(SystemExit):
            cua.tree_matches(UNFOCUSED, "button (")


class ParsePointTest(unittest.TestCase):
    def test_parses_pairs(self):
        self.assertEqual(cua.parse_point("12, 34.5", "--from"), (12.0, 34.5))

    def test_rejects_wrong_arity(self):
        with self.assertRaises(SystemExit):
            cua.parse_point("12", "--from")

    def test_rejects_non_numeric(self):
        with self.assertRaises(SystemExit):
            cua.parse_point("a,b", "--to")


class CodexBinTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.wrapper = Path(self.dir.name) / "wrapper-codex"
        self.signed = Path(self.dir.name) / "signed-codex"
        for path in (self.wrapper, self.signed):
            path.write_text("#!/bin/sh\n")
            path.chmod(0o755)
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("CODEX_BIN", None)

    def tearDown(self):
        self.env.stop()
        self.dir.cleanup()

    def pick(self, teams):
        with mock.patch.object(cua.shutil, "which", return_value=str(self.wrapper)), \
                mock.patch.object(cua.Path, "home", return_value=Path(self.dir.name) / "no-home"), \
                mock.patch.object(cua, "codex_team_id", side_effect=lambda p: teams.get(p, "")), \
                mock.patch.object(cua.os.path, "isfile", side_effect=lambda p: p.startswith(self.dir.name) and Path(p).is_file()):
            return cua.codex_bin()

    def test_prefers_openai_signed_binary_over_path_wrapper(self):
        bundled = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
        real_isfile = os.path.isfile
        with mock.patch.object(cua.shutil, "which", return_value=str(self.wrapper)), \
                mock.patch.object(cua.Path, "home", return_value=Path(self.dir.name) / "no-home"), \
                mock.patch.object(cua.os.path, "isfile", side_effect=lambda p: p == bundled or real_isfile(p)), \
                mock.patch.object(cua.os, "access", return_value=True), \
                mock.patch.object(cua, "codex_team_id", side_effect=lambda p: cua.OPENAI_TEAM_ID if p == bundled else ""):
            self.assertEqual(cua.codex_bin(), bundled)

    def test_falls_back_to_unsigned_path_binary(self):
        self.assertEqual(self.pick({}), str(self.wrapper))

    def test_team_id_parses_codesign_and_tolerates_missing_codesign(self):
        result = mock.Mock(stderr="Executable=/x\nTeamIdentifier=2DC432GLL2\n")
        with mock.patch.object(cua.subprocess, "run", return_value=result):
            self.assertEqual(cua.codex_team_id("/x"), "2DC432GLL2")
        with mock.patch.object(cua.subprocess, "run", side_effect=FileNotFoundError()):
            self.assertEqual(cua.codex_team_id("/x"), "")

    def test_explicit_codex_bin_wins(self):
        os.environ["CODEX_BIN"] = str(self.signed)
        self.assertEqual(self.pick({}), str(self.signed))


class SessionSecurityTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.previous_home = os.environ.get("CODEX_CUA_HOME")
        self.previous_allowed_team_ids = os.environ.get("CODEX_CUA_ALLOWED_TEAM_IDS")
        self.previous_require_team_id = os.environ.get("CODEX_CUA_REQUIRE_TEAM_ID")
        os.environ["CODEX_CUA_HOME"] = self.home.name
        os.environ.pop("CODEX_CUA_ALLOWED_TEAM_IDS", None)
        os.environ.pop("CODEX_CUA_REQUIRE_TEAM_ID", None)

    def tearDown(self):
        if self.previous_home is None:
            os.environ.pop("CODEX_CUA_HOME", None)
        else:
            os.environ["CODEX_CUA_HOME"] = self.previous_home
        if self.previous_allowed_team_ids is None:
            os.environ.pop("CODEX_CUA_ALLOWED_TEAM_IDS", None)
        else:
            os.environ["CODEX_CUA_ALLOWED_TEAM_IDS"] = self.previous_allowed_team_ids
        if self.previous_require_team_id is None:
            os.environ.pop("CODEX_CUA_REQUIRE_TEAM_ID", None)
        else:
            os.environ["CODEX_CUA_REQUIRE_TEAM_ID"] = self.previous_require_team_id
        self.home.cleanup()

    def test_session_uses_random_private_endpoint_and_metadata(self):
        first, first_listener = cua._create_session()
        second, second_listener = cua._create_session()
        try:
            self.assertNotEqual(first.socket_path, second.socket_path)
            for path, mode in (
                (Path(self.home.name), 0o700),
                (first.session_dir, 0o700),
                (first.auth_path, 0o600),
                (first.endpoint, 0o600),
                (first.socket_path, 0o600),
            ):
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), mode)
            endpoint = json.loads(first.endpoint.read_text())
            self.assertNotIn("token", endpoint)
            self.assertTrue(endpoint["socket"].startswith(str(Path(self.home.name))))
        finally:
            cua._cleanup_session(first, first_listener)
            cua._cleanup_session(second, second_listener)

    def test_pid_log_and_lock_files_are_private(self):
        session, listener = cua._create_session()
        lock_fd = cua._open_lock()
        log_fd = cua._private_file_fd(
            cua.log_path(), os.O_WRONLY | os.O_CREAT | os.O_APPEND, repair_mode=True
        )
        os.close(log_fd)
        try:
            for path in (cua.pid_path(), cua.log_path(), cua.lock_path()):
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        finally:
            os.close(lock_fd)
            cua._cleanup_session(session, listener)

    def test_challenge_response_accepts_signed_request(self):
        session, listener = cua._create_session()
        received = []

        def serve():
            listener.settimeout(5)
            conn, _ = listener.accept()
            with conn:
                received.append(cua._server_handshake(conn, session))

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(str(session.socket_path))
                cua._client_handshake(conn, session, {"op": "ping"})
            thread.join(timeout=2)
            self.assertEqual(received, [{"op": "ping"}])
            self.assertFalse(thread.is_alive())
        finally:
            if thread.is_alive():
                listener.close()
                thread.join(timeout=2)
            cua._cleanup_session(session, listener)

    def test_wrong_mac_is_rejected_before_command_dispatch(self):
        session, listener = cua._create_session()
        result = []

        class FakeServer:
            thread_id = "test"

            def call_tool(self, *_args, **_kwargs):
                result.append("dispatched")
                return {}

        def serve():
            listener.settimeout(5)
            conn, _ = listener.accept()
            with conn:
                result.append(
                    cua._handle_daemon_connection(conn, session, FakeServer(), set())
                )

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(str(session.socket_path))
                cua._recv_frame(conn)
                cua._send_frame(conn, {"payload": {"op": "ping"}, "mac": "0" * 64})
                self.assertEqual(cua._recv_frame(conn), {"ok": False, "error": "unauthorized"})
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result, [False])
        finally:
            if thread.is_alive():
                listener.close()
                thread.join(timeout=2)
            cua._cleanup_session(session, listener)

    def test_large_reply_uses_reply_frame_limit(self):
        session, listener = cua._create_session()
        result = []
        large_text = "x" * (cua.IPC_MAX_FRAME + 4096)

        class FakeServer:
            thread_id = "test"

            def call_tool(self, *_args, **_kwargs):
                return {"content": [{"type": "text", "text": large_text}]}

        def serve():
            listener.settimeout(5)
            conn, _ = listener.accept()
            with conn:
                result.append(cua._handle_daemon_connection(conn, session, FakeServer(), set()))

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(str(session.socket_path))
                cua._client_handshake(conn, session, {"tool": "list_apps", "arguments": {}})
                reply = cua._recv_frame(conn, limit=cua.IPC_MAX_REPLY_FRAME)
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertTrue(result and result[0] is False)
            self.assertTrue(reply["ok"])
            self.assertGreater(len(reply["result"]["content"][0]["text"]), cua.IPC_MAX_FRAME)
        finally:
            if thread.is_alive():
                listener.close()
                thread.join(timeout=2)
            cua._cleanup_session(session, listener)

    def test_oversized_reply_is_reported_without_killing_handler(self):
        session, listener = cua._create_session()
        result = []
        previous_limit = cua.IPC_MAX_REPLY_FRAME
        cua.IPC_MAX_REPLY_FRAME = 1024

        class FakeServer:
            thread_id = "test"

            def call_tool(self, *_args, **_kwargs):
                return {"content": [{"type": "text", "text": "x" * 2048}]}

        def serve():
            listener.settimeout(5)
            conn, _ = listener.accept()
            with conn:
                result.append(cua._handle_daemon_connection(conn, session, FakeServer(), set()))

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(str(session.socket_path))
                cua._client_handshake(conn, session, {"tool": "list_apps", "arguments": {}})
                reply = cua._recv_frame(conn)
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result, [False])
            self.assertFalse(reply["ok"])
            self.assertIn("frame is too large", reply["error"])
        finally:
            cua.IPC_MAX_REPLY_FRAME = previous_limit
            if thread.is_alive():
                listener.close()
                thread.join(timeout=2)
            cua._cleanup_session(session, listener)

    def test_client_rejects_a_socket_without_server_proof(self):
        session, listener = cua._create_session()
        result = []

        def fake_server():
            listener.settimeout(5)
            conn, _ = listener.accept()
            with conn:
                conn.sendall(
                    (
                        json.dumps(
                            {
                                "version": cua.IPC_VERSION,
                                "challenge": "00" * 32,
                                "proof": "0" * 64,
                            }
                        )
                        + "\n"
                    ).encode()
                )
                try:
                    result.append(cua._recv_frame(conn))
                except Exception as exc:  # noqa: BLE001 - assert no request was sent
                    result.append(exc)

        thread = threading.Thread(target=fake_server, daemon=True)
        thread.start()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(str(session.socket_path))
                with self.assertRaises(cua.PeerAuthenticationError):
                    cua._client_handshake(conn, session, {"op": "ping"})
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertIsInstance(result[0], cua.IPCError)
        finally:
            if thread.is_alive():
                listener.close()
                thread.join(timeout=2)
            cua._cleanup_session(session, listener)

    def test_peer_authorization_rejects_foreign_uid_and_team(self):
        with self.assertRaises(cua.PeerAuthenticationError):
            cua.authorize_peer(cua.PeerIdentity(os.getuid() + 1, None, None, None, None, None))
        previous = os.environ.get("CODEX_CUA_ALLOWED_TEAM_IDS")
        os.environ["CODEX_CUA_ALLOWED_TEAM_IDS"] = "trusted.team"
        try:
            with self.assertRaises(cua.PeerAuthenticationError):
                cua.authorize_peer(cua.PeerIdentity(os.getuid(), 1, os.getuid(), 1, "other.team", "id"))
        finally:
            if previous is None:
                os.environ.pop("CODEX_CUA_ALLOWED_TEAM_IDS", None)
            else:
                os.environ["CODEX_CUA_ALLOWED_TEAM_IDS"] = previous

    def test_team_policy_uses_typed_corefoundation_pointer(self):
        class FakeStringFunction:
            argtypes = None
            restype = None

            def __call__(self, value, buffer, length, _encoding):
                if not isinstance(value, ctypes.c_void_p):
                    raise TypeError("CFString pointer was not typed")
                buffer.value = b"trusted"
                return True

        class FakeCoreFoundation:
            CFStringGetCString = FakeStringFunction()

        previous = os.environ.get("CODEX_CUA_ALLOWED_TEAM_IDS")
        os.environ["CODEX_CUA_ALLOWED_TEAM_IDS"] = "trusted"
        try:
            self.assertEqual(cua._allowed_team_ids(), {"trusted"})
            core_foundation = FakeCoreFoundation()
            self.assertEqual(cua._cf_string(core_foundation, 0x1_0000_0001), "trusted")
            self.assertEqual(core_foundation.CFStringGetCString.argtypes[0], ctypes.c_void_p)
            self.assertIs(core_foundation.CFStringGetCString.restype, ctypes.c_bool)
        finally:
            if previous is None:
                os.environ.pop("CODEX_CUA_ALLOWED_TEAM_IDS", None)
            else:
                os.environ["CODEX_CUA_ALLOWED_TEAM_IDS"] = previous

    def test_team_policy_rejects_an_unlisted_peer(self):
        previous = os.environ.get("CODEX_CUA_ALLOWED_TEAM_IDS")
        os.environ["CODEX_CUA_ALLOWED_TEAM_IDS"] = "test-unlisted-team"
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            identity = cua.peer_identity(left)
            self.assertNotEqual(identity.team_id, "test-unlisted-team")
            with self.assertRaises(cua.PeerAuthenticationError):
                cua.authorize_peer(identity)
        finally:
            left.close()
            right.close()
            if previous is None:
                os.environ.pop("CODEX_CUA_ALLOWED_TEAM_IDS", None)
            else:
                os.environ["CODEX_CUA_ALLOWED_TEAM_IDS"] = previous

    def test_request_validation_rejects_unknown_tools_and_fields(self):
        with self.assertRaises(cua.IPCError):
            cua._validate_request({"tool": "exec", "arguments": {}})
        with self.assertRaises(cua.IPCError):
            cua._validate_request({"tool": "list_apps", "arguments": {}, "extra": True})
        with self.assertRaises(cua.IPCError):
            cua._validate_request({"op": "ping", "token": "leak"})
        with self.assertRaises(cua.IPCError):
            cua._validate_request({"tool": "list_apps", "arguments": {}, "prime": "yes"})
        with self.assertRaises(cua.IPCError):
            cua._validate_request(
                {
                    "tool": "get_app_state",
                    "arguments": {"app": "Notes"},
                    "match": {"pattern": "["},
                }
            )

    def test_daemon_alive_treats_invalid_endpoint_as_dead(self):
        endpoint = cua.endpoint_path()
        cua._write_private(endpoint, b"{}\n")
        try:
            self.assertFalse(cua.daemon_alive())
        finally:
            endpoint.unlink(missing_ok=True)

    def test_daemon_alive_treats_nul_endpoint_as_dead(self):
        endpoint = cua.endpoint_path()
        document = {
            "version": cua.IPC_VERSION,
            "pid": 1,
            "socket": f"{self.home.name}/.s-bad/session\x00.sock",
            "auth": f"{self.home.name}/.s-bad/auth.token",
        }
        session_dir = Path(self.home.name) / ".s-bad"
        session_dir.mkdir(mode=0o700)
        auth_path = session_dir / "auth.token"
        auth_path.write_text("0" * 64)
        os.chmod(auth_path, 0o600)
        cua._write_private(endpoint, (json.dumps(document) + "\n").encode())
        try:
            self.assertFalse(cua.daemon_alive())
        finally:
            endpoint.unlink(missing_ok=True)

    def test_daemon_alive_treats_non_ascii_auth_as_dead(self):
        session, listener = cua._create_session()
        try:
            session.auth_path.write_bytes(b"\xff\n")
            self.assertFalse(cua.daemon_alive())
        finally:
            session.auth_path.write_bytes(session.token.hex().encode("ascii") + b"\n")
            cua._cleanup_session(session, listener)

    def test_endpoint_symlink_and_unsafe_directory_are_rejected(self):
        session, listener = cua._create_session()
        try:
            # Replacing the auth path with a symlink must not make the client
            # read a file outside the session directory.
            session.auth_path.unlink()
            outside = Path(self.home.name) / "outside-token"
            outside.write_text(session.token.hex())
            session.auth_path.symlink_to(outside)
            with self.assertRaises(cua.IPCError):
                cua._load_session()
        finally:
            session.auth_path.unlink(missing_ok=True)
            cua._cleanup_session(session, listener)

    def test_custom_broad_directory_is_not_chmodded(self):
        broad = Path(self.home.name) / "shared"
        broad.mkdir(mode=0o755)
        previous = os.environ["CODEX_CUA_HOME"]
        os.environ["CODEX_CUA_HOME"] = str(broad)
        try:
            with self.assertRaises(cua.IPCError):
                cua.state_dir()
            self.assertEqual(stat.S_IMODE(os.stat(broad).st_mode), 0o755)
        finally:
            os.environ["CODEX_CUA_HOME"] = previous

    def test_directory_named_codex_cua_is_not_treated_as_default(self):
        broad = Path(self.home.name) / "codex-cua"
        broad.mkdir(mode=0o755)
        previous = os.environ["CODEX_CUA_HOME"]
        os.environ["CODEX_CUA_HOME"] = str(broad)
        try:
            with self.assertRaises(cua.IPCError):
                cua.state_dir()
            self.assertEqual(stat.S_IMODE(os.stat(broad).st_mode), 0o755)
        finally:
            os.environ["CODEX_CUA_HOME"] = previous

    def test_relative_home_is_normalized_for_endpoint_paths(self):
        previous = os.environ["CODEX_CUA_HOME"]
        previous_cwd = os.getcwd()
        with tempfile.TemporaryDirectory(dir="/tmp") as holder:
            os.chdir(holder)
            os.environ["CODEX_CUA_HOME"] = "relative-state"
            try:
                session, listener = cua._create_session()
                try:
                    self.assertTrue(session.endpoint.is_absolute())
                    self.assertEqual(
                        session.endpoint,
                        Path(os.path.abspath("relative-state/session.json")),
                    )
                    self.assertEqual(cua._load_session(), session)
                finally:
                    cua._cleanup_session(session, listener)
            finally:
                os.environ["CODEX_CUA_HOME"] = previous
                os.chdir(previous_cwd)

    def test_missing_state_parents_are_created_private(self):
        previous = os.environ["CODEX_CUA_HOME"]
        with tempfile.TemporaryDirectory(dir="/tmp") as holder:
            root = Path(holder) / "one" / "two"
            os.environ["CODEX_CUA_HOME"] = str(root)
            try:
                self.assertEqual(cua.state_dir(), Path(os.path.abspath(root)))
                self.assertEqual(stat.S_IMODE(os.stat(root / ".." / "..").st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.stat(root / "..").st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.stat(root).st_mode), 0o700)
            finally:
                os.environ["CODEX_CUA_HOME"] = previous

    def test_expected_pid_is_required_for_client_peer(self):
        identity = cua.PeerIdentity(os.getuid(), os.getpid(), os.getuid(), os.getpid(), None, None)
        with self.assertRaises(cua.PeerAuthenticationError):
            cua.authorize_peer(identity, expected_pid=os.getpid() + 1)

    def test_darwin_peer_token_option_is_kernel_audit_token(self):
        if sys.platform != "darwin":
            self.skipTest("Darwin local-socket options are not available")
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            raw = cua._sockopt_bytes(left, 0x006, 32)
            self.assertEqual(len(raw or b""), 32)
            identity = cua.peer_identity(left)
            self.assertEqual(identity.audit_pid, os.getpid())
            self.assertEqual(identity.audit_uid, os.getuid())
        finally:
            left.close()
            right.close()

    def test_peer_identity_probes_fallback_audit_token_options(self):
        if sys.platform != "darwin":
            self.skipTest("Darwin local-socket options are not available")
        left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        uid = os.getuid()
        pid = os.getpid()
        peercred_option = getattr(socket, "LOCAL_PEERCRED", 1)
        peerpid_option = getattr(socket, "LOCAL_PEERPID", 2)
        calls = []
        raw_cred = b"\x00\x00\x00\x00" + struct.pack("=I", uid)

        def fake_sockopt(_conn, option, _size):
            calls.append(option)
            if option == peercred_option:
                return raw_cred
            if option == peerpid_option:
                return struct.pack("=i", pid)
            if option in {0x007, 0x006}:
                return b"short"
            if option == 0x005:
                return b"audit-token".ljust(32, b"\0")
            return None

        def fake_audit(raw):
            return (uid, pid) if raw.startswith(b"audit-token") else (None, None)

        try:
            with (
                mock.patch.object(socket, "LOCAL_PEERTOKEN", 0x007, create=True),
                mock.patch.object(cua, "_sockopt_bytes", side_effect=fake_sockopt),
                mock.patch.object(cua, "_audit_identity", side_effect=fake_audit),
            ):
                identity = cua.peer_identity(left)
            self.assertEqual(identity.audit_uid, uid)
            self.assertEqual(identity.audit_pid, pid)
            self.assertEqual(calls[2:], [0x007, 0x006, 0x005])
        finally:
            left.close()
            right.close()

    def test_shutdown_ack_waits_until_start_lock_is_released(self):
        session, listener = cua._create_session()
        lock_fd = cua._open_lock()
        left, right = socket.socketpair()
        events = []

        class ExitRequested(Exception):
            pass

        class FakeServer:
            def stop(self):
                events.append("stop")

        def fake_cleanup(_session, _listener):
            events.append("cleanup")

        def fake_send(_conn, value, **_kwargs):
            self.assertEqual(value, {"ok": True})
            events.append("reply")
            probe_fd = cua._open_lock()
            os.close(probe_fd)
            events.append("lock-free")

        try:
            with (
                mock.patch.object(cua, "_cleanup_session", side_effect=fake_cleanup),
                mock.patch.object(cua, "_send_frame", side_effect=fake_send),
                mock.patch.object(cua.os, "_exit", side_effect=ExitRequested),
                self.assertRaises(ExitRequested),
            ):
                cua._shutdown_daemon(session, listener, FakeServer(), lock_fd, left)
            lock_fd = -1
            self.assertEqual(events, ["cleanup", "stop", "reply", "lock-free"])
        finally:
            if lock_fd >= 0:
                os.close(lock_fd)
            left.close()
            right.close()
            cua._cleanup_session(session, listener)

    def test_reaper_removes_only_old_unreferenced_sessions(self):
        first, first_listener = cua._create_session()
        second, second_listener = cua._create_session()
        first_listener.close()
        try:
            self.assertEqual(cua._reap_stale_sessions(Path(self.home.name)), 0)
            self.assertTrue(first.session_dir.exists())
            old = time.time() - cua.STALE_SESSION_AGE - 1
            os.utime(first.session_dir, (old, old), follow_symlinks=False)
            self.assertEqual(cua._reap_stale_sessions(Path(self.home.name)), 1)
            self.assertFalse(first.session_dir.exists())
            self.assertTrue(second.session_dir.exists())
        finally:
            cua._cleanup_session(second, second_listener)

    def test_reaper_skips_old_session_directories_with_unknown_files(self):
        candidate = Path(self.home.name) / ".s-aaaaaaaaaaaa"
        candidate.mkdir(mode=0o700)
        (candidate / "unexpected").write_text("keep")
        old = time.time() - cua.STALE_SESSION_AGE - 1
        os.utime(candidate, (old, old), follow_symlinks=False)
        self.assertEqual(cua._reap_stale_sessions(Path(self.home.name)), 0)
        self.assertTrue(candidate.exists())


if __name__ == "__main__":
    unittest.main()
