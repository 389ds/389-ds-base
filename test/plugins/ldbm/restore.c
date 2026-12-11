/** BEGIN COPYRIGHT BLOCK
 * Copyright (C) 2026 Red Hat, Inc.
 * All rights reserved.
 *
 * License: GPL (version 3 or any later version).
 * See LICENSE for details.
 * END COPYRIGHT BLOCK **/

#include "../../test_slapd.h"
#include "back-ldbm/back-ldbm.h"

int ldbm_instance_modify_config_entry_callback(Slapi_PBlock *, Slapi_Entry *, Slapi_Entry *,
                                               int *, char *, void *);

void
test_ldbm_restore_rollback_readonly(void **state __attribute__((unused)))
{
    Slapi_Backend backend = {.be_readonly = 1, .be_lock = slapi_new_rwlock()};
    ldbm_instance first = {.inst_be = &backend, .inst_config_mutex = PR_NewLock()};
    ldbm_instance second = {.inst_name = "second", .inst_config_mutex = PR_NewLock()};
    struct ldbminfo li = {.li_instance_set = objset_new(NULL)};
    Object *first_obj = object_new(&first, NULL);
    Object *second_obj = object_new(&second, NULL);
    Slapi_PBlock *pb = slapi_pblock_new();
    Slapi_Mods mods;
    char returntext[SLAPI_DSE_RETURNTEXT_SIZE];
    int rc;

    assert_int_equal(objset_add_obj(li.li_instance_set, first_obj), OBJSET_SUCCESS);
    assert_int_equal(objset_add_obj(li.li_instance_set, second_obj), OBJSET_SUCCESS);
    assert_int_equal(instance_set_busy(&second), 0);

    /* Start with a read-only backend and no pending configuration change. */
    assert_int_equal(ldbm_reserve_instances(&li, NULL), LDAP_BUSY);
    assert_false(is_instance_busy(&first));
    assert_true(is_instance_busy(&second));
    assert_true(slapi_be_get_readonly(&backend));

    /* Recreate the reservation immediately before the collision. Deliver the
     * configuration modify before running the same partial rollback. */
    slapi_be_set_readonly(&backend, 0);
    assert_int_equal(instance_set_busy(&first), 0);
    slapi_mods_init(&mods, 1);
    slapi_mods_add_string(&mods, LDAP_MOD_REPLACE, CONFIG_INSTANCE_READONLY, "on");
    slapi_modify_internal_set_pb(pb, "cn=first,cn=ldbm database,cn=plugins,cn=config",
                                 slapi_mods_get_ldapmods_byref(&mods), NULL, NULL, NULL, 0);
    assert_int_equal(ldbm_instance_modify_config_entry_callback(pb, NULL, NULL, &rc, returntext, &first),
                     SLAPI_DSE_CALLBACK_OK);
    assert_int_equal(rc, LDAP_SUCCESS);
    assert_false(slapi_be_get_readonly(&backend));

    ldbm_release_instances(&li, first_obj);
    assert_true(slapi_be_get_readonly(&backend));
    assert_false(is_instance_busy(&first));
    assert_true(is_instance_busy(&second));

    slapi_pblock_set(pb, SLAPI_MODIFY_MODS, NULL);
    slapi_pblock_destroy(pb);
    slapi_mods_done(&mods);
    objset_delete(&li.li_instance_set);
    object_release(first_obj);
    object_release(second_obj);
    PR_DestroyLock(first.inst_config_mutex);
    PR_DestroyLock(second.inst_config_mutex);
    slapi_destroy_rwlock(backend.be_lock);
}
