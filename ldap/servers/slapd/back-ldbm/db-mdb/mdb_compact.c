/** BEGIN COPYRIGHT BLOCK
 * Copyright (C) 2026 Red Hat, Inc.
 * All rights reserved.
 *
 * License: GPL (version 3 or any later version).
 * See LICENSE for details.
 * END COPYRIGHT BLOCK **/

#ifdef HAVE_CONFIG_H
#include <config.h>
#endif
#include "mdb_layer.h"

/* The maintenance reservation pins both the configuration and its live
 * replicas. A configured replica must be able to checkpoint before any
 * database is closed or replaced. */
static int
checkpoint_replicas(struct ldbminfo *li)
{
    Slapi_PBlock *pb = slapi_pblock_new();
    Slapi_Entry **replicas = NULL;
    char *attrs[] = {"nsDS5ReplicaRoot", NULL};
    void **api = NULL;
    int rc = LDAP_OPERATIONS_ERROR;

    slapi_search_internal_set_pb(pb, slapi_get_mapping_tree_config_root(), LDAP_SCOPE_SUBTREE,
                                 "(objectclass=nsDS5Replica)", attrs, 0, NULL, NULL,
                                 li->li_identity, 0);
    if (slapi_search_internal_pb(pb) ||
        slapi_pblock_get(pb, SLAPI_PLUGIN_INTOP_RESULT, &rc) ||
        slapi_pblock_get(pb, SLAPI_PLUGIN_INTOP_SEARCH_ENTRIES, &replicas)) {
        rc = LDAP_OPERATIONS_ERROR;
    } else if (rc == LDAP_SUCCESS && replicas && replicas[0]) {
        if (slapi_apib_get_interface(MDB_COMPACT_REPL_API_GUID, &api) || !api) {
            rc = LDAP_UNAVAILABLE;
        } else {
            mdb_compact_repl_checkpoint_fn checkpoint = (mdb_compact_repl_checkpoint_fn)api[1];
            for (size_t i = 0; replicas[i] && rc == LDAP_SUCCESS; i++) {
                rc = checkpoint(slapi_entry_attr_get_ref(replicas[i], attrs[0]));
            }
        }
    }
    slapi_free_search_results_internal(pb);
    slapi_pblock_destroy(pb);
    return rc;
}

int
dbmdb_public_dblayer_compact(Slapi_Backend *be, PRBool just_changelog __attribute__((unused)))
{
    struct ldbminfo *li = be->be_database->plg_private;
    int rc = ldbm_reserve_instances(li, NULL);
    if (rc) {
        return rc;
    }
    rc = checkpoint_replicas(li);
    if (rc == 0) {
        slapi_log_err(SLAPI_LOG_NOTICE, "dbmdb_compact", "Compacting databases ...\n");
        Slapi_PBlock *pb = slapi_pblock_new();
        slapi_pblock_set(pb, SLAPI_PLUGIN, be->be_database);
        rc = ldbm_close_reserved_instances(pb);
        /* Reopen only the environment we closed. A failed reservation or
         * checkpoint leaves the original backend online. */
        int reopen_rc = ldbm_restart_temporary_closed_instances(pb);
        if (!rc) {
            rc = reopen_rc;
        }
        slapi_pblock_destroy(pb);
    } else {
        ldbm_release_instances(li, NULL);
    }
    if (rc) {
        slapi_log_err(SLAPI_LOG_ERR, "dbmdb_compact", "Compaction failed (%d).\n", rc);
    }
    return rc;
}
