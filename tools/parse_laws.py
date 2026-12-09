#!/usr/bin/env python3
"""Собирает базу законов Blue (data/laws.json) с forum.adv-rp.com для Katrine Helper.

Что попадает в базу: список tools/sources.json. Кроме того, раздел "Законодательная база"
просматривается целиком: новый кодекс или ФЗ попадает в базу сам, без правки списка.

Как выбирается текст темы. На форуме действующая редакция лежит в первом посте и правится
на месте, а ниже идут сообщения "Внесены поправки", "было/стало" и тексты законопроектов.
Поэтому берутся посты автора темы, а посты других людей только если это продолжение документа
(новая глава, которой ещё нет в тексте). Пост "Законопроект был упразднен" убирает документ из базы.

Запуск: GitHub Actions (.github/workflows/update_laws.yml) или вручную: python tools/parse_laws.py
Без сторонних библиотек. Ключ --dry только печатает результат, файлы не меняет.
"""
import datetime
import hashlib
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forum  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SOURCES = ROOT / "tools" / "sources.json"
DATA = Path(sys.argv[sys.argv.index("--data") + 1]) if "--data" in sys.argv else ROOT / "data"  # для проверки вне репозитория
GUIDES = DATA / "guides.json"
OUT = DATA / "laws.json"
VERSION_FILE = DATA / "laws_version.json"

MAX_TEXT = 1500
ROMAN = "IVXLC"

# "Глава 1", "ГЛАВА IV", "Раздел 2", "§ I", а также "Глава первая" и "Глава девять" словом.
RE_CHAPTER = re.compile(r"^(?:(?:Глава|ГЛАВА|Раздел|РАЗДЕЛ|Часть|ЧАСТЬ|§)\s*[\dIVXLC]+|(?:Глава|ГЛАВА|Раздел|РАЗДЕЛ)\s+(?:перв|втор|трет|четв[её]рт|пят|шест|седьм|восьм|девят|десят|одиннадцат|двенадцат)[а-яё]*)\b\.?\s*(.*)$", re.I)
RE_ROMAN_HEAD = re.compile(r"^([IVXLC]+)[.)]?\s+([А-ЯЁA-Z].{2,150})$")
RE_ARTICLE = re.compile(r"^(?:Статья\s+)?\[?(\d{1,3}(?:\.\d{1,3}){0,3})\.?\]?\.?\s*[).:-]?\s+(.+)$", re.I)
RE_ARTICLE_ONLY = re.compile(r"^(?:Статья\s+)?\[?(\d{1,3}(?:\.\d{1,3}){0,3})\]?\.?$", re.I)
RE_WANTED = re.compile(r"(\d)\s*(?:-?я|-?ой|-?ая)?\s*(?:степен\w*|уровен\w*)\s+розыск", re.I)
RE_FINE = re.compile(r"(до\s+|от\s+)?(\d[\d .]{2,})\s*\$", re.I)
RE_COURT_FINE = re.compile(r"(?:решени\w+\s+суда|судебн\w+\s+решени\w+|по\s+решению\s+суда)", re.I)
RE_REPEALED = re.compile(r"(?:законопроект|закон|кодекс|документ)\s+(?:был\s+)?упраздн[её]н", re.I)
RE_NOTICE = re.compile(r"^(?:Внесены|Введены|Приняты|Утверждены|Были утверждены|Обновлено|Обновлен|Изменено|Добавлено|Было|Стало|"
                       r"Законопроект|В связи с|В соответствии с|Исходя из|Согласно|На основании|upd|update|Текст, подверженный|"
                       r"До внесения|Старая редакция|Редакция от|Удалено|Учитывая|Во исполнение|В целях)", re.I)


# ---------------------------------------------------------------- выбор постов

def norm_line(s):
    return re.sub(r"\W+", " ", s.lower()).strip()


def pick_text(posts, starter, mode="doc"):
    """Текст документа из постов темы. mode: doc (по умолчанию), first (только первый пост)."""
    return "\n".join(pick_posts(posts, starter, mode))


def pick_posts(posts, starter, mode="doc"):
    """Посты, из которых состоит документ: первый пост и его продолжения."""
    if not posts:
        return []
    if mode == "first":
        return [posts[0]["text"]]
    parts = [posts[0]["text"]]
    seen = {norm_line(x) for x in posts[0]["text"].split("\n") if len(x) > 25}
    for p in posts[1:]:
        t = p["text"]
        if len(t) < 200 or p.get("quoted"):
            continue
        first = "\n".join(t.split("\n")[:3])
        if RE_NOTICE.search(first.split("\n")[0]) or re.search(r"\bБыло\b|\bСтало\b|законопроект", first, re.I):
            continue
        lines = [norm_line(x) for x in t.split("\n") if len(x) > 25]
        if not lines:
            continue
        overlap = sum(1 for x in lines if x in seen) / len(lines)
        own = p["author"] == starter
        head = bool(RE_CHAPTER.match(t.split("\n")[0]))
        # Пост автора темы с новой главой это продолжение документа. Чужой пост берётся,
        # только если начинается с главы и почти не повторяет уже собранный текст.
        if own and (head or overlap <= 0.3) or not own and head and overlap <= 0.1:
            parts.append(t)
            seen.update(lines)
    return parts


def repealed(posts, starter):
    """Тему закрыли постом "Законопроект был упразднен": документ больше не действует."""
    for p in posts[-3:]:
        t = p["text"]
        if not p.get("quoted") and len(t) < 300 and RE_REPEALED.search(t):
            return True
    return False


# ---------------------------------------------------------------- статьи

def parse_wanted(text):
    m = RE_WANTED.search(text)
    return int(m.group(1)) if m else None


def parse_fine(text):
    """Штраф статьи: f, если сумма твёрдая; fmax, если "до N$" или штраф назначает суд."""
    m = RE_FINE.search(text)
    if not m:
        return None, None
    digits = re.sub(r"\D", "", m.group(2))
    if not digits:
        return None, None
    v = int(digits)
    upto = (m.group(1) or "").strip().lower() == "до"
    if upto or RE_COURT_FINE.search(text[:m.start()]):
        return None, v
    return v, None


def roman_to_int(s):
    vals = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
    total, prev = 0, 0
    for ch in reversed(s.upper()):
        v = vals.get(ch, 0)
        total = total - v if v < prev else total + v
        prev = max(prev, v)
    return total


def is_chapter(line, roman=True):
    if RE_CHAPTER.match(line) and len(line) <= 160:
        return True
    m = roman and RE_ROMAN_HEAD.match(line)
    return bool(m and roman_to_int(m.group(1)) <= 40 and not line.rstrip().endswith((",", ";", ":")))


RE_STATYA = re.compile(r"^[СC](?:татья|ТАТЬЯ)\s*(\d{1,3}(?:\.\d{1,3})?)\.?\s*[:.-]?\s*(.*)$")
RE_ITEM = re.compile(r"^(\d{1,2})[.)]\s+(.+)$")


def parse_articles(text, keep_numbers=False):
    """Статьи документа.

    keep_numbers: нумерация как у старого парсера (УК, АК, ПК: клиент рассчитан на неё).
    Иначе в законах со строками "Статья N. Название" и пунктами "1.", "2." пункты получают
    номера N.1, N.2, а вложенные списки после двоеточия остаются текстом своего пункта.
    """
    lines = text.split("\n")
    # В документе с главами римские "I. ..." это пункты внутри статей, а не разделы.
    roman = not any(RE_CHAPTER.match(x) for x in lines)
    if not keep_numbers and sum(1 for x in lines if RE_STATYA.match(x)) >= 3:
        return section_headings(parse_statya(lines, roman))
    articles = []
    chapter = ""
    cur = None

    def flush():
        if cur and cur["t"].strip():
            articles.extend(finish(cur))

    pending_num = None
    for line in lines:
        if is_chapter(line, roman):
            flush()
            cur = None
            pending_num = None
            chapter = line[:150]
            continue
        if pending_num:
            flush()
            cur = {"n": pending_num, "ch": chapter, "t": line}
            pending_num = None
            continue
        mo = RE_ARTICLE_ONLY.match(line)
        if mo:
            pending_num = mo.group(1)
            continue
        ma = RE_ARTICLE.match(line)
        if ma and len(ma.group(2)) > 3:
            flush()
            cur = {"n": ma.group(1), "ch": chapter, "t": ma.group(2)}
            if re.match(r"статья", line, re.I):
                cur["_st"] = True
            continue
        if cur is not None:
            cur["t"] += "\n" + line
        else:
            cur = {"n": "0", "ch": chapter or "Общие положения", "t": line}
    flush()
    return section_headings(articles)


def finish(a):
    """Уровень розыска и штраф статьи. Длинная статья делится на части "12", "12 ч.2", "12 ч.3":
    так текст не теряется, а одна запись не разрастается."""
    t = a["t"].strip()
    w = parse_wanted(t)
    if w:
        a["w"] = w
    f, fmax = parse_fine(t)
    if f:
        a["f"] = f
    if fmax:
        a["fmax"] = fmax
    parts, buf = [], ""
    for line in t.split("\n"):
        while len(line) > MAX_TEXT:  # строка длиннее лимита режется по пробелу
            cut = line.rfind(" ", 0, MAX_TEXT)
            cut = cut if cut > MAX_TEXT // 2 else MAX_TEXT
            if buf:
                parts.append(buf)
                buf = ""
            parts.append(line[:cut])
            line = line[cut:].strip()
        if buf and len(buf) + len(line) + 1 > MAX_TEXT:
            parts.append(buf)
            buf = ""
        buf = buf + "\n" + line if buf else line
    if buf:
        parts.append(buf)
    a["t"] = parts[0] if parts else t
    out = [a]
    for i, p in enumerate(parts[1:], 2):
        out.append({"n": f"{a['n']} ч.{i}", "ch": a["ch"], "t": p})
    return out


def parse_statya(lines, roman):
    """Законы вида "Статья N. Название" + пункты "1.", "2.": статья N и пункты N.1, N.2."""
    out, chapter, cur = [], "", None
    num, last_k, nested_k, untitled = None, 0, 0, False

    def flush():
        if cur and cur["t"].strip():
            out.extend(finish(cur))

    for line in lines:
        if is_chapter(line, roman):
            flush()
            cur, num = None, None
            chapter = line[:150]
            continue
        ms = RE_STATYA.match(line)
        if ms:
            flush()
            num, last_k, nested_k = ms.group(1), 0, 0
            cur = {"n": num, "ch": chapter, "t": ms.group(2), "_st": True}
            untitled = not ms.group(2).strip()
            continue
        md = RE_ARTICLE.match(line)
        if md and "." in md.group(1):
            flush()
            cur, nested_k = {"n": md.group(1), "ch": chapter, "t": md.group(2)}, 0
            # "6.1 Адвокат вправе:" внутри статьи 6: дальше пункты "1." это его вложенный список
            parts = md.group(1).split(".")
            last_k = int(parts[-1]) if num is not None and len(parts) == 2 and parts[0] == num else 0
            continue
        mi = RE_ITEM.match(line)
        if mi and num is not None and not untitled:
            k = int(mi.group(1))
            body = mi.group(2).strip()
            # Номер подходит и вложенному списку, и статье: пункт статьи длиннее и сам открывает список.
            parent_like = k == last_k + 1 and (body.endswith(":") or len(body) > 80)
            if nested_k and k == nested_k + 1 and not parent_like:
                nested_k = k  # следующий пункт вложенного списка
            elif k == last_k + 1:
                flush()
                cur = {"n": f"{num}.{k}", "ch": chapter, "t": mi.group(2)}
                last_k, nested_k = k, 0
                continue
            elif k == 1 and cur is not None:
                nested_k = 1  # вложенный список внутри пункта
            if cur is not None:
                cur["t"] += "\n" + line
            continue
        if cur is not None:
            cur["t"] += "\n" + line if cur["t"] else line
        else:
            cur = {"n": "0", "ch": chapter or "Общие положения", "t": line}
    flush()
    return out


def section_headings(arts):
    """Пункт "12. Война за контейнеры" с подпунктами 12.1, 12.2 открывает раздел.

    Сам пункт остаётся статьёй, а он и его подпункты получают раздел "12. Война за контейнеры".
    Так делятся Правила МВД и ФЗ со статьями без глав. Внутри глав ("Глава 1", "ГЛАВА I")
    ничего не меняется: в кодексах это статьи-заголовки, клиент группирует их сам.
    """
    out, chapter, base_ch = [], None, None
    for i, a in enumerate(arts):
        n = a["n"]
        nxt = arts[i + 1]["n"] if i + 1 < len(arts) else ""
        title = a["t"].strip()
        if base_ch != a["ch"]:
            base_ch, chapter = a["ch"], None
        free = not re.match(r"(Глава|ГЛАВА|Раздел|РАЗДЕЛ|Часть|ЧАСТЬ|§)", a["ch"] or "")
        if free and re.fullmatch(r"\d+", n) and nxt.startswith(n + ".") and len(title) <= 160 and "\n" not in title:
            chapter = (f"Статья {n}. " if a.get("_st") else f"{n}. ") + title
            chapter = chapter[:150]
        if chapter and n != "0":
            a = dict(a, ch=chapter)
        a.pop("_st", None)
        out.append(a)
    return out


def chunk_fallback(text):
    """Если нумерации нет, режем на куски по ~800 символов, главы сохраняем."""
    out, buf, n, chapter = [], "", 1, ""

    def push():
        nonlocal buf, n
        if buf.strip():
            out.extend(finish({"n": f"§{n}", "ch": chapter, "t": buf.strip()}))
            n += 1
        buf = ""

    for line in text.split("\n"):
        if is_chapter(line):
            push()
            chapter = line[:150]
            continue
        if len(buf) + len(line) > 800 and buf:
            push()
        buf += line + "\n"
    push()
    return out


def strip_helpers(text):
    """Реклама сторонних хелперов (что скачать, ссылки, установка) в базу Katrine Helper не идёт."""
    out, skipping = [], False
    for line in text.split("\n"):
        if re.search(r"используют два хелпера", line, re.I):
            skipping = True
        if skipping:
            if re.search(r"Видео-Инструкция по установке", line, re.I):
                skipping = False
            continue
        line = re.sub(r"команда\s+/\S+\s+для\s+\S+\s?helper[,.]?\s*", "", line, flags=re.I)
        if re.search(r"helper|хелпер", line, re.I):
            continue
        out.append(line)
    return "\n".join(out)


def build_doc(src, title, posts, starter):
    text = pick_text(posts, starter, src.get("mode", "doc"))
    if src.get("kind") == "guide":
        text = strip_helpers(text)  # в законах и правилах слово "хелпер" бывает частью нормы
    if src.get("mode") == "each":
        arts = []
        for i, p in enumerate(posts):
            if len(p["text"]) < 150 or p.get("quoted"):
                continue
            head = p["text"].split("\n")[0]
            m = re.search(r"№\s*(\d+[\w-]*)", head)
            arts.extend(finish({"n": m.group(1) if m else str(i), "ch": "", "t": p["text"]}))
    elif src.get("mode") == "posts":
        # Каждый пост отдельный раздел, его первая строка название: так устроены описания должностей.
        arts = []
        for i, t in enumerate(pick_posts(posts, starter), 1):
            if src.get("kind") == "guide":
                t = strip_helpers(t)
            head, _, body = t.partition("\n")
            arts.extend(finish({"n": str(i), "ch": head[:150], "t": body.strip() or head}))
    else:
        arts = parse_articles(text, src.get("keep_numbers", False))
        # Документ почти без нумерации: весь текст лёг в "0". Тогда он делится на куски по главам.
        zero = sum(len(a["t"]) for a in arts if a["n"] == "0" or a["n"].startswith("0 ч."))
        if len(arts) < 3 or zero > 0.5 * max(1, sum(len(a["t"]) for a in arts)):
            arts = chunk_fallback(text)
    return arts


# ---------------------------------------------------------------- база

def doc_hash(arts):
    return hashlib.sha1(json.dumps(arts, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:12]


def load_guides(skip):
    """Пособия из data/guides.json, которых нет в списке тем форума."""
    if not GUIDES.exists():
        return []
    try:
        data = json.loads(GUIDES.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"[err] guides.json: {e}", file=sys.stderr)
        return []
    out = []
    for d in data.get("docs", []) if isinstance(data, dict) else data:
        if isinstance(d, dict) and d.get("id") and d["id"] not in skip and isinstance(d.get("articles"), list):
            d = dict(d)
            d["kind"] = "guide"
            out.append(d)
    return out


def short_id(title):
    """Короткое имя нового документа из заголовка темы: "Федеральный закон «О финансах»" → "ФЗ о финансах"."""
    t = re.sub(r"^(Важно|Информация)\s+", "", title).strip()
    t = re.sub(r"[«»\"“”„]", "", t).strip(" .")
    t = re.sub(r"^Федеральный\s+закон\s+", "ФЗ ", t, flags=re.I)
    t = re.sub(r"^Конституционный\s+закон\s+", "КЗ ", t, flags=re.I)
    t = re.sub(r"^(ФЗ|КЗ)\s+О(б?)\s", lambda m: f"{m.group(1)} о{m.group(2)} ", t)
    return t[:60]


def collect_sources(sources, errors):
    docs = list(sources["docs"])
    known = {str(d["tid"]) for d in docs} | {str(x) for x in sources.get("ignore", [])}
    for w in sources.get("watch", []):
        try:
            threads = forum.forum_threads(w["forum"])
        except Exception as e:  # noqa: BLE001
            errors.append(f"раздел {w['forum']}: {e}")
            continue
        for tid, name, url in threads:
            if tid in known:
                continue
            known.add(tid)
            docs.append({"id": short_id(name), "title": re.sub(r"^(Важно|Информация)\s+", "", name), "tid": tid,
                         "group": w.get("group", "Законы"), "auto": True})
            print(f"[new] {tid} {name}", file=sys.stderr)
    return docs


def change_line(sid, old_arts, new_arts):
    """Строка для игрового чата: какие статьи изменились. Без скобок: так пишутся все тексты хелпера."""
    def base(n):
        return n.split(" ч.")[0]

    def group(arts):
        m = {}
        for a in arts:
            m[base(a["n"])] = m.get(base(a["n"]), "") + "\n" + a["t"]
        return m

    old_map, new_map = group(old_arts), group(new_arts)
    changed = [n for n in new_map if n != "0" and old_map.get(n) != new_map[n]]
    removed = [n for n in old_map if n != "0" and n not in new_map]
    if not changed and not removed:
        return []
    if changed and len(changed) <= 8:
        line = f"{sid}: изменены статьи {', '.join(changed)}"
    elif changed:
        line = f"{sid}: изменено статей {len(changed)}"
    else:
        line = f"{sid}:"
    if removed:
        line += ("," if changed else "") + f" убрано статей {len(removed)}"
    return [line]


def next_version(prev):
    v = datetime.datetime.now(datetime.timezone.utc).strftime("%Y.%m.%d.%H%M")
    if prev and v <= prev:
        v = prev + ".1"
    return v


def main():
    dry = "--dry" in sys.argv
    sources = json.loads(SOURCES.read_text(encoding="utf-8"))
    old_data = {}
    if OUT.exists():
        try:
            old_data = json.loads(OUT.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            old_data = {}
    old = {d["id"]: d for d in old_data.get("docs", []) if d.get("kind") != "guide" or d.get("tid")}
    old_guides = [d for d in old_data.get("docs", []) if d.get("kind") == "guide" and not d.get("tid")]

    errors, changes, docs = [], [], []
    for src in collect_sources(sources, errors):
        sid, tid = src["id"], str(src["tid"])
        url = f"{forum.BASE}/threads/{tid}/"
        try:
            title, starter, posts = forum.thread(url, max_pages=src.get("pages", 5))
        except Exception as e:  # noqa: BLE001
            errors.append(f"{sid}: {e}")
            if sid in old:
                docs.append(old[sid])  # форум недоступен: остаётся прежняя редакция
            continue
        if repealed(posts, starter):
            if sid in old:
                changes.append(f"{sid}: упразднён, убран из базы")
            print(f"[off] {sid}: упразднён", file=sys.stderr)
            continue
        arts = build_doc(src, title, posts, starter)
        prev = old.get(sid)
        # Защита от сбоя форума: документ, который вдруг потерял больше половины статей, не заменяется.
        if prev and len(arts) < len(prev.get("articles", [])) * 0.5:
            errors.append(f"{sid}: статей {len(arts)} вместо {len(prev['articles'])}, оставлена прежняя редакция")
            docs.append(prev)
            continue
        h = doc_hash(arts)
        doc = {"id": sid, "title": src["title"], "url": url, "tid": tid, "group": src.get("group", "Законы"), "hash": h, "articles": arts}
        if src.get("kind"):
            doc["kind"] = src["kind"]
        if prev is None:
            changes.append(f"{sid}: добавлен")
        elif prev.get("hash") != h:
            changes.extend(change_line(sid, prev.get("articles", []), arts))
        docs.append(doc)
        print(f"[ok] {sid}: {len(arts)} статей", file=sys.stderr)
        time.sleep(1)

    if not docs:
        print("ничего не скачано", file=sys.stderr)
        sys.exit(1)

    guides = load_guides({d["id"] for d in docs})
    if doc_hash(guides) != doc_hash(old_guides):
        changes.append("Пособия: " + (", ".join(d["id"] for d in guides) if guides else "убраны"))
    docs.extend(guides)
    # Пособия в конце базы, как раньше: от порядка зависят равные места в поиске и подбор для ИИ.
    docs.sort(key=lambda d: d.get("kind") == "guide")

    # В игре видны первые пять строк изменений: много новых документов сворачиваются в одну строку.
    added = [c[:-len(": добавлен")] for c in changes if c.endswith(": добавлен")]
    if len(added) > 3:
        rest = [c for c in changes if not c.endswith(": добавлен")]
        names = ", ".join(added[:6]) + (f" и ещё {len(added) - 6}" if len(added) > 6 else "")
        changes = rest + [f"Новые документы: {names}"]

    for e in errors:
        print("[err]", e, file=sys.stderr)
    if not changes and OUT.exists():
        print("изменений нет", file=sys.stderr)
        return
    version = next_version(str(old_data.get("version") or ""))
    data = {"server": sources.get("server", "Blue"), "version": version, "changes": changes, "docs": docs}
    print(f"версия {version}, документов {len(docs)}, статей {sum(len(d['articles']) for d in docs)}", file=sys.stderr)
    print("\n".join(changes), file=sys.stderr)
    if dry:
        return
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    VERSION_FILE.write_text(json.dumps({"version": version, "changes": changes}, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
