import base64
import gc
import io
import json
import tempfile
import threading
import unittest
import wave
from concurrent.futures import CancelledError, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import media_models as review
from reports import FileRow
from scan_core import EXT_CAT


class LocalModels(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.loads(data) if data else {}
        self.server.requests.append((self.path, body))
        model = body.get("model")
        if self.server.redirect:
            self.send_response(307)
            self.send_header("Location", "/invalid")
            self.end_headers()
            return
        if self.path == "/api/tags":
            payload = {"models": [
                {"name": name, "digest": name} for name in
                ("text:1", "vision:2", "bad:1", "hidden:cloud", "other-Cloud", "alias", "embed")
            ] + [{"name": "remotealias", "remote_host": "https://example.invalid"}]}
        elif self.path == "/api/show":
            caps = ["embedding"] if model == "embed" else ["completion"]
            if model == "vision:2":
                caps.append("vision")
            payload = {"capabilities": caps, "model_info": {"general.architecture": "fixture"}}
            if model == "alias":
                payload["remote_model"] = "external"
        elif self.path == "/api/chat":
            self.server.entered.set()
            self.server.resume.wait(5)
            answer = {"verdict": "match" if model == "vision:2" else "no_match",
                      "reason": "A sample result", "tags": ["holiday", "example"]}
            if model == "bad:1":
                answer["reason"] = r"C:\untrusted\model\output"
            payload = {"model": model, "done": True, "done_reason": "stop",
                       "message": {"content": json.dumps(answer)}}
        else:
            self.send_error(404)
            return
        raw = json.dumps(payload).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:  # cancellation closed the loopback socket
            pass

    do_POST = do_GET


class ModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Collect destroyed Tk widgets from desktop tests on their owning thread.
        gc.collect()
        server = cls.server = HTTPServer(("127.0.0.1", 0), LocalModels)
        cls.addClassCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.shutdown)
        port = patch.object(review, "_PORT", server.server_port)
        port.start()
        cls.addClassCleanup(port.stop)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.server.requests = []
        self.server.redirect = False
        self.server.entered = threading.Event()
        self.server.resume = threading.Event()
        self.server.resume.set()
        cache = patch.object(review, "_CAPABILITIES", {})
        cache.start()
        self.addCleanup(cache.stop)

    def row(self, name, data=b"fixture"):
        path = self.root / name
        path.write_bytes(data)
        info = path.stat()
        ext = path.suffix[1:]
        return FileRow(str(path), path.name, str(path.parent), 1, ext, EXT_CAT.get(ext, "Other"),
                       len(data), info.st_mtime, info.st_atime, 0)

    def requests(self):
        return [body["messages"][1] for route, body in self.server.requests if route == "/api/chat"]

    def test_discovery_and_model_proposals_never_use_remote_names_or_bad_outputs(self):
        self.assertEqual(review.discover_models(), ["bad:1", "text:1", "vision:2"])
        models = ["text:1", "bad:1", "vision:2", "alias", "missing"]
        results = review.review_file(self.row("report.txt"), "holiday", models)
        self.assertEqual([r["model"] for r in results], models)
        self.assertEqual([r["verdict"] for r in results],
                         ["no_match", "uncertain", "match", "uncertain", "uncertain"])
        self.assertEqual(results[0]["tags"], ["holiday", "example"])
        self.assertNotIn("untrusted", str(results))
        self.assertEqual(len(self.requests()), 3)
        with self.assertRaises(ValueError):
            review.review_file(self.row("cloud.txt"), "test", ["fixture:cloud"])

    def test_review_uses_extracted_fields_and_reports_each_model(self):
        progress = []
        fields = {"artist":"Quartet", "album":"Lunar Suite", "description":"private note",
                  "track":"1", "cover":b"thumbnail", "title":"C:/private.txt", "excerpt":"private body"}
        review.review_file(self.row("song.mp3"), "Music", ["text:1","vision:2"],
                           metadata=fields, on_model=lambda pos,name: progress.append((pos,name)))
        self.assertEqual(progress, [(1,"text:1"),(2,"vision:2")])
        for message in self.requests():
            packet = json.loads(message["content"])
            self.assertEqual(packet["media_fields"], {"artist":"Quartet", "album":"Lunar Suite", "track":"1"})
            self.assertNotIn("private",message["content"])

    def test_every_type_is_metadata_only_by_default(self):
        for ext in ("jpg", "mkv", "wav", "pdf", "py", "iso", "exe", "unknown"):
            row = self.row("sample." + ext, b"never reveal this")
            with patch("builtins.open", side_effect=AssertionError("unexpected read")):
                result, = review.review_file(row, "find videos", ["text:1"])
            self.assertEqual(result["evidence"], "indexed metadata")
            body = json.loads(self.requests()[-1]["content"])
            self.assertEqual(body["name"], row.name)
            self.assertEqual(body["category"], row.category)
            self.assertNotIn("never reveal", str(body))
            self.assertNotIn(str(self.root), str(body))

    def test_bounded_opt_in_content_and_media_header(self):
        row = self.row("sample.md", b"sample sentence\nC:\\private\\path\n" + b"Z" * 10000)
        result, = review.review_file(row, "sample", ["text:1"], include_content=True)
        self.assertEqual(result["evidence"], "text excerpt")
        text = json.loads(self.requests()[-1]["content"])["excerpt"]
        self.assertLessEqual(len(text), 4000)
        self.assertNotIn("private", text)
        self.assertIn("sample sentence", text)
        stream = io.BytesIO()
        with wave.open(stream, "wb") as audio:
            audio.setparams((1, 1, 8000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\x80" * 8000)
        row = self.row("tone.wav", stream.getvalue())
        result, = review.review_file(row, "sound", ["text:1"], include_content=True)
        self.assertEqual(result["evidence"], "media metadata")
        self.assertEqual(json.loads(self.requests()[-1]["content"])["seconds"], 1)

    def test_thumbnail_only_for_vision_model(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Optional image reader absent")
        stream = io.BytesIO()
        Image.new("RGB", (1024, 128), "blue").save(stream, "PNG")
        row = self.row("blue.png", stream.getvalue())
        results = review.review_file(row, "blue", ["text:1", "vision:2"], include_content=True)
        self.assertEqual([r["verdict"] for r in results], ["uncertain", "match"])
        message, = self.requests()
        with Image.open(io.BytesIO(base64.b64decode(message["images"][0]))) as thumb:
            self.assertEqual(thumb.size, (512, 64))
        self.assertEqual(Path(row.path).read_bytes(), stream.getvalue())

    def test_video_probe_is_limited_to_stdin_and_whitelisted_metadata(self):
        row = self.row("clip.mp4", b"v" * (1024 * 1024 + 100))
        with patch.object(review.features, "FFPROBE", "fixture-probe"), \
                patch.object(review.subprocess, "run") as probe:
            probe.return_value.returncode = 0
            probe.return_value.stdout = b'{"streams":[{"codec_name":"h264","width":320,"path":"private"}]}'
            result, = review.review_file(row, "video", ["text:1"], include_content=True)
        args = probe.call_args.args[0]
        self.assertEqual(args[args.index("-protocol_whitelist") + 1], "pipe")
        self.assertEqual(args[-1], "pipe:0")
        self.assertNotIn(row.path, args)
        self.assertEqual(len(probe.call_args.kwargs["input"]), 1024 * 1024)
        self.assertEqual(result["evidence"], "media metadata")
        packet = json.loads(self.requests()[-1]["content"])
        self.assertEqual(packet["streams"], [{"codec_name": "h264", "width": "320"}])

    def test_pdf_text_does_not_render_or_send_encrypted_pdf(self):
        try:
            import pymupdf
        except ImportError:
            self.skipTest("Optional PDF reader absent")
        with pymupdf.open() as doc:
            for word in ("first", "second", "forbidden"):
                doc.new_page().insert_text((50, 50), word)
            row = self.row("sample.pdf", doc.tobytes())
            locked = self.row("locked.pdf", doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256,
                                                        owner_pw="fixture", user_pw="fixture"))
        result, = review.review_file(row, "book", ["text:1"], include_content=True)
        self.assertEqual(result["evidence"], "PDF text")
        result, = review.review_file(locked, "book", ["text:1"], include_content=True)
        self.assertEqual(result["verdict"], "uncertain")
        message, = self.requests()
        self.assertIn("first", message["content"])
        self.assertNotIn("forbidden", message["content"])
        self.assertNotIn("images", message)

    def test_excluded_stale_and_missing_are_unknown_without_contact(self):
        row = self.row("sample.txt")
        with patch.object(review.os, "lstat", side_effect=AssertionError("unexpected stat")):
            result, = review.review_file(row, "sample", ["text:1"], excluded=[self.root], include_content=True)
        self.assertEqual(result["verdict"], "uncertain")
        Path(row.path).write_bytes(b"replacement")
        for current in (True, False):
            if not current:
                Path(row.path).unlink()
            result, = review.review_file(row, "sample", ["text:1"], include_content=True)
            self.assertEqual(result["verdict"], "uncertain")
        self.assertEqual(self.server.requests, [])

    def test_cancel_interrupts_in_flight_model_and_skips_remaining(self):
        cancel = threading.Event()
        self.server.resume.clear()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(review.review_file, self.row("sample.txt"), "sample",
                                 ["text:1", "vision:2"], cancel=cancel)
            try:
                self.assertTrue(self.server.entered.wait(3))
                cancel.set()
                with self.assertRaises(CancelledError):
                    future.result(2)
            finally:
                self.server.resume.set()
        self.assertEqual(len(self.requests()), 1)

    def test_changed_during_generation_discards_proposals(self):
        row = self.row("sample.txt")
        self.server.resume.clear()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(review.review_file, row, "sample", ["text:1", "vision:2"])
            try:
                self.assertTrue(self.server.entered.wait(3))
                Path(row.path).write_bytes(b"changed")
            finally:
                self.server.resume.set()
            results = future.result(3)
        self.assertEqual([r["verdict"] for r in results], ["uncertain", "uncertain"])
        self.assertEqual(len(self.requests()), 1)

    def test_redirect_is_never_followed(self):
        self.server.redirect = True
        with self.assertRaises(RuntimeError):
            review.discover_models()
        self.assertEqual(self.server.requests, [("/api/tags", {})])
