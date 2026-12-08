# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#
import pytest
from lib389._constants import (TaskWarning, TASK_WARNING_MASK,
                               is_skipped_entry_warning)

SKIP = int(TaskWarning.WARN_SKIPPED_IMPORT_ENTRY)


@pytest.mark.parametrize("returncode, expected", [
    # Clean success (no warnings).
    (0, False),
    # Skipped-entry warning on its own.
    (SKIP, True),
    # Skipped-entry warning combined with other task-warning bits. These were
    # previously misreported as failures by an exact "== WARN_SKIPPED" check.
    (SKIP | int(TaskWarning.WARN_UPGARDE_DN_FORMAT_ALL), True),   # 9
    (SKIP | int(TaskWarning.WARN_UPGRADE_DN_FORMAT), True),       # 10
    (SKIP | int(TaskWarning.WARN_UPGRADE_DN_FORMAT_SPACE), True),  # 12
    (TASK_WARNING_MASK, True),                                     # 15, all bits
    # Warning bits that do not include the skipped-entry bit.
    (int(TaskWarning.WARN_UPGARDE_DN_FORMAT_ALL), False),
    (int(TaskWarning.WARN_UPGRADE_DN_FORMAT), False),
    (0x7, False),
    # Real failures must never be read as a skipped-entry warning, even when
    # the exit code happens to have the skipped bit set (e.g. 255 from a -1
    # error return: 255 & 8 == 8, but 255 has bits outside TASK_WARNING_MASK).
    (255, False),
    (SKIP | 0x10, False),
    (0x10, False),
    (-9, False),
])
def test_is_skipped_entry_warning(returncode, expected):
    """is_skipped_entry_warning() detects the skipped-entry warning bit with a
    bitwise test while rejecting real failures.

    :id: 5a2f6e8c-4d3b-4a1e-9f7c-2b6d8e0a1c34
    :setup: No setup required
    :steps:
        1. Call is_skipped_entry_warning() with representative exit codes
    :expectedresults:
        1. Only codes whose bits are entirely within TASK_WARNING_MASK and
           include WARN_SKIPPED_IMPORT_ENTRY return True
    """
    assert is_skipped_entry_warning(returncode) is expected
