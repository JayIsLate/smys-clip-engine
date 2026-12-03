"""
Gemini as a second editor for SMYS. REST only (urllib), no SDK.

  key    : GEMINI_API_KEY in the environment, or a line GEMINI_API_KEY=... in SMYS/.env or _toolkit/.env
  model  : styles/smys.json -> "gemini": {"model": ..., "segment_s": ..., "fps": ...}
  uploads: resumable (8 MB chunks) and cached per file in <work>/gemini/uploads.json with the file's
           expiry, so re-running a command never re-uploads a file Google still has.

Two jobs:
  find_moments(video, transcript, offset)  -> list of candidate clip moments in MASTER seconds
  review_clip(video, srt, rules)           -> QA notes for a rendered clip
"""
import json, os, time, urllib.request, urllib.error
from pathlib import Path

API = "https://generativelanguage.googleapis.com"
CHUNK = 8 * 1024 * 1024
DEFAULTS = {"model": "auto", "segment_s": 1200, "fps": 1, "media_resolution": "default", "max_moments": 14}


def load_key(root):
    k = os.environ.get("GEMINI_API_KEY")
    if k:
        return k.strip()
    for p in (Path(root) / ".env", Path(root) / "_toolkit" / ".env"):
        if p.exists():
            for line in p.read_text().splitlines():
                line = line.strip()
                if line.startswith("GEMINI_API_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("no Gemini key: export GEMINI_API_KEY=... or put GEMINI_API_KEY=... in SMYS/.env")


class Gemini:
    def __init__(self, key, cfg=None, work=None, log=None, budget_left=lambda: 1e9):
        self.key = key
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.work = Path(work) if work else None
        self.log = log
        self.budget_left = budget_left
        self.cache_f = (self.work / "gemini" / "uploads.json") if self.work else None
        self.cache = json.load(open(self.cache_f)) if self.cache_f and self.cache_f.exists() else {}

    # ------------------------------------------------------------------ http
    def _req(self, method, url, body=None, headers=None, raw=False, timeout=600):
        h = {"x-goog-api-key": self.key}
        h.update(headers or {})
        data = body if (raw or body is None) else json.dumps(body).encode()
        if not raw and body is not None:
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    txt = r.read().decode() if r.length != 0 else ""
                    return r.headers, (json.loads(txt) if txt.strip().startswith("{") else txt)
            except urllib.error.HTTPError as e:
                msg = e.read().decode(errors="replace")[:600]
                if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                    wait = 5 * (attempt + 1)
                    self._log(f"  {e.code} from Gemini, retrying in {wait}s: {msg[:120]}")
                    time.sleep(wait); continue
                raise SystemExit(f"Gemini {e.code}: {msg}")
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt < 3:
                    time.sleep(5 * (attempt + 1)); continue
                raise SystemExit(f"Gemini unreachable: {e}")

    def _log(self, s):
        print(s)
        if self.log:
            self.log.write(s + "\n"); self.log.flush()

    def _save_cache(self):
        if self.cache_f:
            self.cache_f.parent.mkdir(parents=True, exist_ok=True)
            json.dump(self.cache, open(self.cache_f, "w"), indent=1)

    # ------------------------------------------------------------------ models
    def list_models(self):
        _, j = self._req("GET", f"{API}/v1beta/models?pageSize=100")
        return [m["name"].split("/", 1)[1] for m in j.get("models", []) if "generateContent" in m.get("supportedGenerationMethods", [])]

    def resolve_model(self):
        """'auto' -> the newest plain Flash model the key can use (not lite / image / tts / preview if a GA one exists)."""
        if self.cfg["model"] != "auto":
            return self.cfg["model"]
        import re
        names = self.list_models()
        def ver(n):
            m = re.search(r"gemini-(\d+(?:\.\d+)?)", n); return float(m.group(1)) if m else 0
        flash = [n for n in names if "flash" in n and not re.search(r"lite|image|tts|audio|live|embedding|thinking|8b", n)]
        ga = [n for n in flash if "preview" not in n and "exp" not in n] or flash
        if not ga:
            raise SystemExit("no Flash model available to this key; set gemini.model in styles/smys.json. Have: " + ", ".join(names))
        pick = sorted(ga, key=lambda n: (ver(n), len(n)))[-1]
        self.cfg["model"] = pick; self._log(f"  model: {pick} (auto)")
        return pick

    # ------------------------------------------------------------------ files
    def upload(self, path, mime="video/mp4"):
        """Resumable upload; returns {'uri','name'}. Cached while Google still holds the file.
        Returns None (and leaves state on disk) if the time budget ran out mid-upload — call again."""
        path = Path(path); key = str(path.resolve())
        st = path.stat(); sig = f"{st.st_size}:{int(st.st_mtime)}"
        c = self.cache.get(key)
        if c and c.get("sig") == sig and c.get("uri") and c.get("expires", 0) > time.time() + 600:
            if self._state(c["name"]) == "ACTIVE":
                return c
        if not c or c.get("sig") != sig or not c.get("session"):
            # start a resumable session
            h, _ = self._req("POST", f"{API}/upload/v1beta/files",
                             body={"file": {"display_name": path.name}},
                             headers={"X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Command": "start",
                                      "X-Goog-Upload-Header-Content-Length": str(st.st_size),
                                      "X-Goog-Upload-Header-Content-Type": mime})
            c = {"sig": sig, "session": h.get("X-Goog-Upload-URL"), "offset": 0, "size": st.st_size}
            self.cache[key] = c; self._save_cache()
            self._log(f"  upload start: {path.name} ({st.st_size/1e9:.2f} GB)")
        # find committed offset (survives a killed process)
        try:
            h, _ = self._req("POST", c["session"], body=b"", raw=True, headers={"X-Goog-Upload-Command": "query"})
            c["offset"] = int(h.get("X-Goog-Upload-Size-Received", c["offset"]))
        except SystemExit:
            pass
        with open(path, "rb") as f:
            while c["offset"] < st.st_size:
                if self.budget_left() < 25:
                    self._save_cache(); return None
                f.seek(c["offset"]); data = f.read(CHUNK)
                last = c["offset"] + len(data) >= st.st_size
                h, j = self._req("POST", c["session"], body=data, raw=True,
                                 headers={"X-Goog-Upload-Command": "upload, finalize" if last else "upload",
                                          "X-Goog-Upload-Offset": str(c["offset"]),
                                          "Content-Type": "application/octet-stream"}, timeout=300)
                c["offset"] += len(data)
                if c["offset"] % (CHUNK * 8) == 0 or last:
                    self._log(f"  upload {path.name}: {c['offset']/st.st_size*100:5.1f}%")
                    self._save_cache()
                if last:
                    fi = j["file"] if isinstance(j, dict) else {}
                    c.update({"uri": fi.get("uri"), "name": fi.get("name"),
                              "expires": _parse_rfc3339(fi.get("expirationTime")) or time.time() + 47 * 3600})
                    c.pop("session", None); self._save_cache()
        # wait for processing
        while True:
            s = self._state(c["name"])
            if s == "ACTIVE":
                return c
            if s == "FAILED":
                self.cache.pop(key, None); self._save_cache()
                raise SystemExit(f"Gemini failed to process {path.name}")
            if self.budget_left() < 15:
                return None
            time.sleep(5)

    def _state(self, name):
        try:
            _, j = self._req("GET", f"{API}/v1beta/{name}", timeout=60)
            return j.get("state", "UNKNOWN") if isinstance(j, dict) else "UNKNOWN"
        except SystemExit:
            return "MISSING"

    # ------------------------------------------------------------------ generate
    def generate(self, parts, schema=None, system=None, temperature=0.3, _retry=2):
        try:
            return self._generate(parts, schema, system, temperature)
        except json.JSONDecodeError as e:
            if _retry <= 0: raise SystemExit(f"Gemini returned malformed JSON twice: {e}")
            self._log(f"  malformed JSON from Gemini ({e}) — retrying")
            return self.generate(parts, schema, system, min(1.0, temperature + 0.2), _retry - 1)

    def _generate(self, parts, schema=None, system=None, temperature=0.3):
        body = {"contents": [{"role": "user", "parts": parts}],
                "generationConfig": {"temperature": temperature, "maxOutputTokens": 8192}}
        if schema:
            body["generationConfig"]["responseMimeType"] = "application/json"
            body["generationConfig"]["responseSchema"] = schema
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        _, j = self._req("POST", f"{API}/v1beta/models/{self.resolve_model()}:generateContent", body=body, timeout=900)
        try:
            txt = j["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError):
            raise SystemExit(f"Gemini returned no text: {json.dumps(j)[:500]}")
        usage = j.get("usageMetadata", {})
        self._log(f"  tokens: in {usage.get('promptTokenCount')} out {usage.get('candidatesTokenCount')}")
        if not schema: return txt
        try:
            return json.loads(txt)
        except json.JSONDecodeError:
            # a truncated array: salvage the complete objects
            cut = txt.rfind("},")
            if txt.lstrip().startswith("[") and cut > 0:
                try:
                    fixed = json.loads(txt[:cut + 1] + "]"); self._log(f"  salvaged {len(fixed)} item(s) from truncated JSON"); return fixed
                except json.JSONDecodeError: pass
            raise

    def image_part(self, path):
        import base64
        return {"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(Path(path).read_bytes()).decode()}}

    FRAMING_SCHEMA = {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "cam": {"type": "STRING"},
        "guest_x": {"type": "NUMBER", "description": "horizontal centre of the GUEST's face/body, 0 = left edge, 1 = right edge, averaged over the frames"},
        "guest_y": {"type": "NUMBER", "description": "vertical centre of the guest's face, 0 = top, 1 = bottom"},
        "host_x": {"type": "NUMBER", "description": "horizontal centre of the HOST's (Jules's) face, 0-1, or -1 if she is not in this camera"},
        "host_y": {"type": "NUMBER", "description": "vertical centre of the host's face, 0-1, or -1"},
        "static": {"type": "BOOLEAN", "description": "true if framing is the same in every frame (locked-off camera)"},
        "people": {"type": "INTEGER", "description": "how many people are visible"},
        "notes": {"type": "STRING", "description": "one line: framing, who is where, anything that makes a 9:16 crop hard"}},
        "required": ["cam", "guest_x", "guest_y", "host_x", "host_y", "static", "people", "notes"]}}

    def framing(self, strips, guest):
        """strips: {cam_letter: path_to_frames_jpg}. Returns per-cam guest position + static/roaming."""
        parts = []
        for L, p in strips.items():
            parts.append({"text": f"Camera {L}: five frames from across the recording, left to right in time, each labelled with its time."})
            parts.append(self.image_part(p))
        parts.append({"text": f"The guest is {guest}; the host is Jules (a woman with long hair). For EACH camera return guest_x/guest_y and host_x/host_y "
                              "as fractions of the frame (-1 when that person is not in the camera), whether the camera is static, how many people are visible, and a one-line note."})
        return self.generate(parts, schema=self.FRAMING_SCHEMA, temperature=0.1)

    PICK_SCHEMA = {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "line": {"type": "INTEGER", "description": "the strip's line number"},
        "best": {"type": "INTEGER", "description": "1-based index of the best frame in that strip, or 0 when no frame shows the named speaker"},
        "why": {"type": "STRING"}},
        "required": ["line", "best", "why"]}}

    VERIFY_SCHEMA = {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "line": {"type": "INTEGER"}, "eyes": {"type": "STRING", "enum": ["open", "half", "closed", "down", "away"]},
        "gaze": {"type": "STRING", "enum": ["camera_or_person", "down", "away"]}, "hand_on_face": {"type": "BOOLEAN"},
        "sharp": {"type": "BOOLEAN"}, "right_person": {"type": "BOOLEAN"}, "why": {"type": "STRING"}},
        "required": ["line", "eyes", "gaze", "hand_on_face", "sharp", "right_person", "why"]}}

    def verify_frames(self, tiles):
        """tiles: list of (line_no, path, who). A second look at the frames already picked, one face each: ok = eyes fully open, face
        clear and sharp, not mid-blink, not looking down or away, no hand on the face or hair, and the right person. Returns {line_no: ok}."""
        parts = [{"text": "Each image is ONE frame chosen for a still-image quote carousel. Judge it strictly, as a photo editor would: "
                          "ok only if the eyes are fully open (not half-closed, not mid-blink, not squinting shut), the face is sharp, the person is "
                          "looking at the camera or the other person (not down, not away), there is no hand on the face or in the hair, and the "
                          "frame shows the named person. Anything else is not ok."}]
        for ln, path, who in tiles:
            parts.append({"text": f"Line {ln}" + (f" — should show {who}" if who else "")}); parts.append(self.image_part(path))
        parts[0]["text"] += (" Report each attribute separately and literally: eyes (open / half / closed / down / away -- look at the eyelids: "
                            "if you cannot see the iris and pupil of both eyes, it is not open), gaze, hand_on_face, sharp, right_person.")
        out = self.generate(parts, schema=self.VERIFY_SCHEMA, temperature=0.0)
        return {int(r["line"]): (r.get("eyes") == "open" and r.get("gaze") == "camera_or_person" and not r.get("hand_on_face")
                                 and r.get("sharp", True) and r.get("right_person", True)) for r in out}

    def pick_frames(self, strips, exclude=None):
        """strips: list of (line_no, path, n_frames). Each strip = candidate frames of one person around the moment a line is said.
        Returns {line_no: best_index (1-based)}. Rejects closed eyes, mid-blink, mouth caught mid-word, motion blur, looking away."""
        parts = [{"text": "Each image below is a strip of candidate frames (numbered 1..n, left to right) of one person at the moment they say a line, "
                          "for a still-image carousel. For EACH strip pick the single best usable frame. The one hard rule: eyes OPEN and clear — "
                          "never a frame with closed, half-closed or mid-blink eyes. Beyond that prefer no motion blur and the face toward the camera or "
                          "the other person; a mouth open mid-word is fine; a natural smile or an expressive gesture beats a neutral face. A strip may mix two cameras "
                          "(a close-up and a wide shot): prefer the close-up when it clearly shows the speaker's face; never pick a frame where the speaker "
                          "is absent, cut off, or the camera is moving."}]
        for item in strips:
            ln, path, n = item[0], item[1], item[2]; who = item[3] if len(item) > 3 else None
            ex = (exclude or {}).get(ln) or []
            parts.append({"text": f"Line {ln}: {n} frames" + (f" — the speaker is {who}; pick ONLY a frame that shows {who}. If none of the frames shows {who}'s face, answer best = 0." if who else "")
                          + (f" Frames {', '.join(str(x) for x in ex)} were already rejected (eyes closed / looking away): do NOT pick them." if ex else "")})
            parts.append(self.image_part(path))
        out = self.generate(parts, schema=self.PICK_SCHEMA, temperature=0.1)
        return {int(r["line"]): int(r["best"]) for r in out if r.get("best") is not None}

    TURNS_SCHEMA = {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "start": {"type": "NUMBER", "description": "seconds into THIS video"},
        "end": {"type": "NUMBER"},
        "who": {"type": "STRING", "enum": ["host", "guest", "both", "none"]}},
        "required": ["start", "end", "who"]}}

    def speaker_turns(self, up, seg_len, guest):
        """Who is talking, as continuous turns covering the whole segment (host = Jules, guest = the interviewee)."""
        system = ("You transcribe WHO is speaking in a two-person interview, not what they say. Watch and listen: lips, who the "
                  "other person is looking at, voice. Return continuous turns that cover the whole video from 0 to its end, "
                  "splitting on every speaker change (down to 0.5 s). 'both' only for real overlap, 'none' for silence.")
        prompt = (f"Host: Jules (woman, long hair). Guest: {guest}. This video is {seg_len:.0f} s long; timestamps are seconds into THIS video. "
                  "List the speaker turns in order.")
        return self.generate([self.video_part(up), {"text": prompt}], schema=self.TURNS_SCHEMA, system=system, temperature=0.1)

    SHOTS_SCHEMA = {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "frame": {"type": "INTEGER", "description": "the frame's label number"},
        "kind": {"type": "STRING", "enum": ["guest", "host", "two_shot", "screen", "other"], "description": "guest = the guest alone; host = Jules alone; two_shot = both; screen = screen recording / slides"},
        "guest_x": {"type": "NUMBER", "description": "horizontal centre of the GUEST's face, 0-1 (if the guest is not in frame, the centre of the main subject)"},
        "guest_y": {"type": "NUMBER", "description": "vertical centre of that face, 0-1"},
        "host_x": {"type": "NUMBER", "description": "horizontal centre of the HOST's face, 0-1, or -1 if not visible"}},
        "required": ["frame", "kind", "guest_x", "guest_y", "host_x"]}}

    def shot_framing(self, strip_paths, guest):
        """strip_paths: list of (path, [frame numbers on that strip]). One result per frame: shot kind + face positions."""
        parts = [{"text": f"These are single frames from an edited interview video, one per shot, each labelled with a number. The guest is {guest}; the host is Jules (a woman with long hair). "
                          "For EVERY labelled frame return the shot kind and where the faces are, as fractions of that frame."}]
        for p, nums in strip_paths:
            parts.append({"text": f"Strip with frames {nums[0]}-{nums[-1]}, left to right:"}); parts.append(self.image_part(p))
        return self.generate(parts, schema=self.SHOTS_SCHEMA, temperature=0.1)

    def video_part(self, up, start=None, end=None):
        p = {"fileData": {"fileUri": up["uri"], "mimeType": "video/mp4"}}
        meta = {}
        if start is not None: meta["startOffset"] = f"{start:.0f}s"
        if end is not None: meta["endOffset"] = f"{end:.0f}s"
        if self.cfg.get("fps"): meta["fps"] = self.cfg["fps"]
        if meta: p["videoMetadata"] = meta
        return p

    # ------------------------------------------------------------------ jobs
    MOMENT_SCHEMA = {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "start": {"type": "NUMBER", "description": "seconds into THIS video"},
        "end": {"type": "NUMBER"},
        "quote": {"type": "STRING", "description": "the strongest line, verbatim"},
        "why": {"type": "STRING", "description": "one sentence: why this works as a social clip"},
        "energy": {"type": "INTEGER", "description": "1-5"},
        "kind": {"type": "STRING", "enum": ["featurebug", "skillissue", "interview"]},
        "topic": {"type": "STRING", "description": "for featurebug/skillissue: the thing being judged, 1-3 words upper case"},
        "verdict": {"type": "STRING", "enum": ["FEATURE", "BUG", "SKILL ISSUE", "NONE"]},
        "verdict_at": {"type": "NUMBER", "description": "seconds into THIS video when the guest says the verdict word"},
        "cam": {"type": "STRING", "description": "which angle reads better here if two are visible: A or B"},
        "visual": {"type": "STRING", "description": "anything visual worth knowing: gesture, laugh, look to camera, framing problem"}},
        "required": ["start", "end", "quote", "why", "energy", "kind"]}}

    def find_moments(self, up, transcript_txt, markers_txt, seg_start, seg_end, offset, guest, show_rules):
        system = ("You are the second editor on a social video team. You watch interview footage and find the moments "
                  "that will work as 30-75 second vertical clips. You listen for complete thoughts with a strong first line "
                  "and a clean out, you notice delivery (laughs, pauses, looks to camera, gestures) that a transcript misses, "
                  "and you give exact timestamps. Timestamps are seconds into the video you were given.")
        prompt = (f"Show: Show Me Your Stack. Guest: {guest}. This video is master time {offset+seg_start:.0f}s to {offset+seg_end:.0f}s "
                  f"of the interview; add {offset+seg_start:.0f} to your timestamps to get master seconds, but REPORT timestamps "
                  f"as seconds into THIS video.\n\n{show_rules}\n\n"
                  f"Return up to {self.cfg['max_moments']} candidate moments, best first. Each 30-75 s. No overlaps. "
                  f"Prefer complete answers; start on the question or the first strong line, end on the punchline or the natural out. "
                  f"For Feature-or-Bug and Skill-Issue answers give the topic, the verdict and when the verdict word is said.\n\n"
                  f"Word-timed transcript of the whole interview (master seconds; it may contain transcription errors):\n{transcript_txt}\n\n"
                  f"Markers found in the transcript:\n{markers_txt}")
        out = self.generate([self.video_part(up, seg_start, seg_end), {"text": prompt}], schema=self.MOMENT_SCHEMA, system=system)
        base = offset + seg_start
        for m in out:
            m["start"] = round(m["start"] + base, 2); m["end"] = round(m["end"] + base, 2)
            if m.get("verdict_at") is not None: m["verdict_at"] = round(m["verdict_at"] + base, 2)
            m["source"] = "gemini"
        return out

    BEATS_SCHEMA = {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "at": {"type": "NUMBER", "description": "seconds into THIS video where the beat lands"},
        "kind": {"type": "STRING", "enum": ["punchline", "laugh", "gesture", "look_to_camera", "emphasis", "question", "reset"]},
        "shot": {"type": "STRING", "enum": ["zoom", "wide"], "description": "what the framing should be FROM this beat: zoom = tight on the face, wide = full frame (keep hands/gestures in)"},
        "why": {"type": "STRING", "description": "a few words"}},
        "required": ["at", "kind", "shot", "why"]}}

    def beats(self, up, start, end, offset, words_txt, guest):
        system = ("You are the editor deciding where to punch in on a single-camera interview clip. Vertical social clip, two framings: "
                  "WIDE (full frame) and ZOOM (87% punch-in on the face). Rule of thumb: go tight on punchlines, confessions, laughs and "
                  "direct looks to camera; stay or go wide when hands and gestures carry the moment, on questions from the host, and to reset "
                  "after a tight stretch. Changes must feel earned: no more than one framing change every ~2.5 s, and never mid-word. "
                  "Timestamps are seconds into the video you were given.")
        prompt = (f"Guest: {guest}. This video is the stretch of the interview that becomes one clip (master {offset+start:.1f}s to {offset+end:.1f}s). "
                  f"Report timestamps as seconds into THIS video.\n\nWhat is said, with timings relative to this video:\n{words_txt}\n\n"
                  f"Return the beats, in order, where the framing should change and what it should change to. Start state is WIDE. "
                  f"Typically 3-8 beats for a 60 s clip. Skip anything that would not change the framing.")
        out = self.generate([self.video_part(up, start, end), {"text": prompt}], schema=self.BEATS_SCHEMA, system=system, temperature=0.2)
        for b in out:
            b["at"] = round(b["at"] + offset + start, 2)
        return out

    QA_SCHEMA = {"type": "OBJECT", "properties": {
        "ok": {"type": "BOOLEAN", "description": "true if it can post as is"},
        "summary": {"type": "STRING", "description": "one line"},
        "notes": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "at": {"type": "NUMBER", "description": "seconds into the clip"},
            "issue": {"type": "STRING"},
            "fix": {"type": "STRING", "description": "what to change, concretely"},
            "severity": {"type": "STRING", "enum": ["fix", "consider", "fyi"]}},
            "required": ["at", "issue", "fix", "severity"]}}},
        "required": ["ok", "summary", "notes"]}

    def review_clip(self, up, srt_txt, rules, fmt, kind):
        system = ("You are the second editor doing final QA on a finished social clip. You watch it at full attention and report "
                  "only things that would make the editor change the file: caption words that do not match what is said, caption "
                  "timing that is off by more than 150 ms, cuts that read as glitches, a punch-in landing mid-word, an overlay or "
                  "verdict tag appearing on the wrong beat, text clipped or covering a face, audio pops or level jumps, a weak "
                  "first second, a late out. Be specific and give the timestamp. If it is good, say so in one line.")
        prompt = (f"Format {fmt}, kind {kind}.\n\nHouse rules:\n{rules}\n\nThe .srt that was burned in:\n{srt_txt}\n\n"
                  f"Review the clip.")
        return self.generate([self.video_part(up), {"text": prompt}], schema=self.QA_SCHEMA, system=system, temperature=0.2)


    NOTES_SCHEMA = {"type": "OBJECT", "properties": {
        "handled": {"type": "ARRAY", "items": {"type": "INTEGER"}, "description": "1-based numbers of the notes you addressed (visual ones: framing, centring, punch-ins/zooms, pacing of cuts)"},
        "crop_shift": {"type": "NUMBER", "description": "move the 9:16 crop window: fraction of the WIDE frame width, + = right, - = left, 0 = leave. A face is ~0.03."},
        "zoom_factor": {"type": "NUMBER", "description": "punch-in tightness as a fraction of the frame height: 0.40 (very tight, face fills the frame) .. 0.70 (gentle); current value is given; 0 = leave as is"},
        "shot_target": {"type": "NUMBER", "description": "seconds between framing changes, 1.5 (busy) .. 5 (calm); 0 = leave"},
        "cuts": {"type": "STRING", "enum": ["leave", "alternate", "zoom", "wide"], "description": "'alternate' wide/tight, 'zoom' tight all through, 'wide' no punch-ins; 'leave' = keep as is"},
        "summary": {"type": "STRING", "description": "one line: what you changed and what you saw"}},
        "required": ["handled", "crop_shift", "zoom_factor", "shot_target", "cuts", "summary"]}

    def apply_notes(self, up, notes, fmt, current):
        """Watch the rendered clip and turn the producer's visual notes into framing / punch-in settings."""
        system = ("You are the picture editor on a social clip. You watch the render and act on the producer's notes about framing, "
                  "centring, zooms/punch-ins and cut pacing by returning settings. The 9:16 version is a vertical crop of a wide 4K camera; "
                  "'centred' means the guest's face sits in the middle of the frame. Punch-ins are the tighter framing that alternates with the wide one. "
                  "Only mark a note handled if it is about the picture; leave caption/wording/cut-point notes for the word editor.")
        prompt = (f"Format {fmt}. Current settings: {json.dumps(current)}.\n\nProducer notes:\n" + "\n".join(f"{i+1}. {n}" for i, n in enumerate(notes)) +
                  "\n\nWatch the clip, then answer: which notes are about the picture, and what settings fix them.")
        return self.generate([self.video_part(up), {"text": prompt}], schema=self.NOTES_SCHEMA, system=system, temperature=0.2)


def _parse_rfc3339(s):
    if not s:
        return None
    try:
        import datetime
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None
