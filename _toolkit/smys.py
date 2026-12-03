#!/usr/bin/env python3
"""
SMYS episode toolkit — one CLI for the per-episode social workflow.

  smys.py new 03 Guest "Guest Name"      create episodes/03_Guest from _TEMPLATE
  smys.py intake 03                      probe footage, sync cams/lav, extract audio, transcribe (words), markers, frames
  smys.py plan 03                        print timed transcript + markers (what you read to write the cut sheet)
  smys.py locate 03 "quote" ["quote"…]   master-cam times where each phrase is spoken (quotes picked before footage arrived)
  smys.py cut 03 [--clip 02] [--fmt 9x16]   render clips from cut_sheet.json
  smys.py carousel 03 [--slide 02]       render carousel PNGs from quotes.json
  smys.py convo 03 [--set 01]            conversation carousels from video frames (convo.json): stacked or side-by-side
  smys.py contact 03                     contact sheets of all finished clips
  smys.py status 03                      what exists for the episode
  smys.py proxy 03                       720p proxies per cam (master time) + Gemini segments
  smys.py review 03                      Gemini watches the proxy -> _work/gemini_moments.json
  smys.py moments 03                     merge cut sheet + Gemini picks -> moments.json (what the app shows)
  smys.py pick 03 --on G2 --off 07       toggle moments in/out of the cut sheet
  smys.py fix 03 --clip 04 "heard → meant, …"   caption corrections for one clip
  smys.py qa 03 [--clip 04]              Gemini reviews rendered clips -> _work/qa.json
  smys.py app                            local web app over the drive (python3 _toolkit/app/server.py)
  smys.py model [name]                   download the speech model to the drive (resumable; one time)

Long steps are resumable: a command works for SMYS_BUDGET seconds (default 140), then exits 3 printing
RESUME. Run the same command again until it prints DONE. Nothing is redone.

All times in cut_sheet.json / quotes are MASTER-CAM seconds (the timeline printed by `plan`).
"""
import argparse, json, math, os, re, shutil, subprocess, sys, time, glob
from pathlib import Path

TK = Path(__file__).resolve().parent
ROOT = TK.parent
EPISODES = ROOT / "episodes"
STYLE = json.load(open(TK / "styles" / "smys.json"))
FPS_N, FPS_D = (int(x) for x in STYLE["fps"].split("/"))
FPS = FPS_N / FPS_D
VIDEO_EXT = {".mp4", ".mov", ".mxf", ".mkv", ".m4v"}
AUDIO_EXT = {".wav", ".aif", ".aiff", ".flac", ".m4a", ".mp3"}
T0 = time.time()
BUDGET = float(os.environ.get("SMYS_BUDGET", "140"))   # seconds of work per invocation; the caller re-runs until DONE
RESUME_EXIT = 3


def out_of_time(need=20):
    return (time.time() - T0) > (BUDGET - need)


def resume(msg):
    print(f"RESUME: {msg} — run the same command again to continue")
    sys.exit(RESUME_EXIT)


# ----------------------------------------------------------------------------- helpers
def _find_ffmpeg():
    """Homebrew's plain `ffmpeg` (9.x) ships without libass, so captions can't burn in; `ffmpeg-full` has it and is keg-only.
    Prefer: $SMYS_FFMPEG_DIR, then ffmpeg-full, then whatever is on PATH."""
    cands = [os.environ.get("SMYS_FFMPEG_DIR"), "/opt/homebrew/opt/ffmpeg-full/bin", "/usr/local/opt/ffmpeg-full/bin",
             str(TK / "bin-mac"), "/opt/homebrew/bin", "/usr/local/bin"]
    for d in cands:
        if d and os.path.exists(os.path.join(d, "ffmpeg")) and os.path.exists(os.path.join(d, "ffprobe")):
            return d
    return None


FFDIR = _find_ffmpeg()


def font_file(path):
    """Fonts travel with the drive: a style path like /usr/share/fonts/.../X.ttf resolves to _toolkit/fonts/X.ttf when that exists
    (the Mac has no /usr/share/fonts). Falls back to Helvetica on macOS so a render never dies on a missing font."""
    cands = [TK / "fonts" / os.path.basename(str(path)), Path(str(path)),
             Path("/System/Library/Fonts/Helvetica.ttc"), Path("/Library/Fonts/Arial.ttf"), Path("/System/Library/Fonts/Supplemental/Arial.ttf")]
    for c in cands:
        if c.exists(): return str(c)
    return str(path)


def ffbin(name):
    return os.path.join(FFDIR, name) if FFDIR else name


def sh(cmd, check=True, capture=False, log=None):
    if isinstance(cmd, list) and cmd and cmd[0] in ("ffmpeg", "ffprobe"):
        cmd = [ffbin(cmd[0]), *cmd[1:]]
    if log:
        log.write("$ " + (cmd if isinstance(cmd, str) else " ".join(map(str, cmd))) + "\n"); log.flush()
    r = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=capture, text=True)
    if check and r.returncode != 0:
        raise SystemExit(f"command failed ({r.returncode}): {cmd}\n{r.stderr if capture else ''}")
    return r.stdout if capture else r.returncode


def probe(path):
    out = sh(["ffprobe", "-v", "error", "-show_entries",
              "format=duration:stream=index,codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels",
              "-of", "json", str(path)], capture=True)
    j = json.loads(out)
    info = {"duration": float(j["format"].get("duration", 0)), "video": None, "audio": None}
    for s in j.get("streams", []):
        if s["codec_type"] == "video" and info["video"] is None:
            n, d = s["r_frame_rate"].split("/")
            info["video"] = {"w": s["width"], "h": s["height"], "fps": int(n) / int(d), "codec": s["codec_name"]}
        if s["codec_type"] == "audio" and info["audio"] is None:
            info["audio"] = {"sr": int(s.get("sample_rate", 0)), "ch": s.get("channels", 0), "codec": s["codec_name"]}
    return info


def find_episode(arg):
    arg = str(arg)
    hits = sorted(p for p in EPISODES.iterdir() if p.is_dir() and not p.name.startswith("_")
                  and (p.name == arg or p.name.startswith(arg.zfill(2) + "_") or p.name.lower().endswith("_" + arg.lower())))
    if not hits:
        raise SystemExit(f"no episode matching '{arg}' in {EPISODES}")
    if len(hits) > 1:
        raise SystemExit(f"ambiguous episode '{arg}': {[h.name for h in hits]}")
    return hits[0]


def norm_ranges(clip):
    """Accept ranges as [[s,e],...] or [{"from":s,"to":e},...] or {"start","end"}; store [[s,e],...]."""
    rs = clip.get("ranges")
    if not rs: return clip
    out = []
    for r in rs:
        if isinstance(r, dict):
            a = r.get("from", r.get("start", r.get("s"))); b = r.get("to", r.get("end", r.get("e")))
        else:
            a, b = r[0], r[1]
        if a is not None and b is not None: out.append([round(float(a), 2), round(float(b), 2)])
    clip["ranges"] = out
    return clip


def norm_quotes(q):
    """quotes.json slides -> {"id","frames":[{"photo","text","color"?,"focus"?,"trim"?}, ...]} whatever shape Claude used
    (frames as a count + beats/lines, photo at slide level, 'colour', 'speaker')."""
    slides = q.get("slides", q if isinstance(q, list) else [])
    for sl in slides:
        fr = sl.get("frames")
        if not isinstance(fr, list):
            beats = sl.get("beats") or sl.get("lines") or sl.get("quotes") or ([{"text": sl["text"]}] if sl.get("text") else [])
            fr = [dict(b) if isinstance(b, dict) else {"text": str(b)} for b in beats]
            sl["frames"] = fr
        for f in fr:
            if "colour" in f: f["color"] = f.pop("colour")
            if not f.get("photo") and sl.get("photo"): f["photo"] = sl["photo"]
            if not f.get("focus") and sl.get("focus"): f["focus"] = sl["focus"]
            if f.get("text") is None and f.get("quote"): f["text"] = f.pop("quote")
        if "colour" in sl: sl["color"] = sl.pop("colour")
        sl["id"] = str(sl.get("id", "")).zfill(2)
    if isinstance(q, dict): q["slides"] = slides
    return q


def norm_sheet(sheet):
    for c in sheet.get("clips", []): norm_ranges(c)
    return sheet


def ep_slug(ep):
    return ep.get("slug") or re.sub(r"[^A-Za-z0-9]", "", (ep.get("guest") or "Guest").split()[0])


def load_ep(epdir):
    f = epdir / "episode.json"
    if not f.exists():
        raise SystemExit(f"{f} missing — run `smys.py new` or copy from _TEMPLATE")
    ep = json.load(open(f)); ep["_dir"] = str(epdir); return ep


def save_ep(epdir, ep):
    json.dump({k: v for k, v in ep.items() if k != "_dir"}, open(epdir / "episode.json", "w"), indent=2)


def ts(sec):
    m, s = divmod(max(0.0, sec), 60)
    return f"{int(m):02d}:{s:05.2f}"


def ass_time(sec):
    sec = max(0.0, sec)
    h, rem = divmod(sec, 3600); m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def srt_time(sec):
    sec = max(0.0, sec)
    h, rem = divmod(sec, 3600); m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{int(s):02d},{int(round((s - int(s)) * 1000)):03d}"


def slugify(s):
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-")
    return s or "clip"


# ----------------------------------------------------------------------------- new
def cmd_new(a):
    num = str(a.number).zfill(2)
    name = f"{num}_{a.slug}"
    dst = EPISODES / name
    if dst.exists():
        raise SystemExit(f"{dst} already exists")
    shutil.copytree(EPISODES / "_TEMPLATE", dst, ignore=shutil.ignore_patterns("._*", ".DS_Store", ".keep"))
    ep = json.load(open(dst / "episode.json"))
    ep.update({"number": int(a.number), "slug": a.slug, "guest": a.guest or a.slug, "company": a.company or ""})
    save_ep(dst, ep)
    print(f"created {dst}\n  drop transcript -> in/transcript/   photos -> in/photos/   footage + lav wav -> in/footage/\n  then: smys.py intake {num}  (repeat until DONE)")


# ----------------------------------------------------------------------------- intake
def envelope(wav16, hz=100):
    import numpy as np
    data = np.fromfile(str(wav16), dtype=np.int16)  # raw s16le mono 16 kHz
    step = 16000 // hz
    n = len(data) // step
    env = np.abs(data[: n * step].astype(np.float32)).reshape(n, step).mean(axis=1)
    env = np.log1p(env)
    env -= env.mean()
    return env


def xcorr_offset(env_a, env_b, hz=100, max_shift_s=300):
    """Return seconds such that b_time = a_time + offset."""
    import numpy as np
    n = len(env_a) + len(env_b)
    fa = np.fft.rfft(env_a, n); fb = np.fft.rfft(env_b, n)
    cc = np.fft.irfft(fa * np.conj(fb), n)
    lags = np.concatenate([np.arange(0, len(env_a)), np.arange(-len(env_b) + 1, 0)])
    cc = np.concatenate([cc[: len(env_a)], cc[-(len(env_b) - 1):]]) if len(env_b) > 1 else cc[: len(env_a)]
    keep = np.abs(lags) <= max_shift_s * hz
    cc, lags = cc[keep], lags[keep]
    i = int(np.argmax(cc))
    peak = cc[i]
    cc2 = cc.copy(); lo, hi = max(0, i - hz), min(len(cc), i + hz); cc2[lo:hi] = -np.inf
    second = float(np.max(cc2)) if np.isfinite(cc2).any() else 0.0
    conf = float(peak / second) if second > 0 else float("inf")
    # positive lag => a leads b by lag: a[t] ~ b[t - lag] => b_time = a_time - lag
    return -lags[i] / hz, conf


def selected_files(epdir):
    """None = use everything; else the set of file names ticked in the app (in/select.json)."""
    f = epdir / "in" / "select.json"
    if not f.exists(): return None
    try:
        d = json.load(open(f)); return set(d.get("footage") or []) if d.get("footage") is not None else None
    except Exception:
        return None


def cam_role(stem, ep):
    """Camera role from the file name: *_Jules / *_Host -> 'jules', *_Guest / *_<GuestFirstName> -> 'guest', else None (a wide/alt cam)."""
    tail = stem.rsplit("_", 1)[-1].lower() if "_" in stem else ""
    first = re.sub(r"[^a-z0-9]", "", ((ep.get("guest") or "").split() or [""])[0].lower())
    if tail in ("jules", "host"): return "jules"
    if tail == "guest" or (first and tail == first): return "guest"
    return None


def analysed_cams(ep):
    """Cams that get proxies / Gemini framing: only the master when the singles are role cams (they are synced by audio and
    then only ever cropped toward a face), else every cam. steps.cmd_proxy / cmd_framing should iterate over this."""
    return [ep["master"]] if ep.get("role_cams") else list(ep.get("cams") or {})


def cmd_intake(a):
    import numpy as np
    epdir = find_episode(a.episode); ep = load_ep(epdir)
    work = epdir / "_work"; (work / "audio").mkdir(parents=True, exist_ok=True)
    log = open(work / "intake.log", "a"); log.write(f"\n==== intake {time.ctime()}\n")
    footage = epdir / "in" / "footage"
    vids = sorted(p for p in footage.iterdir() if p.suffix.lower() in VIDEO_EXT and not p.name.startswith("."))
    auds = sorted(p for p in footage.iterdir() if p.suffix.lower() in AUDIO_EXT and not p.name.startswith("."))
    sel = selected_files(epdir)                      # in/select.json from the app: only these files are used
    if sel is not None:
        vids = [p for p in vids if p.name in sel]; auds = [p for p in auds if p.name in sel]
        print(f"using selected files: {', '.join(p.name for p in vids + auds)}")
    if not vids:
        raise SystemExit(f"no footage in {footage}" + (" (nothing selected — tick a file in Footage)" if sel is not None else ""))

    # --- cams
    cams = ep.get("cams") or {}
    letters = "ABCDEFG"
    known = {v["file"] for v in cams.values()}
    for v in vids:
        rel = str(v.relative_to(epdir))
        if rel in known:
            continue
        role = cam_role(v.stem, ep)                                # a single on Jules / the guest never takes a pinned letter
        m = None if role else re.search(r"[_-]([A-G])$", v.stem.upper())   # name files C1095_A.MP4, C0039_B.MP4 to pin the letter
        L = m.group(1) if (m and m.group(1) not in cams) else next(l for l in letters if l not in cams)
        info = probe(v)
        W, H = info["video"]["w"], info["video"]["h"]
        cw = round(H * 9 / 16)
        cams[L] = {"file": rel, "duration": info["duration"], "w": W, "h": H, "fps": info["video"]["fps"],
                   "role": role or ("wide" if L == "A" else "alt"),
                   "crop_9x16": {"x": (W - cw) // 2, "w": cw}}
        print(f"cam {L}: {rel}  {W}x{H} @{info['video']['fps']:.3f}  {ts(info['duration'])}" + (f"  [{role}]" if role else ""))
    ep["cams"] = cams
    # role cams: {"jules": L, "guest": L} from the file names, recomputed every run so a renamed file is picked up
    roles = {}
    for L, c in cams.items():
        r = cam_role(Path(c["file"]).stem, ep) or (c.get("role") if c.get("role") in ("jules", "guest") else None)
        if r: c["role"] = r; roles.setdefault(r, L)
    if roles: ep["role_cams"] = roles; print(f"role cams: {roles}  (analysis runs on the master only)")
    else: ep.pop("role_cams", None)
    master = ep.get("master") or next((L for L, c in cams.items() if c.get("role") not in ("jules", "guest")), "A"); ep["master"] = master
    mdur = cams[master]["duration"]

    # --- audio sources: every cam + external recorders
    sources = {L: epdir / c["file"] for L, c in cams.items()}
    for i, w in enumerate(auds):
        sources[f"lav{i+1}" if len(auds) > 1 else "lav"] = w
    ep.setdefault("audio", {})
    ep["audio"]["sources"] = {k: str(p.relative_to(epdir)) for k, p in sources.items()}

    # --- 16k raw envelopes for sync + transcription
    raw = {}
    for k, p in sources.items():
        out = work / "audio" / f"{k}_16k.raw"
        if not out.exists():
            if out_of_time(60): resume(f"audio extraction pending for {k}")
            tmp = out.with_suffix(".part")
            sh(["ffmpeg", "-v", "error", "-y", "-i", str(p), "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", str(tmp)], log=log)
            tmp.rename(out); print(f"extracted audio: {k}")
        raw[k] = out
    envs = {k: envelope(p) for k, p in raw.items()}

    # --- sync every source to master
    sync = ep.get("sync") or {}
    for k in sources:
        if k == master:
            sync[k] = {"offset": 0.0, "conf": None}; continue
        if k in sync and sync[k].get("locked"):
            continue
        off, conf = xcorr_offset(envs[master], envs[k])
        sync[k] = {"offset": round(float(off), 3), "conf": round(conf, 2)}
        flag = "" if conf > 1.6 else "   <-- LOW CONFIDENCE, check"
        print(f"sync {k}: {k}_time = master_time + ({off:+.3f}s)   conf {conf:.2f}{flag}")
    ep["sync"] = sync

    # --- build master-aligned 48k audio (what every cut and the transcript use)
    pick = ep["audio"].get("use") or ("lav" if "lav" in sources else ("lav1" if "lav1" in sources else master))
    ep["audio"]["use"] = pick
    off = sync[pick]["offset"]
    mix = work / "audio" / "mix48.wav"
    bed_db = ep["audio"].get("bed_db", STYLE["audio"]["bed_db"])
    build_id = f"{pick}|{off}|{bed_db}|v2"
    if not mix.exists() or ep["audio"].get("_built_from") != build_id:
        if out_of_time(60): save_ep(epdir, ep); resume("master-aligned audio pending")
        src = sources[pick]; cam_src = sources[master]
        if pick == master:
            fc = f"[0:a]aresample=48000,pan=mono|c0=0.5*c0+0.5*c1,apad=whole_dur={mdur:.3f},atrim=0:{mdur:.3f}[m]"
            ins = ["-i", str(cam_src)]
        else:
            # lav (shifted into master time) + camera mic as a bed: ducked under the lav where the lav exists, full level elsewhere
            lav_dur = probe(src)["duration"]
            ws, we = max(0.0, -off), min(mdur, -off + lav_dur)
            shift = ["-ss", f"{off:.3f}"] if off >= 0 else []
            delay = "" if off >= 0 else f"adelay={int(round(-off*1000))}:all=1,"
            gain = 10 ** (bed_db / 20)
            fc = (f"[0:a]{delay}aresample=48000,pan=mono|c0=c0,apad=whole_dur={mdur:.3f},atrim=0:{mdur:.3f}[l];"
                  f"[1:a]aresample=48000,pan=mono|c0=0.5*c0+0.5*c1,volume=enable='between(t,{ws:.2f},{we:.2f})':volume={gain:.3f},"
                  f"apad=whole_dur={mdur:.3f},atrim=0:{mdur:.3f}[c];[l][c]amix=inputs=2:normalize=0:duration=first[m]")
            ins = [*shift, "-i", str(src), "-i", str(cam_src)]
            ep["audio"]["lav_window"] = [round(ws, 2), round(we, 2)]
        sh(["ffmpeg", "-v", "error", "-y", *ins, "-vn", "-filter_complex", fc, "-map", "[m]", "-c:a", "pcm_s16le", str(mix)], log=log)
        sh(["ffmpeg", "-v", "error", "-y", "-i", str(mix), "-ac", "1", "-ar", "16000", "-f", "s16le", str(work / "audio" / "mix_16k.raw")], log=log)
        ep["audio"]["_built_from"] = build_id
        shutil.rmtree(work / "audio" / "chunks", ignore_errors=True); (work / "words.json").unlink(missing_ok=True)
    print(f"audio: using '{pick}' aligned to master -> _work/audio/mix48.wav")
    save_ep(epdir, ep)

    # --- frames per cam for crop decisions
    for L, c in cams.items():
        out = work / f"frames_{L}.jpg"
        if out.exists():
            continue
        d = c["duration"]; pts = [d * f for f in (0.1, 0.3, 0.5, 0.7, 0.9)]
        ins, fc = [], []
        for i, t in enumerate(pts):
            ins += ["-ss", f"{t:.2f}", "-i", str(epdir / c["file"])]
            lab = f"{L}  {int(t//60)}m{int(t%60):02d}s"
            fc.append(f"[{i}:v]scale=640:-2,drawtext=text='{lab}':x=10:y=10:fontsize=28:fontcolor=white:box=1:boxcolor=black@0.6[f{i}]")
        fc.append("".join(f"[f{i}]" for i in range(len(pts))) + f"hstack={len(pts)}[o]")
        sh(["ffmpeg", "-v", "error", "-y", *ins, "-filter_complex", ";".join(fc), "-map", "[o]", "-frames:v", "1", str(out)], log=log)
    print("frames: _work/frames_<cam>.jpg  (set cams.<X>.crop_9x16.x in episode.json so the guest is centred)")

    # --- transcribe (word level) on master-aligned audio, in resumable chunks
    words_f = work / "words.json"
    if a.retranscribe and words_f.exists():
        words_f.unlink(); shutil.rmtree(work / "audio" / "chunks", ignore_errors=True)
    if not words_f.exists():
        transcribe_chunked(work, mdur, log, ep)
        print(f"words -> _work/words.json")
    tag_speakers(epdir, ep, log)
    write_plan_files(epdir, ep)
    (work / "intake.done").write_text(time.ctime())
    print("DONE intake. next: smys.py plan", epdir.name)


def tag_speakers(epdir, ep, log=None, force=False):
    """Who said each word: the guest wears the lav, so a word that is loud on the lav relative to the camera mic is the guest's;
    a word that is faint on the lav but present on the camera mic is the host's. Writes `who` into _work/words.json."""
    import numpy as np
    work = epdir / "_work"; wf = work / "words.json"
    if not wf.exists(): return 0
    words = json.load(open(wf))
    if words and "who" in words[0] and not force: return sum(w.get("who") == "host" for w in words)
    pick = ep.get("audio", {}).get("use", "lav"); master = ep["master"]
    lav_raw, cam_raw = work / "audio" / f"{pick}_16k.raw", work / "audio" / f"{master}_16k.raw"
    if pick == master or not lav_raw.exists() or not cam_raw.exists():
        for w in words: w["who"] = "guest"
        json.dump(words, open(wf, "w")); return 0
    off = ep["sync"][pick]["offset"]                          # lav_time = master_time + off
    def env(path):
        d = np.fromfile(str(path), dtype=np.int16).astype(np.float32); step = 160
        n = len(d) // step; return np.abs(d[: n * step]).reshape(n, step).mean(axis=1) + 1.0   # 100 Hz
    el, ec = env(lav_raw), env(cam_raw)
    ratios = []
    for w in words:
        a, b = int((w["s"] + off) * 100), int((w["e"] + off) * 100) + 1
        ca, cb = int(w["s"] * 100), int(w["e"] * 100) + 1
        if a < 0 or b > len(el) or cb > len(ec):
            ratios.append(None); continue
        ratios.append(float(20 * np.log10(el[a:b].mean() / ec[ca:cb].mean())))
    vals = np.array([r for r in ratios if r is not None])
    if len(vals) < 20:
        for w in words: w["who"] = "guest"
        json.dump(words, open(wf, "w")); return 0
    base = float(np.percentile(vals, 70))                     # the guest's typical lav-over-cam margin
    thr = base - STYLE.get("speakers", {}).get("host_db_below_guest", 9.0)
    who = ["guest" if (r is None or r >= thr) else "host" for r in ratios]
    # smooth: a run of 1 word flips to its neighbours; runs of 2 need both neighbours to disagree
    for _ in range(2):
        for i in range(1, len(who) - 1):
            if who[i] != who[i - 1] and who[i] != who[i + 1] and who[i - 1] == who[i + 1]:
                who[i] = who[i - 1]
    for w, h in zip(words, who): w["who"] = h
    json.dump(words, open(wf, "w"))
    n_host = who.count("host")
    msg = f"speakers: {n_host} host words / {len(words)} (threshold {thr:.1f} dB below guest baseline {base:.1f} dB)"
    print(msg)
    if log: log.write(msg + "\n")
    return n_host


def chunk_bounds(raw_path, total, chunk_s=240, search_s=6):
    """Split points at the quietest moment near each chunk boundary."""
    import numpy as np
    data = np.fromfile(str(raw_path), dtype=np.int16)
    sr = 16000; step = sr // 10  # 100 ms windows
    n = len(data) // step
    env = np.abs(data[: n * step].astype(np.float32)).reshape(n, step).mean(axis=1)
    bounds = [0.0]; t = chunk_s
    while t < total - 30:
        lo, hi = int((t - search_s) * 10), int((t + search_s) * 10)
        i = lo + int(np.argmin(env[lo:hi])) if hi <= len(env) else int(t * 10)
        bounds.append(i / 10.0); t = bounds[-1] + chunk_s
    bounds.append(total)
    return bounds


HF_REPOS = {"distil-large-v3": "Systran/faster-distil-whisper-large-v3", "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
            "small": "Systran/faster-whisper-small", "medium": "Systran/faster-whisper-medium", "small.en": "Systran/faster-whisper-small.en"}


def model_dir(name):
    return TK / ".cache" / "models" / name.replace("/", "_")


def cmd_model(a):
    """Resumable download of a CTranslate2 whisper model into _toolkit/.cache/models/<name>/ (curl -C -)."""
    name = a.name or STYLE["transcribe"]["model"]
    repo = HF_REPOS.get(name, name)
    d = model_dir(name); d.mkdir(parents=True, exist_ok=True)
    info = json.loads(sh(["curl", "-sL", "--max-time", "30", f"https://huggingface.co/api/models/{repo}"], capture=True))
    files = [s["rfilename"] for s in info.get("siblings", []) if not s["rfilename"].startswith(".")]
    for f in files:
        dst = d / f
        if (d / f".{f}.ok").exists():
            continue
        if out_of_time(30): resume(f"model download: {f} and later still pending")
        print("fetching", f)
        rc = sh(["curl", "-sL", "-C", "-", "--retry", "3", "--max-time", str(int(BUDGET - (time.time() - T0) - 5)), "-o", str(dst),
                 f"https://huggingface.co/{repo}/resolve/main/{f}"], check=False)
        if rc != 0:
            resume(f"model download: {f} partial ({dst.stat().st_size if dst.exists() else 0} bytes so far)")
        (d / f".{f}.ok").write_text("ok")
    print(f"DONE model {name} -> {d}")


def load_model(WhisperModel, tcfg):
    for name in [tcfg["model"], tcfg.get("fallback_model")]:
        if not name:
            continue
        local = model_dir(name)
        try:
            src = str(local) if (local / "model.bin").exists() and (local / "config.json").exists() else name
            m = WhisperModel(src, device="cpu", compute_type=tcfg["compute_type"], download_root=str(TK / ".cache" / "models"), cpu_threads=4)
            print(f"model: {name}" + (" (local)" if src != name else "")); return m
        except Exception as e:  # noqa
            print(f"model {name} unavailable: {str(e).splitlines()[0][:120]}")
    raise SystemExit("no speech model available. The model downloads from huggingface.co — allow huggingface.co, cdn-lfs.hf.co and "
                     "cas-bridge.xethub.hf.co in claude.ai Settings > Capabilities, or place a CTranslate2 whisper model folder under _toolkit/.cache/models/")


def transcribe_chunked(work, total, log, ep=None):
    os.environ.setdefault("HF_HOME", str(TK / ".cache"))
    tcfg = STYLE["transcribe"]
    vocab = list(tcfg.get("vocab", [])) + list((ep or {}).get("vocab", [])) + [v for v in [(ep or {}).get("guest"), (ep or {}).get("company")] if v]
    prompt = (tcfg.get("prompt", "") + " " + ", ".join(dict.fromkeys(vocab)) + ".").strip()
    cdir = work / "audio" / "chunks"; cdir.mkdir(exist_ok=True)
    raw = work / "audio" / "mix_16k.raw"
    bf = cdir / "bounds.json"
    if not bf.exists():
        json.dump(chunk_bounds(raw, total), open(bf, "w"))
    bounds = json.load(open(bf))
    pending = [i for i in range(len(bounds) - 1) if not (cdir / f"{i:03d}.json").exists()]
    if pending:
        from faster_whisper import WhisperModel
        model = None
        for i in pending:
            if out_of_time(45):
                resume(f"transcription {len(bounds)-1-len([j for j in range(len(bounds)-1) if (cdir/f'{j:03d}.json').exists()])} chunks left")
            if model is None:
                model = load_model(WhisperModel, tcfg)
            s, e = bounds[i], bounds[i + 1]
            wav = cdir / f"{i:03d}.wav"
            sh(["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ar", "16000", "-ac", "1", "-i", str(raw), "-ss", f"{s:.2f}", "-to", f"{e:.2f}", str(wav)], log=log)
            # decode the wav ourselves (16 kHz mono s16) so faster-whisper never touches PyAV — their versions drift
            import numpy as _np, wave as _wave
            with _wave.open(str(wav), "rb") as _w:
                audio = _np.frombuffer(_w.readframes(_w.getnframes()), dtype=_np.int16).astype(_np.float32) / 32768.0
            segs, _ = model.transcribe(audio, word_timestamps=True, beam_size=tcfg["beam_size"], language=tcfg["language"],
                                       initial_prompt=prompt, condition_on_previous_text=False,
                                       vad_filter=True, vad_parameters={"min_silence_duration_ms": 300})
            words = [{"w": w.word.strip(), "s": round(s + w.start, 3), "e": round(s + w.end, 3), "p": round(w.probability, 2)}
                     for sg in segs for w in (sg.words or [])]
            json.dump(words, open(cdir / f"{i:03d}.json", "w")); wav.unlink(missing_ok=True)
            print(f"transcribed chunk {i+1}/{len(bounds)-1}  [{ts(s)}–{ts(e)}]  {len(words)} words")
    words = []
    for i in range(len(bounds) - 1):
        words += json.load(open(cdir / f"{i:03d}.json"))
    json.dump(words, open(work / "words.json", "w"))


def write_plan_files(epdir, ep):
    work = epdir / "_work"
    words = json.load(open(work / "words.json"))
    # timed transcript: new line on pause > 0.7s or sentence end, ~ every 12 words
    lines, cur, start = [], [], None
    for i, w in enumerate(words):
        if start is None:
            start = w["s"]
        cur.append(w["w"])
        nxt = words[i + 1] if i + 1 < len(words) else None
        gap = (nxt["s"] - w["e"]) if nxt else 9
        if gap > 0.7 or (w["w"].endswith((".", "?", "!")) and len(cur) >= 6) or len(cur) >= 16:
            lines.append(f"[{ts(start)}] {' '.join(cur)}"); cur, start = [], None
    if cur:
        lines.append(f"[{ts(start)}] {' '.join(cur)}")
    (work / "transcript_timed.txt").write_text("\n".join(lines) + "\n")
    # markers
    text = " ".join(w["w"].lower() for w in words)
    pats = {"featurebug": r"feature or (a )?bug", "skillissue": r"skill issue", "hottake": r"hot take", "rapidfire": r"rapid[- ]?fire", "stack": r"show me your stack"}
    marks = []
    joined, idx = [], []
    pos = 0
    for w in words:
        joined.append(w["w"].lower()); idx.append((pos, w["s"])); pos += len(w["w"]) + 1
    full = " ".join(joined)
    for name, pat in pats.items():
        for m in re.finditer(pat, full):
            t = next(t for p, t in reversed(idx) if p <= m.start())
            marks.append((t, name, full[max(0, m.start() - 40): m.end() + 60].replace("\n", " ")))
    marks.sort()
    (work / "markers.txt").write_text("\n".join(f"[{ts(t)}] {n:11s} …{ctx}…" for t, n, ctx in marks) + "\n")


def cmd_plan(a):
    epdir = find_episode(a.episode); ep = load_ep(epdir)
    work = epdir / "_work"
    if not (work / "words.json").exists():
        raise SystemExit("no transcription yet — run intake")
    write_plan_files(epdir, ep)
    print(f"# {epdir.name}  master cam {ep['master']}  ({ts(ep['cams'][ep['master']]['duration'])})")
    print("# sync:", {k: v["offset"] for k, v in ep["sync"].items()})
    print("\n## markers\n" + (work / "markers.txt").read_text())
    print("## timed transcript (master seconds)\n" + (work / "transcript_timed.txt").read_text())


# ----------------------------------------------------------------------------- locate
def locate_phrase(words, phrase, n_best=3):
    """Fuzzy-find where a phrase is spoken. Returns [(score, start, end, matched_text)] best first."""
    import difflib
    toks = [clean(w) for w in phrase.split() if clean(w)]
    L = len(toks)
    if not L:
        return []
    ws = [(clean(w["w"]), w) for w in words]
    ws = [(c, w) for c, w in ws if c]
    hits = []
    for i in range(0, len(ws) - L + 1):
        win = [c for c, _ in ws[i:i + L]]
        r = difflib.SequenceMatcher(None, " ".join(toks), " ".join(win)).ratio()
        if r > 0.55:
            hits.append((r, ws[i][1]["s"], ws[i + L - 1][1]["e"], " ".join(w["w"] for _, w in ws[i:i + L])))
    hits.sort(key=lambda h: -h[0])
    out = []
    for h in hits:                       # de-duplicate overlapping windows
        if all(abs(h[1] - o[1]) > 2.0 for o in out):
            out.append(h)
        if len(out) >= n_best:
            break
    return out


def cmd_locate(a):
    """smys.py locate NN "quote…" ["second quote…" …]  -> master-cam times for each (use as range start/end)."""
    epdir = find_episode(a.episode)
    words = json.load(open(epdir / "_work" / "words.json"))
    for q in a.phrases:
        hits = locate_phrase(words, q)
        print(f"\n\"{q}\"")
        if not hits:
            print("   no match"); continue
        for r, s, e, txt in hits:
            print(f"   {r:.2f}  [{ts(s)} – {ts(e)}]  {s:.2f}–{e:.2f}   \"{txt}\"")


# ----------------------------------------------------------------------------- styles
def deep_merge(base, over):
    out = json.loads(json.dumps(base))
    for k, v in (over or {}).items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


LOOK_DEFAULT = {"exposure": 0.0, "contrast": 1.0, "saturation": 1.0, "temperature": 0.0, "tint": 0.0}


def lut_files(epdir=None):
    """LUTs the episode can use: _toolkit/luts/*.cube (shared) and episodes/<ep>/in/look/*.cube (per episode)."""
    out = {}
    for d in ([TK / "luts"] + ([Path(epdir) / "in" / "look"] if epdir else [])):
        if d.is_dir():
            for f in sorted(d.glob("*.cube")):
                if not f.name.startswith("."): out[f.name] = f
    return out


def look_filter(look, epdir=None):
    """episode.look (LUT + sliders) -> one ffmpeg filter string, or None when everything is at neutral.
    lut = a .cube file name (applied first); exposure ±1 (stops-ish), contrast 0.5-1.5, saturation 0-2, temperature ±1 (cool..warm), tint ±1."""
    if not look: return None
    L = {**LOOK_DEFAULT, **{k: float(v) for k, v in look.items() if k in LOOK_DEFAULT}}
    parts = []
    lut = look.get("lut")
    if lut:
        f = lut_files(epdir).get(lut)
        if f: parts.append("lut3d=file='" + str(f).replace("\\", "/").replace(":", "\\:").replace("'", "\\'") + "'")
        else: print(f"  (look: LUT {lut} not found — skipped)")
    if all(abs(L[k] - LOOK_DEFAULT[k]) < 1e-3 for k in LOOK_DEFAULT): return ",".join(parts) or None
    if abs(L["exposure"]) > 1e-3 or abs(L["contrast"] - 1) > 1e-3 or abs(L["saturation"] - 1) > 1e-3:
        parts.append(f"eq=brightness={L['exposure'] * 0.12:.4f}:contrast={L['contrast']:.3f}:saturation={L['saturation']:.3f}")
    if abs(L["temperature"]) > 1e-3 or abs(L["tint"]) > 1e-3:
        t, g = L["temperature"] * 0.25, L["tint"] * 0.2            # warm = red up / blue down across shadows+mids+highs; tint = green vs magenta
        parts.append(f"colorbalance=rs={t:.3f}:rm={t:.3f}:rh={t * 0.6:.3f}:bs={-t:.3f}:bm={-t:.3f}:bh={-t * 0.6:.3f}:gs={-g:.3f}:gm={-g:.3f}:gh={-g * 0.6:.3f}")
    return ",".join(parts) or None


def effective_style(ep=None, clip=None):
    """brand (styles/smys.json) -> preset (clip.preset or episode.preset) -> episode.style -> clip.style.
    episode.look (the Look sliders in the app) becomes edit.grade unless a style sets grade explicitly."""
    st = json.loads(json.dumps(STYLE))
    lf = look_filter((ep or {}).get("look"), (ep or {}).get("_dir"))
    if lf and not ((ep or {}).get("style") or {}).get("edit", {}).get("grade"):
        st["edit"]["grade"] = lf
    preset = (clip or {}).get("preset") or (ep or {}).get("preset")
    if preset:
        if preset not in STYLE.get("presets", {}):
            raise SystemExit(f"unknown preset '{preset}' (have: {list(STYLE.get('presets', {}))})")
        st = deep_merge(st, STYLE["presets"][preset])
    st = deep_merge(st, (ep or {}).get("style"))
    st = deep_merge(st, (clip or {}).get("style"))
    st.pop("presets", None)
    return st


# ----------------------------------------------------------------------------- cut
def clean(w):
    return re.sub(r"[^a-z']", "", w.lower())


def dedupe_takes(ws, max_gap=2.5):
    """Drop the first copy when a run of words is immediately repeated: stutters ("I think I think", "like a like a")
    and restarted lines ("it's able to-- it's able to find"). Keeps the second (usually cleaner) take."""
    out = list(ws); i = 0
    while i < len(out):
        hit = None
        for k in range(min(8, (len(out) - i) // 2), 1, -1):          # longest repeat first, >= 2 words
            a = [clean(w["w"]) for w in out[i:i + k]]
            if not all(a):
                continue
            # the repeat may start right after, or after up to 2 stray words (a false start)
            for off in (k, k + 1, k + 2):
                b = [clean(w["w"]) for w in out[i + off:i + off + k]]
                if a == b and (out[i + off]["s"] - out[i]["s"]) <= max_gap + k * 0.5:
                    hit = off; break
            if hit:
                break
        if hit:
            del out[i:i + hit]            # remove first take (and any stray words before the restart)
        else:
            i += 1
    return out


def build_segments(words, ranges, tighten, drop, gap_max, pad_b, pad_a, min_seg, dedupe=False):
    """Return list of (s, e, words_in_segment) in master time."""
    segs = []
    for r0, r1 in ranges:
        ws = [w for w in words if w["e"] > r0 and w["s"] < r1]
        if not tighten:
            segs.append([r0, r1, ws]); continue
        ws = [w for w in ws if clean(w["w"]) not in drop]
        if dedupe:
            ws = dedupe_takes(ws)
        if not ws:
            continue
        cur = [ws[0]]
        for prev, w in zip(ws, ws[1:]):
            if w["s"] - prev["e"] > gap_max:
                segs.append([max(r0, cur[0]["s"] - pad_b), min(r1, cur[-1]["e"] + pad_a), cur]); cur = [w]
            else:
                cur.append(w)
        segs.append([max(r0, cur[0]["s"] - pad_b), min(r1, cur[-1]["e"] + pad_a), cur])
    # merge very short segments into the previous one when they are adjacent (< gap_max*2 apart)
    out = []
    for s in segs:
        if out and (s[1] - s[0]) < min_seg and (s[0] - out[-1][1]) < gap_max * 3:
            out[-1][1] = s[1]; out[-1][2] += s[2]
        else:
            out.append(s)
    # snap to whole frames
    for s in out:
        n = max(1, int(round((s[1] - s[0]) * FPS)))
        s.append(n); s[1] = s[0] + n / FPS
    return out  # [s, e, words, nframes]


DANGLING = {"the", "a", "an", "to", "of", "in", "for", "with", "my", "your", "their", "is", "are", "was", "i", "they", "we", "you", "it", "he", "she",
            "and", "or", "but", "like", "very", "really", "just", "that", "this", "so", "because", "if", "when", "how", "what"}


def caption_text(words, cfg):
    txt = " ".join(w["w"] for w in words)
    txt = re.sub(r"\bi\b", "I", txt)                       # whisper sometimes emits a lowercase i
    txt = re.sub(r"\bi(['’](m|ve|ll|d))\b", r"I\1", txt)
    if cfg.get("strip_end_punct"):
        txt = re.sub(r"[.,;:]+$", "", txt)
    case = cfg.get("case", "as-is")
    if case == "lower-first" and txt and not re.match(r"^I(['’]|\b)", txt):
        txt = txt[0].lower() + txt[1:]
    elif case == "lower":
        txt = re.sub(r"\b(?!I\b|I['’])\w", lambda m: m.group(0).lower(), txt)
    elif case == "upper":
        txt = txt.upper()
    return txt


def caption_chunks(seg_words_clip, cfg):
    """seg_words_clip: words with clip-time s/e. Returns [[start, end, text]].
    mode 'words': 2-3 word pops.  mode 'phrase': sentence-length groups that break on pauses/punctuation (Twitter style)."""
    phrase = cfg.get("mode", "words") == "phrase"
    max_words = 10**6 if phrase else cfg["max_words"]
    max_chars = cfg["max_chars"]
    chunks = []
    words = list(seg_words_clip)

    def emit(ws):
        if ws:
            chunks.append([ws[0]["s"], ws[-1]["e"], caption_text(ws, cfg), ws[0].get("who", "guest")])

    def length(ws):
        return sum(len(w["w"]) for w in ws) + len(ws) - 1

    cur = []
    i = 0
    while i < len(words):
        w = words[i]
        if cur:
            prev = cur[-1]
            gap = max(w["s"] - prev["e"], w.get("og", 0.0))   # a real pause in the source breaks a caption even if the edit cut it
            hard = (len(cur) >= max_words or gap > cfg["break_gap"] or prev["w"].endswith((".", "?", "!"))
                    or w.get("who", "guest") != prev.get("who", "guest"))        # never mix speakers in one caption
            if hard:
                carry = []
                if phrase and gap <= 1.2 and len(cur) > 2 and clean(prev["w"]) in DANGLING and not prev["w"].endswith((".", "?", "!")):
                    carry = [cur.pop()]          # don't strand "they" / "the" / "and" at the end of a caption
                emit(cur); cur = carry
            elif length(cur) + 1 + len(w["w"]) > max_chars:
                if not phrase:
                    emit(cur); cur = []
                else:
                    # back up to the best natural break inside cur: biggest pause / punctuation, not too early
                    lo = max(1, int(len(cur) * 0.45))
                    best, score = len(cur), -1.0
                    for k in range(lo, len(cur)):
                        g = cur[k]["s"] - cur[k - 1]["e"]
                        sc = g + (0.35 if cur[k - 1]["w"].endswith((",", ";", ":", "—")) else 0) + (0.2 if clean(cur[k]["w"]) in ("and", "but", "so", "because", "like", "which", "that") else 0) \
                             - (1.0 if clean(cur[k - 1]["w"]) in DANGLING else 0)
                        if sc >= score:
                            best, score = k, sc
                    emit(cur[:best]); cur = cur[best:]
        cur.append(w); i += 1
    emit(cur)
    # hold each chunk until the next starts (bounded) so text never flickers off between words
    hold = cfg.get("hold", 0.35)
    for a, b in zip(chunks, chunks[1:]):
        a[1] = max(a[1], min(b[0], a[1] + hold))
        if b[0] - a[1] < 0.05:
            a[1] = b[0]
    for c in chunks:
        c[1] = max(c[1], c[0] + cfg["min_show"])
    return chunks


def ass_doc(st, fmt, chunks, overlays, header, clip_dur, kind):
    cap = st["captions"]; ov = st["overlays"]; fr = st["frame"][fmt]
    c, h, t, v = cap[fmt], ov["header"][fmt], ov["topic"][fmt], ov["verdict"][fmt]
    font = st["font"]; cfont = cap.get("font", font)
    bold = -1 if cap.get("bold", True) else 0
    shadow = cap.get("shadow", 0); back = cap.get("shadow_color", cap["outline_color"])
    wrap = cap.get("wrap_style", 0)
    L = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {fr['w']}", f"PlayResY: {fr['h']}", f"WrapStyle: {wrap}", "ScaledBorderAndShadow: yes", "",
         "[V4+ Styles]",
         "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
         f"Style: Cap,{cfont},{c['size']},{cap['color']},{cap['color']},{cap['outline_color']},{back},{bold},0,0,0,100,100,{cap.get('spacing', 0)},0,1,{c['outline']},{shadow},2,{cap.get('margin_h', 80)},{cap.get('margin_h', 80)},{c['margin_v']},1",
         f"Style: Host,{cfont},{int(c['size'] * cap.get('host_scale', 0.92))},{cap.get('host_color', '&H000AD6FF')},{cap.get('host_color', '&H000AD6FF')},{cap['outline_color']},{back},{bold},{-1 if cap.get('host_italic') else 0},0,0,100,100,{cap.get('spacing', 0)},0,1,{c['outline']},{shadow},2,{cap.get('margin_h', 80)},{cap.get('margin_h', 80)},{c['margin_v']},1",
         f"Style: Head,{font},{h['size']},{ov['header']['fill']},{ov['header']['fill']},{ov['header']['box']},{ov['header']['box']},-1,0,0,0,100,100,1,0,3,{ov['header']['outline']},0,8,80,80,{h['margin_v']},1",
         f"Style: Topic,{font},{t['size']},{ov['topic']['fill']},{ov['topic']['fill']},{ov['topic']['box']},{ov['topic']['box']},-1,0,0,0,100,100,1,0,3,{ov['topic']['outline']},0,8,80,80,{t['margin_v']},1",
         f"Style: Verdict,{font},{v['size']},{ov['verdict']['fill']},{ov['verdict']['fill']},&H00000000,&H00000000,-1,0,0,0,100,100,1,0,3,{ov['verdict']['outline']},0,8,80,80,{v['margin_v']},1",
         "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    if header:
        L.append(f"Dialogue: 1,{ass_time(0)},{ass_time(clip_dur)},Head,,0,0,0,,{header}")
    colors = ov["verdict_colors"]
    for o in overlays:
        if o.get("topic"):
            L.append(f"Dialogue: 1,{ass_time(o['from'])},{ass_time(o['to'])},Topic,,0,0,0,,{{\\fscx80\\fscy80\\t(0,90,\\fscx100\\fscy100)}}{o['topic'].upper()}")
        if o.get("verdict"):
            col = o.get("color") or colors.get(o["verdict"].upper(), colors["_default"])
            vf = o.get("verdict_from", o["from"])
            L.append(f"Dialogue: 2,{ass_time(vf)},{ass_time(o['to'])},Verdict,,0,0,0,,{{\\3c{col}\\4c{col}\\fscx140\\fscy140\\t(0,110,\\fscx100\\fscy100)}}{o['verdict'].upper()}")
    tag = ""
    if cap.get("blur"): tag += f"\\blur{cap['blur']}"
    if cap.get("pop_in"): tag += "\\fscx108\\fscy108\\t(0,70,\\fscx100\\fscy100)"
    if cap.get("fade_ms"): tag += f"\\fad({cap['fade_ms']},{cap['fade_ms']})"
    tag = "{" + tag + "}" if tag else ""
    for ch in chunks:
        s, e, txt = ch[0], ch[1], ch[2]; who = ch[3] if len(ch) > 3 else "guest"
        L.append(f"Dialogue: 0,{ass_time(s)},{ass_time(e)},{'Host' if who == 'host' else 'Cap'},,0,0,0,,{tag}{txt}")
    return "\n".join(L) + "\n"


def srt_doc(chunks):
    return "".join(f"{i}\n{srt_time(ch[0])} --> {srt_time(ch[1])}\n{('[Jules] ' if len(ch) > 3 and ch[3] == 'host' else '') + ch[2]}\n\n" for i, ch in enumerate(chunks, 1))


_SHOTS = {}
def shots_for(ep_dir, cam):
    """_work/shots_<cam>.json (per-shot framing of an edited source) or None."""
    key = (str(ep_dir), cam)
    if key not in _SHOTS:
        f = Path(ep_dir) / "_work" / f"shots_{cam}.json"
        d = json.load(open(f)) if f.exists() else None
        _SHOTS[key] = d["shots"] if d and d.get("edited") and d.get("shots") else None
    return _SHOTS[key]


def shot_at(shots, t):
    if not shots: return None
    for sh_ in shots:
        if sh_["start"] - 0.05 <= t < sh_["end"] + 0.05: return sh_
    return shots[-1] if shots else None


_TURNS = {}
def speaker_at(epdir, t):
    """'host' | 'guest' | None: who is talking at master time t, from _work/turns.json (Gemini speaker turns; cached per episode)."""
    key = str(epdir)
    if key not in _TURNS:
        f = Path(epdir) / "_work" / "turns.json"
        try: _TURNS[key] = (json.load(open(f)).get("turns") or []) if f.exists() else []
        except Exception: _TURNS[key] = []                                  # a half-written file must not kill a render
    turns = _TURNS[key]; min_turn = STYLE.get("edit", {}).get("turn_min", 1.0)
    for i, tr in enumerate(turns):
        if tr["start"] - 0.05 <= t < tr["end"] + 0.05:
            if tr["end"] - tr["start"] >= min_turn: return tr.get("who")
            for pv in reversed(turns[:i]):                                   # a quick "yeah" / "right" doesn't cut away: stay on who was talking
                if pv["end"] - pv["start"] >= min_turn: return pv.get("who")
            return tr.get("who")
    return None


def speaker_follow(ep):
    """True when the episode's master is a two-shot with known host/guest positions (the crop follows the speaker)."""
    cr = ep.get("cams", {}).get(ep.get("master"), {}).get("crop_9x16", {})
    return cr.get("_host_x") is not None and cr.get("_guest_x") is not None


def norm_speaker(v):
    """clip.speaker -> [{"from","to","who"}]; a bare "guest"/"host"/"jules" means the whole clip."""
    who = lambda x: "host" if str(x).lower() in ("host", "jules") else "guest"
    if isinstance(v, str): return [{"from": -1e9, "to": 1e9, "who": who(v)}]
    out = []
    for r in (v or []):
        if isinstance(r, dict) and r.get("who"): out.append({"from": float(r.get("from", -1e9)), "to": float(r.get("to", 1e9)), "who": who(r["who"])})
    return out


def speaker_override(ep, t):
    for r in ep.get("_speaker_override") or []:
        if r["from"] - 0.05 <= t <= r["to"] + 0.05: return r["who"]
    return None


def shot_filters(st, ep, cam, shot, fmt, t=None, ep_dir=None, kind="interview"):
    """ffmpeg -vf for one segment: crop/scale from a cam for a format and shot (wide|zoom).
    t = master time of the segment: on an edited source the crop follows the shot at t (face position from Gemini); otherwise the
    crop follows the speaker at t (turns.json): host -> _host_x, guest -> _guest_x. Feature/Bug always stays on the guest.
    A clip-level crop override (crop_9x16._by == 'clip') wins over both."""
    c = ep["cams"][cam]; W, H = c["w"], c["h"]; fr = st["frame"][fmt]; ed = st["edit"]
    z = ed["zoom_factor"]; base = ed.get("base_zoom", 1.0)                 # fraction of source height: base (resting) shot and punch-in
    face_at = ed.get("face_y", 0.40)                                        # where the face sits down the frame (0 = top)
    cr = c["crop_9x16"]; cw = cr["w"]; cx = cr["x"]
    fx = fy = None; who = None; tracked = False
    sh_ = shot_at(shots_for(ep_dir, cam), t) if (ep_dir is not None and t is not None) else None
    if sh_:
        fx = sh_["guest_x"] if sh_["kind"] != "host" or sh_.get("host_x") is None else sh_["host_x"]
        fy = sh_.get("guest_y")
        if sh_["kind"] in ("screen", "other"): fx = 0.5
        if sh_["kind"] in ("screen", "two_shot"): shot = "wide"; base = 1.0   # never punch into a screen or a two-shot
    elif not ep.get("_clip_crop") and t is not None:
        who = speaker_override(ep, t) or ("guest" if kind in ("featurebug", "skillissue") else (speaker_at(ep_dir, t) if ep_dir is not None else None))
        fx = cr.get("_host_x") if who == "host" else (cr.get("_guest_x") if who else None)
        fy = cr.get("_host_y") if who == "host" else (cr.get("_guest_y") if who else None)
        if fx is None and who == "host": fx, fy = cr.get("_guest_x"), cr.get("_guest_y"); who = "guest"   # no host position known: stay on the guest
        if who and fx is not None and ed.get("face_track", True) and ep_dir is not None:
            try:                                                            # where the face actually is in this segment (OpenCV), else the prior
                import faces as _F
                pos = _F.stable(ep_dir, cam, who, _F.face_median(ep_dir, ep, cam, who, [t + 0.3, t + 1.0, t + 1.7]), ed.get("face_hold", 0.06), shot=shot)
                if pos: fx, fy = pos; tracked = True
            except Exception as e: shot_filters.err = repr(e)
    shot_filters.last = {"t": t, "who": who, "fx": fx, "fy": fy, "tracked": tracked, "fallback": fx is None}
    if fx is None: fx = (cx + cw / 2) / W                                   # no speaker info: the episode's fixed column
    if fy is None: fy = cr.get("_guest_y") or 0.44
    fx, fy = float(fx), float(fy)

    def face_crop(frac, ratio):
        """crop of frac*H tall at the given w:h ratio, face at face_at down the frame, clamped to the source."""
        ch = int(round(H * frac)); cwid = int(round(ch * ratio))
        if cwid > W: cwid = W; ch = int(round(W / ratio))
        x = int(round(fx * W - cwid / 2)); y = int(round(fy * H - ch * face_at))
        x = max(0, min(W - cwid, x)); y = max(0, min(H - ch, y))
        return f"crop={cwid}:{ch}:{x}:{y}"

    if fmt == "9x16":
        crop = face_crop(z if shot == "zoom" else base, 9 / 16)
    else:
        crop = face_crop(z, 16 / 9) if shot == "zoom" else None
    parts = ([crop] if crop else []) + [f"scale={fr['w']}:{fr['h']}:flags=lanczos", "format=yuv420p", "setsar=1"] + ([ed["grade"]] if ed.get("grade") else [])
    return ",".join(parts)


shot_filters.err = ""; shot_filters.last = {}


def pace_segments(segs, ed):
    """Split any segment longer than shot_max at a word boundary near shot_target so a framing change can land inside it.
    The two halves stay contiguous in the source, so the only visible change is the punch-in."""
    tgt, mx, mn = ed.get("shot_target", 3.0), ed.get("shot_max", 5.0), ed.get("shot_min", 2.0)
    out = []
    for s, e, ws, n in segs:
        cur = [s, e, list(ws), n]
        while (cur[1] - cur[0]) > mx and len(cur[2]) > 2:
            s0 = cur[0]
            cands = []
            for a, b in zip(cur[2], cur[2][1:]):
                t = a["e"]
                if mn <= t - s0 <= mx:
                    bonus = min(b["s"] - a["e"], 0.6) * 2 + (0.6 if a["w"].endswith((".", "?", "!", ",")) else 0)
                    cands.append((abs(t - s0 - tgt) - bonus, t, a))
            if not cands:
                break
            _, t, a = min(cands, key=lambda c: (c[0], c[1]))
            n1 = max(1, int(round((t - s0) * FPS)))
            if n1 >= cur[3]:
                break
            e1 = s0 + n1 / FPS
            i = cur[2].index(a) + 1
            out.append([s0, e1, cur[2][:i], n1])
            cur = [e1, cur[1], cur[2][i:], cur[3] - n1]
        out.append(cur)
    return out


def plan_shots(st, ep, clip, segs):
    """One (cam, shot) per segment. 'alternate' paces framing changes to speech: hold ~shot_target s, switch only on a
    boundary (phrase end / real pause) once shot_min has elapsed, always by shot_max."""
    ed = st["edit"]; nseg = len(segs)
    mode = clip.get("cuts") or ed["default_cuts"]
    master = ep["master"]
    alt_cams = [k for k in ep["cams"] if k != master]
    cycles = {"alternate": [(master, "wide"), (master, "zoom")],
              "cams": [(master, "wide"), (alt_cams[0], "wide")] if alt_cams else [(master, "wide")],
              "cams-zoom": [(master, "wide"), (alt_cams[0], "wide"), (master, "zoom"), (alt_cams[0], "zoom")] if alt_cams else [(master, "wide"), (master, "zoom")],
              "wide": [(master, "wide")], "zoom": [(master, "zoom")]}
    cyc = cycles.get(mode, cycles["alternate"])
    if clip.get("shots"):
        cyc = [tuple(s.split(":")) for s in clip["shots"]]
    if len(cyc) == 1:
        return [cyc[0]] * nseg
    if ed.get("shot_pacing", "speech") == "every-cut":
        return [cyc[i % len(cyc)] for i in range(nseg)]
    tgt, mn = ed.get("shot_target", 3.0), ed.get("shot_min", 2.0)
    beats = clip.get("_beats")
    if beats and mode in ("alternate", "cams-zoom") and ed.get("beats", True):
        # Gemini-placed framing: start wide, switch at each beat (snapped to the next segment start), hold at least shot_min,
        # and fall back to the timer if nothing has happened for shot_max*1.6.
        shots, cur, since = [], (master, "wide"), 0.0
        bi = 0; beats = sorted(beats, key=lambda b: b["at"])
        for i, (sg, e, ws, n) in enumerate(segs):
            want = None
            while bi < len(beats) and beats[bi]["at"] <= sg + 0.25:
                want = beats[bi]["shot"]; bi += 1
            if want and (master, want) != cur and since >= mn * 0.6:
                cur = (master, want); since = 0.0
            elif since > ed.get("shot_max", 5.0) * 1.6:
                cur = (master, "zoom" if cur[1] == "wide" else "wide"); since = 0.0
            shots.append(cur); since += n / FPS
        return shots
    shots, k, elapsed = [], 0, 0.0
    for i, (s, e, ws, n) in enumerate(segs):
        if i > 0:
            ps, pe, pws, pn = segs[i - 1]
            gap = s - pe                                   # pause in the source between the two segments
            punct = bool(pws) and pws[-1]["w"].endswith((".", "?", "!", ","))
            strong = gap > 0.3 or punct
            mx = ed.get("shot_max", 5.0)
            if elapsed >= tgt or (elapsed >= mn and strong) or (elapsed >= mn * 0.6 and elapsed + n / FPS > mx):
                k += 1; elapsed = 0.0
        shots.append(cyc[k % len(cyc)])
        elapsed += n / FPS
    # cleanup: no framing may run shorter than shot_min*0.6 — merge such runs into the previous framing (or the next, at the start)
    floor = mn * 0.6
    changed = True
    while changed and len(set(shots)) > 1:
        changed = False
        runs = []  # [start_idx, end_idx, dur]
        for i, (s, e, ws, n) in enumerate(segs):
            if runs and shots[i] == shots[runs[-1][0]]:
                runs[-1][1] = i; runs[-1][2] += n / FPS
            else:
                runs.append([i, i, n / FPS])
        for r, (a, b, d) in enumerate(runs):
            if d < floor and len(runs) > 1:
                donor = runs[r - 1][0] if r > 0 else runs[r + 1][0]
                for i in range(a, b + 1):
                    shots[i] = shots[donor]
                changed = True
                break
    return shots


def render_clip(epdir, ep, clip, fmts, log, variant=""):
    work = epdir / "_work"; words = json.load(open(work / "words.json"))
    follow = speaker_follow(ep)
    if clip.get("speaker"):                                # who is on screen (and caption colour): "guest" | "host" | [{from, to, who}] in master seconds
        ep = json.loads(json.dumps(ep)); ep["_speaker_override"] = norm_speaker(clip["speaker"])
    if clip.get("crop") and not follow:                    # per-clip framing: {"A": 0.5} = centre the 9:16 crop on that fraction of cam A's width
        ep = json.loads(json.dumps(ep)); ep["_clip_crop"] = True   # in-memory marker only: a `_by` on disk never disables speaker-follow
        for L, fx in clip["crop"].items():
            c = ep["cams"].get(L)
            if not c or fx is None: continue
            cw = c["crop_9x16"]["w"]; W = c["w"]; fx = float(fx)
            if fx > 1: fx = fx / W                         # pixels given
            c["crop_9x16"]["x"] = max(0, min(W - cw, int(round(fx * W - cw / 2)))); c["crop_9x16"]["_by"] = "clip-override"
    st = effective_style(ep, clip)
    ed = st["edit"]; cap = st["captions"]; enc = st["encode"]
    kind = clip.get("kind", "interview"); kcfg = st["overlays"]["kinds"].get(kind, st["overlays"]["kinds"]["interview"])
    cid = str(clip["id"]).zfill(2); slug = slugify(clip.get("slug") or f"clip{cid}")
    cdir = work / "clips" / (cid + variant); cdir.mkdir(parents=True, exist_ok=True)
    drop = set(clip.get("drop_words", cap["fillers"]))
    bf = work / "beats" / f"{cid}.json"
    if bf.exists() and not clip.get("_beats"):
        try:
            bj = json.load(open(bf))
            if bj.get("ranges_key") == json.dumps(clip["ranges"]): clip["_beats"] = bj["beats"]
        except Exception: pass
    segs = build_segments(words, clip["ranges"], clip.get("tighten", True), drop, clip.get("gap_max", ed["gap_max"]),
                          ed["pad_before"], ed["pad_after"], ed["min_segment"], dedupe=clip.get("dedupe_takes", ed.get("dedupe_takes", False)))
    if not segs:
        print(f"clip {cid}: no words inside ranges — check times"); return
    if (clip.get("cuts") or ed["default_cuts"]) not in ("wide", "zoom"):
        segs = pace_segments(segs, ed)
    shots = plan_shots(st, ep, clip, segs)
    total = sum(s[3] for s in segs) / FPS
    # clip-time mapping
    t = 0.0; cwords = []; seg_starts = []
    prev_end = None
    for (s, e, ws, n) in segs:
        seg_starts.append(t)
        for w in ws:
            og = (w["s"] - prev_end) if prev_end is not None else 0.0   # pause in the ORIGINAL audio, survives tightening
            cwords.append({"w": w["w"], "s": round(t + max(0, w["s"] - s), 3), "e": round(t + min(n / FPS, w["e"] - s), 3), "og": round(max(0.0, og), 3),
                           "who": speaker_override(ep, w["s"]) or w.get("who", "guest")})
            prev_end = w["e"]
        t += n / FPS
    # caption fixes
    fixes = clip.get("fixes") or {}
    # accepted shapes: {"heard": "Meant"}  |  [{"at": master_sec, "text": "..."}, {"heard": "Meant"}, ...]  (mixed is fine)
    word_map, positional = {}, []
    for fx in ([fixes] if isinstance(fixes, dict) else fixes):
        if not isinstance(fx, dict): continue
        if "at" in fx and ("text" in fx or "who" in fx): positional.append(fx)
        else: word_map.update({str(k).lower(): v for k, v in fx.items() if not str(k).startswith("_")})
    for w in cwords:
        key = clean(w["w"])
        if key in word_map:
            w["w"] = word_map[key]
    for fx in positional:
        mt = float(fx["at"])
        for (s, e, ws, n), st0 in zip(segs, seg_starts):
            if s - 0.05 <= mt <= e + 0.05:
                ct = st0 + (mt - s)
                best = min(cwords, key=lambda w: abs(w["s"] - ct))
                if fx.get("text") is not None: best["w"] = fx["text"]
                if fx.get("who") in ("host", "guest"): best["who"] = fx["who"]      # J/G toggle in the app
                break
    cwords = [w for w in cwords if w["w"].strip()]          # a fix with text "" drops the word from the captions only
    if cap.get("host", "color") == "hide":
        cwords = [w for w in cwords if w.get("who") != "host"]   # host's questions ride as audio only
    chunks = caption_chunks(cwords, cap)
    # overlays -> clip time
    def m2c(mt):
        for (s, e, ws, n), st0 in zip(segs, seg_starts):
            if mt <= e:
                return st0 + max(0.0, mt - s)
        return total
    overlays = []
    for o in clip.get("overlays", []):
        oc = dict(o); oc["from"] = m2c(o["from"]); oc["to"] = m2c(o.get("to", 1e9)) if o.get("to") else total
        if "verdict_from" in o: oc["verdict_from"] = m2c(o["verdict_from"])
        overlays.append(oc)
    header = clip.get("header", kcfg["header"])
    broll = []
    for b in clip.get("broll", []):
        img = epdir / "in" / "broll" / b["image"]
        if not img.exists():
            print(f"  broll missing: {img}"); continue
        broll.append({"image": str(img), "from": m2c(b["from"]), "to": m2c(b["to"]) if b.get("to") else min(total, m2c(b["from"]) + 3.0)})
    json.dump({"segments": [[round(s, 3), round(e, 3), n] for s, e, ws, n in segs], "shots": shots, "duration": round(total, 2),
               "chunks": chunks, "overlays": overlays}, open(cdir / "plan.json", "w"), indent=1)
    print(f"clip {cid} {slug}: {len(segs)} segments, {total:.1f}s")

    mix = work / "audio" / "mix48.wav"; fade = ed["fade_ms"] / 1000
    base = st["naming"]["clip"].format(guest=ep_slug(ep), label=kcfg["label"], id=cid, slug=slug)
    plan_key = json.dumps([[round(s, 3), n] for s, e, ws, n in segs]) + json.dumps(shots) + json.dumps(clip.get("crop")) + json.dumps(chunks) + json.dumps(overlays) + str(header) + json.dumps(broll) + json.dumps(st) + json.dumps(ep.get("cams")) + json.dumps(ep.get("sync")) + json.dumps(ep.get("audio", {}).get("_built_from"))
    import hashlib
    shf = epdir / "_work" / f"shots_{ep['master']}.json"
    if shf.exists(): plan_key += f"|shots:{int(shf.stat().st_mtime)}"          # per-shot framing changed → re-encode
    trf = epdir / "_work" / "turns.json"
    if trf.exists(): plan_key += f"|turns:{int(trf.stat().st_mtime)}"          # speaker turns changed → the 9:16 crops move → re-encode the final too
    plan_hash = hashlib.md5(plan_key.encode()).hexdigest()[:10]
    # --- segments (one decode -> every requested format)
    for i, ((s, e, ws, n), (cam, shot)) in enumerate(zip(segs, shots)):
        dur = n / FPS
        outs = {fmt: cdir / f"{fmt}_{i:02d}.mov" for fmt in fmts}
        key = f"{cam}:{shot}:{s:.3f}:{n}:" + "|".join(shot_filters(st, ep, cam, shot, f, t=s, ep_dir=epdir, kind=kind) for f in fmts)
        li = getattr(shot_filters, "last", {}); log.write(f"  seg {i:02d} {shot:4s} t={s:.2f} who={li.get('who')} face=({li.get('fx')},{li.get('fy')}) tracked={li.get('tracked')}{' FALLBACK' if li.get('fallback') else ''}{(' err=' + getattr(shot_filters, 'err', '')) if getattr(shot_filters, 'err', '') else ''}\n"); shot_filters.err = ""
        kf = cdir / f"seg_{i:02d}.key"
        if all(o.exists() for o in outs.values()) and kf.exists() and kf.read_text() == key and not os.environ.get("SMYS_FORCE"):
            continue
        if out_of_time(25): resume(f"clip {cid}: segment {i+1}/{len(segs)} pending")
        src_t = s + ep["sync"][cam]["offset"]
        af = f"atrim=0:{dur:.6f},asetpts=PTS-STARTPTS,apad=whole_dur={dur:.6f},atrim=0:{dur:.6f},afade=t=in:d={fade},afade=t=out:st={max(0, dur - fade):.4f}:d={fade}"
        cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{src_t:.4f}", "-i", str(epdir / ep["cams"][cam]["file"]),
               "-ss", f"{s:.4f}", "-i", str(mix)]
        fc = [f"[0:v]trim=end_frame={n},setpts=PTS-STARTPTS,split={len(fmts)}" + "".join(f"[v{f}]" for f in fmts)] + [f"[v{f}]{shot_filters(st, ep, cam, shot, f, t=s, ep_dir=epdir, kind=kind)}[o{f}]" for f in fmts] \
             + [f"[1:a]{af},asplit={len(fmts)}" + "".join(f"[a{f}]" for f in fmts)]
        cmd += ["-filter_complex", ";".join(fc)]
        for f in fmts:
            cmd += ["-map", f"[o{f}]", "-map", f"[a{f}]", "-c:v", "libx264", "-preset", enc["seg_preset"], "-crf", str(enc["seg_crf"]),
                    "-r", st["fps"], "-c:a", "pcm_s16le", str(outs[f])]
        sh(cmd, log=log)
        print(f"  segment {i+1}/{len(segs)}", flush=True)
        chk = probe(outs[fmts[0]])
        vd, ad = chk["duration"], None
        o = sh(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=duration", "-of", "csv=p=0", str(outs[fmts[0]])], capture=True).strip()
        ad = float(o) if o else 0
        if abs(ad - dur) > 0.002 or abs(vd - dur) > 1.5 / FPS:
            raise SystemExit(f"segment {i} duration mismatch: want {dur:.4f} video {vd:.4f} audio {ad:.4f}")
        kf.write_text(key)
    # --- finals
    for fmt in fmts:
        outdir = epdir / "clips" / fmt; outdir.mkdir(parents=True, exist_ok=True)
        final = outdir / f"{base}.mp4"; nocap = outdir / f"{base}_NoCaptions.mp4"
        wide_only = bool(clip.get("_wide_only"))          # third version: no captions AND no punch-ins (set by cmd_cut)
        if wide_only:
            final = outdir / f"{base}_NoCaptions_Wide.mp4"
        donef = cdir / f"{fmt}.done"
        if final.exists() and donef.exists() and donef.read_text() == plan_hash and not os.environ.get("SMYS_FORCE"):
            continue
        if out_of_time(90): resume(f"clip {cid}: final {fmt} encode pending")
        lst = cdir / f"{fmt}_concat.txt"
        lst.write_text("".join(f"file '{fmt}_{i:02d}.mov'\n" for i in range(len(segs))))
        ass = cdir / f"{fmt}.ass"; ass.write_text(ass_doc(st, fmt, chunks, overlays, header, total, kind))
        if not wide_only:
            (outdir / f"{base}.srt").write_text(srt_doc(chunks))
        burn = (fmt == "9x16" or cap["burn_16x9"]) and not wide_only
        esc = lambda p: str(p).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
        assp = esc(ass) + (f"':fontsdir='{esc(TK / 'fonts')}" if (TK / "fonts").is_dir() else "")
        common = ["-c:v", "libx264", "-preset", enc["preset"], "-crf", str(enc["crf"]), "-r", st["fps"],
                  "-c:a", "aac", "-b:a", enc["abr"], "-movflags", "+faststart"]
        print(f"  encoding {fmt} final", flush=True)
        cmd = ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst)]
        # b-roll cards: image scaled to br.width of the frame, placed at br.y (fraction), with a soft shadow, shown between from/to
        br = st.get("broll", {}); fr = st["frame"][fmt]
        bchain = ""; bin_ = []
        for j, b in enumerate(broll):
            bin_ += ["-i", b["image"]]
            w = int(fr["w"] * br.get("width", 0.8)); y = int(fr["h"] * br.get("y", 0.12))
            bchain += (f"[{j+1}:v]scale={w}:-2,format=rgba,pad=iw+24:ih+24:12:12:color=black@0.35[bi{j}];"
                       f"[vb{j}][bi{j}]overlay=(W-w)/2:{y}:enable='between(t,{b['from']:.2f},{b['to']:.2f})'[vb{j+1}];")
        src_v = "[0:v]"
        if broll:
            bchain = f"[0:v]null[vb0];" + bchain
            src_v = f"[vb{len(broll)}]"
        # encode to .part files and rename when done, so the app / QA never read a half-written mp4 ("moov atom not found")
        fpart = final.with_name(final.stem + ".part.mp4"); npart = nocap.with_name(nocap.stem + ".part.mp4")
        if burn:
            cmd += [*bin_, "-filter_complex", f"{bchain}{src_v}split[a][b];[a]ass=filename='{assp}'[v1];[0:a]{enc['loudnorm']},asplit[ao][ao2]",
                    "-map", "[v1]", "-map", "[ao]", *common, str(fpart), "-map", "[b]", "-map", "[ao2]", *common, str(npart)]
        else:
            cmd += [*bin_, "-filter_complex", f"{bchain}{src_v}null[vo];[0:a]{enc['loudnorm']}[ao]", "-map", "[vo]", "-map", "[ao]", *common, str(fpart)]
        # stale outputs from an earlier name/slug for the same id
        for old in list(outdir.glob(f"SMYS_{ep_slug(ep)}_*_{cid}_*")):
            if not old.name.startswith(base):
                old.unlink()
        sh(cmd, log=log)
        fpart.replace(final)
        if npart.exists():
            if burn: npart.replace(nocap)
            else: npart.unlink()
        if not burn and not wide_only and nocap.exists():
            nocap.unlink()
        donef.write_text(plan_hash)
        print(f"  {fmt}: {final.name}  ({total:.1f}s)")
    if wide_only:
        return base
    stamp = {"style_version": STYLE.get("style_version"), "preset": clip.get("preset") or ep.get("preset"), "at": time.strftime("%Y-%m-%d %H:%M")}
    ep.setdefault("rendered", {})[cid] = stamp
    try:                                                   # stamp the file on disk, never this (possibly per-clip-modified) copy of the episode
        disk = load_ep(epdir); disk.setdefault("rendered", {})[cid] = stamp; save_ep(epdir, disk)
    except Exception:
        pass
    return base


def wide_version(epdir, ep, clip, fmts, log, variant=""):
    """<base>_NoCaptions_Wide.mp4: the same edit with no captions and no punch-ins (every shot on the wide frame).
    Skipped when the clip is already wide-only (e.g. the twitter preset) or style edit.wide_version is false."""
    st = effective_style(ep, clip)
    if not st["edit"].get("wide_version", True):
        return
    if (clip.get("cuts") or st["edit"]["default_cuts"]) == "wide" or clip.get("shots"):
        return
    c3 = dict(clip); c3["cuts"] = "wide"; c3["_wide_only"] = True
    render_clip(epdir, ep, c3, fmts, log, variant=variant + "_wide")


_VT = None
def has_videotoolbox():
    """h264_videotoolbox available in this ffmpeg? (Apple hardware encode — fast, big files are fine for an editor)"""
    global _VT
    if _VT is None:
        try: _VT = "h264_videotoolbox" in subprocess.run([ffbin("ffmpeg"), "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=30).stdout
        except Exception: _VT = False
    return _VT


def render_source(epdir, ep, clip, log):
    """Source mode: ONE clean excerpt of the master per clip — full resolution, the master-aligned audio mix, no captions,
    no crop, no punch-ins, no grade — into clips/source/. Jay finishes it in Edits. Ranges get a small handle each side."""
    cid = str(clip["id"]).zfill(2); st = effective_style(ep, clip); sc = STYLE.get("source", {})
    handle = float(sc.get("handle_s", 0.5)); master = ep["master"]; M = ep["cams"][master]
    src = epdir / M["file"]; mix = epdir / "_work" / "audio" / "mix48.wav"
    outdir = epdir / "clips" / "source"; outdir.mkdir(parents=True, exist_ok=True)
    base = f"SMYS_{ep_slug(ep)}_Clip_{cid}_{slugify(clip.get('slug') or '')}"
    for old in list(outdir.glob(f"SMYS_{ep_slug(ep)}_*_{cid}_*")):
        if old.stem != base and old.suffix in (".mp4", ".json"): old.unlink()        # slug changed: drop the stale file
    final = outdir / f"{base}.mp4"; keyf = epdir / "_work" / "clips" / f"{cid}_source.key"; keyf.parent.mkdir(parents=True, exist_ok=True)
    mdur = M.get("duration") or probe(src)["duration"]
    rs = [[max(0.0, float(r0) - handle), min(float(mdur), float(r1) + handle)] for r0, r1 in clip["ranges"]]
    sync_off = ep.get("sync", {}).get(master, {}).get("offset", 0.0)
    vt = has_videotoolbox() and sc.get("vcodec", "auto") in ("auto", "h264_videotoolbox")
    key = json.dumps({"r": rs, "src": src.name, "mt": int(src.stat().st_mtime), "mix": mix.exists() and int(mix.stat().st_mtime), "vt": vt, "v": 1,
                      "br": sc.get("bitrate", "40M"), "crf": sc.get("crf", 16), "scale": sc.get("scale"),
                      "look": (ep.get("look") or {}) if sc.get("apply_look", True) else None})
    if final.exists() and keyf.exists() and keyf.read_text() == key and not os.environ.get("SMYS_FORCE"):
        print(f"clip {cid}: source excerpt unchanged, skipping"); return base
    if out_of_time(120): resume(f"clip {cid}: source excerpt pending")
    audio_in = str(mix) if mix.exists() else str(src)
    vcodec = ["-c:v", "h264_videotoolbox", "-b:v", str(sc.get("bitrate", "40M")), "-maxrate", str(sc.get("bitrate", "40M")), "-bufsize", "80M", "-profile:v", "high", "-allow_sw", "1"] if vt \
             else ["-c:v", "libx264", "-preset", st["encode"].get("preset", "medium"), "-crf", str(sc.get("crf", 16))]
    lk = (look_filter(ep.get("look") or {}, epdir) or "") if sc.get("apply_look", True) else ""     # the episode look (LUT + sliders) baked into the excerpt
    chain = ",".join(x for x in (lk, f"scale={sc['scale']}:-2" if sc.get("scale") else "") if x)
    vf = ["-vf", chain] if chain else []
    common = [*vcodec, "-pix_fmt", "yuv420p", "-r", st["fps"], "-c:a", "aac", "-b:a", "320k", "-movflags", "+faststart"]
    fpart = outdir / f"{base}.part.mp4"
    total = sum(e - b for b, e in rs)
    print(f"clip {cid} {clip.get('slug')}: source excerpt {total:.1f}s ({len(rs)} range{'s' if len(rs) != 1 else ''}) {'videotoolbox' if vt else 'x264'}", flush=True)
    if len(rs) == 1:
        b, e = rs[0]
        cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{b + sync_off:.3f}", "-t", f"{e - b:.3f}", "-i", str(src),
               "-ss", f"{b:.3f}", "-t", f"{e - b:.3f}", "-i", audio_in, "-map", "0:v:0", "-map", "1:a:0", *vf, *common, "-shortest", str(fpart)]
    else:
        ins, fc = [], []
        for i, (b, e) in enumerate(rs):
            ins += ["-ss", f"{b + sync_off:.3f}", "-t", f"{e - b:.3f}", "-i", str(src), "-ss", f"{b:.3f}", "-t", f"{e - b:.3f}", "-i", audio_in]
            fc.append(f"[{2*i}:v:0]setpts=PTS-STARTPTS[v{i}];[{2*i+1}:a:0]asetpts=PTS-STARTPTS[a{i}]")
        fc.append("".join(f"[v{i}][a{i}]" for i in range(len(rs))) + f"concat=n={len(rs)}:v=1:a=1[v][a]")
        cmd = ["ffmpeg", "-v", "error", "-y", *ins, "-filter_complex", ";".join(fc), "-map", "[v]", "-map", "[a]", *vf, *common, str(fpart)]
    sh(cmd, log=log)
    fpart.replace(final); keyf.write_text(key); clip["_source_out"] = base
    json.dump({"clip": cid, "slug": clip.get("slug"), "master": src.name, "master_ranges": clip["ranges"], "with_handles": rs, "handle_s": handle,
               "hook": clip.get("hook")}, open(outdir / f"{base}.json", "w"), indent=1)
    stamp = {"style_version": STYLE.get("style_version"), "mode": "source", "at": time.strftime("%Y-%m-%d %H:%M")}
    try:
        disk = load_ep(epdir); disk.setdefault("rendered", {})[cid] = stamp; save_ep(epdir, disk)
    except Exception: pass
    return base


def cmd_cut(a):
    if getattr(a, "force", False): os.environ["SMYS_FORCE"] = "1"
    epdir = find_episode(a.episode); ep = load_ep(epdir)
    cs = epdir / "cut_sheet.json"
    if not cs.exists():
        raise SystemExit("cut_sheet.json missing")
    sheet = norm_sheet(json.load(open(cs)))
    log = open(epdir / "_work" / "cut.log", "a"); log.write(f"\n==== cut {time.ctime()}\n")
    fmts = [a.fmt] if a.fmt else ["9x16", "16x9"]
    done = []
    cap_s = STYLE["edit"].get("max_clip_s", 100)
    for clip in sheet["clips"]:
        if a.clip and str(clip["id"]).zfill(2) != str(a.clip).zfill(2):
            continue
        if clip.get("skip"):
            continue
        _dur = sum(b - a for a, b in (clip.get("ranges") or []))
        if _dur > cap_s:
            print(f"!! clip {str(clip['id']).zfill(2)} is {_dur:.0f} s — over the {cap_s} s cap for a social clip; not rendering (trim its ranges or split it)")
            clip["_skip_reason"] = f"{_dur:.0f} s is over the {cap_s} s cap"; continue
        if STYLE["edit"].get("output", "source") == "source":
            done.append(render_source(epdir, ep, clip, log)); continue
        if clip.get("presets"):
            # one edit per format, e.g. {"16x9": "twitter", "9x16": "default"} -> same id/name, different preset each
            for f, pre in clip["presets"].items():
                if f not in fmts:
                    continue
                c2 = dict(clip); c2.pop("presets"); c2["preset"] = None if pre in (None, "default") else pre; c2["formats"] = [f]
                done.append(render_clip(epdir, ep, c2, [f], log, variant=f"_{f}"))
                wide_version(epdir, ep, c2, [f], log, variant=f"_{f}")
            continue
        cfmts = clip.get("formats") or effective_style(ep, clip).get("formats", ["9x16", "16x9"])
        done.append(render_clip(epdir, ep, clip, [f for f in fmts if f in cfmts], log))
        wide_version(epdir, ep, clip, [f for f in fmts if f in cfmts], log)
    if not out_of_time(40):
        contact(epdir, [d for d in done if d])
    (epdir / "_work" / "cut.done").write_text(time.ctime())
    print("DONE cut:", len(done), "clips")


def contact(epdir, bases=None):
    out = epdir / "clips" / "_contact.jpg"
    srcdir = epdir / "clips" / ("source" if STYLE["edit"].get("output", "source") == "source" else "9x16")
    files = sorted(srcdir.glob("SMYS_*[0-9A-Za-z].mp4"))
    files = [f for f in files if "_NoCaptions" not in f.name and ".part." not in f.name]
    if bases:
        files = [f for f in files if any(f.name.startswith(b) for b in bases)] or files
    if not files:
        return
    rows = []
    for f in files:
        d = probe(f)["duration"]; ins = []; fc = []
        pts = [d * x for x in (0.08, 0.35, 0.65, 0.92)]
        for i, t in enumerate(pts):
            ins += ["-ss", f"{t:.2f}", "-i", str(f)]
            fc.append(f"[{i}:v]scale=270:-2[f{i}]")
        label = f.stem.replace("'", "")
        fc.append("".join(f"[f{i}]" for i in range(4)) + f"hstack=4,drawtext=text='{label}  {d:.1f}s':x=8:y=8:fontsize=22:fontcolor=white:box=1:boxcolor=black@0.6[o]")
        row = epdir / "_work" / f"contact_{f.stem}.jpg"
        sh(["ffmpeg", "-v", "error", "-y", *ins, "-filter_complex", ";".join(fc), "-map", "[o]", "-frames:v", "1", str(row)])
        rows.append(row)
    ins = []
    for r in rows: ins += ["-i", str(r)]
    sh(["ffmpeg", "-v", "error", "-y", *ins, "-filter_complex", "".join(f"[{i}]" for i in range(len(rows))) + f"vstack={len(rows)}" if len(rows) > 1 else "null",
        "-frames:v", "1", str(out)])
    print("contact sheet:", out)


def cmd_contact(a):
    contact(find_episode(a.episode))


# ----------------------------------------------------------------------------- carousel
def exposure_gain(epdir, ep, cam, src_t):
    """For an auto-exposure (roaming) camera: a gamma that brings this frame's mean luminance to the camera's reference level,
    so stills taken seconds apart don't jump in brightness. Reference = mean of 5 frames across the clip (cached in episode.json)."""
    c = ep["cams"][cam]; ref = c.get("_exp_ref")
    def mean_y(t):
        r = subprocess.run([ffbin("ffmpeg"), "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", str(epdir / c["file"]), "-frames:v", "1",
                            "-vf", "scale=160:-2,format=gray", "-f", "rawvideo", "-"], capture_output=True, timeout=60)
        return (sum(r.stdout) / len(r.stdout)) if r.stdout else None
    try:
        if ref is None:
            d = float(c.get("duration") or 0); ms = [m for m in (mean_y(d * k) for k in (0.1, 0.3, 0.5, 0.7, 0.9)) if m]
            if not ms: return None
            ref = sorted(ms)[len(ms) // 2]
            try:
                disk = load_ep(epdir); disk["cams"][cam]["_exp_ref"] = round(ref, 2); save_ep(epdir, disk); c["_exp_ref"] = ref
            except Exception: pass
        m = mean_y(src_t)
        if not m or not ref: return None
        import math
        g = math.log(ref / 255.0) / math.log(m / 255.0)                      # gamma that maps this frame's mean onto the reference mean
        return max(0.7, min(1.4, g)) if abs(g - 1) > 0.02 else None
    except Exception:
        return None


def match_gain(epdir, ep, cam, src_t):
    """cams.<X>.color_ref_t (seconds into that camera's file): per-channel gammas that bring this frame's mean RGB to the reference
    frame's mean RGB, applied before the look. For an auto-exposure/auto-WB camera so every still from it matches one chosen frame."""
    c = ep["cams"][cam]; ref_t = c.get("color_ref_t")
    if ref_t is None: return None
    def mean_rgb(t):
        """mean RGB of the speaker's FACE (skin), not the whole frame — the frame mean swings with how much window or hair is in shot"""
        import numpy as _np
        r = subprocess.run([ffbin("ffmpeg"), "-v", "error", "-ss", f"{max(0.0, float(t)):.3f}", "-i", str(epdir / c["file"]), "-frames:v", "1",
                            "-vf", "scale=640:-2,format=rgb24", "-f", "rawvideo", "-"], capture_output=True, timeout=60)
        b = r.stdout
        if not b: return None
        h = len(b) // (640 * 3); a = _np.frombuffer(b, _np.uint8).reshape(h, 640, 3)
        box = None
        try:
            import faces as _F
            f = _F.face_in_image(a[:, :, ::-1].copy())
            if f:
                fx, fy, fw = f[0] * 640, f[1] * h, f[2] * 640
                x0, x1 = int(max(0, fx - fw * 0.3)), int(min(640, fx + fw * 0.3)); y0, y1 = int(max(0, fy - fw * 0.35)), int(min(h, fy + fw * 0.35))
                if x1 > x0 + 4 and y1 > y0 + 4: box = a[y0:y1, x0:x1]
        except Exception: box = None
        if box is None: box = a[h // 4: 3 * h // 4, 160:480]
        return [float(v) for v in box.reshape(-1, 3).mean(0)]
    try:
        import math
        ref = c.get("_color_ref_rgb") or mean_rgb(ref_t)
        if ref and not c.get("_color_ref_rgb"):
            try:
                disk = load_ep(epdir); disk["cams"][cam]["_color_ref_rgb"] = [round(v, 2) for v in ref]; save_ep(epdir, disk); c["_color_ref_rgb"] = ref
            except Exception: pass
        m = mean_rgb(src_t)
        if not ref or not m: return None
        gs = [max(0.6, min(1.8, math.log(m[k] / 255.0) / math.log(ref[k] / 255.0))) for k in range(3)]   # ffmpeg eq: out = in^(1/gamma), so gamma>1 brightens
        if all(abs(g - 1) < 0.015 for g in gs): return None
        return f"eq=gamma_r={gs[0]:.3f}:gamma_g={gs[1]:.3f}:gamma_b={gs[2]:.3f}"
    except Exception:
        return None


def frame_grab(epdir, ep, cam, t):
    """One full-res frame from a camera at master time t -> _work/grabs/<cam>_<t>.jpg (cached)."""
    gdir = epdir / "_work" / "grabs"; gdir.mkdir(parents=True, exist_ok=True)
    grade = effective_style(ep)["edit"].get("grade"); import hashlib as _hl
    out = gdir / f"{cam}_{t:08.2f}{('_g' + _hl.md5(grade.encode()).hexdigest()[:6]) if grade else ''}.jpg"
    if out.exists(): return out
    c = ep["cams"].get(cam) or ep["cams"][ep["master"]]
    src_t = t + ep["sync"].get(cam, {}).get("offset", 0.0)
    sh(["ffmpeg", "-v", "error", "-y", "-ss", f"{max(0.0, src_t):.3f}", "-i", str(epdir / c["file"]), *(["-vf", grade] if grade else []), "-frames:v", "1", "-q:v", "2", str(out)])
    return out if out.exists() else None


def pick_grab(epdir, ep, cam, t, chosen, window=4.0, step=0.5):
    """Best frame near master time t for a still: the candidate (t±window) that differs most from the frames already used
    on this carousel (gestures, head turns) while staying close to the quoted moment. Returns (time, path)."""
    import numpy as np
    from PIL import Image
    c = ep["cams"].get(cam) or ep["cams"][ep["master"]]
    src_t = max(0.0, t - window + ep["sync"].get(cam, {}).get("offset", 0.0))
    tdir = epdir / "_work" / "grabs" / "_cand"; tdir.mkdir(parents=True, exist_ok=True)
    for f in tdir.glob("c_*.jpg"):
        try: f.unlink()
        except Exception: pass
    n = int(2 * window / step) + 1
    sh(["ffmpeg", "-v", "error", "-y", "-ss", f"{src_t:.3f}", "-i", str(epdir / c["file"]), "-t", f"{2 * window + step:.2f}", "-vf", f"fps=1/{step},scale=192:-2",
        "-frames:v", str(n), "-q:v", "5", str(tdir / "c_%03d.jpg")])
    cands = sorted(tdir.glob("c_*.jpg"))
    if not cands: return t, frame_grab(epdir, ep, cam, t)
    arrs = [np.asarray(Image.open(f).convert("L"), dtype=np.float32) for f in cands]
    prev = [np.asarray(Image.open(p_).convert("L").resize(arrs[0].shape[::-1]), dtype=np.float32) for p_ in chosen[-6:]] if chosen else []
    mean = np.mean(arrs, axis=0)
    best, best_s = 0, -1e9
    for i, a in enumerate(arrs):
        ti = t - window + i * step
        novelty = (min(float(np.abs(a - q).mean()) for q in prev) if prev else 0.0) + 0.5 * float(np.abs(a - mean).mean())
        score = novelty - 0.35 * abs(ti - t)          # prefer different, but not far from the quoted moment
        if score > best_s: best, best_s = i, score
    tb = round(t - window + best * step, 2)
    return tb, frame_grab(epdir, ep, cam, tb)


def default_focus(ep, cam):
    """Where the guest's face is in that camera (from Gemini framing) so the crop keeps it clear of the caption."""
    if cam:
        cr = (ep["cams"].get(cam) or {}).get("crop_9x16", {})
        if cr.get("_guest_x") is not None: return [cr["_guest_x"], min(0.45, cr.get("_guest_y", 0.4))]
    return [0.5, 0.4]


def who_said(epdir, text, at):
    """Align a quote's words to _work/words.json (lav-tagged 'who' per word) around `at` -> (who, start_s, coverage) or None.
    The lav split is per word, so a majority over the quote's own words beats the speaker turn at one instant."""
    import re as _re
    from collections import Counter
    wf = Path(epdir) / "_work" / "words.json"
    if not wf.exists(): return None
    try: W = json.load(open(wf))
    except Exception: return None
    def norm(s): return _re.findall(r"[a-z0-9']+", s.lower())
    toks = norm(text); n = len(toks)
    if not n: return None
    win = [x for x in W if at - 8 <= x.get("s", 0) <= at + max(8, n / 2.2 + 4) and x.get("who")]
    flat = [(k, t) for k, x in enumerate(win) for t in norm(x.get("w", ""))]
    best = (0, 0, 0)
    for st in range(len(flat)):
        m = 0; j = st
        for t in toks:
            if j < len(flat) and flat[j][1] == t: m += 1; j += 1
            elif j + 1 < len(flat) and flat[j + 1][1] == t: m += 1; j += 2
        if m > best[0]: best = (m, st, j)
    m, st, j = best
    if m / n < 0.6: return None
    idx = sorted(set(flat[k][0] for k in range(st, min(j, len(flat)))))
    c = Counter(win[k]["who"] for k in idx); who = c.most_common(1)[0][0]
    return (who, win[idx[0]]["s"], m / n)


def quotes_as_sets(epdir, ep, q):
    """quotes.json slides -> convo-style sets, one set per quote slide (2-3 frames = one slide). frame@<s>[:<cam>] -> a grab;
    anything else -> a photo from in/photos. Speaker (for the face crop and caption colour) from the speaker turns at that moment."""
    sets = []
    for sl in q.get("slides", []):
        sid = "Q" + str(sl["id"]).zfill(2); lines = []
        for fr in sl.get("frames", []):
            ph = str(fr.get("photo") or ""); ln = {"text": fr.get("text", "")}          # frame zoom from quotes.json is ignored: head size is normalised per layout
            if ph.startswith("frame@"):
                spec = ph[6:].rstrip("!"); cam = None
                if ":" in spec: spec, cam = spec.split(":", 1)
                ln["at"] = float(spec)
                ws = who_said(epdir, ln["text"], ln["at"])                 # who really says these words (lav split), and when they start
                if fr.get("who"): who = fr["who"]
                elif ws: who = ws[0]; ln["at"] = round(ws[1] + 0.4, 2)
                elif fr.get("color") == "yellow": who = "host"
                else: who = speaker_at(epdir, ln["at"]) or "guest"
                ln["who"] = "jules" if str(who).lower() in ("host", "jules") else "guest"
                # a ':cam' from quotes.json is kept only when it is that speaker's own single; otherwise the engine picks the cam
                rc = ep.get("role_cams") or {}
                if cam and (not rc or rc.get(ln["who"] if ln["who"] == "jules" else "guest") == cam): ln["cam"] = cam
            else:
                ln["photo"] = ph; ln["who"] = "jules" if fr.get("color") == "yellow" else "guest"
            lines.append(ln)
        if not lines: continue
        n = len(lines); layout = {1: "single", 2: "stack", 3: "stack3"}.get(n, "stack3")
        sets.append({"id": sid, "slug": sl.get("slug", f"Quote{sid}"), "layout": layout, "per_slide": n, "lines": lines,
                     "highlight": sl.get("highlight") or q.get("highlight") or STYLE.get("convo", {}).get("quotes_highlight", "#FFFFFF")})
    return sets


def cmd_carousel(a):
    """Quotes carousel: quotes.json -> carousel/{text,highlight}/SMYS_<Guest>_Quotes_Q<id>_<slug>_01.png, same engine and design as the
    conversation sets. Highlight defaults to white (black text) unless quotes.json or the slide says otherwise."""
    epdir = find_episode(a.episode); ep = load_ep(epdir)
    qf = epdir / "quotes.json"
    if not qf.exists(): raise SystemExit("quotes.json missing")
    q = norm_quotes(json.load(open(qf)))
    sets = quotes_as_sets(epdir, ep, q)
    if getattr(a, "slide", None): a.set = "Q" + str(a.slide).zfill(2)
    else: a.set = None
    render_sets(epdir, ep, {"sets": sets, "speakers": {}}, a, kind="Quotes", cache_name="quotes")


def wrap_balanced(draw, text, font, maxw):
    words = text.split()
    lines, cur = [], []
    for w in words:
        if cur and draw.textlength(" ".join(cur + [w]), font=font) > maxw:
            lines.append(" ".join(cur)); cur = [w]
        else:
            cur.append(w)
    if cur: lines.append(" ".join(cur))
    # balance: if last line is much shorter, try re-wrapping to a narrower width
    if len(lines) > 1:
        target = max(draw.textlength(l, font=font) for l in lines)
        for shrink in range(1, 12):
            trial_w = target * (1 - 0.04 * shrink)
            tl, c = [], []
            for w in words:
                if c and draw.textlength(" ".join(c + [w]), font=font) > trial_w:
                    tl.append(" ".join(c)); c = [w]
                else:
                    c.append(w)
            if c: tl.append(" ".join(c))
            if len(tl) > len(lines):
                break
            lines = tl
    return lines


# ----------------------------------------------------------------------------- convo (conversation carousel from video frames)
def candidate_strip(raw, out, n, c, ln, roles, cam):
    """raw = n full frames side by side (1920 wide each). Find the speaker's face in each, crop a square around it so the eyes are
    legible, drop frames the local blink check rejects (only when at least 2 survive), number the rest and write `out`.
    Returns the list of original frame indices kept, in strip order."""
    from PIL import Image, ImageDraw
    try: import faces as _F
    except Exception: _F = None
    im = Image.open(raw).convert("RGB"); fw = im.width // n; fh = im.height
    cr = c.get("crop_9x16", {})
    is_host = ln.get("who", "").lower() in ("jules", "host") or (roles and cam == roles.get("jules"))
    px = cr.get("_host_x") if is_host and cr.get("_host_x") is not None else cr.get("_guest_x")
    py = cr.get("_host_y") if is_host and cr.get("_host_y") is not None else cr.get("_guest_y")
    ox = cr.get("_guest_x") if is_host else cr.get("_host_x")                      # the other person, to keep them out of the pick
    tiles, keep, open_, faced = [], [], [], []
    import numpy as _np
    for j in range(n):
        fr = im.crop((j * fw, 0, (j + 1) * fw, fh))
        face = _F.face_in_image(_np.asarray(fr)[:, :, ::-1].copy(), px, py, other_x=ox) if _F else None
        if face:
            cx, cy, w = face[0] * fw, face[1] * fh, max(face[2] * fw, fw * 0.08)
            side = int(w * 2.4)
            eo = _F.eyes_open(_np.asarray(fr)[:, :, ::-1].copy(), face)
        else:
            cx, cy = (px if px is not None else 0.5) * fw, (py if py is not None else 0.42) * fh; side = int(fh * 0.5); eo = None
        x0 = int(max(0, min(fw - side, cx - side / 2))); y0 = int(max(0, min(fh - side, cy - side * 0.45)))
        tiles.append(fr.crop((x0, y0, x0 + side, y0 + side)).resize((420, 420))); open_.append(eo); faced.append(bool(face))
    good = [j for j in range(n) if open_[j] is not False]
    keep = good if len(good) >= 2 else list(range(n))
    with_face = [j for j in range(n) if faced[j]]
    if with_face and len(with_face) < n:                                   # a roaming camera: only frames that actually show a face
        keep = [j for j in keep if faced[j]] or with_face
    try:                                                                   # drop motion-blurred frames: sharpness (Laplacian variance) well below the best candidate
        import cv2
        sharp = {j: cv2.Laplacian(cv2.cvtColor(_np.asarray(tiles[j])[:, :, ::-1].copy(), cv2.COLOR_BGR2GRAY), cv2.CV_64F).var() for j in keep}
        best = max(sharp.values()) if sharp else 0
        crisp = [j for j in keep if sharp[j] >= best * 0.6]
        if len(crisp) >= 2: keep = crisp
    except Exception:
        pass
    strip = Image.new("RGB", (len(keep) * 424, 420), "black"); d = ImageDraw.Draw(strip)
    for k, j in enumerate(keep):
        strip.paste(tiles[j], (k * 424, 0)); d.rectangle((k * 424 + 6, 6, k * 424 + 52, 44), fill="black"); d.text((k * 424 + 14, 10), str(k + 1), fill="white", font=_font(30))
    strip.save(out, quality=88)
    candidate_strip.faces = len(with_face)
    return keep
candidate_strip.faces = 0


def _font(size):
    from PIL import ImageFont
    for f in ("/System/Library/Fonts/Helvetica.ttc", "/Library/Fonts/Arial.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"):
        try: return ImageFont.truetype(f, size)
        except Exception: pass
    return ImageFont.load_default()


def best_frames(epdir, ep, cv, sid, lines, roles, cache):
    """For every line: 7 small candidate frames from the speaker's camera across -1.0..+2.0 s, one strip per line, one Gemini call per
    set -> the lead (seconds after the line start) of the frame with open eyes and a usable expression. Cached in _work/convo/picks_<set>.json
    keyed by line time, so re-renders and caption edits don't ask again. Any failure falls back to the default lead."""
    pc = cv.get("pick", {}); offs = pc.get("offsets", [-1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0])
    if pc.get("enabled", True) is False: return {}
    pf = cache / f"picks4_{sid}.json"; picks = json.load(open(pf)) if pf.exists() else {}
    todo = []
    for i, ln in enumerate(lines):
        key = f"{ln.get('who', '')}@{ln['at']:.2f}"
        if key in picks: continue
        cam = ln.get("cam") or (roles.get("jules" if ln.get("who", "").lower() in ("jules", "host") else "guest") if roles else None) or ep["master"]
        cams_try = [cam] + ([ep["master"]] if cam != ep["master"] and not ln.get("cam") else [])   # a single that roams or doesn't cover the moment -> master too
        strip = cache / f"cand3b_{sid}_{i:02d}.jpg"; mapf = strip.with_suffix(".json")
        if not strip.exists() or not mapf.exists():
            if out_of_time(25): resume(f"convo {sid}: candidate frames pending")
            parts, keep = [], []                                             # keep = [(cam, offset)] in strip order
            for L in cams_try:
                c = ep["cams"][L]; base = ln["at"] + ep["sync"][L]["offset"]
                offs = pc.get("offsets_roaming", [-8.5, -6.5, -4.5, -3.0, -1.5, -0.6, 0.0, 0.6, 1.5, 3.0, 4.5, 6.5, 8.5]) if c.get("roaming") else pc.get("offsets", [-1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0])
                if base < -0.5 or base > float(c.get("duration") or 1e9) - 1.0:
                    print(f"  line {i + 1}: cam {L} doesn't cover {ln['at']:.1f}s, using the master"); continue
                raw = cache / f"cand2b_{sid}_{i:02d}_{L}_raw.jpg"; part = cache / f"cand2b_{sid}_{i:02d}_{L}.jpg"
                try:                                                         # 4 decoders at a time: 13 parallel 4K decodes ran the VM out of memory
                    from PIL import Image as _Im
                    chunks = []
                    for k0 in range(0, len(offs), 4):
                        sub = offs[k0:k0 + 4]; ins, fc = [], []
                        for j, o in enumerate(sub):
                            ins += ["-ss", f"{max(0.0, base + o):.3f}", "-i", str(epdir / c["file"])]
                            fc.append(f"[{j}:v]scale=1920:-2[f{j}]")
                        fc.append("".join(f"[f{j}]" for j in range(len(sub))) + (f"hstack={len(sub)}[o]" if len(sub) > 1 else "null[o]"))
                        ch = cache / f"cand2b_{sid}_{i:02d}_{L}_raw{k0}.jpg"
                        sh(["ffmpeg", "-v", "error", "-y", *ins, "-filter_complex", ";".join(fc), "-map", "[o]", "-frames:v", "1", "-q:v", "3", str(ch)])
                        chunks.append(_Im.open(ch).convert("RGB"))
                    W_ = sum(im.width for im in chunks); joined = _Im.new("RGB", (W_, chunks[0].height)); x = 0
                    for im in chunks: joined.paste(im, (x, 0)); x += im.width
                    joined.save(raw, quality=92)
                except (SystemExit, Exception) as e:
                    print(f"  line {i + 1}: candidate frames from cam {L} failed ({e})"); continue
                kp = candidate_strip(raw, part, len(offs), c, ln, roles, L)       # face crops, blink-filtered; kp = original indices kept
                if L != cam and candidate_strip.faces == 0: continue              # master frames only count if a face was found there
                if L == cam and candidate_strip.faces == 0 and len(cams_try) > 1:
                    print(f"  line {i + 1}: no face on cam {L} around {ln['at']:.1f}s, trying the master"); continue
                parts.append(part); keep += [(L, offs[j]) for j in kp]
                if L == cam and candidate_strip.faces >= 2 and not c.get("roaming"): break   # a fixed single shows the speaker; a roaming one may show the other person, so the master is offered too
            if not parts: continue
            from PIL import Image
            ims = [Image.open(p_) for p_ in parts]
            if len(ims) == 1: ims[0].save(strip, quality=88)
            else:                                                            # renumber across the joined strips
                from PIL import ImageDraw as _ID
                W_ = sum(im.width for im in ims); out = Image.new("RGB", (W_, 420), "black"); x = 0
                for im in ims: out.paste(im, (x, 0)); x += im.width
                d = _ID.Draw(out)
                for k in range(len(keep)):
                    d.rectangle((k * 424 + 6, 6, k * 424 + 52, 44), fill="black"); d.text((k * 424 + 14, 10), str(k + 1), fill="white", font=_font(30))
                out.save(strip, quality=88)
            json.dump(keep, open(mapf, "w"))
        keep = json.load(open(mapf))
        if not keep: continue
        todo.append((i, strip, key, keep))
    if todo:
        try:
            import steps as _st
            g = _st._gem(epdir, "picks.log")
            for k0 in range(0, len(todo), 12):                       # 12 strips (84 frames) per call
                batch = todo[k0:k0 + 12]
                if out_of_time(40): resume(f"convo {sid}: frame picking pending")
                def _who(ln):
                    j = ln.get("who", "").lower() in ("jules", "host")
                    return "Jules, the host (woman, long red-blonde hair)" if j else f"{(ep.get('guest') or 'the guest').split('(')[0].strip()}, the guest"
                exclude = {}
                for attempt in range(3):                               # pick, then a strict second look at each chosen tile; re-pick the ones that fail
                    res = g.pick_frames([(i, strip, len(keep), _who(lines[i])) for i, strip, _, keep in batch], exclude=exclude)
                    for i, _, key, keep in batch:
                        b = res.get(i)
                        if b and 1 <= b <= len(keep): picks[key] = {"cam": keep[b - 1][0], "off": keep[b - 1][1], "_i": b}
                        elif b == 0: picks[key] = {"cam": ep["master"], "off": cv.get("lead", 0.25)}   # speaker not visible in any candidate: master at the default lead
                    if not cv.get("pick", {}).get("verify", True): break
                    tiles = []
                    for i, strip, key, keep in batch:
                        b = (picks.get(key) or {}).get("_i")
                        if not b: continue
                        from PIL import Image as _Im
                        tile = cache / f"tile_{sid}_{i:02d}.jpg"; im = _Im.open(strip); im.crop(((b - 1) * 424, 0, (b - 1) * 424 + 420, 420)).save(tile, quality=88)
                        tiles.append((i, tile, _who(lines[i])))
                    if not tiles: break
                    ok = g.verify_frames(tiles); bad = [i for i, _, _ in tiles if ok.get(i) is False]
                    if not bad: break
                    for i, _, key, keep in batch:
                        if i in bad:
                            exclude.setdefault(i, []).append(picks[key]["_i"])
                            if len(exclude[i]) >= len(keep): bad.remove(i)        # nothing left to try on this line: keep the last pick
                    print(f"  {sid}: second look rejected {len(bad)} frame(s), re-picking")
                    batch = [x for x in batch if x[0] in bad]
                    if not batch: break
                json.dump(picks, open(pf, "w"), indent=1)
            print(f"  convo {sid}: Gemini picked frames for {len(todo)} line(s)")
        except Exception as e:
            print(f"  (frame picking skipped: {e})")
    return {i: picks[f"{ln.get('who', '')}@{ln['at']:.2f}"] for i, ln in enumerate(lines) if f"{ln.get('who', '')}@{ln['at']:.2f}" in picks}


def convo_highlight(spec, s, cv, override=None):
    """The highlight colour for a set: CLI --highlight > set "highlight" > convo.json "highlight" > style convo.box.color."""
    c = override or s.get("highlight") or spec.get("highlight") or (cv.get("box") or {}).get("color") or "#0000F0"
    c = str(c).strip()
    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", c): raise SystemExit(f"highlight colour must look like #RRGGBB, got {c!r}")
    return c.upper()


def readable_on(bg, text="#FFFFFF"):
    """Keep the caption colour unless it would vanish on the highlight (e.g. white on yellow): then use near-black."""
    def lum(hx):
        r, g, b = (int(hx[i:i + 2], 16) / 255 for i in (1, 3, 5))
        f = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
        return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)
    lb, lt = lum(bg), lum(text)
    contrast = (max(lb, lt) + 0.05) / (min(lb, lt) + 0.05)
    return text if contrast >= 3 else ("#111111" if lb > 0.4 else "#FFFFFF")


def render_sets(epdir, ep, spec, a, kind="Convo", cache_name="convo"):
    """Shared carousel engine. kind = file label (Convo | Quotes); cache_name = _work/<cache_name>. Sets come from convo.json (conversation)
    or are built from quotes.json by cmd_carousel. convo.json -> carousel/SMYS_<Guest>_Convo_<id>_<slug>_<n>.png. Each slide = two frames grabbed from the footage at the
    moment a line is spoken, cropped toward the speaker. layout 'stack' = two 16:9 frames stacked; 'stack3' = three; 'side' = two portrait
    crops side by side. With role cams (episode.role_cams) a line without "cam" is grabbed from its speaker's single.
    Every slide is written twice: carousel/text/ (captions only, no box behind anyone) and carousel/highlight/ (every line on a
    highlight box). Highlight colour: --highlight, else the set's "highlight", else convo.json "highlight", else style convo.box.color."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    st = effective_style(ep); cv = st["convo"]
    out = epdir / "carousel"; out.mkdir(exist_ok=True)
    cache = epdir / "_work" / cache_name; cache.mkdir(parents=True, exist_ok=True)
    font_path = font_file(cv.get("font_file") or STYLE["font_file_bold"])
    logo = TK / cv.get("logo", "logo_white.png")
    logo_im = Image.open(logo).convert("RGBA") if logo.exists() else None
    speakers = spec.get("speakers") or {}
    W, H, gap = cv["w"], cv["h"], cv["gap"]
    VARIANTS = ("text", "highlight")
    made = {v: [] for v in VARIANTS}
    for v in VARIANTS: (out / v).mkdir(exist_ok=True)
    for s in spec["sets"]:
        sid = str(s["id"]).zfill(2)
        if a.set and sid != str(a.set).zfill(2):
            continue
        cv = deep_merge(st["convo"], s.get("style"))                      # set-level look: convo.json set "style" overrides the brand convo style
        font_path = font_file(cv.get("font_file") or STYLE["font_file_bold"])
        # lines per slide: 2 (stack / side) or 3 (stack3). per_slide=3 picks stack3 on its own; layout stack3 implies 3.
        layout = s.get("layout") or ("stack3" if s.get("per_slide") == 3 else "stack")
        nper = int(s.get("per_slide") or (3 if layout == "stack3" else 2)); per = cv["layouts"][layout]
        lines = s["lines"]; roles = ep.get("role_cams") or {}
        hl_color = convo_highlight(spec, s, cv, getattr(a, "highlight", None))
        # slides from before the two-version output sat loose in carousel/: park them so only text/ and highlight/ are current
        old = [p for p in out.glob(f"SMYS_*_{kind}_{sid}_*_[0-9][0-9].png")]
        if old:
            prev = out / "_previous"; prev.mkdir(exist_ok=True)
            for p in old:
                try: p.replace(prev / p.name)
                except OSError: pass
        picks = best_frames(epdir, ep, cv, sid, [ln for ln in lines if not ln.get("photo")], roles, cache) if any(not ln.get("photo") for ln in lines) else {}
        if any(ln.get("photo") for ln in lines):                          # best_frames indexed the grab-lines only: map back to full positions
            gl = [i for i, ln in enumerate(lines) if not ln.get("photo")]; picks = {gl[i]: v for i, v in picks.items() if i < len(gl)}
        for n in range(0, len(lines), nper):
            pair = lines[n:n + nper]
            canvases = {v: Image.new("RGB", (W, H), "black") for v in VARIANTS}
            for k, ln in enumerate(pair):
                # no cam on the line: the speaker's single when the episode has role cams (jules/host -> jules cam), else the master
                cam = ln.get("cam") or (roles.get("jules" if ln.get("who", "").lower() in ("jules", "host") else "guest") if roles else None) or ep["master"]
                pk = picks.get(n + k)
                if isinstance(pk, dict): cam = pk.get("cam", cam) if not ln.get("cam") else cam; pk = pk.get("off")
                c = ep["cams"][cam]
                grade = effective_style(ep)["edit"].get("grade")
                import hashlib as _hl
                if ln.get("photo"):                                           # a still from in/photos (quotes carousel), no grab
                    photos = epdir / "in" / "photos"; ph = str(ln["photo"])
                    pp = photos / ph if (photos / ph).exists() else next(iter(sorted(x for x in photos.glob(ph + "*") if not x.name.startswith("."))), None)
                    if not pp: raise SystemExit(f"photo {ph!r} not found in in/photos")
                    grab = cache / f"photo_{slugify(pp.stem)}{('_g' + _hl.md5(grade.encode()).hexdigest()[:6]) if grade else ''}.png"
                    if not grab.exists():
                        pim = ImageOps.exif_transpose(Image.open(pp).convert("RGB")); pim.save(cache / "_photo_tmp.png")
                        sh(["ffmpeg", "-v", "error", "-y", "-i", str(cache / "_photo_tmp.png"), *(["-vf", grade] if grade else []), "-frames:v", "1", str(grab)])
                    t = None
                else:
                    t = ln["at"] + ln.get("lead", pk if pk is not None else cv.get("lead", 0.25)) + ep["sync"][cam]["offset"]
                    grab = cache / f"{cam}_{t:.2f}{('_g' + _hl.md5(grade.encode()).hexdigest()[:6]) if grade else ''}.png"   # graded grabs cached per look
                    if not grab.exists():
                        if out_of_time(20): resume(f"{cache_name} {sid}: frame grabs pending")
                        vf = grade or ""
                        mg = match_gain(epdir, ep, cam, t)                        # cams.<X>.color_ref_t: match every grab from this cam to one chosen frame
                        if mg: vf = mg + ("," + vf if vf else "")
                        sh(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.3f}", "-i", str(epdir / c["file"]), *(["-vf", vf] if vf else []), "-frames:v", "1", str(grab)])
                im = Image.open(grab).convert("RGB"); SW, SH = im.size
                sp = speakers.get(ln.get("who", ""), {})
                # crop centre / zoom: line overrides speaker overrides the face Gemini found in this cam (crop_9x16._guest_x/_y,
                # fractions -> pixels of the grab) overrides layout. speaker zoom may be a number or {layout: number}
                cr = c.get("crop_9x16", {})
                # the face to centre on: on the Jules cam (or any Jules line) it's the host's; otherwise the guest's
                is_host = ln.get("who", "").lower() in ("jules", "host") or cam == roles.get("jules")
                fx_, fy_ = ("_host_x", "_host_y") if is_host and cr.get("_host_x") is not None else ("_guest_x", "_guest_y")
                fcx = int(cr[fx_] * SW) if cr.get(fx_) is not None else SW // 2
                fcy = int(cr[fy_] * SH) if cr.get(fy_) is not None else int(SH * 0.42)
                face = None
                try:                                                   # where the face actually is in this grab (people lean and shift)
                    import faces as _F
                    face = _F.face_in_image(grab, cr.get(fx_), cr.get(fy_), other_x=cr.get("_guest_x") if is_host else cr.get("_host_x"))
                    if face: fcx, fcy = int(face[0] * SW), int(face[1] * SH)
                except Exception: pass
                if not ln.get("cam") and roles: sp = {k: v for k, v in sp.items() if k not in ("cx", "cy")}   # speaker cx/cy were measured on the master, not this single
                cx = ln.get("cx", sp.get("cx", fcx)); cy = ln.get("cy", sp.get("cy", fcy))
                spz = sp.get("zoom"); spz = spz.get(layout) if isinstance(spz, dict) else spz
                zoom = ln.get("zoom", spz if spz is not None else per.get("zoom", 1.0))
                fw, fh = per["frame_w"], per["frame_h"]
                # source crop with the frame's aspect, as large as fits, centred on the speaker
                ratio = fw / fh
                cw = min(SW, int(SH * ratio * zoom)); ch = int(cw / ratio)
                if ch > SH: ch = SH; cw = int(ch * ratio)
                # head size: when the face was found and nothing pinned a zoom, size the crop so the face is per.face_frac of the
                # frame width -- the same head size whatever camera the grab came from (a close-up B cam vs the wide master)
                face_px = int(face[2] * SW) if face else None
                if face_px and per.get("face_frac") and ln.get("zoom") is None and spz is None:
                    cw = max(int(SW * 0.3), min(SW, int(face_px / per["face_frac"]))); ch = int(cw / ratio)
                    if ch > SH: ch = SH; cw = int(ch * ratio)
                # the face sits at per.face_y of the frame height (upper third), not dead centre; then make sure the caption block
                # never lands on the face: raise the crop first, widen it if that is not enough
                face_y = per.get("face_y", 0.4)
                _d = ImageDraw.Draw(Image.new("RGB", (8, 8))); _f = ImageFont.truetype(font_path, per["font"])
                _n = len(wrap_balanced(_d, ln["text"], _f, fw - 2 * per["side_pad"])); cap_top = fh - per["bottom_pad"] - int(per["font"] * cv["line_height"]) * _n - 12
                chin_src = (face_px * 0.8) if face_px else int(SH * 0.08)         # face centre -> chin, in source px
                for _ in range(8):
                    y0 = min(max(0, cy - int(ch * face_y)), SH - ch); sc = fh / ch
                    chin = (cy - y0 + chin_src) * sc
                    if chin <= cap_top or not face: break
                    need = (chin - cap_top) / sc                                    # push the crop down (face up) while the face stays below 0.22
                    room = (cy - y0) - int(ch * 0.22)
                    if room > 0: y0 = min(y0 + int(min(need, room)), SH - ch); chin = (cy - y0 + chin_src) * sc
                    if chin <= cap_top or cw >= SW: break
                    cw = min(SW, int(cw * 1.12)); ch = int(cw / ratio)
                    if ch > SH: ch = SH; cw = int(ch * ratio)
                x0 = min(max(0, cx - cw // 2), SW - cw); y0 = min(max(0, y0), SH - ch)
                base = im.crop((x0, y0, x0 + cw, y0 + ch)).resize((fw, fh), Image.LANCZOS)
                for var in VARIANTS:
                    frame = base.copy(); draw = ImageDraw.Draw(frame)
                    font = ImageFont.truetype(font_path, per["font"])
                    txt = ln["text"]
                    lines_w = wrap_balanced(draw, txt, font, fw - 2 * per["side_pad"])
                    lh = int(per["font"] * cv["line_height"]); ty = fh - per["bottom_pad"] - lh * len(lines_w)
                    col = cv["colors"].get(ln.get("color", sp.get("color", "white")), "#FFFFFF")
                    bx = dict(cv.get("box") or {})
                    who_ = ln.get("who", "").lower(); who_ = "jules" if who_ == "host" else who_
                    boxed = var == "highlight"                     # text = nobody boxed; highlight = every line boxed
                    if boxed:
                        bx["color"] = hl_color; bx.setdefault("opacity", 1.0)
                        bx["text_color"] = readable_on(hl_color, bx.get("text_color") or "#FFFFFF")
                    stroke_ = bx.get("stroke", cv["stroke"]) if boxed else cv["stroke"]          # boxed lines can drop the outline (inline-code look)
                    shadow_ = bx.get("shadow", cv.get("shadow", True)) if boxed else cv.get("shadow", True)
                    if boxed and (bx.get("font_file") or bx.get("font")):                   # boxed speaker gets its own face/size (e.g. mono for Jules only)
                        font = ImageFont.truetype(font_file(bx.get("font_file") or cv.get("font_file") or STYLE["font_file_bold"]), bx.get("font", per["font"]))
                        lines_w = wrap_balanced(draw, txt, font, fw - 2 * per["side_pad"])
                        lh = int(bx.get("font", per["font"]) * cv["line_height"]); ty = fh - per["bottom_pad"] - lh * len(lines_w)
                    if boxed and bx.get("text_color"): col = bx["text_color"]            # e.g. brand yellow on a brand-blue chip
                    elif not boxed and bx.get("text_color") and who_ in [w.lower() for w in bx.get("speakers", [])]:
                        col = bx["text_color"]                     # text version: same caption colour the boxed speaker had, just no box
                    if boxed:
                        # translucent rectangle behind the caption block (inline-code look): one box per wrapped line
                        from PIL import ImageColor
                        rgb = ImageColor.getrgb(bx.get("color", "#FFFFFF")); alpha = int(255 * float(bx.get("opacity", 0.15)))
                        ov = Image.new("RGBA", frame.size, (0, 0, 0, 0)); od = ImageDraw.Draw(ov)
                        bpx, bpy, rad = bx.get("pad_x", 14), bx.get("pad_y", 8), bx.get("radius", 6)
                        asc, desc = font.getmetrics(); by = ty
                        for lw in lines_w:
                            tw = draw.textlength(lw, font=font); x = (fw - tw) / 2
                            od.rounded_rectangle((x - bpx, by - bpy, x + tw + bpx, by + asc + desc + bpy), radius=rad, fill=(*rgb, alpha))   # text top = by (PIL 'la' anchor)
                            by += lh
                        frame = Image.alpha_composite(frame.convert("RGBA"), ov).convert("RGB"); draw = ImageDraw.Draw(frame)
                    for lw in lines_w:
                        tw = draw.textlength(lw, font=font); x = (fw - tw) / 2
                        if shadow_: draw.text((x + 2, ty + 3), lw, font=font, fill=(0, 0, 0))
                        draw.text((x, ty), lw, font=font, fill=col, stroke_width=stroke_, stroke_fill=(0, 0, 0))
                        ty += lh
                    px, py = (0, k * (fh + gap)) if layout.startswith("stack") else (k * (fw + gap), 0)   # stack/stack3 go down, side goes across
                    canvases[var].paste(frame, (px, py))
            if logo_im is not None:
                lw_ = cv["logo_width"]; lh_ = int(logo_im.height * lw_ / logo_im.width)
                lg = logo_im.resize((lw_, lh_), Image.LANCZOS)
                if cv.get("logo_shadow"):                                  # off by default: the wordmark sits clean on the frame
                    sh_ = Image.new("RGBA", lg.size, (0, 0, 0, 0)); sh_.paste((0, 0, 0, 110), (0, 0), lg)
                    for canvas in canvases.values(): canvas.paste(sh_, (W - lw_ - cv["logo_pad"] + 2, cv["logo_pad"] + 3), sh_)
                for canvas in canvases.values(): canvas.paste(lg, (W - lw_ - cv["logo_pad"], cv["logo_pad"]), lg)
            name = f"SMYS_{ep_slug(ep)}_{kind}_{sid}_{slugify(s.get('slug', ''))}_{n // nper + 1:02d}.png"
            for var, canvas in canvases.items():
                canvas.save(out / var / name, optimize=True); made[var].append(out / var / name)
        print(f"set {sid} {s.get('slug','')}: {math.ceil(len(lines) / nper)} slides x 2 versions (text + highlight {hl_color}) ({layout}, {nper}/slide)")
    for var, files in made.items():
        if not files: continue
        thumbs = [Image.open(p).resize((270, 338)) for p in files]
        cols = min(6, len(thumbs)); rows = math.ceil(len(thumbs) / cols)
        sheet = Image.new("RGB", (cols * 276, rows * 344), "white")
        for i, t in enumerate(thumbs):
            sheet.paste(t, ((i % cols) * 276 + 3, (i // cols) * 344 + 3))
        sheet.save(out / f"_{cache_name}_contact_{var}.jpg", quality=85); print("contact sheet:", out / f"_{cache_name}_contact_{var}.jpg")


def cmd_convo(a):
    """Conversation carousels: convo.json -> carousel/{text,highlight}/SMYS_<Guest>_Convo_<id>_<slug>_<n>.png."""
    epdir = find_episode(a.episode); ep = load_ep(epdir)
    cf = epdir / "convo.json"
    if not cf.exists(): raise SystemExit("convo.json missing")
    render_sets(epdir, ep, json.load(open(cf)), a, kind="Convo", cache_name="convo")


# ----------------------------------------------------------------------------- status
def cmd_status(a):
    epdir = find_episode(a.episode); ep = load_ep(epdir)
    def count(p, pat): return len(list(p.glob(pat))) if p.exists() else 0
    print(f"{epdir.name}  guest={ep.get('guest')}  cams={list((ep.get('cams') or {}).keys())}  master={ep.get('master')}")
    print(f"  in/transcript {count(epdir/'in/transcript','*')}  in/photos {count(epdir/'in/photos','*.[jJpP]*')}  in/footage {count(epdir/'in/footage','*')}")
    print(f"  intake: {'done' if (epdir/'_work/intake.done').exists() else 'not run'}   words: {'yes' if (epdir/'_work/words.json').exists() else 'no'}")
    print(f"  cut_sheet: {'yes' if (epdir/'cut_sheet.json').exists() else 'no'}   quotes: {'yes' if (epdir/'quotes.json').exists() else 'no'}")
    print(f"  clips 9x16: {count(epdir/'clips/9x16','*.mp4')}   16x9: {count(epdir/'clips/16x9','*.mp4')}   carousel: {count(epdir/'carousel','*.png')}")


# ----------------------------------------------------------------------------- main
def cmd_doctor(a):
    """Check everything a render needs; exit 1 with a readable list if something is off. The launcher runs this."""
    probs, ok = [], []
    ff = ffbin("ffmpeg")
    try:
        out = sh([ff, "-hide_banner", "-filters"], capture=True)
        has = bool(re.search(r"\bass\b", out))
        (ok if has else probs).append(f"ffmpeg {ff}: " + ("has libass (captions)" if has else "NO libass — run: brew install ffmpeg-full"))
    except Exception as e:
        probs.append(f"ffmpeg not runnable: {e}")
    for mod, why in (("numpy", "sync + transcript"), ("faster_whisper", "transcript"), ("PIL", "carousel"), ("fastapi", "app"), ("pypdf", "PDF transcripts"), ("cv2", "face framing")):
        try: __import__(mod); ok.append(f"python: {mod}")
        except Exception as e: probs.append(f"python package {mod} missing ({why}) — re-run SMYS.command to reinstall, or: _toolkit/.venv-mac/bin/pip install {mod}")
    for var in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
        envf = ROOT / ".env"; have = os.environ.get(var) or (envf.exists() and any(l.startswith(var + "=") and len(l.split("=", 1)[1].strip()) > 8 for l in envf.read_text().splitlines()))
        (ok if have else probs).append(f"{var}: " + ("set" if have else f"missing — add to {envf}"))
    for f in ("LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf"):
        (ok if (TK / "fonts" / f).exists() else probs).append(f"font {f}" + ("" if (TK / "fonts" / f).exists() else " missing from _toolkit/fonts/"))
    try:
        t = ROOT / "episodes" / ".write_test"; t.write_text("x"); t.unlink(); ok.append("drive writable")
    except Exception as e: probs.append(f"drive not writable: {e}")
    for d in sorted((ROOT / "episodes").iterdir()):
        if not d.is_dir() or d.name.startswith(("_", ".")): continue
        f = d / "episode.json"
        if not f.exists(): probs.append(f"{d.name}: no episode.json (use + New episode, or copy _TEMPLATE/episode.json)"); continue
        try: e = json.load(open(f))
        except Exception as ex: probs.append(f"{d.name}: episode.json unreadable — {ex}"); continue
        if not e.get("guest"): probs.append(f"{d.name}: episode.json has no guest")
        if not e.get("slug"): e["slug"] = ep_slug(e); save_ep(d, e); ok.append(f"{d.name}: filled slug={e['slug']}")
        cs = d / "cut_sheet.json"
        if cs.exists():
            try: norm_sheet(json.load(open(cs)))
            except Exception as ex: probs.append(f"{d.name}: cut_sheet.json broken — {ex}")
        if e.get("cams") and e.get("master") in e["cams"]:
            try:                                                   # dry-run the crop filters: a render would die here first
                for L in e["cams"]:
                    for shot in ("wide", "zoom"):
                        for fmt in ("9x16", "16x9"): shot_filters(STYLE, e, L, shot, fmt, t=1.0, ep_dir=d)
            except Exception as ex: probs.append(f"{d.name}: crop/framing broken — {type(ex).__name__}: {ex}")
        q = d / "quotes.json"
        if q.exists():
            try: norm_quotes(json.load(open(q)))
            except Exception as ex: probs.append(f"{d.name}: quotes.json broken — {ex}")
    for line in ok: print("  ok  " + line)
    for line in probs: print("  !!  " + line)
    if probs: print(f"\n{len(probs)} problem(s) — fix these before rendering."); sys.exit(1)
    print("\nall good")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("doctor"); p.set_defaults(f=cmd_doctor)
    p = sp.add_parser("new"); p.add_argument("number"); p.add_argument("slug"); p.add_argument("guest", nargs="?"); p.add_argument("--company"); p.set_defaults(f=cmd_new)
    p = sp.add_parser("intake"); p.add_argument("episode"); p.add_argument("--retranscribe", action="store_true"); p.set_defaults(f=cmd_intake)
    p = sp.add_parser("plan"); p.add_argument("episode"); p.set_defaults(f=cmd_plan)
    p = sp.add_parser("cut"); p.add_argument("episode"); p.add_argument("--clip"); p.add_argument("--fmt", choices=["9x16", "16x9"]); p.add_argument("--force", action="store_true", help="ignore caches, re-encode everything"); p.set_defaults(f=cmd_cut)
    p = sp.add_parser("carousel"); p.add_argument("episode"); p.add_argument("--slide"); p.set_defaults(f=cmd_carousel)
    p = sp.add_parser("contact"); p.add_argument("episode"); p.set_defaults(f=cmd_contact)
    p = sp.add_parser("status"); p.add_argument("episode"); p.set_defaults(f=cmd_status)
    p = sp.add_parser("speakers"); p.add_argument("episode"); p.add_argument("--redo", action="store_true"); p.set_defaults(f=lambda a: (tag_speakers(find_episode(a.episode), load_ep(find_episode(a.episode)), force=a.redo), print("DONE speakers")))
    p = sp.add_parser("model"); p.add_argument("name", nargs="?"); p.set_defaults(f=cmd_model)
    p = sp.add_parser("locate"); p.add_argument("episode"); p.add_argument("phrases", nargs="+"); p.set_defaults(f=cmd_locate)
    p = sp.add_parser("convo"); p.add_argument("episode"); p.add_argument("--set"); p.add_argument("--highlight", help="#RRGGBB highlight colour for this render (not saved)"); p.set_defaults(f=cmd_convo)
    import steps; steps.register(sp)          # proxy · review · moments · pick · fix · qa · gemini  (steps.py)
    a = ap.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
