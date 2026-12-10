#EL SEM 2
#FACESCAN.PY
"""
BioScan Pro — Face Recognition System
- ALL faces in frame are processed simultaneously during scan
- Only largest/closest face is used during enrollment capture
- Auto-resets PER PERSON after scan (granted or denied)
- Per-person scan lock instead of global lock — multiple people work simultaneously
- Auto-resets on duplicate USN or duplicate face during enrollment
- API unreachable = retry up to 3 times before showing error
- access_cache cleared per-person after scan reset
- greeted_session cleared per-person after each scan
- Model load errors logged clearly
- Confidence threshold raised to 80 for better real-world matching
- FIXED: Duplicate face check compares whole profiles (average face + closest photo)
         so same face cannot be enrolled under a different USN
- Talks to the MessMate API on Vercel, signed in as an admin account
  (settings in scanner/.env — see .env.example). Enrollment checks the USN
  is a registered student; scanning marks the booking attended, which the
  student app turns into a notification.
"""

import tkinter as tk
from tkinter import messagebox
import cv2, numpy as np, json, os, time, threading, sys
import urllib.request, urllib.error
from PIL import Image, ImageTk
from datetime import datetime

BASE_DIR   = os.path.expanduser("~/bioscan_data")
FACES_DIR  = os.path.join(BASE_DIR, "faces")
MODEL_FILE = os.path.join(BASE_DIR, "model.yml")
DB_FILE    = os.path.join(BASE_DIR, "registry.json")
CASCADE    = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
CASCADE_ALT     = cv2.data.haarcascades + "haarcascade_frontalface_alt2.xml"
CASCADE_PROFILE = cv2.data.haarcascades + "haarcascade_profileface.xml"
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
os.makedirs(FACES_DIR, exist_ok=True)


_CV_CHARS = {"—": "-", "–": "-", "✔": "OK", "✘": "X",
             "…": "...", "’": "'", "‘": "'"}

def cv_text(text):
    """cv2.putText draws only ASCII (other characters come out as '???')."""
    text = "".join(_CV_CHARS.get(ch, ch) for ch in str(text))
    return text.encode("ascii", "ignore").decode()

def put_text(img, text, *args):
    cv2.putText(img, cv_text(text), *args)


def load_config():
    """KEY=VALUE lines from scanner/.env; real environment variables win."""
    cfg = {}
    try:
        with open(CONFIG_FILE, encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    for k in ("API_BASE", "SUPABASE_URL", "SUPABASE_ANON_KEY",
              "SCANNER_EMAIL", "SCANNER_PASSWORD"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    cfg.setdefault("API_BASE", "https://rvce-messmate.vercel.app")
    return cfg


class ApiError(Exception):
    def __init__(self, message, retryable=False, status=None):
        super().__init__(message)
        self.retryable = retryable
        self.status    = status


def _post_json(url, payload, headers, timeout=15):
    """POST JSON, return parsed JSON. Raises ApiError with the server's own message."""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **headers},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode() or "{}"
            return json.loads(body)
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            data = json.loads(raw)
            msg = data.get("detail") or data.get("msg") or data.get("error_description") or raw
        except ValueError:
            msg = raw or e.reason
        if isinstance(msg, list):
            msg = "; ".join(str(x.get("msg", x)) for x in msg)
        raise ApiError(str(msg)[:200], retryable=e.code >= 500, status=e.code)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ApiError(f"Server unreachable ({getattr(e, 'reason', e)})", retryable=True)


class ApiClient:
    """Signs in to Supabase as the scanner's admin account and calls the MessMate API."""

    def __init__(self, cfg):
        self.cfg      = cfg
        self.api_base = cfg["API_BASE"].rstrip("/") + "/api"
        self._lock    = threading.Lock()
        self._access  = None
        self._refresh = None
        self._expires = 0.0

    def missing_settings(self):
        return [k for k in ("SUPABASE_URL", "SUPABASE_ANON_KEY",
                            "SCANNER_EMAIL", "SCANNER_PASSWORD") if not self.cfg.get(k)]

    def _auth(self, grant, payload):
        url = f"{self.cfg['SUPABASE_URL'].rstrip('/')}/auth/v1/token?grant_type={grant}"
        data = _post_json(url, payload, {"apikey": self.cfg["SUPABASE_ANON_KEY"]})
        self._access  = data["access_token"]
        self._refresh = data.get("refresh_token")
        self._expires = time.time() + float(data.get("expires_in", 3600))

    def token(self, force=False):
        with self._lock:
            if not force and self._access and time.time() < self._expires - 60:
                return self._access
            missing = self.missing_settings()
            if missing:
                raise ApiError(f"Scanner not configured — set {', '.join(missing)} in scanner/.env")
            if self._refresh and not force:
                try:
                    self._auth("refresh_token", {"refresh_token": self._refresh})
                    return self._access
                except ApiError:
                    pass
            try:
                self._auth("password", {"email": self.cfg["SCANNER_EMAIL"],
                                        "password": self.cfg["SCANNER_PASSWORD"]})
            except ApiError as e:
                raise ApiError(f"Scanner sign-in failed: {e}", retryable=e.retryable, status=e.status)
            return self._access

    def post(self, path, payload):
        """POST to the API with the admin session; signs in again once if the session expired."""
        for attempt in (1, 2):
            tok = self.token(force=attempt == 2)
            try:
                return _post_json(self.api_base + path, payload,
                                  {"Authorization": f"Bearer {tok}"})
            except ApiError as e:
                if e.status == 401 and attempt == 1:
                    continue
                raise

BG="#080f0a"; PANEL="#0d1a10"; BORDER="#1a3320"
GREEN="#00ff88"; AMBER="#ffcc00"; RED="#ff4444"
TEXT="#c0e8c8"; MUTED="#2a5a38"; DIM="#567a5e"
FM=("Courier New",11); FMS=("Courier New",10); FSM=("Courier New",9)
FT=("Courier New",14,"bold")

class RegistryError(Exception):
    pass

def load_db():
    """Profiles from registry.json. An unreadable file is NOT treated as empty:
    the next save would then overwrite every profile with just one."""
    if not os.path.exists(DB_FILE):
        return {}
    try:
        with open(DB_FILE, encoding="utf-8") as f:
            db = json.load(f)
        if not isinstance(db, dict):
            raise ValueError("top level is not an object")
        return db
    except (OSError, ValueError) as e:
        raise RegistryError(
            f"The face registry could not be read:\n{DB_FILE}\n\n{e}\n\n"
            "Nothing has been changed. Restore the file from a backup (or delete it "
            "to start with no profiles), then open BioScan again.") from e

def save_db(db):
    """Write to a temp file, flush to disk, then swap it in: a crash or power cut
    mid-save leaves the old registry intact instead of a half-written file."""
    tmp = DB_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=2)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, DB_FILE)

def next_label(db):
    return max((int(k) for k in db), default=0)+1

def beep_ok():
    def _b():
        if sys.platform=="win32":
            try:
                import winsound
                winsound.Beep(880,120); time.sleep(0.08); winsound.Beep(1320,180)
            except: pass
    threading.Thread(target=_b,daemon=True).start()

def beep_deny():
    def _b():
        if sys.platform=="win32":
            try:
                import winsound
                winsound.Beep(400,300)
            except: pass
    threading.Thread(target=_b,daemon=True).start()

def beep_click():
    if sys.platform=="win32":
        try:
            import winsound; winsound.Beep(1100,60)
        except: pass

def speak(text):
    def _go():
        if sys.platform=="win32":
            try:
                import pyttsx3
                e=pyttsx3.init(); e.say(text); e.runAndWait()
            except: pass
    threading.Thread(target=_go,daemon=True).start()


class FaceEngine:
    """
    Recognition pipeline (identical for enrollment and scanning):
      colour crop around the Haar box -> MTCNN (face + eyes/nose/mouth) ->
      rotate so the eyes are level -> square face crop -> quality check (light,
      contrast, sharpness) -> FaceNet512 embedding (RGB in [-1, 1], face + mirror).
    A face is matched only when it is close to one person AND clearly closer
    to them than to anybody else (see MATCH_DISTANCE / MATCH_MARGIN).
    """
    PIPELINE       = 3      # profiles saved by older versions can't be compared with this one
    EMBED_FLIP     = True   # average each face with its mirror image (steadier embeddings)
    # Tuned on LFW (311 enrolled people x 5 photos, 784 scans of them + 600 strangers):
    # per single frame 94% recognised, 7/600 strangers matched someone (was 21/600
    # with the old input + 0.35 limit). The scanner also needs 3 agreeing frames.
    MATCH_DISTANCE = 0.30   # FaceNet512 cosine distance to the person's closest pose
    MATCH_MARGIN   = 0.10   # best match must beat the runner-up person by this much
    SCAN_MIN_CONF  = 0.80   # MTCNN confidence needed to use a face (turned heads score lower)
    ENROLL_MIN_CONF = 0.80

    def __init__(self):
        self.detector   = cv2.CascadeClassifier(CASCADE)
        self.detector_alt     = cv2.CascadeClassifier(CASCADE_ALT)
        self.detector_profile = cv2.CascadeClassifier(CASCADE_PROFILE)
        # Local contrast fix: works with a bright window/wall behind the person
        self.clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        self.db         = load_db()
        # Profiles are changed by the UI (enroll/delete) and the model thread
        # (startup upgrade) and read by the recognition worker: all changes hold
        # this lock, and loops run over a snapshot so they never see the dict resize.
        self._db_lock   = threading.RLock()
        self._model_ready = False
        self._mtcnn     = None
        # TensorFlow models are shared by the camera thread and the UI thread
        self._infer_lock = threading.Lock()

        threading.Thread(target=self._load_models, daemon=True).start()

    @property
    def trained(self):
        return any(self._usable(v) for _, v in self.profiles())

    def _usable(self, info):
        return info.get("pipeline") == self.PIPELINE and info.get("embeddings")

    def outdated_profiles(self):
        return [v for _, v in self.profiles() if not self._usable(v)]

    def profiles(self):
        """Snapshot of (label, info) pairs, safe to loop over from any thread."""
        with self._db_lock:
            return list(self.db.items())

    def _upgrade_profiles(self):
        """Profiles from the previous pipeline (2) saved their aligned 160x160 face
        crops, so they are re-embedded with the corrected model input instead of
        asking everyone to enroll again. A profile whose photos fail the quality
        check stays disabled until that person enrolls again in better light."""
        with self._db_lock:
            self._upgrade_profiles_locked()

    def _upgrade_profiles_locked(self):
        self.upgrade_report = {"upgraded": [], "refused": []}
        changed = False
        for label, info in list(self.db.items()):
            if info.get("pipeline") != 2:
                continue
            paths = [os.path.join(FACES_DIR, label, f"{i}.jpg") for i in range(len(info.get("embeddings") or []))]
            faces = [cv2.imread(p) for p in paths if os.path.exists(p)]
            if not faces or len(faces) != len(paths) or any(f is None or f.shape[:2] != (160, 160) for f in faces):
                continue
            issues = [q["issue"] for q in map(self.face_quality, faces) if not q["ok"]]
            if issues:
                if info.get("needs_reenroll") != issues[0]:
                    info["needs_reenroll"] = issues[0]; changed = True
                self.upgrade_report["refused"].append((info.get("name", "?"), info.get("usn", "?"), issues[0]))
                continue
            embs = [self.embed(f) for f in faces]
            if any(e is None for e in embs):
                continue
            info.update(pipeline=self.PIPELINE, embeddings=[list(map(float, e)) for e in embs],
                        embedding=np.mean(embs, axis=0).tolist())
            info.pop("needs_reenroll", None)
            self.upgrade_report["upgraded"].append((info.get("name", "?"), info.get("usn", "?")))
            changed = True
        if changed:
            save_db(self.db)

    def _load_models(self):
        try:
            from deepface.modules import modeling
            from mtcnn import MTCNN
            self._mtcnn = MTCNN()
            dummy = np.zeros((160, 160, 3), dtype=np.uint8)
            self._mtcnn.detect_faces(dummy)
            net = modeling.build_model(task="facial_recognition",
                                       model_name="Facenet512").model
            import tensorflow as tf
            # Compiled once: a plain Keras call re-runs Python layer by layer
            # (~860 ms per face here); the compiled graph gives identical
            # numbers in ~100 ms.
            self._facenet = tf.function(
                lambda b: net(b, training=False),
                input_signature=[tf.TensorSpec([None, 160, 160, 3], tf.float32)])
            self.embed(dummy)            # warm-up
            self._upgrade_profiles()     # before scanning starts, so profiles are never mixed
            self._model_ready = True
            print("[Engine] MTCNN + FaceNet512 loaded and ready")
        except Exception as e:
            print(f"[Engine] Model load error: {e}")

    def detect(self, gray, allow_profile=False):
        """gray = raw grayscale frame. Tries the frontal cascade, then a more
        tolerant one, then (enrollment only) profile cascades for turned heads."""
        # Haar runs on a half-size image (~4x faster, keeps the video smooth);
        # boxes are scaled back. The face models still get the full-size crop.
        k = 2 if gray.shape[1] >= 480 else 1
        g = self.clahe.apply(cv2.resize(gray, (gray.shape[1] // k, gray.shape[0] // k),
                                        interpolation=cv2.INTER_AREA) if k > 1 else gray)
        opts = dict(scaleFactor=1.1, minSize=(60 // k, 60 // k), flags=cv2.CASCADE_SCALE_IMAGE)
        faces = self.detector.detectMultiScale(g, minNeighbors=4, **opts)
        if len(faces) == 0:
            faces = self.detector_alt.detectMultiScale(g, minNeighbors=3, **opts)
        if len(faces) == 0 and allow_profile:
            faces = self.detector_profile.detectMultiScale(g, minNeighbors=4, **opts)
            if len(faces) == 0:
                w = g.shape[1]
                flipped = self.detector_profile.detectMultiScale(cv2.flip(g, 1), minNeighbors=4, **opts)
                faces = [(w - x - fw, y, fw, fh) for (x, y, fw, fh) in flipped]
        return [tuple(int(v) * k for v in f) for f in faces] if len(faces) else []

    def largest_face(self, faces):
        """Return only the largest (closest) face — used for enrollment only."""
        if len(faces) == 0:
            return None
        return max(faces, key=lambda f: f[2] * f[3])

    # ── analysis ────────────────────────────────────────────────────────────

    @staticmethod
    def head_pose(kp):
        """(yaw, pitch) from MTCNN landmarks. yaw: nose offset from the eye
        midpoint in eye-widths (0 = facing camera). pitch: how far down the
        nose sits between eye line and mouth line (smaller = chin up)."""
        le, re = np.array(kp["left_eye"], float), np.array(kp["right_eye"], float)
        nose = np.array(kp["nose"], float)
        mouth = (np.array(kp["mouth_left"], float) + np.array(kp["mouth_right"], float)) / 2
        eye_mid = (le + re) / 2
        yaw   = (nose[0] - eye_mid[0]) / (np.linalg.norm(re - le) + 1e-6)
        pitch = (nose[1] - eye_mid[1]) / (mouth[1] - eye_mid[1] + 1e-6)
        return float(yaw), float(pitch)

    def analyze(self, frame, box, min_conf=SCAN_MIN_CONF, embed=True):
        """Run the pipeline on one Haar box of a BGR frame.
        Returns {"emb", "pose", "conf", "face"} or None when no clear face is there."""
        if not self._model_ready:
            return None
        x, y, w, h = box
        H, W = frame.shape[:2]
        m = int(0.35 * max(w, h))
        x0, y0, x1, y1 = max(0, x - m), max(0, y - m), min(W, x + w + m), min(H, y + h + m)
        crop = frame[y0:y1, x0:x1]
        if crop.size == 0:
            return None
        with self._infer_lock:
            try:
                dets = self._mtcnn.detect_faces(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))
            except Exception as e:
                print(f"[Engine] MTCNN error: {e}")
                return None
        dets = [d for d in dets if d.get("confidence", 0) >= min_conf and d.get("keypoints")]
        if not dets:
            return None
        det = max(dets, key=lambda d: d["box"][2] * d["box"][3])
        kp = det["keypoints"]
        result = {"pose": self.head_pose(kp), "conf": float(det["confidence"])}
        if not embed:
            return result

        # Level the eyes, then cut a square around the face box
        (lx, ly), (rx, ry) = kp["left_eye"], kp["right_eye"]
        angle = float(np.degrees(np.arctan2(ry - ly, rx - lx)))
        center = ((lx + rx) / 2.0, (ly + ry) / 2.0)
        M = cv2.getRotationMatrix2D(center, angle, 1.0)
        rot = cv2.warpAffine(crop, M, (crop.shape[1], crop.shape[0]), borderMode=cv2.BORDER_REPLICATE)
        bx, by, bw, bh = det["box"]
        cx, cy = M @ np.array([bx + bw / 2.0, by + bh / 2.0, 1.0])
        side = int(max(bw, bh) * 1.1)
        pad = side
        rot = cv2.copyMakeBorder(rot, pad, pad, pad, pad, cv2.BORDER_REPLICATE)
        sx, sy = int(cx - side / 2) + pad, int(cy - side / 2) + pad
        face = cv2.resize(rot[sy:sy + side, sx:sx + side], (160, 160))
        q = result["quality"] = self.face_quality(face)
        # A dark or shadowed face is evened out before matching (LFW, dim light:
        # 78% -> 88% recognised; backlit: 87% -> 92%; wrong-person matches
        # unchanged). Blurry or bright shots are matched as they are.
        dark = q["brightness"] < self.MIN_BRIGHTNESS or q["contrast"] < self.MIN_CONTRAST
        emb = self.embed(self.auto_exposure(face) if dark else face)
        if emb is None:
            return None
        result.update(emb=emb, face=face)
        return result

    def embed(self, face):
        """160x160 BGR face crop -> unit-length FaceNet512 embedding.
        FaceNet512 was trained on RGB pixels scaled to [-1, 1]. DeepFace's
        detector_backend="skip" path feeds it BGR in [0, 1]; on LFW the correct
        input cuts verification errors ~3x (98.4% -> 99.5%)."""
        x = face[:, :, ::-1].astype(np.float32) / 127.5 - 1.0
        batch = (np.stack([x, x[:, ::-1]]) if self.EMBED_FLIP else x[None]).astype(np.float32)
        with self._infer_lock:
            try:
                out = self._facenet(batch).numpy()
            except Exception as e:
                print(f"[Engine] embedding error: {e}")
                return None
        emb = out.sum(0).astype(float)   # face + its mirror image, when EMBED_FLIP
        return emb / (np.linalg.norm(emb) + 1e-9)

    @staticmethod
    def auto_exposure(face, target_mean=128.0, target_std=52.0, max_gain=4.0):
        """Stretch a dark / flat face crop to normal brightness and contrast,
        measured on the face itself (not the background)."""
        g = cv2.cvtColor(face, cv2.COLOR_BGR2GRAY)[32:128, 32:128].astype(np.float32)
        m, sd = float(g.mean()), float(g.std()) + 1e-6
        gain = min(max_gain, max(1.0, target_std / sd))
        out = (face.astype(np.float32) - m) * gain + target_mean
        return np.clip(out, 0, 255).astype(np.uint8)

    # ── image quality ───────────────────────────────────────────────────────
    # A dark, flat or blurred face gives a "generic" embedding that sits close
    # to many people, and that is how one person gets taken for another. Such
    # shots are refused at enrollment (a profile must be clean). While scanning
    # they are still matched (dark ones after auto_exposure): on LFW, skipping
    # them recognised 0-22% of people in dim/backlit/blurred light, matching
    # them 88-93%, with no more wrong-person matches. Limits come
    # from LFW (99% of its faces have contrast >= 20 and sharpness >= 13) and
    # the real enrollment photos (good ones: 27-33 / 55-84; backlit: 8-16 / 4-11).
    MIN_BRIGHTNESS, MAX_BRIGHTNESS = 40, 225
    MIN_CONTRAST  = 18
    MIN_SHARPNESS = 12

    @classmethod
    def face_quality(cls, face):
        """Measures the middle of the 160x160 face crop (skin, eyes, nose, mouth;
        not the background). Returns {"ok", "issue", "brightness", "contrast", "sharpness"}."""
        g = cv2.cvtColor(face, cv2.COLOR_BGR2GRAY)[32:128, 32:128]
        b, c = float(g.mean()), float(g.std())
        s = float(cv2.Laplacian(g, cv2.CV_64F).var())
        issue = None
        if b < cls.MIN_BRIGHTNESS:
            issue = "TOO DARK - FACE THE LIGHT"
        elif b > cls.MAX_BRIGHTNESS:
            issue = "TOO BRIGHT - MOVE OUT OF DIRECT LIGHT"
        elif c < cls.MIN_CONTRAST:
            issue = "FACE IN SHADOW - FACE THE LIGHT, NOT A WINDOW"
        elif s < cls.MIN_SHARPNESS:
            issue = "BLURRY - HOLD STILL"
        return {"ok": issue is None, "issue": issue,
                "brightness": b, "contrast": c, "sharpness": s}

    # ── matching ────────────────────────────────────────────────────────────

    @staticmethod
    def distance(a, b):
        a, b = np.asarray(a, float), np.asarray(b, float)
        return float(1 - a @ b / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))

    def _profile_distance(self, emb, info):
        """Distance to the closest of the person's stored poses."""
        return min(self.distance(emb, e) for e in info["embeddings"])

    def rank(self, emb):
        """[(distance, label, info)] for every usable profile, closest first."""
        scored = [(self._profile_distance(emb, info), label, info)
                  for label, info in self.profiles() if self._usable(info)]
        return sorted(scored, key=lambda t: t[0])

    def match(self, emb):
        """(info, distance) when the face clearly belongs to one person, else (None, distance)."""
        ranked = self.rank(emb)
        if not ranked:
            return None, 1.0
        best_d, _, best = ranked[0]
        runner_up = ranked[1][0] if len(ranked) > 1 else 1.0
        if best_d < self.MATCH_DISTANCE and runner_up - best_d >= self.MATCH_MARGIN:
            return best, best_d
        return None, best_d

    DUP_CENTROID = 0.35   # average new face vs average existing face
    DUP_BEST     = 0.25   # or any single new photo vs any single existing photo

    def is_duplicate_face(self, embs, profiles=None):
        """Enrollment guard: one face may belong to only one profile.
        Much stricter than scanning, because the same person enrolled on another
        day / in other light can sit far apart photo-by-photo (real case: two
        sessions of one student, 0.32 apart on average, 0.169 at their closest,
        only 1 of 5 photos under the scan limit). Tuned on LFW: this rule caught
        100% of people enrolling a second time.
        Returns (True, info, (centroid, best)) for the closest offending profile."""
        new = np.asarray(embs, float)
        new /= np.linalg.norm(new, axis=1, keepdims=True)
        c_new = new.mean(0); c_new /= np.linalg.norm(c_new)
        hit = None
        for label, info in (self.profiles() if profiles is None else list(profiles.items())):
            if not self._usable(info):
                continue
            old = np.asarray(info["embeddings"], float)
            old /= np.linalg.norm(old, axis=1, keepdims=True)
            c_old = old.mean(0); c_old /= np.linalg.norm(c_old)
            centroid = float(1 - c_new @ c_old)
            best = float((1 - new @ old.T).min())
            if centroid < self.DUP_CENTROID or best < self.DUP_BEST:
                if hit is None or centroid < hit[2][0]:
                    hit = (True, info, (centroid, best))
        return hit or (False, None, None)

    def duplicate_profiles(self):
        """Pairs of saved profiles that look like the same face (made before
        the duplicate check was strict). [(info_a, info_b, (centroid, best))]"""
        out, items = [], [(l, v) for l, v in self.profiles() if self._usable(v)]
        for i, (la, a) in enumerate(items):
            for lb, b in items[i + 1:]:
                dup, _, sim = self.is_duplicate_face(a["embeddings"], {lb: b})
                if dup:
                    out.append((a, b, sim))
        return out

    # ── storage ─────────────────────────────────────────────────────────────

    def enroll(self, label, name, usn, samples):
        """samples = analyze() results, one per pose. Returns True when saved."""
        embs = [s["emb"] for s in samples if s and s.get("emb") is not None]
        if len(embs) < len(samples) or not embs:
            print("[Engine] Enrollment failed — missing embeddings")
            return False
        usn = usn.upper()
        with self._db_lock:
            # Replace an older-format profile for the same USN
            for old in [k for k, v in self.db.items() if v.get("usn", "").upper() == usn]:
                self.delete(old)
            self._store(label, name, usn, samples, embs)
        print(f"[Engine] Enrolled {name} ({len(embs)} poses)")
        return True

    def _store(self, label, name, usn, samples, embs):
        self.db[str(label)] = {
            "name":       name,
            "usn":        usn,
            "ts":         datetime.now().isoformat(),
            "pipeline":   self.PIPELINE,
            "embedding":  np.mean(embs, axis=0).tolist(),
            "embeddings": [list(map(float, e)) for e in embs],  # one per pose
        }
        save_db(self.db)
        d = os.path.join(FACES_DIR, str(label))
        os.makedirs(d, exist_ok=True)
        for i, s in enumerate(samples):
            cv2.imwrite(os.path.join(d, f"{i}.jpg"), s["face"])

    def delete(self, ls):
        import shutil
        with self._db_lock:
            d=os.path.join(FACES_DIR,ls)
            if os.path.exists(d): shutil.rmtree(d)
            self.db.pop(ls,None); save_db(self.db)
            if os.path.exists(MODEL_FILE) and not self.db: os.remove(MODEL_FILE)


class App:
    PANEL_W = 420
    _CONFIRM_FRAMES = 2
    _SCAN_COOLDOWN  = 8   # seconds before same USN can be scanned again
    _RESET_DELAY    = 4   # seconds after result shown before auto-reset
    _API_RETRIES    = 3   # retry API this many times before giving up
    _HOLD_SECONDS   = 0.6 # keep showing a face box this long after a missed detection
    _CONFIRM_RECOGNITIONS = 3    # same person this many times in a row on one face before acting
    _RECOGNIZE_EVERY      = 0.25 # seconds between recognitions of the same face
    _TRACK_TIMEOUT        = 1.0  # forget a face this long after it leaves the frame
    _NEW_PERSON_DIST      = 0.55 # a face this far from the previous look of its box is someone new
    _POSE_YAW   = 0.10   # head turn needed vs the straight sample (nose offset, in eye-widths)
    _POSE_PITCH = 0.06   # chin up/down needed vs the straight sample
    _POSE_MAX_YAW = 1.2  # only a fully side-on face is refused
    # Guided enrollment: one pose per sample so the profile covers several angles
    _POSES = ("LOOK STRAIGHT AT THE CAMERA",
              "TURN HEAD SLIGHTLY LEFT",
              "TURN HEAD SLIGHTLY RIGHT",
              "TILT CHIN SLIGHTLY UP",
              "TILT CHIN SLIGHTLY DOWN")

    def __init__(self, root):
        self.root      = root
        self.root.title("BioScan Pro — Facial Recognition System")
        self.root.configure(bg=BG)
        self.root.state("zoomed")
        self.root.minsize(860,560)

        self.engine          = FaceEngine()
        self.api             = ApiClient(load_config())
        self.cap             = None
        self.running         = False
        self.mode            = "register"
        self.scanning        = False
        self.buf             = []
        self.greeted_session = set()   # set of USNs already greeted this scan session
        self.greet_text      = ""
        self.greet_until     = 0

        self._latest_frame   = None
        self._display_frame  = None
        self._det_faces      = []
        self._held_faces     = []
        self._held_until     = 0.0
        self._tracks         = []      # scan: one entry per face on screen
        self._next_track_id  = 0
        self._pose_hint      = ("", (0, 204, 255))   # enrollment live feedback
        self._pose_hint_at   = 0.0
        self._pose_base      = (0.0, 0.0)  # yaw/pitch of the "straight" sample
        self._pose_dir       = {}          # sample index -> which way the head moved
        self._frame_lock     = threading.Lock()
        self._track_lock     = threading.RLock()  # face tracks: camera loop + recognition worker
        self._rec_job        = None               # one job at a time for the worker
        self._rec_event      = threading.Event()
        self._last_shown     = None
        self._last_stat      = None
        self._det_lock       = threading.Lock()

        self._vote_counts    = {}      # {usn: int}
        self._last_scan_time = {}      # {usn: float} — per-person cooldown
        self._access_cache   = {}      # {usn: bool}
        self._deny_reason    = {}      # {usn: reason code from the API}

        # ── per-person lock instead of a single global lock ──
        # Tracks which USNs are currently being processed (API call in flight)
        self._processing_usns = set()
        self._processing_lock = threading.Lock()

        # Greeting queue — list of (greet_text, greet_color, greet_until)
        # Only one overlay shown at a time; they cycle through
        self._greet_queue    = []
        self._greet_color    = (0, 255, 136)

        self._build()
        self._wait_for_model()
        self._init_cam()
        self._refresh_registry()
        self._connect_api()

        self._det_thread = threading.Thread(target=self._detection_loop, daemon=True)
        self._det_thread.start()
        threading.Thread(target=self._recognition_loop, daemon=True).start()

        self._ui_loop()

    def _wait_for_model(self):
        if not self.engine._model_ready:
            self._set_stat("LOADING AI MODEL — PLEASE WAIT…", "hi")
            self.root.after(500, self._wait_for_model)
        else:
            self._set_stat("AI MODEL READY", "ok")
            self._log("FaceNet512 model loaded — ready to enroll/scan", "ok")
            rep = getattr(self.engine, "upgrade_report", {"upgraded": [], "refused": []})
            for name, usn in rep["upgraded"]:
                self._log(f"Profile upgraded to the more accurate model: {name} [{usn}]", "ok")
            for name, usn, issue in rep["refused"]:
                self._log(f"{name} [{usn}] must enroll again — saved photos are poor "
                          f"({issue.lower()}). Their profile is disabled until then.", "err")
            for a, b, (cd, bd) in self.engine.duplicate_profiles():
                self._log(f"SAME FACE saved twice: {a['name']} [{a['usn']}] and {b['name']} [{b['usn']}] "
                          f"(average {cd:.2f}, closest photo {bd:.2f}). Delete the wrong profile.", "err")
            old = [v for v in self.engine.outdated_profiles() if not v.get("needs_reenroll")]
            if old:
                self._log(f"{len(old)} profile(s) were enrolled with the old, less accurate "
                          "method and are ignored while scanning — enroll them again: "
                          + ", ".join(v.get("usn", "?") for v in old), "hi")

    def _connect_api(self):
        """Sign in to MessMate in the background so the first scan is fast."""
        def _go():
            try:
                self.api.token()
                self.root.after(0, lambda: self._log(
                    f"Connected to MessMate as {self.api.cfg['SCANNER_EMAIL']}", "ok"))
            except ApiError as e:
                self.root.after(0, lambda m=str(e): self._log(m, "err"))
        threading.Thread(target=_go, daemon=True).start()

    # ─────────────────────────────── UI BUILD ────────────────────────────────

    def _build(self):
        hdr=tk.Frame(self.root,bg=PANEL,height=46,
                     highlightbackground=BORDER,highlightthickness=1)
        hdr.pack(fill=tk.X); hdr.pack_propagate(False)
        tk.Label(hdr,text="◈  BIOSCAN PRO",font=FT,bg=PANEL,fg=GREEN).pack(side=tk.LEFT,padx=18,pady=10)
        tk.Label(hdr,text="FACIAL RECOGNITION SYSTEM  v2.2",font=FSM,bg=PANEL,fg=MUTED).pack(side=tk.LEFT)
        self.clk=tk.Label(hdr,font=FMS,bg=PANEL,fg=DIM)
        self.clk.pack(side=tk.RIGHT,padx=18)
        self._tick()

        body=tk.Frame(self.root,bg=BG)
        body.pack(fill=tk.BOTH,expand=True)

        right=tk.Frame(body,bg=PANEL,width=self.PANEL_W,
                       highlightbackground=BORDER,highlightthickness=1)
        right.pack(side=tk.RIGHT,fill=tk.Y)
        right.pack_propagate(False)

        left=tk.Frame(body,bg="#000")
        left.pack(side=tk.LEFT,fill=tk.BOTH,expand=True)
        self.cam_lbl=tk.Label(left,bg="#000")
        self.cam_lbl.pack(fill=tk.BOTH,expand=True)

        sbar=tk.Frame(left,bg="#000",highlightbackground=BORDER,highlightthickness=1)
        sbar.pack(fill=tk.X,side=tk.BOTTOM)
        self.dot_c=tk.Canvas(sbar,width=12,height=12,bg="#000",highlightthickness=0)
        self.dot_c.pack(side=tk.LEFT,padx=(10,4),pady=8)
        self.dot=self.dot_c.create_oval(2,2,10,10,fill=GREEN,outline="")
        self.stat_lbl=tk.Label(sbar,text="INITIALISING…",font=FMS,bg="#000",fg=TEXT)
        self.stat_lbl.pack(side=tk.LEFT,pady=8)

        tabs=tk.Frame(right,bg=PANEL,highlightbackground=BORDER,highlightthickness=1)
        tabs.pack(fill=tk.X)
        self.t_enroll=tk.Button(tabs,text="⊕  ENROLL",font=("Courier New",10,"bold"),
                                 bg=PANEL,fg=DIM,relief=tk.FLAT,pady=10,cursor="hand2",
                                 command=lambda:self._mode("register"))
        self.t_scan=tk.Button(tabs,text="◉  SCAN",font=("Courier New",10,"bold"),
                               bg=PANEL,fg=DIM,relief=tk.FLAT,pady=10,cursor="hand2",
                               command=lambda:self._mode("scan"))
        self.t_enroll.pack(side=tk.LEFT,fill=tk.X,expand=True)
        self.t_scan.pack(side=tk.LEFT,fill=tk.X,expand=True)

        # ENROLL panel
        self.ep=tk.Frame(right,bg=PANEL)
        tk.Label(self.ep,text="NAME",font=FSM,bg=PANEL,fg=DIM).pack(anchor="w",padx=16,pady=(14,2))
        self.name_v=tk.StringVar()
        tk.Entry(self.ep,textvariable=self.name_v,bg="#0a150d",fg=GREEN,
                 insertbackground=GREEN,font=FM,relief=tk.FLAT,bd=0,
                 highlightbackground=BORDER,highlightthickness=1,
                 width=30).pack(fill=tk.X,padx=16,ipady=6)
        tk.Label(self.ep,text="USN / ROLL NUMBER",font=FSM,bg=PANEL,fg=DIM).pack(anchor="w",padx=16,pady=(10,2))
        self.usn_v=tk.StringVar()
        tk.Entry(self.ep,textvariable=self.usn_v,bg="#0a150d",fg=GREEN,
                 insertbackground=GREEN,font=FM,relief=tk.FLAT,bd=0,
                 highlightbackground=BORDER,highlightthickness=1,
                 width=30).pack(fill=tk.X,padx=16,ipady=6)
        tk.Label(self.ep,text="FACE SAMPLES",font=FSM,bg=PANEL,fg=DIM).pack(anchor="w",padx=16,pady=(12,2))
        self.thumb_row=tk.Frame(self.ep,bg=PANEL,height=60)
        self.thumb_row.pack(fill=tk.X,padx=16); self.thumb_row.pack_propagate(False)
        self.thumbs=[]
        self.samp_lbl=tk.Label(self.ep,text=self._samples_text(0),font=FSM,bg=PANEL,fg=MUTED)
        self.samp_lbl.pack(anchor="w",padx=16,pady=(2,8))
        self.cap_btn=tk.Button(self.ep,text="⬤  CAPTURE FACE",
                                font=("Courier New",11,"bold"),
                                bg="#1a1200",fg=AMBER,relief=tk.FLAT,
                                pady=10,cursor="hand2",
                                highlightbackground=AMBER,highlightthickness=1,
                                command=self._capture)
        self.cap_btn.pack(fill=tk.X,padx=16,pady=(0,6))
        self.save_btn=tk.Button(self.ep,text="✔  SAVE PROFILE",
                                 font=("Courier New",11,"bold"),
                                 bg="#001a0a",fg=DIM,relief=tk.FLAT,
                                 pady=10,cursor="hand2",state=tk.DISABLED,
                                 highlightbackground=BORDER,highlightthickness=1,
                                 command=self._save)
        self.save_btn.pack(fill=tk.X,padx=16,pady=(0,6))
        tk.Label(self.ep,text="Tip: Capture 3–5 samples for best accuracy.",
                 font=FSM,bg=PANEL,fg=DIM,wraplength=360,justify=tk.LEFT).pack(anchor="w",padx=16)

        # SCAN panel
        self.sp=tk.Frame(right,bg=PANEL)
        self.scan_btn=tk.Button(self.sp,text="▶  START RECOGNITION",
                                 font=("Courier New",11,"bold"),
                                 bg="#001a0a",fg=GREEN,relief=tk.FLAT,
                                 pady=12,cursor="hand2",
                                 highlightbackground=GREEN,highlightthickness=1,
                                 command=self._toggle_scan)
        self.scan_btn.pack(fill=tk.X,padx=16,pady=(14,6))
        tk.Label(self.sp,text="Only students who booked a meal will be allowed entry.",
                 font=FSM,bg=PANEL,fg=DIM,wraplength=360,justify=tk.LEFT).pack(anchor="w",padx=16)
        tk.Label(self.sp,text="ENROLLED REGISTRY",font=FSM,bg=PANEL,fg=DIM).pack(anchor="w",padx=16,pady=(14,3))
        reg_outer=tk.Frame(self.sp,bg="#050f08",highlightbackground=BORDER,highlightthickness=1)
        reg_outer.pack(fill=tk.BOTH,expand=True,padx=16,pady=(0,8))
        self.reg_canvas=tk.Canvas(reg_outer,bg="#050f08",bd=0,highlightthickness=0,height=200)
        reg_vsb=tk.Scrollbar(reg_outer,orient=tk.VERTICAL,command=self.reg_canvas.yview,
                              bg=PANEL,troughcolor=PANEL,bd=0)
        self.reg_canvas.configure(yscrollcommand=reg_vsb.set)
        reg_vsb.pack(side=tk.RIGHT,fill=tk.Y)
        self.reg_canvas.pack(side=tk.LEFT,fill=tk.BOTH,expand=True)
        self.reg_inner=tk.Frame(self.reg_canvas,bg="#050f08")
        self.reg_canvas_window=self.reg_canvas.create_window((0,0),window=self.reg_inner,anchor="nw")
        self.reg_inner.bind("<Configure>",lambda e:self.reg_canvas.configure(
            scrollregion=self.reg_canvas.bbox("all")))
        self.reg_canvas.bind("<Configure>",lambda e:self.reg_canvas.itemconfig(
            self.reg_canvas_window,width=e.width))

        # LOG
        tk.Label(right,text="SYSTEM LOG",font=FSM,bg=PANEL,fg=DIM).pack(anchor="w",padx=16,pady=(4,2))
        log_box=tk.Frame(right,bg="#050f08",highlightbackground=BORDER,highlightthickness=1)
        log_box.pack(fill=tk.X,padx=16,pady=(0,10))
        self.log=tk.Text(log_box,bg="#050f08",fg=TEXT,font=("Courier New",8),
                          relief=tk.FLAT,state=tk.DISABLED,height=6,
                          bd=0,padx=6,pady=4,wrap=tk.WORD)
        lsb=tk.Scrollbar(log_box,command=self.log.yview,bg=PANEL,troughcolor=PANEL,bd=0)
        self.log.configure(yscrollcommand=lsb.set)
        lsb.pack(side=tk.RIGHT,fill=tk.Y); self.log.pack(fill=tk.X)
        self.log.tag_config("ok",foreground=GREEN)
        self.log.tag_config("err",foreground=RED)
        self.log.tag_config("hi",foreground=AMBER)
        self.log.tag_config("dim",foreground=MUTED)

        self._mode("register")

    # ─────────────────────── Camera + Threaded Detection ─────────────────────

    def _init_cam(self):
        self.cap=cv2.VideoCapture(0)
        if not self.cap.isOpened():
            self.cap=cv2.VideoCapture(1)
        if self.cap.isOpened():
            ret, _ = self.cap.read()
            if ret:
                self.cap.set(cv2.CAP_PROP_FRAME_WIDTH,640)
                self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT,480)
                self.cap.set(cv2.CAP_PROP_FPS,30)
                self.running=True
                self._set_stat("CAMERA ONLINE","ok")
                self._log("Camera stream active","ok")
            else:
                self._set_stat("CAMERA ERROR — NO FRAMES","err")
                self._log("Camera opened but returned no frames","err")
        else:
            self._set_stat("NO CAMERA FOUND","err")
            self._log("Camera not detected","err")

    def _detection_loop(self):
        """
        Background thread — reads frames and detects ALL faces during scan.
        During enrollment, only the largest face is used for capture.
        Each face is processed independently with its own per-person lock.
        """
        while True:
            if not self.running or not self.cap or not self.cap.isOpened():
                time.sleep(0.05); continue

            ret, frame = self.cap.read()
            if not ret:
                time.sleep(0.03)
                self.root.after(0, lambda: self._set_stat("CAMERA DISCONNECTED — CHECK CONNECTION","err"))
                continue

            frame = cv2.flip(frame, 1)
            raw_gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

            # Detect ALL faces in frame
            all_faces = self.engine.detect(raw_gray, allow_profile=True)
            # Hold the last boxes briefly so one missed frame doesn't make the
            # face "disappear" (which reset votes and broke Capture)
            now_t = time.time()
            if len(all_faces):
                self._held_faces, self._held_until = all_faces, now_t + self._HOLD_SECONDS
            elif now_t < self._held_until:
                all_faces = self._held_faces

            display = frame.copy()
            h, w = display.shape[:2]

            for x in range(0,w,40): cv2.line(display,(x,0),(x,h),(0,50,18),1)
            for y in range(0,h,40): cv2.line(display,(0,y),(w,y),(0,50,18),1)
            self._corners(display,w,h)

            if self.mode == "register":
                # ── Enrollment: draw box only around the LARGEST face ──
                largest = self.engine.largest_face(all_faces)
                if largest is not None:
                    fx, fy, fw, fh = largest
                    cv2.rectangle(display,(fx,fy),(fx+fw,fy+fh),(0,255,136),2)
                    ov=display.copy()
                    cv2.rectangle(ov,(fx,fy),(fx+fw,fy+fh),(0,255,136),-1)
                    cv2.addWeighted(ov,0.12,display,0.88,0,display)
                    put_text(display,"FACE DETECTED",(fx,fy-8),
                                cv2.FONT_HERSHEY_PLAIN,1.1,(0,255,136),1)
                if len(self.buf) < 5:
                    put_text(display,f"NEXT: {self._POSES[len(self.buf)]}",
                                (10,h-34),cv2.FONT_HERSHEY_PLAIN,1.2,(0,204,255),2)
                    if time.time() - self._pose_hint_at > 0.3 and self._rec_job is None:
                        self._pose_hint_at = time.time()
                        self._rec_job = ("pose", frame, largest or (0, 0, w, h))
                        self._rec_event.set()
                    if self._pose_hint[0]:
                        put_text(display, self._pose_hint[0], (10, 26),
                                 cv2.FONT_HERSHEY_PLAIN, 1.3, self._pose_hint[1], 2)
                put_text(display,f"SAMPLES: {len(self.buf)}/5",
                            (10,h-14),cv2.FONT_HERSHEY_PLAIN,1.0,(0,180,80),1)

            elif self.mode == "scan" and self.scanning:
                # ── Scan: process ALL faces independently ──
                t = int(time.time()*70) % h
                cv2.line(display,(0,t),(w,t),(0,255,136),1)

                now = time.time()
                tracks = self._update_tracks(all_faces, now)

                # Faces due for recognition go to the worker thread; the video
                # loop never waits for the face models
                due = [tr for tr in tracks
                       if tr["seen"] == now and not tr.get("busy")
                       and now - tr["last_rec"] >= self._RECOGNIZE_EVERY]
                if due and self._rec_job is None:
                    for tr in due:
                        tr["last_rec"], tr["busy"] = now, True
                    self._rec_job = ("scan", frame, [(tr, tr["box"]) for tr in due])
                    self._rec_event.set()

                # One person can only be in one place: if two faces confirm as the
                # same USN, neither is trusted until it resolves
                with self._track_lock:
                    clashing = self._clashing(tracks, now)
                    view = [(tr["box"], tr["usn"] if tr["usn"] not in clashing else None,
                             tr["info"], tr["dist"], list(tr["hist"]), tr.get("issue"))
                            for tr in tracks if tr["seen"] == now]

                for box, key, info, dist, hist, issue in view:
                    fx, fy, fw, fh = box
                    info = info if key else None

                    if info:
                        conf = dist * 100
                        access_result = self._access_cache.get(key)

                        # Choose box colour based on access state
                        if access_result is True:
                            col = (0, 255, 136)
                        elif access_result is False:
                            col = (50, 50, 255)
                        else:
                            col = (0, 255, 136)

                        cv2.rectangle(display,(fx,fy),(fx+fw,fy+fh),col,2)
                        ov=display.copy()
                        cv2.rectangle(ov,(fx,fy),(fx+fw,fy+fh),col,-1)
                        cv2.addWeighted(ov,0.12,display,0.88,0,display)
                        put_text(display,info['name'],
                                    (fx,fy-22),cv2.FONT_HERSHEY_PLAIN,1.2,col,1)

                        if access_result is True:
                            status_text = f"ACCESS GRANTED — {int(100-conf)}% MATCH"
                            status_col  = (0, 255, 136)
                        elif access_result is False:
                            status_text = ("ACCESS DENIED — MEAL NOT BOOKED"
                                           if self._deny_reason.get(key) == "not_booked"
                                           else "ACCESS DENIED")
                            status_col  = (50, 50, 255)
                        else:
                            status_text = "CHECKING BOOKING..."
                            status_col  = (0, 255, 136)

                        put_text(display, status_text,
                                    (fx,fy-8),cv2.FONT_HERSHEY_PLAIN,1.0,status_col,1)

                    elif hist and any(hist):
                        # Recognised at least once but not yet confirmed: no name shown
                        votes  = len(hist) if len(set(hist)) == 1 else 0
                        needed = self._CONFIRM_RECOGNITIONS
                        cv2.rectangle(display,(fx,fy),(fx+fw,fy+fh),(0,200,200),2)
                        bar_w = int((fw * votes) / needed)
                        cv2.rectangle(display,(fx,fy+fh+4),(fx+bar_w,fy+fh+10),(0,255,136),-1)
                        cv2.rectangle(display,(fx,fy+fh+4),(fx+fw,fy+fh+10),(0,100,50),1)
                        put_text(display,f"CONFIRMING... {votes}/{needed}",
                                    (fx,fy-8),cv2.FONT_HERSHEY_PLAIN,0.9,(0,200,200),1)

                    else:
                        # Unknown face
                        cv2.rectangle(display,(fx,fy),(fx+fw,fy+fh),(0,130,130),2)
                        put_text(display, issue or "UNKNOWN", (fx,fy-8),
                                    cv2.FONT_HERSHEY_PLAIN,1.1,
                                    (0,204,255) if issue else (0,130,130),1)

                face_count = len(all_faces)
                self._stat_async(f"SCANNING — {face_count} FACE(S) DETECTED" if face_count
                                 else "SCANNING — WAITING FOR FACE", "ok")

            # ── Greeting overlay (cycles through queue) ──
            self._tick_greet_queue()
            if self.greet_text and time.time() < self.greet_until:
                lines = self.greet_text.split("\n")
                bw,bh = min(w-40,460),80
                bx,by = (w-bw)//2,(h-bh)//2
                ov=display.copy()
                cv2.rectangle(ov,(bx,by),(bx+bw,by+bh),(0,0,0),-1)
                cv2.addWeighted(ov,0.82,display,0.18,0,display)
                border_col = self._greet_color
                cv2.rectangle(display,(bx,by),(bx+bw,by+bh),border_col,1)
                put_text(display,lines[0],(bx+14,by+30),
                            cv2.FONT_HERSHEY_DUPLEX,0.72,border_col,1)
                if len(lines)>1:
                    put_text(display,lines[1],(bx+14,by+58),
                                cv2.FONT_HERSHEY_PLAIN,1.0,border_col,1)

            with self._frame_lock:
                self._display_frame = display
            with self._det_lock:
                self._latest_frame = frame
                self._det_faces    = all_faces

            time.sleep(0.03)

    @staticmethod
    def _clashing(tracks, now):
        """One person can only be in one place: if two faces confirm as the same
        USN, neither is trusted until it resolves."""
        confirmed = [tr["usn"] for tr in tracks if tr["usn"] and now - tr["seen"] <= 0.5]
        return {u for u in confirmed if confirmed.count(u) > 1}

    def _recognition_loop(self):
        """Worker thread: runs the slow face models (MTCNN + FaceNet512) so the
        camera loop can keep drawing at full speed. Takes one job at a time."""
        while True:
            self._rec_event.wait()
            self._rec_event.clear()
            job = self._rec_job
            if job is None:
                continue
            try:
                kind, frame, payload = job
                if kind == "pose":
                    r = self.engine.analyze(frame, payload, min_conf=FaceEngine.ENROLL_MIN_CONF, embed=False)
                    self._pose_hint = (("FACE NOT CLEAR - LOOK AT THE CAMERA", (0, 130, 255)) if r is None
                                       else self._pose_feedback(len(self.buf), r["pose"]))
                else:
                    for tr, box in payload:
                        self._recognize_track(tr, self.engine.analyze(frame, box))
            except Exception as e:
                print(f"[Recognition] {e}")
            finally:
                for tr, _ in (job[2] if job[0] == "scan" else []):
                    tr["busy"] = False
                self._rec_job = None

    def _recognize_track(self, tr, r):
        """Apply one recognition result to a face track, then greet / mark
        attendance if it confirms someone. Runs on the worker thread."""
        now = time.time()
        with self._track_lock:
            # Bad light is not a reason to skip: the match rule and the 3 agreeing
            # looks keep it safe. The hint is only shown while nobody is recognised.
            tr["issue"] = r["quality"]["issue"] if r else None
            if r and tr.get("emb") is not None and \
                    self.engine.distance(r["emb"], tr["emb"]) > self._NEW_PERSON_DIST:
                # Someone else stepped into this spot: start over for them
                tr.update(hist=[], usn=None, info=None, dist=1.0)
            if r:
                tr["emb"] = r["emb"]
            info, dist = (self.engine.match(r["emb"]) if r else (None, 1.0))
            tr["hist"] = (tr["hist"] + [info["usn"] if info else None])[-self._CONFIRM_RECOGNITIONS:]
            n = self._CONFIRM_RECOGNITIONS
            if len(tr["hist"]) == n and tr["hist"][0] and len(set(tr["hist"])) == 1:
                tr["usn"] = tr["hist"][0]          # confirmed
                tr["info"], tr["dist"] = info, dist
            elif tr["usn"] and (
                    (info and info["usn"] != tr["usn"])           # now looks like someone else
                    or tr["hist"].count(tr["usn"]) < len(tr["hist"]) - 1):  # 2+ misses
                tr["usn"], tr["info"] = None, None  # lost them: re-confirm from scratch
            elif tr["usn"] and info:
                tr["dist"] = dist                   # same person again: refresh score

            # Act only on THIS recognition, and only when it agrees with the
            # confirmed person (the face in the box right now really is them)
            key = tr["usn"]
            if not key or tr["hist"][-1:] != [key] or key in self._clashing(self._tracks, now):
                return
            info = tr["info"]
            cooldown_ok = (now - self._last_scan_time.get(key, 0)) > self._SCAN_COOLDOWN
            with self._processing_lock:
                if (key in self.greeted_session or not cooldown_ok
                        or key in self._processing_usns):
                    return
                self._processing_usns.add(key)
            self.greeted_session.add(key)
            self._last_scan_time[key] = now
        # Fire API + greet for THIS person independently
        self.root.after(0, lambda i=info: self._notify_and_greet(i))

    @staticmethod
    def _iou(a, b):
        ax, ay, aw, ah = a; bx, by, bw, bh = b
        ix = max(0, min(ax + aw, bx + bw) - max(ax, bx))
        iy = max(0, min(ay + ah, by + bh) - max(ay, by))
        inter = ix * iy
        return inter / float(aw * ah + bw * bh - inter + 1e-6)

    def _update_tracks(self, faces, now):
        with self._track_lock:
            return self._update_tracks_locked(faces, now)

    def _update_tracks_locked(self, faces, now):
        """Follow each face between frames so recognitions of one person are
        never mixed with another person's (votes are per face, not per name)."""
        for tr in self._tracks:
            tr["matched"] = False
        for box in sorted(faces, key=lambda f: -f[2] * f[3]):
            best = max((t for t in self._tracks if not t["matched"]),
                       key=lambda t: self._iou(t["box"], box), default=None)
            if best is not None and self._iou(best["box"], box) > 0.3:
                best.update(box=box, seen=now, matched=True)
            else:
                self._next_track_id += 1
                self._tracks.append({"id": self._next_track_id, "box": box, "seen": now,
                                     "matched": True, "last_rec": 0.0, "hist": [],
                                     "usn": None, "info": None, "dist": 1.0,
                                     "emb": None, "issue": None})
        self._tracks = [t for t in self._tracks if now - t["seen"] <= self._TRACK_TIMEOUT]
        return self._tracks

    def _pose_feedback(self, n, pose):
        """(message, colour) telling the person whether sample n's pose is right."""
        ok, warn = (0, 255, 136), (0, 204, 255)
        yaw, pitch = pose
        if n == 0:
            return (("STRAIGHT - PRESS CAPTURE", ok) if abs(yaw) < 0.15
                    else ("FACE THE CAMERA DIRECTLY", warn))
        y0, p0 = self._pose_base
        dy, dp = yaw - y0, pitch - p0
        if abs(dy) > self._POSE_MAX_YAW:
            return ("TOO FAR - TURN BACK A LITTLE", warn)
        if n == 1:
            return (("LEFT - PRESS CAPTURE", ok) if abs(dy) >= self._POSE_YAW
                    else ("TURN MORE TO YOUR LEFT", warn))
        if n == 2:
            # must be the opposite side from the "left" sample
            if dy * self._pose_dir[1] < 0 and abs(dy) >= self._POSE_YAW:
                return ("RIGHT - PRESS CAPTURE", ok)
            return ("TURN THE OTHER WAY - TO YOUR RIGHT" if dy * self._pose_dir[1] > 0
                    else "TURN MORE TO YOUR RIGHT", warn)
        if abs(dy) > 0.25:
            return ("FACE FORWARD, THEN TILT", warn)
        if n == 3:
            return (("UP - PRESS CAPTURE", ok) if abs(dp) >= self._POSE_PITCH
                    else ("TILT CHIN MORE UP", warn))
        if dp * self._pose_dir[3] < 0 and abs(dp) >= self._POSE_PITCH:
            return ("DOWN - PRESS CAPTURE", ok)
        return ("TILT THE OTHER WAY - CHIN DOWN" if dp * self._pose_dir[3] > 0
                else "TILT CHIN MORE DOWN", warn)

    def _tick_greet_queue(self):
        """Advance greeting overlay queue — show next greeting when current expires."""
        if time.time() >= self.greet_until and self._greet_queue:
            text, color, duration = self._greet_queue.pop(0)
            self.greet_text  = text
            self._greet_color = color
            self.greet_until = time.time() + duration

    def _ui_loop(self):
        with self._frame_lock:
            frame = self._display_frame
        if frame is not None and frame is not self._last_shown:
            self._last_shown = frame
            self._show(frame)
        self.root.after(33, self._ui_loop)

    def _corners(self,frame,w,h,s=22,m=14,t=2):
        c=(0,220,80)
        for cx,cy,dx,dy in [(m,m,1,1),(w-m,m,-1,1),(m,h-m,1,-1),(w-m,h-m,-1,-1)]:
            cv2.line(frame,(cx,cy),(cx+dx*s,cy),c,t)
            cv2.line(frame,(cx,cy),(cx,cy+dy*s),c,t)

    def _show(self,frame):
        try:
            ww=max(self.cam_lbl.winfo_width(),10)
            wh=max(self.cam_lbl.winfo_height(),10)
            rgb=cv2.cvtColor(cv2.resize(frame,(ww,wh),interpolation=cv2.INTER_LINEAR),cv2.COLOR_BGR2RGB)
            pil=Image.fromarray(rgb)
            ph=ImageTk.PhotoImage(pil)
            self.cam_lbl.configure(image=ph); self.cam_lbl.image=ph
        except: pass

    # ─────────────────────── API + Greet ─────────────────────────────────────

    def _notify_and_greet(self, info):
        """
        Fires HTTP POST with retries, independently per person.
        On success/failure → greet → auto-reset for this person only.
        """
        def _send():
            payload = {
                "usn":       info['usn'],
                "name":      info['name'],
                "status":    "recognized",
                "message":   f"Face recognized: {info['name']}",
                "timestamp": datetime.now().isoformat()
            }

            granted = False
            reason  = "error"
            msg     = "API unreachable — check internet"

            for attempt in range(1, self._API_RETRIES + 1):
                try:
                    response = self.api.post("/scanner/face-recognize", payload)
                    granted  = bool(response.get("granted", False))
                    reason   = response.get("reason", "granted" if granted else "not_booked")
                    msg      = response.get("message", "")
                    print(f"[API] {info['usn']} attempt {attempt} OK — {msg}")
                    break
                except ApiError as e:
                    msg = str(e)
                    print(f"[API] {info['usn']} attempt {attempt} failed: {e}")
                    if not e.retryable:
                        break
                    if attempt < self._API_RETRIES:
                        time.sleep(1.5)

            self._access_cache[info['usn']] = granted
            self._deny_reason[info['usn']]  = reason

            # Release the per-person processing lock now that API is done
            with self._processing_lock:
                self._processing_usns.discard(info['usn'])

            self.root.after(0, lambda: self._greet(info, granted, msg, reason))

        threading.Thread(target=_send, daemon=True).start()

    _DENY_SPEECH = {
        "not_booked": "Meal not booked.",
        "no_meal":    "No meal is being served right now.",
        "not_found":  "You are not registered on MessMate.",
    }

    def _greet(self, info, granted, api_message="", reason=""):
        if granted:
            color = (0, 255, 136)
            beep_ok()
            if reason == "already_attended":
                speak(f"{info['name']}, you have already entered.")
            else:
                speak(f"Welcome, {info['name']}. Enjoy your meal.")
            self._log(f"ACCESS GRANTED ✔  {info['name']}  [{info['usn']}]", "ok")
            self._queue_greet(
                f"WELCOME, {info['name'].upper()}",
                api_message or "IDENTITY VERIFIED — ENTRY ALLOWED",
                color
            )
            self._set_stat(f"GRANTED: {info['name']} [{info['usn']}]", "ok")
        else:
            color = (50, 50, 255)
            beep_deny()
            speak(f"Sorry, {info['name']}. "
                  + self._DENY_SPEECH.get(reason, "Please see the mess staff."))
            self._log(f"ACCESS DENIED ✘  {info['name']}  [{info['usn']}] — {api_message}", "err")
            self._queue_greet(
                f"ACCESS DENIED — {info['name'].upper()}",
                api_message or "MEAL NOT BOOKED",
                color
            )
            self._set_stat(f"DENIED: {info['name']} — {api_message}", "err")

        # ── AUTO-RESET per person after _RESET_DELAY seconds ──
        self.root.after(self._RESET_DELAY * 1000, lambda: self._scan_reset(info['usn']))

    def _scan_reset(self, usn):
        """Clears scan state for a single USN — other people in frame are unaffected."""
        self.greeted_session.discard(usn)
        self._access_cache.pop(usn, None)
        self._deny_reason.pop(usn, None)
        self._vote_counts.pop(usn, None)
        # _last_scan_time is kept so the per-person cooldown still applies
        with self._processing_lock:
            self._processing_usns.discard(usn)
        self._set_stat("SCANNING — WAITING FOR FACE", "ok")
        self._log(f"Reset complete for {usn} — ready for next scan", "dim")

    def _queue_greet(self, line1, line2, color):
        """Add a greeting to the display queue so multiple greetings cycle properly."""
        text = f"{line1}\n{line2}"
        if time.time() >= self.greet_until:
            # Nothing showing now — show immediately
            self.greet_text   = text
            self._greet_color = color
            self.greet_until  = time.time() + self._RESET_DELAY
        else:
            # Queue it behind the current one
            self._greet_queue.append((text, color, self._RESET_DELAY))

    # ─────────────────────────── Enroll ──────────────────────────────────────

    def _capture(self):
        name=self.name_v.get().strip()
        usn =self.usn_v.get().strip().upper()
        if not name: self._log("Enter name first","err"); return
        if not usn:  self._log("Enter USN first","err");  return
        if not self.engine._model_ready:
            self._log("AI model still loading — please wait","hi"); return

        with self._det_lock:
            frame = self._latest_frame
            faces = list(self._det_faces)

        if frame is None: self._log("Camera not ready","err"); return
        if len(self.buf) >= 5:
            self._log("5 samples captured — press SAVE PROFILE","hi"); beep_click(); return
        # Enrollment always uses the largest face only; if the quick detector
        # missed a turned head, MTCNN searches the whole frame instead
        largest = self.engine.largest_face(faces) or (0, 0, frame.shape[1], frame.shape[0])
        x,y,fw,fh = largest
        n = len(self.buf)

        def refuse(msg):
            self._log(msg, "hi"); self._set_stat(msg.upper(), "hi")
            beep_click(); speak(msg)

        sample = self.engine.analyze(frame, largest, min_conf=FaceEngine.ENROLL_MIN_CONF)
        if sample is None:
            refuse("Face not clear. Look at the camera in good light"); return
        if not sample["quality"]["ok"]:
            q = sample["quality"]
            self._log(f"Photo refused: {q['issue'].lower()} (brightness {q['brightness']:.0f}, "
                      f"contrast {q['contrast']:.0f}, sharpness {q['sharpness']:.0f})", "hi")
            refuse(q["issue"].capitalize()); return

        # ── The pose asked for must actually be the pose captured ──
        hint, col = self._pose_feedback(n, sample["pose"])
        if col != (0, 255, 136):
            refuse(f"Pose not matched: {hint.lower()}"); return

        yaw, pitch = sample["pose"]
        if n == 0:
            self._pose_base = (yaw, pitch); self._pose_dir = {}
        else:
            y0, p0 = self._pose_base
            self._pose_dir[n] = np.sign(yaw - y0) if n <= 2 else np.sign(pitch - p0)
        self.buf.append(sample)

        try:
            tc=cv2.resize(cv2.cvtColor(sample["face"],cv2.COLOR_BGR2RGB),(52,52))
            ph=ImageTk.PhotoImage(Image.fromarray(tc))
            lb=tk.Label(self.thumb_row,image=ph,bg=PANEL,
                        highlightbackground=BORDER,highlightthickness=1)
            lb.image=ph; lb.pack(side=tk.LEFT,padx=2); self.thumbs.append(lb)
        except: pass

        n=len(self.buf)
        self.samp_lbl.config(text=self._samples_text(n))
        beep_click()
        self._log(f"Sample {n} ({self._POSES[n-1].lower()}) — {name} [{usn}]","ok")
        if n < 5:
            self._log(f"Next: {self._POSES[n].lower()}","hi")
            speak(self._POSES[n].lower())
        if n>=5:
            self.save_btn.config(state=tk.NORMAL,fg=GREEN,highlightbackground=GREEN)

    def _save(self):
        name = self.name_v.get().strip()
        usn  = self.usn_v.get().strip().upper()
        if not name or not usn:
            self._log("Name and USN required", "err"); return
        if not self.buf:
            self._log("Capture face samples first", "err"); return
        if len(self.buf) < 5:
            self._log("Capture 5 face samples before saving", "err"); return

        # ── Duplicate USN check (old-format profiles may be re-enrolled over) ──
        for label, info in self.engine.profiles():
            if info.get('usn', '').upper() == usn and self.engine._usable(info):
                self._log(f"USN {usn} already enrolled as {info['name']}. Delete existing profile first.", "err")
                self._queue_greet("DUPLICATE USN BLOCKED", f"{info['name']} | {usn} already registered", (255,100,0))
                self._set_stat(f"DUPLICATE USN: {usn}", "err")
                beep_click()
                self._reset_enroll_form()
                return

        # ── Duplicate face check: one face may belong to only one profile ──
        if self.engine.trained:
            is_dup, dup_info, sim = self.engine.is_duplicate_face([b["emb"] for b in self.buf])
            if is_dup:
                cd, bd = sim
                self._log(
                    f"Face already registered as {dup_info['name']} [{dup_info['usn']}] "
                    f"(similarity: average {cd:.2f}, closest photo {bd:.2f}). "
                    "Each face can have only one profile — delete that profile first if it is wrong.",
                    "err"
                )
                self._queue_greet(
                    "FACE ALREADY REGISTERED",
                    f"{dup_info['name']} | {dup_info['usn']}",
                    (255, 100, 0)
                )
                self._set_stat("DUPLICATE FACE BLOCKED", "err")
                beep_click()
                self._reset_enroll_form()
                return

        # ── USN must belong to a student registered in the MessMate app ──
        self.save_btn.config(state=tk.DISABLED, fg=DIM, highlightbackground=BORDER)
        self._set_stat(f"VERIFYING {usn} WITH MESSMATE…", "hi")
        self._log(f"Checking {usn} with MessMate…", "hi")

        def _check():
            try:
                self.api.post("/scanner/enroll", {"usn": usn, "name": name})
                self.root.after(0, lambda: self._finish_enroll(name, usn))
            except ApiError as e:
                self.root.after(0, lambda m=str(e): self._enroll_rejected(usn, m))
        threading.Thread(target=_check, daemon=True).start()

    def _enroll_rejected(self, usn, message):
        self._log(f"Enrollment blocked for {usn}: {message}", "err")
        self._queue_greet("ENROLLMENT BLOCKED", message[:60], (255, 100, 0))
        self._set_stat(f"NOT ENROLLED: {usn}", "err")
        beep_click()
        # Keep the samples so the operator can fix a typo in the USN and save again
        if len(self.buf) >= 5:
            self.save_btn.config(state=tk.NORMAL, fg=GREEN, highlightbackground=GREEN)

    def _finish_enroll(self, name, usn):
        lbl = next_label(self.engine.db)
        if not self.engine.enroll(lbl, name, usn, self.buf):
            self.api_unenroll(usn)
            self._enroll_rejected(usn, "Could not read the face samples — capture again")
            return
        beep_ok()
        speak(f"Profile saved. Welcome, {name}.")
        self._log(f"ENROLLED ✔  {name}  [{usn}]", "ok")
        self._queue_greet(f"ENROLLED: {name.upper()}", f"USN: {usn}  |  PROFILE SAVED", (0,255,136))
        self._set_stat(f"SAVED: {name} [{usn}]", "ok")
        self._refresh_registry()
        self._reset_enroll_form()

    # ─────────────────────────── Scan ────────────────────────────────────────

    def _samples_text(self, n):
        if n >= 5:
            return "5 / 5 samples captured — ready to save"
        return f"{n} / 5 samples captured — next: {self._POSES[n].lower()}"

    def _reset_enroll_form(self):
        self.name_v.set("")
        self.usn_v.set("")
        self.buf = []
        self._pose_base, self._pose_dir = (0.0, 0.0), {}
        for lb in self.thumbs:
            lb.destroy()
        self.thumbs = []
        self.samp_lbl.config(text=self._samples_text(0))
        self.save_btn.config(state=tk.DISABLED, fg=DIM, highlightbackground=BORDER)

    def _toggle_scan(self):
        if not self.scanning:
            if not self.engine.trained:
                self._log("No usable profiles yet — enroll (or re-enroll) people first","err"); return
            self._tracks          = []
            self.scanning         = True
            self._access_cache    = {}
            self._deny_reason     = {}
            self.greeted_session  = set()
            self._vote_counts     = {}
            self._last_scan_time  = {}
            self._greet_queue     = []
            self.greet_text       = ""
            self.greet_until      = 0
            with self._processing_lock:
                self._processing_usns.clear()
            self.scan_btn.config(text="■  STOP RECOGNITION",bg="#1a0000",
                                  fg=RED,highlightbackground=RED)
            self._set_stat("SCANNING — DETECTING FACES…","ok")
            self._log("Recognition scan started — booking check enabled","ok")
            beep_click()
        else:
            self.scanning    = False
            self.greeted_session = set()
            self._vote_counts    = {}
            self._last_scan_time = {}
            self._greet_queue    = []
            with self._processing_lock:
                self._processing_usns.clear()
            self.scan_btn.config(text="▶  START RECOGNITION",bg="#001a0a",
                                  fg=GREEN,highlightbackground=GREEN)
            self._set_stat("SCANNER IDLE","idle")
            self._log("Scan stopped","dim")

    # ─────────────────────────── Registry ────────────────────────────────────

    def _refresh_registry(self):
        for w in self.reg_inner.winfo_children():
            w.destroy()
        db = dict(self.engine.profiles())
        if not db:
            tk.Label(self.reg_inner, text="No profiles enrolled yet.",
                     font=FSM, bg="#050f08", fg=MUTED).pack(padx=8, pady=6, anchor="w")
            return
        for ls, info in db.items():
            row = tk.Frame(self.reg_inner, bg="#050f08")
            row.pack(fill=tk.X, padx=4, pady=2)
            tk.Label(row, text=f"▸ {info['name']}",
                     font=FMS, bg="#050f08", fg=GREEN,
                     anchor="w", width=16).pack(side=tk.LEFT, padx=(4,0))
            tk.Label(row, text=info['usn'],
                     font=FMS, bg="#050f08", fg=AMBER,
                     anchor="w", width=14).pack(side=tk.LEFT, padx=4)
            tk.Button(row, text=" DEL ",
                      font=("Courier New", 8, "bold"),
                      bg="#2a0000", fg=RED, relief=tk.FLAT,
                      activebackground="#440000", activeforeground=RED,
                      cursor="hand2", bd=0,
                      highlightbackground=RED, highlightthickness=1,
                      command=lambda l=ls, n=info['name']: self._delete(l, n)
                      ).pack(side=tk.RIGHT, padx=6, pady=2)

    def _delete(self, label_str, name):
        if messagebox.askyesno("Delete Profile", f"Remove profile for {name}?", icon="warning"):
            usn = self.engine.db.get(label_str, {}).get("usn")
            self.engine.delete(label_str)
            self._refresh_registry()
            self._log(f"Deleted: {name}", "hi")
            if usn:
                self.api_unenroll(usn)

    def api_unenroll(self, usn):
        """Clear face_registered in the app's database (best effort, background)."""
        if any(info.get("usn") == usn for _, info in self.engine.profiles()):
            return
        def _go():
            try:
                self.api.post("/scanner/unenroll", {"usn": usn})
            except ApiError as e:
                self.root.after(0, lambda m=str(e): self._log(
                    f"Could not update {usn} in MessMate: {m}", "err"))
        threading.Thread(target=_go, daemon=True).start()

    # ─────────────────────────── Helpers ─────────────────────────────────────

    def _mode(self,m):
        self.mode=m
        self.ep.pack_forget(); self.sp.pack_forget()
        if m=="register":
            self.ep.pack(fill=tk.X)
            self.t_enroll.config(fg=GREEN,bg="#001a0a")
            self.t_scan.config(fg=DIM,bg=PANEL)
            if self.scanning: self._toggle_scan()
        else:
            self.sp.pack(fill=tk.BOTH,expand=True)
            self.t_scan.config(fg=GREEN,bg="#001a0a")
            self.t_enroll.config(fg=DIM,bg=PANEL)
            self._refresh_registry()

    def _stat_async(self, txt, state="ok"):
        """From the camera thread: queue a status update only when it changes."""
        if self._last_stat != (txt, state):
            self._last_stat = (txt, state)
            self.root.after(0, lambda: self._set_stat(txt, state, force=True))

    def _set_stat(self,txt,state="ok",force=False):
        if self._last_stat == (txt, state) and not force:
            return
        self._last_stat = (txt, state)
        self.stat_lbl.config(text=txt)
        col=GREEN if state=="ok" else RED if state=="err" else AMBER
        self.dot_c.itemconfig(self.dot,fill=col)

    def _log(self,msg,tag=""):
        ts=datetime.now().strftime("%H:%M:%S")
        self.log.config(state=tk.NORMAL)
        self.log.insert(tk.END,f"[{ts}] ","dim")
        self.log.insert(tk.END,msg+"\n",tag or "")
        self.log.see(tk.END); self.log.config(state=tk.DISABLED)

    def _tick(self):
        self.clk.config(text=datetime.now().strftime("%Y-%m-%d  %H:%M:%S"))
        self.root.after(1000,self._tick)

    def on_close(self):
        self.running=False; self.scanning=False
        if self.cap: self.cap.release()
        self.root.destroy()


if __name__=="__main__":
    root=tk.Tk()
    try:
        app=App(root)
    except RegistryError as e:
        root.withdraw()
        messagebox.showerror("BioScan — registry unreadable", str(e))
        root.destroy(); sys.exit(1)
    root.protocol("WM_DELETE_WINDOW",app.on_close)
    root.mainloop()