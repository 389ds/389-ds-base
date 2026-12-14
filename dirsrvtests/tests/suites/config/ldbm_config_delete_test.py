# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#
import pytest
import ldap
import logging
import os

from lib389._constants import DEFAULT_SUFFIX
from lib389.backend import Backends
from lib389.config import BDB_LDBMConfig, LMDB_LDBMConfig
from lib389.idm.domain import Domain
from lib389.utils import get_default_db_lib
from test389.topologies import topology_st

pytestmark = pytest.mark.tier1

DEBUGGING = os.getenv("DEBUGGING", default=False)
if DEBUGGING:
    logging.getLogger(__name__).setLevel(logging.DEBUG)
else:
    logging.getLogger(__name__).setLevel(logging.INFO)
log = logging.getLogger(__name__)

CACHESIZE = '1048576'
MIN_CACHESIZE = '512000'


@pytest.fixture(scope="function")
def config_ldbm(topology_st):
    """Database-specific LDBM config entry of the standalone instance"""
    if get_default_db_lib() == "bdb":
        return BDB_LDBMConfig(topology_st.standalone)
    return LMDB_LDBMConfig(topology_st.standalone)


@pytest.fixture(scope="function")
def backend(topology_st):
    """Backend config entry of the standalone instance"""
    return Backends(topology_st.standalone).get('userRoot')


def test_delete_add_cachememsize_with_autotuning(topology_st, config_ldbm, backend):
    """Delete and add nsslapd-cachememsize in a single modify while cache autotuning is enabled

    :id: 7bcddfa9-ea2f-40e9-9f03-bf5e5d847ecf
    :setup: Standalone instance with cache autotuning enabled
    :steps:
        1. Enable cache autotuning on the database config entry
        2. Delete nsslapd-cachememsize and add a new value in a single
           modify operation on the backend config entry
        3. Check that the server is still responding
    :expectedresults:
        1. Autotuning is enabled
        2. The modify operation is rejected
        3. The server is responding
    """
    log.info("Enabling cache autotuning on the database config entry")
    config_ldbm.set('nsslapd-cache-autosize', '10')

    log.info("Deleting and adding nsslapd-cachememsize in a single modify operation")
    with pytest.raises(ldap.UNWILLING_TO_PERFORM):
        backend.apply_mods([(ldap.MOD_DELETE, 'nsslapd-cachememsize'),
                            (ldap.MOD_ADD, 'nsslapd-cachememsize', CACHESIZE)])

    log.info("Checking the server is still responding")
    assert Domain(topology_st.standalone, DEFAULT_SUFFIX).exists(), \
        "The server is not responding after the rejected modify operation"



def test_delete_add_cachememsize(topology_st, config_ldbm, backend):
    """Delete and add nsslapd-cachememsize in a single modify without crashing the server

    :id: d4b241ad-05b1-416f-a107-03a372ace208
    :setup: Standalone instance with cache autotuning disabled
    :steps:
        1. Disable cache autotuning on the database config entry
        2. Delete nsslapd-cachememsize and add a new value in a single
           modify operation on the backend config entry
        3. Check the cache size and that the server is responding
        4. Replace nsslapd-cachememsize with a value below the minimal size
        5. Check the cache size and that the server is responding
    :expectedresults:
        1. Autotuning is disabled
        2. The modify operation succeeds
        3. The cache size is updated and the server is responding
        4. The modify operation succeeds
        5. The cache size is raised to the minimal size and the server is responding
    """
    log.info("Disabling cache autotuning on the database config entry")
    config_ldbm.set('nsslapd-cache-autosize', '0')

    log.info("Deleting and adding nsslapd-cachememsize in a single modify operation")
    backend.apply_mods([(ldap.MOD_DELETE, 'nsslapd-cachememsize'),
                        (ldap.MOD_ADD, 'nsslapd-cachememsize', CACHESIZE)])

    log.info("Checking the cache size and that the server is responding")
    assert backend.get_attr_val_utf8('nsslapd-cachememsize') == CACHESIZE
    assert topology_st.standalone.status(), "The server is not responding after the modify operation"

    log.info("Replacing nsslapd-cachememsize with a value below the minimal size")
    backend.replace('nsslapd-cachememsize', '1')

    log.info("Checking the cache size and that the server is responding")
    assert backend.get_attr_val_utf8('nsslapd-cachememsize') == MIN_CACHESIZE
    assert Domain(topology_st.standalone, DEFAULT_SUFFIX).exists(), \
        "The server is not responding after the modify operation"


if __name__ == '__main__':
    # Run isolated
    # -s for DEBUG mode
    CURRENT_FILE = os.path.realpath(__file__)
    pytest.main(["-s", CURRENT_FILE])
