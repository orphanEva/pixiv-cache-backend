"""Admission rule for automatic V10 downloads, separate from subscriptions.

A denied job is deferred, not failed or removed. Callers must check at
dispatch/worker admission before remote IO or writes. Existing archives,
reads, already-running tasks and local compression are not governed here.
No V9 runtime configuration or existing scheduler is modified.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil

GIB = 1024**3
TIB = 1024**4

_WORK_TYPES = frozenset(('novel', 'illust', 'manga', 'ugoira'))
_DISCOVERY_TYPES = frozenset(('direct_follow', 'direct_bookmark', 'related_follow',
                              'related_bookmark', 'legacy_unknown'))
_SECONDARY = frozenset(('related_follow', 'legacy_unknown'))


@dataclass(frozen=True)
class DiskDecision:
    allowed: bool
    reason: str
    free_bytes: int | None


@dataclass(frozen=True)
class DiskAdmissionPolicy:
    secondary_image_min_free_bytes: int = 2 * TIB
    all_image_min_free_bytes: int = TIB
    all_archive_min_free_bytes: int = 500 * GIB
    # An explicit rollout gate. Subscription preference is independent.
    secondary_images_ready: bool = False

    def __post_init__(self):
        thresholds = (self.all_archive_min_free_bytes,
                      self.all_image_min_free_bytes,
                      self.secondary_image_min_free_bytes)
        if (any(type(n) is not int or n <= 0 for n in thresholds)
                or not thresholds[0] < thresholds[1] < thresholds[2]):
            raise ValueError('Disk thresholds must be positive and strictly ordered')
        if type(self.secondary_images_ready) is not bool:
            raise ValueError('Secondary image readiness must be boolean')

    @staticmethod
    def _validate(work_type, discovery_type):
        if work_type not in _WORK_TYPES or discovery_type not in _DISCOVERY_TYPES:
            raise ValueError('Unknown work or author discovery type')

    def evaluate(self, *, free_bytes: int, work_type: str, discovery_type: str) -> DiskDecision:
        self._validate(work_type, discovery_type)
        if type(free_bytes) is not int or free_bytes < 0:
            raise ValueError('Free bytes must be a non-negative integer')
        image = work_type != 'novel'
        secondary = discovery_type in _SECONDARY
        if free_bytes < self.all_archive_min_free_bytes:
            return DiskDecision(False, 'disk_pause_all', free_bytes)
        if image and free_bytes < self.all_image_min_free_bytes:
            return DiskDecision(False, 'disk_pause_images', free_bytes)
        if image and secondary and free_bytes < self.secondary_image_min_free_bytes:
            return DiskDecision(False, 'disk_pause_secondary_images', free_bytes)
        # Legacy unknown authors are conservative for disk capacity, but the
        # rollout gate only blocks the newly approved related-follow category.
        if image and discovery_type == 'related_follow' and not self.secondary_images_ready:
            return DiskDecision(False, 'secondary_images_not_ready', free_bytes)
        return DiskDecision(True, 'allowed', free_bytes)

    def check(self, archive_root: Path, *, work_type: str, discovery_type: str) -> DiskDecision:
        self._validate(work_type, discovery_type)
        try:
            if not archive_root.is_dir():
                return DiskDecision(False, 'disk_unavailable', None)
            free = shutil.disk_usage(archive_root).free
        except OSError:
            return DiskDecision(False, 'disk_unavailable', None)
        return self.evaluate(free_bytes=free, work_type=work_type, discovery_type=discovery_type)
