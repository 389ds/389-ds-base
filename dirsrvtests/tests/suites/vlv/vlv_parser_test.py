# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---

"""Server-side range validation of the VLV request control values.

The VLV request control carries four values the draft limits to
INTEGER (0 .. maxInt): beforeCount, afterCount, index and contentCount.
The server decoded them without any range check. A negative beforeCount
passed the positive-only guards in determine_result_range() and produced
an inverted result window; the unsigned window size computed in
vlv_trim_candidates_txn() wrapped to UINT_MAX and the resulting
multi-gigabyte idl_alloc() aborted the whole server through the ch_malloc
OOM handler (exit(1)). A single search carrying a sort control and a VLV
control with beforeCount=-2 terminated ns-slapd on any host that could
not satisfy the wrapped allocation.
"""

import logging
import os

import ldap
import pytest
from ldap.controls.sss import SSSRequestControl
from ldap.controls.vlv import VLVRequestControl, VLVResponseControl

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

TEST_OU = "vlv_parser"
USER_COUNT = 5


@pytest.fixture(scope="module")
def vlv_entries(topo, request):
    """A test OU with USER_COUNT users, so VLV searches run against a
    non-empty candidate list."""
    inst = topo.standalone
    ous = OrganizationalUnits(inst, DEFAULT_SUFFIX)
    ou = ous.create(properties={'ou': TEST_OU})
    users = UserAccounts(inst, ou.dn, rdn=None)
    for i in range(USER_COUNT):
        uid = f'vlv_parser_user_{i}'
        users.create(properties={
            'uid': uid,
            'cn': uid,
            'sn': 'user',
            'uidNumber': str(10100 + i),
            'gidNumber': str(10100 + i),
            'homeDirectory': f'/home/{uid}',
        })

    def fin():
        if not DEBUGGING:
            for user in users.list():
                user.delete()
            ou.delete()

    request.addfinalizer(fin)
    return {'ou': ou, 'users': users}


def vlv_by_index(conn, base, criticality=True, before_count=0, after_count=0,
                 offset=1, content_count=1):
    """Run one VLV byIndex search sorted by cn and return the full result."""
    vlv_control = VLVRequestControl(criticality=criticality,
                                    before_count=before_count,
                                    after_count=after_count,
                                    offset=offset,
                                    content_count=content_count,
                                    greater_than_or_equal=None,
                                    context_id=None)
    sss_control = SSSRequestControl(criticality=True, ordering_rules=['cn'])
    msg_id = conn.search_ext(base, ldap.SCOPE_ONELEVEL, '(uid=*)',
                             attrlist=['uid'],
                             serverctrls=[vlv_control, sss_control])
    return conn.result3(msg_id)


def test_vlv_rejects_out_of_range_request_values(topo, vlv_entries):
    """A VLV request outside INTEGER (0 .. maxInt) must not terminate the server

    :id: 1645cf1e-8329-4915-83ac-01a184addc41
    :setup: Standalone instance with users under a test OU
    :steps:
        1. Run critical VLV searches whose beforeCount, afterCount, index
           and contentCount are negative, one value per request
        2. Run an ordinary search after each rejected request
        3. Run a search with a non-critical VLV control carrying a
           negative beforeCount
        4. Run a VLV search with valid values
    :expectedresults:
        1. Every search fails with unavailableCriticalExtension
        2. The server still answers - the request must not abort ns-slapd
        3. The search succeeds - a malformed non-critical control is ignored
        4. The search succeeds and returns the requested window with a
           VLV response control
    """
    inst = topo.standalone
    base = vlv_entries['ou'].dn
    bad_requests = (
        ('beforeCount', {'before_count': -2}),
        ('afterCount', {'after_count': -2}),
        ('index', {'offset': -1}),
        ('contentCount', {'content_count': -1}),
    )
    for name, overrides in bad_requests:
        log.info('Sending VLV request with a negative %s', name)
        with pytest.raises(ldap.UNAVAILABLE_CRITICAL_EXTENSION):
            vlv_by_index(inst, base, **overrides)
        # The rejected request must not take the server down with it.
        assert len(vlv_entries['users'].list()) == USER_COUNT
    rtype, rdata, rmsgid, rctrls = vlv_by_index(inst, base, criticality=False,
                                                before_count=-2)
    assert len(rdata) == USER_COUNT
    # Valid values must keep working; offset 1 is the first entry, so
    # the window cannot start before it.
    rtype, rdata, rmsgid, rctrls = vlv_by_index(inst, base, before_count=1,
                                                after_count=1, offset=1,
                                                content_count=USER_COUNT)
    assert len(rdata) == 2
    vlv_response = [ctrl for ctrl in rctrls
                    if ctrl.controlType == VLVResponseControl.controlType]
    assert vlv_response
    assert vlv_response[0].content_count == USER_COUNT
