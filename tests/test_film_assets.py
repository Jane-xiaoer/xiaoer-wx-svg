"""#1 素材路径：用两个入口和真实 localize 验证上传路径。"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1] / "film" / "kit"
sys.path.insert(0, str(KIT))

import phone_test
import starter
import svgkit
import wxapi
from PIL import Image


def make_png(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (2, 2), (200, 30, 30)).save(path)


class AssetPathTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="film-assets-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.assets = self.root / "assets"
        self.out = self.root / "out"
        self.out.mkdir()
        self.cwd = self.root / "cwd"
        self.cwd.mkdir()
        self.old_cwd = os.getcwd()
        os.chdir(self.cwd)
        self.addCleanup(os.chdir, self.old_cwd)
        self.uploads = []

    def fake_upload(self, tok, path):
        self.uploads.append(Path(path))
        return f"https://mmbiz.qpic.cn/mock/{len(self.uploads)}"

    def test_starter_main_uses_assets_dir_and_cache(self):
        article = ('<svg xmlns="http://www.w3.org/2000/svg">'
                   '<image href="assets/bed.png" x="0" y="0" width="10" height="10"/>'
                   '<image href="assets/bed.png" x="10" y="0" width="10" height="10"/>'
                   '<image href="assets/win/day_0.jpg" x="20" y="0" width="10" height="10"/>'
                   '<image href="https://mmbiz.qpic.cn/already/remote"/>'
                   '</svg>')
        cover = self.out / "cover.jpg"
        cover.write_bytes(b"fake-cover")
        with mock.patch.object(svgkit, "ASSETS", self.assets), \
             mock.patch.object(starter, "HERE", self.root), \
             mock.patch.object(starter, "OUT", self.out), \
             mock.patch.object(starter, "build", return_value=([], 1000, [], 1000)), \
             mock.patch.object(svgkit, "assemble", return_value=article), \
             mock.patch.object(sys, "argv", ["starter.py", "--push", "测试标题", "--cover", str(cover)]), \
             mock.patch.object(wxapi, "token", return_value="TOK"), \
             mock.patch.object(wxapi, "upload_image", side_effect=self.fake_upload), \
             mock.patch.object(wxapi, "save_draft", return_value="MID") as save_draft, \
             mock.patch.object(wxapi, "check"):
            starter.main()
            self.assertEqual(set(self.uploads), {self.assets / "bed.png", self.assets / "win" / "day_0.jpg"})
            art = save_draft.call_args.args[1]
            self.assertNotIn('href="assets/', art)
            self.assertIn("?v=1", art)
            self.assertIn("?v=2", art)
            self.assertIn('href="https://mmbiz.qpic.cn/already/remote?v=1"', art)
            cache = json.loads((self.out / "mmbiz.json").read_text())
            self.assertEqual(len(cache), 2)
            self.uploads.clear()
            starter.main()                       # 第二次：mtime 没变，应全部命中缓存
            self.assertEqual(self.uploads, [])
            self.assertIn("?v=1", save_draft.call_args.args[1])

    def test_explicit_assets_dir_still_works(self):
        make_png(self.assets / "win" / "bed.png")
        with mock.patch.object(wxapi, "upload_image", side_effect=self.fake_upload):
            wxapi.localize('<image href="assets/win/bed.png"/>', self.assets,
                           self.out / "mmbiz.json", "TOK")
        self.assertEqual(self.uploads, [self.assets / "win" / "bed.png"])

    def test_phone_test_main_uses_sibling_assets_dir_and_cache(self):
        article = ('<!doctype html><body>'
                   '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 846 750 846">'
                   '<rect x="0" y="0" width="10" height="10"/>'
                   '<image href="assets/pic.png" x="0" y="0" width="10" height="10"/>'
                   '<image href="assets/win/day.jpg" x="0" y="10" width="10" height="10"/>'
                   '<animate attributeName="opacity" values="0;1" dur="1s" repeatCount="indefinite"/>'
                   '</svg></body>')
        make_png(self.assets / "pic.png")
        make_png(self.assets / "win" / "day.jpg")
        article_p = self.out / "article.html"
        article_p.write_text(article, encoding="utf-8")
        argv = ["phone_test.py", str(article_p), "0", "--push", "手机测试"]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(wxapi, "token", return_value="TOK"), \
             mock.patch.object(wxapi, "upload_image", side_effect=self.fake_upload), \
             mock.patch.object(wxapi, "save_draft", return_value="MID") as save_draft:
            phone_test.main()
            self.assertEqual(set(self.uploads), {self.assets / "pic.png", self.assets / "win" / "day.jpg"})
            body = save_draft.call_args.args[1]
            self.assertNotIn('href="assets/', body)
            self.assertTrue((self.out / "phone_test.html").exists())
            self.uploads.clear()
            phone_test.main()
            self.assertEqual(self.uploads, [])
            self.assertEqual(len(json.loads((self.out / "mmbiz.json").read_text())), 2)


if __name__ == "__main__":
    unittest.main()
