import math
import os
import sys
import tempfile
import unittest
from types import ModuleType

import cv2
import numpy as np


scenedetect_module = sys.modules.setdefault("scenedetect", ModuleType("scenedetect"))
scenedetect_module.open_video = object
scenedetect_module.SceneManager = object
scenedetect_module.ContentDetector = object
detectors_module = sys.modules.setdefault(
    "scenedetect.detectors", ModuleType("scenedetect.detectors")
)
detectors_module.ContentDetector = object

fastapi_module = sys.modules.setdefault("fastapi", ModuleType("fastapi"))
fastapi_responses_module = sys.modules.setdefault(
    "fastapi.responses", ModuleType("fastapi.responses")
)
fastapi_responses_module.JSONResponse = object
fastapi_module.responses = fastapi_responses_module

from processors.scene_processor import DUPLICATE_CHANGE_FRACTION, SceneProcessor, resolve_minimum_slide_duration


FRAME_WIDTH, FRAME_HEIGHT, FRAME_RATE = 640, 360, 1
WORDS = ["gradient", "loss", "model", "layer", "data", "train", "error", "weights"]


def render_slide(title, bullets, shown, diagram=False, boxed=False):
    image = np.full((FRAME_HEIGHT, FRAME_WIDTH, 3), 250, np.uint8)
    cv2.rectangle(image, (0, 0), (FRAME_WIDTH, 50), (120, 60, 20), -1)
    cv2.putText(image, title, (15, 35), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
    for row, bullet in enumerate(bullets[:shown]):
        cv2.putText(
            image, "- " + bullet, (30, 95 + row * 40),
            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (30, 30, 30), 1,
        )
    if boxed:
        cv2.rectangle(image, (420, 200), (600, 320), (40, 120, 200), -1)
    if diagram:
        cv2.rectangle(image, (380, 120), (620, 330), (30, 160, 60), -1)
        cv2.circle(image, (500, 225), 60, (240, 240, 240), -1)
    return image


def lecture_plan():
    """Ten-minute same-template lecture: 15 slides, two 3-step builds, one quick slide."""
    rng = np.random.default_rng(0)
    plan = []
    slide_seconds = 40
    for slide in range(15):
        bullets = [" ".join(rng.choice(WORDS, 4)) for _ in range(4)]
        start = slide * slide_seconds
        if slide in (2, 9):
            for step in range(3):
                plan.append((start + step * 13, dict(
                    title=f"Build {slide}", bullets=bullets, shown=2 + step,
                    diagram=slide == 9 and step == 2,
                )))
        elif slide == 12:
            plan.append((start, dict(title="Recap A", bullets=bullets, shown=4)))
            plan.append((start + 12, dict(title="Recap B", bullets=bullets[::-1], shown=4)))
        else:
            plan.append((start, dict(
                title=f"Slide {slide} topic", bullets=bullets, shown=4,
                boxed=slide % 3 == 1,
            )))
    return plan


def write_video(path, plan, duration, cursor=False, webcam=False):
    writer = cv2.VideoWriter(
        path, cv2.VideoWriter_fourcc(*"MJPG"), FRAME_RATE, (FRAME_WIDTH, FRAME_HEIGHT)
    )
    state = 0
    for frame_number in range(int(duration * FRAME_RATE)):
        seconds = frame_number / FRAME_RATE
        while state + 1 < len(plan) and plan[state + 1][0] <= seconds:
            state += 1
        image = render_slide(**plan[state][1])
        if cursor and (frame_number // 10) % 3 == 0:
            x = int(200 + 150 * math.sin(frame_number / 4))
            cv2.circle(image, (x, 180), 5, (0, 0, 255), -1)
        if webcam:
            inset = np.full((90, 120, 3), 60, np.uint8)
            center = (int(60 + 12 * math.sin(frame_number / 3)), int(50 + 6 * math.cos(frame_number / 4)))
            cv2.ellipse(inset, center, (25, 32), 0, 0, 360, (150, 170, 210), -1)
            image[FRAME_HEIGHT - 95:FRAME_HEIGHT - 5, FRAME_WIDTH - 125:FRAME_WIDTH - 5] = inset
        writer.write(image)
    writer.release()


def detection_options(detail, minimum_duration, maximum_per_hour, merge=True):
    return {
        "adaptive_detail": detail,
        "minimum_slide_duration": minimum_duration,
        "maximum_slides_per_hour": maximum_per_hour,
        "merge_similar_slides": merge,
    }


PRESET_LIMITS = {"more": (5, 0), "balanced": (10, 0), "fewer": (20, 60)}
# Mirrors the "Match detail level" defaults resolved in static/js/api-module.js.
PRESET_PERCENT_LIMITS = {"more": (0.25, 0), "balanced": (0.5, 0), "fewer": (1, 60)}


class AdaptiveFinalCountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.processor = SceneProcessor.__new__(SceneProcessor)
        cls.plan = lecture_plan()
        cls.lecture_path = os.path.join(cls.temp_dir.name, "lecture.avi")
        write_video(cls.lecture_path, cls.plan, 600, cursor=True)
        cls.webcam_path = os.path.join(cls.temp_dir.name, "webcam.avi")
        write_video(cls.webcam_path, cls.plan, 600, cursor=True, webcam=True)
        cls.slide_starts = [
            start for start, slide in cls.plan
            if not slide["title"].startswith("Build") or slide["shown"] == 2
        ]
        cls.build_steps = [
            start for start, slide in cls.plan
            if slide["title"].startswith("Build") and slide["shown"] > 2
        ]

    @classmethod
    def tearDownClass(cls):
        cls.temp_dir.cleanup()

    def detect(self, path, detail, minimum_duration, maximum_per_hour, merge=True):
        return self.processor.detect_adaptive_scenes(
            path, detection_options(detail, minimum_duration, maximum_per_hour, merge), []
        )

    def assertFindsTimes(self, timestamps, expected):
        for expected_time in expected:
            self.assertTrue(
                any(0 <= timestamp - expected_time <= 3 for timestamp in timestamps),
                f"missing slide at {expected_time}s in {timestamps}",
            )

    def test_old_default_limit_made_every_detail_level_identical(self):
        counts = {}
        for detail in ("more", "balanced", "fewer"):
            timestamps, diagnostics = self.detect(self.lecture_path, detail, 10, 60)
            counts[detail] = len(timestamps)
            self.assertIn("slide_limit", diagnostics["limited_by"])
            self.assertEqual(diagnostics["slide_limit"], 10)
        self.assertEqual(counts, {"more": 10, "balanced": 10, "fewer": 10})

    def test_detail_levels_differ_in_final_count_with_same_limits(self):
        results = {
            detail: self.detect(self.lecture_path, detail, 5, 0)
            for detail in ("more", "balanced", "fewer")
        }
        counts = {detail: len(result[0]) for detail, result in results.items()}

        self.assertEqual(counts["more"], len(self.plan))
        self.assertGreater(counts["more"], counts["balanced"])
        self.assertGreaterEqual(counts["balanced"], counts["fewer"])
        for timestamps, diagnostics in results.values():
            self.assertFindsTimes(timestamps, self.slide_starts)
            self.assertEqual(diagnostics["preset_counts"], counts)
            self.assertEqual(diagnostics["removed_by_slide_limit"], 0)
        self.assertFindsTimes(results["more"][0], self.build_steps)
        self.assertEqual(results["balanced"][1]["builds_merged"], 3)

    def test_preset_default_limits_give_more_balanced_fewer_order(self):
        counts = {}
        for detail, (minimum_duration, maximum_per_hour) in PRESET_LIMITS.items():
            timestamps, diagnostics = self.detect(
                self.lecture_path, detail, minimum_duration, maximum_per_hour
            )
            counts[detail] = len(timestamps)
            self.assertEqual(diagnostics["detected_changes"], len(timestamps))
        self.assertGreater(counts["more"], counts["balanced"])
        self.assertGreater(counts["balanced"], counts["fewer"])

    def test_percentage_presets_scale_with_video_length(self):
        duration = self.processor._video_duration(self.lecture_path)
        counts = {}
        for detail, (percent, maximum_per_hour) in PRESET_PERCENT_LIMITS.items():
            options = resolve_minimum_slide_duration(
                {**detection_options(detail, 10, maximum_per_hour),
                 "minimum_slide_duration_percent": percent},
                duration,
            )
            self.assertEqual(
                options["minimum_slide_duration"], round(max(2.0, duration * percent / 100), 1)
            )
            timestamps, _ = self.processor.detect_adaptive_scenes(self.lecture_path, options, [])
            counts[detail] = len(timestamps)
        self.assertGreater(counts["more"], counts["balanced"])
        self.assertGreater(counts["balanced"], counts["fewer"])

    def test_webcam_inset_does_not_add_or_hide_slides(self):
        for detail in ("more", "balanced", "fewer"):
            lecture, _ = self.detect(self.lecture_path, detail, 5, 0)
            with_webcam, diagnostics = self.detect(self.webcam_path, detail, 5, 0)
            self.assertEqual(len(with_webcam), len(lecture), detail)
            self.assertFindsTimes(with_webcam, self.slide_starts)
            self.assertLess(diagnostics["static_area_percent"], 100)

    def test_turning_off_merging_keeps_every_build_step(self):
        timestamps, diagnostics = self.detect(self.lecture_path, "fewer", 5, 0, merge=False)
        self.assertEqual(len(timestamps), len(self.plan))
        self.assertEqual(diagnostics["builds_merged"], 0)


class EqualStrengthTransitionTests(unittest.TestCase):
    """Full slide replacements of equal strength are genuine for every preset."""

    @staticmethod
    def samples(slide_count=12, seconds_per_slide=30):
        samples = []
        signatures = []
        for slide in range(slide_count):
            signature = np.full((72, 128), 245, np.uint8)
            cv2.putText(
                signature, f"S{slide}", (10 + slide * 4, 50),
                cv2.FONT_HERSHEY_SIMPLEX, 1.4, 20, 3,
            )
            signatures.append(signature)
        for second in range(slide_count * seconds_per_slide):
            samples.append((float(second), signatures[second // seconds_per_slide]))
        return samples

    def select(self, samples, detail, minimum_duration=10, maximum_per_hour=0):
        return SceneProcessor.__new__(SceneProcessor)._select_adaptive_timestamps(
            samples, len(samples), detection_options(detail, minimum_duration, maximum_per_hour), [],
        )

    def test_every_detail_level_keeps_all_equal_strength_slides(self):
        samples = self.samples()
        for detail in ("more", "balanced", "fewer"):
            timestamps, diagnostics = self.select(samples, detail)
            self.assertEqual(timestamps, [float(second) for second in range(0, 360, 30)])
            self.assertEqual(diagnostics["limited_by"], [])

    def test_limit_reports_when_it_hides_genuine_slides(self):
        timestamps, diagnostics = self.select(self.samples(), "more", maximum_per_hour=40)
        self.assertEqual(len(timestamps), 10)
        self.assertEqual(diagnostics["removed_by_slide_limit"], 2)
        self.assertEqual(diagnostics["limited_by"], ["slide_limit"])

    def test_minimum_duration_merges_quick_flips_and_reports_it(self):
        samples = self.samples(slide_count=6, seconds_per_slide=8)
        timestamps, diagnostics = self.select(samples, "balanced", minimum_duration=20)
        self.assertEqual(timestamps, [0, 8, 16, 24, 32, 40])
        self.assertEqual(diagnostics["short_replacements_preserved"], 5)
        self.assertEqual(diagnostics["limited_by"], [])
        options = {**detection_options("balanced", 20, 0), "preserve_slide_replacements": False}
        legacy, legacy_diagnostics = SceneProcessor.__new__(SceneProcessor)._select_adaptive_timestamps(
            samples, len(samples), options, [])
        self.assertLess(len(legacy), 6)
        self.assertEqual(legacy_diagnostics["limited_by"], ["minimum_slide_duration"])

    def test_static_frames_with_cursor_noise_stay_one_slide(self):
        base = np.full((72, 128), 245, np.uint8)
        samples = []
        for second in range(120):
            signature = base.copy()
            cv2.circle(signature, (20 + second % 60, 30), 1, 0, -1)
            samples.append((float(second), signature))
        timestamps, diagnostics = self.select(samples, "more", minimum_duration=5)
        self.assertEqual(timestamps, [0.0])
        self.assertEqual(diagnostics["visual_changes"], 0)


class SlideLimitPriorityTests(unittest.TestCase):
    def test_cap_keeps_start_chapters_and_strongest_changes(self):
        processor = SceneProcessor.__new__(SceneProcessor)
        timestamps = [0.0] + [float(value) for value in range(30, 600, 30)]
        priorities = {timestamp: 0.01 for timestamp in timestamps}
        priorities.update({90.0: 0.4, 300.0: 0.3})
        capped = processor._apply_hourly_cap(
            timestamps, 600, 40, preserved=[450.0], priorities=priorities
        )
        self.assertEqual(len(capped), 10)
        self.assertTrue({0.0, 90.0, 300.0, 450.0}.issubset(capped))


class SceneProcessorLimitTests(unittest.TestCase):
    def test_short_video_can_return_multiple_slides(self):
        self.assertEqual(SceneProcessor._maximum_slide_count(30, 60), 10)

    def test_hourly_limit_still_scales_for_long_videos(self):
        self.assertEqual(SceneProcessor._maximum_slide_count(1800, 60), 30)

    def test_unlimited_option_does_not_apply_a_cap(self):
        self.assertEqual(SceneProcessor._maximum_slide_count(30, 0), 0)


class MinimumDurationPercentTests(unittest.TestCase):
    def test_percent_converts_to_seconds_with_floor(self):
        hour = resolve_minimum_slide_duration({"minimum_slide_duration_percent": 0.5}, 3600)
        self.assertEqual(hour["minimum_slide_duration"], 18.0)
        short = resolve_minimum_slide_duration({"minimum_slide_duration_percent": 0.25}, 120)
        self.assertEqual(short["minimum_slide_duration"], 2.0)

    def test_seconds_option_is_kept_without_percent(self):
        options = {"minimum_slide_duration": 10}
        self.assertIs(resolve_minimum_slide_duration(options, 3600), options)


class VideoStreamReleaseTests(unittest.TestCase):
    def test_opencv_stream_without_close_releases_capture(self):
        class FakeCapture:
            released = False

            def release(self):
                self.released = True

        class FakeVideoStreamCv2:
            def __init__(self):
                self._cap = FakeCapture()

        video = FakeVideoStreamCv2()
        SceneProcessor._release_video_stream(video)
        self.assertTrue(video._cap.released)

    def test_stream_with_close_is_closed(self):
        class FakeStream:
            closed = False

            def close(self):
                self.closed = True

        video = FakeStream()
        SceneProcessor._release_video_stream(video)
        self.assertTrue(video.closed)


class SettledEndFrameTests(unittest.TestCase):
    """The slide image must come from the steady end of the slide, so merged builds are visible."""

    BULLETS = ["alpha beta gamma delta", "epsilon zeta eta theta", "iota kappa lambda mu", "nu xi omicron pi"]

    def make_video(self, webcam=False):
        plan = [
            (0, dict(title="Build", bullets=self.BULLETS, shown=2)),
            (13, dict(title="Build", bullets=self.BULLETS, shown=3)),
            (26, dict(title="Build", bullets=self.BULLETS, shown=4)),
            (40, dict(title="Next slide", bullets=self.BULLETS[::-1], shown=4)),
        ]
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = os.path.join(directory.name, "builds.avi")
        write_video(path, plan, 60, webcam=webcam)
        return path

    def test_image_time_is_after_the_last_build(self):
        path = self.make_video()
        cap = cv2.VideoCapture(path)
        try:
            seconds = SceneProcessor()._settled_end_time(cap, FRAME_RATE, 0.0, 40.0)
        finally:
            cap.release()
        self.assertGreaterEqual(seconds, 26)
        self.assertLess(seconds, 40)

    def test_webcam_does_not_stop_the_frame_from_settling(self):
        path = self.make_video(webcam=True)
        processor = SceneProcessor()
        _timestamps, _diagnostics, mask = processor._detect_adaptive(
            path, {**detection_options("fewer", 10, 60), "preserve_slide_replacements": True}, []
        )
        self.assertIsNotNone(mask)
        cap = cv2.VideoCapture(path)
        try:
            seconds = processor._settled_end_time(cap, FRAME_RATE, 0.0, 40.0, mask)
        finally:
            cap.release()
        self.assertGreaterEqual(seconds, 26)

    def test_interval_too_short_to_judge_falls_back_to_start(self):
        path = self.make_video()
        cap = cv2.VideoCapture(path)
        try:
            self.assertEqual(SceneProcessor()._settled_end_time(cap, FRAME_RATE, 12.0, 13.5), 12.0)
        finally:
            cap.release()

    def test_adaptive_detection_still_returns_two_values(self):
        path = self.make_video()
        result = SceneProcessor().detect_adaptive_scenes(
            path, {**detection_options("fewer", 10, 60), "preserve_slide_replacements": True}, []
        )
        self.assertEqual(len(result), 2)


class FrameAccurateTimestampTests(unittest.TestCase):
    """Detection samples once per second; the reported time must still be the real change."""

    FPS = 10

    def make_video(self, change_at, webcam=False):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = os.path.join(directory.name, "cut.avi")
        writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"MJPG"), self.FPS, (FRAME_WIDTH, FRAME_HEIGHT))
        first = render_slide(title="Intro", bullets=["one two", "three four"], shown=2)
        second = render_slide(title="Second", bullets=["five six", "seven eight"], shown=2)
        for frame_number in range(int(40 * self.FPS)):
            image = (second if frame_number / self.FPS >= change_at else first).copy()
            if webcam:
                inset = np.full((90, 120, 3), 60, np.uint8)
                cv2.ellipse(inset, (int(60 + 12 * math.sin(frame_number / 3)), 50), (25, 32), 0, 0, 360, (150, 170, 210), -1)
                image[FRAME_HEIGHT - 95:FRAME_HEIGHT - 5, FRAME_WIDTH - 125:FRAME_WIDTH - 5] = inset
            writer.write(image)
        writer.release()
        return path

    def test_cut_between_samples_is_dated_to_the_frame(self):
        path = self.make_video(20.4)
        cap = cv2.VideoCapture(path)
        try:
            refined = SceneProcessor()._refine_change_time(cap, self.FPS, 21.0)
        finally:
            cap.release()
        self.assertAlmostEqual(refined, 20.4, delta=0.11)

    def test_cut_exactly_on_a_sample_does_not_move(self):
        path = self.make_video(20.0)
        cap = cv2.VideoCapture(path)
        try:
            refined = SceneProcessor()._refine_change_time(cap, self.FPS, 20.0)
        finally:
            cap.release()
        self.assertAlmostEqual(refined, 20.0, delta=0.11)

    def test_detect_pipeline_reports_refined_time(self):
        path = self.make_video(20.4, webcam=True)
        processor = SceneProcessor()
        timestamps, diagnostics, mask = processor._detect_adaptive(
            path, {**detection_options("fewer", 10, 0), "preserve_slide_replacements": True}, []
        )
        refined = processor._refine_timestamps(path, timestamps, [], mask, diagnostics["pixel_change_level"])
        self.assertEqual(len(refined), 2)
        self.assertAlmostEqual(refined[1], 20.4, delta=0.11)

    def test_chapter_timestamps_are_left_alone(self):
        path = self.make_video(20.4)
        processor = SceneProcessor()
        self.assertEqual(processor._refine_timestamps(path, [0.0, 30.0], [30.0], None, 18), [0.0, 30.0])


class SmallChangeDetectionTests(unittest.TestCase):
    """Small and low-contrast replacements are slides; builds and noise are not."""

    def detect(self, plan, detail="fewer", noise=0.0, duration=60):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = os.path.join(directory.name, "small.avi")
        write_video(path, plan, duration, webcam=True)
        times, _ = SceneProcessor().detect_adaptive_scenes(
            path, {**detection_options(detail, 10, 0), "preserve_slide_replacements": True}, []
        )
        return [round(t) for t in times]

    def test_title_only_change_is_a_new_slide_in_fewer(self):
        plan = [
            (0, dict(title="Step 1: Initialise the weights", bullets=["alpha beta", "gamma delta"], shown=2)),
            (20, dict(title="Step 2: Compute the loss", bullets=["alpha beta", "gamma delta"], shown=2)),
        ]
        self.assertEqual(self.detect(plan), [0, 20])

    def test_pure_build_is_still_not_a_new_slide_in_fewer(self):
        plan = [
            (0, dict(title="Build", bullets=["alpha beta", "gamma delta", "epsilon zeta"], shown=1)),
            (20, dict(title="Build", bullets=["alpha beta", "gamma delta", "epsilon zeta"], shown=2)),
        ]
        self.assertEqual(self.detect(plan), [0])

    def test_pixel_level_follows_the_video_noise(self):
        quiet = [np.full((72, 128), 128, np.uint8) for _ in range(30)]
        self.assertEqual(SceneProcessor._noise_pixel_level(quiet), 8)
        rng = np.random.default_rng(0)
        noisy = [np.clip(128 + rng.normal(0, 6, (72, 128)), 0, 255).astype(np.uint8) for _ in range(30)]
        self.assertGreater(SceneProcessor._noise_pixel_level(noisy), 8)
        self.assertLessEqual(SceneProcessor._noise_pixel_level(noisy), 18)

    def test_content_replacement_needs_both_gain_and_loss(self):
        before = np.full((144, 256), 240, np.uint8)
        before[10:20, 10:110] = 40
        added = before.copy(); added[60:70, 10:110] = 40
        swapped = before.copy(); swapped[10:20, 10:110] = 240; swapped[60:70, 10:110] = 40
        self.assertFalse(SceneProcessor._is_content_replacement(before, added, None, 12))
        self.assertTrue(SceneProcessor._is_content_replacement(before, swapped, None, 12))
        self.assertTrue(SceneProcessor._is_build(before, added, None, 12))
        self.assertFalse(SceneProcessor._is_build(before, swapped, None, 12))


class FrameRateRoundingTests(unittest.TestCase):
    def test_slide_shown_for_two_seconds_at_16_fps_is_kept(self):
        # At 16 fps the samples are 0.99999 s apart, so two samples are just under 2.0 s.
        def slide(left):
            image = np.full((144, 256), 240, np.uint8)
            image[30:60, left:left + 60] = 30
            image[90:120, left:left + 60] = 30
            return image
        step = 0.9999
        shown = [slide(10)] * 5 + [slide(100)] * 2 + [slide(190)] * 3
        samples = [(i * step, image) for i, image in enumerate(shown)]
        options = {**detection_options("fewer", 10, 0), "preserve_slide_replacements": True}
        times, _ = SceneProcessor()._select_adaptive_timestamps(samples, 9 * step, options, [])
        self.assertEqual(len(times), 3)


class LiveRegionTests(unittest.TestCase):
    def test_webcam_column_becomes_a_normalised_box(self):
        static = np.ones((144, 256), dtype=bool)
        static[0:100, 200:256] = False
        regions = SceneProcessor.live_regions(static)
        self.assertEqual(len(regions), 1)
        x1, y1, x2, y2 = regions[0]
        self.assertAlmostEqual(x1, 199 / 256, places=2)
        self.assertAlmostEqual(x2, 1.0, places=2)
        self.assertEqual((y1, y2), (0.0, 1.0))   # side strip covers the participant list below

    def test_live_box_in_the_middle_is_not_stretched(self):
        static = np.ones((144, 256), dtype=bool)
        static[40:80, 100:150] = False
        (x1, y1, x2, y2), = SceneProcessor.live_regions(static)
        self.assertLess(y2 - y1, 0.5)

    def test_tiny_live_spots_and_no_mask_are_ignored(self):
        static = np.ones((144, 256), dtype=bool)
        static[10:13, 10:13] = False
        self.assertEqual(SceneProcessor.live_regions(static), [])
        self.assertEqual(SceneProcessor.live_regions(None), [])


class SideStripMaskTests(unittest.TestCase):
    def test_edge_strip_is_extended_to_full_height_and_to_the_edge(self):
        live = np.zeros((144, 256), dtype=bool)
        live[38:102, 205:252] = True          # speaker video, 4 px short of the right edge
        extended = SceneProcessor._extend_side_strips(live)
        self.assertTrue(extended[:, 205:].all())
        self.assertFalse(extended[:, :205].any())

    def test_wide_or_central_boxes_are_not_extended(self):
        wide = np.zeros((144, 256), dtype=bool); wide[20:120, 100:256] = True
        self.assertEqual(int(SceneProcessor._extend_side_strips(wide).sum()), int(wide.sum()))
        middle = np.zeros((144, 256), dtype=bool); middle[40:80, 100:150] = True
        self.assertEqual(int(SceneProcessor._extend_side_strips(middle).sum()), int(middle.sum()))

    def test_content_that_is_new_on_a_blank_slide_is_not_a_replacement(self):
        before = np.full((144, 256), 240, np.uint8)
        photo = before.copy()
        photo[40:100, 60:200] = np.tile(np.array([250, 120], np.uint8), 70)   # bright and dark pixels
        self.assertFalse(SceneProcessor._is_content_replacement(before, photo, None, 10))


class VideoSegmentTests(unittest.TestCase):
    @staticmethod
    def samples(playing):
        rng = np.random.default_rng(3)
        out = []
        for second in range(120):
            if playing[0] <= second < playing[1]:
                image = rng.integers(0, 255, (144, 256), dtype=np.uint8)   # a video: every sample differs
            else:
                image = np.full((144, 256), 240, np.uint8)
            out.append((float(second), image))
        return out

    def test_continuous_change_is_found_as_one_video_segment(self):
        segments = SceneProcessor._find_video_segments(self.samples((30, 90)), None, 10)
        self.assertEqual(len(segments), 1)
        start, end = segments[0]
        self.assertLessEqual(abs(start - 30), 16)
        self.assertLessEqual(abs(end - 90), 16)

    def test_slides_and_occasional_builds_are_not_video(self):
        samples = self.samples((200, 200))
        for second in (20, 55, 80):                       # three builds, far apart
            samples = [(t, (img if not (second <= t < second + 40) else np.where(img > 0, img - 60, img).astype(np.uint8)))
                       for t, img in samples]
        self.assertEqual(SceneProcessor._find_video_segments(samples, None, 10), [])

    def test_burst_inside_a_segment_keeps_first_and_end_changes(self):
        selected = [{"time": float(t), "strength": 1.0} for t in (0, 10, 40, 50, 60, 70, 80, 90, 98)]
        kept, removed = SceneProcessor._merge_video_changes(selected, [(35.0, 100.0)])
        self.assertEqual([item["time"] for item in kept], [0.0, 10.0, 40.0, 90.0, 98.0])
        self.assertEqual(removed, 4)

    def test_segment_with_few_changes_is_left_alone(self):
        selected = [{"time": float(t), "strength": 1.0} for t in (0, 40, 50, 60)]
        kept, removed = SceneProcessor._merge_video_changes(selected, [(35.0, 100.0)])
        self.assertEqual(len(kept), 4)
        self.assertEqual(removed, 0)


class SlowReplacementTests(unittest.TestCase):
    """A slide replaced one small block at a time must still become a new slide."""

    @staticmethod
    def frame(step):
        image = np.full((144, 256), 240, np.uint8)
        for block in range(8):
            top, left = 10 + block * 16, 20
            # block shows "old" content until its step, then "new" content next to it
            if step > block:
                image[top:top + 2, left + 120:left + 150] = 30
            else:
                image[top:top + 2, left:left + 30] = 30
        return image

    def run_detection(self):
        samples = []
        second = 0.0
        for step in range(9):
            for _ in range(8):
                samples.append((second, self.frame(step)))
                second += 1.0
        options = {**detection_options("fewer", 10, 0), "preserve_slide_replacements": True}
        return SceneProcessor()._select_adaptive_timestamps(samples, second, options, [])

    def test_each_step_is_small_but_the_total_is_a_new_slide(self):
        a, b = self.frame(0), self.frame(1)
        step_change = SceneProcessor._change_fraction(a, b, None, 12)
        total_change = SceneProcessor._change_fraction(a, self.frame(8), None, 12)
        self.assertLess(step_change, DUPLICATE_CHANGE_FRACTION)
        self.assertGreater(total_change, 0.015)

    def test_slow_replacement_is_detected(self):
        times, diagnostics = self.run_detection()
        self.assertGreaterEqual(len(times), 2)
        self.assertGreaterEqual(diagnostics["drift_promoted"], 1)

    def test_a_pure_build_sequence_is_not_promoted(self):
        samples = []
        for step in range(9):
            image = np.full((144, 256), 240, np.uint8)
            for block in range(step):
                image[10 + block * 16:15 + block * 16, 20:50] = 30
            samples += [(step * 8.0 + i, image) for i in range(8)]
        options = {**detection_options("fewer", 10, 0), "preserve_slide_replacements": True}
        times, diagnostics = SceneProcessor()._select_adaptive_timestamps(samples, 72.0, options, [])
        self.assertEqual(len(times), 1)
        self.assertEqual(diagnostics["drift_promoted"], 0)


if __name__ == "__main__":
    unittest.main()
