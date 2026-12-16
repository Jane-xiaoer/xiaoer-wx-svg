"""#3 写请求不自动重试；查询端点最多三次；失败提示不泄露 URL/token/secret。

用假 opener 截获真实 wxapi 请求，sleep 换成记录器；全程离线。
"""
import contextlib
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1] / "film" / "kit"
sys.path.insert(0, str(KIT))

import starter
import svgkit
import wxapi
from PIL import Image


class FakeResp:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.opener_handlers = None

    def build_opener(self, *handlers):
        self.opener_handlers = list(handlers)
        return self

    def open(self, req, timeout=None):
        self.calls.append(req)
        out = self.handler(req)
        if isinstance(out, BaseException):
            raise out
        body = out if isinstance(out, bytes) else json.dumps(out).encode()
        return FakeResp(body)


def path_of(req):
    return urllib.parse.urlsplit(req.full_url).path


def raising(exc):
    def handler(req):
        raise exc
    return handler


class TransportTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="film-retry-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.png = self.root / "a.png"
        Image.new("RGB", (2, 2), (1, 2, 3)).save(self.png)
        self.mp4 = self.root / "a.mp4"
        self.mp4.write_bytes(b"fake-mp4")
        self.cover = self.root / "cover.jpg"
        self.cover.write_bytes(b"fake-jpg")
        self.sleeps = []
        p = mock.patch.object(wxapi.time, "sleep", side_effect=self.sleeps.append)
        p.start()
        self.addCleanup(p.stop)

    def install(self, handler):
        self.transport = FakeTransport(handler)
        p = mock.patch.object(wxapi.urllib.request, "build_opener", self.transport.build_opener)
        p.start()
        self.addCleanup(p.stop)
        return self.transport

    # ── 查询端点：可恢复，最多三次 ─────────────────────────────
    def test_token_query_recovers(self):
        outcomes = [urllib.error.URLError("boom"), {"access_token": "TOK"}]
        self.install(lambda req: outcomes.pop(0))
        with mock.patch.dict(os.environ, {"WX_APPID": "wxfake", "WX_SECRET": "sfake"}):
            self.assertEqual(wxapi.token(), "TOK")
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(self.sleeps, [5])

    def test_token_query_gives_up_after_three(self):
        self.install(raising(urllib.error.URLError("boom")))
        with mock.patch.dict(os.environ, {"WX_APPID": "wxfake", "WX_SECRET": "sfake"}):
            with self.assertRaises(wxapi.WxReadError) as cm:
                wxapi.token()
        self.assertEqual(len(self.transport.calls), 3)
        self.assertEqual(self.sleeps, [5, 5])
        msg = str(cm.exception)
        self.assertIn("共尝试 3 次", msg)
        self.assertNotIn("api.weixin.qq.com", msg)
        self.assertNotIn("sfake", msg)
        self.assertNotIn("wxfake", msg)

    def test_draft_get_query_recovers(self):
        outcomes = [urllib.error.URLError("boom"), {"news_item": [{"content": "<svg/>"}]}]
        self.install(lambda req: outcomes.pop(0))
        self.assertIn(("svg", 1, 1), wxapi.check("TOK", "MID", "<svg/>"))
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual(self.sleeps, [5])

    def test_query_business_error_not_retried(self):
        self.install(lambda req: {"errcode": 40007, "errmsg": "raw detail"})
        with self.assertRaises(wxapi.WxError) as cm:
            wxapi.check("TOK", "MID", "<svg/>")
        self.assertIs(type(cm.exception), wxapi.WxError)
        self.assertEqual(cm.exception.code, 40007)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertNotIn("raw detail", str(cm.exception))

    def test_query_post_material_recovers(self):
        counts = {"add": 0, "get": 0}

        def handler(req):
            p = path_of(req)
            if p == "/cgi-bin/material/add_material":
                counts["add"] += 1
                return {"media_id": "VID1"}
            if p == "/cgi-bin/material/get_material":
                counts["get"] += 1
                if counts["get"] == 1:
                    raise urllib.error.URLError("boom")
                return {"vid": "wxv_1"}
            raise AssertionError(p)

        self.install(handler)
        self.assertEqual(wxapi.upload_video("TOK", self.mp4, "标题"), ("VID1", "wxv_1"))
        self.assertEqual(counts, {"add": 1, "get": 2})
        self.assertEqual(self.sleeps, [5])

    def test_query_unparseable_response_retries_three(self):
        self.install(lambda req: b"not json")
        with mock.patch.dict(os.environ, {"WX_APPID": "wxfake", "WX_SECRET": "sfake"}):
            with self.assertRaises(wxapi.WxReadError):
                wxapi.token()
        self.assertEqual(len(self.transport.calls), 3)
        self.assertEqual(self.sleeps, [5, 5])

    # ── 写端点：一次就停 ─────────────────────────────────────
    def test_write_endpoints_single_attempt(self):
        cases = [
            ("upload_image", lambda: wxapi.upload_image("TOK", self.png), False),
            ("upload_cover", lambda: wxapi.upload_cover("TOK", self.png), False),
            ("upload_video", lambda: wxapi.upload_video("TOK", self.mp4, "标题"), False),
            ("draft_add", lambda: wxapi.save_draft("TOK", "ART", "T", self.cover), True),
            ("draft_update", lambda: wxapi.save_draft("TOK", "ART", "T", self.cover, update="MID"), True),
            ("unknown", lambda: wxapi._post(f"{wxapi.API}/unknown?access_token=TOK", {}), False),
        ]
        for name, call, needs_cover in cases:
            with self.subTest(name=name):
                self.install(raising(urllib.error.URLError("boom TOK https://api.weixin.qq.com/x")))
                cover_patch = mock.patch.object(wxapi, "upload_cover", return_value="COVER") if needs_cover else contextlib.nullcontext()
                with cover_patch:
                    with self.assertRaises(wxapi.WxUncertain) as cm:
                        call()
                self.assertEqual(len(self.transport.calls), 1)
                self.assertEqual(self.sleeps, [])
                msg = str(cm.exception)
                self.assertIn("结果不确定", msg)
                self.assertIn("后台核对", msg)
                self.assertNotIn("TOK", msg)
                self.assertNotIn("api.weixin.qq.com", msg)
                self.assertNotIn("boom", msg)
                self.assertIsNone(cm.exception.__cause__)
                self.assertTrue(cm.exception.__suppress_context__)
                self.assertTrue(any(isinstance(h, wxapi._NoRedirect) for h in self.transport.opener_handlers))

    def test_write_redirect_not_followed(self):
        def handler(req):
            raise urllib.error.HTTPError(req.full_url, 302, "Found", {}, None)

        self.install(handler)
        with mock.patch.object(wxapi, "upload_cover", return_value="COVER"):
            with self.assertRaises(wxapi.WxUncertain) as cm:
                wxapi.save_draft("TOK", "ART", "T", self.cover, update="MID")
        self.assertEqual(len(self.transport.calls), 1)
        self.assertNotIn("Found", str(cm.exception))
        self.assertTrue(any(isinstance(h, wxapi._NoRedirect) for h in self.transport.opener_handlers))

    def test_write_unparseable_response_single_attempt(self):
        self.install(lambda req: b"<html>oops</html>")
        with mock.patch.object(wxapi, "upload_cover", return_value="COVER"):
            with self.assertRaises(wxapi.WxUncertain):
                wxapi.save_draft("TOK", "ART", "T", self.cover, update="MID")
        self.assertEqual(len(self.transport.calls), 1)
        self.assertEqual(self.sleeps, [])

    # ── 成功标志按返回结构判定 ───────────────────────────────
    def test_write_success_structures(self):
        def run(handler, call, cover=False):
            transport = self.install(handler)
            cover_patch = mock.patch.object(wxapi, "upload_cover", return_value="COVER") if cover else contextlib.nullcontext()
            with cover_patch:
                return call(), transport

        def save(**kw):
            return wxapi.save_draft("TOK", "ART", "T", self.cover, **kw)

        self.assertEqual(run(lambda req: {"errcode": 0}, lambda: save(update="MID"), cover=True)[0], "MID")
        with self.assertRaises(wxapi.WxUncertain) as cm:
            run(lambda req: {}, lambda: save(update="MID"), cover=True)     # 缺 errcode 不算更新成功
        self.assertIs(type(cm.exception), wxapi.WxUncertain)
        self.assertEqual(run(lambda req: {"media_id": "NEW"}, lambda: save(), cover=True)[0], "NEW")
        with self.assertRaises(wxapi.WxUncertain) as cm:
            run(lambda req: {"media_id": ""}, lambda: save(), cover=True)
        self.assertIs(type(cm.exception), wxapi.WxUncertain)
        self.assertEqual(run(lambda req: {"url": "http://mmbiz.qpic.cn/u"}, lambda: wxapi.upload_image("TOK", self.png))[0],
                         "https://mmbiz.qpic.cn/u")
        with self.assertRaises(wxapi.WxUncertain) as cm:
            run(lambda req: {"url": ""}, lambda: wxapi.upload_image("TOK", self.png))
        self.assertIs(type(cm.exception), wxapi.WxUncertain)
        self.assertEqual(run(lambda req: {"media_id": "COV"}, lambda: wxapi.upload_cover("TOK", self.png))[0], "COV")
        with self.assertRaises(wxapi.WxUncertain) as cm:
            run(lambda req: {"media_id": ""}, lambda: wxapi.upload_cover("TOK", self.png))
        self.assertIs(type(cm.exception), wxapi.WxUncertain)
        with self.assertRaises(wxapi.WxUncertain) as cm:
            run(lambda req: {"media_id": ""}, lambda: wxapi.upload_video("TOK", self.mp4, "T"))
        self.assertIs(type(cm.exception), wxapi.WxUncertain)
        with self.assertRaises(wxapi.WxError) as cm:
            run(lambda req: {"errcode": 40013, "url": "https://mmbiz.qpic.cn/u"},
                lambda: wxapi.upload_image("TOK", self.png))
        self.assertIs(type(cm.exception), wxapi.WxError)
        self.assertEqual(cm.exception.code, 40013)
        with self.assertRaises(wxapi.WxError) as cm:
            run(lambda req: {"errcode": 45166}, lambda: save(update="MID"), cover=True)
        self.assertIs(type(cm.exception), wxapi.WxError)
        self.assertEqual(cm.exception.code, 45166)
        with self.assertRaises(wxapi.WxError) as cm:
            run(lambda req: {"errcode": 45009, "media_id": "X"}, lambda: save(), cover=True)
        self.assertIs(type(cm.exception), wxapi.WxError)
        self.assertEqual(cm.exception.code, 45009)

    def test_invalid_errcode_types_on_writes_are_uncertain(self):
        bad_values = (True, False, 0.0, "0", None, [], {})
        success_fields = {
            "upload_image": {"url": "https://mmbiz.qpic.cn/u"},
            "upload_cover": {"media_id": "M"},
            "upload_video": {"media_id": "M"},
            "draft_add": {"media_id": "M"},
            "draft_update": {"media_id": "M"},
        }
        needs_cover = {"draft_add", "draft_update"}

        def call_for(name):
            return {
                "upload_image": lambda: wxapi.upload_image("TOK", self.png),
                "upload_cover": lambda: wxapi.upload_cover("TOK", self.png),
                "upload_video": lambda: wxapi.upload_video("TOK", self.mp4, "T"),
                "draft_add": lambda: wxapi.save_draft("TOK", "ART", "T", self.cover),
                "draft_update": lambda: wxapi.save_draft("TOK", "ART", "T", self.cover, update="ID"),
            }[name]

        for value in bad_values:
            for name in success_fields:
                with self.subTest(errcode=value, endpoint=name):
                    self.sleeps.clear()
                    response = {"errcode": value, **success_fields[name]}
                    transport = self.install(lambda req, r=response: r)
                    cover_patch = mock.patch.object(wxapi, "upload_cover", return_value="COVER") if name in needs_cover else contextlib.nullcontext()
                    with cover_patch:
                        with self.assertRaises(wxapi.WxUncertain) as cm:
                            call_for(name)()
                    self.assertIs(type(cm.exception), wxapi.WxUncertain)
                    self.assertEqual(len(transport.calls), 1)
                    self.assertEqual(self.sleeps, [])
                    msg = str(cm.exception)
                    self.assertIn("结果不确定", msg)
                    self.assertIn("后台核对", msg)
                    self.assertIn("勿自动重发", msg)
                    self.assertNotIn("TOK", msg)
                    self.assertNotIn("api.weixin.qq.com", msg)

    def test_invalid_errcode_types_on_queries_are_read_errors(self):
        bad_values = (True, False, 0.0, "0", None, [], {})
        calls = {
            "token": lambda: wxapi.token(),
            "check": lambda: wxapi.check("TOK", "ID", "<svg></svg>"),
        }
        with mock.patch.dict(os.environ, {"WX_APPID": "wxfake", "WX_SECRET": "sfake"}):
            for value in bad_values:
                for name, call in calls.items():
                    with self.subTest(errcode=value, endpoint=name):
                        self.sleeps.clear()
                        response = {"errcode": value, "access_token": "TOK",
                                    "news_item": [{"title": "T", "content": "<svg></svg>"}]}
                        transport = self.install(lambda req, r=response: r)
                        with self.assertRaises(wxapi.WxReadError) as cm:
                            call()
                        self.assertIs(type(cm.exception), wxapi.WxReadError)
                        self.assertNotIsInstance(cm.exception, wxapi.WxUncertain)
                        self.assertEqual(len(transport.calls), 1)
                        self.assertEqual(self.sleeps, [])

    def test_error_messages_do_not_leak_credentials(self):
        self.install(raising(urllib.error.URLError(
            "connect failed https://api.weixin.qq.com/cgi-bin/token?secret=SUPERSECRET appid=wxAPP TOK")))
        with mock.patch.dict(os.environ, {"WX_APPID": "wxAPP", "WX_SECRET": "SUPERSECRET"}):
            with self.assertRaises(wxapi.WxReadError) as cm:
                wxapi.token()
        msg = str(cm.exception)
        for leak in ("SUPERSECRET", "wxAPP", "api.weixin.qq.com", "connect failed", "TOK"):
            self.assertNotIn(leak, msg)

    # ── 视频素材已上传后查询失败 / 轮询耗尽 ──────────────────
    def test_video_poll_exhausted_keeps_media_id(self):
        counts = {"add": 0, "get": 0}

        def handler(req):
            p = path_of(req)
            if p == "/cgi-bin/material/add_material":
                counts["add"] += 1
                return {"media_id": "VID123"}
            counts["get"] += 1
            return {}

        self.install(handler)
        with self.assertRaises(wxapi.VideoPending) as cm:
            wxapi.upload_video("TOK", self.mp4, "标题")
        self.assertEqual(counts, {"add": 1, "get": 30})
        msg = str(cm.exception)
        self.assertEqual(cm.exception.media_id, "VID123")
        self.assertIn("VID123", msg)
        self.assertIn("未确认", msg)
        self.assertIn("后台核对", msg)
        for bad in ("重新上传", "重传", "重新推"):
            self.assertNotIn(bad, msg)

    def test_video_poll_failure_keeps_media_id(self):
        counts = {"add": 0, "get": 0}

        def handler(req):
            p = path_of(req)
            if p == "/cgi-bin/material/add_material":
                counts["add"] += 1
                return {"media_id": "VID9"}
            counts["get"] += 1
            raise urllib.error.URLError("boom")

        self.install(handler)
        with self.assertRaises(wxapi.VideoPending) as cm:
            wxapi.upload_video("TOK", self.mp4, "标题")
        self.assertEqual(counts, {"add": 1, "get": 3})
        self.assertEqual(self.sleeps, [5, 5])
        self.assertIn("VID9", str(cm.exception))
        self.assertEqual(cm.exception.media_id, "VID9")


class StarterCheckFailureTest(unittest.TestCase):
    """草稿写成功并记录 media_id 后，check 读回失败：区分保存成功与读回失败。"""

    ARTICLE = '<svg xmlns="http://www.w3.org/2000/svg"><image href="assets/pic.png"/></svg>'

    def test_saved_draft_reports_readback_failure_without_rewriting(self):
        root = Path(tempfile.mkdtemp(prefix="film-check-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        assets = root / "assets"
        assets.mkdir()
        Image.new("RGB", (2, 2), (5, 5, 5)).save(assets / "pic.png")
        out = root / "out"
        out.mkdir()
        cover = out / "cover.jpg"
        cover.write_bytes(b"fake-cover")
        counts = {"token": 0, "uploadimg": 0, "add_material": 0, "draft_add": 0, "draft_get": 0}

        def handler(req):
            p = path_of(req)
            if p == "/cgi-bin/token":
                counts["token"] += 1
                return {"access_token": "TOK"}
            if p == "/cgi-bin/media/uploadimg":
                counts["uploadimg"] += 1
                return {"url": "https://mmbiz.qpic.cn/x"}
            if p == "/cgi-bin/material/add_material":
                counts["add_material"] += 1
                return {"media_id": "COVER"}
            if p == "/cgi-bin/draft/add":
                counts["draft_add"] += 1
                return {"media_id": "DRAFT123"}
            if p == "/cgi-bin/draft/get":
                counts["draft_get"] += 1
                raise urllib.error.URLError("boom")
            raise AssertionError(p)

        transport = FakeTransport(handler)
        sleeps = []
        with mock.patch.object(svgkit, "ASSETS", assets), \
             mock.patch.object(starter, "HERE", assets), \
             mock.patch.object(starter, "OUT", out), \
             mock.patch.object(starter, "build", return_value=([], 1000, [], 1000)), \
             mock.patch.object(svgkit, "assemble", return_value=self.ARTICLE), \
             mock.patch.object(sys, "argv", ["starter.py", "--push", "标题", "--cover", str(cover)]), \
             mock.patch.dict(os.environ, {"WX_APPID": "wxfake", "WX_SECRET": "sfake"}), \
             mock.patch.object(wxapi.urllib.request, "build_opener", transport.build_opener), \
             mock.patch.object(wxapi.time, "sleep", side_effect=sleeps.append):
            with self.assertRaises(SystemExit) as cm:
                starter.main()

        self.assertEqual((out / "media_id.txt").read_text(), "DRAFT123")
        self.assertEqual(counts, {"token": 1, "uploadimg": 1, "add_material": 1,
                                  "draft_add": 1, "draft_get": 3})
        self.assertEqual(sleeps, [5, 5])
        msg = str(cm.exception)
        self.assertIn("已保存", msg)
        self.assertIn("DRAFT123", msg)
        self.assertIn("读回核对失败", msg)
        self.assertIn("单独核对", msg)


if __name__ == "__main__":
    unittest.main()
