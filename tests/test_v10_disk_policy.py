import pytest

from app.core.v10_disk_policy import DiskAdmissionPolicy, GIB, TIB


@pytest.mark.parametrize('free,kind,source,allowed,reason', [
    (2*TIB, 'illust', 'related_follow', True, 'allowed'),
    (2*TIB-1, 'illust', 'related_follow', False, 'disk_pause_secondary_images'),
    (2*TIB-1, 'manga', 'direct_follow', True, 'allowed'),
    (2*TIB-1, 'ugoira', 'legacy_unknown', False, 'disk_pause_secondary_images'),
    (TIB, 'manga', 'direct_bookmark', True, 'allowed'),
    (TIB-1, 'illust', 'direct_follow', False, 'disk_pause_images'),
    (TIB-1, 'novel', 'related_follow', True, 'allowed'),
    (500*GIB, 'novel', 'direct_bookmark', True, 'allowed'),
    (500*GIB-1, 'novel', 'direct_bookmark', False, 'disk_pause_all'),
])
def test_thresholds(free, kind, source, allowed, reason):
    policy = DiskAdmissionPolicy(secondary_images_ready=True)
    result = policy.evaluate(free_bytes=free, work_type=kind, discovery_type=source)
    assert (result.allowed, result.reason, result.free_bytes) == (allowed, reason, free)


def test_rollout_gate_and_missing_mount(tmp_path):
    p = DiskAdmissionPolicy()
    assert p.evaluate(free_bytes=3*TIB, work_type='illust', discovery_type='related_follow').reason == 'secondary_images_not_ready'
    assert p.evaluate(free_bytes=3*TIB, work_type='novel', discovery_type='related_follow').allowed
    assert p.evaluate(free_bytes=3*TIB, work_type='illust', discovery_type='direct_follow').allowed
    assert p.check(tmp_path/'absent', work_type='novel', discovery_type='direct_follow').reason == 'disk_unavailable'


def test_configurable_thresholds_and_invalid_inputs():
    with pytest.raises(ValueError):
        DiskAdmissionPolicy(all_archive_min_free_bytes=TIB)
    p = DiskAdmissionPolicy(all_archive_min_free_bytes=10, all_image_min_free_bytes=20,
                            secondary_image_min_free_bytes=30, secondary_images_ready=True)
    assert p.evaluate(free_bytes=29, work_type='illust', discovery_type='related_follow').reason == 'disk_pause_secondary_images'
    with pytest.raises(ValueError):
        p.evaluate(free_bytes=-1, work_type='illust', discovery_type='direct_follow')
    with pytest.raises(ValueError):
        p.evaluate(free_bytes=31, work_type='unknown', discovery_type='direct_follow')
