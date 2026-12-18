/** BEGIN COPYRIGHT BLOCK
 * Copyright (C) 2001 Sun Microsystems, Inc. Used by permission.
 * Copyright (C) 2026 Red Hat, Inc.
 * All rights reserved.
 *
 * License: GPL (version 3 or any later version).
 * See LICENSE for details.
 * END COPYRIGHT BLOCK **/

#ifdef HAVE_CONFIG_H
#include <config.h>
#endif

#include <stdio.h>
#include <string.h>
#include <sys/types.h>
#include <sys/time.h>
#include <sys/socket.h>
#include <stdlib.h>
#include <signal.h>
#include <unistd.h>
#include "slap.h"
#include "prcvar.h"
#include "prlog.h" /* for PR_ASSERT */
#include "fe.h"
#include "threadpool_stats.h"
#include <sasl/sasl.h>
#include <stdbool.h>
#include "wthreads.h"
#include "snmp_collator.h"
#if defined(LINUX)
#include <netinet/tcp.h> /* for TCP_CORK */
#endif
#ifdef USDT
#include <sys/sdt.h>
#endif

typedef Connection work_q_item;
static void *connection_threadmain(void *arg);
static void connection_add_operation(Connection *conn, Operation *op);
static void connection_free_private_buffer(Connection *conn);
static void op_copy_identity(Connection *conn, Operation *op);
static void connection_set_ssl_ssf(Connection *conn);
static bool connection_is_start_tls(Operation *op);
static void connection_apply_io_layers_or_disconnect(Connection *conn);
static int is_ber_too_big(const Connection *conn, ber_len_t ber_len);
static void log_ber_too_big_error(const Connection *conn,
                                  ber_len_t ber_len,
                                  ber_len_t maxbersize);

static PRStack *op_stack;     /* stack of Slapi_Operation * objects so we don't have to malloc/free every time */
static PRInt32 op_stack_size; /* size of op_stack */
struct Slapi_op_stack
{
    PRStackElem stackelem; /* must be first in struct for PRStack to work */
    Slapi_Operation *op;
};

static void add_work_q(work_q_item *, struct Slapi_op_stack *);


static time_t conn_next_warning_time;

/*
 * The number of jobs that we may queue before leting the listener threads wait.
 * Does need to queue more than OPS_RATE_MAX*FLOW_CONTROL_DELAY jobs
 * because it would requires more than FLOW_CONTROL_DELAY to empty the queue anyway.
 * The same way, cannot have more jobs than the number of connections
 * (because we need to read the ber)
 */
#define OPS_RATE_MAX	    100    /* Maximum number of kilo operations per seconds */
#define FLOW_CONTROL_DELAY	20        /* max delay in ms a listener is held back */
#define MAX_QUEUED_JOBS     min(the_connection_table->size, OPS_RATE_MAX*FLOW_CONTROL_DELAY)

#define CONN_FLOW_CONTROL_MSG_TIMEOUT 60  /* Delay between warning message */

#define LDAP_SOCKET_IO_BUFFER_SIZE 512 /* Size of the buffer we give to the I/O system for reads */


static inline void __attribute__((always_inline))
ll_init(ll_list_t *elmt, void *data)
{
    elmt->data = data;
    elmt->head = NULL;
    elmt->next = elmt->prev = elmt;
}

static inline void __attribute__((always_inline))
ll_headinit(ll_head_t *head)
{
    ll_init(&head->h, NULL);
    head->h.head = head;
    head->size = head->hwm = 0;
}

static inline void __attribute__((always_inline))
ll_link_before(ll_list_t *list, ll_list_t *elmt)
{
    elmt->prev = list->prev;
    elmt->next = list;
    elmt->head = list->head;
    list->prev->next = elmt;
    list->prev = elmt;
    elmt->head->size++;
    if (elmt->head->size > elmt->head->hwm) {
        elmt->head->hwm = elmt->head->size;
    }
}

static inline void __attribute__((always_inline))
ll_link_after(ll_list_t *list, ll_list_t *elmt)
{
    elmt->prev = list;
    elmt->next = list->next;
    elmt->head = list->head;
    list->next->prev = elmt;
    list->next = elmt;
    elmt->head->size++;
    if (elmt->head->size > elmt->head->hwm) {
        elmt->head->hwm = elmt->head->size;
    }
}

static inline void __attribute__((always_inline))
ll_unlink(ll_list_t *elmt)
{
    elmt->prev->next = elmt->next;
    elmt->next->prev = elmt->prev;
    elmt->next = elmt->prev = elmt;
    elmt->head->size--;
    elmt->head = NULL;
}

static inline int __attribute__((always_inline))
ll_is_empty(ll_head_t *head)
{
    return head->h.next == &head->h;
}

static inline int __attribute__((always_inline))
min(int x, int y)
{
    return x<y ? x : y;
}

/*
 * Operations are recycled through a lock free stack rather than malloc'ed
 * and freed for every request.  An operation is taken from the pool when the
 * job is queued and returned to it by connection_done_operation() once the
 * worker thread is done with it - except for the operations handed over to
 * another thread (persistent searches, sync repl), which stay out of the pool
 * until that thread frees them.
 */
static struct Slapi_op_stack *
connection_get_operation(void)
{
    struct Slapi_op_stack *stack_obj = (struct Slapi_op_stack *)PR_StackPop(op_stack);
    if (!stack_obj) {
        stack_obj = (struct Slapi_op_stack *)slapi_ch_calloc(1, sizeof(struct Slapi_op_stack));
        stack_obj->op = operation_new(plugin_build_operation_action_bitmap(0,
                                                                           plugin_get_server_plg()));
    } else {
        PR_AtomicDecrement(&op_stack_size);
        if (!stack_obj->op) {
            stack_obj->op = operation_new(plugin_build_operation_action_bitmap(0,
                                                                               plugin_get_server_plg()));
        } else {
            operation_init(stack_obj->op,
                           plugin_build_operation_action_bitmap(0, plugin_get_server_plg()));
        }
    }
    return stack_obj;
}

static void
connection_done_operation(Connection *conn, struct Slapi_op_stack *stack_obj)
{
    operation_done(&(stack_obj->op), conn);
    PR_StackPush(op_stack, (PRStackElem *)stack_obj);
    PR_AtomicIncrement(&op_stack_size);
}

/*
 * We really are done with this connection. Get rid of everything.
 *
 * Note: this function should be called with conn->c_mutex already locked
 * or at a time when multiple threads are not in play that might touch the
 * connection structure.
 */
void
connection_done(Connection *conn)
{
    connection_cleanup(conn);
    /* free the private content, the buffer has been freed by above connection_cleanup */
    slapi_ch_free((void **)&conn->c_private);
    pthread_mutex_destroy(&(conn->c_mutex));
    if (NULL != conn->c_sb) {
        ber_sockbuf_free(conn->c_sb);
    }
    if (NULL != conn->c_pdu_writer_cv) {
        PR_DestroyCondVar(conn->c_pdu_writer_cv);
    }
    if (NULL != conn->c_pdumutex) {
        PR_DestroyLock(conn->c_pdumutex);
    }
    /* PAGED_RESULTS */
    pagedresults_cleanup_all(conn, 0);

    /* Finally, flag that we are clean - basically write a 0 ...*/
    conn->c_state = CONN_STATE_FREE;
}

/*
 * We're going to be making use of this connection again.
 * So, get rid of everything we can't make use of.
 *
 * Note: this function should be called with conn->c_mutex already locked
 * or at a time when multiple threads are not in play that might touch the
 * connection structure.
 */
void
connection_cleanup(Connection *conn)
{
    bind_credentials_clear(conn, PR_FALSE /* do not lock conn */,
                           PR_TRUE /* clear external creds. */);
    slapi_ch_free((void **)&conn->c_authtype);

    /* Call the plugin extension destructors */
    factory_destroy_extension(connection_type, conn, NULL /*Parent*/, &(conn->c_extension));
    /*
     * We hang onto these, since we can reuse them.
     * Sockbuf *c_sb;
     * pthread_mutex_t c_mutex;
     * PRLock *c_pdumutex;
     * PRCondVar *c_pdu_writer_cv;
     * Conn_private *c_private;
     */
    if (conn->c_prfd) {
        PR_Close(conn->c_prfd);
    }
#ifdef ENABLE_EPOLL
    if (conn->c_idle_tfd != -1) {
        /* Close the idle timer */
        epoll_ctl(conn->c_ct->epoll_fd[conn->c_ct_list], EPOLL_CTL_DEL, conn->c_idle_tfd, NULL);
        timerfd_settime(conn->c_idle_tfd, 0, NULL, NULL);
        close(conn->c_idle_tfd);
        conn->c_idle_tfd = -1;
    }
#endif /* ENABLE_EPOLL */

    conn->c_sd = SLAPD_INVALID_SOCKET;
    conn->c_ldapversion = 0;

    conn->c_isreplication_session = 0;
    slapi_ch_free((void **)&conn->cin_addr);
    slapi_ch_free((void **)&conn->cin_destaddr);
    slapi_ch_free((void **)&conn->cin_addr_aclip);
    slapi_ch_free_string(&conn->c_ipaddr);
    slapi_ch_free_string(&conn->c_serveripaddr);
    if (conn->c_domain != NULL) {
        ber_bvecfree(conn->c_domain);
        conn->c_domain = NULL;
    }
    /* conn->c_ops= NULL; */
    conn->c_gettingber = 0;
    conn->c_currentber = NULL;
    conn->c_starttime = 0;
    conn->c_connid = 0;
    conn->c_opsinitiated = 0;
    conn->c_opscompleted = 0;
    conn->c_anonlimits_set = 0;
    conn->c_threadnumber = 0;
    conn->c_ps_slots = 0;
    conn->c_refcnt = 0;
    conn->c_idlesince = 0;
    conn->c_flags = 0;
    conn->c_needpw = 0;
    conn->c_haproxyheader_read = 0;
    conn->c_prfd = NULL;
    /* c_ci stays as it is */
    conn->c_fdi = SLAPD_INVALID_SOCKET_INDEX;
    conn->c_next = NULL;
    conn->c_prev = NULL;
    conn->c_extension = NULL;
    conn->c_ssl_ssf = 0;
    conn->c_local_ssf = 0;
    conn->c_unix_local = 0;
    /* destroy any sasl context */
    sasl_dispose((sasl_conn_t **)&conn->c_sasl_conn);
    /* PAGED_RESULTS */
    handle_closed_connection(conn); /* Clean up sockbufs */
    pagedresults_cleanup(conn, 0 /* do not need to lock inside */);

    /* free the connection socket buffer */
    connection_free_private_buffer(conn);
    /* even if !config_get_enable_nunc_stans, it is ok to set to 0 here */
    conn->c_ns_close_jobs = 0;
}

/*
 * Callers of connection_reset() must hold the conn->c_mutex lock.
 */
void
connection_reset(Connection *conn, int ns, PRNetAddr *from, int fromLen __attribute__((unused)), int is_SSL)
{
    char *pTmp = is_SSL ? "SSL " : "";
    char *str_ip = NULL, *str_destip;
    char buf_ldapi[sizeof(from->local.path) + 1] = {0};
    char buf_destldapi[sizeof(from->local.path) + 1] = {0};
    char buf_ip[INET6_ADDRSTRLEN + 1] = {0};
    char buf_destip[INET6_ADDRSTRLEN + 1] = {0};
    char *str_unknown = "unknown";
    int in_referral_mode = config_check_referral_mode();
    int32_t log_format = config_get_accesslog_log_format();

    slapi_log_err(SLAPI_LOG_CONNS, "connection_reset", "new %sconnection on %d\n", pTmp, conn->c_sd);

    /* bump our count of connections and update SNMP stats */
    conn->c_connid = slapi_counter_increment(num_conns);

    if (!in_referral_mode) {
        slapi_counter_increment(g_get_per_thread_snmp_vars()->ops_tbl.dsConnectionSeq);
        slapi_counter_increment(g_get_per_thread_snmp_vars()->ops_tbl.dsConnections);
    }

    /*
     * get peer address (IP address of this client)
     */
    slapi_ch_free((void **)&conn->cin_addr); /* just to be conservative */
    if (from->raw.family == PR_AF_LOCAL) {   /* ldapi */
        conn->cin_addr = (PRNetAddr *)slapi_ch_malloc(sizeof(PRNetAddr));
        PL_strncpyz(buf_ldapi, from->local.path, sizeof(from->local.path));
        memcpy(conn->cin_addr, from, sizeof(PRNetAddr));
        if (!buf_ldapi[0]) {
            PR_GetPeerName(conn->c_prfd, from);
            PL_strncpyz(buf_ldapi, from->local.path, sizeof(from->local.path));
            memcpy(conn->cin_addr, from, sizeof(PRNetAddr));
            if (!buf_ldapi[0]) {
                /* Cannot derive local address, need something for logging */
                PL_strncpyz(buf_ldapi, "local", sizeof(buf_ldapi));
            }
        }
        str_ip = buf_ldapi;
    } else if (((from->ipv6.ip.pr_s6_addr32[0] != 0) || /* from contains non zeros */
                (from->ipv6.ip.pr_s6_addr32[1] != 0) ||
                (from->ipv6.ip.pr_s6_addr32[2] != 0) ||
                (from->ipv6.ip.pr_s6_addr32[3] != 0)) ||
               ((conn->c_prfd != NULL) && (PR_GetPeerName(conn->c_prfd, from) == 0)))
    {
        conn->cin_addr = (PRNetAddr *)slapi_ch_malloc(sizeof(PRNetAddr));
        memcpy(conn->cin_addr, from, sizeof(PRNetAddr));
        if (PR_IsNetAddrType(conn->cin_addr, PR_IpAddrV4Mapped)) {
            PRNetAddr v4addr = {{0}};
            v4addr.inet.family = PR_AF_INET;
            v4addr.inet.ip = conn->cin_addr->ipv6.ip.pr_s6_addr32[3];
            PR_NetAddrToString(&v4addr, buf_ip, sizeof(buf_ip));
        } else {
            PR_NetAddrToString(conn->cin_addr, buf_ip, sizeof(buf_ip));
        }
        buf_ip[sizeof(buf_ip) - 1] = '\0';
        str_ip = buf_ip;
    } else {
        /* try syscall since "from" was not given and PR_GetPeerName failed */
        /* a corner case */
        struct sockaddr addr = {0};
#if (defined(hpux))
        int addrlen;
#else
        socklen_t addrlen;
#endif

        addrlen = sizeof(addr);

        if ((conn->c_prfd == NULL) &&
            (getpeername(conn->c_sd, (struct sockaddr *)&addr, &addrlen) == 0))
        {
            conn->cin_addr = (PRNetAddr *)slapi_ch_malloc(sizeof(PRNetAddr));
            memset(conn->cin_addr, 0, sizeof(PRNetAddr));
            PR_NetAddrFamily(conn->cin_addr) = AF_INET6;
            /* note: IPv4-mapped IPv6 addr does not work on Windows */
            PR_ConvertIPv4AddrToIPv6(((struct sockaddr_in *)&addr)->sin_addr.s_addr, &(conn->cin_addr->ipv6.ip));
            PRLDAP_SET_PORT(conn->cin_addr, ((struct sockaddr_in *)&addr)->sin_port);
            str_ip = get_ip_str(&addr, buf_ip, sizeof(buf_ip));
        } else {
            str_ip = str_unknown;
        }
    }

    /*
     * get destination address (server IP address this client connected to)
     */
    slapi_ch_free((void **)&conn->cin_destaddr); /* just to be conservative */
    if (conn->c_prfd != NULL) {
        conn->cin_destaddr = (PRNetAddr *)slapi_ch_malloc(sizeof(PRNetAddr));
        memset(conn->cin_destaddr, 0, sizeof(PRNetAddr));
        if (PR_GetSockName(conn->c_prfd, conn->cin_destaddr) == 0) {
            if (conn->cin_destaddr->raw.family == PR_AF_LOCAL) { /* ldapi */
                PL_strncpyz(buf_destldapi, conn->cin_destaddr->local.path,
                            sizeof(conn->cin_destaddr->local.path));
                if (!buf_destldapi[0]) {
                    PL_strncpyz(buf_destldapi, "unknown local file", sizeof(buf_destldapi));
                }
                str_destip = buf_destldapi;
            } else {
                if (PR_IsNetAddrType(conn->cin_destaddr, PR_IpAddrV4Mapped)) {
                    PRNetAddr v4destaddr = {{0}};
                    v4destaddr.inet.family = PR_AF_INET;
                    v4destaddr.inet.ip = conn->cin_destaddr->ipv6.ip.pr_s6_addr32[3];
                    PR_NetAddrToString(&v4destaddr, buf_destip, sizeof (buf_destip));
                } else {
                    PR_NetAddrToString(conn->cin_destaddr, buf_destip, sizeof (buf_destip));
                }
                buf_destip[sizeof (buf_destip) - 1] = '\0';
                str_destip = buf_destip;
            }
        } else {
            str_destip = str_unknown;
        }
    } else {
        /* try syscall since c_prfd == NULL */
        /* a corner case */
        struct sockaddr destaddr = {0}; /* assuming IPv4 */
#if (defined(hpux))
        int destaddrlen;
#else
        socklen_t destaddrlen;
#endif
        destaddrlen = sizeof(destaddr);

        if ((getsockname(conn->c_sd, &destaddr, &destaddrlen) == 0)) {
            conn->cin_destaddr = (PRNetAddr *)slapi_ch_malloc(sizeof(PRNetAddr));
            memset(conn->cin_destaddr, 0, sizeof(PRNetAddr));
            PR_NetAddrFamily(conn->cin_destaddr) = AF_INET6;
            PRLDAP_SET_PORT(conn->cin_destaddr, ((struct sockaddr_in *)&destaddr)->sin_port);
            /* note: IPv4-mapped IPv6 addr does not work on Windows */
            PR_ConvertIPv4AddrToIPv6(((struct sockaddr_in *)&destaddr)->sin_addr.s_addr, &(conn->cin_destaddr->ipv6.ip));
            str_destip = get_ip_str(&destaddr, buf_destip, sizeof(buf_destip));
        } else {
            str_destip = str_unknown;
        }
    }
    slapi_ch_free((void **)&conn->cin_addr_aclip);

    if (!in_referral_mode) {
        /* create a sasl connection */
        ids_sasl_server_new(conn);
    }

    /* initialize the remaining connection fields */
    conn->c_ldapversion = LDAP_VERSION3;
    conn->c_starttime = slapi_current_utc_time();  /* only used by the monitor */
    conn->c_idlesince = slapi_current_rel_time_t();
    conn->c_flags = is_SSL ? CONN_FLAG_SSL : 0;
    conn->c_authtype = slapi_ch_strdup(SLAPD_AUTH_NONE);
    /* Just initialize the SSL SSF to 0 now since the handshake isn't complete
     * yet, which prevents us from getting the effective key length. */
    conn->c_ssl_ssf = 0;
    conn->c_local_ssf = 0;
    conn->c_ipaddr = slapi_ch_strdup(str_ip);
    conn->c_serveripaddr = slapi_ch_strdup(str_destip);

    /* log useful stuff to our access log */
    if (log_format != LOG_FORMAT_DEFAULT) {
        slapd_log_pblock logpb = {0};
        slapd_log_pblock_init(&logpb, log_format, NULL);
        logpb.conn_time = conn->c_starttime;
        logpb.conn_id = conn->c_connid;
        logpb.fd = conn->c_sd;
        logpb.slot = ns;
        logpb.client_ip = str_ip;
        logpb.server_ip = str_destip;
        logpb.using_tls = is_SSL ? PR_TRUE : PR_FALSE;
        slapd_log_access_conn(&logpb);
    } else {
        slapi_log_access(LDAP_DEBUG_STATS,
                         "conn=%" PRIu64 " fd=%d slot=%d %sconnection from %s to %s\n",
                         conn->c_connid, conn->c_sd, ns, pTmp, str_ip, str_destip);

    }
}

/*
 * Release a worker thread context that is not (or no more) reachable
 * from g_pc.  No g_pc lock is taken, so it is usable by the callers
 * that already hold g_pc.snmp.mutex.
 */
static void
op_thread_tinfo_free(pc_tinfo_t *tinfo)
{
    /* Clear the snmp context */
    snmp_thread_counters_cleanup(&tinfo->snmp_vars);
    /* And destroy the context */
    slapi_ch_free((void**)&tinfo);
}

/*
 * worker thread context destructor.
 * Called through the g_pc.tinfo_key destructor when a worker thread exits.
 */
static void
op_thread_tinfo_destroy(pc_tinfo_t *tinfo)
{
    /*
     * Removing context from snmp slot, and moving its counters to the global
     * set in the same critical section: the readers walking the worker sets
     * hold g_pc.snmp.mutex too, so they see this thread counters either in
     * the slot or in the global set, never twice and never not at all.
     * Without this the totals would go backwards whenever the number of
     * worker threads is decreased.
     */
    pthread_mutex_lock(&g_pc.snmp.mutex);
    if (g_pc.snmp.threads != NULL && tinfo->idx <= g_pc.snmp.nbthreads &&
        g_pc.snmp.threads[tinfo->idx] == tinfo) {
        g_pc.snmp.threads[tinfo->idx] = NULL;
    }
    snmp_thread_counters_merge(g_get_global_snmp_vars(), &tinfo->snmp_vars);
    pthread_mutex_unlock(&g_pc.snmp.mutex);
    /* Unqueing context from waiting/busy queues (may never have been queued) */
    pthread_mutex_lock(&g_pc.mutex);
    if (tinfo->q.head) {
        ll_unlink(&tinfo->q);
    }
    pthread_mutex_unlock(&g_pc.mutex);
    op_thread_tinfo_free(tinfo);
}

/*
 * Alloc and initialize a worker thread context
 * The caller should hold g_pc.snmp.mutex
 */
static pc_tinfo_t *
op_thread_tinfo_init(int thread_idx)
{
    pc_tinfo_t *tinfo = (pc_tinfo_t*) slapi_ch_calloc(1, sizeof(*tinfo));
    int rc = 0;

    ll_init(&tinfo->q, tinfo);
    tinfo->idx = thread_idx;
    snmp_thread_counters_init(&tinfo->snmp_vars);
    if ((rc = pthread_mutex_init(&tinfo->mutex, NULL))) {
        slapi_log_err(SLAPI_LOG_ERR, "op_thread_tinfo_init",
                      "Failed to initialize worker thread [%d] lock.\n", thread_idx);
    } else if ((rc = pthread_cond_init(&tinfo->cv, NULL))) {
        slapi_log_err(SLAPI_LOG_ERR, "op_thread_tinfo_init",
                      "Failed to initialize worker thread [%d] condition variable.\n", thread_idx);
    } else {
        return tinfo;
    }

    /* The caller holds g_pc.snmp.mutex so op_thread_tinfo_destroy cannot be used here */
    op_thread_tinfo_free(tinfo);
    return NULL;
}

/*
 * Increase or decrease the number of worker threads
 */
static void
op_thread_set_threads_number(int threadsnumber)
{
    static pthread_mutex_t mutex = PTHREAD_MUTEX_INITIALIZER;
    int oldnbthreads = 0;
    pc_tinfo_t **oldthreads = NULL;
    int len = 0;
    int rc = 0;

    pthread_mutex_lock(&mutex);
    /* Adjust snmp variables */
    pthread_mutex_lock(&g_pc.snmp.mutex);
    oldnbthreads = g_pc.snmp.nbthreads;
    oldthreads = g_pc.snmp.threads;
    if (threadsnumber>0 && !slapi_atomic_load_32(&g_pc.shutdown, __ATOMIC_ACQUIRE)) {
        g_pc.snmp.threads = (pc_tinfo_t **) slapi_ch_calloc(threadsnumber+1, sizeof(pc_tinfo_t*));
        if (oldthreads) {
            len = min(oldnbthreads, threadsnumber)+1;
            memcpy(g_pc.snmp.threads, oldthreads, len*sizeof(pc_tinfo_t*));
        }
    } else {
        g_pc.snmp.threads = NULL;
        threadsnumber = 0;
    }
    g_pc.snmp.nbthreads = threadsnumber;
    /* Create tinfo for new threads and start the thread */
    for (int i=oldnbthreads+1; i<=threadsnumber; i++) {
        pc_tinfo_t *tinfo = op_thread_tinfo_init(i);
        if (tinfo == NULL) {
            continue;
        }
        g_pc.snmp.threads[i] = tinfo;
        rc = pthread_create(&tinfo->tid, NULL, connection_threadmain, tinfo);
        if (rc) {
            slapi_log_err(SLAPI_LOG_ERR, "init_op_threads",
                          "Worker thread creation failed, error %d (%s)\n",
                          rc, strerror(rc));
            /* We still hold g_pc.snmp.mutex: unpublish the slot ourselves */
            g_pc.snmp.threads[i] = NULL;
            op_thread_tinfo_free(tinfo);
        } else {
            g_incr_active_threadcnt();
        }
    }
    pthread_mutex_unlock(&g_pc.snmp.mutex);

    if (threadsnumber<oldnbthreads) {
        /*
         * Need to close some threads
         * Lets save the tids to join the threads
         * (tinfo may be freed at any time once the closing flag is set
         */
        pthread_t *tids = (pthread_t *)slapi_ch_calloc(oldnbthreads+1, sizeof (*tids));
        size_t nbtids = 0;
        /* Mark the removed threads as closing */
        for (int i=threadsnumber+1; i<=oldnbthreads; i++) {
            pc_tinfo_t *tinfo = oldthreads[i];
            if (tinfo) {
                /*
                 * nsslapd-threadnumber is applied by the worker thread that
                 * handles the modify, so this thread may be one of those
                 * being removed: flag it like the others, but do not try to
                 * join ourself.  It leaves the pool once the current
                 * operation is completed.
                 * But detach it to avoid leaking the thread exit code slot
                 */
                if (pthread_equal(tinfo->tid, pthread_self())) {
                    pthread_detach(pthread_self());
                } else {
                    tids[nbtids++] = tinfo->tid;
                }
                pthread_mutex_lock(&tinfo->mutex);
                slapi_atomic_store_32(&tinfo->closing, 1, __ATOMIC_RELEASE);
                pthread_cond_signal(&tinfo->cv);
                pthread_mutex_unlock(&tinfo->mutex);
            }
        }
        /* Wait until the removed threads are really finished */
        for (size_t i=0; i<nbtids; i++) {
            pthread_join(tids[i], NULL);
        }
        slapi_ch_free((void**)&tids);
    }
    /*
     * Lets reset hwm statistics.
     * Under g_pc.mutex like the list updates (ll_link_* maintain hwm), and
     * to the current size rather than 0 so that a peak is never lower than
     * the value it bounds.
     */
    pthread_mutex_lock(&g_pc.mutex);
    g_pc.waiting_threads.hwm = g_pc.waiting_threads.size;
    g_pc.busy_threads.hwm = g_pc.busy_threads.size;
    g_pc.waiting_jobs.hwm = g_pc.waiting_jobs.size;
    g_pc.jobs_free_list.hwm = g_pc.jobs_free_list.size;
    pthread_mutex_unlock(&g_pc.mutex);
    pthread_mutex_unlock(&mutex);
    slapi_ch_free((void**)&oldthreads);
}

/*
 * Collect op_threads monitoring statistics
 */
static void
op_thread_get_stat(op_thread_stats_t *stats)
{
    pthread_mutex_lock(&g_pc.mutex);
    stats->waitingthreads = g_pc.waiting_threads.size;
    stats->busythreads = g_pc.busy_threads.size;
    stats->maxbusythreads = g_pc.busy_threads.hwm;
    stats->waitingjobs = g_pc.waiting_jobs.size;
    stats->maxwaitingjobs = g_pc.waiting_jobs.hwm;
    pthread_mutex_unlock(&g_pc.mutex);
}

/*
 * Create a pool of threads for handling the operations
 */
void
init_op_threads(int32_t threadnumber)
{
    size_t nb_free_slots = MAX_QUEUED_JOBS;
    pthread_condattr_t condAttr;
    job_t *free_slots;
    int32_t rc;

    /* g_pc.mutex and g_pc.snmp.mutex are statically initialized in libglobs.c */

    /* The job slot condition variable must use the same clock as add_work_q */
    if ((rc = pthread_condattr_init(&condAttr)) != 0) {
        slapi_log_err(SLAPI_LOG_ERR, "init_op_threads",
                      "Cannot create new condition attribute variable.  error %d (%s)\n",
                      rc, strerror(rc));
        exit(-1);
    } else if ((rc = pthread_condattr_setclock(&condAttr, CLOCK_MONOTONIC)) != 0) {
        slapi_log_err(SLAPI_LOG_ERR, "init_op_threads",
                      "Cannot set condition attr clock.  error %d (%s)\n",
                      rc, strerror(rc));
        exit(-1);
    } else if ((rc = pthread_cond_init(&g_pc.jobs_free_cv, &condAttr)) != 0) {
        slapi_log_err(SLAPI_LOG_ERR, "init_op_threads",
                      "Cannot create new condition variable.  error %d (%s)\n",
                      rc, strerror(rc));
        exit(-1);
    }
    pthread_condattr_destroy(&condAttr); /* no longer needed */

    op_stack = PR_CreateStack("connection_operation");
    ll_headinit(&g_pc.waiting_threads);
    ll_headinit(&g_pc.busy_threads);
    ll_headinit(&g_pc.waiting_jobs);
    ll_headinit(&g_pc.jobs_free_list);
    free_slots = (job_t *)slapi_ch_calloc(nb_free_slots, sizeof(job_t));
    g_pc.jobs_free_list.h.data = free_slots;
    for (size_t i=0; i<nb_free_slots; i++) {
        ll_link_before(&g_pc.jobs_free_list.h, &free_slots[i].ll);
    }
    g_pc.threadnumber_cb = op_thread_set_threads_number;
    g_pc.getstats_cb = op_thread_get_stat;
    rc = pthread_key_create(&g_pc.tinfo_key, (void (*)(void*))op_thread_tinfo_destroy);
    if (rc) {
        slapi_log_err(SLAPI_LOG_ERR, "init_op_threads",
                      "Failed to initialize thread specific data key. error %d (%s)\n",
                      rc, strerror(rc));
        exit(-1);
    }
    slapi_atomic_store_32(&g_pc.tinfo_key_ready, 1, __ATOMIC_RELEASE);
    g_pc.nbcpus = util_get_capped_hardware_threads(1, MAX_THREADS);
    op_thread_set_threads_number(threadnumber);
}

static void
referral_mode_reply(Slapi_PBlock *pb)
{
    struct slapdplugin *plugin;
    plugin = (struct slapdplugin *)slapi_ch_calloc(1, sizeof(struct slapdplugin));
    if (plugin != NULL) {
        struct berval *urls[2], url;
        char *refer;
        refer = config_get_referral_mode();
        slapi_pblock_set(pb, SLAPI_PLUGIN, plugin);
        set_db_default_result_handlers(pb);
        urls[0] = &url;
        urls[1] = NULL;
        url.bv_val = refer;
        url.bv_len = refer ? strlen(refer) : 0;
        slapi_send_ldap_result(pb, LDAP_REFERRAL, NULL, NULL, 0, urls);
        slapi_ch_free((void **)&plugin);
        slapi_ch_free((void **)&refer);
    }
}

static int
connection_need_new_password(const Connection *conn, const Operation *op, Slapi_PBlock *pb)
{
    int32_t log_format = config_get_accesslog_log_format();
    int rc = 0;
    /*
     * add tag != LDAP_REQ_SEARCH to allow admin server 3.5 to do
     * searches when the user needs to reset
     * the pw the first time logon.
     */

    if (conn->c_needpw && op->o_tag != LDAP_REQ_MODIFY &&
        op->o_tag != LDAP_REQ_BIND && op->o_tag != LDAP_REQ_UNBIND &&
        op->o_tag != LDAP_REQ_ABANDON && op->o_tag != LDAP_REQ_EXTENDED)
    {
        slapi_add_pwd_control(pb, LDAP_CONTROL_PWEXPIRED, 0);

        if (log_format != LOG_FORMAT_DEFAULT) {
            slapd_log_pblock logpb = {0};
            slapd_log_pblock_init(&logpb, log_format, pb);
            logpb.conn_time = conn->c_starttime;
            logpb.conn_id = conn->c_connid;
            logpb.op_id = op->o_opid;
            logpb.request_controls = operation_get_req_controls(op);
            logpb.response_controls = operation_get_result_controls(op);
            logpb.msg = "UNPROCESSED OPERATION - need new password";
            slapd_log_access_error(&logpb);
        } else {
            slapi_log_access(LDAP_DEBUG_STATS, "conn=%" PRIu64 " op=%d %s\n",
                             conn->c_connid, op->o_opid,
                             "UNPROCESSED OPERATION - need new password");
        }
        send_ldap_result(pb, LDAP_UNWILLING_TO_PERFORM,
                         NULL, NULL, 0, NULL);
        rc = 1;
    }
    return rc;
}

static void
connection_dispatch_operation(Connection *conn, Operation *op, Slapi_PBlock *pb)
{
    int32_t minssf = conn->c_minssf;
    int32_t minssf_exclude_rootdse = conn->c_minssf_exclude_rootdse;
    int32_t log_format = config_get_accesslog_log_format();

#ifdef TCP_CORK
    int32_t enable_nagle = conn->c_enable_nagle;
    int32_t pop_cork = 0;
#endif

    /* Set the connid and op_id to be used by internal op logging */
    slapi_td_reset_internal_logging(conn->c_connid, op->o_opid, conn->c_starttime);

    /* Get the effective key length now since the first SSL handshake should be complete */
    connection_set_ssl_ssf(conn);

    /* Copy the Connection DN and SSF into the operation struct */
    op_copy_identity(conn, op);

    if (slapi_operation_is_flag_set(op, OP_FLAG_REPLICATED)) {
        /* If it is replicated op, ignore the maxbersize. */
        ber_len_t maxbersize = 0;
        ber_sockbuf_ctrl(conn->c_sb, LBER_SB_OPT_SET_MAX_INCOMING, &maxbersize);
    }

    /* Set the start time */
    slapi_operation_set_time_started(op);

    /* difficult to detect false asynch operations
     * Indeed because of scheduling of threads a previous
     * operation may have sent its result but not yet updated
     * the completed count.
     * To avoid false positive lets set a limit of 2.
     */
    if ((conn->c_opsinitiated - conn->c_opscompleted) > 2) {
        unsigned int opnote;
        opnote = slapi_pblock_get_operation_notes(pb);
        opnote |= SLAPI_OP_NOTE_ASYNCH_OP; /* the operation is dispatch while others are running */
        slapi_pblock_set_operation_notes(pb, opnote);
    }

    /* If the minimum SSF requirements are not met, only allow
     * bind and extended operations through.  The bind and extop
     * code will ensure that only SASL binds and startTLS are
     * allowed, which gives the connection a chance to meet the
     * SSF requirements.  We also allow UNBIND and ABANDON.*/
    /*
     * If nsslapd-minssf-exclude-rootdse is on, we have to go to the
     * next step and check if the operation is against rootdse or not.
     * Once found it's not on rootdse, return LDAP_UNWILLING_TO_PERFORM there.
     */
    if (!minssf_exclude_rootdse &&
        (conn->c_sasl_ssf < minssf) && (conn->c_ssl_ssf < minssf) &&
        (conn->c_local_ssf < minssf) && (op->o_tag != LDAP_REQ_BIND) &&
        (op->o_tag != LDAP_REQ_EXTENDED) && (op->o_tag != LDAP_REQ_UNBIND) &&
        (op->o_tag != LDAP_REQ_ABANDON))
    {
        if (log_format != LOG_FORMAT_DEFAULT) {
            slapd_log_pblock logpb = {0};
            slapd_log_pblock_init(&logpb, log_format, pb);
            logpb.conn_time = conn->c_starttime;
            logpb.conn_id = conn->c_connid;
            logpb.op_id = op->o_opid;
            logpb.local_ssf = conn->c_local_ssf;
            logpb.ssl_ssf = conn->c_ssl_ssf;
            logpb.sasl_ssf = conn->c_sasl_ssf;
            logpb.msg = "UNPROCESSED OPERATION - Insufficient SSF";
            slapd_log_access_ssf_error(&logpb);
        } else {
            slapi_log_access(LDAP_DEBUG_STATS,
                             "conn=%" PRIu64 " op=%d UNPROCESSED OPERATION"
                             " - Insufficient SSF (local_ssf=%d sasl_ssf=%d ssl_ssf=%d)\n",
                             conn->c_connid, op->o_opid, conn->c_local_ssf,
                             conn->c_sasl_ssf, conn->c_ssl_ssf);
        }

        send_ldap_result(pb, LDAP_UNWILLING_TO_PERFORM, NULL,
                         "Minimum SSF not met.", 0, NULL);
        return;
    }

    /* If anonymous access is disabled and the connection is
     * not authenticated, only allow bind and extended operations.
     * We allow extended operations so one can do a startTLS prior
     * to binding to protect their credentials in transit.
     * We also allow UNBIND and ABANDON.
     *
     * If anonymous access is only allowed for root DSE searches,
     * we let SEARCH operations through as well.  The search code
     * is responsible for checking if the operation is a root DSE
     * search. */
    if ((slapi_sdn_get_dn(&(op->o_sdn)) == NULL) &&
        /* anon access off and something other than BIND, EXTOP, UNBIND or ABANDON */
        (((conn->c_anon_access == SLAPD_ANON_ACCESS_OFF) && (op->o_tag != LDAP_REQ_BIND) &&
          (op->o_tag != LDAP_REQ_EXTENDED) && (op->o_tag != LDAP_REQ_UNBIND) && (op->o_tag != LDAP_REQ_ABANDON)) ||
         /* root DSE access only and something other than BIND, EXTOP, UNBIND, ABANDON, or SEARCH */
         ((conn->c_anon_access == SLAPD_ANON_ACCESS_ROOTDSE) && (op->o_tag != LDAP_REQ_BIND) &&
          (op->o_tag != LDAP_REQ_EXTENDED) && (op->o_tag != LDAP_REQ_UNBIND) &&
          (op->o_tag != LDAP_REQ_ABANDON) && (op->o_tag != LDAP_REQ_SEARCH))))
    {
        if (log_format != LOG_FORMAT_DEFAULT) {
            slapd_log_pblock logpb = {0};
            slapd_log_pblock_init(&logpb, log_format, pb);
            logpb.conn_time = conn->c_starttime;
            logpb.conn_id = conn->c_connid;
            logpb.op_id = op->o_opid;
            logpb.msg = "UNPROCESSED OPERATION - Anonymous access not allowed";
            slapd_log_access_error(&logpb);
        } else {
            slapi_log_access(LDAP_DEBUG_STATS,
                             "conn=%" PRIu64 " op=%d UNPROCESSED OPERATION"
                             " - Anonymous access not allowed\n",
                             conn->c_connid, op->o_opid);
        }

        send_ldap_result(pb, LDAP_INAPPROPRIATE_AUTH, NULL,
                         "Anonymous access is not allowed.",
                         0, NULL);
        return;
    }

    /* process the operation */
    switch (op->o_tag) {
    case LDAP_REQ_BIND:
        operation_set_type(op, SLAPI_OPERATION_BIND);
        do_bind(pb);
        break;

    case LDAP_REQ_UNBIND:
        operation_set_type(op, SLAPI_OPERATION_UNBIND);
        do_unbind(pb);
        break;

    case LDAP_REQ_ADD:
        operation_set_type(op, SLAPI_OPERATION_ADD);
        do_add(pb);
        break;

    case LDAP_REQ_DELETE:
        operation_set_type(op, SLAPI_OPERATION_DELETE);
        do_delete(pb);
        break;

    case LDAP_REQ_MODRDN:
        operation_set_type(op, SLAPI_OPERATION_MODRDN);
        do_modrdn(pb);
        break;

    case LDAP_REQ_MODIFY:
        operation_set_type(op, SLAPI_OPERATION_MODIFY);
        do_modify(pb);
        break;

    case LDAP_REQ_COMPARE:
        operation_set_type(op, SLAPI_OPERATION_COMPARE);
        do_compare(pb);
        break;

    case LDAP_REQ_SEARCH:
        operation_set_type(op, SLAPI_OPERATION_SEARCH);

/* On Linux we can use TCP_CORK to get us 5-10% speed benefit when one entry is returned */
/* Nagle needs to be turned _on_, the default is _on_ on linux, in daemon.c */
#ifdef TCP_CORK
        if (enable_nagle && !conn->c_unix_local) {
            int i = 1;
            int ret = setsockopt(conn->c_sd, IPPROTO_TCP, TCP_CORK, &i, sizeof(i));
            if (ret < 0) {
                slapi_log_err(SLAPI_LOG_ERR, "connection_dispatch_operation",
                              "Failed to set TCP_CORK on connection %" PRIu64 "\n", conn->c_connid);
            }
            pop_cork = 1;
        }
#endif
        do_search(pb);

#ifdef TCP_CORK
        if (pop_cork) {
            /* Clear TCP_CORK to flush any unsent data but only if not LDAPI*/
            int i = 0;
            int ret = setsockopt(conn->c_sd, IPPROTO_TCP, TCP_CORK, &i, sizeof(i));
            if (ret < 0) {
                slapi_log_err(SLAPI_LOG_ERR, "connection_dispatch_operation",
                              "Failed to clear TCP_CORK on connection %" PRIu64 "\n", conn->c_connid);
            }
        }
#endif

        break;

    /* for some strange reason, the console is using this old obsolete
     * value for ABANDON so we have to support it until the console
     * get fixed
     * otherwise the console has VERY BAD performances when a fair amount
     * of entries are created in the DIT
     */
    case LDAP_REQ_ABANDON_30:
    case LDAP_REQ_ABANDON:
        operation_set_type(op, SLAPI_OPERATION_ABANDON);
        do_abandon(pb);
        break;

    case LDAP_REQ_EXTENDED:
        operation_set_type(op, SLAPI_OPERATION_EXTENDED);
        do_extended(pb);
        break;

    default:
        slapi_log_err(SLAPI_LOG_ERR,
                      "connection_dispatch_operation", "Ignoring unknown LDAP request (conn=%" PRIu64 ", tag=0x%lx)\n",
                      conn->c_connid, op->o_tag);
        break;
    }
}

/* this function should be called under c_mutex */
int
connection_release_nolock_ext(Connection *conn, int release_only)
{
    if (conn->c_refcnt <= 0) {
        slapi_log_err(SLAPI_LOG_ERR, "connection_release_nolock_ext",
                      "conn=%" PRIu64 " fd=%d Attempt to release connection that is not acquired\n",
                      conn->c_connid, conn->c_sd);
        PR_ASSERT(PR_FALSE);
        return -1;
    } else {
        conn->c_refcnt--;

        return 0;
    }
}

int
connection_release_nolock(Connection *conn)
{
    return connection_release_nolock_ext(conn, 0);
}

/* this function should be called under c_mutex */
int
connection_acquire_nolock_ext(Connection *conn, int allow_when_closing)
{
    /* connection in the closing state can't be acquired */
    if (!allow_when_closing && (conn->c_flags & CONN_FLAG_CLOSING)) {
        /* This may happen while other threads are still working on this connection */
        slapi_log_err(SLAPI_LOG_ERR, "connection_acquire_nolock_ext",
                      "conn=%" PRIu64 " fd=%d Attempt to acquire connection in the closing state\n",
                      conn->c_connid, conn->c_sd);
        return -1;
    } else {
        conn->c_refcnt++;
        return 0;
    }
}

int
connection_acquire_nolock(Connection *conn)
{
    return connection_acquire_nolock_ext(conn, 0);
}

/* returns non-0 if connection can be reused and 0 otherwise */
int
connection_is_free(Connection *conn, int use_lock)
{
    int rc = 0;

    if (use_lock) {
        /* If the lock is held, someone owns this! */
        if (pthread_mutex_trylock(&(conn->c_mutex)) != 0) {
            return 0;
        }
    }
    rc = conn->c_sd == SLAPD_INVALID_SOCKET && conn->c_refcnt == 0 &&
         !(conn->c_flags & CONN_FLAG_CLOSING);
    if (use_lock) {
        pthread_mutex_unlock(&(conn->c_mutex));
    }

    return rc;
}

int
connection_is_active_nolock(Connection *conn)
{
    return (conn->c_sd != SLAPD_INVALID_SOCKET) &&
           !(conn->c_flags & CONN_FLAG_CLOSING);
}

/* The connection private structure for UNIX turbo mode */
struct Conn_private
{
    int previous_op_count;            /* the operation counter value last time we sampled it, used to compute operation rate */
    int operation_rate;               /* rate (ops/sample period) at which this connection has been processing operations */
    time_t previous_count_check_time; /* The wall clock time we last sampled the operation count */
    size_t c_buffer_size;             /* size of the socket read buffer */
    char *c_buffer;                   /* pointer to the socket read buffer */
    size_t c_buffer_bytes;            /* number of bytes currently stored in the buffer */
    size_t c_buffer_offset;           /* offset to the location of new data in the buffer */
    int use_buffer;                   /* if true, use the buffer - if false, ber_get_next reads directly from socket */
};

/* Copy up to bytes_to_read bytes from b into return_buffer.
 * Returns a count of bytes copied (always >= 0).
 */
ber_slen_t
openldap_read_function(Sockbuf_IO_Desc *sbiod, void *buf, ber_len_t len)
{
    Connection *conn = NULL;
    /* copy up to bytes_to_read bytes into the caller's buffer, return the number of bytes copied */
    ber_slen_t bytes_to_copy = 0;
    char *readbuf; /* buffer to "read" from */
    size_t max;    /* number of bytes currently stored in the buffer */
    size_t offset; /* offset to the location of new data in the buffer */

    PR_ASSERT(sbiod);
    PR_ASSERT(sbiod->sbiod_pvt);

    conn = (Connection *)sbiod->sbiod_pvt;

    if (CONNECTION_BUFFER_OFF == conn->c_private->use_buffer) {
        bytes_to_copy = PR_Recv(conn->c_prfd, buf, len, 0, PR_INTERVAL_NO_WAIT);
        goto done;
    }

    PR_ASSERT(conn->c_private->c_buffer);

    readbuf = conn->c_private->c_buffer;
    max = conn->c_private->c_buffer_bytes;
    offset = conn->c_private->c_buffer_offset;

    if (len <= (max - offset)) {
        bytes_to_copy = len; /* we have enough buffered data */
    } else {
        bytes_to_copy = max - offset; /* just return what we have */
    }

    if (bytes_to_copy <= 0) {
        bytes_to_copy = 0; /* never return a negative result */
                           /* in this case, we don't have enough data to satisfy the
           caller, so we have to let it know we need more */
#if defined(EWOULDBLOCK)
        errno = EWOULDBLOCK;
#elif defined(EAGAIN)
        errno = EAGAIN;
#endif
        PR_SetError(PR_WOULD_BLOCK_ERROR, 0);
    } else {
        /* copy buffered data into output buf */
        SAFEMEMCPY(buf, readbuf + offset, bytes_to_copy);
        conn->c_private->c_buffer_offset += bytes_to_copy;
    }
done:
    return bytes_to_copy;
}

int
connection_new_private(Connection *conn)
{
    if (NULL == conn->c_private) {
        Conn_private *new_private = (Conn_private *)slapi_ch_calloc(1, sizeof(Conn_private));
        if (NULL == new_private) {
            /* memory allocation failed */
            return -1;
        }
        conn->c_private = new_private;
        conn->c_private->use_buffer = config_get_connection_buffer();
    }

    /* The c_buffer is supposed to be NULL here, cleaned by connection_cleanup,
       double check to avoid memory leak */
    if ((CONNECTION_BUFFER_OFF != conn->c_private->use_buffer) && (NULL == conn->c_private->c_buffer)) {
        conn->c_private->c_buffer = (char *)slapi_ch_malloc(LDAP_SOCKET_IO_BUFFER_SIZE);
        if (NULL == conn->c_private->c_buffer) {
            /* memory allocation failure */
            return -1;
        }
        conn->c_private->c_buffer_size = LDAP_SOCKET_IO_BUFFER_SIZE;
    }

    /*
     * Clear the private structure, preserving the buffer and length in
     * case we are reusing the buffer.
     */
    {
        char *c_buffer = conn->c_private->c_buffer;
        size_t c_buffer_size = conn->c_private->c_buffer_size;
        int use_buffer = conn->c_private->use_buffer;

        memset(conn->c_private, 0, sizeof(Conn_private));
        conn->c_private->c_buffer = c_buffer;
        conn->c_private->c_buffer_size = c_buffer_size;
        conn->c_private->use_buffer = use_buffer;
    }

    return 0;
}

static void
connection_free_private_buffer(Connection *conn)
{
    if (NULL != conn->c_private) {
        slapi_ch_free((void *)&(conn->c_private->c_buffer));
    }
}

/*
 * Turbo Mode:
 * Turbo Connection Mode is designed to more efficiently
 * serve a small number of highly active connections performing
 * mainly search operations. It is only used on UNIX---completion
 * ports on NT make it unnecessary.
 * A connection can be in turbo mode, or not in turbo mode.
 * For non-turbo mode, the code path is the same as was before:
 * worker threads wait on a condition variable for work.
 * When they awake they consult the operation queue for
 * something to do, read the operation from the connection's socket,
 * perform the operation and go back to waiting on the condition variable.
 * In Turbo Mode, a worker thread becomes associated with a connection.
 * It then waits not on the condition variable, but directly on read ready
 * state on the connection's socket. When new data arrives, it decodes
 * the operation and executes it, and then goes back to read another
 * operation from the same socket, or block waiting on new data.
 * The read is done non-blocking, wait in poll with a timeout.
 *
 * There is a mechanism to ensure that only the most active
 * connections are in turbo mode at any time. If this were not
 * the case we could starve out some client operation requests
 * due to waiting on I/O in many turbo threads at the same time.
 *
 * Each worker thread periodically  (every 10 seconds) examines
 * the activity level for the connection it is processing.
 * This applies regardless of whether the connection is
 * currently in turbo mode or not. Activity is measured as
 * the number of operations initiated since the last check was done.
 * The N connections with the highest activity level are allowed
 * to enter turbo mode. If the current connection is in the top N,
 * then we decide to enter turbo mode. If the current connection
 * is no longer in the top N, then we leave turbo mode.
 * The decision to enter or leave turbo mode is taken under
 * the connection mutex, preventing race conditions where
 * more than one thread can change the turbo state of a connection
 * concurrently.
 */


/* The connection status values are defined in wthreads.h (conn_status_t) */

#define CONN_TURBO_TIMEOUT_INTERVAL 100 /* milliseconds */
#define CONN_TURBO_TIMEOUT_MAXIMUM 5 /* attempts * interval IE 2000ms with 400 * 5 */
#define CONN_TURBO_CHECK_INTERVAL 5      /* seconds */
#define CONN_TURBO_PERCENTILE 50         /* proportion of threads allowed to be in turbo mode */
#define CONN_TURBO_HYSTERESIS 0          /* avoid flip flopping in and out of turbo mode */

void
connection_make_new_pb(Slapi_PBlock *pb, Connection *conn)
{
    struct Slapi_op_stack *stack_obj = NULL;
    /* we used to malloc/free the pb for each operation - now, just use a local stack pb
     * in connection_threadmain, and just clear it out
     */
    /* *ppb = (Slapi_PBlock *) slapi_ch_calloc( 1, sizeof(Slapi_PBlock) ); */
    /* *ppb = slapi_pblock_new(); */
    slapi_pblock_set(pb, SLAPI_CONNECTION, conn);
    stack_obj = connection_get_operation();
    slapi_pblock_set(pb, SLAPI_OPERATION, stack_obj->op);
    slapi_pblock_set_op_stack_elem(pb, stack_obj);
    connection_add_operation(conn, stack_obj->op);
}

/*
 * Hand the operation prepared by connection_activity() over to this worker
 * thread.  The operation is already linked in conn->c_ops: only the pblock
 * has to be set up.
 * Caller should hold conn->c_mutex.
 */
static void
connection_set_new_op_in_pb(Slapi_PBlock *pb, Connection *conn, struct Slapi_op_stack *op_stack_obj)
{
    Slapi_Operation *op = op_stack_obj->op;

    slapi_pblock_set(pb, SLAPI_CONNECTION, conn);
    slapi_pblock_set_op_stack_elem(pb, op_stack_obj);
    slapi_pblock_set(pb, SLAPI_OPERATION, op);
    if (conn->c_flagblocked) {
        /* flag this new operation that it was blocked by maxthreadperconn */
        slapi_pblock_set_operation_notes(pb, SLAPI_OP_NOTE_ASYNCH_BLOCKED);
        conn->c_flagblocked = false;
    }
    fgot_end(op, FGOT_WQ);

    /*
     * Capture the thread pool state the operation has been waiting in,
     * for the STAT records of the access log.
     *   - this job is no more in the queue, so get_work_q_size() returns the
     *     number of other operations still waiting
     *   - this thread is already accounted as busy
     */
    if (LDAP_STAT_THREAD_POOL & config_get_statlog_level()) {
        op->o_wbusy = get_busy_worker_count();
        op->o_wmax = config_get_threadnumber();
        op->o_wqdepth = get_work_q_size();
    }
#ifdef USDT
    STAP_PROBE3(ns-slapd, work_q__dequeue, conn->c_connid, op->o_opid,
                get_work_q_size());
#endif
}

static conn_status_t
connection_wait_for_new_work(Slapi_PBlock *pb, pc_tinfo_t *tinfo)
{
    struct Slapi_op_stack *op_stack_obj = NULL;
    struct conn *conn = NULL;
    ll_list_t *job = NULL;

    pthread_mutex_lock(&tinfo->mutex);
    for (;;) {
        if (tinfo->conn) {
            /* A job have been specifically assigned for this thread */
            conn = tinfo->conn;
            op_stack_obj = tinfo->op_stack;
            tinfo->conn = NULL;
            tinfo->op_stack = NULL;
            pthread_mutex_unlock(&tinfo->mutex);
            pthread_mutex_lock(&(conn->c_mutex));
            connection_set_new_op_in_pb(pb, conn, op_stack_obj);
            pthread_mutex_unlock(&(conn->c_mutex));
            return CONN_FOUND_WORK_TO_DO;
        }
        /* Nothing specifically assigned for this thread */
        if (tinfo->closing) {
            pthread_mutex_unlock(&tinfo->mutex);
            return CONN_SHUTDOWN;
        }
        pthread_mutex_unlock(&tinfo->mutex);
        pthread_mutex_lock(&g_pc.mutex);
        if (tinfo->conn) {
            /*
             * add_work_q picked this thread and assigned it a job in the
             * window where no lock was held: process that job first.
             * (add_work_q sets tinfo->conn while holding g_pc.mutex, so
             * reading it here is safe; only this thread clears it)
             */
            pthread_mutex_unlock(&g_pc.mutex);
            pthread_mutex_lock(&tinfo->mutex);
            continue;
        }
        if (ll_is_empty(&g_pc.waiting_jobs)) {
            /*
             * And nothing either in the global queue ==> lets wait.
             * tinfo->conn is NULL and cannot change while g_pc.mutex is
             * held: a thread in the waiting list never has a pending job.
             */
            ll_unlink(&tinfo->q);
            ll_link_after(&g_pc.waiting_threads.h, &tinfo->q);
            pthread_mutex_unlock(&g_pc.mutex);
            pthread_mutex_lock(&tinfo->mutex);
            /*
             * Recheck both predicates: a job assignment or a closing
             * request signaled while tinfo->mutex was released would
             * otherwise be missed and the thread would sleep forever.
             */
            if (tinfo->conn || tinfo->closing) {
                continue;
            }
            pthread_cond_wait(&tinfo->cv, &tinfo->mutex);
            continue;
        }
        /*
         * Lets be sure that thread is in busy mode
         * It is already the case if add_q_work has set tinfo->conn
         * but not if pthread_cond_wait get interrupted ( by SIGPIPE ? )
         */
        ll_unlink(&tinfo->q);
        ll_link_after(&g_pc.busy_threads.h, &tinfo->q);

        /* Lets pick first job in waiting queue */
        job = g_pc.waiting_jobs.h.next;
        conn = job->data;
        op_stack_obj = ((job_t *)job)->op_stack;
        job->data = NULL;
        ((job_t *)job)->op_stack = NULL;
        ll_unlink(job);
        if (((job_t *)job)->overflow) {
            /* Not one of the preallocated slots (see add_work_q) */
            pthread_mutex_unlock(&g_pc.mutex);
            slapi_ch_free((void **)&job);
        } else {
            ll_link_after(&g_pc.jobs_free_list.h, job);
            if (g_pc.jobs_free_waiters > 0) {
                /* A listener thread is held back waiting for this slot */
                pthread_cond_signal(&g_pc.jobs_free_cv);
            }
            pthread_mutex_unlock(&g_pc.mutex);
        }
        pthread_mutex_lock(&(conn->c_mutex));
        connection_set_new_op_in_pb(pb, conn, op_stack_obj);
        pthread_mutex_unlock(&(conn->c_mutex));
        conn = NULL;
        job = NULL;
        return CONN_FOUND_WORK_TO_DO;
    }
}

#include "openldapber.h"

/*
 * Check whether the extended operation is StartTLS.
 */
static bool
connection_is_start_tls(Operation *op)
{
    BerElement *ber = NULL;
    char *oid = NULL;
    int is_starttls = 0;

    if (op == NULL || op->o_ber == NULL || op->o_tag != LDAP_REQ_EXTENDED) {
        return 0;
    }

    ber = ber_dup(op->o_ber);
    if (ber == NULL) {
        return 0;
    }
    if (ber_scanf(ber, "{a", &oid) != LBER_ERROR && oid != NULL) {
        is_starttls = (strcmp(oid, START_TLS_OID) == 0);
    }
    slapi_ch_free_string(&oid);
    /* Free the dup, not the riginal ber. */
    ber_free(ber, 0);
    return is_starttls;
}

static ber_tag_t
_ber_get_len(BerElement *ber, ber_len_t *lenp)
{
    OLBerElement *lber = (OLBerElement *)ber;

    if (NULL == lenp) {
        return LBER_DEFAULT;
    }
    *lenp = 0;
    if (NULL == lber) {
        return LBER_DEFAULT;
    }
    *lenp = lber->ber_len;
    return lber->ber_tag;
}

/*
 * Utility function called by  connection_read_operation(). This is a
 * small wrapper on top of libldap's ber_get_next_buffer_ext().
 *
 * Caller must hold conn->c_mutex
 *
 * Return value:
 *   0: Success
 *      case 1) If there was not enough data in the buffer to complete the
 *      message, go to the next cycle. In this case, bytes_scanned is set
 *      to a positive number and *tagp is set to LBER_DEFAULT.
 *      case 2) Complete.  *tagp == (tag of the message) and bytes_scanned is
 *      set to a positive number.
 *  -1: Failure
 *      case 1) *tagp == LBER_OVERFLOW: the length is either bigger than
 *      ber_uint_t type or the value preset via
 *      LBER_SOCKBUF_OPT_MAX_INCOMING_SIZE option
 *      case 2) *tagp == LBER_DEFAULT: memory error or tag mismatch
 */
static int
get_next_from_buffer(void *buffer __attribute__((unused)), size_t buffer_size __attribute__((unused)), ber_len_t *lenp, ber_tag_t *tagp, BerElement *ber, Connection *conn)
{
    PRErrorCode err = 0;
    PRInt32 syserr = 0;
    ber_len_t bytes_scanned = 0;

    *lenp = 0;
    *tagp = ber_get_next(conn->c_sb, &bytes_scanned, ber);
    /* openldap ber_get_next doesn't return partial bytes_scanned if it hasn't
       read a whole pdu - so we have to check the errno for the
       "would block" condition meaning openldap needs more data to read */
    if ((LBER_OVERFLOW == *tagp || LBER_DEFAULT == *tagp) && 0 == bytes_scanned &&
        !SLAPD_SYSTEM_WOULD_BLOCK_ERROR(errno)) {
        if ((LBER_OVERFLOW == *tagp) || (errno == ERANGE)) {
            ber_len_t maxbersize = conn->c_maxbersize;
            ber_len_t tmplen = 0;
            (void)_ber_get_len(ber, &tmplen);
            /* openldap does not differentiate between length == 0
               and length > max - all we know is that there was a
               problem with the length - assume too big */
            err = SLAPD_DISCONNECT_BER_TOO_BIG;
            log_ber_too_big_error(conn, tmplen, maxbersize);
        } else {
            err = SLAPD_DISCONNECT_BAD_BER_TAG;
        }
        syserr = errno;
        /* Bad stuff happened, like the client sent us some junk */
        slapi_log_err(SLAPI_LOG_CONNS, "get_next_from_buffer",
                      "ber_get_next failed for connection %" PRIu64 "\n", conn->c_connid);
        /* reset private buffer */
        conn->c_private->c_buffer_bytes = conn->c_private->c_buffer_offset = 0;

        /* drop connection */
        disconnect_server_nomutex(conn, conn->c_connid, -1, err, syserr);
        return -1;
    } else if (CONNECTION_BUFFER_OFF == conn->c_private->use_buffer) {
        *lenp = bytes_scanned;
        if ((LBER_OVERFLOW == *tagp || LBER_DEFAULT == *tagp) && 0 == bytes_scanned &&
            SLAPD_SYSTEM_WOULD_BLOCK_ERROR(errno)) {
            return -2; /* tells connection_read_operation we need to try again */
        }
    } /* else, openldap_read_function will advance c_buffer_offset,
         nothing to do (we had to previously with mozldap) */
    return 0;
}

/* Either read read data into the connection buffer, or fail with err set */
static int
connection_read_ldap_data(Connection *conn, PRInt32 *err)
{
    int ret = 0;
    ret = PR_Recv(conn->c_prfd, conn->c_private->c_buffer, conn->c_private->c_buffer_size, 0, PR_INTERVAL_NO_WAIT);
    if (ret < 0) {
        *err = PR_GetError();
    } else if (CONNECTION_BUFFER_ADAPT == conn->c_private->use_buffer) {
        if ((ret == conn->c_private->c_buffer_size) && (conn->c_private->c_buffer_size < BUFSIZ)) {
            /* we read exactly what we requested - there could be more that we could have read */
            /* so increase the buffer size */
            conn->c_private->c_buffer_size *= 2;
            if (conn->c_private->c_buffer_size > BUFSIZ) {
                conn->c_private->c_buffer_size = BUFSIZ;
            }
            conn->c_private->c_buffer = slapi_ch_realloc(conn->c_private->c_buffer, conn->c_private->c_buffer_size);
        }
    }
    return ret;
}

static size_t
conn_buffered_data_avail_nolock(Connection *conn, int *conn_closed)
{
    if ((conn->c_sd == SLAPD_INVALID_SOCKET) || (conn->c_flags & CONN_FLAG_CLOSING)) {
        /* connection is closed - ignore the buffer */
        *conn_closed = 1;
        return 0;
    } else {
        *conn_closed = 0;
        return conn->c_private->c_buffer_bytes - conn->c_private->c_buffer_offset;
    }
}

/* Function to convert a PRNetAddr to a normalized IPv4 string and keep original address string. */
static void
normalize_IPv4(const PRNetAddr *addr, char *normalizedAddr, size_t normalizedAddrSize, char *originalAddr, size_t originalAddrSize)
{
    /*
     * conn->cin_addr is NULL whenever the peer address could not be resolved
     * when the connection was reset: connection_reset() frees it up front and
     * its final else-branch only re-allocates when c_prfd is NULL, so a TCP
     * client that aborts right after connecting is logged as "unknown" and
     * keeps a NULL cin_addr for the life of the connection.
     * PR_NetAddrToString() would dereference it.
     */
    if (addr == NULL) {
        PL_strncpyz(originalAddr, "unknown", originalAddrSize);
        PL_strncpyz(normalizedAddr, "unknown", normalizedAddrSize);
        return;
    }

    /* Keep the original address string */
    PR_NetAddrToString(addr, originalAddr, originalAddrSize);

    if (PR_IsNetAddrType(addr, PR_IpAddrV4Mapped)) {
        /* Handle IPv4-mapped-to-IPv6 */
        PRNetAddr v4addr;
        /* v4addr gets the lower 32 bits of addr6 (the IPv4 address in the IPv6 format) */
        v4addr.inet.family = PR_AF_INET;
        v4addr.inet.ip = addr->ipv6.ip.pr_s6_addr32[3];
        PR_NetAddrToString(&v4addr, normalizedAddr, normalizedAddrSize);
    } else {
        /* If it's not an IPv4-mapped IPv6 address, just keep the original format */
        strncpy(normalizedAddr, originalAddr, normalizedAddrSize - 1);
        normalizedAddr[normalizedAddrSize - 1] = '\0';
    }
    originalAddr[originalAddrSize - 1] = '\0';
}

/* Upon returning from this function, we have either:
   1. Read a PDU successfully.
   2. Detected some error condition with the connection which requires closing it.
   3. In Turbo mode, we Timed out without seeing any data.

   We also handle the case where we read ahead beyond the current PDU
   by buffering the data and setting the 'remaining_data' flag.

 */
int
connection_read_operation(Connection *conn, Operation *op, ber_tag_t *tag, int *remaining_data)
{
    ber_len_t len = 0;
    int ret = 0;
    int haproxy_rc = 0;
    int32_t waits_done = 0;
    ber_int_t msgid;
    int new_operation = 1; /* Are we doing the first I/O read for a new operation ? */
    PRErrorCode err = 0;
    PRInt32 syserr = 0;
    size_t buffer_data_avail;
    int conn_closed = 0;
    PRNetAddr pr_netaddr_from = {0};
    PRNetAddr pr_netaddr_dest = {0};
    char buf_ip[INET6_ADDRSTRLEN + 1] = {0};
    char buf_haproxy_destip[INET6_ADDRSTRLEN + 1] = {0};
    char str_ip[INET6_ADDRSTRLEN + 1] = {0};
    char str_haproxy_ip[INET6_ADDRSTRLEN + 1] = {0};
    char str_haproxy_destip[INET6_ADDRSTRLEN + 1] = {0};
    int trusted_matches_ip_found = 0;
    int trusted_matches_destip_found = 0;
    struct berval **bvals = NULL;
    int proxy_connection = 0;
    int32_t log_format = config_get_accesslog_log_format();

    pthread_mutex_lock(&(conn->c_mutex));
    /*
     * if the socket is still valid, get the ber element
     * waiting for us on this connection. timeout is handled
     * in the low-level read_function.
     */
    if ((conn->c_sd == SLAPD_INVALID_SOCKET) ||
        (conn->c_flags & CONN_FLAG_CLOSING)) {
        ret = CONN_DONE;
        goto done;
    }

    *tag = LBER_DEFAULT;
    /* First check to see if we have buffered data from "before" */
    if ((buffer_data_avail = conn_buffered_data_avail_nolock(conn, &conn_closed))) {
        /* If so, use that data first */
        if (0 != get_next_from_buffer(conn->c_private->c_buffer + conn->c_private->c_buffer_offset,
                                      buffer_data_avail,
                                      &len, tag, op->o_ber, conn)) {
            ret = CONN_DONE;
            goto done;
        }
        new_operation = 0;
    }

    /* If we still haven't seen a complete PDU, read from the network */
    while (*tag == LBER_DEFAULT) {
        int32_t ioblocktimeout_waits = conn->c_ioblocktimeout / CONN_TURBO_TIMEOUT_INTERVAL;
        /* We should never get here with data remaining in the buffer */
        PR_ASSERT(!new_operation || !conn_buffered_data_avail_nolock(conn, &conn_closed));
        /* We make a non-blocking read call */
        if (CONNECTION_BUFFER_OFF != conn->c_private->use_buffer) {
            /* Process HAProxy header */
            if (conn->c_haproxyheader_read == 0) {
                conn->c_haproxyheader_read = 1;
                /*
                * We only check for HAProxy header if nsslapd-haproxy-trusted-ip is configured.
                * If it is we proceed with the connection only if it's comming from trusted
                * proxy server with correct and complete header.
                */
                if  ((bvals = g_get_haproxy_trusted_ip()) != NULL) {
                    /* Can we have an unknown address at that point? */
                    if ((haproxy_rc = haproxy_receive(conn->c_sd, &proxy_connection, &pr_netaddr_from, &pr_netaddr_dest)) == HAPROXY_ERROR) {
                        slapi_log_err(SLAPI_LOG_CONNS, "connection_read_operation", "Error reading HAProxy header.\n");
                        disconnect_server_nomutex(conn, conn->c_connid, -1, SLAPD_DISCONNECT_PROXY_INVALID_HEADER, EPROTO);
                        ret = CONN_DONE;
                        goto done;
                    }

                    /* If bval is NULL and we don't have an error - we still want the proper log and update */
                    if ((haproxy_rc == HAPROXY_HEADER_PARSED) && (proxy_connection)) {
                        /* Normalize IP addresses for logging */
                        normalize_IPv4(conn->cin_addr, buf_ip, sizeof(buf_ip), str_ip, sizeof(str_ip));
                        normalize_IPv4(&pr_netaddr_dest, buf_haproxy_destip, sizeof(buf_haproxy_destip),
                                       str_haproxy_destip, sizeof(str_haproxy_destip));

                        /* Initialize match result - will be set to 0 if both IPs match */
                        haproxy_rc = -1;

                        /*
                         * Validate connection against trusted IPs/subnets.
                         *
                         * Both the HAProxy client IP and the destination IP from the HAProxy header
                         * must match one of the configured trusted IP addresses or subnets.
                         * This allows configurations where DS instance and HAProxy are on the same machine.
                         *
                         * Uses parsed binary entries for efficient matching during connection handling.
                         */
                        haproxy_trusted_entry_t *parsed_entries = NULL;
                        size_t parsed_count = 0;

                        parsed_entries = g_get_haproxy_trusted_ip_parsed(&parsed_count);

                        if (parsed_entries && parsed_count > 0) {
                            /* Use parsed binary entries for matching */
                            trusted_matches_ip_found = haproxy_ip_matches_parsed(conn->cin_addr,
                                                                                 parsed_entries,
                                                                                 parsed_count);
                            trusted_matches_destip_found = haproxy_ip_matches_parsed(&pr_netaddr_dest,
                                                                                     parsed_entries,
                                                                                     parsed_count);
                        } else {
                            /* Parsed entries should always be available after config load.
                             * If they're not, this indicates a configuration initialization failure. */
                            slapi_log_err(SLAPI_LOG_ERR, "connection_read_operation",
                                          "HAProxy trusted IPs not properly initialized - disconnecting connection\n");
                            disconnect_server_nomutex(conn, conn->c_connid, -1,
                                                      SLAPD_DISCONNECT_PROXY_UNKNOWN, EPROTO);
                            ret = CONN_DONE;
                            goto done;
                        }

                        if (trusted_matches_ip_found && trusted_matches_destip_found) {
                            haproxy_rc = 0;
                        }

                        if (haproxy_rc == -1) {
                            slapi_log_err(SLAPI_LOG_CONNS, "connection_read_operation", "HAProxy header received from unknown source.\n");
                            disconnect_server_nomutex(conn, conn->c_connid, -1, SLAPD_DISCONNECT_PROXY_UNKNOWN, EPROTO);
                            ret = CONN_DONE;
                            goto done;
                        }
                        /* Get the HAProxy header client IP address */
                        PR_NetAddrToString(&pr_netaddr_from, str_haproxy_ip, sizeof(str_haproxy_ip));

                        /* Replace cin_addr and cin_destaddr in the Connection struct with received addresses */
                        slapi_ch_free((void**)&conn->cin_addr);
                        slapi_ch_free((void**)&conn->cin_destaddr);
                        conn->cin_addr = (PRNetAddr*)slapi_ch_malloc(sizeof(PRNetAddr));
                        conn->cin_destaddr = (PRNetAddr*)slapi_ch_malloc(sizeof(PRNetAddr));
                        memcpy(conn->cin_addr, &pr_netaddr_from, sizeof(PRNetAddr));
                        memcpy(conn->cin_destaddr, &pr_netaddr_dest, sizeof(PRNetAddr));
                        conn->c_ipaddr = slapi_ch_strdup(str_haproxy_ip);
                        conn->c_serveripaddr = slapi_ch_strdup(str_haproxy_destip);
                        conn->c_hapoxied = PR_TRUE;

                        if (log_format != LOG_FORMAT_DEFAULT) {
                            slapd_log_pblock logpb = {0};
                            slapd_log_pblock_init(&logpb, log_format, NULL);
                            logpb.conn_time = conn->c_starttime;
                            logpb.conn_id =conn->c_connid;
                            logpb.fd = conn->c_sd;
                            logpb.haproxy_ip = str_haproxy_ip;
                            logpb.haproxy_destip = str_haproxy_destip;
                            logpb.haproxied = true;
                            slapd_log_access_haproxy(&logpb);
                        } else {
                            slapi_log_access(LDAP_DEBUG_STATS,
                                             "conn=%" PRIu64 " fd=%d HAProxy new_address_from=%s to new_address_dest=%s\n",
                                              conn->c_connid, conn->c_sd, str_haproxy_ip, str_haproxy_destip);
                        }
                        slapi_log_security_tcp(conn, SECURITY_HAPROXY_SUCCESS, 0, "");
                    }
                }
            }
            ret = connection_read_ldap_data(conn, &err);
        } else {
            ret = get_next_from_buffer(NULL, 0, &len, tag, op->o_ber, conn);
            if (ret == -1) {
                ret = CONN_DONE;
                goto done; /* get_next_from_buffer does the disconnect stuff */
            } else if (ret == 0) {
                ret = len;
            }
            *remaining_data = 0;
        }
        if (ret <= 0) {
            if (0 == ret) {
                /* Connection is closed */
                disconnect_server_nomutex(conn, conn->c_connid, -1, SLAPD_DISCONNECT_BAD_BER_TAG, 0);
                conn->c_gettingber = 0;
                signal_listner(conn->c_ct_list);
                ret = CONN_DONE;
                goto done;
            }
            /* err = PR_GetError(); */
            /* If we would block, we need to poll for a while */
            syserr = PR_GetOSError();
            if (SLAPD_PR_WOULD_BLOCK_ERROR(err) ||
                SLAPD_SYSTEM_WOULD_BLOCK_ERROR(syserr)) {

                /*
                 * We blocked, is this the first read in a PDU? We don't want to
                 * wait here on a new operation, but we do if there is actually data coming
                 * in and getting queued up.
                 */
                if (new_operation && !conn_buffered_data_avail_nolock(conn, &conn_closed)) {
                    /* If so, we return */
                    ret = CONN_TIMEDOUT;
                    goto done;
                }

                struct PRPollDesc pr_pd;
                PRIntervalTime timeout = PR_MillisecondsToInterval(CONN_TURBO_TIMEOUT_INTERVAL);
                pr_pd.fd = (PRFileDesc *)conn->c_prfd;
                pr_pd.in_flags = PR_POLL_READ;
                pr_pd.out_flags = 0;
                /*
                 * To avoid deadlocks and allow other worker threads to flush
                 * results for this connection, we must yield c_mutex while
                 * waiting for I/O.
                 *
                 * Lock Hierarchy: c_mutex -> c_pdumutex
                 *
                 * We acquire c_pdumutex while holding c_mutex to ensure no other
                 * thread begins a read/write operation during the transition.
                 * We then release c_mutex to allow other threads to access
                 * connection metadata (e.g., for logging or result flushing).
                 */
                PR_Lock(conn->c_pdumutex);
                pthread_mutex_unlock(&(conn->c_mutex));

                /* Admit a pending result writer before polling again. */
                if (slapi_atomic_load_32(&conn->c_pdu_writers_waiting, __ATOMIC_ACQUIRE) > 0) {
                    conn->c_pdu_handoff_pending = PR_TRUE;
                    while (conn->c_pdu_handoff_pending) {
                        if (PR_WaitCondVar(conn->c_pdu_writer_cv, PR_INTERVAL_NO_TIMEOUT) != PR_SUCCESS) {
                            err = PR_GetError();
                            syserr = PR_GetOSError();
                            conn->c_pdu_handoff_pending = PR_FALSE;
                            PR_Unlock(conn->c_pdumutex);
                            pthread_mutex_lock(&(conn->c_mutex));
                            slapi_log_err(SLAPI_LOG_ERR, "connection_read_operation",
                                          "PDU writer wait for connection %" PRIu64 " failed: %d (%s)\n",
                                          conn->c_connid, err, slapd_pr_strerror(err));
                            disconnect_server_nomutex(conn, conn->c_connid, -1, err, syserr);
                            ret = CONN_DONE;
                            goto done;
                        }
                    }
                    /* Recheck the connection after the writer has run. */
                    PR_Unlock(conn->c_pdumutex);
                    pthread_mutex_lock(&(conn->c_mutex));
                    if ((conn->c_sd == SLAPD_INVALID_SOCKET) ||
                        (conn->c_flags & CONN_FLAG_CLOSING)) {
                        ret = CONN_DONE;
                        goto done;
                    }
                    pr_pd.fd = (PRFileDesc *)conn->c_prfd;
                    PR_Lock(conn->c_pdumutex);
                    pthread_mutex_unlock(&(conn->c_mutex));
                }

                ret = PR_Poll(&pr_pd, 1, timeout);

                /*
                 * DEADLOCK AVOIDANCE: We MUST release c_pdumutex BEFORE
                 * re-acquiring c_mutex.
                 *
                 * If we held c_pdumutex while waiting for c_mutex, we could
                 * deadlock with a thread that holds c_mutex and is waiting
                 * for c_pdumutex (e.g., in flush_ber() called from a SASL bind).
                 */
                PR_Unlock(conn->c_pdumutex);
                pthread_mutex_lock(&(conn->c_mutex));

                /* check if the connection was closed while we were waiting */
                if ((conn->c_sd == SLAPD_INVALID_SOCKET) ||
                    (conn->c_flags & CONN_FLAG_CLOSING)) {
                    ret = CONN_DONE;
                    goto done;
                }
                waits_done++;
                /* Did we time out ? */
                if (0 == ret) {
                    /* We timed out, should the server shutdown ? */
                    if (slapi_atomic_load_32(&g_pc.shutdown, __ATOMIC_ACQUIRE)) {
                        ret = CONN_SHUTDOWN;
                        goto done;
                    }
                    /* Loop, unless we exceeded the ioblock timeout */
                    if (waits_done > ioblocktimeout_waits) {
                        slapi_log_err(SLAPI_LOG_CONNS, "connection_read_operation",
                                      "ioblocktimeout expired on connection %" PRIu64 "\n", conn->c_connid);
                        disconnect_server_nomutex(conn, conn->c_connid, -1,
                                                  SLAPD_DISCONNECT_IO_TIMEOUT, 0);
                        ret = CONN_DONE;
                        goto done;
                    } else {

                        /* The turbo mode may cause threads starvation.
                              Do a yield here to reduce the starving.
                        */
                        PR_Sleep(PR_INTERVAL_NO_WAIT);

                        continue;
                    }
                }
                if (-1 == ret) {
                    /* PR_Poll call failed */
                    err = PR_GetError();
                    syserr = PR_GetOSError();
                    slapi_log_err(SLAPI_LOG_ERR, "connection_read_operation",
                                  "PR_Poll for connection %" PRIu64 " returns %d (%s)\n", conn->c_connid, err, slapd_pr_strerror(err));
                    /* If this happens we should close the connection */
                    disconnect_server_nomutex(conn, conn->c_connid, -1, err, syserr);
                    ret = CONN_DONE;
                    goto done;
                }
                slapi_log_err(SLAPI_LOG_CONNS,
                              "connection_read_operation", "connection %" PRIu64 " waited %d times for read to be ready\n", conn->c_connid, waits_done);
            } else {
                /* Some other error, typically meaning bad stuff */
                syserr = PR_GetOSError();
                slapi_log_err(SLAPI_LOG_CONNS, "connection_read_operation",
                              "PR_Recv for connection %" PRIu64 " returns %d (%s)\n", conn->c_connid, err, slapd_pr_strerror(err));
                /* If this happens we should close the connection */
                disconnect_server_nomutex(conn, conn->c_connid, -1, err, syserr);
                ret = CONN_DONE;
                goto done;
            }
        } else {
            /* We read some data off the network, do something with it */
            if (CONNECTION_BUFFER_OFF != conn->c_private->use_buffer) {
                conn->c_private->c_buffer_bytes = ret;
                conn->c_private->c_buffer_offset = 0;

                if (get_next_from_buffer(conn->c_private->c_buffer,
                                         conn->c_private->c_buffer_bytes - conn->c_private->c_buffer_offset,
                                         &len, tag, op->o_ber, conn) != 0) {
                    ret = CONN_DONE;
                    goto done;
                }
            }
            slapi_log_err(SLAPI_LOG_CONNS,
                          "connection_read_operation", "connection %" PRIu64 " read %d bytes\n", conn->c_connid, ret);

            new_operation = 0;
            ret = CONN_FOUND_WORK_TO_DO;
            waits_done = 0; /* got some data: reset counter */
        }
    }
    /* If there is remaining buffered data, set the flag to tell the caller. */
    if (conn_buffered_data_avail_nolock(conn, &conn_closed)) {
        *remaining_data = 1;
    } else if (conn_closed) {
        /* connection closed */
        ret = CONN_DONE;
        goto done;
    }

    if (*tag != LDAP_TAG_MESSAGE) {
        /*
         * We received a non-LDAP message.  Log and close connection.
         */
        slapi_log_err(SLAPI_LOG_ERR,
                      "connection_read_operation", "conn=%" PRIu64 " received a non-LDAP message (tag 0x%lx, expected 0x%lx)\n",
                      conn->c_connid, *tag, LDAP_TAG_MESSAGE);
        disconnect_server_nomutex(conn, conn->c_connid, -1,
                                  SLAPD_DISCONNECT_BAD_BER_TAG, EPROTO);
        ret = CONN_DONE;
        goto done;
    }

    if ((*tag = ber_get_int(op->o_ber, &msgid)) != LDAP_TAG_MSGID) {
        /* log, close and send error */
        slapi_log_err(SLAPI_LOG_ERR,
                      "connection_read_operation", "conn=%" PRIu64 " unable to read tag for incoming request\n", conn->c_connid);
        disconnect_server_nomutex(conn, conn->c_connid, -1, SLAPD_DISCONNECT_BAD_BER_TAG, EPROTO);
        ret = CONN_DONE;
        goto done;
    }
    if (is_ber_too_big(conn, len)) {
        disconnect_server_nomutex(conn, conn->c_connid, -1, SLAPD_DISCONNECT_BER_TOO_BIG, 0);
        ret = CONN_DONE;
        goto done;
    }
    op->o_msgid = msgid;

    *tag = ber_peek_tag(op->o_ber, &len);
    switch (*tag) {
    case LBER_ERROR:
    case LDAP_TAG_LDAPDN: /* optional username, for CLDAP */
        /* log, close and send error */
        slapi_log_err(SLAPI_LOG_ERR,
                      "connection_read_operation", "conn=%" PRIu64 " ber_peek_tag returns 0x%lx\n", conn->c_connid, *tag);
        disconnect_server_nomutex(conn, conn->c_connid, -1, SLAPD_DISCONNECT_BER_PEEK, EPROTO);
        ret = CONN_DONE;
        goto done;
    default:
        break;
    }
    op->o_tag = *tag;
done:
    pthread_mutex_unlock(&(conn->c_mutex));
    return ret;
}

void
connection_make_readable(Connection *conn)
{
    pthread_mutex_lock(&(conn->c_mutex));
    conn->c_gettingber = 0;
    pthread_mutex_unlock(&(conn->c_mutex));
    signal_listner(conn->c_ct_list);
}

void
connection_make_readable_nolock(Connection *conn)
{
    conn->c_gettingber = 0;
    slapi_log_err(SLAPI_LOG_CONNS, "connection_make_readable_nolock", "making readable conn %" PRIu64 " fd=%d\n",
                  conn->c_connid, conn->c_sd);
}

/*
 * Figure out the operation completion rate for this connection
 */
void
connection_check_activity_level(Connection *conn)
{
    int current_count = 0;
    int delta_count = 0;
    pthread_mutex_lock(&(conn->c_mutex));
    /* get the current op count */
    current_count = conn->c_opscompleted;
    /* compare to the previous op count */
    delta_count = current_count - conn->c_private->previous_op_count;
    /* delta is the rate, store that */
    conn->c_private->operation_rate = delta_count;
    /* store current count in the previous count slot */
    conn->c_private->previous_op_count = current_count;
    /* update the last checked time */
    conn->c_private->previous_count_check_time = slapi_current_rel_time_t();
    pthread_mutex_unlock(&(conn->c_mutex));
    slapi_log_err(SLAPI_LOG_CONNS, "connection_check_activity_level", "conn %" PRIu64 " activity level = %d\n", conn->c_connid, delta_count);
}

typedef struct table_iterate_info_struct
{
    int connection_count;
    int rank_count;
    int our_rate;
} table_iterate_info;

int
table_iterate_function(Connection *conn, void *arg)
{
    int ret = 0;
    table_iterate_info *pinfo = (table_iterate_info *)arg;
    pinfo->connection_count++;
    if (conn->c_private->operation_rate > pinfo->our_rate) {
        pinfo->rank_count++;
    }
    return ret;
}

/*
 * Scan the list of active connections, evaluate our relative rank
 * for connection activity.
 */
void
connection_find_our_rank(Connection *conn, int *connection_count, int *our_rank)
{
    table_iterate_info info = {0};
    info.our_rate = conn->c_private->operation_rate;
    connection_table_iterate_active_connections(the_connection_table, &info, &table_iterate_function);
    *connection_count = info.connection_count;
    *our_rank = info.rank_count;
}

/*
 * Evaluate the turbo policy for this connection
 */
void
connection_enter_leave_turbo(Connection *conn, int current_turbo_flag, int *new_turbo_flag)
{
    int current_mode = 0;
    int new_mode = 0;
    int connection_count = 0;
    int our_rank = 0;
    int threshold_rank = 0;
    pthread_mutex_lock(&(conn->c_mutex));
    /* We can already be in turbo mode, or not */
    current_mode = current_turbo_flag;
    if (pagedresults_in_use_nolock(conn)) {
        /* PAGED_RESULTS does not need turbo mode */
        new_mode = 0;
    } else if (conn->c_private->operation_rate == 0) {
        /* The connection is ranked by the passed activities. If some other
         * connection have more activity, increase rank by one. The highest
         * rank is least activity, good candidates to move out of turbo mode.
         * However, if no activity on all the connections, then every
         * connection gets 0 rank, so none move out.
         * No bother to do so much calcuation, short-cut to non-turbo mode
         * if no activities in passed interval */
        new_mode = 0;
    } else {
        double activet = 0.0;
        connection_find_our_rank(conn, &connection_count, &our_rank);
        slapi_log_err(SLAPI_LOG_CONNS, "connection_enter_leave_turbo",
                      "conn %" PRIu64 " turbo rank = %d out of %d conns\n", conn->c_connid, our_rank, connection_count);
        activet = (double)g_get_active_threadcnt();
        threshold_rank = (int)(activet * ((double)CONN_TURBO_PERCENTILE / 100.0));

        /* adjust threshold_rank according number of connections,
         less turbo threads as more connections,
         one measure to reduce thread startvation.
       */
        if (connection_count > threshold_rank) {
            threshold_rank -= (connection_count - threshold_rank) / 5;
        }

        if (current_mode && (our_rank - CONN_TURBO_HYSTERESIS) < threshold_rank) {
            /* We're currently in turbo mode */
            /* Policy says that we stay in turbo mode provided
               connection activity is still high.
             */
            new_mode = 1;
        } else if (!current_mode && (our_rank + CONN_TURBO_HYSTERESIS) < threshold_rank) {
            /* We're currently not in turbo mode */
            /* Policy says that we go into turbo mode if
               recent connection activity is high.
             */
            new_mode = 1;
        }
    }
    pthread_mutex_unlock(&(conn->c_mutex));
    if (current_mode != new_mode) {
        if (current_mode) {
            slapi_log_err(SLAPI_LOG_CONNS, "connection_enter_leave_turbo", "conn %" PRIu64 " leaving turbo mode\n", conn->c_connid);
        } else {
            slapi_log_err(SLAPI_LOG_CONNS, "connection_enter_leave_turbo", "conn %" PRIu64 " entering turbo mode\n", conn->c_connid);
        }
    }
    *new_turbo_flag = new_mode;
}

/*
<<<<<<< HEAD
 * A persistent search holds one max threads per connection slot while it
 * runs, so the connection keeps counting it against
 * nsslapd-maxthreadsperconn.  The worker that dispatched it hands the slot
 * over (start = 1) and ps_send_results() gives it back when the search ends
 * (start = 0).  The search can end, for example on an abandon read by another
 * worker, before the dispatching worker gets here, so whichever of the two
 * comes second gives the slot back.  Caller holds c_mutex.
 */
void
connection_ps_slot_nolock(Connection *conn, int start)
{
    if (start ? ++conn->c_ps_slots > 0 : --conn->c_ps_slots < 0) {
        return;
    }
    if (conn->c_threadnumber == conn->c_max_threads_per_conn) {
        conn->c_flags &= ~CONN_FLAG_MAX_THREADS;
        slapi_counter_decrement(conns_in_maxthreads);
        slapi_counter_decrement(g_get_per_thread_snmp_vars()->ops_tbl.dsConnectionsInMaxThreads);
        conn->c_threadnumber--;
        signal_listner(conn->c_ct_list);
    } else {
        conn->c_threadnumber--;
    }
}

/*
 * Hand back a connection that this worker thread still owns.
 *
 * In turbo mode, or while data read from the client is still buffered, the
 * connection is deliberately kept out of the poll set and the worker holds a
 * reference on it: the worker reads the next request from the socket itself.
 * A worker that stops in that state without calling this strands the
 * connection - no thread owns it and the listener never polls it again, so
 * the client waits for a reply forever.
 */
static void
connection_release_owned(Connection *conn, int maxthreads)
{
    pthread_mutex_lock(&(conn->c_mutex));
    connection_make_readable_nolock(conn);
    if (conn->c_threadnumber == maxthreads) {
        conn->c_flags &= ~CONN_FLAG_MAX_THREADS;
        slapi_counter_decrement(conns_in_maxthreads);
        slapi_counter_decrement(g_get_per_thread_snmp_vars()->ops_tbl.dsConnectionsInMaxThreads);
    }
    conn->c_threadnumber--;
    connection_release_nolock(conn);
    pthread_mutex_unlock(&(conn->c_mutex));
    signal_listner(conn->c_ct_list);
}

static void *
connection_threadmain(void *arg)
{
    Slapi_PBlock *pb = slapi_pblock_new();
    pc_tinfo_t *tinfo = (pc_tinfo_t *) arg;
    uint32_t widx = (uint32_t) tinfo->idx;
    char tname[16];
    snprintf(tname, sizeof(tname), "worker-%d", tinfo->idx);
    slapi_set_thread_name(tname);
    tp_stats_worker_idle(widx);
    /* wait forever for new pb until one is available or shutdown */
    Connection *conn = NULL;
    Operation *op;
    ber_tag_t tag = 0;
    int thread_turbo_flag = 0;
    conn_status_t ret = CONN_FOUND_WORK_TO_DO;
    int more_data = 0;
    int replication_connection = 0; /* If this connection is from a replication supplier, we want to ensure that operation processing is serialized */
    int doshutdown = 0;
    int maxthreads = 0;
    uint64_t worker_asi_version = 0;
    PLHashTable *oid2asi_ht = NULL;
    PLHashTable *name2asi_ht = NULL;
    struct asyntaxinfo *free_list = NULL;

    /* initialize attr syntax hash tables */
    worker_asi_version = init_td_attr_syntax_ht(&name2asi_ht, &oid2asi_ht, &free_list);

    /*
     * Publish the worker context so that g_get_per_thread_snmp_vars() finds
     * this thread counters, and so that the context gets destroyed when the
     * thread exits.
     */
    pthread_setspecific(g_pc.tinfo_key, tinfo);
    pthread_mutex_lock(&g_pc.mutex);
    ll_link_before(&g_pc.waiting_threads.h, &tinfo->q);
    pthread_mutex_unlock(&g_pc.mutex);

    while (1) {
        int is_timedout = 0;
        time_t curtime = 0;
        bool read_handed_off = false;
        bool starttls_operation = false;

        /*
         * A retiring worker (thread number decreased) first processes the
         * requests already buffered for the connection it owns: once the
         * connection is back in the poll set, nothing would trigger their
         * processing because the data is no longer pending on the socket.
         * On server shutdown, leave immediately.
         */
        if (slapi_atomic_load_32(&tinfo->closing, __ATOMIC_ACQUIRE) &&
            (!more_data || slapi_atomic_load_32(&g_pc.shutdown, __ATOMIC_ACQUIRE))) {
            slapi_log_err(SLAPI_LOG_TRACE, "connection_threadmain",
                          "op_thread received shutdown signal\n");
            if (thread_turbo_flag || more_data) {
                /*
                 * This thread is still the owner of 'conn': give it back to
                 * the listener before leaving, otherwise nobody would ever
                 * read from that connection again.
                 * (Without buffered data, the client next request will
                 * make the socket readable)
                 */
                slapi_log_err(SLAPI_LOG_CONNS, "connection_threadmain",
                              "conn %" PRIu64 " released by a closing worker thread - "
                              "thread_turbo_flag %d more_data %d\n",
                              conn->c_connid, thread_turbo_flag, more_data);
                connection_release_owned(conn, maxthreads);
            }
            tp_stats_worker_exited(widx);
            slapi_pblock_destroy(pb);
            goto cleanup;
        }

        if (!thread_turbo_flag && !more_data) {
	        Connection *pb_conn = NULL;

            /* Mark this worker as idle before blocking on the work queue */
            tp_stats_worker_idle(widx);

            /* If more data is left from the previous connection_read_operation,
               we should finish the op now.  Client might be thinking it's
               done sending the request and wait for the response forever.
               [blackflag 624234] */
#ifdef USDT
            STAP_PROBE1(ns-slapd, worker__idle, tinfo->idx);
#endif
            ret = connection_wait_for_new_work(pb, tinfo);

            switch (ret) {
            case CONN_NOWORK:
                continue;
            case CONN_SHUTDOWN:
                slapi_log_err(SLAPI_LOG_TRACE, "connection_threadmain",
                              "op_thread is closing\n");
                tp_stats_worker_exited(widx);
                slapi_pblock_destroy(pb);
                goto cleanup;
            case CONN_FOUND_WORK_TO_DO:
                /* note - don't need to lock here - connection should only
                   be used by this thread - since c_gettingber is set to 1
                   in connection_activity when the conn is added to the
                   work queue, setup_pr_read_pds won't add the connection prfd
                   to the poll list */
                slapi_pblock_get(pb, SLAPI_CONNECTION, &pb_conn);
                if (pb_conn == NULL) {
                    slapi_log_err(SLAPI_LOG_ERR, "connection_threadmain", "pb_conn is NULL\n");
                    tp_stats_worker_exited(widx);
                    slapi_pblock_destroy(pb);
                    goto cleanup;
                }

                pthread_mutex_lock(&(pb_conn->c_mutex));
                if (pb_conn->c_anonlimits_set == 0) {
                    /*
                     * We have a new connection, set the anonymous reslimit idletimeout
                     * if applicable.
                     */
                    char *anon_dn = config_get_anon_limits_dn();
                    int idletimeout;
                    /* If an anonymous limits dn is set, use it to set the limits. */
                    if (anon_dn && (strlen(anon_dn) > 0)) {
                        Slapi_DN *anon_sdn = slapi_sdn_new_normdn_byref(anon_dn);
                        reslimit_update_from_dn(pb_conn, anon_sdn);
                        slapi_sdn_free(&anon_sdn);
                        if (slapi_reslimit_get_integer_limit(pb_conn,
                                                             pb_conn->c_idletimeout_handle,
                                                             &idletimeout) == SLAPI_RESLIMIT_STATUS_SUCCESS) {
                            pb_conn->c_idletimeout = idletimeout;
                        }
                    }
                    slapi_ch_free_string(&anon_dn);
                    /*
                     * Set connection as initialized to avoid setting anonymous limits
                     * multiple times on the same connection
                     */
                    pb_conn->c_anonlimits_set = 1;
                }

                /* must hold c_mutex so that it synchronizes the IO layer push
                 * with a potential pending sasl bind that is registering the IO layer
                 */
                connection_apply_io_layers_or_disconnect(pb_conn);
                pthread_mutex_unlock(&(pb_conn->c_mutex));
                break;
            default:
                break;
            }
        } else {

            /* The turbo mode may cause threads starvation.
               Do a yield here to reduce the starving
            */
            PR_Sleep(PR_INTERVAL_NO_WAIT);

            pthread_mutex_lock(&(conn->c_mutex));
            /* Make our own pb in turbo mode */
            connection_make_new_pb(pb, conn);
            connection_apply_io_layers_or_disconnect(conn);
            pthread_mutex_unlock(&(conn->c_mutex));
            if (!config_check_referral_mode()) {
                slapi_counter_increment(g_get_per_thread_snmp_vars()->server_tbl.dsOpInitiated);
                slapi_counter_increment(g_get_per_thread_snmp_vars()->ops_tbl.dsInOps);
            }
        }
        /*
         * Once we're here we have a pb - mark this worker as busy.
         * The busy/waiting accounting itself is done by the worker thread
         * framework (g_pc.busy_threads / g_pc.waiting_threads).
         */
        tp_stats_worker_busy(widx);
        slapi_pblock_get(pb, SLAPI_CONNECTION, &conn);
        slapi_pblock_get(pb, SLAPI_OPERATION, &op);
        if (conn == NULL || op == NULL) {
            slapi_log_err(SLAPI_LOG_ERR, "connection_threadmain", "NULL param: conn (0x%p) op (0x%p)\n", conn, op);
            tp_stats_worker_exited(widx);
            slapi_pblock_destroy(pb);
            goto cleanup;
        }
        maxthreads = conn->c_max_threads_per_conn;
        more_data = 0;
        ret = connection_read_operation(conn, op, &tag, &more_data);
        if ((ret == CONN_DONE) || (ret == CONN_TIMEDOUT)) {
            slapi_log_err(SLAPI_LOG_CONNS, "connection_threadmain",
                          "conn %" PRIu64 " read not ready due to %d - thread_turbo_flag %d more_data %d "
                          "ops_initiated %d refcnt %d flags %d\n",
                          conn->c_connid, ret, thread_turbo_flag, more_data,
                          conn->c_opsinitiated, conn->c_refcnt, conn->c_flags);
        } else if (ret == CONN_FOUND_WORK_TO_DO) {
            slapi_log_err(SLAPI_LOG_CONNS, "connection_threadmain",
                          "conn %" PRIu64 " read operation successfully - thread_turbo_flag %d more_data %d "
                          "ops_initiated %d refcnt %d flags %d\n",
                          conn->c_connid, thread_turbo_flag, more_data,
                          conn->c_opsinitiated, conn->c_refcnt, conn->c_flags);
        }

        curtime = slapi_current_rel_time_t();
#define DB_PERF_TURBO 1
#if defined(DB_PERF_TURBO)
        /* If it's been a while since we last did it ... */
        if (curtime - conn->c_private->previous_count_check_time > CONN_TURBO_CHECK_INTERVAL) {
            if (config_get_enable_turbo_mode()) {
                int new_turbo_flag = 0;
                /* Check the connection's activity level */
                connection_check_activity_level(conn);
                /* And if appropriate, change into or out of turbo mode */
                connection_enter_leave_turbo(conn, thread_turbo_flag, &new_turbo_flag);
                thread_turbo_flag = new_turbo_flag;
            } else {
                thread_turbo_flag = 0;
            }
        }

        /* turn off turbo mode immediately if any pb waiting in global queue
         * or if all cpus are busy
         */
        if (thread_turbo_flag &&
            (!ll_is_empty(&g_pc.waiting_jobs) || g_pc.busy_threads.size >= g_pc.nbcpus)) {
            thread_turbo_flag = 0;
            slapi_log_err(SLAPI_LOG_CONNS, "connection_threadmain",
                          "conn %" PRIu64 " leaving turbo mode - pb_q is not empty %d\n",
                          conn->c_connid, g_pc.waiting_jobs.size);
        }
#endif

        switch (ret) {
        case CONN_DONE:
        /* This means that the connection was closed, so clear turbo mode */
        /*FALLTHROUGH*/
        case CONN_TIMEDOUT:
            thread_turbo_flag = 0;
            is_timedout = 1;
            /* In the case of CONN_DONE, more_data could have been set to 1
                 * in connection_read_operation before an error was encountered.
                 * In that case, we need to set more_data to 0 - even if there is
                 * more data available, we're not going to use it anyway.
                 * In the case of CONN_TIMEDOUT, it is only used in one place, and
                 * more_data will never be set to 1, so it is safe to set it to 0 here.
                 * We need more_data to be 0 so the connection will be processed
                 * correctly at the end of this function.
                 */
            more_data = 0;
            /* note:
                 * should call connection_make_readable after the op is removed
                 * connection_make_readable(conn);
                 */
            slapi_log_err(SLAPI_LOG_CONNS, "connection_threadmain",
                          "conn %" PRIu64 " leaving turbo mode due to %d\n",
                          conn->c_connid, ret);
            goto done;
        case CONN_SHUTDOWN:
            slapi_log_err(SLAPI_LOG_TRACE, "connection_threadmain",
                          "op_thread received shutdown signal\n");
            doshutdown = 1;
            goto done; /* To destroy pb, jump to done once */
        default:
            break;
        }

        /* if we got here, then we had some read activity */
        if (thread_turbo_flag) {
            /* turbo mode avoids handle_pr_read_ready which avoids setting c_idlesince
               update c_idlesince here since, if we got some read activity, we are
               not idle */
            conn->c_idlesince = curtime;
#ifdef ENABLE_EPOLL
            if (conn->c_idle_tfd != -1) {
                /* Reset the idle timer */
                slapi_log_err(SLAPI_LOG_DEBUG,
                              "handle_pr_read_ready", "resetting idle timer for connection %d to %d\n", conn->c_ci, conn->c_idletimeout);
                timerfd_settime(conn->c_idle_tfd, 0,
                                &(struct itimerspec) {
                                    .it_value = { .tv_sec = conn->c_idletimeout, .tv_nsec = 0 },
                                    .it_interval = { .tv_sec = conn->c_idletimeout, .tv_nsec = 0 }
                                }, NULL);
            }
#endif /* ENABLE_EPOLL */
        }

        /*
         * Do not put the connection back to the read ready poll list
         * if the operation is unbind.  Unbind will close the socket.
         * Similarly, if we are in turbo mode, don't send the socket
         * back to the poll set.
         * more_data: [blackflag 624234]
         * If the connection is from a replication supplier, don't make it readable here.
         * We want to ensure that replication operations are processed strictly in the order
         * they are received off the wire.
         */
        replication_connection = conn->c_isreplication_session;

        /*
         * For StartTLS, we exit turbo mode and do not make the connection
         * readable until start_tls() has finished.
         */
        if (connection_is_start_tls(op)) {
            starttls_operation = true;
            thread_turbo_flag = 0;
            slapi_log_err(SLAPI_LOG_CONNS, "connection_threadmain",
                          "conn %" PRIu64 " deferring readability for StartTLS"
                          " (more_data=%d)\n",
                          conn->c_connid, more_data);
        }

        if ((tag != LDAP_REQ_UNBIND) && !thread_turbo_flag && !replication_connection &&
            !starttls_operation) {
            if (!more_data) {
                conn->c_flags &= ~CONN_FLAG_MAX_THREADS;
                pthread_mutex_lock(&(conn->c_mutex));
                connection_make_readable_nolock(conn);
                pthread_mutex_unlock(&(conn->c_mutex));
                /* once the connection is readable, another thread may access conn,
                 * so need locking from here on */
                signal_listner(conn->c_ct_list);
                read_handed_off = true;
            } else { /* more data in conn - just put back on work_q - bypass poll */
                pthread_mutex_lock(&(conn->c_mutex));
                /* don't do this if it would put us over the max threads per conn */
                if (conn->c_threadnumber < maxthreads) {
                    /* for turbo, c_idlesince is set above - for !turbo and
                     * !more_data, we put the conn back in the poll loop and
                     * c_idlesince is set in handle_pr_read_ready - since we
                     * are bypassing both of those, we set idlesince here
                     */
                    conn->c_idlesince = curtime;
#ifdef ENABLE_EPOLL
                    if (conn->c_idle_tfd != -1) {
                        /* Reset the idle timer */
                        slapi_log_err(SLAPI_LOG_DEBUG,
                                      "handle_pr_read_ready", "resetting idle timer for connection %d to %d\n", conn->c_ci, conn->c_idletimeout);
                        timerfd_settime(conn->c_idle_tfd, 0,
                                        &(struct itimerspec) {
                                            .it_value = { .tv_sec = conn->c_idletimeout, .tv_nsec = 0 },
                                            .it_interval = { .tv_sec = conn->c_idletimeout, .tv_nsec = 0 }
                                        }, NULL);
                    }
#endif /* ENABLE_EPOLL */
                    if (connection_activity(conn, maxthreads) == 0) {
                        read_handed_off = true;
                        slapi_log_err(SLAPI_LOG_CONNS, "connection_threadmain", "conn %" PRIu64 " queued because more_data\n",
                                      conn->c_connid);
                    }
                } else {
                    /* keep count of how many times maxthreads has blocked an operation */
                    conn->c_maxthreadsblocked++;
                    conn->c_flagblocked = true;
                    if (conn->c_maxthreadsblocked == 1 && connection_has_psearch(conn)) {
                        slapi_log_err(SLAPI_LOG_NOTICE, "connection_threadmain",
                                "Connection (conn=%" PRIu64 ") has a running persistent search "
                                "that has exceeded the maximum allowed threads per connection. "
                                "New operations will be blocked.\n",
                                conn->c_connid);
                    }
#ifdef USDT
                    STAP_PROBE2(ns-slapd, work__blocked, conn->c_connid, op->o_opid);
#endif
                }
                pthread_mutex_unlock(&(conn->c_mutex));
            }
        }

        /* are we in referral-only mode? */
        if (config_check_referral_mode() && tag != LDAP_REQ_UNBIND) {
            referral_mode_reply(pb);
            goto done;
        }

        /* check if new password is required */
        if (connection_need_new_password(conn, op, pb)) {
            goto done;
        }

        /* if this is a bulk import, only "add" and "import done"
         * are allowed, and "unbind" so the connection is closed */
        if (conn->c_flags & CONN_FLAG_IMPORT) {
            if ((tag != LDAP_REQ_ADD) && (tag != LDAP_REQ_EXTENDED) && (tag != LDAP_REQ_UNBIND)) {
                /* no cookie for you. */
                slapi_log_err(SLAPI_LOG_ERR, "connection_threadmain", "Attempted operation %lu "
                                                                      "from within bulk import\n",
                              tag);
                slapi_send_ldap_result(pb, LDAP_PROTOCOL_ERROR, NULL,
                                       NULL, 0, NULL);
                goto done;
            }
        }

        /*
         * Fix bz 1931820 issue (the check to set OP_FLAG_REPLICATED may be done
         * before replication session is properly set).
         */
        if (replication_connection) {
            operation_set_flag(op, OP_FLAG_REPLICATED);
        }

#ifdef USDT
        /* Fire just before dispatch so op_tag reflects the request actually
         * being executed (set by connection_read_operation above). */
        STAP_PROBE4(ns-slapd, worker__busy, conn->c_connid, op->o_opid,
                    tag, thread_turbo_flag);
#endif

        /*
         * Refresh the per-thread attribute syntax tables once this loop has
         * a PDU to dispatch. The refresh is after the work-queue wait in
         * normal mode, and after connection_read_operation, which can block
         * on a partial PDU while the worker stays on this connection (turbo
         * mode, or more data already buffered). Syntax lookups happen below,
         * in connection_dispatch_operation.
         */
        worker_asi_version = update_td_attr_syntax_ht(worker_asi_version, &name2asi_ht,
                                                      &oid2asi_ht, &free_list);

        /*
         * Call the do_<operation> function to process this request.
         */
        tp_stats_worker_operation_start(widx, conn->c_connid, (uint64_t)op->o_opid, (uint32_t)op->o_tag);
        connection_dispatch_operation(conn, op, pb);

    done:
        if (doshutdown) {
            tp_stats_worker_exited(widx);
            pthread_mutex_lock(&(conn->c_mutex));
            connection_remove_operation_ext(pb, conn, op);
            connection_make_readable_nolock(conn);
            conn->c_threadnumber--;
            slapi_counter_decrement(conns_in_maxthreads);
            slapi_counter_decrement(g_get_per_thread_snmp_vars()->ops_tbl.dsConnectionsInMaxThreads);
            connection_release_nolock(conn);
            pthread_mutex_unlock(&(conn->c_mutex));
            signal_listner(conn->c_ct_list);
            slapi_pblock_destroy(pb);
            goto cleanup;
        }
        /*
         * done with this operation. delete it from the op
         * queue for this connection, delete the number of
         * threads devoted to this connection, and see if
         * there's more work to do right now on this conn.
         */

        /* number of ops on this connection */
        PR_AtomicIncrement(&conn->c_opscompleted);
        /* total number of ops for the server */
        slapi_counter_increment(g_get_per_thread_snmp_vars()->server_tbl.dsOpCompleted);
        tp_stats_worker_operation_done(tinfo->idx);
        /*
         * Do not loop on buffered data after work has been queued or
         * this worker handled StartTLS.
         */
        if (read_handed_off || starttls_operation) {
            more_data = 0;
        }
        /* If this op isn't a persistent search, remove it */
        if (op->o_flags & OP_FLAG_PS) {
            /* Release the connection (i.e. decrease refcnt) at the condition
             * this thread will not loop on it.
             * If we are in turbo mode (dedicated to that connection) or
             * more_data (continue reading buffered req) this thread
             * continues to hold the connection
             */
            pthread_mutex_lock(&(conn->c_mutex));
            if (thread_turbo_flag || more_data) {
                /* This worker keeps the connection and its own slot, so the
                 * persistent search takes one of its own */
                conn->c_threadnumber++;
                if (conn->c_threadnumber == maxthreads) {
                    conn->c_flags |= CONN_FLAG_MAX_THREADS;
                    conn->c_maxthreadscount++;
                    slapi_counter_increment(max_threads_count);
                    slapi_counter_increment(conns_in_maxthreads);
                    slapi_counter_increment(g_get_per_thread_snmp_vars()->ops_tbl.dsConnectionsInMaxThreads);
                    slapi_counter_increment(g_get_per_thread_snmp_vars()->ops_tbl.dsMaxThreadsHits);
                }
            }
            /* The persistent search holds this max threads per connection
             * slot until it ends; ps_send_results() gives it back */
            connection_ps_slot_nolock(conn, 1);
            if (!thread_turbo_flag && !more_data) {
                connection_release_nolock(conn); /* psearch acquires ref to conn - release this one now */
            }
            pthread_mutex_unlock(&(conn->c_mutex));
            /* ps_add makes a shallow copy of the pb - so we
             * can't free it or init it here - just set operation to NULL.
             * ps_send_results will call connection_remove_operation_ext to free it
             * The connection_thread private pblock ('pb') has be cloned and should only
             * be reinit (slapi_pblock_init)
             */
            slapi_pblock_set(pb, SLAPI_OPERATION, NULL);
            slapi_pblock_init(pb);
        } else {
            /* delete from connection operation queue & decr refcnt */
            int conn_closed = 0;
            pthread_mutex_lock(&(conn->c_mutex));
            connection_remove_operation_ext(pb, conn, op);

            /* If we're in turbo mode, we keep our reference to the connection alive */
            /* can't use the more_data var because connection could have changed in another thread */
            slapi_log_err(SLAPI_LOG_CONNS, "connection_threadmain", "conn %" PRIu64 " check more_data %d thread_turbo_flag %d"
                          "repl_conn_bef %d, repl_conn_now %d\n",
                          conn->c_connid, more_data, thread_turbo_flag,
                          replication_connection, conn->c_isreplication_session);
            if (!read_handed_off) {
                if (starttls_operation ||
                    (!replication_connection && conn->c_isreplication_session)) {
                    /* Do not continue processing buffered data after StartTLS
                     * or when the connection becomes a replication session. */
                    more_data = 0;
                } else {
                    /* normal connection or already established replication connection */
                    more_data = conn_buffered_data_avail_nolock(conn, &conn_closed) ? 1 : 0;
                }
            }
            if (!more_data) {
                if (!thread_turbo_flag) {
                    int32_t need_wakeup = 0;

                    /*
                     * Don't release the connection now.
                     * But note down what to do.
                     */
                    if (replication_connection || (1 == is_timedout) ||
                        starttls_operation) {
                        if (!(conn->c_flags & CONN_FLAG_CLOSING)) {
                            connection_make_readable_nolock(conn);
                        }
                        need_wakeup = 1;
                    }
                    if (!need_wakeup) {
                        if (conn->c_threadnumber == maxthreads) {
                            need_wakeup = 1;
                        } else {
                            need_wakeup = 0;
                        }
                    }

                    if (conn->c_threadnumber == maxthreads) {
                        conn->c_flags &= ~CONN_FLAG_MAX_THREADS;
                        slapi_counter_decrement(conns_in_maxthreads);
                        slapi_counter_decrement(g_get_per_thread_snmp_vars()->ops_tbl.dsConnectionsInMaxThreads);
                    }
                    conn->c_threadnumber--;
                    connection_release_nolock(conn);
                    /* If need_wakeup, call signal_listner once.
                     * Need to release the connection (refcnt--)
                     * before that call.
                     */
                    if (need_wakeup) {
                        signal_listner(conn->c_ct_list);
                        need_wakeup = 0;
                    }
                }
            }
            pthread_mutex_unlock(&(conn->c_mutex));
        }
    } /* while (1) */

cleanup:
    /* Free attribute syntax hash tables */
    cleanup_td_attr_syntax_ht(name2asi_ht, oid2asi_ht, free_list);

    /* Now decrement thread count */
    g_decr_active_threadcnt();
    /* tinfo is freed by the g_pc.tinfo_key destructor */
    return NULL;
}

/* thread need to hold conn->c_mutex before calling this function */
int
connection_activity(Connection *conn, int maxthreads)
{
    struct Slapi_op_stack *op_stack_obj;

    if (connection_acquire_nolock(conn) == -1) {
        slapi_log_err(SLAPI_LOG_CONNS,
                      "connection_activity", "Could not acquire lock in connection_activity as conn %" PRIu64 " closing fd=%d\n",
                      conn->c_connid, conn->c_sd);
        /* XXX how to handle this error? */
        /* MAB: 25 Jan 01: let's return on error and pray this won't leak */
        return (-1);
    }

    /* set these here so setup_pr_read_pds will not add this conn back to the poll array */
    conn->c_gettingber = 1;
    conn->c_threadnumber++;
    if (conn->c_threadnumber == maxthreads) {
        conn->c_flags |= CONN_FLAG_MAX_THREADS;
        conn->c_maxthreadscount++;
        slapi_counter_increment(max_threads_count);
        slapi_counter_increment(conns_in_maxthreads);
        slapi_counter_increment(g_get_per_thread_snmp_vars()->ops_tbl.dsConnectionsInMaxThreads);
        slapi_counter_increment(g_get_per_thread_snmp_vars()->ops_tbl.dsMaxThreadsHits);
    }
    op_stack_obj = connection_get_operation();
    connection_add_operation(conn, op_stack_obj->op);
    /* Add conn to the end of the work queue.  */
    /* have to do this last - add_work_q will signal waiters in connection_wait_for_new_work */
    add_work_q((work_q_item *)conn, op_stack_obj);

    if (!config_check_referral_mode()) {
        slapi_counter_increment(g_get_per_thread_snmp_vars()->server_tbl.dsOpInitiated);
        slapi_counter_increment(g_get_per_thread_snmp_vars()->ops_tbl.dsInOps);
    }
    return 0;
}

/*
 * add_work_q(): hand a connection over to the worker threads.
 * Either directly to an idle worker, or, if they are all busy, through the
 * job queue.  When the job queue is full too, the listener thread is held
 * back (flow control) until a slot frees up.
 * A worker thread (handing off buffered requests) is never held back: it
 * may be the only one able to free a slot, so it would wait forever.  It
 * queues an extra job allocated beyond the preallocated slots instead.
 */

static void
add_work_q(work_q_item *wqitem, struct Slapi_op_stack *op_stack_obj)
{
    struct timespec timeout = {0};
    ll_list_t *elmt = NULL;
    pc_tinfo_t *tinfo = NULL;
    time_t curtime = 0;

    fgot_start(op_stack_obj->op, FGOT_WQ);

    pthread_mutex_lock(&g_pc.mutex);
    for (;;) {
        if (!ll_is_empty(&g_pc.waiting_threads)) {
            /* A thread is waiting ==> wake up that thread after
             * having assigned the job
             */
            elmt = g_pc.waiting_threads.h.next;
            tinfo = elmt->data;
            ll_unlink(elmt);
            ll_link_before(&g_pc.busy_threads.h, elmt);
#ifdef USDT
            /* Snapshot before the handoff: the worker may recycle the
             * operation and zero o_opid before the probe fires. */
            uint64_t probe_connid = wqitem->c_connid;
            int probe_opid = op_stack_obj->op->o_opid;
#endif
            /*
             * Keep g_pc.mutex until the job is assigned (lock order:
             * g_pc.mutex then tinfo->mutex):
             *  - tinfo cannot be freed meanwhile: its destructor has to
             *    take g_pc.mutex to unlink it before freeing it.
             *  - the worker cannot put itself back in the waiting list
             *    (where another producer could pick it and overwrite
             *    the job) without seeing that a job is assigned.
             */
            pthread_mutex_lock(&tinfo->mutex);
            if (tinfo->closing) {
                /*
                 * The thread is exiting and would never process the job.
                 * Leave it in the busy list (its context destructor
                 * unlinks it) and look for another worker.
                 */
                pthread_mutex_unlock(&tinfo->mutex);
                continue;
            }
            tinfo->op_stack = op_stack_obj;
            tinfo->conn = wqitem;
            pthread_cond_signal(&tinfo->cv);
            pthread_mutex_unlock(&tinfo->mutex);
            pthread_mutex_unlock(&g_pc.mutex);
#ifdef USDT
            STAP_PROBE3(ns-slapd, work_q__enqueue, probe_connid, probe_opid, 0);
#endif
            return;
        }
        if (!ll_is_empty(&g_pc.jobs_free_list) || g_get_thread_info() != NULL) {
            /* No threads are available ==> Queue the job */
            if (!ll_is_empty(&g_pc.jobs_free_list)) {
                elmt = g_pc.jobs_free_list.h.next;
                ll_unlink(elmt);
            } else {
                /* Called by a worker thread: never wait for a free slot */
                job_t *job = (job_t *)slapi_ch_calloc(1, sizeof(job_t));
                job->overflow = 1;
                elmt = &job->ll;
                ll_init(elmt, NULL);
            }
            elmt->data = wqitem;
            ((job_t *)elmt)->op_stack = op_stack_obj;
            ll_link_before(&g_pc.waiting_jobs.h, elmt);
#ifdef USDT
            /* Snapshot under the lock, for the same reason as above. */
            uint64_t probe_connid = wqitem->c_connid;
            int probe_opid = op_stack_obj->op->o_opid;
            int32_t probe_depth = g_pc.waiting_jobs.size;
#endif
            pthread_mutex_unlock(&g_pc.mutex);
#ifdef USDT
            STAP_PROBE3(ns-slapd, work_q__enqueue, probe_connid, probe_opid, probe_depth);
#endif
            return;
        }
        /* Job queue is full ==> hold the listener thread back */
        curtime = slapi_current_rel_time_t();
        if (curtime > conn_next_warning_time) {
            conn_next_warning_time = curtime + CONN_FLOW_CONTROL_MSG_TIMEOUT;
            slapi_log_err(SLAPI_LOG_WARNING, "Listening threads",
                          "Warning: server may be unresponsive because the threads "
                          "are exhausted and too many operations have been queued.\n");
        }
        /*
         * A worker signals jobs_free_cv as soon as it takes a job off the
         * queue, so the listener resumes as soon as a slot is really
         * available instead of always paying a fixed delay.  The timeout is
         * only a safety net bounding the wait the way the former sleep did.
         */
        clock_gettime(CLOCK_MONOTONIC, &timeout);
        timeout.tv_nsec += FLOW_CONTROL_DELAY * 1000000L;
        if (timeout.tv_nsec >= 1000000000L) {
            timeout.tv_nsec -= 1000000000L;
            timeout.tv_sec++;
        }
        g_pc.jobs_free_waiters++;
        pthread_cond_timedwait(&g_pc.jobs_free_cv, &g_pc.mutex, &timeout);
        g_pc.jobs_free_waiters--;
    }
}

/*
 * Work queue metric getters.
 * These are monitoring gauges: they read the list counters without taking
 * g_pc.mutex so that they stay usable on the per operation paths (STAT
 * records, USDT probes).  A racy read may only be off by one sample.
 */

int32_t
get_work_q_size(void)
{
    int32_t val = slapi_atomic_load_32((int32_t *)&g_pc.waiting_jobs.size, __ATOMIC_RELAXED);
    return val > 0 ? val : 0;
}

int32_t
get_work_q_size_max(void)
{
    int32_t val = slapi_atomic_load_32((int32_t *)&g_pc.waiting_jobs.hwm, __ATOMIC_RELAXED);
    return val > 0 ? val : 0;
}

int32_t
get_busy_worker_count(void)
{
    int32_t val = slapi_atomic_load_32((int32_t *)&g_pc.busy_threads.size, __ATOMIC_RELAXED);
    return val > 0 ? val : 0;
}

int32_t
get_max_busy_worker_count(void)
{
    int32_t val = slapi_atomic_load_32((int32_t *)&g_pc.busy_threads.hwm, __ATOMIC_RELAXED);
    return val > 0 ? val : 0;
}

/* Helper functions common to both varieties of connection code: */

/* op_thread_cleanup() : This function is called by daemon thread when it gets
    the slapd_shutdown signal.  It will set g_pc.shutdown to 1 and stop
    all the worker threads.  */

void
op_thread_cleanup()
{
    slapi_log_err(SLAPI_LOG_INFO, "op_thread_cleanup",
                  "slapd shutting down - signaling operation threads\n");

    slapi_atomic_store_32(&g_pc.shutdown, 1, __ATOMIC_RELEASE);
    op_thread_set_threads_number(0);
}

/* do this after all worker threads have terminated */
void
connection_post_shutdown_cleanup()
{
    struct Slapi_op_stack *stack_obj;
    int stack_cnt = 0;
    int work_cnt = 0;

    /*
     * Release the operations of the jobs that were never dispatched.
     * The connection table is already gone at this point (slapd_daemon()
     * frees it before calling us), so the connection must not be touched:
     * the operation is freed outright rather than returned to the pool.
     */
    while (!ll_is_empty(&g_pc.waiting_jobs)) {
        ll_list_t *job = g_pc.waiting_jobs.h.next;

        stack_obj = ((job_t *)job)->op_stack;
        job->data = NULL;
        ((job_t *)job)->op_stack = NULL;
        ll_unlink(job);
        if (((job_t *)job)->overflow) {
            slapi_ch_free((void **)&job);
        }
        if (stack_obj) {
            operation_free(&stack_obj->op, NULL);
            slapi_ch_free((void **)&stack_obj);
        }
        work_cnt++;
    }
    /* Free the job queue free list */
    slapi_ch_free(&g_pc.jobs_free_list.h.data);
    /* Free the pool of recycled operations */
    while ((stack_obj = (struct Slapi_op_stack *)PR_StackPop(op_stack))) {
        operation_free(&stack_obj->op, NULL);
        slapi_ch_free((void **)&stack_obj);
        stack_cnt++;
    }
    PR_DestroyStack(op_stack);
    op_stack = NULL;
    /* Cleanup snmp global variables and thread array */
    /* remove the snmp threads array */
    slapi_ch_free((void*)&g_pc.snmp.threads);
    /* and snmp global counters */
    free_global_snmp_vars();
    slapi_log_err(SLAPI_LOG_INFO, "connection_post_shutdown_cleanup",
                  "slapd shutting down - freed %d queued jobs - freed %d op stack objects\n",
                  work_cnt, stack_cnt);
}

static void
connection_add_operation(Connection *conn, Operation *op)
{
    Operation **olist = &conn->c_ops;
    int id = conn->c_opsinitiated++;
    PRUint64 connid = conn->c_connid;
    Operation **tmp;

    /* slapi_ch_stop_recording(); */

    for (tmp = olist; *tmp != NULL; tmp = &(*tmp)->o_next)
        ; /* NULL */

    *tmp = op;
    op->o_opid = id;
    op->o_connid = connid;
    op->o_conn_starttime = conn->c_starttime;
    /* Call the plugin extension constructors */
    op->o_extension = factory_create_extension(get_operation_object_type(), op, conn);
}

/*
 * Find an Operation on the Connection, and zap it in the butt.
 * Call this function with conn->c_mutex locked.
 */
void
connection_remove_operation(Connection *conn, Operation *op)
{
    Operation **olist = &conn->c_ops;
    Operation **tmp;

    for (tmp = olist; *tmp != NULL && *tmp != op; tmp = &(*tmp)->o_next)
        ; /* NULL */

    if (*tmp == NULL) {
        slapi_log_err(SLAPI_LOG_ERR, "connection_remove_operation", "Can't find op %d for conn %" PRIu64 "\n",
                      (int)op->o_msgid, conn->c_connid);
    } else {
        *tmp = (*tmp)->o_next;
    }
}

void
connection_remove_operation_ext(Slapi_PBlock *pb, Connection *conn, Operation *op)
{
    connection_remove_operation(conn, op);
    void *op_stack_elem = slapi_pblock_get_op_stack_elem(pb);
    connection_done_operation(conn, op_stack_elem);
    slapi_pblock_set(pb, SLAPI_OPERATION, NULL);
    slapi_pblock_init(pb);
}

/*
 * Return a non-zero value if any operations are pending on conn.
 * Operation op2ignore is ignored (okay to pass NULL). Typically, op2ignore
 *    is the caller's op (because the caller wants to check if all other
 *    ops are done).
 * If test_resultsent is non-zero, operations that have already sent
 *    a result to the client are ignored.
 * Call this function with conn->c_mutex locked.
 */
int
connection_operations_pending(Connection *conn, Operation *op2ignore, int test_resultsent)
{
    Operation *op;

    PR_ASSERT(conn != NULL);

    for (op = conn->c_ops; op != NULL; op = op->o_next) {
        if (op == op2ignore) {
            continue;
        }
        if (!test_resultsent || op->o_status != SLAPI_OP_STATUS_RESULT_SENT) {
            break;
        }
    }

    return (op != NULL);
}


/* Copy the authorization identity from the connection struct into the
 * operation struct.  We do this late, because an operation might start
 * before authentication is complete, at least on an SSL connection.
 * We want each operation to get its authorization identity after the
 * SSL software has had its chance to finish the SSL handshake;
 * that is, after the first few bytes of the request are received.
 * In particular, we want the first request from an LDAPS client
 * to have an authorization identity derived from the initial SSL
 * handshake.  We also copy the SSF at this time.
 */
static void
op_copy_identity(Connection *conn, Operation *op)
{
    size_t dnlen;
    size_t typelen;

    pthread_mutex_lock(&(conn->c_mutex));
    dnlen = conn->c_dn ? strlen(conn->c_dn) : 0;
    typelen = conn->c_authtype ? strlen(conn->c_authtype) : 0;

    slapi_sdn_done(&op->o_sdn);
    slapi_ch_free_string(&(op->o_authtype));
    if (dnlen <= 0 && typelen <= 0) {
        op->o_authtype = NULL;
    } else {
        slapi_sdn_set_dn_byval(&op->o_sdn, conn->c_dn);
        op->o_authtype = slapi_ch_strdup(conn->c_authtype);
        /* set the thread data bind dn index */
        slapi_td_set_dn(slapi_ch_strdup(conn->c_dn));
    }
    /* XXX We should also copy c_client_cert into *op here; it's
     * part of the authorization identity.  The operation's copy
     * (not c_client_cert) should be used for access control.
     */

    /* copy isroot flag as well so root DN privileges are preserved */
    op->o_isroot = conn->c_isroot;

    /* copy the highest SSF (between local, SASL, and SSL/TLS)
     * into the operation for use by access control. */
    if ((conn->c_sasl_ssf >= conn->c_ssl_ssf) && (conn->c_sasl_ssf >= conn->c_local_ssf)) {
        op->o_ssf = conn->c_sasl_ssf;
    } else if ((conn->c_ssl_ssf >= conn->c_sasl_ssf) && (conn->c_ssl_ssf >= conn->c_local_ssf)) {
        op->o_ssf = conn->c_ssl_ssf;
    } else {
        op->o_ssf = conn->c_local_ssf;
    }

    pthread_mutex_unlock(&(conn->c_mutex));
}

/* Sets the SSL SSF in the connection struct. */
static void
connection_set_ssl_ssf(Connection *conn)
{
    pthread_mutex_lock(&(conn->c_mutex));

    if (conn->c_flags & CONN_FLAG_SSL) {
        SSL_SecurityStatus(conn->c_prfd, NULL, NULL, NULL, &(conn->c_ssl_ssf), NULL, NULL);
    } else {
        conn->c_ssl_ssf = 0;
    }

    pthread_mutex_unlock(&(conn->c_mutex));
}

static int
is_ber_too_big(const Connection *conn, ber_len_t ber_len)
{
    if (ber_len > conn->c_maxbersize) {
        log_ber_too_big_error(conn, ber_len, conn->c_maxbersize);
        return 1;
    }
    return 0;
}


/*
 * Pass 0 for maxbersize if you do not have it handy. It is also OK to pass
 * 0 for ber_len, in which case a slightly less informative message is
 * logged.
 */
static void
log_ber_too_big_error(const Connection *conn, ber_len_t ber_len, ber_len_t maxbersize)
{
    if (0 == maxbersize) {
        maxbersize = conn->c_maxbersize;
    }
    if (0 == ber_len) {
        slapi_log_err(SLAPI_LOG_ERR, "log_ber_too_big_error",
                      "conn=%" PRIu64 " fd=%d Incoming BER Element was too long, max allowable"
                      " is %" BERLEN_T " bytes. Change the nsslapd-maxbersize attribute in"
                      " cn=config to increase.\n",
                      conn->c_connid, conn->c_sd, maxbersize);
    } else if (ber_len < maxbersize) {
        /* This means the request was misformed, not too large. */
        slapi_log_err(SLAPI_LOG_ERR, "log_ber_too_big_error",
                      "conn=%" PRIu64 " fd=%d Incoming BER Element may be misformed. "
                      "This may indicate an attempt to use TLS on a plaintext port, "
                      "IE ldaps://localhost:389. Check your client LDAP_URI settings.\n",
                      conn->c_connid, conn->c_sd);
    } else {
        slapi_log_err(SLAPI_LOG_ERR, "log_ber_too_big_error",
                      "conn=%" PRIu64 " fd=%d Incoming BER Element was %" BERLEN_T " bytes, max allowable"
                      " is %" BERLEN_T " bytes. Change the nsslapd-maxbersize attribute in"
                      " cn=config to increase.\n",
                      conn->c_connid, conn->c_sd, ber_len, maxbersize);
    }
}


void
disconnect_server(Connection *conn, PRUint64 opconnid, int opid, PRErrorCode reason, PRInt32 error)
{
    pthread_mutex_lock(&(conn->c_mutex));
    disconnect_server_nomutex(conn, opconnid, opid, reason, error);
    pthread_mutex_unlock(&(conn->c_mutex));
}

static ps_wakeup_all_fn_ptr ps_wakeup_all_fn = NULL;

/*
 * disconnect_server - close a connection. takes the connection to close,
 * the connid associated with the operation generating the close (so we
 * don't accidentally close a connection that's not ours), and the opid
 * of the operation generating the close (for logging purposes).
 */

void
disconnect_server_nomutex_ext(Connection *conn, PRUint64 opconnid, int opid, PRErrorCode reason, PRInt32 error, int schedule_closure_job)
{
    if ((conn->c_sd != SLAPD_INVALID_SOCKET &&
         conn->c_connid == opconnid) &&
        !(conn->c_flags & CONN_FLAG_CLOSING))
    {
        int32_t log_format = config_get_accesslog_log_format();
        slapd_log_pblock logpb = {0};

        slapi_log_err(SLAPI_LOG_CONNS, "disconnect_server_nomutex_ext",
                "Setting conn %" PRIu64 " fd=%d to be disconnected: reason %d\n",
                conn->c_connid, conn->c_sd, reason);
        /*
         * PR_Close must be called before anything else is done because
         * of NSPR problem on NT which requires that the socket on which
         * I/O timed out is closed before any other I/O operation is
         * attempted by the thread.
         * WARNING :  As of today the current code does not fulfill the
         * requirements above.
         */

        /* Mark that the socket should be closed on this connection.
         * We don't want to actually close the socket here, because
         * the listener thread could be PR_Polling over it right now.
         * The last thread to stop using the connection will do the closing.
         */
        conn->c_flags |= CONN_FLAG_CLOSING;
#ifdef ENABLE_EPOLL
        slapi_log_err(SLAPI_LOG_DEBUG, "disconnect_server_nomutex_ext", "Removing connection %d from epoll_fd %d\n",
                  conn->c_sd, conn->c_ct->epoll_fd[conn->c_ct_list]);
        if (epoll_ctl(conn->c_ct->epoll_fd[conn->c_ct_list], EPOLL_CTL_DEL, conn->c_sd, NULL) == -1) {
            slapi_log_err(SLAPI_LOG_ERR, "disconnect_server_nomutex_ext",
                        "epoll_ctl failed to remove connection %d from epoll_fd %d\n",
                        conn->c_sd, conn->c_ct->epoll_fd);
        }
        slapi_log_err(SLAPI_LOG_DEBUG, "disconnect_server_nomutex_ext", "Removing idle timer fd %d for connection %p (descriptor %d, table %d, conn %d)\n",
                  conn->c_idle_tfd, conn, conn->c_sd, conn->c_ct_list, conn->c_ci);
        /* Remove the idle timer if it exists */
        if (conn->c_idle_tfd != -1) {
            if (epoll_ctl(conn->c_ct->epoll_fd[conn->c_ct_list], EPOLL_CTL_DEL, conn->c_idle_tfd, NULL) == -1) {
                slapi_log_err(SLAPI_LOG_ERR, "disconnect_server_nomutex_ext", "Failed to remove idle timer fd %d for connection %d - %s\n",
                              conn->c_idle_tfd, conn->c_sd, strerror(errno));
            }
            /* Close the idle timer */
            close(conn->c_idle_tfd);
            conn->c_idle_tfd = -1;
        }
#endif /* ENABLE_EPOLL */
        g_decrement_current_conn_count();

        slapd_log_pblock_init(&logpb, log_format, NULL);
        logpb.conn_time = conn->c_starttime;
        logpb.conn_id = conn->c_connid;
        logpb.op_id = opid;
        logpb.fd = conn->c_sd;
        logpb.close_reason = slapd_pr_strerror(reason);

        if(error) {
            if (log_format != LOG_FORMAT_DEFAULT) {
                logpb.close_error = slapd_system_strerror(error);
                slapd_log_access_close(&logpb);
            } else {
                slapi_log_access(LDAP_DEBUG_STATS,
                                 "conn=%" PRIu64 " op=%d fd=%d Disconnect - %s - %s\n",
                                 conn->c_connid, opid, conn->c_sd,
                                 slapd_system_strerror(error),
                                 slapd_pr_strerror(reason));
            }

        } else {
            if (log_format != LOG_FORMAT_DEFAULT) {
                slapd_log_access_close(&logpb);
            } else {
                slapi_log_access(LDAP_DEBUG_STATS,
                                 "conn=%" PRIu64 " op=%d fd=%d Disconnect - %s\n",
                                 conn->c_connid, opid, conn->c_sd,
                                 slapd_pr_strerror(reason));
            }

        }
        slapi_log_security_tcp(conn, SECURITY_TCP_ERROR, reason, slapd_pr_strerror(reason));

        if (!config_check_referral_mode()) {
            slapi_counter_decrement(g_get_per_thread_snmp_vars()->ops_tbl.dsConnections);
        }

        conn->c_gettingber = 0;
        connection_abandon_operations(conn);
        /* needed here to ensure simple paged results timeout properly and
         * don't impact subsequent ops */
        pagedresults_reset_timedout_nolock(conn);

        if (!config_check_referral_mode()) {
            /*
             * If any of the outstanding operations on this
             * connection were persistent searches, then
             * ding all the persistent searches to get them
             * to notice that their operations have been abandoned.
             */
            if (connection_has_psearch(conn)) {
                if (NULL == ps_wakeup_all_fn) {
                    if (get_entry_point(ENTRY_POINT_PS_WAKEUP_ALL,
                                        (caddr_t *)(&ps_wakeup_all_fn)) == 0) {
                        (ps_wakeup_all_fn)();
                    }
                } else {
                    (ps_wakeup_all_fn)();
                }
            }
        }
    } else {
        /* We avoid logging an invalid conn=0 connection as it is not a real connection. */
        if (!(conn->c_sd == SLAPD_INVALID_SOCKET && conn->c_connid == 0)) {
            slapi_log_err(SLAPI_LOG_CONNS, "disconnect_server_nomutex_ext",
                    "Not setting conn %d to be disconnected: %s\n",
                    conn->c_sd,
                    (conn->c_sd == SLAPD_INVALID_SOCKET) ? "socket is invalid" :
                            ((conn->c_connid != opconnid) ? "conn id does not match op conn id" :
                                        ((conn->c_flags & CONN_FLAG_CLOSING) ? "conn is closing" : "unknown")));
        }
    }
}

void
disconnect_server_nomutex(Connection *conn, PRUint64 opconnid, int opid, PRErrorCode reason, PRInt32 error)
{
    disconnect_server_nomutex_ext(conn, opconnid, opid, reason, error, 1);
}

void
connection_abandon_operations(Connection *c)
{
    Operation *op;
    for (op = c->c_ops; op != NULL; op = op->o_next) {
        /* abandon the operation only if it is not yet
           completed (i.e., no result has been sent yet to
           the client */
        /* sync repl uses the persist mode, and it cannot prevent
         * setting o_status, but has to be abandonned
         * handle it here until a better solution is found
         */
        if (op->o_status != SLAPI_OP_STATUS_RESULT_SENT ||
            (op->o_flags & OP_FLAG_PS)) {
            op->o_status = SLAPI_OP_STATUS_ABANDONED;
        }
    }
}

/*
 * Return unread bytes in c_buffer or PR_Available on the socket
 * when connection-buffer is off. If PR_Available fails we return
 * 0 so its not treated as leftover data.
 * Must be called within c->c_mutex.
 */
size_t
connection_read_buffer_data_len(Connection *c)
{
    int conn_closed = 0;
    PRInt32 avail;
    size_t n;

    if (c == NULL) {
        return 0;
    }
    /* Connection buffer has data ? */
    if (c->c_private != NULL) {
        n = conn_buffered_data_avail_nolock(c, &conn_closed);
        if (n > 0 || conn_closed) {
            return n;
        }
    }
    /* Socket has data ? */
    if (c->c_prfd != NULL) {
        avail = PR_Available(c->c_prfd);
        if (avail < 0) {
            slapi_log_err(SLAPI_LOG_CONNS, "connection_read_buffer_data_len",
                          "PR_Available failed on conn %" PRIu64 " fd=%d: %s\n",
                          c->c_connid, c->c_sd, slapd_pr_strerror(PR_GetError()));
            return 0;
        }
        return (size_t)avail;
    }
    return 0;
}

/*
 * Clear any data left in c_buffer and drain the socket buffer.
 * Must be called within c->c_mutex.
 */
void
connection_reset_read_buffer(Connection *c)
{
    if (c == NULL || c->c_private == NULL) {
        return;
    }
    c->c_private->c_buffer_bytes = 0;
    c->c_private->c_buffer_offset = 0;
    if (c->c_sb) {
        ber_sockbuf_ctrl(c->c_sb, LBER_SB_OPT_DRAIN, NULL);
    }
}

/* must be called within c->c_mutex */
void
connection_set_io_layer_cb(Connection *c, Conn_IO_Layer_cb push_cb, Conn_IO_Layer_cb pop_cb, void *cb_data)
{
    c->c_push_io_layer_cb = push_cb;
    c->c_pop_io_layer_cb = pop_cb;
    c->c_io_layer_cb_data = cb_data;
}

/* must be called within c->c_mutex */
int
connection_call_io_layer_callbacks(Connection *c)
{
    int rv = 0;
    if (c->c_pop_io_layer_cb) {
        rv = (c->c_pop_io_layer_cb)(c, c->c_io_layer_cb_data);
        c->c_pop_io_layer_cb = NULL;
    }
    if (!rv && c->c_push_io_layer_cb) {
        rv = (c->c_push_io_layer_cb)(c, c->c_io_layer_cb_data);
        c->c_push_io_layer_cb = NULL;
    }
    c->c_io_layer_cb_data = NULL;

    return rv;
}

/*
 * Install I/O layers or disconnect on failure so the worker
 * cannot keep reading the connection in the clear.
 * Must be called within c->c_mutex.
 */
static void
connection_apply_io_layers_or_disconnect(Connection *conn)
{
    if (connection_call_io_layer_callbacks(conn) == 0) {
        return;
    }
    slapi_log_err(SLAPI_LOG_ERR, "connection_apply_io_layers_or_disconnect",
                  "Could not add/remove IO layers from conn %" PRIu64 "\n",
                  conn->c_connid);
    disconnect_server_nomutex(conn, conn->c_connid, -1, SLAPD_DISCONNECT_ABORT, 0);
}

int32_t
connection_has_psearch(Connection *c)
{
    Operation *o;

    for (o = c->c_ops; o != NULL; o = o->o_next) {
        if (o->o_flags & OP_FLAG_PS) {
            return 1;
        }
    }

    return 0;
}
