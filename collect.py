"""Collecteur de la veille de Luke.

Lit les flux RSS/Atom et les flux des chaînes YouTube listés dans sources.json,
garde uniquement ce qui est nouveau depuis le dernier passage, et écrit un
digest compact (digest/latest.md) que la veille Claude lit chaque matin.
Tourne dans une GitHub Action : aucun token Claude n'est consommé ici.
"""
import datetime as dt
import html
import json
import re
import statistics
import time
from pathlib import Path

import feedparser
import requests

ROOT = Path(__file__).parent
STATE = ROOT / "state"
DIGEST = ROOT / "digest"
UA = "Mozilla/5.0 (veille-feeds; +https://github.com) feedparser"
NOW = dt.datetime.now(dt.timezone.utc)


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def clean(text, limit):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(re.sub(r"\s+", " ", text)).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def entry_date(e):
    for key in ("published_parsed", "updated_parsed"):
        t = e.get(key)
        if t:
            return dt.datetime(*t[:6], tzinfo=dt.timezone.utc)
    return None


def resolve_channel(handle, cache):
    """@handle -> (channel_id, titre). Résultat mis en cache dans state/channels.json."""
    if handle in cache:
        return cache[handle]
    r = requests.get(f"https://www.youtube.com/{handle}", headers={"User-Agent": UA,
                     "Accept-Language": "en"}, cookies={"CONSENT": "YES+1"}, timeout=20)
    r.raise_for_status()
    m = (re.search(r'"externalId":"(UC[\w-]{22})"', r.text)
         or re.search(r'youtube\.com/channel/(UC[\w-]{22})', r.text)
         or re.search(r'"channelId":"(UC[\w-]{22})"', r.text)
         or re.search(r'"browseId":"(UC[\w-]{22})"', r.text))
    if not m:
        raise ValueError("channel_id introuvable sur la page")
    t = re.search(r'<meta property="og:title" content="([^"]*)"', r.text)
    cache[handle] = [m.group(1), html.unescape(t.group(1)) if t else handle]
    return cache[handle]


def fetch(url, tries=3):
    for attempt in range(tries):
        r = requests.get(url, headers={"User-Agent": UA}, timeout=25)
        if r.status_code in (429, 500, 502, 503, 504) and attempt < tries - 1:
            time.sleep(10 * (attempt + 1))  # erreur temporaire : on réessaie
            continue
        break
    r.raise_for_status()
    feed = feedparser.parse(r.content)
    if feed.bozo and not feed.entries:
        raise ValueError(f"flux illisible : {feed.bozo_exception}")
    return feed


def fetch_itch_jams(url, sum_chars):
    """Page HTML des jams itch.io -> entrées au format flux (id, titre, lien, résumé)."""
    r = requests.get(url, headers={"User-Agent": UA}, timeout=25)
    r.raise_for_status()
    r.encoding = "utf-8"
    t = r.text
    entries, done = [], set()
    for m in re.finditer(r'<a[^>]*href="(/jam/[^"#?]+)"[^>]*>([^<]{2,120})</a>', t):
        path, title = m.group(1), html.unescape(m.group(2)).strip()
        if path in done or not title:
            continue
        done.add(path)
        raw = re.sub(r"<[^>]*$", "", t[m.end(): m.end() + 900])  # coupe une balise tronquée
        ctx = clean(raw, sum_chars)  # dates, nb d'inscrits…
        entries.append({"id": "https://itch.io" + path, "link": "https://itch.io" + path,
                        "title": title, "summary": ctx})
    if not entries:
        raise ValueError("aucune jam trouvée (structure de page changée ?)")
    return entries


def views(e):
    """Nombre de vues d'une entrée de flux YouTube, ou None si le flux ne le donne pas."""
    v = (e.get("media_statistics") or {}).get("views")
    return int(v) if str(v or "").isdigit() else None


def read_subscribers(cid):
    """Nombre d'abonnés affiché sur la page de la chaîne (arrondi par YouTube)."""
    r = requests.get(f"https://www.youtube.com/channel/{cid}", headers={"User-Agent": UA,
                     "Accept-Language": "en"}, cookies={"CONSENT": "YES+1"}, timeout=20)
    r.raise_for_status()
    m = re.search(r'"(?:content|simpleText)":"([\d.,]+)([KMB]?) subscribers?"', r.text)
    if not m:
        raise ValueError("nombre d'abonnés introuvable sur la page")
    return round(float(m.group(1).replace(",", "")) * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2)])


def threshold_for(subs, tiers):
    """Seuil selon la taille : premier palier dont `max_abonnes` n'est pas dépassé (null = sans limite)."""
    return next(t["fois"] for t in tiers if t["max_abonnes"] is None or subs <= t["max_abonnes"])


def find_buzz(entries, threshold, window_days):
    """Vidéos récentes dont les vues atteignent `threshold` fois les vues habituelles.

    Vues habituelles = médiane des autres vidéos du flux (15 au plus), de même format
    (short ou longue) et publiées depuis plus de 3 jours. Il en faut au moins 4.
    """
    vids = []
    for e in entries:
        d, v = entry_date(e), views(e)
        if d and v is not None:
            vids.append({"id": e.get("yt_videoid") or e.get("id"), "titre": clean(e.get("title"), 160),
                         "lien": e.get("link", ""), "date": d, "vues": v,
                         "format": "short" if "/shorts/" in e.get("link", "") else "longue"})
    found = []
    for x in vids:
        if NOW - x["date"] > dt.timedelta(days=window_days):
            continue
        ref = [y["vues"] for y in vids if y["id"] != x["id"] and y["format"] == x["format"]
               and NOW - y["date"] > dt.timedelta(days=3)]
        usual = statistics.median(ref) if len(ref) >= 4 else 0
        if usual and x["vues"] >= threshold * usual:
            found.append({**x, "date": f"{x['date']:%Y-%m-%d}", "vues_habituelles": round(usual),
                          "fois": round(x["vues"] / usual, 1)})
    return found


def collect_buzz(cfg, channels, status):
    """Une fois par jour : repère les vidéos qui ont buzzé et écrit digest/buzz.json."""
    conf = cfg.get("buzz") or {}
    state = load_json(STATE / "buzz.json", {"at": None, "videos": {}})
    known = state.setdefault("abonnes", {})  # channel_id -> [nombre, date de lecture], relu tous les 30 jours
    month_ago = f"{NOW - dt.timedelta(days=30):%Y-%m-%d}"
    if not conf.get("chaines") or (
            state["at"] and NOW - dt.datetime.fromisoformat(state["at"]) < dt.timedelta(hours=20)):
        return
    pause, ok, with_views, errors = conf.get("pause_s", 5), 0, 0, []
    for c in conf["chaines"]:
        try:
            if not c.get("channel_id") and c["handle"] not in channels:
                time.sleep(pause)
            cid, title = ((c["channel_id"], c["nom"]) if c.get("channel_id")
                          else resolve_channel(c["handle"], channels))
            time.sleep(pause)
            entries = fetch(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}").entries
            ok += 1
            with_views += any(views(e) is not None for e in entries)
            if known.get(cid, [0, ""])[1] < month_ago:
                try:
                    time.sleep(pause)
                    known[cid] = [read_subscribers(cid), f"{NOW:%Y-%m-%d}"]
                except Exception as exc:  # on garde le dernier nombre connu
                    errors.append(f"{c['nom']} (abonnés) : {clean(str(exc), 100)}")
            subs = known[cid][0] if cid in known else c.get("abonnes")
            if subs is None:
                errors.append(f"{c['nom']} : taille inconnue, chaîne ignorée")
                continue
            limit_x = threshold_for(subs, conf["seuils"])
            for x in find_buzz(entries, limit_x, conf.get("fenetre_jours", 30)):
                first = state["videos"].get(x["id"], {}).get("repere_le", f"{NOW:%Y-%m-%d}")
                state["videos"][x["id"]] = {**x, "chaine": title, "langue": c.get("langue", "en"),
                                            "theme": c.get("theme", ""), "abonnes": subs, "seuil": limit_x,
                                            "repere_le": first}
        except Exception as exc:  # une chaîne cassée ne doit pas bloquer les autres
            errors.append(f"{c['nom']} : {clean(str(exc), 100)}")
    if ok:  # tout en erreur : on réessaie au prochain créneau
        state["at"] = NOW.isoformat()
    limit = f"{NOW - dt.timedelta(days=60):%Y-%m-%d}"
    state["videos"] = {k: v for k, v in state["videos"].items() if v["repere_le"] >= limit}
    save_json(STATE / "buzz.json", state)
    save_json(DIGEST / "buzz.json", {
        "maj": NOW.isoformat(), "seuils": conf["seuils"], "chaines_lues": ok,
        "chaines_avec_vues": with_views, "chaines_total": len(conf["chaines"]), "erreurs": errors,
        "videos": sorted(state["videos"].values(), key=lambda v: (v["repere_le"], v["fois"]), reverse=True)})
    status.append(("Buzz YouTube", f"OK ({len(errors)} erreurs, détail : digest/buzz.json)" if ok else "ERREUR",
                   ok, sum(v["repere_le"] == f"{NOW:%Y-%m-%d}" for v in state["videos"].values())))


def main():
    cfg = load_json(ROOT / "sources.json", {})
    lim = cfg.get("limits", {})
    max_items = lim.get("max_items_per_feed", 8)
    sum_chars = lim.get("summary_chars", 220)
    keep_days = lim.get("seen_keep_days", 90)

    seen = load_json(STATE / "seen.json", {})
    channels = load_json(STATE / "channels.json", {})
    last = load_json(STATE / "last_run.json", {}).get("at")
    since = dt.datetime.fromisoformat(last) if last else NOW - dt.timedelta(hours=48)

    jobs = [dict(s, type="rss") for s in cfg.get("rss", [])]
    jobs += [dict(s, type="youtube", kind="fait") for s in cfg.get("youtube", [])]
    jobs += [dict(s, type="itch_jams", kind="fait") for s in cfg.get("itch_jams", [])]

    items, status = [], []
    for s in jobs:
        label = s["name"] + (" (YouTube)" if s["type"] == "youtube" else "")
        try:
            if s["type"] == "youtube":
                if s.get("channel_id"):
                    cid, title = s["channel_id"], s["name"]
                else:
                    cid, title = resolve_channel(s["handle"], channels)
                label = f"{s['name']} (YouTube : {title})"
                url = f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
            else:
                url = s["url"]
            if s["type"] == "itch_jams":
                entries = fetch_itch_jams(s["url"], sum_chars)
            else:
                entries = fetch(url).entries
            new = 0
            for e in entries:
                key = e.get("id") or e.get("link")
                d = entry_date(e)
                if not key or key in seen or (d and d < since):
                    continue
                kw = s.get("keywords")
                if isinstance(kw, str) and kw.startswith("@"):  # renvoi vers keyword_sets
                    kw = cfg.get("keyword_sets", {}).get(kw[1:], [])
                if kw:  # gros sites d'actu : on ne garde que ce qui touche le domaine
                    blob = (e.get("title", "") + " " + (e.get("summary") or "")).lower()
                    # mot entier : « ai » ne doit pas matcher « maintain » ou « said »
                    if not any(re.search(r"(?<![\w-])" + re.escape(k.lower()) + r"(?![\w-])", blob) for k in kw):
                        seen[key] = NOW.isoformat()
                        continue
                seen[key] = NOW.isoformat()
                if new >= s.get("max_items", max_items):
                    continue  # marqué vu, mais pas affiché : évite d'inonder le digest
                new += 1
                summary = e.get("summary") or (e.get("media_description") if s["type"] == "youtube" else "")
                items.append({
                    "cat": s["cat"], "kind": s.get("kind", "fait"), "src": label,
                    "date": d.strftime("%Y-%m-%d") if d else "?",
                    "title": clean(e.get("title"), 160), "link": e.get("link", ""),
                    "summary": clean(summary, sum_chars),
                })
            status.append((label, "OK", len(entries), new))
        except Exception as exc:  # un flux cassé ne doit pas bloquer les autres
            status.append((label, f"ERREUR : {clean(str(exc), 120)}", 0, 0))

    collect_buzz(cfg, channels, status)

    # Purge des anciens identifiants vus
    cutoff = NOW - dt.timedelta(days=keep_days)
    seen = {k: v for k, v in seen.items() if dt.datetime.fromisoformat(v) >= cutoff}

    # Cumul sur 26 h : plusieurs runs par nuit ne s'écrasent pas entre eux
    recent = load_json(STATE / "recent.json", [])
    for i in items:
        i["at"] = NOW.isoformat()
    window = NOW - dt.timedelta(hours=26)
    recent = [i for i in recent if dt.datetime.fromisoformat(i["at"]) >= window] + items
    save_json(STATE / "recent.json", recent)
    items = recent

    # Digest compact, groupé par catégorie
    ok = sum(1 for s in status if s[1] == "OK")
    lines = [f"# Digest veille — {NOW:%Y-%m-%d %H:%M} UTC (collecté sur les dernières 26 h)",
             f"{len(items)} nouveaux éléments · {ok}/{len(status)} flux OK (détail : digest/status.md)", ""]
    for cat in sorted({i["cat"] for i in items}):
        lines.append(f"## {cat}")
        for i in sorted((i for i in items if i["cat"] == cat), key=lambda i: i["date"], reverse=True):
            lines.append(f"- [{i['kind']}] {i['src']} · {i['date']} · **{i['title']}** — {i['summary']} <{i['link']}>")
        lines.append("")
    if not items:
        lines.append("Aucune nouveauté dans les flux.")
    DIGEST.mkdir(exist_ok=True)
    text = "\n".join(lines) + "\n"
    (DIGEST / "latest.md").write_text(text, encoding="utf-8")
    archive = DIGEST / "archive"
    archive.mkdir(exist_ok=True)
    (archive / f"{NOW:%Y-%m-%d}.md").write_text(text, encoding="utf-8")
    for old in sorted(archive.glob("*.md"))[:-14]:
        old.unlink()

    st = ["# État des flux", f"Run : {NOW:%Y-%m-%d %H:%M} UTC", "",
          "| Flux | État | Entrées dans le flux | Nouveaux |", "| --- | --- | --- | --- |"]
    st += [f"| {a} | {b} | {c} | {d} |" for a, b, c, d in status]
    (DIGEST / "status.md").write_text("\n".join(st) + "\n", encoding="utf-8")

    save_json(STATE / "seen.json", seen)
    save_json(STATE / "channels.json", channels)
    save_json(STATE / "last_run.json", {"at": NOW.isoformat()})
    print(text)
    print("\n".join(st))


if __name__ == "__main__":
    main()
