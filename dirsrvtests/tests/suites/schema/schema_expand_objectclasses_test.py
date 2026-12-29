# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#
import pytest
import logging
import os

from ldap.schema.models import AttributeType, ObjectClass

from lib389._constants import DEFAULT_SUFFIX
from lib389.idm.user import UserAccount, UserAccounts
from lib389.replica import ReplicationManager
from lib389.schema import OBJECT_MODEL_PARAMS, Schema
from test389.topologies import topology_m1c1

pytestmark = pytest.mark.tier1

DEBUGGING = os.getenv("DEBUGGING", default=False)
if DEBUGGING:
    logging.getLogger(__name__).setLevel(logging.DEBUG)
else:
    logging.getLogger(__name__).setLevel(logging.INFO)
log = logging.getLogger(__name__)


def test_schema_expand_objectclasses(topology_m1c1):
    """Check that objectclass values added by a replicated modify are not dropped on the consumer

    :id: 2bc78ee8-6222-4b9e-ba4c-622c28fda6f6
    :setup: Supplier and consumer instances
    :steps:
        1. Add a custom attribute type and custom objectclasses to the schema
           on both the supplier and the consumer
        2. Create a test user on the supplier
        3. Modify the user on the supplier by adding the custom objectclass
           and the custom attribute
        4. Wait for the modification to replicate to the consumer
        5. Compare the objectclass values of the user on the supplier
           and on the consumer
    :expectedresults:
        1. The schema elements are added on both instances
        2. The user is created
        3. The modification succeeds and the objectclass values are expanded
           with the intermediate superior class
        4. The modification is replicated
        5. The objectclass values are the same on the supplier and on the consumer
    """
    supplier = topology_m1c1.ms["supplier1"]
    consumer = topology_m1c1.cs["consumer1"]

    for instance in (supplier, consumer):
        log.info(f"Adding the custom schema elements to {instance.serverid}")
        schema = Schema(instance)
        at_params = OBJECT_MODEL_PARAMS[AttributeType].copy()
        at_params.update({
            'names': ('customManager',),
            'oid': '10.0.9.2342.19200300.100.1.1',
            'desc': 'DN of the manager of a customPerson',
            'equality': 'distinguishedNameMatch',
            'syntax': '1.3.6.1.4.1.1466.115.121.1.12',
            'x_origin': 'user defined',
        })
        schema.add_attributetype(at_params)

        intermediate_oc_params = OBJECT_MODEL_PARAMS[ObjectClass].copy()
        intermediate_oc_params.update({
            'names': ('customIntermediatePerson',),
            'oid': '1.3.6.1.4.1.4843.2.2',
            'desc': 'Intermediate class between customPerson and inetorgperson',
            'sup': ('inetorgperson',),
            'x_origin': 'user defined',
        })
        schema.add_objectclass(intermediate_oc_params)

        oc_params = OBJECT_MODEL_PARAMS[ObjectClass].copy()
        oc_params.update({
            'names': ('customPerson',),
            'oid': '1.3.6.1.4.1.4843.2.1',
            'desc': 'Custom person with a manager attribute',
            'sup': ('customIntermediatePerson',),
            'may': ('customManager',),
            'x_origin': 'user defined',
        })
        schema.add_objectclass(oc_params)

    log.info("Creating a test user on the supplier")
    users = UserAccounts(supplier, DEFAULT_SUFFIX)
    user = users.create(properties={
        'uid': 'testuser',
        'cn': 'testuser',
        'sn': 'user',
        'uidNumber': '1111212',
        'gidNumber': '1111212',
        'homeDirectory': '/home/testuser',
    })

    log.info("Adding the custom objectclass and the custom attribute to the user on the supplier")
    user.add_many(('objectclass', 'customPerson'),
                  ('customManager', 'cn=manager'))

    log.info("Waiting for the modification to replicate to the consumer")
    repl = ReplicationManager(DEFAULT_SUFFIX)
    repl.wait_for_replication(supplier, consumer)

    log.info("Comparing the objectclass values of the user on both instances")
    supplier_user = UserAccount(supplier, user.dn)
    consumer_user = UserAccount(consumer, user.dn)
    assert 'customIntermediatePerson' in consumer_user.get_attr_vals_utf8('objectClass')
    assert 'customPerson' in consumer_user.get_attr_vals_utf8('objectClass')
    assert set(supplier_user.get_attr_vals_utf8('objectClass')) == \
        set(consumer_user.get_attr_vals_utf8('objectClass'))


if __name__ == '__main__':
    # Run isolated
    # -s for DEBUG mode
    CURRENT_FILE = os.path.realpath(__file__)
    pytest.main(["-s", CURRENT_FILE])
