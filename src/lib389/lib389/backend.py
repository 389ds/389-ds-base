# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---

from datetime import datetime
import os
import copy
import ldap
from lib389._constants import DN_LDBM, DN_CHAIN, DN_PLUGIN, DEFAULT_BENAME, DIRSRV_STATE_ONLINE
from lib389.properties import BACKEND_OBJECTCLASS_VALUE, BACKEND_PROPNAME_TO_ATTRNAME, BACKEND_CHAIN_BIND_DN, \
                              BACKEND_CHAIN_BIND_PW, BACKEND_CHAIN_URLS, BACKEND_PROPNAME_TO_ATTRNAME, BACKEND_NAME, \
                              BACKEND_SUFFIX, BACKEND_SAMPLE_ENTRIES, TASK_WAIT, TASK_WATCH
from lib389.utils import normalizeDN, ensure_str, assert_c, get_default_db_lib
from lib389 import Entry

# Need to fix this ....

from lib389._mapped_object import DSLdapObjects, DSLdapObject, CompositeDSLdapObject
from lib389.mappingTree import MappingTrees
from lib389.exceptions import NoSuchEntryError, InvalidArgumentError
from lib389.replica import Replicas, Changelog
from lib389.cos import (CosTemplates, CosIndirectDefinitions,
                        CosPointerDefinitions, CosClassicDefinitions)

from lib389.index import Index, Indexes, VLVSearches, VLVSearch
from lib389.tasks import ImportTask, ExportTask, Tasks
from lib389.encrypted_attributes import EncryptedAttr, EncryptedAttrs


# This is for sample entry creation.
from lib389.configurations import get_sample_entries

from lib389.lint import DSBLE0001, DSBLE0002, DSBLE0003, DSBLE0004, DSBLE0005, DSBLE0006, DSBLE0007, DSBLE0008, DSVIRTLE0001, DSCLLE0001
from lib389.plugins import USNPlugin
from lib389.dseldif import DSEldif
from lib389._mapped_object_lint import (
    lint_get_attr_val_utf8,
    lint_get_attr_val_utf8_l,
    lint_get_attr_vals_utf8,
    lint_get_attr_vals_utf8_l,
    lint_plugin_enabled,
)


def is_subsuffix_of(sub_parent, be_suffix, all_suffixes):
    """Check if sub_parent indicates this is a sub-suffix of be_suffix.

    Returns True only if be_suffix is the CLOSEST ancestor suffix of sub_parent.
    This prevents a sub-suffix from appearing under multiple ancestors.

    :param sub_parent: The nsslapd-parent-suffix value (lowercase)
    :param be_suffix: The suffix to check against (lowercase)
    :param all_suffixes: Set of all backend suffixes (lowercase)
    :returns: True if be_suffix is the closest ancestor suffix
    """
    if not sub_parent:
        return False
    if sub_parent == be_suffix:
        return True
    if sub_parent in all_suffixes:
        # sub_parent is itself a suffix, will be handled separately
        return False
    if not sub_parent.endswith(',' + be_suffix):
        return False
    # Find the closest (longest) matching suffix for this parent
    best_match = None
    for sfx in all_suffixes:
        if sub_parent == sfx or sub_parent.endswith(',' + sfx):
            if best_match is None or len(sfx) > len(best_match):
                best_match = sfx
    # Only return True if be_suffix is the closest match
    return best_match == be_suffix


class BackendLegacy(object):
    proxied_methods = 'search_s getEntry'.split()

    def __init__(self, conn):
        """@param conn - a DirSrv instance"""
        self.conn = conn
        self.log = conn.log

    def __getattr__(self, name):
        if name in Backend.proxied_methods:
            from lib389 import DirSrv
            return DirSrv.__getattr__(self.conn, name)

    def list(self, suffix=None, backend_dn=None, bename=None):
        """
            Returns a search result of the backend(s) entries with all their
            attributes

            If 'suffix'/'backend_dn'/'benamebase' are specified. It uses
            'backend_dn' first, then 'suffix', then 'benamebase'.

            If neither 'suffix', 'backend_dn' and 'benamebase' are specified,
            it returns all the backend entries

            Get backends by name or suffix

            @param suffix - suffix of the backend
            @param backend_dn - DN of the backend entry
            @param bename - 'commonname'/'cn' of the backend (e.g. 'userRoot')

            @return backend entries

            @raise None
        """

        filt = "(objectclass=%s)" % BACKEND_OBJECTCLASS_VALUE
        if backend_dn:
            self.log.info("List backend %s", backend_dn)
            base = backend_dn
            scope = ldap.SCOPE_BASE
        elif suffix:
            self.log.info("List backend with suffix=%s", suffix)
            base = DN_PLUGIN
            scope = ldap.SCOPE_SUBTREE
            filt = ("(&%s(|(%s=%s)(%s=%s)))" %
                    (filt,
                     BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_SUFFIX], suffix,
                     BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_SUFFIX],
                     normalizeDN(suffix))
                    )
        elif bename:
            self.log.info("List backend 'cn=%s'", bename)
            base = "%s=%s,%s" % (BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_NAME],
                                 bename, DN_LDBM)
            scope = ldap.SCOPE_BASE
        else:
            self.log.info("List all the backends")
            base = DN_PLUGIN
            scope = ldap.SCOPE_SUBTREE

        try:
            ents = self.conn.search_s(base, scope, filt)
        except ldap.NO_SUCH_OBJECT:
            return None

        return ents

    def _readonly(self, bename=None, readonly='on', suffix=None):
        """Put a database in readonly mode
            @param  bename  -   the backend name (eg. addressbook1)
            @param  readonly-   'on' or 'off'

            NOTE: I can ldif2db to a read-only database. After the
                  import, the database will still be in readonly.

            NOTE: When a db is read-only, it seems you need to restart
                  the directory server before creating further
                  agreements or initialize consumers
        """
        if bename and suffix:
            raise ValueError("Specify either bename or suffix")

        if suffix:
            raise NotImplementedError()

        self.conn.modify_s(','.join(('cn=' + bename, DN_LDBM)), [
            (ldap.MOD_REPLACE, BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_READONLY],
             readonly)
        ])

    def delete(self, suffix=None, backend_dn=None, bename=None):
        """
        Deletes the backend entry with the following steps:

        Delete the indexes entries under this backend
        Delete the encrypted attributes entries under this backend
        Delete the encrypted attributes keys entries under this backend

        If a mapping tree entry uses this backend (nsslapd-backend),
        it raise ldap.UNWILLING_TO_PERFORM

        If 'suffix'/'backend_dn'/'benamebase' are specified.
        It uses 'backend_dn' first, then 'suffix', then 'benamebase'.

        @param suffix - suffix of the backend
        @param backend_dn - DN of the backend entry
        @param bename - 'commonname'/'cn' of the backend (e.g. 'userRoot')

        @return None

        @raise ldap.UNWILLING_TO_PERFORM - if several backends match the
                                     argument provided suffix does not
                                     match backend suffix.  It exists a
                                     mapping tree that use that backend


        """

        # First check the backend exists and retrieved its suffix
        be_ents = self.conn.backend.list(suffix=suffix,
                                         backend_dn=backend_dn,
                                         bename=bename)
        if len(be_ents) == 0:
            raise ldap.UNWILLING_TO_PERFORM(
                "Unable to retrieve the backend (%r, %r, %r)" %
                (suffix, backend_dn, bename))
        elif len(be_ents) > 1:
            for ent in be_ents:
                self.log.fatal("Multiple backend match the definition: %s",
                               ent.dn)
            if (not suffix) and (not backend_dn) and (not bename):
                raise ldap.UNWILLING_TO_PERFORM(
                    "suffix and backend DN and backend name are missing")
            raise ldap.UNWILLING_TO_PERFORM(
                "Not able to identify the backend to delete")
        else:
            be_ent = be_ents[0]
            be_suffix = be_ent.getValue(
                BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_SUFFIX])

        # Verify the provided suffix is the one stored in the found backend
        if suffix:
            if normalizeDN(suffix) != normalizeDN(be_suffix):
                raise ldap.UNWILLING_TO_PERFORM(
                    "provided suffix (%s) differs from backend suffix (%s)"
                    % (suffix, be_suffix))

        # now check there is no mapping tree for that suffix
        mt_ents = self.conn.mappingtree.list(suffix=be_suffix)
        if len(mt_ents) > 0:
            raise ldap.UNWILLING_TO_PERFORM(
                "It still exists a mapping tree (%s) for that backend (%s)" %
                (mt_ents[0].dn, be_ent.dn))

        # Now delete the indexes
        found_bename = ensure_str(be_ent.getValue(BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_NAME]))
        if not bename:
            bename = found_bename
        elif bename.lower() != found_bename.lower():
            raise ldap.UNWILLING_TO_PERFORM("Backend name specified (%s) differs from the retrieved one (%s)" % (bename, found_bename))

        self.conn.index.delete_all(bename)

        # finally delete the backend children and the backend itself
        ents = self.conn.search_s(be_ent.dn, ldap.SCOPE_ONELEVEL)
        for ent in ents:
            self.log.debug("Delete entry children %s", ent.dn)
            self.conn.delete_s(ent.dn)

        self.log.debug("Delete backend entry %s", be_ent.dn)
        self.conn.delete_s(be_ent.dn)

        return

    def create(self, suffix=None, properties=None):
        """
            Creates backend entry and returns its dn.

            If the properties 'chain-bind-pwd' and 'chain-bind-dn' and
            'chain-urls' are specified the backend is a chained backend.  A
            chaining backend is created under
                'cn=chaining database,cn=plugins,cn=config'.

            A local backend is created under
                'cn=ldbm database,cn=plugins,cn=config'

            @param suffix - suffix stored in the backend
            @param properties - dictionary with properties values
            supported properties are
                BACKEND_NAME          = 'name'
                BACKEND_READONLY      = 'read-only'
                BACKEND_REQ_INDEX     = 'require-index'
                BACKEND_CACHE_ENTRIES = 'entry-cache-number'
                BACKEND_CACHE_SIZE    = 'entry-cache-size'
                BACKEND_DNCACHE_SIZE  = 'dn-cache-size'
                BACKEND_DIRECTORY     = 'directory'
                BACKEND_DB_DEADLOCK   = 'db-deadlock'
                BACKEND_CHAIN_BIND_DN = 'chain-bind-dn'
                BACKEND_CHAIN_BIND_PW = 'chain-bind-pw'
                BACKEND_CHAIN_URLS    = 'chain-urls'
                BACKEND_SUFFIX        = 'suffix'
                BACKEND_SAMPLE_ENTRIES = 'sample_entries'

            @return backend DN of the created backend

            @raise LDAPError

        """
        def _getBackendName(parent):
            '''
                Use to build a backend name that is not already used
            '''
            index = 1
            while True:
                bename = "local%ddb" % index
                base = ("%s=%s,%s" %
                        (BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_NAME],
                         bename, parent))
                filt = "(objectclass=%s)" % BACKEND_OBJECTCLASS_VALUE
                self.log.debug("_getBackendName: baser=%s : fileter=%s",
                               base, filt)
                try:
                    self.conn.getEntry(base, ldap.SCOPE_BASE, filt)
                except (NoSuchEntryError, ldap.NO_SUCH_OBJECT):
                    self.log.info("backend name will be %s", bename)
                    return bename
                index += 1

        # suffix is mandatory. If may be in the properties
        if isinstance(properties, dict) and properties.get(BACKEND_SUFFIX, None) is not None:
            suffix = properties.get(BACKEND_SUFFIX)
        if not suffix:
            raise ldap.UNWILLING_TO_PERFORM('Missing Suffix')
        else:
            nsuffix = normalizeDN(suffix)

        # Check it does not already exist a backend for that suffix
        if self.conn.verbose:
            self.log.info("Checking suffix %s for existence", suffix)
        ents = self.conn.backend.list(suffix=suffix)
        if len(ents) != 0:
            raise ldap.ALREADY_EXISTS
        # Check if we are creating a local/chained backend
        chained_suffix = (properties and
                          (BACKEND_CHAIN_BIND_DN in properties) and
                          (BACKEND_CHAIN_BIND_PW in properties) and
                          (BACKEND_CHAIN_URLS in properties))
        if chained_suffix:
            self.log.info("Creating a chaining backend")
            dnbase = DN_CHAIN
        else:
            self.log.info("Creating a local backend")
            dnbase = DN_LDBM

        # Get the future backend name
        if properties and BACKEND_NAME in properties:
            cn = properties[BACKEND_NAME]
        else:
            cn = _getBackendName(dnbase)

        # Check the future backend name does not already exists
        # we can imagine having no backends for 'suffix' but having a backend
        # with the same name
        dn = "%s=%s,%s" % (BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_NAME], cn,
                           dnbase)
        ents = self.conn.backend.list(backend_dn=dn)
        if ents:
            raise ldap.ALREADY_EXISTS("Backend already exists with that DN: %s"
                                      % ents[0].dn)

        # All checks are done, Time to create the backend
        try:
            entry = Entry(dn)
            entry.update({
                'objectclass': ['top', 'extensibleObject',
                                BACKEND_OBJECTCLASS_VALUE],
                BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_NAME]: cn,
                BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_SUFFIX]: nsuffix,
            })

            if chained_suffix:
                entry.update(
                    {BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_CHAIN_URLS]:
                     properties[BACKEND_CHAIN_URLS],
                     BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_CHAIN_BIND_DN]:
                     properties[BACKEND_CHAIN_BIND_DN],
                     BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_CHAIN_BIND_PW]:
                     properties[BACKEND_CHAIN_BIND_PW]
                     })

            self.log.debug("adding entry: %r", entry)
            self.conn.add_s(entry)
        except ldap.ALREADY_EXISTS as e:
            self.log.error("Entry already exists: %r", dn)
            raise ldap.ALREADY_EXISTS("%s : %r" % (e, dn))
        except ldap.LDAPError as e:
            self.log.error("Could not add backend entry: %r", dn)
            raise e

        backend_entry = self.conn._test_entry(dn, ldap.SCOPE_BASE)

        return backend_entry

    def getProperties(self, suffix=None, backend_dn=None, bename=None,
                      properties=None):
        raise NotImplementedError

    def setProperties(self, suffix=None, backend_dn=None, bename=None,
                      properties=None):
        raise NotImplementedError

    def toSuffix(self, entry=None, name=None):
        '''
            Return, for a given backend entry, the suffix values.
            Suffix values are identical from a LDAP point of views.
            Suffix values may be surrounded by ", or containing '\'
            escape characters.

            @param entry - LDAP entry of the backend
            @param name  - backend DN

            @result list of values of suffix attribute (aka 'cn')

            @raise ldap.NO_SUCH_OBJECT - in name is invalid DN
                   ValueError - entry does not contains the suffix attribute
                   InvalidArgumentError - if both entry/name are missing
        '''
        attr_suffix = BACKEND_PROPNAME_TO_ATTRNAME[BACKEND_SUFFIX]
        if entry:
            if not entry.hasValue(attr_suffix):
                raise ValueError("Entry has no %s attribute %r" %
                                 (attr_suffix, entry))
            return entry.getValues(attr_suffix)
        elif name:
            filt = "(objectclass=%s)" % BACKEND_OBJECTCLASS_VALUE

            attrs = [attr_suffix]
            ent = self.conn.getEntry(name, ldap.SCOPE_BASE, filt, attrs)
            self.log.debug("toSuffix: %s found by its DN", ent.dn)

            if not ent.hasValue(attr_suffix):
                raise ValueError("Entry has no %s attribute %r" %
                                 (attr_suffix, ent))
            return ent.getValues(attr_suffix)
        else:
            raise InvalidArgumentError("entry or name are mandatory")

    def requireIndex(self, suffix):
        '''
        Should be moved in setProperties
        '''
        entries_backend = self.backend.list(suffix=suffix)
        # assume 1 local backend
        dn = entries_backend[0].dn
        replace = [(ldap.MOD_REPLACE, 'nsslapd-require-index', 'on')]
        self.modify_s(dn, replace)

    @classmethod
    def lint_uid(cls):
        return 'backends'


def _index_entry_attrs_from_dse(instance, bename, attr_name):
    """Load one index entry from ``dse.ldif`` (attribute keys lowercased)."""
    dse = DSEldif(instance)
    dn = "cn={},cn=index,cn={},cn=ldbm database,cn=plugins,cn=config".format(
        attr_name.lower(), bename.lower())
    return dse.get_entry_attrs(dn)


class Backend(DSLdapObject):
    """Backend DSLdapObject with:
    - must attributes = ['cn', 'nsslapd-suffix']
    - RDN attribute is 'cn'

    :param instance: An instance
    :type instance: lib389.DirSrv
    :param dn: Entry DN
    :type dn: str
    """

    _must_attributes = ['nsslapd-suffix', 'cn']

    def __init__(self, instance, dn=None):
        super(Backend, self).__init__(instance, dn)
        self._rdn_attribute = 'cn'
        self._must_attributes = ['nsslapd-suffix', 'cn']
        self._create_objectclasses = ['top', 'extensibleObject', BACKEND_OBJECTCLASS_VALUE]
        self._protected = False
        # Check if a mapping tree for this suffix exists.
        self._mts = MappingTrees(self._instance)

    def lint_uid(self):
        return lint_get_attr_val_utf8_l(self, 'cn')

    def _lint_virt_attrs(self):
        """Check if any virtual attribute are incorrectly indexed"""
        bename = self.lint_uid()
        indexes = self.get_indexes()
        suffix = lint_get_attr_val_utf8(self, 'nsslapd-suffix')
        server_running = self._instance.status()

        # First check nsrole
        try:
            if server_running:
                indexes.get('nsrole')
            else:
                index = DSLdapObject(self._instance,
                                     dn=f'cn=nsrole,cn=index,cn={bename},cn=ldbm database,cn=plugins,cn=config')
                if lint_get_attr_val_utf8_l(index, "objectclass") is None:
                    return

            report = copy.deepcopy(DSVIRTLE0001)
            report['check'] = f'backends:{bename}:virt_attrs'
            report['detail'] = report['detail'].replace('ATTR', 'nsrole')
            report['fix'] = report['fix'].replace('ATTR', 'nsrole')
            report['fix'] = report['fix'].replace('SUFFIX', suffix)
            report['fix'] = report['fix'].replace('YOUR_INSTANCE', self._instance.serverid)
            report['items'].append(suffix)
            report['items'].append('nsrole')
            yield report
        except:
            pass

        if not server_running:
            # Can not check the database content when the server is not running
            return

        # Check COS next
        for cosDefType in [CosIndirectDefinitions, CosPointerDefinitions, CosClassicDefinitions]:
            defs = cosDefType(self._instance, suffix).list()
            for cosDef in defs:
                attrs = lint_get_attr_val_utf8_l(cosDef, "cosAttribute").split()
                for attr in attrs:
                    if attr in ["default", "override", "operational", "operational-default", "merge-schemes"]:
                        # We are at the end, just break out
                        break
                    try:
                        indexes.get(attr)
                        # If we got here there is an index (bad)
                        report = copy.deepcopy(DSVIRTLE0001)
                        report['check'] = f'backends:{bename}:virt_attrs'
                        report['detail'] = report['detail'].replace('ATTR', attr)
                        report['fix'] = report['fix'].replace('ATTR', attr)
                        report['fix'] = report['fix'].replace('SUFFIX', suffix)
                        report['fix'] = report['fix'].replace('YOUR_INSTANCE', self._instance.serverid)
                        report['items'].append(suffix)
                        report['items'].append("Class Of Service (COS)")
                        report['items'].append("cosAttribute: " + attr)
                        yield report
                    except:
                        # this is what we hope for
                        pass

    def _lint_search(self):
        """Perform a search and make sure an entry is accessible
        """
        dn = lint_get_attr_val_utf8(self, 'nsslapd-suffix')
        bename = self.lint_uid()
        suffix = DSLdapObject(self._instance, dn=dn)
        try:
            suffix.get_attr_val('objectclass')
        except ldap.NO_SUCH_OBJECT:
            # backend root entry not created yet
            DSBLE0003['items'] = [dn, ]
            DSBLE0003['check'] = f'backends:{bename}:search'
            yield DSBLE0003
        except ldap.LDAPError as e:
            # Some other error
            DSBLE0002['detail'] = DSBLE0002['detail'].replace('ERROR', str(e))
            DSBLE0002['check'] = f'backends:{bename}:search'
            DSBLE0002['items'] = [dn, ]
            yield DSBLE0002

    def _lint_mappingtree(self):
        """Backend lint

        This should check for:
        * missing mapping tree entries for the backend
        * missing indices if we are local and have log access?
        """
        # Check for the missing mapping tree.
        suffix = lint_get_attr_val_utf8_l(self, 'nsslapd-suffix')
        bename = self.lint_uid()
        server_running = self._instance.status()
        mt = None
        try:
            if server_running:
                mt = self._mts.get(suffix)
            else:
                dse = DSEldif(self._instance)
                mapping_trees = dse.get_mapping_trees()
                for mapping_tree in mapping_trees:
                    dn = mapping_tree.replace("dn: ", "")
                    tree_obj = DSLdapObject(self._instance, dn=dn)
                    suffixes = lint_get_attr_vals_utf8_l(tree_obj, 'cn')
                    for suf in suffixes:
                        if suf.lower() == suffix.lower():
                            mt = tree_obj
                            break
            if mt is None or (lint_get_attr_val_utf8_l(mt, 'nsslapd-backend') != bename.lower() and
                              lint_get_attr_val_utf8(mt, 'nsslapd-state') != 'backend'):
                raise ldap.NO_SUCH_OBJECT("We have a matching suffix, but not a backend or correct database name.")
        except ldap.NO_SUCH_OBJECT:
            result = DSBLE0001
            result['check'] = f'backends:{bename}:mappingtree'
            result['items'] = [bename, ]
            yield result


    def _lint_backend_implementation(self):
        backend_impl = self._instance.get_db_lib()
        if backend_impl == 'bdb':
            result = DSBLE0006
            result['items'] = [self.lint_uid()]
            yield result


    def _lint_backend_implementation_cleanup_needed(self):
        db_files = os.listdir(self._instance.ds_paths.db_dir)
        if self._instance.ds_paths.db_home_dir is not None and \
           self._instance.ds_paths.db_home_dir != self._instance.ds_paths.db_dir and \
           os.path.isdir(self._instance.ds_paths.db_home_dir):
            db_files.extend(os.listdir(self._instance.ds_paths.db_home_dir))

        db_files = [f.lower() for f in db_files]
        db_files = sorted(set(db_files))

        mdb_files = ['data.mdb', 'info.mdb', 'lock.mdb']
        bdb_files = ['__db.001', 'dbversion', '__db.003', 'userroot', 'log.0000000001', '__db.002']

        bdb_files_present = all(file in db_files for file in bdb_files)
        mdb_files_present = all(file in db_files for file in mdb_files)

        if bdb_files_present and mdb_files_present:
            result = DSBLE0004
            result['items'] = [self.lint_uid()]
            yield result

    def _lint_backend_implementation_config_attributes(self):
        backend_impl = self._instance.get_db_lib()
        if self._instance.state == DIRSRV_STATE_ONLINE:
            config_attrs = DatabaseConfig(self._instance).get()
        else:
            config_attrs = DatabaseConfig.get_combined_flat_from_dse(self._instance)

        mdb_only_attrs = ['nsslapd-mdb-max-size', 'nsslapd-mdb-max-readers', 'nsslapd-mdb-max-dbs']
        bdb_only_attrs = ['nsslapd-dbcachesize',
                          'nsslapd-dbncache',
                          'nsslapd-db-logdirectory',
                          'nsslapd-db-circular-logging',
                          'nsslapd-db-transaction-wait',
                          'nsslapd-db-checkpoint-interval',
                          'nsslapd-db-compactdb-interval',
                          'nsslapd-db-compactdb-time',
                          'nsslapd-db-transaction-batch-val',
                          'nsslapd-db-transaction-batch-min-wait',
                          'nsslapd-db-transaction-batch-max-wait',
                          'nsslapd-db-logbuf-size',
                          'nsslapd-db-page-size',
                          'nsslapd-db-index-page-size',
                          'nsslapd-db-logfile-size',
                          'nsslapd-db-trickle-percentage',
                          'nsslapd-db-spin-count',
                          'nsslapd-db-verbose',
                          'nsslapd-db-debug',
                          'nsslapd-db-locks',
                          'nsslapd-db-locks-monitoring-enabled',
                          'nsslapd-db-locks-monitoring-threshold',
                          'nsslapd-db-locks-monitoring-pause',
                          'nsslapd-db-named-regions',
                          'nsslapd-db-private-mem',
                          'nsslapd-db-private-import-mem',
                          'nsslapd-db-shm-key',
                          'nsslapd-db-debug-checkpointing',
                          'nsslapd-db-lockdown',
                          'nsslapd-db-tx-max',
                          'nsslapd-online-import-encrypt',
                          'nsslapd-db-deadlock-policy']

        if backend_impl == 'bdb':
            invalid_attrs = [attr for attr in mdb_only_attrs if attr in config_attrs]
        else:  # mdb
            invalid_attrs = [attr for attr in bdb_only_attrs if attr in config_attrs]

        if invalid_attrs:
            result = DSBLE0005
            result['items'] = invalid_attrs
            yield result

    def _lint_cl_trimming(self):
        """Check that cl trimming is at least defined to prevent unbounded growth"""
        bename = self.lint_uid()
        suffix = lint_get_attr_val_utf8(self, 'nsslapd-suffix')
        replicas = Replicas(self._instance)
        try:
            # Check if replication is enabled
            if self._instance.status():
                replicas = replicas.get(suffix)
                cl = Changelog(self._instance, suffix=suffix)
            else:
                # Get dse replicas for this suffix
                dse = DSEldif(self._instance)
                replicas = dse.get_replicas()
                if len(replicas) == 0 or not dse.suffix_replicated(suffix):
                    return
                cl = DSLdapObject(self._instance, dn=f'cn=changelog,cn={bename},cn=ldbm database,cn=plugins,cn=config')
            if lint_get_attr_val_utf8(cl, 'nsslapd-changelogmaxentries') is None and \
               lint_get_attr_val_utf8(cl, 'nsslapd-changelogmaxage') is None:
                report = copy.deepcopy(DSCLLE0001)
                report['fix'] = report['fix'].replace('YOUR_INSTANCE', self._instance.serverid)
                report['check'] = f'backends:{bename}:cl_trimming'
                yield report
        except:
            # Suffix is not replicated
            self._log.debug(f"_lint_cl_trimming - backend ({suffix}) is not replicated")
            pass

    def _lint_system_indexes(self):
        """Check that system indexes are correctly configured"""
        bename = self.lint_uid()
        suffix = lint_get_attr_val_utf8(self, 'nsslapd-suffix')
        indexes = None
        if self._instance.state == DIRSRV_STATE_ONLINE:
            indexes = self.get_indexes()

        # Default system indexes taken from ldap/servers/slapd/back-ldbm/instance.c
        # Note: entryrdn and ancestorid are internal system indexes that are not
        # exposed in cn=config - they are managed internally by the server.
        # parentid works correctly with both lexicographic and integer ordering,
        # so integerOrderingMatch is not required.
        expected_system_indexes = {
            'parentid': {'types': ['eq'], 'matching_rule': None},
            'objectClass': {'types': ['eq'], 'matching_rule': None},
            'aci': {'types': ['pres'], 'matching_rule': None},
            'nscpEntryDN': {'types': ['eq'], 'matching_rule': None},
            'nsUniqueId': {'types': ['eq'], 'matching_rule': None},
            'nsds5ReplConflict': {'types': ['eq', 'pres'], 'matching_rule': None}
        }

        # Default system indexes taken from ldap/ldif/template-dse.ldif.in
        expected_system_indexes.update({
            'nsCertSubjectDN': {'types': ['eq'], 'matching_rule': None},
            'numsubordinates': {'types': ['pres'], 'matching_rule': None},
            'nsTombstoneCSN': {'types': ['eq'], 'matching_rule': None},
            'targetuniqueid': {'types': ['eq'], 'matching_rule': None}
        })


        # RetroCL plugin creates its own backend with an additonal index for changeNumber
        # See ldap/servers/plugins/retrocl/retrocl_create.c
        if suffix and suffix.lower() == 'cn=changelog':
            expected_system_indexes.update({
                'changeNumber': {'types': ['eq'], 'matching_rule': 'integerOrderingMatch'}
            })

        # USN plugin requires entryusn attribute indexed for equality with integerOrderingMatch rule
        # See ldap/ldif/template-dse.ldif.in
        try:
            usn_plugin = USNPlugin(self._instance)
            if lint_plugin_enabled(usn_plugin):
                expected_system_indexes.update({
                    'entryusn': {'types': ['eq'], 'matching_rule': 'integerOrderingMatch'}
                })
        except Exception as e:
            self._log.debug(f"_lint_system_indexes - Error checking USN plugin: {e}")

        discrepancies = []
        remediation_commands = []
        reindex_attrs = set()

        for attr_name, expected_config in expected_system_indexes.items():
            try:
                index = None
                actual_types = []
                actual_mrs = []
                index_missing = True

                if indexes is not None:
                    try:
                        index = indexes.get(attr_name)
                    except ldap.NO_SUCH_OBJECT:
                        index = None
                    except Exception as e:
                        self._log.debug(f"_lint_system_indexes - Error getting index {attr_name}: {e}")
                        discrepancies.append(f"Unable to check index {attr_name}: {str(e)}")
                        continue
                    index_missing = index is None
                    if index is not None:
                        actual_types = lint_get_attr_vals_utf8(index, 'nsIndexType') or []
                        actual_mrs = lint_get_attr_vals_utf8(index, 'nsMatchingRule') or []
                else:
                    entry = _index_entry_attrs_from_dse(self._instance, bename, attr_name)
                    index_missing = not entry
                    if entry:
                        actual_types = entry.get('nsindextype', []) or []
                        actual_mrs = entry.get('nsmatchingrule', []) or []

                # Check if index exists
                if index_missing:
                    discrepancies.append(f"Missing system index: {attr_name}")
                    # Generate remediation command
                    index_types = ' '.join([f"--index-type {t}" for t in expected_config['types']])
                    cmd = f"dsconf YOUR_INSTANCE backend index add {bename} --attr {attr_name} {index_types}"
                    if expected_config['matching_rule']:
                        cmd += f" --matching-rule {expected_config['matching_rule']}"
                    remediation_commands.append(cmd)
                    reindex_attrs.add(attr_name)  # New index needs reindexing
                else:
                    # Index exists, check configuration
                    # Normalize to lowercase for comparison
                    actual_types = [t.lower() for t in actual_types]
                    expected_types = [t.lower() for t in expected_config['types']]

                    # Check index types
                    missing_types = set(expected_types) - set(actual_types)
                    if missing_types:
                        discrepancies.append(f"Index {attr_name} missing types: {', '.join(missing_types)}")
                        missing_type_args = ' '.join([f"--add-type {t}" for t in missing_types])
                        cmd = f"dsconf YOUR_INSTANCE backend index set {bename} --attr {attr_name} {missing_type_args}"
                        remediation_commands.append(cmd)
                        reindex_attrs.add(attr_name)

                    # Check matching rules
                    expected_mr = expected_config.get('matching_rule')
                    if expected_mr:
                        actual_mrs_lower = [mr.lower() for mr in actual_mrs]
                        if expected_mr.lower() not in actual_mrs_lower:
                            discrepancies.append(f"Index {attr_name} missing matching rule: {expected_mr}")
                            # Add the missing matching rule
                            cmd = f"dsconf YOUR_INSTANCE backend index set {bename} --attr {attr_name} --add-mr {expected_mr}"
                            remediation_commands.append(cmd)
                            reindex_attrs.add(attr_name)

            except Exception as e:
                self._log.debug(f"_lint_system_indexes - Error checking index {attr_name}: {e}")
                discrepancies.append(f"Unable to check index {attr_name}: {str(e)}")

        if discrepancies:
            report = copy.deepcopy(DSBLE0007)
            report['check'] = f'backends:{bename}:system_indexes'
            report['items'] = [suffix]

            expected_indexes_list = []
            for attr_name, config in expected_system_indexes.items():
                types_str = "', '".join(config['types'])
                index_desc = f"- {attr_name}: index type{'s' if len(config['types']) > 1 else ''} '{types_str}'"
                if config['matching_rule']:
                    index_desc += f" with matching rule '{config['matching_rule']}'"
                expected_indexes_list.append(index_desc)

            formatted_expected_indexes = '\n'.join(expected_indexes_list)
            report['detail'] = report['detail'].replace('EXPECTED_INDEXES', formatted_expected_indexes)
            report['detail'] = report['detail'].replace('DISCREPANCIES', '\n'.join([f"- {d}" for d in discrepancies]))

            formatted_commands = '\n'.join([f"    # {cmd}" for cmd in remediation_commands])
            report['fix'] = report['fix'].replace('REMEDIATION_COMMANDS', formatted_commands)

            # Generate specific reindex commands for affected attributes
            if reindex_attrs:
                reindex_commands = []
                for attr in sorted(reindex_attrs):
                    reindex_cmd = f"dsconf YOUR_INSTANCE backend index reindex {bename} --attr {attr}"
                    reindex_commands.append(f"    # {reindex_cmd}")
                formatted_reindex_commands = '\n'.join(reindex_commands)
            else:
                formatted_reindex_commands = "    # No reindexing needed"

            report['fix'] = report['fix'].replace('REINDEX_COMMANDS', formatted_reindex_commands)
            report['fix'] = report['fix'].replace('YOUR_INSTANCE', self._instance.serverid)
            report['fix'] = report['fix'].replace('BACKEND_NAME', bename)
            yield report

    def _lint_obsolete_entrydn_index(self):
        """Detect obsolete entrydn index left over from pre-entryrdn migrations."""
        bename = self.lint_uid()
        suffix = self.get_attr_val_utf8('nsslapd-suffix')
        issues = []

        try:
            self.get_indexes().get('entrydn')
            issues.append('entrydn index is configured in cn=index')
        except ldap.NO_SUCH_OBJECT:
            pass
        except Exception as e:
            self._log.debug(f"_lint_obsolete_entrydn_index - config check failed: {e}")
            issues.append(f'Unable to check entrydn index configuration: {e}')

        db_dir = os.path.join(self._instance.ds_paths.db_dir, bename)
        if os.path.isdir(db_dir):
            for name in os.listdir(db_dir):
                if name == 'entrydn.db' or name.startswith('entrydn.db'):
                    issues.append(f'entrydn database file present: {name}')

        if not issues:
            return

        report = copy.deepcopy(DSBLE0008)
        report['check'] = f'backends:{bename}:obsolete_entrydn_index'
        report['items'] = [suffix]
        report['detail'] = report['detail'].replace('BACKEND_NAME', bename)
        report['fix'] = report['fix'].replace('YOUR_INSTANCE', self._instance.serverid)
        report['fix'] = report['fix'].replace('BACKEND_NAME', bename)
        report['fix'] = report['fix'].replace('DB_DIR', db_dir)
        yield report

    def create_sample_entries(self, version):
        """Creates sample entries under nsslapd-suffix value

        :param version: Sample entries version, i.e. 001003006
        :type version: str
        """

        self._log.debug('Requested sample entries at version %s....' % version)
        # Grab the correct sample entry config - remember this is a function ptr.
        centries = get_sample_entries(version)
        # apply it.
        basedn = self.get_attr_val('nsslapd-suffix')
        cent = centries(self._instance, basedn)
        # Now it's built, we can get the version for logging.
        self._log.debug('Creating sample entries at version %s' % cent.version)
        cent.apply()

    def _validate(self, rdn, properties, basedn):
        # We always need to call the super validate first. This way we can
        # guarantee that properties is a dictionary.
        # However, backend can take different properties. One is
        # based on the actual key, value of the object
        # one is the "python magic" types.
        # So we actually have to do the super validation later.
        if properties is None:
            raise ldap.UNWILLING_TO_PERFORM('Invalid request to create. Properties cannot be None')
        if type(properties) != dict:
            raise ldap.UNWILLING_TO_PERFORM("properties must be a dictionary")

        # This is converting the BACKEND_ types to the DS nsslapd- attribute values
        nprops = {}
        for key, value in properties.items():
            try:
                nprops[BACKEND_PROPNAME_TO_ATTRNAME[key]] = [value, ]
            except KeyError:
                # This means, it's not a mapped value, so continue
                nprops[key] = value

        (dn, valid_props) = super(Backend, self)._validate(rdn, nprops, basedn)

        try:
            self._mts.get(ensure_str(valid_props['nsslapd-suffix'][0]))
            raise ldap.UNWILLING_TO_PERFORM("Mapping tree for this suffix exists!")
        except ldap.NO_SUCH_OBJECT:
            pass
        try:
            self._mts.get(ensure_str(valid_props['cn'][0]))
            raise ldap.UNWILLING_TO_PERFORM("Mapping tree for this database exists!")
        except ldap.NO_SUCH_OBJECT:
            pass
        # We have to stash our valid props so that mapping tree can use them ...
        self._nprops_stash = valid_props

        return (dn, valid_props)

    def create(self, dn=None, properties=None, basedn=DN_LDBM, create_mapping_tree=True):
        """Add a new backend entry, create mapping tree,
         and, if requested, sample entries

        :param dn: DN of the new entry
        :type dn: str
        :param properties: Attributes and parameters for the new entry
        :type properties: dict
        :param basedn: Base DN of the new entry
        :type basedn: str
        :param create_mapping_tree: If a related mapping tree node should be created
        :type create_mapping_tree: bool

        :returns: DSLdapObject of the created entry
        """

        sample_entries = False
        parent_suffix = False

        # normalize suffix (remove spaces between comps)
        if dn is not None:
            dn_comps = ldap.dn.explode_dn(dn.lower())
            dn = ",".join(dn_comps)

        if properties is not None:
            dn_comps = ldap.dn.explode_dn(properties['nsslapd-suffix'])
            ndn = ",".join(dn_comps)
            properties['nsslapd-suffix'] = ndn
            sample_entries = properties.pop(BACKEND_SAMPLE_ENTRIES, False)
            parent_suffix = properties.pop('parent', False)

        # Okay, now try to make the backend.
        backend_obj = super(Backend, self).create(dn, properties, basedn)

        # We check if the mapping tree exists in create, so do this *after*
        if create_mapping_tree is True:
            mapping_tree_properties = {
                'cn': self._nprops_stash['nsslapd-suffix'],
                'nsslapd-state': 'backend',
                'nsslapd-backend': self._nprops_stash['cn'],
            }
            if parent_suffix:
                # This is a subsuffix, set the parent suffix
                mapping_tree_properties['nsslapd-parent-suffix'] = parent_suffix

            try:
                self._mts.create(properties=mapping_tree_properties)
            except Exception as e:
                try:
                    backend_obj.delete()
                except Exception as cleanup_error:
                    self._instance.log.error(f"Failed to cleanup backend after mapping tree creation failure: {cleanup_error}")
                raise e

        # We can't create the sample entries unless a mapping tree was installed.
        if sample_entries is not False and create_mapping_tree is True:
            self.create_sample_entries(sample_entries)
        return backend_obj

    def delete(self):
        """Deletes the backend, it's mapping tree and all related indices.
        This can be changed with the self._protected flag!

        :raises: - UnwillingToPerform - if backend is protected
                 - UnwillingToPerform - if nsslapd-state is not 'backend'
        """

        if self._protected:
            raise ldap.UNWILLING_TO_PERFORM("This is a protected backend!")
        # First check if the mapping tree has our suffix still.
        # suffix = self.get_attr_val('nsslapd-suffix')
        bename = self.get_attr_val_utf8('cn')
        try:
            mt = self._mts.get(selector=bename)
            # Assert the type is "backend"
            # Are these the right types....?
            if mt.get_attr_val_utf8_l('nsslapd-state') != 'backend':
                raise ldap.UNWILLING_TO_PERFORM('Can not delete the mapping tree, not for a backend! You may need to delete this backend via cn=config .... ;_; ')

            # Delete replicas first
            try:
                Replicas(self._instance).get(mt.get_attr_val_utf8('cn')).delete()
            except ldap.NO_SUCH_OBJECT:
                # No replica, no problem
                pass

            # Delete our mapping tree if it exists.
            mt.delete()
        except ldap.NO_SUCH_OBJECT:
            # Righto, it's already gone! Do nothing ...
            pass

        # Now remove our children, this is all ldbm config
        self._instance.delete_branch_s(self._dn, ldap.SCOPE_SUBTREE)

    def get_suffix(self):
        return self.get_attr_val_utf8_l('nsslapd-suffix')

    def disable(self):
        # Disable backend (mapping tree)
        suffix = self.get_attr_val_utf8_l('nsslapd-suffix')
        mt = self._mts.get(suffix)
        mt.set('nsslapd-state', 'disabled')

    def enable(self):
        # Enable Backend (mapping tree)
        suffix = self.get_attr_val_utf8_l('nsslapd-suffix')
        mt = self._mts.get(suffix)
        mt.set('nsslapd-state', 'backend')

    def get_mapping_tree(self):
        suffix = self.get_attr_val_utf8('nsslapd-suffix')
        return self._mts.get(suffix)

    def get_monitor(self):
        """Get a MonitorBackend(DSLdapObject) for the backend"""
        # We need to be a factor to the backend monitor
        from lib389.monitor import MonitorBackend

        monitor = MonitorBackend(instance=self._instance, dn="cn=monitor,%s" % self._dn)
        return monitor

    def get_indexes(self):
        """Get an Indexes(DSLdapObject) for the backend"""

        indexes = Indexes(self._instance, basedn="cn=index,%s" % self._dn)
        return indexes

    def get_index(self, attr_name):
        for index in self.get_indexes().list():
            idx_name = index.get_attr_val_utf8_l('cn')
            if idx_name == attr_name.lower():
                return index
        return None

    def del_index(self, attr_name):
        for index in self.get_indexes().list():
            idx_name = index.get_attr_val_utf8_l('cn')
            if idx_name == attr_name.lower():
                index.delete()
                return
        raise ValueError("Can not delete index because it does not exist")

    def add_index(self, attr_name, types, matching_rules=None, reindex=False):
        """ Add an index.

        :param attr_name - name of the attribute to index
        :param types - a List of index types(eq, pres, sub, approx)
        :param matching_rules - a List of matching rules for the index
        :param reindex - If set to True then index the attribute after creating it.
        """

        # Reject adding an index for a virtual attribute
        virt_attr_list = ['nsrole']
        for cosDefType in [CosIndirectDefinitions, CosPointerDefinitions, CosClassicDefinitions]:
            defs = cosDefType(self._instance, self.get_suffix()).list()
            for cosDef in defs:
                attrs = lint_get_attr_val_utf8_l(cosDef, "cosAttribute").split()
                for attr in attrs:
                    if attr in ["default", "override", "operational", "operational-default", "merge-schemes"]:
                        # We are at the end, just break out
                        break
                    virt_attr_list.append(attr)
        if attr_name.lower() in virt_attr_list:
            raise ValueError(f"You should not index a virtual attribute ({attr_name})")

        new_index = Index(self._instance)
        props = {'cn': attr_name,
                 'nsSystemIndex': 'False',
                 'nsIndexType': types,
                 }
        if matching_rules is not None:
            mrs = []
            for mr in matching_rules:
                mrs.append(mr)
            # Only add if there are actually rules present in the list.
            if len(mrs) > 0:
                props['nsMatchingRule'] = mrs
        new_index.create(properties=props, basedn="cn=index," + self._dn)

        if reindex:
            self.reindex(attr_name)

    def reindex(self, attrs=None, wait=False, watch=False):
        """Reindex the attributes for this backend
        :param attrs - an optional list of attributes to index
        :param wait - Set to true to wait for task to complete
        """
        args = {TASK_WAIT: wait, TASK_WATCH: watch}

        bename = self.get_attr_val_utf8('cn')
        reindex_task = Tasks(self._instance)
        reindex_task.reindex(benamebase=bename, attrname=attrs, args=args)

    def get_encrypted_attrs(self, just_names=False):
        """Get a list of the excrypted attributes
        :param just_names - If True only the encrypted attribute names are returned (instead of the full attribute entry)
        :returns - a list of attributes
        """
        attrs = EncryptedAttrs(self._instance, basedn=self._dn).list()
        if just_names:
            results = []
            for attr in attrs:
                results.append(attr.get_attr_val_utf8_l('cn'))
            return results
        else:
            return attrs

    def add_encrypted_attr(self, attr_name):
        """Add an encrypted attribute
        :param attr_name - name of the new encrypted attribute
        """
        new_attr = EncryptedAttr(self._instance)
        new_attr.create(basedn="cn=encrypted attributes," + self._dn, properties={'cn': attr_name,'nsEncryptionAlgorithm': 'AES'})

    def del_encrypted_attr(self, attr_name):
        """Delete encrypted attribute
        :param attr_name - Name of the encrypted attribute to delete
        """
        enc_attrs = EncryptedAttrs(self._instance, basedn="cn=encrypted attributes," + self._dn).list()
        for enc_attr in enc_attrs:
            attr = enc_attr.get_attr_val_utf8_l('cn').lower()
            if attr_name == attr.lower():
                enc_attr.delete()
                break

    def import_ldif(self, ldifs, chunk_size=None, encrypted=False, gen_uniq_id=None, only_core=False,
                    include_suffixes=None, exclude_suffixes=None):
        """Do an import of the suffix"""

        bs = Backends(self._instance)
        task = bs.import_ldif(self.rdn, ldifs, chunk_size, encrypted, gen_uniq_id, only_core,
                              include_suffixes, exclude_suffixes)
        return task

    def export_ldif(self, ldif=None, use_id2entry=False, encrypted=False, min_base64=False, no_uniq_id=False,
                    replication=False, not_folded=False, no_seq_num=False, include_suffixes=None, exclude_suffixes=None):
        """Do an export of the suffix"""

        bs = Backends(self._instance)
        task = bs.export_ldif(self.rdn, ldif, use_id2entry, encrypted, min_base64, no_uniq_id,
                              replication, not_folded, no_seq_num, include_suffixes, exclude_suffixes)
        return task

    def get_vlv_searches(self, vlv_name=None):
        """Return the VLV seaches for this backend, or return a specific search
        :param vlv_name - name of a VLV search entry to return
        :returns - A list of VLV searches or a single VLV sarch entry
        """
        vlv_searches = VLVSearches(self._instance, basedn=self._dn).list()
        if vlv_name is None:
            return vlv_searches

        # return specific search
        for vlv in vlv_searches:
            search_name = vlv.get_attr_val_utf8_l('cn')
            if search_name == vlv_name.lower():
                return vlv

        # No match
        raise ValueError("Failed to find VLV search entry")

    def add_vlv_search(self, vlvname, props, reindex=False):
        """Add a VLV search entry
        :param: vlvname - Name of the new VLV search entry
        :props - A dict of the attribute value pairs for the VLV search entry
        :param - reindex - Set to True to index the new attribute right away
        """
        basedn = self._dn
        vlv = VLVSearch(instance=self._instance)
        vlv.create(rdn="cn=" + vlvname, properties=props, basedn=basedn)

    def get_sub_suffixes(self):
        """Return a list of Backend's that are sub-suffixes of this backend.
        :returns: A list of Backend instances that are sub-suffixes
        """
        subsuffixes = []
        top_be_suffix = self.get_attr_val_utf8_l('nsslapd-suffix')
        if not top_be_suffix:
            return subsuffixes

        mts = self._mts.list()
        be_insts = Backends(self._instance).list()
        all_suffixes = {be.get_attr_val_utf8_l('nsslapd-suffix') for be in be_insts}

        for mt in mts:
            parent_suffix = mt.get_attr_val_utf8_l('nsslapd-parent-suffix')
            if parent_suffix is None:
                continue

            if is_subsuffix_of(parent_suffix, top_be_suffix, all_suffixes):
                child_suffix = mt.get_attr_val_utf8_l('cn')
                for be in be_insts:
                    if child_suffix == be.get_attr_val_utf8_l('nsslapd-suffix'):
                        subsuffixes.append(be)
                        break
        return subsuffixes

    def get_cos_indirect_defs(self):
        return CosIndirectDefinitions(self._instance, self._dn).list()

    def get_cos_pointer_defs(self):
        return CosPointerDefinitions(self._instance, self._dn).list()

    def get_cos_classic_defs(self):
        return CosClassicDefinitions(self._instance, self._dn).list()

    def get_cos_templates(self):
        return CosTemplates(self._instance, self._dn).list()

    def get_state(self):
        suffix = self.get_attr_val_utf8('nsslapd-suffix')
        try:
            mt = self._mts.get(suffix)
        except ldap.NO_SUCH_OBJECT:
            raise ValueError("Backend missing mapping tree entry, unable to get state")
        return mt.get_attr_val_utf8('nsslapd-state')

    def set_state(self, new_state):
        new_state = new_state.lower()
        suffix = self.get_attr_val_utf8('nsslapd-suffix')
        try:
            mt = self._mts.get(suffix)
        except ldap.NO_SUCH_OBJECT:
            raise ValueError("Backend missing mapping tree entry, unable to set configuration")

        if new_state not in ['backend', 'disabled',  'referral',  'referral on update']:
            raise ValueError(f"Invalid backend state {new_state}, value must be one of the following: 'backend', 'disabled',  'referral',  'referral on update'")

        # Can not change state of replicated backend
        replicas = Replicas(self._instance)
        try:
            # Check if replication is enabled
            replicas.get(suffix)
            raise ValueError("Can not change the backend state of a replicated suffix")
        except ldap.NO_SUCH_OBJECT:
            pass

        # Ok, change the state
        mt.replace('nsslapd-state', new_state)


class Backends(DSLdapObjects):
    """DSLdapObjects that represents DN_LDBM base DN
    This only does ldbm backends. Chaining backends are a special case
    of this, so they can be subclassed off.

    :param instance: An instance
    :type instance: lib389.DirSrv
    """

    def __init__(self, instance, basedn=None):
        # Basedn has to be here, despite not being used to satisfy
        # cli_base _generic_create.
        super(Backends, self).__init__(instance=instance)
        self._objectclasses = [BACKEND_OBJECTCLASS_VALUE]
        self._filterattrs = ['cn', 'nsslapd-suffix', 'nsslapd-directory']
        self._childobject = Backend
        self._basedn = DN_LDBM

    def list(self, paged_search=None, paged_critical=True, full_dn=False):
        """List backends via LDAP when online; read ``dse.ldif`` when offline (e.g. healthcheck)."""
        if self._instance.state != DIRSRV_STATE_ONLINE:
            return self._list_from_dse(paged_search=paged_search, paged_critical=paged_critical,
                                       full_dn=full_dn)
        return super(Backends, self).list(paged_search=paged_search, paged_critical=paged_critical,
                                          full_dn=full_dn)

    def _list_from_dse(self, paged_search=None, paged_critical=True, full_dn=False):
        dse = DSEldif(self._instance)
        names = dse.get_backends()
        insts = []
        for name in names:
            dn = f"cn={name},cn=ldbm database,cn=plugins,cn=config"
            if full_dn:
                insts.append(dn)
            else:
                insts.append(Backend(self._instance, dn=dn))
        return insts

    @classmethod
    def lint_uid(cls):
        return 'backends'

    def import_ldif(self, be_name, ldifs, chunk_size=None, encrypted=False, gen_uniq_id=None, only_core=False,
                    include_suffixes=None, exclude_suffixes=None):
        """Do an import of the suffix"""

        if not ldifs:
            raise ValueError("import_ldif: LDIF filename is missing")
        ldif_paths = []
        for ldif in list(ldifs):
            if not ldif.startswith("/"):
                if ldif.endswith(".ldif"):
                    ldif = os.path.join(self._instance.ds_paths.ldif_dir, ldif)
                else:
                    ldif = os.path.join(self._instance.ds_paths.ldif_dir, "%s.ldif" % ldif)
            ldif_paths.append(ldif)

        task = ImportTask(self._instance)
        task_properties = {'nsInstance': be_name,
                           'nsFilename': ldif_paths}
        if include_suffixes is not None:
            task_properties['nsIncludeSuffix'] = include_suffixes
        if exclude_suffixes is not None:
            task_properties['nsExcludeSuffix'] = exclude_suffixes
        if encrypted:
            task_properties['nsExportDecrypt'] = 'true'
        if only_core:
            task_properties['nsImportIndexAttrs'] = 'false'
        if chunk_size is not None:
            task_properties['nsImportChunkSize'] = chunk_size
        if gen_uniq_id is not None:
            # The CLI passes the kind and (for the deterministic kind) the
            # namespace as a single string, e.g. "deterministic <namespace>".
            # The server reads the kind from nsUniqueIdGenerator and the
            # namespace from the separate nsUniqueIdGeneratorNamespace, and it
            # matches the kind exactly, so split the two apart here.
            kind, _, namespace = gen_uniq_id.partition(" ")
            if kind not in ("none", "empty", "deterministic"):
                raise ValueError("gen_uniq_id should be none (no unique ID) | "
                                 "empty (time-based ID) | "
                                 "deterministic [namespace] (name-based ID)")
            namespace = namespace.strip()
            # Only the deterministic kind takes a namespace; reject trailing
            # text on none/empty instead of silently ignoring it.
            if kind != "deterministic" and namespace:
                raise ValueError("gen_uniq_id '{}' does not take a namespace"
                                 .format(kind))
            task_properties['nsUniqueIdGenerator'] = kind
            if kind == "deterministic" and namespace:
                # dsconf documents the namespace with a leading "00-"
                # (00-xxxxxxxx-xxxxxxxx-xxxxxxxx-xxxxxxxx), but the server's
                # uniqueid scanner expects the bare 4-group form
                # (xxxxxxxx-xxxxxxxx-xxxxxxxx-xxxxxxxx), so drop the prefix.
                if namespace.startswith("00-"):
                    namespace = namespace[3:]
                task_properties['nsUniqueIdGeneratorNamespace'] = namespace

        task.create(properties=task_properties)

        return task

    def export_ldif(self, be_names, ldif=None, use_id2entry=False, encrypted=False, min_base64=False, no_dump_uniq_id=False,
                    replication=False, not_folded=False, no_seq_num=False, include_suffixes=None, exclude_suffixes=None):
        """Do an export of the suffix"""

        task = ExportTask(self._instance)
        task_properties = {'nsInstance': be_names}
        if ldif == "":
            ldif = None
        if ldif is not None and not ldif.startswith("/"):
            if ldif.endswith(".ldif"):
                task_properties['nsFilename'] = os.path.join(self._instance.ds_paths.ldif_dir, ldif)
            else:
                task_properties['nsFilename'] = os.path.join(self._instance.ds_paths.ldif_dir, "%s.ldif" % ldif)
        elif ldif is not None and ldif.startswith("/"):
            if ldif.endswith(".ldif"):
                task_properties['nsFilename'] = ldif
            else:
                task_properties['nsFilename'] = "%s.ldif" % ldif
        else:
            tnow = datetime.now().strftime("%Y_%m_%d_%H_%M_%S")
            task_properties['nsFilename'] = os.path.join(self._instance.ds_paths.ldif_dir,
                                                         "%s-%s-%s.ldif" % (self._instance.serverid,
                                                                            "-".join(be_names), tnow))
        if include_suffixes is not None:
            task_properties['nsIncludeSuffix'] = include_suffixes
        if exclude_suffixes is not None:
            task_properties['nsExcludeSuffix'] = exclude_suffixes
        if use_id2entry:
            task_properties['nsUseId2Entry'] = 'true'
        if encrypted:
            task_properties['nsExportDecrypt'] = 'true'
        if replication:
            task_properties['nsExportReplica'] = 'true'
        if min_base64:
            task_properties['nsMinimalEncoding'] = 'true'
        if not_folded:
            task_properties['nsNoWrap'] = 'true'
        if no_dump_uniq_id:
            task_properties['nsDumpUniqId'] = 'false'
        if no_seq_num:
            task_properties['nsPrintKey'] = 'false'

        task = task.create(properties=task_properties)
        return task

    def delete_all_dangerous(self):
        """
        Delete all backends. This deletes from longest to shortest suffix
        to ensure correct delete ordering.
        """
        for be in sorted(self.list(), key=lambda be: len(be.get_suffix()), reverse=True):
            be.delete()

    def get_backend(self, suffix):
        """
        Return the backend associated with the provided suffix.
        """
        suffix_l = suffix.lower()
        for be in self.list():
            if be.get_attr_val_utf8_l('nsslapd-suffix') == suffix_l:
                return be
        return None


class DatabaseConfig(DSLdapObject):
    """Backend Database configuration

    The entire database configuration consists of the  main global configuration entry,
    and the underlying DB library configuration: whither BDB or LMDB.  The combined
    configuration should be presented as a single entity so the end user does not need
    to worry about what library is being used, and just focus on the configuration.

    :param instance: An instance
    :type instance: lib389.DirSrv
    :param dn: Entry DN
    :type dn: str
    """

    _GLOBAL_ATTRS = [
        'nsslapd-lookthroughlimit',
        'nsslapd-mode',
        'nsslapd-idlistscanlimit',
        'nsslapd-directory',
        'nsslapd-import-cachesize',
        'nsslapd-idl-switch',
        'nsslapd-search-bypass-filter-test',
        'nsslapd-search-use-vlv-index',
        'nsslapd-exclude-from-export',
        'nsslapd-serial-lock',
        'nsslapd-pagedlookthroughlimit',
        'nsslapd-pagedidlistscanlimit',
        'nsslapd-rangelookthroughlimit',
        'nsslapd-backend-opt-level',
        'nsslapd-backend-implement',
        'nsslapd-db-durable-transaction',
        'nsslapd-search-bypass-filter-test',
        'nsslapd-serial-lock',
        'nsslapd-dynamic-lists-enabled',
        'nsslapd-dynamic-lists-attr',
        'nsslapd-dynamic-lists-oc',
        'nsslapd-dynamic-lists-url-attr',
    ]
    _DB_ATTRS = {
        'bdb':
            [
                'nsslapd-dbcachesize',
                'nsslapd-db-logdirectory',
                'nsslapd-db-home-directory',
                'nsslapd-db-transaction-wait',
                'nsslapd-db-checkpoint-interval',
                'nsslapd-db-compactdb-interval',
                'nsslapd-db-compactdb-time',
                'nsslapd-db-page-size',
                'nsslapd-db-transaction-batch-val',
                'nsslapd-db-transaction-batch-min-wait',
                'nsslapd-db-transaction-batch-max-wait',
                'nsslapd-db-logbuf-size',
                'nsslapd-db-locks',
                'nsslapd-db-locks-monitoring-enabled',
                'nsslapd-db-locks-monitoring-threshold',
                'nsslapd-db-locks-monitoring-pause',
                'nsslapd-db-private-import-mem',
                'nsslapd-import-cache-autosize',
                'nsslapd-cache-autosize',
                'nsslapd-cache-autosize-split',
                'nsslapd-import-cachesize',
                'nsslapd-db-deadlock-policy',
            ],
        'mdb': [
                'nsslapd-mdb-max-size',
                'nsslapd-mdb-max-readers',
                'nsslapd-mdb-max-dbs',
                'nsslapd-cache-autosize',
            ]
    }

    def __init__(self, instance, dn="cn=config,cn=ldbm database,cn=plugins,cn=config"):
        super(DatabaseConfig, self).__init__(instance, dn)
        self._rdn_attribute = 'cn'
        self._must_attributes = ['cn']
        self._global_attrs = DatabaseConfig._GLOBAL_ATTRS
        self._db_attrs = DatabaseConfig._DB_ATTRS
        self._create_objectclasses = ['top', 'extensibleObject']
        self._protected = True
        # This could be "bdb" or "mdb", use what we have configured in the global config
        self._db_lib = self.get_attr_val_utf8_l('nsslapd-backend-implement')
        self._dn = "cn=config,cn=ldbm database,cn=plugins,cn=config"
        self._db_dn = f"cn={self._db_lib},cn=config,cn=ldbm database,cn=plugins,cn=config"
        self._globalObj = DSLdapObject(self._instance, dn=self._dn)
        self._dbObj = DSLdapObject(self._instance, dn=self._db_dn)
        # Assert there is no overlap in different config sets
        assert_c(len(set(self._global_attrs).intersection(set(self._db_attrs['bdb']), set(self._db_attrs['mdb']))) == 0)

    @classmethod
    def get_combined_flat_from_dse(cls, instance):
        """Return the same merged attribute dict as :meth:`get`, from ``dse.ldif`` (no LDAP)."""
        dse = DSEldif(instance)
        dn_global = "cn=config,cn=ldbm database,cn=plugins,cn=config"
        ag = dse.get_entry_attrs(dn_global.lower()) or {}
        db_impl = (ag.get('nsslapd-backend-implement') or [None])[0]
        if db_impl is not None:
            db_impl = db_impl.strip().lower()
        if not db_impl:
            db_impl = get_default_db_lib()
        if db_impl not in cls._DB_ATTRS:
            db_impl = get_default_db_lib()
        dn_db = f"cn={db_impl},cn=config,cn=ldbm database,cn=plugins,cn=config"
        attrs_db = dse.get_entry_attrs(dn_db.lower()) or {}
        combined = {}
        for k in cls._GLOBAL_ATTRS:
            combined[k] = ag.get(k, [])
        for k in cls._DB_ATTRS[db_impl]:
            combined[k] = attrs_db.get(k, [])
        return combined

    def get(self):
        """Get the combined config entries"""
        # Get and combine both sets of attributes
        global_attrs = self._globalObj.get_attrs_vals_utf8(self._global_attrs)
        db_attrs = self._dbObj.get_attrs_vals_utf8(self._db_attrs[self._db_lib])
        combined_attrs = {**global_attrs, **db_attrs}
        return combined_attrs

    def display(self):
        """Display the combined configuration"""
        global_attrs = self._globalObj.get_attrs_vals_utf8(self._global_attrs)
        db_attrs = self._dbObj.get_attrs_vals_utf8(self._db_attrs[self._db_lib])
        combined_attrs = {**global_attrs, **db_attrs}
        for (k, vo) in combined_attrs.items():
            if len(vo) == 0:
                vo = ""
            else:
                vo = vo[0]
            self._instance.log.info(f'{k}: {vo}')

    def get_db_lib(self):
        """Return the backend library, bdb, mdb, etc"""
        return self._db_lib

    def set(self, value_pairs):
        for attr, val in value_pairs:
            attr = attr.lower()
            if attr in self._global_attrs:
                global_config = DSLdapObject(self._instance, dn=self._dn)
                global_config.replace(attr, val)
            elif attr in self._db_attrs['bdb']:
                db_config = DSLdapObject(self._instance, dn=self._db_dn)
                db_config.replace(attr, val)
            elif attr in self._db_attrs['mdb']:
                db_config = DSLdapObject(self._instance, dn=self._db_dn)
                db_config.replace(attr, val)
            else:
                # Unknown attribute
                raise ValueError("Can not update database configuration with unknown attribute: " + attr)


class BackendSuffixView(CompositeDSLdapObject):
    """ Composite view between backend and mapping tree entries
        used by: dsconf instance backend suffix ...
    """

    def __init__(self, instance, be):
        super(BackendSuffixView, self).__init__(instance, be.dn)
        be_args = [
            'nsslapd-cachememsize',
            'nsslapd-cachesize',
            'nsslapd-cache-preserved-entries',
            'nsslapd-dncachememsize',
            'nsslapd-readonly',
            'nsslapd-require-index',
            'nsslapd-suffix'
        ]
        mt_args = [
            'orphan',
            'nsslapd-state',
            'nsslapd-referral',
        ]
        mt = be._mts.get(be.get_suffix())
        self.add_component(be, be_args)
        self.add_component(mt, mt_args)

    def get_state(self):
        return self.get_attr_val_utf8('nsslapd-state')

    def set_state(self, new_state):
        new_state = new_state.lower()
        suffix = self.get_attr_val_utf8('nsslapd-suffix')

        if new_state not in ['backend', 'disabled',  'referral',  'referral on update']:
            raise ValueError(f"Invalid backend state {new_state}, value must be one of the following: 'backend', 'disabled',  'referral',  'referral on update'")

        # Can not change state of replicated backend
        replicas = Replicas(self._instance)
        try:
            # Check if replication is enabled
            replicas.get(suffix)
            raise ValueError("Can not change the backend state of a replicated suffix")
        except ldap.NO_SUCH_OBJECT:
            pass

        # Ok, change the state
        self.set('nsslapd-state', new_state)
