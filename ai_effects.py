"""
StreamHub AI Effects Engine
----------------------------
Real, working video processing using OpenCV + MediaPipe Selfie Segmentation,
matching the architecture described in the project spec:
  - AI Background Removal: MediaPipe Selfie Segmentation
  - AI Video Effects: OpenCV + MediaPipe
  - Video Processing: FFmpeg (used for audio muxing + thumbnail extraction)

This module is intentionally dependency-light (cv2, mediapipe, numpy only)
so it runs the same way in development and production.
"""
import os
import json
import subprocess
import numpy as np
import cv2

try:
    import mediapipe as mp
    _mp_selfie = mp.solutions.selfie_segmentation
except Exception:  # pragma: no cover - mediapipe should be installed
    mp = None
    _mp_selfie = None

BACKGROUND_PRESETS = {
    "office": (235, 224, 199),
    "classroom": (222, 210, 180),
    "studio": (40, 40, 40),
    "nature": (60, 150, 80),
    "beach": (235, 206, 135),
    "gaming-room": (90, 40, 120),
    "library": (90, 70, 45),
}


def _get_segmenter():
    if _mp_selfie is None:
        return None
    return _mp_selfie.SelfieSegmentation(model_selection=1)


def _apply_background_blur(frame, segmenter, strength=25):
    results = segmenter.process(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    mask = results.segmentation_mask
    condition = np.stack((mask,) * 3, axis=-1) > 0.5
    blurred = cv2.GaussianBlur(frame, (strength | 1, strength | 1), 0)
    return np.where(condition, frame, blurred)


def _apply_background_replace(frame, segmenter, preset):
    results = segmenter.process(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    mask = results.segmentation_mask
    condition = np.stack((mask,) * 3, axis=-1) > 0.5
    color = BACKGROUND_PRESETS.get(preset, (30, 30, 30))
    bg = np.full(frame.shape, color[::-1], dtype=np.uint8)  # BGR
    return np.where(condition, frame, bg)


def _apply_cinematic(frame):
    frame = cv2.convertScaleAbs(frame, alpha=1.05, beta=-10)
    rows, cols = frame.shape[:2]
    kernel_x = cv2.getGaussianKernel(cols, cols / 2.2)
    kernel_y = cv2.getGaussianKernel(rows, rows / 2.2)
    kernel = kernel_y * kernel_x.T
    mask = 255 * kernel / np.linalg.norm(kernel)
    mask = np.clip(mask * 2.2, 0.55, 1.0)
    vignette = np.copy(frame).astype(np.float64)
    for i in range(3):
        vignette[:, :, i] *= mask
    return np.clip(vignette, 0, 255).astype(np.uint8)


def _apply_cartoon(frame):
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    gray = cv2.medianBlur(gray, 5)
    edges = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                   cv2.THRESH_BINARY, 9, 9)
    color = cv2.bilateralFilter(frame, 9, 250, 250)
    return cv2.bitwise_and(color, color, mask=edges)


def _apply_anime(frame):
    color = cv2.bilateralFilter(frame, 9, 200, 200)
    color = cv2.convertScaleAbs(color, alpha=1.25, beta=10)
    hsv = cv2.cvtColor(color, cv2.COLOR_BGR2HSV).astype(np.float32)
    hsv[:, :, 1] *= 1.35
    hsv[:, :, 1] = np.clip(hsv[:, :, 1], 0, 255)
    return cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)


def _apply_vintage(frame):
    sepia_kernel = np.array([[0.272, 0.534, 0.131],
                              [0.349, 0.686, 0.168],
                              [0.393, 0.769, 0.189]])
    sepia = cv2.transform(frame, sepia_kernel)
    sepia = np.clip(sepia, 0, 255).astype(np.uint8)
    noise = np.random.randint(0, 20, sepia.shape, dtype=np.uint8)
    return cv2.subtract(sepia, noise)


def _apply_bw(frame):
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


def _apply_hdr(frame):
    return cv2.detailEnhance(frame, sigma_s=12, sigma_r=0.15)


def _apply_low_light(frame):
    lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    l2 = clahe.apply(l)
    lab = cv2.merge((l2, a, b))
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)


def _apply_beauty(frame):
    smooth = cv2.bilateralFilter(frame, 15, 40, 40)
    return cv2.addWeighted(smooth, 0.75, frame, 0.25, 0)


def _apply_denoise(frame):
    return cv2.fastNlMeansDenoisingColored(frame, None, 5, 5, 7, 15)


def _apply_upscale(frame):
    h, w = frame.shape[:2]
    return cv2.resize(frame, (int(w * 1.5), int(h * 1.5)), interpolation=cv2.INTER_CUBIC)


# Effect keys map to processing functions. Ones requiring segmentation
# are handled separately since they need the shared segmenter instance.
SIMPLE_EFFECTS = {
    "cinematic-filter": _apply_cinematic,
    "cartoon-filter": _apply_cartoon,
    "anime-filter": _apply_anime,
    "vintage-filter": _apply_vintage,
    "black-white": _apply_bw,
    "hdr-enhancement": _apply_hdr,
    "low-light-enhancement": _apply_low_light,
    "beauty-filter": _apply_beauty,
    "noise-removal": _apply_denoise,
    "ai-upscaling": _apply_upscale,
}

BACKGROUND_BLUR_KEY = "background-blur"
BACKGROUND_REPLACE_PREFIX = "bg-"  # e.g. "bg-office", "bg-nature"


def process_video(input_path, output_path, effects, max_frames=None, progress_cb=None):
    """
    Applies the requested list of AI effects to the video at input_path,
    frame by frame, and muxes the original audio back in via ffmpeg.
    `effects` is a list of effect keys, e.g. ["background-blur", "hdr-enhancement"].
    """
    cap = cv2.VideoCapture(input_path)
    if not cap.isOpened():
        raise RuntimeError(f"Could not open video: {input_path}")

    fps = cap.get(cv2.CAP_PROP_FPS) or 24
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1

    needs_segmentation = any(
        e == BACKGROUND_BLUR_KEY or e.startswith(BACKGROUND_REPLACE_PREFIX)
        for e in effects
    )
    segmenter = _get_segmenter() if needs_segmentation else None

    upscaling = "ai-upscaling" in effects
    out_w, out_h = (int(width * 1.5), int(height * 1.5)) if upscaling else (width, height)

    silent_path = output_path + ".silent.mp4"
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(silent_path, fourcc, fps, (out_w, out_h))

    frame_idx = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if max_frames and frame_idx >= max_frames:
            break

        for effect in effects:
            if effect == BACKGROUND_BLUR_KEY and segmenter is not None:
                frame = _apply_background_blur(frame, segmenter)
            elif effect.startswith(BACKGROUND_REPLACE_PREFIX) and segmenter is not None:
                preset = effect[len(BACKGROUND_REPLACE_PREFIX):]
                frame = _apply_background_replace(frame, segmenter, preset)
            elif effect in SIMPLE_EFFECTS and effect != "ai-upscaling":
                frame = SIMPLE_EFFECTS[effect](frame)

        if upscaling:
            frame = cv2.resize(frame, (out_w, out_h), interpolation=cv2.INTER_CUBIC)

        writer.write(frame)
        frame_idx += 1
        if progress_cb:
            progress_cb(min(99, int(frame_idx / max(total, 1) * 100)))

    cap.release()
    writer.release()
    if segmenter is not None:
        segmenter.close()

    _mux_audio(input_path, silent_path, output_path)
    if os.path.exists(silent_path):
        os.remove(silent_path)
    if progress_cb:
        progress_cb(100)
    return output_path


def _mux_audio(original_path, silent_video_path, output_path):
    """Re-attaches the original audio track to the processed (silent) video via ffmpeg."""
    try:
        cmd = [
            "ffmpeg", "-y", "-i", silent_video_path, "-i", original_path,
            "-c:v", "copy", "-c:a", "aac", "-map", "0:v:0", "-map", "1:a:0?",
            "-shortest", output_path,
        ]
        subprocess.run(cmd, check=True, capture_output=True)
    except Exception:
        # Fall back to silent output if audio muxing fails (e.g. no audio track)
        if os.path.exists(silent_video_path):
            os.replace(silent_video_path, output_path)


def extract_thumbnail(video_path, thumb_path, at_seconds=1.0):
    """Grabs a frame via ffmpeg to use as an auto thumbnail."""
    try:
        cmd = [
            "ffmpeg", "-y", "-ss", str(at_seconds), "-i", video_path,
            "-frames:v", "1", "-q:v", "2", thumb_path,
        ]
        subprocess.run(cmd, check=True, capture_output=True)
        return os.path.exists(thumb_path)
    except Exception:
        cap = cv2.VideoCapture(video_path)
        ok, frame = cap.read()
        cap.release()
        if ok:
            cv2.imwrite(thumb_path, frame)
            return True
        return False


def get_video_duration(video_path):
    try:
        cmd = [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrapers=1:nokey=1", video_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        return float(result.stdout.strip())
    except Exception:
        cap = cv2.VideoCapture(video_path)
        fps = cap.get(cv2.CAP_PROP_FPS) or 24
        frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        cap.release()
        return frames / fps if fps else 0


def generate_ai_title(category, tags, filename):
    """Lightweight heuristic 'AI' title generator (no external API key required).
    Swap this out for a real LLM call (Anthropic/OpenAI) in production —
    see README for the drop-in hook."""
    base = os.path.splitext(filename)[0].replace("_", " ").replace("-", " ").strip()
    base = base.title() if base else "My New Video"
    templates = {
        "Gaming": f"{base} — Insane Gameplay Highlights",
        "Education": f"{base}: A Complete Beginner's Guide",
        "Music": f"{base} (Official Video)",
        "Movies": f"{base} — Scene Breakdown",
        "Sports": f"{base} — Top Plays & Highlights",
        "Technology": f"{base} — Full Review & First Look",
        "AI": f"{base}: What You Need to Know About AI",
    }
    return templates.get(category, f"{base} | Watch Now")


def generate_ai_description(category, tags, title):
    tag_str = ", ".join(t.strip() for t in tags.split(",") if t.strip())
    lines = [
        f"{title}",
        "",
        f"Category: {category}" if category else "",
        f"Tags: {tag_str}" if tag_str else "",
        "",
        "Uploaded with StreamHub — enhanced with AI-powered video effects.",
    ]
    return "\n".join(l for l in lines if l is not None)


def generate_ai_hashtags(category, tags, title):
    words = set()
    for source in [category, tags, title]:
        for w in (source or "").replace(",", " ").split():
            w = "".join(c for c in w if c.isalnum())
            if len(w) > 2:
                words.add(w.lower())
    return ["#" + w for w in list(words)[:6]] or ["#streamhub"]
