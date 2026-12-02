"""Telegram-бот для приёма видео с модерацией. Только стандартная библиотека.

Люди присылают видео боту -> тебе приходит сообщение с кнопками Принять / Отклонить ->
после «Принять» видео сжимается и выкладывается в папку videos/ GitHub-репозитория,
автору приходит уведомление. Свои видео (от ADMIN_ID) публикуются сразу.

Запуск:  python bot.py --once        забрать всё новое и выйти (так работает на GitHub Actions)
         python bot.py --for 270     слушать 270 секунд
         python bot.py               слушать постоянно (на своём компьютере)

Настройки (переменные окружения или файл bot_config.json рядом):
  TELEGRAM_TOKEN  токен бота от @BotFather
  ADMIN_ID        твой Telegram id (число): сюда приходят видео на проверку
  GH_TOKEN        токен GitHub с правом записи (на GitHub Actions выдаётся автоматически)
  GH_REPO         репозиторий: имя/репозиторий или ссылка https://github.com/имя/репозиторий
  GH_BRANCH       ветка (необязательно)
"""
import os, sys, re, json, time, shutil, subprocess, tempfile, base64
import urllib.request, urllib.error, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
TG = os.environ.get("TG_API", "https://api.telegram.org")
GHAPI = os.environ.get("GH_API", "https://api.github.com")
MAX_BYTES = 20 * 1024 * 1024      # Telegram не даёт ботам скачивать файлы больше 20 МБ
MAX_SECONDS = 300                 # длиннее 5 минут не берём
MAX_SIDE = 640                    # сжатие: большая сторона не больше 640 px
CRF = "30"                        # чем больше число, тем меньше файл и хуже качество

cfg = {}
try:
    with open(os.path.join(HERE, "bot_config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
except Exception:
    pass
def conf(k, d=""):
    return os.environ.get(k) or str(cfg.get(k, d))

TOKEN = conf("TELEGRAM_TOKEN")
ADMIN = int(conf("ADMIN_ID", "0") or 0)
GH_TOKEN = conf("GH_TOKEN")
GH_BRANCH = conf("GH_BRANCH")

def parse_repo(s):
    s = re.sub(r"^(https?://)?(www\.)?github\.com/", "", s.strip().rstrip("/"))
    s = re.sub(r"\.git$", "", s)
    p = s.split("/")
    return "/".join(p[:2]) if len(p) >= 2 and all(re.fullmatch(r"[\w.-]+", x) for x in p[:2]) else ""
GH_REPO = parse_repo(conf("GH_REPO"))

def log(*a):
    print(time.strftime("%H:%M:%S"), *[str(x).replace(TOKEN, "***") if TOKEN else str(x) for x in a], flush=True)

def http(req, timeout):
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        try:
            msg = e.read().decode("utf-8", "ignore")[:200]
        except Exception:
            msg = ""
        err = RuntimeError("HTTP %d %s" % (e.code, msg))
        err.code = e.code
        raise err
    except urllib.error.URLError as e:
        raise RuntimeError("нет связи: %s" % e.reason)

def tg(method, **params):
    t = params.get("timeout", 0)
    req = urllib.request.Request("%s/bot%s/%s" % (TG, TOKEN, method), json.dumps(params).encode(),
                                 {"Content-Type": "application/json"})
    with http(req, t + 30) as r:
        j = json.load(r)
    if not j.get("ok"):
        raise RuntimeError(str(j)[:200])
    return j["result"]

def say(chat, text, reply_to=None, **kw):
    p = dict(chat_id=chat, text=text, **kw)
    if reply_to:
        p.update(reply_to_message_id=reply_to, allow_sending_without_reply=True)
    try:
        return tg("sendMessage", **p)
    except Exception as e:
        log("sendMessage не вышло:", e)

def ffmpeg_path():
    p = shutil.which("ffmpeg")
    if p:
        return p
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None

def safe_name(n):
    n = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", n).strip(" .")
    return re.sub(r"\s+", " ", n)[:80] or ""

def gh(method, path, body=None, timeout=60):
    h = {"Accept": "application/vnd.github+json", "User-Agent": "video-bot", "Authorization": "Bearer " + GH_TOKEN}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    return http(urllib.request.Request(GHAPI + path, data, h, method=method), timeout)

def github_put(local_file, name):
    if not (GH_REPO and GH_TOKEN):
        raise RuntimeError("не заданы GH_REPO / GH_TOKEN")
    br = GH_BRANCH or json.load(gh("GET", "/repos/%s" % GH_REPO))["default_branch"]
    path = "videos/%s.mp4" % name
    try:
        gh("GET", "/repos/%s/contents/%s?ref=%s" % (GH_REPO, urllib.parse.quote(path), urllib.parse.quote(br))).close()
        path = "videos/%s_%d.mp4" % (name, int(time.time()))   # такое имя уже есть - не перезаписываем
    except RuntimeError as e:
        if getattr(e, "code", 0) != 404:
            raise
    with open(local_file, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()
    gh("PUT", "/repos/%s/contents/%s" % (GH_REPO, urllib.parse.quote(path)),
       {"message": "add " + name, "content": b64, "branch": br}, timeout=300).close()
    return path

def publish(file_id, title):
    """Скачать из Telegram, сжать, выложить на GitHub. Возвращает путь в репозитории."""
    tmp = tempfile.mkdtemp(prefix="vbot_")
    try:
        info = tg("getFile", file_id=file_id)
        src = os.path.join(tmp, "in")
        with http(urllib.request.Request("%s/file/bot%s/%s" % (TG, TOKEN, info["file_path"])), 120) as r, open(src, "wb") as f:
            shutil.copyfileobj(r, f)
        out = os.path.join(tmp, "out.mp4")
        ff = ffmpeg_path()
        if ff:
            vf = ("scale='if(gt(iw,ih),min(%d,iw),-2)':'if(gt(iw,ih),-2,min(%d,ih))'" % (MAX_SIDE, MAX_SIDE))
            r = subprocess.run([ff, "-v", "error", "-y", "-i", src, "-vf", vf, "-c:v", "libx264", "-crf", CRF,
                                "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k",
                                "-movflags", "+faststart", out], capture_output=True)
            if r.returncode != 0:
                raise RuntimeError("не удалось сжать видео")
        else:
            shutil.copy(src, out)
        name = safe_name(title) or time.strftime("video_%Y%m%d_%H%M%S")
        return github_put(out, name)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def media(m):
    v = m.get("video")
    if v:
        return v
    d = m.get("document")
    if d and str(d.get("mime_type", "")).startswith("video/"):
        return d
    return None

def who(u):
    return "%s %s" % ((u.get("first_name") or "") + " " + (u.get("last_name") or ""), "(@%s)" % u["username"] if u.get("username") else "")

def handle_message(m):
    chat = m["chat"]["id"]
    if m["chat"].get("type") != "private":
        return
    mid = m["message_id"]
    v = media(m)
    if not v:
        say(chat, "Привет! Пришли мне короткое видео (до 20 МБ и до %d мин). "
                  "В подписи можно написать название. Я отправлю его на проверку.\n\nТвой id: %d" % (MAX_SECONDS // 60, chat))
        return
    if v.get("file_size", 0) > MAX_BYTES:
        say(chat, "Видео слишком большое. Максимум 20 МБ, сожми его и пришли снова.", mid); return
    if v.get("duration", 0) > MAX_SECONDS:
        say(chat, "Видео слишком длинное. Максимум %d минут." % (MAX_SECONDS // 60), mid); return
    title = (m.get("caption") or "").strip().split("\n")[0][:100]
    if chat == ADMIN:
        say(chat, "Загружаю...", mid)
        try:
            p = publish(v["file_id"], title)
            say(chat, "✅ Выложено: " + p, mid)
        except Exception as e:
            say(chat, "Ошибка: %s" % e, mid)
        return
    say(chat, "Спасибо! Видео отправлено на проверку. Я напишу, когда будет решение.", mid)
    if not ADMIN:
        log("ADMIN_ID не задан - некому отправить на проверку"); return
    cap = "Новое видео\nОт: %s, id %d\nНазвание: %s\nДлительность: %s с, размер: %.1f МБ" % (
        who(m["from"]), m["from"]["id"], title or "(без названия)", v.get("duration", "?"), v.get("file_size", 0) / 1048576)
    kb = {"inline_keyboard": [[{"text": "✅ Принять", "callback_data": "a:%d:%d" % (chat, mid)},
                              {"text": "❌ Отклонить", "callback_data": "r:%d:%d" % (chat, mid)}]]}
    key = "video" if m.get("video") else "document"
    tg("send" + key.capitalize(), chat_id=ADMIN, caption=cap, reply_markup=kb, **{key: v["file_id"]})

def handle_callback(cq):
    def answer(t):
        try:
            tg("answerCallbackQuery", callback_query_id=cq["id"], text=t)
        except Exception:
            pass   # кнопка могла устареть - не страшно
    if cq["from"]["id"] != ADMIN:
        answer("Нет доступа"); return
    msg = cq.get("message") or {}
    v = media(msg)
    try:
        act, chat, mid = cq["data"].split(":")
        chat, mid = int(chat), int(mid)
    except Exception:
        answer("Непонятная кнопка"); return
    if not v:
        answer("Видео не найдено"); return
    cap = msg.get("caption", "")
    done = lambda t: tg("editMessageCaption", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                        caption=(cap + "\n\n" + t)[:1024], reply_markup={"inline_keyboard": []})
    if act == "r":
        answer("Отклонено")
        done("❌ Отклонено")
        say(chat, "К сожалению, ваше видео было отклонено.", mid)
    elif act == "a":
        answer("Загружаю...")
        m = re.search(r"^Название: (.*)$", cap, re.M)
        title = "" if not m or m.group(1).startswith("(без названия)") else m.group(1)
        try:
            p = publish(v["file_id"], title)
        except Exception as e:
            say(ADMIN, "Не получилось выложить: %s\nКнопки остались, можно нажать ещё раз." % e); return
        done("✅ Принято: " + p)
        say(chat, "Ваше видео было выложено! ✅", mid)

def handle(u):
    if "message" in u:
        handle_message(u["message"])
    elif "callback_query" in u:
        handle_callback(u["callback_query"])

def poll(offset, timeout):
    p = dict(timeout=timeout, allowed_updates=["message", "callback_query"])
    if offset:
        p["offset"] = offset
    return tg("getUpdates", **p)

def run(duration):
    end = time.time() + duration
    offset = None
    while True:
        wait = 0 if duration == 0 else int(min(25, max(1, end - time.time())))
        try:
            ups = poll(offset, wait)
        except RuntimeError as e:
            log("getUpdates:", e)
            if duration == 0:
                return 1
            time.sleep(5); ups = []
        for u in ups:
            offset = u["update_id"] + 1
            try:
                handle(u)
            except Exception as e:
                log("ошибка при обработке:", e)
        if duration == 0 and not ups:
            return 0
        if duration and time.time() >= end:
            if offset:
                try: poll(offset, 0)       # подтверждаем обработанные
                except Exception: pass
            return 0

if __name__ == "__main__":
    if not TOKEN:
        sys.exit("Нет TELEGRAM_TOKEN")
    a = sys.argv[1:]
    log("старт; админ: %s; репозиторий: %s" % (ADMIN or "не задан", GH_REPO or "не задан"))
    try:
        if "--once" in a:
            sys.exit(run(0))
        elif "--for" in a:
            sys.exit(run(int(a[a.index("--for") + 1])))
        else:
            run(10**9)
    except KeyboardInterrupt:
        pass
