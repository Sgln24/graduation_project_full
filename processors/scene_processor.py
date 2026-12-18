import os
import cv2
import asyncio
import math
import numpy as np
from scenedetect import open_video, ContentDetector, SceneManager
from fastapi.responses import JSONResponse
import json
from concurrent.futures import ThreadPoolExecutor

from project_paths import SCENES_DIR, THUMBNAILS_DIR, FULLSIZE_IMAGES_DIR, SUMMARIES_DIR

# 256x144 keeps thin, low-contrast text visible (128x72 blurred it below the noise).
SIGNATURE_SIZE = (256, 144)
PIXEL_CHANGE_LEVEL = 18
INK_LEVEL = 25
# The pixel level is learned from the video's own noise (see _noise_pixel_level),
# so low-contrast slides are not lost while noisy video does not trigger changes.
MIN_PIXEL_CHANGE_LEVEL = 8
INK_MARGIN = 7                 # ink must differ from the background by level + margin
NOISE_PERCENTILE = 99.9
NOISE_LEVEL_FACTOR = 2.0
# A small change still counts as a new slide when content was both removed and added
# (a changed title or label) rather than only added (a build) or only recoloured.
REPLACEMENT_MIN_FRACTION = 0.0015
# Share of the frame (outside live regions) that must change to count at all,
# e.g. ignoring cursor movement and compression noise.
NOISE_CHANGE_FRACTION = 0.003
DUPLICATE_CHANGE_FRACTION = 0.005
LIVE_REGION_ACTIVITY = 0.1
QUIET_PAIR_FRACTION = 0.02
MAXIMUM_BUILD_FRACTION = 0.12
BUILD_REMOVED_RATIO = 0.15
ADAPTIVE_PRESETS = {
    "more": {"change_threshold": 0.005, "keep_builds": "all", "large_build": 0.0},
    "balanced": {"change_threshold": 0.005, "keep_builds": "large", "large_build": 0.025},
    "fewer": {"change_threshold": 0.015, "keep_builds": "none", "large_build": 1.0},
}
MINIMUM_SLIDE_DURATION_FLOOR = 2.0
FLOOR_ROUNDING_TOLERANCE = 0.05
SIDE_STRIP_MAX_WIDTH = 0.25
# A video playing inside the lecture changes the picture on most seconds, unlike
# slides, whose builds and handwriting change it only now and then.
VIDEO_ACTIVITY_FRACTION = 0.002   # share of pixels that must change between samples
VIDEO_WINDOW_SECONDS = 30.0
VIDEO_MIN_DENSITY = 0.2           # share of active samples inside the window
VIDEO_MIN_SECONDS = 20.0
VIDEO_JOIN_GAP_SECONDS = 20.0
VIDEO_EDGE_PROTECT_SECONDS = 10.0
VIDEO_MIN_DETECTIONS = 6          # a segment needs a burst of changes before it is merged
SIDE_STRIP_EDGE_MARGIN = 6   # pixels of the 256-wide signature
LIVE_REGION_MIN_AREA = 0.004   # smaller live blobs (a cursor) are not worth masking
# The slide image is taken near the END of each slide's interval, once step-by-step
# builds are on screen and before the next transition starts. Taking it at the start
# meant merged builds were missing from the image that OCR reads.
SETTLED_END_MARGIN_SECONDS = 1.0
SETTLED_FRAME_STEP_SECONDS = 1.0
SETTLED_MAX_CANDIDATES = 6


def resolve_minimum_slide_duration(options: dict, duration_seconds: float) -> dict:
    """Convert a percentage-of-video minimum slide duration into seconds."""
    percent = options.get("minimum_slide_duration_percent")
    if percent is None:
        return options
    seconds = max(MINIMUM_SLIDE_DURATION_FLOOR, duration_seconds * float(percent) / 100)
    return {**options, "minimum_slide_duration": round(seconds, 1)}


class SceneProcessor:
    def __init__(self):
        self.executor = ThreadPoolExecutor(max_workers=2)

    async def get_scenes(self, video_id: str):
        """Get scenes for a video."""
        scene_path = str(SCENES_DIR / f"{video_id}.json")
        diagnostics_path = SCENES_DIR / f"{video_id}_diagnostics.json"
        error_path = SCENES_DIR / f"{video_id}_error.txt"
        if error_path.exists():
            try:
                error = error_path.read_text(encoding="utf-8")
            except OSError as read_error:
                error = f"Could not read scene detection error: {read_error}"
            return JSONResponse({
                "success": False,
                "error": error
            })
        if os.path.exists(scene_path):
            try:
                with open(scene_path, 'r') as f:
                    scenes = json.load(f)
                return JSONResponse({
                    "success": True,
                    "scenes": scenes,
                    "complete": True,
                    "diagnostics": self._read_diagnostics(diagnostics_path)
                })
            except Exception as e:
                return JSONResponse({
                    "success": False,
                    "error": str(e)
                })
        else:
            return JSONResponse({
                "success": True,
                "scenes": [],
                "complete": False
            })

    async def get_scene_detections(self, video_id: str, scene_index: int):
        """Get detection data for a specific scene."""
        scene_path = str(SCENES_DIR / f"{video_id}.json")
        if not os.path.exists(scene_path):
            return JSONResponse({
                "success": False,
                "error": "Scene data not found"
            })
        
        try:
            with open(scene_path, 'r') as f:
                scenes = json.load(f)
            
            if scene_index < len(scenes):
                scene = scenes[scene_index]
                return JSONResponse({
                    "success": True,
                    "scene": scene,
                    "has_detections": "yolo_detections" in scene,
                    "detection_count": len(scene.get("yolo_detections", {}).get("detections", [])) if "yolo_detections" in scene else 0
                })
            else:
                return JSONResponse({
                    "success": False,
                    "error": f"Scene index {scene_index} out of range"
                })
        except Exception as e:
            return JSONResponse({
                "success": False,
                "error": str(e)
            })

    async def start_scene_detection(self, video_id: str, video_path: str, background_tasks, mode: str, options: dict):
        """Start scene detection in the background."""
        scene_path = SCENES_DIR / f"{video_id}.json"
        diagnostics_path = SCENES_DIR / f"{video_id}_diagnostics.json"
        error_path = SCENES_DIR / f"{video_id}_error.txt"
        from .scene_history import archive
        await asyncio.to_thread(archive, video_id)
        if scene_path.exists():
            scene_path.unlink()
        if diagnostics_path.exists():
            diagnostics_path.unlink()
        if error_path.exists():
            error_path.unlink()
        for image_dir in (
            THUMBNAILS_DIR / video_id,
            FULLSIZE_IMAGES_DIR / video_id,
        ):
            if image_dir.exists():
                for image_path in image_dir.glob("*.jpg"):
                    image_path.unlink()
        background_tasks.add_task(self.run_scene_detection, video_id, video_path, mode, options)

    async def run_scene_detection(self, video_id: str, video_path: str, mode: str, options: dict):
        """Run scene detection and save results."""
        try:
            # Detection is CPU-bound (OpenCV/PySceneDetect) and blocking. Run it
            # in a worker thread so the event loop stays free to serve other
            # requests, such as streaming the video the browser needs for
            # its preview, while this background task is running.
            scenes = await asyncio.to_thread(
                self.detect_scenes, video_path, mode, options
            )

            scene_path = str(SCENES_DIR / f"{video_id}.json")
            with open(scene_path, 'w') as f:
                json.dump(scenes, f)

            print(f"Saved {len(scenes)} scenes for video {video_id}")

            # Generate scene images and object detections, but leave OCR opt-in.
            await self.process_scene_images(video_id)
            from .scene_history import archive
            await asyncio.to_thread(archive, video_id)
                
        except Exception as e:
            print(f"Error in background scene detection: {str(e)}")
            error_path = SCENES_DIR / f"{video_id}_error.txt"
            error_path.write_text(str(e), encoding="utf-8")

    @staticmethod
    def _read_diagnostics(path):
        try:
            return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        except (OSError, json.JSONDecodeError):
            return None

    def detect_scenes(self, video_path: str, mode: str, options: dict) -> list:
        """Detect slide changes using the selected configured detector.

        This runs synchronously (called via asyncio.to_thread) because it is
        CPU-bound OpenCV/PySceneDetect work with no I/O to await.
        """
        video_id = os.path.splitext(os.path.basename(video_path))[0]
        duration_seconds = self._video_duration(video_path)
        options = resolve_minimum_slide_duration(options, duration_seconds)
        chapter_timestamps = (
            self._load_chapter_timestamps(video_id)
            if options["include_chapter_boundaries"] or mode == "chapters"
            else []
        )
        chapter_timestamps = [
            timestamp for timestamp in chapter_timestamps
            if timestamp <= duration_seconds
        ]
        static_mask = None
        if mode == "chapters":
            if not chapter_timestamps:
                raise ValueError(
                    "No transcript chapters are available. Generate chapters first or choose a visual detection method."
                )
            timestamps = self._merge_boundaries(
                [], chapter_timestamps, options["minimum_slide_duration"]
            )
            diagnostics = {
                "mode": "chapters",
                "chapter_boundaries_added": len(chapter_timestamps),
                "detected_changes": len(timestamps),
            }
        elif mode == "content":
            timestamps, diagnostics = self.detect_content_scenes(
                video_path, options, chapter_timestamps
            )
        else:
            timestamps, diagnostics, static_mask = self._detect_adaptive(
                video_path, options, chapter_timestamps
            )
            timestamps = self._refine_timestamps(
                video_path, timestamps, chapter_timestamps, static_mask,
                diagnostics.get("pixel_change_level", PIXEL_CHANGE_LEVEL),
            )

        diagnostics_path = SCENES_DIR / f"{video_id}_diagnostics.json"
        diagnostics_path.write_text(json.dumps(diagnostics), encoding="utf-8")
        frame_policy = (
            "settled_end"
            if mode not in ("content", "chapters")
            and options.get("representative_frame", "end") != "start"
            else "start"
        )
        return self.build_scene_changes(
            video_path, timestamps, options["screenshot_height"],
            frame_policy=frame_policy, static_mask=static_mask,
        )

    @staticmethod
    def _release_video_stream(video) -> None:
        """Release a PySceneDetect stream; VideoStreamCv2 has no close() method."""
        close = getattr(video, "close", None)
        if callable(close):
            close()
            return
        capture = getattr(video, "capture", None) or getattr(video, "_cap", None)
        release = getattr(capture, "release", None)
        if callable(release):
            release()

    def detect_content_scenes(self, video_path: str, options: dict, chapter_timestamps: list) -> tuple:
        """Detect hard cuts using PySceneDetect's content detector."""
        video = open_video(video_path)
        scene_manager = SceneManager()
        fps = float(video.frame_rate)
        scene_manager.add_detector(ContentDetector(
            threshold=options["content_threshold"],
            min_scene_len=max(1, round(fps * options["minimum_slide_duration"]))
        ))
        try:
            scene_manager.detect_scenes(video=video, show_progress=True, frame_skip=2)
            detected_scenes = scene_manager.get_scene_list()
        finally:
            self._release_video_stream(video)
        timestamps = [0.0, *[scene[0].get_seconds() for scene in detected_scenes]]
        duration_seconds = self._video_duration(video_path)
        raw_boundaries = len(self._merge_boundaries(
            timestamps, chapter_timestamps, options["minimum_slide_duration"]
        ))
        priorities = None
        duplicates_removed = 0
        if options["merge_similar_slides"]:
            before_merge = len(set(timestamps))
            timestamps, priorities = self._remove_similar_timestamps(
                video_path, timestamps, DUPLICATE_CHANGE_FRACTION
            )
            duplicates_removed = max(0, before_merge - len(timestamps))
        timestamps = self._merge_boundaries(
            timestamps, chapter_timestamps, options["minimum_slide_duration"]
        )
        before_limit = len(timestamps)
        timestamps = self._apply_hourly_cap(
            timestamps,
            duration_seconds,
            options["maximum_slides_per_hour"],
            preserved=chapter_timestamps,
            priorities=priorities,
        )
        removed_by_limit = before_limit - len(timestamps)
        return timestamps, {
            "mode": "content",
            "content_threshold": options["content_threshold"],
            "duration_seconds": duration_seconds,
            "minimum_slide_duration_seconds": options["minimum_slide_duration"],
            "minimum_slide_duration_percent": options.get("minimum_slide_duration_percent"),
            "maximum_slides_per_hour": options["maximum_slides_per_hour"],
            "slide_limit": self._maximum_slide_count(
                duration_seconds, options["maximum_slides_per_hour"]
            ),
            "merge_similar_slides": options["merge_similar_slides"],
            "raw_boundaries": raw_boundaries,
            "near_duplicates_removed": duplicates_removed,
            "removed_by_slide_limit": removed_by_limit,
            "limited_by": ["slide_limit"] if removed_by_limit else [],
            "chapter_boundaries_added": len(chapter_timestamps),
            "detected_changes": len(timestamps),
        }

    def detect_adaptive_scenes(self, video_path: str, options: dict, chapter_timestamps: list) -> tuple:
        """Detect settled slide states in one low-resolution pass."""
        timestamps, diagnostics, _static_mask = self._detect_adaptive(
            video_path, options, chapter_timestamps
        )
        return timestamps, diagnostics

    def _detect_adaptive(self, video_path: str, options: dict, chapter_timestamps: list) -> tuple:
        """Adaptive detection; also returns the static-area mask used for comparisons."""
        fps, frame_count, duration_seconds, sample_interval, samples = (
            self._sample_video_signatures(video_path)
        )
        if len(samples) < 2:
            return [0.0], {
                "mode": "adaptive",
                "duration_seconds": duration_seconds,
                "sampled_frames": len(samples),
                "detected_changes": 1,
            }, None
        mask = self._static_area_mask([signature for _, signature in samples])
        level = self._noise_pixel_level([signature for _, signature in samples], mask)
        timestamps, diagnostics = self._select_adaptive_timestamps(
            samples, duration_seconds, options, chapter_timestamps, mask, level
        )
        diagnostics["preset_counts"] = {
            detail: len(self._select_adaptive_timestamps(
                samples, duration_seconds, {**options, "adaptive_detail": detail},
                chapter_timestamps, mask, level,
            )[0])
            for detail in ADAPTIVE_PRESETS
        }
        diagnostics.update({
            "fps": fps,
            "frame_count": frame_count,
            "sampled_frames": len(samples),
            "sample_interval_seconds": sample_interval,
            "pixel_change_level": level,
            "static_area_percent": (
                100.0 if mask is None else float(mask.mean() * 100)
            ),
        })
        return timestamps, diagnostics, mask

    @staticmethod
    def _signature(frame):
        gray = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        return cv2.resize(gray, SIGNATURE_SIZE, interpolation=cv2.INTER_AREA)

    def _sample_video_signatures(self, video_path):
        cap = cv2.VideoCapture(video_path)
        try:
            fps = cap.get(cv2.CAP_PROP_FPS)
            frame_count = cap.get(cv2.CAP_PROP_FRAME_COUNT)
            duration_seconds = frame_count / fps if fps > 0 else 0
            if fps <= 0 or frame_count <= 0:
                raise ValueError("Could not read video frame rate or frame count")

            sample_interval_seconds = 1.0
            sample_step = max(1, int(round(fps * sample_interval_seconds)))
            samples = []
            frame_number = 0
            while True:
                if frame_number % sample_step == 0:
                    ret, frame = cap.read()
                    if ret:
                        samples.append((frame_number / fps, self._signature(frame)))
                else:
                    ret = cap.grab()
                if not ret:
                    break
                frame_number += 1
            return fps, frame_count, duration_seconds, sample_step / fps, samples
        finally:
            cap.release()

    @staticmethod
    def _static_area_mask(signatures):
        """Ignore regions that change almost constantly, such as webcam insets."""
        if len(signatures) < 20:
            return None
        change_counts = np.zeros(signatures[0].shape, dtype=np.float32)
        quiet_pairs = 0
        for previous, current in zip(signatures, signatures[1:]):
            changed = cv2.absdiff(previous, current) > PIXEL_CHANGE_LEVEL
            # Slide transitions change many pixels at once; only count the
            # small, local changes that happen between them.
            if changed.mean() < QUIET_PAIR_FRACTION:
                change_counts += changed
                quiet_pairs += 1
        if quiet_pairs < 10:
            return None
        live = (change_counts / quiet_pairs) > LIVE_REGION_ACTIVITY
        if not live.any():
            return None
        live = cv2.dilate(live.astype(np.uint8), np.ones((9, 9), np.uint8)) > 0
        live = SceneProcessor._extend_side_strips(live)
        static = ~live
        return static if static.mean() >= 0.3 else None

    @staticmethod
    def _extend_side_strips(live):
        """Make a moving box on the left or right edge cover the whole strip.

        A speaker video sits in a side strip that moves only part of the time and
        its movement outside the box would otherwise look like slide changes.
        """
        height, width = live.shape
        count, labels, stats, _ = cv2.connectedComponentsWithStats(live.astype(np.uint8), connectivity=8)
        extended = live.copy()
        for index in range(1, count):
            x, _y, w, _h, area = stats[index]
            if area < LIVE_REGION_MIN_AREA * width * height or w / width > SIDE_STRIP_MAX_WIDTH:
                continue
            # A strip next to the edge keeps its border moving too, so reach the edge.
            near_left = x <= SIDE_STRIP_EDGE_MARGIN
            near_right = x + w >= width - SIDE_STRIP_EDGE_MARGIN
            if near_left or near_right:
                extended[:, (0 if near_left else x):(x + w if not near_right else width)] = True
        return extended

    @staticmethod
    def _noise_pixel_level(signatures, mask=None):
        """Pixel-difference level just above this video's own frame-to-frame noise.

        Uses pairs of neighbouring samples that look unchanged at the default level,
        so slide transitions and webcam movement do not inflate the estimate.
        """
        values = []
        for previous, current in zip(signatures, signatures[1:]):
            diff = cv2.absdiff(previous, current)
            region = diff if mask is None else diff[mask]
            if float((region > PIXEL_CHANGE_LEVEL).mean()) < NOISE_CHANGE_FRACTION:
                values.append(region.ravel())
        if len(values) < 5:
            return PIXEL_CHANGE_LEVEL
        noise = float(np.percentile(np.concatenate(values), NOISE_PERCENTILE))
        level = int(math.ceil(NOISE_LEVEL_FACTOR * noise))
        return max(MIN_PIXEL_CHANGE_LEVEL, min(PIXEL_CHANGE_LEVEL, level))

    @staticmethod
    def _change_fraction(first, second, mask=None, level=PIXEL_CHANGE_LEVEL):
        changed = cv2.absdiff(first, second) > level
        if mask is None:
            return float(changed.mean())
        return float(changed[mask].mean())

    @staticmethod
    def _ink_added_removed(before, after, mask=None, level=PIXEL_CHANGE_LEVEL):
        """Count changed pixels where ink appeared and where ink disappeared."""
        before = before.astype(np.int16)
        after = after.astype(np.int16)
        region = np.ones(before.shape, dtype=bool) if mask is None else mask
        background = float(np.median(before[region]))
        ink_level = (
            INK_LEVEL if level >= PIXEL_CHANGE_LEVEL else level + INK_MARGIN
        )
        ink_before = np.abs(before - background) > ink_level
        ink_after = np.abs(after - background) > ink_level
        changed = (np.abs(after - before) > level) & region
        added = int(np.count_nonzero(changed & ink_after & ~ink_before))
        removed = int(np.count_nonzero(changed & ink_before & ~ink_after))
        return added, removed, int(np.count_nonzero(region))

    @classmethod
    def _is_additive_change(cls, before, after, mask=None, level=PIXEL_CHANGE_LEVEL):
        """True when new content appears without removing existing content (a build)."""
        added, removed, region_size = cls._ink_added_removed(before, after, mask, level)
        return (
            added > 0
            and removed <= BUILD_REMOVED_RATIO * added
            and removed < NOISE_CHANGE_FRACTION * region_size
        )

    @classmethod
    def _is_build(cls, before, after, mask=None, level=PIXEL_CHANGE_LEVEL):
        """A build only adds content; removing or swapping anything makes it a new slide."""
        return cls._is_additive_change(before, after, mask, level) and not (
            cls._is_content_replacement(before, after, mask, level)
        )

    @staticmethod
    def _is_content_replacement(before, after, mask=None, level=PIXEL_CHANGE_LEVEL):
        """True when content was both removed and added, e.g. a title or label was swapped.

        Counts changed pixels that moved away from the background (content gained)
        and towards it (content lost); a build only gains, a swap does both.
        """
        before = before.astype(np.int16)
        after = after.astype(np.int16)
        region = np.ones(before.shape, dtype=bool) if mask is None else mask
        background = float(np.median(before[region]))
        changed = (np.abs(after - before) > level) & region
        gained = int(np.count_nonzero(changed & (np.abs(after - background) > np.abs(before - background))))
        # Only content that was really there before counts as lost. A photo that
        # appears on a white slide has bright pixels, but nothing was removed.
        was_content = np.abs(before - background) >= level
        lost = int(np.count_nonzero(
            changed & was_content & (np.abs(after - background) < np.abs(before - background))
        ))
        floor = REPLACEMENT_MIN_FRACTION * np.count_nonzero(region)
        return gained >= floor and lost >= floor

    def _select_adaptive_timestamps(
        self, samples, duration_seconds, options, chapter_timestamps, mask=None,
        level=PIXEL_CHANGE_LEVEL,
    ):
        """Turn sampled signatures into final slide timestamps for one detail level.

        Each settled visual state is compared with the current slide. Detail
        levels decide which differences start a new slide: every build step
        (More), only large builds (Balanced) or only slide replacements
        (Fewer). Full slide replacements are kept by every level.
        """
        detail = options["adaptive_detail"]
        preset = ADAPTIVE_PRESETS[detail]
        merge_similar = options["merge_similar_slides"]
        minimum_duration = options["minimum_slide_duration"]
        preserve_replacements = options.get("preserve_slide_replacements", True)
        change_threshold = (
            preset["change_threshold"] if merge_similar else DUPLICATE_CHANGE_FRACTION
        )
        keep_builds = preset["keep_builds"] if merge_similar else "all"

        video_segments = (
            self._find_video_segments(samples, mask, level)
            if options.get("merge_video_segments", True) else []
        )
        selected = [{"time": 0.0, "strength": 1.0}]
        reference = samples[0][1]
        anchor = samples[0][1]          # the picture when the current slide started
        state = samples[0][1]
        visual_changes = 0
        drift_promoted = 0
        small_changes_merged = 0
        builds_merged = 0
        merged_by_minimum_duration = 0
        replacements_preserved = 0
        for index in range(1, len(samples)):
            timestamp, signature = samples[index]
            if self._change_fraction(state, signature, mask, level) < NOISE_CHANGE_FRACTION:
                continue
            if index + 1 < len(samples):
                still_changing = self._change_fraction(
                    signature, samples[index + 1][1], mask, level
                )
                if still_changing >= NOISE_CHANGE_FRACTION:
                    continue
            state = signature
            visual_changes += 1
            novelty = self._change_fraction(reference, signature, mask, level)
            drifted = self._has_drifted(anchor, signature, mask, level, change_threshold)
            if novelty < change_threshold and not drifted and not (
                novelty >= DUPLICATE_CHANGE_FRACTION
                and self._is_content_replacement(reference, signature, mask, level)
            ):
                small_changes_merged += 1
                reference = signature
                continue
            if keep_builds != "all" and novelty < MAXIMUM_BUILD_FRACTION and not drifted and (
                self._is_build(reference, signature, mask, level)
            ) and (keep_builds == "none" or novelty < preset["large_build"]):
                builds_merged += 1
                reference = signature
                continue
            if drifted and novelty < change_threshold:
                drift_promoted += 1
            replacement = drifted or not self._is_build(reference, signature, mask, level)
            reference = signature
            previous = selected[-1]
            separation = timestamp - previous["time"]
            # Two samples are 2 s apart only up to frame-rate rounding (1.9995 s at 16 fps).
            preserve = (
                preserve_replacements and replacement
                and separation >= MINIMUM_SLIDE_DURATION_FLOOR - FLOOR_ROUNDING_TOLERANCE
            )
            if separation < minimum_duration and not preserve:
                merged_by_minimum_duration += 1
                if not preserve_replacements and previous["time"] > 0:
                    previous["time"] = timestamp
                    previous["strength"] = max(previous["strength"], novelty)
                continue
            if preserve and separation < minimum_duration:
                replacements_preserved += 1
            selected.append({"time": timestamp, "strength": novelty})
            anchor = signature

        selected, video_changes_merged = self._merge_video_changes(selected, video_segments)
        visual_timestamps = [round(item["time"], 3) for item in selected]
        priorities = {
            round(item["time"], 3): item["strength"] for item in selected
        }
        timestamps = self._merge_boundaries(
            visual_timestamps, chapter_timestamps, minimum_duration
        )
        before_limit = len(timestamps)
        timestamps = self._apply_hourly_cap(
            timestamps, duration_seconds, options["maximum_slides_per_hour"],
            preserved=chapter_timestamps, priorities=priorities,
        )
        removed_by_limit = before_limit - len(timestamps)
        limited_by = []
        if merged_by_minimum_duration:
            limited_by.append("minimum_slide_duration")
        if removed_by_limit:
            limited_by.append("slide_limit")
        return timestamps, {
            "mode": "adaptive",
            "strategy": "settled_slide_states",
            "duration_seconds": duration_seconds,
            "detail_level": detail,
            "minimum_slide_duration_seconds": minimum_duration,
            "minimum_slide_duration_percent": options.get("minimum_slide_duration_percent"),
            "maximum_slides_per_hour": options["maximum_slides_per_hour"],
            "slide_limit": self._maximum_slide_count(
                duration_seconds, options["maximum_slides_per_hour"]
            ),
            "merge_similar_slides": merge_similar,
            "change_threshold_percent": change_threshold * 100,
            "keep_builds": keep_builds,
            "visual_changes": visual_changes,
            "small_changes_merged": small_changes_merged,
            "builds_merged": builds_merged,
            "drift_promoted": drift_promoted,
            "video_segments": [[round(a, 1), round(b, 1)] for a, b in video_segments],
            "video_changes_merged": video_changes_merged,
            "merged_by_minimum_duration": merged_by_minimum_duration,
            "preserve_slide_replacements": preserve_replacements,
            "short_replacements_preserved": replacements_preserved,
            "removed_by_slide_limit": removed_by_limit,
            "limited_by": limited_by,
            "chapter_boundaries_added": len(chapter_timestamps),
            "detected_changes": len(timestamps),
        }

    @staticmethod
    def _find_video_segments(samples, mask=None, level=PIXEL_CHANGE_LEVEL):
        """Time ranges [start, end] where a video plays inside the lecture.

        The picture changes on a large share of the samples there. Handwriting and
        one-by-one builds change it far less often, so they are not matched.
        """
        if len(samples) < 3:
            return []
        times = [t for t, _ in samples]
        active = [0.0] + [
            1.0 if SceneProcessor._change_fraction(a[1], b[1], mask, level) > VIDEO_ACTIVITY_FRACTION
            else 0.0
            for a, b in zip(samples, samples[1:])
        ]
        half = VIDEO_WINDOW_SECONDS / 2
        in_video = []
        low = high = 0
        for index, now in enumerate(times):
            while times[low] < now - half:
                low += 1
            while high < len(times) and times[high] <= now + half:
                high += 1
            in_video.append(sum(active[low:high]) / max(1, high - low) >= VIDEO_MIN_DENSITY)
        runs = []
        for index, flag in enumerate(in_video):
            if not flag:
                continue
            if runs and times[index] - runs[-1][1] <= VIDEO_JOIN_GAP_SECONDS:
                runs[-1][1] = times[index]
            else:
                runs.append([times[index], times[index]])
        return [(a, b) for a, b in runs if b - a >= VIDEO_MIN_SECONDS]

    @classmethod
    def _has_drifted(cls, anchor, signature, mask, level, change_threshold):
        """True when many small steps added up to a different slide.

        Each step is compared with the previous state, so a slide that is
        replaced bit by bit never looks new. Comparing with the picture from
        when the slide started catches that; pure builds stay builds.
        """
        return (
            cls._change_fraction(anchor, signature, mask, level) >= change_threshold
            and not cls._is_build(anchor, signature, mask, level)
        )

    @staticmethod
    def _merge_video_changes(selected, video_segments):
        """Keep one slide per video segment that produced a burst of changes.

        A playing video gives many "slides" in a row. Segments with only a few
        changes are left alone so that real slides are never dropped.
        """
        remove = set()
        for start, end in video_segments:
            inside = [i for i, item in enumerate(selected) if start <= item["time"] <= end]
            if len(inside) < VIDEO_MIN_DETECTIONS:
                continue
            for i in inside[1:]:
                if selected[i]["time"] < end - VIDEO_EDGE_PROTECT_SECONDS:
                    remove.add(i)
        kept = [item for i, item in enumerate(selected) if i not in remove]
        return kept, len(remove)

    @staticmethod
    def live_regions(static_mask):
        """Boxes [x1, y1, x2, y2] as fractions of the frame for areas that keep moving.

        These are webcam insets and participant lists. Text found inside them
        (names, labels) is not slide content, so OCR skips it.
        """
        if static_mask is None:
            return []
        live = (~static_mask).astype(np.uint8)
        height, width = live.shape
        count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(live, connectivity=8)
        regions = []
        for index in range(1, count):
            x, y, w, h, area = stats[index]
            if area < LIVE_REGION_MIN_AREA * width * height:
                continue
            left = max(0, x - 1) / width
            right = min(width, x + w + 1) / width
            top = max(0, y - 1) / height
            bottom = min(height, y + h + 1) / height
            # Meeting tools stack the speaker webcam above a static participant
            # list in one side strip, so a live box on the edge covers the strip.
            if (right >= 0.99 or left <= 0.01) and right - left <= SIDE_STRIP_MAX_WIDTH:
                top, bottom = 0.0, 1.0
            regions.append([round(float(v), 4) for v in (left, top, right, bottom)])
        return regions

    def _signature_at(self, cap, fps, seconds):
        cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, int(seconds * fps)))
        success, frame = cap.read()
        return self._signature(frame) if success else None

    def _refine_timestamps(self, video_path, timestamps, chapter_timestamps, mask, level):
        """Move each detected time back from the 1 s sample to the frame where the slide changed."""
        cap = cv2.VideoCapture(video_path)
        try:
            fps = cap.get(cv2.CAP_PROP_FPS)
            if fps <= 0:
                return timestamps
            return [
                timestamp
                if timestamp <= 0 or any(abs(timestamp - c) < 0.5 for c in chapter_timestamps)
                else self._refine_change_time(cap, fps, timestamp, mask, level)
                for timestamp in timestamps
            ]
        finally:
            cap.release()

    def _refine_change_time(self, cap, fps, timestamp, mask=None, level=PIXEL_CHANGE_LEVEL):
        """Earliest frame in the second before ``timestamp`` that already shows the new slide.

        Detection samples once per second, so a slide that changed at 12.4 s is
        reported at 13.0 s. A binary search over the frames in between finds the
        first frame that equals the detected state (a cross-fade is dated by when
        it finishes, which is when the new slide is fully visible).
        """
        high = int(round(timestamp * fps))
        low = max(0, high - int(round(fps * SETTLED_FRAME_STEP_SECONDS)))
        target = self._signature_at(cap, fps, high / fps)
        if target is None or high <= low:
            return timestamp
        while low < high:
            middle = (low + high) // 2
            candidate = self._signature_at(cap, fps, middle / fps)
            if candidate is not None and self._change_fraction(
                candidate, target, mask, level
            ) < NOISE_CHANGE_FRACTION:
                high = middle
            else:
                low = middle + 1
        return round(high / fps, 3)

    def _settled_end_time(self, cap, fps, start, end, mask=None):
        """Latest time in [start, end) that is steady: after builds, before the next transition.

        A time counts as steady when the frame one step earlier looks the same
        (outside live regions such as a webcam). Falls back to ``start``.
        """
        step = SETTLED_FRAME_STEP_SECONDS
        seconds = end - SETTLED_END_MARGIN_SECONDS
        for _ in range(SETTLED_MAX_CANDIDATES):
            if seconds - step < start:
                break
            later = self._signature_at(cap, fps, seconds)
            earlier = self._signature_at(cap, fps, seconds - step)
            if (
                later is not None and earlier is not None
                and self._change_fraction(earlier, later, mask) < NOISE_CHANGE_FRACTION
            ):
                return seconds
            seconds -= step
        return start

    @staticmethod
    def _video_duration(video_path):
        capture = cv2.VideoCapture(video_path)
        try:
            fps = capture.get(cv2.CAP_PROP_FPS)
            frame_count = capture.get(cv2.CAP_PROP_FRAME_COUNT)
            return frame_count / fps if fps > 0 else 0
        finally:
            capture.release()

    @staticmethod
    def _maximum_slide_count(duration_seconds, maximum_slides_per_hour):
        if not maximum_slides_per_hour:
            return 0
        proportional_limit = math.ceil(
            duration_seconds / 3600 * maximum_slides_per_hour
        )
        short_video_allowance = min(10, maximum_slides_per_hour)
        return max(short_video_allowance, proportional_limit)

    def _apply_hourly_cap(
        self, timestamps, duration_seconds, maximum_slides_per_hour,
        preserved=None, priorities=None,
    ):
        """Limit the slide count, keeping the start, chapters and strongest changes."""
        maximum_count = self._maximum_slide_count(
            duration_seconds, maximum_slides_per_hour
        )
        timestamps = sorted(set(round(float(timestamp), 3) for timestamp in timestamps))
        if not maximum_count or len(timestamps) <= maximum_count:
            return timestamps

        preserved = preserved or []
        required = {
            timestamp
            for timestamp in timestamps
            if timestamp == 0 or any(abs(timestamp - item) < 0.5 for item in preserved)
        }
        remaining_slots = max(0, maximum_count - len(required))
        optional = [timestamp for timestamp in timestamps if timestamp not in required]
        if remaining_slots and optional:
            if priorities:
                ranked = sorted(
                    optional, key=lambda item: priorities.get(item, 0.0), reverse=True
                )
                required.update(ranked[:remaining_slots])
            else:
                indices = np.linspace(
                    0, len(optional) - 1, min(remaining_slots, len(optional)), dtype=int
                )
                required.update(optional[index] for index in indices)
        return sorted(required)

    @staticmethod
    def _merge_boundaries(visual_timestamps, chapter_timestamps, minimum_duration):
        merged = sorted(set([0.0, *visual_timestamps]))
        merge_window = max(1.0, minimum_duration / 2)
        for timestamp in chapter_timestamps:
            if not any(abs(timestamp - existing) <= merge_window for existing in merged):
                merged.append(timestamp)
        return sorted(merged)

    def _remove_similar_timestamps(self, video_path, timestamps, threshold):
        """Drop cuts whose frame matches the previous kept slide; return change strengths."""
        cap = cv2.VideoCapture(video_path)
        try:
            accepted = []
            strengths = {}
            previous_signature = None
            fps = cap.get(cv2.CAP_PROP_FPS)
            for timestamp in sorted(set(timestamps)):
                cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, int(timestamp * fps)))
                success, frame = cap.read()
                if not success:
                    continue
                signature = self._signature(frame)
                strength = (
                    1.0 if previous_signature is None
                    else self._change_fraction(signature, previous_signature)
                )
                if strength >= threshold:
                    accepted.append(timestamp)
                    strengths[round(float(timestamp), 3)] = strength
                    previous_signature = signature
            return accepted, strengths
        finally:
            cap.release()

    @staticmethod
    def _load_chapter_timestamps(video_id):
        summary_path = SUMMARIES_DIR / f"{video_id}.json"
        if not summary_path.exists():
            return []
        try:
            chapters = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        timestamps = []
        for chapter in chapters if isinstance(chapters, list) else []:
            value = chapter.get("timestamp") if isinstance(chapter, dict) else None
            if isinstance(value, (int, float)):
                timestamps.append(max(0.0, float(value)))
                continue
            parts = str(value or "").split(":")
            try:
                numbers = [float(part) for part in parts]
            except ValueError:
                continue
            if len(numbers) == 2:
                timestamps.append(max(0.0, numbers[0] * 60 + numbers[1]))
            elif len(numbers) == 3:
                timestamps.append(
                    max(0.0, numbers[0] * 3600 + numbers[1] * 60 + numbers[2])
                )
        return sorted(set(timestamps))

    def build_scene_changes(
        self, video_path: str, timestamps: list, screenshot_height: int = 720,
        frame_policy: str = "start", static_mask=None,
    ) -> list:
        """Create scene records and preview images for detected timestamps.

        ``time_seconds`` is always when the slide starts. With
        ``frame_policy="settled_end"`` the image comes from the steady end of the
        slide's interval (see ``image_time_seconds``) so that builds are visible.
        """
        cap = cv2.VideoCapture(video_path)
        fps = cap.get(cv2.CAP_PROP_FPS)
        frame_count = cap.get(cv2.CAP_PROP_FRAME_COUNT)
        duration_seconds = frame_count / fps if fps > 0 else 0
        video_id = os.path.splitext(os.path.basename(video_path))[0]
        ignore_regions = self.live_regions(static_mask)

        video_thumbnails_dir = str(THUMBNAILS_DIR / video_id)
        video_fullsize_dir = str(FULLSIZE_IMAGES_DIR / video_id)
        os.makedirs(video_thumbnails_dir, exist_ok=True)
        os.makedirs(video_fullsize_dir, exist_ok=True)
            
        scene_changes = []
        for i, timestamp in enumerate(timestamps):
                minutes = int(timestamp // 60)
                seconds = int(timestamp % 60)
                
                # Generate thumbnail and full-size image
                interval_end = timestamps[i + 1] if i + 1 < len(timestamps) else duration_seconds
                image_time = (
                    self._settled_end_time(cap, fps, timestamp, interval_end, static_mask)
                    if frame_policy == "settled_end" else timestamp
                )
                frame_number = int(image_time * fps)
                cap.set(cv2.CAP_PROP_POS_FRAMES, frame_number)
                ret, frame = cap.read()
                
                if ret:
                    # Save full-size image
                    fullsize_path = f"{video_fullsize_dir}/{i}.jpg"
                    height, width = frame.shape[:2]
                    max_fullsize_height = screenshot_height
                    if height > max_fullsize_height:
                        scale_ratio = max_fullsize_height / height
                        new_dimensions = (int(width * scale_ratio), max_fullsize_height)
                        fullsize_frame = cv2.resize(frame, new_dimensions, interpolation=cv2.INTER_AREA)
                    else:
                        fullsize_frame = frame
                    cv2.imwrite(fullsize_path, fullsize_frame)
                    
                    # Save thumbnail
                    thumbnail_path = f"{video_thumbnails_dir}/{i}.jpg"
                    thumbnail_width = min(240, fullsize_frame.shape[1])
                    thumbnail_height = max(
                        1,
                        round(fullsize_frame.shape[0] * thumbnail_width / fullsize_frame.shape[1])
                    )
                    thumbnail_frame = cv2.resize(
                        fullsize_frame,
                        (thumbnail_width, thumbnail_height),
                        interpolation=cv2.INTER_AREA
                    )
                    cv2.imwrite(thumbnail_path, thumbnail_frame)
                    
                    print(f"Generated thumbnail and fullsize image for scene {i}")
                    
                scene_record = {
                    "timestamp": f"{minutes:02d}:{seconds:02d}",
                    "time_seconds": timestamp,
                    "image_time_seconds": round(image_time, 3),
                    "duration": (
                        timestamps[i + 1] - timestamp
                        if i + 1 < len(timestamps)
                        else max(0, duration_seconds - timestamp)
                    ),
                    "thumbnail": f"/thumbnails/{video_id}/{i}.jpg",
                    "fullsize": f"/fullsize_images/{video_id}/{i}.jpg"
                }
                if ignore_regions:
                    scene_record["ignore_regions"] = ignore_regions
                scene_changes.append(scene_record)
            
        cap.release()
        return scene_changes

    async def process_scene_images(self, video_id: str):
        """Queue scene images for YOLO processing and wait for completion."""
        from .ocr_processor import OCRProcessor

        scene_path = str(SCENES_DIR / f"{video_id}.json")
        if not os.path.exists(scene_path):
            return

        try:
            with open(scene_path, 'r') as f:
                scenes = json.load(f)

            ocr_processor = OCRProcessor()

            for i, scene in enumerate(scenes):
                if "fullsize" in scene:
                    image_path = str(FULLSIZE_IMAGES_DIR / video_id / f"{i}.jpg")
                    if os.path.exists(image_path):
                        await ocr_processor.queue_yolo_task(video_id, i, image_path, scene_path)
                        print(f"Queued image {image_path} for YOLO processing")

            await ocr_processor.wait_for_completion()
            print(f"Completed YOLO and OCR processing for video {video_id}")

        except Exception as e:
            print(f"Error processing scene images: {str(e)}")