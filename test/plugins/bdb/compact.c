/** BEGIN COPYRIGHT BLOCK
 * Copyright (C) 2026 Red Hat, Inc.
 * All rights reserved.
 *
 * License: GPL (version 3 or any later version).
 * See LICENSE for details.
 * END COPYRIGHT BLOCK **/

#include "../../test_slapd.h"
#include "../../../ldap/servers/slapd/back-ldbm/db-bdb/bdb_layer.h"

struct compact_writer {
    PRMonitor *monitor;
    enum { WRITER_STARTING, WRITER_WAITING, WRITER_NOTIFIED, WRITER_ENTERED } state;
};

struct compact_calls {
    unsigned int attempts;
    unsigned int conflicts;
    struct compact_writer *writer;
    struct ldbminfo *dispatch_while_busy;
};

static int
compact_get_type(DB *db __attribute__((unused)), DBTYPE *type)
{
    *type = DB_BTREE;
    return 0;
}

/* Script DB->compact while the server opens and resolves real transactions. */
static int
compact_with_conflict(DB *db, DB_TXN *txn, DBT *start __attribute__((unused)),
                      DBT *stop __attribute__((unused)), DB_COMPACT *stats __attribute__((unused)),
                      uint32_t flags __attribute__((unused)), DBT *end __attribute__((unused)))
{
    struct compact_calls *calls = db->app_private;
    assert_non_null(txn);
    assert_true(txn->flags & TXN_NOWAIT);
    calls->attempts++;
    if (calls->dispatch_while_busy) {
        struct ldbminfo *li = calls->dispatch_while_busy;
        calls->dispatch_while_busy = NULL;
        PR_Lock(li->li_config_mutex);
        bdb_compact_start_due_locked(li, BDB_CONFIG(li)->bdb_compact_env);
        PR_Unlock(li->li_config_mutex);
    }
    if (calls->writer) {
        struct compact_writer *writer = calls->writer;
        if (PR_Notify(writer->monitor) != PR_SUCCESS) {
            return EPERM;
        }
        if (writer->state == WRITER_WAITING) {
            writer->state = WRITER_NOTIFIED;
        }
        return writer->state == WRITER_ENTERED ? 0 : DB_LOCK_DEADLOCK;
    }
    return calls->attempts <= calls->conflicts ? DB_LOCK_DEADLOCK : 0;
}

static int
compact_failed_abort(struct ldbminfo *li, back_txn *txn, PRBool use_lock)
{
    /* Release the real transaction, then exercise the server's abort error path. */
    assert_int_equal(bdb_txn_abort(li, txn, use_lock), 0);
    return EIO;
}

static void
check_transactions(DB_ENV *env, unsigned int commits, unsigned int aborts)
{
    DB_TXN_STAT *stats = NULL;
    assert_int_equal(env->txn_stat(env, &stats, 0), 0);
    assert_int_equal(stats->st_ncommits, commits);
    assert_int_equal(stats->st_naborts, aborts);
    assert_int_equal(stats->st_nactive, 0);
    free(stats);
}

static void PR_CALLBACK
competing_writer(void *arg)
{
    struct compact_writer *writer = arg;
    PR_EnterMonitor(writer->monitor);
    writer->state = WRITER_WAITING;
    PR_Notify(writer->monitor);
    while (writer->state == WRITER_WAITING) {
        PR_Wait(writer->monitor, PR_INTERVAL_NO_TIMEOUT);
    }
    writer->state = WRITER_ENTERED;
    PR_ExitMonitor(writer->monitor);
}

static void
check_writer_can_enter_between_attempts(ldbm_instance *inst, struct compact_calls *calls)
{
    struct compact_writer writer = {.monitor = inst->inst_db_mutex};
    PRThread *thread = PR_CreateThread(PR_USER_THREAD, competing_writer, &writer,
                                       PR_PRIORITY_NORMAL, PR_GLOBAL_THREAD, PR_JOINABLE_THREAD, 0);
    assert_non_null(thread);
    PR_EnterMonitor(writer.monitor);
    while (writer.state == WRITER_STARTING) {
        PR_Wait(writer.monitor, PR_INTERVAL_NO_TIMEOUT);
    }
    PR_ExitMonitor(writer.monitor);

    /* Only a writer that enters after the first conflict can make a retry succeed. */
    calls->writer = &writer;
    calls->attempts = 0;
    PRBool started;
    int rc = bdb_do_compact(inst->inst_li, PR_TRUE, &started);
    calls->writer = NULL;

    /* Also let the thread finish if compaction failed before reaching DB->compact. */
    PR_EnterMonitor(writer.monitor);
    if (writer.state == WRITER_WAITING) {
        writer.state = WRITER_NOTIFIED;
        PR_Notify(writer.monitor);
    }
    PR_ExitMonitor(writer.monitor);
    PR_JoinThread(thread);
    assert_int_equal(rc, 0);
    assert_true(calls->attempts >= 2);
}

static void
wait_for_compaction(bdb_db_env *env)
{
    struct timespec deadline;
    int rc = 0;
    clock_gettime(CLOCK_REALTIME, &deadline);
    deadline.tv_sec += 5;
    pthread_mutex_lock(&env->bdb_thread_count_lock);
    while (env->bdb_compacting && !rc) {
        rc = pthread_cond_timedwait(&env->bdb_thread_count_cv, &env->bdb_thread_count_lock, &deadline);
    }
    pthread_mutex_unlock(&env->bdb_thread_count_lock);
    assert_int_equal(rc, 0);
}

static void
check_scheduled_sweep_waits(ldbm_instance *inst, struct compact_calls *entries, struct compact_calls *changelog)
{
    struct ldbminfo *li = inst->inst_li;
    bdb_config *conf = BDB_CONFIG(li);
    bdb_db_env *env = conf->bdb_compact_env;
    time_t due = slapi_current_rel_time_t();
    assert_true(due > 0);

    env->bdb_schedule_compaction = PR_TRUE;
    conf->bdb_compact_ready = PR_TRUE;
    conf->bdb_compactdb_interval = 60;
    conf->bdb_compact_due = due;
    *entries = (struct compact_calls){0};
    *changelog = (struct compact_calls){.dispatch_while_busy = li};

    /* The scheduler is called from inside the manual changelog transaction. */
    PRBool started;
    int rc = bdb_do_compact(li, PR_TRUE, &started);
    wait_for_compaction(env);
    assert_int_equal(conf->bdb_compact_due, due);
    assert_int_equal(rc, 0);
    assert_null(changelog->dispatch_while_busy);
    assert_int_equal(entries->attempts, 0);
    assert_int_equal(changelog->attempts, 1);

    /* The restored environment is open, but its suffixes are still reopening. */
    PR_Lock(li->li_config_mutex);
    li->li_online_restores++;
    bdb_compact_start_due_locked(li, env);
    li->li_online_restores--;
    PR_Unlock(li->li_config_mutex);
    wait_for_compaction(env);
    assert_int_equal(conf->bdb_compact_due, due);

    PR_Lock(li->li_config_mutex);
    bdb_compact_start_due_locked(li, env);
    PR_Unlock(li->li_config_mutex);
    wait_for_compaction(env);
    assert_int_equal(conf->bdb_compact_due, 0);

    PR_Lock(li->li_config_mutex);
    bdb_compact_start_due_locked(li, env);
    PR_Unlock(li->li_config_mutex);
    wait_for_compaction(env);
    assert_int_equal(entries->attempts, 1);
    assert_int_equal(changelog->attempts, 2);
}

struct compact_close {
    struct ldbminfo *li;
    Object *new_suffix;
    struct compact_calls added_calls;
    pthread_t closer;
    int close_wait_rc;
    int new_request_rc;
    unsigned int visits_by_new_request;
};

static void *
stop_compaction(void *arg)
{
    bdb_compact_stop(arg);
    return NULL;
}

static int
join_with_timeout(pthread_t thread, int seconds)
{
    struct timespec deadline;
    clock_gettime(CLOCK_REALTIME, &deadline);
    deadline.tv_sec += seconds;
    return pthread_timedjoin_np(thread, NULL, &deadline);
}

static int
compact_during_close(DB *db, DB_TXN *txn __attribute__((unused)), DBT *start __attribute__((unused)),
                     DBT *stop __attribute__((unused)), DB_COMPACT *stats __attribute__((unused)),
                     uint32_t flags __attribute__((unused)), DBT *end __attribute__((unused)))
{
    struct compact_close *closing = db->app_private;
    struct ldbminfo *li = closing->li;
    assert_int_equal(pthread_create(&closing->closer, NULL, stop_compaction, li), 0);

    /* Wait for close to withdraw the environment while this sweep still owns it. */
    PRIntervalTime started = PR_IntervalNow();
    for (;;) {
        PR_Lock(li->li_config_mutex);
        PRBool unpublished = BDB_CONFIG(li)->bdb_compact_env == NULL;
        PR_Unlock(li->li_config_mutex);
        if (unpublished) {
            break;
        }
        if (PR_IntervalNow() - started >= PR_SecondsToInterval(5)) {
            return ETIMEDOUT;
        }
        PR_Sleep(PR_MillisecondsToInterval(1));
    }
    assert_int_equal(objset_add_obj(li->li_instance_set, closing->new_suffix), OBJSET_SUCCESS);
    PRBool sweep_started;
    closing->new_request_rc = bdb_do_compact(li, PR_TRUE, &sweep_started);
    closing->visits_by_new_request = closing->added_calls.attempts;
    closing->close_wait_rc = join_with_timeout(closing->closer, 1);
    return 0;
}

static void
check_close_drains_compaction(ldbm_instance *inst)
{
    struct compact_close closing = {.li = inst->inst_li};
    DB added_db = {.app_private = &closing.added_calls, .get_type = compact_get_type, .compact = compact_with_conflict};
    backend added_be = {.be_database = inst->inst_be->be_database};
    ldbm_instance added = {.inst_name = "added", .inst_li = inst->inst_li, .inst_be = &added_be,
                           .inst_config_mutex = PR_NewLock(), .inst_handle_list_mutex = PR_NewLock(),
                           .inst_changelog = &added_db, .inst_bdb_compaction = BDB_COMPACTION_AVAILABLE};
    added_be.be_instance_info = &added;
    closing.new_suffix = object_new(&added, NULL);
    DB active_db = {.app_private = &closing, .get_type = compact_get_type, .compact = compact_during_close};
    DB *saved_changelog = inst->inst_changelog;
    inst->inst_changelog = &active_db;

    PRBool started;
    int rc = bdb_do_compact(inst->inst_li, PR_TRUE, &started);
    inst->inst_changelog = saved_changelog;
    if (closing.close_wait_rc == ETIMEDOUT || rc == ETIMEDOUT) {
        assert_int_equal(join_with_timeout(closing.closer, 5), 0);
    }
    assert_int_equal(rc, 0);
    assert_int_equal(closing.close_wait_rc, ETIMEDOUT);
    assert_int_equal(closing.new_request_rc, EBUSY);
    assert_int_equal(closing.visits_by_new_request, 0);
    assert_int_equal(bdb_do_compact(inst->inst_li, PR_TRUE, &started), EBUSY);
    assert_false(started);

    objset_remove_obj(inst->inst_li->li_instance_set, closing.new_suffix);
    object_release(closing.new_suffix);
    PR_DestroyLock(added.inst_handle_list_mutex);
    PR_DestroyLock(added.inst_config_mutex);
}

void
test_plugin_bdb_compact_retry(void **state __attribute__((unused)))
{
    char home[] = "/tmp/389ds-compact-XXXXXX";
    DB_ENV *env = NULL;
    struct compact_calls entries = {0}, changelog = {0};
    DB entry_db = {.app_private = &entries, .get_type = compact_get_type, .compact = compact_with_conflict};
    DB changelog_db = {.app_private = &changelog, .get_type = compact_get_type, .compact = compact_with_conflict};
    bdb_config conf = {.bdb_enable_transactions = 1, .bdb_txn_wait = 1};
    bdb_db_env dbenv = {.bdb_openflags = DB_INIT_TXN};
    dblayer_private priv = {.dblayer_env = &dbenv, .dblayer_txn_begin_fn = bdb_txn_begin,
                            .dblayer_txn_abort_fn = bdb_txn_abort, .dblayer_txn_commit_fn = bdb_txn_commit};
    struct ldbminfo li = {.li_dblayer_config = &conf, .li_dblayer_private = &priv};
    struct slapdplugin plugin = {.plg_private = &li};
    backend be = {.be_database = &plugin};
    ldbm_instance inst = {.inst_name = "userRoot", .inst_be = &be, .inst_li = &li,
                          .inst_id2entry = &entry_db, .inst_changelog = &changelog_db,
                          .inst_bdb_compaction = BDB_COMPACTION_AVAILABLE};

    assert_non_null(mkdtemp(home));
    assert_int_equal(db_env_create(&env, 0), 0);
    assert_int_equal(env->log_set_config(env, DB_LOG_IN_MEMORY, 1), 0);
    assert_int_equal(env->open(env, home, DB_CREATE | DB_PRIVATE | DB_THREAD | DB_INIT_MPOOL |
                              DB_INIT_LOG | DB_INIT_LOCK | DB_INIT_TXN, 0600), 0);
    dbenv.bdb_DB_ENV = env;
    dbenv.bdb_env_lock = slapi_new_rwlock();
    assert_int_equal(pthread_mutex_init(&dbenv.bdb_thread_count_lock, NULL), 0);
    assert_int_equal(pthread_cond_init(&dbenv.bdb_thread_count_cv, NULL), 0);
    conf.bdb_compact_env = &dbenv;
    li.li_config_mutex = PR_NewLock();
    assert_non_null(li.li_config_mutex);
    be.be_instance_info = &inst;
    inst.inst_config_mutex = PR_NewLock();
    inst.inst_handle_list_mutex = PR_NewLock();
    li.li_instance_set = objset_new(NULL);
    Object *obj = object_new(&inst, NULL);
    assert_int_equal(objset_add_obj(li.li_instance_set, obj), OBJSET_SUCCESS);
    object_release(obj);
    dblayer_init_pvt_txn();

    PRBool started;
    /* The environment admits the sweep even when the only suffix is busy. */
    assert_int_equal(instance_set_busy(&inst), 0);
    assert_int_equal(bdb_do_compact(&li, PR_TRUE, &started), EBUSY);
    assert_true(started);
    instance_set_not_busy(&inst);

    /* The first changelog attempt is rolled back, and the retry commits. */
    changelog.conflicts = 1;
    assert_int_equal(bdb_do_compact(&li, PR_TRUE, &started), 0);
    assert_int_equal(changelog.attempts, 2);
    check_transactions(env, 1, 1);

    /* Exhaust retries on id2entry, then commit compaction of the changelog. */
    entries.conflicts = RETRY_TIMES;
    assert_int_equal(bdb_do_compact(&li, PR_FALSE, &started), DB_LOCK_DEADLOCK);
    assert_true(started);
    assert_int_equal(entries.attempts, RETRY_TIMES);
    assert_int_equal(changelog.attempts, 3);
    check_transactions(env, 2, RETRY_TIMES + 1);

    /* A failed abort takes precedence and stops before the changelog. */
    entries.attempts = 0;
    priv.dblayer_txn_abort_fn = compact_failed_abort;
    assert_int_equal(bdb_do_compact(&li, PR_FALSE, &started), EIO);
    assert_int_equal(entries.attempts, 1);
    assert_int_equal(changelog.attempts, 3);
    check_transactions(env, 2, RETRY_TIMES + 2);

    priv.dblayer_txn_abort_fn = bdb_txn_abort;
    check_scheduled_sweep_waits(&inst, &entries, &changelog);
    li.li_fat_lock = 1;
    inst.inst_db_mutex = PR_NewMonitor();
    assert_non_null(inst.inst_db_mutex);
    check_writer_can_enter_between_attempts(&inst, &changelog);
    li.li_backend_opt_level |= BACKEND_OPT_DBLOCK_INSIDE_TXN;
    check_writer_can_enter_between_attempts(&inst, &changelog);
    PR_DestroyMonitor(inst.inst_db_mutex);
    inst.inst_db_mutex = NULL;
    check_close_drains_compaction(&inst);

    dblayer_destroy_txn_stack();
    objset_delete(&li.li_instance_set);
    PR_DestroyLock(inst.inst_handle_list_mutex);
    PR_DestroyLock(inst.inst_config_mutex);
    PR_DestroyLock(li.li_config_mutex);
    assert_int_equal(pthread_cond_destroy(&dbenv.bdb_thread_count_cv), 0);
    assert_int_equal(pthread_mutex_destroy(&dbenv.bdb_thread_count_lock), 0);
    slapi_destroy_rwlock(dbenv.bdb_env_lock);
    assert_int_equal(env->close(env, 0), 0);
    assert_int_equal(rmdir(home), 0);
}
