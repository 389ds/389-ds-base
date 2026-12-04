# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#
import glob
import logging
import os
import pytest
import ldap

from lib389._constants import DEFAULT_BENAME, DEFAULT_SUFFIX
from lib389.idm.group import Groups
from lib389.index import Index
from test389.topologies import topology_st

pytestmark = pytest.mark.tier1

DEBUGGING = os.getenv("DEBUGGING", default=False)
logging.getLogger(__name__).setLevel(logging.DEBUG if DEBUGGING else logging.INFO)
log = logging.getLogger(__name__)

CN_INDEX_DN = (
    f"cn=cn,cn=index,cn={DEFAULT_BENAME},cn=ldbm database,cn=plugins,cn=config"
)
# Seven repeated letters yield a stable 3-character sub key (default index
# uses 2 value chars plus '^' on begin / '$' on end — see attr_index_config).
GROUP_CN_WITH_SUB = "zzzzzzz"
GROUP_CN_WITHOUT_SUB = "aaaaaaa"
SUB_KEY_MARKER_Z = "zzz"
SUB_KEY_MARKER_A = "aaa"


def _cn_indexfile(inst):
    indexfile = os.path.join(inst.dbdir, DEFAULT_BENAME, "cn.db")
    for path in glob.glob("%s*" % indexfile):
        indexfile = path
    return indexfile


def _dbscan_cn_output(inst):
    """Run dbscan -A on the cn index (instance must be stopped)."""
    indexfile = _cn_indexfile(inst)
    return inst.dbscan(
        None, None, args=["-f", indexfile, "-A"], stopping=False
    ).decode()


def _substring_key_lines(output):
    return [line for line in output.splitlines() if line.startswith("KEY: *")]


def _equality_key_lines(output):
    return [line for line in output.splitlines() if line.startswith("KEY: =")]


def _new_substring_keys(previous_output, current_output):
    """Substring KEY lines present in current_output but not in previous_output."""
    before = set(_substring_key_lines(previous_output))
    after = set(_substring_key_lines(current_output))
    return after - before


def _substring_keys_with_marker(key_lines, marker):
    needle = marker.lower()
    return [line for line in key_lines if needle in line.lower()]



@pytest.fixture
def cn_index_sub(topology_st, request):
    """Ensure the cn index has substring indexing; restore after the test."""
    inst = topology_st.standalone
    index = Index(inst, CN_INDEX_DN)
    had_sub = "sub" in index.get_attr_vals_utf8_l("nsIndexType")
    if not had_sub:
        index.add("nsIndexType", "sub")

    created_groups = []

    def fin():
        for group in created_groups:
            try:
                group.delete()
            except ldap.NO_SUCH_OBJECT:
                pass
        if not had_sub:
            try:
                index.set("nsIndexType", "sub", action=ldap.MOD_DELETE)
            except (ldap.NO_SUCH_ATTRIBUTE, ldap.SERVER_DOWN):
                pass
        else:
            types = index.get_attr_vals_utf8_l("nsIndexType")
            if "sub" not in types:
                try:
                    index.add("nsIndexType", "sub")
                except (ldap.OBJECT_CLASS_VIOLATION, ldap.SERVER_DOWN):
                    pass

    request.addfinalizer(fin)
    return index, created_groups


def test_cn_indexmask_replace_after_remove_sub(topology_st, cn_index_sub):
    """After removing cn substring index config, new entries must not get sub keys.

    :id: 5aa0eb19-055a-43e8-b25c-e8392396fe2a
    :setup: Standalone instance with cn:sub index
    :steps:
        1. Record existing cn substring keys and add a group (cn=zzzzzzz)
        2. Confirm new substring keys contain the zzz sub key marker
        3. Remove nsIndexType: sub from the cn index configuration
        4. Add a second group (cn=aaaaaaa)
        5. Scan the cn index with dbscan
    :expectedresults:
        1. Success
        2. At least one new KEY: * line contains zzz
        3. Success
        4. Success
        5. No new KEY: * lines contain aaa; equality keys exist for the second group
    """
    inst = topology_st.standalone
    if not inst.is_dbi_supported():
        pytest.skip("This test requires that dbscan supports -A")

    cn_index, created_groups = cn_index_sub
    groups = Groups(inst, DEFAULT_SUFFIX)

    baseline = _dbscan_cn_output(inst)

    log.info("Adding first group (cn=%s)", GROUP_CN_WITH_SUB)
    created_groups.append(
        groups.create(properties={"cn": GROUP_CN_WITH_SUB})
    )

    after_g1 = _dbscan_cn_output(inst)
    g1_sub = _substring_keys_with_marker(
        _new_substring_keys(baseline, after_g1), SUB_KEY_MARKER_Z
    )
    log.info("New zzz substring keys for group1: %s", g1_sub)
    assert g1_sub, (
        "Expected new cn substring keys containing %r after adding %s"
        % (SUB_KEY_MARKER_Z, GROUP_CN_WITH_SUB)
    )

    log.info("Removing substring index type from cn")
    cn_index.set("nsIndexType", "sub", action=ldap.MOD_DELETE)
    assert "sub" not in cn_index.get_attr_vals_utf8_l("nsIndexType")

    before_g2 = _dbscan_cn_output(inst)

    log.info("Adding second group (cn=%s)", GROUP_CN_WITHOUT_SUB)
    created_groups.append(
        groups.create(properties={"cn": GROUP_CN_WITHOUT_SUB})
    )

    after_g2 = _dbscan_cn_output(inst)
    g2_sub = _substring_keys_with_marker(
        _new_substring_keys(before_g2, after_g2), SUB_KEY_MARKER_A
    )
    log.info("New aaa substring keys for group2: %s", g2_sub)
    assert not g2_sub, (
        "cn index must not gain substring keys containing %r after sub was "
        "removed; new keys: %s" % (SUB_KEY_MARKER_A, g2_sub)
    )

    cn_lower = GROUP_CN_WITHOUT_SUB.lower()
    all_eq_g2 = [
        line for line in _equality_key_lines(after_g2)
        if cn_lower in line.lower()
    ]
    log.info("Equality keys for group2: %s", all_eq_g2)
    assert all_eq_g2, (
        "Expected cn equality index keys for the second group (indexing still active)"
    )


def test_cn_sub_reenable_in_place_requires_reindex(topology_st, cn_index_sub):
    """Re-adding cn:sub via MODIFY keeps eq and blocks sub until reindex.

    :id: 64a8dcc0-850a-4b3f-8465-6d1e779524dc
    :setup: Standalone instance with cn index including sub
    :steps:
        1. Remove nsIndexType: sub, then add a group (cn=aaaaaaa)
        2. Re-add nsIndexType: sub without reindexing
        3. Add a group (cn=bbbbbbb)
        4. Scan the cn index with dbscan
    :expectedresults:
        1. Success; group has equality keys, no new aaa substring keys
        2. Success
        3. Success
        4. Group bbbbbbb has equality keys; no new bbb substring keys until reindex
    """
    inst = topology_st.standalone
    if not inst.is_dbi_supported():
        pytest.skip("This test requires that dbscan supports -A")

    cn_index, created_groups = cn_index_sub
    groups = Groups(inst, DEFAULT_SUFFIX)
    group_a = "aaaaaaa"
    group_b = "bbbbbbb"

    log.info("Removing substring index type from cn")
    cn_index.set("nsIndexType", "sub", action=ldap.MOD_DELETE)

    log.info("Adding group (cn=%s) without substring indexing", group_a)
    created_groups.append(groups.create(properties={"cn": group_a}))
    before_readd = _dbscan_cn_output(inst)
    eq_a = [
        line for line in _equality_key_lines(before_readd)
        if group_a in line.lower()
    ]
    assert eq_a, "equality indexing must remain available without sub"

    log.info("Re-adding substring index type (no reindex)")
    cn_index.add("nsIndexType", "sub")
    assert "sub" in cn_index.get_attr_vals_utf8_l("nsIndexType")

    log.info("Adding group (cn=%s) after sub re-enabled", group_b)
    created_groups.append(groups.create(properties={"cn": group_b}))
    after_readd = _dbscan_cn_output(inst)

    eq_b = [
        line for line in _equality_key_lines(after_readd)
        if group_b in line.lower()
    ]
    assert eq_b, "equality indexing must work while substring index is pending rebuild"

    bbb_sub = _substring_keys_with_marker(
        _new_substring_keys(before_readd, after_readd), "bbb"
    )
    assert not bbb_sub, (
        "substring keys for %s must not be written until reindex completes; "
        "found: %s" % (group_b, bbb_sub)
    )
