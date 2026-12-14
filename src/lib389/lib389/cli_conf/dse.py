# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---

import json
import ldap

from lib389.rootdse import RootDSE
from lib389._mapped_object import _search_ext_s
from lib389.utils import ensure_str, ensure_list_str
from lib389.cli_base import CustomHelpFormatter

_SHOW_TO_ATTRS = {
    'naming-contexts': ('namingContexts',),
    'backend-suffix': ('nsBackendSuffix',),
    'supported-extensions': ('supportedExtension',),
    'supported-controls': ('supportedControl',),
    'supported-features': ('supportedFeatures',),
    'supported-ldap-version': ('supportedLDAPVersion',),
    'supported-sasl-mechs': ('supportedSASLMechanisms',),
    'available-sasl-mechs': ('availableSASLMechanisms',),
    'vendor-info': ('vendorName', 'vendorVersion'),
}

_SHOW_CHOICES = tuple(_SHOW_TO_ATTRS.keys())

_SHOW_METAVAR = '{%s}' % '|'.join(_SHOW_CHOICES)


def _strip_objectclass(attrs):
    return {k: v for k, v in attrs.items() if ensure_str(k).lower() != 'objectclass'}


def _strip_objectclass_display(text):
    if not text:
        return text
    lines = []
    for line in text.splitlines():
        if line.lower().startswith('objectclass:'):
            continue
        lines.append(line)
    return '\n'.join(lines)


def _attrs_entry_json(dn, attrs):
    str_attrs = {ensure_str(k).lower(): ensure_list_str(v) for k, v in _strip_objectclass(attrs).items()}
    return json.dumps({"type": "entry", "dn": ensure_str(dn), "attrs": str_attrs}, indent=4)


def _rootdse_search_attrs(rootdse, attrlist):
    """Return root DSE attributes from an explicit attribute list."""
    attrs_entry = _search_ext_s(
        rootdse._instance,
        rootdse._dn,
        ldap.SCOPE_BASE,
        rootdse._object_filter,
        attrlist=attrlist,
        serverctrls=rootdse._server_controls,
        clientctrls=rootdse._client_controls,
        escapehatch='i am sure')
    if len(attrs_entry) == 0:
        return {}
    attrs = {}
    for (key, values) in attrs_entry[0].data.items():
        attrs[key] = ensure_list_str(values)
    return attrs


def _show_modes_to_attrs(show_modes):
    """Map CLI --show values to LDAP attribute names, preserving order."""
    attrs = []
    for mode in show_modes:
        for attr in _SHOW_TO_ATTRS[mode]:
            if attr not in attrs:
                attrs.append(attr)
    return attrs


def _rootdse_attrlist_for_show(show_modes):
    """Standard root DSE attributes plus any extra groups requested with --show."""
    attrlist = ['*']
    for attr in _show_modes_to_attrs(show_modes):
        if attr not in attrlist:
            attrlist.append(attr)
    return attrlist


def _emit_rootdse(log, args, rootdse, attrlist):
    if args.json:
        log.info(_attrs_entry_json('', _rootdse_search_attrs(rootdse, attrlist)))
    else:
        output = rootdse.display(attrlist=attrlist)
        if output:
            log.info(_strip_objectclass_display(output).rstrip())


def dse_show(inst, basedn, log, args):
    """Display the root DSE entry."""
    rootdse = RootDSE(inst)
    show = args.show

    if not show:
        _emit_rootdse(log, args, rootdse, ['*', '+'])
    else:
        _emit_rootdse(log, args, rootdse, _rootdse_attrlist_for_show(show))


def create_parser(subparsers):
    dse_parser = subparsers.add_parser(
        'dse',
        help='Display the root DSE entry',
        formatter_class=CustomHelpFormatter)
    dse_parser.set_defaults(func=dse_show)
    dse_parser.add_argument(
        '--show',
        choices=_SHOW_CHOICES,
        nargs='+',
        action='extend',
        default=None,
        metavar=(_SHOW_METAVAR, 'OPTION'),
        help='Attribute groups to include with the standard root DSE attributes; '
             'repeat --show and/or give several group names per --show; omit '
             '--show to display the full root DSE including operational '
             'attributes. Values: %(choices)s')