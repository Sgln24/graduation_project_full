"""Run slide detection + YOLO + OCR on a video and report what comes out.

Run from the project root (the folder that contains main.py):

    python tools/evaluate_pipeline.py --video my_lecture.mp4
    python tools/evaluate_pipeline.py --video my_lecture.mp4 --truth ground_truth.json --detail balanced

--truth is optional. It is a JSON file like:
    {"slides": [{"start": 0}, {"start": 12, "expected_text": "optional words on this slide"}, ...]}
With it you get precision/recall for the slide times (and word recall for slides that have expected_text).
Without it you still get the slide images, YOLO boxes and OCR text in the output folder, to review by eye.
"""
import argparse, json, os, re, shutil, sys, unicodedata, warnings
warnings.filterwarnings("ignore")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT); os.chdir(ROOT)

import cv2
from project_paths import SCENES_DIR, THUMBNAILS_DIR, FULLSIZE_IMAGES_DIR
from processors.scene_processor import SceneProcessor
from processors.ocr_processor import OCRProcessor, tesseract_languages


def norm(text):
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).replace("؟", " ").replace("?", " ")
    return re.findall(r"[\w؀-ۿ\.]+", text.lower())


def word_recall(expected, got):
    wanted = norm(expected)
    found = set(norm(got))
    return sum(word in found for word in wanted) / len(wanted) if wanted else None


def score_times(truth_times, detected, tolerance):
    used, matched = set(), []
    for t in truth_times:
        best = None
        for i, d in enumerate(detected):
            if i not in used and abs(d - t) <= tolerance and (best is None or abs(d - t) < abs(detected[best] - t)):
                best = i
        if best is not None:
            used.add(best); matched.append((t, detected[best]))
    tp = len(matched)
    precision = tp / len(detected) if detected else 0.0
    recall = tp / len(truth_times) if truth_times else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    missed = [t for t in truth_times if t not in [m[0] for m in matched]]
    extra = [round(d, 1) for i, d in enumerate(detected) if i not in used]
    return precision, recall, f1, missed, extra


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", required=True)
    ap.add_argument("--truth")
    ap.add_argument("--detail", default="fewer", choices=["fewer", "balanced", "more"])
    ap.add_argument("--frame", default="end", choices=["start", "end"], help="which frame of each slide to read")
    ap.add_argument("--tol", type=float, default=2.5, help="seconds of tolerance when matching slide times")
    ap.add_argument("--out", default="pipeline_report")
    args = ap.parse_args()

    video_id = os.path.splitext(os.path.basename(args.video))[0]
    for d in (SCENES_DIR, THUMBNAILS_DIR, FULLSIZE_IMAGES_DIR):
        d.mkdir(parents=True, exist_ok=True)
    os.makedirs(args.out, exist_ok=True)
    work_video = args.video
    # the toolkit names its files after the video file, so detection runs on the file as given
    options = {"adaptive_detail": args.detail, "content_threshold": 27, "minimum_slide_duration": 10,
               "minimum_slide_duration_percent": None, "maximum_slides_per_hour": 0, "merge_similar_slides": True,
               "preserve_slide_replacements": True, "include_chapter_boundaries": False, "screenshot_height": 720,
               "representative_frame": args.frame}
    print(f"Tesseract languages: {tesseract_languages()}")
    print(f"Detecting slides ({args.detail}, frame={args.frame}) ...")
    scenes = SceneProcessor().detect_scenes(work_video, "adaptive", options)
    times = [round(s["time_seconds"], 1) for s in scenes]
    print(f"Detected {len(scenes)} slides at: {times}")

    truth = json.load(open(args.truth, encoding="utf-8")) if args.truth else None
    if truth:
        p, r, f1, missed, extra = score_times([s["start"] for s in truth["slides"]], [s["time_seconds"] for s in scenes], args.tol)
        print(f"Slide times vs truth (±{args.tol}s): precision={p:.2f} recall={r:.2f} F1={f1:.2f}")
        print(f"  missed slides: {missed}\n  extra detections: {extra}")

    print("Running YOLO + OCR ...")
    ocr = OCRProcessor()
    report, recalls = [], []
    for i, scene in enumerate(scenes):
        path = str(FULLSIZE_IMAGES_DIR / video_id / f"{i}.jpg")
        result = ocr.process_image_with_yolo(path, scene.get("ignore_regions"))
        detections = result.get("detections", [])
        texts = []
        image = cv2.imread(path)
        for det in detections:
            x1, y1, x2, y2 = map(int, det["bbox"])
            read = det.get("needs_ocr")
            if read:
                det["ocr_text"] = ocr.perform_tesseract_ocr(path, det["bbox"]).get("text", "")
                texts.append(det["ocr_text"])
            cv2.rectangle(image, (x1, y1), (x2, y2), (0, 0, 255) if read else (0, 160, 0), 2)
            cv2.putText(image, f'{det["class"]} {det["confidence"]}', (x1, max(12, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 1)
        cv2.imwrite(os.path.join(args.out, f"slide_{i:02d}_boxes.jpg"), image)
        joined = " ".join(texts)
        entry = {"slide": i, "start_seconds": scene["time_seconds"], "image_time_seconds": scene.get("image_time_seconds"),
                 "yolo_boxes": len(detections), "text_boxes_read": len(texts), "ocr_text": joined}
        expected = truth["slides"][i].get("expected_text") if truth and i < len(truth["slides"]) else None
        if expected:
            entry["word_recall"] = round(word_recall(expected, joined), 2); recalls.append(entry["word_recall"])
        report.append(entry)
        print(f"  slide {i:>2} @ {scene['time_seconds']:>7.1f}s  boxes={len(detections):>2} read={len(texts):>2}"
              + (f"  recall={entry['word_recall']}" if "word_recall" in entry else "") + f"  | {joined[:70]}")
    if recalls:
        print(f"Average word recall over {len(recalls)} labelled slides: {sum(recalls)/len(recalls):.2f}")
    json.dump(report, open(os.path.join(args.out, "report.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"Saved report.json and annotated slide images in ./{args.out}/")


if __name__ == "__main__":
    main()
