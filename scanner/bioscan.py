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
- FIXED: Duplicate face check now uses majority-vote + relaxed threshold (0.35)
         so same face cannot be enrolled under a different USN
- Talks to the WasteWiseWeb API on Vercel, signed in as an admin account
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
    cfg.setdefault("API_BASE", "https://wastewiseweb-rvce.vercel.app")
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
    """Signs in to Supabase as the scanner's admin account and calls the WasteWiseWeb API."""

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

def load_db():
    try:
        if os.path.exists(DB_FILE):
            with open(DB_FILE) as f: return json.load(f)
    except: pass
    return {}

def save_db(db):
    with open(DB_FILE,"w") as f: json.dump(db,f,indent=2)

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
    def __init__(self):
        self.detector   = cv2.CascadeClassifier(CASCADE)
        self.detector_alt     = cv2.CascadeClassifier(CASCADE_ALT)
        self.detector_profile = cv2.CascadeClassifier(CASCADE_PROFILE)
        # Local contrast fix: works with a bright window/wall behind the person
        self.clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        self.recognizer = None
        self.db         = load_db()
        self.trained    = False
        self._model_ready = False

        if self.db:
            self.trained = any("embedding" in v for v in self.db.values())

        threading.Thread(target=self._load_deepface, daemon=True).start()

    def _load_deepface(self):
        try:
            from deepface import DeepFace
            dummy = np.zeros((100, 100, 3), dtype=np.uint8)
            DeepFace.represent(dummy, model_name="Facenet512",
                            detector_backend="opencv",
                            enforce_detection=False)
            self._model_ready = True
            print("[Engine] FaceNet512 model loaded and ready")
        except Exception as e:
            print(f"[Engine] DeepFace load error: {e}")

    def detect(self, gray, allow_profile=False):
        """gray = raw grayscale frame. Tries the frontal cascade, then a more
        tolerant one, then (enrollment only) profile cascades for turned heads."""
        g = self.clahe.apply(gray)
        opts = dict(scaleFactor=1.1, minSize=(60, 60), flags=cv2.CASCADE_SCALE_IMAGE)
        faces = self.detector.detectMultiScale(g, minNeighbors=4, **opts)
        if len(faces) == 0:
            faces = self.detector_alt.detectMultiScale(g, minNeighbors=3, **opts)
        if len(faces) == 0 and allow_profile:
            faces = self.detector_profile.detectMultiScale(g, minNeighbors=4, **opts)
            if len(faces) == 0:
                w = g.shape[1]
                flipped = self.detector_profile.detectMultiScale(cv2.flip(g, 1), minNeighbors=4, **opts)
                faces = [(w - x - fw, y, fw, fh) for (x, y, fw, fh) in flipped]
        return [tuple(int(v) for v in f) for f in faces] if len(faces) else []

    def largest_face(self, faces):
        """Return only the largest (closest) face — used for enrollment only."""
        if len(faces) == 0:
            return None
        return max(faces, key=lambda f: f[2] * f[3])

    def enroll(self, label, name, usn, imgs):
        """Returns True only when the profile was actually saved."""
        if not self._model_ready:
            print("[Engine] Model not ready yet — please wait")
            return False
        from deepface import DeepFace
        import numpy as np

        embeddings = []
        for img in imgs:
            try:
                bgr = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
                result = DeepFace.represent(bgr, model_name="Facenet512",
                                            detector_backend="opencv",
                                            enforce_detection=False)
                embeddings.append(result[0]["embedding"])
            except Exception as e:
                print(f"[Engine] embedding error: {e}")

        if not embeddings:
            print("[Engine] Enrollment failed — no embeddings extracted")
            return False

        avg_embedding = np.mean(embeddings, axis=0).tolist()

        self.db[str(label)] = {
            "name":      name,
            "usn":       usn.upper(),
            "ts":        datetime.now().isoformat(),
            "embedding": avg_embedding,
            "embeddings": [list(map(float, e)) for e in embeddings],  # one per pose
        }
        save_db(self.db)

        d = os.path.join(FACES_DIR, str(label))
        os.makedirs(d, exist_ok=True)
        for i, img in enumerate(imgs):
            cv2.imwrite(os.path.join(d, f"{i}.jpg"), img)

        self.trained = True
        print(f"[Engine] Enrolled {name} with FaceNet512 embedding")
        return True

    def _train(self):
        pass

    @staticmethod
    def _profile_distance(query_emb, info):
        """Cosine distance to the closest stored angle (older profiles only have the average)."""
        stored = info.get("embeddings") or []
        if "embedding" in info:
            stored = stored + [info["embedding"]]
        best = float("inf")
        for emb in stored:
            e = np.array(emb)
            cos_sim = np.dot(query_emb, e) / (np.linalg.norm(query_emb) * np.linalg.norm(e) + 1e-9)
            best = min(best, 1 - cos_sim)
        return best

    def predict(self, gray_face):
        if not self.trained or not self.db or not self._model_ready:
            return None, 100

        from deepface import DeepFace
        import numpy as np

        try:
            bgr_face = cv2.cvtColor(gray_face, cv2.COLOR_GRAY2BGR)
            result = DeepFace.represent(bgr_face, model_name="Facenet512",
                                        detector_backend="opencv",
                                        enforce_detection=False)
            query_emb = np.array(result[0]["embedding"])
        except Exception as e:
            print(f"[Engine] represent error: {e}")
            return None, 100

        best_info = None
        best_dist = float("inf")

        for label, info in self.db.items():
            if "embedding" not in info:
                continue
            dist = self._profile_distance(query_emb, info)

            if dist < best_dist:
                best_dist = dist
                best_info = info

        THRESHOLD = 0.20
        if best_dist < THRESHOLD:
            return best_info, best_dist * 100
        return None, 100

    def is_duplicate_face(self, imgs, threshold=0.35):
        """
        Stricter duplicate check used exclusively during enrollment.

        Uses a relaxed cosine-distance threshold (0.35 vs 0.20 for scanning)
        so the same physical face is caught even when captured under different
        lighting or angles than the stored embedding.

        Strategy — majority vote across all supplied samples:
          • Compute an embedding for every sample in imgs.
          • For each embedding, check it against every stored profile.
          • Count how many samples match each stored label.
          • If ANY label gets >= 2 votes  →  declare duplicate.

        Returns:
            (True,  info_dict)  — duplicate found; info_dict is the matching profile
            (False, None)       — no duplicate
        """
        if not self.trained or not self.db or not self._model_ready:
            return False, None

        from deepface import DeepFace
        import numpy as np

        match_counts = {}   # label -> int  (vote tally)
        match_info   = {}   # label -> info dict

        for img in imgs:
            try:
                bgr    = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
                result = DeepFace.represent(bgr, model_name="Facenet512",
                                            detector_backend="opencv",
                                            enforce_detection=False)
                query_emb = np.array(result[0]["embedding"])
            except Exception as e:
                print(f"[Engine] is_duplicate_face embed error: {e}")
                continue

            for label, info in self.db.items():
                if "embedding" not in info:
                    continue
                dist = self._profile_distance(query_emb, info)
                if dist < threshold:
                    match_counts[label] = match_counts.get(label, 0) + 1
                    match_info[label]   = info

        if not match_counts:
            return False, None

        # Label with the most matching samples
        best_label = max(match_counts, key=lambda l: match_counts[l])
        votes      = match_counts[best_label]

        # Require at least 2 out of N samples to agree before blocking
        if votes >= 2:
            return True, match_info[best_label]

        return False, None

    def delete(self, ls):
        import shutil
        d=os.path.join(FACES_DIR,ls)
        if os.path.exists(d): shutil.rmtree(d)
        self.db.pop(ls,None); save_db(self.db)
        has_faces=any(os.path.isdir(os.path.join(FACES_DIR,x)) for x in os.listdir(FACES_DIR))
        if has_faces: self._train()
        else:
            self.trained=False
            if os.path.exists(MODEL_FILE): os.remove(MODEL_FILE)


class App:
    PANEL_W = 420
    _CONFIRM_FRAMES = 2
    _SCAN_COOLDOWN  = 8   # seconds before same USN can be scanned again
    _RESET_DELAY    = 4   # seconds after result shown before auto-reset
    _API_RETRIES    = 3   # retry API this many times before giving up
    _HOLD_SECONDS   = 0.6 # keep showing a face box this long after a missed detection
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
        self._frame_lock     = threading.Lock()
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

        self._ui_loop()

    def _wait_for_model(self):
        if not self.engine._model_ready:
            self._set_stat("LOADING AI MODEL — PLEASE WAIT…", "hi")
            self.root.after(500, self._wait_for_model)
        else:
            self._set_stat("AI MODEL READY", "ok")
            self._log("FaceNet512 model loaded — ready to enroll/scan", "ok")

    def _connect_api(self):
        """Sign in to WasteWiseWeb in the background so the first scan is fast."""
        def _go():
            try:
                self.api.token()
                self.root.after(0, lambda: self._log(
                    f"Connected to WasteWiseWeb as {self.api.cfg['SCANNER_EMAIL']}", "ok"))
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
            gray  = cv2.equalizeHist(raw_gray)   # same preprocessing the stored embeddings used

            # Detect ALL faces in frame
            all_faces = self.engine.detect(raw_gray, allow_profile=self.mode == "register")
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
                put_text(display,f"SAMPLES: {len(self.buf)}/5",
                            (10,h-14),cv2.FONT_HERSHEY_PLAIN,1.0,(0,180,80),1)

            elif self.mode == "scan" and self.scanning:
                # ── Scan: process ALL faces independently ──
                t = int(time.time()*70) % h
                cv2.line(display,(0,t),(w,t),(0,255,136),1)

                now = time.time()

                # Track which USNs are visible this frame so we can reset votes
                # for anyone who left the frame
                seen_usns_this_frame = set()

                for (fx,fy,fw,fh) in all_faces:
                    face_gray = gray[fy:fy+fh, fx:fx+fw]
                    info, conf = self.engine.predict(face_gray)

                    if info:
                        key = info['usn']
                        seen_usns_this_frame.add(key)

                        self._vote_counts[key] = self._vote_counts.get(key, 0) + 1
                        votes  = self._vote_counts[key]
                        needed = self._CONFIRM_FRAMES

                        access_result = self._access_cache.get(key)

                        # Choose box colour based on access state
                        if access_result is True:
                            col = (0, 255, 136)
                        elif access_result is False:
                            col = (50, 50, 255)
                        elif votes >= needed:
                            col = (0, 255, 136)
                        else:
                            col = (0, 200, 200)

                        cv2.rectangle(display,(fx,fy),(fx+fw,fy+fh),col,2)
                        ov=display.copy()
                        cv2.rectangle(ov,(fx,fy),(fx+fw,fy+fh),col,-1)
                        cv2.addWeighted(ov,0.12,display,0.88,0,display)
                        put_text(display,info['name'],
                                    (fx,fy-22),cv2.FONT_HERSHEY_PLAIN,1.2,col,1)

                        if votes < needed:
                            bar_w = int((fw * votes) / needed)
                            cv2.rectangle(display,(fx,fy+fh+4),(fx+bar_w,fy+fh+10),(0,255,136),-1)
                            cv2.rectangle(display,(fx,fy+fh+4),(fx+fw,fy+fh+10),(0,100,50),1)
                            put_text(display,f"CONFIRMING... {votes}/{needed}",
                                        (fx,fy-8),cv2.FONT_HERSHEY_PLAIN,0.9,(0,200,200),1)
                        else:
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

                            # ── Per-person cooldown check ──
                            last_time = self._last_scan_time.get(key, 0)
                            cooldown_ok = (now - last_time) > self._SCAN_COOLDOWN

                            # ── Per-person processing lock (not global) ──
                            with self._processing_lock:
                                already_processing = key in self._processing_usns

                            if (key not in self.greeted_session
                                    and cooldown_ok
                                    and not already_processing):

                                with self._processing_lock:
                                    self._processing_usns.add(key)

                                self.greeted_session.add(key)
                                self._last_scan_time[key] = now
                                self._vote_counts[key]    = 0
                                # Fire API + greet for THIS person independently
                                self.root.after(0, lambda i=info: self._notify_and_greet(i))

                    else:
                        # Unknown face
                        cv2.rectangle(display,(fx,fy),(fx+fw,fy+fh),(0,130,130),2)
                        put_text(display,"UNKNOWN",(fx,fy-8),
                                    cv2.FONT_HERSHEY_PLAIN,1.1,(0,130,130),1)

                # ── Reset vote counts only for USNs that left the frame ──
                for usn in list(self._vote_counts.keys()):
                    if usn not in seen_usns_this_frame:
                        self._vote_counts[usn] = 0

                face_count = len(all_faces)
                if face_count:
                    self.root.after(0, lambda n=face_count:
                                    self._set_stat(f"SCANNING — {n} FACE(S) DETECTED","ok"))
                else:
                    self.root.after(0, lambda:
                                    self._set_stat("SCANNING — WAITING FOR FACE","ok"))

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
        if frame is not None:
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
            rgb=cv2.cvtColor(frame,cv2.COLOR_BGR2RGB)
            pil=Image.fromarray(rgb).resize((ww,wh),Image.LANCZOS)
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
        "not_found":  "You are not registered on WasteWise.",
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
        if len(faces)==0: self._log("No face detected — reposition","hi"); beep_click(); return

        # Enrollment always uses the largest face only
        largest = self.engine.largest_face(faces)
        if largest is None: self._log("No face detected","err"); return
        x,y,fw,fh = largest

        gray=cv2.cvtColor(frame,cv2.COLOR_BGR2GRAY)
        gray=cv2.equalizeHist(gray)
        crop=cv2.resize(gray[y:y+fh,x:x+fw],(150,150))
        self.buf.append(crop)

        try:
            tc=cv2.resize(cv2.cvtColor(frame[y:y+fh,x:x+fw],cv2.COLOR_BGR2RGB),(52,52))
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

        # ── Duplicate USN check ──
        for label, info in self.engine.db.items():
            if info.get('usn', '').upper() == usn:
                self._log(f"USN {usn} already enrolled as {info['name']}. Delete existing profile first.", "err")
                self._queue_greet("DUPLICATE USN BLOCKED", f"{info['name']} | {usn} already registered", (255,100,0))
                self._set_stat(f"DUPLICATE USN: {usn}", "err")
                beep_click()
                self._reset_enroll_form()
                return

        # ── Duplicate face check (majority-vote, relaxed threshold) ──
        # Uses is_duplicate_face() with threshold=0.35 — more lenient than the
        # real-time scan threshold of 0.20 — so the same physical face is caught
        # even when re-captured under different lighting or angles.
        if self.engine.trained:
            is_dup, dup_info = self.engine.is_duplicate_face(self.buf)
            if is_dup:
                self._log(
                    f"Face already registered as {dup_info['name']} [{dup_info['usn']}].",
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

        # ── USN must belong to a student registered in the WasteWiseWeb app ──
        self.save_btn.config(state=tk.DISABLED, fg=DIM, highlightbackground=BORDER)
        self._set_stat(f"VERIFYING {usn} WITH WASTEWISEWEB…", "hi")
        self._log(f"Checking {usn} with WasteWiseWeb…", "hi")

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
        for lb in self.thumbs:
            lb.destroy()
        self.thumbs = []
        self.samp_lbl.config(text=self._samples_text(0))
        self.save_btn.config(state=tk.DISABLED, fg=DIM, highlightbackground=BORDER)

    def _toggle_scan(self):
        if not self.scanning:
            if not self.engine.db: self._log("No profiles enrolled yet","err"); return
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
        db = self.engine.db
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
        if any(info.get("usn") == usn for info in self.engine.db.values()):
            return
        def _go():
            try:
                self.api.post("/scanner/unenroll", {"usn": usn})
            except ApiError as e:
                self.root.after(0, lambda m=str(e): self._log(
                    f"Could not update {usn} in WasteWiseWeb: {m}", "err"))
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

    def _set_stat(self,txt,state="ok"):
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
    app=App(root)
    root.protocol("WM_DELETE_WINDOW",app.on_close)
    root.mainloop()