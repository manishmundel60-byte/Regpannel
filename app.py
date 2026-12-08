import os, io, csv, json, time, random, string, sqlite3, hashlib, datetime, threading, queue, warnings
import requests, cv2, numpy as np, jwt
from fastapi import FastAPI, Depends, HTTPException, Header
from fastapi.responses import HTMLResponse, StreamingResponse, PlainTextResponse
from pydantic import BaseModel, Field
from typing import Optional

warnings.filterwarnings("ignore")
requests.packages.urllib3.disable_warnings()

DATA = "/data" if os.path.isdir("/data") else "."
DB = os.path.join(DATA, "panel.db")
POOL = os.path.join(DATA, "proxies.txt")
SECRET = os.getenv("SECRET", "devsecret")
ADMIN_KEY = os.getenv("ADMIN_KEY", "admin")
QUOTA = int(os.getenv("DAILY_QUOTA", "50"))
WORKERS = int(os.getenv("WORKERS", "4"))
GW = os.getenv("PROXY_GATEWAY") or None
PU = os.getenv("PROXY_USER") or None
PP = os.getenv("PROXY_PASS") or None
FMT = os.getenv("PROXY_SESSION_FMT", "{user}_session-{sid}_lifetime-15m")
DELAY = (3.0, 6.0)
CAP_TRIES = 4

PLATFORMS = {
    "dmplay": {
        "label": "DmPlay",
        "origin": "https://www.dmplay20.com",
        "api": "https://api.dmplay9api.com/api/webapi/",
        "domainurl": "www.dmplay20.com",
        "ua": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    }
}

def db():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=30000")
    return c

with db() as c:
    c.execute("""CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, hash TEXT, salt TEXT,
        is_admin INT DEFAULT 0, quota INT, created TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS jobs(
        id TEXT PRIMARY KEY, user INT, platform TEXT, invite TEXT, mode TEXT, total INT,
        status TEXT, created TEXT, ok INT DEFAULT 0, fail INT DEFAULT 0)""")
    c.execute("""CREATE TABLE IF NOT EXISTS rows(
        id INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT, number TEXT, pwd TEXT, proxy TEXT,
        status TEXT, msg TEXT, uid INT, token TEXT, ts TEXT)""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_rows_job ON rows(job)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_rows_ts ON rows(ts)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_user ON jobs(user)")

def rnd(n=32):
    return "".join(random.choices("0123456789abcdef", k=n))

def pwd_gen():
    return "".join(random.choices(string.ascii_letters + string.digits, k=10))

def num_gen():
    return random.choice("6789") + "".join(random.choices("0123456789", k=9))

def hsh(p, s):
    return hashlib.sha256((s + p).encode()).hexdigest()

def sign(d):
    x = {k: v for k, v in d.items()
         if v is not None and v != "" and k not in ("signature", "track", "xosoBettingData")}
    return hashlib.md5(
        json.dumps(x, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest().upper()

def dec(u):
    import base64
    return cv2.imdecode(np.frombuffer(base64.b64decode(u.split(",")[1]), np.uint8), cv2.IMREAD_UNCHANGED)

def distance(bg, pc):
    scale = 340 / bg.shape[1]
    bgg = cv2.cvtColor(bg[:, :, :3], cv2.COLOR_BGR2GRAY)
    a = pc[:, :, 3]
    ys, xs = np.where(a > 40)
    if len(xs) < 100:
        return None
    cut = pc[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    dx = int(xs.min())
    mask = (cut[:, :, 3] > 40).astype(np.uint8) * 255
    best = (-1.0, 0)
    for src, k in [
        (cv2.cvtColor(cut[:, :, :3], cv2.COLOR_BGR2GRAY), "g"),
        (cv2.Canny(cv2.cvtColor(cut[:, :, :3], cv2.COLOR_BGR2GRAY), 80, 160), "e"),
    ]:
        bsrc = bgg if k == "g" else cv2.Canny(bgg, 80, 160)
        try:
            if k == "g":
                res = cv2.matchTemplate(bsrc, src, cv2.TM_CCOEFF_NORMED, mask=mask)
            else:
                res = cv2.matchTemplate(bsrc, src, cv2.TM_CCOEFF_NORMED)
        except Exception:
            res = cv2.matchTemplate(bsrc, src, cv2.TM_CCORR_NORMED)
        _, sc, _, loc = cv2.minMaxLoc(res)
        if sc > best[0]:
            best = (sc, loc[0])
    d = (best[1] - dx) * scale
    return d if 5 < d < 272 else None

def track(dist):
    now = datetime.datetime.now(datetime.timezone.utc)
    tr, t = [], random.randint(180, 300)
    for i in range(1, 31):
        p = i / 30
        tr.append({"x": max(1, round(dist * (1 - (1 - p) ** 2.2))), "y": 0, "t": t})
        t += random.randint(45, 55)
    iso = lambda ms: (now + datetime.timedelta(milliseconds=ms)).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")
    return {
        "backgroundImageWidth": 340, "backgroundImageHeight": 212,
        "sliderImageWidth": 68, "sliderImageHeight": 212,
        "startTime": iso(0), "endTime": iso(t), "tracks": tr,
    }

COOL, LOCK = {}, threading.Lock()

def static_pool():
    if not os.path.exists(POOL):
        return []
    out = []
    with open(POOL) as f:
        for l in f:
            l = l.strip()
            if l and not l.startswith("#"):
                out.append(l if "://" in l else "http://" + l)
    return out

def provider_configured():
    return bool(GW and PU)

def make_proxy(sid: Optional[str]):
    """Build a proxy URL. Returns None ONLY when no provider AND no static pool.
    Never silently falls back to server IP when a provider is configured."""
    if provider_configured():
        u = FMT.format(user=PU, sid=sid or rnd(8))
        return f"http://{u}:{PP}@{GW}"
    pool = static_pool()
    if not pool:
        return None
    return random.choice(pool)

def proxy_key(px):
    if not px:
        return "local"
    return px.split("@")[-1]

def cooled(px):
    if not px:
        return False
    with LOCK:
        return COOL.get(proxy_key(px), 0) > time.time()

def cool(px, sec):
    if not px:
        return
    with LOCK:
        COOL[proxy_key(px)] = time.time() + sec

def alive(px):
    if not px:
        return False
    try:
        r = requests.get("https://api.ipify.org",
                         proxies={"http": px, "https": px}, timeout=8, verify=False)
        return r.status_code == 200 and len(r.text.strip()) > 0
    except Exception:
        return False

def pick_proxy(mode_sid: str, mode: str, job_sid: str):
    """Return a usable proxy respecting cooldowns. Never returns None if a provider is configured."""
    for _ in range(6):
        sid = job_sid if mode == "same" else rnd(8)
        px = make_proxy(sid)
        if px is None:
            # No provider and no static pool -> surface a real error
            raise RuntimeError("No proxy configured: set PROXY_GATEWAY/PROXY_USER or populate proxies.txt")
        if not cooled(px):
            return px
        time.sleep(1.0)
    # All candidates cooled: wait out the shortest cooldown then retry once
    raise RuntimeError("All proxies cooled down; backing off")

def one(pf, invite, px):
    p = PLATFORMS[pf]
    s = requests.Session()
    s.verify = False
    if px:
        s.proxies = {"http": px, "https": px}
    s.headers.update({
        "Content-Type": "application/json;charset=UTF-8",
        "x-app-type": "H5",
        "ar-origin": p["origin"],
        "referer": p["origin"] + "/",
        "User-Agent": p["ua"],
    })

    def call(m, data, authz=""):
        d = dict(data)
        d["language"] = 0
        d["random"] = rnd()
        return s.post(
            p["api"] + m,
            json={**d, "signature": sign(d), "timestamp": int(time.time())},
            headers={"Authorization": authz},
            timeout=15,
        )

    n, pwd = num_gen(), pwd_gen()

    for attempt in range(CAP_TRIES):
        try:
            r = call("Captcha", {})
        except Exception:
            return "proxy_dead", n, pwd, None, None, "captcha network error"
        if '"captchaId"' not in r.text:
            time.sleep(1.5)
            continue
        j = r.json()["data"]
        d = distance(dec(j["backgroundImage"]), dec(j["sliderImage"]))
        if not d:
            time.sleep(1)
            continue
        try:
            r2 = call("Register", {
                "username": "91" + n,
                "captchaId": j["captchaId"],
                "track": track(d),
                "pwd": pwd,
                "smsvcode": "",
                "registerType": "mobile",
                "invitecode": invite,
                "packId": "",
                "domainurl": p["domainurl"],
                "phonetype": 2,
            })
        except Exception:
            return "proxy_dead", n, pwd, None, None, "register network error"

        if '"token"' in r2.text:
            try:
                tok = r2.json()["data"]["token"]
            except Exception:
                return "captcha_fail", n, pwd, None, None, "token parse error"
            uid = None
            try:
                rd = rnd()
                u = s.post(
                    p["api"] + "GetUserInfo",
                    json={"language": 0, "random": rd,
                          "signature": sign({"language": 0, "random": rd}),
                          "timestamp": int(time.time())},
                    headers={"Authorization": "Bearer " + tok},
                    timeout=15,
                )
                uid = u.json().get("data", {}).get("userId")
            except Exception:
                pass
            return "ok", n, pwd, uid, tok, ""

        t = r2.text.lower()
        if "already" in t or "exist" in t:
            return "taken", n, pwd, None, None, r2.text[:150]
        if r2.status_code == 429 or '"msgcode":13' in t:
            cool(px, 90)
            time.sleep(20)
        time.sleep(1.5)

    return "captcha_fail", n, pwd, None, None, "retries exhausted"

Q = queue.Queue()
STOP = threading.Event()

def worker():
    while not STOP.is_set():
        try:
            jid = Q.get(timeout=1.0)
        except queue.Empty:
            continue
        c = None
        try:
            c = db()
            job = c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            if not job:
                continue
            job_sid = rnd(8)  # sticky session id for "same" mode
            c.execute("UPDATE jobs SET status='running' WHERE id=?", (jid,))
            c.commit()

            for _ in range(job["total"]):
                cur = c.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
                if not cur or cur["status"] == "stopped":
                    break
                try:
                    px = pick_proxy(job_sid, job["mode"], job_sid)
                except Exception as e:
                    c.execute("UPDATE rows(job,number,pwd,proxy,status,msg,uid,token,ts) "
                              "VALUES(?,?,?,?,?,?,?,?,?)",
                              (jid, "", "", "none", "error", str(e)[:150], None, None,
                               datetime.datetime.now().isoformat()))
                    c.execute("UPDATE jobs SET fail=fail+1 WHERE id=?", (jid,))
                    c.commit()
                    break
                status, n, pwd, uid, tok, msg = one(job["platform"], job["invite"], px)
                c.execute(
                    "INSERT INTO rows(job,number,pwd,proxy,status,msg,uid,token,ts) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (jid, n, pwd, proxy_key(px), status, msg, uid, tok,
                     datetime.datetime.now().isoformat()),
                )
                c.execute("UPDATE jobs SET ok=ok+(?), fail=fail+(?) WHERE id=?",
                          (1 if status == "ok" else 0, 0 if status == "ok" else 1, jid))
                c.commit()
                time.sleep(random.uniform(*DELAY))

            cur = c.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
            final = "stopped" if (cur and cur["status"] == "stopped") else "finished"
            c.execute("UPDATE jobs SET status=? WHERE id=?", (final, jid))
            c.commit()
        except Exception as e:
            if c:
                try:
                    c.execute("UPDATE jobs SET status=? WHERE id=?",
                              (f"error: {str(e)[:50]}", jid))
                    c.commit()
                except Exception:
                    pass
        finally:
            if c:
                c.close()
            Q.task_done()

for _ in range(WORKERS):
    threading.Thread(target=worker, daemon=True).start()

app = FastAPI()

def auth(authorization: str = Header(default="")):
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "missing bearer")
    try:
        uid = jwt.decode(authorization.replace("Bearer ", ""), SECRET, algorithms=["HS256"])["uid"]
    except Exception:
        raise HTTPException(401, "bad token")
    u = db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not u:
        raise HTTPException(401, "no user")
    return u

class Cred(BaseModel):
    name: str = Field(min_length=3, max_length=64)
    pwd: str = Field(min_length=6, max_length=128)

class JobIn(BaseModel):
    platform: str = "dmplay"
    invite: str = Field(min_length=1, max_length=128)
    mode: str = "same"
    count: int = Field(default=3, ge=1, le=500)

@app.post("/api/auth/register")
def reg(b: Cred):
    c = db()
    try:
        if c.execute("SELECT 1 FROM users WHERE name=?", (b.name,)).fetchone():
            raise HTTPException(400, "name taken")
        s = rnd(16)
        first = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"] == 0
        c.execute(
            "INSERT INTO users(name,hash,salt,is_admin,quota,created) VALUES(?,?,?,?,?,?)",
            (b.name, hsh(b.pwd, s), s, 1 if first else 0, QUOTA,
             datetime.datetime.now().isoformat()),
        )
        c.commit()
    finally:
        c.close()
    return {"ok": True}

@app.post("/api/auth/login")
def login(b: Cred):
    c = db()
    try:
        u = c.execute("SELECT * FROM users WHERE name=?", (b.name,)).fetchone()
    finally:
        c.close()
    if not u or u["hash"] != hsh(b.pwd, u["salt"]):
        raise HTTPException(401, "bad login")
    return {
        "token": jwt.encode({"uid": u["id"], "exp": int(time.time()) + 86400},
                            SECRET, algorithm="HS256"),
        "admin": bool(u["is_admin"]),
    }

@app.get("/api/me")
def me(u=Depends(auth)):
    c = db()
    try:
        used = c.execute(
            "SELECT COUNT(*) n FROM rows r JOIN jobs j ON j.id=r.job "
            "WHERE j.user=? AND r.ts > ?",
            (u["id"], datetime.date.today().isoformat()),
        ).fetchone()["n"]
    finally:
        c.close()
    return {"name": u["name"], "quota": u["quota"], "used": used,
            "admin": bool(u["is_admin"])}

@app.post("/api/jobs")
def new_job(b: JobIn, u=Depends(auth)):
    if b.platform not in PLATFORMS:
        raise HTTPException(400, "bad platform")
    if b.mode not in ("same", "diff"):
        raise HTTPException(400, "bad mode")
    c = db()
    try:
        used = c.execute(
            "SELECT COUNT(*) n FROM rows r JOIN jobs j ON j.id=r.job "
            "WHERE j.user=? AND r.ts > ?",
            (u["id"], datetime.date.today().isoformat()),
        ).fetchone()["n"]
        if used >= u["quota"]:
            raise HTTPException(429, "daily quota reached")
        if used + b.count > u["quota"]:
            raise HTTPException(429, f"only {u['quota']-used} registrations left today")
        jid = rnd(10)
        c.execute(
            "INSERT INTO jobs(id,user,platform,invite,mode,total,status,created) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (jid, u["id"], b.platform, b.invite, b.mode, b.count, "queued",
             datetime.datetime.now().isoformat()),
        )
        c.commit()
    finally:
        c.close()
    Q.put(jid)
    return {"job": jid}

@app.get("/api/jobs")
def my_jobs(u=Depends(auth)):
    c = db()
    try:
        rows = c.execute(
            "SELECT id,platform,mode,total,status,ok,fail,created FROM jobs "
            "WHERE user=? ORDER BY created DESC LIMIT 50",
            (u["id"],),
        ).fetchall()
    finally:
        c.close()
    return [dict(r) for r in rows]

@app.get("/api/jobs/{jid}")
def job(jid: str, u=Depends(auth)):
    c = db()
    try:
        j = c.execute("SELECT * FROM jobs WHERE id=? AND user=?", (jid, u["id"])).fetchone()
        if not j:
            raise HTTPException(404, "no job")
        rs = c.execute(
            "SELECT id,number,proxy,status FROM rows WHERE job=? ORDER BY id", (jid,)
        ).fetchall()
    finally:
        c.close()
    return {"status": j["status"], "ok": j["ok"], "fail": j["fail"],
            "total": j["total"], "rows": [dict(r) for r in rs]}

@app.post("/api/jobs/{jid}/stop")
def stop_job(jid: str, u=Depends(auth)):
    c = db()
    try:
        j = c.execute("SELECT * FROM jobs WHERE id=? AND user=?", (jid, u["id"])).fetchone()
        if not j:
            raise HTTPException(404, "no job")
        if j["status"] not in ("queued", "running"):
            raise HTTPException(400, "job not active")
        c.execute("UPDATE jobs SET status='stopped' WHERE id=?", (jid,))
        c.commit()
    finally:
        c.close()
    return {"ok": True}

@app.get("/api/jobs/{jid}/csv")
def csv_out(jid: str, u=Depends(auth)):
    c = db()
    try:
        j = c.execute("SELECT * FROM jobs WHERE id=? AND user=?", (jid, u["id"])).fetchone()
        if not j:
            raise HTTPException(404, "no job")
        rows = c.execute(
            "SELECT number,pwd,proxy,status,uid,token FROM rows WHERE job=? ORDER BY id",
            (jid,),
        ).fetchall()
    finally:
        c.close()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["number", "password", "proxy", "status", "user_id", "token"])
    for r in rows:
        w.writerow([r["number"], r["pwd"], r["proxy"], r["status"], r["uid"], r["token"]])
    data = buf.getvalue()
    return StreamingResponse(
        iter([data]),
        media_type="text/csv; charset=utf-8",
        headers={"content-disposition": f"attachment; filename={jid}.csv"},
    )

@app.get("/api/admin/proxy")
def proxy_test(key: str = ""):
    if key != ADMIN_KEY:
        raise HTTPException(401, "bad key")
    sid = rnd(8)
    px = make_proxy(sid)
    ip = None
    if px:
        try:
            ip = requests.get("https://api.ipify.org",
                              proxies={"http": px, "https": px},
                              timeout=10, verify=False).text.strip()
        except Exception:
            ip = None
    return {"provider": provider_configured(),
            "proxy": proxy_key(px) if px else None,
            "alive": bool(ip), "ip": ip}

@app.get("/api/admin/users")
def users(key: str = ""):
    if key != ADMIN_KEY:
        raise HTTPException(401, "bad key")
    c = db()
    try:
        rows = c.execute("SELECT id,name,quota,is_admin FROM users").fetchall()
    finally:
        c.close()
    return [dict(r) for r in rows]

@app.get("/api/admin/quota")
def set_quota(key: str = "", uid: int = 0, quota: int = 0):
    if key != ADMIN_KEY:
        raise HTTPException(401, "bad key")
    c = db()
    try:
        c.execute("UPDATE users SET quota=? WHERE id=?", (quota, uid))
        c.commit()
    finally:
        c.close()
    return {"ok": True}

@app.get("/healthz", response_class=PlainTextResponse)
def healthz():
    return "ok"

@app.get("/", response_class=HTMLResponse)
def index():
    path = os.path.join(os.path.dirname(__file__), "ui.html")
    with open(path, "r", encoding="utf-8") as f:
        return f.read()
