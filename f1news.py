"""F1 中文速递：抓十几家 F1 媒体（英、意、德）的最新新闻、官方视频和社区热帖，
加上积分榜、赛程和上一站赛果，用 gpt-6-luna 翻成中文，生成本地网页 index.html。

用法：
    双击「更新新闻.bat」          立即更新并打开网页
    py -3 f1news.py --auto        定时任务用：比赛周末每 10 分钟、平时每 30 分钟才真正更新一次
需要环境变量 OPENAI_API_KEY。翻译结果会缓存，重复运行只翻译新冒出来的内容。
"""

import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from openai import OpenAI

HERE = Path(__file__).resolve().parent
CACHE = HERE / "cache.json"
OUT = HERE / "index.html"
TEMPLATE = HERE / "template.html"
LOG = HERE / "update.log"
LOCK = HERE / ".updating"
MODEL = "gpt-6.1-terra"    # 翻译质量比 luna 好，贵一些但额度用不完
MAX_STORIES = 100          # 页面上最多显示多少条新闻（同一事件多家报道算一条）
MAX_AGE = timedelta(hours=72)
BATCH = 10
CST = timezone(timedelta(hours=8))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"}

# 顺序也是“谁的报道当主稿”的优先级
FEEDS = {
    "F1 官网": "https://www.formula1.com/en/latest/all.xml",
    "The Race": "https://www.the-race.com/category/formula-1/feed/",
    "BBC Sport": "https://feeds.bbci.co.uk/sport/formula1/rss.xml",
    "Motorsport.com": "https://www.motorsport.com/rss/f1/news/",
    "RaceFans": "https://www.racefans.net/feed/",
    "Sky Sports": "https://www.skysports.com/rss/12433",
    "Racer": "https://racer.com/category/f1/feed/",
    "ESPN": "https://www.espn.com/espn/rss/f1/news",
    "F1i": "https://f1i.com/feed",
    "Crash.net": "https://www.crash.net/rss/f1",
    "GPFans": "https://www.gpfans.com/en/rss.xml",
    "FormulaPassion（意）": "https://www.formulapassion.it/feed",
    "Motorsport（德）": "https://de.motorsport.com/rss/f1/news/",
}
YOUTUBE = "https://www.youtube.com/feeds/videos.xml?channel_id=UCB_qr75-ydFVKSF9Dmo6izg"  # F1 官方频道
REDDIT = "https://www.reddit.com/r/formula1/top.rss?t=day"
ERGAST = "https://api.jolpi.ca/ergast/f1/current/"
MEDIA = "{http://search.yahoo.com/mrss/}"
ATOM = "{http://www.w3.org/2005/Atom}"

NAMES_HINT = ("车手车队用中文 F1 圈常用译名（维斯塔潘、汉密尔顿、勒克莱尔、诺里斯、皮亚斯特里、拉塞尔、安东内利、阿隆索、"
              "贝尔曼、法拉利、红牛、迈凯伦、梅赛德斯、阿斯顿·马丁、威廉姆斯、阿尔派、哈斯、凯迪拉克、奥迪等）")


def log(msg):
    line = f"{datetime.now(CST):%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        if LOG.exists() and LOG.stat().st_size > 300_000:
            LOG.write_text(LOG.read_text(encoding="utf-8")[-100_000:], encoding="utf-8")
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_key():
    key = os.environ.get("OPENAI_API_KEY")
    if not key and sys.platform == "win32":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                key = winreg.QueryValueEx(k, "OPENAI_API_KEY")[0]
        except OSError:
            pass
    if not key:
        sys.exit("找不到 OPENAI_API_KEY。")
    return key


def get(url):
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=25).read()


def clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def sid_of(link):
    return hashlib.md5(link.encode()).hexdigest()[:8]


def ask_json(client, prompt):
    r = client.responses.create(model=MODEL, input=prompt, reasoning={"effort": "low"},
                                text={"format": {"type": "json_object"}})
    return json.loads(r.output_text)


# 不是 F1 的新闻（MotoGP、超级摩托、印地赛车、BBC 的其他赛车栏目等）按网址直接剔除
OFF_TOPIC = re.compile(r"motogp|/moto[23]\b|superbike|/sbk|/wsbk|/indycar|/nascar|/formula-e|/wec/|/rally|"
                       r"bbc\.co\.uk/iplayer|bbc\.co\.uk/sport/motorsport", re.I)


def is_f1_link(source, link):
    if OFF_TOPIC.search(link):
        return False
    if source.startswith("FormulaPassion") and "/f1/" not in link:
        return False  # 这个意大利源把 MotoGP 等也混在一起，只要 F1 栏目
    return True


# ======================= 新闻 =======================
def parse_feed(source, data):
    items = []
    for it in ET.fromstring(data).findall(".//item"):
        title = clean(it.findtext("title"))
        link = (it.findtext("link") or "").strip()
        if not title or not link:
            continue
        title = re.sub(r"\s*\|\s*Formula 1\s*$", "", title)
        title = re.sub(r"^F1\s*\|\s*", "", title)
        try:
            when = parsedate_to_datetime(it.findtext("pubDate")).astimezone(timezone.utc).isoformat()
        except Exception:
            when = None  # F1 官网的源不带时间，之后用“第一次看到的时间”
        img = None
        enc = it.find("enclosure")
        if enc is not None and (enc.get("type") or "").startswith("image"):
            img = enc.get("url")
        for tag in ("content", "thumbnail"):
            m = it.find(MEDIA + tag)
            if img is None and m is not None and m.get("url"):
                img = m.get("url")
        if img is None:
            m = re.search(r'<img[^>]+src="([^"]+)"', it.findtext("description") or "")
            if m:
                img = m.group(1)
        items.append({"source": source, "title": title, "link": link, "img": img,
                      "desc": clean(it.findtext("description"))[:600], "time": when})
    return items


def og_image(url):
    try:
        page = get(url)[:300_000].decode("utf-8", "replace")
        m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', page) or \
            re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image', page)
        return re.sub(r"\bw_\d{3,4}\b", "w_640", html.unescape(m.group(1))) if m else ""
    except Exception:
        return ""


def fetch_news(cache):
    def one(pair):
        name, url = pair
        try:
            return parse_feed(name, get(url))
        except Exception as e:
            log(f"  {name} 抓取失败：{str(e)[:80]}")
            return []
    with ThreadPoolExecutor(8) as ex:
        items = [i for lst in ex.map(one, FEEDS.items()) for i in lst]

    seen = cache.setdefault("__seen__", {})
    now = datetime.now(timezone.utc)
    for n, i in enumerate(items):
        if i["link"] not in seen:
            # 第一次看到的时间：没有发布时间的源按出现顺序往前错开，保持先后
            seen[i["link"]] = (now - timedelta(minutes=3 * n)).isoformat() if not i["time"] else now.isoformat()
        i["added"] = seen[i["link"]]
        if not i["time"]:
            i["time"] = seen[i["link"]]

    cutoff = (now - MAX_AGE).isoformat()
    items = [i for i in items if i["time"] >= cutoff and is_f1_link(i["source"], i["link"])]
    items.sort(key=lambda i: i["time"], reverse=True)
    uniq, keys = [], set()
    for i in items:
        k = re.sub(r"[^a-z0-9]+", " ", i["title"].lower()).strip()
        if k not in keys and i["link"] not in {u["link"] for u in uniq}:
            keys.add(k)
            uniq.append(i)
    return uniq[:300]


TRANSLATE_PROMPT = f"""你是 F1 中文媒体编辑。下面是一批新抓到的 F1 新闻（可能是英文、意大利文或德文），逐条处理成中文：
- title：中文标题，简洁有力，像中文体育媒体的标题
- summary：根据标题和简介写 1～2 句中文摘要；信息不足就只概括标题，不要编造
- tags：涉及的车队和车手，最多 4 个
- kind：从 [比赛, 转会, 技术, 规则, 采访, 其他] 里选一个
- same：如果这条和【已有新闻】或本批中更早的某条说的是同一件事（同一事件/同一消息的不同报道），填那条的 sid；否则填 null
- f1：这条是不是 F1 相关新闻（F1 本身，或 F2/F3 等 F1 阶梯赛事）。MotoGP、超级摩托、印地赛车、纳斯卡、
  WEC 耐力赛、拉力赛等其他赛事的新闻填 false；F1 车手/车队谈论别的赛事、但主角仍是 F1 的，填 true
{NAMES_HINT}。
只输出 JSON：{{"<sid>": {{"title": "", "summary": "", "tags": [], "kind": "", "same": null, "f1": true}}, ...}}
"""


def translate_news(client, items, cache):
    todo = [i for i in items if "title" not in cache.get(i["link"], {})]
    log(f"  新闻 {len(items)} 条，新增 {len(todo)} 条要翻译")
    known = [i for i in items if "title" in cache.get(i["link"], {})][:120]
    existing = [{"sid": cache[i["link"]].get("story") or sid_of(i["link"]), "title": cache[i["link"]]["title"]}
                for i in known]
    for s in range(0, len(todo), BATCH):
        batch = todo[s:s + BATCH]
        payload = [{"sid": sid_of(i["link"]), "title": i["title"], "desc": i["desc"][:350]} for i in batch]
        prompt = (TRANSLATE_PROMPT + "\n【已有新闻】\n" + json.dumps(existing, ensure_ascii=False) +
                  "\n\n【本批】\n" + json.dumps(payload, ensure_ascii=False))
        try:
            data = ask_json(client, prompt)
        except Exception as e:
            log(f"  翻译失败，下次再试：{str(e)[:120]}")
            continue
        valid = {e["sid"] for e in existing}
        for i in batch:
            sid = sid_of(i["link"])
            d = data.get(sid) or {}
            same = d.get("same")
            story = same if same in valid and same != sid else sid
            cache[i["link"]] = {"title": d.get("title") or i["title"], "summary": d.get("summary") or "",
                                "tags": d.get("tags") or [], "kind": d.get("kind") or "其他", "story": story,
                                "f1": d.get("f1") is not False}
            existing.append({"sid": story, "title": cache[i["link"]]["title"]})
            valid.add(sid)
        log(f"  已翻译 {min(s + BATCH, len(todo))}/{len(todo)}")
    out = []
    for i in items:
        c = cache.get(i["link"])
        if c and "title" in c and c.get("f1", True):
            i.update({"zh_title": c["title"], "zh_summary": c["summary"], "zh_tags": c["tags"],
                      "zh_kind": c["kind"], "story": c.get("story") or sid_of(i["link"])})
            out.append(i)
    return out


def group_stories(items):
    order = list(FEEDS)
    groups = {}
    for i in items:
        groups.setdefault(i["story"], []).append(i)
    stories = []
    for members in groups.values():
        members.sort(key=lambda i: (order.index(i["source"]) if i["source"] in order else 99, i["time"]))
        main = dict(members[0])
        main["others"] = [{k: m[k] for k in ("source", "title", "zh_title", "zh_summary", "link", "time")}
                          for m in members[1:]]
        main["time"] = max(m["time"] for m in members)
        main["added"] = min(m["added"] for m in members)
        main["img"] = main["img"] or next((m["img"] for m in members if m["img"]), None)
        stories.append(main)
    stories.sort(key=lambda s: s["time"], reverse=True)
    return stories[:MAX_STORIES]


# ======================= 全文 =======================
def extract_paragraphs(url):
    page = get(url).decode("utf-8", "replace")
    page = re.sub(r"(?is)<(script|style|noscript|svg|figure|aside|nav|footer|header|form)[^>]*>.*?</\1>", " ", page)

    def grab(scope):
        return [p for p in (clean(x) for x in re.findall(r"(?is)<p[^>]*>(.*?)</p>", scope)) if len(p) > 40]
    m = re.search(r"(?is)<article[^>]*>(.*)</article>", page)
    ps = grab(m.group(1)) if m else []
    if len(ps) < 4:
        ps = grab(page)
    out, total = [], 0
    for p in ps:
        if total > 10000:
            break
        out.append(p)
        total += len(p)
    return out


ARTICLE_PROMPT = f"""你是 F1 中文媒体的编辑。下面是一篇 F1 新闻网页里抓下来的段落（可能是英文、意大利文或德文），
里面可能混着网站导航、图片署名、作者简介、“相关阅读”、问卷、订阅广告等无关内容。请：
1. 去掉所有与正文无关的段落，也不要把标题再重复一遍；
2. 把正文逐段翻译成流畅、地道的简体中文，像中文体育媒体的报道；{NAMES_HINT}；
3. 引语保留引号，数字、时间、圈数照实翻译，不增删内容。
只输出 JSON：{{"paras": ["第一段", "第二段", ...]}}
"""


def translate_articles(client, stories, cache):
    # 同一件事只翻主稿的全文，省钱
    todo = [s for s in stories if "body" not in cache[s["link"]]]
    log(f"  全文：{len(todo)} 篇要翻译")

    def work(s):
        try:
            paras = extract_paragraphs(s["link"])
        except Exception as e:
            return s, None, f"抓不到原文：{str(e)[:80]}"
        if not paras:
            return s, [], None
        try:
            d = ask_json(client, ARTICLE_PROMPT + f"\n标题：{s['title']}\n\n" + "\n\n".join(paras))
            return s, [p.strip() for p in d.get("paras", []) if p.strip()], None
        except Exception as e:
            return s, None, f"翻译失败：{str(e)[:80]}"

    with ThreadPoolExecutor(6) as ex:
        for n, (s, body, err) in enumerate(ex.map(work, todo), 1):
            if err:
                log(f"  [{n}/{len(todo)}] {s['source']} 跳过：{err}")
            else:
                cache[s["link"]]["body"] = body
    for s in stories:
        s["zh_body"] = cache[s["link"]].get("body") or []
        s.pop("desc", None)


# ======================= 视频和社区 =======================
def fetch_atom(url, limit):
    root = ET.fromstring(get(url))
    out = []
    for e in root.findall(ATOM + "entry")[:limit]:
        link_el = e.find(ATOM + "link")
        thumb = e.find(f"{MEDIA}group/{MEDIA}thumbnail")
        out.append({
            "title": clean(e.findtext(ATOM + "title")),
            "link": link_el.get("href") if link_el is not None else "",
            "time": e.findtext(ATOM + "published") or e.findtext(ATOM + "updated") or "",
            "img": thumb.get("url") if thumb is not None else None,
        })
    return [o for o in out if o["title"] and o["link"]]


def translate_titles(client, items, cache, what):
    todo = [i for i in items if i["link"] not in cache]
    if todo:
        payload = {sid_of(i["link"]): i["title"] for i in todo}
        try:
            d = ask_json(client, f"把下面这些 F1 {what}标题翻成自然的简体中文，{NAMES_HINT}。"
                                 '只输出 JSON：{"<id>": "中文标题"}\n' + json.dumps(payload, ensure_ascii=False))
            for i in todo:
                cache[i["link"]] = {"title": d.get(sid_of(i["link"])) or i["title"]}
        except Exception as e:
            log(f"  {what}标题翻译失败：{str(e)[:80]}")
    for i in items:
        i["zh_title"] = cache.get(i["link"], {}).get("title") or i["title"]
    return items


def fetch_extras(client, cache):
    extras = {"videos": [], "reddit": []}
    try:
        extras["videos"] = translate_titles(client, fetch_atom(YOUTUBE, 8), cache, "视频")
    except Exception as e:
        log(f"  YouTube 抓取失败：{str(e)[:80]}")
    try:
        posts = [p for p in fetch_atom(REDDIT, 15) if "/comments/" in p["link"]][:10]
        extras["reddit"] = translate_titles(client, posts, cache, "社区帖子")
    except Exception as e:
        log(f"  Reddit 抓取失败（常被限制，跳过）：{str(e)[:60]}")
    return extras


# ======================= 赛程、积分、赛果 =======================
def jget(path):
    return json.loads(get(ERGAST + path))["MRData"]


SESSION_NAMES = {"FirstPractice": "一练", "SecondPractice": "二练", "ThirdPractice": "三练",
                 "SprintQualifying": "冲刺排位", "Sprint": "冲刺赛", "Qualifying": "排位赛"}


def race_info(r):
    sessions = [{"name": zh, "utc": f'{r[k]["date"]}T{r[k].get("time", "00:00:00Z")}'}
                for k, zh in SESSION_NAMES.items() if k in r]
    sessions.append({"name": "正赛", "utc": f'{r["date"]}T{r.get("time", "00:00:00Z")}'})
    sessions.sort(key=lambda s: s["utc"])
    return {"season": r.get("season"), "round": r["round"], "name": r["raceName"],
            "circuit": r["Circuit"]["circuitName"], "country": r["Circuit"]["Location"]["country"],
            "sessions": sessions, "sprint": "Sprint" in r}


def fetch_f1_data():
    out = {}
    try:
        d = jget("driverStandings.json")["StandingsTable"]["StandingsLists"][0]
        out["round"], out["season"] = d["round"], d["season"]
        out["drivers"] = [{"pos": s["position"], "pts": s["points"], "wins": s.get("wins", "0"),
                           "name": f'{s["Driver"]["givenName"]} {s["Driver"]["familyName"]}',
                           "team": s["Constructors"][-1]["name"] if s["Constructors"] else ""}
                          for s in d["DriverStandings"]]
        c = jget("constructorStandings.json")["StandingsTable"]["StandingsLists"][0]
        out["teams"] = [{"pos": s["position"], "pts": s["points"], "wins": s.get("wins", "0"),
                         "name": s["Constructor"]["name"]}
                        for s in c["ConstructorStandings"]]
    except Exception as e:
        log(f"  积分榜获取失败：{str(e)[:80]}")
    try:
        races = jget("next.json")["RaceTable"]["Races"]
        if races:
            out["next"] = race_info(races[0])
    except Exception as e:
        log(f"  赛程获取失败：{str(e)[:80]}")
    try:
        # 整个赛季的赛历；本赛季全部比完了就看看下个赛季的赛历出来没有
        cal = [race_info(r) for r in jget("races.json?limit=40")["RaceTable"]["Races"]]
        if cal and cal[-1]["sessions"][-1]["utc"] < datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"):
            season = int(jget("races.json?limit=1")["RaceTable"]["season"]) + 1
            nxt = json.loads(get(f"https://api.jolpi.ca/ergast/f1/{season}/races.json?limit=40"))["MRData"]
            if nxt["RaceTable"].get("Races"):
                cal = [race_info(r) for r in nxt["RaceTable"]["Races"]]
        out["calendar"] = cal
    except Exception as e:
        log(f"  赛历获取失败：{str(e)[:80]}")
    try:
        last = {}
        rr = jget("last/results.json")["RaceTable"]["Races"]
        if rr:
            r = rr[0]
            last = {"round": r["round"], "name": r["raceName"], "race": [{
                "pos": x["position"], "name": f'{x["Driver"]["givenName"]} {x["Driver"]["familyName"]}',
                "team": x["Constructor"]["name"], "pts": x["points"],
                "time": (x.get("Time") or {}).get("time") or x["status"],
            } for x in r["Results"][:10]]}
            q = jget(f'{r["round"]}/qualifying.json')["RaceTable"]["Races"]
            if q:
                last["quali"] = [{
                    "pos": x["position"], "name": f'{x["Driver"]["givenName"]} {x["Driver"]["familyName"]}',
                    "team": x["Constructor"]["name"], "time": x.get("Q3") or x.get("Q2") or x.get("Q1") or "",
                } for x in q[0]["QualifyingResults"][:10]]
        out["last"] = last
    except Exception as e:
        log(f"  赛果获取失败：{str(e)[:80]}")
    return out


NAMES_PROMPT = f"""把下面的 F1 车手名、车队名、比赛名和赛道名翻成中文 F1 圈常用译名，{NAMES_HINT}。
车手只要姓氏的中文译名；比赛如 Qatar Grand Prix→卡塔尔大奖赛。只输出 JSON 对象：{{"英文": "中文", ...}}"""


def translate_names(client, f1, cache):
    names = cache.setdefault("__names__", {})
    rows = f1.get("drivers", []) + f1.get("teams", [])
    last = f1.get("last") or {}
    rows += last.get("race", []) + last.get("quali", [])
    wanted = {r.get(k) for r in rows for k in ("name", "team")}
    races = ([f1["next"]] if f1.get("next") else []) + f1.get("calendar", [])
    for r in races:
        wanted |= {r["name"], r["circuit"], r["country"]}
    if last.get("name"):
        wanted.add(last["name"])
    todo = sorted(w for w in wanted if w and w not in names)
    if todo:
        try:
            names.update(ask_json(client, NAMES_PROMPT + "\n" + json.dumps(todo, ensure_ascii=False)))
        except Exception as e:
            log(f"  名字翻译失败：{str(e)[:80]}")
    zh = lambda s: names.get(s, s)
    for r in rows:
        r["zh"] = zh(r.get("name"))
        if r.get("team"):
            r["team_zh"] = zh(r["team"])
    for r in races:
        for k in ("name", "circuit", "country"):
            r[k + "_zh"] = zh(r[k])
    if last.get("name"):
        last["name_zh"] = zh(last["name"])


# ======================= 今日要闻 =======================
def make_digest(client, stories, cache):
    meta = cache.setdefault("__digest__", {})
    day_ago = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    recent = [s for s in stories if s["time"] >= day_ago][:40]
    key = ",".join(sorted(s["story"] for s in recent))
    fresh = time.time() - meta.get("at", 0) < 90 * 60
    if meta.get("points") and (meta.get("key") == key or fresh):
        return meta
    if not recent:
        return meta
    lines = [f'- {s["zh_title"]}：{s["zh_summary"]}（{1 + len(s["others"])} 家报道）' for s in recent]
    try:
        d = ask_json(client, "你是 F1 中文媒体主编。根据下面过去 24 小时的新闻，写今日要闻：3～5 条，每条一句话，"
                             "按重要性排序，多家媒体报道的优先；语气像体育新闻快讯，不要编造新闻里没有的信息。"
                             '只输出 JSON：{"points": ["……", "……"]}\n' + "\n".join(lines))
        meta.update({"points": d.get("points", [])[:5], "key": key, "at": time.time(),
                     "when": datetime.now(CST).strftime("%H:%M")})
    except Exception as e:
        log(f"  今日要闻生成失败：{str(e)[:80]}")
    return meta


# ======================= 生成网页 =======================
def write_page(path, data):
    page = TEMPLATE.read_text(encoding="utf-8").replace(
        "/*__DATA__*/null", json.dumps(data, ensure_ascii=False).replace("</", "<\\/"))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(page, encoding="utf-8")
    os.replace(tmp, path)


def encrypt(data, password):
    """用密码加密整页数据（PBKDF2 + AES-GCM）。没有密码的人拿到网页也只能看到一串乱码。"""
    import base64
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    salt, iv = os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=200_000).derive(password.encode())
    ct = AESGCM(key).encrypt(iv, json.dumps(data, ensure_ascii=False).encode(), None)
    b64 = lambda b: base64.b64encode(b).decode()
    return {"enc": 1, "salt": b64(salt), "iv": b64(iv), "ct": b64(ct), "iter": 200_000}


# ======================= 定时任务 =======================
def should_run(cache):
    """比赛周末（一练前 2 小时到正赛后 4 小时）每 10 分钟，其余时间每 30 分钟。"""
    meta = cache.get("__meta__", {})
    last = meta.get("last_run", 0)
    interval = 30 * 60
    nxt = meta.get("weekend")
    if nxt:
        start = datetime.fromisoformat(nxt[0].replace("Z", "+00:00")) - timedelta(hours=2)
        end = datetime.fromisoformat(nxt[1].replace("Z", "+00:00")) + timedelta(hours=4)
        if start <= datetime.now(timezone.utc) <= end:
            interval = 10 * 60
    return time.time() - last >= interval - 60


def main():
    auto = "--auto" in sys.argv
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    # 换了翻译模型：旧缓存里的翻译作废，用新模型重翻一遍（看到的时间、配图这些保留）
    if cache.get("__meta__", {}).get("model") != MODEL:
        cache = {k: v for k, v in cache.items() if k in ("__seen__", "__img__", "__meta__")}
        cache.setdefault("__meta__", {})["model"] = MODEL
    if auto and not should_run(cache):
        return
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 20 * 60:
        log("上一次更新还没结束，跳过")
        return
    LOCK.write_text(str(os.getpid()))
    try:
        log("开始更新" + ("（定时）" if auto else ""))
        client = OpenAI(api_key=load_key())
        items = translate_news(client, fetch_news(cache), cache)
        stories = group_stories(items)
        imgs = cache.setdefault("__img__", {})
        need = [s for s in stories if not s["img"] and s["link"] not in imgs]
        with ThreadPoolExecutor(6) as ex:
            for s, url in zip(need, ex.map(lambda s: og_image(s["link"]), need)):
                imgs[s["link"]] = url
        for s in stories:
            s["img"] = s["img"] or imgs.get(s["link"]) or None
        translate_articles(client, stories, cache)
        extras = fetch_extras(client, cache)
        f1 = fetch_f1_data()
        translate_names(client, f1, cache)
        digest = make_digest(client, stories, cache)

        # 只留当前用得到的缓存
        keep = {i["link"] for i in items} | {v["link"] for v in extras["videos"] + extras["reddit"]}
        for k in ("__seen__", "__img__"):
            cache[k] = {l: v for l, v in cache.get(k, {}).items() if l in keep}
        cache = {k: v for k, v in cache.items() if k in keep or k.startswith("__")}
        meta = cache.setdefault("__meta__", {})
        meta["last_run"] = time.time()
        if f1.get("next"):
            meta["weekend"] = [f1["next"]["sessions"][0]["utc"], f1["next"]["sessions"][-1]["utc"]]
        tmp = CACHE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CACHE)

        data = {"updated": datetime.now(CST).strftime("%Y-%m-%d %H:%M"),
                "generated": datetime.now(timezone.utc).isoformat(),
                "stories": stories, "f1": f1, "digest": digest, **extras,
                "sources": list(FEEDS)}
        write_page(OUT, data)
        # 云端：设置了 SITE_PASSWORD 就额外生成一份加密版，放到 site/ 给 Cloudflare Pages 发布
        password = os.environ.get("SITE_PASSWORD")
        if password:
            site = HERE / "site"
            site.mkdir(exist_ok=True)
            write_page(site / "index.html", encrypt(data, password))
            (site / "robots.txt").write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")
        log(f"完成：{len(stories)} 条新闻，{len(extras['videos'])} 个视频，{len(extras['reddit'])} 个热帖")
    finally:
        LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
