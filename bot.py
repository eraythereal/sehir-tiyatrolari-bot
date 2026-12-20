"""İBB Şehir Tiyatroları koltuk takip botu.

Her çalıştırmada (GitHub Actions) belirli bir süre boyunca döngüde seansları kontrol eder.
Bir seans 'TÜKENDİ' iken satışa açılırsa (veya yeni bir seans satışa çıkarsa) Telegram'dan haber verir.
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import scraper

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"

_TR = str.maketrans({"İ": "i", "I": "ı", "Ş": "ş", "Ğ": "ğ", "Ü": "ü", "Ö": "ö", "Ç": "ç"})


def norm(s):
    """Türkçe-uyumlu, aksan/büyük-küçük harf farkını yok sayan karşılaştırma anahtarı."""
    s = s.translate(_TR).lower()
    return s.translate(str.maketrans("ıöüşğç", "iousgc"))


def load_json(path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def telegram(text, photo=None):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chats = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chats:
        print("[TELEGRAM YOK] " + text)
        return
    for chat in [c.strip() for c in chats.split(",") if c.strip()]:
        attempts = [("sendPhoto", {"chat_id": chat, "photo": photo, "caption": text, "parse_mode": "HTML"})] if photo else []
        attempts.append(("sendMessage", {"chat_id": chat, "text": text, "parse_mode": "HTML",
                                         "disable_web_page_preview": "true"}))
        for method, fields in attempts:
            try:
                urllib.request.urlopen(
                    urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                           data=urllib.parse.urlencode(fields).encode()), timeout=20).read()
                break
            except Exception as e:  # noqa
                print("Telegram hatası:", method, e)


def watched(name, patterns):
    if not patterns:
        return True
    n = norm(name)
    return any(norm(p) in n for p in patterns)


def discover_plays(cfg):
    """Takip edilecek oyun adreslerini bulur: mekan sayfası + her takip terimi için arama.
    Döner: (plays_dict, ok_count)."""
    plays = {}
    ok = 0
    try:
        plays.update(scraper.list_plays())
        ok += 1
    except Exception as e:  # noqa
        print("Mekan sayfası alınamadı:", e)
    patterns = cfg.get("watch", [])
    for term in patterns:
        try:
            for url, slug_name in scraper.search_plays(term).items():
                plays.setdefault(url, slug_name)
            ok += 1
        except Exception as e:  # noqa
            print("Arama başarısız:", term, e)
    return {u: n for u, n in plays.items() if watched(n, patterns)}, ok


def check_once(cfg, state):
    """Bir tur kontrol. state: {session_id: bool(available)}. Döner: (changed, ok_fetches, total_sessions)."""
    changed = False
    baseline = not state.get("_init")
    seen = state.setdefault("sessions", {})
    plays, ok_discover = discover_plays(cfg)
    if not plays:
        return False, ok_discover, 0
    org_filter = norm(cfg.get("organizer_contains", ""))
    months = set(cfg.get("months") or [])
    ok_pages = 0
    total_sessions = 0
    for url, name in plays.items():
        try:
            sessions = scraper.list_sessions(url)
            ok_pages += 1
            total_sessions += len(sessions)
        except Exception as e:  # noqa
            print("Oyun sayfası alınamadı:", name, e)
            continue
        for s in sessions:
            if org_filter and org_filter not in norm(s["org"]):
                continue
            if months and s.get("month") not in months:
                continue
            name = s.get("name") or name
            prev = seen.get(s["id"])
            if prev != s["available"]:
                seen[s["id"]] = s["available"]
                changed = True
            if s["available"] and not prev and not baseline:
                kind = "Koltuk açıldı" if prev is False else "Yeni seans satışta"
                if prev is None and not cfg.get("notify_new_sessions", True):
                    continue
                telegram(
                    f"🎭 <b>{kind}!</b>\n"
                    f"🎭 <b>Oyun:</b> {name}\n"
                    f"👥 <b>Ekip:</b> {s['org']}\n"
                    f"📍 <b>Sahne:</b> {s['venue']}\n"
                    f"📅 <b>Tarih:</b> {s['date']}, {s['time']}\n"
                    f"🔗 <a href=\"{s['url']}\">Koltuk Seçimi İçin Tıkla</a>",
                    photo=s["poster"] or None)
    if baseline:
        state["_init"] = True
        changed = True
    return changed, ok_discover + ok_pages, total_sessions


def main():
    cfg = load_json(CONFIG_PATH, {})
    state = load_json(STATE_PATH, {})
    run_minutes = float(os.environ.get("RUN_MINUTES", cfg.get("run_minutes", 9)))
    interval = int(cfg.get("interval_seconds", 30))
    deadline = time.time() + run_minutes * 60
    if not state.get("_init") and os.environ.get("TELEGRAM_BOT_TOKEN"):
        w = ", ".join(cfg.get("watch", [])) or "tüm oyunlar"
        telegram(f"✅ Şehir Tiyatroları botu başladı.\nTakip: {w}")
    net_fails = 0
    zero_streak = 0
    while True:
        changed, ok_fetches, total_sessions = check_once(cfg, state)
        if ok_fetches == 0:
            net_fails += 1
            if net_fails >= 3:
                print("Art arda 3 tur bağlantı başarısız, yeni runner için erken çıkılıyor.")
                break
        else:
            net_fails = 0
            if total_sessions > 0:
                zero_streak = 0
                if state.pop("_zero_warned", None):
                    changed = True
            else:
                zero_streak += 1
                if zero_streak >= 10 and not state.get("_zero_warned"):
                    telegram("⚠️ Takip edilen oyunlarda 10 turdur hiç seans bulunamadı. Site yapısı değişmiş olabilir.")
                    state["_zero_warned"] = True
                    changed = True
        if changed:
            STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        if time.time() + interval >= deadline:
            break
        time.sleep(interval)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
