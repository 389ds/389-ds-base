# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#
"""Use a dedicated standalone because restoring a log-free backup removes its transaction logs."""

import glob
import os

import pytest
from lib389 import DSEldif
from lib389._constants import DN_CONFIG_LDBM_BDB
from lib389.tasks import DBCompactTask
from lib389.utils import get_default_db_lib
from test389.topologies import topology_st as topo


pytestmark = [
    pytest.mark.tier1,
    pytest.mark.skipif(get_default_db_lib() != "bdb", reason="Transaction logging is a BDB setting"),
]


def test_manual_compaction_after_log_free_restore(topo):
    """Manual compaction remains available after restoring a log-free BDB backup.

    :id: 2c6210b0-377b-49aa-b283-8caa3c3aa710
    :setup: Standalone BDB instance
    :steps:
        1. Disable transaction logging and take an online backup.
        2. Restore the backup online.
        3. Run full manual compaction without restarting the instance.
    :expectedresults:
        1. The backup succeeds and contains no transaction log files.
        2. The restore succeeds.
        3. Compaction succeeds.
    """
    inst = topo.standalone
    inst.stop()
    DSEldif(inst).replace(DN_CONFIG_LDBM_BDB, 'nsslapd-db-transaction-logging', 'off')
    inst.start()

    backup = inst.backup_online()
    archive = backup.get_attr_val_utf8('nsArchiveDir')
    backup.wait()
    assert backup.get_exit_code() == 0
    assert not glob.glob(os.path.join(archive, 'log.*'))

    restore = inst.restore_online(archive)
    restore.wait()
    assert restore.get_exit_code() == 0

    compact = DBCompactTask(inst)
    compact.create()
    compact.wait()
    assert compact.get_exit_code() == 0
