# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#

"""MemberOf handling of incomplete searches and failed transactional fixup."""

import logging
import os

import ldap
import pytest

from lib389._constants import DEFAULT_SUFFIX
from lib389.backend import Backends, DatabaseConfig
from lib389.idm.group import Groups
from lib389.idm.organizationalunit import OrganizationalUnits
from lib389.idm.user import UserAccounts
from lib389.plugins import MemberOfPlugin
from test389.topologies import topology_st as topo_st


pytestmark = pytest.mark.tier1
DEBUGGING = os.getenv("DEBUGGING", default=False)
logging.getLogger(__name__).setLevel(logging.DEBUG if DEBUGGING else logging.INFO)
log = logging.getLogger(__name__)


def _configure_memberof(inst, exclude=None):
    plugin = MemberOfPlugin(inst)
    plugin.replace_many(
        ("nsslapd-pluginEnabled", "on"),
        ("nsslapd-pluginType", "betxnpostoperation"),
        ("memberOfGroupAttr", "member"),
        ("memberOfAttr", "memberOf"),
        ("memberOfAllBackends", "on"),
        ("memberOfDeferredUpdate", "off"),
        ("memberOfSpecificGroupOC", "groupOfNames"),
        ("memberOfSpecificGroupFilter", []),
        ("memberOfExcludeSpecificGroupFilter", []),
        ("memberOfEntryScope", [DEFAULT_SUFFIX] if exclude else []),
        ("memberOfEntryScopeExcludeSubtree", [exclude] if exclude else []),
    )
    inst.restart()
    return plugin


def _create_nested_backend(inst, name):
    suffix = "ou={},{}".format(name, DEFAULT_SUFFIX)
    backend = Backends(inst).create(properties={
        "cn": name,
        "nsslapd-suffix": suffix,
        "parent": DEFAULT_SUFFIX,
    })
    OrganizationalUnits(inst, DEFAULT_SUFFIX).create(properties={"ou": name})
    OrganizationalUnits(inst, suffix).create(properties={"ou": "People"})
    OrganizationalUnits(inst, suffix).create(properties={"ou": "Groups"})
    return backend, suffix


def _create_user(users, name, number):
    return users.create(properties={
        "uid": name,
        "cn": name,
        "sn": name,
        "uidNumber": str(number),
        "gidNumber": str(number),
        "homeDirectory": "/nonexistent/{}".format(name),
    })


def _memberships(user):
    return set(user.get_attr_vals_utf8_l("memberOf"))


def _nested_memberships(inst, name, number):
    backend, suffix = _create_nested_backend(inst, name)
    child_user = _create_user(UserAccounts(inst, suffix), name + "-user", number)
    parent_groups = Groups(inst, DEFAULT_SUFFIX)
    child_groups = Groups(inst, suffix)
    parent_group = parent_groups.create(properties={
        "cn": name + "-parent-group", "member": child_user.dn,
    })
    child_group = child_groups.create(properties={
        "cn": name + "-child-group", "member": child_user.dn,
    })
    expected = {parent_group.dn.lower(), child_group.dn.lower()}
    assert _memberships(child_user) == expected
    return backend, suffix, child_user, parent_group, child_group, expected


def test_excluded_child_does_not_fail_parent_update(topo_st):
    """An excluded child backend cannot fail a parent membership update

    :id: b7e41878-af7e-42f6-bdd5-7f58e6a1ef3e
    :setup: Standalone server with transactional MemberOf and nested backends
    :steps:
        1. Create a parent user and an excluded child with 101 groups referring to it
        2. Require indexed internal searches in the child and enable MemberOf
        3. Add the user to a group in the parent backend
    :expectedresults:
        1. The child memberships are outside MemberOf scope
        2. The child rejects a membership search that reaches it
        3. The parent update succeeds and records only the parent group
    """
    inst = topo_st.standalone
    plugin = MemberOfPlugin(inst)
    plugin.disable()
    inst.restart()

    parent_ou = OrganizationalUnits(inst, DEFAULT_SUFFIX).create(
        properties={"ou": "memberof-excluded-search"})
    user = _create_user(UserAccounts(inst, parent_ou.dn, rdn=None),
                        "excluded-search-user", 24001)
    child_backend, child_suffix = _create_nested_backend(
        inst, "memberof-excluded-child")
    child_groups = Groups(inst, child_suffix)
    for number in range(101):
        child_groups.create(properties={
            "cn": "excluded-child-group-{:03d}".format(number),
            "member": user.dn,
        })

    DatabaseConfig(inst).set([("nsslapd-idlistscanlimit", "100")])
    child_backend.set("nsslapd-require-internalop-index", "on")
    _configure_memberof(inst, exclude=child_suffix)
    parent_group = Groups(inst, parent_ou.dn, rdn=None).create(
        properties={"cn": "included-parent-group"})

    parent_group.add_member(user.dn)
    assert parent_group.is_member(user.dn)
    assert _memberships(user) == {parent_group.dn.lower()}


def test_required_parent_failure_aborts_fixup(topo_st):
    """Fixup preserves memberships when a required parent is unavailable

    :id: 41953eb8-a9b3-492a-86f5-859a7ebba671
    :setup: Standalone server with transactional MemberOf and nested backends
    :steps:
        1. Create a child user in groups from both the parent and child backends
        2. Disable the parent mapping-tree node
        3. Run explicit fixup for the child user
    :expectedresults:
        1. The user contains both memberOf values
        2. The parent membership cannot be calculated completely
        3. Fixup reports failure and preserves both values
    """
    inst = topo_st.standalone
    _configure_memberof(inst)
    child_backend, child_suffix, user, parent_group, child_group, expected = \
        _nested_memberships(inst, "memberof-required-fixup", 24002)
    parent_backend = Backends(inst).get(DEFAULT_SUFFIX)
    parent_backend.disable()
    rc = None
    actual = set()
    child_present = False
    try:
        task = MemberOfPlugin(inst).fixup(child_suffix, "(uid={})".format(
            user.get_attr_val_utf8("uid")))
        task.wait(timeout=30)
        rc = task.get_exit_code()
        actual = _memberships(user)
        log.info("required parent fixup exit=%s memberships=%s", rc, actual)
        child_present = child_group.is_member(user.dn)
    finally:
        parent_backend.enable()
        inst.restart()
    assert rc == 1
    assert actual == expected
    assert child_present
    assert parent_group.is_member(user.dn)
    assert _memberships(user) == expected


def test_required_parent_failure_aborts_group_update(topo_st):
    """A group update fails when a required membership backend is unavailable

    :id: f2a91ff6-13b9-4fd5-a407-46ef615e4548
    :setup: Standalone server with transactional MemberOf and nested backends
    :steps:
        1. Create a child user in groups from both the parent and child backends
        2. Disable the parent mapping-tree node
        3. Remove the user from its child group
    :expectedresults:
        1. The user contains both memberOf values
        2. The parent membership cannot be calculated completely
        3. The update fails and rolls back both the group and memberOf changes
    """
    inst = topo_st.standalone
    _configure_memberof(inst)
    child_backend, child_suffix, user, parent_group, child_group, expected = \
        _nested_memberships(inst, "memberof-required-update", 24003)
    parent_backend = Backends(inst).get(DEFAULT_SUFFIX)
    parent_backend.disable()
    error = None
    actual = set()
    child_present = False
    try:
        try:
            child_group.remove_member(user.dn)
        except ldap.OPERATIONS_ERROR as exc:
            error = exc
        actual = _memberships(user)
        log.info("required parent update error=%r memberships=%s", error, actual)
        child_present = child_group.is_member(user.dn)
    finally:
        parent_backend.enable()
        inst.restart()
    assert error is not None
    assert child_present
    assert child_group.is_member(user.dn)
    assert parent_group.is_member(user.dn)
    assert actual == expected
    assert _memberships(user) == expected


def test_failed_fixup_keeps_cache_and_storage_consistent(topo_st):
    """A failed transactional fixup leaves cache and storage consistent

    :id: 00548b00-7752-4c4e-9382-12c82e73e8b1
    :setup: Standalone server with transactional MemberOf
    :steps:
        1. With MemberOf disabled, create users belonging to one and 101 groups
        2. Require indexed internal searches and run one fixup for both users
        3. Read their memberships before and after restart
    :expectedresults:
        1. Both users initially lack memberOf
        2. Fixup repairs the first user, rejects the second search and reports failure
        3. The successful repair remains consistent in cache and storage
    """
    inst = topo_st.standalone
    plugin = MemberOfPlugin(inst)
    plugin.disable()
    inst.restart()

    users = UserAccounts(inst, DEFAULT_SUFFIX)
    groups = Groups(inst, DEFAULT_SUFFIX)
    first = users.create_test_user(uid=24004)
    second = users.create_test_user(uid=24005)
    first_group = groups.create(properties={
        "cn": "fixup-first", "member": first.dn})
    for number in range(101):
        groups.create(properties={
            "cn": "fixup-second-{:03d}".format(number),
            "member": second.dn,
        })

    DatabaseConfig(inst).set([("nsslapd-idlistscanlimit", "100")])
    Backends(inst).get(DEFAULT_SUFFIX).set(
        "nsslapd-require-internalop-index", "on")
    _configure_memberof(inst)
    assert [_memberships(first), _memberships(second)] == [set(), set()]

    task = plugin.fixup(DEFAULT_SUFFIX,
                        "(|(uid=test_user_24004)(uid=test_user_24005))")
    task.wait(timeout=30)
    rc = task.get_exit_code()
    status = task.status()
    cached = [_memberships(first), _memberships(second)]
    rejected = inst.ds_error_log.match(
        ".*Internal unindexed search:.*test_user_24005.*")
    log.info("fixup exit=%s status=%s cached=%s rejected=%s",
             rc, status, cached, rejected)
    inst.restart()
    stored = [_memberships(first), _memberships(second)]
    log.info("fixup memberships after restart=%s", stored)

    assert rejected
    assert rc == 53
    assert "processed 1 entries" in status
    assert cached == stored
    assert cached == [{first_group.dn.lower()}, set()]
