# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#
import fcntl
import logging
import os
import subprocess
import time

import ldap
import pytest

from lib389._constants import DEFAULT_SUFFIX
from lib389.idm.user import UserAccounts
from lib389.utils import get_default_db_lib
from test389.topologies import topology_st as topo

pytestmark = [pytest.mark.tier1,
              pytest.mark.skipif(get_default_db_lib() == "mdb",
                                 reason="Read-side lock conflicts occur only on BDB")]

log = logging.getLogger(__name__)
DEBUGGING = os.getenv("DEBUGGING", default=False)

# Number of entries the search must return when the index works
NUM_USERS = 20
SEARCH_BASE = f'ou=people,{DEFAULT_SUFFIX}'

# Start ns-slapd with the BDB transaction stressor. The stressor holds
# write locks on the selected index. Each read of that index then
# conflicts with the stressor and uses its retry budget.
STRESSOR_ENV = {
    'TXN_TESTING': '1',
    'TXN_TEST_USE_TXN': '1',
    'TXN_TEST_USE_RMW': '1',
    'TXN_TEST_HOLD_MSEC': '5000',
    'TXN_TEST_LOOP_MSEC': '1000',
}


@pytest.fixture(scope="function")
def instance_lock(topo, request):
    """Serialize tests that change the systemd unit for the instance."""
    inst = topo.standalone

    if not inst.with_systemd() or not os.path.isdir('/run/systemd/system'):
        pytest.skip("systemd is required to restart ns-slapd with the stressor")

    lock_path = '/tmp/dirsrv-%s-transient-index.lock' % inst.serverid
    lock_file = open(lock_path, 'a')
    fcntl.flock(lock_file, fcntl.LOCK_EX)

    def fin():
        if DEBUGGING:
            log.info("DEBUGGING: keep the instance lock")
            return
        try:
            fcntl.flock(lock_file, fcntl.LOCK_UN)
        finally:
            lock_file.close()

    request.addfinalizer(fin)
    return lock_file


@pytest.fixture(scope="function")
def stress_users(topo, instance_lock, request):
    """Create entries so a working objectClass index returns results."""
    users = UserAccounts(topo.standalone, DEFAULT_SUFFIX)
    created = []
    for i in range(NUM_USERS):
        created.append(users.create_test_user(uid=15000 + i))

    def fin():
        if DEBUGGING:
            log.info("DEBUGGING: keep the test users for inspection")
            return
        for user in created:
            user.delete()

    request.addfinalizer(fin)
    return created


@pytest.fixture(scope="function")
def lock_stressor(topo, stress_users, request):
    """Restart the instance with the BDB lock stressor on the selected index."""
    inst = topo.standalone
    stressor_index = getattr(request, "param", "objectclass")

    dropin_dir = '/etc/systemd/system/dirsrv@%s.service.d' % inst.serverid
    dropin_path = os.path.join(dropin_dir, 'transient-index.conf')

    def fin():
        if DEBUGGING:
            log.info("DEBUGGING: keep the systemd drop-in and the lock stressor")
            return
        try:
            if os.path.exists(dropin_path):
                os.remove(dropin_path)
                try:
                    os.rmdir(dropin_dir)
                except OSError:
                    pass
                subprocess.check_call(['systemctl', 'daemon-reload'])
        finally:
            inst.restart()

    request.addfinalizer(fin)

    env = dict(STRESSOR_ENV)
    env['TXN_TEST_INDEXES'] = stressor_index
    os.makedirs(dropin_dir, exist_ok=True)
    with open(dropin_path, 'w') as f:
        f.write('[Service]\n')
        for key, value in env.items():
            f.write('Environment=%s=%s\n' % (key, value))
    subprocess.check_call(['systemctl', 'daemon-reload'])
    inst.restart()
    return inst


@pytest.fixture(scope="function")
def ldap_connection(lock_stressor, request):
    """Open a connection to the instance with the lock stressor."""
    conn = lock_stressor.clone()
    conn.open()

    def fin():
        conn.close()

    request.addfinalizer(fin)
    return conn


@pytest.mark.parametrize("lock_stressor,scope", [
    ("objectclass", ldap.SCOPE_SUBTREE),
    ("objectclass", ldap.SCOPE_ONELEVEL),
    ("ancestorid", ldap.SCOPE_SUBTREE),
    ("parentid", ldap.SCOPE_ONELEVEL),
], indirect=["lock_stressor"])
def test_search_reports_transient_index_failure(ldap_connection, stress_users,
                                                lock_stressor, scope):
    """A search must not turn an exhausted index retry into an empty success

    :id: 2ecc4970-eb55-4009-9c40-68a71a6bcb20
    :setup: Standalone BDB instance, selected index held by the BDB
            transaction stressor
    :steps:
        1. Issue a search with objectClass and uid=* at the selected scope
           while the selected index reads conflict
        2. Repeat until the index read exhausts its retry budget
    :expectedresults:
        1. A successful search returns all created users
        2. An exhausted read is reported as LDAP_BUSY, never as a successful
           empty result
    """
    expected_dns = {user.dn.lower() for user in stress_users}
    got_busy = False
    for _ in range(30):
        try:
            entries = ldap_connection.search_s(
                SEARCH_BASE,
                scope,
                '(&(objectClass=person)(uid=*))',
                attrlist=['1.1'])
        except ldap.BUSY:
            got_busy = True
            break
        returned_dns = {entry.dn.lower() for entry in entries if entry.dn}
        assert expected_dns.issubset(returned_dns), (
            "search did not return all created users and did not report "
            "LDAP_BUSY after the index retry budget was exhausted")
        time.sleep(0.5)

    assert got_busy, ("the index lock stressor did not exhaust the "
                      "retry budget")
