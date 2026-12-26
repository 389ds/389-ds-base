# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
"""Regression test for the COS cache rebuild-notify race.

Modeled on dirsrvtests/tests/suites/config/config_test.py::test_ignore_virtual_attrs,
which adds a cosTemplate/cosPointer providing the postalcode virtual attribute and
checks it is returned.

The COS cache is rebuilt asynchronously by the cos-cache thread
(cos_cache_wait_on_change -> cos_cache_creation_lock). The thread released
change_lock while rebuilding and only cleared cos_cache_notify_flag AFTER the
rebuild, so a cos_cache_change_notify arriving during a rebuild was discarded and
the just-added definition was left out of the cache indefinitely -- until some
later, unrelated change happened to wake the thread again. The virtual attribute
then never appeared on reads within any reasonable window.

The cache is eventually-consistent by design, so this test asserts the attribute
becomes visible within a short bound (not synchronously on the very first read):
with the notification lost, it never appears within the bound; with the fix it
appears promptly. Each iteration uses a distinct value and a distinct, freshly
created definition, and deletes them afterwards, so a stale/lingering cache entry
from a previous iteration cannot satisfy the assertion and each add exercises the
(near-)empty-cache first-definition rebuild path.

Note: this is a best-effort, probabilistic reproduction of a timing race. From
client operations the test cannot force the change notification to arrive while a
rebuild is in progress, so on timings where the rebuild completes before (or
includes) the definition it may pass even against an unfixed server. It is a
bounded-visibility check, not a deterministic reproduction of the lost
notification.
"""
import logging
import os
import time
import pytest

from lib389._constants import DEFAULT_SUFFIX
from lib389.cos import CosPointerDefinitions, CosTemplates
from lib389.idm.user import UserAccounts, TEST_USER_PROPERTIES
from test389.topologies import topology_st as topo

pytestmark = pytest.mark.tier1

DEBUGGING = os.getenv("DEBUGGING", default=False)
if DEBUGGING:
    logging.getLogger(__name__).setLevel(logging.DEBUG)
else:
    logging.getLogger(__name__).setLevel(logging.INFO)
log = logging.getLogger(__name__)

# Seconds the async rebuild is allowed to publish the attribute. The lost-notify
# bug left it absent indefinitely, so any modest bound distinguishes broken from
# fixed without being timing-fragile.
VISIBILITY_TIMEOUT = 10


def _wait_postalcode(user, expected):
    """Poll the user entry until postalcode == expected, reading the attribute
    directly (so the read under test is the one asserted on). Return the elapsed
    seconds at which it first appeared, or None if it never did within the bound."""
    start = time.time()
    while True:
        vals = user.get_attr_vals_utf8('postalcode')
        if expected in vals:
            return time.time() - start
        if time.time() - start >= VISIBILITY_TIMEOUT:
            return None
        time.sleep(0.05)


def test_cos_vattr_visible_after_add(topo):
    """A COS virtual attribute must become visible within a short bound right after
    its definition is added, exercising the (near-)empty-cache first-definition
    rebuild path repeatedly.

    :id: b91ee528-c4c3-418d-a917-180360facb5a
    :setup: Standalone instance
    :steps:
        1. Set nsslapd-ignore-virtual-attrs to off so virtual attributes are evaluated
        2. For several iterations on an otherwise COS-free suffix, each with a
           distinct postalcode value and distinct definition entries:
           a. Add a cosTemplate (postalcode) and a cosPointer definition for it
           b. Add a test user and read postalcode back
           c. Assert the value becomes visible within VISIBILITY_TIMEOUT
           d. Delete the user, definition and template to empty the COS cache again
        3. Restore nsslapd-ignore-virtual-attrs to its original value
    :expectedresults:
        1. Success
        2. The postalcode virtual attribute becomes visible within the bound every time
        3. Success
    """
    st = topo.standalone
    orig_ignore = st.config.get_attr_val_utf8('nsslapd-ignore-virtual-attrs')
    st.config.set('nsslapd-ignore-virtual-attrs', 'off')

    templates = CosTemplates(st, DEFAULT_SUFFIX, 'ou=People')
    definitions = CosPointerDefinitions(st, DEFAULT_SUFFIX, 'ou=People')
    users = UserAccounts(st, DEFAULT_SUFFIX)

    try:
        for i in range(5):
            value = str(10100 + i)  # distinct per iteration: a stale cache cannot match
            tname = 'cosTemplateRace%d' % i
            template = templates.create(properties={
                'cn': tname,
                'postalcode': value,
            })
            definition = definitions.create(properties={
                'cn': 'cosPointerRace%d' % i,
                'description': 'cosPointer race %d' % i,
                'cosTemplateDn': 'cn=%s,ou=People,%s' % (tname, DEFAULT_SUFFIX),
                'cosAttribute': 'postalcode',
            })
            uid = 'cosraceuser%d' % i
            user_props = dict(TEST_USER_PROPERTIES)
            user_props.update({'uid': uid, 'cn': uid, 'sn': uid,
                               'uidNumber': str(1001 + i), 'gidNumber': str(2001 + i),
                               'homeDirectory': '/home/%s' % uid})
            user = users.create(properties=user_props)

            elapsed = _wait_postalcode(user, value)
            assert elapsed is not None, \
                ("postalcode %s never became visible within %ds (iteration %d) - "
                 "the COS rebuild notification was lost"
                 % (value, VISIBILITY_TIMEOUT, i))
            log.info("iteration %d: postalcode %s visible after %.3fs", i, value, elapsed)

            user.delete()
            definition.delete()
            template.delete()
    finally:
        st.config.set('nsslapd-ignore-virtual-attrs', orig_ignore or 'on')
