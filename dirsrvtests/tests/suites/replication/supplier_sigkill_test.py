# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#
import ldap
import logging
import os
import random
import signal
import threading
import time
import pytest
from lib389 import pid_exists
from lib389._constants import DEFAULT_SUFFIX
from lib389.idm.directorymanager import DirectoryManager
from lib389.idm.organizationalunit import OrganizationalUnits
from lib389.idm.user import UserAccount, UserAccounts
from lib389.replica import ReplicationManager
from test389.topologies import topology_m2 as topo_m2

pytestmark = pytest.mark.tier1

DEBUGGING = os.getenv("DEBUGGING", default=False)
logging.getLogger(__name__).setLevel(logging.DEBUG if DEBUGGING else logging.INFO)
log = logging.getLogger(__name__)

LOAD_OU = 'killload'
LOAD_BASE = f'ou={LOAD_OU},{DEFAULT_SUFFIX}'
THREADS_PER_SUPPLIER = 2
# Pause between two operations of a load thread: keeps the load "average"
# (a few tens of ops/s per thread) rather than saturating the servers.
OP_DELAY = 0.02
WARMUP_TIME = 10
DOWN_TIME = 5
AFTER_RESTART_TIME = 15

# Errors raised when the server goes away while an operation is in flight.
# The outcome of such an operation is unknown.
CONN_ERRORS = (ldap.SERVER_DOWN, ldap.CONNECT_ERROR, ldap.TIMEOUT, ldap.UNAVAILABLE)


class WriteLoad(threading.Thread):
    """Mixed add/modify/delete load against one supplier.

    Every operation targets entries owned by this thread (unique uid prefix),
    so the expected final state can be computed from the acknowledged ops.
    Operations interrupted by a connection loss are recorded as uncertain.
    """

    def __init__(self, inst, prefix, stop_event):
        super().__init__(name=f'load-{prefix}')
        self.daemon = True
        self.inst = inst
        self.prefix = prefix
        self.stop_event = stop_event
        self.present = {}       # uid -> last acknowledged description
        self.deleted = set()    # uids whose delete was acknowledged
        self.uncertain = set()  # uids touched by an op with unknown outcome
        self.errors = []        # unexpected LDAP errors
        self.nb_ops = 0
        self.nb_conn_errors = 0
        self.counter = 0

    def _connect(self):
        try:
            return DirectoryManager(self.inst).bind()
        except CONN_ERRORS:
            return None

    def _one_op(self, conn):
        candidates = [u for u in self.present if u not in self.uncertain]
        roll = random.random()
        if not candidates or roll < 0.5:
            self.counter += 1
            uid = f'{self.prefix}_{self.counter}'
            op = ('add', uid)
            self.uncertain.add(uid)
            UserAccounts(conn, DEFAULT_SUFFIX, rdn=f'ou={LOAD_OU}').create(properties={
                'uid': uid,
                'cn': uid,
                'sn': uid,
                'uidNumber': str(self.counter),
                'gidNumber': str(self.counter),
                'homeDirectory': f'/home/{uid}',
                'description': 'initial',
            })
            self.present[uid] = 'initial'
        elif roll < 0.9:
            uid = random.choice(candidates)
            value = f'mod {time.time()}'
            op = ('mod', uid)
            self.uncertain.add(uid)
            UserAccount(conn, f'uid={uid},{LOAD_BASE}').replace('description', value)
            self.present[uid] = value
        else:
            uid = random.choice(candidates)
            op = ('del', uid)
            self.uncertain.add(uid)
            UserAccount(conn, f'uid={uid},{LOAD_BASE}').delete()
            del self.present[uid]
            self.deleted.add(uid)
        # Operation acknowledged: its outcome is known
        self.uncertain.discard(op[1])
        self.nb_ops += 1

    def run(self):
        conn = None
        while not self.stop_event.is_set():
            if conn is None:
                conn = self._connect()
                if conn is None:
                    time.sleep(0.5)
                    continue
            try:
                self._one_op(conn)
            except CONN_ERRORS:
                # Leave the uid in self.uncertain and reconnect
                self.nb_conn_errors += 1
                conn = None
                continue
            except ldap.LDAPError as e:
                self.errors.append(repr(e))
            time.sleep(OP_DELAY)
        if conn is not None:
            try:
                conn.close()
            except ldap.LDAPError:
                pass


def get_load_entries(inst):
    """Return {uid: description} for every load entry on inst"""
    res = inst.search_s(LOAD_BASE, ldap.SCOPE_ONELEVEL, '(uid=*)', ['uid', 'description'])
    entries = {}
    for entry in res:
        uid = entry.getValue('uid').decode()
        desc = entry.getValue('description')
        entries[uid] = desc.decode() if desc is not None else None
    return entries


def sigkill_instance(inst):
    """SIGKILL ns-slapd and wait until the process is gone"""
    pid = inst.get_pid()
    assert pid, f'Cannot find the pid of {inst.serverid}'
    log.info(f'Sending SIGKILL to {inst.serverid} (pid {pid})')
    os.kill(pid, signal.SIGKILL)
    for _ in range(60):
        if not pid_exists(pid):
            break
        time.sleep(0.5)
    assert not pid_exists(pid), f'{inst.serverid} (pid {pid}) survived SIGKILL'


@pytest.fixture
def load_container(topo_m2):
    """Create the container holding the load entries, remove it afterwards"""
    s1 = topo_m2.ms["supplier1"]
    s2 = topo_m2.ms["supplier2"]
    ou = OrganizationalUnits(s1, DEFAULT_SUFFIX).create(properties={'ou': LOAD_OU})
    ReplicationManager(DEFAULT_SUFFIX).wait_for_replication(s1, s2)

    yield ou

    if not DEBUGGING:
        for user in UserAccounts(s1, DEFAULT_SUFFIX, rdn=f'ou={LOAD_OU}').list():
            user.delete()
        ou.delete()


@pytest.fixture
def write_load(topo_m2, load_container):
    """Prepare the load threads; always stop them and bring every supplier back up"""
    stop_event = threading.Event()
    threads = []
    for tag, inst in (('s1', topo_m2.ms["supplier1"]), ('s2', topo_m2.ms["supplier2"])):
        for i in range(THREADS_PER_SUPPLIER):
            threads.append(WriteLoad(inst, f'{tag}t{i}', stop_event))

    yield stop_event, threads

    stop_event.set()
    for t in threads:
        if t.is_alive():
            t.join(60)
    for inst in topo_m2:
        if not inst.status():
            inst.start()


def test_replication_after_supplier_sigkill(topo_m2, write_load):
    """Check that replication recovers after a supplier is killed under write load

    :id: 2c1cfa9c-01d7-411f-91f5-ae6c985ef1b3
    :setup: Two suppliers replication setup
    :steps:
        1. Create a container for the load entries and check it replicates
        2. Start a mixed add/modify/delete write load on both suppliers
        3. SIGKILL supplier2 while the load is running
        4. Restart supplier2 after a few seconds, keeping the load running
        5. Stop the load
        6. Check replication in both directions
        7. Check that both suppliers hold the same entries and values
        8. Check that every acknowledged operation is reflected on both suppliers
        9. Check that no load thread got an unexpected LDAP error
    :expectedresults:
        1. Success
        2. Load threads run and perform operations
        3. supplier2 process is gone
        4. supplier2 restarts and the load resumes on it
        5. Success
        6. Replication works in both directions
        7. Entry sets and description values are identical
        8. Acknowledged adds/mods are present, acknowledged deletes are absent
        9. No unexpected error
    """
    s1 = topo_m2.ms["supplier1"]
    s2 = topo_m2.ms["supplier2"]
    repl = ReplicationManager(DEFAULT_SUFFIX)
    stop_event, threads = write_load

    log.info('Step 1: load container created and replicated by the load_container fixture')

    log.info('Step 2: start the write load on both suppliers')
    for t in threads:
        t.start()
    time.sleep(WARMUP_TIME)
    assert all(t.nb_ops > 0 for t in threads), 'Some load threads did no operation'

    log.info('Step 3: SIGKILL supplier2')
    sigkill_instance(s2)
    time.sleep(DOWN_TIME)

    log.info('Step 4: restart supplier2')
    s2.start()
    s2_ops_before = sum(t.nb_ops for t in threads if t.inst is s2)
    time.sleep(AFTER_RESTART_TIME)
    s2_ops_after = sum(t.nb_ops for t in threads if t.inst is s2)
    assert s2_ops_after > s2_ops_before, 'Load did not resume on supplier2 after restart'

    log.info('Step 5: stop the load')
    stop_event.set()
    for t in threads:
        t.join(60)
        assert not t.is_alive(), f'{t.name} did not stop'
        log.info(f'{t.name}: {t.nb_ops} ops, {t.nb_conn_errors} connection errors, '
                 f'{len(t.uncertain)} uncertain, {len(t.errors)} errors')

    log.info('Step 6: check replication in both directions')
    repl.wait_for_replication(s1, s2, timeout=120)
    repl.wait_for_replication(s2, s1, timeout=120)

    log.info('Step 7: check that both suppliers converged')
    entries1 = get_load_entries(s1)
    entries2 = get_load_entries(s2)
    only1 = set(entries1) - set(entries2)
    only2 = set(entries2) - set(entries1)
    assert not only1 and not only2, \
        f'Entry sets differ: only on supplier1 {sorted(only1)}, only on supplier2 {sorted(only2)}'
    diff = {uid: (entries1[uid], entries2[uid])
            for uid in entries1 if entries1[uid] != entries2[uid]}
    assert not diff, f'Description values differ between suppliers: {diff}'
    log.info(f'Both suppliers hold the same {len(entries1)} load entries')

    log.info('Step 8: check acknowledged operations')
    for t in threads:
        for uid, desc in t.present.items():
            if uid in t.uncertain:
                continue
            assert uid in entries1, f'Acknowledged add of {uid} ({t.name}) is lost'
            assert entries1[uid] == desc, \
                f'{uid} ({t.name}): expected description {desc!r}, got {entries1[uid]!r}'
        for uid in t.deleted:
            if uid in t.uncertain:
                continue
            assert uid not in entries1, f'Acknowledged delete of {uid} ({t.name}) is lost'

    log.info('Step 9: check for unexpected LDAP errors')
    errors = {t.name: t.errors for t in threads if t.errors}
    assert not errors, f'Unexpected LDAP errors during the load: {errors}'


if __name__ == '__main__':
    # Run isolated
    # -s for DEBUG mode
    CURRENT_FILE = os.path.realpath(__file__)
    pytest.main(["-s", CURRENT_FILE])
