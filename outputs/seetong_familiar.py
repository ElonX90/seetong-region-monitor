"""Review appearance matches using a local, explicitly labelled example set."""
import io
import json
import sqlite3
import subprocess
import threading
from contextlib import closing

import numpy as np
from PIL import Image, ImageDraw

from seetong_recording import CREATE_NO_WINDOW, EVENT_NAME

LABELS = {"pending", "yes", "m", "no", "unclear"}
WIDTH, HEIGHT = 640, 360


def describe(crop):
    hsv = np.asarray(crop.resize((24, 48)).convert("HSV")).astype(int)
    features = []
    for top, bottom in ((9, 17), (17, 25), (25, 34), (34, 43)):
        hue, saturation, value = hsv[top:bottom, 6:18].reshape(-1, 3).T
        bins = np.minimum(value // 48, 5)
        colorful = (saturation >= 55) & (value >= 48)
        bins[colorful] = 6 + ((hue[colorful] + 16) // 32) % 8
        frequencies = np.bincount(bins, minlength=14) / len(bins)
        features.append(np.sqrt(frequencies))
    return np.concatenate(features) / 2


def extract(path, detector, reference=None):
    length = ["-t", str(reference[1])] if reference else ["-t", "40"]
    skip = [] if reference else ["-skip_frame", "nokey"]
    rate = 3 if reference else .25
    command = ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", *skip, "-i", str(path), "-an",
               *length, "-filter_threads", "1", "-vf",
               f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
               f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2,fps={rate}",
               "-frames:v", "18" if reference else "10", "-threads", "1", "-pix_fmt", "rgb24",
               "-f", "rawvideo", "pipe:1"]
    clip = subprocess.run(command, capture_output=True, timeout=25, creationflags=CREATE_NO_WINDOW)
    if not clip.stdout:
        raise RuntimeError("无法读取事件录像")
    size = WIDTH * HEIGHT * 3
    for frame, offset in enumerate(range(0, len(clip.stdout) - size + 1, size)):
        at = frame / rate
        if reference and at < reference[0]:
            continue
        scene = Image.frombytes("RGB", (WIDTH, HEIGHT), clip.stdout[offset:offset+size])
        boxes = sorted(detector.boxes(scene), key=lambda b: (b[2]-b[0])*(b[3]-b[1]), reverse=True)
        for box in boxes:
            x0, y0, x1, y1 = map(round, box)
            if x1-x0 < 14 or y1-y0 < 42:
                continue
            if reference and not reference[2] <= (x0+x1)/2/WIDTH <= reference[3]:
                continue
            bounds = (x0, y0, x1, y1)
            yield describe(scene.crop(bounds)), scene, bounds, at
            if reference:
                break


def preview(scene, bounds):
    result = scene.copy()
    crop = scene.crop(bounds)
    ImageDraw.Draw(result).rectangle(bounds, outline="#ffe16a", width=3)
    result.thumbnail((480, 270))
    crop_scale = min(145 / crop.width, 270 / crop.height)
    crop = crop.resize((round(crop.width*crop_scale), round(crop.height*crop_scale)), Image.Resampling.LANCZOS)
    combined = Image.new("RGB", (630, 270), "#172131")
    combined.paste(result, (0, 0))
    combined.paste(crop, (485+(145-crop.width)//2, (270-crop.height)//2))
    out = io.BytesIO()
    combined.save(out, "JPEG", quality=86)
    return out.getvalue()


class FamiliarReview:
    def __init__(self, data, recordings, make_detector):
        self.path = data / "familiar-review.sqlite"
        self.recordings = recordings
        self.make_detector = make_detector
        self.lock = threading.Lock()
        self.running = False
        self.progress = ""
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS clips (
                name TEXT PRIMARY KEY, vector TEXT, image BLOB, at REAL,
                candidate INTEGER DEFAULT 0, feedback TEXT DEFAULT 'pending',
                anchor INTEGER DEFAULT 0, prediction TEXT)""")
            if "prediction" not in {row[1] for row in db.execute("PRAGMA table_info(clips)")}:
                db.execute("ALTER TABLE clips ADD COLUMN prediction TEXT")
                db.execute("UPDATE clips SET prediction='f' WHERE candidate")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def rows(self):
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT name, at, candidate, feedback, anchor, prediction, image IS NOT NULL AS has_image "
                "FROM clips ORDER BY name DESC")]

    def image(self, name):
        with closing(self.connect()) as db:
            row = db.execute("SELECT image FROM clips WHERE name=?", (name,)).fetchone()
            return row[0] if row else None

    def feedback(self, name, label):
        if not isinstance(name, str) or not EVENT_NAME.fullmatch(name) or not isinstance(label, str) or label not in LABELS:
            raise ValueError("核验信息无效")
        with closing(self.connect()) as db, db:
            count = db.execute("UPDATE clips SET feedback=? WHERE name=? AND NOT anchor AND prediction IS NOT NULL",
                               (label, name)).rowcount
            if not count:
                raise ValueError("该候选已不存在或是固定对照样本")

    def examples(self, exclude=None):
        groups = {"yes": [], "m": [], "no": []}
        with closing(self.connect()) as db:
            for row in db.execute("SELECT name,vector,feedback FROM clips WHERE vector IS NOT NULL "
                                  "AND feedback IN ('yes','m','no') AND name IS NOT ?", (exclude,)):
                channel = EVENT_NAME.fullmatch(row["name"])[2]
                groups[row["feedback"]].append((channel, np.asarray(json.loads(row["vector"]))))
        return groups

    @staticmethod
    def rank(vector, channel, groups):
        positive = groups["yes"]
        same_channel = [item for ch, item in positive if ch == channel]
        if len(same_channel) < 2:
            return -1.0, False
        similarities = np.sort(np.asarray(same_channel) @ vector)
        score = float(np.mean(similarities[-2:]))
        negatives = [item for ch, item in groups["no"] if ch == channel]
        margin = score - max((float(item @ vector) for item in negatives), default=0.0)
        return score + .4 * margin, score >= .82 and margin >= .035

    @classmethod
    def predict(cls, vector, channel, groups):
        f_score, f_match = cls.rank(vector, channel, {"yes": groups["yes"], "no": groups["no"] + groups["m"]})
        m_examples = [example for example in groups["m"] if example[0] == channel]
        m_score, m_match = (-1.0, False)
        if len(m_examples) >= 3:
            m_score, m_match = cls.rank(vector, channel, {"yes": m_examples, "no": groups["no"] + groups["yes"]})
        if f_match != m_match:
            return (f_score, "f") if f_match else (m_score, "m")
        return max(f_score, m_score), "unknown"

    def save(self, name, vector=None, image=None, at=None, candidate=False, feedback="pending", anchor=False,
             prediction=None, recheck=False):
        with closing(self.connect()) as db, db:
            db.execute("""INSERT INTO clips(name,vector,image,at,candidate,feedback,anchor,prediction)
                          VALUES (?,?,?,?,?,?,?,?)
                          ON CONFLICT(name) DO UPDATE SET
                            vector=CASE WHEN clips.feedback='pending' THEN excluded.vector ELSE clips.vector END,
                            image=CASE WHEN clips.feedback='pending' THEN excluded.image ELSE clips.image END,
                            at=CASE WHEN clips.feedback='pending' THEN excluded.at ELSE clips.at END,
                            candidate=excluded.candidate,prediction=excluded.prediction
                          WHERE NOT clips.anchor AND (clips.prediction IS NULL OR ?)""",
                       (name, json.dumps(vector.tolist()) if vector is not None else None,
                        image, at, int(candidate), feedback, int(anchor),
                        prediction or ("f" if candidate else None), recheck))

    def state(self):
        with self.lock:
            return {"running": self.running, "message": self.progress}

    def start(self, name=None, recheck=False):
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.progress = "正在准备筛查"
            threading.Thread(target=self.scan, args=(name, recheck), daemon=True, name="familiar-review").start()
            return True

    def scan(self, name=None, recheck=False):
        message = "筛查未完成，请检查录像及人体检测模型"
        try:
            with closing(self.connect()) as db:
                visited = {row[0] for row in db.execute(
                    "SELECT name FROM clips WHERE anchor OR (prediction IS NOT NULL AND NOT ?)", (recheck,))}
            inputs = [path for path in self.recordings.glob("*-event.ts")
                      if EVENT_NAME.fullmatch(path.name) and not path.is_symlink() and path.name not in visited
                      and (name is None or path.name == name)]
            batch = sorted(inputs, reverse=True)[:40]
            failures = added = 0
            if batch:
                detector = self.make_detector()
            for index, path in enumerate(batch, 1):
                with self.lock:
                    self.progress = f"已检查 {index-1}/{len(batch)} 段"
                groups = self.examples(exclude=path.name)
                channel = EVENT_NAME.fullmatch(path.name)[2]
                best = None
                try:
                    for vector, scene, bounds, at in extract(path, detector):
                        rank, prediction = self.predict(vector, channel, groups)
                        quality = (prediction != "unknown", rank, (bounds[2]-bounds[0])*(bounds[3]-bounds[1]))
                        if best is None or quality > best[0]:
                            best = (quality, prediction, vector, scene, bounds, at)
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    failures += 1
                    continue
                if best:
                    _, prediction, vector, scene, bounds, at = best
                    self.save(path.name, vector, preview(scene, bounds), at, prediction != "unknown",
                              prediction=prediction, recheck=recheck)
                    added += prediction != "unknown"
                else:
                    self.save(path.name, prediction="unknown", recheck=recheck)
            remaining = len(inputs) - len(batch) + failures
            message = f"本轮检查 {len(batch)-failures} 段，新增 {added} 个候选"
            if remaining:
                message += f" · {remaining} 段尚未完成，可再次筛查"
        finally:
            with self.lock:
                self.running = False
                self.progress = message
