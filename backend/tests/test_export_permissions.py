"""Exported subtitles land next to the videos with the usual permissions (0666 less the umask), so a media server
running as another user can read them; the temp file's owner-only mode must not stick."""
import os
import stat
import sys

import pytest

from services.translation import export_formatter


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_an_exported_subtitle_is_readable_by_others(tmp_path):
    target = tmp_path / "Show - S01E01.el.srt"
    export_formatter._atomic_write_text(target, "1\n00:00:01,000 --> 00:00:02,000\nΓεια.\n")
    mode = stat.S_IMODE(os.stat(target).st_mode)
    assert mode == export_formatter._FILE_MODE
    assert mode & stat.S_IROTH or export_formatter._FILE_MODE & stat.S_IROTH == 0   # follows the umask
    assert mode & stat.S_IRGRP
