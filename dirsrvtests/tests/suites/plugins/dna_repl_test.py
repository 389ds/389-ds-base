# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2025 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#
import pytest
import logging
import time
import threading
import ldap
from lib389.tasks import *
from lib389.utils import *
from test389.topologies import topology_m4 as topo_m4
from test389.topologies import topology_m3 as topo_m3
from test389.topologies import topology_m2 as topo_m2
from lib389.idm.user import UserAccount, UserAccounts
from lib389.idm.organizationalunit import OrganizationalUnits
from lib389.replica import ReplicationManager
from lib389.plugins import DNAPlugin, DNAPluginConfigs, DNAPluginSharedConfigs
from lib389._constants import DEFAULT_SUFFIX, DN_DM, PASSWORD

pytestmark = pytest.mark.tier1

DEBUGGING = os.getenv("DEBUGGING", default=False)
if DEBUGGING:
    logging.getLogger(__name__).setLevel(logging.DEBUG)
else:
    logging.getLogger(__name__).setLevel(logging.INFO)
log = logging.getLogger(__name__)


@pytest.fixture(scope="function")
def dna_setup(topo_m4, request):
    """Setup DNA plugin across all four suppliers with shared configuration"""
    suppliers = [
        topo_m4.ms["supplier1"],
        topo_m4.ms["supplier2"],
        topo_m4.ms["supplier3"],
        topo_m4.ms["supplier4"]
    ]

    range_configs = [
        {'next': '1000', 'max': '1099', 'threshold': '10', 'remaining': '100'},
        {'next': '2000', 'max': '2099', 'threshold': '10', 'remaining': '100'},
        {'next': '3000', 'max': '3099', 'threshold': '10', 'remaining': '100'},
        {'next': '4000', 'max': '4099', 'threshold': '10', 'remaining': '100'},
    ]

    created_objects = {'dna_configs': [], 'shared_configs': []}
    repl = ReplicationManager(DEFAULT_SUFFIX)

    m1 = suppliers[0]
    ous = OrganizationalUnits(m1, DEFAULT_SUFFIX)
    try:
        ou_ranges = ous.get('dna_ranges')
        shared_configs = DNAPluginSharedConfigs(m1, ou_ranges.dn)
        for cfg in shared_configs.list():
            cfg.delete()
    except ldap.NO_SUCH_OBJECT:
        ou_ranges = ous.create(properties={'ou': 'dna_ranges'})

    # Wait for OU to replicate
    time.sleep(1)
    for supplier in suppliers[1:]:
        repl.wait_for_replication(m1, supplier)

    shared_configs = DNAPluginSharedConfigs(m1, ou_ranges.dn)
    for idx, supplier in enumerate(suppliers):
        supplier_num = idx + 1
        cfg = range_configs[idx]

        shared_cfg = shared_configs.create(properties={
            'dnaHostname': supplier.host,
            'dnaPortNum': str(supplier.port),
            'dnaRemainingValues': cfg['remaining'],
            'dnaRemoteBindMethod': 'SIMPLE',
            'dnaRemoteConnProtocol': 'LDAP'
        })
        created_objects['shared_configs'].append(shared_cfg)

    time.sleep(2)
    for supplier in suppliers[1:]:
        repl.wait_for_replication(m1, supplier)

    for idx, supplier in enumerate(suppliers):
        supplier_num = idx + 1
        cfg = range_configs[idx]

        dna_plugin = DNAPlugin(supplier)
        local_ous = OrganizationalUnits(supplier, DEFAULT_SUFFIX)
        local_ou_ranges = local_ous.get('dna_ranges')

        configs = DNAPluginConfigs(supplier, dna_plugin.dn)
        try:
            existing = configs.get('uidNumber config')
            existing.delete()
        except ldap.NO_SUCH_OBJECT:
            pass

        dna_config = configs.create(properties={
            'cn': 'uidNumber config',
            'dnaType': 'uidNumber',
            'dnaNextValue': cfg['next'],
            'dnaMaxValue': cfg['max'],
            'dnaMagicRegen': '-1',
            'dnaFilter': '(objectclass=posixAccount)',
            'dnaScope': DEFAULT_SUFFIX,
            'dnaThreshold': cfg['threshold'],
            'dnaSharedCfgDN': local_ou_ranges.dn,
            'dnaRemoteBindDN': DN_DM,
            'dnaRemoteBindCred': PASSWORD
        })
        created_objects['dna_configs'].append((supplier, dna_config))

        dna_plugin.enable()

    for supplier in suppliers:
        supplier.restart()

    time.sleep(3)
    for supplier in suppliers[1:]:
        repl.wait_for_replication(m1, supplier)

    def fin():
        for supplier, config in created_objects['dna_configs']:
            try:
                config.delete()
            except ldap.NO_SUCH_OBJECT:
                pass

        for supplier in suppliers:
            try:
                dna_plugin = DNAPlugin(supplier)
                dna_plugin.disable()
            except:
                pass

        for shared_cfg in created_objects['shared_configs']:
            try:
                shared_cfg.delete()
            except ldap.NO_SUCH_OBJECT:
                pass

        for supplier in suppliers:
            try:
                supplier.restart()
            except:
                pass

    request.addfinalizer(fin)

    return {
        'suppliers': suppliers,
        'range_configs': range_configs,
        'created_objects': created_objects
    }


def test_dna_multi_supplier_basic_allocation(topo_m4, dna_setup, request):
    """Test basic DNA allocation works across multiple suppliers

    :id: 34aad84c-e506-4c9e-8610-4aebf6c29b2e
    :setup: Four suppliers with DNA plugin configured and shared config
    :steps:
        1. Create a user on supplier1 with uidNumber=-1 (magic regen)
        2. Verify uidNumber was assigned from supplier1's range
        3. Create a user on supplier2 with uidNumber=-1
        4. Verify uidNumber was assigned from supplier2's range
        5. Wait for replication and verify both users exist on all suppliers
    :expectedresults:
        1. User created successfully
        2. uidNumber should be in range 1000-1099
        3. User created successfully
        4. uidNumber should be in range 2000-2099
        5. Both users replicated to all suppliers with correct uidNumbers
    """
    suppliers = dna_setup['suppliers']
    m1, m2 = suppliers[0], suppliers[1]
    repl = ReplicationManager(DEFAULT_SUFFIX)
    created_users = []

    def fin():
        for user in created_users:
            try:
                user.delete()
            except ldap.NO_SUCH_OBJECT:
                pass

    request.addfinalizer(fin)

    user1_dn = f'uid=dna_test_user1,{DEFAULT_SUFFIX}'
    user1 = UserAccount(m1, user1_dn)
    user1.create(properties={
        'uid': 'dna_test_user1',
        'cn': 'DNA Test User 1',
        'sn': 'User1',
        'uidNumber': '-1',
        'gidNumber': '1000',
        'homeDirectory': '/home/dna_test_user1'
    })
    created_users.append(user1)

    uid_num1 = int(user1.get_attr_val_utf8('uidNumber'))
    log.info(f"Supplier1 assigned uidNumber: {uid_num1}")
    assert 1000 <= uid_num1 <= 1099, f"uidNumber {uid_num1} not in supplier1's range 1000-1099"

    user2_dn = f'uid=dna_test_user2,{DEFAULT_SUFFIX}'
    user2 = UserAccount(m2, user2_dn)
    user2.create(properties={
        'uid': 'dna_test_user2',
        'cn': 'DNA Test User 2',
        'sn': 'User2',
        'uidNumber': '-1',
        'gidNumber': '1000',
        'homeDirectory': '/home/dna_test_user2'
    })
    created_users.append(user2)

    uid_num2 = int(user2.get_attr_val_utf8('uidNumber'))
    log.info(f"Supplier2 assigned uidNumber: {uid_num2}")
    assert 2000 <= uid_num2 <= 2099, f"uidNumber {uid_num2} not in supplier2's range 2000-2099"

    for supplier in suppliers:
        repl.wait_for_replication(m1, supplier)
        repl.wait_for_replication(m2, supplier)

    for idx, supplier in enumerate(suppliers):
        u1 = UserAccount(supplier, user1_dn)
        u2 = UserAccount(supplier, user2_dn)
        assert u1.exists(), f"User1 not found on supplier{idx+1}"
        assert u2.exists(), f"User2 not found on supplier{idx+1}"
        assert int(u1.get_attr_val_utf8('uidNumber')) == uid_num1
        assert int(u2.get_attr_val_utf8('uidNumber')) == uid_num2


def test_dna_multi_supplier_unique_values(topo_m4, dna_setup, request):
    """Test that DNA generates unique values across all suppliers

    :id: 7e6e08a9-ad0c-4955-9a23-e66c3c86e434
    :setup: Four suppliers with DNA plugin configured and shared config
    :steps:
        1. Create multiple users on each supplier concurrently
        2. Collect all assigned uidNumbers
        3. Verify all uidNumbers are unique (no duplicates)
        4. Verify each uidNumber falls within the correct supplier's range
    :expectedresults:
        1. All users created successfully
        2. All uidNumbers collected
        3. No duplicate uidNumbers across all suppliers
        4. Each uidNumber is in the expected range for its supplier
    """
    suppliers = dna_setup['suppliers']
    users_per_supplier = 10
    all_users = []
    errors = []

    def fin():
        for user, _, _ in all_users:
            try:
                user.delete()
            except ldap.NO_SUCH_OBJECT:
                pass

    request.addfinalizer(fin)

    def create_users_on_supplier(supplier, supplier_num):
        local_users = []
        for i in range(users_per_supplier):
            user_dn = f'uid=dna_concurrent_{supplier_num}_{i},{DEFAULT_SUFFIX}'
            try:
                user = UserAccount(supplier, user_dn)
                user.create(properties={
                    'uid': f'dna_concurrent_{supplier_num}_{i}',
                    'cn': f'DNA Concurrent User {supplier_num}-{i}',
                    'sn': f'User{supplier_num}{i}',
                    'uidNumber': '-1',
                    'gidNumber': '1000',
                    'homeDirectory': f'/home/dna_concurrent_{supplier_num}_{i}'
                })
                uid_num = int(user.get_attr_val_utf8('uidNumber'))
                local_users.append((user, uid_num, supplier_num))
            except Exception as e:
                errors.append(f"Supplier{supplier_num} error: {e}")
        return local_users

    threads = []
    results = [None] * 4

    def thread_target(supplier, supplier_num, result_idx):
        results[result_idx] = create_users_on_supplier(supplier, supplier_num)

    for idx, supplier in enumerate(suppliers):
        t = threading.Thread(target=thread_target, args=(supplier, idx + 1, idx))
        threads.append(t)
        t.start()

    for t in threads:
        t.join(timeout=60)

    for result in results:
        if result:
            all_users.extend(result)

    all_uid_numbers = [uid for (_, uid, _) in all_users]
    uid_set = set(all_uid_numbers)
    assert len(uid_set) == len(all_uid_numbers), (
        f"Duplicate uidNumbers! Total: {len(all_uid_numbers)}, Unique: {len(uid_set)}"
    )

    for user, uid_num, supplier_num in all_users:
        expected_start = supplier_num * 1000
        expected_end = expected_start + 99
        assert expected_start <= uid_num <= expected_end, (
            f"uidNumber {uid_num} from supplier{supplier_num} not in range {expected_start}-{expected_end}"
        )


def test_dna_shared_config_replication(topo_m4, dna_setup, request):
    """Test that DNA shared config entries replicate correctly

    :id: c767bc0e-f2c9-480a-812d-09b2aa3d3b66
    :setup: Four suppliers with DNA plugin configured and shared config
    :steps:
        1. Verify shared config entries exist on all suppliers
        2. Create user to consume DNA value (updating shared config)
        3. Wait for replication
        4. Verify the change replicated to all suppliers
    :expectedresults:
        1. All shared config entries found on all suppliers
        2. User created, DNA value allocated
        3. Replication completed
        4. Change visible on all suppliers
    """
    suppliers = dna_setup['suppliers']
    m1 = suppliers[0]
    repl = ReplicationManager(DEFAULT_SUFFIX)
    m1_shared_cfg = dna_setup['created_objects']['shared_configs'][0]

    for idx, supplier in enumerate(suppliers):
        ous = OrganizationalUnits(supplier, DEFAULT_SUFFIX)
        ou_ranges = ous.get('dna_ranges')

        shared_configs = DNAPluginSharedConfigs(supplier, ou_ranges.dn)
        entries = shared_configs.list()

        log.info(f"Supplier{idx+1} has {len(entries)} shared config entries")
        assert len(entries) == 4, (
            f"Supplier{idx+1} should have 4 shared config entries, found {len(entries)}. "
            f"Entries: {[e.dn for e in entries]}"
        )

    ous = OrganizationalUnits(m1, DEFAULT_SUFFIX)
    ou_ranges = ous.get('dna_ranges')

    # Create a user to trigger DNA allocation
    created_users = []
    def fin():
        for user in created_users:
            try:
                user.delete()
            except ldap.NO_SUCH_OBJECT:
                pass
    request.addfinalizer(fin)

    user_dn = f'uid=dna_shared_test,{DEFAULT_SUFFIX}'
    user = UserAccount(m1, user_dn)
    user.create(properties={
        'uid': 'dna_shared_test',
        'cn': 'DNA Shared Test',
        'sn': 'Test',
        'uidNumber': '-1',
        'gidNumber': '1000',
        'homeDirectory': '/home/dna_shared_test'
    })
    created_users.append(user)

    log.info("Created user to trigger DNA allocation and shared config update")

    # Expected remaining value is 99 (100 - 1)
    expected_remaining = '99'

    time.sleep(1)
    for supplier in suppliers[1:]:
        repl.wait_for_replication(m1, supplier)

    for idx, supplier in enumerate(suppliers):
        # dna_update_config_event fires 30s post-restart and
        # deletes+recreates shared config entries causing brief gaps
        replicated_entry = None
        for _ in range(35):
            try:
                replicated_entry = DNAPluginSharedConfigs(supplier, ou_ranges.dn).get(dn=m1_shared_cfg.dn)
                break
            except ldap.NO_SUCH_OBJECT:
                time.sleep(1)
        assert replicated_entry, f"Supplier{idx+1}: shared config not found after 35s"
        remaining = replicated_entry.get_attr_val_utf8('dnaRemainingValues')
        assert remaining == expected_remaining, (
            f"Supplier{idx+1} has dnaRemainingValues={remaining}, expected {expected_remaining}"
        )


def test_dna_allocation_after_restart(topo_m4, dna_setup, request):
    """Test that DNA continues working correctly after supplier restart

    :id: 8812c6ae-5f3c-4ac4-9aed-cf522d5896fb
    :setup: Four suppliers with DNA plugin configured and shared config
    :steps:
        1. Create a user on supplier1 and record uidNumber
        2. Restart supplier1
        3. Create another user on supplier1
        4. Verify the uidNumbers are sequential and unique
    :expectedresults:
        1. First user created with valid uidNumber
        2. Supplier1 restarts successfully
        3. Second user created with valid uidNumber
        4. uidNumbers are sequential
    """
    suppliers = dna_setup['suppliers']
    m1 = suppliers[0]
    created_users = []

    def fin():
        for user in created_users:
            try:
                user.delete()
            except ldap.NO_SUCH_OBJECT:
                pass

    request.addfinalizer(fin)

    user1_dn = f'uid=dna_restart_user1,{DEFAULT_SUFFIX}'
    user1 = UserAccount(m1, user1_dn)
    user1.create(properties={
        'uid': 'dna_restart_user1',
        'cn': 'DNA Restart User 1',
        'sn': 'User1',
        'uidNumber': '-1',
        'gidNumber': '1000',
        'homeDirectory': '/home/dna_restart_user1'
    })
    created_users.append(user1)
    uid_num1 = int(user1.get_attr_val_utf8('uidNumber'))
    log.info(f"First user uidNumber: {uid_num1}")

    m1.restart()
    time.sleep(2)

    user2_dn = f'uid=dna_restart_user2,{DEFAULT_SUFFIX}'
    user2 = UserAccount(m1, user2_dn)
    user2.create(properties={
        'uid': 'dna_restart_user2',
        'cn': 'DNA Restart User 2',
        'sn': 'User2',
        'uidNumber': '-1',
        'gidNumber': '1000',
        'homeDirectory': '/home/dna_restart_user2'
    })
    created_users.append(user2)
    uid_num2 = int(user2.get_attr_val_utf8('uidNumber'))
    log.info(f"Second user uidNumber: {uid_num2}")

    assert uid_num1 != uid_num2, "uidNumbers should be different"
    assert uid_num2 == uid_num1 + 1, f"uidNumbers should be sequential: {uid_num1} -> {uid_num2}"


@pytest.fixture(scope="function")
def dna_small_range_setup(topo_m4, request):
    """Setup DNA with very small range to test exhaustion and range transfer"""

    suppliers = [
        topo_m4.ms["supplier1"],
        topo_m4.ms["supplier2"],
        topo_m4.ms["supplier3"],
        topo_m4.ms["supplier4"]
    ]

    range_configs = [
        {'next': '1000', 'max': '1004', 'threshold': '2', 'remaining': '5'},
        {'next': '2000', 'max': '2099', 'threshold': '10', 'remaining': '100'},
        {'next': '3000', 'max': '3099', 'threshold': '10', 'remaining': '100'},
        {'next': '4000', 'max': '4099', 'threshold': '10', 'remaining': '100'},
    ]

    created_objects = {'dna_configs': [], 'shared_configs': []}
    repl = ReplicationManager(DEFAULT_SUFFIX)

    m1 = suppliers[0]
    ous = OrganizationalUnits(m1, DEFAULT_SUFFIX)
    try:
        ou_ranges = ous.get('dna_exhaust_ranges')
        shared_configs = DNAPluginSharedConfigs(m1, ou_ranges.dn)
        for cfg in shared_configs.list():
            cfg.delete()
    except ldap.NO_SUCH_OBJECT:
        ou_ranges = ous.create(properties={'ou': 'dna_exhaust_ranges'})

    time.sleep(1)
    for supplier in suppliers[1:]:
        repl.wait_for_replication(m1, supplier)

    shared_configs = DNAPluginSharedConfigs(m1, ou_ranges.dn)
    for idx, supplier in enumerate(suppliers):
        cfg = range_configs[idx]
        shared_cfg = shared_configs.create(properties={
            'dnaHostname': supplier.host,
            'dnaPortNum': str(supplier.port),
            'dnaRemainingValues': cfg['remaining'],
            'dnaRemoteBindMethod': 'SIMPLE',
            'dnaRemoteConnProtocol': 'LDAP'
        })
        created_objects['shared_configs'].append(shared_cfg)

    time.sleep(2)
    for supplier in suppliers[1:]:
        repl.wait_for_replication(m1, supplier)

    for idx, supplier in enumerate(suppliers):
        cfg = range_configs[idx]
        dna_plugin = DNAPlugin(supplier)
        local_ous = OrganizationalUnits(supplier, DEFAULT_SUFFIX)
        local_ou_ranges = local_ous.get('dna_exhaust_ranges')

        configs = DNAPluginConfigs(supplier, dna_plugin.dn)
        try:
            existing = configs.get('uidNumber exhaust config')
            existing.delete()
        except ldap.NO_SUCH_OBJECT:
            pass

        dna_config = configs.create(properties={
            'cn': 'uidNumber exhaust config',
            'dnaType': 'uidNumber',
            'dnaNextValue': cfg['next'],
            'dnaMaxValue': cfg['max'],
            'dnaMagicRegen': '-1',
            'dnaFilter': '(objectclass=posixAccount)',
            'dnaScope': DEFAULT_SUFFIX,
            'dnaThreshold': cfg['threshold'],
            'dnaSharedCfgDN': local_ou_ranges.dn,
            'dnaRemoteBindDN': DN_DM,
            'dnaRemoteBindCred': PASSWORD
        })
        created_objects['dna_configs'].append((supplier, dna_config))
        dna_plugin.enable()

    for supplier in suppliers:
        supplier.restart()

    time.sleep(3)

    def fin():
        for supplier, config in created_objects['dna_configs']:
            try:
                config.delete()
            except ldap.NO_SUCH_OBJECT:
                pass
        for supplier in suppliers:
            try:
                DNAPlugin(supplier).disable()
            except:
                pass
        for shared_cfg in created_objects['shared_configs']:
            try:
                shared_cfg.delete()
            except ldap.NO_SUCH_OBJECT:
                pass
        for supplier in suppliers:
            try:
                supplier.restart()
            except:
                pass

    request.addfinalizer(fin)

    return {
        'suppliers': suppliers,
        'range_configs': range_configs,
        'created_objects': created_objects
    }


def test_dna_range_exhaustion(topo_m4, dna_small_range_setup, request):
    """Test DNA range exhaustion triggers range request from peer.

    :id: fb85e3f0-e632-4ec2-bffa-bdbe1daf6fd1
    :setup: Four suppliers, supplier1 has only 5 values (1000-1004), others have 100 each
    :steps:
        1. Create 5 users on supplier1 to exhaust initial range
        2. Verify the 5 users got uidNumbers from supplier1's initial range (1000-1004)
        3. Create more users on supplier1 (should trigger range request or fail)
        4. Verify all allocated uidNumbers are unique
    :expectedresults:
        1. 5 users created successfully
        2. uidNumbers are in range 1000-1004
        3. Additional users get values from extended range or peer transfer
        4. No duplicate uidNumbers
    """
    suppliers = dna_small_range_setup['suppliers']
    m1 = suppliers[0]
    initial_range_users = []
    additional_users = []

    def fin():
        for user, _ in initial_range_users + additional_users:
            try:
                user.delete()
            except ldap.NO_SUCH_OBJECT:
                pass

    request.addfinalizer(fin)

    log.info("Supplier1 has range 1000-1004 (5 values), threshold=2")

    for i in range(5):
        user_dn = f'uid=dna_exhaust_{i},{DEFAULT_SUFFIX}'
        user = UserAccount(m1, user_dn)
        try:
            user.create(properties={
                'uid': f'dna_exhaust_{i}',
                'cn': f'DNA Exhaust {i}',
                'sn': f'User{i}',
                'uidNumber': '-1',
                'gidNumber': '1000',
                'homeDirectory': f'/home/dna_exhaust_{i}'
            })
            uid_num = int(user.get_attr_val_utf8('uidNumber'))
            initial_range_users.append((user, uid_num))
            log.info(f"User {i}: uidNumber={uid_num}")
        except ldap.OPERATIONS_ERROR as e:
            log.warning(f"User {i} creation failed: {e}")
            break

    initial_uids = [uid for (_, uid) in initial_range_users]
    log.info(f"Initial range uidNumbers: {sorted(initial_uids)}")

    for uid in initial_uids:
        assert 1000 <= uid <= 1004, f"uidNumber {uid} not in initial range 1000-1004"

    assert len(initial_range_users) == 5, f"Expected 5 users from initial range, got {len(initial_range_users)}"

    # Give DNA time to detect low remaining values
    time.sleep(2)

    for i in range(5, 10):
        user_dn = f'uid=dna_exhaust_{i},{DEFAULT_SUFFIX}'
        user = UserAccount(m1, user_dn)
        try:
            user.create(properties={
                'uid': f'dna_exhaust_{i}',
                'cn': f'DNA Exhaust {i}',
                'sn': f'User{i}',
                'uidNumber': '-1',
                'gidNumber': '1000',
                'homeDirectory': f'/home/dna_exhaust_{i}'
            })
            uid_num = int(user.get_attr_val_utf8('uidNumber'))
            additional_users.append((user, uid_num))
            log.info(f"User {i}: uidNumber={uid_num}")
        except ldap.OPERATIONS_ERROR as e:
            log.info(f"User {i} creation failed (expected if no range transfer): {e}")
            break

    all_uids = initial_uids + [uid for (_, uid) in additional_users]
    uid_set = set(all_uids)
    assert len(uid_set) == len(all_uids), f"Duplicate uidNumbers detected! {all_uids}"

    log.info(f"Total users created: {len(all_uids)}")
    if additional_users:
        additional_uids = [uid for (_, uid) in additional_users]
        log.info(f"Additional uidNumbers (beyond initial 5): {additional_uids}")
        for uid in additional_uids:
            if 2000 <= uid <= 2099:
                log.info(f"  {uid} - from supplier2's range")
            elif 3000 <= uid <= 3099:
                log.info(f"  {uid} - from supplier3's range")
            elif 4000 <= uid <= 4099:
                log.info(f"  {uid} - from supplier4's range")
            else:
                log.info(f"  {uid} - from extended/next range")


BIND_METHOD = 'SASL/GSSAPI'
CONN_PROTOCOL = 'LDAP'


def _wait_for_shared_config_count(supplier, ou_ranges_dn, expected):
    """Wait until the expected number of DNA shared config entries exist."""
    attempts = 0
    ents = None

    while attempts < 10:
        entries = DNAPluginSharedConfigs(supplier, ou_ranges_dn).list()
        if len(entries) == expected:
            return entries
        attempts += 1
        time.sleep(5)
    
    assert len(entries) == expected, (
        f"{supplier}: expected {expected} shared config entries, found {len(entries)}"
    )


def _get_shared_cfg_by_port(supplier, ou_ranges_dn, port):
    for entry in DNAPluginSharedConfigs(supplier, ou_ranges_dn).list():
        if entry.get_attr_val_utf8('dnaPortNum') == str(port):
            return entry
    return None


def _wait_for_local_shared_config(supplier, ou_ranges_dn):
    """Wait for this supplier's delayed DNA publication before synchronizing."""
    for _ in range(10):
        entry = _get_shared_cfg_by_port(supplier, ou_ranges_dn, supplier.port)
        if entry is not None:
            return entry
        time.sleep(5)

    pytest.fail(f"{supplier}: DNA did not create its local shared config entry "
                f"for port {supplier.port} under {ou_ranges_dn}")


def _wait_for_published_shared_configs(supplier, ou_ranges_dn, donors, timeout=180):
    """Wait until the supplier sees the shared config entries published by the
    donors and the last donor advertises more dnaRemainingValues than the
    first one, so a range transfer is negotiated with the last donor.

    :param donors: donors ordered from the lowest to the highest expected dnaRemainingValues
    :type donors: list of lib389.DirSrv
    """
    published_ports = set()
    for _ in range(timeout // 5):
        entries = DNAPluginSharedConfigs(supplier, ou_ranges_dn).list()
        entries_by_port = {entry.get_attr_val_utf8('dnaPortNum'): entry for entry in entries}
        published_ports = set(entries_by_port)
        if all(str(donor.port) in entries_by_port for donor in donors):
            lowest = entries_by_port[str(donors[0].port)]
            highest = entries_by_port[str(donors[-1].port)]
            lowest_remaining = int(lowest.get_attr_val_utf8('dnaRemainingValues'))
            highest_remaining = int(highest.get_attr_val_utf8('dnaRemainingValues'))
            assert highest_remaining > lowest_remaining, (
                f"{supplier}: {donors[-1].serverid} advertises {highest_remaining} "
                f"dnaRemainingValues which is not higher than {lowest_remaining} "
                f"advertised by {donors[0].serverid}"
            )
            return entries

        time.sleep(5)

    pytest.fail(f"{supplier}: the donor shared config entries were not published under "
                f"{ou_ranges_dn}; found ports {sorted(published_ports)}")


def _assert_shared_cfg_remote_bind(entry, bind_method=BIND_METHOD, conn_protocol=CONN_PROTOCOL):
    assert entry.get_attr_val_utf8('dnaRemoteBindMethod') == bind_method, (
        f"dnaRemoteBindMethod={entry.get_attr_val_utf8('dnaRemoteBindMethod')!r}, "
        f"expected {bind_method!r}"
    )
    assert entry.get_attr_val_utf8('dnaRemoteConnProtocol') == conn_protocol, (
        f"dnaRemoteConnProtocol={entry.get_attr_val_utf8('dnaRemoteConnProtocol')!r}, "
        f"expected {conn_protocol!r}"
    )


@pytest.fixture(scope="function")
def dna_exhausted_range_bind_setup(topo_m2, request):
    """Setup DNA on two suppliers; supplier2 has an exhausted range.

    Shared config entries are created by the plugin (not pre-seeded), then
    synchronized in both directions before the attribute-preservation checks.
    """

    m1 = topo_m2.ms["supplier1"]
    m2 = topo_m2.ms["supplier2"]
    suppliers = [m1, m2]
    
    repl = ReplicationManager(DEFAULT_SUFFIX)
    created_objects = {'dna_configs': []}

    ous = OrganizationalUnits(m1, DEFAULT_SUFFIX)
    try:
        ou_ranges = ous.get('dna_bind_ranges')
        shared_configs = DNAPluginSharedConfigs(m1, ou_ranges.dn)
        for cfg in shared_configs.list():
            cfg.delete()
    except ldap.NO_SUCH_OBJECT:
        ou_ranges = ous.create(properties={'ou': 'dna_bind_ranges'})

    repl.wait_for_replication(m1, m2)

    range_configs = [
        {'cn': 'uidNumber bind config s1', 'next': '1000', 'max': '1100'},
        {'cn': 'uidNumber bind config s2', 'next': '2000', 'max': '1999'},
    ]

    for idx, supplier in enumerate(suppliers):
        cfg = range_configs[idx]
        dna_plugin = DNAPlugin(supplier)
        local_ous = OrganizationalUnits(supplier, DEFAULT_SUFFIX)
        local_ou_ranges = local_ous.get('dna_bind_ranges')

        configs = DNAPluginConfigs(supplier, dna_plugin.dn)
        try:
            existing = configs.get(cfg['cn'])
            existing.delete()
        except ldap.NO_SUCH_OBJECT:
            pass

        dna_config = configs.create(properties={
            'cn': cfg['cn'],
            'dnaType': 'uidNumber',
            'dnaNextValue': cfg['next'],
            'dnaMaxValue': cfg['max'],
            'dnaMagicRegen': '-1',
            'dnaFilter': '(objectclass=posixAccount)',
            'dnaScope': DEFAULT_SUFFIX,
            'dnaSharedCfgDN': local_ou_ranges.dn,
            'dnaRemoteBindDN': DN_DM,
            'dnaRemoteBindCred': PASSWORD,
        })
        created_objects['dna_configs'].append((supplier, dna_config))
        dna_plugin.enable()
        supplier.restart()

    def fin():
        for supplier, config in created_objects['dna_configs']:
            try:
                config.delete()
            except ldap.NO_SUCH_OBJECT:
                pass
            DNAPlugin(supplier).disable()
            supplier.restart()
          
    request.addfinalizer(fin)

    for supplier in suppliers:
        _wait_for_local_shared_config(supplier, ou_ranges.dn)

    # DNA can notify replication before committing its outer transaction.
    # Synchronize after local publication: these marker writes commit after
    # DNA's updates and wake replication with the shared entries visible.
    repl.wait_for_replication(m1, m2)
    repl.wait_for_replication(m2, m1)

    return {
        'suppliers': suppliers,
        'ou_ranges': ou_ranges,
    }


def test_dna_shared_config_bind_attrs_after_restart(topo_m2, dna_exhausted_range_bind_setup):
    """Shared config remote bind settings survive restart with exhausted range

    Regression for ticket 48362: when a DNA config defines an exhausted range,
    the server was omitted from dna_global_servers. On restart the plugin
    deletes and recreates the local shared config entry without preserving
    dnaRemoteBindMethod and dnaRemoteConnProtocol.

    :id: cec4f68d-f68f-40d1-bc21-afec70e1688d
    :setup: Two suppliers with DNA plugin; supplier1 has a valid range,
            supplier2 has an exhausted range (dnaMaxValue < dnaNextValue)
    :steps:
        1. Wait for DNA plugin to create shared config entries on both suppliers
        2. Set dnaRemoteBindMethod and dnaRemoteConnProtocol on both entries
        3. Verify attributes are present before restart
        4. Restart both suppliers and wait for DNA shared config update event
        5. Verify attributes are still present on both suppliers after restart
    :expectedresults:
        1. Two shared config entries exist on each supplier
        2. Attributes updated successfully
        3. dnaRemoteBindMethod=SASL/GSSAPI and dnaRemoteConnProtocol=LDAP
        4. Suppliers restart successfully
        5. Attributes preserved on both suppliers including the exhausted-range server
    """
    suppliers = dna_exhausted_range_bind_setup['suppliers']
    ou_ranges_dn = dna_exhausted_range_bind_setup['ou_ranges'].dn

    for supplier in suppliers:
        _wait_for_shared_config_count(supplier, ou_ranges_dn, expected=2)

    for supplier in suppliers:
        shared_cfg = _get_shared_cfg_by_port(supplier, ou_ranges_dn, supplier.port)
        assert shared_cfg is not None, (
            f"Shared config entry for port {supplier.port} not found on {supplier}"
        )
        shared_cfg.replace_many(
            ('dnaRemoteBindMethod', BIND_METHOD),
            ('dnaRemoteConnProtocol', CONN_PROTOCOL),
        )

    for supplier in suppliers:
        shared_cfg = _get_shared_cfg_by_port(supplier, ou_ranges_dn, supplier.port)
        _assert_shared_cfg_remote_bind(shared_cfg)
        supplier.restart()


    # to allow DNA plugin to recreate the local host entry
    time.sleep(40)

    for supplier in suppliers:
        shared_cfg = _get_shared_cfg_by_port(supplier, ou_ranges_dn, supplier.port)
        assert shared_cfg is not None, (
            f"Shared config entry for port {supplier.port} not found after restart on {supplier}"
        )
        _assert_shared_cfg_remote_bind(shared_cfg)


@pytest.fixture(scope="function")
def dna_range_transfer_setup(topo_m3, request):
    """Setup DNA on three suppliers; supplier1 and supplier2 have small
    ranges while supplier3 has the largest number of free values, so a
    range transfer from supplier1 should be negotiated with supplier3
    """

    suppliers = [
        topo_m3.ms["supplier1"],
        topo_m3.ms["supplier2"],
        topo_m3.ms["supplier3"]
    ]

    range_configs = [
        {'next': '100', 'max': '110', 'remaining': '11'},
        {'next': '200', 'max': '210', 'remaining': '11'},
        {'next': '300', 'max': '3300', 'remaining': '3000'},
    ]

    created_objects = {'dna_configs': [], 'shared_configs': []}
    repl = ReplicationManager(DEFAULT_SUFFIX)

    m1 = suppliers[0]
    ous = OrganizationalUnits(m1, DEFAULT_SUFFIX)
    if not ous.exists('dna_transfer_ranges'):
        ous.create(properties={'ou': 'dna_transfer_ranges'})
    ou_ranges = ous.get('dna_transfer_ranges')

    if not ous.exists('people'):
        ous.create(properties={'ou': 'people'})

    time.sleep(1)
    for supplier in suppliers[1:]:
        repl.wait_for_replication(m1, supplier)

    for idx, supplier in enumerate(suppliers):
        cfg = range_configs[idx]

        dna_plugin = DNAPlugin(supplier)
        local_ous = OrganizationalUnits(supplier, DEFAULT_SUFFIX)
        local_ou_ranges = local_ous.get('dna_transfer_ranges')

        configs = DNAPluginConfigs(supplier, dna_plugin.dn)

        if configs.exists('description transfer config'):
            configs.get('description transfer config').delete()

        dna_config = configs.create(properties={
            'cn': 'description transfer config',
            'dnaType': 'description',
            'dnaNextValue': cfg['next'],
            'dnaMaxValue': cfg['max'],
            'dnaMagicRegen': '-1',
            'dnaFilter': '(objectclass=posixAccount)',
            'dnaScope': f'ou=people,{DEFAULT_SUFFIX}',
            'dnaSharedCfgDN': local_ou_ranges.dn,
            'dnaRemoteBindDN': DN_DM,
            'dnaRemoteBindCred': PASSWORD
        })
        created_objects['dna_configs'].append((supplier, dna_config))

        dna_plugin.enable()

    for supplier in suppliers:
        supplier.restart()

    time.sleep(3)
    for supplier in suppliers[1:]:
        repl.wait_for_replication(m1, supplier)

    def fin():
        for supplier, config in created_objects['dna_configs']:
            if config.exists():
                config.delete()

        for supplier in suppliers:
            DNAPlugin(supplier).disable()

        for supplier in suppliers:
            supplier.restart()

    request.addfinalizer(fin)

    return {
        'suppliers': suppliers,
        'range_configs': range_configs,
        'ou_ranges_dn': ou_ranges.dn,
    }


def test_dna_range_transfer_selects_peer_with_most_values(topo_m3, dna_range_transfer_setup, request):
    """Test that DNA range transfer is negotiated with the peer that has
    the most free values when a supplier exhausts its range

    :id: 3d097a10-b4d3-475e-be42-41586a76c997
    :setup: Three suppliers with the DNA plugin configured; supplier1 and
            supplier2 have small ranges (11 values each) while supplier3
            has the largest number of free values (3000)
    :steps:
        1. Wait until supplier1 sees the donor entries published by supplier2
           and supplier3, with supplier3 advertising more remaining values
        2. Create 10 users on supplier1 that exhaust most of its range
        3. Verify the assigned description values are in supplier1's range
        4. Wait for the range transfer to be negotiated
        5. Create 10 more users on supplier1
        6. Verify each new description value is in supplier1's range or supplier3's range
        7. Verify all assigned values are unique
    :expectedresults:
        1. Both donor entries are visible on supplier1 and supplier3 advertises
           more dnaRemainingValues than supplier2
        2. Success
        3. The values are in the range 100-110
        4. Success
        5. Success
        6. Each value is in the range 100-110 or 300-3300 - supplier3 has
           the most free values so the transfer must be negotiated with it
           and not with supplier2
        7. No duplicate values
    """

    suppliers = dna_range_transfer_setup['suppliers']
    m1 = suppliers[0]
    created_users = []

    def fin():
        for user in created_users:
            if user.exists():
                user.delete()

    request.addfinalizer(fin)

    users = UserAccounts(m1, DEFAULT_SUFFIX, rdn='ou=people')

    log.info("Waiting for the donor shared config entries to be published to supplier1")
    _wait_for_published_shared_configs(m1, dna_range_transfer_setup['ou_ranges_dn'], suppliers[1:])

    log.info('Creating 11 users on supplier1 to exhaust its range')
    initial_values = []
    for i in range(11):
        user = users.create(properties={
            'uid': f'dna_transfer_{i}',
            'cn': f'DNA Transfer User {i}',
            'sn': f'User{i}',
            'uidNumber': '1',
            'gidNumber': '1',
            'homeDirectory': f'/home/dna_transfer_{i}',
            'description': '-1'
        })
        created_users.append(user)
        initial_values.append(int(user.get_attr_val_utf8('description')))

    log.info(f'Initial description values: {sorted(initial_values)}')
    for value in initial_values:
        assert 100 <= value <= 110, f'description value {value} not in supplier1 range 100-110'

    log.info('Waiting for the range transfer to be negotiated')
    time.sleep(10)

    log.info('Creating 11 more users on supplier1 after the range was exhausted')
    transferred_values = []
    for i in range(11, 22):
        user = users.create(properties={
            'uid': f'dna_transfer_{i}',
            'cn': f'DNA Transfer User {i}',
            'sn': f'User{i}',
            'uidNumber': '1',
            'gidNumber': '1',
            'homeDirectory': f'/home/dna_transfer_{i}',
            'description': '-1'
        })
        created_users.append(user)
        transferred_values.append(int(user.get_attr_val_utf8('description')))

    log.info(f'Transferred description values: {sorted(transferred_values)}')
    for value in transferred_values:
        assert (300 <= value <= 3300), (
            f'description value {value} is neither from supplier1 range 100-110 '
            f'nor from supplier3 range 300-3300'
        )
    assert any(value > 110 for value in transferred_values), (
        f'No description value was transferred from supplier3 range: {transferred_values}'
    )

    all_values = initial_values + transferred_values
    assert len(set(all_values)) == len(all_values), f'Duplicate description values: {all_values}'


if __name__ == '__main__':
    CURRENT_FILE = os.path.realpath(__file__)
    pytest.main(["-s", CURRENT_FILE])
