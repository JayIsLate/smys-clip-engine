"""
Extra smys.py steps: proxies, Gemini review/QA, and the merged moments list the app shows.

  smys.py proxy NN                720p proxies per cam in MASTER time, with the master-aligned mix as audio
  smys.py review NN               Gemini watches the proxy and proposes moments -> _work/gemini_moments.json
  smys.py moments NN              merge cut_sheet.json (Claude) + Gemini picks -> moments.json (what the app shows)
  smys.py pick NN --on 03,G2 --off 07   toggle moments in/out of the cut sheet (the app calls this)
  smys.py qa NN [--clip 04]       Gemini reviews rendered clips -> _work/qa/<file>.json + qa.json
  smys.py gemini models           list models the key can use
All resumable like the rest of the toolkit.
"""
import sys
import json, re, shutil, time
from pathlib import Path
import smys as S

GCFG = S.STYLE.get("gemini", {})
SHOW_RULES = """Formats we cut:
- Feature or Bug / Skill Issue: 9:16 + 16:9. Jules names a thing, the guest says FEATURE or BUG (or SKILL ISSUE) and explains. A rapid-fire run of several short verdicts makes one clip; a long single answer makes its own clip.
- Interview moments: 16:9 conversational (one take, sentence captions) + 9:16 quick cut. A strong first line, a complete thought, a clean out. 30-75 s.
- Hot takes and anything with a laugh, a confession or a concrete number travel best.
Avoid: setup without payoff, anything that needs context from earlier, moments where the guest is clearly off-mic, crew talk."""


# ----------------------------------------------------------------------------- proxy
def proxy_cfg():
    p = S.STYLE.get("proxy", {})
    return {"height": p.get("height", 720), "crf": p.get("crf", 28), "preset": p.get("preset", "veryfast"),
            "chunk_s": p.get("chunk_s", 120), "abr": p.get("abr", "96k"), "hw": p.get("hwaccel", "auto")}


def _videotoolbox():
    """True on a Mac whose ffmpeg has VideoToolbox (hardware decode + encode: several times faster than software)."""
    try:
        out = S.sh(["ffmpeg", "-hide_banner", "-encoders"], capture=True)
        return "h264_videotoolbox" in out
    except SystemExit:
        return False


def cmd_proxy(a):
    epdir = S.find_episode(a.episode); ep = S.load_ep(epdir)
    work = epdir / "_work"; pdir = work / "proxy"; pdir.mkdir(parents=True, exist_ok=True)
    log = open(work / "proxy.log", "a"); log.write(f"\n==== proxy {time.ctime()}\n")
    mix = work / "audio" / "mix48.wav"
    if not mix.exists():
        raise SystemExit("run intake first (needs _work/audio/mix48.wav)")
    cfg = proxy_cfg(); master = ep["master"]; mdur = ep["cams"][master]["duration"]
    hw = (cfg["hw"] == "videotoolbox") or (cfg["hw"] == "auto" and _videotoolbox())
    venc = ["-c:v", "h264_videotoolbox", "-b:v", "2500k", "-allow_sw", "1"] if hw else ["-c:v", "libx264", "-preset", cfg["preset"], "-crf", str(cfg["crf"])]
    print(f"proxy encoder: {'VideoToolbox (hardware)' if hw else 'libx264 (software)'}")
    cams = S.analysed_cams(ep) if not a.cam else [a.cam]           # role singles (Jules / Guest) are never proxied or watched
    chunk = cfg["chunk_s"]; n = int(mdur // chunk) + 1
    for L in cams:
        final = work / f"proxy_{L}.mp4"
        if final.exists():
            continue
        c = ep["cams"][L]; src = epdir / c["file"]; off = ep["sync"][L]["offset"]  # cam_time = master_time + off
        parts = []
        for i in range(n):
            t0 = i * chunk; t1 = min(mdur, t0 + chunk)
            if t1 - t0 < 0.5:
                continue
            part = pdir / f"{L}_{i:03d}.mp4"; parts.append(part)
            if part.exists():
                continue
            if S.out_of_time(45):
                S.resume(f"proxy {L}: chunk {i+1}/{n} and later pending")
            cs, ce = t0 + off, t1 + off                       # this master window in camera time
            vf = f"scale=-2:{cfg['height']},fps={S.FPS_N}/{S.FPS_D}"
            if ce <= 0 or cs >= c["duration"]:                # camera has nothing here: black
                vin = ["-f", "lavfi", "-i", f"color=c=black:s=1280x{cfg['height']}:r={S.FPS_N}/{S.FPS_D}", "-t", f"{t1-t0:.3f}"]
                vmap = "0:v"
            else:
                ss = max(0.0, cs); lead = ss - cs             # black needed before the camera starts
                vin = ["-ss", f"{ss:.3f}", "-t", f"{(t1-t0)-lead:.3f}", "-i", str(src)]   # software decode (VideoToolbox decode drops frames on these Sony files); hardware encode below
                vf = f"{vf},tpad=start_duration={lead:.3f}:color=black" if lead > 0.001 else vf
                vf += f",tpad=stop_duration={max(0.0,(ce - c['duration'])):.3f}:color=black" if ce > c["duration"] else ""
                vmap = "0:v"
            cmd = ["ffmpeg", "-v", "error", "-y", *vin, "-ss", f"{t0:.3f}", "-t", f"{t1-t0:.3f}", "-i", str(mix),
                   "-map", vmap, "-map", "1:a", "-vf", vf, *venc, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", cfg["abr"], "-ac", "1", "-movflags", "+faststart", "-shortest", str(part.with_suffix(".part.mp4"))]
            S.sh(cmd, log=log); part.with_suffix(".part.mp4").rename(part)
            print(f"proxy {L}: {i+1}/{n}  {S.ts(t0)}–{S.ts(t1)}")
        lst = pdir / f"{L}.txt"; lst.write_text("".join(f"file '{p.name}'\n" for p in parts))
        S.sh(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", "-movflags", "+faststart", str(final)], log=log)
        print(f"proxy {L}: {final.name}  {final.stat().st_size/1e9:.2f} GB")
        for p in parts: p.unlink(missing_ok=True)
    # Gemini segments: the master proxy in <= segment_s pieces (stream copy)
    seg_s = GCFG.get("segment_s", 300); ov = GCFG.get("overlap_s", 15); gdir = work / "gemini"; gdir.mkdir(exist_ok=True)
    src = work / f"proxy_{master}.mp4"
    segs = []
    for f in gdir.glob("seg_*.mp4"): f.unlink()                 # segment plan may have changed
    for i in range(int(mdur // seg_s) + 1):
        t0 = max(0.0, i * seg_s - (ov if i else 0)); t1 = min(mdur, i * seg_s + seg_s)
        if t1 - t0 < 1 or (i and i * seg_s >= mdur): continue
        seg = gdir / f"seg_{master}_{i:02d}.mp4"; segs.append({"file": str(seg.relative_to(epdir)), "start": round(t0, 2), "end": round(t1, 2)})
        if not seg.exists():
            S.sh(["ffmpeg", "-v", "error", "-y", "-ss", f"{t0:.3f}", "-t", f"{t1-t0:.3f}", "-i", str(src), "-c", "copy", "-movflags", "+faststart", str(seg)], log=log)
    json.dump(segs, open(gdir / "segments.json", "w"), indent=1)
    (work / "proxy.done").write_text(time.ctime())
    print(f"DONE proxy: {len(segs)} Gemini segment(s). next: smys.py review {epdir.name}")


# ----------------------------------------------------------------------------- gemini
def _gem(epdir, logname):
    from gemini import Gemini, load_key
    work = epdir / "_work"; (work / "gemini").mkdir(parents=True, exist_ok=True)
    log = open(work / "gemini" / logname, "a"); log.write(f"\n==== {time.ctime()}\n")
    return Gemini(load_key(S.ROOT), GCFG, work, log, budget_left=lambda: S.BUDGET - (time.time() - S.T0))


def cmd_gemini(a):
    if a.what == "models":
        from gemini import Gemini, load_key
        g = Gemini(load_key(S.ROOT), GCFG)
        names = sorted(g.list_models()); print("\n".join(names))
        print("\nconfigured:", GCFG.get("model", "auto"), "->", g.resolve_model())


def cmd_review(a):
    epdir = S.find_episode(a.episode); ep = S.load_ep(epdir); work = epdir / "_work"
    segs_f = work / "gemini" / "segments.json"
    if not segs_f.exists():
        raise SystemExit("run proxy first")
    segs = json.load(open(segs_f)); out_f = work / "gemini_moments.json"
    done = json.load(open(out_f)) if out_f.exists() and not a.redo else {"segments": {}, "moments": []}
    transcript = (work / "transcript_timed.txt").read_text(); markers = (work / "markers.txt").read_text() if (work / "markers.txt").exists() else ""
    if a.dry_run:
        from gemini import DEFAULTS
        cfg = {**DEFAULTS, **GCFG}; secs = sum(s["end"] - s["start"] for s in segs)
        print(f"model {cfg['model']}: {len(segs)} segment(s), {secs/60:.1f} min of video at {cfg['fps']} fps "
              f"≈ {int(secs*cfg['fps']*258/1000)}k video tokens + {len(transcript)//4//1000}k transcript tokens per segment"); return
    g = _gem(epdir, "review.log")
    import claude_ai as _C; C_notes = _C.producer_notes(epdir)
    if C_notes: C_notes = "PRODUCER NOTES (the producer already wants these moments — find their exact in/out points and flag them):\n" + C_notes
    for s in segs:
        if s["file"] in done["segments"]:
            continue
        print(f"segment {s['file']}  master {S.ts(s['start'])}–{S.ts(s['end'])}  [watching {S.ts(s['start'])} → {S.ts(s['end'])} of {S.ts(ep['cams'][ep['master']]['duration'])}]", flush=True)
        up = g.upload(epdir / s["file"])
        if up is None:
            json.dump(done, open(out_f, "w"), indent=1); S.resume("upload in progress")
        if S.out_of_time(90):
            json.dump(done, open(out_f, "w"), indent=1); S.resume("segment analysis pending")
        ms = g.find_moments(up, transcript, (C_notes + "\n" + markers) if C_notes else markers, 0, s["end"] - s["start"], s["start"], f"{ep.get('guest')} ({ep.get('company','')})", SHOW_RULES)
        for i, m in enumerate(ms):
            m["id"] = f"G{len(done['moments']) + i + 1}"
        done["moments"] += ms; done["segments"][s["file"]] = {"at": time.ctime(), "n": len(ms), "model": g.cfg["model"]}
        try:                                                      # who is talking, same upload
            tr = g.speaker_turns(up, s["end"] - s["start"], f"{ep.get('guest')}")
            done.setdefault("turns", {})[s["file"]] = [{"start": round(s["start"] + float(t["start"]), 2), "end": round(s["start"] + float(t["end"]), 2), "who": t["who"]} for t in tr]
        except SystemExit as e:
            print(f"  (speaker turns failed for this segment: {e})")
        json.dump(done, open(out_f, "w"), indent=1)
        print(f"  {len(ms)} moments  [watched up to {S.ts(s['end'])} of {S.ts(ep['cams'][ep['master']]['duration'])}]", flush=True)
    apply_turns(epdir, ep, done.get("turns", {}))
    print(f"DONE review: {len(done['moments'])} Gemini moments -> _work/gemini_moments.json. next: smys.py moments {epdir.name}")
    merge_moments(epdir, ep)


def apply_turns(epdir, ep, by_segment):
    """Flatten per-segment turns into _work/turns.json (host|guest, merged, overlaps from the 15 s segment overlap resolved)
    and stamp `who` on every word of _work/words.json when the episode has no lav (a lav's level test is more exact)."""
    work = epdir / "_work"
    turns = sorted((t for ts in by_segment.values() for t in ts if t.get("end", 0) > t.get("start", 0)), key=lambda t: t["start"])
    out, last = [], None
    for t in turns:
        who = {"host": "host", "guest": "guest", "both": "guest"}.get(t["who"])
        if who is None: continue                                   # silence: carry the previous speaker
        st, en = t["start"], t["end"]
        if out and st < out[-1]["end"]: st = out[-1]["end"]           # segment overlap: first segment wins
        if en <= st: continue
        if out and out[-1]["who"] == who and st - out[-1]["end"] < 0.6: out[-1]["end"] = en
        else: out.append({"start": st, "end": en, "who": who})
    json.dump({"turns": out, "at": time.ctime()}, open(work / "turns.json", "w"), indent=1)
    n_host = sum(t["end"] - t["start"] for t in out if t["who"] == "host"); n_all = sum(t["end"] - t["start"] for t in out) or 1
    print(f"turns: {len(out)} speaker turns · host {100 * n_host / n_all:.0f}% of talk")
    has_lav = ep.get("audio", {}).get("use") not in (None, ep.get("master"))
    wf = work / "words.json"
    if out and wf.exists() and not has_lav:
        words = json.load(open(wf)); i = 0
        for w in words:
            m = (w["s"] + w["e"]) / 2
            while i < len(out) - 1 and out[i]["end"] < m: i += 1
            t = out[i]
            w["who"] = t["who"] if t["start"] - 0.3 <= m <= t["end"] + 0.3 else (w.get("who") or "guest")
        json.dump(words, open(wf, "w"))
        print(f"words: {sum(w.get('who') == 'host' for w in words)} host / {len(words)} stamped from turns")
    return out


def cmd_turns(a):
    """Redo just the speaker turns from the cached Gemini review (or re-ask per segment with --redo)."""
    epdir = S.find_episode(a.episode); ep = S.load_ep(epdir); work = epdir / "_work"
    out_f = work / "gemini_moments.json"; done = json.load(open(out_f)) if out_f.exists() else {"segments": {}, "moments": []}
    segs_f = work / "gemini" / "segments.json"
    if a.redo or not done.get("turns"):
        if not segs_f.exists(): raise SystemExit("run proxy first")
        g = _gem(epdir, "review.log"); done.setdefault("turns", {})
        for s in json.load(open(segs_f)):
            if s["file"] in done["turns"] and not a.redo: continue
            up = g.upload(epdir / s["file"])
            if up is None: json.dump(done, open(out_f, "w"), indent=1); S.resume("upload in progress")
            if S.out_of_time(60): json.dump(done, open(out_f, "w"), indent=1); S.resume("turns pending")
            tr = g.speaker_turns(up, s["end"] - s["start"], f"{ep.get('guest')}")
            done["turns"][s["file"]] = [{"start": round(s["start"] + float(t["start"]), 2), "end": round(s["start"] + float(t["end"]), 2), "who": t["who"]} for t in tr]
            json.dump(done, open(out_f, "w"), indent=1); print(f"  turns for {s['file']}: {len(tr)}", flush=True)
    apply_turns(epdir, ep, done.get("turns", {}))
    print("DONE turns")


# ----------------------------------------------------------------------------- shots (edited sources: a crop per shot, not per file)
def _scene_times(video, thresh, log):
    import subprocess
    r = subprocess.run([S.ffbin("ffmpeg"), "-v", "info", "-i", str(video), "-vf", f"select='gt(scene,{thresh})',showinfo", "-an", "-f", "null", "-"], capture_output=True, text=True)
    if log: log.write(f"$ scene detect {video}\n")
    return sorted(float(m) for m in re.findall(r"pts_time:\s*([0-9.]+)", r.stderr))


def cmd_shots(a):
    """Edited source (a rough cut): find the cuts, grab one frame per shot, ask Gemini who is where -> _work/shots_<cam>.json.
    Rendering then crops each segment by the shot it sits in. Skipped automatically for locked-off cameras (few cuts)."""
    epdir = S.find_episode(a.episode); ep = S.load_ep(epdir); work = epdir / "_work"
    L = a.cam or ep["master"]; c = ep["cams"][L]
    src = work / f"proxy_{L}.mp4"
    if not src.exists(): src = epdir / c["file"]
    out_f = work / f"shots_{L}.json"
    if out_f.exists() and not a.redo and not (json.load(open(out_f)) or {}).get("_in_progress"):
        print(f"DONE shots: {out_f.name} exists (use --redo)"); return
    if a.redo: json.dump({"cam": L, "edited": False, "shots": [], "_in_progress": True}, open(out_f, "w"))   # a half-done redo resumes without --redo
    log = open(work / "gemini" / "shots.log", "a") if (work / "gemini").exists() else None
    dur = c["duration"]; thresh = float(S.STYLE.get("shots", {}).get("scene_threshold", 0.3)); min_len = float(S.STYLE.get("shots", {}).get("min_len", 0.8))
    cuts = _scene_times(src, thresh, log)
    bounds = [0.0]
    for t in cuts:
        if t - bounds[-1] >= min_len: bounds.append(round(t, 2))
    if dur - bounds[-1] < min_len and len(bounds) > 1: bounds.pop()
    bounds.append(round(dur, 2))
    shots = [{"n": i + 1, "start": bounds[i], "end": bounds[i + 1]} for i in range(len(bounds) - 1)]
    print(f"cam {L}: {len(shots)} shot(s) from {len(cuts)} scene change(s)")
    if len(shots) < int(S.STYLE.get("shots", {}).get("min_shots", 6)):
        json.dump({"cam": L, "edited": False, "shots": []}, open(out_f, "w"), indent=1)
        print("DONE shots: looks like a locked-off camera — per-file framing applies"); return
    # one frame per shot (midpoint), 8 per strip, labelled
    sdir = work / "shots"; sdir.mkdir(exist_ok=True)
    if a.redo and (sdir / "partial.json").exists(): (sdir / "partial.json").write_text("{}")
    pf = sdir / "partial.json"; res = {int(k): v for k, v in json.load(open(pf)).items()} if pf.exists() and not a.redo else {}
    strips = []
    for k in range(0, len(shots), 8):
        grp = shots[k:k + 8]; ins = []; fc = []
        for i, sh_ in enumerate(grp):
            t = (sh_["start"] + sh_["end"]) / 2
            ins += ["-ss", f"{t:.2f}", "-i", str(src)]
            fc.append(f"[{i}:v]scale=480:-2,drawtext=text='{sh_['n']}':x=10:y=10:fontsize=36:fontcolor=white:box=1:boxcolor=black@0.6[f{i}]")
        fc.append("".join(f"[f{i}]" for i in range(len(grp))) + (f"hstack={len(grp)}[o]" if len(grp) > 1 else "null[o]"))
        strip = sdir / f"strip_{k // 8:03d}.jpg"
        if not strip.exists() or a.redo:
            S.sh(["ffmpeg", "-v", "error", "-y", *ins, "-filter_complex", ";".join(fc), "-map", "[o]", "-frames:v", "1", "-q:v", "4", str(strip)], log=log)
        strips.append((strip, [x["n"] for x in grp]))
    g = _gem(epdir, "shots.log")
    todo = [st_ for st_ in strips if any(n not in res for n in st_[1])]
    for k in range(0, len(todo), 2):                         # 2 strips (16 frames) per call keeps the JSON short enough to come back whole
        if S.out_of_time(45): S.resume(f"shots: {len(res)} of {len(shots)} frames framed")
        for r in g.shot_framing(todo[k:k + 2], f"{ep.get('guest')}"):
            try: res[int(r["frame"])] = r
            except Exception: pass
        json.dump(res, open(pf, "w"))
        print(f"  framed {len(res)}/{len(shots)} shots", flush=True)
    W, H = c["w"], c["h"]
    def frac(v, full, default):
        try: v = float(v)
        except Exception: return default
        if v < 0: return None
        if v > 1: v = v / (480 if v <= 480 and full > 480 else full)      # Gemini sometimes answers in pixels (strip frame is 480 wide)
        return round(max(0.0, min(1.0, v)), 3)
    for sh_ in shots:
        r = res.get(sh_["n"]) or {}
        sh_["kind"] = r.get("kind", "other") if r.get("kind") in ("guest", "host", "two_shot", "screen", "other") else "other"
        sh_["guest_x"] = frac(r.get("guest_x", 0.5), W, 0.5) or 0.5; sh_["guest_y"] = frac(r.get("guest_y", 0.42), H, 0.42) or 0.42
        sh_["host_x"] = frac(r.get("host_x", -1), W, None)
    json.dump({"cam": L, "edited": True, "model": g.cfg["model"], "at": time.ctime(), "shots": shots}, open(out_f, "w"), indent=1)
    kinds = {}
    for sh_ in shots: kinds[sh_["kind"]] = kinds.get(sh_["kind"], 0) + 1
    print(f"DONE shots: {len(shots)} shots framed -> {out_f.name}  {kinds}")


# ----------------------------------------------------------------------------- framing (Gemini sets the 9:16 crop per cam)
def cmd_framing(a):
    epdir = S.find_episode(a.episode); ep = S.load_ep(epdir); work = epdir / "_work"
    strips = {L: work / f"frames_{L}.jpg" for L in ep.get("cams", {}) if (work / f"frames_{L}.jpg").exists()}   # singles too: their face position places carousel crops
    if not strips:
        raise SystemExit("no frame strips yet — run intake")
    if all(ep["cams"][L].get("crop_9x16", {}).get("_by") == "gemini" for L in strips) and not a.redo:
        print("DONE framing: already set (use --redo to redo)"); return
    g = _gem(epdir, "framing.log")
    out = g.framing(strips, f"{ep.get('guest')}")
    for r in out:
        L = str(r.get("cam", "")).strip().upper()[-1:]
        c = ep["cams"].get(L)
        if not c: continue
        cw = c["crop_9x16"]["w"]; W = c["w"]
        x = int(round(r["guest_x"] * W - cw / 2)); x = max(0, min(W - cw, x))
        hx, hy = r.get("host_x", -1), r.get("host_y", -1)
        c["crop_9x16"] = {"x": x, "w": cw, "_by": "gemini", "_guest_x": round(r["guest_x"], 3), "_guest_y": round(r["guest_y"], 3),
                          "_host_x": round(hx, 3) if hx is not None and hx >= 0 else None, "_host_y": round(hy, 3) if hy is not None and hy >= 0 else None}
        kind = "static" if r["static"] else "roaming"
        c["role"] = ("wide (static)" if L == ep["master"] else ("alt" if r["static"] else "roaming handheld — framing varies, do not use for 'cams' cuts")) + f" · {r['people']} in frame"
        c["_framing_note"] = r.get("notes", "")
        print(f"cam {L}: guest at x={r['guest_x']:.2f}, host at x={hx if hx is not None else -1:.2f} → crop x={x} · {kind} · {r['people']} in frame · {r.get('notes','')}")
    S.save_ep(epdir, ep)
    print("DONE framing")
    import argparse
    if len(ep.get("cams", {})) == 1 and (work / f"proxy_{ep['master']}.mp4").exists():
        cmd_shots(argparse.Namespace(episode=epdir.name, cam=None, redo=a.redo))


# ----------------------------------------------------------------------------- moments (merge)
def _span(c):
    rs = c.get("ranges") or []
    return (rs[0][0], rs[-1][1]) if rs else (None, None)


def _overlap(a, b):
    lo, hi = max(a[0], b[0]), min(a[1], b[1])
    return max(0.0, hi - lo) / max(1e-6, min(a[1] - a[0], b[1] - b[0]))


def merge_moments(epdir, ep=None):
    """moments.json = every clip in cut_sheet.json (picked unless skip) + every Gemini moment not already covered."""
    ep = ep or S.load_ep(epdir)
    cs = S.norm_sheet(json.load(open(epdir / "cut_sheet.json"))) if (epdir / "cut_sheet.json").exists() else {"clips": [], "extras": []}
    gm = json.load(open(epdir / "_work" / "gemini_moments.json")) if (epdir / "_work" / "gemini_moments.json").exists() else {"moments": []}
    rendered = ep.get("rendered", {})
    out = []
    for c in cs.get("clips", []):
        s, e = _span(c)
        if s is None and c.get("start_quote"):
            s = e = None
        m = {"id": str(c["id"]).zfill(2), "start": s, "end": e, "len": round(sum(b - a for a, b in c.get("ranges", [])), 1) if c.get("ranges") else None,
             "quote": c.get("hook", c.get("slug")), "slug": c.get("slug"), "kind": c.get("kind", "interview"), "why": c.get("_check") or c.get("why", ""),
             "verdicts": [{"topic": o.get("topic"), "verdict": o.get("verdict")} for o in c.get("overlays", [])],
             "fixes": c.get("fixes"), "picked": not c.get("skip"), "sources": ["claude"], "rendered": str(c["id"]).zfill(2) in rendered}
        if s is not None:
            for g in gm.get("moments", []):
                if _overlap((s, e), (g["start"], g["end"])) >= 0.5:
                    m["sources"].append("gemini"); g["_covered"] = m["id"]
                    m["gemini"] = {"why": g.get("why"), "energy": g.get("energy"), "visual": g.get("visual"), "verdict_at": g.get("verdict_at"), "cam": g.get("cam")}
                    if g.get("verdict_at") and c.get("overlays"):
                        vf = c["overlays"][0].get("verdict_from")
                        if vf and abs(vf - g["verdict_at"]) > 1.0:
                            m["gemini"]["note"] = f"Gemini hears the verdict at {S.ts(g['verdict_at'])}, cut sheet has {S.ts(vf)}"
                    break
        out.append(m)
    for x in cs.get("extras", []):
        if x.get("from") is not None:
            m = {"id": f"X{len([o for o in out if o['id'].startswith('X')])+1}", "start": x["from"], "end": x["to"], "len": round(x["to"] - x["from"], 1),
                 "quote": x.get("hook"), "kind": "interview", "why": x.get("why", ""), "picked": False, "sources": ["claude"], "extra": True}
            for g in gm.get("moments", []):
                if not g.get("_covered") and _overlap((m["start"], m["end"]), (g["start"], g["end"])) >= 0.5:
                    m["sources"].append("gemini"); g["_covered"] = m["id"]
                    m["gemini"] = {"why": g.get("why"), "energy": g.get("energy"), "visual": g.get("visual")}; break
            out.append(m)
    for g in gm.get("moments", []):
        if g.get("_covered"):
            continue
        out.append({"id": g["id"], "start": g["start"], "end": g["end"], "len": round(g["end"] - g["start"], 1), "quote": g.get("quote"),
                    "kind": g.get("kind", "interview"), "why": g.get("why", ""), "picked": False, "sources": ["gemini"],
                    "verdicts": [{"topic": g.get("topic"), "verdict": g.get("verdict")}] if g.get("verdict") and g.get("verdict") != "NONE" else [],
                    "gemini": {"energy": g.get("energy"), "visual": g.get("visual"), "verdict_at": g.get("verdict_at"), "cam": g.get("cam")}})
    out.sort(key=lambda m: (m["start"] if m["start"] is not None else 1e9))
    json.dump({"generated": time.ctime(), "moments": out}, open(epdir / "moments.json", "w"), indent=1)
    return out


def cmd_moments(a):
    epdir = S.find_episode(a.episode)
    ms = merge_moments(epdir)
    for m in ms:
        tag = "+".join(m["sources"]); pk = "x" if m["picked"] else " "
        print(f"[{pk}] {m['id']:>3} {S.ts(m['start']) if m['start'] is not None else '  --  '} {str(m.get('len') or ''):>6}  {tag:13s} {m['quote']}")
    print(f"DONE moments: {len(ms)} ({sum(m['picked'] for m in ms)} picked) -> moments.json")


def cmd_pick(a):
    """Turn moments on/off. A Gemini moment turned on becomes a new clip in cut_sheet.json with the next free id."""
    epdir = S.find_episode(a.episode); ep = S.load_ep(epdir)
    csf = epdir / "cut_sheet.json"; cs = S.norm_sheet(json.load(open(csf))) if csf.exists() else {"clips": [], "extras": []}
    ms = {m["id"]: m for m in merge_moments(epdir, ep)}
    on = [x.strip() for x in (a.on or "").split(",") if x.strip()]; off = [x.strip() for x in (a.off or "").split(",") if x.strip()]
    used = [int(str(c["id"])) for c in cs["clips"] if str(c["id"]).isdigit()]
    for mid in on:
        m = ms.get(mid) or ms.get(mid.zfill(2))
        if not m: print(f"unknown moment {mid}"); continue
        if mid.isdigit():                                   # an existing clip: un-skip it
            for c in cs["clips"]:
                if str(c["id"]).zfill(2) == mid.zfill(2): c.pop("skip", None)
            continue
        nid = f"{max(used + [0]) + 1:02d}"; used.append(int(nid))
        clip = {"id": nid, "slug": S.slugify(" ".join((m.get("quote") or "Moment").split()[:4])).replace("-", ""), "kind": m.get("kind", "interview"),
                "hook": m.get("quote"), "ranges": [[round(m["start"], 1), round(m["end"], 1)]], "_from": mid}
        if clip["kind"] == "interview":
            clip["presets"] = {"16x9": "twitter", "9x16": "default"}
        elif m.get("verdicts"):
            v = m["verdicts"][0]; va = (m.get("gemini") or {}).get("verdict_at") or m["start"] + 3
            clip["overlays"] = [{"topic": v.get("topic") or "", "verdict": v.get("verdict") or "FEATURE", "from": round(m["start"], 1), "verdict_from": round(va, 1), "to": round(m["end"], 1)}]
        cs["clips"].append(clip); print(f"added clip {nid} from {mid}: {clip['hook']}")
        if m.get("extra"):
            cs["extras"] = [x for x in cs.get("extras", []) if abs(x.get("from", -1) - m["start"]) > 0.01]
    for mid in off:
        for c in cs["clips"]:
            if str(c["id"]).zfill(2) == mid.zfill(2): c["skip"] = True; print(f"clip {mid} skipped")
    json.dump(cs, open(csf, "w"), indent=1, ensure_ascii=False)
    merge_moments(epdir, ep); print("DONE pick")


def cmd_fix(a):
    """smys.py fix NN --clip 04 "chachapiti → ChatGPT, assistance → assistants"  (replaces the clip's dict fixes)"""
    epdir = S.find_episode(a.episode); csf = epdir / "cut_sheet.json"; cs = json.load(open(csf))
    pairs = {}
    for part in re.split(r"[,;\n]+", a.fixes or ""):
        if "→" in part or "->" in part:
            k, v = re.split(r"→|->", part, 1); pairs[k.strip().lower()] = v.strip()
    for c in cs["clips"]:
        if str(c["id"]).zfill(2) == str(a.clip).zfill(2):
            old = c.get("fixes")
            keep = old if isinstance(old, list) else []          # positional fixes [{"at":..,"text":..}] are kept
            c["fixes"] = pairs if not keep else (keep + ([pairs] if pairs else []))
            if isinstance(old, dict) and keep == []: c["fixes"] = pairs
            print(f"clip {a.clip} fixes: {c['fixes']}")
    json.dump(cs, open(csf, "w"), indent=1, ensure_ascii=False); print("DONE fix")


# ----------------------------------------------------------------------------- beats (Gemini places the punch-ins)
def cmd_beats(a):
    """For each clip (or --clip NN): Gemini watches the clip's stretch of the master proxy and returns the beats where the framing
    should change (zoom on punchlines/laughs/looks, wide for gestures/questions). -> _work/beats/<id>.json, used by plan_shots."""
    epdir = S.find_episode(a.episode); ep = S.load_ep(epdir); work = epdir / "_work"
    proxy = work / f"proxy_{ep['master']}.mp4"
    if not proxy.exists():
        raise SystemExit("no master proxy yet — run proxy (Ask Gemini) first")
    cs = S.norm_sheet(json.load(open(epdir / "cut_sheet.json"))); words = json.load(open(work / "words.json"))
    bdir = work / "beats"; bdir.mkdir(exist_ok=True)
    g = _gem(epdir, "beats.log")
    up = None
    for clip in cs["clips"]:
        cid = str(clip["id"]).zfill(2)
        if a.clip and cid != str(a.clip).zfill(2): continue
        if clip.get("skip") or not clip.get("ranges"): continue
        if (clip.get("cuts") or S.STYLE["edit"]["default_cuts"]) not in ("alternate", "cams-zoom"): continue     # wide-only presets have no punch-ins
        key = json.dumps(clip["ranges"]); bf = bdir / f"{cid}.json"
        if bf.exists() and not a.redo and json.load(open(bf)).get("ranges_key") == key:
            continue
        if up is None:
            up = g.upload(proxy)
            if up is None: S.resume("proxy upload in progress")
        if S.out_of_time(60): S.resume(f"beats pending from clip {cid}")
        s0, e0 = clip["ranges"][0][0], clip["ranges"][-1][1]
        ws = [w for w in words if s0 <= w["s"] <= e0]
        words_txt = " ".join(f"[{w['s']-s0:.1f}]{w['w']}" if i % 8 == 0 else w["w"] for i, w in enumerate(ws))[:6000]
        beats = g.beats(up, s0, e0, 0.0, words_txt, f"{ep.get('guest')}")
        # drop beats that fall in cut-out gaps between ranges
        keep = [b for b in beats if any(r[0] - 0.3 <= b["at"] <= r[1] + 0.3 for r in clip["ranges"])]
        json.dump({"clip": cid, "ranges_key": key, "model": g.cfg["model"], "at": time.ctime(), "beats": keep}, open(bf, "w"), indent=1)
        print(f"clip {cid}: {len(keep)} beats — " + ", ".join(f"{S.ts(b['at'])} {b['shot']} ({b['kind']})" for b in keep))
    print("DONE beats")


# ----------------------------------------------------------------------------- qa
def cmd_qa(a):
    epdir = S.find_episode(a.episode); ep = S.load_ep(epdir); work = epdir / "_work"
    qdir = work / "qa"; qdir.mkdir(parents=True, exist_ok=True)
    g = _gem(epdir, "qa.log")
    st = S.STYLE
    rules = ("Captions: white bold sans, black outline, 2-3 words per card for Feature/Bug; sentence-length soft-shadow captions for the "
             "16:9 conversational preset. Pauses > 0.12 s and fillers are cut, so quick jump cuts are intended; a cut that lands mid-word is not. "
             "Shots alternate wide / 87% punch-in roughly every 3 s on speech boundaries. Header pill FEATURE OR BUG?, topic tag black, verdict tag "
             "green FEATURE / red BUG appears when the guest says the verdict. Loudness -14 LUFS. 9:16 is a 1215-wide crop: the guest must stay centred.")
    files = []
    for fmt in ("9x16", "16x9"):
        for f in sorted((epdir / "clips" / fmt).glob("SMYS_*.mp4")) if (epdir / "clips" / fmt).exists() else []:
            if f.name.endswith("_NoCaptions.mp4") or f.name.endswith(".part.mp4"): continue
            if a.clip and f"_{str(a.clip).zfill(2)}_" not in f.name: continue
            files.append((fmt, f))
    summary = json.load(open(work / "qa.json")) if (work / "qa.json").exists() else {}
    for fmt, f in files:
        key = f.name; sig = f"{f.stat().st_size}:{int(f.stat().st_mtime)}"
        if summary.get(key, {}).get("sig") == sig and not a.redo:
            continue
        if S.out_of_time(60): json.dump(summary, open(work / "qa.json", "w"), indent=1); S.resume(f"qa pending from {f.name}")
        print(f"qa {fmt} {f.name}")
        up = g.upload(f)
        if up is None: json.dump(summary, open(work / "qa.json", "w"), indent=1); S.resume("upload in progress")
        srt = f.with_suffix(".srt"); srt_txt = srt.read_text() if srt.exists() else "(no srt)"
        m = re.search(r"_(FeatureBug|SkillIssue|Clip)_(\d+)_", f.name); kind = {"FeatureBug": "featurebug", "SkillIssue": "skillissue"}.get(m.group(1) if m else "", "interview")
        r = g.review_clip(up, srt_txt, rules, fmt, kind)
        r.update({"sig": sig, "fmt": fmt, "clip": m.group(2) if m else None, "at": time.ctime(), "model": g.cfg["model"]})
        json.dump(r, open(qdir / (f.stem + ".json"), "w"), indent=1); summary[key] = r
        json.dump(summary, open(work / "qa.json", "w"), indent=1)
        print(f"  {'OK' if r['ok'] else 'NOTES'}: {r['summary']}")
        for n in r["notes"]: print(f"    [{n['severity']}] {S.ts(n['at'])} {n['issue']} -> {n['fix']}")
    print(f"DONE qa: {len(files)} clip files reviewed -> _work/qa.json")


# ----------------------------------------------------------------------------- write (Claude as first editor)
def cmd_write(a):
    import claude_ai as C
    epdir = S.find_episode(a.episode); ep = S.load_ep(epdir); work = epdir / "_work"
    if not (work / "transcript_timed.txt").exists():
        raise SystemExit("run intake first (needs the timed transcript)")
    csf, qf = epdir / "cut_sheet.json", epdir / "quotes.json"
    have_cs = csf.exists() and (json.load(open(csf)).get("clips"))
    if have_cs and qf.exists() and not a.redo:
        print("cut_sheet.json and quotes.json already exist (use --redo to rewrite)"); return
    log = open(work / "write.log", "a"); log.write(f"\n==== write {time.ctime()}\n")
    key = C.load_key(S.ROOT); cfg = S.STYLE.get("claude", {})
    delivered = C.delivered_transcripts(epdir)
    photos = sorted(f.name for f in (epdir / "in" / "photos").iterdir() if f.is_file() and not f.name.startswith(".")) if (epdir / "in" / "photos").exists() else []
    existing = [str(c["id"]).zfill(2) for c in (json.load(open(csf)).get("clips", []) if csf.exists() else [])] if not a.redo else []
    want_q = a.redo or not qf.exists()
    print(f"claude: {len(delivered)} delivered transcript(s), {len(photos)} photos, {'rewriting' if a.redo else 'writing'} cut sheet{' + quotes' if want_q else ''}")
    prompt = C.build_prompt(ep, (work / "transcript_timed.txt").read_text(), (work / "markers.txt").read_text() if (work / "markers.txt").exists() else "", delivered, photos, existing, want_q, C.producer_notes(epdir))
    out = C.extract_json(C.ask(key, cfg, C.SYSTEM, prompt, log))
    cs = out.get("cut_sheet") or {}
    for c in cs.get("clips", []):
        c["id"] = str(c["id"]).zfill(2); c.setdefault("tighten", True)
        if c.get("kind") == "interview" and not c.get("presets"): c["presets"] = {"16x9": "twitter", "9x16": "default"}
    if have_cs and not a.redo:                      # add to an existing sheet rather than replace it
        old = json.load(open(csf)); used = {str(c["id"]).zfill(2) for c in old["clips"]}
        nxt = max([int(u) for u in used if u.isdigit()] + [0]) + 1
        for c in cs.get("clips", []):
            if c["id"] in used: c["id"] = f"{nxt:02d}"; nxt += 1
        old["clips"] += cs.get("clips", []); old["extras"] = old.get("extras", []) + cs.get("extras", []); cs = old
    S.norm_sheet(cs)
    cs["_written_by"] = f"claude {cfg.get('model', C.DEFAULTS['model'])} {time.strftime('%Y-%m-%d %H:%M')}"
    json.dump(cs, open(csf, "w"), indent=1, ensure_ascii=False)
    print(f"cut_sheet.json: {len(cs.get('clips', []))} clips, {len(cs.get('extras', []))} extras")
    if want_q and out.get("quotes"):
        q = S.norm_quotes(out["quotes"]); q["_written_by"] = cs["_written_by"]
        json.dump(q, open(qf, "w"), indent=1, ensure_ascii=False); print(f"quotes.json: {len(q.get('slides', []))} slides")
    if out.get("notes"):
        n = epdir / "notes.md"; n.write_text((n.read_text() if n.exists() else f"# {epdir.name} — notes\n") + f"\n## Claude write {time.strftime('%Y-%m-%d %H:%M')}\n{out['notes']}\n")
        print("notes:\n" + out["notes"])
    merge_moments(epdir, ep)
    try:
        plan_convo(epdir, ep, log, redo=a.redo)
    except SystemExit as e:
        print(f"carousel plan skipped: {e}")
    print("DONE write")


# ----------------------------------------------------------------------------- notes → apply (plain-English feedback)
def _feedback(epdir):
    f = epdir / "_work" / "feedback.json"
    return (json.load(open(f)) if f.exists() else []), f


def cmd_note(a):
    """smys.py note NN "clip:04" "Maria is spelled with one r"   (targets: clip:NN · set:NN · set:NN/3 · slide:NN · general)"""
    epdir = S.find_episode(a.episode); fb, f = _feedback(epdir); f.parent.mkdir(exist_ok=True)
    fb.append({"id": f"n{len(fb)+1}", "target": a.target, "text": a.text, "at": time.strftime("%Y-%m-%d %H:%M"), "status": "open"})
    json.dump(fb, open(f, "w"), indent=1, ensure_ascii=False)
    n = epdir / "notes.md"; txt = n.read_text() if n.exists() else f"# {epdir.name} — notes\n\n## Open\n"
    line = f"- {fb[-1]['at']} [{a.target}] {a.text}\n"
    if "## Open\n" in txt: txt = txt.replace("## Open\n", "## Open\n" + line, 1)
    else: txt = txt.rstrip() + "\n\n## Open\n" + line
    n.write_text(txt)
    print(f"noted {fb[-1]['id']} on {a.target}")


def _clip_time_map(epdir, cid):
    """[(clip_start, clip_end, master_start)] from the last render's plan.json (first format found)."""
    for d in sorted((epdir / "_work" / "clips").glob(f"{cid}*")):
        pj = d / "plan.json"
        if pj.exists():
            segs = json.load(open(pj)).get("segments", []); out, t = [], 0.0
            for s_, e_, n in segs:
                dur = n / S.FPS; out.append((round(t, 3), round(t + dur, 3), s_)); t += dur
            return out
    return []


def clip_to_master(tmap, t):
    for a, b, ms in tmap:
        if a - 0.05 <= t <= b + 0.05:
            return round(ms + (t - a), 2)
    return None


def _expand_note(text, tmap):
    """'@01:12.3 cut the pause' -> 'at clip time 01:12.3 (master 391.42 s): cut the pause'"""
    m = re.match(r"\s*@(\d+):(\d+(?:\.\d+)?)\s*(.*)", text)
    if not m: return text
    t = int(m.group(1)) * 60 + float(m.group(2)); ms = clip_to_master(tmap, t)
    return f"at clip time {m.group(1)}:{m.group(2)}" + (f" (master {ms} s)" if ms is not None else "") + f": {m.group(3)}"


def _srt_text(epdir, cid):
    for fmt in ("9x16", "16x9"):
        for f in (epdir / "clips" / fmt).glob(f"SMYS_*_{cid}_*.srt") if (epdir / "clips" / fmt).exists() else []:
            return f.read_text()[:12000]
    return "(not rendered yet)"


def cmd_apply(a):
    """Apply every open note: Claude edits cut_sheet.json / convo.json / quotes.json, then only the touched items re-render."""
    import argparse, claude_ai as C
    epdir = S.find_episode(a.episode); ep = S.load_ep(epdir); fb, f = _feedback(epdir)
    todo = [n for n in fb if n["status"] == "open"]
    if not todo:
        print("DONE apply: no open notes"); return
    key = C.load_key(S.ROOT); cfg = S.STYLE.get("claude", {}); log = open(epdir / "_work" / "apply.log", "a")
    csf, cvf, qf = epdir / "cut_sheet.json", epdir / "convo.json", epdir / "quotes.json"
    cs = json.load(open(csf)) if csf.exists() else None; cv = json.load(open(cvf)) if cvf.exists() else None; q = json.load(open(qf)) if qf.exists() else None
    by = {}
    for n in todo: by.setdefault(n["target"], []).append(n)
    rerender = {"clips": set(), "sets": set(), "slides": set()}; done_lines = []
    SYS = ("You edit JSON for a video render toolkit. You get one item (a clip, a carousel set or a slide), the notes a producer wrote about it, "
           "and context. Return ONLY a JSON object {\"item\": <the full updated item, same id>, \"summary\": \"one line of what you changed\"}. "
           "Change the minimum that satisfies the notes, but ALWAYS make a concrete change when the context lists a field for it — "
           "never answer 'no change' for framing, punch-ins, captions, ranges or overlays; take your best shot and say what you did. Never change the id.")
    for target, notes in by.items():
        kind, _, ident = target.partition(":")
        tmap = _clip_time_map(epdir, ident.zfill(2)) if kind == "clip" else []
        text = "\n".join(f"- {_expand_note(n['text'], tmap)}" for n in notes)
        try:
            if kind == "clip" and cs:
                cid = ident.zfill(2); clip = next((c for c in cs["clips"] if str(c["id"]).zfill(2) == cid), None)
                if not clip: raise ValueError(f"no clip {cid}")
                tm = "\n".join(f"  clip {a:.2f}-{b:.2f} s = master {ms:.2f}-{ms + (b - a):.2f} s" for a, b, ms in tmap) or "  (not rendered yet)"
                # 1) Gemini watches the render and handles the picture notes (framing / punch-ins / pacing)
                vis_summary = ""
                try:
                    rend = next(iter(sorted((epdir / "clips" / "9x16").glob(f"SMYS_*_{cid}_*.mp4"))), None) if (epdir / "clips" / "9x16").exists() else None
                    rend = next((f for f in sorted((epdir / "clips" / "9x16").glob(f"SMYS_*_{cid}_*.mp4")) if "_NoCaptions" not in f.name and ".part." not in f.name), None) if rend else None
                    if rend:
                        g = _gem(epdir, "apply.log"); up = g.upload(rend)
                        if up:
                            cur = {"crop": clip.get("crop") or {L: round((c["crop_9x16"]["x"] + c["crop_9x16"]["w"] / 2) / c["w"], 3) for L, c in ep["cams"].items()},
                                   "zoom_factor": (clip.get("style") or {}).get("edit", {}).get("zoom_factor", S.STYLE["edit"]["zoom_factor"]),
                                   "shot_target": (clip.get("style") or {}).get("edit", {}).get("shot_target", S.STYLE["edit"]["shot_target"]), "cuts": clip.get("cuts", "alternate")}
                            r = g.apply_notes(up, [n["text"] for n in notes], "9x16", cur)
                            handled = [i for i in r.get("handled", []) if 1 <= i <= len(notes)]
                            follow = S.speaker_follow(ep)
                            if handled and follow and abs(r.get("crop_shift") or 0) > 0.001 and not (r.get("zoom_factor") or r.get("shot_target") or (r.get("cuts") and r["cuts"] != "leave")):
                                handled = []                       # speaker-follow episode: "wrong person on screen" is a speaker fix for Claude, not a crop shift
                                print("  gemini wanted a crop shift; this episode follows the speaker, so the note goes to Claude as a speaker fix")
                            if handled:
                                M = ep["master"]; base = cur["crop"].get(M, 0.5) if isinstance(cur["crop"], dict) else 0.5
                                if abs(r.get("crop_shift") or 0) > 0.001 and not follow:
                                    clip["crop"] = {**(clip.get("crop") or {}), M: round(max(0.15, min(0.85, float(base) + float(r["crop_shift"]))), 3)}
                                ed = (clip.setdefault("style", {}).setdefault("edit", {}))
                                if r.get("zoom_factor"): ed["zoom_factor"] = round(max(0.35, min(0.95, float(r["zoom_factor"]))), 2)
                                if r.get("shot_target"): ed["shot_target"] = round(max(1.0, min(6.0, float(r["shot_target"]))), 1); ed["shot_max"] = round(ed["shot_target"] * 1.7, 1)
                                if r.get("cuts") and r["cuts"] != "leave": clip["cuts"] = r["cuts"]
                                if not clip["style"]["edit"]: clip["style"].pop("edit"); 
                                if not clip["style"]: clip.pop("style")
                                vis_summary = "Gemini (picture): " + r.get("summary", "")
                                for i in handled: notes[i - 1]["_handled_by"] = "gemini"
                                print(f"  gemini handled notes {handled}: {r.get('summary', '')}")
                except SystemExit as e:
                    print(f"  (gemini picture pass skipped: {e})")
                except Exception as e:
                    print(f"  (gemini picture pass failed: {e})")
                word_notes = [n for n in notes if not n.get("_handled_by")]
                if not word_notes:
                    out = {"item": clip, "summary": vis_summary}
                    clip["id"] = cid; rerender["clips"].add(cid)
                    for n in notes: n.pop("_handled_by", None)
                    for n in notes: n["status"] = "done"; n["done_at"] = time.strftime("%Y-%m-%d %H:%M"); n["result"] = out["summary"]
                    done_lines.append(f"- {time.strftime('%Y-%m-%d %H:%M')} [{target}] {text.replace(chr(10), ' ')} → {out['summary']}")
                    print(f"{target}: {out['summary']}"); continue
                text = "\n".join(f"- {_expand_note(n['text'], tmap)}" for n in word_notes)
                qa_all = json.load(open(epdir / "_work" / "qa.json")) if (epdir / "_work" / "qa.json").exists() else {}
                qa_notes = [v.get("notes") for k, v in qa_all.items() if f"_{cid}_" in k and v.get("notes")]
                ctx = (f"CLIP JSON:\n{json.dumps(clip, ensure_ascii=False)}\n\nThe captions that were burned in (.srt, times are seconds into the clip):\n{_srt_text(epdir, cid)}\n\n"
                       f"Clip time -> master time map (the clip is made of these segments of the master, in order):\n{tm}\n\n"
                       "NOTE: a '[Jules]' prefix in the .srt only marks the host's lines (they render in a different colour); it is NOT text in the video — never try to remove it. "
                       "How to fix things: a misspelled/misheard caption word -> add to `fixes` as {\"heard\": \"Correct\"} (keys are lower-case as transcribed; keep existing fixes; `fixes` may be a dict or a list mixing {heard: Correct} dicts and {at, text} entries); "
                       "a wrong word at one spot -> fixes list entry {\"at\": master_seconds, \"text\": \"...\"} (use the map above to convert); "
                       "cut the start/end -> adjust `ranges` (master seconds); drop a middle part -> split a range; wrong verdict/topic/timing -> edit `overlays`; "
                       "different hook/title -> `hook`/`slug`. "
                       + ("The picture editor (Gemini) has already set `crop` / `style.edit` / `cuts` for the picture notes — keep those fields exactly as they are. " if vis_summary else "")
                       + (("WHO IS ON SCREEN: this episode's 9:16 follows the speaker automatically (Jules's side of the wide shot when she talks, the guest's when he does, from Gemini speaker turns), "
                           "and caption colour follows the same data (Jules yellow, guest white). If a note says the wrong person is shown or the wrong colour is used, the speaker data is wrong "
                           "for that stretch: set `speaker` = [{\"from\": master_s, \"to\": master_s, \"who\": \"guest\"|\"jules\"}] (master seconds, from the map above; several entries are fine) "
                           "or `speaker`: \"guest\" for the whole clip. NEVER use `crop` on this episode — it is ignored. ")
                          if S.speaker_follow(ep) else
                          ("FRAMING (9:16 is a vertical crop of the 4K wide camera): `crop`: {\"A\": 0.50} centres the crop on that fraction of cam A's width "
                           "(0 = left edge, 1 = right edge). Look at the attached 9:16 frame: if the guest sits left of centre, LOWER the value; right of centre, RAISE it "
                           f"(current: {json.dumps({L: round((c.get('crop_9x16', {}).get('x', 0) + c.get('crop_9x16', {}).get('w', 0) / 2) / c['w'], 3) for L, c in ep['cams'].items()})}; a shift of 0.03 ≈ a face width). "))
                       + "PUNCH-INS (zoom cuts): `style`: {\"edit\": {\"zoom_factor\": 0.45}} makes punch-ins tighter (default 0.52 = fraction of the frame height; 0.40 is very tight), {\"base_zoom\": 0.85} loosens the resting shot (default 0.78), "
                       "{\"shot_target\": 2.0, \"shot_max\": 3.5} makes them more frequent (defaults 3.0 / 5.0); `cuts`: \"zoom\" = tight the whole way, "
                       "\"wide\" = no punch-ins, \"alternate\" (default) = wide/tight by speech and Gemini's beats. Note the 'clean · wide' version never has punch-ins by design.\n"
                       + (f"GEMINI QA NOTES on the last render: {json.dumps(qa_notes)[:1500]}\n" if qa_notes else ""))
                imgs = []
                for fmt in ("9x16", "16x9"):
                    for pf in sorted((epdir / "_work" / "posters").glob(f"SMYS_*_{cid}_*.jpg")) if (epdir / "_work" / "posters").exists() else []:
                        if "_NoCaptions" in pf.name: continue
                        imgs.append((f"Current {fmt} render of this clip (first frame) — judge framing from this:", pf)); break
                sfrm = epdir / "_work" / f"frames_{ep['master']}.jpg"
                if sfrm.exists(): imgs.append(("The full wide camera (five frames across the recording) — the 9:16 crop is a vertical slice of this:", sfrm))
                out = C.extract_json(C.ask(key, cfg, SYS, f"NOTES:\n{text}\n\n{ctx}", log, images=imgs[:2]))
                clip.clear(); clip.update(out["item"]); clip["id"] = cid; rerender["clips"].add(cid)
                if vis_summary: out["summary"] = f"{vis_summary} · Claude (words): {out.get('summary', '')}"
                for n in notes: n.pop("_handled_by", None)
            elif kind == "set" and cv:
                sid, _, frame = ident.partition("/"); sid = sid.zfill(2); st = next((x for x in cv["sets"] if str(x["id"]).zfill(2) == sid), None)
                if not st: raise ValueError(f"no set {sid}")
                ctx = (f"CAROUSEL SET JSON (each 'line' is one frame: text + who + master-time 'at'; two lines per slide):\n{json.dumps(st, ensure_ascii=False)}\n"
                       f"{'The note is about slide ' + frame + ' of this set (lines ' + str(2*int(frame)-1) + '-' + str(2*int(frame)) + ').' if frame else ''}\n"
                       "Fix text typos in `text`; to drop a beat remove its line; to change the frame grab nudge `at` by a few tenths; `lead` offsets the grab. "
                       "Colour: a line's `who` decides it (jules = yellow, guest = white); fix a wrong speaker by changing `who`, or force a colour with `color`: \"yellow\"|\"white\" on that line.")
                out = C.extract_json(C.ask(key, cfg, SYS, f"NOTES:\n{text}\n\n{ctx}", log))
                st.clear(); st.update(out["item"]); st["id"] = sid; rerender["sets"].add(sid)
            elif kind == "slide" and q:
                sid = ident.zfill(2); sl = next((x for x in q["slides"] if str(x["id"]).zfill(2) == sid), None)
                if not sl: raise ValueError(f"no slide {sid}")
                photos = sorted(p.name for p in (epdir / "in" / "photos").iterdir() if p.is_file()) if (epdir / "in" / "photos").exists() else []
                ctx = f"SLIDE JSON:\n{json.dumps(sl, ensure_ascii=False)}\nPhotos available: {', '.join(photos)}\nframes: 1-3; color white|yellow; focus [x,y] 0-1."
                out = C.extract_json(C.ask(key, cfg, SYS, f"NOTES:\n{text}\n\n{ctx}", log))
                sl.clear(); sl.update(out["item"]); sl["id"] = sid; rerender["slides"].add(sid)
            else:
                out = {"summary": "general note logged (nothing to re-render)"}
            for n in notes: n["status"] = "done"; n["done_at"] = time.strftime("%Y-%m-%d %H:%M"); n["result"] = out["summary"]
            done_lines.append(f"- {time.strftime('%Y-%m-%d %H:%M')} [{target}] {text.replace(chr(10), ' ')} → {out['summary']}")
            print(f"{target}: {out['summary']}")
        except Exception as e:
            for n in notes: n["status"] = "error"; n["result"] = str(e)[:300]
            print(f"{target}: could not apply — {e}")
    if cs: json.dump(cs, open(csf, "w"), indent=1, ensure_ascii=False)
    if cv: json.dump(cv, open(cvf, "w"), indent=1, ensure_ascii=False)
    if q: json.dump(q, open(qf, "w"), indent=1, ensure_ascii=False)
    json.dump(fb, open(f, "w"), indent=1, ensure_ascii=False)
    if done_lines:
        n = epdir / "notes.md"; txt = n.read_text() if n.exists() else f"# {epdir.name} — notes\n"
        txt = txt + ("\n## Done\n" if "## Done" not in txt else "\n") + "\n".join(done_lines) + "\n"
        for n_ in todo:
            if n_["status"] == "done": txt = txt.replace(f"\n- {n_['at']} [{n_['target']}] {n_['text']}\n", "\n")
        n.write_text(txt)
    merge_moments(epdir, ep)
    print(f"re-rendering: clips {sorted(rerender['clips'])} sets {sorted(rerender['sets'])} slides {sorted(rerender['slides'])}")
    failures = []
    def _render(label, target, fn):
        try: fn()
        except SystemExit as e:
            if e.code == 3: raise  # resumable budget stop — the app loops on RESUME
            failures.append((target, f"{label} exit {e.code}"))
        except Exception as e:
            failures.append((target, f"{type(e).__name__}: {str(e)[:200]}"))
            print(f"{label}: render failed — {e}")
    for cid in sorted(rerender["clips"]):
        _render(f"clip {cid}", f"clip:{cid}", lambda cid=cid: S.cmd_cut(argparse.Namespace(episode=epdir.name, clip=cid, fmt=None)))
    for sid in sorted(rerender["sets"]):
        _render(f"set {sid}", f"set:{sid}", lambda sid=sid: S.cmd_convo(argparse.Namespace(episode=epdir.name, set=sid)))
    for sid in sorted(rerender["slides"]):
        _render(f"slide {sid}", f"slide:{sid}", lambda sid=sid: S.cmd_carousel(argparse.Namespace(episode=epdir.name, slide=sid)))
    if failures:
        # the edits are already in the JSON; keep the notes on screen so nothing is lost
        for target, err in failures:
            for n in fb:
                if n["status"] == "done" and n.get("target", "").split("/")[0] == target:
                    n["status"] = "error"; n["result"] = f"edits saved · render failed: {err}"
        json.dump(fb, open(f, "w"), indent=1, ensure_ascii=False)
        sys.exit(f"apply: render failed for {', '.join(t for t, _ in failures)} — edits are saved; press Re-render as is")
    print("DONE apply")


def plan_convo(epdir, ep, log, redo=False):
    """Claude writes convo.json (conversation-carousel plan): one set per picked clip. Returns the spec or None."""
    import claude_ai as C
    cf = epdir / "convo.json"; work = epdir / "_work"
    if cf.exists() and not redo:
        print("convo.json already exists (use --redo to replan)"); return json.load(open(cf))
    csf = epdir / "cut_sheet.json"
    if not csf.exists(): raise SystemExit("no cut_sheet.json yet — run Claude first")
    cs = S.norm_sheet(json.load(open(csf))); clips = [c for c in cs.get("clips", []) if c.get("ranges") and not c.get("skip")]
    if not clips: raise SystemExit("no picked clips to plan sets for")
    guest = (ep.get("guest") or "guest").split("(")[0].strip(); guest_key = re.sub(r"[^a-z]", "", guest.split()[0].lower()) or "guest"
    key = C.load_key(S.ROOT); cfg = S.STYLE.get("claude", {})
    print(f"claude: planning conversation carousel for {len(clips)} clip(s)")
    out = C.extract_json(C.ask(key, cfg, C.CONVO_SYSTEM, C.build_convo_prompt(ep, (work / "transcript_timed.txt").read_text(), C.delivered_transcripts(epdir), clips, guest_key), log))
    sets = []
    for st in out.get("sets", []):
        lines = [ln for ln in st.get("lines", []) if ln.get("text") and ln.get("at") is not None]
        if len(lines) % 2: lines = lines[:-1]
        if len(lines) < 2: continue
        for ln in lines: ln["who"] = "jules" if str(ln.get("who", "")).lower().startswith("jul") else guest_key; ln["at"] = round(float(ln["at"]), 1)
        sets.append({"id": str(st.get("id", len(sets) + 1)).zfill(2), "slug": st.get("slug") or f"Set{len(sets)+1}", "layout": st.get("layout", "stack"), "lines": lines})
    # speaker crop centres: guest from Gemini framing if we have it, host at frame centre; a line can override cx/cy/zoom
    M = ep["cams"][ep["master"]]; W, H = M["w"], M["h"]; cr = M.get("crop_9x16", {})
    gx = int(cr["_guest_x"] * W) if cr.get("_guest_x") is not None else W // 2; gy = int(cr["_guest_y"] * H) if cr.get("_guest_y") is not None else int(H * 0.42)
    spec = {"_how": "Each 'line' = one frame grabbed from the master cam at master time 'at' (+lead), cropped toward 'who'. Two lines per slide. speakers.<who>.cx/cy = where that face sits in the frame; a line may override cx/cy/zoom/lead/cam.",
            "_written_by": f"claude {cfg.get('model', C.DEFAULTS['model'])} {time.strftime('%Y-%m-%d %H:%M')}",
            "speakers": {guest_key: {"cx": gx, "cy": gy, "color": "white"}, "jules": {"cx": W // 2, "cy": int(H * 0.42), "color": "yellow"}},   # host lines yellow = someone else talking
            "sets": sets}
    json.dump(spec, open(cf, "w"), indent=1, ensure_ascii=False)
    if out.get("notes"):
        n = epdir / "notes.md"; n.write_text((n.read_text() if n.exists() else f"# {epdir.name} — notes\n") + f"\n## Claude carousel plan {time.strftime('%Y-%m-%d %H:%M')}\n{out['notes']}\n")
        print("notes:\n" + out["notes"])
    print(f"convo.json: {len(sets)} set(s), {sum(len(s['lines']) for s in sets) // 2} slides")
    return spec


def cmd_quotes(a):
    """Claude (re)writes quotes.json only — the photo/frame-grab quote carousel — leaving the cut sheet alone."""
    import claude_ai as C
    epdir = S.find_episode(a.episode); ep = S.load_ep(epdir); work = epdir / "_work"
    if not (work / "transcript_timed.txt").exists(): raise SystemExit("run intake first (needs the timed transcript)")
    qf = epdir / "quotes.json"
    log = open(work / "write.log", "a"); log.write(f"\n==== quotes {time.ctime()}\n")
    key = C.load_key(S.ROOT); cfg = S.STYLE.get("claude", {}); delivered = C.delivered_transcripts(epdir)
    photos = sorted(f.name for f in (epdir / "in" / "photos").iterdir() if f.is_file() and not f.name.startswith(".")) if (epdir / "in" / "photos").exists() else []
    print(f"claude: planning quote carousel ({len(photos)} photos{' + frame grabs' if True else ''})")
    prompt = C.build_prompt(ep, (work / "transcript_timed.txt").read_text(), "", delivered, photos, [], True, C.producer_notes(epdir), quotes_only=True)
    out = C.extract_json(C.ask(key, cfg, C.SYSTEM, prompt, log))
    q = out.get("quotes") or {}
    if not q.get("slides"): raise SystemExit("Claude returned no quote slides")
    q = S.norm_quotes(q); q["_written_by"] = f"claude {cfg.get('model', C.DEFAULTS['model'])} {time.strftime('%Y-%m-%d %H:%M')}"
    json.dump(q, open(qf, "w"), indent=1, ensure_ascii=False)
    if out.get("notes"):
        n = epdir / "notes.md"; n.write_text((n.read_text() if n.exists() else f"# {epdir.name} — notes\n") + f"\n## Claude quotes {time.strftime('%Y-%m-%d %H:%M')}\n{out['notes']}\n")
    print(f"quotes.json: {len(q['slides'])} slides · DONE quotes")


def more_convo(epdir, ep, log, n=4, brief=""):
    """Claude proposes n NEW conversation sets from the whole episode (not tied to clips) and appends them to convo.json.
    Returns the new sets' ids."""
    import claude_ai as C
    cf = epdir / "convo.json"; work = epdir / "_work"
    spec = json.load(open(cf)) if cf.exists() else None
    if not spec: raise SystemExit("no convo.json yet — plan the carousel first")
    guest = (ep.get("guest") or "guest").split("(")[0].strip(); guest_key = re.sub(r"[^a-z]", "", guest.split()[0].lower()) or "guest"
    mf = epdir / "moments.json"; moments = []
    if mf.exists():
        try:
            mj = json.load(open(mf)); moments = mj.get("moments", mj) if isinstance(mj, dict) else mj
        except Exception: moments = []
    key = C.load_key(S.ROOT); cfg = S.STYLE.get("claude", {})
    print(f"claude: finding {n} more carousel set(s)" + (f" — brief: {brief}" if brief else ""))
    out = C.extract_json(C.ask(key, cfg, C.CONVO_SYSTEM, C.build_more_prompt(ep, (work / "transcript_timed.txt").read_text(), C.delivered_transcripts(epdir), spec["sets"], moments, guest_key, n, brief), log))
    have = {x["id"] for x in spec["sets"]}; nxt = max([int(x["id"]) for x in spec["sets"] if str(x["id"]).isdigit()] + [0]) + 1
    new_ids = []
    for st in out.get("sets", []):
        lines = [ln for ln in st.get("lines", []) if ln.get("text") and ln.get("at") is not None]
        if len(lines) % 2: lines = lines[:-1]
        if len(lines) < 2: continue
        for ln in lines: ln["who"] = "jules" if str(ln.get("who", "")).lower().startswith("jul") else guest_key; ln["at"] = round(float(ln["at"]), 1)
        # skip a proposal that overlaps an existing set in time
        a0, a1 = min(l["at"] for l in lines), max(l["at"] for l in lines)
        if any(x.get("lines") and not (a1 < min(l["at"] for l in x["lines"]) - 5 or a0 > max(l["at"] for l in x["lines"]) + 5) for x in spec["sets"]):
            print(f"  skipped '{st.get('slug')}' ({a0:.0f}-{a1:.0f} s): overlaps an existing set"); continue
        sid = str(nxt).zfill(2); nxt += 1
        spec["sets"].append({"id": sid, "slug": S.slugify(st.get("slug") or f"Set{sid}")[:40] or f"Set{sid}", "layout": st.get("layout", "stack"), "lines": lines, "from": "more" + (f": {brief[:40]}" if brief else "")})
        new_ids.append(sid)
    json.dump(spec, open(cf, "w"), indent=1, ensure_ascii=False)
    if out.get("notes"):
        nf = epdir / "notes.md"; nf.write_text((nf.read_text() if nf.exists() else f"# {epdir.name} — notes\n") + f"\n## Claude more carousels {time.strftime('%Y-%m-%d %H:%M')}\n{out['notes']}\n")
    print(f"convo.json: +{len(new_ids)} set(s) -> {', '.join(new_ids) or 'none'}")
    return new_ids


def cmd_plan_convo(a):
    epdir = S.find_episode(a.episode); ep = S.load_ep(epdir); work = epdir / "_work"
    if not (work / "transcript_timed.txt").exists(): raise SystemExit("run intake first (needs the timed transcript)")
    log = open(work / "write.log", "a"); log.write(f"\n==== plan-convo {time.ctime()}\n")
    if getattr(a, "more", None):
        more_convo(epdir, ep, log, n=int(a.more), brief=a.brief or "")
    else:
        plan_convo(epdir, ep, log, redo=a.redo)
    print("DONE plan-convo")


# ----------------------------------------------------------------------------- remap (rough cut -> camera originals)
def _ngrams(toks, n=3):
    return [tuple(toks[i:i + n]) for i in range(len(toks) - n + 1)]


def _index_master(master_words, n=3):
    """3-gram -> [positions] over the originals' transcript, built once."""
    toks = [S.clean(w["w"]) for w in master_words]
    idx = {}
    for i, g in enumerate(_ngrams(toks, n)):
        if all(g): idx.setdefault(g, []).append(i)
    return toks, idx


def _match_window(rough_words, master_words, midx, t0, t1, n=3, _min_frac=0.12):
    """Where the rough-cut words spoken between t0 and t1 occur in the originals, wherever that is (rough cuts reorder and
    stitch). Returns a list of (rough_a, rough_b, master_a, master_b) pieces in rough order, or [] if not found.
    Votes by shared 3-grams; each dense cluster of offsets is one piece; a piece's ends snap to its first/last matched phrase."""
    toks_m, idx = midx
    rw = [w for w in rough_words if w["e"] > t0 and w["s"] < t1]
    rt = [S.clean(w["w"]) for w in rw]
    grams = [(i, g) for i, g in enumerate(_ngrams(rt, n)) if all(g)]
    if len(grams) < 3: return []
    hits = [(i, j) for i, g in grams for j in idx.get(g, [])]           # (rough pos, master pos)
    pieces = []; remaining = set(i for i, _ in grams)
    while remaining:
        votes = {}
        for i, j in hits:
            if i in remaining: votes[j - i] = votes.get(j - i, 0) + 1
        if not votes: break
        best_off = max(votes, key=lambda off: sum(h for o, h in votes.items() if abs(o - off) <= 12))
        mine = [(i, j) for i, j in hits if i in remaining and abs((j - i) - best_off) <= 30]
        if len(set(i for i, _ in mine)) < max(4, _min_frac * len(grams)): break
        ri = sorted(set(i for i, _ in mine))
        ra = rw[ri[0]]["s"]; rb = rw[min(ri[-1] + n, len(rw) - 1)]["e"]
        ma = min(j for i, j in mine if i == ri[0]); mb = max(j for i, j in mine if i == ri[-1])
        ma_t = master_words[ma]["s"] - (rw[ri[0]]["s"] - max(t0, rw[0]["s"])) * 0          # snap to first matched phrase
        pieces.append((ra, rb, master_words[ma]["s"], master_words[min(mb + n, len(master_words) - 1)]["e"]))
        remaining -= set(range(ri[0], ri[-1] + 1))
    pieces.sort()
    # lead-in / tail: extend the first and last piece to cover the requested window if the gap is small (transcript differences)
    if pieces:
        ra, rb, ma, mb = pieces[0]
        if 0 < ra - t0 <= 4.0: pieces[0] = (t0, rb, round(ma - (ra - t0), 2), mb)
        ra, rb, ma, mb = pieces[-1]
        if 0 < t1 - rb <= 4.0: pieces[-1] = (ra, t1, ma, round(mb + (t1 - rb), 2))
    return pieces


def _remapper_factory(epdir, rough, master):
    midx = _index_master(master)
    def map_range(a, b):
        """rough [a,b] -> list of master [a,b] pieces (a stitched rough-cut moment becomes several), or []."""
        out = []
        for ra, rb, ma, mb in _match_window(rough, master, midx, a, b):
            if mb - ma < 1.0: continue
            if mb - ma > 1.3 * (rb - ra) + 2: mb = ma + (rb - ra)          # ends snapped to a different take: keep the rough duration
            out.append([round(ma, 2), round(mb, 2)])
        if len(out) > 1: out = [r for r in out if r[1] - r[0] >= 6.0] or out[:1]   # a sub-6 s fragment next to real pieces is noise
        return out
    def map_time(t, pad=6.0):
        for ra, rb, ma, mb in _match_window(rough, master, midx, t - pad, t + pad):
            if ra - 0.5 <= t <= rb + 0.5: return round(ma + (t - ra), 2)
        return None
    return map_range, map_time


def cmd_remap(a):
    """After intake on the camera originals: move every rough-cut time (cut sheet ranges/overlays/fixes, convo lines, quote grabs)
    onto the originals' timeline by matching transcript words, moment by moment (rough cuts reorder, so each range is found on its own)."""
    epdir = S.find_episode(a.episode); ep = S.load_ep(epdir); work = epdir / "_work"
    rw = work / "rough" / "words.json"; mw = work / "words.json"
    if not rw.exists():
        print("DONE remap: no rough-cut transcript (nothing to remap)"); return
    if not mw.exists(): raise SystemExit("run intake on the originals first")
    rough = json.load(open(rw)); master = json.load(open(mw))
    done_f = work / "remap.json"
    if done_f.exists() and not a.redo:
        print("DONE remap: already applied (use --redo)"); return
    map_range, map_time = _remapper_factory(epdir, rough, master)
    print(f"remap: rough cut {S.ts(rough[-1]['e'])} ({len(rough)} words) → originals {S.ts(master[-1]['e'])} ({len(master)} words)")
    csf = epdir / "cut_sheet.json"; found = lost = 0
    if csf.exists():
        src = epdir / "cut_sheet.rough.json"
        if not src.exists(): shutil.copy(csf, src)
        cs = S.norm_sheet(json.load(open(src))); lost_l = []
        for c in cs.get("clips", []):
            new = []
            for a_, b_ in c.get("ranges", []):
                r = map_range(a_, b_)
                if r: new += r; found += 1
                else: lost_l.append(f"{c['id']} {S.ts(a_)}-{S.ts(b_)}"); lost += 1
            c["_rough_ranges"] = c.get("ranges"); c["ranges"] = new; c.pop("skip", None); c.pop("_skip_reason", None)
            if not new: c["skip"] = True; c["_skip_reason"] = "could not find this moment in the originals"
            for o in c.get("overlays", []) or []:
                for k in ("from", "to", "verdict_from"):
                    if o.get(k) is not None:
                        v = map_time(o[k]); o[k] = v if v is not None else o[k]
            fx = c.get("fixes")
            if isinstance(fx, list):
                for x in fx:
                    if isinstance(x, dict) and "at" in x:
                        v = map_time(x["at"]); x["at"] = v if v is not None else x["at"]
            c.pop("_beats", None)
            dur = sum(b - a for a, b in new)
            print(f"  clip {c['id']} {c.get('slug','')}: " + (f"{S.ts(new[0][0])} · {dur:.0f}s" if new else "NOT FOUND"))
        for x in cs.get("extras", []) or []:
            if x.get("from") is not None and x.get("to") is not None:
                r = map_range(x["from"], x["to"])
                if r: x["from"], x["to"] = r[0][0], r[-1][1]
        cs["_remapped_from"] = "cut_sheet.rough.json"
        json.dump(cs, open(csf, "w"), indent=1, ensure_ascii=False)
        print(f"cut sheet: {found} range(s) found, {lost} not found" + (f": {', '.join(lost_l)}" if lost_l else ""))
    cvf = epdir / "convo.json"
    if cvf.exists():
        src = epdir / "convo.rough.json"
        if not src.exists(): shutil.copy(cvf, src)
        cv = json.load(open(src)); n = 0
        for st in cv.get("sets", []):
            keep = []
            for ln in st.get("lines", []):
                v = map_time(ln.get("at"))
                if v is None: continue
                ln["at"] = v; keep.append(ln); n += 1
            if len(keep) % 2: keep = keep[:-1]
            st["lines"] = keep
        cv["sets"] = [st for st in cv["sets"] if st["lines"]]
        M = ep["cams"][ep["master"]]; W, H = M["w"], M["h"]; cr = M.get("crop_9x16", {})
        gk = next((k for k in cv.get("speakers", {}) if k != "jules"), None)
        if gk: cv["speakers"][gk].update({"cx": int(cr["_guest_x"] * W) if cr.get("_guest_x") is not None else W // 2, "cy": int(cr["_guest_y"] * H) if cr.get("_guest_y") is not None else int(H * 0.42)})
        if "jules" in cv.get("speakers", {}): cv["speakers"]["jules"].update({"cx": W // 2, "cy": int(H * 0.42)})
        json.dump(cv, open(cvf, "w"), indent=1, ensure_ascii=False); print(f"convo: {n} lines remapped")
    qf = epdir / "quotes.json"
    if qf.exists():
        q = S.norm_quotes(json.load(open(qf))); n = 0
        for sl in q.get("slides", []):
            for fr in sl.get("frames", []):
                ph = str(fr.get("photo", ""))
                if ph.startswith("frame@") and not fr.get("_remapped"):
                    spec = ph[6:].rstrip("!")
                    if ":" in spec: spec = spec.split(":", 1)[0]
                    v = map_time(float(spec))
                    if v is not None: fr["photo"] = f"frame@{v}"; fr["_remapped"] = True; n += 1
        json.dump(q, open(qf, "w"), indent=1, ensure_ascii=False); print(f"quotes: {n} frame grabs remapped")
    ep.pop("rendered", None); S.save_ep(epdir, ep)
    json.dump({"at": time.ctime(), "found": found, "lost": lost}, open(done_f, "w"))
    merge_moments(epdir, ep)
    print("DONE remap")


def register(sp):
    p = sp.add_parser("remap"); p.add_argument("episode"); p.add_argument("--redo", action="store_true"); p.set_defaults(f=cmd_remap)
    p = sp.add_parser("shots"); p.add_argument("episode"); p.add_argument("--cam"); p.add_argument("--redo", action="store_true"); p.set_defaults(f=cmd_shots)
    p = sp.add_parser("quotes"); p.add_argument("episode"); p.set_defaults(f=cmd_quotes)
    p = sp.add_parser("turns"); p.add_argument("episode"); p.add_argument("--redo", action="store_true"); p.set_defaults(f=cmd_turns)
    p = sp.add_parser("plan-convo"); p.add_argument("episode"); p.add_argument("--redo", action="store_true"); p.add_argument("--more", type=int, help="find N more sets from the whole episode"); p.add_argument("--brief", default="", help="producer brief for --more"); p.set_defaults(f=cmd_plan_convo)
    p = sp.add_parser("framing"); p.add_argument("episode"); p.add_argument("--redo", action="store_true"); p.set_defaults(f=cmd_framing)
    p = sp.add_parser("beats"); p.add_argument("episode"); p.add_argument("--clip"); p.add_argument("--redo", action="store_true"); p.set_defaults(f=cmd_beats)
    p = sp.add_parser("note"); p.add_argument("episode"); p.add_argument("target"); p.add_argument("text"); p.set_defaults(f=cmd_note)
    p = sp.add_parser("apply"); p.add_argument("episode"); p.set_defaults(f=cmd_apply)
    p = sp.add_parser("write"); p.add_argument("episode"); p.add_argument("--redo", action="store_true"); p.set_defaults(f=cmd_write)
    p = sp.add_parser("proxy"); p.add_argument("episode"); p.add_argument("--cam"); p.set_defaults(f=cmd_proxy)
    p = sp.add_parser("review"); p.add_argument("episode"); p.add_argument("--redo", action="store_true"); p.add_argument("--dry-run", action="store_true"); p.set_defaults(f=cmd_review)
    p = sp.add_parser("moments"); p.add_argument("episode"); p.set_defaults(f=cmd_moments)
    p = sp.add_parser("pick"); p.add_argument("episode"); p.add_argument("--on"); p.add_argument("--off"); p.set_defaults(f=cmd_pick)
    p = sp.add_parser("fix"); p.add_argument("episode"); p.add_argument("--clip", required=True); p.add_argument("fixes"); p.set_defaults(f=cmd_fix)
    p = sp.add_parser("qa"); p.add_argument("episode"); p.add_argument("--clip"); p.add_argument("--redo", action="store_true"); p.set_defaults(f=cmd_qa)
    p = sp.add_parser("gemini"); p.add_argument("what", choices=["models"]); p.set_defaults(f=cmd_gemini)
