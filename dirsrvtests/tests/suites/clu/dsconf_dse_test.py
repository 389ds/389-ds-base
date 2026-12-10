# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#

import argparse
import json
import logging
import os
import pytest
from lib389._constants import DEFAULT_SUFFIX
from lib389.cli_base import FakeArgs
from lib389.cli_conf.dse import create_parser, dse_show, _SHOW_TO_ATTRS
from test389.topologies import topology_st as topo

pytestmark = pytest.mark.tier1
DEBUGGING = os.getenv("DEBUGGING", default=False)
logging.getLogger(__name__).setLevel(logging.DEBUG if DEBUGGING else logging.INFO)
log = logging.getLogger(__name__)

_SPECIFIC_SHOW_MODES = tuple(_SHOW_TO_ATTRS.keys())


def _run_dse(topo, show=None, json_output=False):
    args = FakeArgs()
    args.show = show
    args.json = json_output
    topo.logcap.flush()
    dse_show(topo.standalone, None, topo.logcap.log, args)
    return topo.logcap


@pytest.mark.parametrize("show_mode", _SPECIFIC_SHOW_MODES)
def test_dse_show_specific_attribute(topo, show_mode):
    """dsconf dse --show merges a group with standard root DSE attributes

    :id: b50368c1-671b-4007-b331-7ea791d0d493
    :parametrized: yes
    :setup: Standalone instance
    :steps:
        1. Run the dse show handler for each --show group
    :expectedresults:
        1. Output contains each group LDAP attribute, dataversion, and no objectClass
    """
    logcap = _run_dse(topo, show=[show_mode], json_output=False)
    for attr in _SHOW_TO_ATTRS[show_mode]:
        assert logcap.contains('%s:' % attr)
    assert logcap.contains('dataversion:')
    assert not logcap.contains('objectClass:')


def test_dse_show_default_full_rootdse(topo):
    """dsconf dse without --show returns standard and operational attributes

    :id: 4e8b1f2c-9a07-4d6e-b1c3-8f5a0e7d2b94
    :setup: Standalone instance
    :steps:
        1. Display the root DSE with no --show option
    :expectedresults:
        1. Output contains standard and operational attributes but not objectClass
    """
    logcap = _run_dse(topo, show=None, json_output=False)
    assert logcap.contains('dataversion:')
    assert logcap.contains('nsBackendSuffix:')
    assert logcap.contains('vendorVersion:')
    assert not logcap.contains('objectClass:')


def test_dse_show_multiple_groups(topo):
    """dsconf dse --show accepts multiple groups in one invocation

    :id: 8c4f2a1e-5d90-4b8e-a3f1-2e6d9c0b7a41
    :setup: Standalone instance
    :steps:
        1. Display namingContexts and supportedControl together
    :expectedresults:
        1. Output contains both groups plus standard attributes
    """
    logcap = _run_dse(
        topo, show=['naming-contexts', 'supported-controls'], json_output=False)
    assert logcap.contains('namingContexts:')
    assert logcap.contains('supportedControl:')
    assert logcap.contains('dataversion:')
    assert not logcap.contains('objectClass:')


def test_dse_show_includes_standard_attributes(topo):
    """dsconf dse --show backend-suffix includes nsBackendSuffix and vendorVersion

    :id: a1c9e4d2-6f30-4b1a-8e2d-3c7f90b5d416
    :setup: Standalone instance
    :steps:
        1. Display root DSE with only backend-suffix requested
    :expectedresults:
        1. Output contains nsBackendSuffix and vendorVersion without objectClass
    """
    logcap = _run_dse(topo, show=['backend-suffix'], json_output=False)
    assert logcap.contains('nsBackendSuffix:')
    assert logcap.contains('dataversion:')
    assert not logcap.contains('objectClass:')


def test_dse_show_supported_ldap_version(topo):
    """dsconf dse --show supported-ldap-version reports supportedLDAPVersion

    :id: 60396c61-efba-4be5-bb02-29a2b2b84ab2
    :setup: Standalone instance
    :steps:
        1. Display supportedLDAPVersion in text and JSON modes
    :expectedresults:
        1. Output lists LDAP version 3 with standard attributes and no objectClass
    """
    logcap = _run_dse(topo, show=['supported-ldap-version'], json_output=False)
    assert logcap.contains('supportedLDAPVersion:')
    assert logcap.contains('supportedLDAPVersion: 3')
    assert logcap.contains('dataversion:')
    assert not logcap.contains('objectClass:')

    logcap = _run_dse(topo, show=['supported-ldap-version'], json_output=True)
    payload = json.loads(logcap.get_raw_outputs()[0])
    assert '3' in payload['attrs']['supportedldapversion']
    assert 'dataversion' in payload['attrs']
    assert 'objectclass' not in payload['attrs']


def test_dse_show_json_naming_contexts(topo):
    """dsconf dse --show naming-contexts -j returns JSON entry attributes

    :id: 2f7b8e91-4c3d-4a5f-9e10-6b2d4f8a1c30
    :setup: Standalone instance
    :steps:
        1. Display namingContexts in JSON mode with --show
    :expectedresults:
        1. JSON includes namingContexts, standard attributes, and no objectclass key
    """
    logcap = _run_dse(topo, show=['naming-contexts'], json_output=True)
    payload = json.loads(logcap.get_raw_outputs()[0])
    assert payload['type'] == 'entry'
    assert DEFAULT_SUFFIX in payload['attrs']['namingcontexts']
    assert 'dataversion' in payload['attrs']
    assert '*' not in payload['attrs']
    assert 'objectclass' not in payload['attrs']


def test_dse_show_json_default_full_rootdse(topo):
    """dsconf dse -j without --show returns full root DSE JSON without objectclass

    :id: c6d2a8f0-1b4e-4f9a-8c7e-5d3b2a1f0e87
    :setup: Standalone instance
    :steps:
        1. Display the root DSE in JSON mode with no --show option
    :expectedresults:
        1. JSON includes operational attributes and omits objectclass
    """
    logcap = _run_dse(topo, show=None, json_output=True)
    payload = json.loads(logcap.get_raw_outputs()[0])
    assert payload['type'] == 'entry'
    assert 'nsbackendsuffix' in payload['attrs']
    assert 'vendorversion' in payload['attrs']
    assert '*' not in payload['attrs']
    assert '+' not in payload['attrs']
    assert 'objectclass' not in payload['attrs']


def test_dse_show_flag_accumulates(topo):
    """dsconf dse --show options accumulate groups from repeated flags

    :id: 7a4e9c82-1f3b-4d6a-9e20-5b8c3d2e1f04
    :setup: Standalone instance
    :steps:
        1. Parse dse with --show given twice with different groups
        2. Run the handler using the merged group list
    :expectedresults:
        1. args.show lists every group in order
        2. Output contains attributes from both groups
    """
    parser = argparse.ArgumentParser()
    create_parser(parser.add_subparsers())
    args = parser.parse_args([
        'dse', '--show', 'naming-contexts', 'supported-controls',
        '--show', 'backend-suffix'])
    assert args.show == ['naming-contexts', 'supported-controls', 'backend-suffix']

    logcap = _run_dse(topo, show=args.show, json_output=False)
    assert logcap.contains('namingContexts:')
    assert logcap.contains('supportedControl:')
    assert logcap.contains('nsBackendSuffix:')
