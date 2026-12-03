#!/usr/bin/env python3
"""
SMYS app — a local web page over the drive.

    python3 _toolkit/app/server.py            then open http://127.0.0.1:8765

The drive is the database: this reads episodes/<NN_Guest>/ (episode.json, cut_sheet.json, moments.json,
_work/*.done, clips/, carousel/) and shows where each step stands. Buttons run the same smys.py commands
the skill runs, in a background thread, looping on RESUME until DONE. Nothing lives anywhere else.
Run it from a Mac Terminal (not the capped Claude shell) so renders can take as long as they need.
"""
import json, os, re, subprocess, sys, threading, time, collections
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

APP = Path(__file__).resolve().parent
TK = APP.parent
ROOT = TK.parent
EPISODES = ROOT / "episodes"
SMYS = TK / "smys.py"
PY = sys.executable
sys.path.insert(0, str(TK))
import smys as S                      # for ffbin(): the ffmpeg that has libass


def poster_for(video: Path, name: str):
    """A single still (frame at 1 s, 540 px wide) per rendered file, made once and cached in _work/posters/."""
    pdir = video.parents[2] / "_work" / "posters"; pdir.mkdir(parents=True, exist_ok=True)
    out = pdir / (video.stem + ".jpg")
    st = video.stat()
    if (not out.exists() or out.stat().st_mtime < st.st_mtime) and time.time() - st.st_mtime > 5:   # still being written → wait
        subprocess.run([S.ffbin("ffmpeg"), "-v", "quiet", "-y", "-ss", "1", "-i", str(video), "-frames:v", "1", "-vf", "scale=540:-2", str(out)], timeout=60)
    return _v(out, f"/media/{name}/_work/posters/{out.name}") if out.exists() else None

app = FastAPI(title="SMYS")
app.mount("/media", StaticFiles(directory=str(EPISODES)), name="media")

# ----------------------------------------------------------------------------- jobs
JOBS = {}            # episode name -> job dict
LOCK = threading.Lock()

STEPS = {
    "analyze":  [["intake"], ["remap"], ["proxy"], ["framing"], [["write"], ["review"]], ["moments"]],   # remap = rough-cut picks onto the originals (no-op otherwise)
    "write":    [["write"], ["moments"]],
    "rewrite":  [["write", "--redo"], ["moments"]],
    "intake":   [["intake"], ["remap"], ["moments"]],
    "proxy":    [["proxy"]],
    "review":   [["proxy"], ["framing"], ["review"], ["moments"]],      # framing/proxy are no-ops once done
    "shots":    [["shots", "--redo"]],                                  # re-frame an edited source shot by shot
    "clips":    [["speakers"], ["beats"], ["cut"], ["qa"], ["moments"]],
    "reclips":  [["speakers"], ["beats"], ["cut", "--force"], ["qa"], ["moments"]],   # re-render every clip from scratch
    "beats":    [["beats"]],
    "turns":    [["turns", "--redo"]],                             # re-ask Gemini who is talking
    "qa":       [["qa"]],
    "moments":  [["moments"]],
    "apply":    [["apply"], ["moments"]],
    "plan":     [["plan-convo"], ["convo"]],            # Claude plans the conversation carousel, then it renders
    "replan":   [["plan-convo", "--redo"], ["convo"]],
    "more":     [["plan-convo", "--more"]],              # + extra args from the request (count, brief); new sets render after
    "quotes":   [["quotes"], ["carousel"]],
    "convo":    [["convo"]],                            # re-render the conversation sets only
    "render-quotes": [["carousel"]],                    # re-render the quotes carousel only             # Claude (re)plans the quotes carousel (generic / interesting frames + photos), then it renders
    "carousel": None,                                   # decided per episode below
}


def _carousel_cmds(epdir):
    """Conversation sets from convo.json, plus the quotes carousel (quotes.json) when the episode has one."""
    cmds = [["convo"]]
    if (epdir / "quotes.json").exists(): cmds.append(["carousel"])
    return cmds


def lane_of(step):
    """Two lanes per episode so stills and video can run side by side: carousel work vs everything else."""
    return "stills" if step in ("carousel", "plan", "replan", "more", "quotes", "convo", "render-quotes") or step.startswith("set:") else "video"


def run_job(name, step, extra=None):
    epdir = EPISODES / name
    lane = lane_of(step); key = (name, lane)
    with LOCK:
        j = JOBS.get(key)
        if j and j["running"]:
            raise HTTPException(409, f"{j['step']} is already running for {name} ({lane})")
        job = {"step": step, "lane": lane, "running": True, "started": time.time(), "finished": None, "ok": None, "cmd": None,
               "log": collections.deque(maxlen=400), "logfile": str(epdir / "_work" / f"app_{step.split(':')[0]}.log")}
        JOBS[key] = job
    source_mode = S.STYLE.get("edit", {}).get("output", "source") == "source"
    if step.startswith("clip:"):
        cid = step.split(":", 1)[1]
        plan = [["cut", "--clip", cid]] if source_mode else [["speakers"], ["beats", "--clip", cid], ["cut", "--clip", cid], ["qa", "--clip", cid], ["moments"]]
    elif step == "clips" and source_mode:
        plan = [["cut"]]
    elif step == "reclips" and source_mode:
        plan = [["cut", "--force"]]
    elif step == "carousel":
        plan = _carousel_cmds(epdir)
    elif step.startswith("set:"):                       # one conversation set (convo.json) or one quotes slide (Q01 -> carousel --slide 01)
        sid = step.split(":", 1)[1]
        plan = [["carousel", "--slide", sid[1:]]] if sid.startswith("Q") else [["convo", "--set", sid]]
    elif step == "more":
        n = str(max(1, min(12, int((extra or {}).get("count", 4))))); brief = str((extra or {}).get("brief", ""))[:300]
        plan = [["plan-convo", "--more", n] + (["--brief", brief] if brief else []), ["convo"]]; extra = None
    elif step in STEPS:
        plan = STEPS[step]
    else:
        with LOCK: job["running"] = False
        raise HTTPException(400, f"unknown step {step}")
    if extra: plan = [p + extra for p in plan]

    def run_cmd(cmd, lf):
        """Run one smys.py command to completion (looping on RESUME). Returns True on success."""
        env = {**os.environ, "SMYS_BUDGET": "100000000", "PYTHONUNBUFFERED": "1"}
        full = [PY, str(SMYS), cmd[0], name, *cmd[1:]]
        for attempt in range(200):
            p = subprocess.Popen(full, cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
            job.setdefault("procs", []).append(p); job["proc"] = p
            for line in p.stdout:
                line = line.rstrip("\n"); job["log"].append(line); lf.write(line + "\n"); lf.flush()
            p.wait()
            if job.get("stop"): job["log"].append("!! stopped"); return False
            if p.returncode == 3: continue
            if p.returncode != 0: job["log"].append(f"!! {cmd[0]} failed ({p.returncode})"); return False
            return True
        return False

    def pipelined_clips(lf, force=False):
        """Make clips: all beats first (one Gemini pass), then cut clips back to back while each finished clip's QA runs
        in the background. SMYS_PARALLEL_RENDERS (default 1) encodes run at once."""
        import concurrent.futures as cf
        cs = _load(epdir / "cut_sheet.json", {}) or {}
        ids = [str(c["id"]).zfill(2) for c in cs.get("clips", []) if not c.get("skip")]
        if not run_cmd(["speakers"], lf): return False
        if not run_cmd(["beats"], lf): job["log"].append("(beats failed — rendering with timer punch-ins)")
        n_par = max(1, int(os.environ.get("SMYS_PARALLEL_RENDERS", "1")))
        ok = True
        with cf.ThreadPoolExecutor(max_workers=2) as qa_pool, cf.ThreadPoolExecutor(max_workers=n_par) as cut_pool:
            qa_futs = []
            def cut_then_qa(cid):
                job["cmd"] = f"cut {cid}"
                if run_cmd(["cut", "--clip", cid] + (["--force"] if force else []), lf):
                    qa_futs.append(qa_pool.submit(run_cmd, ["qa", "--clip", cid], lf)); return True
                return False
            for r in cut_pool.map(cut_then_qa, ids):
                ok = ok and r
                if job.get("stop"): break
            job["cmd"] = "qa (finishing)"
            for f in qa_futs: f.result()
        run_cmd(["contact"], lf); run_cmd(["moments"], lf)
        return ok

    def worker():
        (epdir / "_work").mkdir(exist_ok=True)
        lf = open(job["logfile"], "a"); lf.write(f"\n==== {step} {time.ctime()}\n")
        ok = True
        if step in ("clips", "reclips"):
            ok = pipelined_clips(lf, force=(step == "reclips"))
            job.update({"running": False, "finished": time.time(), "ok": ok}); return
        env = {**os.environ, "SMYS_BUDGET": "100000000", "PYTHONUNBUFFERED": "1"}
        for cmd in plan:
            if cmd and isinstance(cmd[0], list):                    # a group: run these commands at the same time
                import concurrent.futures as cf
                job["cmd"] = " + ".join(c[0] for c in cmd)
                with cf.ThreadPoolExecutor(max_workers=len(cmd)) as pool:
                    results = list(pool.map(lambda c: run_cmd(c, lf), cmd))
                if not all(results):
                    ok = False; break
                continue
            full = [PY, str(SMYS), cmd[0], name, *cmd[1:]]        # smys.py <cmd> <episode> [flags]
            job["cmd"] = " ".join(cmd)
            for attempt in range(200):                         # loop on RESUME (exit 3) just like the skill does
                p = subprocess.Popen(full, cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
                job["proc"] = p
                for line in p.stdout:
                    line = line.rstrip("\n"); job["log"].append(line); lf.write(line + "\n"); lf.flush()
                p.wait(); job["proc"] = None
                if job.get("stop"):
                    ok = False; job["log"].append("!! stopped"); break
                if p.returncode == 3: continue
                if p.returncode != 0:
                    ok = False; job["log"].append(f"!! {cmd[0]} failed ({p.returncode})")
                break
            if not ok: break
        job.update({"running": False, "finished": time.time(), "ok": ok})
    threading.Thread(target=worker, daemon=True).start()
    return job


def _jv(j):
    return {k: v for k, v in j.items() if k not in ("log", "proc", "procs")} | {"tail": list(j["log"])[-30:]}


def job_view(name):
    """The video-lane job (what the page treats as 'the' job) — see jobs_view for both lanes."""
    j = JOBS.get((name, "video"))
    return _jv(j) if j else None


def jobs_view(name):
    return {lane: _jv(JOBS[(name, lane)]) for lane in ("video", "stills") if (name, lane) in JOBS}


def stop_job(name, lane=None):
    import signal
    stopped = False
    for ln in ([lane] if lane else ["video", "stills"]):
        j = JOBS.get((name, ln))
        if not j or not j["running"]: continue
        j["stop"] = True
        for p in list(j.get("procs", [])) + ([j["proc"]] if j.get("proc") else []):
            try:
                if p.poll() is None: os.killpg(os.getpgid(p.pid), signal.SIGTERM)      # ffmpeg children too
            except Exception: pass
        stopped = True
    return stopped


# ----------------------------------------------------------------------------- state
def _load(p, default=None):
    try: return json.load(open(p))
    except Exception: return default


def _mtime(p):
    try: return p.stat().st_mtime
    except Exception: return None


def _v(p: Path, url: str):
    """Cache-busting URL: same filename after a re-render must show the new file."""
    try: return f"{url}?v={int(p.stat().st_mtime)}"
    except Exception: return url


def _size(p):
    try: return p.stat().st_size
    except Exception: return 0


def list_episodes():
    out = []
    for d in sorted(EPISODES.iterdir()):
        if not d.is_dir() or d.name.startswith("_") or d.name.startswith("."):
            continue
        ep = _load(d / "episode.json", {})
        m = re.match(r"(\d+)_(.+)", d.name)
        w = d / "_work"
        st = ("delivered" if list((d / "clips" / "9x16").glob("*.mp4")) and _car_count(d) else
              "running" if any(JOBS.get((d.name, ln), {}).get("running") for ln in ("video", "stills")) else
              "moments ready" if (d / "moments.json").exists() else
              "analyzed" if (w / "intake.done").exists() else
              "footage in" if (d / "in" / "footage").exists() and any((d / "in" / "footage").iterdir()) else
              "transcript only" if (d / "in" / "transcript").exists() and any((d / "in" / "transcript").iterdir()) else "empty")
        out.append({"name": d.name, "number": m.group(1) if m else "", "slug": m.group(2) if m else d.name,
                    "guest": ep.get("guest") or (m.group(2) if m else d.name), "company": ep.get("company", ""), "status": st,
                    "running": any(JOBS.get((d.name, ln), {}).get("running") for ln in ("video", "stills"))})
    return out


def episode_state(name):
    d = EPISODES / name
    if not d.is_dir(): raise HTTPException(404, name)
    ep = _load(d / "episode.json", {}); w = d / "_work"
    cams = ep.get("cams", {}); sync = ep.get("sync", {}); master = ep.get("master", "A")
    role_cams = _role_cams(ep)
    # footage
    files = []
    fdir = d / "in" / "footage"
    selected = (_load(d / "in" / "select.json", {}) or {}).get("footage")   # None = all
    if fdir.exists():
        for f in sorted(fdir.iterdir()):
            if f.name.startswith(".") or not f.is_file(): continue
            rel = f"in/footage/{f.name}"; L = next((k for k, c in cams.items() if c.get("file") == rel), None)
            kind = ("lav" if f.suffix.lower() in (".wav", ".aif", ".aiff", ".flac", ".m4a", ".mp3") else "cam")
            files.append({"name": f.name, "bytes": _size(f), "kind": kind, "cam": L, "master": L == master, "selected": (selected is None) or (f.name in selected),
                          "duration": cams.get(L, {}).get("duration") if L else None, "role": cams.get(L, {}).get("role") if L else None,
                          "offset": (sync.get(L) or sync.get("lav") or {}).get("offset") if (L or kind == "lav") else None,
                          "conf": (sync.get(L) or sync.get("lav") or {}).get("conf") if (L or kind == "lav") else None})
    tdir = d / "in" / "transcript"; transcripts = [f.name for f in sorted(tdir.iterdir()) if f.is_file() and not f.name.startswith(".")] if tdir.exists() else []
    pdir = d / "in" / "photos"; photos = len([f for f in pdir.iterdir() if f.is_file() and not f.name.startswith(".")]) if pdir.exists() else 0
    # analyze
    words = _load(w / "words.json", []) or []
    markers = (w / "markers.txt").read_text().splitlines() if (w / "markers.txt").exists() else []
    gm = _load(w / "gemini_moments.json", {}) or {}
    segs = _load(w / "gemini" / "segments.json", []) or []
    proxies = {L: {"bytes": _size(w / f"proxy_{L}.mp4"), "url": f"/media/{name}/_work/proxy_{L}.mp4"} for L in cams if (w / f"proxy_{L}.mp4").exists()}
    uploads = _load(w / "gemini" / "uploads.json", {}) or {}
    exp = min([u.get("expires", 0) for u in uploads.values() if u.get("uri")] or [0])
    analyze = {"intake": (w / "intake.done").exists(), "proxy": (w / "proxy.done").exists(), "review": bool(gm.get("segments")),
               "words": len(words), "markers": len(markers), "segments": len(segs), "proxies": proxies,
               "gemini_moments": len(gm.get("moments", [])), "gemini_model": next((s.get("model") for s in gm.get("segments", {}).values()), None),
               "upload_expires_h": round((exp - time.time()) / 3600, 1) if exp else None,
               "frames": {L: f"/media/{name}/_work/frames_{L}.jpg" for L in cams if (w / f"frames_{L}.jpg").exists()},
               "framing": {L: {"x": c.get("crop_9x16", {}).get("x"), "by": c.get("crop_9x16", {}).get("_by"), "guest_x": c.get("crop_9x16", {}).get("_guest_x"), "role": c.get("role"), "note": c.get("_framing_note")} for L, c in cams.items()},
               "lav_window": ep.get("audio", {}).get("lav_window"), "duration": cams.get(master, {}).get("duration")}
    # moments
    moments = (_load(d / "moments.json", {}) or {}).get("moments", [])
    # clips
    cs = _load(d / "cut_sheet.json", {}) or {}; rendered = ep.get("rendered", {})
    qa = _load(w / "qa.json", {}) or {}
    clips = []
    for c in cs.get("clips", []):
        cid = str(c["id"]).zfill(2)
        bj = _load(w / "beats" / f"{cid}.json", {}) or {}
        out = {"id": cid, "slug": c.get("slug"), "kind": c.get("kind", "interview"), "hook": c.get("hook"), "skip": bool(c.get("skip")),
               "fixes": c.get("fixes"), "rendered": rendered.get(cid), "files": {}, "qa": {},
               "beats": bj.get("beats") if bj.get("ranges_key") == json.dumps(c.get("ranges")) else None, "start": (c.get("ranges") or [[None]])[0][0]}
        sd = d / "clips" / "source"
        if sd.exists():
            for f in sd.glob(f"SMYS_*_{cid}_*.mp4"):
                if f.name.endswith(".part.mp4"): continue
                meta = _load(f.with_suffix(".json"), {}) or {}
                out["files"]["source"] = {"url": _v(f, f"/media/{name}/clips/source/{f.name}"), "bytes": _size(f), "name": f.name, "poster": poster_for(f, name),
                                          "dur": round(sum(e - b for b, e in meta.get("with_handles", [])), 1) if meta.get("with_handles") else None,
                                          "handle": meta.get("handle_s")}
        for fmt in ("9x16", "16x9"):
            fd = d / "clips" / fmt
            if not fd.exists(): continue
            for f in fd.glob(f"SMYS_*_{cid}_*.mp4"):
                if f.name.endswith(".part.mp4"): continue          # still encoding
                key = ("wide" if f.name.endswith("_NoCaptions_Wide.mp4") else "clean" if f.name.endswith("_NoCaptions.mp4") else "captioned")
                out["files"].setdefault(fmt, {})[key] = {"url": _v(f, f"/media/{name}/clips/{fmt}/{f.name}"), "bytes": _size(f), "name": f.name,
                                                         "poster": poster_for(f, name) if key == "captioned" else None}
                srt = f.with_suffix(".srt")
                if key == "captioned" and srt.exists(): out["files"][fmt]["srt"] = f"/media/{name}/clips/{fmt}/{srt.name}"
                if key == "captioned" and f.name in qa: out["qa"][fmt] = {k: qa[f.name].get(k) for k in ("ok", "summary", "notes", "at", "model")}
        clips.append(out)
    # carousel
    sets = []
    cdir = d / "carousel"
    conv = _load(d / "convo.json", {}) or {}
    guest_key = _guest_key(conv)
    for s in conv.get("sets", []):
        slug_ = S.slugify(s.get("slug", "")); pat = f"SMYS_*_Convo_{s['id']}_{slug_}_[0-9][0-9].png"
        vers = {vn: [{"url": _v(p, f"/media/{name}/carousel/{vn}/{p.name}"), "name": p.name} for p in (sorted((cdir / vn).glob(pat)) if (cdir / vn).exists() else [])] for vn in CAR_VERSIONS}
        pngs = sorted(cdir.glob(pat)) if cdir.exists() and not any(vers.values()) else []   # loose slides = rendered before the two-version output
        lines = [{"n": i, "who": ln.get("who"), "at": ln.get("at"), "text": ln.get("text", "")} for i, ln in enumerate(s.get("lines", []))]
        sets.append({"id": s["id"], "slug": s.get("slug"), "kind": "convo", "from": s.get("from") or s.get("clip"), "n": len(lines) // 2 or len(pngs),
                     "lines": lines, "guest_key": guest_key,
                     "versions": vers, "highlight": _highlight({"highlight": s.get("highlight") or conv.get("highlight")}),
                     "slides": vers["highlight"] or vers["text"] or [{"url": _v(p, f"/media/{name}/carousel/{p.name}"), "name": p.name} for p in pngs]})
    quotes = _load(d / "quotes.json", {}) or {}
    for sl in (S.norm_quotes(quotes).get("slides", []) if quotes else []):   # quotes carousel: one set per slide, ids Q01..
        sid = "Q" + str(sl["id"]).zfill(2); slug_ = S.slugify(sl.get("slug", f"Quote{sid}")); pat = f"SMYS_*_Quotes_{sid}_{slug_}_[0-9][0-9].png"
        vers = {vn: [{"url": _v(p, f"/media/{name}/carousel/{vn}/{p.name}"), "name": p.name} for p in (sorted((cdir / vn).glob(pat)) if (cdir / vn).exists() else [])] for vn in CAR_VERSIONS}
        lines = [{"n": i, "who": fr.get("who"), "at": fr.get("photo"), "text": fr.get("text", "")} for i, fr in enumerate(sl.get("frames", []))]
        sets.append({"id": sid, "slug": sl.get("slug"), "kind": "quotes", "from": None, "n": 1, "lines": lines, "guest_key": guest_key,
                     "versions": vers, "highlight": sl.get("highlight") or quotes.get("highlight") or S.STYLE.get("convo", {}).get("quotes_highlight", "#FFFFFF"),
                     "slides": vers["highlight"] or vers["text"]})
    # deliver
    def count(p, pat): return len(list(p.glob(pat))) if p.exists() else 0
    deliver = {"source": count(d / "clips" / "source", "SMYS_*.mp4") - count(d / "clips" / "source", "*.part.mp4"),
               "9x16": count(d / "clips" / "9x16", "SMYS_*.mp4") - count(d / "clips" / "9x16", "*_NoCaptions*.mp4") - count(d / "clips" / "9x16", "*.part.mp4"),
               "9x16_clean": count(d / "clips" / "9x16", "*_NoCaptions.mp4"), "9x16_wide": count(d / "clips" / "9x16", "*_NoCaptions_Wide.mp4"),
               "16x9": count(d / "clips" / "16x9", "SMYS_*.mp4") - count(d / "clips" / "16x9", "*_NoCaptions*.mp4"),
               "srt": count(d / "clips" / "9x16", "*.srt") + count(d / "clips" / "16x9", "*.srt"), "carousel": _car_count(d), "carousel_text": count(d / "carousel" / "text", "*.png"), "carousel_highlight": count(d / "carousel" / "highlight", "*.png"),
               "contact": [_v(d / "clips" / "_contact.jpg", f"/media/{name}/clips/_contact.jpg")] if (d / "clips" / "_contact.jpg").exists() else [], "path": str(d)}
    notes = (d / "notes.md").read_text() if (d / "notes.md").exists() else ""
    feedback = _load(w / "feedback.json", []) or []
    return {"name": name, "ep": {k: ep.get(k) for k in ("number", "slug", "guest", "company", "master")} | {"role_cams": role_cams}, "footage": files, "transcripts": transcripts,
            "has_convo": (d / "convo.json").exists(), "has_quotes": (d / "quotes.json").exists(), "highlight": _highlight(conv), "highlight_default": _highlight({}), "guest_key": guest_key, "output": S.STYLE.get("edit", {}).get("output", "source"),
            "photos": photos, "analyze": analyze, "moments": moments, "clips": clips, "sets": sets, "deliver": deliver, "notes": notes, "feedback": feedback,
            "job": job_view(name), "jobs": jobs_view(name), "look": {**S.LOOK_DEFAULT, **(ep.get("look") or {})}, "luts": sorted(S.lut_files(d)), "has_key": _has("GEMINI_API_KEY"), "has_claude_key": _has("ANTHROPIC_API_KEY"), "notes_written": (d / "_work" / "write.log").exists()}


def _role_cams(ep):
    """{"jules": letter, "guest": letter} — from episode.json's role_cams if set, else from the file names (<Guest>_Jules.MP4 / <Guest>_Guest.MP4)."""
    rc = ep.get("role_cams")
    if isinstance(rc, dict) and (rc.get("jules") or rc.get("guest")): return {"jules": rc.get("jules"), "guest": rc.get("guest")}
    out = {"jules": None, "guest": None}
    for L, c in (ep.get("cams") or {}).items():
        stem = Path(str(c.get("file", ""))).stem.lower()
        if stem.endswith("_jules"): out["jules"] = L
        elif stem.endswith("_guest"): out["guest"] = L
    return out


def _guest_key(conv):
    """The guest's speaker key in convo.json (every key but 'jules')."""
    return next((k for k in (conv.get("speakers") or {}) if k != "jules"), None) or "guest"


def _has(var):
    if os.environ.get(var): return True
    for p in (ROOT / ".env", TK / ".env"):
        if p.exists() and any(l.strip().startswith(var + "=") and len(l.split("=", 1)[1].strip()) > 8 for l in p.read_text().splitlines()):
            return True
    return False


# ----------------------------------------------------------------------------- api
class Run(BaseModel):
    step: str
    count: int | None = None
    brief: str | None = None


class Pick(BaseModel):
    on: list[str] = []
    off: list[str] = []


class Fix(BaseModel):
    clip: str
    fixes: str


class Note(BaseModel):
    target: str
    text: str


class New(BaseModel):
    number: str
    slug: str
    guest: str = ""
    company: str = ""


def _smys(args):
    r = subprocess.run([PY, str(SMYS), *args], cwd=str(ROOT), capture_output=True, text=True, env={**os.environ, "SMYS_BUDGET": "100000"})
    if r.returncode not in (0, 3):
        raise HTTPException(500, (r.stdout + r.stderr)[-1500:])
    return r.stdout


@app.get("/api/episodes")
def api_episodes():
    return list_episodes()


@app.get("/api/ep/{name}")
def api_episode(name: str):
    return episode_state(name)


@app.get("/api/ep/{name}/job")
def api_job(name: str):
    return job_view(name)


@app.post("/api/ep/{name}/run")
def api_run(name: str, r: Run):
    run_job(name, r.step, {"count": r.count, "brief": r.brief} if r.step == "more" else None)
    return jobs_view(name)


@app.post("/api/ep/{name}/stop")
def api_stop(name: str, lane: str | None = None):
    return {"stopped": stop_job(name, lane)}


@app.post("/api/ep/{name}/pick")
def api_pick(name: str, p: Pick):
    args = ["pick", name]
    if p.on: args += ["--on", ",".join(p.on)]
    if p.off: args += ["--off", ",".join(p.off)]
    return {"out": _smys(args), "moments": episode_state(name)["moments"]}


@app.post("/api/ep/{name}/fix")
def api_fix(name: str, f: Fix):
    return {"out": _smys(["fix", name, "--clip", f.clip, f.fixes])}


# ----------------------------------------------------------------------------- captions (edit the words of a rendered clip)
def _clip_plan(epdir, cid):
    """The newest plan.json of this clip (any variant) — chunks + segments of the last render."""
    plans = sorted(((p.stat().st_mtime, p) for p in (epdir / "_work" / "clips").glob(f"{cid}*/plan.json")), reverse=True) if (epdir / "_work" / "clips").exists() else []
    return (_load(plans[0][1], None) if plans else None) or {}


def _srt_chunks(epdir, cid):
    """Fallback when there is no plan.json: the chunks of the captioned 9x16 .srt → [start, end, text, None] in clip seconds."""
    srts = [f for f in sorted((epdir / "clips" / "9x16").glob(f"SMYS_*_{cid}_*.srt")) if "NoCaptions" not in f.name] if (epdir / "clips" / "9x16").exists() else []
    if not srts: return []
    def sec(t):
        hh, mm, rest = t.strip().split(":"); return int(hh) * 3600 + int(mm) * 60 + float(rest.replace(",", "."))
    out = []
    for block in re.split(r"\n\s*\n", srts[-1].read_text(errors="ignore").strip()):
        ls = [l for l in block.splitlines() if l.strip()]
        if len(ls) < 2 or "-->" not in ls[1]: continue
        a, b = ls[1].split("-->")
        out.append([sec(a), sec(b), " ".join(ls[2:]).strip(), None])
    return out


def _c2m(segments, ct):
    """Clip seconds → master seconds through the plan's segments ([master_start, master_end, nframes])."""
    t = 0.0
    for ms, me, n in segments:
        dur = n / S.FPS
        if ct < t + dur + 1e-6: return round(ms + max(0.0, ct - t), 3)
        t += dur
    return round(segments[-1][1], 3) if segments else ct


def _chunk_words(words, m_start, m_end, text):
    """Master time of each word of a caption chunk: align the chunk's words to the transcript words inside its master window."""
    import difflib
    win = [w for w in words if m_start - 0.08 <= w["s"] <= m_end + 0.08 and S.clean(w["w"])]
    cw = text.split()
    at = [None] * len(cw)
    sm = difflib.SequenceMatcher(a=[S.clean(x) for x in cw], b=[S.clean(w["w"]) for w in win], autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal" or (tag == "replace" and i2 - i1 == j2 - j1):
            for k in range(i2 - i1): at[i1 + k] = win[j1 + k]["s"]
    # words that didn't line up (caption_text rewrote them): borrow the nearest known time, else the chunk start
    known = [(i, a) for i, a in enumerate(at) if a is not None]
    for i, a in enumerate(at):
        if a is None: at[i] = min(known, key=lambda k: abs(k[0] - i))[1] if known else m_start
    return [{"w": w, "at": round(float(a), 3)} for w, a in zip(cw, at)]


def clip_captions(name, cid):
    epdir = EPISODES / name
    plan = _clip_plan(epdir, cid); segments = plan.get("segments") or []
    chunks = plan.get("chunks") or _srt_chunks(epdir, cid)
    if not chunks: raise HTTPException(404, f"clip {cid} has no render yet — captions come from the last render")
    words = _load(epdir / "_work" / "words.json", []) or []
    out = []
    for i, ch in enumerate(chunks):
        s, e, text = float(ch[0]), float(ch[1]), str(ch[2]); who = ch[3] if len(ch) > 3 else None
        ms, me = (_c2m(segments, s), _c2m(segments, e)) if segments else (None, None)
        out.append({"i": i, "start": round(s, 3), "end": round(e, 3), "text": text, "who": who or "guest", "master": ms,
                    "words": _chunk_words(words, ms, me, text) if ms is not None else []})
    return {"clip": cid, "source": "plan" if plan.get("chunks") else "srt", "chunks": out}


class CapEdit(BaseModel):
    i: int
    text: str | None = None
    who: str | None = None        # "host" | "guest"


def save_captions(name, cid, edits):
    """Turn chunk edits into positional fixes in cut_sheet.json: {"at": master_sec, "text": new_word[, "who": ...]} per changed word."""
    epdir = EPISODES / name; csf = epdir / "cut_sheet.json"
    cs = _load(csf, None)
    if not cs: raise HTTPException(404, "no cut_sheet.json")
    clip = next((c for c in cs.get("clips", []) if str(c["id"]).zfill(2) == cid), None)
    if not clip: raise HTTPException(404, f"clip {cid} not in cut sheet")
    cur = clip_captions(name, cid)["chunks"]
    if not any(c["words"] for c in cur): raise HTTPException(409, "captions were read from the .srt (no plan.json) — re-render the clip once, then edit")
    fixes = clip.get("fixes") or []
    fixes = [fixes] if isinstance(fixes, dict) else [f for f in fixes if isinstance(f, dict)]
    def put(at, **kv):                                      # one positional fix per word; a later edit of the same word replaces it
        for f in fixes:
            if "at" in f and abs(float(f["at"]) - at) < 0.02:
                f.update(kv); return
        fixes.append({"at": round(at, 3), **kv})
    n_fix = 0
    for ed in edits:
        ch = next((c for c in cur if c["i"] == ed.i), None)
        if not ch or not ch["words"]: continue
        old = [w["w"] for w in ch["words"]]; ats = [w["at"] for w in ch["words"]]
        new = (ed.text if ed.text is not None else ch["text"]).split()
        who = {"host": "host", "jules": "host", "guest": "guest"}.get((ed.who or "").lower()) if ed.who else None
        who_changed = who is not None and who != ch["who"]
        if new != old:
            if len(new) == len(old):
                for o, nw, at in zip(old, new, ats):
                    if o != nw: put(at, text=nw); n_fix += 1
            else:                                           # word count changed: the first word carries the whole new text, the rest go blank
                put(ats[0], text=" ".join(new)); n_fix += 1
                for at in ats[1:]: put(at, text=""); n_fix += 1
        if who_changed:                                     # who-fix: needs renderer support (see report); text is carried so the entry stays positional
            for o, at in zip(old, ats):
                f = next((f for f in fixes if "at" in f and abs(float(f["at"]) - at) < 0.02), None)
                put(at, who=who, text=(f["text"] if f and "text" in f else o)); n_fix += 1
    clip["fixes"] = fixes
    json.dump(cs, open(csf, "w"), indent=1, ensure_ascii=False)
    return {"clip": cid, "fixes": fixes, "changed": n_fix}


@app.get("/api/ep/{name}/clip/{cid}/captions")
def api_captions(name: str, cid: str):
    return clip_captions(name, cid.zfill(2))


@app.post("/api/ep/{name}/clip/{cid}/captions")
def api_captions_save(name: str, cid: str, edits: list[CapEdit]):
    return save_captions(name, cid.zfill(2), edits)


# ----------------------------------------------------------------------------- carousel versions + highlight colour
CAR_VERSIONS = ("text", "highlight")     # carousel/text = captions only; carousel/highlight = every line on a highlight box


def _car_count(d):
    c = d / "carousel"
    if not c.exists(): return 0
    return max(len(list((c / vn).glob("*.png"))) if (c / vn).exists() else 0 for vn in CAR_VERSIONS) or len(list(c.glob("*.png")))


def _highlight(conv):
    try: return S.convo_highlight(conv or {}, {}, S.STYLE.get("convo", {}))
    except SystemExit: return "#0000F0"


class Highlight(BaseModel):
    color: str | None = None      # "#RRGGBB"; None / "" = back to the house colour


@app.post("/api/ep/{name}/highlight")
def api_highlight(name: str, body: Highlight):
    """Save the episode's highlight colour to convo.json; the next carousel render uses it for the highlight version."""
    cf = EPISODES / name / "convo.json"; conv = _load(cf, None)
    if not conv: raise HTTPException(404, "no convo.json")
    c = (body.color or "").strip()
    if c and not re.fullmatch(r"#[0-9A-Fa-f]{6}", c): raise HTTPException(400, "colour must look like #RRGGBB")
    if c: conv["highlight"] = c.upper()
    else: conv.pop("highlight", None)
    for st in conv.get("sets", []): st.pop("highlight", None)      # one colour per episode from the app
    json.dump(conv, open(cf, "w"), indent=1, ensure_ascii=False)
    return {"highlight": _highlight(conv)}


# ----------------------------------------------------------------------------- carousel lines (convo.json)
class LineEdit(BaseModel):
    n: int
    text: str | None = None
    who: str | None = None        # "jules" | <guest key> | "host" | "guest"


@app.post("/api/ep/{name}/set/{sid}/lines")
def api_set_lines(name: str, sid: str, edits: list[LineEdit]):
    if sid.startswith("Q"):                                   # quotes carousel: edit the slide's frame texts in quotes.json
        qf = EPISODES / name / "quotes.json"; q = _load(qf, None)
        if not q: raise HTTPException(404, "no quotes.json")
        q = S.norm_quotes(q); sl = next((x for x in q.get("slides", []) if "Q" + str(x["id"]).zfill(2) == sid), None)
        if not sl: raise HTTPException(404, f"slide {sid} not in quotes.json")
        frames = sl.get("frames", []); n = 0
        for ed in edits:
            if not 0 <= ed.n < len(frames): continue
            if ed.text is not None and ed.text.strip() and ed.text != frames[ed.n].get("text"): frames[ed.n]["text"] = ed.text.strip(); n += 1
            if ed.who: frames[ed.n]["who"] = "jules" if ed.who.lower() in ("jules", "host") else "guest"; n += 1
        json.dump(q, open(qf, "w"), indent=1, ensure_ascii=False)
        return {"set": sid, "changed": n, "lines": [{"n": i, "who": f.get("who"), "text": f.get("text", "")} for i, f in enumerate(frames)]}
    cf = EPISODES / name / "convo.json"; conv = _load(cf, None)
    if not conv: raise HTTPException(404, "no convo.json")
    st = next((s for s in conv.get("sets", []) if str(s.get("id")) == sid), None)
    if not st: raise HTTPException(404, f"set {sid} not in convo.json")
    gk = _guest_key(conv); lines = st.get("lines", []); n = 0
    for ed in edits:
        if not 0 <= ed.n < len(lines): continue
        ln = lines[ed.n]
        if ed.text is not None and ed.text.strip() and ed.text != ln.get("text"): ln["text"] = ed.text.strip(); n += 1
        if ed.who:
            who = "jules" if ed.who.lower() in ("jules", "host") else gk if ed.who.lower() == "guest" else ed.who
            if who in (conv.get("speakers") or {gk: 1, "jules": 1}) and who != ln.get("who"): ln["who"] = who; n += 1
    json.dump(conv, open(cf, "w"), indent=1, ensure_ascii=False)
    return {"set": sid, "changed": n, "lines": lines}


class Select(BaseModel):
    footage: list | None = None   # None = use all files


@app.post("/api/ep/{name}/select")
def api_select(name: str, sel: Select):
    f = EPISODES / name / "in" / "select.json"; f.parent.mkdir(parents=True, exist_ok=True)
    if sel.footage is None:
        if f.exists(): f.unlink()
    else:
        json.dump({"footage": sel.footage}, open(f, "w"), indent=1)
    return {"ok": True}


class Look(BaseModel):
    look: dict
    t: float | None = None


@app.get("/api/ep/{name}/look")
def api_look_get(name: str):
    ep = _load(EPISODES / name / "episode.json", {}) or {}
    return {"look": {**S.LOOK_DEFAULT, **(ep.get("look") or {})}, "filter": S.look_filter(ep.get("look"), EPISODES / name), "luts": sorted(S.lut_files(EPISODES / name))}


@app.post("/api/ep/{name}/look")
def api_look_set(name: str, body: Look):
    d = EPISODES / name; ep = _load(d / "episode.json", {}) or {}
    look = {k: float(body.look.get(k, S.LOOK_DEFAULT[k])) for k in S.LOOK_DEFAULT}
    if body.look.get("lut"): look["lut"] = str(body.look["lut"])
    if S.look_filter(look, d): ep["look"] = look
    else: ep.pop("look", None)
    S.save_ep(d, ep)
    return {"look": look, "filter": S.look_filter(look, d)}


@app.post("/api/ep/{name}/look/preview")
def api_look_preview(name: str, body: Look):
    """Before/after frame from the master (proxy if there is one) at t with these sliders — not saved."""
    d = EPISODES / name; ep = _load(d / "episode.json", {}) or {}
    M = ep.get("master", "A"); c = (ep.get("cams") or {}).get(M)
    if not c: raise HTTPException(400, "run intake first")
    src = d / "_work" / f"proxy_{M}.mp4"
    if not src.exists(): src = d / c["file"]
    t = body.t if body.t is not None else min(60.0, c.get("duration", 60) / 3)
    pdir = d / "_work" / "look"; pdir.mkdir(parents=True, exist_ok=True)
    flt = S.look_filter(body.look, d); tag = __import__("hashlib").md5((flt or "none").encode()).hexdigest()[:8]
    before, after = pdir / f"before_{t:.1f}.jpg", pdir / f"after_{t:.1f}_{tag}.jpg"
    for out, vf in ((before, "scale=720:-2"), (after, (flt + "," if flt else "") + "scale=720:-2")):
        if not out.exists():
            subprocess.run([S.ffbin("ffmpeg"), "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", str(src), "-vf", vf, "-frames:v", "1", "-q:v", "4", str(out)], timeout=120)
    return {"before": _v(before, f"/media/{name}/_work/look/{before.name}"), "after": _v(after, f"/media/{name}/_work/look/{after.name}"), "filter": flt, "t": t}


@app.post("/api/ep/{name}/note/{nid}/reopen")
def api_note_reopen(name: str, nid: str):
    f = EPISODES / name / "_work" / "feedback.json"; fb = _load(f, [])
    for n in fb:
        if n.get("id") == nid: n["status"] = "open"; n.pop("done_at", None); n.pop("result", None)
    json.dump(fb, open(f, "w"), indent=1, ensure_ascii=False)
    return {"feedback": fb}


@app.post("/api/ep/{name}/note")
def api_note(name: str, n: Note):
    return {"out": _smys(["note", name, n.target, n.text]), "feedback": _load(EPISODES / name / "_work" / "feedback.json", [])}


@app.post("/api/new")
def api_new(n: New):
    args = ["new", n.number, n.slug]
    if n.guest: args.append(n.guest)
    if n.company: args += ["--company", n.company]
    return {"out": _smys(args), "episodes": list_episodes()}


@app.get("/ep/{name}/set/{sid}/zip")
def set_zip(name: str, sid: str, v: str = "both"):
    """One carousel set as a zip (Download set). v = text | highlight | both (both = a text/ and a highlight/ folder inside)."""
    import io, zipfile
    from fastapi.responses import StreamingResponse
    d = EPISODES / name / "carousel"
    def match(folder): return sorted(p for p in folder.glob("*.png") if re.search(rf"_(Convo|Carousel|Quotes)_{re.escape(sid)}_[A-Za-z0-9]*_\d\d\.png$", p.name)) if folder.exists() else []
    want = [x for x in CAR_VERSIONS if v in (x, "both")] or list(CAR_VERSIONS)
    files = [(p, f"{vn}/{p.name}" if len(want) > 1 else p.name) for vn in want for p in match(d / vn)]
    if not files: files = [(p, p.name) for p in match(d)]            # slides rendered before the two-version output
    if not files: raise HTTPException(404, f"no slides for set {sid}")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for p, arc in files: z.write(p, arc)
    buf.seek(0)
    stem = files[0][0].name.rsplit("_", 1)[0] + (f"_{want[0]}" if len(want) == 1 else "")
    return StreamingResponse(buf, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{stem}.zip"'})


@app.get("/", response_class=HTMLResponse)
def index():
    html = (APP / "index.html").read_text()
    v = str(int(max((APP / f).stat().st_mtime for f in ("app.js", "style.css"))))
    return html.replace('src="/app.js"', f'src="/app.js?v={v}"').replace('href="/style.css"', f'href="/style.css?v={v}"')


@app.get("/app.js")
def appjs():
    return FileResponse(APP / "app.js", media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/style.css")
def stylecss():
    return FileResponse(APP / "style.css", media_type="text/css", headers={"Cache-Control": "no-cache"})


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("SMYS_PORT", "8765"))
    print(f"SMYS app on http://127.0.0.1:{port}   drive: {ROOT}")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
