import json
import multiprocessing
import os
import queue
import random
import shutil
import threading
import time
import traceback
from collections import deque
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import torch
from PyQt6.QtCore import pyqtSignal
from loguru import logger
from ultralytics import YOLO

from Module.mouse_trajectory.paths import (
    DEFAULT_BOX_MODEL_PATH,
    DEFAULT_GRID_JSON_PATH,
    DEFAULT_IMAGE_REGISTRATION_JSON_PATH,
    DEFAULT_INSTRUMENT_AREA_JSON_PATH,
    DEFAULT_MOUSE_MODEL_PATH,
    DEFAULT_XY_MODEL_PATH,
    DEFAULT_XY_MOUSE_MODEL_PATH,
    DEFAULT_XY_SAM_MODEL_PATH,
    DEFAULT_REFERENCE_IMAGE_PATH,
    EXPORT_DIR,
    PROJECT_ROOT,
    create_experiment_export_dir,
    get_cage_annotated_history_dir,
    get_cage_annotated_latest_dir,
    get_cage_mouse_candidates_dir,
    get_cage_mouse_history_dir,
    get_cage_mouse_latest_dir,
    get_cage_mouse_selected_dir,
    get_cage_segmentation_dir,
    get_cage_data_dir,
    get_cage_export_dir,
    get_cage_plots_dir,
)
from Module.mouse_trajectory.service.e2_xy_predictor import E2XYPredictor
from Module.mouse_trajectory.utils.dlc_kmeans import select_dlc_kmeans_frames
from Module.mouse_trajectory.trajectory_tuning import (
    DEFAULT_TRAJECTORY_TUNING,
    TrajectoryTemporalStabilizer,
    load_trajectory_tuning,
    normalize_trajectory_tuning,
    save_trajectory_tuning,
)
from Module.mouse_trajectory.service.auto_mouse_trajectory import (
    CAL,
    BoxCorners,
    DetectionBox,
    HeadlessCalibration,
    append_csv,
    best_box_from_result,
    build_row,
    extract_box_corners,
    map_topdown_polygon_to_physical,
    mean_corner_distance,
    order_corners,
    parse_grid_json,
    parse_image_registration_json,
    parse_topdown_instrument_polygons,
    render_annotation_image,
    run_yolo_batch,
    run_yolo_single,
    save_csv,
    save_plots,
    solve_mouse_location,
)
from public.config_class.global_setting import global_setting
from public.util.camera_resolution import visible_image_saving_enabled
from public.entity.MyQThread import MyQThread


_OUTPUT_WRITE_LOCK = threading.RLock()
_RUNTIME_DIAGNOSTIC_DROP_LOCK = threading.Lock()
_runtime_diagnostics_dropped = 0
from public.util.time_util import time_util


def _serialize_detection_box(mouse_box: DetectionBox | None) -> dict[str, Any] | None:
    if mouse_box is None:
        return None
    return {
        "xyxy": [float(value) for value in mouse_box.xyxy],
        "conf": float(mouse_box.conf),
        "cls": float(mouse_box.cls),
    }


def _serialize_corners(corners: BoxCorners | None) -> list[dict[str, Any]] | None:
    if corners is None:
        return None
    return [{"x": float(point["x"]), "y": float(point["y"])} for point in corners.corners]


def _as_config_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


class MouseTrajectoryThread(MyQThread):
    trajectory_ready = pyqtSignal(dict)

    def __init__(self):
        super().__init__(name="mouse_trajectory_thread")
        self.export_root: Path | None = None
        self.pending_frames: deque[tuple[int, dict[str, Any]]] = deque()
        self.pending_frame_keys: set[tuple[int, int]] = set()
        self.pending_file_keys: set[tuple[int, str]] = set()
        self.processed_file_keys: set[tuple[int, str]] = set()
        self.pending_lock = threading.RLock()
        self.reserved_cages: set[int] = set()
        self.inflight_frame_counts_by_cage: dict[int, int] = {}
        self.inflight_since_by_cage: dict[int, float] = {}
        self.stale_inflight_logged_by_cage: set[int] = set()
        self.last_claimed_frame_versions: dict[int, tuple[int, int]] = {}
        self.last_processed_frame_versions: dict[int, tuple[int, int]] = {}
        self.fixed_corners_by_cage: dict[int, BoxCorners] = {}
        # Normalized manual cage-frame points saved by the calibration UI.
        # They must take precedence over automatic cage-frame detection.
        self.manual_cage_calibrations: dict[int, dict[str, Any]] = {}
        self.previous_corners_by_cage: dict[int, list[dict[str, Any]]] = {}
        self.window_rows_by_cage: dict[int, list[dict[str, Any]]] = {}
        self.active_window_index_by_cage: dict[int, int] = {}
        self.total_plot_rows_by_cage: dict[int, list[dict[str, Any]]] = {}
        self.latest_plot_row_by_cage: dict[int, dict[str, Any]] = {}
        self.last_total_plot_sample_timestamp_by_cage: dict[int, float] = {}
        self.total_plot_sample_interval_by_cage: dict[int, float] = {}
        self.plot_window_drop_count_by_cage: dict[int, int] = {}
        self.shift_logs: dict[int, list[dict[str, Any]]] = {}
        self.latest_plot_paths: dict[int, dict[str, str]] = {}
        self.latest_plot_title_by_cage: dict[int, str] = {}
        self.plot_state_lock = threading.RLock()
        self.plot_revision_by_cage: dict[int, int] = {}
        self.last_output_flush_by_cage: dict[int, float] = {}
        self.persisted_row_count_by_cage: dict[int, int] = {}
        self.persisted_csv_row_count_by_cage: dict[int, int] = {}
        self.persisted_jsonl_row_count_by_cage: dict[int, int] = {}
        self.unflushed_rows_by_cage: dict[int, list[dict[str, Any]]] = {}
        self.output_buffer_drop_count_by_cage: dict[int, int] = {}
        self.ok_frame_count_by_cage: dict[int, int] = {}
        self.runtime_flush_lock = threading.RLock()
        self.first_timestamp_by_cage: dict[int, float] = {}
        self.last_plotted_window_by_cage: dict[int, int] = {}
        self.processed_frame_count = 0
        self.processed_frame_count_by_cage: dict[int, int] = {}
        self.dropped_frame_count_by_cage: dict[int, int] = {}
        self.total_dropped_frame_count = 0
        self.busy_skip_count_by_cage: dict[int, int] = {}
        self.source_frame_drop_count_by_cage: dict[int, int] = {}
        self.stale_frame_count_by_cage: dict[int, int] = {}
        self.duplicate_frame_count_by_cage: dict[int, int] = {}
        self.queue_drop_count_by_cage: dict[int, int] = {}
        self.latest_frame_age_ms_by_cage: dict[int, float] = {}
        self.latest_shared_read_ms_by_cage: dict[int, float] = {}
        self.last_capture_timestamp_by_cage: dict[int, float] = {}
        self.batch_size_history: deque[int] = deque(maxlen=120)
        self.processing_started_at = time.time()
        self.processing_started_at_by_cage: dict[int, float] = {}
        self.accepting_frames = True
        self.finish_after_drain = False
        self.final_outputs_done = False
        self.mouse_annotated_jpg_quality = 75
        self.annotated_save_interval_seconds = 1.0
        self.annotated_output_size = (640, 360)
        self.last_annotated_schedule_by_cage: dict[int, float] = {}
        self.last_annotated_save_by_cage: dict[int, float] = {}
        self.latest_annotated_path_by_cage: dict[int, Path] = {}
        self.annotated_history_retention_seconds = 300.0
        self.annotated_history_cleanup_interval_seconds = 60.0
        self.mouse_image_dlc_kmeans_enabled = False
        self.mouse_image_save_interval_seconds = 0.0
        self.mouse_image_jpg_quality = 95
        self.mouse_image_target_count = 50
        self.mouse_image_collection_interval_seconds = 3600.0
        self.mouse_image_candidate_limit = 2000
        self.mouse_image_cluster_resize_width = 30
        self.mouse_image_cluster_color = False
        self.mouse_image_kmeans_max_iter = 50
        self.mouse_image_random_seed = 0
        self.mouse_image_keep_candidates = False
        self.mouse_collection_anchor_timestamp = 0.0
        self.mouse_collection_window_start_by_cage: dict[int, float] = {}
        self.mouse_collection_window_index_by_cage: dict[int, int] = {}
        self.mouse_candidate_seen_count_by_cage: dict[int, int] = {}
        self.mouse_candidate_rng_by_cage: dict[int, random.Random] = {}
        self.last_mouse_image_schedule_by_cage: dict[int, float] = {}
        self.last_mouse_image_save_by_cage: dict[int, float] = {}
        self.latest_mouse_image_path_by_cage: dict[int, Path] = {}
        self.latest_mouse_image_selection_by_cage: dict[int, dict[str, Any]] = {}
        self.tuning_lock = threading.RLock()
        self.tuning_config_path = PROJECT_ROOT / "config" / "mouse_trajectory_tuning.json"
        self.runtime_tuning = normalize_trajectory_tuning(DEFAULT_TRAJECTORY_TUNING)
        self.pending_runtime_tuning_overrides: dict[str, Any] = {}
        self.tuning_revision = 0
        self.tuning_history: list[dict[str, Any]] = [
            {
                "revision": 0,
                "timestamp": time.time(),
                "settings": dict(self.runtime_tuning),
            }
        ]
        self.temporal_stabilizers_by_cage: dict[int, TrajectoryTemporalStabilizer] = {}
        self.last_live_plot_schedule_by_cage: dict[int, float] = {}
        self.live_preview_cage_number: int | None = None
        self.live_plot_interval_seconds = float(
            self.runtime_tuning["live_plot_interval_seconds"]
        )

        self.reference_image_path = DEFAULT_REFERENCE_IMAGE_PATH
        self.grid_json_path = DEFAULT_GRID_JSON_PATH
        self.registration_json_path = DEFAULT_IMAGE_REGISTRATION_JSON_PATH
        self.instrument_area_json_path = DEFAULT_INSTRUMENT_AREA_JSON_PATH
        self.box_model_path = DEFAULT_BOX_MODEL_PATH
        self.mouse_model_path = DEFAULT_MOUSE_MODEL_PATH
        self.xy_model_path = DEFAULT_XY_MODEL_PATH
        self.xy_mouse_model_path = DEFAULT_XY_MOUSE_MODEL_PATH
        self.xy_sam_model_path = DEFAULT_XY_SAM_MODEL_PATH
        self.xy_save_segmentation_debug = True
        self.coordinate_mode = "legacy_xyz"
        self.xy_device = "auto"
        self.xy_imgsz = 640
        self.xy_sam_imgsz = 1024
        self.xy_batch_size = 8
        self.xy_conf_mouse = 0.25
        self.xy_cage_width_mm = 180.0
        self.xy_cage_depth_mm = 360.0

        self.conf_box = 0.4
        self.conf_mouse = float(self.runtime_tuning["mouse_confidence"])
        self.imgsz = 640
        self.batch_size = 8
        self.shift_threshold_px = 10.0
        self.output_flush_interval_seconds = 10.0
        self.max_unflushed_rows_per_cage = 5000
        self.plot_window_seconds = 60.0
        self.total_plot_sample_interval_seconds = 0.5
        self.max_total_plot_points_per_cage = 20000
        self.max_pending_frames_per_cage = 1
        self.max_total_pending_frames = 8
        self.max_processing_frame_age_seconds = 0.75
        self.inflight_watchdog_seconds = 5.0
        self.yolo_fps_ema = 0.0
        self.processing_fps_ema = 0.0
        self.processing_fps_ema_alpha = 0.1
        self.yolo_fps_safety_factor = 0.85
        self.recommended_submit_fps = 0.0
        self.last_submit_fps_adjustment_monotonic = 0.0
        self.submit_fps_adjustment_interval_seconds = 1.0
        self.submit_fps_rise_factor = 1.15
        self.submit_fps_fall_factor = 0.60
        self.minimum_submit_fps_per_cage = 0.1
        self.torch_num_threads = 4
        self.torch_num_interop_threads = 1
        self.opencv_num_threads = 1
        self.max_pending_plot_jobs = 8
        self.runtime_stats_log_interval_seconds = 5.0
        self.last_runtime_stats_log_monotonic = time.monotonic()
        self.last_active_cage_count = 0
        self.last_target_submit_fps = 10.0
        self.stage_timing_lock = threading.Lock()
        self.stage_timings: dict[str, dict[str, Any]] = {}
        self.last_batch_debug_log_monotonic = time.monotonic()
        self.batch_debug_count = 0
        self.batch_debug_frame_count = 0
        self.async_job_lock = threading.RLock()
        self.async_jobs: dict[tuple[Any, ...], Future] = {}
        self.output_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="mouse_trajectory_output",
        )
        self.preview_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="mouse_trajectory_preview",
        )
        # Bound queued full-resolution mask images so prolonged disk stalls do
        # not consume unbounded memory. Waiting here preserves every mask from
        # a frame that actually reached E2 XY inference.
        self.segmentation_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="mouse_trajectory_segmentation",
        )
        self.segmentation_write_slots = threading.BoundedSemaphore(16)
        self.plot_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="mouse_trajectory_plot",
        )
        self.async_executors_shutdown = False
        self.finalize_lock = threading.Lock()

        self.solver: HeadlessCalibration | None = None
        self.static_registration: dict[str, Any] | None = None
        self.instrument_polygon_img = None
        self.instrument_polygon_phys = None
        self.box_model: YOLO | None = None
        self.mouse_model: YOLO | None = None
        self.xy_predictor: E2XYPredictor | None = None
        self.e2_cage_corners_by_cage: dict[int, BoxCorners] = {}
        self.ref_corners: BoxCorners | None = None
        self.last_cleanup_time = time.time()

    @staticmethod
    def _build_model(model_path: Path | str, task: str) -> YOLO:
        return YOLO(str(model_path), task=task)

    def _is_e2_xy_mode(self) -> bool:
        return self.coordinate_mode == "e2_xy"

    def _apply_tuning_to_solver(self) -> None:
        solver = self.solver
        if solver is None:
            return
        with self.tuning_lock:
            tuning = dict(self.runtime_tuning)
        solver.y_size_fusion_weight = float(tuning["bbox_size_weight"])
        solver.y_center_fusion_weight = float(tuning["volume_center_weight"])
        solver.y_bottom_fusion_weight = float(tuning["bottom_grid_weight"])
        solver.y_bottom_fusion_far_weight = float(tuning["bottom_grid_far_weight"])
        solver.y_center_disagreement_max_delta = float(
            tuning["center_disagreement_mm"]
        )
        solver.y_bottom_acceptance_max_delta = float(tuning["bottom_acceptance_mm"])
        solver.bbox_scale_near_px = float(tuning["bbox_scale_near_px"])
        solver.bbox_scale_mid_px = float(tuning["bbox_scale_mid_px"])
        solver.bbox_scale_far_px = float(tuning["bbox_scale_far_px"])
        solver.nominal_ground_center_height_mm = float(
            tuning["nominal_ground_center_height_mm"]
        )
        solver.ground_center_acceptance_px = float(tuning["ground_center_acceptance_px"])
        solver.ground_y_anchor_weight = float(tuning["ground_y_anchor_weight"])
        solver.ground_y_anchor_max_volume_z_mm = float(
            tuning["ground_y_anchor_max_volume_z_mm"]
        )
        solver.ground_y_support_max_pixel_error_px = float(
            tuning["ground_y_support_max_pixel_error_px"]
        )
        solver.ground_contact_margin_mm = float(tuning["ground_contact_margin_mm"])
        solver.front_contact_threshold_mm = float(tuning["front_contact_threshold_mm"])
        solver.front_x_anchor_threshold_mm = float(tuning["front_x_anchor_threshold_mm"])
        solver.front_x_boundary_overrun_mm = float(tuning["front_x_boundary_overrun_mm"])

    def get_runtime_tuning(self) -> dict[str, Any]:
        with self.tuning_lock:
            return dict(self.runtime_tuning)

    def get_tuning_history(self) -> list[dict[str, Any]]:
        with self.tuning_lock:
            return [
                {
                    "revision": int(item.get("revision", 0)),
                    "timestamp": float(item.get("timestamp", 0.0)),
                    "settings": dict(item.get("settings") or {}),
                }
                for item in self.tuning_history
            ]

    def set_live_preview_cage(self, cage_number: int | None) -> None:
        with self.tuning_lock:
            self.live_preview_cage_number = (
                int(cage_number) if cage_number is not None else None
            )

    # Backward-compatible names used by the existing monitor-camera page.
    def set_preview_cage_number(self, cage_number: int | None) -> None:
        self.set_live_preview_cage(cage_number)

    def apply_trajectory_tuning(self, values: dict[str, Any]) -> dict[str, Any]:
        return self.update_runtime_tuning(values)
    def update_runtime_tuning(
        self,
        values: dict[str, Any],
        *,
        reset_temporal: bool = True,
    ) -> dict[str, Any]:
        with self.tuning_lock:
            previous = dict(self.runtime_tuning)
            merged = dict(self.runtime_tuning)
            merged.update(dict(values or {}))
            normalized = normalize_trajectory_tuning(merged)
            changed = normalized != previous
            self.runtime_tuning = normalized
            self.pending_runtime_tuning_overrides.update(dict(values or {}))
            self.conf_mouse = float(normalized["mouse_confidence"])
            self.live_plot_interval_seconds = float(
                normalized["live_plot_interval_seconds"]
            )
            if changed:
                self.tuning_revision += 1
                self.tuning_history.append(
                    {
                        "revision": self.tuning_revision,
                        "timestamp": time.time(),
                        "settings": dict(normalized),
                    }
                )
        self._apply_tuning_to_solver()
        if changed and reset_temporal:
            for stabilizer in self.temporal_stabilizers_by_cage.values():
                stabilizer.reset()
        logger.info(
            "mouse trajectory runtime tuning applied: "
            f"mouse_conf={normalized['mouse_confidence']:.2f}, "
            f"weights={normalized['bbox_size_weight']:.3f}/"
            f"{normalized['volume_center_weight']:.3f}/"
            f"{normalized['bottom_grid_weight']:.3f}, "
            f"temporal={normalized['temporal_enabled']}"
        )
        return dict(normalized)

    def save_runtime_tuning(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        if values is not None:
            normalized = self.update_runtime_tuning(values)
        else:
            normalized = self.get_runtime_tuning()
        saved = save_trajectory_tuning(self.tuning_config_path, normalized)
        logger.info(f"mouse trajectory tuning saved: {self.tuning_config_path}")
        return saved

    def restore_recommended_tuning(self) -> dict[str, Any]:
        return self.update_runtime_tuning(dict(DEFAULT_TRAJECTORY_TUNING))

    def _stabilize_trajectory_row(self, cage_number: int, row: dict[str, Any]) -> None:
        with self.tuning_lock:
            tuning = dict(self.runtime_tuning)
        stabilizer = self.temporal_stabilizers_by_cage.setdefault(
            int(cage_number),
            TrajectoryTemporalStabilizer(),
        )
        stabilizer.apply(row, tuning)

    def _build_trajectory_diagnostics(
        self,
        row: dict[str, Any],
        mouse_box: DetectionBox | None,
    ) -> dict[str, Any]:
        with self.tuning_lock:
            tuning = dict(self.runtime_tuning)
        return {
            "rawX": row.get("rawX", row.get("X")),
            "rawY": row.get("rawY", row.get("Y")),
            "rawZ": row.get("rawZ", row.get("Z")),
            "filteredX": row.get("X"),
            "filteredY": row.get("Y"),
            "filteredZ": row.get("Z"),
            "bboxSizeY": row.get("runSizeDepthY"),
            "groundCenterY": row.get("groundCenterY"),
            "volumeCenterY": row.get("volumeCenterY"),
            "volumeCenterZ": row.get("volumeCenterZ"),
            "projectedHeight": row.get("projectedHeightAtMeasurement", row.get("projectedHeight")),
            "bottomGridX": row.get("bottomGridX"),
            "bottomGridY": row.get("bottomGridY"),
            "bottomGridRawX": row.get("bottomGridRawX"),
            "bottomGridRawY": row.get("bottomGridRawY"),
            "effectiveWeights": {
                "bboxSize": row.get("dynamicBBoxWeight", row.get("fusionBBoxWeight")),
                "volumeCenter": row.get("dynamicCenterWeight", row.get("fusionCenterWeight")),
                "bottomGrid": row.get("fusionBottomWeight"),
                "dynamicBottomGrid": row.get("dynamicBottomWeight"),
                "frontContact": row.get("dynamicFrontContactWeight"),
                "temporalPrior": row.get("dynamicPriorWeight"),
            },
            "mouseConfidence": float(mouse_box.conf) if mouse_box else None,
            "bboxWidth": row.get("mouseBoxWidth"),
            "bboxHeight": row.get("mouseBoxHeight"),
            "bboxArea": row.get("mouseBoxArea"),
            "medianX": row.get("medianX"),
            "medianY": row.get("medianY"),
            "medianZ": row.get("medianZ"),
            "filterAlpha": row.get("trajectoryFilterAlpha"),
            "heightAlpha": row.get("trajectoryHeightAlpha"),
            "jumpRejected": row.get("trajectoryJumpRejected", False),
            "poseChangeDetected": row.get("poseChangeDetected", False),
            "climbingMode": row.get("climbingMode", False),
            "groundedMode": row.get("groundedMode", False),
            "groundContactValid": row.get("groundContactValid", False),
            "groundContactXWeight": row.get("groundContactXWeight"),
            "frontContactDetected": row.get("frontContactDetected", False),
            "frontYScaleFactor": row.get("frontYScaleFactor", 1.0),
            "frontXStretchFactor": row.get("frontXStretchFactor", 1.0),
            "bboxCenterMotionPx": row.get("bboxCenterMotionPx"),
            "bboxLogGeometryChange": row.get("bboxLogGeometryChange"),
            "bboxLogAspectChange": row.get("bboxLogAspectChange"),
            "measurementX": row.get("measurementX"),
            "measurementY": row.get("measurementY"),
            "measurementZ": row.get("measurementZ"),
            "dynamicFrontContactWeight": row.get("dynamicFrontContactWeight"),
            "planarSpeed": row.get("trajectoryPlanarSpeed"),
            "tuningRevision": row.get("tuningRevision"),
            "tuning": tuning,
        }

    def _record_stage_timing(
        self,
        stage_name: str,
        elapsed_ms: float,
        sample_count: int = 1,
    ):
        sample_count = max(int(sample_count), 1)
        elapsed_ms = max(float(elapsed_ms), 0.0)
        current_thread_name = threading.current_thread().name
        if current_thread_name.startswith("Dummy-"):
            current_thread_name = self.name
        stage_key = f"{current_thread_name}|{stage_name}"
        with self.stage_timing_lock:
            stage = self.stage_timings.setdefault(
                stage_key,
                {
                    "stage_name": str(stage_name),
                    "thread_name": current_thread_name,
                    "total_ms": 0.0,
                    "count": 0.0,
                    "max_ms": 0.0,
                },
            )
            stage["total_ms"] += elapsed_ms * sample_count
            stage["count"] += sample_count
            stage["max_ms"] = max(stage["max_ms"], elapsed_ms)

    def _take_stage_timing_snapshot(self) -> dict[str, dict[str, Any]]:
        with self.stage_timing_lock:
            snapshot = self.stage_timings
            self.stage_timings = {}
        return snapshot

    def _record_ultralytics_speed(self, results: list[Any]):
        for result in results:
            speed = getattr(result, "speed", None)
            if not isinstance(speed, dict):
                continue
            for source_name, stage_name in (
                ("preprocess", "yolo_preprocess"),
                ("inference", "yolo_inference"),
                ("postprocess", "yolo_postprocess"),
            ):
                value = speed.get(source_name)
                if value is not None:
                    self._record_stage_timing(stage_name, float(value))

    @staticmethod
    def _frame_version(frame_payload: dict[str, Any]) -> tuple[int, int]:
        frame_sequence = int(
            frame_payload.get("frame_sequence", frame_payload.get("frame_id", 0)) or 0
        )
        camera_session_id = int(frame_payload.get("camera_session_id", 0) or 0)
        if camera_session_id > 0:
            return camera_session_id, frame_sequence
        timestamp = float(frame_payload.get("timestamp", 0.0) or 0.0)
        return int(timestamp * 1_000_000_000), frame_sequence

    @staticmethod
    def _is_stale_frame_version(
        frame_version: tuple[int, int],
        previous_version: tuple[int, int] | None,
    ) -> bool:
        return (
            previous_version is not None
            and frame_version[0] == previous_version[0]
            and frame_version[1] <= previous_version[1]
        )

    def before_Runing_work(self):
        self._load_runtime_config()

        self._start_new_export_root()
        self._prepare_runtime()

    def _start_new_export_root(self):
        self.export_root = create_experiment_export_dir()
        self.mouse_collection_anchor_timestamp = time.time()
        self.mouse_collection_window_start_by_cage.clear()
        self.mouse_collection_window_index_by_cage.clear()
        self.mouse_candidate_seen_count_by_cage.clear()
        self.mouse_candidate_rng_by_cage.clear()
        self.last_mouse_image_schedule_by_cage.clear()
        self.last_mouse_image_save_by_cage.clear()
        self.latest_mouse_image_path_by_cage.clear()
        self.latest_mouse_image_selection_by_cage.clear()
        logger.info(f"mouse trajectory experiment export root: {self.export_root}")

    def _require_export_root(self) -> Path:
        if self.export_root is None:
            self._start_new_export_root()
        return self.export_root

    def _get_cage_export_dir(self, cage_number: int) -> Path:
        return get_cage_export_dir(cage_number, export_root=self._require_export_root())

    def _get_cage_data_dir(self, cage_number: int) -> Path:
        return get_cage_data_dir(cage_number, export_root=self._require_export_root())

    def _get_cage_plots_dir(self, cage_number: int) -> Path:
        return get_cage_plots_dir(cage_number, export_root=self._require_export_root())

    def _get_cage_annotated_latest_dir(self, cage_number: int) -> Path:
        return get_cage_annotated_latest_dir(
            cage_number,
            export_root=self._require_export_root(),
        )

    def _get_cage_annotated_history_dir(self, cage_number: int) -> Path:
        return get_cage_annotated_history_dir(
            cage_number,
            export_root=self._require_export_root(),
        )

    def _get_cage_mouse_candidates_dir(self, cage_number: int) -> Path:
        return get_cage_mouse_candidates_dir(
            cage_number,
            export_root=self._require_export_root(),
        )

    def _get_cage_mouse_latest_dir(self, cage_number: int) -> Path:
        return get_cage_mouse_latest_dir(
            cage_number,
            export_root=self._require_export_root(),
        )

    def _get_cage_mouse_history_dir(self, cage_number: int) -> Path:
        return get_cage_mouse_history_dir(
            cage_number,
            export_root=self._require_export_root(),
        )

    def _get_cage_mouse_selected_dir(self, cage_number: int) -> Path:
        return get_cage_mouse_selected_dir(
            cage_number,
            export_root=self._require_export_root(),
        )

    def _get_cage_segmentation_dir(self, cage_number: int) -> Path:
        return get_cage_segmentation_dir(
            cage_number,
            export_root=self._require_export_root(),
        )

    @staticmethod
    def _frame_size(source_frame: Any) -> tuple[int, int] | None:
        try:
            height, width = source_frame.shape[:2]
            if int(width) > 0 and int(height) > 0:
                return int(width), int(height)
        except (AttributeError, TypeError, ValueError):
            pass
        return None

    @staticmethod
    def _points_to_box_corners(
        points: Any,
        frame_size: tuple[int, int],
        source: str,
    ) -> BoxCorners | None:
        width, height = frame_size
        if not isinstance(points, (list, tuple)) or len(points) != 4:
            return None
        corners: list[dict[str, float]] = []
        try:
            for point in points:
                x, y = point
                corners.append(
                    {
                        "x": float(x) * width,
                        "y": float(y) * height,
                    }
                )
        except (TypeError, ValueError):
            return None
        try:
            ordered = order_corners(
                [[point["x"], point["y"]] for point in corners]
            )
        except (TypeError, ValueError):
            return None
        return BoxCorners(ordered, 1.0, source)

    def _load_manual_cage_calibrations(self) -> None:
        setting = global_setting.get_setting("experiment_setting", None)
        data = (
            getattr(setting, "channel_data_config", {})
            if setting is not None
            else {}
        )
        if not isinstance(data, dict):
            data = {}

        persisted = global_setting.get_setting("cage_frame_calibrations", {})
        if isinstance(persisted, dict):
            for channel, value in persisted.items():
                key = str(channel)
                data.setdefault(key, {})
                if (
                    isinstance(data[key], dict)
                    and "cage_frame_calibration" not in data[key]
                ):
                    data[key]["cage_frame_calibration"] = value

        self.manual_cage_calibrations.clear()
        for channel, channel_data in data.items():
            if not isinstance(channel_data, dict):
                continue
            calibration = channel_data.get("cage_frame_calibration")
            if not isinstance(calibration, dict):
                continue
            points = calibration.get(
                "points_normalized",
                calibration.get("points"),
            )
            try:
                parsed = [
                    [float(point[0]), float(point[1])] for point in points
                ]
                if len(parsed) != 4:
                    continue
                ordered = order_corners(parsed)
                self.manual_cage_calibrations[int(channel)] = {
                    "points_normalized": [
                        [point["x"], point["y"]] for point in ordered
                    ],
                    "source": str(
                        calibration.get("source", "manual_visible_light")
                    ),
                }
            except (TypeError, ValueError, IndexError):
                continue

    def set_manual_cage_corners(
        self,
        cage_number: int,
        points: Any,
        frame_size: tuple[int, int],
        *,
        source: str = "manual_visible_light",
    ) -> bool:
        """Apply four user-selected visible-light corners immediately."""
        try:
            cage_number = int(cage_number)
            width, height = int(frame_size[0]), int(frame_size[1])
            if width <= 0 or height <= 0 or len(points) != 4:
                return False
            ordered = order_corners(points)
            normalized = [
                [float(point["x"]) / width, float(point["y"]) / height]
                for point in ordered
            ]
        except (TypeError, ValueError, IndexError):
            return False

        calibration = {
            "points_normalized": normalized,
            "source": str(source),
        }
        with self.pending_lock:
            self.manual_cage_calibrations[cage_number] = calibration
            corners = BoxCorners(
                [dict(point) for point in ordered],
                1.0,
                str(source),
            )
            self.fixed_corners_by_cage[cage_number] = corners
            self.previous_corners_by_cage[cage_number] = [
                dict(point) for point in corners.corners
            ]
        self._save_fixed_corners_json(
            cage_number,
            Path("manual_visible_light.jpg"),
            corners,
        )
        logger.info(
            f"manual cage frame calibration applied: cage={cage_number}, "
            f"source={source}"
        )
        return True

    def _manual_corners_for_frame(
        self,
        cage_number: int,
        source_frame: Any,
    ) -> BoxCorners | None:
        calibration = self.manual_cage_calibrations.get(int(cage_number))
        if not calibration:
            return None
        frame_size = self._frame_size(source_frame)
        if frame_size is None:
            return None
        return self._points_to_box_corners(
            calibration.get("points_normalized"),
            frame_size,
            str(calibration.get("source", "manual_visible_light")),
        )

    def _active_count_locked(self, cage_number: int | None = None) -> int:
        pending_count = self._pending_count_locked(cage_number)
        if cage_number is None:
            inflight_count = sum(self.inflight_frame_counts_by_cage.values())
            reserved_count = len(self.reserved_cages)
        else:
            cage_number = int(cage_number)
            inflight_count = self.inflight_frame_counts_by_cage.get(cage_number, 0)
            reserved_count = 1 if cage_number in self.reserved_cages else 0
        return pending_count + inflight_count + reserved_count

    def _record_busy_skip_locked(self, cage_number: int):
        cage_number = int(cage_number)
        self.busy_skip_count_by_cage[cage_number] = (
            self.busy_skip_count_by_cage.get(cage_number, 0) + 1
        )

    def record_stale_frame(self, cage_number: int):
        cage_number = int(cage_number)
        with self.pending_lock:
            self.stale_frame_count_by_cage[cage_number] = (
                self.stale_frame_count_by_cage.get(cage_number, 0) + 1
            )

    def record_duplicate_frame(self, cage_number: int):
        cage_number = int(cage_number)
        with self.pending_lock:
            self.duplicate_frame_count_by_cage[cage_number] = (
                self.duplicate_frame_count_by_cage.get(cage_number, 0) + 1
            )

    def try_reserve_cage_slot(self, cage_number: int) -> bool:
        cage_number = int(cage_number)
        with self.pending_lock:
            if not self.accepting_frames:
                return False
            if self._active_count_locked(cage_number) >= 1:
                self._record_busy_skip_locked(cage_number)
                return False
            if (
                self.max_total_pending_frames > 0
                and self._active_count_locked() >= self.max_total_pending_frames
            ):
                self._record_busy_skip_locked(cage_number)
                return False
            self.reserved_cages.add(cage_number)
            return True

    def cancel_reserved_cage_slot(self, cage_number: int):
        with self.pending_lock:
            self.reserved_cages.discard(int(cage_number))

    def submit_reserved_frame(self, cage_number: int, frame_payload: dict[str, Any]) -> bool:
        cage_number = int(cage_number)
        has_frame = bool(frame_payload) and frame_payload.get("frame") is not None
        has_file = bool(frame_payload) and bool(
            frame_payload.get("file_path") or frame_payload.get("image_path")
        )
        with self.pending_lock:
            if cage_number not in self.reserved_cages:
                return False
            self.reserved_cages.discard(cage_number)
            if not self.accepting_frames or (not has_frame and not has_file):
                return False

            frame_id = int(frame_payload.get("frame_id", 0) or 0)
            frame_version = self._frame_version(frame_payload)
            frame_key = (cage_number, frame_id)
            file_key = self._payload_file_key(cage_number, frame_payload)
            if frame_id > 0 and self._is_stale_frame_version(
                frame_version,
                self.last_claimed_frame_versions.get(cage_number),
            ):
                self.duplicate_frame_count_by_cage[cage_number] = (
                    self.duplicate_frame_count_by_cage.get(cage_number, 0) + 1
                )
                return False
            if file_key is not None and (
                file_key in self.pending_file_keys or file_key in self.processed_file_keys
            ):
                self.duplicate_frame_count_by_cage[cage_number] = (
                    self.duplicate_frame_count_by_cage.get(cage_number, 0) + 1
                )
                return False

            self.pending_frames.append((cage_number, dict(frame_payload)))
            if frame_id > 0:
                self.pending_frame_keys.add(frame_key)
                self.last_claimed_frame_versions[cage_number] = frame_version
            if file_key is not None:
                self.pending_file_keys.add(file_key)
            return True

    def submit_frame(self, cage_number: int, frame_payload: dict[str, Any]) -> bool:
        if not self.accepting_frames or not frame_payload:
            return False
        has_frame = frame_payload.get("frame") is not None
        has_file = bool(frame_payload.get("file_path") or frame_payload.get("image_path"))
        if not has_frame and not has_file:
            return False
        cage_number = int(cage_number)
        frame_id = int(frame_payload.get("frame_id", 0) or 0)
        frame_version = self._frame_version(frame_payload)
        frame_key = (cage_number, frame_id)
        file_key = self._payload_file_key(cage_number, frame_payload)
        with self.pending_lock:
            if frame_id > 0 and self._is_stale_frame_version(
                frame_version,
                self.last_claimed_frame_versions.get(cage_number),
            ):
                return False
            if file_key is not None and (
                file_key in self.pending_file_keys or file_key in self.processed_file_keys
            ):
                return False

            active_for_cage = (
                self._pending_count_locked(cage_number)
                + self.inflight_frame_counts_by_cage.get(cage_number, 0)
                + (1 if cage_number in self.reserved_cages else 0)
            )
            if active_for_cage >= 1:
                inflight_since = self.inflight_since_by_cage.get(cage_number)
                if (
                    inflight_since is not None
                    and time.time() - inflight_since >= self.inflight_watchdog_seconds
                    and cage_number not in self.stale_inflight_logged_by_cage
                ):
                    logger.error(
                        f"mouse trajectory cage={cage_number} has been in-flight for "
                        f"{time.time() - inflight_since:.2f}s"
                    )
                    self.stale_inflight_logged_by_cage.add(cage_number)
                self._record_busy_skip_locked(cage_number)
                return False

            while (
                self.max_pending_frames_per_cage > 0
                and self._pending_count_locked(cage_number) >= self.max_pending_frames_per_cage
            ):
                if not self._drop_oldest_pending_locked(cage_number):
                    break
            while (
                self.max_total_pending_frames > 0
                and len(self.pending_frames) >= self.max_total_pending_frames
            ):
                if not self._drop_oldest_pending_locked():
                    break
            self.pending_frames.append((cage_number, dict(frame_payload)))
            if frame_id > 0:
                self.pending_frame_keys.add(frame_key)
                self.last_claimed_frame_versions[cage_number] = frame_version
            if file_key is not None:
                self.pending_file_keys.add(file_key)
        return True

    def submit_frames(self, cage_frame_map: dict[int, dict[str, Any]]):
        sorted_items = sorted(
            cage_frame_map.items(),
            key=lambda item: self._frame_sort_key(int(item[0]), item[1]),
        )
        for cage_number, frame_payload in sorted_items:
            self.submit_frame(cage_number, frame_payload)

    @staticmethod
    def _normalize_file_key(file_path_text: str) -> str:
        try:
            return str(Path(file_path_text).resolve()).lower()
        except OSError:
            return str(Path(file_path_text).absolute()).lower()

    def _payload_file_key(self, cage_number: int, frame_payload: dict[str, Any]) -> tuple[int, str] | None:
        file_path = frame_payload.get("file_path") or frame_payload.get("image_path")
        if not file_path:
            return None
        return int(cage_number), self._normalize_file_key(str(file_path))

    def _mark_payload_processed(self, cage_number: int, frame_payload: dict[str, Any]):
        file_key = self._payload_file_key(cage_number, frame_payload)
        if file_key is None:
            return
        with self.pending_lock:
            self.pending_file_keys.discard(file_key)
            self.processed_file_keys.add(file_key)

    def _pending_count_locked(self, cage_number: int | None = None) -> int:
        if cage_number is None:
            return len(self.pending_frames)
        return sum(1 for pending_cage, _ in self.pending_frames if int(pending_cage) == int(cage_number))

    def _drop_oldest_pending_locked(self, cage_number: int | None = None) -> bool:
        target_index = None
        for index, (pending_cage, _frame_payload) in enumerate(self.pending_frames):
            if cage_number is None or int(pending_cage) == int(cage_number):
                target_index = index
                break
        if target_index is None:
            return False

        pending_items = list(self.pending_frames)
        dropped_cage, dropped_payload = pending_items.pop(target_index)
        self.pending_frames = deque(pending_items)

        dropped_cage = int(dropped_cage)
        frame_id = int(dropped_payload.get("frame_id", 0) or 0)
        if frame_id > 0:
            self.pending_frame_keys.discard((dropped_cage, frame_id))
        file_key = self._payload_file_key(dropped_cage, dropped_payload)
        if file_key is not None:
            self.pending_file_keys.discard(file_key)
        self._record_dropped_frame_locked(dropped_cage)
        return True

    def _record_dropped_frame_locked(self, cage_number: int):
        cage_number = int(cage_number)
        self.queue_drop_count_by_cage[cage_number] = (
            self.queue_drop_count_by_cage.get(cage_number, 0) + 1
        )

    def _record_source_frame_gap(
        self,
        cage_number: int,
        frame_version: tuple[int, int],
        previous_version: tuple[int, int] | None,
    ):
        if (
            previous_version is None
            or frame_version[0] != previous_version[0]
            or frame_version[1] <= previous_version[1] + 1
        ):
            return
        gap = int(frame_version[1] - previous_version[1] - 1)
        with self.pending_lock:
            self.source_frame_drop_count_by_cage[cage_number] = (
                self.source_frame_drop_count_by_cage.get(cage_number, 0) + gap
            )
            self.dropped_frame_count_by_cage[cage_number] = (
                self.dropped_frame_count_by_cage.get(cage_number, 0) + gap
            )
            self.total_dropped_frame_count += gap

    def _trim_unflushed_rows_locked(self, cage_number: int):
        rows = self.unflushed_rows_by_cage.setdefault(int(cage_number), [])
        overflow = len(rows) - self.max_unflushed_rows_per_cage
        if overflow <= 0:
            return
        del rows[:overflow]
        cage_number = int(cage_number)
        self.output_buffer_drop_count_by_cage[cage_number] = (
            self.output_buffer_drop_count_by_cage.get(cage_number, 0) + overflow
        )

    def _append_unflushed_row(self, cage_number: int, row: dict[str, Any]):
        with self.runtime_flush_lock:
            self.unflushed_rows_by_cage.setdefault(int(cage_number), []).append(
                dict(row)
            )
            self._trim_unflushed_rows_locked(cage_number)

    def _prepend_unflushed_rows(
        self,
        cage_number: int,
        rows: list[dict[str, Any]],
    ):
        if not rows:
            return
        with self.runtime_flush_lock:
            buffered_rows = self.unflushed_rows_by_cage.setdefault(
                int(cage_number),
                [],
            )
            self.unflushed_rows_by_cage[int(cage_number)] = (
                [dict(row) for row in rows] + buffered_rows
            )
            self._trim_unflushed_rows_locked(cage_number)

    def _mark_inflight_locked(self, cage_number: int):
        cage_number = int(cage_number)
        self.inflight_frame_counts_by_cage[cage_number] = self.inflight_frame_counts_by_cage.get(cage_number, 0) + 1
        self.inflight_since_by_cage.setdefault(cage_number, time.time())

    def _mark_inflight_finished(self, cage_number: int):
        cage_number = int(cage_number)
        with self.pending_lock:
            current_count = self.inflight_frame_counts_by_cage.get(cage_number, 0)
            if current_count <= 1:
                self.inflight_frame_counts_by_cage.pop(cage_number, None)
                self.inflight_since_by_cage.pop(cage_number, None)
                self.stale_inflight_logged_by_cage.discard(cage_number)
            else:
                self.inflight_frame_counts_by_cage[cage_number] = current_count - 1

    @staticmethod
    def _load_payload_frame(frame_payload: dict[str, Any]):
        frame = frame_payload.get("frame")
        if frame is not None:
            return frame

        file_path = frame_payload.get("file_path") or frame_payload.get("image_path")
        if not file_path:
            return None

        image = cv2.imread(str(file_path))
        if image is None:
            logger.warning(f"mouse trajectory local image read failed: {file_path}")
        return image

    def dosomething(self):
        frame_items: list[tuple[int, dict[str, Any]]] = []
        try:
            self._schedule_history_cleanup_if_needed()
            active_batch_size = (
                self.xy_batch_size
                if self._is_e2_xy_mode()
                else self.batch_size
            )
            frame_items = self._pop_pending_frames(active_batch_size)
            if not frame_items:
                if self.finish_after_drain:
                    self.finalize_outputs()
                    super().stop()
                    return
                self._rollover_due_mouse_image_windows(time.time())
                time.sleep(0.03)
                return

            self.batch_size_history.append(len(frame_items))
            batch_start = time.perf_counter()
            completed_frame_count = self._process_frame_batch(frame_items)
            self._rollover_due_mouse_image_windows(time.time())
            self._record_processing_fps(
                completed_frame_count,
                time.perf_counter() - batch_start,
            )
        except Exception as error:
            logger.error(
                f"mouse trajectory batch processing failed: {error} | "
                f"{traceback.format_exc()}"
            )
        finally:
            for cage_number, _frame_payload in frame_items:
                self._mark_inflight_finished(cage_number)
            self._log_runtime_stats_if_needed()

    def request_finish_after_drain(self):
        self.accepting_frames = False
        self.finish_after_drain = True

    def stop(self):
        self.accepting_frames = False
        self._shutdown_async_executors(wait=False, cancel_pending=True)
        super().stop()

    def set_dlc_kmeans_image_saving(self, enabled: bool) -> None:
        """Switch between the existing annotated frames and DLC-KMeans images."""
        self.mouse_image_dlc_kmeans_enabled = bool(enabled)

    def finalize_outputs(self):
        with self.finalize_lock:
            if self.final_outputs_done:
                return
            try:
                self._wait_for_async_outputs()
                self._flush_all_outputs(final=True)
                self.final_outputs_done = True
            except Exception as error:
                logger.error(f"mouse trajectory final flush failed: {error}")
            finally:
                self._shutdown_async_executors(wait=True, cancel_pending=False)

    def _load_runtime_config(self):
        try:
            camera_config = global_setting.get_setting("camera_config")
            trajectory_config = {}
            if camera_config and "MOUSE_TRAJECTORY" in camera_config:
                trajectory_config = camera_config["MOUSE_TRAJECTORY"]
            requested_mode = str(
                trajectory_config.get(
                    "trajectory_coordinate_mode",
                    self.coordinate_mode,
                )
                or self.coordinate_mode
            ).strip().lower()
            if requested_mode not in {"legacy_xyz", "e2_xy"}:
                logger.warning(
                    "unknown mouse trajectory coordinate mode "
                    f"{requested_mode!r}; falling back to legacy_xyz"
                )
                requested_mode = "legacy_xyz"
            self.coordinate_mode = requested_mode
            self.xy_device = str(
                trajectory_config.get("xy_device", self.xy_device)
                or self.xy_device
            ).strip()
            self.xy_imgsz = max(
                int(
                    float(
                        trajectory_config.get(
                            "xy_detector_imgsz",
                            self.xy_imgsz,
                        )
                        or self.xy_imgsz
                    )
                ),
                32,
            )
            self.xy_batch_size = max(
                int(
                    float(
                        trajectory_config.get(
                            "xy_batch_size",
                            self.xy_batch_size,
                        )
                        or self.xy_batch_size
                    )
                ),
                1,
            )
            self.xy_conf_mouse = max(
                min(
                    float(
                        trajectory_config.get(
                            "xy_detector_conf",
                            self.xy_conf_mouse,
                        )
                        or self.xy_conf_mouse
                    ),
                    1.0,
                ),
                0.0,
            )
            self.xy_sam_imgsz = max(
                int(float(trajectory_config.get("xy_sam_imgsz", self.xy_sam_imgsz) or self.xy_sam_imgsz)),
                32,
            )
            self.xy_save_segmentation_debug = str(
                trajectory_config.get(
                    "xy_save_segmentation_debug", self.xy_save_segmentation_debug
                )
            ).strip().lower() in {"1", "true", "yes", "on"}
            self.xy_cage_width_mm = float(
                trajectory_config.get("xy_cage_width_mm", self.xy_cage_width_mm)
                or self.xy_cage_width_mm
            )
            self.xy_cage_depth_mm = float(
                trajectory_config.get("xy_cage_depth_mm", self.xy_cage_depth_mm)
                or self.xy_cage_depth_mm
            )
            self.imgsz = int(float(trajectory_config.get("yolo_imgsz", self.imgsz) or self.imgsz))
            self.batch_size = max(
                int(float(trajectory_config.get("yolo_batch_size", self.batch_size) or self.batch_size)),
                1,
            )
            self.output_flush_interval_seconds = float(
                trajectory_config.get("data_flush_interval_seconds", self.output_flush_interval_seconds)
                or self.output_flush_interval_seconds
            )
            self.max_unflushed_rows_per_cage = max(
                int(
                    float(
                        trajectory_config.get(
                            "max_unflushed_rows_per_cage",
                            self.max_unflushed_rows_per_cage,
                        )
                        or self.max_unflushed_rows_per_cage
                    )
                ),
                100,
            )
            self.plot_window_seconds = float(
                trajectory_config.get("plot_window_seconds", self.plot_window_seconds) or self.plot_window_seconds
            )
            self.total_plot_sample_interval_seconds = max(
                float(
                    trajectory_config.get(
                        "total_plot_sample_interval_seconds",
                        self.total_plot_sample_interval_seconds,
                    )
                    or self.total_plot_sample_interval_seconds
                ),
                0.05,
            )
            self.max_total_plot_points_per_cage = max(
                int(
                    float(
                        trajectory_config.get(
                            "max_total_plot_points_per_cage",
                            self.max_total_plot_points_per_cage,
                        )
                        or self.max_total_plot_points_per_cage
                    )
                ),
                1000,
            )
            self.max_pending_frames_per_cage = 1
            self.max_total_pending_frames = 8
            self.max_processing_frame_age_seconds = max(
                float(
                    trajectory_config.get(
                        "trajectory_max_age_seconds",
                        self.max_processing_frame_age_seconds,
                    )
                    or self.max_processing_frame_age_seconds
                ),
                0.05,
            )
            self.annotated_save_interval_seconds = max(
                float(
                    trajectory_config.get(
                        "annotated_save_interval_seconds",
                        self.annotated_save_interval_seconds,
                    )
                    or self.annotated_save_interval_seconds
                ),
                0.0,
            )
            annotated_output_width = max(
                int(
                    float(
                        trajectory_config.get(
                            "annotated_output_width",
                            self.annotated_output_size[0],
                        )
                        or self.annotated_output_size[0]
                    )
                ),
                1,
            )
            annotated_output_height = max(
                int(
                    float(
                        trajectory_config.get(
                            "annotated_output_height",
                            self.annotated_output_size[1],
                        )
                        or self.annotated_output_size[1]
                    )
                ),
                1,
            )
            self.annotated_output_size = (
                annotated_output_width,
                annotated_output_height,
            )
            self.mouse_annotated_jpg_quality = max(
                1,
                min(
                    100,
                    int(
                        float(
                            trajectory_config.get(
                                "annotated_jpg_quality",
                                self.mouse_annotated_jpg_quality,
                            )
                            or self.mouse_annotated_jpg_quality
                        )
                    ),
                ),
            )
            self.annotated_history_retention_seconds = float(
                trajectory_config.get(
                    "annotated_history_retention_seconds",
                    self.annotated_history_retention_seconds,
                )
                or self.annotated_history_retention_seconds
            )
            self.annotated_history_cleanup_interval_seconds = float(
                trajectory_config.get(
                    "annotated_history_cleanup_interval_seconds",
                    self.annotated_history_cleanup_interval_seconds,
                )
                or self.annotated_history_cleanup_interval_seconds
            )
            self.mouse_image_dlc_kmeans_enabled = _as_config_bool(
                trajectory_config.get(
                    "mouse_image_dlc_kmeans_enabled",
                    self.mouse_image_dlc_kmeans_enabled,
                ),
                self.mouse_image_dlc_kmeans_enabled,
            )
            self.mouse_image_save_interval_seconds = max(
                float(
                    trajectory_config.get(
                        "mouse_image_save_interval_seconds",
                        self.mouse_image_save_interval_seconds,
                    )
                    or 0.0
                ),
                0.0,
            )
            self.mouse_image_jpg_quality = max(
                1,
                min(
                    100,
                    int(
                        float(
                            trajectory_config.get(
                                "mouse_image_jpg_quality",
                                self.mouse_image_jpg_quality,
                            )
                            or self.mouse_image_jpg_quality
                        )
                    ),
                ),
            )
            self.mouse_image_target_count = max(
                int(float(trajectory_config.get("mouse_image_target_count", self.mouse_image_target_count) or self.mouse_image_target_count)),
                1,
            )
            self.mouse_image_collection_interval_seconds = max(
                float(
                    trajectory_config.get(
                        "mouse_image_collection_interval_seconds",
                        self.mouse_image_collection_interval_seconds,
                    )
                    or self.mouse_image_collection_interval_seconds
                ),
                1.0,
            )
            self.mouse_image_candidate_limit = max(
                int(float(trajectory_config.get("mouse_image_candidate_limit", self.mouse_image_candidate_limit) or self.mouse_image_candidate_limit)),
                self.mouse_image_target_count,
            )
            self.mouse_image_cluster_resize_width = max(
                int(float(trajectory_config.get("mouse_image_cluster_resize_width", self.mouse_image_cluster_resize_width) or self.mouse_image_cluster_resize_width)),
                1,
            )
            self.mouse_image_cluster_color = _as_config_bool(
                trajectory_config.get("mouse_image_cluster_color", self.mouse_image_cluster_color),
                self.mouse_image_cluster_color,
            )
            self.mouse_image_kmeans_max_iter = max(
                int(float(trajectory_config.get("mouse_image_kmeans_max_iter", self.mouse_image_kmeans_max_iter) or self.mouse_image_kmeans_max_iter)),
                1,
            )
            self.mouse_image_random_seed = int(
                float(trajectory_config.get("mouse_image_random_seed", self.mouse_image_random_seed) or 0)
            )
            self.mouse_image_keep_candidates = _as_config_bool(
                trajectory_config.get("mouse_image_keep_candidates", self.mouse_image_keep_candidates),
                self.mouse_image_keep_candidates,
            )
            self.yolo_fps_safety_factor = max(
                min(
                    float(
                        trajectory_config.get(
                            "yolo_fps_safety_factor",
                            self.yolo_fps_safety_factor,
                        )
                        or self.yolo_fps_safety_factor
                    ),
                    1.0,
                ),
                0.1,
            )
            self.processing_fps_ema_alpha = max(
                min(
                    float(
                        trajectory_config.get(
                            "processing_fps_ema_alpha",
                            self.processing_fps_ema_alpha,
                        )
                        or self.processing_fps_ema_alpha
                    ),
                    1.0,
                ),
                0.01,
            )
            self.submit_fps_adjustment_interval_seconds = max(
                float(
                    trajectory_config.get(
                        "submit_fps_adjustment_interval_seconds",
                        self.submit_fps_adjustment_interval_seconds,
                    )
                    or self.submit_fps_adjustment_interval_seconds
                ),
                0.1,
            )
            self.minimum_submit_fps_per_cage = max(
                float(
                    trajectory_config.get(
                        "minimum_submit_fps_per_cage",
                        self.minimum_submit_fps_per_cage,
                    )
                    or self.minimum_submit_fps_per_cage
                ),
                0.01,
            )
            self.torch_num_threads = max(
                int(
                    float(
                        trajectory_config.get(
                            "torch_num_threads",
                            self.torch_num_threads,
                        )
                        or self.torch_num_threads
                    )
                ),
                1,
            )
            self.torch_num_interop_threads = max(
                int(
                    float(
                        trajectory_config.get(
                            "torch_num_interop_threads",
                            self.torch_num_interop_threads,
                        )
                        or self.torch_num_interop_threads
                    )
                ),
                1,
            )
            self.opencv_num_threads = max(
                int(
                    float(
                        trajectory_config.get(
                            "opencv_num_threads",
                            self.opencv_num_threads,
                        )
                        or self.opencv_num_threads
                    )
                ),
                1,
            )
            self.max_pending_plot_jobs = max(
                int(
                    float(
                        trajectory_config.get(
                            "max_pending_plot_jobs",
                            self.max_pending_plot_jobs,
                        )
                        or self.max_pending_plot_jobs
                    )
                ),
                1,
            )
            self.runtime_stats_log_interval_seconds = max(
                float(
                    trajectory_config.get(
                        "trajectory_stats_log_interval_seconds",
                        self.runtime_stats_log_interval_seconds,
                    )
                    or 0
                ),
                0.0,
            )

            tuning_values = dict(self.runtime_tuning)
            for tuning_key in DEFAULT_TRAJECTORY_TUNING:
                if tuning_key in trajectory_config:
                    tuning_values[tuning_key] = trajectory_config.get(tuning_key)
            if self.tuning_config_path.exists():
                tuning_values.update(load_trajectory_tuning(self.tuning_config_path))
            with self.tuning_lock:
                tuning_values.update(self.pending_runtime_tuning_overrides)
                self.runtime_tuning = normalize_trajectory_tuning(tuning_values)
                self.conf_mouse = float(self.runtime_tuning["mouse_confidence"])
                self.live_plot_interval_seconds = float(
                    self.runtime_tuning["live_plot_interval_seconds"]
                )
                self.tuning_revision = 0
                self.tuning_history = [
                    {
                        "revision": 0,
                        "timestamp": time.time(),
                        "settings": dict(self.runtime_tuning),
                    }
                ]
        except Exception as error:
            logger.warning(f"load mouse trajectory runtime config failed, use defaults: {error}")

    def _pop_pending_frame(self) -> tuple[int, dict[str, Any]] | None:
        frame_items = self._pop_pending_frames(1)
        if not frame_items:
            return None
        return frame_items[0]

    @staticmethod
    def _frame_sort_key(cage_number: int, frame_payload: dict[str, Any]) -> tuple[float, int, str, int]:
        timestamp = float(frame_payload.get("timestamp", 0.0) or 0.0)
        frame_id = int(frame_payload.get("frame_id", 0) or 0)
        frame_name = str(frame_payload.get("frame_key") or frame_payload.get("frame_name") or "")
        if not frame_name:
            file_path = frame_payload.get("file_path") or frame_payload.get("image_path")
            if file_path:
                frame_name = Path(str(file_path)).name
        return timestamp, frame_id, frame_name, int(cage_number)

    def _pop_pending_frames(self, max_items: int) -> list[tuple[int, dict[str, Any]]]:
        max_items = max(int(max_items), 1)
        frame_items: list[tuple[int, dict[str, Any]]] = []
        with self.pending_lock:
            if not self.pending_frames:
                return frame_items

            sorted_pending = sorted(
                self.pending_frames,
                key=lambda item: self._frame_sort_key(int(item[0]), item[1]),
            )
            selected_items = sorted_pending[:max_items]
            remaining_items = sorted_pending[max_items:]

            for cage_number, frame_payload in selected_items:
                cage_number = int(cage_number)
                frame_id = int(frame_payload.get("frame_id", 0) or 0)
                if frame_id > 0:
                    self.pending_frame_keys.discard((cage_number, frame_id))
                file_key = self._payload_file_key(cage_number, frame_payload)
                if file_key is not None:
                    self.pending_file_keys.discard(file_key)
                self._mark_inflight_locked(cage_number)
                frame_items.append((cage_number, frame_payload))

            self.pending_frames = deque(remaining_items)
        if frame_items:
            self.batch_debug_count += 1
            self.batch_debug_frame_count += len(frame_items)
            now_monotonic = time.monotonic()
            if now_monotonic - self.last_batch_debug_log_monotonic >= 5.0:
                logger.debug(
                    "mouse trajectory batch summary: "
                    f"batches={self.batch_debug_count}, "
                    f"frames={self.batch_debug_frame_count}, "
                    f"batch_avg={self.batch_debug_frame_count / max(self.batch_debug_count, 1):.2f}, "
                    f"pending={self._pending_count()}"
                )
                self.batch_debug_count = 0
                self.batch_debug_frame_count = 0
                self.last_batch_debug_log_monotonic = now_monotonic
        return frame_items

    def _pending_count(self, cage_number: int | None = None) -> int:
        with self.pending_lock:
            return self._pending_count_locked(cage_number)

    def get_pending_count(self, cage_number: int | None = None) -> int:
        with self.pending_lock:
            return self._active_count_locked(cage_number)

    def _submit_async_job(
        self,
        job_key: tuple[Any, ...],
        executor: ThreadPoolExecutor,
        callback,
        *args,
        on_done=None,
        **kwargs,
    ) -> bool:
        with self.async_job_lock:
            if self.async_executors_shutdown:
                return False
            if job_key and job_key[0] == "window_plot":
                active_plot_jobs = sum(
                    1
                    for active_key, active_future in self.async_jobs.items()
                    if active_key
                    and active_key[0] == "window_plot"
                    and not active_future.done()
                )
                if active_plot_jobs >= self.max_pending_plot_jobs:
                    return False
            existing = self.async_jobs.get(job_key)
            if existing is not None and not existing.done():
                return False

            future = executor.submit(callback, *args, **kwargs)
            self.async_jobs[job_key] = future

        def _job_done(done_future: Future):
            try:
                done_future.result()
            except CancelledError:
                pass
            except Exception as error:
                logger.error(f"mouse trajectory async output failed key={job_key}: {error}")
            finally:
                with self.async_job_lock:
                    if self.async_jobs.get(job_key) is done_future:
                        self.async_jobs.pop(job_key, None)
                if on_done is not None:
                    on_done()

        future.add_done_callback(_job_done)
        return True

    def _wait_for_async_outputs(self):
        while True:
            with self.async_job_lock:
                pending_futures = [
                    future for future in self.async_jobs.values() if not future.done()
                ]
            if not pending_futures:
                return
            for future in pending_futures:
                try:
                    future.result()
                except Exception:
                    pass

    def _get_async_queue_sizes(self) -> dict[str, int]:
        with self.async_job_lock:
            active_keys = [
                job_key
                for job_key, future in self.async_jobs.items()
                if not future.done()
            ]
        return {
            "recordQueueSize": sum(
                1 for job_key in active_keys if job_key and job_key[0] == "data_flush"
            ),
            "previewQueueSize": sum(
                1 for job_key in active_keys if job_key and job_key[0] == "preview"
            ),
            "segmentationQueueSize": sum(
                1 for job_key in active_keys if job_key and job_key[0] == "segmentation"
            ),
            "plotQueueSize": sum(
                1 for job_key in active_keys if job_key and job_key[0] == "window_plot"
            ),
        }

    def _shutdown_async_executors(self, *, wait: bool, cancel_pending: bool):
        with self.async_job_lock:
            if self.async_executors_shutdown:
                return
            self.async_executors_shutdown = True

        shutdown_kwargs = {"wait": wait}
        if cancel_pending:
            shutdown_kwargs["cancel_futures"] = True
        try:
            self.preview_executor.shutdown(**shutdown_kwargs)
        except TypeError:
            self.preview_executor.shutdown(wait=wait)
        # Segmentation images are experiment data, not disposable previews.
        # Normal finalization has already waited for these jobs above.
        try:
            self.segmentation_executor.shutdown(wait=wait, cancel_futures=False)
        except TypeError:
            self.segmentation_executor.shutdown(wait=wait)
        try:
            self.output_executor.shutdown(**shutdown_kwargs)
        except TypeError:
            self.output_executor.shutdown(wait=wait)
        try:
            self.plot_executor.shutdown(**shutdown_kwargs)
        except TypeError:
            self.plot_executor.shutdown(wait=wait)

    def _schedule_history_cleanup_if_needed(self):
        current_time = time.time()
        if current_time - self.last_cleanup_time < self._get_cleanup_interval_seconds():
            return
        self._submit_async_job(
            ("history_cleanup",),
            self.output_executor,
            self._cleanup_history_outputs_if_needed,
        )

    def _prepare_runtime(self):
        cv2.setNumThreads(self.opencv_num_threads)
        torch.set_num_threads(self.torch_num_threads)
        try:
            torch.set_num_interop_threads(self.torch_num_interop_threads)
        except RuntimeError as error:
            logger.debug(f"torch interop thread pool was already initialized: {error}")
        logger.info(
            f"mouse trajectory CPU thread limits: torch={self.torch_num_threads}, "
            f"torch_interop={self.torch_num_interop_threads}, "
            f"opencv={self.opencv_num_threads}"
        )

        if self._is_e2_xy_mode():
            self.e2_cage_corners_by_cage.clear()
            for required_path in (
                self.box_model_path,
                self.xy_model_path,
                self.xy_mouse_model_path,
                self.xy_sam_model_path,
            ):
                if required_path is None or not Path(required_path).exists():
                    raise FileNotFoundError(
                        f"E2 XY trajectory required file missing: {required_path}"
                    )
            logger.info(
                "mouse trajectory coordinate mode: e2_xy (X/Y only; Z disabled)"
            )
            logger.info(
                "loading E2 XY cage detector: "
                f"{self.box_model_path}"
            )
            self.box_model = self._build_model(self.box_model_path, task="segment")
            logger.info(
                "loading E2 XY mouse detector: "
                f"{self.xy_mouse_model_path}"
            )
            self.mouse_model = self._build_model(
                self.xy_mouse_model_path,
                task="detect",
            )
            logger.info(
                f"loading E2 XY coordinate model: {self.xy_model_path}, "
                f"device={self.xy_device}"
            )
            self.xy_predictor = E2XYPredictor(
                self.xy_model_path,
                sam_weights_path=self.xy_sam_model_path,
                device=self.xy_device,
                cage_width_mm=self.xy_cage_width_mm,
                cage_depth_mm=self.xy_cage_depth_mm,
                sam_imgsz=self.xy_sam_imgsz,
            )
            logger.info(
                "E2 XY cage detector, mask/Yolo6 trajectory models loaded successfully; "
                "3D geometry solver and Z-axis output are disabled"
            )
            return

        logger.info("mouse trajectory coordinate mode: legacy_xyz")
        for required_path in (
            self.reference_image_path,
            self.grid_json_path,
            self.box_model_path,
            self.mouse_model_path,
        ):
            if required_path is None or not Path(required_path).exists():
                raise FileNotFoundError(f"mouse trajectory required file missing: {required_path}")

        grid_data, image_meta = parse_grid_json(Path(self.grid_json_path))
        self.solver = HeadlessCalibration(grid_data, image_meta)
        self._apply_tuning_to_solver()
        self.static_registration = parse_image_registration_json(self.registration_json_path)

        instrument_outer_img, self.instrument_polygon_img = parse_topdown_instrument_polygons(self.instrument_area_json_path)
        self.instrument_polygon_phys = map_topdown_polygon_to_physical(
            instrument_outer_img,
            self.instrument_polygon_img,
        )

        logger.info(f"loading mouse trajectory box model: {self.box_model_path}")
        self.box_model = self._build_model(self.box_model_path, task="segment")
        logger.info(f"loading mouse trajectory mouse model: {self.mouse_model_path}")
        self.mouse_model = self._build_model(self.mouse_model_path, task="detect")

        ref_result = run_yolo_single(
            self.box_model,
            Path(self.reference_image_path),
            self.imgsz,
            self.conf_box,
        )
        self.ref_corners = extract_box_corners(ref_result)
        if self.ref_corners is None:
            raise RuntimeError(f"could not detect reference box corners from {self.reference_image_path}")

    def _write_jpg_atomic(self, output_path: Path, image: Any) -> bool:
        ok, encoded = cv2.imencode(
            ".jpg",
            image,
            [int(cv2.IMWRITE_JPEG_QUALITY), int(self.mouse_annotated_jpg_quality)],
        )
        if not ok:
            return False
        return self._write_encoded_jpg_atomic(output_path, encoded.tobytes())

    @staticmethod
    def _write_encoded_jpg_atomic(output_path: Path, encoded_bytes: bytes) -> bool:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = output_path.with_name(
            f"{output_path.name}.{time.time_ns()}_{threading.get_ident()}.tmp"
        )
        with _OUTPUT_WRITE_LOCK:
            try:
                temp_path.write_bytes(encoded_bytes)
                temp_path.replace(output_path)
            finally:
                try:
                    if temp_path.exists():
                        temp_path.unlink()
                except OSError:
                    pass
        return True

    @staticmethod
    def _write_text_atomic(output_path: Path, text: str, *, encoding: str = "utf-8"):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = output_path.with_name(
            f"{output_path.name}.{time.time_ns()}_{threading.get_ident()}.tmp"
        )
        with _OUTPUT_WRITE_LOCK:
            try:
                temp_path.write_text(text, encoding=encoding)
                temp_path.replace(output_path)
            finally:
                try:
                    if temp_path.exists():
                        temp_path.unlink()
                except OSError:
                    pass

    @staticmethod
    def _save_csv_atomic(output_path: Path, rows: list[dict[str, Any]]):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = output_path.with_name(
            f"{output_path.name}.{time.time_ns()}_{threading.get_ident()}.tmp"
        )
        with _OUTPUT_WRITE_LOCK:
            try:
                save_csv(temp_path, rows)
                temp_path.replace(output_path)
            finally:
                try:
                    if temp_path.exists():
                        temp_path.unlink()
                except OSError:
                    pass

    def _build_processed_color_source_path(self, cage_number: int, timestamp: float) -> Path | None:
        try:
            camera_config = global_setting.get_setting("camera_config") or {}
            storage_config = camera_config.get("STORAGE", {}) if isinstance(camera_config, dict) else {}
            deep_config = camera_config.get("DEEP_CAMERA", {}) if isinstance(camera_config, dict) else {}

            fold_path = str(storage_config.get("fold_path", "./data/") or "./data/")
            base_dir = Path(fold_path)
            if not base_dir.is_absolute():
                base_dir = Path.cwd() / base_dir

            deep_path = str(deep_config.get("path", "deep_camera/") or "deep_camera/").strip("/\\")
            cage_prefix = str(deep_config.get("mouse_cage_prefix", "mouse_cage_") or "mouse_cage_")
            color_dir = str(deep_config.get("color_dir", "color") or "color").strip("/\\")
            file_name = f"{time_util.get_format_file_from_time(timestamp)}.jpg"
            return base_dir / deep_path / f"{cage_prefix}{int(cage_number)}" / color_dir / file_name
        except Exception as error:
            logger.debug(f"build processed color source path failed cage={cage_number}: {error}")
            return None

    def _delete_processed_color_source(self, source_path: Path | None, history_path: Path | None):
        # Color images are the chronological input for trajectory backfill.
        # Keep them here so unfinished windows can be processed later in order.
        return

    def _save_saved_color_frame_annotation(
        self,
        cage_number: int,
        image_source: Path | Any,
        color_source_path: Path | str | None,
        corners: BoxCorners | None,
        mouse_box: DetectionBox | None,
        solved: dict[str, Any] | None,
        status: str,
    ) -> Path | None:
        if color_source_path is None:
            return None
        try:
            output_path = Path(color_source_path)
            if not output_path.exists():
                time.sleep(0.03)
            if not output_path.exists():
                return None

            image = render_annotation_image(
                image_source,
                corners,
                mouse_box,
                solved,
                status,
            )
            if image is None:
                return None

            saved_image = cv2.imread(str(output_path))
            if saved_image is not None and saved_image.shape[:2] != image.shape[:2]:
                target_h, target_w = saved_image.shape[:2]
                interpolation = (
                    cv2.INTER_AREA
                    if image.shape[1] > target_w or image.shape[0] > target_h
                    else cv2.INTER_LINEAR
                )
                image = cv2.resize(image, (target_w, target_h), interpolation=interpolation)

            encoded_ok, encoded = cv2.imencode(
                ".jpg",
                image,
                [
                    int(cv2.IMWRITE_JPEG_QUALITY),
                    int(self.mouse_annotated_jpg_quality),
                ],
            )
            if not encoded_ok:
                return None

            if self._write_encoded_jpg_atomic(output_path, encoded.tobytes()):
                return output_path
        except Exception as error:
            logger.debug(
                f"save saved color frame annotation failed cage={cage_number}, "
                f"path={color_source_path}: {error}"
            )
        return None

    def _schedule_saved_color_frame_annotation(
        self,
        cage_number: int,
        image_source: Path | Any,
        color_source_path: Path | str | None,
        corners: BoxCorners | None,
        mouse_box: DetectionBox | None,
        solved: dict[str, Any] | None,
        status: str,
    ) -> bool:
        if not visible_image_saving_enabled() or color_source_path is None:
            return False
        return self._submit_async_job(
            ("saved_color_annotation", int(cage_number)),
            self.preview_executor,
            self._save_saved_color_frame_annotation,
            cage_number,
            image_source,
            color_source_path,
            corners,
            mouse_box,
            solved,
            status,
        )

    def _save_mouse_detection_images(
        self,
        cage_number: int,
        frame_id: int,
        timestamp: float,
        image_source: Path | Any,
        corners: BoxCorners | None,
        mouse_box: DetectionBox | None,
        solved: dict[str, Any] | None,
        status: str,
    ) -> tuple[Path | None, Path | None]:
        try:
            last_save_time = self.last_annotated_save_by_cage.get(cage_number, 0.0)
            if (
                self.annotated_save_interval_seconds > 0
                and timestamp - last_save_time < self.annotated_save_interval_seconds
            ):
                return self.latest_annotated_path_by_cage.get(cage_number), None

            render_start = time.perf_counter()
            image = render_annotation_image(
                image_source,
                corners,
                mouse_box,
                solved,
                status,
            )
            self._record_stage_timing(
                "annotated_render",
                (time.perf_counter() - render_start) * 1000.0,
            )
            if image is None:
                return None, None
            target_w, target_h = self.annotated_output_size
            if image.shape[1] != target_w or image.shape[0] != target_h:
                resize_start = time.perf_counter()
                interpolation = cv2.INTER_AREA if image.shape[1] > target_w or image.shape[0] > target_h else cv2.INTER_LINEAR
                image = cv2.resize(image, (target_w, target_h), interpolation=interpolation)
                self._record_stage_timing(
                    "annotated_resize",
                    (time.perf_counter() - resize_start) * 1000.0,
                )

            encode_start = time.perf_counter()
            encoded_ok, encoded = cv2.imencode(
                ".jpg",
                image,
                [
                    int(cv2.IMWRITE_JPEG_QUALITY),
                    int(self.mouse_annotated_jpg_quality),
                ],
            )
            self._record_stage_timing(
                "annotated_jpeg_encode",
                (time.perf_counter() - encode_start) * 1000.0,
            )
            if not encoded_ok:
                return None, None
            encoded_bytes = encoded.tobytes()

            latest_dir = self._get_cage_annotated_latest_dir(cage_number)
            latest_path = latest_dir / "mouse_detection_latest.jpg"

            history_dir = self._get_cage_annotated_history_dir(cage_number)
            timestamp_text = datetime.fromtimestamp(timestamp).strftime("%Y%m%d_%H%M%S_%f")[:-3]
            frame_id_text = f"{int(frame_id):08d}" if int(frame_id) > 0 else str(time.time_ns())
            prefix = "mouse_detected" if mouse_box is not None else "mouse_none"
            history_path = history_dir / f"{prefix}_{timestamp_text}_f{frame_id_text}.jpg"
            write_start = time.perf_counter()
            saved_latest = self._write_encoded_jpg_atomic(
                latest_path,
                encoded_bytes,
            )
            saved_history = self._write_encoded_jpg_atomic(
                history_path,
                encoded_bytes,
            )
            self._record_stage_timing(
                "annotated_disk_write",
                (time.perf_counter() - write_start) * 1000.0,
            )
            if saved_latest:
                self.latest_annotated_path_by_cage[cage_number] = latest_path
            if saved_latest or saved_history:
                self.last_annotated_save_by_cage[cage_number] = timestamp

            return (
                latest_path if saved_latest else None,
                history_path if saved_history else None,
            )
        except Exception as error:
            logger.error(f"save mouse detection image failed cage={cage_number}: {error}")
            return None, None

    def _save_segmentation_debug_images(
        self,
        cage_number: int,
        frame_id: int,
        timestamp: float,
        image_source: Path | Any,
        debug_masks: dict[str, Any],
    ) -> None:
        """Save every successfully segmented frame in this cage's own directory."""
        try:
            frame = (
                cv2.imread(str(image_source))
                if isinstance(image_source, Path)
                else image_source
            )
            if frame is None or frame.ndim != 3 or frame.shape[2] < 3:
                raise ValueError("segmentation debug frame must be a BGR image")
            masks = {
                "sam_mouse_mask.png": debug_masks["sam_mouse"],
                "model_mouse_mask.png": debug_masks["model_mouse"],
                "model_cage_mask.png": debug_masks["model_cage"],
            }
            sam_mask = np.asarray(masks["sam_mouse_mask.png"], dtype=np.uint8)
            if sam_mask.shape != frame.shape[:2]:
                raise ValueError("MobileSAM mask and source frame dimensions differ")

            segmentation_dir = self._get_cage_segmentation_dir(cage_number)
            timestamp_text = datetime.fromtimestamp(timestamp).strftime("%Y%m%d_%H%M%S_%f")
            frame_prefix = f"{timestamp_text}_f{int(frame_id):08d}_{time.time_ns()}"
            for filename, mask in masks.items():
                mask_image = np.asarray(mask, dtype=np.uint8)
                if mask_image.ndim != 2:
                    raise ValueError(f"{filename} must be a single-channel mask")
                encoded_ok, encoded = cv2.imencode(".png", mask_image)
                if not encoded_ok:
                    raise OSError(f"could not encode {filename}")
                self._write_encoded_jpg_atomic(
                    segmentation_dir / f"{frame_prefix}_{filename}", encoded.tobytes()
                )

            overlay = frame.copy()
            selected = sam_mask > 0
            overlay[selected] = (
                (
                    overlay[selected].astype(np.uint16) * 2
                    + np.array([0, 255, 0], dtype=np.uint16) * 3
                ) // 5
            ).astype(np.uint8)
            contours, _ = cv2.findContours(
                sam_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
            )
            cv2.drawContours(overlay, contours, -1, (0, 255, 255), 2)
            encoded_ok, encoded = cv2.imencode(
                ".jpg",
                overlay,
                [int(cv2.IMWRITE_JPEG_QUALITY), int(self.mouse_annotated_jpg_quality)],
            )
            if not encoded_ok:
                raise OSError("could not encode segmentation overlay")
            self._write_encoded_jpg_atomic(
                segmentation_dir / f"{frame_prefix}_segmentation_overlay.jpg",
                encoded.tobytes(),
            )
        except Exception as error:
            logger.warning(
                f"save segmentation images failed cage={cage_number} "
                f"frame_id={frame_id}: {error}"
            )

    def _schedule_segmentation_debug_images(
        self,
        cage_number: int,
        frame_id: int,
        timestamp: float,
        image_source: Path | Any,
        debug_masks: dict[str, Any],
    ) -> None:
        if not visible_image_saving_enabled():
            return
        # Backpressure keeps memory bounded without silently skipping masks
        # from frames that completed segmentation.
        self.segmentation_write_slots.acquire()
        try:
            submitted = self._submit_async_job(
                ("segmentation", cage_number, frame_id, timestamp, time.monotonic_ns()),
                self.segmentation_executor,
                self._save_segmentation_debug_images,
                cage_number,
                frame_id,
                timestamp,
                image_source,
                debug_masks,
                on_done=self.segmentation_write_slots.release,
            )
        except Exception as error:
            self.segmentation_write_slots.release()
            logger.warning(
                f"segmentation image job failed to start cage={cage_number} "
                f"frame_id={frame_id}: {error}"
            )
            return
        if not submitted:
            self.segmentation_write_slots.release()
            logger.warning(
                f"segmentation image job was not accepted cage={cage_number} "
                f"frame_id={frame_id}"
            )

    def _schedule_mouse_detection_images(
        self,
        cage_number: int,
        frame_id: int,
        timestamp: float,
        image_source: Path | Any,
        corners: BoxCorners | None,
        mouse_box: DetectionBox | None,
        solved: dict[str, Any] | None,
        status: str,
    ) -> tuple[Path | None, Path | None]:
        if not visible_image_saving_enabled():
            return None, None
        if self.mouse_image_dlc_kmeans_enabled:
            return self._schedule_dlc_kmeans_candidate(
                cage_number,
                frame_id,
                timestamp,
                image_source,
                mouse_box,
            )

        last_schedule_time = self.last_annotated_schedule_by_cage.get(cage_number, 0.0)
        if (
            self.annotated_save_interval_seconds > 0
            and timestamp - last_schedule_time < self.annotated_save_interval_seconds
        ):
            return self.latest_annotated_path_by_cage.get(cage_number), None

        submitted = self._submit_async_job(
            ("preview", int(cage_number)),
            self.preview_executor,
            self._save_mouse_detection_images,
            cage_number,
            frame_id,
            timestamp,
            image_source,
            corners,
            mouse_box,
            solved,
            status,
        )
        if submitted:
            self.last_annotated_schedule_by_cage[cage_number] = timestamp
        return self.latest_annotated_path_by_cage.get(cage_number), None

    def _schedule_dlc_kmeans_candidate(
        self,
        cage_number: int,
        frame_id: int,
        timestamp: float,
        image_source: Path | Any,
        mouse_box: DetectionBox | None,
    ) -> tuple[Path | None, Path | None]:
        if mouse_box is None or image_source is None:
            return self.latest_mouse_image_path_by_cage.get(cage_number), None

        self._rollover_mouse_image_hours(cage_number, timestamp)
        last_schedule_time = self.last_mouse_image_schedule_by_cage.get(cage_number, 0.0)
        if (
            self.mouse_image_save_interval_seconds > 0
            and timestamp - last_schedule_time < self.mouse_image_save_interval_seconds
        ):
            return self.latest_mouse_image_path_by_cage.get(cage_number), None

        image_for_save = image_source.copy() if isinstance(image_source, np.ndarray) else image_source
        submitted = self._submit_async_job(
            ("dlc_kmeans_candidate", int(cage_number)),
            self.preview_executor,
            self._save_dlc_kmeans_candidate,
            cage_number,
            frame_id,
            timestamp,
            image_for_save,
        )
        if submitted:
            self.last_mouse_image_schedule_by_cage[cage_number] = timestamp
        return self.latest_mouse_image_path_by_cage.get(cage_number), None

    def _save_dlc_kmeans_candidate(
        self,
        cage_number: int,
        frame_id: int,
        timestamp: float,
        image_source: Path | Any,
    ) -> tuple[Path | None, Path | None]:
        try:
            image = (
                cv2.imread(str(image_source), cv2.IMREAD_COLOR)
                if isinstance(image_source, (Path, str))
                else image_source
            )
            if image is None or image.ndim not in (2, 3) or image.shape[0] <= 0 or image.shape[1] <= 0:
                return None, None

            target_w, target_h = self.annotated_output_size
            if image.shape[1] != target_w or image.shape[0] != target_h:
                interpolation = cv2.INTER_AREA if image.shape[1] > target_w or image.shape[0] > target_h else cv2.INTER_LINEAR
                image = cv2.resize(image, (target_w, target_h), interpolation=interpolation)

            encode_start = time.perf_counter()
            encoded_ok, encoded = cv2.imencode(
                ".jpg",
                image,
                [int(cv2.IMWRITE_JPEG_QUALITY), int(self.mouse_image_jpg_quality)],
            )
            self._record_stage_timing(
                "mouse_dlc_kmeans_candidate_encode",
                (time.perf_counter() - encode_start) * 1000.0,
            )
            if not encoded_ok:
                return None, None
            encoded_bytes = encoded.tobytes()

            latest_path = self._get_cage_mouse_latest_dir(cage_number) / "mouse_detection_latest.jpg"
            seen_count = self.mouse_candidate_seen_count_by_cage.get(cage_number, 0) + 1
            self.mouse_candidate_seen_count_by_cage[cage_number] = seen_count
            if seen_count <= self.mouse_image_candidate_limit:
                candidate_slot = seen_count
            else:
                rng = self.mouse_candidate_rng_by_cage.setdefault(
                    cage_number,
                    random.Random(self.mouse_image_random_seed + int(cage_number) * 1_000_003),
                )
                replacement_index = rng.randrange(seen_count)
                candidate_slot = (
                    replacement_index + 1
                    if replacement_index < self.mouse_image_candidate_limit
                    else None
                )
            candidate_path = (
                self._get_cage_mouse_candidates_dir(cage_number)
                / f"candidate_{candidate_slot:06d}.jpg"
                if candidate_slot is not None
                else None
            )

            write_start = time.perf_counter()
            saved_latest = self._write_encoded_jpg_atomic(latest_path, encoded_bytes)
            saved_candidate = bool(
                candidate_path is not None
                and self._write_encoded_jpg_atomic(candidate_path, encoded_bytes)
            )
            self._record_stage_timing(
                "mouse_dlc_kmeans_candidate_write",
                (time.perf_counter() - write_start) * 1000.0,
            )
            if saved_latest:
                self.latest_mouse_image_path_by_cage[cage_number] = latest_path
            if saved_latest or saved_candidate:
                self.last_mouse_image_save_by_cage[cage_number] = timestamp
            if not saved_latest or (candidate_path is not None and not saved_candidate):
                logger.warning(
                    f"DLC-KMeans candidate image write incomplete cage={cage_number}, frame={frame_id}"
                )
            return latest_path if saved_latest else None, candidate_path if saved_candidate else None
        except Exception as error:
            logger.error(f"save DLC-KMeans candidate failed cage={cage_number}, frame={frame_id}: {error}")
            return None, None

    @staticmethod
    def _clear_generated_mouse_image_outputs(output_dir: Path) -> None:
        if not output_dir.exists():
            return
        for file_path in output_dir.iterdir():
            if file_path.is_file() and (
                file_path.name == "selection_manifest.json"
                or (file_path.name.startswith("mouse_") and file_path.suffix.lower() in {".jpg", ".jpeg"})
            ):
                file_path.unlink()

    @staticmethod
    def _remove_mouse_candidate_files(candidates_dir: Path) -> None:
        if not candidates_dir.exists():
            return
        for file_path in candidates_dir.iterdir():
            if file_path.is_file() and file_path.name.startswith("candidate_") and file_path.suffix.lower() in {".jpg", ".jpeg"}:
                file_path.unlink()
        try:
            candidates_dir.rmdir()
        except OSError:
            pass

    def _ensure_mouse_image_window(self, cage_number: int, timestamp: float) -> None:
        cage_number = int(cage_number)
        if cage_number in self.mouse_collection_window_start_by_cage:
            return
        interval = self.mouse_image_collection_interval_seconds
        anchor = float(self.mouse_collection_anchor_timestamp or timestamp)
        if timestamp < anchor:
            anchor = float(timestamp)
            self.mouse_collection_anchor_timestamp = anchor
        elapsed_intervals = max(int((timestamp - anchor) // interval), 0)
        self.mouse_collection_window_start_by_cage[cage_number] = anchor + elapsed_intervals * interval
        self.mouse_collection_window_index_by_cage[cage_number] = elapsed_intervals + 1

    def _wait_for_dlc_kmeans_candidate(self, cage_number: int) -> None:
        job_key = ("dlc_kmeans_candidate", int(cage_number))
        while True:
            with self.async_job_lock:
                future = self.async_jobs.get(job_key)
            if future is None:
                return
            try:
                future.result()
            except Exception:
                return

    def _reset_mouse_candidate_state(self, cage_number: int) -> None:
        cage_number = int(cage_number)
        self.mouse_candidate_seen_count_by_cage.pop(cage_number, None)
        self.mouse_candidate_rng_by_cage.pop(cage_number, None)
        self.last_mouse_image_schedule_by_cage.pop(cage_number, None)
        self.last_mouse_image_save_by_cage.pop(cage_number, None)
        self._remove_mouse_candidate_files(self._get_cage_mouse_candidates_dir(cage_number))

    @staticmethod
    def _format_mouse_batch_timestamp(timestamp: float) -> str:
        return datetime.fromtimestamp(timestamp).strftime("%Y%m%d_%H%M%S")

    def _rollover_mouse_image_hours(self, cage_number: int, timestamp: float) -> None:
        cage_number = int(cage_number)
        timestamp = float(timestamp)
        self._ensure_mouse_image_window(cage_number, timestamp)
        interval = self.mouse_image_collection_interval_seconds
        while True:
            window_start = self.mouse_collection_window_start_by_cage[cage_number]
            window_end = window_start + interval
            if timestamp < window_end:
                return
            self._wait_for_dlc_kmeans_candidate(cage_number)
            candidates = sorted(self._get_cage_mouse_candidates_dir(cage_number).glob("candidate_*.jpg"))
            if candidates:
                try:
                    summary = self._finalize_mouse_image_set(
                        cage_number,
                        window_start=window_start,
                        window_end=window_end,
                        window_index=self.mouse_collection_window_index_by_cage[cage_number],
                        partial=False,
                    )
                except Exception:
                    logger.exception(
                        f"scheduled DLC-KMeans image selection failed cage={cage_number}, window={window_start}..{window_end}"
                    )
                    return
                if summary.get("outputCount") != self.mouse_image_target_count:
                    logger.error(
                        f"DLC-KMeans output incomplete cage={cage_number}: {summary.get('outputCount', 0)}"
                    )
                    return
                self.latest_mouse_image_selection_by_cage[cage_number] = summary
            self._reset_mouse_candidate_state(cage_number)
            self.mouse_collection_window_start_by_cage[cage_number] = window_end
            self.mouse_collection_window_index_by_cage[cage_number] += 1

    def _rollover_due_mouse_image_windows(self, timestamp: float) -> None:
        for cage_number in sorted(self.mouse_collection_window_start_by_cage):
            self._rollover_mouse_image_hours(cage_number, timestamp)

    def _finalize_partial_mouse_image_hour(self, cage_number: int) -> dict[str, Any]:
        cage_number = int(cage_number)
        timestamp = time.time()
        self._ensure_mouse_image_window(cage_number, timestamp)
        self._wait_for_dlc_kmeans_candidate(cage_number)
        candidates = sorted(self._get_cage_mouse_candidates_dir(cage_number).glob("candidate_*.jpg"))
        if not candidates:
            return dict(self.latest_mouse_image_selection_by_cage.get(cage_number, {}))
        summary = self._finalize_mouse_image_set(
            cage_number,
            window_start=self.mouse_collection_window_start_by_cage[cage_number],
            window_end=max(timestamp, self.mouse_collection_window_start_by_cage[cage_number]),
            window_index=self.mouse_collection_window_index_by_cage[cage_number],
            partial=True,
        )
        if summary.get("outputCount") == self.mouse_image_target_count:
            self.latest_mouse_image_selection_by_cage[cage_number] = summary
            self._reset_mouse_candidate_state(cage_number)
        return summary

    def _finalize_mouse_image_set(
        self,
        cage_number: int,
        *,
        window_start: float,
        window_end: float,
        window_index: int,
        partial: bool,
    ) -> dict[str, Any]:
        selection_started = time.perf_counter()
        candidates_dir = self._get_cage_mouse_candidates_dir(cage_number)
        candidate_paths = sorted(candidates_dir.glob("candidate_*.jpg"))
        selected_dir = self._get_cage_mouse_selected_dir(cage_number)
        selection = select_dlc_kmeans_frames(
            candidate_paths,
            target_count=self.mouse_image_target_count,
            resize_width=self.mouse_image_cluster_resize_width,
            color=self.mouse_image_cluster_color,
            max_iter=self.mouse_image_kmeans_max_iter,
            random_seed=self.mouse_image_random_seed + int(cage_number),
        )
        unique_count = len(selection.image_paths)
        if not unique_count:
            return {
                "algorithm": "dlc_kmeans",
                "targetCount": self.mouse_image_target_count,
                "windowIndex": int(window_index),
                "storedCandidateCount": len(candidate_paths),
                "validCandidateCount": selection.candidate_count,
                "outputCount": 0,
                "emptyReason": "no_mouse_detection" if not candidate_paths else "no_readable_candidate_images",
            }

        self._clear_generated_mouse_image_outputs(selected_dir)
        batch_suffix = "_partial" if partial else ""
        batch_name = (
            f"hour_{int(window_index):04d}_"
            f"{self._format_mouse_batch_timestamp(window_start)}_"
            f"{self._format_mouse_batch_timestamp(window_end)}{batch_suffix}"
        )
        history_batch_dir = self._get_cage_mouse_history_dir(cage_number) / batch_name
        history_batch_dir.mkdir(parents=True, exist_ok=True)
        self._clear_generated_mouse_image_outputs(history_batch_dir)

        output_frames: list[dict[str, Any]] = []
        source_dimensions: dict[Path, tuple[int, int]] = {}
        for output_index in range(self.mouse_image_target_count):
            source_index = output_index % unique_count
            source_path = selection.image_paths[source_index]
            output_name = f"mouse_{output_index + 1:03d}.jpg"
            image_bytes = source_path.read_bytes()
            if not self._write_encoded_jpg_atomic(selected_dir / output_name, image_bytes):
                raise OSError(f"failed to save selected image: {selected_dir / output_name}")
            if not self._write_encoded_jpg_atomic(history_batch_dir / output_name, image_bytes):
                raise OSError(f"failed to save history image: {history_batch_dir / output_name}")
            if source_path not in source_dimensions:
                source_image = cv2.imread(str(source_path), cv2.IMREAD_UNCHANGED)
                source_dimensions[source_path] = (
                    int(source_image.shape[1]) if source_image is not None else 0,
                    int(source_image.shape[0]) if source_image is not None else 0,
                )
            source_width, source_height = source_dimensions[source_path]
            output_frames.append(
                {
                    "output": output_name,
                    "sourceCandidate": source_path.name,
                    "clusterId": int(selection.cluster_ids[source_index]),
                    "paddedDuplicate": output_index >= unique_count,
                    "duplicateOf": f"mouse_{source_index + 1:03d}.jpg" if output_index >= unique_count else None,
                    "width": source_width,
                    "height": source_height,
                }
            )

        summary = {
            "version": 2,
            "algorithm": "dlc_kmeans",
            "featureMethod": "downsampled_frame_vector_mean_centered",
            "clusterResizeWidth": self.mouse_image_cluster_resize_width,
            "clusterColor": self.mouse_image_cluster_color,
            "targetCount": self.mouse_image_target_count,
            "collectionIntervalSeconds": self.mouse_image_collection_interval_seconds,
            "windowIndex": int(window_index),
            "windowStart": float(window_start),
            "windowEnd": float(window_end),
            "windowStartDatetime": datetime.fromtimestamp(window_start).isoformat(timespec="milliseconds"),
            "windowEndDatetime": datetime.fromtimestamp(window_end).isoformat(timespec="milliseconds"),
            "partialHour": bool(partial),
            "currentDirectory": str(selected_dir),
            "historyDirectory": str(history_batch_dir),
            "detectedFramesSeen": self.mouse_candidate_seen_count_by_cage.get(cage_number, 0),
            "storedCandidateCount": len(candidate_paths),
            "validCandidateCount": selection.candidate_count,
            "invalidCandidateCount": selection.invalid_candidate_count,
            "selectedUniqueCount": unique_count,
            "paddedCount": max(self.mouse_image_target_count - unique_count, 0),
            "outputCount": len(output_frames),
            "originalResolutionPreserved": True,
            "boundingBoxesDrawn": False,
            "candidateLimit": self.mouse_image_candidate_limit,
            "candidatesKept": self.mouse_image_keep_candidates,
            "frames": output_frames,
        }
        manifest_text = json.dumps(summary, ensure_ascii=False, indent=2)
        self._write_text_atomic(selected_dir / "selection_manifest.json", manifest_text, encoding="utf-8")
        self._write_text_atomic(history_batch_dir / "selection_manifest.json", manifest_text, encoding="utf-8")
        if self.mouse_image_keep_candidates:
            history_candidates_dir = history_batch_dir / "candidates"
            history_candidates_dir.mkdir(parents=True, exist_ok=True)
            for candidate_path in candidate_paths:
                self._write_encoded_jpg_atomic(history_candidates_dir / candidate_path.name, candidate_path.read_bytes())
        self._record_stage_timing(
            "mouse_dlc_kmeans_finalize",
            (time.perf_counter() - selection_started) * 1000.0,
        )
        if len(output_frames) == self.mouse_image_target_count:
            self._remove_mouse_candidate_files(candidates_dir)
        logger.info(
            f"mouse DLC-KMeans selection finished cage={cage_number}, candidates={selection.candidate_count}, "
            f"unique={unique_count}, output={len(output_frames)}, window={window_index}, partial={partial}"
        )
        return summary

    def _process_frame_batch(self, frame_items: list[tuple[int, dict[str, Any]]]):
        if self.mouse_model is None:
            return 0
        if self._is_e2_xy_mode() and self.xy_predictor is None:
            return 0
        if (
            not self._is_e2_xy_mode()
            and (
                self.solver is None
                or self.box_model is None
                or self.ref_corners is None
            )
        ):
            return 0

        batch_pipeline_start = time.perf_counter()
        prepared_items: list[dict[str, Any]] = []
        mouse_sources: list[Any] = []
        mouse_source_indexes: list[int] = []

        for cage_number, frame_payload in frame_items:
            capture_monotonic_ns = int(
                frame_payload.get("capture_monotonic_ns", 0) or 0
            )
            if capture_monotonic_ns > 0:
                frame_age_seconds = max(
                    (time.monotonic_ns() - capture_monotonic_ns)
                    / 1_000_000_000.0,
                    0.0,
                )
            else:
                frame_age_seconds = max(
                    time.time()
                    - float(frame_payload.get("timestamp", time.time()) or time.time()),
                    0.0,
                )
            if frame_age_seconds > self.max_processing_frame_age_seconds:
                frame_version = self._frame_version(frame_payload)
                previous_frame_version = self.last_processed_frame_versions.get(
                    cage_number
                )
                if self._is_stale_frame_version(
                    frame_version,
                    previous_frame_version,
                ):
                    self.record_duplicate_frame(cage_number)
                else:
                    self._record_source_frame_gap(
                        cage_number,
                        frame_version,
                        previous_frame_version,
                    )
                    self.last_processed_frame_versions[cage_number] = frame_version
                self.record_stale_frame(cage_number)
                self._mark_payload_processed(cage_number, frame_payload)
                continue

            payload_load_start = time.perf_counter()
            source_frame = self._load_payload_frame(frame_payload)
            self._record_stage_timing(
                "payload_load",
                (time.perf_counter() - payload_load_start) * 1000.0,
            )
            if source_frame is None:
                self._mark_payload_processed(cage_number, frame_payload)
                continue

            frame_id = int(frame_payload.get("frame_id", 0) or 0)
            timestamp = float(frame_payload.get("timestamp", time.time()) or time.time())
            frame_version = self._frame_version(frame_payload)
            previous_frame_version = self.last_processed_frame_versions.get(cage_number)
            if frame_id > 0 and self._is_stale_frame_version(
                frame_version,
                previous_frame_version,
            ):
                self.record_duplicate_frame(cage_number)
                self._mark_payload_processed(cage_number, frame_payload)
                continue
            if frame_id > 0:
                self._record_source_frame_gap(
                    cage_number,
                    frame_version,
                    previous_frame_version,
                )
                self.last_processed_frame_versions[cage_number] = frame_version

            processing_start_timestamp = time.time()
            processing_start_monotonic_ns = time.monotonic_ns()
            source_file_path = frame_payload.get("file_path") or frame_payload.get("image_path")
            frame_name = str(
                frame_payload.get("frame_name")
                or (Path(str(source_file_path)).name if source_file_path else "")
                or f"{timestamp:.6f}".replace(".", "_") + ".jpg"
            )
            image_file = Path(frame_name)
            window_index, window_start, window_end = self._get_window_info(cage_number, timestamp)

            shift_log = self.shift_logs.setdefault(cage_number, [])
            frame_index = self.processed_frame_count_by_cage.get(cage_number, 0) + 1

            item = {
                "cage_number": cage_number,
                "source_frame": source_frame,
                "frame_id": frame_id,
                "timestamp": timestamp,
                "processing_start_timestamp": processing_start_timestamp,
                "processing_start_monotonic_ns": processing_start_monotonic_ns,
                "yolo_start_timestamp": None,
                "yolo_end_timestamp": None,
                "yolo_start_monotonic_ns": None,
                "yolo_end_monotonic_ns": None,
                "image_file": image_file,
                "window_index": window_index,
                "window_start": window_start,
                "window_end": window_end,
                "shift_log": shift_log,
                "frame_index": frame_index,
                "corners": None,
                "corner_shift": None,
                "registration_mean_error": None,
                "registration_max_error": None,
                "registration_source": "",
                "h_test_to_ref": None,
                "status": "ok",
                "error": None,
                "mouse_result": None,
                "mouse_box": None,
                "xy_prediction": None,
                "frame_payload": dict(frame_payload),
                "source_file_path": str(source_file_path or ""),
                "color_source_path": self._build_processed_color_source_path(
                    cage_number,
                    timestamp,
                ),
            }

            if self._is_e2_xy_mode():
                mouse_source_indexes.append(len(prepared_items))
                mouse_sources.append(source_frame)
                prepared_items.append(item)
                continue

            prepare_start = time.perf_counter()
            try:
                manual_corners = self._manual_corners_for_frame(
                    cage_number,
                    source_frame,
                )
                if manual_corners is not None:
                    corners = manual_corners
                    self.fixed_corners_by_cage[cage_number] = manual_corners
                    self.previous_corners_by_cage[cage_number] = [
                        dict(point) for point in manual_corners.corners
                    ]
                    item["corner_shift"] = 0.0
                else:
                    corners = self.fixed_corners_by_cage.get(cage_number)
                    if corners is None:
                        corner_load_start = time.perf_counter()
                        corners = self._load_fixed_corners_json(cage_number)
                        self._record_stage_timing(
                            "box_corner_json_load",
                            (time.perf_counter() - corner_load_start) * 1000.0,
                        )
                    if corners is None:
                        corner_detect_start = time.perf_counter()
                        corners = self._detect_and_cache_fixed_corners(
                            cage_number=cage_number,
                            image_file=image_file,
                            frame_index=frame_index,
                            shift_log=shift_log,
                            source_frame=source_frame,
                        )
                        self._record_stage_timing(
                            "box_corner_detect",
                            (time.perf_counter() - corner_detect_start) * 1000.0,
                        )
                    if corners is None:
                        item["status"] = "no_box_corners"
                item["corners"] = corners
                h_test_to_ref = None
                registration_source = ""

                registration_start = time.perf_counter()
                if corners is not None:
                    h_temp = CAL.get_perspective_transform(corners.corners, self.ref_corners.corners)
                    if h_temp:
                        h_test_to_ref = h_temp
                        registration_source = "dynamic_box"

                if h_test_to_ref is None and self.static_registration:
                    h_test_to_ref = self.static_registration.get("H_test_to_ref")
                    item["registration_mean_error"] = self.static_registration.get("meanError")
                    item["registration_max_error"] = self.static_registration.get("maxError")
                    registration_source = "image_registration_json"
                    if item["status"] in ("no_previous_mask", "registration_failed"):
                        item["status"] = "ok"

                item["h_test_to_ref"] = h_test_to_ref
                item["registration_source"] = registration_source
                if h_test_to_ref is None:
                    item["status"] = "registration_failed"
                else:
                    mouse_source_indexes.append(len(prepared_items))
                    mouse_sources.append(source_frame)
                self._record_stage_timing(
                    "registration",
                    (time.perf_counter() - registration_start) * 1000.0,
                )
            except Exception as error:
                logger.error(f"mouse trajectory prepare frame failed cage={cage_number} file={image_file.name}: {error}")
                item["status"] = "error"
                item["error"] = str(error)
            finally:
                self._record_stage_timing(
                    "frame_prepare_total",
                    (time.perf_counter() - prepare_start) * 1000.0,
                )

            prepared_items.append(item)

        if mouse_sources:
            yolo_start_timestamp = time.time()
            yolo_start_monotonic_ns = time.monotonic_ns()
            for source_index in mouse_source_indexes:
                prepared_items[source_index]["yolo_start_timestamp"] = yolo_start_timestamp
                prepared_items[source_index]["yolo_start_monotonic_ns"] = yolo_start_monotonic_ns
                prepared_items[source_index]["yolo_batch_size"] = len(mouse_sources)
            try:
                predict_start = time.perf_counter()
                mouse_results = run_yolo_batch(
                    self.mouse_model,
                    mouse_sources,
                    self.xy_imgsz if self._is_e2_xy_mode() else self.imgsz,
                    self.xy_conf_mouse if self._is_e2_xy_mode() else self.conf_mouse,
                    self.xy_batch_size if self._is_e2_xy_mode() else self.batch_size,
                )
                predict_elapsed = time.perf_counter() - predict_start
                self._record_yolo_fps(len(mouse_sources), predict_elapsed)
                self._record_stage_timing(
                    "yolo_batch_wall",
                    predict_elapsed * 1000.0,
                )
                self._record_ultralytics_speed(mouse_results)
                for source_index, mouse_result in zip(mouse_source_indexes, mouse_results):
                    prepared_items[source_index]["mouse_result"] = mouse_result
                if len(mouse_results) < len(mouse_source_indexes):
                    for source_index in mouse_source_indexes[len(mouse_results) :]:
                        prepared_items[source_index]["status"] = "error"
                        prepared_items[source_index]["error"] = "YOLO returned fewer batch results than input frames"
            except Exception as error:
                logger.warning(
                    f"mouse trajectory batch predict failed count={len(mouse_sources)}, "
                    f"fallback to single: {error}"
                )
                fallback_start = time.perf_counter()
                fallback_count = 0
                for source_index, mouse_source in zip(mouse_source_indexes, mouse_sources):
                    try:
                        prepared_items[source_index]["mouse_result"] = run_yolo_single(
                            self.mouse_model,
                            mouse_source,
                            self.xy_imgsz if self._is_e2_xy_mode() else self.imgsz,
                            self.xy_conf_mouse if self._is_e2_xy_mode() else self.conf_mouse,
                        )
                        fallback_count += 1
                    except Exception as single_error:
                        logger.error(
                            f"mouse trajectory single fallback failed "
                            f"cage={prepared_items[source_index].get('cage_number')} "
                            f"frame_id={prepared_items[source_index].get('frame_id')}: {single_error}"
                        )
                        prepared_items[source_index]["status"] = "error"
                        prepared_items[source_index]["error"] = str(single_error)
                self._record_yolo_fps(fallback_count, time.perf_counter() - fallback_start)
            finally:
                yolo_end_timestamp = time.time()
                yolo_end_monotonic_ns = time.monotonic_ns()
                for source_index in mouse_source_indexes:
                    prepared_items[source_index]["yolo_end_timestamp"] = yolo_end_timestamp
                    prepared_items[source_index]["yolo_end_monotonic_ns"] = yolo_end_monotonic_ns

        if self._is_e2_xy_mode():
            self._run_e2_xy_batch(prepared_items, mouse_source_indexes)

        for item in prepared_items:
            self._finish_prepared_frame(item)
        self._record_stage_timing(
            "batch_pipeline_total",
            (time.perf_counter() - batch_pipeline_start) * 1000.0,
        )
        return len(prepared_items)

    def _run_e2_xy_batch(
        self,
        prepared_items: list[dict[str, Any]],
        source_indexes: list[int],
    ) -> None:
        predictor = self.xy_predictor
        if predictor is None:
            return

        # Detect and cache one cage quadrilateral per camera. Cameras and cages
        # are fixed during an experiment, so this avoids running the segmenter
        # on every trajectory frame while removing the hand-maintained key map.
        first_frame_by_cage: dict[int, int] = {}
        mouse_boxes_by_index: dict[int, DetectionBox] = {}
        for source_index in source_indexes:
            item = prepared_items[source_index]
            if item.get("error"):
                continue
            mouse_result = item.get("mouse_result")
            mouse_box = (
                best_box_from_result(mouse_result)
                if mouse_result is not None
                else None
            )
            item["mouse_box"] = mouse_box
            if mouse_box is None:
                item["status"] = "no_mouse"
                continue
            cage_number = int(item["cage_number"])
            mouse_boxes_by_index[source_index] = mouse_box
            if cage_number not in self.e2_cage_corners_by_cage:
                first_frame_by_cage.setdefault(cage_number, source_index)

        missing_cage_numbers = list(first_frame_by_cage)
        if missing_cage_numbers:
            box_sources = [
                prepared_items[first_frame_by_cage[cage_number]]["source_frame"]
                for cage_number in missing_cage_numbers
            ]
            box_results: list[Any] = []
            detection_start = time.perf_counter()
            try:
                if self.box_model is None:
                    raise RuntimeError("best_box.pt cage detector is not loaded")
                box_results = run_yolo_batch(
                    self.box_model,
                    box_sources,
                    self.imgsz,
                    self.conf_box,
                    min(self.batch_size, len(box_sources)),
                )
                self._record_ultralytics_speed(box_results)
            except Exception as batch_error:
                logger.warning(
                    "E2 XY best_box batch detection failed; trying per-cage: "
                    f"{batch_error}"
                )
                box_results = []
                if self.box_model is not None:
                    for cage_number, source in zip(missing_cage_numbers, box_sources):
                        try:
                            box_results.append(
                                run_yolo_single(
                                    self.box_model,
                                    source,
                                    self.imgsz,
                                    self.conf_box,
                                )
                            )
                        except Exception as single_error:
                            logger.error(
                                "E2 XY best_box single detection failed "
                                f"cage={cage_number}: {single_error}"
                            )
                            box_results.append(None)
            finally:
                self._record_stage_timing(
                    "e2_cage_box_detect",
                    (time.perf_counter() - detection_start) * 1000.0,
                )

            for cage_number, result in zip(missing_cage_numbers, box_results):
                corners = extract_box_corners(result) if result is not None else None
                if corners is None:
                    logger.error(
                        "E2 XY automatic cage detection failed: "
                        f"best_box.pt did not return a quadrilateral for cage {cage_number}"
                    )
                    continue
                self.e2_cage_corners_by_cage[cage_number] = corners
                logger.info(
                    "E2 XY automatically detected cage corners "
                    f"cage={cage_number}, source=best_box.pt, "
                    f"method={corners.source}, confidence={corners.conf:.3f}"
                )

        prediction_indexes: list[int] = []
        prediction_frames: list[Any] = []
        prediction_boxes: list[DetectionBox] = []
        prediction_quads: list[BoxCorners] = []
        for source_index in source_indexes:
            item = prepared_items[source_index]
            mouse_box = mouse_boxes_by_index.get(source_index)
            if item.get("error") or mouse_box is None:
                continue
            cage_number = int(item["cage_number"])
            corners = self.e2_cage_corners_by_cage.get(cage_number)
            if corners is None:
                item["status"] = "error"
                item["error"] = (
                    "E2 XY prediction failed: best_box.pt could not automatically "
                    f"detect cage corners for cage {cage_number}"
                )
                continue
            item["corners"] = corners
            prediction_indexes.append(source_index)
            prediction_frames.append(item["source_frame"])
            prediction_boxes.append(mouse_box)
            prediction_quads.append(corners)

        if not prediction_frames:
            return

        debug_mask_indexes = (
            set(range(len(prediction_indexes)))
            if self.xy_save_segmentation_debug and visible_image_saving_enabled()
            else set()
        )

        prediction_start = time.perf_counter()
        try:
            predictions = predictor.predict_batch(
                prediction_frames,
                prediction_boxes,
                prediction_quads,
                debug_mask_indexes=debug_mask_indexes,
            )
            if len(predictions) != len(prediction_indexes):
                raise RuntimeError(
                    "E2 XY predictor returned fewer results than input frames"
                )
            for source_index, prediction in zip(
                prediction_indexes,
                predictions,
            ):
                if prediction.get("error"):
                    prepared_items[source_index]["status"] = "error"
                    prepared_items[source_index]["error"] = (
                        f"E2 XY prediction failed: {prediction['error']}"
                    )
                    logger.error(
                        "E2 XY prediction failed "
                        f"cage={prepared_items[source_index].get('cage_number')} "
                        f"frame_id={prepared_items[source_index].get('frame_id')}: "
                        f"{prediction['error']}"
                    )
                else:
                    prepared_items[source_index]["xy_prediction"] = prediction
        except Exception as error:
            logger.warning(
                "E2 XY batch prediction failed; falling back to single-frame "
                f"prediction: {error}"
            )
            for prediction_index, (source_index, frame, mouse_box, cage_quad) in enumerate(
                zip(prediction_indexes, prediction_frames, prediction_boxes, prediction_quads)
            ):
                try:
                    prediction = predictor.predict_batch(
                        [frame],
                        [mouse_box],
                        [cage_quad],
                        debug_mask_indexes=(
                            {0} if prediction_index in debug_mask_indexes else None
                        ),
                    )[0]
                    if prediction.get("error"):
                        raise RuntimeError(prediction["error"])
                    prepared_items[source_index]["xy_prediction"] = prediction
                except Exception as single_error:
                    prepared_items[source_index]["status"] = "error"
                    prepared_items[source_index]["error"] = (
                        f"E2 XY prediction failed: {single_error}"
                    )
                    logger.error(
                        "E2 XY single-frame prediction failed "
                        f"cage={prepared_items[source_index].get('cage_number')} "
                        f"frame_id={prepared_items[source_index].get('frame_id')}: "
                        f"{single_error}"
                    )
        finally:
            self._record_stage_timing(
                "e2_xy_batch_wall",
                (time.perf_counter() - prediction_start) * 1000.0,
            )

    def _record_yolo_fps(self, frame_count: int, elapsed_seconds: float):
        frame_count = int(frame_count)
        if frame_count <= 0 or elapsed_seconds <= 0:
            return
        instant_fps = frame_count / max(float(elapsed_seconds), 1e-6)
        if self.yolo_fps_ema <= 0:
            self.yolo_fps_ema = instant_fps
        else:
            self.yolo_fps_ema = self.yolo_fps_ema * 0.8 + instant_fps * 0.2

    def _record_processing_fps(self, frame_count: int, elapsed_seconds: float):
        frame_count = int(frame_count)
        if frame_count <= 0 or elapsed_seconds <= 0:
            return
        instant_fps = frame_count / max(float(elapsed_seconds), 1e-6)
        if self.processing_fps_ema <= 0:
            self.processing_fps_ema = instant_fps
        else:
            alpha = float(self.processing_fps_ema_alpha)
            self.processing_fps_ema = (
                self.processing_fps_ema * (1.0 - alpha) + instant_fps * alpha
            )

    def get_recommended_submit_fps(self, active_cage_count: int, target_fps: float = 10.0) -> float:
        active_cage_count = max(int(active_cage_count), 1)
        target_fps = max(float(target_fps), 0.1)
        self.last_active_cage_count = active_cage_count
        self.last_target_submit_fps = target_fps
        measured_total_fps = float(self.processing_fps_ema)
        if measured_total_fps <= 0:
            measured_total_fps = float(self.yolo_fps_ema)
        if measured_total_fps <= 0 and self.processed_frame_count > 0:
            elapsed = max(time.time() - self.processing_started_at, 0.001)
            measured_total_fps = self.processed_frame_count / elapsed
        if measured_total_fps <= 0:
            return target_fps

        usable_total_fps = measured_total_fps * float(self.yolo_fps_safety_factor)
        pending_pressure = 0.0
        if self.max_total_pending_frames > 0:
            pending_pressure = self._pending_count() / max(float(self.max_total_pending_frames), 1.0)
        if pending_pressure >= 0.75:
            usable_total_fps *= 0.5
        elif pending_pressure >= 0.5:
            usable_total_fps *= 0.75

        raw_recommended_fps = max(
            self.minimum_submit_fps_per_cage,
            min(target_fps, usable_total_fps / active_cage_count),
        )
        now_monotonic = time.monotonic()
        if self.recommended_submit_fps <= 0:
            self.recommended_submit_fps = raw_recommended_fps
            self.last_submit_fps_adjustment_monotonic = now_monotonic
        elif (
            now_monotonic - self.last_submit_fps_adjustment_monotonic
            >= self.submit_fps_adjustment_interval_seconds
        ):
            if raw_recommended_fps < self.recommended_submit_fps:
                self.recommended_submit_fps = max(
                    raw_recommended_fps,
                    self.recommended_submit_fps * self.submit_fps_fall_factor,
                )
            else:
                self.recommended_submit_fps = min(
                    raw_recommended_fps,
                    self.recommended_submit_fps * self.submit_fps_rise_factor,
                )
            self.last_submit_fps_adjustment_monotonic = now_monotonic

        return max(
            self.minimum_submit_fps_per_cage,
            min(target_fps, self.recommended_submit_fps),
        )

    def _emit_runtime_diagnostic(
        self,
        event: str,
        message: str,
        logical_thread_name: str | None = None,
    ):
        global _runtime_diagnostics_dropped
        diagnostics_queue = global_setting.get_setting(
            "runtime_diagnostics_queue",
            None,
        )
        if diagnostics_queue is None:
            return
        with _RUNTIME_DIAGNOSTIC_DROP_LOCK:
            dropped_count = _runtime_diagnostics_dropped
            record_message = str(message)
            if dropped_count:
                record_message = (
                    f"{record_message}, "
                    f"runtime_log_drops_since_last_success={dropped_count}"
                )
            try:
                thread_name = (
                    logical_thread_name or threading.current_thread().name
                )
                if thread_name.startswith("Dummy-"):
                    thread_name = self.name
                diagnostics_queue.put_nowait(
                    {
                        "timestamp": time.time(),
                        "source": "trajectory",
                        "event": str(event),
                        "pid": os.getpid(),
                        "process_name": multiprocessing.current_process().name,
                        "thread_name": thread_name,
                        "message": record_message,
                    }
                )
                _runtime_diagnostics_dropped = 0
            except queue.Full:
                _runtime_diagnostics_dropped = dropped_count + 1
            except (BrokenPipeError, EOFError, OSError):
                _runtime_diagnostics_dropped = dropped_count + 1

    def _log_runtime_stats_if_needed(self):
        interval = float(self.runtime_stats_log_interval_seconds)
        if interval <= 0:
            return
        now_monotonic = time.monotonic()
        if now_monotonic - self.last_runtime_stats_log_monotonic < interval:
            return
        self.last_runtime_stats_log_monotonic = now_monotonic

        with self.pending_lock:
            pending_count = len(self.pending_frames)
            inflight_count = sum(self.inflight_frame_counts_by_cage.values())
            reserved_count = len(self.reserved_cages)
        with self.runtime_flush_lock:
            unflushed_row_count = sum(
                len(rows) for rows in self.unflushed_rows_by_cage.values()
            )
            output_buffer_drop_count = sum(
                self.output_buffer_drop_count_by_cage.values()
            )
        async_sizes = self._get_async_queue_sizes()
        average_batch_size = (
            sum(self.batch_size_history) / len(self.batch_size_history)
            if self.batch_size_history
            else 0.0
        )
        runtime_message = (
            "mouse trajectory runtime | "
            f"yolo_fps={self.yolo_fps_ema:.2f}, "
            f"processing_fps={self.processing_fps_ema:.2f}, "
            f"submit_fps_per_cage={self.recommended_submit_fps:.2f}, "
            f"target_fps_per_cage={self.last_target_submit_fps:.2f}, "
            f"online_cages={self.last_active_cage_count}, "
            f"batch_avg={average_batch_size:.2f}, "
            f"pending={pending_count}, inflight={inflight_count}, "
            f"reserved={reserved_count}, "
            f"record_queue={async_sizes['recordQueueSize']}, "
            f"preview_queue={async_sizes['previewQueueSize']}, "
            f"segmentation_queue={async_sizes['segmentationQueueSize']}, "
            f"plot_queue={async_sizes['plotQueueSize']}, "
            f"unflushed_rows={unflushed_row_count}, "
            f"window_points={sum(len(rows) for rows in self.window_rows_by_cage.values())}, "
            f"total_plot_points={sum(len(rows) for rows in self.total_plot_rows_by_cage.values())}, "
            f"plot_window_drops={sum(self.plot_window_drop_count_by_cage.values())}, "
            f"output_buffer_drops={output_buffer_drop_count}, "
            f"source_drops={self.total_dropped_frame_count}, "
            f"busy_skips={sum(self.busy_skip_count_by_cage.values())}"
        )
        self._emit_runtime_diagnostic("trajectory_runtime", runtime_message)
        stage_snapshot = self._take_stage_timing_snapshot()
        if stage_snapshot:
            stage_parts = []
            for stage_key in sorted(stage_snapshot):
                stage = stage_snapshot[stage_key]
                sample_count = max(int(stage.get("count", 0) or 0), 1)
                stage_parts.append(
                    f"thread={stage.get('thread_name', 'unknown')},"
                    f"stage={stage.get('stage_name', stage_key)},avg_ms="
                    f"{float(stage.get('total_ms', 0.0)) / sample_count:.2f},"
                    f"max_ms={float(stage.get('max_ms', 0.0)):.2f},"
                    f"count={sample_count}"
                )
            self._emit_runtime_diagnostic(
                "trajectory_stage_runtime",
                "mouse trajectory stages | " + "; ".join(stage_parts),
            )

        cage_numbers = sorted(
            set(self.processed_frame_count_by_cage)
            | set(self.busy_skip_count_by_cage)
            | set(self.stale_frame_count_by_cage)
            | set(self.duplicate_frame_count_by_cage)
        )
        cage_summaries = []
        for cage_number in cage_numbers:
            processed_count = self.processed_frame_count_by_cage.get(cage_number, 0)
            first_timestamp = self.first_timestamp_by_cage.get(cage_number)
            last_timestamp = self.last_capture_timestamp_by_cage.get(cage_number)
            capture_duration = (
                max(last_timestamp - first_timestamp, 0.0)
                if first_timestamp is not None and last_timestamp is not None
                else 0.0
            )
            cage_fps = (
                (processed_count - 1) / capture_duration
                if processed_count > 1 and capture_duration > 0
                else 0.0
            )
            cage_summaries.append(
                f"c{cage_number}:fps={cage_fps:.2f},"
                f"age_ms={self.latest_frame_age_ms_by_cage.get(cage_number, 0.0):.1f},"
                f"read_ms={self.latest_shared_read_ms_by_cage.get(cage_number, 0.0):.2f},"
                f"processed={processed_count},"
                f"source_drop={self.source_frame_drop_count_by_cage.get(cage_number, 0)},"
                f"busy={self.busy_skip_count_by_cage.get(cage_number, 0)},"
                f"stale={self.stale_frame_count_by_cage.get(cage_number, 0)},"
                f"duplicate={self.duplicate_frame_count_by_cage.get(cage_number, 0)},"
                f"queue_drop={self.queue_drop_count_by_cage.get(cage_number, 0)}"
            )
        if cage_summaries:
            self._emit_runtime_diagnostic(
                "trajectory_cages",
                "mouse trajectory cages | " + "; ".join(cage_summaries),
            )

    def _finish_prepared_frame(self, item: dict[str, Any]):
        finish_start = time.perf_counter()
        cage_number = int(item["cage_number"])
        frame_id = int(item["frame_id"])
        timestamp = float(item["timestamp"])
        image_file = item["image_file"]
        window_index = int(item["window_index"])
        window_start = float(item["window_start"])
        window_end = float(item["window_end"])
        shift_log = item["shift_log"]
        frame_index = int(item["frame_index"])
        corners = item["corners"]
        corner_shift = item["corner_shift"]
        status = str(item["status"])
        mouse_box: DetectionBox | None = None
        solved: dict[str, Any] | None = None

        try:
            if item.get("error"):
                row = {
                    "frameIndex": frame_index,
                    "frameName": image_file.name,
                    "status": "error",
                    "error": str(item["error"]),
                }
                status = "error"
            else:
                if self._is_e2_xy_mode():
                    mouse_box = item.get("mouse_box")
                    prediction = item.get("xy_prediction")
                    if mouse_box is None:
                        status = "no_mouse"
                    elif prediction is None:
                        status = "xy_inference_failed"
                    else:
                        solved = {
                            "X": float(prediction["x_mm"]),
                            "Y": float(prediction["y_mm"]),
                            "Z": None,
                            "locatorMethod": "e2_mask_yolo6",
                            "registrationSource": "",
                        }
                else:
                    mouse_result = item.get("mouse_result")
                    if item.get("h_test_to_ref") is not None and mouse_result is not None:
                        postprocess_start = time.perf_counter()
                        mouse_box = best_box_from_result(mouse_result)
                        self._record_stage_timing(
                            "mouse_result_decode",
                            (time.perf_counter() - postprocess_start) * 1000.0,
                        )
                        if mouse_box is None:
                            status = "no_mouse"
                        else:
                            self.solver.registration = {
                                "H_test_to_ref": item.get("h_test_to_ref"),
                                "meanError": item.get("registration_mean_error"),
                                "maxError": item.get("registration_max_error"),
                                "source": item.get("registration_source", ""),
                            }
                            xyz_start = time.perf_counter()
                            with self.tuning_lock:
                                self._apply_tuning_to_solver()
                                solved = solve_mouse_location(
                                    self.solver,
                                    mouse_box,
                                    image_file.name,
                                )
                            self._record_stage_timing(
                                "xyz_solve",
                                (time.perf_counter() - xyz_start) * 1000.0,
                            )
                            if solved is not None:
                                solved["registrationSource"] = item.get("registration_source", "")
                            if solved is None:
                                status = "solve_failed"

                row = build_row(frame_index, image_file, status, corners, mouse_box, solved, corner_shift)
                if self._is_e2_xy_mode():
                    prediction = item.get("xy_prediction") or {}
                    row.update(
                        {
                            "coordinateMode": "e2_xy",
                            "zAvailable": False,
                            "Z": None,
                            "rawZ": None,
                            "rawX": row.get("X"),
                            "rawY": row.get("Y"),
                            "xyRelativeX": prediction.get("x_relative"),
                            "xyRelativeY": prediction.get("y_relative"),
                            "cageDetectionSource": prediction.get("cage_detection"),
                            "cageDetectionWeight": str(self.box_model_path or ""),
                            "xyModelWeight": str(self.xy_model_path or ""),
                            "mouseDetectorWeight": str(
                                self.xy_mouse_model_path or ""
                            ),
                            "mouseSegmenterWeight": str(
                                self.xy_sam_model_path or ""
                            ),
                        }
                    )
        except Exception as error:
            logger.error(f"mouse trajectory finish frame failed cage={cage_number} file={image_file.name}: {error}")
            row = {
                "frameIndex": frame_index,
                "frameName": image_file.name,
                "status": "error",
                "error": str(error),
            }
            status = "error"

        row["timestamp"] = timestamp
        row["datetime"] = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        row["frameId"] = frame_id
        frame_payload = item.get("frame_payload", {})
        row["cameraSessionId"] = int(frame_payload.get("camera_session_id", 0) or 0)
        row["frameSequence"] = int(
            frame_payload.get("frame_sequence", frame_id) or frame_id
        )
        submit_timestamp = float(
            frame_payload.get("submit_timestamp", timestamp) or timestamp
        )
        processing_start_timestamp = float(
            item.get("processing_start_timestamp", submit_timestamp) or submit_timestamp
        )
        yolo_start_timestamp = item.get("yolo_start_timestamp")
        yolo_end_timestamp = item.get("yolo_end_timestamp")
        capture_monotonic_ns = int(frame_payload.get("capture_monotonic_ns", 0) or 0)
        submit_monotonic_ns = int(frame_payload.get("submit_monotonic_ns", 0) or 0)
        processing_start_monotonic_ns = int(
            item.get("processing_start_monotonic_ns", 0) or 0
        )
        yolo_start_monotonic_ns = item.get("yolo_start_monotonic_ns")
        yolo_end_monotonic_ns = item.get("yolo_end_monotonic_ns")
        frame_age_reference = (
            float(yolo_start_timestamp)
            if yolo_start_timestamp is not None
            else processing_start_timestamp
        )
        row["captureTimestamp"] = timestamp
        row["submitTimestamp"] = submit_timestamp
        row["processingStartTimestamp"] = processing_start_timestamp
        row["yoloStartTimestamp"] = yolo_start_timestamp
        row["yoloEndTimestamp"] = yolo_end_timestamp
        row["captureMonotonicNs"] = capture_monotonic_ns or None
        row["submitMonotonicNs"] = submit_monotonic_ns or None
        row["processingStartMonotonicNs"] = processing_start_monotonic_ns or None
        row["yoloStartMonotonicNs"] = yolo_start_monotonic_ns
        row["yoloEndMonotonicNs"] = yolo_end_monotonic_ns
        row["frameAgeMs"] = (
            max(
                (int(yolo_start_monotonic_ns) - capture_monotonic_ns) / 1_000_000.0,
                0.0,
            )
            if capture_monotonic_ns > 0 and yolo_start_monotonic_ns is not None
            else max((frame_age_reference - timestamp) * 1000.0, 0.0)
        )
        row["queueWaitMs"] = (
            max(
                (processing_start_monotonic_ns - submit_monotonic_ns) / 1_000_000.0,
                0.0,
            )
            if submit_monotonic_ns > 0 and processing_start_monotonic_ns > 0
            else max((processing_start_timestamp - submit_timestamp) * 1000.0, 0.0)
        )
        row["inferenceLatencyMs"] = (
            max(
                (int(yolo_end_monotonic_ns) - int(yolo_start_monotonic_ns))
                / 1_000_000.0,
                0.0,
            )
            if yolo_start_monotonic_ns is not None and yolo_end_monotonic_ns is not None
            else (
                max(
                    (float(yolo_end_timestamp) - float(yolo_start_timestamp)) * 1000.0,
                    0.0,
                )
                if yolo_start_timestamp is not None and yolo_end_timestamp is not None
                else None
            )
        )
        row["sharedFrameReadMs"] = frame_payload.get("shared_frame_read_ms")
        row["yoloBatchSize"] = int(item.get("yolo_batch_size", 0) or 0)
        row["windowIndex"] = window_index
        row["windowStart"] = self._format_timestamp(window_start)
        row["windowEnd"] = self._format_timestamp(window_end)
        row["effectiveSubmitFps"] = item.get("frame_payload", {}).get("effective_submit_fps")
        row["effectiveYoloFps"] = self.yolo_fps_ema if self.yolo_fps_ema > 0 else None
        row["effectiveProcessingFps"] = (
            self.processing_fps_ema if self.processing_fps_ema > 0 else None
        )
        with self.tuning_lock:
            row["tuningRevision"] = int(self.tuning_revision)
        row["droppedFramesForCage"] = self.dropped_frame_count_by_cage.get(cage_number, 0)
        row["busySkipCount"] = self.busy_skip_count_by_cage.get(cage_number, 0)
        row["sourceFrameDropCount"] = self.source_frame_drop_count_by_cage.get(cage_number, 0)
        row["staleFrameCount"] = self.stale_frame_count_by_cage.get(cage_number, 0)
        row["duplicateFrameCount"] = self.duplicate_frame_count_by_cage.get(cage_number, 0)
        row["queueDropCount"] = self.queue_drop_count_by_cage.get(cage_number, 0)
        self.latest_frame_age_ms_by_cage[cage_number] = float(
            row.get("frameAgeMs", 0.0) or 0.0
        )
        self.latest_shared_read_ms_by_cage[cage_number] = float(
            row.get("sharedFrameReadMs", 0.0) or 0.0
        )
        self.last_capture_timestamp_by_cage[cage_number] = timestamp
        row["pendingFramesForCage"] = self._pending_count(cage_number)
        row["activeFramesForCage"] = self.get_pending_count(cage_number)
        row.update(self._get_async_queue_sizes())
        processed_count_for_cage = self.processed_frame_count_by_cage.get(cage_number, 0) + 1
        capture_duration = max(
            timestamp - self.first_timestamp_by_cage.get(cage_number, timestamp),
            0.0,
        )
        row["effectiveCageFps"] = (
            (processed_count_for_cage - 1) / capture_duration
            if processed_count_for_cage > 1 and capture_duration > 0
            else None
        )
        self.processed_frame_count += 1
        self.processing_started_at_by_cage.setdefault(cage_number, time.time())
        self.processed_frame_count_by_cage[cage_number] = processed_count_for_cage
        if self._is_e2_xy_mode():
            row.setdefault("coordinateMode", "e2_xy")
            row.setdefault("zAvailable", False)
            row["Z"] = None
            row["rawZ"] = None
        else:
            row.setdefault("coordinateMode", "legacy_xyz")
            row.setdefault("zAvailable", True)
            stabilize_start = time.perf_counter()
            self._stabilize_trajectory_row(cage_number, row)
            self._record_stage_timing(
                "trajectory_stabilize",
                (time.perf_counter() - stabilize_start) * 1000.0,
            )
        self._append_unflushed_row(cage_number, row)
        if row.get("status") == "ok":
            self.ok_frame_count_by_cage[cage_number] = (
                self.ok_frame_count_by_cage.get(cage_number, 0) + 1
            )

        plot_paths = self._maybe_flush_outputs(
            cage_number=cage_number,
            image_file=image_file,
            row=row,
            shift_log=shift_log,
            timestamp=timestamp,
        )
        debug_masks = (
            (item.get("xy_prediction") or {}).get("debug_masks")
            if self._is_e2_xy_mode()
            else None
        )
        if debug_masks is not None:
            self._schedule_segmentation_debug_images(
                cage_number,
                frame_id,
                timestamp,
                item.get("source_frame"),
                debug_masks,
            )
        mouse_annotated_path, mouse_annotated_history_path = self._schedule_mouse_detection_images(
            cage_number=cage_number,
            frame_id=frame_id,
            timestamp=timestamp,
            image_source=item.get("source_frame"),
            corners=corners,
            mouse_box=mouse_box,
            solved=solved,
            status=status,
        )
        if not self.mouse_image_dlc_kmeans_enabled:
            self._schedule_saved_color_frame_annotation(
                cage_number=cage_number,
                image_source=item.get("source_frame"),
                color_source_path=item.get("color_source_path"),
                corners=corners,
                mouse_box=mouse_box,
                solved=solved,
                status=status,
            )
        self._delete_processed_color_source(
            item.get("color_source_path"),
            mouse_annotated_history_path,
        )
        async_queue_sizes = self._get_async_queue_sizes()
        (
            plot_paths_for_emit,
            plot_title_for_emit,
            plot_revision_for_emit,
            plotted_window_for_emit,
        ) = self._get_plot_state_snapshot(
            cage_number,
            self._build_processing_title(cage_number, window_start, window_end),
        )
        trajectory_diagnostics = self._build_trajectory_diagnostics(row, mouse_box)

        self.trajectory_ready.emit(
            {
                "cage_number": cage_number,
                "frame_name": image_file.name,
                "frame_id": frame_id,
                "status": status,
                "coordinateMode": self.coordinate_mode,
                "zAvailable": not self._is_e2_xy_mode(),
                "plot_paths": plot_paths_for_emit or plot_paths,
                "plot_title": plot_title_for_emit,
                "plot_revision": plot_revision_for_emit,
                "plot_window_index": plotted_window_for_emit,
                "pending_frames": self._pending_count(cage_number),
                "processed_frames": self.processed_frame_count,
                "processed_frames_for_cage": self.processed_frame_count_by_cage.get(cage_number, 0),
                "dropped_frames_for_cage": self.dropped_frame_count_by_cage.get(cage_number, 0),
                "total_dropped_frames": self.total_dropped_frame_count,
                "effective_yolo_fps": self.yolo_fps_ema,
                "effective_processing_fps": self.processing_fps_ema,
                "record_queue_size": async_queue_sizes["recordQueueSize"],
                "preview_queue_size": async_queue_sizes["previewQueueSize"],
                "plot_queue_size": async_queue_sizes["plotQueueSize"],
                "estimated_remaining_seconds": self._estimate_remaining_seconds(cage_number),
                "mouse_box": _serialize_detection_box(mouse_box),
                "corners": _serialize_corners(corners),
                "solved": solved,
                "trajectory_diagnostics": trajectory_diagnostics,
                "mouse_annotated_path": str(mouse_annotated_path) if mouse_annotated_path else "",
                "mouse_annotated_history_path": str(mouse_annotated_history_path) if mouse_annotated_history_path else "",
            }
        )
        self._record_stage_timing(
            "frame_finish_total",
            (time.perf_counter() - finish_start) * 1000.0,
        )

    @staticmethod
    def _format_timestamp(timestamp: float) -> str:
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _parse_timestamp_text(timestamp_text: str) -> float | None:
        try:
            return datetime.strptime(timestamp_text, "%Y-%m-%d %H:%M:%S").timestamp()
        except Exception:
            return None

    def _get_window_info(self, cage_number: int, timestamp: float) -> tuple[int, float, float]:
        first_timestamp = self.first_timestamp_by_cage.setdefault(cage_number, timestamp)
        window_seconds = max(float(self.plot_window_seconds), 1.0)
        window_index = int(max(timestamp - first_timestamp, 0.0) // window_seconds)
        window_start = first_timestamp + window_index * window_seconds
        window_end = window_start + window_seconds
        return window_index, window_start, window_end

    def _build_processing_title(self, cage_number: int, window_start: float, window_end: float) -> str:
        return (
            f"轨迹绘制中 | 鼠笼{cage_number} | "
            f"{self._format_timestamp(window_start)} - {self._format_timestamp(window_end)}"
        )

    def _get_plot_state_snapshot(
        self,
        cage_number: int,
        default_title: str,
    ) -> tuple[dict[str, str], str, int, int | None]:
        with self.plot_state_lock:
            return (
                dict(self.latest_plot_paths.get(cage_number, {})),
                self.latest_plot_title_by_cage.get(cage_number, default_title),
                self.plot_revision_by_cage.get(cage_number, -1),
                self.last_plotted_window_by_cage.get(cage_number),
            )

    def _next_plot_revision(self, cage_number: int) -> int:
        with self.plot_state_lock:
            revision = self.plot_revision_by_cage.get(cage_number, -1) + 1
            self.plot_revision_by_cage[cage_number] = revision
            return revision

    def _estimate_remaining_seconds(self, cage_number: int | None = None) -> float | None:
        if cage_number is None:
            elapsed = max(time.time() - self.processing_started_at, 0.001)
            processed_count = self.processed_frame_count
        else:
            elapsed = max(time.time() - self.processing_started_at_by_cage.get(cage_number, self.processing_started_at), 0.001)
            processed_count = self.processed_frame_count_by_cage.get(cage_number, 0)
        speed = processed_count / elapsed
        if speed <= 0:
            return None
        return self._pending_count(cage_number) / speed

    def _build_plot_paths_from_dir(self, plots_dir: Path) -> dict[str, str]:
        paths = {
            "xy_trajectory": str(plots_dir / "xy_trajectory.png"),
            "occupancy_heatmap": str(plots_dir / "occupancy_heatmap.png"),
        }
        if not self._is_e2_xy_mode():
            paths.update(
                {
                    "xyz_trajectory": str(plots_dir / "xyz_trajectory.png"),
                    "height_trajectory": str(plots_dir / "height_trajectory.png"),
                }
            )
        return paths

    def _build_latest_plot_paths(self, cage_number: int) -> dict[str, str]:
        plots_dir = self._get_cage_plots_dir(cage_number)
        paths = {
            "xy_trajectory": str(plots_dir / "latest_xy_trajectory.png"),
            "occupancy_heatmap": str(plots_dir / "latest_occupancy_heatmap.png"),
        }
        if not self._is_e2_xy_mode():
            paths.update(
                {
                    "xyz_trajectory": str(plots_dir / "latest_xyz_trajectory.png"),
                    "height_trajectory": str(plots_dir / "latest_height_trajectory.png"),
                }
            )
        return paths

    def _publish_latest_plot_paths(self, cage_number: int, source_plot_paths: dict[str, str]) -> dict[str, str]:
        latest_plot_paths = self._build_latest_plot_paths(cage_number)
        for plot_key, source_path_text in source_plot_paths.items():
            source_path = Path(str(source_path_text))
            target_path = Path(latest_plot_paths.get(plot_key, ""))
            if not source_path.exists() or not target_path:
                continue
            try:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                temp_path = target_path.with_name(
                    f"{target_path.name}.{time.time_ns()}_{threading.get_ident()}.tmp"
                )
                with _OUTPUT_WRITE_LOCK:
                    try:
                        shutil.copyfile(source_path, temp_path)
                        temp_path.replace(target_path)
                    finally:
                        try:
                            if temp_path.exists():
                                temp_path.unlink()
                        except OSError:
                            pass
            except Exception as error:
                logger.error(
                    f"publish latest mouse trajectory plot failed: cage={cage_number}, "
                    f"key={plot_key}, source={source_path}, target={target_path}, reason={error}"
                )
        return latest_plot_paths

    def _build_output_metadata(
        self,
        cage_number: int,
        rows: list[dict[str, Any]] | None = None,
        *,
        frame_count: int | None = None,
        ok_count: int | None = None,
    ) -> dict[str, Any]:
        if frame_count is None:
            frame_count = len(rows or [])
        if ok_count is None:
            ok_count = sum(1 for row in (rows or []) if row.get("status") == "ok")
        return {
            "cageNumber": cage_number,
            "coordinateMode": self.coordinate_mode,
            "zAvailable": not self._is_e2_xy_mode(),
            "referenceImage": (
                ""
                if self._is_e2_xy_mode()
                else str(self.reference_image_path or "")
            ),
            "gridJson": (
                "" if self._is_e2_xy_mode() else str(self.grid_json_path or "")
            ),
            "boxWeight": str(self.box_model_path or ""),
            "mouseWeight": str(
                self.xy_mouse_model_path
                if self._is_e2_xy_mode()
                else self.mouse_model_path
            ),
            "xyModelWeight": str(self.xy_model_path) if self._is_e2_xy_mode() else "",
            "xySegmenterWeight": (
                str(self.xy_sam_model_path) if self._is_e2_xy_mode() else ""
            ),
            "instrumentAreaJson": (
                ""
                if self._is_e2_xy_mode()
                else str(self.instrument_area_json_path or "")
            ),
            "imageRegistrationJson": (
                ""
                if self._is_e2_xy_mode()
                else str(self.registration_json_path or "")
            ),
            "imageRegistration": (
                None if self._is_e2_xy_mode() else self.static_registration
            ),
            "trajectoryTuning": self.get_runtime_tuning(),
            "trajectoryTuningHistory": self.get_tuning_history(),
            "frameCount": int(frame_count),
            "okCount": int(ok_count),
            "effectiveYoloFps": self.yolo_fps_ema,
            "effectiveProcessingFps": self.processing_fps_ema,
            "droppedFramesForCage": self.dropped_frame_count_by_cage.get(cage_number, 0),
            "totalDroppedFrames": self.total_dropped_frame_count,
            "busySkipCount": self.busy_skip_count_by_cage.get(cage_number, 0),
            "sourceFrameDropCount": self.source_frame_drop_count_by_cage.get(cage_number, 0),
            "staleFrameCount": self.stale_frame_count_by_cage.get(cage_number, 0),
            "duplicateFrameCount": self.duplicate_frame_count_by_cage.get(cage_number, 0),
            "queueDropCount": self.queue_drop_count_by_cage.get(cage_number, 0),
            "plotWindowDropCount": self.plot_window_drop_count_by_cage.get(
                cage_number,
                0,
            ),
            "outputBufferDropCount": self.output_buffer_drop_count_by_cage.get(
                cage_number,
                0,
            ),
            "maxUnflushedRowsPerCage": self.max_unflushed_rows_per_cage,
            "maxPendingFramesPerCage": self.max_pending_frames_per_cage,
            "maxTotalPendingFrames": self.max_total_pending_frames,
            "totalPlotPointCount": len(
                self.total_plot_rows_by_cage.get(cage_number, [])
            ),
            "totalPlotSampleIntervalSeconds": (
                self.total_plot_sample_interval_by_cage.get(
                    cage_number,
                    self.total_plot_sample_interval_seconds,
                )
            ),
            "annotatedOutputSize": list(self.annotated_output_size),
            **self._get_async_queue_sizes(),
        }

    def _append_runtime_outputs(
        self,
        cage_number: int,
        image_file: Path,
        export_dir: Path,
        new_rows: list[dict[str, Any]],
        total_row_count: int,
        ok_count: int,
        shift_log: list[dict[str, Any]],
    ):
        del image_file
        export_dir.mkdir(parents=True, exist_ok=True)
        data_dir = self._get_cage_data_dir(cage_number)
        data_dir.mkdir(parents=True, exist_ok=True)
        self._cleanup_legacy_flat_files(export_dir)

        csv_path = data_dir / "trajectory.csv"
        jsonl_path = data_dir / "trajectory.jsonl"
        csv_persisted = max(
            self.persisted_csv_row_count_by_cage.get(cage_number, 0),
            0,
        )
        jsonl_persisted = max(
            self.persisted_jsonl_row_count_by_cage.get(cage_number, 0),
            0,
        )
        data_errors: list[str] = []
        csv_row_count = 0
        jsonl_row_count = 0
        csv_write_ms = 0.0
        jsonl_write_ms = 0.0

        if csv_persisted == 0 and jsonl_persisted == 0:
            final_json_path = data_dir / "trajectory.json"
            try:
                if final_json_path.exists():
                    final_json_path.unlink()
            except OSError as error:
                logger.warning(
                    f"remove stale final trajectory json failed cage={cage_number}: {error}"
                )

        if new_rows:
            csv_rows = [
                row
                for row in new_rows
                if int(row.get("frameIndex", 0) or 0) > csv_persisted
            ]
            jsonl_rows = [
                row
                for row in new_rows
                if int(row.get("frameIndex", 0) or 0) > jsonl_persisted
            ]
            csv_row_count = len(csv_rows)
            jsonl_row_count = len(jsonl_rows)

            csv_write_start = time.perf_counter()
            try:
                if csv_rows and csv_persisted == 0:
                    self._save_csv_atomic(csv_path, csv_rows)
                elif csv_rows:
                    with _OUTPUT_WRITE_LOCK:
                        append_csv(csv_path, csv_rows)
                if csv_rows:
                    csv_persisted = max(
                        int(row.get("frameIndex", 0) or 0)
                        for row in csv_rows
                    )
                    self.persisted_csv_row_count_by_cage[cage_number] = csv_persisted
            except Exception as error:
                data_errors.append(f"CSV: {error}")
                logger.exception(
                    f"mouse trajectory CSV append failed cage={cage_number}"
                )
            finally:
                csv_write_ms = (
                    time.perf_counter() - csv_write_start
                ) * 1000.0
                self._record_stage_timing(
                    "csv_write",
                    csv_write_ms,
                )

            jsonl_write_start = time.perf_counter()
            try:
                if jsonl_rows and jsonl_persisted == 0:
                    self._write_text_atomic(
                        jsonl_path,
                        "".join(
                            json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                            + "\n"
                            for row in jsonl_rows
                        ),
                        encoding="utf-8",
                    )
                elif jsonl_rows:
                    with _OUTPUT_WRITE_LOCK:
                        with jsonl_path.open("a", encoding="utf-8") as jsonl_file:
                            for row in jsonl_rows:
                                jsonl_file.write(
                                    json.dumps(
                                        row,
                                        ensure_ascii=False,
                                        separators=(",", ":"),
                                    )
                                )
                                jsonl_file.write("\n")
                if jsonl_rows:
                    jsonl_persisted = max(
                        int(row.get("frameIndex", 0) or 0)
                        for row in jsonl_rows
                    )
                    self.persisted_jsonl_row_count_by_cage[cage_number] = (
                        jsonl_persisted
                    )
            except Exception as error:
                data_errors.append(f"JSONL: {error}")
                logger.exception(
                    f"mouse trajectory JSONL append failed cage={cage_number}"
                )
            finally:
                jsonl_write_ms = (
                    time.perf_counter() - jsonl_write_start
                ) * 1000.0
                self._record_stage_timing(
                    "jsonl_write",
                    jsonl_write_ms,
                )

        self.persisted_row_count_by_cage[cage_number] = min(
            csv_persisted,
            jsonl_persisted,
        )

        metadata = self._build_output_metadata(
            cage_number,
            frame_count=total_row_count,
            ok_count=ok_count,
        )
        metadata["runtimeStorageMode"] = "incremental_jsonl"
        metadata["runtimeFramesFile"] = "trajectory.jsonl"
        metadata["persistedCsvRows"] = csv_persisted
        metadata["persistedJsonlRows"] = jsonl_persisted
        status_write_start = time.perf_counter()
        try:
            self._write_text_atomic(
                data_dir / "trajectory_runtime_status.json",
                json.dumps(
                    {
                        "metadata": metadata,
                        "framesFile": "trajectory.jsonl",
                        "finalized": False,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            logger.exception(
                f"mouse trajectory runtime status save failed cage={cage_number}"
            )
        finally:
            self._record_stage_timing(
                "runtime_status_write",
                (time.perf_counter() - status_write_start) * 1000.0,
            )

        try:
            self._write_text_atomic(
                data_dir / "box_shift_log.json",
                json.dumps(
                    {"thresholdPx": self.shift_threshold_px, "events": shift_log},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            logger.exception(
                f"mouse trajectory box shift log save failed cage={cage_number}"
            )

        self._emit_runtime_diagnostic(
            "trajectory_output_runtime",
            f"cage={cage_number}, csv_rows={csv_row_count}, "
            f"csv_write_ms={csv_write_ms:.2f}, csv_path={csv_path}, "
            f"jsonl_rows={jsonl_row_count}, "
            f"jsonl_write_ms={jsonl_write_ms:.2f}, jsonl_path={jsonl_path}, "
            f"persisted_csv_rows={csv_persisted}, "
            f"persisted_jsonl_rows={jsonl_persisted}, "
            f"errors={len(data_errors)}",
        )

        if data_errors:
            raise RuntimeError("; ".join(data_errors))

    def _append_runtime_outputs_job(
        self,
        cage_number: int,
        image_file: Path,
        export_dir: Path,
        new_rows: list[dict[str, Any]],
        total_row_count: int,
        ok_count: int,
        shift_log: list[dict[str, Any]],
    ):
        try:
            self._append_runtime_outputs(
                cage_number,
                image_file,
                export_dir,
                new_rows,
                total_row_count,
                ok_count,
                shift_log,
            )
        except Exception:
            self._prepend_unflushed_rows(cage_number, new_rows)
            raise

    def _build_plot_paths(self, cage_number: int) -> dict[str, str]:
        plots_dir = self._get_cage_plots_dir(cage_number)
        return self._build_plot_paths_from_dir(plots_dir)

    def _get_window_plots_dir(self, cage_number: int, window_index: int, window_start: float, window_end: float) -> Path:
        start_text = datetime.fromtimestamp(window_start).strftime("%Y%m%d_%H%M%S")
        end_text = datetime.fromtimestamp(window_end).strftime("%H%M%S")
        plots_dir = self._get_cage_plots_dir(cage_number) / "windows" / f"window_{window_index:05d}_{start_text}_{end_text}"
        plots_dir.mkdir(parents=True, exist_ok=True)
        return plots_dir

    def _window_rows(self, rows: list[dict[str, Any]], window_index: int) -> list[dict[str, Any]]:
        return [row for row in rows if int(row.get("windowIndex", -1) or -1) == int(window_index)]

    def _save_window_plot(
        self,
        cage_number: int,
        image_file: Path,
        rows: list[dict[str, Any]],
        shift_log: list[dict[str, Any]],
        window_index: int,
        *,
        mark_final: bool = True,
    ) -> dict[str, str] | None:
        window_rows = self._window_rows(rows, window_index)
        if not window_rows:
            return None
        plot_start = time.perf_counter()
        first_row = window_rows[0]
        window_start_text = str(first_row.get("windowStart", ""))
        window_end_text = str(first_row.get("windowEnd", ""))
        window_start = float(first_row.get("timestamp", time.time()) or time.time())
        parsed_window_start = self._parse_timestamp_text(window_start_text)
        if parsed_window_start is not None:
            window_start = parsed_window_start
        window_end = window_start + max(float(self.plot_window_seconds), 1.0)
        plots_dir = self._get_window_plots_dir(cage_number, window_index, window_start, window_end)
        plot_rows = [dict(row, frameIndex=index) for index, row in enumerate(window_rows, 1)]
        save_plots(plots_dir, plot_rows, self.instrument_polygon_phys)
        window_plot_paths = self._build_plot_paths_from_dir(plots_dir)
        latest_plot_paths = self._publish_latest_plot_paths(
            cage_number,
            window_plot_paths,
        )
        plot_paths = window_plot_paths
        logger.info(
            f"mouse trajectory window plot saved: cage={cage_number}, "
            f"window={window_index}, final={mark_final}, dir={plots_dir}, "
            f"latest={latest_plot_paths}"
        )
        title_suffix = "轨迹区间" if mark_final else "轨迹区间生成中"
        title = f"{window_start_text} - {window_end_text} | {title_suffix}"
        with self.plot_state_lock:
            self.latest_plot_paths[cage_number] = plot_paths
            self.latest_plot_title_by_cage[cage_number] = title
            if mark_final:
                self.last_plotted_window_by_cage[cage_number] = max(
                    self.last_plotted_window_by_cage.get(cage_number, -1),
                    window_index,
                )
            plot_revision = self.plot_revision_by_cage.get(cage_number, -1) + 1
            self.plot_revision_by_cage[cage_number] = plot_revision
        self.trajectory_ready.emit(
            {
                "event_type": "plot_ready",
                "cage_number": cage_number,
                "status": "plot_ready",
                "plot_paths": dict(plot_paths),
                "plot_title": title,
                "plot_revision": plot_revision,
                "plot_window_index": window_index,
            }
        )
        plot_ms = (time.perf_counter() - plot_start) * 1000.0
        self._record_stage_timing("window_plot", plot_ms)
        self._emit_runtime_diagnostic(
            "trajectory_plot_runtime",
            f"kind=window, cage={cage_number}, window={window_index}, "
            f"points={len(plot_rows)}, plot_ms={plot_ms:.2f}, "
            f"final={mark_final}, path={plots_dir}",
        )
        return plot_paths

    @staticmethod
    def _compact_plot_row(row: dict[str, Any]) -> dict[str, Any]:
        plot_fields = (
            "frameIndex",
            "frameName",
            "frameId",
            "timestamp",
            "datetime",
            "windowIndex",
            "windowStart",
            "windowEnd",
            "status",
            "X",
            "Y",
            "Z",
            "rawX",
            "rawY",
            "rawZ",
        )
        return {field: row.get(field) for field in plot_fields}

    def _update_plot_buffers(
        self,
        cage_number: int,
        row: dict[str, Any],
    ) -> tuple[int, list[dict[str, Any]]] | None:
        cage_number = int(cage_number)
        plot_row = self._compact_plot_row(row)
        self.latest_plot_row_by_cage[cage_number] = plot_row
        window_index = int(plot_row.get("windowIndex", 0) or 0)
        active_window_index = self.active_window_index_by_cage.get(cage_number)
        completed_window = None

        if active_window_index is None:
            self.active_window_index_by_cage[cage_number] = window_index
            self.window_rows_by_cage[cage_number] = [plot_row]
        elif window_index == active_window_index:
            self.window_rows_by_cage.setdefault(cage_number, []).append(plot_row)
        elif window_index > active_window_index:
            completed_window = (
                active_window_index,
                [
                    dict(window_row)
                    for window_row in self.window_rows_by_cage.get(cage_number, [])
                ],
            )
            self.active_window_index_by_cage[cage_number] = window_index
            self.window_rows_by_cage[cage_number] = [plot_row]

        sample_interval = self.total_plot_sample_interval_by_cage.setdefault(
            cage_number,
            self.total_plot_sample_interval_seconds,
        )
        timestamp = float(plot_row.get("timestamp", 0.0) or 0.0)
        last_sample_timestamp = self.last_total_plot_sample_timestamp_by_cage.get(
            cage_number,
            float("-inf"),
        )
        total_rows = self.total_plot_rows_by_cage.setdefault(cage_number, [])
        if not total_rows or timestamp - last_sample_timestamp >= sample_interval:
            total_rows.append(plot_row)
            self.last_total_plot_sample_timestamp_by_cage[cage_number] = timestamp

            while len(total_rows) > self.max_total_plot_points_per_cage:
                total_rows[:] = total_rows[::2]
                sample_interval *= 2.0
                self.total_plot_sample_interval_by_cage[cage_number] = (
                    sample_interval
                )
                logger.info(
                    f"mouse trajectory total plot points decimated cage={cage_number}, "
                    f"points={len(total_rows)}, sample_interval={sample_interval:.3f}s"
                )

        return completed_window

    def _get_total_plot_rows_snapshot(
        self,
        cage_number: int,
    ) -> list[dict[str, Any]]:
        rows = [
            dict(row)
            for row in self.total_plot_rows_by_cage.get(int(cage_number), [])
        ]
        latest_row = self.latest_plot_row_by_cage.get(int(cage_number))
        if latest_row is not None and (
            not rows
            or int(rows[-1].get("frameIndex", 0) or 0)
            != int(latest_row.get("frameIndex", 0) or 0)
        ):
            rows.append(dict(latest_row))
        return [
            dict(row, frameIndex=index)
            for index, row in enumerate(rows, 1)
        ]

    @staticmethod
    def _scan_jsonl_summary(jsonl_path: Path) -> tuple[int, int, int]:
        frame_count = 0
        ok_count = 0
        invalid_count = 0
        if not jsonl_path.exists():
            return frame_count, ok_count, invalid_count

        with jsonl_path.open("r", encoding="utf-8") as jsonl_file:
            for line in jsonl_file:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    invalid_count += 1
                    continue
                frame_count += 1
                if row.get("status") == "ok":
                    ok_count += 1
        return frame_count, ok_count, invalid_count

    def _write_final_trajectory_json(
        self,
        cage_number: int,
        data_dir: Path,
    ) -> dict[str, Any]:
        jsonl_path = data_dir / "trajectory.jsonl"
        frame_count, ok_count, invalid_count = self._scan_jsonl_summary(jsonl_path)
        metadata = self._build_output_metadata(
            cage_number,
            frame_count=frame_count,
            ok_count=ok_count,
        )
        metadata["runtimeStorageMode"] = "finalized_json"
        metadata["sourceFramesFile"] = "trajectory.jsonl"
        metadata["invalidJsonlRows"] = invalid_count
        expected_frame_count = self.processed_frame_count_by_cage.get(
            int(cage_number),
            0,
        )
        metadata["expectedProcessedFrames"] = expected_frame_count
        metadata["missingPersistedFrames"] = max(
            expected_frame_count - frame_count,
            0,
        )

        output_path = data_dir / "trajectory.json"
        temp_path = output_path.with_name(
            f"{output_path.name}.{time.time_ns()}_{threading.get_ident()}.tmp"
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with _OUTPUT_WRITE_LOCK:
            try:
                with temp_path.open("w", encoding="utf-8") as output_file:
                    output_file.write('{"metadata":')
                    output_file.write(
                        json.dumps(
                            metadata,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                    )
                    output_file.write(',"frames":[')
                    first_row = True
                    if jsonl_path.exists():
                        with jsonl_path.open("r", encoding="utf-8") as jsonl_file:
                            for line in jsonl_file:
                                line = line.strip()
                                if not line:
                                    continue
                                try:
                                    row = json.loads(line)
                                except json.JSONDecodeError:
                                    continue
                                if not first_row:
                                    output_file.write(",")
                                output_file.write(
                                    json.dumps(
                                        row,
                                        ensure_ascii=False,
                                        separators=(",", ":"),
                                    )
                                )
                                first_row = False
                    output_file.write("]}")
                temp_path.replace(output_path)
            finally:
                try:
                    if temp_path.exists():
                        temp_path.unlink()
                except OSError:
                    pass

        self._write_text_atomic(
            data_dir / "trajectory_runtime_status.json",
            json.dumps(
                {
                    "metadata": metadata,
                    "framesFile": "trajectory.json",
                    "finalized": (
                        int(metadata.get("missingPersistedFrames", 0) or 0) == 0
                    ),
                    "partial": (
                        int(metadata.get("missingPersistedFrames", 0) or 0) > 0
                    ),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        if invalid_count:
            logger.warning(
                f"mouse trajectory final JSON skipped invalid JSONL rows "
                f"cage={cage_number}, invalid={invalid_count}"
            )
        if frame_count < expected_frame_count:
            logger.error(
                f"mouse trajectory final JSON is missing persisted frames "
                f"cage={cage_number}, expected={expected_frame_count}, "
                f"actual={frame_count}"
            )
        return metadata

    def _finalize_data_outputs(
        self,
        cage_number: int,
        shift_log: list[dict[str, Any]],
    ) -> bool:
        data_dir = self._get_cage_data_dir(cage_number)
        data_dir.mkdir(parents=True, exist_ok=True)
        final_json_ok = False
        try:
            metadata = self._write_final_trajectory_json(cage_number, data_dir)
            final_json_ok = int(metadata.get("missingPersistedFrames", 0) or 0) == 0
        except Exception:
            logger.exception(
                f"mouse trajectory final JSON save failed cage={cage_number}"
            )
        try:
            self._write_text_atomic(
                data_dir / "box_shift_log.json",
                json.dumps(
                    {"thresholdPx": self.shift_threshold_px, "events": shift_log},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            logger.exception(
                f"mouse trajectory final box shift log save failed cage={cage_number}"
            )
        if self.instrument_polygon_phys:
            try:
                self._write_text_atomic(
                    data_dir / "instrument_area.json",
                    json.dumps(
                        {
                            "source": (
                                str(self.instrument_area_json_path)
                                if self.instrument_area_json_path
                                else ""
                            ),
                            "imagePolygon": self.instrument_polygon_img,
                            "physicalPolygon": self.instrument_polygon_phys,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            except Exception:
                logger.exception(
                    f"mouse trajectory instrument area save failed cage={cage_number}"
                )
        return final_json_ok

    def _save_total_plot(
        self,
        cage_number: int,
        image_file: Path,
        rows: list[dict[str, Any]],
        shift_log: list[dict[str, Any]],
    ) -> dict[str, str]:
        plot_start = time.perf_counter()
        del image_file, shift_log
        plots_dir = self._get_cage_plots_dir(cage_number) / "total"
        plots_dir.mkdir(parents=True, exist_ok=True)
        save_plots(plots_dir, rows, self.instrument_polygon_phys)
        total_plot_paths = self._build_plot_paths_from_dir(plots_dir)
        self._publish_latest_plot_paths(
            cage_number,
            total_plot_paths,
        )
        plot_paths = total_plot_paths
        first_time = rows[0].get("datetime", "") if rows else ""
        last_time = rows[-1].get("datetime", "") if rows else ""
        self.latest_plot_paths[cage_number] = plot_paths
        logger.info(
            f"mouse trajectory total plot saved: cage={cage_number}, "
            f"points={len(rows)}, dir={plots_dir}"
        )
        self.latest_plot_title_by_cage[cage_number] = (
            f"{first_time} - {last_time} | 完整轨迹"
        )
        self.trajectory_ready.emit(
            {
                "event_type": "plot_ready",
                "cage_number": cage_number,
                "status": "plot_ready",
                "plot_paths": dict(plot_paths),
                "plot_title": self.latest_plot_title_by_cage[cage_number],
                "plot_revision": self._next_plot_revision(cage_number),
                "plot_window_index": None,
            }
        )
        plot_ms = (time.perf_counter() - plot_start) * 1000.0
        self._record_stage_timing("total_plot", plot_ms)
        self._emit_runtime_diagnostic(
            "trajectory_plot_runtime",
            f"kind=total, cage={cage_number}, points={len(rows)}, "
            f"plot_ms={plot_ms:.2f}, path={plots_dir}",
        )
        return plot_paths

    def _maybe_flush_outputs(
        self,
        cage_number: int,
        image_file: Path,
        row: dict[str, Any],
        shift_log: list[dict[str, Any]],
        timestamp: float,
    ) -> dict[str, str]:
        last_flush_time = self.last_output_flush_by_cage.get(cage_number, 0.0)
        latest_plot_paths = self.latest_plot_paths.get(cage_number, {})

        completed_window = self._update_plot_buffers(cage_number, row)
        if completed_window is not None:
            window_index, rows_snapshot = completed_window
            submitted = self._submit_async_job(
                ("window_plot", int(cage_number), int(window_index), "final"),
                self.plot_executor,
                self._save_window_plot,
                cage_number,
                image_file,
                rows_snapshot,
                [dict(event) for event in shift_log],
                window_index,
            )
            if not submitted:
                self.plot_window_drop_count_by_cage[cage_number] = (
                    self.plot_window_drop_count_by_cage.get(cage_number, 0) + 1
                )
                self.last_plotted_window_by_cage[cage_number] = max(
                    self.last_plotted_window_by_cage.get(cage_number, -1),
                    window_index,
                )
                logger.warning(
                    f"mouse trajectory window plot skipped because plot queue is full: "
                    f"cage={cage_number}, window={window_index}"
                )

        live_plot_interval = max(float(self.live_plot_interval_seconds), 0.5)
        last_live_plot = self.last_live_plot_schedule_by_cage.get(cage_number, 0.0)
        current_window_index = self.active_window_index_by_cage.get(cage_number)
        current_window_rows = self.window_rows_by_cage.get(cage_number, [])
        if (
            self.live_preview_cage_number == int(cage_number)
            and current_window_index is not None
            and len(current_window_rows) >= 2
            and timestamp - last_live_plot >= live_plot_interval
        ):
            preview_rows = [dict(plot_row) for plot_row in current_window_rows]
            preview_submitted = self._submit_async_job(
                (
                    "window_plot",
                    int(cage_number),
                    int(current_window_index),
                    "preview",
                ),
                self.plot_executor,
                self._save_window_plot,
                cage_number,
                image_file,
                preview_rows,
                [dict(event) for event in shift_log],
                int(current_window_index),
                mark_final=False,
            )
            if preview_submitted:
                self.last_live_plot_schedule_by_cage[cage_number] = timestamp

        should_flush_data = (
            self.processed_frame_count_by_cage.get(cage_number, 0) <= 1
            or (timestamp - last_flush_time) >= self.output_flush_interval_seconds
        )
        if should_flush_data:
            with self.runtime_flush_lock:
                rows_snapshot = self.unflushed_rows_by_cage.get(cage_number, [])
                self.unflushed_rows_by_cage[cage_number] = []
            shift_log_snapshot = [dict(event) for event in shift_log]
            submitted = self._submit_async_job(
                ("data_flush", int(cage_number)),
                self.output_executor,
                self._append_runtime_outputs_job,
                cage_number,
                image_file,
                self._get_cage_export_dir(cage_number),
                rows_snapshot,
                self.processed_frame_count_by_cage.get(cage_number, 0),
                self.ok_frame_count_by_cage.get(cage_number, 0),
                shift_log_snapshot,
            )
            if submitted:
                self.last_output_flush_by_cage[cage_number] = timestamp
            elif rows_snapshot:
                self._prepend_unflushed_rows(cage_number, rows_snapshot)

        return latest_plot_paths

    def _flush_all_outputs(self, final: bool = False):
        cage_numbers = sorted(self.processed_frame_count_by_cage)
        for cage_number in cage_numbers:
            latest_row = self.latest_plot_row_by_cage.get(cage_number, {})
            image_file = Path(
                str(latest_row.get("frameName") or "trajectory_frame")
            )
            shift_log = self.shift_logs.setdefault(cage_number, [])

            with self.runtime_flush_lock:
                rows_snapshot = self.unflushed_rows_by_cage.get(cage_number, [])
                self.unflushed_rows_by_cage[cage_number] = []
            if rows_snapshot:
                flush_succeeded = False
                for attempt in range(2):
                    try:
                        self._append_runtime_outputs(
                            cage_number,
                            image_file,
                            self._get_cage_export_dir(cage_number),
                            rows_snapshot,
                            self.processed_frame_count_by_cage.get(cage_number, 0),
                            self.ok_frame_count_by_cage.get(cage_number, 0),
                            [dict(event) for event in shift_log],
                        )
                        flush_succeeded = True
                        break
                    except Exception:
                        logger.exception(
                            f"mouse trajectory final incremental flush failed "
                            f"cage={cage_number}, attempt={attempt + 1}"
                        )
                if not flush_succeeded:
                    self._prepend_unflushed_rows(cage_number, rows_snapshot)

            if not final:
                continue

            current_window_rows = [
                dict(row)
                for row in self.window_rows_by_cage.get(cage_number, [])
            ]
            current_window_index = self.active_window_index_by_cage.get(
                cage_number
            )
            if current_window_rows and current_window_index is not None:
                try:
                    self._save_window_plot(
                        cage_number=cage_number,
                        image_file=image_file,
                        rows=current_window_rows,
                        shift_log=shift_log,
                        window_index=current_window_index,
                    )
                except Exception:
                    logger.exception(
                        f"mouse trajectory final window plot failed cage={cage_number}"
                    )

            mouse_image_summary: dict[str, Any] = {}
            candidates_dir = (
                self._get_cage_export_dir(cage_number)
                / "mouse_images"
                / "candidates"
            )
            if visible_image_saving_enabled() and (
                self.mouse_image_dlc_kmeans_enabled or any(candidates_dir.glob("candidate_*.jpg"))
            ):
                try:
                    mouse_image_summary = self._finalize_partial_mouse_image_hour(cage_number)
                except Exception:
                    logger.exception(
                        f"mouse DLC-KMeans final image selection failed cage={cage_number}"
                    )

            final_data_ok = self._finalize_data_outputs(cage_number, shift_log)
            total_plot_rows = self._get_total_plot_rows_snapshot(cage_number)
            plot_paths: dict[str, str] = {}
            try:
                plot_paths = self._save_total_plot(
                    cage_number=cage_number,
                    image_file=image_file,
                    rows=total_plot_rows,
                    shift_log=shift_log,
                )
            except Exception:
                logger.exception(
                    f"mouse trajectory total plot failed cage={cage_number}"
                )

            self.trajectory_ready.emit(
                {
                    "cage_number": cage_number,
                    "frame_name": image_file.name,
                    "frame_id": int(latest_row.get("frameId", 0) or 0),
                    "status": "final_done" if final_data_ok else "final_partial",
                    "plot_paths": plot_paths,
                    "plot_title": self.latest_plot_title_by_cage.get(
                        cage_number,
                        "完整轨迹",
                    ),
                    "pending_frames": self._pending_count(cage_number),
                    "processed_frames": self.processed_frame_count,
                    "processed_frames_for_cage": (
                        self.processed_frame_count_by_cage.get(cage_number, 0)
                    ),
                    "dropped_frames_for_cage": self.dropped_frame_count_by_cage.get(
                        cage_number,
                        0,
                    ),
                    "total_dropped_frames": self.total_dropped_frame_count,
                    "effective_yolo_fps": self.yolo_fps_ema,
                    "effective_processing_fps": self.processing_fps_ema,
                    "record_queue_size": self._get_async_queue_sizes()[
                        "recordQueueSize"
                    ],
                    "preview_queue_size": self._get_async_queue_sizes()[
                        "previewQueueSize"
                    ],
                    "plot_queue_size": self._get_async_queue_sizes()[
                        "plotQueueSize"
                    ],
                    "estimated_remaining_seconds": self._estimate_remaining_seconds(
                        cage_number
                    ),
                    "mouse_box": None,
                    "corners": (
                        self.fixed_corners_by_cage[cage_number].corners
                        if cage_number in self.fixed_corners_by_cage
                        else None
                    ),
                    "solved": None,
                    "mouse_image_selection": mouse_image_summary,
                }
            )

    def _detect_and_cache_fixed_corners(
        self,
        cage_number: int,
        image_file: Path,
        frame_index: int,
        shift_log: list[dict[str, Any]],
        source_frame: Any = None,
    ) -> BoxCorners | None:
        box_source = image_file if source_frame is None else source_frame
        box_result = run_yolo_single(self.box_model, box_source, self.imgsz, self.conf_box)
        corners = extract_box_corners(box_result)
        previous_corners = self.previous_corners_by_cage.get(cage_number, list(self.ref_corners.corners))

        if corners is None:
            if previous_corners is None:
                return None
            corners = BoxCorners(
                [dict(point) for point in previous_corners],
                0.0,
                "previous_mask",
            )
        else:
            if previous_corners is not None:
                corner_shift = mean_corner_distance(corners.corners, previous_corners)
                if corner_shift > self.shift_threshold_px:
                    shift_log.append(
                        {
                            "frameIndex": frame_index,
                            "frameName": image_file.name,
                            "meanShiftPx": corner_shift,
                            "thresholdPx": self.shift_threshold_px,
                            "corners": [[point["x"], point["y"]] for point in corners.corners],
                        }
                    )

        fixed_corners = BoxCorners(
            [dict(point) for point in corners.corners],
            corners.conf,
            f"fixed_{corners.source}_json",
        )
        self.fixed_corners_by_cage[cage_number] = fixed_corners
        self.previous_corners_by_cage[cage_number] = [dict(point) for point in corners.corners]
        self._save_fixed_corners_json(cage_number, image_file, fixed_corners)
        return fixed_corners

    def _save_fixed_corners_json(self, cage_number: int, image_file: Path, corners: BoxCorners):
        data_dir = get_cage_data_dir(cage_number)
        self._write_text_atomic(
            data_dir / "fixed_box_corners.json",
            json.dumps(
                {
                    "schemaVersion": 2,
                    "cageNumber": cage_number,
                    "frameName": image_file.name,
                    "sourceImage": str(image_file),
                    "source": corners.source,
                    "confidence": corners.conf,
                    "corners": corners.corners,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def _load_fixed_corners_json(self, cage_number: int) -> BoxCorners | None:
        json_path = get_cage_data_dir(cage_number) / "fixed_box_corners.json"
        if not json_path.exists():
            return None

        try:
            json_data = json.loads(json_path.read_text(encoding="utf-8"))
            schema_version = int(json_data.get("schemaVersion", 1) or 1)
            source = str(json_data.get("source", "fixed_box_json") or "fixed_box_json")
            # Legacy cache files were generated from mask->minAreaRect and should be re-detected.
            if schema_version < 2 or source in {"fixed_box_json", "manual_visible_light"}:
                return None
            corners = BoxCorners(
                [dict(point) for point in json_data.get("corners", [])],
                float(json_data.get("confidence", 0.0) or 0.0),
                source,
            )
            if len(corners.corners) != 4:
                return None
            self.fixed_corners_by_cage[cage_number] = corners
            return corners
        except Exception as error:
            logger.error(f"load fixed box corners failed cage={cage_number}: {error}")
            return None

    def _get_cleanup_interval_seconds(self) -> float:
        return max(float(self.annotated_history_cleanup_interval_seconds), 1.0)

    def _cleanup_history_outputs_if_needed(self):
        current_time = time.time()
        if current_time - self.last_cleanup_time < self._get_cleanup_interval_seconds():
            return

        try:
            if not EXPORT_DIR.exists():
                self.last_cleanup_time = current_time
                return

            retention_seconds = float(self.annotated_history_retention_seconds)
            if retention_seconds <= 0:
                self.last_cleanup_time = current_time
                return

            cutoff_time = current_time - retention_seconds
            deleted_count = 0
            for cage_dir in EXPORT_DIR.glob("cage_*"):
                history_dir = cage_dir / "annotated" / "history"
                if not history_dir.exists():
                    continue
                for file_path in history_dir.iterdir():
                    if not file_path.is_file():
                        continue
                    if file_path.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
                        continue
                    try:
                        if file_path.stat().st_mtime >= cutoff_time:
                            continue
                        file_path.unlink()
                        deleted_count += 1
                    except Exception as error:
                        logger.error(f"delete mouse trajectory history file failed: {file_path}, reason: {error}")

            if deleted_count:
                logger.info(
                    f"mouse_trajectory cleanup finished, "
                    f"retention_seconds={retention_seconds}, deleted_history_files={deleted_count}"
                )
        finally:
            self.last_cleanup_time = current_time

    @staticmethod
    def _cleanup_legacy_flat_files(export_dir: Path):
        legacy_file_names = [
            "annotated_latest.png",
            "box_shift_log.json",
            "fixed_box_corners.json",
            "height_trajectory.png",
            "instrument_area.json",
            "occupancy_heatmap.png",
            "trajectory.csv",
            "trajectory.json",
            "trajectory_latest.csv",
            "trajectory_latest.json",
            "trajectory_latest.png",
            "xy_trajectory.png",
        ]
        for file_name in legacy_file_names:
            file_path = export_dir / file_name
            if not file_path.exists():
                continue
            try:
                file_path.unlink()
            except Exception as error:
                logger.error(f"delete legacy mouse trajectory file failed: {file_path}, reason: {error}")

        legacy_annotated_dir = export_dir / "annotated"
        if legacy_annotated_dir.exists():
            for file_path in legacy_annotated_dir.iterdir():
                if not file_path.is_file():
                    continue
                try:
                    file_path.unlink()
                except Exception as error:
                    logger.error(f"delete legacy mouse trajectory annotated file failed: {file_path}, reason: {error}")
