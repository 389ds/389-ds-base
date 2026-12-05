# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#
import ldap
import logging
import os
import pytest
from lib389._constants import *
from lib389._mapped_object import DSLdapObject
from lib389.dseldif import DSEldif
from lib389.plugins import AttributeUniquenessPlugin
from test389.topologies import topology_st as topo

pytestmark = pytest.mark.tier1

DEBUGGING = os.getenv("DEBUGGING", default=False)
if DEBUGGING:
    logging.getLogger(__name__).setLevel(logging.DEBUG)
else:
    logging.getLogger(__name__).setLevel(logging.INFO)
log = logging.getLogger(__name__)

PLUGIN_BASE_DN = "cn=plugins,cn=config"
ROGUE_PLUGIN_DN = "cn=rogue-plugin,cn=config"
VALID_PLUGIN_DN = f"cn=dn-validation-plugin,{PLUGIN_BASE_DN}"


@pytest.fixture(scope="function")
def created_plugin(topo, request):
    """Create a disabled plugin under the plugin base and delete it afterwards"""
    plugin = AttributeUniquenessPlugin(topo.standalone, dn=VALID_PLUGIN_DN)
    plugin.create(properties={'cn': 'dn-validation-plugin'})

    def fin():
        if DEBUGGING:
            return
        if plugin.exists():
            plugin.delete()

    request.addfinalizer(fin)
    return plugin


@pytest.fixture(scope="function")
def rogue_plugin_entry(topo, request):
    """Store a plugin entry outside the plugin base in dse.ldif and remove it afterwards"""
    inst = topo.standalone
    entry = DSLdapObject(inst, dn=ROGUE_PLUGIN_DN)
    # DSLdapObject is protected by default because it can point at any entry.
    entry._protected = False

    def fin():
        # Never leave the module topology with a stopped server.
        if not inst.status():
            inst.start()
        if DEBUGGING:
            return
        if entry.exists():
            entry.delete()

    request.addfinalizer(fin)

    inst.stop()
    DSEldif(inst).add_entry([
        f"dn: {ROGUE_PLUGIN_DN}\n",
        "objectClass: top\n",
        "objectClass: nsSlapdPlugin\n",
        "cn: rogue-plugin\n",
        "nsslapd-pluginType: betxnpreoperation\n",
        "nsslapd-pluginPath: libattr-unique-plugin\n",
        "nsslapd-pluginInitFunc: rogue_plugin_init_does_not_exist\n",
        "nsslapd-pluginEnabled: on\n",
        "nsslapd-pluginId: rogue-plugin\n",
        "nsslapd-pluginVersion: none\n",
        "nsslapd-pluginVendor: 389 Project\n",
        "nsslapd-pluginDescription: plugin entry outside the plugin base\n",
        "\n",
    ])
    inst.start()

    return inst


def test_add_plugin_outside_plugin_base(topo):
    """A plugin entry outside cn=plugins,cn=config is rejected

    :id: 35847edc-abaf-429b-840c-0fc45928646a
    :setup: Standalone instance
    :steps:
        1. Add an nsSlapdPlugin entry under cn=config but outside cn=plugins,cn=config
        2. Verify the entry was not created
        3. Verify the server is still running
    :expectedresults:
        1. The add fails with unwilling to perform
        2. The entry does not exist
        3. The server is healthy
    """
    inst = topo.standalone
    plugin = AttributeUniquenessPlugin(inst, dn=ROGUE_PLUGIN_DN)

    with pytest.raises(ldap.UNWILLING_TO_PERFORM) as e:
        plugin.create(properties={'cn': 'rogue-plugin'})
    assert "must be under" in e.value.args[0]["info"]

    assert not plugin.exists()
    assert inst.status()


def test_add_plugin_under_plugin_base(created_plugin):
    """A plugin entry under cn=plugins,cn=config is still accepted

    :id: 2cb75480-c383-4e81-a617-39b375071222
    :setup: Standalone instance with a disabled plugin entry created under the plugin base
    :steps:
        1. Verify the plugin entry exists
    :expectedresults:
        1. The entry exists
    """
    assert created_plugin.exists()
    assert created_plugin.get_attr_val_utf8("nsslapd-pluginEnabled") == "off"


def test_startup_ignores_plugin_outside_plugin_base(rogue_plugin_entry):
    """A plugin entry outside cn=plugins,cn=config in dse.ldif is not loaded

    :id: 64015ffb-1546-465e-8edd-5d70bb03e271
    :setup: Standalone instance whose dse.ldif contains a plugin entry outside the plugin subtree
    :steps:
        1. Verify the server started with the rogue entry in dse.ldif
        2. Verify the entry is kept as inert configuration
        3. Verify the plugin loader never tried to initialize the entry
    :expectedresults:
        1. The server is healthy
        2. The entry exists
        3. The init function is never mentioned in the error log
    """
    inst = rogue_plugin_entry

    assert inst.status()
    assert DSLdapObject(inst, dn=ROGUE_PLUGIN_DN).exists()
    assert not inst.ds_error_log.match(".*rogue_plugin_init_does_not_exist.*")
