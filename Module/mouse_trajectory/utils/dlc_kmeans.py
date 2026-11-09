from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import cv2
import numpy as np


@dataclass(frozen=True)
class DlcKmeansSelection:
    image_paths: list[Path]
    cluster_ids: list[int]
    candidate_count: int
    invalid_candidate_count: int


def _downsample_like_dlc(
    image: np.ndarray,
    *,
    resize_width: int,
    target_height: int,
    color: bool,
) -> np.ndarray:
    resized = cv2.resize(
        image,
        (resize_width, target_height),
        interpolation=cv2.INTER_NEAREST,
    )
    if color:
        return np.hstack([resized[:, :, 0], resized[:, :, 1], resized[:, :, 2]])
    return np.mean(resized, axis=2)


def build_dlc_frame_features(
    image_paths: Sequence[Path | str],
    *,
    resize_width: int = 30,
    color: bool = False,
) -> tuple[list[Path], np.ndarray]:
    """Create mean-centered, downsampled frame vectors in DLC style."""
    resize_width = max(int(resize_width), 1)
    valid_paths: list[Path] = []
    raw_features: list[np.ndarray] = []
    target_height: int | None = None

    for value in image_paths:
        image_path = Path(value)
        image = cv2.imread(str(image_path), cv2.IMREAD_COLOR)
        if image is None or image.ndim != 3 or image.shape[0] <= 0 or image.shape[1] <= 0:
            continue
        if target_height is None:
            ratio = min(float(resize_width) / float(image.shape[1]), 1.0)
            resize_width = max(int(round(image.shape[1] * ratio)), 1)
            target_height = max(int(round(image.shape[0] * ratio)), 1)
        feature = _downsample_like_dlc(
            image,
            resize_width=resize_width,
            target_height=target_height,
            color=bool(color),
        )
        valid_paths.append(image_path)
        raw_features.append(np.asarray(feature, dtype=np.float32))

    if not raw_features:
        return [], np.empty((0, 0), dtype=np.float32)
    data = np.stack(raw_features, axis=0)
    data -= data.mean(axis=0, dtype=np.float32)
    return valid_paths, np.ascontiguousarray(data.reshape(len(data), -1), dtype=np.float32)


def select_dlc_kmeans_frames(
    image_paths: Sequence[Path | str],
    *,
    target_count: int = 50,
    resize_width: int = 30,
    color: bool = False,
    max_iter: int = 50,
    random_seed: int = 0,
) -> DlcKmeansSelection:
    """Pick the original-resolution frame nearest each visual K-means center."""
    source_paths = [Path(value) for value in image_paths]
    target_count = max(int(target_count), 0)
    valid_paths, features = build_dlc_frame_features(
        source_paths,
        resize_width=resize_width,
        color=color,
    )
    invalid_count = len(source_paths) - len(valid_paths)
    if target_count == 0 or not valid_paths:
        return DlcKmeansSelection([], [], len(valid_paths), invalid_count)

    cluster_count = min(target_count, len(valid_paths))
    if cluster_count == len(valid_paths):
        return DlcKmeansSelection(
            list(valid_paths), list(range(cluster_count)), len(valid_paths), invalid_count
        )

    cv2.setRNGSeed(int(random_seed))
    criteria = (
        cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_MAX_ITER,
        max(int(max_iter), 1),
        1e-3,
    )
    _compactness, labels, centers = cv2.kmeans(
        features,
        cluster_count,
        None,
        criteria,
        3,
        cv2.KMEANS_PP_CENTERS,
    )
    labels = labels.reshape(-1)

    selected_paths: list[Path] = []
    selected_cluster_ids: list[int] = []
    for cluster_id in range(cluster_count):
        member_indexes = np.flatnonzero(labels == cluster_id)
        if member_indexes.size == 0:
            continue
        member_features = features[member_indexes]
        distances = np.sum(np.square(member_features - centers[cluster_id]), axis=1)
        selected_index = int(member_indexes[int(np.argmin(distances))])
        selected_paths.append(valid_paths[selected_index])
        selected_cluster_ids.append(cluster_id)

    return DlcKmeansSelection(
        selected_paths,
        selected_cluster_ids,
        len(valid_paths),
        invalid_count,
    )
