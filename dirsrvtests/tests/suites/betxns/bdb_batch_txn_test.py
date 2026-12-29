# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#
import logging
import os
import threading
import time

import pytest
from lib389.backend import Backends
from lib389.config import BDB_LDBMConfig
from lib389.idm.domain import Domain
from lib389.idm.user import UserAccounts
from lib389.paths import Paths
from lib389.plugins import EntryUUIDPlugin
from lib389.utils import ds_is_older, get_default_db_lib
from test389.topologies import topology_st as topo

default_paths = Paths()

pytestmark = [pytest.mark.tier1,
              pytest.mark.skipif(get_default_db_lib() == "mdb",
                                 reason="Transaction batching is BDB-specific"),
              pytest.mark.skipif(not default_paths.rust_enabled or ds_is_older('1.4.2.0'),
                                 reason="Entryuuid is not available in older versions")]
DEBUGGING = os.getenv("DEBUGGING", default=False)
logging.getLogger(__name__).setLevel(logging.DEBUG if DEBUGGING else logging.INFO)
log = logging.getLogger(__name__)

THREADS = 4       # worker threads, each with its own backend to write to
TASKS = 2         # background tasks, each with its own backend
ENTRIES = 40      # without entryUUID for each task: enough for the fixup to span several flushes
TIMEOUT = 600     # seconds, for slow hosts and sanitizer builds


def test_more_commits_than_worker_threads(topo, request):
    """Batched commits of background tasks and of all worker threads can wait together

    The fixup tasks follow test_entryuuid_fixup_task() in entryuuid/basic_test.py.

    :id: c7f57d7f-5328-44bc-8839-c2c5d0f60983
    :setup: Standalone instance with BDB
    :steps:
        1. Create one backend for each worker thread and two more
        2. Add entries without entryUUID to the two extra backends
        3. Set a small nsslapd-threadnumber, enable transaction batching, and add
           entries to all the other backends until an entryUUID fixup task on each
           of the two has ended
        4. Restart the server and count the entries
    :expectedresults:
        1. Success
        2. Success
        3. Success
        4. The server stopped cleanly, and every entry and entryUUID is there
    """
    inst = topo.standalone
    threadnumber = inst.config.get_attr_val_utf8('nsslapd-threadnumber')
    bdb = BDB_LDBMConfig(inst)
    batch = bdb.get_attr_val_utf8('nsslapd-db-transaction-batch-val')
    plugin = EntryUUIDPlugin(inst)
    enabled = plugin.get_attr_val_utf8('nsslapd-pluginEnabled')
    backends = []

    def delete_backends():
        """Delete every backend the test created; one failure does not stop the rest"""
        failures = []
        for backend in backends:
            try:
                backend.delete()
            except Exception as error:
                failures.append(repr(error))
        assert failures == []

    # One finalizer each: a failed one does not stop the others (they run in reverse)
    request.addfinalizer(inst.restart)
    request.addfinalizer(delete_backends)
    request.addfinalizer(lambda: bdb.replace('nsslapd-db-transaction-batch-val', batch))
    request.addfinalizer(lambda: inst.config.replace('nsslapd-threadnumber', threadnumber))
    request.addfinalizer(lambda: plugin.replace('nsslapd-pluginEnabled', enabled))
    request.addfinalizer(inst.restart)  # runs first, also after a crash
    users = []
    for number in range(THREADS + TASKS):
        suffix = f'dc=batch{number}'
        backends.append(Backends(inst).create(properties={'cn': f'batch{number}', 'nsslapd-suffix': suffix}))
        Domain(inst, suffix).create(properties={'dc': f'batch{number}'})
        users.append(UserAccounts(inst, suffix, rdn=None))

    plugin.disable()
    inst.restart()
    for accounts in users[THREADS:]:
        for uid in range(ENTRIES):
            accounts.create_test_user(uid=uid)
    plugin.enable()
    inst.config.replace('nsslapd-threadnumber', str(THREADS))
    # More than can ever wait at once: every commit waits for the flush thread
    bdb.replace('nsslapd-db-transaction-batch-val', '100')
    inst.restart()

    stop = threading.Event()
    added = [0] * THREADS
    errors = []

    def add_users(number):
        """Add test users on one connection until the stop event is set"""
        try:
            conn = inst.clone()
            conn.open()
            accounts = UserAccounts(conn, f'dc=batch{number}', rdn=None)
            while not stop.is_set():
                accounts.create_test_user(uid=added[number])
                added[number] += 1
            conn.close()
        except Exception as error:
            errors.append(repr(error))

    threads = [threading.Thread(target=add_users, args=(number,), daemon=True) for number in range(THREADS)]
    deadline = time.monotonic() + TIMEOUT
    started = []
    try:
        for thread in threads:
            thread.start()
            started.append(thread)
        while min(added) == 0:
            assert errors == []
            assert time.monotonic() < deadline, 'the clients add no entries'
            time.sleep(0.1)
        tasks = [plugin.fixup(f'dc=batch{number}') for number in range(THREADS, THREADS + TASKS)]
        for task in tasks:
            task.wait(timeout=TIMEOUT)
            assert task.is_complete() and task.get_exit_code() == 0
    finally:
        stop.set()
        join_deadline = time.monotonic() + TIMEOUT
        for thread in started:
            thread.join(max(0, join_deadline - time.monotonic()))
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    log.info('Entries added during the tasks: %s', added)

    inst.restart()
    assert not inst.detectDisorderlyShutdown()
    for accounts, expected in zip(users, added + [ENTRIES] * TASKS):
        assert len(accounts.filter('(&(uid=test_user_*)(entryUUID=*))')) == expected


if __name__ == '__main__':
    # Run isolated
    # -s for DEBUG mode
    CURRENT_FILE = os.path.realpath(__file__)
    pytest.main(["-s", CURRENT_FILE])
