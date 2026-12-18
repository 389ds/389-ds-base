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
from contextlib import contextmanager

import ldap
import pytest

from lib389._constants import DEFAULT_SUFFIX
from lib389.idm.user import UserAccount, UserAccounts
from lib389.referral import Referral
from lib389.utils import ensure_str
from test389.topologies import topology_st as topo

pytestmark = pytest.mark.tier1

DEBUGGING = os.getenv("DEBUGGING", default=False)
logging.getLogger(__name__).setLevel(logging.DEBUG if DEBUGGING else logging.INFO)
log = logging.getLogger(__name__)

SMART_REF_UID = 'smartref'
ADD_UNDER_REF_UID = 'addunderref'
MOD_BELOW_UID = 'modbelow'
DEL_BELOW_UID = 'delbelow'
REFERRAL_URL = 'ldap://localhost.localdomain:389/o%3dreferraltest'


@contextmanager
def _ldap_referrals_off(inst):
    """Do not chase LDAP referrals on this connection (surface result 10)."""
    prior = inst.get_option(ldap.OPT_REFERRALS)
    inst.set_option(ldap.OPT_REFERRALS, 0)
    try:
        yield
    finally:
        inst.set_option(ldap.OPT_REFERRALS, prior)


def _result_dn(result):
    if isinstance(result, (list, tuple)):
        return result[0]
    return result.dn


def _delete_entry_ignore_missing(inst, entry_dn):
    """Remove an entry by DN, including smart referrals (ManageDSAIT via Referral)."""
    if not entry_dn:
        return
    entry_dn = ensure_str(entry_dn)
    try:
        UserAccount(inst, entry_dn).delete()
    except ldap.NO_SUCH_OBJECT:
        pass
    except ldap.REFERRAL:
        try:
            Referral(inst, entry_dn).delete()
        except ldap.NO_SUCH_OBJECT:
            pass
        except ldap.LDAPError as exc:
            log.warning('cleanup delete %s: %s', entry_dn, exc)
    except ldap.LDAPError as exc:
        log.warning('cleanup delete %s: %s', entry_dn, exc)


def _child_dn(parent_dn, uid):
    return 'uid={},{}'.format(uid, parent_dn)


def _warm_smart_referral_cache(inst, user):
    with _ldap_referrals_off(inst):
        try:
            user.search(scope='base', filter='(objectclass=*)')
        except ldap.REFERRAL:
            pass


def _apply_smart_referral(inst, user, ref_url):
    """Set ref on an entry and restart so the entry cache matches the database."""
    user.add('objectclass', 'referral')
    user.replace('ref', ref_url)
    inst.restart()


def assert_search_returns_referral(inst, searcher, scope, search_filter):
    """Assert a smart referral is returned (LDAP result 10 or v3 reference)."""
    with _ldap_referrals_off(inst):
        try:
            results = searcher.search(scope=scope, filter=search_filter)
        except ldap.REFERRAL:
            return

        referral_in_results = any(_result_dn(res) is None for res in results)
        assert referral_in_results, (
            'expected ldap.REFERRAL or a SearchResultReference, got {!r}'.format(results))

        for res in results:
            dn = _result_dn(res)
            if dn and SMART_REF_UID in dn:
                pytest.fail('smart referral entry was returned as a normal search entry')


@pytest.fixture(scope="module")
def smart_referral_user(topo, request):
    """Create a user entry with a ref attribute (smart referral)."""
    inst = topo.standalone
    users = UserAccounts(inst, DEFAULT_SUFFIX, rdn=None)
    people_dn = users._basedn

    user = users.create(properties={
        'uid': SMART_REF_UID,
        'cn': SMART_REF_UID,
        'sn': SMART_REF_UID,
        'uidNumber': '91001',
        'gidNumber': '91001',
        'homeDirectory': f'/home/{SMART_REF_UID}',
    })
    _apply_smart_referral(inst, user, REFERRAL_URL)
    log.info('Smart referral user %s with ref %s', user.dn, REFERRAL_URL)

    def fin():
        _delete_entry_ignore_missing(inst, user.dn)

    request.addfinalizer(fin)

    return {
        'user': user,
        'people_dn': people_dn,
        'suffix_dn': DEFAULT_SUFFIX,
    }


@pytest.mark.parametrize(
    'scope,base_dn_key,search_filter',
    [
        ('base', 'user', '(objectclass=*)'),
        ('one', 'people_dn', f'(uid={SMART_REF_UID})'),
        ('subtree', 'suffix_dn', f'(uid={SMART_REF_UID})'),
    ],
)
def test_smart_referral_search_returns_ldap_referral(
        topo, smart_referral_user, scope, base_dn_key, search_filter):
    """Searching a smart referral entry returns LDAP referral result code 10

    :id: 4b2a2576-f955-441d-bd31-d5631c31b3b0
    :setup: Standalone instance with a user entry carrying a ref attribute
    :parametrized: yes
    :steps:
        1. For each search scope (base, onelevel, subtree), bind as Directory Manager
        2. Search from the appropriate base DN without chasing referrals
        3. Repeat base search after the referral entry is present in the entry cache
    :expectedresults:
        1. Success
        2. Each search yields a referral (ldap.REFERRAL for base, or a v3 reference)
        3. Cached base search still yields a referral
    """
    inst = topo.standalone
    if base_dn_key == 'user':
        search_base = smart_referral_user['user'].dn
    else:
        search_base = smart_referral_user[base_dn_key]

    searcher = UserAccount(inst, search_base)
    log.info('Search scope=%s base=%s filter=%s', scope, search_base, search_filter)

    assert_search_returns_referral(inst, searcher, scope, search_filter)

    if scope == 'base':
        log.info('Repeat base search to exercise entry-cache referral handling')
        assert_search_returns_referral(inst, searcher, 'base', search_filter)


def test_smart_referral_modify_delete_add_return_referral(topo, smart_referral_user):
    """Modify, delete, and add below a smart referral return LDAP referral (10)

    :id: a0887bf2-fa90-4481-8f51-d61b6673480b
    :setup: Standalone instance with a user entry carrying a ref attribute
    :steps:
        1. Base-search the smart referral entry to load it in the entry cache
        2. Modify a non-existent entry below the smart referral
        3. Delete a non-existent entry below the smart referral
        4. Add a child entry below the smart referral
        5. Repeat modify below the smart referral (entry cache still hot)
    :expectedresults:
        1. Success
        2. Modify returns ldap.REFERRAL (10), not noSuchObject
        3. Delete returns ldap.REFERRAL (10), not noSuchObject
        4. Add returns ldap.REFERRAL (10)
        5. Cached modify below still returns ldap.REFERRAL (10)
    """
    inst = topo.standalone
    user = smart_referral_user['user']
    mod_below_dn = _child_dn(user.dn, MOD_BELOW_UID)
    del_below_dn = _child_dn(user.dn, DEL_BELOW_UID)

    _warm_smart_referral_cache(inst, user)

    with _ldap_referrals_off(inst):
        with pytest.raises(ldap.REFERRAL):
            UserAccount(inst, mod_below_dn).replace('description', 'should-not-apply')

        with pytest.raises(ldap.REFERRAL):
            UserAccount(inst, del_below_dn).delete()

        children = UserAccounts(inst, user.dn, rdn=None)
        with pytest.raises(ldap.REFERRAL):
            children.create(properties={
                'uid': ADD_UNDER_REF_UID,
                'cn': ADD_UNDER_REF_UID,
                'sn': ADD_UNDER_REF_UID,
                'uidNumber': '91010',
                'gidNumber': '91010',
                'homeDirectory': '/home/{}'.format(ADD_UNDER_REF_UID),
            })

        with pytest.raises(ldap.REFERRAL):
            UserAccount(inst, mod_below_dn).replace(
                'description', 'should-not-apply-cached')