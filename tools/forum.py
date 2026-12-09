"""Чтение тем и разделов forum.adv-rp.com без сторонних библиотек."""
import html
import re
import time
import urllib.request
from html.parser import HTMLParser

BASE = "https://forum.adv-rp.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) KatrineHelper-law-sync/2.0",
    "Accept-Language": "ru-RU,ru;q=0.9",
}
BLOCK = {"p", "div", "li", "tr", "br", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "blockquote", "hr"}
VOID = {"br", "img", "hr", "input", "meta", "link", "source", "wbr", "area", "col", "embed"}
ZW = re.compile("[​‌‍⁠﻿­]")


def fetch(url, tries=3):
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read().decode("utf-8", "replace"), r.url
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(4 * (attempt + 1))
    raise RuntimeError(f"не удалось скачать {url}: {last}")


class _Posts(HTMLParser):
    """Достаёт посты темы: автор, номер поста, дата правки и текст без цитат."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.posts = []
        self.cur = None
        self.depth = 0      # глубина внутри bbWrapper
        self.skip = 0       # глубина внутри цитаты, скрипта или заголовка спойлера
        self.quoted = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = (a.get("class") or "").split()
        if tag == "article" and "message--post" in cls:
            self.cur = {"author": a.get("data-author") or "", "id": (a.get("data-content") or "").replace("post-", ""),
                        "text": "", "quoted": False, "edited": None, "date": None}
            self.posts.append(self.cur)
            return
        if self.cur is None:
            return
        if tag == "time" and self.cur["date"] is None and a.get("datetime"):
            self.cur["date"] = a.get("datetime")
        if self.depth == 0:
            if tag == "div" and "bbWrapper" in cls:
                self.depth = 1
            return
        if self.skip:
            if tag not in VOID:
                self.skip += 1
            return
        # Цитата чужого поста (с подписью "X сказал(а):") не часть документа. Цитата без подписи
        # часть: в УК так оформлены определения глав.
        if tag in ("script", "style") or (tag == "blockquote" and a.get("data-quote")) \
                or "bbCodeBlock-title" in cls or "bbCodeSpoiler-button" in cls or "bbCodeBlock-expandLink" in cls:
            if tag == "blockquote":
                self.cur["quoted"] = True
            self.skip = 1
            return
        if tag in BLOCK:
            self.cur["text"] += "\n"
        if tag not in VOID:
            self.depth += 1

    def handle_startendtag(self, tag, attrs):
        if self.depth and not self.skip and tag in BLOCK:
            self.cur["text"] += "\n"

    def handle_endtag(self, tag):
        if self.cur is None or not self.depth or tag in VOID:
            return
        if self.skip:
            self.skip -= 1
            return
        self.depth -= 1
        if self.depth and tag in BLOCK:
            self.cur["text"] += "\n"

    def handle_data(self, data):
        if self.cur is not None and self.depth and not self.skip:
            self.cur["text"] += data


def clean(text):
    text = ZW.sub("", text).replace("\xa0", " ")
    text = re.sub(r"(?<=[а-яё])`(?=[а-яё])", "ё", text)  # на форуме "ё" иногда набрана как `
    # BBCode, вставленный как текст (шаблоны в блоках кода): [td], [FONT=...], [/SIZE] и т.п.
    text = re.sub(r"\[/?(?:td|tr|th|table|font|size|center|left|right|justify|b|i|u|s|color|spoiler|quote|img|url|list|indent|\*)(?:=[^\]]*)?\]",
                  "", text, flags=re.I)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    out = []
    for ln in lines:
        if not ln or ln.startswith("Нажмите, чтобы раскрыть") or ln == "Спойлер":
            continue
        out.append(ln)
    return "\n".join(out)


RE_EDIT = re.compile(r'message-lastEdit.*?datetime="([^"]+)"', re.S)


def thread(url, max_pages=40):
    """Все посты темы по страницам. Возвращает (заголовок, автор темы, посты)."""
    base = re.sub(r"/(page-\d+|unread)?/?$", "", url.rstrip("/"))
    posts, title = [], ""
    for page in range(1, max_pages + 1):
        h, _ = fetch(base + "/" if page == 1 else f"{base}/page-{page}")
        if page == 1:
            m = re.search(r'<h1 class="p-title-value">(.*?)</h1>', h, re.S)
            title = html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip() if m else ""
        p = _Posts()
        p.feed(h)
        # дата последней правки поста
        for chunk in re.split(r'(?=<article class="message message--post)', h)[1:]:
            pid = re.search(r'data-content="post-(\d+)"', chunk)
            ed = RE_EDIT.search(chunk.split("</article>")[0])
            if pid and ed:
                for x in p.posts:
                    if x["id"] == pid.group(1):
                        x["edited"] = ed.group(1)
        for x in p.posts:
            x["text"] = clean(x["text"])
        if page > 1 and posts and p.posts and p.posts[0]["id"] == posts[0]["id"]:
            break  # форум вернул первую страницу: страниц больше нет
        posts.extend(p.posts)
        if f"/page-{page + 1}" not in h:
            break
        time.sleep(1)
    starter = posts[0]["author"] if posts else ""
    return title, starter, posts


def forum_threads(url, max_pages=10):
    """Темы раздела: [(id, заголовок, url)], закреплённые и обычные, без повторов."""
    base = url.rstrip("/")
    seen, out = set(), []
    for page in range(1, max_pages + 1):
        h, _ = fetch(base + "/" if page == 1 else f"{base}/page-{page}")
        for m in re.finditer(r'<div class="structItem-title">(.*?)</div>', h, re.S):
            links = re.findall(r'<a href="(/threads/[^"]*?\.(\d+)/)"[^>]*>([^<]*)</a>', m.group(1))
            if not links:
                continue
            href, tid, name = links[-1]
            if tid in seen:
                continue
            seen.add(tid)
            out.append((tid, html.unescape(name).strip(), BASE + href))
        if f"/page-{page + 1}" not in h:
            break
        time.sleep(1)
    return out
