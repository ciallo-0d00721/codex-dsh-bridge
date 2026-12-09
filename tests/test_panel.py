"""Offline panel, security and tuning tests. No credentials or provider requests."""
from contextlib import contextmanager, ExitStack
import http.client
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import bridge
import panel
from local_settings import (SettingsConflict, SettingsError, context_patch, load_tuning,
                            read_private_json, save_tuning, validate_tuning)
from run_metrics import RunMetrics
from types import SimpleNamespace


class PanelTests(unittest.TestCase):
    def test_process_probe_is_read_only_and_rejects_invalid_pids(self):
        self.assertTrue(panel.process_alive(os.getpid()))
        for pid in (None, -1, 0, "1", True):
            self.assertFalse(panel.process_alive(pid))

    @contextmanager
    def fixture(self):
        with tempfile.TemporaryDirectory(dir=bridge.STATE, prefix="panel-unit-") as folder, ExitStack() as stack:
            state = Path(folder)
            stack.enter_context(patch.object(bridge, "STATE", state))
            stack.enter_context(patch.object(bridge, "get_token", side_effect=AssertionError("panel cannot read credentials")))
            stack.enter_context(patch.object(bridge, "managed_harness", side_effect=AssertionError("panel cannot initialize a model")))
            server = panel.PanelServer()
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                yield state, server
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def request(self, server, path, *, method="GET", data=None, headers=None, authenticated=True):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        base = {"Cookie": f"dsh_panel_{server.server_port}={server.session}"} if authenticated else {}
        if method == "POST":
            base.update({"Origin": server.origin, "Content-Type": "application/json", "X-DSH-CSRF": server.csrf})
        base.update(headers or {})
        payload = json.dumps(data) if data is not None else None
        try:
            connection.request(method, path, body=payload, headers=base)
            response = connection.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            connection.close()

    def test_home_cookie_assets_and_no_credential_access(self):
        with self.fixture() as (_, server):
            code, body, headers = self.request(server, "/", authenticated=False)
            self.assertEqual(code, 200)
            self.assertIn(server.csrf.encode(), body)
            self.assertIn("HttpOnly", headers["Set-Cookie"])
            self.assertIn("SameSite=Strict", headers["Set-Cookie"])
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
            for path in ("/panel.js", "/panel.css", "/api/status", "/api/settings"):
                self.assertEqual(self.request(server, path)[0], 200)
            self.assertEqual(server.server_address[0], "127.0.0.1")
            for path in ("/.state/token.credentials", "/../config.json", "/api/verify-live"):
                self.assertEqual(self.request(server, path)[0], 404)

    def test_rejects_dns_rebinding_cross_origin_and_missing_authentication(self):
        with self.fixture() as (_, server):
            for headers in ({"Host": "attacker.invalid"}, {"Origin": "https://attacker.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
                with self.subTest(headers=headers):
                    self.assertEqual(self.request(server, "/api/status", headers=headers)[0], 403)
            self.assertEqual(self.request(server, "/api/status", authenticated=False)[0], 403)
            current = json.loads(self.request(server, "/api/settings")[1])
            data = {"revision": current["revision"], "values": current["values"]}
            for headers in ({"X-DSH-CSRF": "wrong"}, {"Origin": "https://attacker.invalid"}, {"Origin": ""}):
                self.assertEqual(self.request(server, "/api/settings", method="POST", data=data, headers=headers)[0], 403)

    def test_update_is_atomic_private_conflict_checked_and_next_run_effective(self):
        with self.fixture() as (state, server):
            original = bridge.config()
            current = json.loads(self.request(server, "/api/settings")[1])
            tuning = {"reasoning_effort": "max", "context_compaction_ratio": .4, "context_retention_ratio": .1}
            data = {"revision": current["revision"], "values": tuning}
            self.assertEqual(self.request(server, "/api/settings", method="POST", data=data)[0], 200)
            updated = bridge.config()
            self.assertEqual({key: updated[key] for key in tuning}, tuning)
            for key in ("provider", "model", "base_url", "timeout_seconds", "max_model_steps", "max_output_tokens_per_request"):
                self.assertEqual(original[key], updated[key])
            self.assertEqual(json.loads((state / "runtime-settings.json").read_text()), tuning)
            if os.name != "nt":
                self.assertEqual((state / "runtime-settings.json").stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.request(server, "/api/settings", method="POST", data=data)[0], 409)
            self.assertFalse((state / "runtime-settings.lock").exists())

    def test_rejects_invalid_ratios_unknown_fields_and_provider_edits(self):
        base = bridge.config(local=False)
        invalid = [{"reasoning_effort": "medium"}, {"provider": "other"}, {"api_key": "dummy-not-real"},
                   {"context_compaction_ratio": float("nan")}, {"context_retention_ratio": True},
                   {"context_compaction_ratio": .1, "context_retention_ratio": .2},
                   {"context_compaction_ratio": .01, "context_retention_ratio": .02}]
        with self.fixture() as (state, server):
            current = json.loads(self.request(server, "/api/settings")[1])
            for value in invalid:
                with self.subTest(value=value):
                    with self.assertRaises(SettingsError):
                        validate_tuning(value, base)
                    self.assertEqual(self.request(server, "/api/settings", method="POST", data={"revision": current["revision"], "values": value})[0], 400)
            self.assertFalse((state / "runtime-settings.json").exists())

    def test_status_whitelists_facts_hides_task_paths_and_all_secret_strings(self):
        with self.fixture() as (state, server):
            folder = state / "runs" / ("a" * 32)
            folder.mkdir(parents=True)
            secret = "dummy-fixture-private-value-never-published"
            metrics = {"model_steps": 3, "usage": {"total_tokens": 42, "input_tokens": 20, "private": secret},
                       "context_window_tokens": 1000000, "context_pressure_tokens": 32,
                       "last_finish_reason": "completed", "last_event_type": secret, "session_id": secret}
            bridge.save_json(folder / "metrics.json", metrics)
            bridge.save_json(folder / "result.json", {**metrics, "model_completed": True,
                              "workspace": secret, "final_response": secret, "message": secret})
            code, body, _ = self.request(server, "/api/status")
            self.assertEqual(code, 200)
            self.assertNotIn(secret.encode(), body)
            result = json.loads(body)["runs"][0]
            self.assertEqual(result["usage"]["total_tokens"], 42)
            self.assertEqual(result["context_pressure_tokens"], 32)
            self.assertEqual(result["phase"], "completed")
            self.assertIsNone(result["max_model_steps"])
            self.assertIsNone(result["last_event_type"])
            self.assertNotIn("workspace", result)
            # Malformed records must not inject strings or break every other run.
            bridge.save_json(folder / "metrics.json", {"model_steps": secret, "last_event_type": {}, "usage": []})
            (folder / "result.json").unlink()
            self.assertEqual(self.request(server, "/api/status")[0], 200)

    @unittest.skipUnless(os.name != "nt", "POSIX state links")
    def test_state_reads_refuse_symlinks_and_hardlinks(self):
        with self.fixture() as (state, _):
            target = state / "private.json"
            target.write_text('{"private":"dummy"}')
            symlink = state / "symlink.json"
            symlink.symlink_to(target)
            self.assertIsNone(read_private_json(symlink))
            hardlink = state / "hardlink.json"
            os.link(target, hardlink)
            self.assertIsNone(read_private_json(hardlink))

    def test_run_settings_snapshot_survives_panel_update_before_worker(self):
        with self.fixture() as (state, _), patch.object(bridge, "prepare_workspace"), \
                patch.object(bridge, "workspace_path", return_value=state / "workspace"):
            base = bridge.config()
            def dispatch(request, timeout):
                tuning, revision = load_tuning(state, bridge.config(local=False))
                save_tuning(state, bridge.config(local=False), {**tuning, "reasoning_effort": "low"}, revision)
                self.assertEqual(request["tuning"]["reasoning_effort"], base["reasoning_effort"])
                run = state / "runs" / request["run_id"]
                self.assertEqual(read_private_json(run / "status.json")["tuning"], request["tuning"])
                return 0, {"type": "result", "model_completed": True, "finish_reason": "completed"}
            with patch.object(bridge, "supervise", side_effect=dispatch):
                code, result = bridge.execute_task("task", "Offline task", base, "dummy-not-real")
            self.assertEqual(code, 0)
            self.assertEqual(bridge.config()["reasoning_effort"], "low")
            self.assertEqual(read_private_json(state / "runs" / result["run_id"] / "status.json")["phase"], "completed")

    def test_context_metrics_are_latest_request_not_cumulative_and_reset_on_compaction(self):
        metrics = RunMetrics("test")
        def send(kind, data):
            metrics.observe(SimpleNamespace(method="session.event", payload={"event": {"type": kind, "data": data}}))
        send("request/context", {"contextWindow": 1000000, "private": "ignored"})
        for amount in (20, 40):
            send("assistant/message", {"usage": {"inputTokens": amount, "outputTokens": 5, "cacheReadTokens": 3}})
        snapshot = metrics.snapshot()
        self.assertEqual(snapshot["usage"]["input_tokens"], 60)
        self.assertEqual(snapshot["context_pressure_tokens"], 43)
        self.assertEqual(snapshot["context_window_tokens"], 1000000)
        send("compaction/summary", {"text": "ignored", "llmStreamCall": True,
                                    "usage": {"inputTokens": 10, "outputTokens": 5}})
        self.assertIsNone(metrics.snapshot()["context_pressure_tokens"])
        self.assertEqual(metrics.snapshot()["compactions"], 1)
        self.assertEqual(metrics.snapshot()["usage"]["total_tokens"], 91)
        self.assertEqual(metrics.snapshot()["reported_model_requests"], 3)


if __name__ == "__main__":
    unittest.main()
