"""#2 更新草稿：--push 新建；--update 保留原标题/作者/摘要/留言设置；显式 --push 才改题。

所有写请求都用本地假 _post 截获，检查实际 draft/update 请求体；不连网。
"""
import os
import shutil
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1] / "film" / "kit"
sys.path.insert(0, str(KIT))

import starter
import svgkit
import wxapi

ARTICLE = '<svg xmlns="http://www.w3.org/2000/svg"><image href="assets/bed.png"/></svg>'


class UpdateDraftTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="film-update-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.assets = self.root / "assets"
        self.assets.mkdir()
        self.out = self.root / "out"
        self.out.mkdir()
        self.cover = self.out / "cover.jpg"
        self.cover.write_bytes(b"fake-cover")
        self.cwd = self.root / "cwd"
        self.cwd.mkdir()
        self.old_cwd = os.getcwd()
        os.chdir(self.cwd)
        self.addCleanup(os.chdir, self.old_cwd)
        self.trace = []
        self.posts = []
        self.uploads = []

    def fake_post(self, url, obj, op="请求"):
        path = urllib.parse.urlsplit(url).path
        self.posts.append((path, obj, op))
        self.trace.append("post" + path)
        if path == "/cgi-bin/draft/get":
            r = self.draft_get
            if isinstance(r, BaseException):
                raise r
            return r
        if path == "/cgi-bin/material/add_material":
            return {"media_id": "COVERID"}
        if path == "/cgi-bin/draft/update":
            return {"errcode": 0}
        if path == "/cgi-bin/draft/add":
            return {"media_id": "NEWDRAFT"}
        raise AssertionError(f"unexpected POST {path}")

    def fake_upload(self, article, root, cache, tok):
        self.uploads.append(article)
        self.trace.append("upload")
        return article.replace("assets/bed.png", "https://mmbiz.qpic.cn/mock")

    def fake_cover(self, tok, path):
        self.posts.append(("/cgi-bin/material/add_material", {"path": str(path)}, "上传封面"))
        self.trace.append("post/cgi-bin/material/add_material")
        return "COVERID"

    def run_main(self, argv, draft_get, token="TOK"):
        self.draft_get = draft_get
        with mock.patch.object(svgkit, "ASSETS", self.assets), \
             mock.patch.object(starter, "OUT", self.out), \
             mock.patch.object(starter, "build", return_value=([], 1000, [], 1000)), \
             mock.patch.object(svgkit, "assemble", return_value=ARTICLE), \
             mock.patch.object(sys, "argv", ["starter.py", "--cover", str(self.cover), *argv]), \
             mock.patch.object(wxapi, "token", return_value=token), \
             mock.patch.object(wxapi, "localize", side_effect=self.fake_upload), \
             mock.patch.object(wxapi, "upload_cover", side_effect=self.fake_cover), \
             mock.patch.object(wxapi, "check") as check, \
             mock.patch.object(wxapi, "_post", side_effect=self.fake_post):
            starter.main()
        return check

    def update_body(self):
        bodies = [o for p, o, _ in self.posts if p == "/cgi-bin/draft/update"]
        self.assertEqual(len(bodies), 1)
        return bodies[0]["articles"]            # draft/update 的 articles 是单篇，不是数组

    def test_update_keeps_original_fields_and_updates_content_cover(self):
        orig = {"title": "原标题", "author": "原作者", "digest": "原摘要",
                "need_open_comment": 0, "only_fans_can_comment": 1,
                "show_cover_pic": 9, "url": "http://should-not-copy", "content": "旧正文"}
        self.run_main(["--update", "MID"], {"news_item": [orig]})
        self.assertEqual(self.trace[0], "post/cgi-bin/draft/get")
        self.assertEqual(self.trace[1], "upload")
        self.assertEqual(self.trace[2], "post/cgi-bin/material/add_material")
        self.assertEqual(self.trace[3], "post/cgi-bin/draft/update")
        up = [o for p, o, _ in self.posts if p == "/cgi-bin/draft/update"][0]
        self.assertEqual(up["media_id"], "MID")
        self.assertEqual(up["index"], 0)
        art = up["articles"]
        self.assertEqual(art["title"], "原标题")
        self.assertEqual(art["author"], "原作者")
        self.assertEqual(art["digest"], "原摘要")
        self.assertEqual(art["need_open_comment"], 0)
        self.assertEqual(art["only_fans_can_comment"], 1)
        self.assertEqual(art["thumb_media_id"], "COVERID")
        self.assertNotIn("assets/", art["content"])
        self.assertNotIn("show_cover_pic", art)
        self.assertNotIn("url", art)
        self.assertEqual((self.out / "media_id.txt").read_text(), "MID")

    def test_update_with_explicit_push_changes_only_title(self):
        orig = {"title": "原标题", "author": "原作者", "digest": "原摘要",
                "need_open_comment": 1, "only_fans_can_comment": 0}
        self.run_main(["--update", "MID", "--push", "新标题"], {"news_item": [orig]})
        art = self.update_body()
        self.assertEqual(art["title"], "新标题")
        self.assertEqual(art["author"], "原作者")
        self.assertEqual(art["digest"], "原摘要")
        self.assertEqual(art["need_open_comment"], 1)
        self.assertEqual(art["only_fans_can_comment"], 0)
        self.assertNotIn("assets/", art["content"])

    def test_update_stops_when_original_title_missing(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_main(["--update", "MID"], {"news_item": [{"author": "原作者"}]})
        self.assertIn("原标题", str(cm.exception))
        self.assertEqual(self.uploads, [])
        self.assertEqual([p for p, _, _ in self.posts], ["/cgi-bin/draft/get"])
        self.assertFalse((self.out / "media_id.txt").exists())

    def test_update_stops_on_business_error_before_uploads(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_main(["--update", "MID"], {"errcode": 46003, "errmsg": "secret raw"})
        self.assertIn("46003", str(cm.exception))
        self.assertNotIn("secret raw", str(cm.exception))
        self.assertEqual(self.uploads, [])
        self.assertEqual([p for p, _, _ in self.posts], ["/cgi-bin/draft/get"])
        self.assertFalse((self.out / "media_id.txt").exists())

    def test_update_stops_on_invalid_read_structure(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_main(["--update", "MID"], {})
        self.assertIn("读取草稿失败", str(cm.exception))
        self.assertEqual(self.uploads, [])
        self.assertEqual([p for p, _, _ in self.posts], ["/cgi-bin/draft/get"])

    def test_update_stops_on_read_network_error(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_main(["--update", "MID"], TimeoutError("读取草稿"))
        self.assertIn("读取草稿失败", str(cm.exception))
        self.assertEqual(self.uploads, [])
        self.assertEqual([p for p, _, _ in self.posts], ["/cgi-bin/draft/get"])

    def test_explicit_empty_update_with_push_never_creates_draft(self):
        with self.assertRaises(SystemExit):
            self.run_main(["--update", "", "--push", "新标题"], {})
        self.assertEqual(self.posts, [])
        self.assertEqual(self.uploads, [])
        self.assertFalse((self.out / "media_id.txt").exists())

    def test_blank_push_never_writes(self):
        for argv in (["--update", "MID", "--push", "   "], ["--push", ""], ["--push", "  "]):
            with self.subTest(argv=argv):
                self.posts.clear()
                self.uploads.clear()
                with self.assertRaises(SystemExit):
                    self.run_main(argv, {})
                self.assertEqual(self.posts, [])
                self.assertEqual(self.uploads, [])
                self.assertFalse((self.out / "media_id.txt").exists())

    def test_save_draft_rejects_blank_update_and_title_before_any_upload(self):
        with mock.patch.object(wxapi, "upload_cover") as cover, \
             mock.patch.object(wxapi, "_post") as post:
            with self.assertRaises(SystemExit):
                wxapi.save_draft("TOK", "ART", "T", self.cover, update="  ")
            with self.assertRaises(SystemExit):
                wxapi.save_draft("TOK", "ART", "   ", self.cover)
        cover.assert_not_called()
        post.assert_not_called()

    def test_new_draft_still_works_without_update(self):
        self.run_main(["--push", "新标题"], {})
        self.assertEqual(self.trace[0], "upload")
        self.assertEqual(self.trace[1], "post/cgi-bin/material/add_material")
        self.assertEqual(self.trace[2], "post/cgi-bin/draft/add")
        add = [o for p, o, _ in self.posts if p == "/cgi-bin/draft/add"][0]
        art = add["articles"][0]
        self.assertEqual(art["title"], "新标题")
        self.assertEqual(art["author"], "")
        self.assertEqual(art["digest"], "")
        self.assertEqual(art["need_open_comment"], 0)
        self.assertEqual(art["only_fans_can_comment"], 0)
        self.assertNotIn("assets/", art["content"])
        self.assertEqual((self.out / "media_id.txt").read_text(), "NEWDRAFT")


if __name__ == "__main__":
    unittest.main()
