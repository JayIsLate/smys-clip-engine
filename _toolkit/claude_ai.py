"""
Claude as the first editor, from inside the app (no chat needed).

  key   : ANTHROPIC_API_KEY in the environment or SMYS/.env  (same file as the Gemini key)
  model : styles/smys.json -> "claude": {"model": ...}   default claude-sonnet-5-5

  smys.py write NN            read the delivered transcript(s) + timed transcript + markers and write
                              cut_sheet.json (clips + extras) and quotes.json (carousel) following the house rules.
                              Existing files are kept unless --redo; existing clip ids are never reused.
"""
import json, os, re, time, urllib.request, urllib.error
from pathlib import Path

API = "https://api.anthropic.com/v1/messages"
DEFAULTS = {"model": "claude-sonnet-5-5", "max_tokens": 16000}


def load_key(root):
    k = os.environ.get("ANTHROPIC_API_KEY")
    if k:
        return k.strip()
    for p in (Path(root) / ".env", Path(root) / "_toolkit" / ".env"):
        if p.exists():
            for line in p.read_text().splitlines():
                if line.strip().startswith("ANTHROPIC_API_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("no Claude key: add ANTHROPIC_API_KEY=... to SMYS/.env (console.anthropic.com -> API keys)")


def ask(key, cfg, system, user, log=None, images=None):
    """images: optional list of (label, jpeg_path) shown to Claude before the text."""
    cfg = {**DEFAULTS, **(cfg or {})}
    content = []
    for label, path in (images or []):
        try:
            import base64
            content.append({"type": "text", "text": label})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(Path(path).read_bytes()).decode()}})
        except Exception as e:
            content.append({"type": "text", "text": f"({label}: image unavailable — {e})"})
    content.append({"type": "text", "text": user})
    body = {"model": cfg["model"], "max_tokens": cfg["max_tokens"], "system": system,
            "messages": [{"role": "user", "content": content if images else user}]}
    if cfg.get("thinking", "off") == "off":
        body["thinking"] = {"type": "disabled"}             # structured JSON jobs: thinking ate the whole output budget and returned no text
    req = urllib.request.Request(API, data=json.dumps(body).encode(), method="POST",
                                 headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                j = json.loads(r.read().decode())
            txt = "".join(p.get("text", "") for p in j.get("content", []))
            if not txt.strip():
                raise SystemExit(f"Claude returned no text (stop={j.get('stop_reason')}, {j.get('usage', {}).get('output_tokens')} output tokens) — "
                                 "if this repeats, lower claude.max_tokens pressure by trimming the transcript or check the model name")
            u = j.get("usage", {})
            msg = f"  claude {cfg['model']}: in {u.get('input_tokens')} out {u.get('output_tokens')}" + (f"  !! hit max_tokens ({cfg['max_tokens']}) — reply is cut off" if j.get("stop_reason") == "max_tokens" else "")
            try:
                if log and hasattr(log, "name"):
                    d = Path(log.name).parent / "claude"; d.mkdir(exist_ok=True)
                    (d / time.strftime("%Y%m%d-%H%M%S.txt")).write_text(f"### stop={j.get('stop_reason')} {msg}\n\n{txt}")
            except Exception: pass
            print(msg)
            if log: log.write(msg + "\n"); log.flush()
            return txt
        except urllib.error.HTTPError as e:
            m = e.read().decode(errors="replace")[:500]
            if e.code == 400 and "thinking" in m and "thinking" in body:
                body.pop("thinking"); req = urllib.request.Request(API, data=json.dumps(body).encode(), method="POST", headers=req.headers); continue
            if e.code in (429, 500, 529, 503) and attempt < 3:
                time.sleep(8 * (attempt + 1)); continue
            raise SystemExit(f"Claude API {e.code}: {m}")
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < 3:
                time.sleep(5); continue
            raise SystemExit(f"Claude API unreachable: {e}")


def extract_json(txt):
    """The reply is JSON, possibly inside a ```json fence or with a sentence around it. A cut-off reply is repaired
    by dropping the incomplete tail (the last complete items survive)."""
    m = re.search(r"```(?:json)?\s*(\{.*?)\s*```", txt, re.S)
    s = m.group(1) if m else txt[txt.find("{"):]
    try:
        return json.loads(s[: s.rfind("}") + 1])
    except json.JSONDecodeError:
        pass
    # strip trailing prose, then try shorter and shorter prefixes ending at a '}' with the brackets closed
    cuts = [i for i, ch in enumerate(s) if ch == "}"]
    for cut in reversed(cuts[-400:]):
        head = s[: cut + 1]
        opens = [c for c in head if c in "[{"]; closes = [c for c in head if c in "]}"]
        stack = []
        for ch in head:
            if ch in "[{": stack.append(ch)
            elif ch in "]}" and stack: stack.pop()
        tail = "".join("]" if c == "[" else "}" for c in reversed(stack))
        try:
            out = json.loads(head + tail)
            print(f"  (reply was cut off — kept the complete part, {len(head)} of {len(s)} chars)")
            return out
        except json.JSONDecodeError:
            continue
    raise SystemExit("Claude's reply was not valid JSON — raw reply saved in _work/claude/")


def pdf_text(path):
    try:
        from pypdf import PdfReader
    except ImportError:
        raise SystemExit("pip3 install pypdf  (setup.sh does this)")
    return "\n".join((p.extract_text() or "") for p in PdfReader(str(path)).pages)


def delivered_transcripts(epdir):
    out = []
    tdir = epdir / "in" / "transcript"
    if not tdir.exists():
        return out
    for f in sorted(tdir.iterdir()):
        if f.name.startswith(".") or not f.is_file():
            continue
        if f.suffix.lower() == ".pdf":
            out.append((f.name, pdf_text(f)))
        elif f.suffix.lower() in (".txt", ".md", ".srt", ".vtt"):
            out.append((f.name, f.read_text(errors="replace")))
        elif f.suffix.lower() == ".docx":
            try:
                import docx
                out.append((f.name, "\n".join(p.text for p in docx.Document(str(f)).paragraphs)))
            except ImportError:
                print(f"  skipping {f.name}: pip3 install python-docx")
    return out


SYSTEM = """You are the first editor on Show Me Your Stack (SMYS), a tech interview show hosted by Jules. You turn one
interview into a set of social clips and a quote carousel, by writing two JSON files the render toolkit consumes.
You are precise with timestamps, you never stitch quotes across sections, and you only ever reply with one JSON object."""

RULES = """HOUSE RULES
Clips (6-10 candidates, each 30-75 s, every clip has a `hook` = the strongest line, as the viewer will read it):
- kind "featurebug" / "skillissue": Jules names a thing, the guest says FEATURE or BUG (or SKILL ISSUE) and explains.
  A rapid-fire run of several short verdicts = one clip; a long single answer = its own clip. 9:16 + 16:9, tight jump-cut edit.
  overlays: one {topic, verdict, from, verdict_from, to} per question. verdict_from = the moment the guest SAYS the verdict word.
- kind "interview": strong conversational moments (hot takes, confessions, concrete numbers, laughs). One continuous take.
  Set "presets": {"16x9": "twitter", "9x16": "default"}. A strong first line, a complete thought, a clean out.
- Mix: the Feature/Bug material + 4-6 interview moments. Prefer complete answers; start on the question or first strong line.
- ranges: coarse keep regions in MASTER seconds taken from the timed transcript; the toolkit tightens pauses itself.
  Use several ranges to skip a tangent. Never include crew talk, retakes ("we'll cut that"), or the intro/outro stack lines.
- fixes: {"misheard": "Correct"} for names/products the timed transcript got wrong (compare with the delivered transcript).
- extras: 2-4 runner-ups with from/to, hook, why — not rendered.
- ids "01", "02"… in interview order; slugs CamelCase, no spaces.

Carousel (quotes.json, 8-14 slides, 1080x1350). Exact shape:
  {"slides": [{"id": "01", "slug": "CamelCase", "frames": [{"photo": "frame@123.4", "text": "...", "color": "white", "focus": [0.5, 0.4]}, ...]}, ...], "_trims": [...], "_clear_with_guest": [...]}
- frames is a LIST of 1-3 frame objects: 1 = one full-bleed quote, 2 = setup + punchline, 3 = three-beat stack. Don't force a third beat.
- Quotes verbatim from the DELIVERED transcript (cleaner), in transcript order, from ONE stretch of conversation per slide.
- Colour marks the speaker: the guest's lines are white, Jules's (the host, usually off camera) are yellow — set "color" on every frame.
  Trim long sentences and list every trim in "_trims".
- Skip anything built on a term the delivered transcript flags as uncertain (brackets). photo = a filename prefix from the list;
  vary photos across slides; focus [x, y] 0-1 keeps faces clear of the caption at the bottom (y ≈ 0.35-0.45).
- photo for a frame can also be "frame@<master seconds>": the toolkit grabs that frame from the master camera (add ":B" for cam B).
  Pick a moment ~1 s after the speaker starts the quoted line (mouth open mid-word reads worse than a pause); vary moments.
  With frame grabs you may omit focus — the toolkit centres on the guest's face. Add "zoom": 0.6 (tight) .. 1 (full frame) per frame
  for variety: a locked-off camera gives identical grabs, so alternate wide and tight and pick moments with different gestures.
  Use the second camera ("frame@123.4:B") on some slides when the episode has one.
- "_clear_with_guest": anything that needs checking before posting (family, headcounts, named tools, money)."""


NO_PHOTOS = 'No photos: set "quotes": null.'


def producer_notes(epdir):
    """in/producer_notes.md (or any in/*.md): the producer's own picks / instructions for this episode."""
    out = []
    for f in sorted((epdir / "in").glob("*.md")):
        try: out.append(f"### {f.name}\n{f.read_text()[:20000]}")
        except Exception: pass
    return "\n\n".join(out)


def build_prompt(ep, timed, markers, delivered, photos, existing_ids, want_quotes, producer_notes="", quotes_only=False):
    d = "\n\n".join(f"### {n}\n{t[:60000]}" for n, t in delivered) or "(no delivered transcript)"
    head_json = "{" if quotes_only else '{"cut_sheet": {"_mix": "...", "clips": [...], "extras": [...]}, '
    photo_line = ("Photos in in/photos: " + ", ".join(photos) + ". Prefer these for the guest's single-quote slides; use frame@ grabs (below) for exchanges and for variety."
                  if photos else 'No photos in in/photos: every slide uses frame grabs from the footage (photo: "frame@<master seconds>").')
    return f"""Guest: {ep.get('guest')} ({ep.get('company', '')}). Episode master duration {ep['cams'][ep['master']]['duration']:.0f} s.
{"Already-used clip ids (do not reuse): " + ", ".join(existing_ids) if existing_ids else ""}
{photo_line}

{RULES}

## Producer notes (highest priority — the producer has already picked these; build clips around them)
{producer_notes or "(none)"}

## Markers found in the timed transcript
{markers or "(none)"}

## Timed transcript (MASTER seconds; may contain transcription errors)
{timed[:120000]}

## Delivered transcript(s) (speaker-labelled, no timing, cleaner wording; uncertain terms in brackets)
{d}

Reply with ONE JSON object:
{head_json}"quotes": {{"slides": [...], "_trims": [...], "_clear_with_guest": [...]}} {"" if (want_quotes or quotes_only) else "(or null)"},
 "notes": "3-6 lines for the producer: what you picked and why, anything to confirm (verdict tags, names), what you left out"}}
{"(Quotes only this time: the cut sheet already exists — do not return one. Build the carousel from the whole interview.)" if quotes_only else ""}"""


# ----------------------------------------------------------------------------- conversation carousel (convo.json)
CONVO_SYSTEM = """You are the first editor on Show Me Your Stack (SMYS), a tech interview show hosted by Jules. You plan
conversation carousels: Instagram slides built from two frames of the footage, each frame captioned with one spoken line,
so the slides read like a transcript of the exchange. You are precise with timestamps. Reply with ONE compact JSON object and
nothing else: no commentary before or after it, no markdown fence, no reasoning."""

CONVO_RULES = """CONVERSATION CAROUSEL RULES (convo.json)
- One set per clip listed below, same id and slug, in interview order. Each set = 8-12 lines (an EVEN number: two per slide).
- A line = one spoken sentence or fragment, as the viewer reads it: verbatim from the delivered transcript when it exists,
  lightly cleaned (drop ums, false starts), max ~90 characters. Keep the back-and-forth: include Jules's questions/reactions
  where they make the exchange land. Never merge two moments into one line.
- "who": "jules" for the host, "{guest_key}" for the guest. "at": MASTER seconds when that line STARTS, read off the timed
  transcript (the toolkit grabs a video frame at that time, so it must be while that person is talking).
- Each set should stand alone: first line sets up, last line is the payoff. Jules's lines render yellow, the guest's white — so get "who" right.
- Skip anything built on a term the delivered transcript flags as uncertain (brackets), crew talk, sponsor reads.
Reply: {"sets": [{"id": "01", "slug": "Same", "layout": "stack", "lines": [{"who": "...", "at": 123.4, "text": "..."}, ...]}, ...],
        "notes": "1-3 lines: anything to confirm before posting"}"""


def _window_timed(timed, clips, pad=30.0):
    """Only the timed-transcript lines inside the clips' ranges (±pad s): a smaller, sharper prompt."""
    wins = [(c["ranges"][0][0] - pad, c["ranges"][-1][1] + pad) for c in clips if c.get("ranges")]
    out = []
    for line in timed.splitlines():
        m = re.match(r"\[(\d+):(\d+(?:\.\d+)?)\]", line)
        if not m: continue
        t = int(m.group(1)) * 60 + float(m.group(2))
        if any(a <= t <= b for a, b in wins): out.append(line)
    return "\n".join(out) if out else timed


MORE_RULES = """FIND MORE CAROUSELS
You are given the WHOLE episode. Propose {n} NEW conversation sets that are NOT already covered by the existing sets listed
(different moments, different topics — an exchange that overlaps an existing set is a duplicate). Go for the exchanges that
read best as slides: a sharp claim, a surprising admission, a funny back-and-forth, a concrete opinion about a tool, a story
with a payoff. Gemini's moment list is a hint, not a limit. Spread the picks across the episode."""


def build_more_prompt(ep, timed, delivered, existing, moments, guest_key, n, brief=""):
    d = "\n\n".join(f"### {nm}\n{t[:60000]}" for nm, t in delivered) or "(no delivered transcript)"
    ex = "\n".join(f"- {x['id']} {x.get('slug')}: {x['lines'][0]['at']:.0f}-{x['lines'][-1]['at']:.0f} s — {x['lines'][0]['text'][:60]}" for x in existing if x.get("lines")) or "(none yet)"
    mo = "\n".join(f"- {m.get('at', m.get('start', 0)):.0f} s ({m.get('len', m.get('dur', 0))} s): {m.get('hook') or m.get('text', '')}" for m in moments[:60]) or "(none)"
    rules = CONVO_RULES.replace('{guest_key}', guest_key).replace("- One set per clip listed below, same id and slug, in interview order. Each set", f"- Exactly {n} sets, ids starting at {str(len(existing) + 1).zfill(2)}, each with a short CamelCase slug. Each set")
    return f"""Guest: {ep.get('guest')} ({ep.get('company', '')}). Host: Jules.

{MORE_RULES.replace('{n}', str(n))}
{('PRODUCER BRIEF: ' + brief) if brief else ''}

{rules}

## Existing sets (do NOT repeat these moments)
{ex}

## Gemini's moment list (hints)
{mo}

## Timed transcript (MASTER seconds; may contain transcription errors)
{timed[:160000]}

## Delivered transcript(s) (speaker-labelled, cleaner wording)
{d}"""


def build_convo_prompt(ep, timed, delivered, clips, guest_key):
    timed = _window_timed(timed, clips)
    d = "\n\n".join(f"### {n}\n{t[:40000]}" for n, t in delivered) or "(no delivered transcript)"
    cl = "\n".join(f"- {c['id']} {c.get('slug')}: master {c['ranges'][0][0]:.1f}-{c['ranges'][-1][1]:.1f} s — {c.get('hook', '')}" for c in clips)
    return f"""Guest: {ep.get('guest')} ({ep.get('company', '')}). Host: Jules.

{CONVO_RULES.replace('{guest_key}', guest_key)}

## Clips to build a set for (master seconds)
{cl}

## Timed transcript (MASTER seconds; may contain transcription errors)
{timed[:120000]}

## Delivered transcript(s) (speaker-labelled, cleaner wording)
{d}"""
