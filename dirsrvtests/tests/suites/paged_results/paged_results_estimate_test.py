# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---

"""The paged results estimate must not disclose entries hidden by ACLs.

The estimate in the response control is computed from the index candidate
list before the filter test and before access control, so it reports the
size of a result set the client may not be allowed to see.
"""

import logging
import os

import ldap
import pytest
from ldap.controls import SimplePagedResultsControl

from lib389._constants import DEFAULT_SUFFIX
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

USERS_OU = f"ou=users,{DEFAULT_SUFFIX}"
ADMINS_OU = f"ou=admins,{DEFAULT_SUFFIX}"
ATTACKER_DN = f"uid=attacker,{ADMINS_OU}"
ATTACKER_PW = "attacker_pw"
USER_COUNT = 6
HIDDEN = [f"uid=user{i},{USERS_OU}" for i in (4, 5, 6)]
FILTER = "(objectClass=inetOrgPerson)"


@pytest.fixture(scope="module")
def hidden_entries(topo, request):
    """Six users, three of them hidden from the attacker."""
    inst = topo.standalone
    ous = OrganizationalUnits(inst, DEFAULT_SUFFIX)
    users_ou = ous.create(properties={'ou': 'users'})
    admins_ou = ous.create(properties={'ou': 'admins'})
    users = UserAccounts(inst, users_ou.dn, rdn=None)
    for i in range(1, USER_COUNT + 1):
        uid = f'user{i}'
        users.create(properties={
            'uid': uid,
            'cn': uid,
            'sn': 'user',
            'uidNumber': str(11000 + i),
            'gidNumber': '11000',
            'homeDirectory': f'/home/{uid}',
            'userPassword': 'user_pw',
        })
    attacker = UserAccounts(inst, admins_ou.dn, rdn=None).create(properties={
        'uid': 'attacker',
        'cn': 'attacker',
        'sn': 'attacker',
        'uidNumber': '12000',
        'gidNumber': '12000',
        'homeDirectory': '/home/attacker',
        'userPassword': ATTACKER_PW,
    })
    users_ou.add('aci', f'(targetattr="uid || cn || sn || objectClass")'
                        f'(version 3.0; acl "public read"; '
                        f'allow (read, search, compare) '
                        f'userdn="ldap:///{ATTACKER_DN}";)')
    for dn in HIDDEN:
        uid = dn.split(',')[0]
        users_ou.add('aci', f'(target="ldap:///{dn}")(targetattr="*")'
                            f'(version 3.0; acl "hide {uid}"; deny (all) '
                            f'userdn="ldap:///{ATTACKER_DN}";)')

    def fin():
        if not DEBUGGING:
            for user in users.list():
                user.delete()
            attacker.delete()

    request.addfinalizer(fin)
    return {'users_ou': users_ou, 'attacker': attacker}


def paged_pages(conn, base, pagesize):
    """Return a list of (entries in page, estimate) for every page."""
    cookie = b''
    pages = []
    while True:
        ctrl = SimplePagedResultsControl(criticality=True, size=pagesize,
                                         cookie=cookie)
        msgid = conn.search_ext(base, ldap.SCOPE_ONELEVEL, FILTER,
                                attrlist=['uid'], serverctrls=[ctrl])
        rtype, rdata, rmsgid, rctrls = conn.result3(msgid)
        estimate = None
        for resp in rctrls:
            if resp.controlType == SimplePagedResultsControl.controlType:
                estimate = resp.size
                cookie = resp.cookie
        pages.append((len(rdata), estimate))
        if not cookie:
            return pages


def test_paged_estimate_does_not_count_hidden_entries(topo, hidden_entries):
    """The paged results estimate must not exceed the visible result set

    :id: d63b1397-d03e-4f54-920d-7f97ce4b17aa
    :setup: Standalone instance, three of six users hidden from the attacker
    :steps:
        1. As the attacker, page through a search that matches all six users
        2. Compare the estimate on the first page with the entries delivered
    :expectedresults:
        1. The search returns only the three readable users
        2. The estimate is not larger than the number of entries the client
           can actually receive
    """
    attacker = hidden_entries['attacker'].bind(ATTACKER_PW)
    base = hidden_entries['users_ou'].dn
    pages = paged_pages(attacker, base, 2)
    delivered = sum(entries for entries, _estimate in pages)
    first_estimate = pages[0][1]
    log.info('pages=%s delivered=%d first_estimate=%s',
             pages, delivered, first_estimate)
    assert delivered == 3
    assert first_estimate <= delivered
