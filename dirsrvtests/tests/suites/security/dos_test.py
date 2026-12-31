# --- BEGIN COPYRIGHT BLOCK ---
# Copyright (C) 2026 Red Hat, Inc.
# All rights reserved.
#
# License: GPL (version 3 or any later version).
# See LICENSE for details.
# --- END COPYRIGHT BLOCK ---
#
import logging
import os
import re
import time
import socket
import pytest
from lib389._constants import *
from test389.topologies import topology_st

pytestmark = pytest.mark.tier1
DEBUGGING = os.getenv("DEBUGGING", default=False)
logging.getLogger(__name__).setLevel(logging.DEBUG if DEBUGGING else logging.INFO)
log = logging.getLogger(__name__)


def _recv_exact(sock, count):
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        assert chunk, "LDAP connection closed while reading a response"
        data.extend(chunk)
    return bytes(data)


def _recv_ldap_message(sock):
    header = _recv_exact(sock, 2)
    assert header[0] == 0x30
    length = header[1]
    if length & 0x80:
        length = int.from_bytes(_recv_exact(sock, length & 0x7f), "big")
    body = _recv_exact(sock, length)
    assert body[0] == 0x02
    id_length = body[1]
    msgid = int.from_bytes(body[2:2 + id_length], "big")
    op_offset = 2 + id_length
    tag = body[op_offset]
    op_length = body[op_offset + 1]
    op_offset += 2
    if op_length & 0x80:
        length_bytes = op_length & 0x7f
        op_length = int.from_bytes(body[op_offset:op_offset + length_bytes], "big")
        op_offset += length_bytes
    return msgid, tag, body[op_offset:op_offset + op_length]


def _recv_search_done(sock, expected_msgid):
    while True:
        msgid, tag, payload = _recv_ldap_message(sock)
        assert msgid == expected_msgid
        assert tag in (0x64, 0x65), "unexpected LDAP response tag: {}".format(tag)
        if tag == 0x65:
            assert payload.startswith(b"\x0a\x01\x00"), "Search result was not LDAP success"
            return


def _wait_for_error_log(inst, offset, pattern, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with open(inst.errlog, "r", errors="replace") as errlog:
            errlog.seek(offset)
            match = re.search(pattern, errlog.read())
        if match:
            return match
        time.sleep(0.02)
    return None


def test_dos_partial_message(topology_st):
    """Verify that a partial LDAP message does not block previous operations on the same connection.

    This exercises the race deterministically instead of racing a wall-clock
    timeout: nsslapd-ioblocktimeout is pinned to a known, short value, and we
    wait on the error log for proof that the server actually queued the
    buffered second request ("more_data") before measuring how fast the
    first Bind response arrives. This avoids CI-load-dependent flakiness
    while still failing clearly (and quickly) if the connection mutex is
    ever held across the second worker's blocking read again.

    :id: 3c59bb2a-0f77-477e-aa1c-de3aa8a0fa80
    :setup: Standalone instance with connection logging and a short, pinned
        ioblocktimeout
    :steps:
        1. Connect to the server.
        2. Send a complete Anonymous Bind request followed by a partial second message.
        3. Wait for the error log to confirm the second (partial) message was buffered/queued.
        4. Verify that the Bind response for the first message is received promptly.
        5. Complete the second Bind request and receive its response.
        6. Verify that other connections can still be established and used.
    :expectedresults:
        1. Connection established.
        2. Data sent.
        3. The server logs that it queued the connection due to buffered data.
        4. Bind response received well within ioblocktimeout.
        5. The second Bind succeeds.
        6. Server remains responsive.
    """
    inst = topology_st.standalone
    original_loglevel = inst.config.get_attr_val_utf8("nsslapd-errorlog-level")
    original_ioblocktimeout = inst.config.get_attr_val_utf8("nsslapd-ioblocktimeout")
    # Short enough that a regression (worker blocked for the full timeout)
    # fails fast, long enough that CI scheduling jitter can't trip it.
    test_ioblocktimeout_ms = 5000
    s = None
    try:
        inst.config.loglevel([ErrorLog.CONNECT, ErrorLog.DEFAULT])
        inst.config.replace("nsslapd-ioblocktimeout", str(test_ioblocktimeout_ms))
        inst.restart()

        # Anonymous Bind (MsgID=1): 30 0c 02 01 01 60 07 02 01 03 04 00 80 00
        bind_req = b'\x30\x0c\x02\x01\x01\x60\x07\x02\x01\x03\x04\x00\x80\x00'
        # Partial Bind (MsgID=2): 30 0c 02 01 02 ... (stops here)
        partial_req = b'\x30\x0c\x02\x01\x02'

        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect((inst.host, inst.port))
        # Generous safety-net timeout: a true hang (bug reintroduced) should
        # approach the full ioblocktimeout, so this only needs enough margin
        # over that worst case to avoid masking a real failure as an error.
        s.settimeout((test_ioblocktimeout_ms / 1000.0) + 5)

        log_offset = os.path.getsize(inst.errlog)
        log.info("Sending full bind request + partial second message")
        s.sendall(bind_req + partial_req)

        # Confirm the race window is actually open: the server must have
        # buffered the partial second message and queued the connection
        # before we start timing the response.
        queued = _wait_for_error_log(
            inst, log_offset, r"conn \d+ queued because more_data", 5)
        assert queued is not None, "the partial second message was not buffered/queued"

        start = time.monotonic()
        log.info("Waiting for bind response...")
        try:
            msgid, tag, payload = _recv_ldap_message(s)
        except socket.timeout:
            pytest.fail("Timed out waiting for bind response. The server might be deadlocked.")
        elapsed = time.monotonic() - start
        log.info(f"Bind response received after {elapsed:.2f}s")
        log.debug(f"Received Bind response payload: {payload.hex()}")

        # Bind response for MsgID=1: 30 0c 02 01 01 61 07 0a 01 00 04 00 04 00
        assert (msgid, tag) == (1, 0x61)
        assert payload.startswith(b"\x0a\x01\x00")
        # The real regression signature is the response taking close to the
        # full ioblocktimeout. A healthy server replies almost
        # immediately, so a generous fraction of the timeout still leaves
        # plenty of margin above normal scheduling noise.
        assert elapsed < (test_ioblocktimeout_ms / 1000.0) / 2, (
            f"Bind response took {elapsed:.2f}s - the server may be blocked "
            f"behind the partial second LDAP message"
        )
        log.info("Successfully received a prompt bind response for the first operation")
        s.sendall(bind_req[5:])
        msgid, tag, payload = _recv_ldap_message(s)
        assert (msgid, tag) == (2, 0x61)
        assert payload.startswith(b"\x0a\x01\x00")
    finally:
        if s is not None:
            s.close()
        inst.config.replace("nsslapd-errorlog-level", original_loglevel)
        inst.config.replace("nsslapd-ioblocktimeout", original_ioblocktimeout)
        inst.restart()

    # Verify server is still responsive
    log.info("Verifying server responsiveness")
    inst.open()
    assert "dn: cn=directory manager" == inst.whoami_s()


def test_pipelined_partial_request_has_one_reader(topology_st):
    """A fragmented PDU must be resumed by one reader, and must not hold that reader.

    The reader that sees the first fragment returns instead of waiting for the
    body, so the remaining bytes may be picked up by any worker - but only one
    at a time, and the request must still be answered exactly once.

    :id: 357d2ba4-ae82-4da4-9b8b-f97de9653c26
    :setup: Standalone instance with two worker threads and connection logging
    :steps:
        1. Send a complete Search request and the first five bytes of a second
           Search on one connection.
        2. Receive the first Search result while the second request is incomplete.
        3. Check that the server queued the buffered second request.
        4. Check that a Bind on a new connection is answered while the second
           request is still incomplete.
        5. Send the rest of the second Search and receive its result, then reuse
           the connection for a third Search.
    :expectedresults:
        1. Connection established.
        2. The first Search succeeds within a fraction of ioblocktimeout.
        3. The second request is queued from buffered data.
        4. The incomplete request holds no worker thread.
        5. The second Search is resumed, answered exactly once, and leaves the
           connection usable.
    """
    inst = topology_st.standalone
    original_threads = inst.config.get_attr_val_utf8("nsslapd-threadnumber")
    original_loglevel = inst.config.get_attr_val_utf8("nsslapd-errorlog-level")
    original_ioblocktimeout = inst.config.get_attr_val_utf8("nsslapd-ioblocktimeout")
    test_ioblocktimeout_ms = 5000
    target = None
    try:
        inst.config.replace("nsslapd-threadnumber", "2")
        inst.config.replace("nsslapd-ioblocktimeout", str(test_ioblocktimeout_ms))
        inst.config.loglevel([ErrorLog.CONNECT, ErrorLog.DEFAULT])
        inst.restart()

        target = socket.create_connection((inst.host, inst.port), timeout=5)
        target.settimeout((test_ioblocktimeout_ms / 1000.0) + 5)
        # Complete an initial Bind before sending the pipelined Search requests.
        target.sendall(bytes.fromhex("30 0c 02 01 01 60 07 02 01 03 04 00 80 00"))
        assert _recv_ldap_message(target)[:2] == (1, 0x61)

        search = (bytes.fromhex("30 25 02 01 02 63 20 04 00 0a 01 00 0a 01 00 "
                                "02 01 00 02 01 00 01 01 00 87 0b") +
                  b"objectClass" + bytes.fromhex("30 00"))
        search2 = search[:4] + b"\x03" + search[5:]
        log_offset = os.path.getsize(inst.errlog)
        start = time.monotonic()
        target.sendall(search + search2[:5])
        _recv_search_done(target, 2)
        first_elapsed = time.monotonic() - start
        assert first_elapsed < (test_ioblocktimeout_ms / 1000.0) / 2, (
            "the first Search took {:.2f}s while the second one was fragmented"
            .format(first_elapsed))

        queued = _wait_for_error_log(inst, log_offset,
                                     r"conn (\d+) queued because more_data", 5)
        assert queued is not None, "the second Search was not queued from buffered data"
        conn_id = queued.group(1)

        # The fragment must cost no worker: another connection must be served
        # while the second Search is still incomplete.
        probe = socket.create_connection((inst.host, inst.port), timeout=5)
        probe.settimeout((test_ioblocktimeout_ms / 1000.0) + 5)
        try:
            start = time.monotonic()
            probe.sendall(bytes.fromhex("30 0c 02 01 01 60 07 02 01 03 04 00 80 00"))
            assert _recv_ldap_message(probe)[:2] == (1, 0x61)
            probe_elapsed = time.monotonic() - start
        finally:
            probe.close()
        assert probe_elapsed < (test_ioblocktimeout_ms / 1000.0) / 2, (
            "the fragmented request still holds a worker: a Bind took {:.2f}s"
            .format(probe_elapsed))

        # Completing the fragment must be answered once, and must not be taken
        # for an ioblocktimeout that drops the connection.
        resume_offset = os.path.getsize(inst.errlog)
        target.sendall(search2[5:])
        _recv_search_done(target, 3)
        target.settimeout(0.5)
        try:
            extra = target.recv(1)
        except socket.timeout:
            extra = None
        finally:
            target.settimeout((test_ioblocktimeout_ms / 1000.0) + 5)
        assert extra is None, (
            "the resumed request was answered more than once or closed the "
            "connection: {!r}".format(extra))

        expired = _wait_for_error_log(
            inst, resume_offset,
            r"ioblocktimeout expired on connection {}".format(conn_id), 0.5)
        assert expired is None, (
            "the fragmented request was dropped instead of resumed: {}".format(
                expired.group(0)))

        target.sendall(search[:4] + b"\x04" + search[5:])
        _recv_search_done(target, 4)
    finally:
        if target is not None:
            target.close()
        inst.config.replace("nsslapd-errorlog-level", original_loglevel)
        inst.config.replace("nsslapd-ioblocktimeout", original_ioblocktimeout)
        inst.config.replace("nsslapd-threadnumber", original_threads)
        inst.restart()

    inst.open()
    assert "dn: cn=directory manager" == inst.whoami_s()


def test_partial_messages_do_not_hold_workers(topology_st):
    """An incomplete PDU must not keep a worker waiting for its body.

    :id: 2f4b0c6e-9a1d-4c7e-8b3f-6d5a1c9e7b20
    :setup: Standalone instance, two worker threads, short pinned ioblocktimeout
    :steps:
        1. Pin nsslapd-threadnumber to 2 and nsslapd-ioblocktimeout to 5000, and
           restart the server.
        2. Open two connections and send only the first five bytes of an
           LDAPMessage on each.
        3. Wait for the server to read the partial PDU on both connections.
        4. Open a new connection and time an anonymous Bind against it.
        5. Wait past ioblocktimeout and check that the two parked connections
           were disconnected.
    :expectedresults:
        1. Server restarted with the pinned limits.
        2. Both connections accepted.
        3. Both partial PDUs were read and buffered by the server.
        4. The Bind response arrives well within ioblocktimeout, so the parked
           PDUs hold no worker.
        5. The server disconnects the parked connections at ioblocktimeout.
    """
    inst = topology_st.standalone
    original_threads = inst.config.get_attr_val_utf8("nsslapd-threadnumber")
    original_loglevel = inst.config.get_attr_val_utf8("nsslapd-errorlog-level")
    original_ioblocktimeout = inst.config.get_attr_val_utf8("nsslapd-ioblocktimeout")
    worker_count = 2
    test_ioblocktimeout_ms = 5000
    parked = []
    probe = None
    try:
        inst.config.replace("nsslapd-threadnumber", str(worker_count))
        inst.config.replace("nsslapd-ioblocktimeout", str(test_ioblocktimeout_ms))
        inst.config.loglevel([ErrorLog.CONNECT, ErrorLog.DEFAULT])
        inst.restart()

        log_offset = os.path.getsize(inst.errlog)
        # Valid LDAPMessage prefix (30 0c 02 01 02), body never sent.
        partial_req = bytes.fromhex("30 0c 02 01 02")
        for _ in range(worker_count):
            sock = socket.create_connection((inst.host, inst.port), timeout=5)
            sock.settimeout(5)
            sock.sendall(partial_req)
            parked.append(sock)

        first_read = _wait_for_error_log(inst, log_offset,
                                         r"connection \d+ read 5 bytes", 5)
        assert first_read is not None, "the server did not read the first partial PDU"
        second_read = _wait_for_error_log(inst, log_offset + first_read.end(),
                                          r"connection \d+ read 5 bytes", 5)
        assert second_read is not None, "the server did not read the second partial PDU"

        probe = socket.create_connection((inst.host, inst.port), timeout=5)
        probe.settimeout((test_ioblocktimeout_ms / 1000.0) + 5)
        start = time.monotonic()
        probe.sendall(bytes.fromhex("30 0c 02 01 01 60 07 02 01 03 04 00 80 00"))
        msgid, tag, payload = _recv_ldap_message(probe)
        elapsed = time.monotonic() - start
        assert (msgid, tag) == (1, 0x61)
        assert payload.startswith(b"\x0a\x01\x00")
        assert elapsed < (test_ioblocktimeout_ms / 1000.0) / 2, (
            "Bind took {:.2f}s while {} incomplete PDUs were parked: they still "
            "hold worker threads".format(elapsed, worker_count))

        # The parked connections must still be dropped at ioblocktimeout.
        time.sleep((test_ioblocktimeout_ms / 1000.0) + 1)
        for sock in parked:
            sock.settimeout(5)
            try:
                assert sock.recv(1) == b"", "a parked connection was not disconnected"
            except ConnectionResetError:
                pass
    finally:
        for sock in parked:
            sock.close()
        if probe is not None:
            probe.close()
        inst.config.replace("nsslapd-errorlog-level", original_loglevel)
        inst.config.replace("nsslapd-ioblocktimeout", original_ioblocktimeout)
        inst.config.replace("nsslapd-threadnumber", original_threads)
        inst.restart()

    inst.open()
    assert "dn: cn=directory manager" == inst.whoami_s()
