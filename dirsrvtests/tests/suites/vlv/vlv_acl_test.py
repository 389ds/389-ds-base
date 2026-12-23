# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---

"""Access control checks for VLV search candidate counting.

The VLV response control reports the number of entries matching the search
filter (contentCount) even when no entry can be returned to the client, so
the filtered candidate list must only contain entries the client could also
receive from an ordinary search. Otherwise a filter assertion against a
hidden attribute value - an octetStringOrderingMatch (2.5.13.18) assertion
on userPassword, for example - turns contentCount into an oracle that
reveals whether the stored value sorts below the assertion, and repeating
the query reconstructs the whole value byte by byte.

Filter assertions that disclose value fragments or ordering - substring,
>=, <= and extensible match with an explicit matching rule - additionally
require the READ right on the attribute, so a SEARCH-only presence-check
grant cannot turn filtering itself into a value oracle either.
"""

import logging
import os

import ldap
import pytest
from ldap.controls.sss import SSSRequestControl
from ldap.controls.vlv import VLVRequestControl, VLVResponseControl

from lib389._constants import DEFAULT_SUFFIX
from lib389._mapped_object import DSLdapObject
from lib389.idm.account import Anonymous
from lib389.idm.organizationalunit import OrganizationalUnits
from lib389.idm.user import UserAccounts
from test389.topologies import topology_st as topo

pytestmark = pytest.mark.tier1

DEBUGGING = os.getenv("DEBUGGING", default=False)
if DEBUGGING:
    logging.getLogger(__name__).setLevel(logging.DEBUG)
else:
    logging.getLogger(__name__).setLevel(logging.INFO)
log = logging.getLogger(__name__)

TEST_OU = "vlv_acl"
TEST_PW = "vlv_acl_pw"
VICTIM_UID = "vlv_victim"
ATTACKER_UID = "vlv_attacker"
# Stored password hashes are in the {SCHEME}... form and therefore sort
# between these two assertion values.
LOW_ASSERTION = "!"
HIGH_ASSERTION = "~"

# The tests run under the access model the oracle was reported against: the
# tree is searchable through public attributes while secrets stay hidden,
# and the VLV control is open to anonymous clients the way FreeIPA's
# Solaris-compatibility policy rewrites the stock feature ACI.
VLV_FEATURE_DN = 'oid=2.16.840.1.113730.3.4.9,cn=features,cn=config'
VLV_ANYONE_ACI = ('(targetattr != "aci")(version 3.0; acl "VLV Request Control"; '
                  'allow (read, search, compare, proxy) userdn = "ldap:///anyone";)')
SSS_FEATURE_DN = 'oid=1.2.840.113556.1.4.473,cn=features,cn=config'
SSS_AUTHENTICATED_ACI = ('(targetattr != "aci")(version 3.0; acl "Sort Request Control"; '
                         'allow( read, search, compare ) userdn = "ldap:///all";)')
PUBLIC_READ_ACI = ('(targetattr="uid || cn || sn || objectClass")'
                   '(version 3.0; acl "vlv_acl_test public read"; '
                   'allow (read, search, compare) userdn="ldap:///anyone";)')


def vlv_content_count(conn, base, filterstr, scope=ldap.SCOPE_ONELEVEL):
    """Run a VLV search by index and return the contentCount reported in
    the VLV response control."""
    vlv_control = VLVRequestControl(criticality=True,
                                    before_count=0,
                                    after_count=0,
                                    offset=1,
                                    content_count=0,
                                    greater_than_or_equal=None,
                                    context_id=None)
    sss_control = SSSRequestControl(criticality=True, ordering_rules=['cn'])
    msg_id = conn.search_ext(base, scope, filterstr,
                             serverctrls=[vlv_control, sss_control])
    rtype, rdata, rmsgid, rctrls = conn.result3(msg_id)
    for ctrl in rctrls:
        if ctrl.controlType == VLVResponseControl.controlType:
            return ctrl.content_count
    raise AssertionError('No VLV response control returned')


def sorted_uids(conn, base, sort_key):
    """Run an SSS-sorted search and return the uid values in result order."""
    sss_control = SSSRequestControl(criticality=True, ordering_rules=[sort_key])
    msg_id = conn.search_ext(base, ldap.SCOPE_ONELEVEL, '(uid=*)',
                             attrlist=['uid'], serverctrls=[sss_control])
    rtype, rdata, rmsgid, rctrls = conn.result3(msg_id)
    return [attrs['uid'][0].decode() for _dn, attrs in rdata]


def vlv_target_position(conn, base, sort_key, assertion):
    """Run a VLV byValue search on the sort key and return targetPosition."""
    vlv_control = VLVRequestControl(criticality=True,
                                    before_count=0,
                                    after_count=0,
                                    offset=None,
                                    content_count=0,
                                    greater_than_or_equal=assertion,
                                    context_id=None)
    sss_control = SSSRequestControl(criticality=True, ordering_rules=[sort_key])
    msg_id = conn.search_ext(base, ldap.SCOPE_ONELEVEL, '(uid=*)',
                             attrlist=['uid'],
                             serverctrls=[vlv_control, sss_control])
    rtype, rdata, rmsgid, rctrls = conn.result3(msg_id)
    for ctrl in rctrls:
        if ctrl.controlType == VLVResponseControl.controlType:
            return ctrl.target_position
    raise AssertionError('No VLV response control returned')


@pytest.fixture(scope="module")
def vlv_acl_entries(topo, request):
    """Create a test OU with a password-protected victim, an attacker
    user and two filler users, then apply the access model the tests
    assume: anyone may read public attributes and use the VLV control,
    while userPassword stays hidden."""
    inst = topo.standalone
    ous = OrganizationalUnits(inst, DEFAULT_SUFFIX)
    ou = ous.create(properties={'ou': TEST_OU})
    users = UserAccounts(inst, ou.dn, rdn=None)
    entries = {'ou': ou, 'users': users}
    # Deliberately not the creation order: the sort-order test must be able
    # to tell an order derived from uidNumber apart from the natural one.
    uid_numbers = {VICTIM_UID: 10401, ATTACKER_UID: 10202,
                   "vlv_user_a": 10303, "vlv_user_b": 10104}
    for uid in (VICTIM_UID, ATTACKER_UID, "vlv_user_a", "vlv_user_b"):
        entries[uid] = users.create(properties={
            'uid': uid,
            'cn': uid,
            'sn': 'user',
            'uidNumber': str(uid_numbers[uid]),
            'gidNumber': str(uid_numbers[uid]),
            'homeDirectory': f'/home/{uid}',
            'userPassword': TEST_PW,
        })
    # A stock instance only lets authenticated users search user entries
    # and use the VLV control; grant anyone both so the anonymous variant
    # of the oracle is covered too.
    ou.add('aci', PUBLIC_READ_ACI)
    vlv_feature = DSLdapObject(inst, dn=VLV_FEATURE_DN)
    vlv_feature.add('aci', VLV_ANYONE_ACI)

    def fin():
        if not DEBUGGING:
            vlv_feature.remove('aci', VLV_ANYONE_ACI)
            for user in users.list():
                user.delete()
            ou.delete()

    request.addfinalizer(fin)
    return entries


@pytest.fixture
def ou_aci(vlv_acl_entries):
    """Add ACIs to the test OU, removing them after the test."""
    ou = vlv_acl_entries['ou']
    added = []

    def add(aci):
        ou.add('aci', aci)
        added.append(aci)

    yield add

    for aci in added:
        ou.ensure_removed('aci', aci)


@pytest.fixture
def sss_feature(topo):
    """The Sort Request Control feature entry, with its ACIs restored
    after the test."""
    feature = DSLdapObject(topo.standalone, dn=SSS_FEATURE_DN)
    saved_acis = feature.get_attr_vals('aci')
    yield feature
    if saved_acis:
        feature.set('aci', saved_acis)
    else:
        feature.ensure_removed('aci', SSS_AUTHENTICATED_ACI)


def test_vlv_count_does_not_leak_hidden_attribute_values(topo, vlv_acl_entries):
    """VLV contentCount must not disclose hidden attribute values

    :id: f01b9c8c-62ad-45f8-bfa4-b02fce512f01
    :setup: Standalone instance, a password-protected user under a test OU
    :steps:
        1. As anonymous, run a VLV search whose filter combines the victim
           uid with an octetStringOrderingMatch assertion on userPassword
           sorting below every stored hash
        2. Repeat with an assertion sorting above every stored hash
        3. Run an ordinary (non-VLV) search with the same assertion
        4. As anonymous, run the same VLV search filtering on a public
           attribute only
    :expectedresults:
        1. contentCount is 0
        2. contentCount is 0 - the count must not depend on the assertion
        3. No entry is returned
        4. contentCount is 1 - the entry is visible through public
           attributes, so counting is not disabled wholesale
    """
    conn = Anonymous(topo.standalone).bind()
    base = vlv_acl_entries['ou'].dn
    users = UserAccounts(conn, base, rdn=None)
    for assertion in (LOW_ASSERTION, HIGH_ASSERTION):
        flt = (f'(&(uid={VICTIM_UID})'
               f'(userPassword:2.5.13.18:={assertion}))')
        log.info(f'Checking VLV count for filter {flt}')
        assert vlv_content_count(conn, base, flt) == 0
        assert users.filter(flt) == []
    assert vlv_content_count(conn, base, f'(uid={VICTIM_UID})') == 1


def test_vlv_count_privileged_client(topo, vlv_acl_entries):
    """VLV searches and extensible matching keep working with full access

    :id: 7b2aba22-5c44-4352-bd0b-0993df2b3fc3
    :setup: Standalone instance, a password-protected user under a test OU
    :steps:
        1. As Directory Manager, run a VLV search filtering on uid
        2. As Directory Manager, run VLV searches whose filters combine the
           victim uid with octetStringOrderingMatch assertions on
           userPassword below and above the stored hash
    :expectedresults:
        1. contentCount is 1
        2. The two assertions bracket the stored hash, so exactly one of
           the searches reports contentCount 1 and the other 0
    """
    base = vlv_acl_entries['ou'].dn
    assert vlv_content_count(topo.standalone, base, f'(uid={VICTIM_UID})') == 1
    counts = []
    for assertion in (LOW_ASSERTION, HIGH_ASSERTION):
        flt = (f'(&(uid={VICTIM_UID})'
               f'(userPassword:2.5.13.18:={assertion}))')
        counts.append(vlv_content_count(topo.standalone, base, flt))
    assert sorted(counts) == [0, 1]


def test_vlv_count_respects_entry_access(topo, vlv_acl_entries, ou_aci):
    """VLV contentCount must not count entries the client cannot access

    :id: 76e0c723-0a5a-4cd7-951a-98bdccad2806
    :setup: Standalone instance, four users under a test OU
    :steps:
        1. Deny the attacker all access to one of the users
        2. As the attacker, run a VLV search over the OU with a filter on
           a public attribute
        3. Repeat the same search as Directory Manager
        4. As the attacker, run an ordinary search with the same filter
    :expectedresults:
        1. The ACI is added
        2. contentCount is 3 - only the accessible entries are counted
        3. contentCount is 4
        4. Three entries are returned
    """
    ou = vlv_acl_entries['ou']
    hidden_dn = f'uid=vlv_user_a,{ou.dn}'
    aci = (f'(target="ldap:///{hidden_dn}")(targetattr="*")'
           '(version 3.0; acl "vlv hide entry"; deny (all) '
           f'userdn="ldap:///uid={ATTACKER_UID},{ou.dn}";)')
    ou_aci(aci)
    conn = vlv_acl_entries[ATTACKER_UID].bind(TEST_PW)
    users = UserAccounts(conn, ou.dn, rdn=None)
    assert vlv_content_count(conn, ou.dn, '(uid=*)') == 3
    assert vlv_content_count(topo.standalone, ou.dn, '(uid=*)') == 4
    assert len(users.filter('(uid=*)')) == 3


def test_vlv_count_with_search_only_grant(topo, vlv_acl_entries, ou_aci):
    """A SEARCH-only grant must not enable value assertions

    :id: d83079f0-25ab-4d9a-bd78-6c0f0a8f54d8
    :setup: Standalone instance, a password-protected user under a test OU
    :steps:
        1. Grant the attacker SEARCH (but not READ) access to userPassword,
           as password presence checks do
        2. As the attacker, run a VLV search with a presence filter on
           userPassword
        3. As the attacker, run VLV searches and ordinary searches combining
           the victim uid with substring, greater-or-equal, less-or-equal
           and octetStringOrderingMatch assertions on userPassword
        4. As the attacker, request the userPassword attribute
    :expectedresults:
        1. The ACI is added
        2. contentCount is 1 - presence checks keep working under SEARCH
        3. contentCount is 0 and no entry is returned for every assertion -
           assertions that disclose value fragments or ordering require the
           READ right, so a SEARCH-only presence-check grant cannot turn
           filtering into a value oracle, through VLV or ordinary search
        4. The entry is returned but userPassword is not disclosed
    """
    ou = vlv_acl_entries['ou']
    aci = ('(targetattr="userPassword")'
           '(version 3.0; acl "vlv presence check grant"; allow (search) '
           f'userdn="ldap:///uid={ATTACKER_UID},{ou.dn}";)')
    ou_aci(aci)
    conn = vlv_acl_entries[ATTACKER_UID].bind(TEST_PW)
    users = UserAccounts(conn, ou.dn, rdn=None)
    assert vlv_content_count(
        conn, ou.dn, f'(&(uid={VICTIM_UID})(userPassword=*))') == 1
    value_assertions = (
        f'(userPassword={LOW_ASSERTION}*)',
        f'(userPassword>={LOW_ASSERTION})',
        f'(userPassword<={HIGH_ASSERTION})',
        f'(userPassword:2.5.13.18:={LOW_ASSERTION})',
        f'(userPassword:2.5.13.18:={HIGH_ASSERTION})',
    )
    for assertion_filter in value_assertions:
        flt = f'(&(uid={VICTIM_UID}){assertion_filter})'
        assert vlv_content_count(conn, ou.dn, flt) == 0
        assert users.filter(flt) == []
    victim = users.get(VICTIM_UID)
    assert not victim.get_attr_vals('userPassword')


def test_vlv_sort_key_does_not_leak_hidden_values(topo, vlv_acl_entries):
    """Sort order and VLV position must not disclose hidden attribute values

    :id: cefa711e-1bfa-4f6a-8a5c-2bab4ab1a72d
    :setup: Standalone instance, four users under a test OU
    :steps:
        1. As anonymous, run a sorted (SSS control) search ordering by the
           hidden uidNumber attribute
        2. As Directory Manager, change the hidden uidNumber values and
           repeat the sorted search
        3. As anonymous, run VLV byValue searches on the hidden uidNumber
           sort key with assertions below, at and above the stored values
    :expectedresults:
        1. The entries are returned in an order independent of uidNumber
        2. The order equals step 1 - the hidden values have no influence
           on the result order
        3. targetPosition is identical for all three assertions
    """
    conn = Anonymous(topo.standalone).bind()
    base = vlv_acl_entries['ou'].dn
    # uidNumber is not granted to the anonymous client, so it must not
    # shape the sort order or the VLV position.
    first = sorted_uids(conn, base, 'uidNumber')
    for uid, value in ((VICTIM_UID, '10001'), (ATTACKER_UID, '10002'),
                       ('vlv_user_a', '10003'), ('vlv_user_b', '10004')):
        vlv_acl_entries['users'].get(uid).set('uidNumber', value)
    second = sorted_uids(conn, base, 'uidNumber')
    assert first == second
    positions = {vlv_target_position(conn, base, 'uidNumber', assertion)
                 for assertion in (b'!', b'10003', b'~')}
    assert len(positions) == 1


def test_vlv_byvalue_with_matching_rule_sort_key(topo, vlv_acl_entries):
    """VLV byValue with a matching-rule sort key must not crash the server

    :id: 008b101b-beef-4e4b-9e0c-4986acdf3908
    :setup: Standalone instance, four users under a test OU
    :steps:
        1. As anonymous, run a VLV byValue search whose sort key carries an
           explicit ordering rule (uidNumber:2.5.13.18)
        2. Run an ordinary search on the same connection
    :expectedresults:
        1. The search completes - the server must not terminate
        2. The server still answers
    """
    conn = Anonymous(topo.standalone).bind()
    base = vlv_acl_entries['ou'].dn
    vlv_target_position(conn, base, 'uidNumber:2.5.13.18', b'10003')
    assert conn.search_s(base, ldap.SCOPE_ONELEVEL, '(uid=*)') != []


def test_sss_feature_aci(topo, vlv_acl_entries, sss_feature):
    """The Sort Request Control feature ACI gates server side sorting

    :id: e7cea847-b256-4b13-8f0c-7a59c01c2fbe
    :setup: Standalone instance, four users under a test OU
    :steps:
        1. As anonymous, run a sorted search - the stock feature ACI
           grants the control to anyone
        2. As Directory Manager, restrict the Sort Request Control feature
           ACI to authenticated users
        3. As anonymous, repeat the sorted search
        4. As the attacker, repeat the sorted search
    :expectedresults:
        1. The search succeeds
        2. The ACI is replaced
        3. The search fails with insufficient access
        4. The search succeeds
    """
    conn = Anonymous(topo.standalone).bind()
    base = vlv_acl_entries['ou'].dn
    assert sorted_uids(conn, base, 'uidNumber')
    sss_feature.set('aci', SSS_AUTHENTICATED_ACI)
    with pytest.raises(ldap.INSUFFICIENT_ACCESS):
        sorted_uids(conn, base, 'uidNumber')
    attacker = vlv_acl_entries[ATTACKER_UID].bind(TEST_PW)
    assert sorted_uids(attacker, base, 'uidNumber')
