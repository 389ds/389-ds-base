# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2020 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#

import logging
import pytest
import os
import threading
import ldap
from lib389 import DirSrv, pid_from_file
from lib389.dseldif import DSEldif
from lib389.tasks import *
from lib389.dbgen import dbgen_users
from test389.topologies import topology_m2, topology_st as topo
from lib389.utils import *
from lib389._constants import DN_CONFIG, DEFAULT_SUFFIX, DEFAULT_BENAME, DN_DM, PW_DM
from lib389._mapped_object import DSLdapObjects
from lib389.agreement import Agreements
from lib389.cli_base import FakeArgs
from lib389.cli_conf.backend import db_config_set
from lib389.idm.user import UserAccounts, TEST_USER_PROPERTIES
from lib389.idm.group import Groups
from lib389.instance.setup import SetupDs
from lib389.config import LDBMConfig, BDB_LDBMConfig, Config
from lib389.cos import CosPointerDefinitions, CosTemplates
from lib389.backend import Backends, DatabaseConfig
from lib389.monitor import MonitorLDBM, Monitor
from lib389.plugins import ReferentialIntegrityPlugin
from lib389.replica import BootstrapReplicationManager, Replicas
from lib389.passwd import password_generate

pytestmark = pytest.mark.tier0

USER_DN = 'uid=test_user,%s' % DEFAULT_SUFFIX
PSTACK_CMD = '/usr/bin/pstack'

logging.getLogger(__name__).setLevel(logging.INFO)
log = logging.getLogger(__name__)

DEBUGGING = os.getenv("DEBUGGING", default=False)

@pytest.fixture(scope="module")
def big_file():
    TEMP_BIG_FILE = ''
    # 1024*1024=1048576
    # B for 1 MiB
    # Big for 3 MiB
    for x in range(1048576):
        TEMP_BIG_FILE += '+'

    return TEMP_BIG_FILE


@pytest.mark.skipif(ds_is_older('1.4.3.16'), reason="This config setting exists in 1.4.3.16 and higher")
def test_nagle_default_value(topo):
    """Test that nsslapd-nagle attribute is off by default

    :id: 00361f5d-d638-4d39-8231-66fa52637203
    :setup: Standalone instance
    :steps:
        1. Create instance
        2. Check the value of nsslapd-nagle
    :expectedresults:
        1. Success
        2. The value of nsslapd-nagle should be off
    """

    log.info('Check the value of nsslapd-nagle attribute is off by default')
    assert topo.standalone.config.get_attr_val_utf8('nsslapd-nagle') == 'off'


# Same effective default and dse/ldap logic as the former ticket 48214 test
_NSSLAPD_MAXBERSIZE_DEFAULT = 2097152
_MAXBERSIZE_DSE = 'nsslapd-maxbersize'


def _dse_maxbersize_int(inst):
    """Read nsslapd-maxbersize from dse.ldif. Return -1 if the attr is not present."""
    dse = DSEldif(inst)
    val = dse.get(DN_CONFIG, _MAXBERSIZE_DSE, single=True, lower=True)
    if val is None:
        return -1
    return int(val)


def _check_max_ber_size(inst, defaultvalue):
    log.info('Check Max Ber Size (nsslapd-maxbersize)')
    dseval = _dse_maxbersize_int(inst)
    isdefault = True
    if dseval < 0:
        log.info('No nsslapd-maxbersize in dse.ldif')
    elif dseval == 0:
        log.info('nsslapd-maxbersize in dse: 0')
    else:
        isdefault = False
        log.info(f'nsslapd-maxbersize in dse: {dseval}')

    try:
        searchedsize = inst.config.get_attr_val_utf8('nsslapd-maxbersize')
        log.info(f'LDAP nsslapd-maxbersize: {searchedsize}')
    except ldap.LDAPError as e:
        log.error(f'Failed to get nsslapd-maxbersize from LDAP: {e}')
        assert False

    if isdefault:
        log.info(f'Assert effective default {searchedsize} vs {defaultvalue}')
        assert int(searchedsize) == defaultvalue


def test_nsslapd_maxbersize_ldapread(topo):
    """LDAP on cn=config exposes the effective nsslapd-maxbersize

    nsslapd-maxbersize in dse/ldap was reported as 0 instead of the in-effect value
    (e.g. 2097152 when not set, or 0/10000 when set).

    :id: 1d8275b2-c2dc-4fa5-ac99-6863144822ec
    :setup: Standalone instance
    :steps:
        1. Out of the box, compare dse.ldif vs LDAP
        2. Set nsslapd-maxbersize: 0, check again
        3. Set nsslapd-maxbersize: 10000, check dse and LDAP
    :expectedresults:
        1. When dse has no nsslapd-maxbersize, LDAP value is 2097152
        2. When dse is 0, effective default still reported as 2097152 on LDAP
        3. When dse is 10000, the non-default code path is exercised (no 2097152 assert)
    """
    inst = topo.standalone
    inst.simple_bind_s(DN_DM, PW_DM)

    orig_value = _dse_maxbersize_int(inst)

    try:
        log.info('Out of the box: nsslapd-maxbersize')
        _check_max_ber_size(inst, _NSSLAPD_MAXBERSIZE_DEFAULT)

        log.info('nsslapd-maxbersize: 0 in LDAP')
        inst.config.replace(_MAXBERSIZE_DSE, '0')
        _check_max_ber_size(inst, _NSSLAPD_MAXBERSIZE_DEFAULT)

        log.info('nsslapd-maxbersize: 10000 in LDAP')
        inst.config.replace(_MAXBERSIZE_DSE, '10000')
        _check_max_ber_size(inst, _NSSLAPD_MAXBERSIZE_DEFAULT)

    # return maxbersize to default value
    finally:
        try:
            inst.config.replace(_MAXBERSIZE_DSE, str(orig_value))
        except Exception as e:
            log.error(f"Failed to return maxbersize to default value: {e}, replacing with 0")
            inst.config.replace(_MAXBERSIZE_DSE, '0')
        inst.restart()


def test_maxbersize_repl(topology_m2, big_file):
    """maxbersize is ignored in the replicated operations.

    :id: ad57de60-7d56-4323-bbca-5556e5cdb126
    :setup: MMR with two suppliers, test user,
            1 MiB big value for any attribute
    :steps:
        1. Set maxbersize attribute to a small value (20KiB) on supplier2
        2. Add the big value to supplier2
        3. Add the big value to supplier1
        4. Check if the big value was successfully replicated to supplier2
    :expectedresults:
        1. maxbersize should be successfully set
        2. Adding the big value to supplier2 failed
        3. Adding the big value to supplier1 succeed
        4. The big value is successfully replicated to supplier2
    """

    users_m1 = UserAccounts(topology_m2.ms["supplier1"], DEFAULT_SUFFIX)
    users_m2 = UserAccounts(topology_m2.ms["supplier2"], DEFAULT_SUFFIX)

    user_m1 = users_m1.create(properties=TEST_USER_PROPERTIES)
    time.sleep(2)
    user_m2 = users_m2.get(dn=user_m1.dn)

    log.info("Set nsslapd-maxbersize: 20K to supplier2")
    topology_m2.ms["supplier2"].config.set('nsslapd-maxbersize', '20480')

    topology_m2.ms["supplier2"].restart()

    log.info('Try to add attribute with a big value to supplier2 - expect to FAIL')
    with pytest.raises(ldap.SERVER_DOWN):
        user_m2.add('jpegphoto', big_file)

    topology_m2.ms["supplier2"].restart()
    topology_m2.ms["supplier1"].restart()

    log.info('Try to add attribute with a big value to supplier1 - expect to PASS')
    user_m1.add('jpegphoto', big_file)

    time.sleep(2)

    log.info('Check if a big value was successfully added to supplier1')

    photo_m1 = user_m1.get_attr_vals('jpegphoto')

    log.info('Check if a big value was successfully replicated to supplier2')
    photo_m2 = user_m2.get_attr_vals('jpegphoto')
    nbtries = 0;
    while photo_m2 != photo_m1 and nbtries < 10:
        nbtries = nbtries + 1
        photo_m2 = user_m2.get_attr_vals('jpegphoto')
    assert photo_m2 == photo_m1

def test_config_listen_backport_size(topology_m2):
    """Check that nsslapd-listen-backlog-size acted as expected

    :id: a4385d58-a6ab-491e-a604-6df0e8ed91cd
    :setup: MMR with two suppliers
    :steps:
        1. Search for nsslapd-listen-backlog-size
        2. Set nsslapd-listen-backlog-size to a positive value
        3. Set nsslapd-listen-backlog-size to a negative value
        4. Set nsslapd-listen-backlog-size to an invalid value
        5. Set nsslapd-listen-backlog-size back to a default value
    :expectedresults:
        1. Search should be successful
        2. nsslapd-listen-backlog-size should be successfully set
        3. nsslapd-listen-backlog-size should be successfully set
        4. Modification with an invalid value should throw an error
        5. nsslapd-listen-backlog-size should be successfully set
    """

    default_val = topology_m2.ms["supplier1"].config.get_attr_val_bytes('nsslapd-listen-backlog-size')

    topology_m2.ms["supplier1"].config.replace('nsslapd-listen-backlog-size', '256')

    topology_m2.ms["supplier1"].config.replace('nsslapd-listen-backlog-size', '-1')

    with pytest.raises(ldap.LDAPError):
        topology_m2.ms["supplier1"].config.replace('nsslapd-listen-backlog-size', 'ZZ')

    topology_m2.ms["supplier1"].config.replace('nsslapd-listen-backlog-size', default_val)


@pytest.mark.skipif(get_default_db_lib() == "mdb", reason="Not supported over mdb")
def test_config_deadlock_policy(topology_m2):
    """Check that nsslapd-db-deadlock-policy acted as expected

    :id: a24e25fd-bc15-47fa-b018-372f6a2ec59c
    :setup: MMR with two suppliers
    :steps:
        1. Search for nsslapd-db-deadlock-policy and check if
           it contains a default value
        2. Set nsslapd-db-deadlock-policy to a positive value
        3. Set nsslapd-db-deadlock-policy to a negative value
        4. Set nsslapd-db-deadlock-policy to an invalid value
        5. Set nsslapd-db-deadlock-policy back to a default value
    :expectedresults:
        1. Search should be a successful and should contain a default value
        2. nsslapd-db-deadlock-policy should be successfully set
        3. nsslapd-db-deadlock-policy should be successfully set
        4. Modification with an invalid value should throw an error
        5. nsslapd-db-deadlock-policy should be successfully set
    """

    default_val = b'9'

    ldbmconfig = LDBMConfig(topology_m2.ms["supplier1"])
    bdbconfig = BDB_LDBMConfig(topology_m2.ms["supplier1"])

    if ds_is_older('1.4.2'):
        deadlock_policy = ldbmconfig.get_attr_val_bytes('nsslapd-db-deadlock-policy')
    else:
        deadlock_policy = bdbconfig.get_attr_val_bytes('nsslapd-db-deadlock-policy')

    assert deadlock_policy == default_val

    # Try a range of valid values
    for val in (b'0', b'5', b'9'):
        ldbmconfig.replace('nsslapd-db-deadlock-policy', val)
        if ds_is_older('1.4.2'):
            deadlock_policy = ldbmconfig.get_attr_val_bytes('nsslapd-db-deadlock-policy')
        else:
            deadlock_policy = bdbconfig.get_attr_val_bytes('nsslapd-db-deadlock-policy')

        assert deadlock_policy == val

    # Try a range of invalid values
    for val in ('-1', '10'):
        with pytest.raises(ldap.LDAPError):
            ldbmconfig.replace('nsslapd-db-deadlock-policy', val)

    # Cleanup - undo what we've done
    ldbmconfig.replace('nsslapd-db-deadlock-policy', deadlock_policy)


def test_defaultnamingcontext(topo):
    """Tests configuration attribute defaultNamingContext in the rootdse

    :id: de9a21d3-00f9-4c6d-bb40-56aa1ba36578
    :setup: Standalone instance
    :steps:
        1. Check the attribute nsslapd-defaultnamingcontext is present in cn=config
        2. Delete nsslapd-defaultnamingcontext attribute
        3. Add new valid Suffix and modify nsslapd-defaultnamingcontext with new suffix
        4. Add new invalid value at runtime to nsslapd-defaultnamingcontext
        5. Modify nsslapd-defaultnamingcontext with blank value
        6. Add new suffix when nsslapd-defaultnamingcontext is empty
        7. Check the value of the nsslapd-defaultnamingcontext automatically have the new suffix
        8. Adding new suffix when nsslapd-defaultnamingcontext is not empty
        9. Check the value of the nsslapd-defaultnamingcontext has not changed
        10. Remove the newly added suffix and check the values of the attribute is not changed
        11. Remove the original suffix which is currently nsslapd-defaultnamingcontext
        12. Check nsslapd-defaultnamingcontext become empty.
    :expectedresults:
        1. This should be successful
        2. It should give 'server unwilling to perform' error
        3. It should be successful
        4. It should give 'no such object' error
        5. It should be successful
        6. Add should be successful
        7. nsslapd-defaultnamingcontext should have new suffix
        8. Add should be successful
        9. defaultnamingcontext should not change
        10. Remove should be successful and defaultnamingcontext should not change
        11. Removal should be successful
        12. nsslapd-defaultnamingcontext should be empty
    """

    backends = Backends(topo.standalone)
    test_suffix1 = 'dc=test1,dc=com'
    test_db1 = 'test1_db'
    test_suffix2 = 'dc=test2,dc=com'
    test_db2 = 'test2_db'
    test_suffix3 = 'dc=test3,dc=com'
    test_db3 = 'test3_db'

    log.info("Check the attribute nsslapd-defaultnamingcontext is present in cn=config")
    assert topo.standalone.config.present('nsslapd-defaultnamingcontext')

    log.info("Delete nsslapd-defaultnamingcontext attribute")
    with pytest.raises(ldap.UNWILLING_TO_PERFORM):
        topo.standalone.config.remove_all('nsslapd-defaultnamingcontext')

    b1 = backends.create(properties={'cn': test_db1,
                                     'nsslapd-suffix': test_suffix1})

    log.info("modify nsslapd-defaultnamingcontext with new suffix")
    topo.standalone.config.replace('nsslapd-defaultnamingcontext', test_suffix1)

    log.info("Add new invalid value at runtime to nsslapd-defaultnamingcontext")
    with pytest.raises(ldap.NO_SUCH_OBJECT):
        topo.standalone.config.replace('nsslapd-defaultnamingcontext', 'some_invalid_value')

    log.info("Modify nsslapd-defaultnamingcontext with blank value")
    topo.standalone.config.replace('nsslapd-defaultnamingcontext', ' ')

    log.info("Add new suffix when nsslapd-defaultnamingcontext is empty")
    b2 = backends.create(properties={'cn': test_db2,
                                     'nsslapd-suffix': test_suffix2})

    log.info("Check the value of the nsslapd-defaultnamingcontext automatically have the new suffix")
    assert topo.standalone.config.get_attr_val_utf8('nsslapd-defaultnamingcontext') == test_suffix2

    log.info("Adding new suffix when nsslapd-defaultnamingcontext is not empty")
    b3 = backends.create(properties={'cn': test_db3,
                                     'nsslapd-suffix': test_suffix3})

    log.info("Check the value of the nsslapd-defaultnamingcontext has not changed")
    assert topo.standalone.config.get_attr_val_utf8('nsslapd-defaultnamingcontext') == test_suffix2

    log.info("Remove the newly added suffix and check the values of the attribute is not changed")
    b3.delete()
    assert topo.standalone.config.get_attr_val_utf8('nsslapd-defaultnamingcontext') == test_suffix2

    log.info("Remove all the suffix at the end")
    b1.delete()
    b2.delete()


def test_allow_add_delete_config_attributes(topo):
    """Tests configuration attributes are allowed to add and delete

    :id: d9a3f264-4111-406b-9900-a70e5403458a
    :setup: Standalone instance
    :steps:
        1. Add a new valid attribute at runtime to cn=config
        2. Check if the new valid attribute is present
        3. Delete nsslapd-listenhost to restore the default value
        4. Restart the server
        5. Check nsslapd-listenhost is present with  default value
        6. Add new invalid attribute at runtime to cn=config
        7. Make sure the invalid attribute is not added
    :expectedresults:
        1. This should be successful
        2. This should be successful
        3. This should be successful
        4. This should be successful
        5. This should be successful
        6. It should give 'server unwilling to perform' error
        7. Invalid attribute should not be added
    """
    default_listenhost = topo.standalone.config.get_attr_val_utf8('nsslapd-listenhost')

    log.info("Add a new valid attribute at runtime to cn=config")
    topo.standalone.config.add('nsslapd-listenhost', 'localhost')
    assert topo.standalone.config.present('nsslapd-listenhost', 'localhost')

    log.info("Delete nsslapd-listenhost to restore the default value")
    topo.standalone.config.remove('nsslapd-listenhost', 'localhost')
    topo.standalone.restart()
    assert topo.standalone.config.present('nsslapd-listenhost', default_listenhost)

    log.info("Add new invalid attribute at runtime to cn=config")
    with pytest.raises(ldap.UNWILLING_TO_PERFORM):
        topo.standalone.config.add('invalid-attribute', 'invalid-value')

    log.info("Make sure the invalid attribute is not added")
    assert not topo.standalone.config.present('invalid-attribute', 'invalid-value')


def test_ignore_virtual_attrs(topo):
    """Test nsslapd-ignore-virtual-attrs configuration attribute

    :id: 9915d71b-2c71-4ac0-91d7-92655d53541b
    :customerscenario: True
    :setup: Standalone instance
    :steps:
         1. Check the attribute nsslapd-ignore-virtual-attrs is present in cn=config
         2. Check the default value of attribute nsslapd-ignore-virtual-attrs should be ON
         3. Set the valid values i.e. on/ON and off/OFF for nsslapd-ignore-virtual-attrs
         4. Set invalid value for attribute nsslapd-ignore-virtual-attrs
         5. Set nsslapd-ignore-virtual-attrs=off
         6. Add cosPointer, cosTemplate and test entry to default suffix, where virtual attribute is postal code
         7. Test if virtual attribute i.e. postal code shown in test entry while nsslapd-ignore-virtual-attrs: off
         8. Set nsslapd-ignore-virtual-attrs=on
         9. Test if virtual attribute i.e. postal code not shown while nsslapd-ignore-virtual-attrs: on
    :expectedresults:
         1. This should be successful
         2. This should be successful
         3. This should be successful
         4. This should fail
         5. This should be successful
         6. This should be successful
         7. Postal code should be present
         8. This should be successful
         9. Postal code should not be present
    """

    log.info("Check the attribute nsslapd-ignore-virtual-attrs is present in cn=config")
    assert topo.standalone.config.present('nsslapd-ignore-virtual-attrs')

    log.info("Check the default value of attribute nsslapd-ignore-virtual-attrs should be ON")
    assert topo.standalone.config.get_attr_val_utf8('nsslapd-ignore-virtual-attrs') == "on"

    log.info("Set the valid values i.e. on/ON and off/OFF for nsslapd-ignore-virtual-attrs")
    for attribute_value in ['on', 'off', 'ON', 'OFF']:
        topo.standalone.config.set('nsslapd-ignore-virtual-attrs', attribute_value)
        assert topo.standalone.config.present('nsslapd-ignore-virtual-attrs', attribute_value)

    log.info("Set invalid value for attribute nsslapd-ignore-virtual-attrs")
    with pytest.raises(ldap.OPERATIONS_ERROR):
        topo.standalone.config.set('nsslapd-ignore-virtual-attrs', 'invalid_value')

    cos_template_properties = {
        'cn': 'cosTemplateExample',
        'postalcode': '117'
    }
    cos_templates = CosTemplates(topo.standalone, DEFAULT_SUFFIX, 'ou=People')
    test_cos_template = cos_templates.create(properties=cos_template_properties)

    log.info("Add cosPointer, cosTemplate and test entry to default suffix, where virtual attribute is postal code")
    cos_pointer_properties = {
        'cn': 'cosPointer',
        'description': 'cosPointer example',
        'cosTemplateDn': 'cn=cosTemplateExample,ou=People,dc=example,dc=com',
        'cosAttribute': 'postalcode',
    }
    cos_pointer_definitions = CosPointerDefinitions(topo.standalone, DEFAULT_SUFFIX, 'ou=People')
    test_cos_pointer_definition = cos_pointer_definitions.create(properties=cos_pointer_properties)

    test_users = UserAccounts(topo.standalone, DEFAULT_SUFFIX)
    test_user = test_users.create(properties=TEST_USER_PROPERTIES)

    log.info("Test if virtual attribute i.e. postal code shown in test entry while nsslapd-ignore-virtual-attrs: off")
    assert test_user.present('postalcode', '117')

    log.info("Set nsslapd-ignore-virtual-attrs=on")
    topo.standalone.config.set('nsslapd-ignore-virtual-attrs', 'on')

    log.info("Test if virtual attribute i.e. postal code not shown while nsslapd-ignore-virtual-attrs: on")
    assert not test_user.present('postalcode', '117')

def test_ignore_virtual_attrs_after_restart(topo):
    """Test nsslapd-ignore-virtual-attrs configuration attribute
       The attribute is ON by default. If it set to OFF, it keeps
       its value on restart

    :id: ac368649-4fda-473c-9ef8-e0c728b162af
    :customerscenario: True
    :setup: Standalone instance
    :steps:
         1. Check the attribute nsslapd-ignore-virtual-attrs is present in cn=config
         2. Check the default value of attribute nsslapd-ignore-virtual-attrs should be ON
         3. Set nsslapd-ignore-virtual-attrs=off
         4. restart the instance
         5. Check the attribute nsslapd-ignore-virtual-attrs is OFF
    :expectedresults:
         1. This should be successful
         2. This should be successful
         3. This should be successful
         4. This should be successful
         5. This should be successful
    """

    log.info("Check the attribute nsslapd-ignore-virtual-attrs is present in cn=config")
    assert topo.standalone.config.present('nsslapd-ignore-virtual-attrs')

    log.info("Check the default value of attribute nsslapd-ignore-virtual-attrs should be ON")
    assert topo.standalone.config.get_attr_val_utf8('nsslapd-ignore-virtual-attrs') == "on"

    log.info("Set nsslapd-ignore-virtual-attrs = off")
    topo.standalone.config.set('nsslapd-ignore-virtual-attrs', 'off')

    topo.standalone.restart()

    log.info("Check the default value of attribute nsslapd-ignore-virtual-attrs should be OFF")
    assert topo.standalone.config.present('nsslapd-ignore-virtual-attrs', 'off')

def test_ndn_cache_enabled(topo):
    """Check the behavior of the Normalized DN cache when enabled/disabled

    :id: 2caa3ec0-cd05-458e-9e21-3b73cf4697ff
    :setup: Standalone instance
    :steps:
         1. Check the attribute nsslapd-ndn-cache-enabled is present in cn=config
         2. Check the attribute nsslapd-ndn-cache-enabled has the default value set as ON
         3. Check the attribute nsslapd-ndn-cache-max-size is present in cn=config
         4. Check the backend monitor output for Normalized DN cache statistics while nsslapd-ndn-cache-enabled is OFF
         5. Set nsslapd-ndn-cache-enabled ON and check the backend monitor output for Normalized DN cache statistics
         6. Set invalid value for nsslapd-ndn-cache-enabled
         7. Set invalid value for nsslapd-ndn-cache-max-size
    :expectedresults:
         1. This should be successful
         2. This should be successful
         3. This should be successful
         4. Backend monitor output should not have NDN cache statistics
         5. Backend monitor output should have NDN cache statistics
         6. This should fail
         7. This should fail
    """
    log.info("Check the attribute nsslapd-ndn-cache-enabled is present in cn=config")
    assert topo.standalone.config.present('nsslapd-ndn-cache-enabled')

    log.info("Check the attribute nsslapd-ndn-cache-enabled has the default value set as ON")
    assert topo.standalone.config.get_attr_val_utf8('nsslapd-ndn-cache-enabled') == 'on'

    log.info("Check the attribute nsslapd-ndn-cache-max-size is present in cn=config")
    assert topo.standalone.config.present('nsslapd-ndn-cache-max-size')

    backends = Backends(topo.standalone)
    backend = backends.get(DEFAULT_BENAME)

    log.info("Ticket#49593 : NDN cache stats should be under the global stats - Implemented in 1.4")
    log.info("Fetch the monitor value according to the ds version")
    if ds_is_older('1.4'):
        monitor = backend.get_monitor()
    else:
        monitor = MonitorLDBM(topo.standalone)

    log.info("Check the backend monitor output for Normalized DN cache statistics, "
             "while nsslapd-ndn-cache-enabled is off")
    topo.standalone.config.set('nsslapd-ndn-cache-enabled', 'off')
    topo.standalone.restart()
    assert not monitor.present('normalizedDnCacheHits')

    log.info("Check the backend monitor output for Normalized DN cache statistics, "
             "while nsslapd-ndn-cache-enabled is on")
    topo.standalone.config.set('nsslapd-ndn-cache-enabled', 'on')
    topo.standalone.restart()
    assert monitor.present('normalizedDnCacheHits')

    log.info("Set invalid value for nsslapd-ndn-cache-enabled")
    with pytest.raises(ldap.OPERATIONS_ERROR):
        topo.standalone.config.set('nsslapd-ndn-cache-enabled', 'invalid_value')

    log.info("Set invalid value for nsslapd-ndn-cache-max-size")
    with pytest.raises(ldap.OPERATIONS_ERROR):
        topo.standalone.config.set('nsslapd-ndn-cache-max-size', 'invalid_value')

def test_ndn_cache_max_size(topo):
    """Test that nsslapd-ndn-cache-max-size correctly sets the cache size

    :id: 1618cf36-5979-4826-9995-be0019d64818
    :setup: Standalone instance
    :steps:
         1. Set cache to 10MB
         2. Verify reported size accounts for entry-based rounding
         3. Populate cache with searches
         4. Verify size doesn't exceed limit
         5. Change to 50MB
         6. Verify new limit is respected
         7. Test minimum value enforcement (1MB)
    :expectedresults:
         1. This should be successful
         2. This should be successful
         3. This should be successful
         4. This should be successful
         5. This should be successful
         6. This should be successful
         7. This should be successful
    """
    inst = topo.standalone
    config = inst.config
    monitor = MonitorLDBM(inst)

    NDN_ENTRY_AVG_SIZE = 168

    log.info("Saving original cache config and enabling cache")
    original_size = config.get_attr_val_utf8('nsslapd-ndn-cache-max-size')
    config.set('nsslapd-ndn-cache-enabled', 'on')

    log.info("Setting cache to 10MB")
    config.set('nsslapd-ndn-cache-max-size', '10485760')
    inst.restart()

    max_size = int(monitor.get_attr_val_utf8('maxNormalizedDnCacheSize'))
    expected = (10485760 // NDN_ENTRY_AVG_SIZE) * NDN_ENTRY_AVG_SIZE
    log.info(f"Cache max size: {max_size} bytes (expected {expected})")
    assert max_size == expected

    log.info("Creating test users and performing searches")
    users = UserAccounts(inst, DEFAULT_SUFFIX)
    test_users = [users.create_test_user(uid=1000 + i) for i in range(20)]
    for user in test_users:
        try:
            user.get_attr_val_utf8('uid')
        except:
            pass

    if monitor.present('currentNormalizedDnCacheSize'):
        current = int(monitor.get_attr_val_utf8('currentNormalizedDnCacheSize'))
        log.info(f"Current cache size: {current} bytes (max: {max_size})")
        assert current <= max_size

    log.info("Setting cache to 50MB")
    config.set('nsslapd-ndn-cache-max-size', '52428800')
    inst.restart()
    max_size = int(monitor.get_attr_val_utf8('maxNormalizedDnCacheSize'))
    expected = (52428800 // NDN_ENTRY_AVG_SIZE) * NDN_ENTRY_AVG_SIZE
    log.info(f"New cache max size: {max_size} bytes (expected {expected})")
    assert max_size == expected

    log.info("Testing minimum value enforcement (setting to 500KB)")
    config.set('nsslapd-ndn-cache-max-size', '500000')
    inst.restart()
    adjusted = int(monitor.get_attr_val_utf8('maxNormalizedDnCacheSize'))
    min_expected = (1048576 // NDN_ENTRY_AVG_SIZE) * NDN_ENTRY_AVG_SIZE
    log.info(f"Adjusted cache size: {adjusted} bytes (min expected: {min_expected})")
    assert adjusted >= min_expected

    log.info("Restoring original cache config")
    config.set('nsslapd-ndn-cache-max-size', original_size)
    inst.restart()
    for user in test_users:
        try:
            user.delete()
        except:
            pass

def test_ndn_cache_size_enforcement(topo, request):
    """Test that nsslapd-ndn-cache-max-size actually enforces the cache size

    :id: 08cdcce2-82e2-4f32-b083-e18bbddd06e2
    :setup: Standalone instance
    :steps:
         1. Set small cache (2MB)
         2. Import many entries
         3. Verify evictions occur
         4. Increase to large cache (200MB)
         5. Verify more entries fit
    :expectedresults:
         1. This should be successful
         2. This should be successful
         3. This should be successful
         4. This should be successful
         5. This should be successful
    """
    inst = topo.standalone
    config = inst.config
    monitor = MonitorLDBM(inst)

    NDN_ENTRY_AVG_SIZE = 168
    TEST_CACHE_SIZE = 2097152  # 2MB

    log.info("Setting up small cache (2MB)")
    original_size = config.get_attr_val_utf8('nsslapd-ndn-cache-max-size')
    config.set('nsslapd-ndn-cache-enabled', 'on')
    config.set('nsslapd-ndn-cache-max-size', str(TEST_CACHE_SIZE))
    inst.restart()

    max_size = int(monitor.get_attr_val_utf8('maxNormalizedDnCacheSize'))
    entry_capacity = max_size // NDN_ENTRY_AVG_SIZE
    expected = (TEST_CACHE_SIZE // NDN_ENTRY_AVG_SIZE) * NDN_ENTRY_AVG_SIZE
    log.info(f"Cache capacity: {entry_capacity} entries ({max_size} bytes)")
    assert max_size == expected

    # Generate and import entries (capacity + 1000)
    num_users = entry_capacity + 1000
    log.info(f"Generating {num_users} test users (cache capacity + 1000)")
    ldif_dir = inst.get_ldif_dir()
    import_ldif = os.path.join(ldif_dir, 'ndn_cache_test.ldif')
    RDN = "ndnTestUser"
    PARENT = f"ou=people,{DEFAULT_SUFFIX}"

    dbgen_users(inst, num_users, import_ldif, DEFAULT_SUFFIX, entry_name=RDN, generic=True, parent=PARENT)

    log.info("Importing LDIF")
    import_task = ImportTask(inst)
    import_task.import_suffix_from_ldif(ldiffile=import_ldif, suffix=DEFAULT_SUFFIX)
    import_task.wait(timeout=400)
    assert import_task.get_exit_code() == 0
    inst.restart()

    log.info("Performing searches to fill cache")
    entries = inst.search_s(PARENT, ldap.SCOPE_SUBTREE, f"(uid={RDN}*)")
    log.info(f"Found {len(entries)} entries, performing individual DN searches")

    for i in range(1, min(num_users, entry_capacity * 2) + 1):
        dn = f"uid={RDN}{str(i).zfill(len(str(num_users)))},{PARENT}"
        try:
            inst.search_s(dn, ldap.SCOPE_BASE, '(objectclass=*)', ['uid'])
        except ldap.NO_SUCH_OBJECT:
            pass

    time.sleep(2)

    current_count = int(monitor.get_attr_val_utf8('currentNormalizedDnCacheCount'))
    current_size = int(monitor.get_attr_val_utf8('currentNormalizedDnCacheSize'))
    evictions = int(monitor.get_attr_val_utf8('normalizedDnCacheEvictions')) if monitor.present('normalizedDnCacheEvictions') else 0

    log.info(f"Small cache stats: {current_count}/{entry_capacity} entries, {evictions} evictions")
    assert current_count <= entry_capacity
    assert current_size <= max_size
    assert current_size == current_count * NDN_ENTRY_AVG_SIZE
    assert evictions > 0, "Cache should have evicted entries"

    small_cache_count = current_count

    log.info("Increasing cache to 200MB")
    LARGE_CACHE_SIZE = TEST_CACHE_SIZE * 100
    config.set('nsslapd-ndn-cache-max-size', str(LARGE_CACHE_SIZE))
    inst.restart()

    large_max_size = int(monitor.get_attr_val_utf8('maxNormalizedDnCacheSize'))
    large_capacity = large_max_size // NDN_ENTRY_AVG_SIZE
    log.info(f"Large cache capacity: {large_capacity} entries")
    assert large_capacity > entry_capacity

    log.info("Searching all entries with large cache")
    for i in range(1, num_users + 1):
        dn = f"uid={RDN}{str(i).zfill(len(str(num_users)))},{PARENT}"
        try:
            inst.search_s(dn, ldap.SCOPE_BASE, '(objectclass=*)', ['uid'])
        except ldap.NO_SUCH_OBJECT:
            pass

    time.sleep(2)

    large_count = int(monitor.get_attr_val_utf8('currentNormalizedDnCacheCount'))
    large_size = int(monitor.get_attr_val_utf8('currentNormalizedDnCacheSize'))
    log.info(f"Large cache stats: {large_count}/{large_capacity} entries (small cache had {small_cache_count})")

    assert large_count <= large_capacity
    assert large_size <= large_max_size
    assert large_count >= small_cache_count

    log.info("Restoring original cache config")
    config.set('nsslapd-ndn-cache-max-size', original_size)
    inst.restart()

    def fin():
        try:
            config.set('nsslapd-ndn-cache-max-size', original_size)
            inst.restart()
        except:
            pass
        if os.path.exists(import_ldif):
            os.remove(import_ldif)

    request.addfinalizer(fin)

def test_require_index(topo):
    """Validate that unindexed searches are rejected

    :id: fb6e31f2-acc2-4e75-a195-5c356faeb803
    :setup: Standalone instance
    :steps:
        1. Set "nsslapd-require-index" to "on"
        2. Test an unindexed search is rejected
    :expectedresults:
        1. Success
        2. Success
    """

    # Set the config
    be_insts = Backends(topo.standalone).list()
    for be in be_insts:
        if be.get_attr_val_utf8_l('nsslapd-suffix') == DEFAULT_SUFFIX:
            be.set('nsslapd-require-index', 'on')

    db_cfg = DatabaseConfig(topo.standalone)
    db_cfg.set([('nsslapd-idlistscanlimit', '100')])

    users = UserAccounts(topo.standalone, DEFAULT_SUFFIX)
    for i in range(101):
        users.create_test_user(uid=i)

    # Issue unindexed search,a nd make sure it is rejected
    raw_objects = DSLdapObjects(topo.standalone, basedn=DEFAULT_SUFFIX)
    with pytest.raises(ldap.UNWILLING_TO_PERFORM):
        raw_objects.filter("(description=test*)")



@pytest.mark.skipif(ds_is_older('1.4.2'), reason="The config setting only exists in 1.4.2 and higher")
def test_require_internal_index(topo):
    """Ensure internal operations require indexed attributes

    :id: 22b94f30-59e3-4f27-89a1-c4f4be036f7f
    :setup: Standalone instance
    :steps:
        1. Set "nsslapd-require-internalop-index" to "on"
        2. Enable RI plugin, and configure it to use an attribute that is not indexed
        3. Create a user and add it a group
        4. Deleting user should be rejected as the RI plugin issues an unindexed internal search
    :expectedresults:
        1. Success
        2. Success
        3. Success
        4. Success
    """
    # Set the config
    be_insts = Backends(topo.standalone).list()
    for be in be_insts:
        if be.get_attr_val_utf8_l('nsslapd-suffix') == DEFAULT_SUFFIX:
            be.set('nsslapd-require-index', 'off')
            be.set('nsslapd-require-internalop-index', 'on')

    # Configure RI plugin
    rip = ReferentialIntegrityPlugin(topo.standalone)
    rip.set('referint-membership-attr', 'description')
    rip.enable()

    # Create a bunch of users
    db_cfg = DatabaseConfig(topo.standalone)
    db_cfg.set([('nsslapd-idlistscanlimit', '100')])
    users = UserAccounts(topo.standalone, DEFAULT_SUFFIX)
    for i in range(102, 202):
        users.create_test_user(uid=i)

    # Create user and group
    user = users.create(properties={
        'uid': 'indexuser',
        'cn' : 'indexuser',
        'sn' : 'user',
        'uidNumber' : '1010',
        'gidNumber' : '2010',
        'homeDirectory' : '/home/indexuser'
    })
    groups = Groups(topo.standalone, DEFAULT_SUFFIX)
    group = groups.create(properties={'cn': 'group',
                                      'member': user.dn})

    # Restart the server
    topo.standalone.restart()

    # Deletion of user should be rejected
    with pytest.raises(ldap.UNWILLING_TO_PERFORM):
        user.delete()


def get_pstack(pid):
    """Get a pstack of the pid."""
    res = subprocess.run((PSTACK_CMD, str(pid)), stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, encoding='utf-8')
    return str(res.stdout)

def check_number_of_threads(cfgnbthreads, monitor, pid, timeout=30):
    """Wait until the number of worker threads converges to cfgnbthreads.

    The worker that handles the nsslapd-threadnumber modify may be one of
    the removed workers: it only exits after the result has been sent, so
    the count may be briefly higher than configured.  Poll with a deadline
    but still require the exact count so that a stuck worker fails the test.
    """
    deadline = time.monotonic() + timeout
    while True:
        monresults = monitor.get_threads_dict()
        # Add waitingthreads and busythreads
        waiting = int(monresults['waitingthreads'][0])
        busy = int(monresults['busythreads'][0])
        log.info(f'Number of threads: configured={cfgnbthreads} waiting={waiting} busy={busy}')
        monnbthreads = waiting + busy
        if monnbthreads == cfgnbthreads or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    assert monnbthreads == cfgnbthreads

    if os.path.isfile(PSTACK_CMD):
        while True:
            nbthreads = get_pstack(pid).count('connection_threadmain')
            if nbthreads == cfgnbthreads or time.monotonic() > deadline:
                break
            time.sleep(0.5)
        assert nbthreads == cfgnbthreads
    else:
        log.info('pstack is not installed ==> skipping pstack test.')

def test_changing_threadnumber(topo):
    """Validate thread number changes in the server configuration

    :id: 11bcf426-061c-11ee-8c22-482ae39447e5
    :setup: Standalone instance
    :steps:
        1. Check that feature is supported
        2  Get nsslapd-threadnumber original value
        3. Change nsslapd-threadnumber to 40
        4. Check that monitoring and pstack shows the same number than configured number of threads
        5. Create a user and add it a group
        6. Change nsslapd-threadnumber to 10
        7. Check that monitoring and pstack shows the same number than configured number of threads
        8. Set back the number of threads to the original value
        9. Check that monitoring and pstack shows the same number than configured number of threads
    :expectedresults:
        1. Skip the test if monitoring result does not have the new attributes.
        2. Success
        3. Success
        4. Success
        5. Success
        6. Success
        7. Success
        8. Success
        9. Success
    """
    inst = topo.standalone
    pid = pid_from_file(inst.pid_file())
    assert pid != 0 and pid != None

    config = Config(inst)
    cfgattr = 'nsslapd-threadnumber'
    cfgnbthreads = config.get_attr_vals_utf8(cfgattr)[0]

    monitor = Monitor(inst)
    if not monitor.get_threads_dict().get('waitingthreads'):
        pytest.skip("This version does not support dynamic change of nsslapd-threadnumber without restart.")

    config.replace(cfgattr, '40');
    time.sleep(3)
    check_number_of_threads(40, monitor, pid)

    config.replace(cfgattr, '10');
    # The worker handling the modify may still be exiting: check_number_of_threads polls
    check_number_of_threads(10, monitor, pid)

    config.replace(cfgattr, cfgnbthreads);
    time.sleep(3)
    check_number_of_threads(int(cfgnbthreads), monitor, pid)


def test_counters_survive_threadnumber_decrease(topo):
    """Server counters must not go backwards when worker threads are removed

    The counters are kept per worker thread and the published value is their
    sum, so removing a worker thread must hand its counters over rather than
    drop them.

    :id: 91c439b3-78f8-4a81-966f-5a571e655fa2
    :setup: Standalone instance
    :steps:
        1. Check that feature is supported
        2. Raise nsslapd-threadnumber and spread a search load over the workers
        3. Read the operation counters from cn=monitor
        4. Lower nsslapd-threadnumber
        5. Read the operation counters again
    :expectedresults:
        1. Skip the test if monitoring result does not have the new attributes.
        2. Success
        3. Success
        4. Success
        5. No counter is lower than it was before the threads were removed
    """
    COUNTERS = ('opsinitiated', 'opscompleted', 'entriessent', 'bytessent')
    NUM_CLIENTS = 10
    SEARCHES_PER_CLIENT = 50

    inst = topo.standalone
    config = Config(inst)
    monitor = Monitor(inst)
    cfgattr = 'nsslapd-threadnumber'

    if not monitor.get_threads_dict().get('waitingthreads'):
        pytest.skip("This version does not support dynamic change of nsslapd-threadnumber without restart.")

    cfgnbthreads = config.get_attr_vals_utf8(cfgattr)[0]

    def read_counters():
        return {attr: int(monitor.get_attr_val_utf8(attr)) for attr in COUNTERS}

    errors = []

    def search_worker():
        """Keep a worker thread busy so that its counters get used"""
        try:
            conn = ldap.initialize(inst.ldapuri)
            conn.simple_bind_s(DN_DM, PW_DM)
            for _ in range(SEARCHES_PER_CLIENT):
                conn.search_s(DEFAULT_SUFFIX, ldap.SCOPE_SUBTREE, '(objectclass=*)')
            conn.unbind_s()
        except Exception as e:
            errors.append(str(e))

    try:
        config.replace(cfgattr, '32')
        time.sleep(3)

        threads = [threading.Thread(target=search_worker) for _ in range(NUM_CLIENTS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors, f"Failed to generate the search load: {errors}"

        before = read_counters()
        log.info(f'Counters with 32 worker threads: {before}')

        # No need to wait here (threads are closed before config change result is returned)
        config.replace(cfgattr, '4')
        after = read_counters()
        log.info(f'Counters with 4 worker threads: {after}')

        for attr, value in before.items():
            assert after[attr] >= value, (
                f'{attr} went backwards ({value} -> {after[attr]}) after decreasing '
                f'{cfgattr}: the counters of the removed worker threads were lost')
    finally:
        config.replace(cfgattr, cfgnbthreads)
        time.sleep(3)


@pytest.fixture(scope="module")
def create_lmdb_instance(request):
    verbose = log.level > logging.DEBUG
    instname = 'i_lmdb'
    assert SetupDs(verbose=True, log=log).create_from_dict( {
        'general' : {},
        'slapd' : {
            'instance_name': instname,
            'db_lib': 'mdb',
            'mdb_max_size': '0.5 Gb',
        },
        'backend-userroot': {
            'sample_entries': 'yes',
            'suffix': DEFAULT_SUFFIX,
        },
    } )
    inst = DirSrv(verbose=verbose, external_log=log)
    inst.local_simple_allocate(instname, binddn=DN_DM, password=PW_DM)
    inst.setup_ldapi()

    def fin():
        inst.delete()

    request.addfinalizer(fin)
    inst.open()
    return inst


def set_and_check(inst, db_config, dsconf_attr, ldap_attr, val):
    val = str(val)
    args = FakeArgs()
    setattr(args, dsconf_attr, val)
    db_config_set(inst, db_config.dn, log, args)
    cfg_vals = db_config.get()
    assert ldap_attr in cfg_vals
    assert cfg_vals[ldap_attr][0] == val


def test_lmdb_config(create_lmdb_instance):
    """Verify LMDB configuration settings in custom instance

    :id: bca28086-61cf-11ee-a064-482ae39447e5
    :setup: Custom instance named 'i_lmdb' having db_lib=mdb and lmdb_size=0.5
    :steps:
        1. Get dscreate create-template output
        2. Check that 'db_lib' is in output
        3. Extract 'mdb_max_size' from output and verify it's correct
        4. Get the database config
        5. Check that nsslapd-backend-implement is mdb
        6. Check that nsslapd-mdb-max-size is 536870912 (i.e 0.5Gb)
        7. Set a value for nsslapd-mdb-max-size and test the value is properly set
        8. Set a value for nsslapd-mdb-max-readers and test the value is properly set
        9. Set a value for nsslapd-mdb-max-dbs and test the value is properly set
    :expectedresults:
        1. Success
        2. Success
        3. Success
        4. Success
        5. Success
        6. Success
        7. Success
        8. Success
        9. Success
    """

    res = subprocess.run(('dscreate', 'create-template'), stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, encoding='utf-8')
    inst = create_lmdb_instance
    assert 'db_lib' in res.stdout

    # Extract the mdb_max_size value from the output
    mdb_max_size_line = next(line for line in res.stdout.splitlines() if 'mdb_max_size =' in line)
    mdb_max_size_value = mdb_max_size_line.split('=')[1].strip()

    # Parse the mdb_max_size value to int and back
    parsed_size = parse_size(mdb_max_size_value)
    formatted_size = format_size(parsed_size)

    # Assert the original value and the processed value are the same
    assert mdb_max_size_value == formatted_size, f"Initial mdb_max_size value {mdb_max_size_value} does not match the formatted size {formatted_size}"

    db_config = DatabaseConfig(inst)
    cfg_vals = db_config.get()
    assert 'nsslapd-backend-implement' in cfg_vals
    assert cfg_vals['nsslapd-backend-implement'][0] == 'mdb'
    assert 'nsslapd-mdb-max-size' in cfg_vals
    assert cfg_vals['nsslapd-mdb-max-size'][0] == '536870912'
    set_and_check(inst, db_config, 'mdb_max_size', 'nsslapd-mdb-max-size', parse_size('2G'))
    set_and_check(inst, db_config, 'mdb_max_readers', 'nsslapd-mdb-max-readers', 200)
    set_and_check(inst, db_config, 'mdb_max_dbs', 'nsslapd-mdb-max-dbs', 200)


def test_numlisteners_limit(topo):
    """Test higher limit of nsslapd-numlisteners than 4
    DS allows a higher value of nsslapd-numlisteners than it's limit of 4

    :id: 96869ea9-c7b4-4a4f-85f9-ea1d3f4a63aa
    :setup: Standalone Instance
    :steps:
        1. Check default nsslapd-numlisteners value is 1
        2. Set nsslapd-numlisteners value to 4
        3. Check nsslapd-numlisteners value is set to 4
        4. Check dse.ldif value of nsslapd-numlisteners is set to 4
        5. systemctl restart dirsrv@localhost
        6. Check nsslapd-numlisteners value is 4, after server restart
        7. Set nsslapd-numlisteners value to greater than the max value (4)
        8. Check if nsslapd-numlisteners value is still 4
        9. Check dse.ldif value of nsslapd-numlisteners is set to 4
    :expectedresults:
        1. nsslapd-numlisteners config value should show 1 by default
        2. nsslapd-numlisteners value should be successfully set to 4
        3. nsslapd-numlisteners is indeed set to 4
        4. nsslapd-numlisteners value in localhost dse.ldif file is set to 4
        5. restart DS instance is successful
        6. nsslapd-numlisteners value is still 4 after server restart
        7. Invalid value is rejected
        8. nsslapd-numlisteners value is still 4
        9. nsslapd-numlisteners value in localhost dse.ldif file is set to 4
    """
    # Check default value for nsslapd-numlisteners is 1
    assert topo.standalone.config.get_attr_val_utf8('nsslapd-numlisteners') == '1'

    # Set nsslapd-numlisteners value to 4
    topo.standalone.config.set('nsslapd-numlisteners', '4')

    # Check nsslapd-numlisteners value is set to 4
    assert topo.standalone.config.get_attr_val_utf8('nsslapd-numlisteners') == '4'

    # Check instance dse.ldif value is set to 4
    inst = topo.standalone
    dse_ldif = DSEldif(inst)
    numlisteners = dse_ldif.get(DN_CONFIG, 'nsslapd-numlisteners')
    assert numlisteners[0] == '4'

    # Restart instance
    topo.standalone.restart()

    # Check nsslapd-numlisteners value is set to 4
    assert topo.standalone.config.get_attr_val_utf8('nsslapd-numlisteners') == '4'

    # Check if nsslapd-numlisteners value is not set more than 4
    with pytest.raises(ldap.UNWILLING_TO_PERFORM):
        assert(not topo.standalone.config.replace('nsslapd-numlisteners', '5'))

    # Check nsslapd-numlisteners value is set to 4
    assert topo.standalone.config.get_attr_val_utf8('nsslapd-numlisteners') == '4'

    # Check the value of nsslapd-numlisteners in dse.ldif is set to 4
    numlisteners = dse_ldif.get(DN_CONFIG, 'nsslapd-numlisteners')
    assert numlisteners[0] == '4'


def bootstrap_replication(inst_from, inst_to, creds):
    manager = BootstrapReplicationManager(inst_to)
    rdn_val = 'replication manager'
    if  manager.exists():
        manager.delete()
    manager.create(properties={
        'cn': rdn_val,
        'uid': rdn_val,
        'userPassword': creds
    })
    for replica in Replicas(inst_to).list():
        replica.remove_all('nsDS5ReplicaBindDNGroup')
        replica.replace('nsDS5ReplicaBindDN', manager.dn)
    for agmt in Agreements(inst_from).list():
        agmt.replace('nsDS5ReplicaBindDN', manager.dn)
        agmt.replace('nsDS5ReplicaCredentials', creds)


@pytest.mark.skipif(get_default_db_lib() != "mdb", reason="This test requires lmdb")
def test_lmdb_autotuned_maxdbs(topology_m2, request):
    """Verify that after restart, nsslapd-mdb-max-dbs is large enough to add a new backend.

    :id: 0272d432-9080-11ef-8f40-482ae39447e5
    :setup: Two suppliers configuration
    :steps:
        1. loop 20 times
        3. In 1 loop: restart instance
        3. In 1 loop: add a new backend
        4. In 1 loop: check that instance is still alive
    :expectedresults:
        1. Success
        2. Success
        3. Success
        4. Success
    """

    s1 = topology_m2.ms["supplier1"]
    s2 = topology_m2.ms["supplier2"]

    backends = Backends(s1)
    db_config = DatabaseConfig(s1)
    # Generate the teardown finalizer
    belist = []
    creds=password_generate()
    bootstrap_replication(s2, s1, creds)
    bootstrap_replication(s1, s2, creds)

    def fin():
        s1.start()
        for be in belist:
            be.delete()

    if not DEBUGGING:
        request.addfinalizer(fin)

    # 1. Set autotuning (off-line to be able to decrease the value)
    s1.stop()
    dse_ldif = DSEldif(s1)
    dse_ldif.replace(db_config.dn, 'nsslapd-mdb-max-dbs', '0')
    os.remove(f'{s1.dbdir}/data.mdb')
    s1.start()

    # 2. Reinitialize the db:
    log.info("Bulk import...")
    agmt = Agreements(s2).list()[0]
    agmt.begin_reinit()
    (done, error) = agmt.wait_reinit()
    log.info(f'Bulk importresult is ({done}, {error})')
    assert done is True
    assert error is False

    # 3. loop 20 times
    for idx in range(20):
        s1.restart()
        log.info(f'Adding backend test{idx}')
        belist.append(backends.create(properties={'cn': f'test{idx}',
                                     'nsslapd-suffix': f'dc=test{idx}'}))
        assert s1.status()



def test_password_breach_check_config(topo):
    """Test passwordBreachCheck configuration attribute.

    :id: 33f30832-2e08-4421-90aa-cb9455ff9831
    :setup: Standalone instance
    :steps:
        1. Verify passwordBreachCheck default value
        2. Verify setting passwordBreachCheck to 'on'
        3. Verify invalid value is rejected
    :expectedresults:
        1. Success
        2. Success
        3. Success
    """
    inst = topo.standalone

    # Verify passwordBreachCheck default value
    value = inst.config.get_attr_val_utf8('passwordBreachCheck')
    assert value.lower() == 'off'

    # Verify setting passwordBreachCheck
    try:
        inst.config.set('passwordBreachCheck', 'on')
        value = inst.config.get_attr_val_utf8('passwordBreachCheck')
        assert value.lower() == 'on'
        # Reset
        inst.config.set('passwordBreachCheck', 'off')
        value = inst.config.get_attr_val_utf8('passwordBreachCheck')
        assert value.lower() == 'off'
    except ldap.UNWILLING_TO_PERFORM:
        # HIBP support not compiled in
        pass

    # Verify invalid value is rejected
    with pytest.raises(ldap.OPERATIONS_ERROR):
        inst.config.set('passwordBreachCheck', 'invalid')


def test_password_breach_db_url_config(topo):
    """Test passwordBreachDbUrl configuration attribute.

    :id: 42c1a438-652f-4d91-802c-4ac3cdac6c4e
    :setup: Standalone instance
    :steps:
        1. Verify setting passwordBreachDbUrl to custom URL
        2. Verify clearing passwordBreachDbUrl
    :expectedresults:
        1. Success
        2. Success
    """
    inst = topo.standalone

    # Verify setting passwordBreachDbUrl to custom URL
    custom_url = "https://my-hibp-server.example.com/range/"
    inst.config.set('passwordBreachDbUrl', custom_url)
    value = inst.config.get_attr_val_utf8('passwordBreachDbUrl')
    assert value == custom_url

    # Verify clearing passwordBreachDbUrl
    inst.config.remove_all('passwordBreachDbUrl')
    value = inst.config.get_attr_val_utf8('passwordBreachDbUrl')
    assert not value


def test_password_breach_db_timeout_config(topo):
    """Test passwordBreachDbTimeout configuration attribute.

    :id: 9f03d561-ae2e-4ab5-8c16-e2d842bc7c35
    :setup: Standalone instance
    :steps:
        1. Verify passwordBreachDbTimeout default value
        2. Verify setting passwordBreachDbTimeout to '30'
        3. Restore default timeout
    :expectedresults:
        1. Success
        2. Success
        3. Success
    """
    inst = topo.standalone

    # Verify passwordBreachDbTimeout default value
    value = inst.config.get_attr_val_utf8('passwordBreachDbTimeout')
    assert value is not None
    default_timeout = int(value)
    assert default_timeout > 0

    # Verify setting passwordBreachDbTimeout to '30'
    inst.config.set('passwordBreachDbTimeout', '30')
    value = inst.config.get_attr_val_utf8('passwordBreachDbTimeout')
    assert value == '30', f"Expected '30', got '{value}'"

    # Restore default timeout
    inst.config.set('passwordBreachDbTimeout', str(default_timeout))


if __name__ == '__main__':
    # Run isolated
    # -s for DEBUG mode
    CURRENT_FILE = os.path.realpath(__file__)
    pytest.main("-s %s" % CURRENT_FILE)


