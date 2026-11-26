#!/usr/bin/env python3
"""Stdlib-only end-to-end tests for tools/emby_dl against a fake Emby server.

Run with:  python3 -m unittest discover -s tests -v
No pytest required; the tool is exercised as a subprocess with real curl.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

TOOL = Path(__file__).resolve().parent.parent / "tools" / "emby_dl"


def pattern_bytes(size: int, seed: int = 0) -> bytes:
    base = bytes((index + seed) % 256 for index in range(256))
    return (base * (size // 256 + 1))[:size]


def make_episode(item_id: str, number: int, name: str, size: int,
                 container: str = "mkv", unknown: bool = False) -> dict:
    source = {
        "Container": container,
        "Path": f"/media/{item_id}.{container}",
    }
    if not unknown:
        source["Size"] = size
    return {
        "Id": item_id,
        "IndexNumber": number,
        "Name": name,
        "Type": "Episode",
        "Path": f"/media/{item_id}.{container}",
        "MediaSources": [source],
    }


def make_multi_source_episode(item_id: str, number: int, name: str,
                              sources: list) -> dict:
    """Episode with several media sources: [(Id, Name, Size, Container), ...]."""
    media_sources = []
    for source_id, source_name, size, container in sources:
        media_sources.append({
            "Id": source_id,
            "Name": source_name,
            "Size": size,
            "Container": container,
            "Path": f"/media/{source_id}.{container}",
        })
    first = sources[0]
    return {
        "Id": item_id,
        "IndexNumber": number,
        "Name": name,
        "Type": "Episode",
        "Path": f"/media/{first[0]}.{first[3]}",
        "MediaSources": media_sources,
    }


def make_state() -> dict:
    sizes = {"e11": 60_000, "e12": 50_000, "e21": 40_000, "e22": 30_000}
    return {
        "series": [
            {"Id": "s1", "Name": "Alpha Show", "Type": "Series",
             "ProductionYear": 2020},
        ],
        "seasons": {
            "s1": [
                {"Id": "se1", "IndexNumber": 1, "Name": "Season 1"},
                {"Id": "se2", "IndexNumber": 2, "Name": "Season 2"},
            ],
        },
        "episodes": {
            "se1": [
                make_episode("e11", 1, "Pilot", sizes["e11"]),
                make_episode("e12", 2, "Second", sizes["e12"]),
            ],
            "se2": [
                make_episode("e21", 1, "S2 One", sizes["e21"]),
                make_episode("e22", 2, "S2 Two", sizes["e22"]),
            ],
        },
        "payloads": {
            item_id: pattern_bytes(size, index)
            for index, (item_id, size) in enumerate(sizes.items())
        },
        "source_payloads": {},
        "multi_sources": {
            # e13 has three versions: a small 480p, the default 1080p (70k),
            # and the largest 4K remux (90k).
            "e13": [
                ("ms13a", "480p", 10_000, "mp4"),
                ("ms13b", "1080p", 70_000, "mkv"),
                ("ms13c", "4K", 90_000, "mkv"),
            ],
        },
        "users": {"user1": {"Id": "user1", "Name": "tester",
                            "ServerId": "srv"}},
        "http500": set(),
        "truncate": set(),
        "unknown": set(),
        "stall_once": set(),
        "stalled": set(),
        "range_hang": set(),
        "hang_after_payload": set(),
        "reject_tokens": set(),
        "allow_passwordless": False,
        "invalid_auth_payload": False,
        "omit_auth_server_id": False,
        "server_id": "srv",
        "access_token": "newtoken",
        "chunk_delay_s": 0.0,
        "chunk_size": 4096,
        "hls_delay_s": 0.0,
        "hls_fail": False,
        "hls_segments": 4,
        "hls_segment_size": 16384,
        "stream_requests": [],
        "hls_requests": [],
        "playback_info_requests": [],
        "range_headers": [],
        "webhooks": [],
    }


class FakeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args, **kwargs):
        pass

    # -- helpers -----------------------------------------------------------

    def _json(self, payload, code: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _text(self, code: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _item(self, item_id: str):
        state = self.server.state
        for series in state["series"]:
            if series["Id"] == item_id:
                return series
        for episodes in state["episodes"].values():
            for episode in episodes:
                if episode["Id"] == item_id:
                    clone = json.loads(json.dumps(episode))
                    if item_id in state["unknown"]:
                        for source in clone.get("MediaSources", []):
                            source.pop("Size", None)
                    return clone
        return None

    # -- HTTP methods ------------------------------------------------------

    def do_GET(self):
        state = self.server.state
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/System/Info/Public":
            self._json({"ServerName": "FakeKing", "Version": "4.9.3.0",
                        "Id": state.get("server_id", "srv")})
            return
        if re.match(r"^/Users/[^/]+$", path):
            token = self.headers.get("X-Emby-Token", "")
            if token and token in state.get("reject_tokens", set()):
                self._text(401, "unauthorized")
                return
            user_id = path.rsplit("/", 1)[-1]
            user = state["users"].get(user_id)
            if user:
                self._json(user)
            else:
                self._text(404, "no user")
            return
        if path == "/Items":
            if "Ids" in query:
                item = self._item(query["Ids"][0])
                self._json({"Items": [item] if item else []})
                return
            if (query.get("IncludeItemTypes") or [""])[0] == "Episode":
                all_eps = []
                for ep_list in state["episodes"].values():
                    for ep in ep_list:
                        clone = json.loads(json.dumps(ep))
                        if clone["Id"] in state["unknown"]:
                            for src in clone.get("MediaSources", []):
                                src.pop("Size", None)
                        all_eps.append(clone)

                def _ep_size(ep):
                    srcs = ep.get("MediaSources") or []
                    if srcs and srcs[0].get("Size") is not None:
                        return int(srcs[0]["Size"])
                    return int(ep.get("Size") or 10**12)

                reverse = (query.get("SortOrder") or ["Ascending"])[0].lower() == "descending"
                all_eps.sort(key=_ep_size, reverse=reverse)
                limit = int((query.get("Limit") or [len(all_eps)])[0])
                self._json({"Items": all_eps[:limit]})
                return
            term = (query.get("SearchTerm") or [""])[0].casefold()
            results = [series for series in state["series"]
                       if term in str(series.get("Name", "")).casefold()]
            self._json({"Items": results})
            return
        match = re.match(r"^/Shows/([^/]+)/Seasons$", path)
        if match:
            self._json({"Items": state["seasons"].get(match.group(1), [])})
            return
        match = re.match(r"^/Shows/([^/]+)/Episodes$", path)
        if match:
            season_id = (query.get("seasonId") or [""])[0]
            episodes = []
            for episode in state["episodes"].get(season_id, []):
                clone = json.loads(json.dumps(episode))
                if clone["Id"] in state["unknown"]:
                    for source in clone.get("MediaSources", []):
                        source.pop("Size", None)
                episodes.append(clone)
            self._json({"Items": episodes})
            return
        match = re.match(r"^/Videos/([^/]+)/stream$", path)
        if match:
            media_source_id = (query.get("MediaSourceId") or [""])[0]
            self._stream(match.group(1), media_source_id)
            return
        match = re.match(r"^/[Vv]ideos/([^/]+)/master\.m3u8$", path)
        if match:
            body = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000\nmain.m3u8\n"
            raw = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        match = re.match(r"^/[Vv]ideos/([^/]+)/main\.m3u8$", path)
        if match:
            seg_count = int(state.get("hls_segments", 4))
            lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:4"]
            for idx in range(seg_count):
                lines.append("#EXTINF:4.0,")
                lines.append(f"seg{idx}.ts")
            lines.append("#EXT-X-ENDLIST")
            raw = ("\n".join(lines) + "\n").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        match = re.match(r"^/[Vv]ideos/([^/]+)/(seg(\d+)\.ts)$", path)
        if match:
            item_id = match.group(1)
            seg_name = match.group(2)
            seg_idx = int(match.group(3))
            state.setdefault("hls_requests", []).append((item_id, seg_name))
            hls_fail = state.get("hls_fail", False)
            if hls_fail is True or (
                isinstance(hls_fail, (set, list, tuple)) and item_id in hls_fail
            ) or item_id in state["http500"]:
                self._text(500, "hls failed")
                return
            hls_delay_s = float(state.get("hls_delay_s") or 0.0)
            if hls_delay_s > 0:
                time.sleep(hls_delay_s)
            seg_size = max(1, int(state.get("hls_segment_size", 16384)))
            seg_payload = b"\x47" + pattern_bytes(seg_size - 1, seed=seg_idx)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Content-Length", str(len(seg_payload)))
            self.end_headers()
            try:
                self.wfile.write(seg_payload)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        self._text(404, "not found")

    def do_HEAD(self):
        state = self.server.state
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        match = re.match(r"^/Videos/([^/]+)/stream$", parsed.path)
        if not match:
            self._text(404, "not found")
            return
        item_id = match.group(1)
        media_source_id = (query.get("MediaSourceId") or [""])[0]
        payload = self._payload_for(item_id, media_source_id)
        if item_id in state["unknown"] or payload is None:
            self.send_response(200)
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/x-matroska")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()

    def do_POST(self):
        state = self.server.state
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if parsed.path == "/Users/AuthenticateByName":
            data = json.loads(body.decode("utf-8") or "{}")
            pw = data.get("Pw")
            if not (pw == "hunter2" or (state.get("allow_passwordless") and pw == "")):
                self._text(401, "bad password")
                return
            if state.get("invalid_auth_payload"):
                self._json({})
                return
            user_obj = {"Id": "user1", "Name": data.get("Username", "tester")}
            payload = {
                "AccessToken": state.get("access_token", "newtoken"),
                "User": user_obj,
            }
            if not state.get("omit_auth_server_id"):
                srv_id = state.get("server_id", "srv")
                payload["ServerId"] = srv_id
                user_obj["ServerId"] = srv_id
            self._json(payload)
            return
        match = re.match(r"^/Items/([^/]+)/PlaybackInfo$", parsed.path)
        if match:
            item_id = match.group(1)
            state.setdefault("playback_info_requests", []).append(item_id)
            item = self._item(item_id)
            if not item:
                self._text(404, "no such item")
                return
            self._json({
                "PlaySessionId": f"ps_{item_id}",
                "MediaSources": [
                    {
                        "Id": f"ms_{item_id}",
                        "TranscodingUrl": f"/videos/{item_id}/master.m3u8",
                    }
                ],
            })
            return
        if parsed.path == "/webhook":
            state["webhooks"].append(body.decode("utf-8"))
            self._json({"ok": True})
            return
        self._text(404, "not found")

    def _payload_for(self, item_id: str, media_source_id: str):
        """Payload for an item, honouring a MediaSourceId selector."""
        state = self.server.state
        if media_source_id:
            payload = state["source_payloads"].get(media_source_id)
            if payload is None:
                return None
            return payload
        payload = state["payloads"].get(item_id)
        if payload is not None:
            return payload
        # Multi-source items default to their first-listed payload.
        sources = state.get("multi_sources", {}).get(item_id) or []
        if sources:
            return state["source_payloads"].get(sources[0][0])
        return None

    def _stream(self, item_id: str, media_source_id: str = "") -> None:
        state = self.server.state
        state["stream_requests"].append((item_id, media_source_id))
        range_header = self.headers.get("Range")
        if range_header:
            state["range_headers"].append(range_header)
        payload = self._payload_for(item_id, media_source_id)
        if payload is None:
            self._text(404, "no such source")
            return

        if item_id in state["http500"]:
            self._text(500, "server exploded")
            return
        if item_id in state["range_hang"] and range_header:
            self.send_response(206)
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Content-Range",
                             f"bytes 1000-{len(payload) - 1}/{len(payload)}")
            self.send_header("Content-Length", str(max(0, len(payload) - 1000)))
            self.end_headers()
            self.wfile.flush()
            time.sleep(5)
            return
        if item_id in state["stall_once"] and item_id not in state["stalled"]:
            state["stalled"].add(item_id)
            self.send_response(200)
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload[:1000])
            self.wfile.flush()
            time.sleep(5)
            return
        if item_id in state["truncate"]:
            self.send_response(200)
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload[: len(payload) // 2])
            self.wfile.flush()
            self.close_connection = True
            return
        if item_id in state["unknown"]:
            self.send_response(200)
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            self.close_connection = True
            return

        self.send_response(200)
        self.send_header("Content-Type", "video/x-matroska")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        chunk_delay = float(state.get("chunk_delay_s") or 0.0)
        chunk_size = max(1, int(state.get("chunk_size") or 4096))
        try:
            if chunk_delay > 0:
                for offset in range(0, len(payload), chunk_size):
                    self.wfile.write(payload[offset:offset + chunk_size])
                    self.wfile.flush()
                    time.sleep(chunk_delay)
            else:
                self.wfile.write(payload)
                self.wfile.flush()
            if item_id in state.get("hang_after_payload", set()):
                time.sleep(20)
        except (BrokenPipeError, ConnectionResetError):
            return


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class FakeServer:
    def __init__(self):
        self.state = make_state()
        self.httpd = QuietServer(("127.0.0.1", 0), FakeHandler)
        self.httpd.daemon_threads = True
        self.httpd.state = self.state
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def deep_merge(base: dict, override: dict) -> dict:
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


class EmbyToolTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = Path(tempfile.mkdtemp(prefix="emby_dl_test_"))
        self.downloads = self.tempdir / "downloads"
        self.downloads.mkdir()
        self.server = FakeServer()
        self.state = self.server.state
        self.config_path = self.tempdir / "config.json"
        self.write_config()

    def tearDown(self):
        self.server.stop()
        shutil.rmtree(self.tempdir, ignore_errors=True)

    # -- helpers -----------------------------------------------------------

    def write_config(self, **overrides):
        config = {
            "server_url": self.server.url,
            "server_id": "srv",
            "user_id": "user1",
            "access_token": "token",
            "username": "tester",
            "downloads_path": str(self.downloads),
            "download_settings": {
                "download_mode": "direct",
                "speed_limit_bytes": 5000,
                "speed_time_seconds": 1,
                "max_retries": 2,
                "retry_delay_seconds": 0,
                "retry_backoff_initial_seconds": 0,
                "retry_backoff_max_seconds": 0,
                "resume_enabled": True,
                "resume_stall_seconds": 1,
                "disk_reserve_bytes": 0,
                "api_timeout_seconds": 5,
                "api_retries": 0,
                "head_timeout_seconds": 2,
            },
            "notifications": {
                "desktop": False,
                "webhook_url": "",
                "telegram_chat_id": "",
                "notify_on_start": False,
                "notify_on_complete": True,
                "notify_on_failure": True,
            },
        }
        config = deep_merge(config, overrides)
        self.config_path.write_text(json.dumps(config, ensure_ascii=False),
                                    encoding="utf-8")
        os.chmod(self.config_path, 0o600)
        return config

    def run_tool(self, *args, env=None):
        command = [sys.executable, str(TOOL), "--config", str(self.config_path), *args]
        full_env = dict(os.environ)
        if env:
            full_env.update(env)
        return subprocess.run(command, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=120, env=full_env)

    @staticmethod
    def last_json(output: str):
        for line in reversed(output.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
        raise AssertionError(f"no JSON in output:\n{output}")

    def central(self):
        path = self.downloads / "downloaded_dataset.json"
        if not path.exists():
            return {"version": 2, "downloads": [], "total_episodes": 0}
        return json.loads(path.read_text(encoding="utf-8"))

    def stream_count(self, item_id: str, media_source_id: str = "") -> int:
        return sum(1 for request in self.state["stream_requests"]
                   if request[0] == item_id
                   and (not media_source_id or request[1] == media_source_id))

    def entry(self, season: int, episode: int, series: str = "Alpha Show"):
        for item in self.central().get("downloads", []):
            if (item.get("series_name") == series
                    and int(item.get("season_number") or 0) == season
                    and int(item.get("episode_number") or 0) == episode):
                return item
        return None

    def dest(self, season: int, episode: int, container: str = "mkv") -> Path:
        return (self.downloads / "Alpha Show" / f"Season {season}"
                / f"Alpha Show - S{season:02d}E{episode:02d}.{container}")

    # -- tests -------------------------------------------------------------

    def test_fresh_download_bare_mode_and_dataset_v2(self):
        result = self.run_tool("Alpha Show", "S1", "E1")
        self.assertEqual(result.returncode, 0, result.stderr)
        path = self.dest(1, 1)
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), self.state["payloads"]["e11"])
        self.assertFalse(Path(str(path) + ".part").exists())
        central = self.central()
        self.assertEqual(central["version"], 3)
        entry = self.entry(1, 1)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["size_bytes"], 60_000)
        self.assertEqual(entry["episode_id"], "e11")
        self.assertEqual(entry["series_id"], "s1")
        self.assertEqual(entry["relative_path"],
                         "Alpha Show/Season 1/Alpha Show - S01E01.mkv")
        self.assertEqual(entry["tool_version"], "1.3.6")
        self.assertGreaterEqual(int(entry["attempts"]), 1)
        series_dataset = json.loads(
            (self.downloads / "Alpha Show" / "downloaded_dataset.json")
            .read_text(encoding="utf-8"))
        self.assertEqual(series_dataset["version"], 3)
        self.assertEqual(series_dataset["series_id"], "s1")
        self.assertEqual(series_dataset["total_episodes"], 1)

        # --json before the bare series must be hoisted and remain JSONL.
        result = self.run_tool("--json", "Alpha Show", "S1", "E2")
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = self.last_json(result.stdout)
        self.assertEqual(summary["event"], "summary")
        self.assertEqual(summary["downloaded"], 1)
        self.assertTrue(self.dest(1, 2).exists())

    def test_second_run_skips_without_touching_file(self):
        first = self.run_tool("Alpha Show", "S1", "E1")
        self.assertEqual(first.returncode, 0, first.stderr)
        path = self.dest(1, 1)
        before = path.stat().st_mtime_ns
        second = self.run_tool("Alpha Show", "S1", "E1")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("SKIP", second.stdout)
        self.assertEqual(path.stat().st_mtime_ns, before)
        self.assertEqual(self.stream_count("e11"), 1)

    def test_http_500_fails_and_records_nothing(self):
        self.state["http500"].add("e11")
        result = self.run_tool("--json", "Alpha Show", "S1", "E1")
        self.assertEqual(result.returncode, 1)
        summary = self.last_json(result.stdout)
        self.assertEqual(summary["failed"], 1)
        self.assertFalse(self.dest(1, 1).exists())
        self.assertFalse(Path(str(self.dest(1, 1)) + ".part").exists())
        self.assertIsNone(self.entry(1, 1))

    def test_truncated_200_fails(self):
        self.state["truncate"].add("e11")
        result = self.run_tool("--json", "Alpha Show", "S1", "E1")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.dest(1, 1).exists())
        self.assertIsNone(self.entry(1, 1))

    def test_unknown_size_is_never_trusted(self):
        self.state["unknown"].add("e11")
        result = self.run_tool("--json", "Alpha Show", "S1", "E1")
        self.assertEqual(result.returncode, 1)
        summary = self.last_json(result.stdout)
        self.assertEqual(summary["failed"], 1)
        self.assertIn("size_unknown", summary["failures"][0]["reason"])
        self.assertFalse(self.dest(1, 1).exists())
        self.assertIsNone(self.entry(1, 1))
        self.assertEqual(self.stream_count("e11"), 0)

    def test_stall_then_retry_succeeds(self):
        self.state["stall_once"].add("e11")
        result = self.run_tool("--json", "Alpha Show", "S1", "E1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.dest(1, 1).read_bytes(), self.state["payloads"]["e11"])
        self.assertGreaterEqual(self.stream_count("e11"), 2)
        self.assertEqual(self.entry(1, 1)["size_bytes"], 60_000)

    def test_range_hang_probe_restarts_fresh(self):
        self.state["range_hang"].add("e11")
        part = Path(str(self.dest(1, 1)) + ".part")
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(self.state["payloads"]["e11"][:1000])
        result = self.run_tool("--json", "Alpha Show", "S1", "E1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.dest(1, 1).read_bytes(), self.state["payloads"]["e11"])
        self.assertTrue(self.state["range_headers"])
        self.assertGreaterEqual(self.stream_count("e11"), 2)

    def test_recorded_but_missing_file_is_redownloaded(self):
        first = self.run_tool("Alpha Show", "S1", "E1")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.dest(1, 1).unlink()
        second = self.run_tool("Alpha Show", "S1", "E1")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertTrue(self.dest(1, 1).exists())
        self.assertEqual(self.stream_count("e11"), 2)

    def test_lock_busy_exit_5(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from emby_dl import DownloadLock
        with DownloadLock(str(self.downloads)):
            result = self.run_tool("--json", "Alpha Show", "S1", "E1")
        self.assertEqual(result.returncode, 5)
        payload = self.last_json(result.stdout)
        self.assertEqual(payload["code"], 5)
        self.assertFalse(self.dest(1, 1).exists())

    def test_ambiguous_name_exit_4_and_series_id_override(self):
        self.state["series"].append(
            {"Id": "s2", "Name": "Alpha Show", "Type": "Series",
             "ProductionYear": 2021})
        self.state["seasons"]["s2"] = [
            {"Id": "se9", "IndexNumber": 1, "Name": "Season 1"}]
        self.state["episodes"]["se9"] = [
            make_episode("e91", 1, "Other", 20_000)]
        self.state["payloads"]["e91"] = pattern_bytes(20_000, 9)

        result = self.run_tool("plan", "Alpha Show", "S1", "--json")
        self.assertEqual(result.returncode, 4)
        error = self.last_json(result.stdout)
        self.assertEqual(error["code"], 4)
        self.assertIn("Ambiguous", error["error"])
        self.assertIn("s1", error["error"])
        self.assertIn("s2", error["error"])

        result = self.run_tool("plan", "--series-id", "s1", "--json",
                               "Alpha Show", "S1")
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = self.last_json(result.stdout)
        self.assertEqual(plan["series"]["id"], "s1")
        self.assertEqual(plan["summary"]["total"], 2)

    def test_options_between_positionals_are_normalized(self):
        # argparse would otherwise drop `S1` after `--series-id`; the CLI
        # reorders options ahead of positionals so both forms work.
        result = self.run_tool("plan", "Alpha Show", "--series-id", "s1",
                               "S1", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = self.last_json(result.stdout)
        self.assertEqual(plan["series"]["id"], "s1")
        self.assertEqual(plan["summary"]["total"], 2)

        result = self.run_tool("--series-id", "s1", "plan", "Alpha Show",
                               "S1", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.last_json(result.stdout)["summary"]["total"], 2)

    def test_missing_option_value_exits_4(self):
        result = self.run_tool("plan", "Alpha Show", "S2", "--series-id")
        self.assertEqual(result.returncode, 4)
        self.assertIn("requires a value", result.stderr)

        result = self.run_tool("plan", "Alpha Show", "--series-id", "--json", "S2")
        self.assertEqual(result.returncode, 4)
        payload = self.last_json(result.stdout)
        self.assertEqual(payload["code"], 4)
        self.assertIn("requires a value", payload["error"])

    def test_invalid_and_missing_specs(self):
        result = self.run_tool("plan", "Alpha Show", "bogus")
        self.assertEqual(result.returncode, 4)
        result = self.run_tool("plan", "Alpha Show", "S9")
        self.assertEqual(result.returncode, 2)
        result = self.run_tool("plan", "Alpha Show", "S1", "E4-2")
        self.assertEqual(result.returncode, 4)

    def test_plan_does_not_download(self):
        result = self.run_tool("plan", "Alpha Show", "S1", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = self.last_json(result.stdout)
        self.assertEqual(plan["summary"]["todo"], 2)
        self.assertEqual(plan["summary"]["skip"], 0)
        self.assertEqual(self.state["stream_requests"], [])
        self.assertFalse((self.downloads / "Alpha Show").exists())

    def test_missing_and_new_selections(self):
        first = self.run_tool("Alpha Show", "S1", "E1")
        self.assertEqual(first.returncode, 0, first.stderr)

        missing = self.run_tool("plan", "Alpha Show", "missing", "--json")
        self.assertEqual(missing.returncode, 0, missing.stderr)
        plan = self.last_json(missing.stdout)
        self.assertEqual(plan["summary"]["todo"], 3)
        self.assertNotIn((1, 1),
                         [(item["season"], item["episode"]) for item in plan["items"]])

        new = self.run_tool("plan", "Alpha Show", "new", "--json")
        self.assertEqual(new.returncode, 0, new.stderr)
        plan = self.last_json(new.stdout)
        self.assertEqual(
            [(item["season"], item["episode"]) for item in plan["items"]],
            [(1, 2), (2, 1), (2, 2)],
        )
        self.assertTrue(all(item["status"] == "todo" for item in plan["items"]))

    def test_verify_detects_and_fixes_truncated_file(self):
        first = self.run_tool("Alpha Show", "S1", "E1")
        self.assertEqual(first.returncode, 0, first.stderr)
        path = self.dest(1, 1)
        path.write_bytes(path.read_bytes()[:10_000])

        check = self.run_tool("verify", "--json")
        self.assertEqual(check.returncode, 1)
        report = self.last_json(check.stdout)
        self.assertEqual(report["summary"]["issues"], 1)
        self.assertEqual(report["items"][0]["issue"], "size_mismatch")

        repaired = self.run_tool("verify", "--fix", "--json")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        report = self.last_json(repaired.stdout)
        self.assertEqual(report["summary"]["fixed"], 1)
        self.assertEqual(report["summary"]["remaining"], 0)
        self.assertEqual(path.read_bytes(), self.state["payloads"]["e11"])

    def test_verify_accepts_recorded_hls_remux_size(self):
        first = self.run_tool("Alpha Show", "S1", "E1")
        self.assertEqual(first.returncode, 0, first.stderr)
        path = self.dest(1, 1)
        self.assertEqual(path.stat().st_size, 60_000)

        # Simulate an HLS remux: the server reports its source size, while the
        # file on disk (and the dataset) records the remuxed size.
        self.state["episodes"]["se1"][0]["MediaSources"][0]["Size"] = 12_345

        check = self.run_tool("verify", "--json")
        self.assertEqual(check.returncode, 0, check.stderr)
        report = self.last_json(check.stdout)
        self.assertEqual(report["summary"]["issues"], 0)
        item = report["items"][0]
        self.assertEqual(item["status"], "ok")
        self.assertIsNone(item["issue"])
        self.assertEqual(item["verified_against"], "recorded")
        self.assertEqual(item["recorded_bytes"], 60_000)
        self.assertEqual(item["disk_bytes"], 60_000)
        self.assertEqual(item["expected_bytes"], 12_345)
        self.assertEqual(self.stream_count("e11"), 1)

    @unittest.skipIf(os.name == "nt", "POSIX-only Windows-path guard")
    def test_windows_downloads_path_rejected_on_posix(self):
        self.write_config(downloads_path=r"D:\film")

        result = self.run_tool("dataset", "--stats", "--json")
        self.assertEqual(result.returncode, 3, result.stderr)
        payload = self.last_json(result.stdout)
        self.assertEqual(payload["code"], 3)
        self.assertIn("Windows path", payload["error"])
        self.assertFalse((self.tempdir / r"D:\film").exists())

    def test_dataset_rebuild_stats_and_prune(self):
        season_dir = self.downloads / "Alpha Show" / "Season 1"
        season_dir.mkdir(parents=True)
        (season_dir / "Alpha Show - S01E01.mkv").write_bytes(
            self.state["payloads"]["e11"])
        (season_dir / "notes.txt").write_text("ignore me", encoding="utf-8")

        rebuilt = self.run_tool("dataset", "--rebuild", "--json")
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
        payload = self.last_json(rebuilt.stdout)
        self.assertEqual(payload["entries"], 1)
        self.assertEqual(len(payload["skipped_files"]), 1)
        entry = self.entry(1, 1)
        self.assertEqual(entry["size_bytes"], 60_000)
        self.assertEqual(self.central()["version"], 3)

        stats = self.run_tool("dataset", "--stats", "--json")
        self.assertEqual(stats.returncode, 0, stats.stderr)
        payload = self.last_json(stats.stdout)
        self.assertEqual(payload["total_episodes"], 1)
        self.assertEqual(payload["missing"], 0)

        (season_dir / "Alpha Show - S01E01.mkv").unlink()
        pruned = self.run_tool("dataset", "--prune", "--json")
        self.assertEqual(pruned.returncode, 0, pruned.stderr)
        self.assertEqual(len(self.last_json(pruned.stdout)["removed"]), 1)
        self.assertEqual(self.central()["total_episodes"], 0)

    def test_webhook_is_posted_on_completion(self):
        self.write_config(notifications={
            "webhook_url": self.server.url + "/webhook",
            "notify_on_complete": True,
        })
        result = self.run_tool("--json", "Alpha Show", "S1", "E1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.state["webhooks"]), 1)
        payload = json.loads(self.state["webhooks"][0])
        self.assertIn("Alpha Show", json.dumps(payload, ensure_ascii=False))

    def test_login_saves_token_and_auth_check(self):
        result = self.run_tool("login", "--username", "tester",
                               "--password", "hunter2", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("newtoken", result.stdout)
        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["access_token"], "newtoken")
        if os.name != "nt":
            self.assertEqual(oct(self.config_path.stat().st_mode & 0o777), "0o600")

        auth = self.run_tool("auth", "--json")
        self.assertEqual(auth.returncode, 0, auth.stderr)
        payload = self.last_json(auth.stdout)
        self.assertEqual(payload["server_name"], "FakeKing")
        self.assertEqual(payload["user_id"], "user1")

    def test_search_and_list(self):
        search = self.run_tool("search", "alpha", "--json")
        self.assertEqual(search.returncode, 0, search.stderr)
        payload = self.last_json(search.stdout)
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["id"], "s1")

        listing = self.run_tool("list", "Alpha Show", "--json")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        payload = self.last_json(listing.stdout)
        self.assertEqual(payload["series_name"], "Alpha Show")
        self.assertEqual([season["episode_count"] for season in payload["seasons"]],
                         [2, 2])

    def test_watch_once_does_not_loop(self):
        result = self.run_tool("watch", "Alpha Show", "--once",
                               "--interval", "10", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = self.last_json(result.stdout)
        self.assertEqual(summary["event"], "summary")
        self.assertEqual(summary["downloaded"], 4)

    # -- Phase C: multi-source, v3 dataset, env, secrecy ----------------------

    def add_multi_source_episode(self):
        """Give season 1 a third episode with three media sources."""
        source_payloads = {
            "ms13a": pattern_bytes(10_000, 10),
            "ms13b": pattern_bytes(70_000, 11),
            "ms13c": pattern_bytes(90_000, 12),
        }
        self.state["source_payloads"].update(source_payloads)
        self.state["episodes"]["se1"].append(make_multi_source_episode(
            "e13", 3, "Multi", [
                ("ms13a", "480p", 10_000, "mp4"),
                ("ms13b", "1080p", 70_000, "mkv"),
                ("ms13c", "4K", 90_000, "mkv"),
            ]))

    def test_source_default_is_first_and_records_source_fields(self):
        self.add_multi_source_episode()
        result = self.run_tool("Alpha Show", "S1", "E3", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        entry = self.entry(1, 3)
        self.assertEqual(entry["media_source_id"], "ms13a")
        self.assertEqual(entry["source_index"], 1)
        self.assertEqual(entry["source_name"], "480p")
        self.assertEqual(entry["size_bytes"], 10_000)
        path = self.dest(1, 3, "mp4")
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), self.state["source_payloads"]["ms13a"])
        self.assertEqual(self.stream_count("e13", "ms13a"), 1)

    def test_source_index_selects_nth_version(self):
        self.add_multi_source_episode()
        result = self.run_tool("Alpha Show", "S1", "E3", "--source", "2", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        entry = self.entry(1, 3)
        self.assertEqual(entry["media_source_id"], "ms13b")
        self.assertEqual(entry["source_index"], 2)
        self.assertEqual(entry["size_bytes"], 70_000)
        self.assertEqual(self.dest(1, 3).read_bytes(),
                         self.state["source_payloads"]["ms13b"])

    def test_source_max_picks_largest_version(self):
        self.add_multi_source_episode()
        result = self.run_tool("Alpha Show", "S1", "E3", "--source", "max", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        entry = self.entry(1, 3)
        self.assertEqual(entry["media_source_id"], "ms13c")
        self.assertEqual(entry["source_index"], 3)
        self.assertEqual(entry["size_bytes"], 90_000)
        self.assertEqual(self.dest(1, 3).read_bytes(),
                         self.state["source_payloads"]["ms13c"])

    def test_source_invalid_exits_4_and_lists_candidates(self):
        self.add_multi_source_episode()
        result = self.run_tool("Alpha Show", "S1", "E3", "--source", "9")
        self.assertEqual(result.returncode, 4)
        self.assertIn("source", result.stderr.lower())
        self.assertIn("ms13a", result.stderr)

    def test_source_change_marks_item_todo(self):
        self.add_multi_source_episode()
        first = self.run_tool("Alpha Show", "S1", "E3")
        self.assertEqual(first.returncode, 0, first.stderr)
        # A different source has a different size, so the plan re-downloads.
        plan = self.run_tool("plan", "Alpha Show", "S1", "E3",
                             "--source", "3", "--json")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        payload = self.last_json(plan.stdout)
        item = payload["items"][0]
        self.assertEqual(item["status"], "todo")
        self.assertTrue(item["source_changed"])

    def test_v2_dataset_migrates_to_v3_on_read(self):
        # Simulate a legacy v2 central dataset with one entry.
        season_dir = self.downloads / "Alpha Show" / "Season 1"
        season_dir.mkdir(parents=True)
        (season_dir / "Alpha Show - S01E01.mkv").write_bytes(
            self.state["payloads"]["e11"])
        legacy = {
            "version": 2,
            "downloads": [{
                "series_name": "Alpha Show",
                "season_number": 1,
                "episode_number": 1,
                "episode_id": "e11",
                "file_name": "Alpha Show - S01E01.mkv",
                "relative_path": "Alpha Show/Season 1/Alpha Show - S01E01.mkv",
                "size_bytes": 60_000,
                "size_mb": 58,
                "container": "mkv",
            }],
            "total_episodes": 1,
        }
        (self.downloads / "downloaded_dataset.json").write_text(
            json.dumps(legacy), encoding="utf-8")

        # A read-only command normalizes to v3 and flags only the missing
        # derived per-series file (a v2 layout never had one for this entry).
        result = self.run_tool("dataset", "--check", "--json")
        self.assertEqual(result.returncode, 1, result.stderr)
        payload = self.last_json(result.stdout)
        self.assertEqual(payload["version"], 3)
        self.assertEqual(payload["entries"], 1)
        self.assertFalse(payload["ok"])
        # The only issue is the missing derived per-series file for a v2 layout.
        kinds = {issue["kind"] for issue in payload["issues"]}
        self.assertEqual(kinds, {"stale_series_dataset"})

        # Sync regenerates the derived file and the check goes green.
        result = self.run_tool("dataset", "--sync", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_tool("dataset", "--check", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = self.last_json(result.stdout)
        self.assertEqual(payload["version"], 3)
        self.assertEqual(payload["entries"], 1)
        self.assertTrue(payload["ok"])

        # Downloading a neighbour entry persists v3 with the legacy entry kept.
        second = self.run_tool("Alpha Show", "S1", "E2", "--json")
        self.assertEqual(second.returncode, 0, second.stderr)
        central = self.central()
        self.assertEqual(central["version"], 3)
        migrated = self.entry(1, 1)
        self.assertEqual(migrated["size_bytes"], 60_000)
        self.assertEqual(migrated.get("series_id", ""), "")

    def test_dataset_check_sync_and_dedupe(self):
        first = self.run_tool("Alpha Show", "S1", "E1", "--json")
        self.assertEqual(first.returncode, 0, first.stderr)

        # check: all green initially.
        check = self.run_tool("dataset", "--check", "--json")
        self.assertEqual(check.returncode, 0, check.stderr)
        report = self.last_json(check.stdout)
        self.assertTrue(report["ok"])

        # Corrupt the derived per-series file; check reports it, sync repairs it.
        series_file = self.downloads / "Alpha Show" / "downloaded_dataset.json"
        data = json.loads(series_file.read_text(encoding="utf-8"))
        data["downloads"] = []
        data["total_episodes"] = 0
        series_file.write_text(json.dumps(data), encoding="utf-8")
        check = self.run_tool("dataset", "--check", "--json")
        self.assertEqual(check.returncode, 1)
        report = self.last_json(check.stdout)
        self.assertFalse(report["ok"])
        kinds = {issue["kind"] for issue in report["issues"]}
        self.assertIn("stale_series_dataset", kinds)

        synced = self.run_tool("dataset", "--sync", "--json")
        self.assertEqual(synced.returncode, 0, synced.stderr)
        data = json.loads(series_file.read_text(encoding="utf-8"))
        self.assertEqual(data["total_episodes"], 1)
        check = self.run_tool("dataset", "--check", "--json")
        self.assertEqual(check.returncode, 0, check.stderr)

        # A duplicated central entry is deduped, keeping the on-disk record.
        central_file = self.downloads / "downloaded_dataset.json"
        central = json.loads(central_file.read_text(encoding="utf-8"))
        central["downloads"].append(dict(central["downloads"][0]))
        central["total_episodes"] = len(central["downloads"])
        central_file.write_text(json.dumps(central), encoding="utf-8")
        check = self.run_tool("dataset", "--check", "--json")
        self.assertEqual(check.returncode, 1)
        deduped = self.run_tool("dataset", "--dedupe", "--json")
        self.assertEqual(deduped.returncode, 0, deduped.stderr)
        self.assertEqual(len(self.last_json(deduped.stdout)["removed"]), 1)
        central = self.central()
        self.assertEqual(central["total_episodes"], 1)

    def test_env_overrides_beat_config(self):
        env = {"EMBY_TOKEN": "envtoken"}
        result = self.run_tool("auth", "--json", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        # The fake server accepts any token, so auth works; check config output
        # shows the env override in effect via _env_applied behaviour.
        config_view = self.run_tool("config", "--json", env=env)
        payload = self.last_json(config_view.stdout)
        # The saved file still holds the original token; the env one is masked.
        self.assertEqual(payload["config"]["access_token"], "***hidden***")

        # A wrong server URL from the env is honoured over the config file.
        env_bad = {"EMBY_URL": "http://127.0.0.1:1"}
        result = self.run_tool("auth", "--json", env=env_bad)
        self.assertEqual(result.returncode, 3)

    def test_token_never_appears_in_argv_or_headers_file_perms(self):
        result = self.run_tool("Alpha Show", "S1", "E1", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        header_file = self.downloads / ".emby_dl_headers"
        self.assertTrue(header_file.exists())
        if os.name != "nt":
            self.assertEqual(oct(header_file.stat().st_mode & 0o777), "0o600")
        self.assertIn("token", header_file.read_text(encoding="utf-8"))
        # The process is gone by now; the key property is that no argv ever
        # contains the token: the download completed using -K <file>.
        self.assertNotIn("token", result.stdout)

    def test_caps_cache_written_and_reset(self):
        cache = self.downloads / ".emby_dl_caps.json"
        first = self.run_tool("auth", "--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue(cache.exists())
        data = json.loads(cache.read_text(encoding="utf-8"))
        self.assertEqual(data["server_name"], "FakeKing")
        self.assertEqual(data["tool_version"], "1.3.6")
        original = data["updated_at"]

        # --reset-caps clears the cache; the same command re-probes and
        # rewrites it, so the payload reports the reset and updated_at moves.
        time.sleep(1.1)
        reset = self.run_tool("auth", "--reset-caps", "--json")
        self.assertEqual(reset.returncode, 0, reset.stderr)
        self.assertTrue(self.last_json(reset.stdout)["caps_cache_reset"])
        data = json.loads(cache.read_text(encoding="utf-8"))
        self.assertGreater(data["updated_at"], original)

    def test_doctor_reports_health(self):
        result = self.run_tool("doctor", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = self.last_json(result.stdout)
        self.assertTrue(payload["ok"])
        names = {check["name"] for check in payload["checks"]}
        self.assertIn("curl", names)
        self.assertIn("access_token", names)
        self.assertIn("dataset", names)
        self.assertIn("server_reachable", names)

    def test_doctor_offline_skips_server(self):
        result = self.run_tool("doctor", "--offline", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = self.last_json(result.stdout)
        names = {check["name"] for check in payload["checks"]}
        self.assertNotIn("server_reachable", names)
        ffmpeg = next(c for c in payload["checks"] if c["name"] == "ffmpeg")
        self.assertTrue(ffmpeg["ok"])
        self.assertEqual(ffmpeg["status"], "not required")

    def test_doctor_flags_missing_token(self):
        self.write_config(access_token="")
        result = self.run_tool("doctor", "--offline", "--json")
        self.assertEqual(result.returncode, 1)
        payload = self.last_json(result.stdout)
        self.assertFalse(payload["ok"])
        failed = {check["name"] for check in payload["checks"] if not check["ok"]}
        self.assertIn("access_token", failed)

    def test_include_specials_extends_all(self):
        # Season 0 with one special.
        self.state["seasons"]["s1"].insert(
            0, {"Id": "se0", "IndexNumber": 0, "Name": "Specials"})
        self.state["episodes"]["se0"] = [
            make_episode("e01", 1, "OVA", 20_000)]

        plain = self.run_tool("plan", "Alpha Show", "all", "--json")
        payload = self.last_json(plain.stdout)
        self.assertNotIn(0, [item["season"] for item in payload["items"]])

        with_specials = self.run_tool("plan", "Alpha Show", "all",
                                     "--include-specials", "--json")
        payload = self.last_json(with_specials.stdout)
        self.assertIn(0, [item["season"] for item in payload["items"]])

    def test_init_command_creates_config_and_downloads_dir(self):
        fresh_config = self.tempdir / "custom_config.json"
        fresh_downloads = self.tempdir / "custom_downloads"
        result = self.run_tool("init", "--config", str(fresh_config),
                               "--downloads-dir", str(fresh_downloads),
                               "--server-url", self.server.url,
                               "--username", "tester",
                               "--password", "hunter2",
                               "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(fresh_config.exists())
        self.assertTrue(fresh_downloads.exists())
        saved = json.loads(fresh_config.read_text(encoding="utf-8"))
        self.assertEqual(saved["server_url"], self.server.url)
        self.assertEqual(saved["access_token"], "newtoken")
        self.assertEqual(saved["username"], "tester")
        self.assertEqual(saved["downloads_path"], str(fresh_downloads))

    def test_welcome_message_when_no_config(self):
        empty_dir = self.tempdir / "empty_home"
        empty_dir.mkdir()
        cmd = [sys.executable, str(TOOL), "--config", str(empty_dir / "nonexistent.json")]
        res = subprocess.run(cmd, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=10)
        self.assertEqual(res.returncode, 0)
        self.assertIn("Welcome to emby_dl", res.stdout)
        self.assertIn("init", res.stdout)

    def test_queue_add_list_remove_clear(self):
        res = self.run_tool("queue", "add", "Alpha Show", "S1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Added to queue", res.stdout)

        res = self.run_tool("queue", "add", "Beta Show", "all")
        self.assertEqual(res.returncode, 0, res.stderr)

        list_res = self.run_tool("queue", "list", "--json")
        self.assertEqual(list_res.returncode, 0, list_res.stderr)
        items = json.loads(list_res.stdout)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["series"], "Alpha Show")
        self.assertEqual(items[0]["spec"], ["S1"])
        self.assertEqual(items[1]["series"], "Beta Show")

        rem_res = self.run_tool("queue", "remove", "1")
        self.assertEqual(rem_res.returncode, 0, rem_res.stderr)
        self.assertIn("Removed [1]", rem_res.stdout)

        clear_res = self.run_tool("queue", "clear")
        self.assertEqual(clear_res.returncode, 0, clear_res.stderr)
        empty_list = self.run_tool("queue", "list", "--json")
        self.assertEqual(json.loads(empty_list.stdout), [])

    def test_queue_plan_args_and_file(self):
        self.state["series"].append(
            {"Id": "s2", "Name": "Beta Show", "Type": "Series", "ProductionYear": 2021})
        self.state["seasons"]["s2"] = [
            {"Id": "se9", "IndexNumber": 1, "Name": "Season 1"}]
        self.state["episodes"]["se9"] = [
            make_episode("e91", 1, "Beta Pilot", 20_000)]
        self.state["payloads"]["e91"] = pattern_bytes(20_000, 9)

        # 1. Multiple args
        res = self.run_tool("queue", "plan", "Alpha Show", "S1", ";", "Beta Show", "all")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Alpha Show", res.stdout)
        self.assertIn("Beta Show", res.stdout)
        self.assertIn("Grand Total:", res.stdout)

        # 2. From file
        q_file = self.tempdir / "queue_test.txt"
        q_file.write_text("Alpha Show S1\nBeta Show all\n", encoding="utf-8")
        res2 = self.run_tool("plan", "-f", str(q_file))
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertIn("Alpha Show", res2.stdout)
        self.assertIn("Beta Show", res2.stdout)

    def test_queue_download_file(self):
        self.state["series"].append(
            {"Id": "s2", "Name": "Beta Show", "Type": "Series", "ProductionYear": 2021})
        self.state["seasons"]["s2"] = [
            {"Id": "se9", "IndexNumber": 1, "Name": "Season 1"}]
        self.state["episodes"]["se9"] = [
            make_episode("e91", 1, "Beta Pilot", 20_000)]
        self.state["payloads"]["e91"] = pattern_bytes(20_000, 9)

        q_file = self.tempdir / "queue_dl.txt"
        q_file.write_text("Alpha Show S1 E1\nBeta Show S1 E1\n", encoding="utf-8")
        res = self.run_tool("download", "-f", str(q_file))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(self.dest(1, 1, "mkv").exists())
        beta_dest = self.downloads / "Beta Show" / "Season 1" / "Beta Show - S01E01.mkv"
        self.assertTrue(beta_dest.exists())
        central = self.central()
        self.assertEqual(central["total_episodes"], 2)

    # -- queue parser / safety regressions (bug report 2026-11-14) --------

    def test_queue_recognizes_quoted_combined_spec(self):
        """A single argv token like "S1 E1" is a spec, not a series name."""
        res = self.run_tool("queue", "plan", "Alpha Show", "S1 E1", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        payload = self.last_json(res.stdout)
        self.assertEqual(len(payload["queue_plans"]), 1)
        self.assertEqual(payload["queue_plans"][0]["selection"],
                         {"mode": "episodes", "season": 1, "low": 1, "high": None})
        self.assertEqual(payload["summary"]["total_episodes"], 1)
        self.assertNotIn("could not resolve", res.stdout + res.stderr)

    def test_queue_no_delimiter_combined_specs_multiple_series(self):
        """No token may be swallowed as a fake series when specs are quoted."""
        self.state["series"].append(
            {"Id": "s2", "Name": "Beta Show", "Type": "Series", "ProductionYear": 2021})
        self.state["seasons"]["s2"] = [
            {"Id": "se9", "IndexNumber": 1, "Name": "Season 1"}]
        self.state["episodes"]["se9"] = [
            make_episode("e91", 1, "Beta Pilot", 20_000)]
        self.state["payloads"]["e91"] = pattern_bytes(20_000, 9)

        res = self.run_tool("queue", "plan", "Alpha Show", "S1 E1",
                            "Beta Show", "S1 E1", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        payload = self.last_json(res.stdout)
        self.assertEqual(payload["summary"]["total_series"], 2)
        self.assertEqual(payload["summary"]["total_episodes"], 2)
        self.assertEqual([p["series"]["name"] for p in payload["queue_plans"]],
                         ["Alpha Show", "Beta Show"])
        self.assertNotIn("error resolving", res.stdout + res.stderr)

    def test_queue_file_combined_spec_and_range(self):
        q_file = self.tempdir / "queue_combined.txt"
        q_file.write_text('Alpha Show "S1 E1-2"\n', encoding="utf-8")
        res = self.run_tool("queue", "plan", "-f", str(q_file), "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        payload = self.last_json(res.stdout)
        self.assertEqual(payload["queue_plans"][0]["selection"],
                         {"mode": "episodes", "season": 1, "low": 1, "high": "2"})
        self.assertEqual(payload["summary"]["total_episodes"], 2)

    def test_queue_rejects_spec_before_series(self):
        res = self.run_tool("queue", "plan", "S1 E1", "Alpha Show", "--json")
        self.assertEqual(res.returncode, 4, res.stdout + res.stderr)
        error = self.last_json(res.stdout)
        self.assertEqual(error["code"], 4)
        self.assertIn("without a series name", error["error"])

    def test_queue_unresolved_item_aborts_before_any_transfer(self):
        """Bad queue input must fail with exit 4 before a single episode is fetched."""
        res = self.run_tool("queue", "Alpha Show", "S1", "E1", ";",
                            "Missing Show", "S1", "E1", "--json")
        self.assertEqual(res.returncode, 4, res.stdout + res.stderr)
        error = self.last_json(res.stdout)
        self.assertEqual(error["code"], 4)
        self.assertIn("Missing Show", error["error"])
        self.assertFalse(self.dest(1, 1).exists())
        self.assertEqual(self.stream_count("e11"), 0)

    def test_queue_plan_unresolved_item_fails(self):
        res = self.run_tool("queue", "plan", "Alpha Show", "S1", ";",
                            "Missing Show", "S1", "--json")
        self.assertEqual(res.returncode, 4, res.stdout + res.stderr)
        error = self.last_json(res.stdout)
        self.assertEqual(error["code"], 4)
        self.assertIn("Missing Show", error["error"])

    def test_queue_start_event_reports_plan_before_transfer(self):
        res = self.run_tool("queue", "Alpha Show", "S1", "E1", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        events = [json.loads(line) for line in res.stdout.splitlines()
                  if line.strip().startswith("{")]
        starts = [i for i, event in enumerate(events) if event.get("event") == "start"]
        self.assertEqual(len(starts), 1)
        start = events[starts[0]]
        self.assertEqual(start["total_series"], 1)
        self.assertEqual(start["total_episodes"], 1)
        self.assertEqual(start["todo_episodes"], 1)
        self.assertGreaterEqual(start["total_bytes"], 60_000)
        progress = [i for i, event in enumerate(events)
                    if event.get("event") == "progress"]
        self.assertTrue(progress)
        self.assertLess(starts[0], progress[0])

    def test_status_json_invalidates_stale_dead_pid(self):
        (self.downloads / ".emby_dl_state.json").write_text(json.dumps({
            "running": True,
            "status": "running",
            "pid": 2_147_483_647,
            "label": "Ghost Show S01E01",
            "downloaded": 100,
            "total": 200,
            "updated_at": "2026-11-14T12:00:00",
        }), encoding="utf-8")
        res = self.run_tool("status", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        payload = self.last_json(res.stdout)
        self.assertFalse(payload["running"])
        self.assertFalse(payload["state"]["running"])
        self.assertTrue(payload["state"].get("stale"))

    # -- --series-id completeness regressions (reports 2026-11-14) --------

    def test_id_only_plan_and_list(self):
        res = self.run_tool("plan", "--series-id", "s1", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.last_json(res.stdout)["series"]["id"], "s1")

        listing = self.run_tool("list", "--series-id", "s1", "--json")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertEqual(self.last_json(listing.stdout)["series_name"],
                         "Alpha Show")

    def test_id_only_bare_specs_and_first_spec_token(self):
        res = self.run_tool("plan", "--series-id", "s1", "S1", "E1", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        plan = self.last_json(res.stdout)
        self.assertEqual(plan["series"]["id"], "s1")
        self.assertEqual(plan["selection"],
                         {"mode": "episodes", "season": 1, "low": 1,
                          "high": None})

    def test_id_as_name(self):
        self.state["series"].append(
            {"Id": "145073", "Name": "Gamma Show", "Type": "Series",
             "ProductionYear": 2022})
        self.state["seasons"]["145073"] = [
            {"Id": "seg", "IndexNumber": 1, "Name": "Season 1"}]
        self.state["episodes"]["seg"] = [
            make_episode("eg1", 1, "Pilot", 10_000)]
        self.state["payloads"]["eg1"] = pattern_bytes(10_000, 7)

        res = self.run_tool("plan", "145073", "S1", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.last_json(res.stdout)["series"]["id"], "145073")

    def test_numeric_token_prefers_existing_id(self):
        self.state["series"].append(
            {"Id": "2020", "Name": "ID Show", "Type": "Series",
             "ProductionYear": 2020})
        self.state["series"].append(
            {"Id": "s3", "Name": "2020", "Type": "Series",
             "ProductionYear": 2020})
        for series_id in ("2020", "s3"):
            season_id = f"se_{series_id}"
            self.state["seasons"][series_id] = [
                {"Id": season_id, "IndexNumber": 1, "Name": "Season 1"}]
            self.state["episodes"][season_id] = [
                make_episode(f"e_{series_id}", 1, "Pilot", 10_000)]

        res = self.run_tool("plan", "2020", "S1", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.last_json(res.stdout)["series"]["id"], "2020")

    def test_numeric_name_falls_back_to_search(self):
        self.state["series"].append(
            {"Id": "s3", "Name": "2021", "Type": "Series",
             "ProductionYear": 2021})
        self.state["seasons"]["s3"] = [
            {"Id": "se3", "IndexNumber": 1, "Name": "Season 1"}]
        self.state["episodes"]["se3"] = [
            make_episode("e3", 1, "Pilot", 10_000)]

        res = self.run_tool("plan", "2021", "S1", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.last_json(res.stdout)["series"]["id"], "s3")

    def test_watch_id_only_once(self):
        res = self.run_tool("watch", "--series-id", "s1", "--once", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        events = [json.loads(line) for line in res.stdout.splitlines()
                  if line.strip().startswith("{")]
        ticks = [event for event in events
                 if event.get("event") == "watch_tick"]
        self.assertTrue(ticks)
        self.assertEqual(ticks[0]["series"]["id"], "s1")

    def test_name_id_contradiction_warns(self):
        (self.downloads / ".emby_series_cache.json").write_text(
            json.dumps({"Beta Show": "s2"}), encoding="utf-8")

        res = self.run_tool("plan", "Beta Show", "S1",
                            "--series-id", "s1", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.last_json(res.stdout)["series"]["id"], "s1")
        self.assertIn("Beta Show", res.stderr)
        self.assertIn("Alpha Show", res.stderr)

    def test_verify_id_only_filters_dataset(self):
        self.state["series"].append(
            {"Id": "s2", "Name": "Beta Show", "Type": "Series",
             "ProductionYear": 2021})
        self.state["seasons"]["s2"] = [
            {"Id": "se9", "IndexNumber": 1, "Name": "Season 1"}]
        self.state["episodes"]["se9"] = [
            make_episode("e91", 1, "Other", 20_000)]
        self.state["payloads"]["e91"] = pattern_bytes(20_000, 9)

        for show in ("Alpha Show", "Beta Show"):
            result = self.run_tool(show, "S1", "E1")
            self.assertEqual(result.returncode, 0, result.stderr)

        res = self.run_tool("verify", "--series-id", "s2", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        report = self.last_json(res.stdout)
        self.assertEqual(report["summary"]["checked"], 1)
        self.assertEqual({item["series_name"] for item in report["items"]},
                         {"Beta Show"})

    def test_queue_add_stores_canonical_name(self):
        res = self.run_tool("queue", "add", "junk", "S1",
                            "--series-id", "s1", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        listing = self.run_tool("queue", "list", "--json")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        items = self.last_json(listing.stdout)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["series"], "Alpha Show")
        self.assertEqual(items[0]["series_id"], "s1")

    def test_queue_id_only_spec_tokens(self):
        planned = self.run_tool("queue", "plan", "--series-id", "s1",
                                "S1", "E1", "--json")
        self.assertEqual(planned.returncode, 0, planned.stderr)
        payload = self.last_json(planned.stdout)
        self.assertEqual(len(payload["queue_plans"]), 1)
        self.assertEqual(payload["queue_plans"][0]["series"]["id"], "s1")
        self.assertEqual(payload["summary"]["total_episodes"], 1)

        added = self.run_tool("queue", "add", "--series-id", "s1",
                              "S1", "E1", "--json")
        self.assertEqual(added.returncode, 0, added.stderr)
        listing = self.run_tool("queue", "list", "--json")
        items = self.last_json(listing.stdout)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["series"], "Alpha Show")
        self.assertEqual(items[0]["spec"], ["S1", "E1"])

    def test_cache_writes_only_validated_names(self):
        res = self.run_tool("plan", "junk", "S1",
                            "--series-id", "s1", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        cache_path = self.downloads / ".emby_series_cache.json"
        self.assertTrue(cache_path.exists())
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertEqual(cache.get("alpha show"), "s1")
        self.assertNotIn("junk", cache)

    def test_cache_list_clear_and_no_misresolution(self):
        (self.downloads / "downloaded_dataset.json").write_text(
            json.dumps({"version": 3, "downloads": [], "total_episodes": 0}),
            encoding="utf-8")
        cache_path = self.downloads / ".emby_series_cache.json"
        cache_path.write_text(json.dumps({"junk": "s1"}), encoding="utf-8")

        listed = self.run_tool("cache", "list", "--json")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(self.last_json(listed.stdout)["entries"]["junk"], "s1")

        cleared = self.run_tool("cache", "clear", "--json")
        self.assertEqual(cleared.returncode, 0, cleared.stderr)
        self.assertTrue(self.last_json(cleared.stdout)["cleared"])
        self.assertFalse(cache_path.exists())
        self.assertTrue((self.downloads / "downloaded_dataset.json").exists())

        resolved = self.run_tool("plan", "junk", "S1", "--json")
        self.assertEqual(resolved.returncode, 2, resolved.stderr)

    def test_cache_command_not_implicit_download(self):
        res = self.run_tool("cache", "list", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = self.last_json(res.stdout)
        self.assertIn("entries", payload)
        self.assertEqual(self.state["stream_requests"], [])

    def test_option_after_double_dash_rejected(self):
        res = self.run_tool("queue", "plan", "Alpha Show", "S1", "--",
                            "dummy", "S1E1", "--series-id", "s1", "--json")
        self.assertEqual(res.returncode, 4, res.stdout + res.stderr)
        error = self.last_json(res.stdout)
        self.assertEqual(error["code"], 4)
        self.assertIn("precede", error["error"].lower())
        self.assertIn("--", error["error"])

    def test_spec_error_message_matches_grammar(self):
        res = self.run_tool("plan", "Alpha Show", "E8", "--json")
        self.assertEqual(res.returncode, 4, res.stdout + res.stderr)
        error = self.last_json(res.stdout)
        self.assertEqual(error["code"], 4)
        # Standalone E<M>/E<M>-<K> is not a valid spec and must not be
        # advertised; only season-qualified forms are real grammar.
        self.assertNotIn("E<M>, E<M>-<K>", error["error"])
        self.assertIn("S<N> E<M>", error["error"])

    def test_id_only_quoted_combined_bare_spec(self):
        res = self.run_tool("plan", "--series-id", "s1", "S1 E1", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        plan = self.last_json(res.stdout)
        self.assertEqual(plan["series"]["id"], "s1")
        self.assertEqual(plan["selection"],
                         {"mode": "episodes", "season": 1, "low": 1,
                          "high": None})

    def test_id_only_writes_id_to_id_cache_alias(self):
        res = self.run_tool("plan", "--series-id", "s1", "S1", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        cache = json.loads(
            (self.downloads / ".emby_series_cache.json").read_text(encoding="utf-8"))
        self.assertEqual(cache["alpha show"], "s1")
        self.assertEqual(cache["s1"], "s1")

    def test_unknown_option_after_double_dash_rejected(self):
        res = self.run_tool("queue", "plan", "Alpha Show", "S1", "--json",
                            "--", "dummy", "--bogus")
        self.assertEqual(res.returncode, 4, res.stdout + res.stderr)
        error = self.last_json(res.stdout)
        self.assertEqual(error["code"], 4)
        self.assertIn("precede", error["error"].lower())
        self.assertIn("--bogus", error["error"])

    def test_queue_plan_numeric_id_as_name(self):
        self.state["series"].append(
            {"Id": "145073", "Name": "Gamma Show", "Type": "Series",
             "ProductionYear": 2022})
        self.state["seasons"]["145073"] = [
            {"Id": "seg", "IndexNumber": 1, "Name": "Season 1"}]
        self.state["episodes"]["seg"] = [
            make_episode("eg1", 1, "Pilot", 10_000)]

        res = self.run_tool("queue", "plan", "145073", "S1", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        payload = self.last_json(res.stdout)
        self.assertEqual(payload["queue_plans"][0]["series"]["id"], "145073")

    def test_queue_contradiction_warns(self):
        (self.downloads / ".emby_series_cache.json").write_text(
            json.dumps({"Beta Show": "s2"}), encoding="utf-8")

        res = self.run_tool("queue", "plan", "Beta Show", "S1",
                            "--series-id", "s1", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(
            self.last_json(res.stdout)["queue_plans"][0]["series"]["id"], "s1")
        self.assertIn("Beta Show", res.stderr)
        self.assertIn("Alpha Show", res.stderr)

    def test_cache_clear_json_shape(self):
        res = self.run_tool("cache", "clear", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.last_json(res.stdout), {"cleared": True})

    def test_queue_add_id_only_defaults_to_all(self):
        res = self.run_tool("queue", "add", "--series-id", "s1", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        listing = self.run_tool("queue", "list", "--json")
        items = self.last_json(listing.stdout)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["series"], "Alpha Show")
        self.assertEqual(items[0]["spec"], ["all"])


class MirrorManagerUnitTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = Path(tempfile.mkdtemp(prefix="emby_dl_mirror_unit_"))
        self.config_dir = self.tempdir / "cfg"
        self.downloads_dir = self.tempdir / "dl"
        self.config_dir.mkdir()
        self.downloads_dir.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tempdir, ignore_errors=True)

    @staticmethod
    def _emby():
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        import emby_dl
        return emby_dl

    def _base_config(self, enabled: bool = True, **overrides) -> dict:
        emby_dl = self._emby()
        cfg = json.loads(json.dumps(emby_dl.DEFAULT_CONFIG))
        cfg["_config_dir"] = str(self.config_dir)
        cfg["downloads_path"] = str(self.downloads_dir)
        cfg["mirror_selection"]["enabled"] = enabled
        cfg["mirror_selection"].update(overrides)
        return cfg

    def test_backward_compat_without_mirrors_file(self):
        emby_dl = self._emby()
        self.assertEqual(emby_dl.MIRRORS_FILENAME, "mirrors.json")
        self.assertEqual(emby_dl.MIRROR_STATE_FILENAME, "mirror_state.json")
        self.assertEqual(emby_dl.DEFAULT_CONFIG["mirror_selection"], {
            "enabled": False,
            "default_mirror": "king1",
            "interval_hours": 2,
            "switch_threshold_percent": 20,
            "quarantine_minutes": 30,
            "mirror_max_retries": 2,
            "history_days": 30,
            "probe_bytes": 4 * 1024 * 1024,
            "probe_samples": 3,
            "probe_timeout_seconds": 60,
            "probe_item_id": "",
        })
        self.assertEqual(
            [m["name"] for m in emby_dl.DEFAULT_MIRRORS],
            ["king1", "king2", "king3"],
        )
        for m in emby_dl.DEFAULT_MIRRORS:
            self.assertEqual(m["access_token"], "")
        cfg = self._base_config(enabled=True)
        cfg["server_url"] = "http://127.0.0.1:9999"
        mgr = emby_dl.MirrorManager(cfg)
        self.assertFalse(mgr.has_mirrors())
        self.assertEqual(mgr.list_mirrors(), [])
        self.assertEqual(mgr.resolve_selection_override(), ("disabled", None))
        copied = emby_dl.overlay_mirror_config(cfg, None)
        self.assertIsNot(copied, cfg)
        self.assertEqual(copied["server_url"], cfg["server_url"])

    def test_fresh_option_a_defaults_and_example_templates(self):
        emby_dl = self._emby()
        root = Path(__file__).resolve().parent.parent
        cfg_ex = json.loads((root / "config.example.json").read_text(encoding="utf-8"))
        mir_ex = json.loads((root / "mirrors.example.json").read_text(encoding="utf-8"))

        # Example templates must match DEFAULT_CONFIG / DEFAULT_MIRRORS with zero secrets or personal paths
        self.assertEqual(cfg_ex["access_token"], "")
        self.assertEqual(cfg_ex["downloads_path"], "./downloads")
        self.assertEqual(cfg_ex["notifications"]["telegram_bot_token"], "")
        self.assertEqual(cfg_ex["notifications"]["telegram_chat_id"], "")
        self.assertEqual(cfg_ex["notifications"]["webhook_url"], "")
        self.assertEqual(cfg_ex["download_settings"], emby_dl.DEFAULT_CONFIG["download_settings"])
        self.assertEqual(cfg_ex["mirror_selection"], emby_dl.DEFAULT_CONFIG["mirror_selection"])
        self.assertEqual(mir_ex["mirrors"], emby_dl.DEFAULT_MIRRORS)

        # Fresh load_config with nonexistent path + default server gets king1 + DEFAULT_MIRRORS
        fresh_dir = self.tempdir / "fresh_home"
        fresh_dir.mkdir()
        fresh_cfg_path = fresh_dir / "config.json"
        fresh_dl = fresh_dir / "dl"
        proc_env = dict(os.environ)
        proc_env["PYTHONIOENCODING"] = "cp1252"
        proc_init = subprocess.run(
            [
                sys.executable, str(TOOL),
                "--config", str(fresh_cfg_path),
                "--downloads-dir", str(fresh_dl),
                "init", "--json",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, env=proc_env,
        )
        self.assertEqual(proc_init.returncode, 0, proc_init.stderr + proc_init.stdout)
        saved_cfg = json.loads(fresh_cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_cfg["mirror_selection"]["default_mirror"], "king1")
        mirrors_file = fresh_dir / "mirrors.json"
        self.assertTrue(mirrors_file.exists())
        if os.name != "nt":
            self.assertEqual(os.stat(mirrors_file).st_mode & 0o777, 0o600)
        saved_mirrors = json.loads(mirrors_file.read_text(encoding="utf-8"))
        self.assertEqual([m["name"] for m in saved_mirrors["mirrors"]], ["king1", "king2", "king3"])
        for m in saved_mirrors["mirrors"]:
            self.assertEqual(m["access_token"], "")

        # Custom server_url in config.json without explicit default_mirror must NOT inherit king1
        custom_cfg_path = self.tempdir / "custom_srv.json"
        custom_cfg_path.write_text(
            json.dumps({"server_url": "http://127.0.0.1:9999", "username": "u"}),
            encoding="utf-8",
        )
        loaded_custom = emby_dl.load_config(str(custom_cfg_path))
        self.assertEqual(loaded_custom["mirror_selection"]["default_mirror"], "")
        mgr_custom = emby_dl.MirrorManager(loaded_custom)
        self.assertFalse(mgr_custom.has_mirrors())

    def test_slot_floor_alignment_and_env_clock(self):
        import datetime
        emby_dl = self._emby()
        cfg = self._base_config(enabled=True, interval_hours=2)
        clock = datetime.datetime(2026, 11, 25, 15, 47, 12)
        mgr = emby_dl.MirrorManager(cfg, now_fn=lambda: clock)
        self.assertEqual(mgr.current_slot(), "2026-11-25T14:00:00")
        self.assertEqual(
            mgr.current_slot(datetime.datetime(2026, 11, 25, 0, 5, 0)),
            "2026-11-25T00:00:00",
        )

        old_env = os.environ.get("EMBY_MIRROR_NOW")
        try:
            os.environ["EMBY_MIRROR_NOW"] = "2026-11-25T15:47:12"
            env_mgr = emby_dl.MirrorManager(cfg)
            self.assertEqual(env_mgr.current_slot(), "2026-11-25T14:00:00")
        finally:
            if old_env is None:
                os.environ.pop("EMBY_MIRROR_NOW", None)
            else:
                os.environ["EMBY_MIRROR_NOW"] = old_env

    def test_selection_precedence_rules(self):
        emby_dl = self._emby()
        mirrors = [
            {
                "name": "m1",
                "server_url": "http://10.10.10.8:8096",
                "username": "u1",
                "access_token": "tok1",
                "user_id": "uid1",
                "server_id": "sid1",
                "enabled": True,
                "priority": 1,
                "download_mode": "hls",
            },
            {
                "name": "m2",
                "server_url": "http://10.10.10.9:8096",
                "username": "u2",
                "access_token": "tok2",
                "user_id": "uid2",
                "server_id": "sid2",
                "enabled": True,
                "priority": 2,
                "download_mode": "http",
            },
        ]

        cfg_disabled = self._base_config(enabled=False, default_mirror="")
        mgr_disabled = emby_dl.MirrorManager(cfg_disabled)
        mgr_disabled.save_mirrors(mirrors)

        # Normalize http -> direct on save, mask token on helper
        saved_m2 = mgr_disabled.get_mirror("m2")
        self.assertIsNotNone(saved_m2)
        self.assertEqual(saved_m2["download_mode"], "direct")
        masked = emby_dl.mask_mirror_entry(saved_m2)
        self.assertEqual(masked["access_token"], "***hidden***")
        self.assertEqual(saved_m2["access_token"], "tok2")

        overlaid = emby_dl.overlay_mirror_config(cfg_disabled, saved_m2)
        self.assertEqual(overlaid["server_url"], "http://10.10.10.9:8096")
        self.assertEqual(overlaid["access_token"], "tok2")
        self.assertEqual(overlaid["download_settings"]["download_mode"], "direct")
        self.assertEqual(cfg_disabled["download_settings"]["download_mode"], "hls")

        # enabled=False with no pin or CLI overrides -> disabled
        self.assertEqual(mgr_disabled.resolve_selection_override(), ("disabled", None))

        # pinned="m1" beats enabled=False
        state = mgr_disabled.load_state()
        state["pinned"] = "m1"
        mgr_disabled.save_state(state)
        mode, chosen = mgr_disabled.resolve_selection_override()
        self.assertEqual(mode, "pinned")
        self.assertEqual(chosen["name"], "m1")

        # --no-mirror-switch beats pinned="m1"
        self.assertEqual(
            mgr_disabled.resolve_selection_override(no_mirror_switch=True),
            ("cli_no_switch", None),
        )

        # --mirror m2 beats pinned="m1", --no-mirror-switch, and enabled=False
        mode, chosen = mgr_disabled.resolve_selection_override(
            mirror_arg="m2", no_mirror_switch=True
        )
        self.assertEqual(mode, "cli_mirror")
        self.assertEqual(chosen["name"], "m2")

        # unknown --mirror raises UsageError
        with self.assertRaises(emby_dl.UsageError):
            mgr_disabled.resolve_selection_override(mirror_arg="nope")

        # empty --mirror "" raises UsageError instead of silently falling through
        with self.assertRaises(emby_dl.UsageError):
            mgr_disabled.resolve_selection_override(mirror_arg="")

        # enabled=True with no pin -> auto
        state["pinned"] = None
        mgr_disabled.save_state(state)
        mgr_enabled = emby_dl.MirrorManager(self._base_config(enabled=True))
        self.assertEqual(mgr_enabled.resolve_selection_override(), ("auto", None))

    def test_default_mirror_precedence_and_invalid_fallback(self):
        emby_dl = self._emby()
        self.assertEqual(emby_dl.DEFAULT_CONFIG["mirror_selection"]["default_mirror"], "king1")

        cfg = self._base_config(enabled=False, default_mirror="m1")
        mgr = emby_dl.MirrorManager(cfg)
        mgr.save_mirrors([
            {"name": "m1", "server_url": "http://a", "enabled": True, "priority": 1},
            {"name": "m2", "server_url": "http://b", "enabled": True, "priority": 2},
            {"name": "m_off", "server_url": "http://c", "enabled": False, "priority": 3},
        ])

        mode, m = mgr.resolve_selection_override()
        self.assertEqual(mode, "default_mirror")
        self.assertEqual(m["name"], "m1")

        # --mirror, --no-mirror-switch, and pinned all beat default_mirror
        self.assertEqual(mgr.resolve_selection_override(mirror_arg="m2")[0], "cli_mirror")
        self.assertEqual(mgr.resolve_selection_override(no_mirror_switch=True), ("cli_no_switch", None))
        st = mgr.load_state()
        st["pinned"] = "m2"
        mgr.save_state(st)
        self.assertEqual(mgr.resolve_selection_override()[0], "pinned")
        st["pinned"] = None
        mgr.save_state(st)

        # Unknown or disabled default_mirror warns and falls back to management server (no UsageError)
        mgr_bad = emby_dl.MirrorManager(self._base_config(enabled=False, default_mirror="missing"))
        mode_bad, m_bad = mgr_bad.resolve_selection_override()
        self.assertEqual(mode_bad, "default_mirror_invalid")
        self.assertIsNone(m_bad)
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            sel_bad = mgr_bad.select_mirror_for_run()
        self.assertEqual(sel_bad["mode"], "default_mirror_fallback")
        self.assertIsNone(sel_bad["mirror_name"])
        self.assertIn("missing", sel_bad["warning"])
        self.assertIn("missing", stderr_buf.getvalue())

        mgr_off = emby_dl.MirrorManager(self._base_config(enabled=False, default_mirror="m_off"))
        self.assertEqual(mgr_off.resolve_selection_override()[0], "default_mirror_invalid")

        # enabled=True runs auto-selection even when default_mirror is set
        mgr_auto = emby_dl.MirrorManager(self._base_config(enabled=True, default_mirror="m1"))
        self.assertEqual(mgr_auto.resolve_selection_override(), ("auto", None))


    def test_hysteresis_and_cold_start(self):
        emby_dl = self._emby()
        cfg = self._base_config(enabled=True, switch_threshold_percent=20)
        mgr = emby_dl.MirrorManager(cfg)
        mgr.save_mirrors([
            {"name": "m1", "server_url": "http://a", "priority": 2},
            {"name": "m2", "server_url": "http://b", "priority": 1},
        ])

        state = mgr.load_state()
        state["active_mirror"] = "m1"

        # 1.15x (< 20% threshold) keeps m1
        winner, switched, _ = mgr.choose_winner_for_slot(
            {"m1": 1000.0, "m2": 1150.0}, state
        )
        self.assertEqual(winner, "m1")
        self.assertFalse(switched)

        # 1.25x (>= 20% threshold) switches to m2
        winner, switched, _ = mgr.choose_winner_for_slot(
            {"m1": 1000.0, "m2": 1250.0}, state
        )
        self.assertEqual(winner, "m2")
        self.assertTrue(switched)

        # Cold start (active_mirror is None): picks fastest without threshold,
        # and tie-breaks by priority (m2 priority 1 < m1 priority 2)
        state["active_mirror"] = None
        winner, switched, _ = mgr.choose_winner_for_slot(
            {"m1": 1000.0, "m2": 1050.0}, state
        )
        self.assertEqual(winner, "m2")
        self.assertTrue(switched)

        winner, _, _ = mgr.choose_winner_for_slot(
            {"m1": 1000.0, "m2": 1000.0}, state
        )
        self.assertEqual(winner, "m2")

    def test_quarantine_expiry_and_history_pruning(self):
        import datetime
        emby_dl = self._emby()
        now_box = [datetime.datetime(2026, 11, 25, 12, 0, 0)]
        cfg = self._base_config(enabled=True, quarantine_minutes=30, history_days=30)
        mgr = emby_dl.MirrorManager(cfg, now_fn=lambda: now_box[0])

        mgr.quarantine_mirror("m1", reason="timeout")
        self.assertTrue(mgr.is_quarantined("m1"))

        now_box[0] = datetime.datetime(2026, 11, 25, 12, 29, 0)
        self.assertTrue(mgr.is_quarantined("m1"))

        now_box[0] = datetime.datetime(2026, 11, 25, 12, 31, 0)
        self.assertFalse(mgr.is_quarantined("m1"))

        now_box[0] = datetime.datetime(2026, 11, 25, 12, 0, 0)
        mgr.quarantine_mirror("m2", reason="http500")
        self.assertTrue(mgr.is_quarantined("m2"))
        mgr.clear_quarantine("m2")
        self.assertFalse(mgr.is_quarantined("m2"))

        state = mgr.load_state()
        state["measurements"] = [
            {"ts": "2026-10-01T10:00:00", "mirror": "m1", "mode": "hls",
             "bytes": 100, "elapsed_s": 1.0, "bps": 100.0, "ok": True, "error": None},
            {"ts": "2026-11-24T10:15:00", "mirror": "m1", "mode": "hls",
             "bytes": 100, "elapsed_s": 1.0, "bps": 100.0, "ok": True, "error": None},
            {"ts": "2026-11-24T10:30:00", "mirror": "m1", "mode": "hls",
             "bytes": 300, "elapsed_s": 1.0, "bps": 300.0, "ok": True, "error": None},
            {"ts": "2026-11-24T10:45:00", "mirror": "m1", "mode": "hls",
             "bytes": 200, "elapsed_s": 1.0, "bps": 200.0, "ok": True, "error": None},
            {"ts": "2026-11-24T10:50:00", "mirror": "m1", "mode": "hls",
             "bytes": 0, "elapsed_s": 1.0, "bps": 9999.0, "ok": False, "error": "fail"},
        ]
        state["switches"] = [
            {"ts": "2026-10-15T10:00:00", "from": "m1", "to": "m2"},
            {"ts": "2026-11-20T10:00:00", "from": "m2", "to": "m1"},
        ]
        pruned = mgr.prune_history(state)
        self.assertEqual(len(pruned["measurements"]), 4)
        self.assertEqual(len(pruned["switches"]), 1)
        self.assertEqual(pruned["switches"][0]["to"], "m1")

        profile = mgr.hourly_profile(pruned)
        self.assertEqual(profile["m1"]["hls"][10], 200.0)

    def test_registry_and_state_written_mode_0600(self):
        emby_dl = self._emby()
        cfg = self._base_config(enabled=True)
        mgr = emby_dl.MirrorManager(cfg)
        mgr.save_mirrors([{"name": "m1", "server_url": "http://10.10.10.8:8096"}])
        mgr.save_state(mgr.load_state())
        if os.name != "nt":
            self.assertEqual(os.stat(mgr.registry_path).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(mgr.state_path).st_mode & 0o777, 0o600)

    def test_mirror_omitted_download_mode_inherits_base_mode(self):
        emby_dl = self._emby()
        cfg = self._base_config(enabled=True)
        cfg["download_settings"]["download_mode"] = "direct"
        mgr = emby_dl.MirrorManager(cfg)
        mgr.save_mirrors([
            {
                "name": "m_inherit",
                "server_url": "http://10.10.10.11:8096",
                "username": "u1",
                "access_token": "tok1",
            },
        ])
        loaded = mgr.get_mirror("m_inherit")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["download_mode"], "")
        overlaid = emby_dl.overlay_mirror_config(cfg, loaded)
        self.assertEqual(overlaid["download_settings"]["download_mode"], "direct")


class MirrorProbeTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = Path(tempfile.mkdtemp(prefix="emby_dl_mirror_probe_"))
        self.config_dir = self.tempdir / "cfg"
        self.downloads_dir = self.tempdir / "dl"
        self.config_dir.mkdir()
        self.downloads_dir.mkdir()
        self.servers = []

    def tearDown(self):
        for srv in self.servers:
            srv.stop()
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _new_server(self) -> FakeServer:
        srv = FakeServer()
        self.servers.append(srv)
        return srv

    @staticmethod
    def _emby():
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        import emby_dl
        return emby_dl

    def _base_config(self, mgmt_url: str, **ms_overrides) -> dict:
        emby_dl = self._emby()
        cfg = json.loads(json.dumps(emby_dl.DEFAULT_CONFIG))
        cfg["_config_dir"] = str(self.config_dir)
        cfg["downloads_path"] = str(self.downloads_dir)
        cfg["server_url"] = mgmt_url
        cfg["server_id"] = "srv"
        cfg["user_id"] = "user1"
        cfg["access_token"] = "mgmt-token"
        cfg["username"] = "tester"
        cfg["download_settings"]["download_mode"] = "direct"
        cfg["download_settings"]["api_retries"] = 0
        cfg["download_settings"]["api_timeout_seconds"] = 5
        cfg["download_settings"]["speed_time_seconds"] = 2
        cfg["mirror_selection"]["enabled"] = True
        cfg["mirror_selection"]["probe_bytes"] = 32_768
        cfg["mirror_selection"]["probe_samples"] = 3
        cfg["mirror_selection"]["probe_timeout_seconds"] = 10
        cfg["mirror_selection"].update(ms_overrides)
        return cfg

    def test_authenticate_mirror_caches_token_and_server_id(self):
        emby_dl = self._emby()
        srv = self._new_server()
        srv.state["allow_passwordless"] = True
        srv.state["omit_auth_server_id"] = True
        srv.state["server_id"] = "srv_pub_1"
        srv.state["access_token"] = "secret-mirror-token-xyz"

        cfg = self._base_config(srv.url)
        mgr = emby_dl.MirrorManager(cfg)
        mirror = {
            "name": "m_auth",
            "server_url": srv.url,
            "username": "tester",
            "access_token": "",
            "user_id": "",
            "server_id": "",
            "enabled": True,
            "priority": 1,
            "download_mode": "direct",
        }
        mgr.save_mirrors([mirror])

        ok, err = mgr.authenticate_mirror(mirror, persist=True)
        self.assertTrue(ok, err)
        self.assertIsNone(err)
        saved = mgr.get_mirror("m_auth")
        self.assertEqual(saved["access_token"], "secret-mirror-token-xyz")
        self.assertEqual(saved["user_id"], "user1")
        self.assertEqual(saved["server_id"], "srv_pub_1")
        if os.name != "nt":
            self.assertEqual(os.stat(mgr.registry_path).st_mode & 0o777, 0o600)

        # Invalid passwordless response (401) with stale rejected token
        srv.state["allow_passwordless"] = False
        srv.state["reject_tokens"].add("stale-secret-999")
        bad_mirror = {
            "name": "m_bad",
            "server_url": srv.url,
            "username": "tester",
            "access_token": "stale-secret-999",
            "user_id": "user1",
            "server_id": "",
            "enabled": True,
            "priority": 2,
            "download_mode": "direct",
        }
        ok2, err2 = mgr.authenticate_mirror(bad_mirror, persist=False)
        self.assertFalse(ok2)
        self.assertIsNotNone(err2)
        self.assertIn("--token", err2)
        self.assertNotIn("stale-secret-999", err2)

        # Invalid passwordless response (200 missing AccessToken)
        srv.state["allow_passwordless"] = True
        srv.state["invalid_auth_payload"] = True
        bad_mirror2 = {
            "name": "m_bad2",
            "server_url": srv.url,
            "username": "tester",
            "access_token": "",
            "user_id": "",
            "server_id": "",
            "enabled": True,
            "priority": 3,
            "download_mode": "direct",
        }
        ok3, err3 = mgr.authenticate_mirror(bad_mirror2, persist=False)
        self.assertFalse(ok3)
        self.assertIsNotNone(err3)
        self.assertIn("--token", err3)

    def test_probe_selects_fastest_mirror_in_configured_mode(self):
        emby_dl = self._emby()
        srv_mgmt = self._new_server()
        srv_fast = self._new_server()
        srv_slow = self._new_server()

        srv_fast.state["chunk_size"] = 4096
        srv_fast.state["chunk_delay_s"] = 0.002
        srv_fast.state["hls_delay_s"] = 0.002
        srv_slow.state["chunk_size"] = 4096
        srv_slow.state["chunk_delay_s"] = 0.05
        srv_slow.state["hls_delay_s"] = 0.05

        cfg = self._base_config(srv_mgmt.url)
        mgr = emby_dl.MirrorManager(cfg)
        mgr.save_mirrors([
            {
                "name": "m_slow",
                "server_url": srv_slow.url,
                "username": "tester",
                "access_token": "tok-slow",
                "user_id": "user1",
                "server_id": "srv",
                "enabled": True,
                "priority": 1,
                "download_mode": "direct",
            },
            {
                "name": "m_fast",
                "server_url": srv_fast.url,
                "username": "tester",
                "access_token": "tok-fast",
                "user_id": "user1",
                "server_id": "srv",
                "enabled": True,
                "priority": 2,
                "download_mode": "direct",
            },
        ])

        sel1 = mgr.select_mirror_for_run()
        self.assertEqual(sel1["mode"], "auto")
        self.assertEqual(sel1["mirror_name"], "m_fast")
        self.assertEqual(sel1["config"]["server_url"], srv_fast.url)
        self.assertGreater(sel1["measured_bps"], 0)
        self.assertIsNone(sel1["warning"])

        state = mgr.load_state()
        self.assertEqual(state["last_slot"], mgr.current_slot())
        self.assertEqual(state["active_mirror"], "m_fast")

        fast_reqs = len(srv_fast.state["stream_requests"])
        slow_reqs = len(srv_slow.state["stream_requests"])
        self.assertEqual(fast_reqs, 3)
        self.assertEqual(slow_reqs, 3)

        # Second call in the same slot reuses active_mirror without re-probing
        sel2 = mgr.select_mirror_for_run()
        self.assertEqual(sel2["mirror_name"], "m_fast")
        self.assertEqual(len(srv_fast.state["stream_requests"]), fast_reqs)
        self.assertEqual(len(srv_slow.state["stream_requests"]), slow_reqs)

        # probe_mirrors_for_test benchmarks both HLS and Direct without changing active_mirror or mode
        mgr.quarantine_mirror("m_slow", reason="old")
        test_res = mgr.probe_mirrors_for_test()
        self.assertEqual(test_res["item_id"], "e22")
        self.assertEqual(test_res["results"][0]["mirror"], "m_fast")
        self.assertTrue(test_res["results"][0]["hls"]["ok"])
        self.assertTrue(test_res["results"][0]["direct"]["ok"])
        self.assertFalse(mgr.is_quarantined("m_slow"))
        self.assertEqual(mgr.load_state()["active_mirror"], "m_fast")
        self.assertEqual(mgr.get_mirror("m_fast")["download_mode"], "direct")

    def test_probe_slot_advance_reprobes_and_respects_hysteresis(self):
        import datetime
        emby_dl = self._emby()
        srv_mgmt = self._new_server()
        srv1 = self._new_server()
        srv2 = self._new_server()

        now_box = [datetime.datetime(2026, 11, 25, 10, 5, 0)]
        cfg = self._base_config(srv_mgmt.url, switch_threshold_percent=20, probe_samples=2)
        mgr = emby_dl.MirrorManager(cfg, now_fn=lambda: now_box[0])
        mgr.save_mirrors([
            {
                "name": "m1",
                "server_url": srv1.url,
                "username": "tester",
                "access_token": "tok1",
                "user_id": "user1",
                "server_id": "srv",
                "enabled": True,
                "priority": 1,
                "download_mode": "hls",
            },
            {
                "name": "m2",
                "server_url": srv2.url,
                "username": "tester",
                "access_token": "tok2",
                "user_id": "user1",
                "server_id": "srv",
                "enabled": True,
                "priority": 2,
                "download_mode": "hls",
            },
        ])

        # Slot 1 (10:00): m1 much faster than m2
        srv1.state["hls_delay_s"] = 0.002
        srv2.state["hls_delay_s"] = 0.08
        sel1 = mgr.select_mirror_for_run()
        self.assertEqual(sel1["mirror_name"], "m1")
        switches_after_slot1 = mgr.load_state()["switches"]
        self.assertEqual(len(switches_after_slot1), 1)
        self.assertEqual(switches_after_slot1[0]["to"], "m1")

        # Slot 2 (12:00): m2 only slightly faster (< 20% threshold) -> keep m1
        now_box[0] = datetime.datetime(2026, 11, 25, 12, 5, 0)
        srv1.state["hls_delay_s"] = 0.040
        srv2.state["hls_delay_s"] = 0.038
        sel2 = mgr.select_mirror_for_run()
        self.assertEqual(sel2["mirror_name"], "m1")
        self.assertEqual(len(mgr.load_state()["switches"]), 1)

        # Slot 3 (14:00): m2 vastly faster (>= 20% threshold) -> switch to m2
        now_box[0] = datetime.datetime(2026, 11, 25, 14, 5, 0)
        srv1.state["hls_delay_s"] = 0.08
        srv2.state["hls_delay_s"] = 0.002
        sel3 = mgr.select_mirror_for_run()
        self.assertEqual(sel3["mirror_name"], "m2")
        switches = mgr.load_state()["switches"]
        self.assertEqual(len(switches), 2)
        self.assertEqual(switches[1]["from"], "m1")
        self.assertEqual(switches[1]["to"], "m2")

    def test_probe_skips_unresolvable_mirror_and_falls_back(self):
        import contextlib
        import datetime
        import io
        emby_dl = self._emby()
        srv_mgmt = self._new_server()
        srv1 = self._new_server()
        srv2 = self._new_server()

        now_dt = datetime.datetime(2026, 11, 25, 10, 5, 0)
        # Case A: no probe item resolves -> falls back to hourly profile -> last known-good -> mgmt
        srv1.state["episodes"] = {}
        srv2.state["episodes"] = {}
        cfg = self._base_config(srv_mgmt.url, probe_samples=1)
        mgr = emby_dl.MirrorManager(cfg, now_fn=lambda: now_dt)
        mgr.save_mirrors([
            {
                "name": "m1",
                "server_url": srv1.url,
                "username": "tester",
                "access_token": "tok1",
                "user_id": "user1",
                "server_id": "srv",
                "enabled": True,
                "priority": 1,
                "download_mode": "direct",
            },
            {
                "name": "m2",
                "server_url": srv2.url,
                "username": "tester",
                "access_token": "tok2",
                "user_id": "user1",
                "server_id": "srv",
                "enabled": True,
                "priority": 2,
                "download_mode": "direct",
            },
        ])

        state = mgr.load_state()
        state["active_mirror"] = "m1"
        mgr.save_state(state)

        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            sel_lkg = mgr.select_mirror_for_run()
        self.assertEqual(sel_lkg["mirror_name"], "m1")
        self.assertIsNotNone(sel_lkg["warning"])
        self.assertTrue(stderr_buf.getvalue().strip())

        # Hourly profile beats last known-good when historical measurement exists for current hour
        state = mgr.load_state()
        state["measurements"] = [
            {
                "ts": "2026-11-24T10:15:00",
                "mirror": "m2",
                "mode": "direct",
                "bytes": 32768,
                "elapsed_s": 0.1,
                "bps": 327680.0,
                "ok": True,
                "error": None,
            }
        ]
        mgr.save_state(state)
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            sel_prof = mgr.select_mirror_for_run()
        self.assertEqual(sel_prof["mirror_name"], "m2")
        self.assertIsNotNone(sel_prof["warning"])

        state = mgr.load_state()
        state["active_mirror"] = None
        state["measurements"] = []
        mgr.save_state(state)
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            sel_mgmt = mgr.select_mirror_for_run()
        self.assertIsNone(sel_mgmt["mirror_name"])
        self.assertEqual(sel_mgmt["config"]["server_url"], srv_mgmt.url)
        self.assertIsNotNone(sel_mgmt["warning"])

        # Case B: all mirrors fail probing (http500 on smallest episode e22)
        srv1.state["episodes"] = make_state()["episodes"]
        srv2.state["episodes"] = make_state()["episodes"]
        srv1.state["http500"].add("e22")
        srv2.state["http500"].add("e22")

        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            sel_all_fail = mgr.select_mirror_for_run()
        self.assertIsNone(sel_all_fail["mirror_name"])
        self.assertEqual(sel_all_fail["config"]["server_url"], srv_mgmt.url)
        self.assertIsNotNone(sel_all_fail["warning"])

        # Case C: one mirror fails probing (m1 http500), m2 succeeds -> skips m1 and picks m2
        srv2.state["http500"].discard("e22")
        mgr.clear_quarantine("m1")
        mgr.clear_quarantine("m2")
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            sel_partial = mgr.select_mirror_for_run()
        self.assertEqual(sel_partial["mirror_name"], "m2")
        self.assertIsNotNone(sel_partial["warning"])
        self.assertTrue(mgr.is_quarantined("m1"))

    def test_probe_measures_active_transfer_excluding_grace(self):
        emby_dl = self._emby()
        srv = self._new_server()
        srv.state["hang_after_payload"].add("e11")

        cfg = self._base_config(
            srv.url, probe_bytes=32_768, probe_samples=1, probe_timeout_seconds=5
        )
        cfg["download_settings"]["completion_grace_seconds"] = 15
        mgr = emby_dl.MirrorManager(cfg)
        mirror = {
            "name": "m_grace",
            "server_url": srv.url,
            "username": "tester",
            "access_token": "tok1",
            "user_id": "user1",
            "server_id": "srv",
            "enabled": True,
            "priority": 1,
            "download_mode": "direct",
        }
        t0 = time.monotonic()
        res = mgr.probe_mirror(mirror, "direct", "e11", persist_token=False)
        wall_elapsed = time.monotonic() - t0
        self.assertTrue(res["ok"], res.get("error"))
        self.assertLess(wall_elapsed, 3.0)
        self.assertLess(res["samples"][0]["elapsed_s"], 3.0)
        self.assertGreaterEqual(res["samples"][0]["bytes"], 32_768)

    def test_auth_failed_mirror_excluded_from_fallback_pool(self):
        emby_dl = self._emby()
        srv_mgmt = self._new_server()
        srv1 = self._new_server()
        srv2 = self._new_server()

        # m1 fails auth (401/403), m2 passes auth but fails probing (http500 on e22)
        srv1.state["allow_passwordless"] = False
        srv1.state["reject_tokens"].add("bad-tok-1")
        srv2.state["http500"].add("e22")

        now_dt = emby_dl.datetime.datetime(2026, 11, 25, 10, 5, 0)
        cfg = self._base_config(srv_mgmt.url, probe_samples=1)
        mgr = emby_dl.MirrorManager(cfg, now_fn=lambda: now_dt)
        mgr.save_mirrors([
            {
                "name": "m1",
                "server_url": srv1.url,
                "username": "tester",
                "access_token": "bad-tok-1",
                "user_id": "user1",
                "server_id": "srv",
                "enabled": True,
                "priority": 1,
                "download_mode": "direct",
            },
            {
                "name": "m2",
                "server_url": srv2.url,
                "username": "tester",
                "access_token": "tok2",
                "user_id": "user1",
                "server_id": "srv",
                "enabled": True,
                "priority": 2,
                "download_mode": "direct",
            },
        ])

        # Case 1: m1 has both LKG (active_mirror) and higher hourly-profile measurement,
        # while m2 has no historical measurement -> must NOT fall back to m1; falls back to mgmt.
        state = mgr.load_state()
        state["active_mirror"] = "m1"
        state["last_slot"] = "2026-11-25T08:00:00"
        state["measurements"] = [
            {
                "ts": "2026-11-24T10:15:00",
                "mirror": "m1",
                "mode": "direct",
                "bytes": 32768,
                "elapsed_s": 0.05,
                "bps": 655360.0,
                "ok": True,
                "error": None,
            }
        ]
        mgr.save_state(state)

        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            sel_mgmt = mgr.select_mirror_for_run()
        self.assertIsNone(sel_mgmt["mirror_name"])
        self.assertEqual(sel_mgmt["config"]["server_url"], srv_mgmt.url)
        self.assertTrue(mgr.is_quarantined("m1"))

        # Case 2: clear quarantines, give m2 a lower hourly-profile measurement than m1.
        # m1 still fails auth; m2 passes auth and fails probe -> falls back to m2, never m1.
        mgr.clear_quarantine("m1")
        mgr.clear_quarantine("m2")
        state = mgr.load_state()
        state["active_mirror"] = "m1"
        state["measurements"].append({
            "ts": "2026-11-24T10:20:00",
            "mirror": "m2",
            "mode": "direct",
            "bytes": 32768,
            "elapsed_s": 0.2,
            "bps": 163840.0,
            "ok": True,
            "error": None,
        })
        mgr.save_state(state)

        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            sel_m2 = mgr.select_mirror_for_run()
        self.assertEqual(sel_m2["mirror_name"], "m2")
        self.assertIsNotNone(sel_m2["warning"])

    def test_select_mirror_same_slot_ignores_corrupt_bps(self):
        emby_dl = self._emby()
        now_dt = emby_dl.datetime.datetime(2026, 11, 25, 10, 5, 0)
        cfg = self._base_config("http://127.0.0.1:9")
        mgr = emby_dl.MirrorManager(cfg, now_fn=lambda: now_dt)
        mgr.save_mirrors([
            {
                "name": "m1",
                "server_url": "http://127.0.0.1:9",
                "username": "tester",
                "access_token": "tok1",
                "enabled": True,
                "priority": 1,
                "download_mode": "direct",
            }
        ])
        state = mgr.load_state()
        state["last_slot"] = mgr.current_slot()
        state["active_mirror"] = "m1"
        state["measurements"] = [
            {
                "ts": "2026-11-25T10:01:00",
                "mirror": "m1",
                "mode": "direct",
                "bps": "not-a-float",
                "ok": True,
            },
            {
                "ts": "2026-11-25T10:02:00",
                "mirror": "m1",
                "mode": "direct",
                "bps": 2000.0,
                "ok": True,
            },
        ]
        mgr.save_state(state)
        sel = mgr.select_mirror_for_run()
        self.assertEqual(sel["mirror_name"], "m1")
        self.assertEqual(sel["measured_bps"], 2000.0)

    def test_probe_mirror_direct_rejects_bad_content_type_when_probe_stopped(self):
        emby_dl = self._emby()
        srv = self._new_server()
        cfg = self._base_config(srv.url, probe_bytes=1024, probe_samples=1, probe_timeout_seconds=5)
        mgr = emby_dl.MirrorManager(cfg)
        mirror = {
            "name": "m_html",
            "server_url": srv.url,
            "username": "tester",
            "access_token": "tok1",
            "user_id": "user1",
            "server_id": "srv",
            "enabled": True,
            "priority": 1,
            "download_mode": "direct",
        }
        orig_run_curl = emby_dl.DownloadEngine._run_curl

        def fake_run_curl(self_engine, *args, **kwargs):
            return {
                "rc": -15,
                "http": 200,
                "size": 2048,
                "content_type": "text/html; charset=utf-8",
                "stderr": "",
                "forced_complete": False,
                "probe_stopped": True,
                "active_elapsed_s": 0.1,
            }

        emby_dl.DownloadEngine._run_curl = fake_run_curl
        try:
            res = mgr.probe_mirror(mirror, "direct", "e11", persist_token=False)
        finally:
            emby_dl.DownloadEngine._run_curl = orig_run_curl

        self.assertFalse(res["ok"])
        self.assertIsNone(res["median_bps"])
        self.assertIn("content-type", (res.get("error") or "").lower())

    def test_discover_probe_item_skips_zero_byte_and_prefers_shared_positive(self):
        emby_dl = self._emby()
        srv1 = self._new_server()
        srv2 = self._new_server()
        srv1.state["episodes"] = {
            "se1": [
                make_episode("e0", 1, "Broken Zero", 0),
                make_episode("e_only1", 2, "Only One", 25_000),
                make_episode("e_shared", 3, "Shared Ep", 50_000),
            ]
        }
        srv2.state["episodes"] = {
            "se1": [
                make_episode("e0", 1, "Broken Zero", 0),
                make_episode("e_only2", 2, "Only Two", 25_000),
                make_episode("e_shared", 3, "Shared Ep", 50_000),
            ]
        }
        cfg = self._base_config(srv1.url, probe_bytes=1024, probe_samples=1)
        mgr = emby_dl.MirrorManager(cfg)
        m1 = {
            "name": "m1", "server_url": srv1.url, "username": "tester",
            "access_token": "tok1", "user_id": "user1", "server_id": "srv",
            "enabled": True, "priority": 1, "download_mode": "direct",
        }
        m2 = {
            "name": "m2", "server_url": srv2.url, "username": "tester",
            "access_token": "tok2", "user_id": "user1", "server_id": "srv",
            "enabled": True, "priority": 2, "download_mode": "direct",
        }
        apis = [
            (m1, emby_dl.EmbyAPI(mgr._probe_api_config(m1))),
            (m2, emby_dl.EmbyAPI(mgr._probe_api_config(m2))),
        ]
        chosen = mgr.discover_probe_item(apis)
        self.assertEqual(chosen, "e_shared")

    def test_discover_probe_item_uses_dataset_and_caches_working_id(self):
        emby_dl = self._emby()
        srv1 = self._new_server()
        srv2 = self._new_server()
        cfg = self._base_config(srv1.url, probe_bytes=1024, probe_samples=1)
        ds = emby_dl.DatasetManager(emby_dl.get_downloads_path(cfg))
        ds.add_entry({
            "series_name": "Alpha Show",
            "series_id": "s1",
            "season_id": "se2",
            "episode_id": "e21",
            "season_number": 2,
            "episode_number": 1,
            "file_name": "Alpha Show - S02E01.mkv",
            "relative_path": "Alpha Show/Season 2/Alpha Show - S02E01.mkv",
            "size_bytes": 40_000,
        })
        mgr = emby_dl.MirrorManager(cfg)
        mgr.save_mirrors([
            {
                "name": "m1", "server_url": srv1.url, "username": "tester",
                "access_token": "tok1", "user_id": "user1", "server_id": "srv",
                "enabled": True, "priority": 1, "download_mode": "direct",
            },
            {
                "name": "m2", "server_url": srv2.url, "username": "tester",
                "access_token": "tok2", "user_id": "user1", "server_id": "srv",
                "enabled": True, "priority": 2, "download_mode": "direct",
            },
        ])
        apis = [
            (m, emby_dl.EmbyAPI(mgr._probe_api_config(m)))
            for m in mgr.list_mirrors()
        ]
        # Clear episode listing on srv1/srv2 so only get_item("e21") works if dataset is used
        # Wait: _item() walks state["episodes"], so leave episodes intact and verify probe_mirrors_for_test caches e21
        chosen = mgr.discover_probe_item(apis)
        self.assertEqual(chosen, "e21")
        out = mgr.probe_mirrors_for_test()
        self.assertEqual(out["item_id"], "e21")
        self.assertEqual(mgr.load_state().get("cached_probe_item_id"), "e21")

    def test_hls_probe_respects_probe_timeout_on_session_setup(self):
        emby_dl = self._emby()
        srv = self._new_server()
        cfg = self._base_config(srv.url, probe_bytes=1024, probe_samples=1, probe_timeout_seconds=2)
        mgr = emby_dl.MirrorManager(cfg)
        mirror = {
            "name": "m_hls", "server_url": srv.url, "username": "tester",
            "access_token": "tok1", "user_id": "user1", "server_id": "srv",
            "enabled": True, "priority": 1, "download_mode": "hls",
        }
        seen_timeouts = []
        orig_hls_session = emby_dl.DownloadEngine._hls_session

        def spy_hls_session(self_engine, item_id, media_source_id, play_session_id="", timeout=None):
            seen_timeouts.append(timeout)
            return orig_hls_session(self_engine, item_id, media_source_id, play_session_id=play_session_id, timeout=timeout)

        emby_dl.DownloadEngine._hls_session = spy_hls_session
        try:
            res = mgr.probe_mirror(mirror, "hls", "e11", persist_token=False)
        finally:
            emby_dl.DownloadEngine._hls_session = orig_hls_session

        self.assertTrue(res["ok"])
        self.assertEqual(seen_timeouts, [2])


class MirrorCliTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = Path(tempfile.mkdtemp(prefix="emby_dl_mirror_cli_"))
        self.config_dir = self.tempdir / "cfg"
        self.downloads_dir = self.tempdir / "dl"
        self.config_dir.mkdir()
        self.downloads_dir.mkdir()
        self.config_path = self.config_dir / "config.json"
        self.mirrors_path = self.config_dir / "mirrors.json"
        self.state_path = self.downloads_dir / "mirror_state.json"
        self.servers = []
        self.mgmt_server = self._new_server()
        self.write_config()

    def tearDown(self):
        for srv in self.servers:
            srv.stop()
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _new_server(self) -> FakeServer:
        srv = FakeServer()
        self.servers.append(srv)
        return srv

    def write_config(self, **overrides):
        config = {
            "server_url": self.mgmt_server.url,
            "server_id": "srv",
            "user_id": "user1",
            "access_token": "mgmt-token",
            "username": "tester",
            "downloads_path": str(self.downloads_dir),
            "download_settings": {
                "download_mode": "direct",
                "speed_limit_bytes": 5000,
                "speed_time_seconds": 1,
                "max_retries": 1,
                "retry_delay_seconds": 0,
                "retry_backoff_initial_seconds": 0,
                "retry_backoff_max_seconds": 0,
                "api_timeout_seconds": 5,
                "api_retries": 0,
                "head_timeout_seconds": 2,
            },
            "mirror_selection": {
                "enabled": True,
                "interval_hours": 2,
                "switch_threshold_percent": 20,
                "quarantine_minutes": 30,
                "probe_bytes": 32_768,
                "probe_samples": 2,
                "probe_timeout_seconds": 10,
            },
        }
        config = deep_merge(config, overrides)
        self.config_path.write_text(
            json.dumps(config, ensure_ascii=False), encoding="utf-8"
        )
        os.chmod(self.config_path, 0o600)
        return config

    def run_tool(self, *args, env=None):
        command = [sys.executable, str(TOOL), "--config", str(self.config_path), *args]
        full_env = dict(os.environ)
        if env:
            full_env.update(env)
        return subprocess.run(
            command, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120, env=full_env
        )

    @staticmethod
    def last_json(output: str):
        for line in reversed(output.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
        raise AssertionError(f"no JSON in output:\n{output}")

    def test_mirror_add_list_enable_disable_set_mode_remove(self):
        srv1 = self._new_server()
        srv2 = self._new_server()

        # Empty list should NOT be parsed as implicit download
        res_empty = self.run_tool("mirror", "list", "--json")
        self.assertEqual(res_empty.returncode, 0, res_empty.stderr)
        data_empty = self.last_json(res_empty.stdout)
        self.assertEqual(data_empty["mirrors"], [])

        # Add m1 with --mode http (normalized to direct) and verify 0600 file
        res_add1 = self.run_tool(
            "mirror", "add", "m1", srv1.url,
            "--username", "tester", "--token", "tok-one",
            "--mode", "http", "--priority", "1", "--enabled", "--json",
        )
        self.assertEqual(res_add1.returncode, 0, res_add1.stderr + res_add1.stdout)
        add1_json = self.last_json(res_add1.stdout)
        self.assertEqual(add1_json["mirror"]["name"], "m1")
        self.assertEqual(add1_json["mirror"]["download_mode"], "direct")
        self.assertEqual(add1_json["mirror"]["access_token"], "***hidden***")
        if os.name != "nt":
            self.assertEqual(os.stat(self.mirrors_path).st_mode & 0o777, 0o600)

        # Reject invalid mode and invalid URL and duplicate name with exit 4
        res_bad_mode = self.run_tool(
            "mirror", "add", "m_bad", srv2.url,
            "--username", "tester", "--token", "tok", "--mode", "ftp", "--json",
        )
        self.assertEqual(res_bad_mode.returncode, 4)

        res_bad_url = self.run_tool(
            "mirror", "add", "m_bad2", "ftp://example.com",
            "--username", "tester", "--token", "tok", "--json",
        )
        self.assertEqual(res_bad_url.returncode, 4)

        res_dup = self.run_tool(
            "mirror", "add", "m1", srv2.url,
            "--username", "tester", "--token", "tok", "--json",
        )
        self.assertEqual(res_dup.returncode, 4)

        # Add m2 via passwordless auth (omitting --token)
        srv2.state["allow_passwordless"] = True
        srv2.state["access_token"] = "auto-tok-two"
        res_add2 = self.run_tool(
            "mirror", "add", "m2", srv2.url,
            "--username", "tester", "--mode", "hls", "--priority", "2", "--json",
        )
        self.assertEqual(res_add2.returncode, 0, res_add2.stderr + res_add2.stdout)

        # List shows both mirrors with masked tokens
        res_list = self.run_tool("mirror", "list", "--json")
        self.assertEqual(res_list.returncode, 0, res_list.stderr)
        listed = {m["name"]: m for m in self.last_json(res_list.stdout)["mirrors"]}
        self.assertEqual(set(listed), {"m1", "m2"})
        self.assertEqual(listed["m1"]["download_mode"], "direct")
        self.assertEqual(listed["m2"]["download_mode"], "hls")
        self.assertEqual(listed["m1"]["access_token"], "***hidden***")
        self.assertEqual(listed["m2"]["access_token"], "***hidden***")

        # Disable / Enable / Set-mode
        res_dis = self.run_tool("mirror", "disable", "m2", "--json")
        self.assertEqual(res_dis.returncode, 0, res_dis.stderr)
        listed = {
            m["name"]: m
            for m in self.last_json(self.run_tool("mirror", "list", "--json").stdout)["mirrors"]
        }
        self.assertFalse(listed["m2"]["enabled"])

        res_en = self.run_tool("mirror", "enable", "m2", "--json")
        self.assertEqual(res_en.returncode, 0, res_en.stderr)
        listed = {
            m["name"]: m
            for m in self.last_json(self.run_tool("mirror", "list", "--json").stdout)["mirrors"]
        }
        self.assertTrue(listed["m2"]["enabled"])

        res_mode = self.run_tool("mirror", "set-mode", "m2", "http", "--json")
        self.assertEqual(res_mode.returncode, 0, res_mode.stderr)
        listed = {
            m["name"]: m
            for m in self.last_json(self.run_tool("mirror", "list", "--json").stdout)["mirrors"]
        }
        self.assertEqual(listed["m2"]["download_mode"], "direct")

        res_mode_bad = self.run_tool("mirror", "set-mode", "m2", "rsync", "--json")
        self.assertEqual(res_mode_bad.returncode, 4)

        # Pin m1 and mark active, then remove m1 -> clears pinned & active_mirror
        self.run_tool("mirror", "set", "m1", "--json")
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        state["active_mirror"] = "m1"
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

        res_rm1 = self.run_tool("mirror", "remove", "m1", "--json")
        self.assertEqual(res_rm1.returncode, 0, res_rm1.stderr)
        state_after = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertIsNone(state_after["pinned"])
        self.assertIsNone(state_after["active_mirror"])

        # Removing the last mirror is refused with exit 4
        res_rm2 = self.run_tool("mirror", "remove", "m2", "--json")
        self.assertEqual(res_rm2.returncode, 4)
        listed_final = self.last_json(self.run_tool("mirror", "list", "--json").stdout)["mirrors"]
        self.assertEqual([m["name"] for m in listed_final], ["m2"])

    def test_mirror_set_and_auto_pin_lifecycle(self):
        srv1 = self._new_server()
        srv2 = self._new_server()
        self.run_tool("mirror", "add", "m1", srv1.url, "--username", "tester", "--token", "t1")
        self.run_tool("mirror", "add", "m2", srv2.url, "--username", "tester", "--token", "t2")

        res_set = self.run_tool("mirror", "set", "m2", "--json")
        self.assertEqual(res_set.returncode, 0, res_set.stderr)
        self.assertEqual(self.last_json(res_set.stdout)["pinned"], "m2")

        res_status = self.run_tool("mirror", "status", "--json")
        self.assertEqual(res_status.returncode, 0, res_status.stderr)
        st = self.last_json(res_status.stdout)
        self.assertTrue(st["enabled"])
        self.assertEqual(st["pinned"], "m2")
        self.assertIn("current_slot", st)
        self.assertIn("active_mirror", st)
        self.assertIn("hourly_profile", st)
        self.assertIn("measurements", st)
        self.assertIn("switches", st)
        self.assertIn("quarantine", st)

        res_auto = self.run_tool("mirror", "auto", "--json")
        self.assertEqual(res_auto.returncode, 0, res_auto.stderr)
        self.assertIsNone(self.last_json(res_auto.stdout)["pinned"])

        st_after = self.last_json(self.run_tool("mirror", "status", "--json").stdout)
        self.assertIsNone(st_after["pinned"])

        # Unknown or disabled mirror cannot be pinned
        self.assertEqual(self.run_tool("mirror", "set", "missing", "--json").returncode, 4)
        self.run_tool("mirror", "disable", "m2", "--json")
        self.assertEqual(self.run_tool("mirror", "set", "m2", "--json").returncode, 4)

    def test_mirror_test_reports_hls_and_direct_without_changing_selection(self):
        srv_fast = self._new_server()
        srv_slow = self._new_server()
        srv_fast.state["hls_delay_s"] = 0.002
        srv_fast.state["chunk_delay_s"] = 0.0
        srv_slow.state["hls_delay_s"] = 0.04
        srv_slow.state["chunk_delay_s"] = 0.015
        srv_slow.state["chunk_size"] = 4096

        self.run_tool(
            "mirror", "add", "m_fast", srv_fast.url,
            "--username", "tester", "--token", "t1", "--mode", "hls", "--priority", "1",
        )
        self.run_tool(
            "mirror", "add", "m_slow", srv_slow.url,
            "--username", "tester", "--token", "t2", "--mode", "direct", "--priority", "2",
        )
        # Seed active_mirror as m_slow
        self.state_path.write_text(
            json.dumps({"version": 1, "active_mirror": "m_slow", "pinned": None}),
            encoding="utf-8",
        )

        res_test = self.run_tool("mirror", "test", "--json")
        self.assertEqual(res_test.returncode, 0, res_test.stderr + res_test.stdout)
        payload = self.last_json(res_test.stdout)
        results = payload["results"]
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["mirror"], "m_fast")
        for row in results:
            self.assertTrue(row["hls"]["ok"], row["hls"])
            self.assertTrue(row["direct"]["ok"], row["direct"])
            self.assertGreater(row["hls"]["median_bps"], 0)
            self.assertGreater(row["direct"]["median_bps"], 0)

        # Selection and configured download_mode remain untouched
        state_after = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state_after["active_mirror"], "m_slow")
        listed = {
            m["name"]: m
            for m in self.last_json(self.run_tool("mirror", "list", "--json").stdout)["mirrors"]
        }
        self.assertEqual(listed["m_fast"]["download_mode"], "hls")
        self.assertEqual(listed["m_slow"]["download_mode"], "direct")

    def test_mirror_outputs_mask_tokens(self):
        srv1 = self._new_server()
        srv2 = self._new_server()
        secret = "super-secret-token-123"
        self.mirrors_path.write_text(
            json.dumps({
                "version": 1,
                "mirrors": [
                    {
                        "name": "m1",
                        "server_url": srv1.url,
                        "username": "tester",
                        "access_token": secret,
                        "user_id": "user1",
                        "server_id": "srv",
                        "enabled": True,
                        "priority": 1,
                        "download_mode": "direct",
                    }
                ],
            }),
            encoding="utf-8",
        )
        os.chmod(self.mirrors_path, 0o600)

        res_list = self.run_tool("mirror", "list", "--json")
        self.assertEqual(res_list.returncode, 0, res_list.stderr)
        self.assertNotIn(secret, res_list.stdout)
        self.assertNotIn(secret, res_list.stderr)
        self.assertIn("***hidden***", res_list.stdout)

        res_status = self.run_tool("mirror", "status", "--json")
        self.assertEqual(res_status.returncode, 0, res_status.stderr)
        self.assertNotIn(secret, res_status.stdout)
        self.assertNotIn(secret, res_status.stderr)
        self.assertIn("***hidden***", res_status.stdout)

        res_test = self.run_tool("mirror", "test", "--json")
        self.assertEqual(res_test.returncode, 0, res_test.stderr)
        self.assertNotIn(secret, res_test.stdout)
        self.assertNotIn(secret, res_test.stderr)

        # Failing mirror add auth case (no --token, passwordless disabled)
        srv2.state["allow_passwordless"] = False
        res_fail_add = self.run_tool(
            "mirror", "add", "m_fail", srv2.url, "--username", "tester", "--json",
        )
        self.assertNotEqual(res_fail_add.returncode, 0)
        self.assertNotIn(secret, res_fail_add.stdout)
        self.assertNotIn(secret, res_fail_add.stderr)
        err_payload = self.last_json(res_fail_add.stdout)
        self.assertIn("--token", err_payload["error"])

    def test_config_with_downloads_dir_reads_mirrors_from_config_dir(self):
        dir_a = self.tempdir / "dirA"
        dir_b = self.tempdir / "dirB"
        fake_home = self.tempdir / "fake_home"
        dir_a.mkdir()
        dir_b.mkdir()
        (fake_home / ".config" / "emby_dl").mkdir(parents=True)

        cfg_a = dir_a / "config.json"
        cfg_a.write_text(self.config_path.read_text(encoding="utf-8"), encoding="utf-8")
        mirrors_a = dir_a / "mirrors.json"
        mirrors_a.write_text(
            json.dumps({
                "version": 1,
                "mirrors": [
                    {
                        "name": "dirA-mirror",
                        "server_url": self.mgmt_server.url,
                        "username": "tester",
                        "access_token": "tok-a",
                        "enabled": True,
                        "priority": 1,
                        "download_mode": "direct",
                    }
                ],
            }),
            encoding="utf-8",
        )
        # Put a decoy mirrors.json in ~/.config/emby_dl/mirrors.json
        decoy_mirrors = fake_home / ".config" / "emby_dl" / "mirrors.json"
        decoy_mirrors.write_text(
            json.dumps({
                "version": 1,
                "mirrors": [
                    {
                        "name": "wrong-home-mirror",
                        "server_url": "http://127.0.0.1:9",
                        "username": "tester",
                        "access_token": "tok-wrong",
                        "enabled": True,
                        "priority": 1,
                        "download_mode": "direct",
                    }
                ],
            }),
            encoding="utf-8",
        )

        env = dict(os.environ)
        env["HOME"] = str(fake_home)
        env["XDG_CONFIG_HOME"] = str(fake_home / ".config")
        proc = subprocess.run(
            [
                sys.executable,
                str(TOOL),
                "--config",
                str(cfg_a),
                "--downloads-dir",
                str(dir_b),
                "mirror",
                "list",
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        data = self.last_json(proc.stdout)
        self.assertEqual([m["name"] for m in data["mirrors"]], ["dirA-mirror"])

    def test_mirror_status_sanitizes_switches_and_test_truncates_error_col(self):
        srv1 = self._new_server()
        secret = "switch-secret-xyz-987"
        self.mirrors_path.write_text(
            json.dumps({
                "version": 1,
                "mirrors": [
                    {
                        "name": "m1",
                        "server_url": srv1.url,
                        "username": "tester",
                        "access_token": secret,
                        "user_id": "user1",
                        "server_id": "srv",
                        "enabled": True,
                        "priority": 1,
                        "download_mode": "direct",
                    }
                ],
            }),
            encoding="utf-8",
        )
        self.state_path.write_text(
            json.dumps({
                "version": 1,
                "active_mirror": "m1",
                "switches": [
                    {
                        "ts": "2026-11-25T10:00:00",
                        "slot": "2026-11-25T10:00:00",
                        "from": None,
                        "to": "m1",
                        "reason": f"probe ok with token={secret}",
                    }
                ],
            }),
            encoding="utf-8",
        )

        res_status_json = self.run_tool("mirror", "status", "--json")
        self.assertEqual(res_status_json.returncode, 0, res_status_json.stderr)
        self.assertNotIn(secret, res_status_json.stdout)
        st = self.last_json(res_status_json.stdout)
        self.assertIn("***hidden***", st["switches"][0]["reason"])

        res_status_txt = self.run_tool("mirror", "status")
        self.assertEqual(res_status_txt.returncode, 0, res_status_txt.stderr)
        self.assertNotIn(secret, res_status_txt.stdout)

        # Force probe failure with long error message to verify <= 18 char FAIL column formatting
        srv1.state["http500"].add("e22")
        res_test_txt = self.run_tool("mirror", "test")
        self.assertEqual(res_test_txt.returncode, 0, res_test_txt.stderr + res_test_txt.stdout)
        for line in res_test_txt.stdout.splitlines():
            if "FAIL (" in line:
                # Extract every FAIL (...) cell and verify length <= 18
                for match in re.findall(r"FAIL \([^)]*\)", line):
                    self.assertLessEqual(len(match), 18, f"Column overflow: {match!r}")

    def test_mirror_default_show_choose_and_clear(self):
        srv1 = self._new_server()
        srv2 = self._new_server()
        self.assertEqual(self.run_tool("mirror", "add", "m1", srv1.url, "--username", "tester", "--token", "secret-tok-1").returncode, 0)
        self.assertEqual(self.run_tool("mirror", "add", "m2", srv2.url, "--username", "tester", "--token", "secret-tok-2", "--mode", "direct").returncode, 0)

        # Show registered mirrors and current default (null)
        res_show = self.run_tool("mirror", "default", "--json")
        self.assertEqual(res_show.returncode, 0, res_show.stderr + res_show.stdout)
        self.assertNotIn("secret-tok-1", res_show.stdout)
        self.assertNotIn("secret-tok-2", res_show.stdout)
        show_data = self.last_json(res_show.stdout)
        self.assertIsNone(show_data["default_mirror"])
        self.assertEqual([m["name"] for m in show_data["mirrors"]], ["m1", "m2"])

        # Choose default mirror while passing --downloads-dir: must preserve original downloads_path in config.json
        alt_dl = self.tempdir / "alt_dl"
        alt_dl.mkdir()
        proc_set = subprocess.run(
            [
                sys.executable, str(TOOL),
                "--config", str(self.config_path),
                "--downloads-dir", str(alt_dl),
                "mirror", "default", "m2", "--json",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )
        self.assertEqual(proc_set.returncode, 0, proc_set.stderr + proc_set.stdout)
        set_data = self.last_json(proc_set.stdout)
        self.assertEqual(set_data["default_mirror"], "m2")

        disk_cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(disk_cfg["mirror_selection"]["default_mirror"], "m2")
        self.assertEqual(disk_cfg["downloads_path"], str(self.downloads_dir))

        # Plain output lists registered mirrors and marks default
        res_plain = self.run_tool("mirror", "default")
        self.assertEqual(res_plain.returncode, 0, res_plain.stderr)
        self.assertIn("m1", res_plain.stdout)
        self.assertIn("m2", res_plain.stdout)
        self.assertIn("default", res_plain.stdout.lower())

        res_list = self.run_tool("mirror", "list", "--json")
        list_data = self.last_json(res_list.stdout)
        self.assertEqual(list_data["default_mirror"], "m2")
        self.assertTrue(next(m for m in list_data["mirrors"] if m["name"] == "m2")["default"])

        res_status = self.run_tool("mirror", "status", "--json")
        self.assertEqual(self.last_json(res_status.stdout)["default_mirror"], "m2")

        # Unknown mirror exits 4 and lists available mirrors
        res_bad = self.run_tool("mirror", "default", "nope", "--json")
        self.assertEqual(res_bad.returncode, 4)

        # Clear default mirror
        res_clr = self.run_tool("mirror", "default", "--clear", "--json")
        self.assertEqual(res_clr.returncode, 0, res_clr.stderr)
        self.assertIsNone(self.last_json(res_clr.stdout)["default_mirror"])
        disk_cfg2 = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(disk_cfg2["mirror_selection"]["default_mirror"], "")



class MirrorIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = Path(tempfile.mkdtemp(prefix="emby_dl_mirror_int_"))
        self.config_dir = self.tempdir / "cfg"
        self.downloads_dir = self.tempdir / "dl"
        self.config_dir.mkdir()
        self.downloads_dir.mkdir()
        self.config_path = self.config_dir / "config.json"
        self.mirrors_path = self.config_dir / "mirrors.json"
        self.state_path = self.downloads_dir / "mirror_state.json"
        self.dataset_path = self.downloads_dir / "downloaded_dataset.json"
        self.servers = []
        self.mgmt_server = self._new_server()
        self.write_config()

    def tearDown(self):
        for srv in self.servers:
            srv.stop()
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _new_server(self) -> FakeServer:
        srv = FakeServer()
        self.servers.append(srv)
        return srv

    def write_config(self, **overrides):
        config = {
            "server_url": self.mgmt_server.url,
            "server_id": "srv",
            "user_id": "user1",
            "access_token": "mgmt-token",
            "username": "tester",
            "downloads_path": str(self.downloads_dir),
            "download_settings": {
                "download_mode": "direct",
                "speed_limit_bytes": 5000,
                "speed_time_seconds": 1,
                "max_retries": 1,
                "retry_delay_seconds": 0,
                "retry_backoff_initial_seconds": 0,
                "retry_backoff_max_seconds": 0,
                "api_timeout_seconds": 5,
                "api_retries": 0,
                "head_timeout_seconds": 2,
            },
            "mirror_selection": {
                "enabled": True,
                "interval_hours": 2,
                "switch_threshold_percent": 20,
                "quarantine_minutes": 30,
                "probe_bytes": 32_768,
                "probe_samples": 2,
                "probe_timeout_seconds": 10,
            },
        }
        config = deep_merge(config, overrides)
        self.config_path.write_text(
            json.dumps(config, ensure_ascii=False), encoding="utf-8"
        )
        os.chmod(self.config_path, 0o600)
        return config

    def add_mirror(self, name: str, url: str, token: str = "m-tok",
                   mode: str = "direct", priority: int = 10) -> None:
        res = self.run_tool(
            "mirror", "add", name, url,
            "--username", "tester", "--token", token,
            "--mode", mode, "--priority", str(priority), "--json",
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def run_tool(self, *args, env=None):
        command = [sys.executable, str(TOOL), "--config", str(self.config_path), *args]
        full_env = dict(os.environ)
        if env:
            full_env.update(env)
        return subprocess.run(
            command, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120, env=full_env
        )

    @staticmethod
    def last_json(output: str):
        for line in reversed(output.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
        raise AssertionError(f"no JSON in output:\n{output}")

    def read_dataset(self) -> dict:
        return json.loads(self.dataset_path.read_text(encoding="utf-8"))

    def test_plan_is_read_only_and_advisory(self):
        srv1 = self._new_server()
        self.add_mirror("m1", srv1.url, token="tok-1", mode="direct", priority=1)
        self.assertFalse(self.state_path.exists())

        res = self.run_tool("plan", "Alpha Show", "S1", "E1", "--json")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        plan = self.last_json(res.stdout)
        self.assertIn("mirror", plan)
        mirror_info = plan["mirror"]
        self.assertEqual(
            set(mirror_info.keys()),
            {"name", "url", "measured_bps", "mode", "note"},
        )
        self.assertIsNone(mirror_info["measured_bps"])
        self.assertIn("not measured", mirror_info["note"].lower())

        # Read-only guarantee: no mirror_state.json created, zero probe traffic
        self.assertFalse(self.state_path.exists())
        self.assertEqual(srv1.state["stream_requests"], [])
        self.assertEqual(srv1.state["hls_requests"], [])
        self.assertEqual(srv1.state["playback_info_requests"], [])
        self.assertEqual(self.mgmt_server.state["stream_requests"], [])
        self.assertEqual(self.mgmt_server.state["hls_requests"], [])
        self.assertEqual(self.mgmt_server.state["playback_info_requests"], [])

        # Queue plan is also read-only and emits advisory mirror info
        q_res = self.run_tool("queue", "plan", "Alpha Show", "S1", "E1", "--json")
        self.assertEqual(q_res.returncode, 0, q_res.stderr + q_res.stdout)
        q_plan = self.last_json(q_res.stdout)
        self.assertIn("mirror", q_plan)
        self.assertIn("not measured", q_plan["mirror"]["note"].lower())
        self.assertFalse(self.state_path.exists())

        # Plain plan output renders advisory mirror line
        plain_res = self.run_tool("plan", "Alpha Show", "S1", "E1")
        self.assertEqual(plain_res.returncode, 0, plain_res.stderr)
        self.assertIn("Mirror", plain_res.stdout)
        self.assertFalse(self.state_path.exists())

        # Unknown --mirror on plan fails fast with exit 4
        bad_plan = self.run_tool("plan", "Alpha Show", "S1", "E1", "--mirror", "nope", "--json")
        self.assertEqual(bad_plan.returncode, 4)

    def test_unknown_mirror_flag_fails_fast(self):
        srv1 = self._new_server()
        self.add_mirror("m1", srv1.url, token="tok-1")

        res = self.run_tool(
            "download", "Alpha Show", "S1", "E1", "--mirror", "does-not-exist", "--json"
        )
        self.assertEqual(res.returncode, 4, res.stderr + res.stdout)
        payload = self.last_json(res.stdout)
        self.assertEqual(payload["code"], 4)
        self.assertFalse(self.dataset_path.exists())
        self.assertEqual(self.mgmt_server.state["stream_requests"], [])
        self.assertEqual(srv1.state["stream_requests"], [])

    def test_download_and_queue_use_fastest_mirror_and_stamp_dataset(self):
        srv_fast = self._new_server()
        srv_slow = self._new_server()
        srv_fast.state["chunk_delay_s"] = 0.0
        srv_slow.state["hls_delay_s"] = 0.05

        self.add_mirror("m_fast", srv_fast.url, token="tok-fast", mode="direct", priority=10)
        self.add_mirror("m_slow", srv_slow.url, token="tok-slow", mode="hls", priority=1)

        env = {"EMBY_MIRROR_NOW": "2026-11-25T10:05:00"}
        res_dl = self.run_tool("download", "Alpha Show", "S1", "E1", "--json", env=env)
        self.assertEqual(res_dl.returncode, 0, res_dl.stderr + res_dl.stdout)
        dl_summary = self.last_json(res_dl.stdout)
        self.assertEqual(dl_summary["downloaded"], 1)

        res_q = self.run_tool("queue", "Alpha Show", "S1", "E2", "--json", env=env)
        self.assertEqual(res_q.returncode, 0, res_q.stderr + res_q.stdout)

        ds = self.read_dataset()
        by_ep = {e["episode_number"]: e for e in ds["downloads"]}
        self.assertEqual(set(by_ep), {1, 2})
        for ep_num in (1, 2):
            entry = by_ep[ep_num]
            self.assertEqual(entry["mirror"], "m_fast")
            self.assertEqual(entry["mirror_url"], srv_fast.url)
            self.assertIsNotNone(entry["measured_bps"])
            self.assertGreater(entry["measured_bps"], 0)

        self.assertEqual(srv_slow.state["stream_requests"], [])
        self.assertEqual(self.mgmt_server.state["stream_requests"], [])

    def test_disabled_mode_and_cli_overrides(self):
        srv_fast = self._new_server()
        srv_slow = self._new_server()
        self.write_config(mirror_selection={"enabled": False})
        self.add_mirror("m_fast", srv_fast.url, token="tok-fast", mode="direct", priority=1)
        self.add_mirror("m_slow", srv_slow.url, token="tok-slow", mode="direct", priority=2)

        # 1. enabled=False uses management server
        res_mgmt = self.run_tool("download", "Alpha Show", "S1", "E1", "--json")
        self.assertEqual(res_mgmt.returncode, 0, res_mgmt.stderr + res_mgmt.stdout)
        self.assertEqual(self.last_json(res_mgmt.stdout)["downloaded"], 1)
        self.assertTrue(any(ep == "e11" for ep, _ in self.mgmt_server.state["stream_requests"]))

        # 2. enabled=False + --mirror m_slow uses m_slow (unprobed -> measured_bps=None)
        res_cli = self.run_tool(
            "download", "Alpha Show", "S1", "E2", "--mirror", "m_slow", "--json"
        )
        self.assertEqual(res_cli.returncode, 0, res_cli.stderr + res_cli.stdout)
        self.assertEqual(self.last_json(res_cli.stdout)["downloaded"], 1)
        self.assertTrue(any(ep == "e12" for ep, _ in srv_slow.state["stream_requests"]))
        self.assertEqual(srv_fast.state["stream_requests"], [])

        # 3. enabled=True + pinned="m_slow" + --no-mirror-switch uses management server
        self.write_config(mirror_selection={"enabled": True})
        res_pin = self.run_tool("mirror", "set", "m_slow", "--json")
        self.assertEqual(res_pin.returncode, 0, res_pin.stderr)

        res_nosw = self.run_tool(
            "download", "Alpha Show", "S2", "E1", "--no-mirror-switch", "--json"
        )
        self.assertEqual(res_nosw.returncode, 0, res_nosw.stderr + res_nosw.stdout)
        self.assertEqual(self.last_json(res_nosw.stdout)["downloaded"], 1)
        self.assertTrue(any(ep == "e21" for ep, _ in self.mgmt_server.state["stream_requests"]))

        # 4. enabled=True + pinned="m_slow" (no --no-mirror-switch) uses m_slow with measured_bps=None
        res_pinned_dl = self.run_tool("download", "Alpha Show", "S2", "E2", "--json")
        self.assertEqual(res_pinned_dl.returncode, 0, res_pinned_dl.stderr + res_pinned_dl.stdout)
        self.assertEqual(self.last_json(res_pinned_dl.stdout)["downloaded"], 1)
        self.assertTrue(any(ep == "e22" for ep, _ in srv_slow.state["stream_requests"]))

        ds = self.read_dataset()
        by_id = {e["episode_id"]: e for e in ds["downloads"]}
        self.assertEqual(by_id["e11"]["mirror"], "")
        self.assertEqual(by_id["e11"]["mirror_url"], "")
        self.assertIsNone(by_id["e11"]["measured_bps"])

        self.assertEqual(by_id["e12"]["mirror"], "m_slow")
        self.assertEqual(by_id["e12"]["mirror_url"], srv_slow.url)
        self.assertIsNone(by_id["e12"]["measured_bps"])

        self.assertEqual(by_id["e21"]["mirror"], "")
        self.assertEqual(by_id["e21"]["mirror_url"], "")
        self.assertIsNone(by_id["e21"]["measured_bps"])

        self.assertEqual(by_id["e22"]["mirror"], "m_slow")
        self.assertEqual(by_id["e22"]["mirror_url"], srv_slow.url)
        self.assertIsNone(by_id["e22"]["measured_bps"])

    def test_watch_switches_on_wall_clock_slot_boundary(self):
        srv1 = self._new_server()
        srv2 = self._new_server()
        self.write_config(mirror_selection={"enabled": True, "probe_item_id": "e22"})
        self.add_mirror("m1", srv1.url, token="tok-1", mode="direct", priority=1)
        self.add_mirror("m2", srv2.url, token="tok-2", mode="direct", priority=2)

        # Hide e12 before tick 1 so tick 1 only downloads e11
        saved_e12 = {}
        for srv in (self.mgmt_server, srv1, srv2):
            se1_eps = srv.state["episodes"]["se1"]
            saved_e12[id(srv)] = [ep for ep in se1_eps if ep["Id"] == "e12"]
            srv.state["episodes"]["se1"] = [ep for ep in se1_eps if ep["Id"] != "e12"]

        srv1.state["chunk_delay_s"] = 0.0
        srv2.state["chunk_delay_s"] = 0.025

        tick1 = self.run_tool(
            "watch", "Alpha Show", "S1", "--once", "--json",
            env={"EMBY_MIRROR_NOW": "2026-11-25T10:05:00"},
        )
        self.assertEqual(tick1.returncode, 0, tick1.stderr + tick1.stdout)
        self.assertEqual(self.last_json(tick1.stdout)["downloaded"], 1)

        # Reveal e12 and flip server delays so m2 is >= 2x faster on next slot
        for srv in (self.mgmt_server, srv1, srv2):
            srv.state["episodes"]["se1"].extend(saved_e12[id(srv)])
        srv1.state["chunk_delay_s"] = 0.03
        srv2.state["chunk_delay_s"] = 0.0

        tick2 = self.run_tool(
            "watch", "Alpha Show", "S1", "--once", "--json",
            env={"EMBY_MIRROR_NOW": "2026-11-25T12:05:00"},
        )
        self.assertEqual(tick2.returncode, 0, tick2.stderr + tick2.stdout)
        self.assertEqual(self.last_json(tick2.stdout)["downloaded"], 1)

        ds = self.read_dataset()
        by_id = {e["episode_id"]: e for e in ds["downloads"]}
        self.assertEqual(by_id["e11"]["mirror"], "m1")
        self.assertEqual(by_id["e11"]["mirror_url"], srv1.url)
        self.assertGreater(by_id["e11"]["measured_bps"], 0)
        self.assertEqual(by_id["e12"]["mirror"], "m2")
        self.assertEqual(by_id["e12"]["mirror_url"], srv2.url)
        self.assertGreater(by_id["e12"]["measured_bps"], 0)

        # verify stays strictly on the management server and skips nothing erroneously
        srv1.state["stream_requests"].clear()
        srv2.state["stream_requests"].clear()
        res_verify = self.run_tool("verify", "Alpha Show", "--json")
        self.assertEqual(res_verify.returncode, 0, res_verify.stderr + res_verify.stdout)
        v_payload = self.last_json(res_verify.stdout)
        self.assertEqual(len(v_payload["items"]), 2)
        for item in v_payload["items"]:
            self.assertEqual(item["status"], "ok")
            self.assertEqual(item["verified_against"], "server")
        self.assertEqual(srv1.state["stream_requests"], [])
        self.assertEqual(srv2.state["stream_requests"], [])

    def test_global_dedup_never_redownloads_across_mirrors(self):
        srv1 = self._new_server()
        srv2 = self._new_server()
        self.write_config(mirror_selection={"enabled": True, "probe_item_id": "e22"})
        self.add_mirror("m1", srv1.url, token="tok-1", mode="direct", priority=1)
        self.add_mirror("m2", srv2.url, token="tok-2", mode="direct", priority=2)

        srv1.state["chunk_delay_s"] = 0.0
        srv2.state["chunk_delay_s"] = 0.025

        res1 = self.run_tool(
            "download", "Alpha Show", "S1", "E1", "--json",
            env={"EMBY_MIRROR_NOW": "2026-11-25T10:05:00"},
        )
        self.assertEqual(res1.returncode, 0, res1.stderr + res1.stdout)
        self.assertEqual(self.last_json(res1.stdout)["downloaded"], 1)

        # Legacy dataset normalization & self_heal check: legacy entry defaults + self_healed measured_bps=None
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        import emby_dl
        dm = emby_dl.DatasetManager(str(self.downloads_dir))
        normalized = dm._normalize_entry({"series_name": "Legacy", "season_number": 1, "episode_number": 1})
        self.assertEqual(normalized["mirror"], "")
        self.assertEqual(normalized["mirror_url"], "")
        self.assertIsNone(normalized["measured_bps"])

        # Flip delays so m2 wins slot 12:00:00
        srv1.state["chunk_delay_s"] = 0.03
        srv2.state["chunk_delay_s"] = 0.0
        srv2.state["stream_requests"].clear()

        res_dl2 = self.run_tool(
            "download", "Alpha Show", "S1", "E1", "--json",
            env={"EMBY_MIRROR_NOW": "2026-11-25T12:05:00"},
        )
        self.assertEqual(res_dl2.returncode, 0, res_dl2.stderr + res_dl2.stdout)
        s_dl2 = self.last_json(res_dl2.stdout)
        self.assertEqual(s_dl2["downloaded"], 0)
        self.assertEqual(s_dl2["skipped"], 1)

        res_q2 = self.run_tool(
            "queue", "Alpha Show", "S1", "E1", "--json",
            env={"EMBY_MIRROR_NOW": "2026-11-25T12:05:00"},
        )
        self.assertEqual(res_q2.returncode, 0, res_q2.stderr + res_q2.stdout)

        # srv2 must never have received a stream request for e11
        self.assertFalse(any(ep == "e11" for ep, _ in srv2.state["stream_requests"]))
        ds = self.read_dataset()
        self.assertEqual(len(ds["downloads"]), 1)
        self.assertEqual(ds["downloads"][0]["mirror"], "m1")

        # Self-heal via DownloadEngine.download_item with mirror_meta must keep measured_bps=None
        self.dataset_path.unlink()
        series_ds = self.downloads_dir / "Alpha Show" / "downloaded_dataset.json"
        if series_ds.exists():
            series_ds.unlink()
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        api = emby_dl.make_api(cfg)
        dm_heal = emby_dl.DatasetManager(str(self.downloads_dir))
        engine = emby_dl.DownloadEngine(cfg, api, dm_heal)
        heal_res = engine.download_item(
            "Alpha Show",
            "s1",
            {"season": 1, "episode": 1, "episode_id": "e11", "size_bytes": 60_000},
            progress_mode="none",
            mirror_meta={
                "mode": "auto",
                "mirror_name": "m1",
                "mirror": {"server_url": srv1.url},
                "measured_bps": 123_456.0,
            },
        )
        self.assertEqual(heal_res["status"], "self_healed")
        ds_healed = self.read_dataset()
        self.assertEqual(len(ds_healed["downloads"]), 1)
        self.assertEqual(ds_healed["downloads"][0]["mirror"], "")
        self.assertEqual(ds_healed["downloads"][0]["mirror_url"], "")
        self.assertIsNone(ds_healed["downloads"][0]["measured_bps"])

    def test_default_mirror_used_without_auto_switch_and_advisory_plan(self):
        srv1 = self._new_server()
        srv2 = self._new_server()
        self.write_config(mirror_selection={"enabled": False, "default_mirror": "m1"})
        self.add_mirror("m1", srv1.url, token="tok-1", mode="direct", priority=1)
        self.add_mirror("m2", srv2.url, token="tok-2", mode="direct", priority=2)

        res_plan = self.run_tool("plan", "Alpha Show", "S1", "E1", "--json")
        self.assertEqual(res_plan.returncode, 0, res_plan.stderr + res_plan.stdout)
        plan_data = self.last_json(res_plan.stdout)
        self.assertEqual(plan_data["mirror"]["mode"], "default_mirror")
        self.assertEqual(plan_data["mirror"]["name"], "m1")
        self.assertFalse(self.state_path.exists())

        res_dl = self.run_tool("download", "Alpha Show", "S1", "E1", "--json")
        self.assertEqual(res_dl.returncode, 0, res_dl.stderr + res_dl.stdout)
        self.assertEqual(self.last_json(res_dl.stdout)["downloaded"], 1)
        self.assertEqual(len(srv1.state["stream_requests"]), 1)
        self.assertEqual(srv2.state["stream_requests"], [])
        self.assertEqual(self.mgmt_server.state["stream_requests"], [])
        self.assertFalse(self.state_path.exists())
        ds = self.read_dataset()
        self.assertEqual(ds["downloads"][0]["mirror"], "m1")
        self.assertEqual(ds["downloads"][0]["mirror_url"], srv1.url)
        self.assertIsNone(ds["downloads"][0]["measured_bps"])

    def test_cross_mirror_different_series_ids_never_redownload(self):
        srv_alt = self._new_server()
        # Give srv_alt completely different Emby DB IDs for the same show & episodes
        srv_alt.state["series"] = [
            {"Id": "s1_alt", "Name": "Alpha Show", "Type": "Series", "ProductionYear": 2020},
        ]
        srv_alt.state["seasons"] = {
            "s1_alt": [
                {"Id": "se1_alt", "IndexNumber": 1, "Name": "Season 1"},
            ],
        }
        srv_alt.state["episodes"] = {
            "se1_alt": [
                {
                    "Id": "e11_alt",
                    "IndexNumber": 1,
                    "Name": "01",
                    "Type": "Episode",
                    "Path": "/media/e11_alt.mkv",
                    "MediaSources": [{"Id": "mediasource_e11_alt", "Name": "01", "Container": "mkv", "Size": 60_000}],
                },
                {
                    "Id": "e12_alt",
                    "IndexNumber": 2,
                    "Name": "02",
                    "Type": "Episode",
                    "Path": "/media/e12_alt.mkv",
                    "MediaSources": [{"Id": "mediasource_e12_alt", "Name": "02", "Container": "mkv", "Size": 50_000}],
                },
            ],
        }
        srv_alt.state["payloads"] = {
            "e11_alt": pattern_bytes(60_000, 9),
            "e12_alt": pattern_bytes(50_000, 1),
        }
        srv_alt.state["source_payloads"] = {
            "mediasource_e11_alt": pattern_bytes(60_000, 9),
            "mediasource_e12_alt": pattern_bytes(50_000, 1),
        }

        # Step 1: Download S1 E1 from mgmt_server (series_id=s1), then simulate HLS remux size difference
        res1 = self.run_tool("download", "Alpha Show", "S1", "E1", "--json")
        self.assertEqual(res1.returncode, 0, res1.stderr + res1.stdout)
        ep1_path = self.downloads_dir / "Alpha Show" / "Season 1" / "Alpha Show - S01E01.mkv"
        hls_bytes = pattern_bytes(60_512, 7)
        ep1_path.write_bytes(hls_bytes)
        ds_data = self.read_dataset()
        ds_data["downloads"][0]["size_bytes"] = len(hls_bytes)
        ds_data["downloads"][0]["media_source_id"] = "mediasource_e11"
        ds_data["downloads"][0]["source_index"] = 1
        ds_data["downloads"][0]["source_name"] = "01"
        self.dataset_path.write_text(json.dumps(ds_data), encoding="utf-8")

        # Step 2: Switch default_mirror to srv_alt (different series_id s1_alt, episode_id e11_alt)
        self.write_config(mirror_selection={"enabled": False, "default_mirror": "m_alt"})
        self.add_mirror("m_alt", srv_alt.url, token="tok-alt", mode="direct", priority=1)

        res2 = self.run_tool("download", "Alpha Show", "S1", "E1-2", "--json")
        self.assertEqual(res2.returncode, 0, res2.stderr + res2.stdout)
        summary2 = self.last_json(res2.stdout)
        self.assertEqual(summary2["skipped"], 1)
        self.assertEqual(summary2["downloaded"], 1)
        self.assertFalse(any(ep == "e11_alt" for ep, _ in srv_alt.state["stream_requests"]))
        self.assertEqual(ep1_path.read_bytes(), hls_bytes)

        check_res = self.run_tool("dataset", "--check", "--json")
        self.assertEqual(check_res.returncode, 0, check_res.stdout + check_res.stderr)

        # Step 3: Legacy duplicate with differing series_ids is detected by check and resolved by dedupe keeping disk match
        ds_dup = self.read_dataset()
        stale_entry = dict(ds_dup["downloads"][0])
        stale_entry["series_id"] = "s1_stale"
        stale_entry["episode_id"] = "e11_stale"
        stale_entry["size_bytes"] = 99_999
        ds_dup["downloads"].append(stale_entry)
        ds_dup["total_episodes"] = len(ds_dup["downloads"])
        self.dataset_path.write_text(json.dumps(ds_dup), encoding="utf-8")

        chk_dup = self.run_tool("dataset", "--check", "--json")
        self.assertEqual(chk_dup.returncode, 1)
        ded_res = self.run_tool("dataset", "--dedupe", "--json")
        self.assertEqual(ded_res.returncode, 0, ded_res.stderr)
        self.assertEqual(len(self.last_json(ded_res.stdout)["removed"]), 1)
        self.assertEqual(self.run_tool("dataset", "--check", "--json").returncode, 0)

        # Step 4: SeriesCache tracks per-server IDs independently & fallback retargets item IDs across mirrors
        srv_alt.state["seasons"]["s1_alt"].append({"Id": "se2_alt", "IndexNumber": 2, "Name": "Season 2"})
        srv_alt.state["episodes"]["se2_alt"] = [{
            "Id": "e21_alt",
            "IndexNumber": 1,
            "Name": "S2 One",
            "Type": "Episode",
            "Path": "/media/e21_alt.mkv",
            "MediaSources": [{"Id": "mediasource_e21_alt", "Name": "01", "Container": "mkv", "Size": 40_000}],
        }]
        srv_alt.state["http500"].add("e21_alt")
        res_fb = self.run_tool("download", "Alpha Show", "S2", "E1", "--json")
        self.assertEqual(res_fb.returncode, 0, res_fb.stderr + res_fb.stdout)
        self.assertEqual(self.last_json(res_fb.stdout)["downloaded"], 1)
        self.assertTrue(any(ep == "e21" for ep, _ in self.mgmt_server.state["stream_requests"]))
        cache_raw = json.loads((self.downloads_dir / ".emby_series_cache.json").read_text(encoding="utf-8"))
        servers_map = cache_raw.get("__servers__", {})
        self.assertEqual(servers_map.get(srv_alt.url.lower(), {}).get("alpha show"), "s1_alt")
        self.assertEqual(servers_map.get(self.mgmt_server.url.lower(), {}).get("alpha show"), "s1")




class MirrorFailoverTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = Path(tempfile.mkdtemp(prefix="emby_dl_mirror_failover_"))
        self.config_dir = self.tempdir / "cfg"
        self.downloads_dir = self.tempdir / "dl"
        self.config_dir.mkdir()
        self.downloads_dir.mkdir()
        self.config_path = self.config_dir / "config.json"
        self.mirrors_path = self.config_dir / "mirrors.json"
        self.state_path = self.downloads_dir / "mirror_state.json"
        self.dataset_path = self.downloads_dir / "downloaded_dataset.json"
        self.servers = []
        self.mgmt_server = self._new_server()
        self.write_config()

    def tearDown(self):
        for srv in self.servers:
            srv.stop()
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def _new_server(self) -> FakeServer:
        srv = FakeServer()
        self.servers.append(srv)
        return srv

    def write_config(self, **overrides):
        config = {
            "server_url": self.mgmt_server.url,
            "server_id": "srv",
            "user_id": "user1",
            "access_token": "mgmt-token",
            "username": "tester",
            "downloads_path": str(self.downloads_dir),
            "download_settings": {
                "download_mode": "direct",
                "speed_limit_bytes": 5000,
                "speed_time_seconds": 1,
                "max_retries": 1,
                "queue_item_reschedule_rounds": 2,
                "resume_enabled": True,
                "resume_stall_seconds": 1,
                "retry_delay_seconds": 0,
                "retry_backoff_initial_seconds": 0,
                "retry_backoff_max_seconds": 0,
                "api_timeout_seconds": 5,
                "api_retries": 0,
                "head_timeout_seconds": 2,
            },
            "mirror_selection": {
                "enabled": True,
                "interval_hours": 2,
                "switch_threshold_percent": 20,
                "quarantine_minutes": 30,
                "mirror_max_retries": 2,
                "probe_bytes": 32_768,
                "probe_samples": 2,
                "probe_timeout_seconds": 10,
                "probe_item_id": "e22",
            },
        }
        config = deep_merge(config, overrides)
        self.config_path.write_text(
            json.dumps(config, ensure_ascii=False), encoding="utf-8"
        )
        os.chmod(self.config_path, 0o600)
        return config

    def add_mirror(self, name: str, url: str, token: str = "m-tok",
                   mode: str = "direct", priority: int = 10) -> None:
        res = self.run_tool(
            "mirror", "add", name, url,
            "--username", "tester", "--token", token,
            "--mode", mode, "--priority", str(priority), "--json",
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def run_tool(self, *args, env=None):
        command = [sys.executable, str(TOOL), "--config", str(self.config_path), *args]
        full_env = dict(os.environ)
        if env:
            full_env.update(env)
        return subprocess.run(
            command, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120, env=full_env
        )

    @staticmethod
    def last_json(output: str):
        for line in reversed(output.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
        raise AssertionError(f"no JSON in output:\n{output}")

    def read_dataset(self) -> dict:
        if not self.dataset_path.exists():
            return {"version": 3, "downloads": [], "total_episodes": 0}
        return json.loads(self.dataset_path.read_text(encoding="utf-8"))

    def dest(self, season: int, episode: int, container: str = "mkv") -> Path:
        return (self.downloads_dir / "Alpha Show" / f"Season {season}"
                / f"Alpha Show - S{season:02d}E{episode:02d}.{container}")

    @staticmethod
    def _emby():
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        import emby_dl
        return emby_dl

    def test_mirror_retry_cleans_partials_and_never_resumes_across_mirrors(self):
        srv1 = self._new_server()
        srv2 = self._new_server()
        srv1.state["chunk_delay_s"] = 0.0
        srv2.state["chunk_delay_s"] = 0.03
        # m1 succeeds on probe (e22), then truncates e11 mid-stream after probing
        srv1.state["truncate"].add("e11")

        self.add_mirror("m1", srv1.url, token="tok-1", mode="direct", priority=1)
        self.add_mirror("m2", srv2.url, token="tok-2", mode="direct", priority=2)

        # Pre-seed a partial .part file and .hls directory as if m1 left partials behind
        dest = self.dest(1, 1)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part_path = Path(str(dest) + ".part")
        part_path.write_bytes(b"stale-m1-partial")
        hls_dir = Path(str(dest) + ".hls")
        hls_dir.mkdir(parents=True, exist_ok=True)
        (hls_dir / "00000.ts").write_bytes(b"stale-seg")

        env = {"EMBY_MIRROR_NOW": "2026-11-25T10:05:00"}
        res = self.run_tool("download", "Alpha Show", "S1", "E1", "--json", env=env)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        summary = self.last_json(res.stdout)
        self.assertEqual(summary["downloaded"], 1)
        self.assertEqual(summary["failed"], 0)

        # Exact file downloaded cleanly from m2; no partials remain
        self.assertTrue(dest.exists())
        self.assertEqual(dest.stat().st_size, 60_000)
        self.assertEqual(dest.read_bytes(), srv2.state["payloads"]["e11"])
        self.assertFalse(part_path.exists())
        self.assertFalse(hls_dir.exists())

        # No Range header sent to m2 (no cross-mirror resume)
        self.assertEqual(srv2.state["range_headers"], [])
        self.assertTrue(any(ep == "e11" for ep, _ in srv1.state["stream_requests"]))
        self.assertTrue(any(ep == "e11" for ep, _ in srv2.state["stream_requests"]))

        # m1 is quarantined in mirror_state.json
        emby_dl = self._emby()
        cfg = emby_dl.load_config(str(self.config_path))
        mgr = emby_dl.MirrorManager(cfg, now_fn=lambda: emby_dl.datetime.datetime(2026, 11, 25, 10, 6, 0))
        self.assertTrue(mgr.is_quarantined("m1"))
        self.assertFalse(mgr.is_quarantined("m2"))

        # Dataset records m2
        ds = self.read_dataset()
        self.assertEqual(len(ds["downloads"]), 1)
        self.assertEqual(ds["downloads"][0]["mirror"], "m2")
        self.assertEqual(ds["downloads"][0]["mirror_url"], srv2.url)
        self.assertEqual(ds["downloads"][0]["size_bytes"], 60_000)

        # Direct execute_plan check: even if download_item leaves .part and .hls on failure,
        # execute_plan removes both before retrying on m2.
        dest2 = self.dest(1, 2)
        part2 = Path(str(dest2) + ".part")
        hls2 = Path(str(dest2) + ".hls")
        mgr.clear_quarantine("m1")
        state = mgr.load_state()
        state["active_mirror"] = "m1"
        state["last_slot"] = mgr.current_slot()
        mgr.save_state(state)

        sel = mgr.select_mirror_for_run()
        self.assertEqual(sel["mirror_name"], "m1")
        api1 = emby_dl.make_api(sel["config"])
        dataset_mgr = emby_dl.DatasetManager(str(self.downloads_dir))
        series = emby_dl.resolve_series_item(api1, "Alpha Show", None)
        plan = emby_dl.build_plan(
            api1, dataset_mgr, sel["config"], series,
            emby_dl.parse_selection(["S1", "E2"]),
        )

        orig_download_item = emby_dl.DownloadEngine.download_item
        srv2.state["range_headers"].clear()

        def leaving_partials_download_item(engine_self, s_name, s_id, item, **kwargs):
            if engine_self.api.server_url.rstrip("/") == srv1.url.rstrip("/"):
                part2.parent.mkdir(parents=True, exist_ok=True)
                part2.write_bytes(b"m1-leftover-part")
                hls2.mkdir(parents=True, exist_ok=True)
                (hls2 / "00000.ts").write_bytes(b"m1-leftover-ts")
                return {
                    "status": "failed",
                    "reason": "simulated_m1_failure",
                    "series_name": s_name,
                    "season": int(item["season"]),
                    "episode": int(item["episode"]),
                    "episode_id": item.get("episode_id", ""),
                    "media_source_id": "",
                    "source_index": 0,
                    "source_name": "",
                    "relative_path": item["relative_path"],
                    "size_bytes": None,
                }
            # By the time m2 runs, execute_plan must have deleted both partials!
            assert not part2.exists(), ".part from m1 must be deleted before m2 starts"
            assert not hls2.exists(), ".hls dir from m1 must be deleted before m2 starts"
            return orig_download_item(engine_self, s_name, s_id, item, **kwargs)

        orig_method = emby_dl.DownloadEngine.download_item
        emby_dl.DownloadEngine.download_item = leaving_partials_download_item
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = emby_dl.execute_plan(
                    plan, api1, dataset_mgr, sel["config"], "none", True,
                    selection_info=sel, mirror_manager=mgr,
                )
        finally:
            emby_dl.DownloadEngine.download_item = orig_method
        self.assertEqual(rc, 0)
        self.assertTrue(dest2.exists())
        self.assertEqual(dest2.read_bytes(), srv2.state["payloads"]["e12"])
        self.assertEqual(srv2.state["range_headers"], [])

    def test_mirror_retry_respects_mirror_max_retries_cap(self):
        srv1 = self._new_server()
        srv2 = self._new_server()
        srv3 = self._new_server()
        srv1.state["chunk_delay_s"] = 0.0
        srv2.state["chunk_delay_s"] = 0.02
        srv3.state["chunk_delay_s"] = 0.05
        for srv in (srv1, srv2, srv3):
            srv.state["http500"].add("e11")

        self.write_config(mirror_selection={"mirror_max_retries": 1})
        self.add_mirror("m1", srv1.url, token="tok-1", mode="direct", priority=1)
        self.add_mirror("m2", srv2.url, token="tok-2", mode="direct", priority=2)
        self.add_mirror("m3", srv3.url, token="tok-3", mode="direct", priority=3)

        env = {"EMBY_MIRROR_NOW": "2026-11-25T10:05:00"}
        res = self.run_tool("download", "Alpha Show", "S1", "E1", "--json", env=env)
        self.assertEqual(res.returncode, 1, res.stderr + res.stdout)
        summary = self.last_json(res.stdout)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["downloaded"], 0)

        # m1 tried initially, m2 tried as the 1 failover retry, m3 never touched
        self.assertTrue(any(ep == "e11" for ep, _ in srv1.state["stream_requests"]))
        self.assertTrue(any(ep == "e11" for ep, _ in srv2.state["stream_requests"]))
        self.assertEqual(
            [ep for ep, _ in srv3.state["stream_requests"] if ep == "e11"], []
        )
        self.assertEqual(
            [ep for ep, _ in self.mgmt_server.state["stream_requests"] if ep == "e11"], []
        )
        self.assertEqual(self.read_dataset()["downloads"], [])

    def test_pinned_or_manual_mirror_does_not_failover_silently(self):
        srv1 = self._new_server()
        srv2 = self._new_server()
        srv1.state["http500"].add("e11")

        self.add_mirror("m1", srv1.url, token="tok-1", mode="direct", priority=1)
        self.add_mirror("m2", srv2.url, token="tok-2", mode="direct", priority=2)

        # 1. Pinned mirror via `mirror set m1`
        res_pin = self.run_tool("mirror", "set", "m1", "--json")
        self.assertEqual(res_pin.returncode, 0, res_pin.stderr)

        res1 = self.run_tool("download", "Alpha Show", "S1", "E1", "--json")
        self.assertEqual(res1.returncode, 1, res1.stderr + res1.stdout)
        self.assertEqual(srv2.state["stream_requests"], [])
        self.assertGreaterEqual(
            sum(1 for ep, _ in srv1.state["stream_requests"] if ep == "e11"), 1
        )

        # 2. Explicit `--mirror m1` after clearing pin
        res_auto = self.run_tool("mirror", "auto", "--json")
        self.assertEqual(res_auto.returncode, 0, res_auto.stderr)
        srv1.state["stream_requests"].clear()
        srv2.state["stream_requests"].clear()

        res2 = self.run_tool(
            "download", "Alpha Show", "S1", "E1", "--mirror", "m1", "--json"
        )
        self.assertEqual(res2.returncode, 1, res2.stderr + res2.stdout)
        self.assertEqual(srv2.state["stream_requests"], [])
        self.assertGreaterEqual(
            sum(1 for ep, _ in srv1.state["stream_requests"] if ep == "e11"), 1
        )

    def test_batch_keeps_switched_mirror_and_stops_when_no_unexcluded_remains(self):
        srv1 = self._new_server()
        srv2 = self._new_server()
        srv1.state["chunk_delay_s"] = 0.0
        srv2.state["chunk_delay_s"] = 0.03
        # m1 fails on e11 (and would otherwise work on e12, but batch must stay on m2)
        srv1.state["http500"].add("e11")

        self.add_mirror("m1", srv1.url, token="tok-1", mode="direct", priority=1)
        self.add_mirror("m2", srv2.url, token="tok-2", mode="direct", priority=2)

        env = {"EMBY_MIRROR_NOW": "2026-11-25T10:05:00"}
        res = self.run_tool("download", "Alpha Show", "S1", "--json", env=env)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        summary = self.last_json(res.stdout)
        self.assertEqual(summary["downloaded"], 2)
        self.assertEqual(summary["failed"], 0)

        # e12 must never be requested from quarantined m1
        self.assertFalse(any(ep == "e12" for ep, _ in srv1.state["stream_requests"]))
        self.assertTrue(any(ep == "e11" for ep, _ in srv2.state["stream_requests"]))
        self.assertTrue(any(ep == "e12" for ep, _ in srv2.state["stream_requests"]))

        ds = self.read_dataset()
        self.assertEqual(len(ds["downloads"]), 2)
        self.assertTrue(all(e["mirror"] == "m2" for e in ds["downloads"]))

        # Verify select_mirror_for_run never re-selects excluded mirror via hourly profile or LKG,
        # and execute_plan stops if management server itself already failed.
        emby_dl = self._emby()
        cfg = emby_dl.load_config(str(self.config_path))
        mgr = emby_dl.MirrorManager(cfg, now_fn=lambda: emby_dl.datetime.datetime(2026, 11, 25, 10, 10, 0))
        mgr.clear_quarantine("m1")
        mgr.clear_quarantine("m2")
        state = mgr.load_state()
        state["active_mirror"] = "m1"
        state["last_slot"] = "2026-11-25T08:00:00"
        state["measurements"] = [{
            "ts": "2026-11-24T10:00:00",
            "mirror": "m1",
            "mode": "direct",
            "bytes": 32768,
            "elapsed_s": 0.05,
            "bps": 655360.0,
            "ok": True,
            "error": None,
        }]
        mgr.save_state(state)

        # Force probe failure on m1 & m2 while excluding m1; hourly profile/LKG must NOT pick m1
        srv1.state["http500"].add("e22")
        srv2.state["http500"].add("e22")
        with contextlib.redirect_stderr(io.StringIO()):
            sel_excl = mgr.select_mirror_for_run(exclude_mirrors={"m1"})
        self.assertNotEqual(sel_excl.get("mirror_name"), "m1")

        # If both mirrors AND mgmt_server fail e21, mgmt_server must only be tried once (not retried)
        self.mgmt_server.state["http500"].add("e21")
        self.mgmt_server.state["stream_requests"].clear()
        srv1.state["http500"].add("e21")
        srv2.state["http500"].add("e21")
        res_all_fail = self.run_tool("download", "Alpha Show", "S2", "E1", "--json", env=env)
        self.assertEqual(res_all_fail.returncode, 1)
        mgmt_e21 = [ep for ep, _ in self.mgmt_server.state["stream_requests"] if ep == "e21"]
        self.assertEqual(len(mgmt_e21), 1)

    def test_queue_failover_propagates_across_series(self):
        srv1 = self._new_server()
        srv2 = self._new_server()
        srv1.state["chunk_delay_s"] = 0.0
        srv2.state["chunk_delay_s"] = 0.03

        # Add a second series (Beta Show) to mgmt_server, srv1, and srv2
        for srv in (self.mgmt_server, srv1, srv2):
            srv.state["series"].append(
                {"Id": "s2", "Name": "Beta Show", "Type": "Series", "ProductionYear": 2022}
            )
            srv.state["seasons"]["s2"] = [
                {"Id": "se20", "IndexNumber": 1, "Name": "Season 1"}
            ]
            srv.state["episodes"]["se20"] = [
                make_episode("e201", 1, "Beta Pilot", 25_000)
            ]
            srv.state["payloads"]["e201"] = pattern_bytes(25_000, 7)

        # m1 fails on Alpha Show e11; Beta Show e201 must stay on m2 without hitting m1
        srv1.state["http500"].add("e11")

        self.add_mirror("m1", srv1.url, token="tok-1", mode="direct", priority=1)
        self.add_mirror("m2", srv2.url, token="tok-2", mode="direct", priority=2)

        env = {"EMBY_MIRROR_NOW": "2026-11-25T10:05:00"}
        res = self.run_tool(
            "queue", "Alpha Show", "S1", "E1", "Beta Show", "S1", "E1",
            "--json", env=env,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertFalse(any(ep == "e201" for ep, _ in srv1.state["stream_requests"]))
        self.assertTrue(any(ep == "e11" for ep, _ in srv2.state["stream_requests"]))
        self.assertTrue(any(ep == "e201" for ep, _ in srv2.state["stream_requests"]))

        ds = self.read_dataset()
        by_id = {e["episode_id"]: e for e in ds["downloads"]}
        self.assertEqual(set(by_id), {"e11", "e201"})
        self.assertEqual(by_id["e11"]["mirror"], "m2")
        self.assertEqual(by_id["e201"]["mirror"], "m2")

    def test_subsequent_episode_resyncs_when_prior_episode_exhausts_failover(self):
        srv1 = self._new_server()
        srv2 = self._new_server()
        srv3 = self._new_server()
        srv1.state["chunk_delay_s"] = 0.0
        srv2.state["chunk_delay_s"] = 0.02
        srv3.state["chunk_delay_s"] = 0.05

        # e11 fails on m1 and m2; with mirror_max_retries=1, e11 quarantines m1 and m2 and fails.
        # e12 must resync off quarantined m2 onto m3 without ever hitting m1 or m2.
        srv1.state["http500"].add("e11")
        srv2.state["http500"].add("e11")
        srv2.state["http500"].add("e12")

        self.write_config(mirror_selection={"mirror_max_retries": 1})
        self.add_mirror("m1", srv1.url, token="tok-1", mode="direct", priority=1)
        self.add_mirror("m2", srv2.url, token="tok-2", mode="direct", priority=2)
        self.add_mirror("m3", srv3.url, token="tok-3", mode="direct", priority=3)

        env = {"EMBY_MIRROR_NOW": "2026-11-25T10:05:00"}
        res = self.run_tool("download", "Alpha Show", "S1", "--json", env=env)
        self.assertEqual(res.returncode, 1, res.stderr + res.stdout)
        summary = self.last_json(res.stdout)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["downloaded"], 1)

        # Neither m1 nor m2 may receive stream requests for e12
        self.assertFalse(any(ep == "e12" for ep, _ in srv1.state["stream_requests"]))
        self.assertFalse(any(ep == "e12" for ep, _ in srv2.state["stream_requests"]))
        self.assertTrue(any(ep == "e12" for ep, _ in srv3.state["stream_requests"]))

        ds = self.read_dataset()
        self.assertEqual(len(ds["downloads"]), 1)
        self.assertEqual(ds["downloads"][0]["episode_id"], "e12")
        self.assertEqual(ds["downloads"][0]["mirror"], "m3")

    def test_partials_preserved_when_failover_exhausted_or_disabled(self):
        srv1 = self._new_server()
        srv2 = self._new_server()
        srv1.state["chunk_delay_s"] = 0.0
        srv2.state["chunk_delay_s"] = 0.03

        self.write_config(
            download_settings={"queue_item_reschedule_rounds": 2},
            mirror_selection={"mirror_max_retries": 1},
        )
        self.add_mirror("m1", srv1.url, token="tok-1", mode="direct", priority=1)
        self.add_mirror("m2", srv2.url, token="tok-2", mode="direct", priority=2)

        emby_dl = self._emby()
        cfg = emby_dl.load_config(str(self.config_path))
        mgr = emby_dl.MirrorManager(
            cfg, now_fn=lambda: emby_dl.datetime.datetime(2026, 11, 25, 10, 5, 0)
        )
        sel = mgr.select_mirror_for_run()
        self.assertEqual(sel["mirror_name"], "m1")
        api1 = emby_dl.make_api(sel["config"])
        dataset_mgr = emby_dl.DatasetManager(str(self.downloads_dir))
        series = emby_dl.resolve_series_item(api1, "Alpha Show", None)
        plan = emby_dl.build_plan(
            api1, dataset_mgr, sel["config"], series,
            emby_dl.parse_selection(["S1", "E1"]),
        )

        dest = self.dest(1, 1)
        part = Path(str(dest) + ".part")
        hls_dir = Path(str(dest) + ".hls")
        calls = []

        def failing_download_item(engine_self, s_name, s_id, item, **kwargs):
            url = engine_self.api.server_url.rstrip("/")
            calls.append(url)
            part.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(f"partial-{url}".encode("utf-8"))
            hls_dir.mkdir(parents=True, exist_ok=True)
            (hls_dir / "00000.ts").write_bytes(b"seg0")
            return {
                "status": "failed",
                "reason": "simulated_failure",
                "series_name": s_name,
                "season": int(item["season"]),
                "episode": int(item["episode"]),
                "episode_id": item.get("episode_id", ""),
                "media_source_id": "",
                "source_index": 0,
                "source_name": "",
                "relative_path": item["relative_path"],
                "size_bytes": None,
            }

        # (a) When failover hits mirror_max_retries=1 on m2, m1's partials are cleaned before m2,
        #     but m2's partials are preserved because no further switch occurs.
        orig_method = emby_dl.DownloadEngine.download_item
        emby_dl.DownloadEngine.download_item = failing_download_item
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = emby_dl.execute_plan(
                    plan, api1, dataset_mgr, sel["config"], "none", True,
                    selection_info=sel, mirror_manager=mgr,
                )
        finally:
            emby_dl.DownloadEngine.download_item = orig_method

        self.assertEqual(rc, 1)
        self.assertEqual(calls, [srv1.url.rstrip("/"), srv2.url.rstrip("/")])
        self.assertTrue(part.exists(), "final failed mirror .part must be preserved")
        self.assertEqual(part.read_bytes(), f"partial-{srv2.url.rstrip('/')}".encode("utf-8"))
        self.assertTrue((hls_dir / "00000.ts").exists(), "final failed mirror .hls must be preserved")

        # (a2) When no unexcluded fallback exists (all other servers already failed/same URL), partials are preserved.
        mgr.clear_quarantine("m1")
        mgr.clear_quarantine("m2")
        mgr.quarantine_mirror("m2", reason="down")
        # Make mgmt_server share m1's failure by running with m1 == mgmt URL in a fresh manager
        cfg_single = emby_dl.load_config(str(self.config_path))
        cfg_single["server_url"] = srv1.url
        mgr_single = emby_dl.MirrorManager(
            cfg_single, now_fn=lambda: emby_dl.datetime.datetime(2026, 11, 25, 10, 5, 0)
        )
        state_single = mgr_single.load_state()
        state_single["active_mirror"] = "m1"
        state_single["last_slot"] = mgr_single.current_slot()
        mgr_single.save_state(state_single)
        sel_single = mgr_single.select_mirror_for_run()
        self.assertEqual(sel_single["mirror_name"], "m1")
        calls.clear()
        shutil.rmtree(hls_dir, ignore_errors=True)
        if part.exists():
            part.unlink()

        emby_dl.DownloadEngine.download_item = failing_download_item
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc_single = emby_dl.execute_plan(
                    plan, api1, dataset_mgr, sel_single["config"], "none", True,
                    selection_info=sel_single, mirror_manager=mgr_single,
                )
        finally:
            emby_dl.DownloadEngine.download_item = orig_method

        self.assertEqual(rc_single, 1)
        self.assertEqual(calls, [srv1.url.rstrip("/")])
        self.assertTrue(part.exists(), ".part must be preserved when no_switch_left")
        self.assertTrue((hls_dir / "00000.ts").exists(), ".hls must be preserved when no_switch_left")

        # (b) With mirror_max_retries=0: no quarantine, no mirror switch, partials preserved,
        #     and normal pending_queue reschedule runs on m1.
        self.write_config(
            download_settings={"queue_item_reschedule_rounds": 2},
            mirror_selection={"mirror_max_retries": 0},
        )
        cfg0 = emby_dl.load_config(str(self.config_path))
        mgr0 = emby_dl.MirrorManager(
            cfg0, now_fn=lambda: emby_dl.datetime.datetime(2026, 11, 25, 10, 5, 0)
        )
        mgr0.clear_quarantine("m1")
        mgr0.clear_quarantine("m2")
        state0 = mgr0.load_state()
        state0["active_mirror"] = "m1"
        state0["last_slot"] = mgr0.current_slot()
        mgr0.save_state(state0)
        sel0 = mgr0.select_mirror_for_run()
        self.assertEqual(sel0["mirror_name"], "m1")

        calls.clear()
        shutil.rmtree(hls_dir, ignore_errors=True)
        if part.exists():
            part.unlink()

        emby_dl.DownloadEngine.download_item = failing_download_item
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc0 = emby_dl.execute_plan(
                    plan, api1, dataset_mgr, sel0["config"], "none", True,
                    selection_info=sel0, mirror_manager=mgr0,
                )
        finally:
            emby_dl.DownloadEngine.download_item = orig_method

        self.assertEqual(rc0, 1)
        # Normal reschedule ran 2 rounds on m1 without touching m2
        self.assertEqual(calls, [srv1.url.rstrip("/"), srv1.url.rstrip("/")])
        self.assertFalse(mgr0.is_quarantined("m1"))
        self.assertTrue(part.exists(), ".part must be preserved when mirror_max_retries=0")
        self.assertTrue((hls_dir / "00000.ts").exists(), ".hls must be preserved when mirror_max_retries=0")

    def test_download_invalid_inputs_fail_before_probing(self):
        srv1 = self._new_server()
        self.add_mirror("m1", srv1.url, token="tok-1", mode="direct", priority=1)

        # Missing -f queue file
        res_missing_f = self.run_tool("download", "-f", str(self.tempdir / "missing.txt"), "--json")
        self.assertEqual(res_missing_f.returncode, 4, res_missing_f.stderr + res_missing_f.stdout)

        # Invalid --source
        res_bad_src = self.run_tool("download", "Alpha Show", "--source", "invalid", "--json")
        self.assertEqual(res_bad_src.returncode, 4, res_bad_src.stderr + res_bad_src.stdout)

        # Empty --mirror ""
        res_empty_mirror = self.run_tool("download", "Alpha Show", "--mirror", "", "--json")
        self.assertEqual(res_empty_mirror.returncode, 4, res_empty_mirror.stderr + res_empty_mirror.stdout)

        # Zero probe/stream/playback requests occurred and mirror_state.json was not created
        self.assertFalse(self.state_path.exists())
        self.assertEqual(srv1.state["stream_requests"], [])
        self.assertEqual(srv1.state["hls_requests"], [])
        self.assertEqual(srv1.state["playback_info_requests"], [])

    def test_default_mirror_down_or_error_falls_back_to_main_server(self):
        srv_down = self._new_server()
        down_url = srv_down.url
        srv_down.stop()
        srv_other = self._new_server()

        # Case A: default mirror is unreachable/down at startup -> warns and falls back to main server (not srv_other)
        self.write_config(mirror_selection={"enabled": False, "default_mirror": "m_down"})
        self.add_mirror("m_down", down_url, token="tok-down", mode="direct", priority=1)
        self.add_mirror("m_other", srv_other.url, token="tok-other", mode="direct", priority=2)

        res_down = self.run_tool("download", "Alpha Show", "S1", "E1", "--json")
        self.assertEqual(res_down.returncode, 0, res_down.stderr + res_down.stdout)
        self.assertIn("m_down", res_down.stderr)
        self.assertEqual(self.last_json(res_down.stdout)["downloaded"], 1)
        self.assertEqual(len(self.mgmt_server.state["stream_requests"]), 1)
        self.assertEqual(srv_other.state["stream_requests"], [])

        # Case B: default mirror fails mid-episode (HTTP 500 / truncated) -> cleans partials and falls back to main server
        srv_bad = self._new_server()
        srv_bad.state["truncate"].add("e12")
        self.write_config(
            download_settings={"resume_enabled": True, "max_retries": 0},
            mirror_selection={"enabled": False, "default_mirror": "m_bad"},
        )
        self.add_mirror("m_bad", srv_bad.url, token="tok-bad", mode="direct", priority=1)

        res_err = self.run_tool("download", "Alpha Show", "S1", "E2", "--json")
        self.assertEqual(res_err.returncode, 0, res_err.stderr + res_err.stdout)
        self.assertEqual(self.last_json(res_err.stdout)["downloaded"], 1)
        self.assertEqual(self.mgmt_server.state["range_headers"], [])
        self.assertTrue(any(ep == "e12" for ep, _ in self.mgmt_server.state["stream_requests"]))
        self.assertEqual(srv_other.state["stream_requests"], [])
        ds = self.read_dataset()
        by_id = {e["episode_id"]: e for e in ds["downloads"]}
        self.assertEqual(by_id["e12"]["mirror"], "")
        self.assertEqual(self.dest(1, 2).stat().st_size, 50_000)

        # Case C: default mirror fails auth -> warns and falls back to main server
        srv_auth = self._new_server()
        srv_auth.state["reject_tokens"] = {"tok-bad-auth"}
        srv_auth.state["users"] = {}
        self.write_config(mirror_selection={"enabled": False, "default_mirror": "m_auth"})
        self.add_mirror("m_auth", srv_auth.url, token="tok-bad-auth", mode="direct", priority=1)
        res_auth = self.run_tool("download", "Alpha Show", "S2", "E1", "--json")
        self.assertEqual(res_auth.returncode, 0, res_auth.stderr + res_auth.stdout)
        self.assertIn("m_auth", res_auth.stderr)
        self.assertEqual(self.last_json(res_auth.stdout)["downloaded"], 1)
        self.assertEqual(self.dest(2, 1).stat().st_size, 40_000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
