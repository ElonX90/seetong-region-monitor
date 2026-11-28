"""Separate people within a recorded event and select representative frames."""

import base64
import io
import subprocess
import threading
from collections import OrderedDict
from dataclasses import dataclass
from math import hypot
from pathlib import Path

import numpy as np
from PIL import Image

from seetong_recording import CREATE_NO_WINDOW, recording_duration

WIDTH, HEIGHT = 640, 360
SAMPLE_RATE = 5
MAX_SAMPLES = 900
COLORS = ("黑色", "深灰", "灰色", "浅灰或白色", "红色", "橙或棕色", "黄色",
          "绿色", "青色", "蓝色", "紫色", "粉色")


def clothing(crop):
    """Summarize colors from the interior of the upper and lower body."""
    hsv = np.asarray(crop.resize((24, 48)).convert("HSV"))
    result = []
    for section in (hsv[10:25, 6:18], hsv[26:42, 6:18]):
        hue, saturation, value = section.reshape(-1, 3).T.astype(int)
        bins = np.minimum(value // 64, 3)
        colorful = (saturation >= 55) & (value >= 55)
        bins[colorful] = 4 + ((hue[colorful] + 16) // 32) % 8
        histogram = np.bincount(bins, minlength=len(COLORS))
        result.append(histogram / histogram.sum())
    return np.asarray(result)


@dataclass
class Moment:
    time: float
    crop: Image.Image
    quality: int

    def as_json(self):
        image = self.crop.copy()
        image.thumbnail((160, 200))
        output = io.BytesIO()
        image.save(output, "JPEG", quality=82)
        return {"time": round(self.time, 2),
                "jpeg": base64.b64encode(output.getvalue()).decode("ascii")}


class Track:
    def __init__(self, box, histogram, moment):
        self.box = box
        self.histogram = histogram
        self.first = self.best = self.last = moment
        self.observations = 1
        self.velocity = np.zeros(2)

    def update(self, box, histogram, moment):
        movement = center(box) - center(self.box)
        self.velocity = self.velocity * .4 + movement / (moment.time - self.last.time) * .6
        self.box = box
        self.histogram = self.histogram * .7 + histogram * .3
        self.last = moment
        self.observations += 1
        if moment.quality > self.best.quality:
            self.best = moment

    def as_json(self, number):
        features = []
        for label, histogram in zip(("上身", "下身"), self.histogram):
            dominant = int(histogram.argmax())
            if self.best.quality >= 750 and histogram[dominant] >= .4:
                features.append(f"{label}偏{COLORS[dominant]}")
        moments = sorted({moment.time: moment for moment in (self.first, self.best, self.last)}.values(),
                         key=lambda moment: moment.time)
        return {"number": number, "observations": self.observations, "features": features,
                "moments": [moment.as_json() for moment in moments]}


def center(box):
    return (box[:2] + box[2:]) / 2


def match_cost(track, box, histogram, seconds):
    offset = center(box) - center(track.box)
    height = max(box[3] - box[1], track.box[3] - track.box[1])
    distance = hypot(*offset - track.velocity * min(seconds, .45)) / max(20, height)
    if hypot(*offset) > 1.6 * max(20, height):
        return None
    appearance = float(np.abs(track.histogram - histogram).sum() / 4)
    if distance > 1.1 or (appearance > .7 and distance > .25):
        return None
    return distance + .65 * appearance


class Tracker:
    def __init__(self, interval):
        self.max_gap = min(3, max(1.5, 1.6 * interval))
        self.active = []
        self.complete = []
        self.omitted = False

    def add(self, image, boxes, timestamp):
        still_active = []
        for track in self.active:
            if timestamp - track.last.time > self.max_gap:
                self.finish(track)
            else:
                still_active.append(track)
        self.active = still_active
        detections = []
        for box in boxes:
            x0, y0, x1, y1 = map(round, box)
            if x1 - x0 < 8 or y1 - y0 < 16:
                continue
            crop = image.crop((x0, y0, x1, y1))
            quality = crop.width * crop.height
            crop.thumbnail((160, 200))
            detections.append((np.array([x0, y0, x1, y1]), clothing(crop), Moment(timestamp, crop, quality)))
        candidates = []
        for track_index, track in enumerate(self.active):
            for detection_index, (box, histogram, _) in enumerate(detections):
                cost = match_cost(track, box, histogram, timestamp - track.last.time)
                if cost is not None:
                    candidates.append((cost, track_index, detection_index))
        matched_tracks, matched_detections = set(), set()
        for _, track_index, detection_index in sorted(candidates):
            if track_index not in matched_tracks and detection_index not in matched_detections:
                self.active[track_index].update(*detections[detection_index])
                matched_tracks.add(track_index)
                matched_detections.add(detection_index)
        for index, detection in enumerate(detections):
            if index not in matched_detections:
                self.active.append(Track(*detection))

    def finish(self, track):
        if track.observations < 2:
            return
        if len(self.complete) >= 50:
            self.omitted = True
            return
        self.complete.append(track)

    def report(self):
        for track in self.active:
            self.finish(track)
        tracks = sorted(self.complete, key=lambda track: (track.first.time, track.first.quality))
        return [track.as_json(index) for index, track in enumerate(tracks, 1)]


def analyze(path, detector):
    duration = recording_duration(path)
    fps = min(SAMPLE_RATE, (MAX_SAMPLES - 1) / duration) if duration else SAMPLE_RATE
    tracker = Tracker(1 / fps)
    frames = 0
    size = WIDTH * HEIGHT * 3
    command = ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-i", str(path),
               "-map", "0:v:0", "-an", "-filter_threads", "1",
               "-vf", f"fps={fps}:start_time=0,scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
               f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2",
               "-frames:v", str(MAX_SAMPLES), "-threads", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW) as process:
        timeout = threading.Event()

        def stop():
            if process.poll() is None:
                timeout.set()
                process.kill()

        timer = threading.Timer(180, stop)
        timer.start()
        try:
            while len(data := process.stdout.read(size)) == size:
                image = Image.frombytes("RGB", (WIDTH, HEIGHT), data)
                tracker.add(image, detector.boxes(image), frames / fps)
                frames += 1
            code = process.wait()
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()
        if not frames:
            raise RuntimeError("录像解码超时" if timeout.is_set() else "无法解码这段录像")
    people = tracker.report()
    return {"state": "done", "people": people, "samples": frames,
            "partial": bool(code or timeout.is_set() or frames == MAX_SAMPLES or tracker.omitted)}


class EventPeople:
    """Run one analysis at a time and bound the number of cached results."""

    def __init__(self, make_detector):
        self.make_detector = make_detector
        self.lock = threading.Lock()
        self.results = OrderedDict()
        self.active = None

    @staticmethod
    def key(path):
        info = path.stat()
        return path.name, info.st_size, info.st_mtime_ns

    def result(self, path: Path):
        key = self.key(path)
        with self.lock:
            return self.results.get(key, {"state": "running" if self.active == key else "idle"})

    def start(self, path: Path):
        key = self.key(path)
        with self.lock:
            current = self.results.get(key)
            if current and current["state"] == "done":
                return current
            if self.active is not None:
                return {"state": "running" if self.active == key else "busy"}
            self.results.pop(key, None)
            self.active = key
            threading.Thread(target=self.run, args=(path, key), name="seetong-event-people", daemon=True).start()
            return {"state": "running"}

    def run(self, path, key):
        result = {"state": "error", "message": "分析失败，请确认录像、FFmpeg 和人体检测模型可用"}
        try:
            result = analyze(path, self.make_detector())
        except RuntimeError as error:
            if type(error) is RuntimeError:
                result = {"state": "error", "message": str(error)}
        except Exception:
            pass
        finally:
            with self.lock:
                self.results[key] = result
                if len(self.results) > 4:
                    self.results.popitem(last=False)
                self.active = None
