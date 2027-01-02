"""Live secondary-image admission, independent of subscription preferences.

Checks are advisory before dispatch and again before download. They cannot
reserve the space of a large future work or cancel already-running downloads.
"""
from app.core.v10_disk_policy import DiskDecision


class SecondaryImageGate:
    def __init__(self, queue, *, enabled=False):
        self.queue = queue
        self.enabled = enabled
        self._verified = False

    def mark_verified(self):
        """Called only after the production startup codec/reclaim self-test."""
        self._verified = True

    async def reason(self):
        if not self.enabled or not self._verified:
            return 'secondary_images_not_ready'
        paused, active, failed = await self.queue.admission_snapshot()
        if paused:
            return 'secondary_compression_paused'
        # Stop new secondary downloads on a held integrity/codec failure.
        # Existing originals remain; operator can inspect and retry the hold.
        if failed:
            return 'secondary_compression_failed'
        if active >= self.queue.max_pending:
            return 'secondary_compression_full'
        return None


async def check_download(policy, root, gate, *, work_type, discovery_type):
    decision = policy.check(root, work_type=work_type, discovery_type=discovery_type)
    if decision.allowed and work_type != 'novel' and discovery_type == 'related_follow' and gate is not None:
        reason = await gate.reason()
        if reason:
            return DiskDecision(False, reason, decision.free_bytes)
    return decision
