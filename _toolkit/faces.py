"""Face positions for framing — local, free, per segment.

Gemini gives one average face position per person per episode (crop_9x16._host_x/_y, _guest_x/_y). People lean, turn and
move 10–20 % of the frame over an hour, which is a lot inside a tight 9:16 punch-in. So at render time each segment grabs one
frame from the proxy (or the source) and runs OpenCV's bundled Haar cascades (frontal + profile, both directions) to find
where the faces actually are. Detections are assigned left/right by the midpoint between the two Gemini priors (host is
whichever prior is further left), filtered for size and sanity, and cached in _work/faces_<cam>.json keyed by time.
Anything that fails — no OpenCV, no face found, a background false positive — falls back to the Gemini prior, so a render
never breaks because of this.
"""
import json, subprocess, time
from pathlib import Path

_CACHE = {}
_CASC = None
DET_W = 1280          # detection resolution; faces are 60–200 px wide here


def _cv2():
    """OpenCV, installing it into this interpreter's environment on first use if it is missing (one time, ~30 s)."""
    try:
        import cv2; return cv2
    except ImportError:
        pass
    import subprocess, sys
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", "opencv-python-headless<5"],
                       capture_output=True, timeout=600)
        import cv2; return cv2
    except Exception:
        return None


def _cascades():
    global _CASC
    if _CASC is None:
        try:
            cv2 = _cv2()
            if cv2 is None: _CASC = False; return _CASC
            d = cv2.data.haarcascades
            _CASC = {"front": cv2.CascadeClassifier(d + "haarcascade_frontalface_default.xml"),
                     "alt2": cv2.CascadeClassifier(d + "haarcascade_frontalface_alt2.xml"),
                     "prof": cv2.CascadeClassifier(d + "haarcascade_profileface.xml")}
            if any(c.empty() for c in _CASC.values()): _CASC = False
        except Exception:
            _CASC = False
    return _CASC


def grab(src, t, w=DET_W):
    """One frame of `src` at t seconds as a BGR array (or None)."""
    try:
        import cv2, numpy as np
        try:
            import smys as _S; ff = _S.ffbin("ffmpeg")
        except Exception: ff = "ffmpeg"
        p = subprocess.run([ff, "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", str(src), "-frames:v", "1",
                            "-vf", f"scale={w}:-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4", "-"],
                           capture_output=True, timeout=60)
        if not p.stdout: return None
        return cv2.imdecode(np.frombuffer(p.stdout, np.uint8), cv2.IMREAD_COLOR)
    except Exception:
        return None


_YUNET = None
YUNET_FILE = Path(__file__).resolve().parent / "models" / "face_detection_yunet_2023mar.onnx"
YUNET_URL = "https://huggingface.co/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx"


def _yunet():
    """OpenCV's YuNet face detector (handles profiles; no false hits on hair/hands). Ships in _toolkit/models; re-downloaded
    from OpenCV's official Hugging Face mirror if missing. False when unavailable -> Haar fallback."""
    global _YUNET
    if _YUNET is None:
        _YUNET = False
        try:
            cv2 = _cv2()
            if cv2 is None or not hasattr(cv2, "FaceDetectorYN"): return _YUNET
            if not YUNET_FILE.exists() or YUNET_FILE.stat().st_size < 100000:
                import urllib.request
                YUNET_FILE.parent.mkdir(parents=True, exist_ok=True)
                urllib.request.urlretrieve(YUNET_URL, str(YUNET_FILE))
            _YUNET = cv2.FaceDetectorYN.create(str(YUNET_FILE), "", (320, 320), score_threshold=0.6, nms_threshold=0.3, top_k=50)
        except Exception:
            _YUNET = False
    return _YUNET


def detect(img):
    """All plausible faces in a frame: [(x_frac, y_frac, w_frac)]. YuNet (DNN) when available, else Haar frontal + profiles."""
    if img is None: return []
    H, W = img.shape[:2]
    yn = _yunet()
    if yn:
        try:
            yn.setInputSize((W, H)); _, f = yn.detect(img)
            return [] if f is None else [(float((r[0] + r[2] / 2) / W), float((r[1] + r[3] / 2) / H), float(r[2] / W)) for r in f]
        except Exception:
            pass
    import cv2
    cs = _cascades()
    if not cs: return []
    g = cv2.equalizeHist(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
    out = []
    for name in ("front", "alt2", "prof"):
        for (x, y, w, h) in cs[name].detectMultiScale(g, 1.1, 4, minSize=(int(W * 0.035), int(W * 0.035))):
            out.append((float((x + w / 2) / W), float((y + h / 2) / H), float(w / W)))
    for (x, y, w, h) in cs["prof"].detectMultiScale(cv2.flip(g, 1), 1.1, 4, minSize=(int(W * 0.035), int(W * 0.035))):
        out.append((float(1 - (x + w / 2) / W), float((y + h / 2) / H), float(w / W)))
    return out


def _cache_file(epdir, cam):
    return Path(epdir) / "_work" / f"faces2_{cam}.json"


def _load(epdir, cam):
    key = (str(epdir), cam)
    if key not in _CACHE:
        f = _cache_file(epdir, cam)
        try: _CACHE[key] = json.load(open(f)) if f.exists() else {}
        except Exception: _CACHE[key] = {}
    return _CACHE[key]


def _save(epdir, cam):
    f = _cache_file(epdir, cam); f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    json.dump(_CACHE[(str(epdir), cam)], open(tmp, "w"))
    tmp.replace(f)


def faces_at(epdir, ep, cam, t):
    """{'host': [x, y] | None, 'guest': [x, y] | None} at master time t on `cam`, from a frame grab + Haar; cached per 0.5 s.
    Assignment: a detection left of the midpoint between the two priors is the host, right of it the guest (priors swapped
    if the host prior is on the right). Within each side the largest face wins; a face far from its prior (> 0.22 of the
    frame width, or > 0.2 of the height) is rejected as a background hit."""
    epdir = Path(epdir); c = ep["cams"][cam]; cr = c.get("crop_9x16", {})
    hx, hy = cr.get("_host_x"), cr.get("_host_y"); gx, gy = cr.get("_guest_x"), cr.get("_guest_y")
    if gx is None: return {"host": None, "guest": None}
    cache = _load(epdir, cam); k = f"{round(t * 2) / 2:.1f}"
    if k in cache: return cache[k]
    res = {"host": None, "guest": None}
    if _cascades():
        src = epdir / "_work" / f"proxy_{cam}.mp4"
        if not src.exists(): src = epdir / c["file"]
        src_t = t + ep.get("sync", {}).get(cam, {}).get("offset", 0.0)
        dets = detect(grab(src, src_t))
        if hx is not None:
            mid = (hx + gx) / 2; host_left = hx < gx
            for who, px, py in (("host", hx, hy), ("guest", gx, gy)):
                side = [d for d in dets if ((d[0] < mid) == host_left) == (who == "host")]
                side = [d for d in side if abs(d[0] - px) <= 0.22 and abs(d[1] - (py if py is not None else 0.45)) <= 0.2]
                if side:
                    b = max(side, key=lambda d: d[2]); res[who] = [round(b[0], 4), round(b[1], 4)]
        else:
            side = [d for d in dets if abs(d[0] - gx) <= 0.22]
            if side:
                b = max(side, key=lambda d: d[2]); res["guest"] = [round(b[0], 4), round(b[1], 4)]
    cache[k] = res
    try: _save(epdir, cam)
    except Exception: pass
    return res


def face_in_image(img, prior_x=None, prior_y=None, tol=0.25, other_x=None):
    """Largest plausible face in a frame (BGR array or path), near the prior if one is given and closer to it than to the other
    person's prior (other_x) -> (x, y, w) fractions or None."""
    try:
        import cv2
        if not hasattr(img, "shape"): img = cv2.imread(str(img))
        if img is None: return None
        H, W = img.shape[:2]
        if W > DET_W: img = cv2.resize(img, (DET_W, int(H * DET_W / W)))
        dets = detect(img)
        if prior_x is not None: dets = [d for d in dets if abs(d[0] - prior_x) <= tol and (prior_y is None or abs(d[1] - prior_y) <= tol)]
        if prior_x is not None and other_x is not None: dets = [d for d in dets if abs(d[0] - prior_x) < abs(d[0] - other_x)]
        if not dets: return None
        return max(dets, key=lambda d: d[2])
    except Exception:
        return None


def eyes_open(img, face):
    """Rough blink filter: True when at least one eye is found inside the upper half of the face box (Haar eye cascade).
    None when the check can't run. Misses on strong profiles, so callers only trust it when it passes for some frames."""
    try:
        import cv2
        if not hasattr(img, "shape"): img = cv2.imread(str(img))
        if img is None or face is None: return None
        H, W = img.shape[:2]; fx, fy, fw = face; fwp = fw * W; fhp = fwp * 1.2
        x0, y0 = int(max(0, fx * W - fwp * 0.6)), int(max(0, fy * H - fhp * 0.55)); x1, y1 = int(min(W, fx * W + fwp * 0.6)), int(min(H, fy * H + fhp * 0.1))
        roi = cv2.cvtColor(img[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
        if roi.size == 0: return None
        if roi.shape[1] < 160: roi = cv2.resize(roi, (320, int(roi.shape[0] * 320 / roi.shape[1])))
        roi = cv2.equalizeHist(roi)
        eye = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_eye.xml")
        if eye.empty(): return None
        m = int(roi.shape[1] * 0.08)
        return len(eye.detectMultiScale(roi, 1.1, 3, minSize=(m, m))) >= 1
    except Exception:
        return None


_LAST = {}
_CUR = {}
def stable(epdir, cam, who, pos, thresh=0.06, shot=None, big=0.15):
    """Crop centre for a run of segments. The centre is re-measured only when the speaker or the shot changes (a cut an
    editor would make anyway) or when the person really moved (> `big`); inside a run it holds, so consecutive segments
    on the same speaker never micro-jump. Small differences (< thresh) are ignored even at a cut."""
    key = (str(epdir), cam, who); run = (who, shot)
    last = _LAST.get(key); same_run = _CUR.get((str(epdir), cam)) == run
    _CUR[(str(epdir), cam)] = run
    if pos is None: return last
    if last and (abs(pos[0] - last[0]) <= thresh and abs(pos[1] - last[1]) <= thresh): return last
    if last and same_run and abs(pos[0] - last[0]) <= big and abs(pos[1] - last[1]) <= big: return last
    _LAST[key] = pos; return pos


def face_median(epdir, ep, cam, who, times):
    """Median face position over several sample times (robust to one bad detection) or None."""
    xs, ys = [], []
    for t in times:
        p = faces_at(epdir, ep, cam, t).get(who)
        if p: xs.append(p[0]); ys.append(p[1])
    if not xs: return None
    xs.sort(); ys.sort(); m = len(xs) // 2
    return [xs[m], ys[m]]


if __name__ == "__main__":
    import sys
    epdir = Path(sys.argv[1]); ep = json.load(open(epdir / "episode.json")); cam = sys.argv[2]
    for t in sys.argv[3:]:
        t0 = time.time(); print(t, faces_at(epdir, ep, cam, float(t)), f"{time.time() - t0:.2f}s")
