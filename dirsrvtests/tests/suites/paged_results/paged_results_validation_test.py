# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---

"""Validation of the Simple Paged Results control values."""

import logging
import os

import ldap
import pytest
from ldap.controls import SimplePagedResultsControl

from lib389._constants import DEFAULT_SUFFIX
from lib389.idm.user import UserAccounts
from test389.topologies import topology_st as topo

pytestmark = pytest.mark.tier1

DEBUGGING = os.getenv("DEBUGGING", default=False)
if DEBUGGING:
    logging.getLogger(__name__).setLevel(logging.DEBUG)
else:
    logging.getLogger(__name__).setLevel(logging.INFO)
log = logging.getLogger(__name__)

USER_COUNT = 5


@pytest.fixture(scope="module")
def paged_entries(topo, request):
    """Five users under the default suffix, so a page has something to hold."""
    inst = topo.standalone
    users = UserAccounts(inst, DEFAULT_SUFFIX)
    for i in range(1, USER_COUNT + 1):
        uid = f'paged_user_{i}'
        users.create(properties={
            'uid': uid,
            'cn': uid,
            'sn': 'user',
            'uidNumber': str(13000 + i),
            'gidNumber': '13000',
            'homeDirectory': f'/home/{uid}',
            'userPassword': 'paged_pw',
        })

    def fin():
        if not DEBUGGING:
            for user in users.list():
                user.delete()

    request.addfinalizer(fin)
    return users


def paged_search(conn, size, criticality=True):
    ctrl = SimplePagedResultsControl(criticality=criticality, size=size,
                                     cookie=b'')
    return conn.search_ext_s(DEFAULT_SUFFIX, ldap.SCOPE_SUBTREE,
                             '(uid=paged_user_*)', attrlist=['uid'],
                             serverctrls=[ctrl])


def test_paged_negative_pagesize(topo, paged_entries):
    """A negative page size must be rejected

    :id: a5c06511-dd8c-44c6-8196-a787ab9b23e4
    :setup: Standalone instance with five users
    :steps:
        1. Send a search with a critical Simple Paged Results control
           whose page size is -1
        2. Send the same search with a non-critical control
    :expectedresults:
        1. The search fails with unavailableCriticalExtension
        2. The control is ignored and the search returns every entry
    """
    conn = topo.standalone
    with pytest.raises(ldap.UNAVAILABLE_CRITICAL_EXTENSION):
        paged_search(conn, -1)
    result = paged_search(conn, -1, criticality=False)
    assert len(result) == USER_COUNT
