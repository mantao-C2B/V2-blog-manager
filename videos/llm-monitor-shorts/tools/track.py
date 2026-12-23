"""Camera-shot and face tracking for a horizontal source, to centre each 9:16 crop on the speaker.

  python3 tools/track.py ../_sources/<sujet>/raw.mp4 tools/track.json

Decodes the video at 640x360 (every frame) through ffmpeg, finds hard cuts from frame differences and runs the
YuNet face detector (tools/models/face_detection_yunet_2023mar.onnx, MIT licence) 6 times a second. Writes:
  shots: [{start, end, cx, cy, fh, n}]  face centre (0-1 of the frame width/height) and face height, medians per shot
  faces: [[t, cx, cy, fh, score], ...]   raw detections (largest face per sampled frame)
"""

import json
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np

src, out = sys.argv[1], sys.argv[2]
W, H = 640, 360
MODEL = str(Path(__file__).parent / "models" / "face_detection_yunet_2023mar.onnx")

probe = json.loads(subprocess.check_output(
    ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate,nb_frames",
     "-of", "json", src]))["streams"][0]
num, den = map(int, probe["r_frame_rate"].split("/"))
fps = num / den
step = max(1, round(fps / 6))

det = cv2.FaceDetectorYN.create(MODEL, "", (W, H), 0.7)
proc = subprocess.Popen(["ffmpeg", "-v", "error", "-i", src, "-vf", f"scale={W}:{H}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                        stdout=subprocess.PIPE)
diffs, faces = [], []
prev = None
i = 0
while True:
    buf = proc.stdout.read(W * H * 3)
    if len(buf) < W * H * 3:
        break
    frame = np.frombuffer(buf, np.uint8).reshape(H, W, 3)
    small = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (160, 90), interpolation=cv2.INTER_AREA).astype(np.float32)
    diffs.append(0.0 if prev is None else float(np.mean(np.abs(small - prev))))
    prev = small
    if i % step == 0:
        _, found = det.detect(frame)
        if found is not None and len(found):
            f = max(found, key=lambda r: r[2] * r[3])
            x, y, w, h, score = f[0], f[1], f[2], f[3], f[-1]
            faces.append([round(i / fps, 3), round(float(x + w / 2) / W, 4), round(float(y + h / 2) / H, 4), round(float(h) / H, 4), round(float(score), 3)])
    i += 1
proc.wait()
n = i
d = np.array(diffs)

# Hard cut: a difference well above both the absolute floor and the local level around it.
cuts = []
for k in range(1, n):
    lo, hi = max(1, k - 15), min(n, k + 16)
    local = np.median(np.concatenate([d[lo:k], d[k + 1:hi]])) if hi - lo > 1 else 0
    if d[k] > 12 and d[k] > 4 * local + 4:
        if not cuts or k - cuts[-1] > 6:
            cuts.append(k)
bounds = [0] + cuts + [n]
shots = []
for a, b in zip(bounds[:-1], bounds[1:]):
    t0, t1 = a / fps, b / fps
    fs = [f for f in faces if t0 <= f[0] < t1]
    shot = {"start": round(t0, 3), "end": round(t1, 3), "n": len(fs)}
    if fs:
        arr = np.array(fs)
        shot.update(cx=round(float(np.median(arr[:, 1])), 4), cy=round(float(np.median(arr[:, 2])), 4),
                    fh=round(float(np.median(arr[:, 3])), 4),
                    cx_min=round(float(arr[:, 1].min()), 4), cx_max=round(float(arr[:, 1].max()), 4))
    shots.append(shot)

json.dump({"fps": fps, "frames": n, "shots": shots, "faces": faces, "diffs": [round(v, 2) for v in diffs]}, open(out, "w"))
for s in shots:
    print(f"{s['start']:7.2f}-{s['end']:7.2f}  n={s['n']:3d}  cx={s.get('cx', '-')}  cy={s.get('cy', '-')}  fh={s.get('fh', '-')}"
          f"  range={s.get('cx_min', '-')}..{s.get('cx_max', '-')}")
