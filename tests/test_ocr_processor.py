import asyncio
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from queue import Queue
from unittest import mock

from processors import ocr_processor
from processors.ocr_processor import OCRProcessor


def make_processor(events):
    processor = OCRProcessor.__new__(OCRProcessor)
    processor.ocr_preference = "tesseract"
    processor.ocr_queue = Queue()
    processor.video_ocr_tasks = {}
    processor.video_surya_tasks = {}
    processor.ocr_tasks_total = 0
    processor.ocr_tasks_completed = 0
    processor.cancelled_videos = set()
    processor.ocr_status = {}
    processor.active_ocr_batches = {}
    processor.task_lock = threading.Lock()

    async def record(video_id, data):
        events.append(data)

    processor.send_sse_update = record
    return processor


def write_scene_file(directory, detection_count):
    scene = {
        "yolo_detections": {
            "success": True,
            "detections": [
                {"needs_ocr": True, "bbox": [0, 0, 10, 10], "ocr_class": "text"}
                for _ in range(detection_count)
            ],
        }
    }
    path = os.path.join(directory, "video.json")
    with open(path, "w") as file:
        json.dump([scene, json.loads(json.dumps(scene))], file)
    return path


class ConfigureTesseractTests(unittest.TestCase):
    def test_finds_conda_binary_when_env_is_not_activated(self):
        prefix = os.path.abspath(os.path.join("C:\\", "envs", "lecture"))
        conda_binary = os.path.join(prefix, "Library", "bin", "tesseract.exe")
        tessdata = os.path.join(prefix, "share", "tessdata")
        with mock.patch.object(ocr_processor.sys, "prefix", prefix), \
                mock.patch.object(ocr_processor.shutil, "which", return_value=None), \
                mock.patch.dict(os.environ, {"TESSERACT_CMD": "", "TESSDATA_PREFIX": ""}), \
                mock.patch.object(ocr_processor.os.path, "isfile", side_effect=lambda p: p == conda_binary), \
                mock.patch.object(ocr_processor.os.path, "isdir", side_effect=lambda p: p == tessdata), \
                mock.patch.object(ocr_processor.pytesseract.pytesseract, "tesseract_cmd", "tesseract"):
            self.assertEqual(ocr_processor.configure_tesseract(), conda_binary)
            self.assertEqual(ocr_processor.pytesseract.pytesseract.tesseract_cmd, conda_binary)
            self.assertEqual(os.environ["TESSDATA_PREFIX"], tessdata)

    def test_returns_none_when_tesseract_is_missing(self):
        with mock.patch.object(ocr_processor.shutil, "which", return_value=None), \
                mock.patch.dict(os.environ, {"TESSERACT_CMD": ""}), \
                mock.patch.object(ocr_processor.os.path, "isfile", return_value=False):
            self.assertIsNone(ocr_processor.configure_tesseract())


class TesseractProgressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.events = []
        self.processor = make_processor(self.events)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def tasks_for(self, scene_path):
        with open(scene_path) as file:
            scenes = json.load(file)
        return {
            index: self.processor.collect_scene_ocr_tasks("video", scene, index)[0]
            for index, scene in enumerate(scenes)
        }

    def test_reads_all_elements_and_reports_each_step(self):
        scene_path = write_scene_file(self.tmp, 3)
        results = iter([{"success": True, "text": f"text {i}"} for i in range(5)] +
                       [{"success": False, "error": "bad crop"}])
        self.processor.perform_tesseract_ocr = lambda image_path, bbox: next(results)

        self.processor.process_tesseract_tasks("video", self.tasks_for(scene_path), scene_path)

        progress = [e for e in self.events if e["event"] == "ocr_progress"]
        self.assertEqual(len(progress), 7)
        self.assertEqual(progress[-1]["data"]["completed"], 6)
        self.assertIn("6 of 6 text elements read", progress[-1]["data"]["message"])
        final = self.events[-1]
        self.assertEqual(final["event"], "ocr_complete")
        self.assertEqual(final["data"]["failed"], 1)
        self.assertIn("1 could not be read", final["data"]["message"])
        status = self.processor.get_ocr_status("video")
        self.assertEqual(status["status"], "complete")
        self.assertNotIn("final_results", status)

        with open(scene_path) as file:
            detections = [d for s in json.load(file) for d in s["yolo_detections"]["detections"]]
        self.assertEqual(sum("ocr_text" in d for d in detections), 5)
        self.assertEqual(sum("ocr_error" in d for d in detections), 1)

    def test_all_failures_report_an_error(self):
        scene_path = write_scene_file(self.tmp, 1)
        self.processor.perform_tesseract_ocr = lambda image_path, bbox: {"success": False, "error": "missing"}

        self.processor.process_tesseract_tasks("video", self.tasks_for(scene_path), scene_path)

        self.assertEqual(self.events[-1]["event"], "ocr_error")
        self.assertIn("missing", self.events[-1]["data"]["message"])

    def test_stop_ends_the_batch(self):
        scene_path = write_scene_file(self.tmp, 4)

        def read_and_stop(image_path, bbox):
            self.processor.cancelled_videos.add("video")
            return {"success": True, "text": "x"}

        self.processor.perform_tesseract_ocr = read_and_stop
        with mock.patch.object(OCRProcessor, "tesseract_worker_count", return_value=1):
            self.processor.process_tesseract_tasks("video", self.tasks_for(scene_path), scene_path)

        self.assertEqual(self.events[-1]["event"], "ocr_cancelled")
        self.assertLess(self.events[-1]["data"]["completed"], 8)
        self.assertEqual(self.processor.get_ocr_status("video")["status"], "stopped")

    def test_start_reports_missing_tesseract(self):
        scene_path = write_scene_file(self.tmp, 1)
        with mock.patch.object(ocr_processor, "SCENES_DIR", Path(self.tmp)), \
                mock.patch.object(ocr_processor, "tesseract_available", return_value=False):
            response = asyncio.run(self.processor.start_ocr("video"))

        body = json.loads(response.body)
        self.assertFalse(body["success"])
        self.assertIn("Tesseract", body["error"])
        self.assertEqual(self.events[-1]["event"], "ocr_error")
        self.assertTrue(os.path.exists(scene_path))


class FakeYoloBox:
    def __init__(self, class_id, bbox, confidence=0.9):
        import numpy as np
        self.xyxy = np.array([bbox], dtype=float)
        self.conf = np.array([confidence])
        self.cls = np.array([class_id])


class FakeYoloResult:
    names = {0: "Title", 1: "Obj-text", 2: "Table", 3: "Image"}
    orig_shape = (720, 1280)

    def __init__(self):
        self.boxes = [
            FakeYoloBox(0, [10, 10, 400, 60]),
            FakeYoloBox(1, [20, 200, 200, 240]),
            FakeYoloBox(2, [10, 190, 800, 600]),
            FakeYoloBox(3, [900, 500, 1200, 700]),
        ]


class YoloTextClassTests(unittest.TestCase):
    def test_text_inside_tables_and_diagrams_is_sent_to_ocr(self):
        processor = OCRProcessor.__new__(OCRProcessor)
        with mock.patch.object(OCRProcessor, "yolo_model", lambda path: [FakeYoloResult()]):
            result = processor.process_image_with_yolo("slide.jpg")

        by_class = {d["class"]: d for d in result["detections"]}
        self.assertTrue(by_class["Obj-text"]["needs_ocr"])
        self.assertEqual(by_class["Obj-text"]["ocr_class"], "obj-text")
        self.assertTrue(by_class["Title"]["needs_ocr"])
        self.assertNotIn("needs_ocr", by_class["Table"])
        self.assertNotIn("needs_ocr", by_class["Image"])


class TesseractPreparationTests(unittest.TestCase):
    def setUp(self):
        ocr_processor._tesseract_languages_cache = None
        self.addCleanup(setattr, ocr_processor, "_tesseract_languages_cache", None)

    def test_small_crops_are_enlarged_with_margin(self):
        from PIL import Image
        image = Image.new("RGB", (400, 200), "white")
        crop = ocr_processor.prepare_ocr_crop(image, [100, 50, 200, 80])
        padding = ocr_processor.TESSERACT_CROP_PADDING
        self.assertEqual(crop.mode, "L")
        self.assertEqual(crop.size, (
            (100 + 2 * padding) * ocr_processor.TESSERACT_UPSCALE,
            (30 + 2 * padding) * ocr_processor.TESSERACT_UPSCALE,
        ))

    def test_crops_stay_inside_the_image_and_enlargement_is_capped(self):
        from PIL import Image
        image = Image.new("RGB", (2000, 100), "white")
        crop = ocr_processor.prepare_ocr_crop(image, [-10, -10, 2010, 110])
        self.assertLessEqual(max(crop.size), ocr_processor.TESSERACT_MAX_SIDE + 1)
        self.assertGreater(crop.size[0], 2000)

    def test_light_text_on_dark_background_is_inverted(self):
        from PIL import Image, ImageDraw
        image = Image.new("RGB", (200, 80), (20, 30, 50))
        ImageDraw.Draw(image).rectangle([20, 20, 120, 50], fill=(240, 240, 240))
        crop = ocr_processor.prepare_ocr_crop(image, [0, 0, 200, 80])
        from PIL import ImageStat
        self.assertGreater(ImageStat.Stat(crop).mean[0], 128)

    def test_arabic_is_used_only_when_installed(self):
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(ocr_processor.pytesseract, "get_languages", return_value=["eng", "osd", "ara"]):
            os.environ.pop("TESSERACT_LANGS", None)
            self.assertEqual(ocr_processor.tesseract_languages(), "eng+ara")
        ocr_processor._tesseract_languages_cache = None
        with mock.patch.object(ocr_processor.pytesseract, "get_languages", return_value=["eng", "osd"]):
            os.environ.pop("TESSERACT_LANGS", None)
            self.assertEqual(ocr_processor.tesseract_languages(), "eng")

    def test_environment_variable_overrides_languages(self):
        with mock.patch.dict(os.environ, {"TESSERACT_LANGS": "eng+fra"}):
            self.assertEqual(ocr_processor.tesseract_languages(), "eng+fra")

    def test_tesseract_receives_language_and_page_mode(self):
        from PIL import Image
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        path = os.path.join(directory, "slide.png")
        Image.new("RGB", (300, 100), "white").save(path)
        processor = OCRProcessor.__new__(OCRProcessor)
        with mock.patch.object(ocr_processor, "tesseract_languages", return_value="eng+ara"), \
                mock.patch.object(ocr_processor.pytesseract, "image_to_string", return_value="hello\n world ") as read:
            result = processor.perform_tesseract_ocr(path, [10, 10, 200, 60])

        self.assertEqual(result, {"success": True, "text": "hello world"})
        self.assertEqual(read.call_args.kwargs["lang"], "eng+ara")
        self.assertEqual(read.call_args.kwargs["config"], "--psm 6")


class DenseTextTests(unittest.TestCase):
    def test_binarize_gives_black_and_white_only(self):
        import numpy as np
        from PIL import Image, ImageDraw
        crop = Image.new("L", (300, 200), 230)
        ImageDraw.Draw(crop).rectangle([40, 60, 260, 120], fill=40)
        out = ocr_processor.binarize_ocr_crop(crop)
        self.assertEqual(set(np.unique(np.array(out))), {0, 255})
        self.assertEqual(out.size, crop.size)

    def test_binarize_leaves_tiny_crops_alone(self):
        from PIL import Image
        crop = Image.new("L", (30, 20), 200)
        self.assertIs(ocr_processor.binarize_ocr_crop(crop), crop)

    def test_words_outside_boxes_are_found_in_reading_order(self):
        from PIL import Image
        data = {
            "text": ["inside", "second", "first", "weak", "x"],
            "conf": ["90", "90", "90", "20", "95"],
            "left": [100, 100, 600, 300, 300], "top": [100, 400, 400, 300, 300],
            "width": [40, 40, 40, 40, 40], "height": [20, 20, 20, 20, 20],
        }
        scaled = {k: ([v * 2 for v in vals] if k in ("left", "top", "width", "height") else vals)
                  for k, vals in data.items()}
        image = Image.new("RGB", (1000, 600), "white")
        with mock.patch.object(ocr_processor, "tesseract_languages", return_value="eng"), \
                mock.patch.object(ocr_processor.pytesseract, "image_to_data", return_value=scaled):
            text, bbox = ocr_processor.find_uncovered_words(image, [[50, 50, 250, 150]])
        self.assertEqual(text, "first second")  # same line band: right-to-left
        self.assertNotIn("inside", text)
        self.assertNotIn("weak", text)
        self.assertEqual(bbox[0], 100)

    def test_uncovered_text_is_added_once_as_its_own_detection(self):
        from PIL import Image
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        path = os.path.join(directory, "0.jpg")
        Image.new("RGB", (400, 200), "white").save(path)
        scenes = [{"yolo_detections": {"detections": [
            {"class": "title", "bbox": [0, 0, 100, 50], "needs_ocr": True}]}}]
        jobs = [(0, 0, [0, 0, 100, 50], path)]
        processor = OCRProcessor.__new__(OCRProcessor)
        with mock.patch.object(ocr_processor, "find_uncovered_words", return_value=("extra words", [1, 2, 3, 4])):
            self.assertTrue(processor.add_uncovered_text(scenes, jobs, "unused"))
            self.assertFalse(processor.add_uncovered_text(scenes, jobs, "unused"))
        found = [d for d in scenes[0]["yolo_detections"]["detections"] if d["class"] == ocr_processor.GAP_TEXT_CLASS]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["ocr_text"], "extra words")
        self.assertFalse(found[0].get("needs_ocr"))


class IgnoredRegionTests(unittest.TestCase):
    SIZE = [1000, 500]

    def boxes(self, *bboxes):
        return [{"class": "Other-text", "bbox": list(b)} for b in bboxes]

    def test_boxes_inside_the_webcam_column_are_dropped(self):
        detections = self.boxes((820, 20, 900, 40), (100, 100, 500, 200))
        kept = OCRProcessor.drop_detections_in_regions(detections, [[0.8, 0.0, 1.0, 1.0]], self.SIZE)
        self.assertEqual([d["bbox"] for d in kept], [[100, 100, 500, 200]])

    def test_box_mostly_outside_the_region_is_kept(self):
        detections = self.boxes((700, 100, 900, 150))   # only 100 of 200 px inside -> exactly half
        kept = OCRProcessor.drop_detections_in_regions(detections, [[0.9, 0.0, 1.0, 1.0]], self.SIZE)
        self.assertEqual(len(kept), 1)

    def test_no_regions_changes_nothing(self):
        detections = self.boxes((0, 0, 10, 10))
        self.assertEqual(OCRProcessor.drop_detections_in_regions(detections, [], self.SIZE), detections)
        self.assertEqual(OCRProcessor.drop_detections_in_regions(detections, None, self.SIZE), detections)

    def test_missing_scene_file_gives_no_regions(self):
        self.assertEqual(OCRProcessor.scene_ignore_regions("/nonexistent/scenes.json", 0), [])


if __name__ == "__main__":
    unittest.main()
