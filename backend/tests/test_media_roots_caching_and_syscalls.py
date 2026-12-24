"""Unit and syscall-counting regression tests for media root caching and single-pass validation."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from services.disk_sync_service import DiskSyncService
from utils import media_roots, paths, storage


class _SyscallCounter:
    """Context manager counting os.lstat and os.stat calls."""

    def __init__(self):
        self.lstat_count = 0
        self.stat_count = 0
        self._orig_lstat = os.lstat
        self._orig_stat = os.stat

    def __enter__(self):
        self.lstat_count = 0
        self.stat_count = 0
        self._orig_lstat = os.lstat
        self._orig_stat = os.stat

        def _counting_lstat(*args, **kwargs):
            self.lstat_count += 1
            return self._orig_lstat(*args, **kwargs)

        def _counting_stat(*args, **kwargs):
            self.stat_count += 1
            return self._orig_stat(*args, **kwargs)

        os.lstat = _counting_lstat
        os.stat = _counting_stat
        return self

    def __exit__(self, *exc):
        os.lstat = self._orig_lstat
        os.stat = self._orig_stat

    @property
    def total(self) -> int:
        return self.lstat_count + self.stat_count


def _require_symlinks(tmp_path: Path):
    probe_target = tmp_path / "_symlink_probe_target"
    probe_target.mkdir(exist_ok=True)
    probe_link = tmp_path / "_symlink_probe_link"
    try:
        if not probe_link.exists():
            probe_link.symlink_to(probe_target, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks not supported in this environment")


# ---------------------------------------------------------------------------
# 1. Symlink containment parity (in-root, above-root, adversarial, loops)
# ---------------------------------------------------------------------------


def test_validate_runtime_path_rejects_symlinks_inside_allowed_root(tmp_path):
    _require_symlinks(tmp_path)

    root = (tmp_path / "media").resolve()
    show_dir = root / "Show"
    show_dir.mkdir(parents=True)
    real_file = show_dir / "ep01.mkv"
    real_file.write_bytes(b"video")

    outside = (tmp_path / "outside").resolve()
    outside.mkdir()
    outside_file = outside / "secret.mkv"
    outside_file.write_bytes(b"secret")

    allowed = [root]

    # Regular file inside root -> allowed
    ok, resolved, reason = media_roots.validate_runtime_path_in_roots(real_file, allowed, must_exist=True, expect_dir=False)
    assert ok and resolved == real_file and reason == ""

    # Non-existent export target inside root -> allowed when must_exist=False
    target_srt = show_dir / "ep01.el.srt"
    ok, resolved, reason = media_roots.validate_runtime_path_in_roots(target_srt, allowed, must_exist=False, expect_dir=False)
    assert ok and resolved == target_srt and reason == ""

    # Leaf symlink pointing inside root -> rejected
    leaf_link_in = show_dir / "link_in.mkv"
    leaf_link_in.symlink_to(real_file)
    ok, resolved, reason = media_roots.validate_runtime_path_in_roots(leaf_link_in, allowed, must_exist=False, expect_dir=False)
    assert not ok and resolved is None and "symlink" in reason

    # Leaf symlink pointing outside root -> rejected
    leaf_link_out = show_dir / "link_out.mkv"
    leaf_link_out.symlink_to(outside_file)
    ok, resolved, reason = media_roots.validate_runtime_path_in_roots(leaf_link_out, allowed, must_exist=False, expect_dir=False)
    assert not ok and resolved is None

    # Intermediate directory symlink inside root pointing inside root -> rejected
    dir_link_in = root / "link_show"
    dir_link_in.symlink_to(show_dir, target_is_directory=True)
    ok, resolved, reason = media_roots.validate_runtime_path_in_roots(dir_link_in / "ep01.mkv", allowed, must_exist=False, expect_dir=False)
    assert not ok and resolved is None and "symlink" in reason

    # Intermediate directory symlink inside root pointing outside root -> rejected
    dir_link_out = root / "escape_dir"
    dir_link_out.symlink_to(outside, target_is_directory=True)
    ok, resolved, reason = media_roots.validate_runtime_path_in_roots(dir_link_out / "secret.mkv", allowed, must_exist=False, expect_dir=False)
    assert not ok and resolved is None

    # Broken symlink inside root -> rejected
    broken_link = show_dir / "broken.srt"
    broken_link.symlink_to(show_dir / "does_not_exist.srt")
    ok, resolved, reason = media_roots.validate_runtime_path_in_roots(broken_link, allowed, must_exist=False, expect_dir=False)
    assert not ok and resolved is None

    # Self-referencing symlink loop inside root -> rejected
    loop_link = show_dir / "loop.srt"
    loop_link.symlink_to(loop_link)
    ok, resolved, reason = media_roots.validate_runtime_path_in_roots(loop_link, allowed, must_exist=False, expect_dir=False)
    assert not ok and resolved is None

    # Adversarial symlink inside root pointing to parent above root and re-entering root -> rejected
    reenter_link = root / "bounce"
    reenter_link.symlink_to(tmp_path, target_is_directory=True)
    ok, resolved, reason = media_roots.validate_runtime_path_in_roots(
        reenter_link / "media" / "Show" / "ep01.mkv", allowed, must_exist=False, expect_dir=False
    )
    assert not ok and resolved is None and "symlink" in reason


def test_validate_runtime_path_allows_symlink_above_root_and_rejects_in_root_symlink(tmp_path):
    _require_symlinks(tmp_path)

    real_parent = (tmp_path / "real_parent").resolve()
    real_root = real_parent / "media"
    show_dir = real_root / "Show"
    show_dir.mkdir(parents=True)
    real_file = show_dir / "ep01.mkv"
    real_file.write_bytes(b"video")

    # Symlink to a parent ABOVE the allowed root (like /var -> /private/var on macOS)
    alias_parent = tmp_path / "alias_parent"
    alias_parent.symlink_to(real_parent, target_is_directory=True)

    # Symlink that IS the mapped root itself
    alias_root = tmp_path / "alias_media"
    alias_root.symlink_to(real_root, target_is_directory=True)

    allowed = [real_root]

    # Candidate accessed via symlinked parent above root -> ALLOWED
    via_parent = alias_parent / "media" / "Show" / "ep01.mkv"
    ok, resolved, reason = media_roots.validate_runtime_path_in_roots(via_parent, allowed, must_exist=True, expect_dir=False)
    assert ok and resolved == real_file and reason == ""

    # Candidate accessed via symlinked root -> ALLOWED
    via_root = alias_root / "Show" / "ep01.mkv"
    ok, resolved, reason = media_roots.validate_runtime_path_in_roots(via_root, allowed, must_exist=True, expect_dir=False)
    assert ok and resolved == real_file and reason == ""

    # Symlink INSIDE root accessed through symlinked parent -> STILL REJECTED
    inner_link = real_root / "inner_link"
    inner_link.symlink_to(show_dir, target_is_directory=True)
    ok, resolved, reason = media_roots.validate_runtime_path_in_roots(
        alias_parent / "media" / "inner_link" / "ep01.mkv", allowed, must_exist=False, expect_dir=False
    )
    assert not ok and resolved is None and "symlink" in reason


# ---------------------------------------------------------------------------
# 2. DiskSyncService os.scandir() symlink handling
# ---------------------------------------------------------------------------


def test_disk_sync_scandir_validates_symlink_subdirs_and_skips_regular_subdirs(tmp_path):
    _require_symlinks(tmp_path)

    media_root = (tmp_path / "media").resolve()
    outside = (tmp_path / "outside").resolve()
    outside.mkdir()

    show_dir = media_root / "ShowA"
    season1 = show_dir / "Season 01"
    nested_ok = season1 / "Subs"
    nested_ok.mkdir(parents=True)

    other_in_root = media_root / "OtherInRoot"
    other_in_root.mkdir()
    other_nested_in_root = media_root / "OtherNested"
    other_nested_in_root.mkdir()

    # Depth-1 symlinks: one escaping, one staying inside root
    (show_dir / "Season 02").symlink_to(outside, target_is_directory=True)
    (show_dir / "Season 03").symlink_to(other_in_root, target_is_directory=True)

    # Depth-2 symlinks under Season 01: one escaping, one staying inside root
    (season1 / "EscapeNested").symlink_to(outside, target_is_directory=True)
    (season1 / "AllowedNested").symlink_to(other_nested_in_root, target_is_directory=True)

    gc = {
        "strict_media_roots": True,
        "arr_path_mappings": [{"remote": "/tv", "local": str(media_root)}],
    }
    media_roots.clear_media_roots_cache()

    svc = DiskSyncService()
    called_with = []
    orig_resolve = paths.resolve_contained_dir

    def _tracking_resolve(candidate, *args, **kwargs):
        called_with.append(Path(candidate))
        return orig_resolve(candidate, *args, **kwargs)

    with patch("utils.paths.resolve_contained_dir", side_effect=_tracking_resolve):
        dirs = svc._get_project_directories("ShowA", {"path": str(show_dir)}, episodes=[], global_config=gc)

    dir_set = {d.resolve() for d in dirs}
    assert show_dir in dir_set
    assert season1 in dir_set
    assert nested_ok in dir_set
    assert other_in_root in dir_set
    assert other_nested_in_root in dir_set
    assert outside not in dir_set

    # resolve_contained_dir was called for the project root and the 4 symlink entries,
    # NOT for the regular non-symlink directories (season1, nested_ok).
    assert season1 not in called_with
    assert nested_ok not in called_with
    assert show_dir in called_with
    assert (show_dir / "Season 02") in called_with
    assert (show_dir / "Season 03") in called_with
    assert (season1 / "EscapeNested") in called_with
    assert (season1 / "AllowedNested") in called_with


# ---------------------------------------------------------------------------
# 3. Cache invalidation on save_global_config() and TTL behavior
# ---------------------------------------------------------------------------


def test_save_global_config_immediately_invalidates_media_roots_cache(tmp_path):
    root_a = (tmp_path / "root_a").resolve()
    root_b = (tmp_path / "root_b").resolve()
    root_a.mkdir()
    root_b.mkdir()

    storage.save_global_config(
        {
            "strict_media_roots": True,
            "arr_path_mappings": [{"remote": "/a", "local": str(root_a)}],
        }
    )

    roots1 = media_roots.runtime_roots()
    assert roots1 is not None
    assert root_a in roots1
    assert root_b not in roots1

    # Mutating returned list must not corrupt cache
    roots1.append(root_b)
    assert root_b not in media_roots.runtime_roots()

    # Save new global config replacing root_a with root_b -> immediate effect
    storage.save_global_config(
        {
            "strict_media_roots": True,
            "arr_path_mappings": [{"remote": "/b", "local": str(root_b)}],
        }
    )

    roots2 = media_roots.runtime_roots()
    assert roots2 is not None
    assert root_b in roots2
    assert root_a not in roots2

    mapped2 = media_roots.mapped_roots()
    assert mapped2 is not None
    assert root_b in mapped2
    assert root_a not in mapped2


def test_media_roots_cache_expires_after_ttl(tmp_path, monkeypatch):
    root_a = (tmp_path / "ttl_root").resolve()
    root_a.mkdir()
    gc = {
        "strict_media_roots": True,
        "arr_path_mappings": [{"remote": "/a", "local": str(root_a)}],
    }

    now = [1000.0]
    monkeypatch.setattr(media_roots.time, "monotonic", lambda: now[0])
    media_roots.clear_media_roots_cache()

    # First call populates cache
    with _SyscallCounter() as c1:
        r1 = media_roots.runtime_roots(gc)
    assert root_a in r1
    assert c1.total > 0

    # Within TTL -> cache hit, 0 syscalls
    now[0] = 1004.0
    with _SyscallCounter() as c2:
        r2 = media_roots.runtime_roots(gc)
    assert r2 == r1
    assert c2.total == 0

    # Past 5s TTL -> cache miss, re-resolves
    now[0] = 1006.0
    with _SyscallCounter() as c3:
        r3 = media_roots.runtime_roots(gc)
    assert r3 == r1
    assert c3.total > 0


def test_offline_mapped_folder_stays_allowed_and_strict_off_does_zero_syscalls(tmp_path):
    offline_root = tmp_path / "offline_nas_share"  # intentionally not created
    gc_strict = {
        "strict_media_roots": True,
        "arr_path_mappings": [{"remote": "/nas", "local": str(offline_root)}],
    }
    media_roots.clear_media_roots_cache()
    roots = media_roots.get_configured_media_roots(gc_strict)
    assert Path(os.path.realpath(str(offline_root))) in roots

    # strict_media_roots=False -> zero syscalls
    gc_off = {"strict_media_roots": False, "arr_path_mappings": [{"remote": "/nas", "local": str(offline_root)}]}
    with _SyscallCounter() as c_off:
        assert media_roots.runtime_roots(gc_off) is None
        assert media_roots.mapped_roots(gc_off) is None
        ok, p, reason = media_roots.validate_runtime_path_in_roots(str(offline_root / "ep.mkv"), None)
        assert ok and p == Path(str(offline_root / "ep.mkv")) and reason == ""
    assert c_off.total == 0


# ---------------------------------------------------------------------------
# 4. Syscall-counting regression tests
# ---------------------------------------------------------------------------


def test_syscall_regression_cached_roots_and_linear_path_validation(tmp_path):
    roots = []
    for name in ("tv", "movies", "anime", "docs", "exports"):
        d = (tmp_path / name).resolve()
        d.mkdir()
        roots.append(d)

    gc = {
        "strict_media_roots": True,
        "arr_path_mappings": [{"remote": f"/{d.name}", "local": str(d)} for d in roots],
    }
    media_roots.clear_media_roots_cache()

    # Build a deep nested path (depth >= 10)
    deep_dir = roots[0] / "a" / "b" / "c" / "d" / "e" / "f" / "g" / "h"
    deep_dir.mkdir(parents=True)
    deep_file = deep_dir / "episode.mkv"
    deep_file.write_bytes(b"video")

    # Warm cache once
    allowed = media_roots.runtime_roots(gc)
    assert allowed is not None

    # 1. Repeated runtime_roots() and mapped_roots() calls must hit cache with 0 syscalls
    with _SyscallCounter() as c_cache:
        for _ in range(50):
            assert media_roots.runtime_roots(gc) == allowed
    assert c_cache.total == 0, f"Expected 0 syscalls on cached runtime_roots(), got {c_cache.total}"

    mapped = media_roots.mapped_roots(gc)
    assert mapped is not None
    with _SyscallCounter() as c_mapped:
        for _ in range(50):
            assert media_roots.mapped_roots(gc) == mapped
    assert c_mapped.total == 0, f"Expected 0 syscalls on cached mapped_roots(), got {c_mapped.total}"

    # 2. validate_runtime_path_in_roots() must be O(depth) single-pass + 1 stat, NOT quadratic
    depth = len(deep_file.parts)
    with _SyscallCounter() as c_val:
        ok, resolved, reason = media_roots.validate_runtime_path_in_roots(
            deep_file, allowed, must_exist=True, expect_dir=False
        )
    assert ok and resolved == deep_file and reason == ""
    # Single-pass realpath does <= depth lstats + 1 os.stat; quadratic walk would do ~depth*(depth+1)/2
    assert c_val.stat_count == 1, f"Expected 1 os.stat(), got {c_val.stat_count}"
    assert c_val.total <= depth + 2, f"Expected O(depth) <= {depth + 2} syscalls, got {c_val.total}"


def test_syscall_regression_disk_sync_skips_non_symlink_scandir_children(tmp_path):
    media_root = (tmp_path / "media").resolve()
    media_root.mkdir()
    proj_dir = media_root / "BigShow"
    proj_dir.mkdir()
    for s in range(1, 11):
        sdir = proj_dir / f"Season {s:02d}"
        sdir.mkdir()
        for sub in range(5):
            (sdir / f"Sub_{sub}").mkdir()

    gc = {
        "strict_media_roots": True,
        "arr_path_mappings": [{"remote": "/tv", "local": str(media_root)}],
    }
    media_roots.clear_media_roots_cache()
    # Warm root cache
    _ = paths.get_allowed_project_roots(global_config=gc)

    svc = DiskSyncService()
    with _SyscallCounter() as c_sync:
        dirs = svc._get_project_directories("BigShow", {"path": str(proj_dir)}, episodes=[], global_config=gc)

    # 1 project root + 10 seasons + 50 nested = 61 directories
    assert len(dirs) == 61
    # Without skipping non-symlink scandir children, 60 subdirs * depth would be ~500+ syscalls.
    # With the optimization, only the project root is resolved (~depth + 3 syscalls).
    assert c_sync.total < 40, f"Expected <40 syscalls for 61 regular dirs, got {c_sync.total}"


def test_a_mapped_folder_on_an_offline_share_stays_an_allowed_root(tmp_path, monkeypatch):
    """Its exports must fail as unreachable (and be retried), not be refused as outside the mapped folders."""
    import errno
    import os

    share = tmp_path / "nas"
    share.mkdir()
    real_stat = os.stat

    def offline(path, *args, **kwargs):
        if str(path) == str(share):
            raise OSError(errno.ENOTCONN, "Transport endpoint is not connected")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", offline)
    media_roots.clear_media_roots_cache()
    config = {"arr_path_mappings": [{"remote": "/tv", "local": str(share)}]}
    assert share.resolve() in media_roots.get_configured_media_roots(global_config=config)
    ok, reason = media_roots.validate_mapping_root_path(str(share), require_existing_dir=True)
    assert not ok and reason == "is not an existing directory"


def test_windows_junctions_are_checked_like_links(monkeypatch):
    """A junction is no symlink to os.DirEntry, but leads elsewhere all the same."""
    from types import SimpleNamespace
    from services import disk_sync_service

    def folder(attributes):
        return SimpleNamespace(is_symlink=lambda: False,
                               stat=lambda follow_symlinks: SimpleNamespace(st_file_attributes=attributes))

    monkeypatch.setattr(disk_sync_service, "os", SimpleNamespace(name="nt"))
    assert not disk_sync_service._may_be_link(folder(0x10))   # a plain directory
    assert disk_sync_service._may_be_link(folder(0x410))      # a directory that is a reparse point


@pytest.mark.windows_only
def test_a_real_junction_out_of_the_media_folder_is_not_followed(tmp_path):
    import _winapi

    media_root = (tmp_path / "media").resolve()
    outside = (tmp_path / "outside").resolve()
    show_dir = media_root / "ShowA"
    (show_dir / "Season 01").mkdir(parents=True)
    outside.mkdir()
    _winapi.CreateJunction(str(outside), str(show_dir / "Season 02"))
    config = {"strict_media_roots": True, "arr_path_mappings": [{"remote": "/tv", "local": str(media_root)}]}
    media_roots.clear_media_roots_cache()
    dirs = DiskSyncService()._get_project_directories("ShowA", {"path": str(show_dir)}, episodes=[], global_config=config)
    resolved = {d.resolve() for d in dirs}
    assert show_dir / "Season 01" in resolved
    assert outside not in resolved
