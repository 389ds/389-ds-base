/** BEGIN COPYRIGHT BLOCK
 * Copyright (C) 2026 Red Hat, Inc.
 * All rights reserved.
 *
 * License: GPL (version 3 or any later version).
 * See LICENSE for details.
 * END COPYRIGHT BLOCK **/

#include "../../test_slapd.h"
#include "../../../ldap/servers/slapd/back-ldbm/db-bdb/bdb_layer.h"

static int
archive_in_import(ldbm_instance *inst)
{
    function_called();
    assert_true(is_instance_busy(inst));
    return 1;
}

static void
archive_instance_destroyed(void **instance __attribute__((unused)))
{
    function_called();
}

void
test_plugin_bdb_busy_maintenance(void **state __attribute__((unused)))
{
    char directory[] = "/tmp/389ds-backup-XXXXXX";
    dblayer_private priv = {.dblayer_in_import_fn = archive_in_import};
    struct ldbminfo li = {.li_directory = "/tmp", .li_instance_set = objset_new(NULL),
                          .li_dblayer_private = &priv, .li_config_mutex = PR_NewLock()};
    struct slapdplugin plugin = {.plg_private = &li};
    backend be = {.be_database = &plugin};
    ldbm_instance inst = {.inst_name = "userRoot", .inst_li = &li, .inst_be = &be,
                          .inst_config_mutex = PR_NewLock(), .inst_bdb_compaction = BDB_COMPACTION_ACTIVE};
    Object *obj = object_new(&inst, archive_instance_destroyed);
    Slapi_PBlock *pb = slapi_pblock_new();
    int task_flags = SLAPI_TASK_RUNNING_AS_TASK;

    assert_int_equal(objset_add_obj(li.li_instance_set, obj), OBJSET_SUCCESS);
    object_release(obj);
    slapi_pblock_set(pb, SLAPI_PLUGIN, &plugin);
    slapi_pblock_set(pb, SLAPI_TASK_FLAGS, &task_flags);
    slapi_pblock_set(pb, SLAPI_SEQ_VAL, directory);

    /* A rejected backup must preserve both generations of a named archive. */
    assert_non_null(mkdtemp(directory));
    char *marker = slapi_ch_smprintf("%s/DBVERSION", directory);
    int fd = open(marker, O_WRONLY | O_CREAT | O_EXCL, 0600);
    assert_true(fd >= 0);
    assert_int_equal(close(fd), 0);
    char *previous = slapi_ch_smprintf("%s.bak", directory);
    char *previous_marker = slapi_ch_smprintf("%s/previous-backup", previous);
    assert_int_equal(mkdir(previous, 0700), 0);
    fd = open(previous_marker, O_WRONLY | O_CREAT | O_EXCL, 0600);
    assert_true(fd >= 0);
    assert_int_equal(close(fd), 0);
    assert_int_not_equal(ldbm_back_ldbm2archive(pb), 0);
    assert_int_equal(access(marker, F_OK), 0);
    assert_int_equal(access(previous_marker, F_OK), 0);

    /* Both rejected tasks must release their references to the busy instance. */
    assert_int_not_equal(ldbm_back_archive2ldbm(pb), 0);
    assert_int_equal(li.li_online_restores, 0);
    assert_int_not_equal(bdb_upgradedb(pb), 0);

    /* External import is detected after backup claims the instance. */
    inst.inst_bdb_compaction = BDB_COMPACTION_AVAILABLE;
    expect_function_call(archive_in_import);
    assert_int_not_equal(ldbm_back_ldbm2archive(pb), 0);
    assert_false(is_instance_busy(&inst));
    assert_int_equal(access(marker, F_OK), 0);
    assert_int_equal(access(previous_marker, F_OK), 0);

    expect_function_call(archive_instance_destroyed);
    objset_delete(&li.li_instance_set);
    PR_DestroyLock(inst.inst_config_mutex);
    PR_DestroyLock(li.li_config_mutex);
    slapi_pblock_destroy(pb);
    assert_int_equal(unlink(marker), 0);
    assert_int_equal(rmdir(directory), 0);
    assert_int_equal(unlink(previous_marker), 0);
    assert_int_equal(rmdir(previous), 0);
    slapi_ch_free_string(&previous_marker);
    slapi_ch_free_string(&previous);
    slapi_ch_free_string(&marker);
}
