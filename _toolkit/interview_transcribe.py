"""Transcribe a full main-interview take straight from the camera original (Extreme SSD).
usage: interview_transcribe.py <episode dir> <camera file> <Guest> ["Full Name"]
Writes <episode>/in/transcript/<Guest>_Interview_raw.txt  ([hh:mm:ss] line per segment, no speaker labels yet).
Resumable: audio + every 10-min chunk are cached under <episode>/_work/interview/."""
import sys, os, json, subprocess, wave, time
from pathlib import Path
import numpy as np
TK = Path(__file__).resolve().parent
ep, cam, guest = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
full = sys.argv[4] if len(sys.argv) > 4 else guest
work = ep / "_work" / "interview"; work.mkdir(parents=True, exist_ok=True)
FF = next((p for p in ["/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg", "/usr/local/opt/ffmpeg-full/bin/ffmpeg"] if os.path.exists(p)), "ffmpeg")
wav = work / "audio_16k.wav"
if not wav.exists():
    print(f"[{guest}] pulling audio out of {os.path.basename(cam)} (reads the whole file, a minute or two)…", flush=True)
    subprocess.run([FF, "-v", "error", "-y", "-i", cam, "-vn", "-ac", "1", "-ar", "16000", str(wav) + ".part.wav"], check=True)
    os.rename(str(wav) + ".part.wav", wav)
with wave.open(str(wav)) as w:
    audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
total = len(audio) / 16000; CH = 600
style = json.load(open(TK / "styles" / "smys.json"))["transcribe"]
prompt = f"Show Me Your Stack, an interview between Jules and {full} about AI tools and how they work. " + ", ".join(style.get("vocab", [])) + "."
model = None
n = int(np.ceil(total / CH))
for i in range(n):
    out = work / f"chunk_{i:02d}.json"
    if out.exists(): continue
    if model is None:
        from faster_whisper import WhisperModel
        md = TK / ".cache" / "models" / style["model"]
        model = WhisperModel(str(md) if (md / "model.bin").exists() else style["model"], device="cpu", compute_type="int8",
                             cpu_threads=os.cpu_count() or 4, download_root=str(TK / ".cache" / "models"))
    t0 = time.time(); s = i * CH
    segs, _ = model.transcribe(audio[int(s * 16000):int(min(total, s + CH + 2) * 16000)], beam_size=5, language="en", initial_prompt=prompt,
                               condition_on_previous_text=True, vad_filter=True, vad_parameters={"min_silence_duration_ms": 400},
                               word_timestamps=True)
    rows = [{"s": round(s + w.start, 2), "e": round(s + w.end, 2), "t": w.word.strip()} for g in segs for w in (g.words or [])
            if s + w.start < s + CH or i == n - 1]
    json.dump(rows, open(out, "w"))
    print(f"[{guest}] chunk {i+1}/{n} done in {time.time()-t0:.0f}s", flush=True)
words = [r for i in range(n) for r in json.load(open(work / f"chunk_{i:02d}.json"))]

# ---- who is speaking: Gemini listens to each 10-min piece and labels every numbered line (Jules / guest)
sys.path.insert(0, str(TK)); import base64
from gemini import Gemini, load_key
G = Gemini(load_key(TK.parent), json.load(open(TK / "styles" / "smys.json")).get("gemini"))
# lines: break on pause > 0.5 s, sentence end, or 24 words
L, cur = [], []
for k, w in enumerate(words):
    cur.append(k)
    nxt = words[k + 1] if k + 1 < len(words) else None
    if not nxt or nxt["s"] - w["e"] > 0.3 or (w["t"].endswith((".", "?", "!", ",")) and len(cur) >= 3) or len(cur) >= 16:
        L.append(cur); cur = []
spk_f = work / "speakers_v2.json"
spk = json.load(open(spk_f)) if spk_f.exists() else {}
SCHEMA = {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
    "id": {"type": "INTEGER"},
    "speaker": {"type": "STRING", "enum": ["J", "G"], "description": "who says the START of the line: J = Jules (host, woman), G = the guest (man)"},
    "switch_at": {"type": "INTEGER", "description": "only if the other person takes over partway through the line: 0-based index of the first word they say. Omit otherwise."}},
    "required": ["id", "speaker"]}}
for i in range(n):
    s0, s1 = i * CH, min(total, (i + 1) * CH)
    ids = [j for j, ln in enumerate(L) if s0 <= words[ln[0]]["s"] < s1]
    if not ids or all(str(j) in spk for j in ids): continue
    piece = work / f"piece_{i:02d}.ogg"
    subprocess.run([FF, "-v", "error", "-y", "-ss", str(s0), "-t", str(s1 - s0), "-i", str(wav), "-c:a", "libopus", "-b:a", "32k", str(piece)], check=True)
    audio_part = {"inlineData": {"mimeType": "audio/ogg", "data": base64.b64encode(piece.read_bytes()).decode()}}
    todo = [j for j in ids if str(j) not in spk]
    for b0 in range(0, len(todo), 40):
        batch = todo[b0:b0 + 40]
        listing = "\n".join(f"{j} [{words[L[j][0]]['s'] - s0:.1f}s] " + " ".join(f"{q}:{words[k]['t']}" for q, k in enumerate(L[j])) for j in batch)
        prompt = (f"This is a 10-minute piece of a recorded interview. Two people talk: Jules (the host, a woman) and {full} (the guest, a man). "
                  f"Below are some lines of the machine transcript of this piece; the time is seconds into THIS audio, and every word is prefixed with its index in the line. "
                  f"Listen to the audio around each line's time and say who speaks the start of the line (J or G). If the other person starts talking partway through the line, "
                  f"give switch_at = the index of their first word. Short reactions (yeah, right, mm-hm, okay) count too: label them by the voice you hear, not by what would make sense. "
                  f"Return one object per line id, all {len(batch)} of them.\n\n{listing}")
        for attempt in range(3):
            res = G.generate([audio_part, {"text": prompt}], schema=SCHEMA, temperature=0.1)
            got = {int(r["id"]): r for r in res if isinstance(r, dict) and "id" in r}
            for j in batch:
                if j in got: spk[str(j)] = [got[j]["speaker"], got[j].get("switch_at")]
            missing = [j for j in batch if str(j) not in spk]
            if not missing: break
            print(f"[{guest}] piece {i+1}: {len(missing)} lines unlabelled, asking again", flush=True)
        json.dump(spk, open(spk_f, "w"))
    json.dump(spk, open(spk_f, "w"))
    try: piece.unlink(missing_ok=True)
    except OSError: pass
    print(f"[{guest}] speakers labelled for piece {i+1}/{n}", flush=True)
name = {"J": "Jules", "G": guest}
sm = [None] * len(words)
for j, ln in enumerate(L):
    lab, sw = spk.get(str(j), ["?", None])
    for q, k in enumerate(ln):
        who = lab if not (isinstance(sw, int) and 0 < sw <= q) else ("G" if lab == "J" else "J")
        sm[k] = name.get(who, "?")
# turns: change of speaker, or a pause > 1.5 s, starts a new line
hh = lambda x: f"{int(x//3600):02d}:{int(x%3600//60):02d}:{int(x%60):02d}"
lines, cur = [], None
for w, spk in zip(words, sm):
    if cur and (spk != cur["spk"] or w["s"] - cur["e"] > 1.5 or len(cur["t"]) > 90):
        lines.append(cur); cur = None
    if cur is None: cur = {"spk": spk, "s": w["s"], "e": w["e"], "t": []}
    cur["t"].append(w["t"]); cur["e"] = w["e"]
if cur: lines.append(cur)
out, prev = [], None
for L in lines:
    txt = " ".join(L["t"])
    if L["spk"] == prev and out: out[-1] += " " + txt if not out[-1].endswith("\n") else txt
    else: out.append(f"\n[{hh(L['s'])}] {L['spk']}: {txt}")
    prev = L["spk"]
(ep / "in" / "transcript").mkdir(parents=True, exist_ok=True)
dst = ep / "in" / "transcript" / f"{guest}_Interview_raw.txt"
dst.write_text(f"# {guest} — main interview, machine transcript. Speakers labelled by Gemini from the audio (check before quoting). "
               f"Source: {os.path.basename(cam)}. Times = camera file time.\n" + "\n".join(out) + "\n")
json.dump([dict(w, spk=s_) for w, s_ in zip(words, sm)], open(work / "words_labelled.json", "w"))
print(f"[{guest}] DONE -> {dst}  ({len(out)} turns, {total/60:.0f} min)")
