"""公众号官方接口：传图、传视频、存草稿、核对草稿。只用标准库。

准备（一次性）：
1. 公众号后台 → 设置与开发 → 基本配置：拿到 AppID、AppSecret；把你这台机器的出口 IP 加进「IP 白名单」
   （不知道出口 IP：curl ifconfig.me。报 40164 就是 IP 不在白名单，请核对可信出口是否在白名单）。
2. 设环境变量：export WX_APPID=wx... WX_SECRET=...
3. 如果你上网要走代理，而代理的出口 IP 才是白名单里的那个：export WX_PROXY=http://127.0.0.1:7890
   （只让这个脚本走代理，不受系统里别的代理变量影响）。

只存草稿，不发布。发布请自己在公众号后台点。
"""
import json, os, re, ssl, time, urllib.parse, urllib.request
import http.client
from pathlib import Path

API = "https://api.weixin.qq.com/cgi-bin"
QUERY_PATHS = {"/cgi-bin/token", "/cgi-bin/draft/get", "/cgi-bin/material/get_material"}


class WxError(RuntimeError):
    """微信明确返回了非零 errcode。消息里只有固定操作名和安全错误码。"""

    def __init__(self, op, code=None):
        self.op, self.code = op, code
        super().__init__(f"{op}失败：微信返回错误码 {code}" if code is not None else f"{op}失败：微信返回错误")


class WxUncertain(RuntimeError):
    """写请求超时、断连、重定向或响应不合预期：可能已经生效，不要自动重发。"""

    def __init__(self, op):
        self.op = op
        super().__init__(f"{op}结果不确定：网络异常或响应不符合预期，可能已经生效。请先到公众号后台核对，勿自动重发。")


class WxReadError(RuntimeError):
    """查询请求重试后仍失败，或返回结构无效。"""

    def __init__(self, op, reason="网络异常或响应无法解析（共尝试 3 次）"):
        self.op = op
        super().__init__(f"{op}失败：{reason}。")


class VideoPending(RuntimeError):
    """视频素材已上传但转码状态未确认。media_id 可留着另行核对，不要重传。"""

    def __init__(self, media_id):
        self.media_id = media_id
        super().__init__(f"视频素材已上传（media_id：{media_id}），但转码状态未确认。请保留该素材编号，稍后在公众号后台核对。")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None                           # 写请求不自动跟随 30x，避免被转发后重复提交


def _open(req, timeout=120, op="请求"):
    px = os.environ.get("WX_PROXY")
    handlers = [_NoRedirect(), urllib.request.ProxyHandler({"http": px, "https": px} if px else {}), urllib.request.HTTPSHandler(context=ssl.create_default_context())]
    query = urllib.parse.urlsplit(req.full_url).path in QUERY_PATHS
    attempts = 3 if query else 1              # 只有查询端点允许重试；写请求一次就停
    for i in range(attempts):
        try:
            with urllib.request.build_opener(*handlers).open(req, timeout=timeout) as r:
                return json.loads(r.read())
        except (OSError, http.client.HTTPException, ValueError):
            if i + 1 == attempts:
                raise (WxReadError(op) if query else WxUncertain(op)) from None
            time.sleep(5)


def _post(url, obj, op="请求"):
    # ensure_ascii=False 很重要：否则中文会变成 \uXXXX 存进草稿
    return _open(urllib.request.Request(url, data=json.dumps(obj, ensure_ascii=False).encode("utf-8"), headers={"Content-Type": "application/json"}), op=op)


def _raise_biz(op, d, write=False):
    """整数非零 errcode → WxError；errcode 存在但类型非法 → 写请求 WxUncertain，查询 WxReadError。"""
    if isinstance(d, dict) and "errcode" in d:
        c = d["errcode"]
        if type(c) is int:
            if c == 0:
                return
            raise WxError(op, c) from None
        raise (WxUncertain(op) if write else WxReadError(op, "返回结构无效")) from None


def _text(d, key):
    v = d.get(key) if isinstance(d, dict) else None
    return v if isinstance(v, str) and v.strip() else None


def _news_item(op, d):
    try:
        item = d["news_item"][0]
    except (KeyError, IndexError, TypeError):
        raise WxReadError(op, "返回结构无效") from None
    if not isinstance(item, dict):
        raise WxReadError(op, "返回结构无效") from None
    return item


def token():
    a, s = os.environ.get("WX_APPID"), os.environ.get("WX_SECRET")
    if not a or not s:
        raise SystemExit("先设环境变量 WX_APPID 和 WX_SECRET")
    d = _open(urllib.request.Request(f"{API}/token?grant_type=client_credential&appid={a}&secret={s}"), op="获取 token")
    _raise_biz("获取 token", d)
    tok = _text(d, "access_token")
    if not tok:
        raise WxReadError("获取 token", "响应里没有 access_token") from None
    return tok


def _multipart(field, path, ctype, extra=None):
    bd = "----b" + os.urandom(8).hex()
    body = (f'--{bd}\r\nContent-Disposition: form-data; name="{field}"; filename="{Path(path).name}"\r\nContent-Type: {ctype}\r\n\r\n').encode() + Path(path).read_bytes() + b"\r\n"
    for k, v in (extra or {}).items():
        body += f'--{bd}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    return body + f"--{bd}--\r\n".encode(), {"Content-Type": f"multipart/form-data; boundary={bd}"}


def _ctype(path):
    return "image/png" if str(path).lower().endswith(".png") else "image/jpeg"


def upload_image(tok, path):
    """正文里用的图：传到图床，返回 https://mmbiz.qpic.cn/... 地址。单张 ≤ 1MB，只收 jpg / png。"""
    body, hd = _multipart("media", path, _ctype(path))
    d = _open(urllib.request.Request(f"{API}/media/uploadimg?access_token={tok}", data=body, headers=hd), op="上传正文图")
    _raise_biz("上传正文图", d, write=True)
    url = _text(d, "url")
    if not url:
        raise WxUncertain("上传正文图") from None
    return url.replace("http://", "https://")


def upload_cover(tok, path):
    """封面：传成永久素材，返回 media_id（存草稿时的 thumb_media_id）。建议 900×383。"""
    body, hd = _multipart("media", path, _ctype(path))
    d = _open(urllib.request.Request(f"{API}/material/add_material?access_token={tok}&type=image", data=body, headers=hd), op="上传封面")
    _raise_biz("上传封面", d, write=True)
    mid = _text(d, "media_id")
    if not mid:
        raise WxUncertain("上传封面") from None
    return mid


def upload_video(tok, path, title, intro=""):
    """视频传成永久素材，等转码完返回 (media_id, vid)。正文里用 video_iframe(vid, 封面地址) 嵌进去。"""
    body, hd = _multipart("media", path, "video/mp4", {"description": json.dumps({"title": title, "introduction": intro}, ensure_ascii=False)})
    d = _open(urllib.request.Request(f"{API}/material/add_material?access_token={tok}&type=video", data=body, headers=hd), timeout=600, op="上传视频")
    _raise_biz("上传视频", d, write=True)
    mid = _text(d, "media_id")
    if not mid:
        raise WxUncertain("上传视频") from None
    for _ in range(30):                       # 转码要一会儿，vid 出来才能嵌
        try:
            info = _post(f"{API}/material/get_material?access_token={tok}", {"media_id": mid}, op="查询视频转码")
            _raise_biz("查询视频转码", info)
        except (WxError, WxReadError):
            raise VideoPending(mid) from None
        if not isinstance(info, dict):
            info = {}
        m = info.get("vid") or (re.search(r"apiv_\d+|wxv_\d+", json.dumps(info)) or [None])[0]
        if m:
            return mid, m
        time.sleep(6)
    raise VideoPending(mid)


def video_iframe(vid, cover_url, ratio=16 / 9, w=1280):
    from urllib.parse import quote
    return (f'<iframe class="video_iframe rich_pages wx_video_iframe" data-vidtype="2" data-mpvid="{vid}" data-cover="{quote(cover_url, safe="")}" '
            f'data-ratio="{ratio}" data-w="{w}" data-src="https://mp.weixin.qq.com/mp/readtemplate?t=pages/video_player_tmpl&amp;action=mpvideo&amp;auto=0&amp;vid={vid}"></iframe>')


def localize(article, assets_root, cache_path, tok):
    """把正文里所有 href="assets/…" 换成图床地址。
    - 按「文件名 + 修改时间」缓存到 cache_path，没变的图不重传。
    - 同一张图在正文里出现多次时，每一处后面加不同的 ?v=n：iPhone 微信里同一个地址在一张 SVG 里出现多次，
      有的请求永远不结束，那张 SVG 的动画就不启动。图床会忽略多余的参数，返回的还是同一张图。"""
    cache_p = Path(cache_path)
    cache = json.loads(cache_p.read_text()) if cache_p.exists() else {}
    for n in sorted(set(re.findall(r'href="(assets/[^"]+\.(?:jpe?g|png))"', article))):
        p = Path(assets_root) / n[len("assets/"):]
        key = f"{n}:{p.stat().st_mtime_ns}"
        if key not in cache:
            cache[key] = upload_image(tok, p)
            cache_p.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
            print("  上传", n, flush=True)
        article = article.replace(f'href="{n}"', f'href="{cache[key]}"')
    seen = {}

    def uniq(m):
        u = m.group(1); seen[u] = seen.get(u, 0) + 1
        return f'href="{u}&amp;v={seen[u]}"' if "?" in u else f'href="{u}?v={seen[u]}"'
    return re.sub(r'href="(https://mmbiz\.qpic\.cn/[^"]+)"', uniq, article)


def save_draft(tok, article, title, cover_path, author="", digest="", update=None):
    """存草稿。update = 已有草稿的 media_id 时是覆盖更新，否则新建。返回 media_id。
    常见报错：45002 = 正文太大（实测约 640KB 以内能过）；45166 之类 = 正文里有不允许的内容。"""
    art = {"title": title, "author": author, "digest": digest, "content": article,
           "thumb_media_id": upload_cover(tok, cover_path), "need_open_comment": 0, "only_fans_can_comment": 0}
    if update:
        op = "更新草稿"
        d = _post(f"{API}/draft/update?access_token={tok}", {"media_id": update, "index": 0, "articles": art}, op=op)
        _raise_biz(op, d, write=True)
        if not (isinstance(d, dict) and type(d.get("errcode")) is int and d["errcode"] == 0):
            raise WxUncertain(op) from None
        return update
    op = "新建草稿"
    d = _post(f"{API}/draft/add?access_token={tok}", {"articles": [art]}, op=op)
    _raise_biz(op, d, write=True)
    mid = _text(d, "media_id")
    if not mid:
        raise WxUncertain(op) from None
    return mid


TAGS = ["svg", "animate", "animateTransform", "set", "rect", "circle", "path", "image"]


def check(tok, media_id, local_article):
    """把草稿取回来，数一遍各种标签，和本地对比。公众号会悄悄删掉它不认的东西；数量一致才说明没被删。
    注意：取回来的属性名全是小写（attributename），所以按标签名数、不分大小写。"""
    d = _post(f"{API}/draft/get?access_token={tok}", {"media_id": media_id}, op="读回草稿")
    _raise_biz("读回草稿", d)
    remote = _news_item("读回草稿", d).get("content")
    if not isinstance(remote, str):
        raise WxReadError("读回草稿", "返回结构无效") from None
    rows = []
    for t in TAGS:
        lo = len(re.findall(rf"<{t}[\s>/]", local_article, re.I)); re_ = len(re.findall(rf"<{t}[\s>/]", remote, re.I))
        rows.append((t, lo, re_))
        print(f"  {t:<17} 本地 {lo:5d}  草稿 {re_:5d}{'' if lo == re_ else '  ⚠️ 被删了'}")
    return rows
