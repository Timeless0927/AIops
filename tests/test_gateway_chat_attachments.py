from __future__ import annotations

import hashlib
import socket
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from apps.aiops_k8s_gateway.chat_attachments import ChatAttachmentError, ChatAttachments, attachment_scanning, scan_with_clamav
from apps.aiops_k8s_gateway.chat_sessions import ChatSessions
from image_input_fixtures import PNG
from apps.aiops_k8s_gateway.gateway_db import GatewayDatabase
from chat_history_fixtures import seed_legacy_session


PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


def _reserve(store: ChatAttachments, session: str, *, key: str, filename: str, size: int | None = None):
    return store.reserve(
        "user-1", session, filename=filename, content_type="image/png" if filename.endswith(".png") else "text/plain",
        declared_size=len(PNG) if size is None else size, idempotency_key=key,
    )


@pytest.mark.parametrize("response,expected", [
    (b"stream: OK\0", True),
    (b"stream: Eicar-Test-Signature FOUND\0", False),
    (b"stream: INSTREAM size limit exceeded ERROR\0", None),
    (b"stream: OK", None),
    (b"stream: NOTOK\0", None),
])
def test_clamav_instream_reads_real_nul_framing_and_fails_closed(response, expected):
    content = b"controlled attachment bytes\n"
    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as executor:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(2)
        config = {"host": "127.0.0.1", "port": listener.getsockname()[1], "timeout": 2}

        def scanner():
            with listener.accept()[0] as peer:
                peer.settimeout(2)
                received = bytearray()
                expected_wire = b"zINSTREAM\0" + len(content).to_bytes(4, "big") + content + b"\0" * 4
                while len(received) < len(expected_wire):
                    part = peer.recv(len(expected_wire) - len(received))
                    if not part:
                        raise EOFError("Incomplete INSTREAM request")
                    received.extend(part)
                assert bytes(received) == expected_wire
                peer.sendall(response)

        served = executor.submit(scanner)
        if expected is None:
            with pytest.raises(OSError, match="invalid scanner response"):
                scan_with_clamav(content, **config)
        else:
            assert scan_with_clamav(content, **config) is expected
        served.result(timeout=2)


def test_supported_attachment_is_scanned_persisted_and_hash_deduplicated(tmp_path: Path, monkeypatch) -> None:
    sessions = ChatSessions(tmp_path / "gateway.db")
    session = str(sessions.create("user-1", idempotency_key="create")['id'])
    store = ChatAttachments(tmp_path / "gateway.db", scanner=lambda _: True, scanning_enabled=True)
    first = _reserve(store, session, key="one", filename="logs/incident.png")
    ready = store.upload("user-1", session, str(first["id"]), PNG, idempotency_key="upload-one")
    second = _reserve(store, session, key="two", filename="copy.png")
    duplicate = store.upload("user-1", session, str(second["id"]), PNG, idempotency_key="upload-two")

    assert ready["status"] == duplicate["status"] == "ready"
    assert ready["filename"] == "incident.png"
    assert ready["sha256"] == hashlib.sha256(PNG).hexdigest()
    blobs = list((tmp_path / "chat-attachments" / "blobs").iterdir())
    assert len(blobs) == 1 and blobs[0].name == ready["sha256"]
    with pytest.raises(ChatAttachmentError) as immutable:
        store.upload("user-1", session, str(first["id"]), b"different", idempotency_key="replace")
    assert immutable.value.code == "attachment_immutable"
    monkeypatch.setattr("apps.aiops_k8s_gateway.chat_attachments.MAX_FILE_BYTES", 3)
    with pytest.raises(ChatAttachmentError) as oversized_immutable:
        store.upload("user-1", session, str(first["id"]), b"long", idempotency_key="replace-large")
    assert oversized_immutable.value.code == "attachment_immutable"


def test_validation_rejects_spoofing_sensitive_text_and_limits(tmp_path: Path) -> None:
    sessions = ChatSessions(tmp_path / "gateway.db")
    session = str(sessions.create("user-1", idempotency_key="create")['id'])
    store = ChatAttachments(tmp_path / "gateway.db", scanner=lambda _: pytest.fail("disabled must not scan"))
    with pytest.raises(ChatAttachmentError) as unsupported:
        store.reserve("user-1", session, filename="secret.pem", content_type="application/x-pem-file", declared_size=10, idempotency_key="bad")
    assert unsupported.value.code == "unsupported_type"
    item = store.reserve("user-1", session, filename="notes.txt", content_type="text/plain", declared_size=64, idempotency_key="text")
    rejected = store.upload("user-1", session, str(item["id"]), b"password = hunter2\n", idempotency_key="text-upload")
    assert rejected["status"] == "rejected"
    assert rejected["rejection_code"] == "sensitive_content"
    json_item = store.reserve("user-1", session, filename="settings.json", content_type="application/json", declared_size=16, idempotency_key="json")
    json_rejected = store.upload("user-1", session, str(json_item["id"]), b'{"token":"abc"}', idempotency_key="json-upload")
    assert json_rejected["status"] == "rejected" and json_rejected["rejection_code"] == "sensitive_content"
    with pytest.raises(ChatAttachmentError) as too_large:
        store.reserve("user-1", session, filename="large.txt", content_type="text/plain", declared_size=20 * 1024 * 1024 + 1, idempotency_key="large")
    assert too_large.value.code == "attachment_too_large"
    spoof = store.reserve("user-1", session, filename="spoof.png", content_type="image/png", declared_size=7, idempotency_key="spoof")
    spoofed = store.upload("user-1", session, str(spoof["id"]), b"not png", idempotency_key="spoof-upload")
    assert spoofed["status"] == "rejected" and spoofed["rejection_code"] == "mime_mismatch"
    oversized_text = store.reserve("user-1", session, filename="huge.txt", content_type="text/plain", declared_size=1 * 1024 * 1024 + 1, idempotency_key="huge")
    parsed = store.upload("user-1", session, str(oversized_text["id"]), b"a" * (1 * 1024 * 1024 + 1), idempotency_key="huge-upload")
    assert parsed["status"] == "rejected" and parsed["rejection_code"] == "parse_limit"


def test_pdf_extracted_sensitive_text_is_rejected(tmp_path: Path) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 20 100 Td (password = hunter2) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)

    sessions = ChatSessions(tmp_path / "gateway.db")
    session = str(sessions.create("user-1", idempotency_key="create")["id"])
    store = ChatAttachments(tmp_path / "gateway.db", scanner=lambda _: True)
    item = store.reserve("user-1", session, filename="report.pdf", content_type="application/pdf", declared_size=len(output.getvalue()), idempotency_key="reserve")
    rejected = store.upload("user-1", session, str(item["id"]), output.getvalue(), idempotency_key="upload")
    assert rejected["status"] == "rejected" and rejected["rejection_code"] == "sensitive_content"


def test_scanner_failure_is_fail_closed_and_only_ready_can_bind(tmp_path: Path) -> None:
    sessions = ChatSessions(tmp_path / "gateway.db")
    session = str(sessions.create("user-1", idempotency_key="create")['id'])
    store = ChatAttachments(tmp_path / "gateway.db", scanner=lambda _: (_ for _ in ()).throw(TimeoutError()), scanning_enabled=True)
    item = store.reserve("user-1", session, filename="log.txt", content_type="text/plain", declared_size=3, idempotency_key="one")
    failed = store.upload("user-1", session, str(item["id"]), b"ok\n", idempotency_key="upload")
    assert failed["status"] == "failed"
    assert failed["rejection_code"] == "scanner_unavailable"
    assert failed["message_id"] is None and failed["input_id"] is None
    assert store.get("user-1", session, str(item["id"])) == failed


def test_cross_user_access_is_hidden_and_session_delete_collects_blob(tmp_path: Path) -> None:
    sessions = ChatSessions(tmp_path / "gateway.db")
    session = str(sessions.create("user-1", idempotency_key="create")['id'])
    store = ChatAttachments(tmp_path / "gateway.db", scanner=lambda _: True)
    item = store.reserve("user-1", session, filename="log.txt", content_type="text/plain", declared_size=3, idempotency_key="one")
    item = store.upload("user-1", session, str(item["id"]), b"ok\n", idempotency_key="upload")
    with pytest.raises(ChatAttachmentError) as hidden:
        store.get("user-2", session, str(item["id"]))
    assert hidden.value.code == "attachment_not_found"
    blob = tmp_path / "chat-attachments" / "blobs" / str(item["sha256"])
    assert blob.exists()
    sessions.delete("user-1", session, idempotency_key="delete")
    store.collect_garbage()
    assert not blob.exists()


def test_count_total_and_malware_limits_are_enforced_at_reserve_and_scan(tmp_path: Path) -> None:
    sessions = ChatSessions(tmp_path / "gateway.db")
    session = str(sessions.create("user-1", idempotency_key="create")['id'])
    store = ChatAttachments(tmp_path / "gateway.db", scanner=lambda _: False, scanning_enabled=True)
    for index in range(5):
        store.reserve("user-1", session, filename=f"{index}.txt", content_type="text/plain", declared_size=1, idempotency_key=f"reserve-{index}")
    with pytest.raises(ChatAttachmentError) as count:
        store.reserve("user-1", session, filename="six.txt", content_type="text/plain", declared_size=1, idempotency_key="reserve-six")
    assert count.value.code == "attachment_count_limit"
    other = str(sessions.create("user-1", idempotency_key="other")['id'])
    store.reserve("user-1", other, filename="a.txt", content_type="text/plain", declared_size=20 * 1024 * 1024, idempotency_key="a")
    store.reserve("user-1", other, filename="b.txt", content_type="text/plain", declared_size=20 * 1024 * 1024, idempotency_key="b")
    with pytest.raises(ChatAttachmentError) as total:
        store.reserve("user-1", other, filename="c.txt", content_type="text/plain", declared_size=10 * 1024 * 1024 + 1, idempotency_key="c")
    assert total.value.code == "attachment_total_too_large"
    item = store.reserve("user-1", other, filename="malware.txt", content_type="text/plain", declared_size=4, idempotency_key="malware")
    rejected = store.upload("user-1", other, str(item["id"]), b"evil", idempotency_key="malware-upload")
    assert rejected["status"] == "rejected" and rejected["rejection_code"] == "malware_detected"

    concurrent_session = str(sessions.create("user-1", idempotency_key="concurrent")["id"])

    def reserve_concurrently(index: int) -> str:
        try:
            return str(store.reserve("user-1", concurrent_session, filename=f"c-{index}.txt", content_type="text/plain", declared_size=1, idempotency_key=f"concurrent-{index}")["status"])
        except ChatAttachmentError as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=6) as executor:
        results = list(executor.map(reserve_concurrently, range(6)))
    assert results.count("pending") == 5 and results.count("attachment_count_limit") == 1


def test_failed_scanner_retry_reprocesses_quarantined_bytes(tmp_path: Path) -> None:
    sessions = ChatSessions(tmp_path / "gateway.db")
    session = str(sessions.create("user-1", idempotency_key="create")['id'])
    state = {"available": False}
    def scan(_: bytes) -> bool:
        if not state["available"]:
            raise TimeoutError()
        return True
    store = ChatAttachments(tmp_path / "gateway.db", scanner=scan, scanning_enabled=True)
    item = store.reserve("user-1", session, filename="log.txt", content_type="text/plain", declared_size=3, idempotency_key="reserve")
    failed = store.upload("user-1", session, str(item["id"]), b"ok\n", idempotency_key="upload")
    assert failed["status"] == "failed"
    state["available"] = True
    ready = store.retry("user-1", session, str(item["id"]), idempotency_key="retry")
    assert ready["status"] == "ready"
    assert store.retry("user-1", session, str(item["id"]), idempotency_key="retry") == ready



def test_legacy_attachment_entry_is_closed_and_native_search_stays_private(tmp_path):
    database = GatewayDatabase(tmp_path / "gateway.db")
    sessions = ChatSessions(database)
    native = sessions.create("user-1", idempotency_key="native")["id"]
    old = seed_legacy_session(
        database, chats=sessions, owner_id="user-1", idempotency_key="old"
    )["id"]
    store = ChatAttachments(database, scanner=lambda _: True)
    item = store.reserve(
        "user-1",
        native,
        filename="incident.log",
        content_type="text/plain",
        declared_size=4,
        idempotency_key="reserve",
    )
    store.upload("user-1", native, item["id"], b"boom", idempotency_key="upload")
    assert store.matching_session_ids("user-1", "boom") == {native}
    assert store.matching_session_ids("other", "boom") == set()
    assert [
        s["id"]
        for s in sessions.list(
            "user-1",
            query="boom",
            attachment_session_ids=store.matching_session_ids("user-1", "boom"),
        )
    ] == [native]
    for operation in (
        lambda: store.list("user-1", old),
        lambda: store.reserve(
            "user-1",
            old,
            filename="old.txt",
            content_type="text/plain",
            declared_size=1,
            idempotency_key="old-reserve",
        ),
    ):
        with pytest.raises(ChatAttachmentError) as error:
            operation()
        assert error.value.code == "attachment_not_found"
    assert not hasattr(store, "message_views") and not hasattr(
        store, "message_views_in"
    )


@pytest.mark.parametrize("config,expected", [
    ({}, False),
    ({"AIOPS_CHAT_SCANNER_ENABLED": "false", "AIOPS_CHAT_SCANNER_PORT": "invalid"}, False),
    ({"AIOPS_CHAT_SCANNER_ENABLED": "invalid"}, None),
    ({"AIOPS_CHAT_SCANNER_ENABLED": "true"}, None),
    ({"AIOPS_CHAT_SCANNER_ENABLED": "true", "AIOPS_CHAT_SCANNER_HOST": "scanner", "AIOPS_CHAT_SCANNER_PORT": "0"}, None),
    ({"AIOPS_CHAT_SCANNER_ENABLED": "true", "AIOPS_CHAT_SCANNER_HOST": "scanner", "AIOPS_CHAT_SCANNER_TIMEOUT": "nan"}, None),
    ({"AIOPS_CHAT_SCANNER_ENABLED": "true", "AIOPS_CHAT_SCANNER_HOST": "scanner"}, True),
])
def test_deployment_configuration_is_injected_and_errors_stay_attachment_local(tmp_path, monkeypatch, config, expected):
    scans = []
    monkeypatch.setattr("apps.aiops_k8s_gateway.chat_attachments.scan_with_clamav",
                        lambda raw, **endpoint: scans.append((raw, endpoint)) or True)
    enabled, scanner = attachment_scanning(config)
    assert enabled is expected
    chats = ChatSessions(tmp_path / "gateway.db")
    chat = chats.create("user-1", idempotency_key="create")["id"]
    files = ChatAttachments(tmp_path / "gateway.db", scanning_enabled=enabled, scanner=scanner)
    item = _reserve(files, chat, key="reserve", filename="request.txt", size=3)
    uploaded = files.upload("user-1", chat, item["id"], b"ok\n", idempotency_key="upload")
    assert uploaded["status"] == ("failed" if expected is None else "ready")
    assert uploaded["rejection_code"] == ("scanner_error" if expected is None else None)
    assert chats.get("user-1", chat)["id"] == chat
    assert scans == ([(b"ok\n", {"host": "scanner", "port": 3310, "timeout": 5})] if expected else [])


def test_enabling_blocks_ready_fast_returns_and_only_explicit_retry_scans(tmp_path):
    path = tmp_path / "gateway.db"
    chat = ChatSessions(path).create("user-1", idempotency_key="create")["id"]
    off = ChatAttachments(path, scanner=lambda _: pytest.fail("disabled must not scan"))
    item = _reserve(off, chat, key="reserve", filename="request.txt", size=3)
    ready = off.upload("user-1", chat, item["id"], b"ok\n", idempotency_key="upload")
    assert ready["status"] == "ready"
    scans = []
    on = ChatAttachments(path, scanning_enabled=True, scanner=lambda raw: scans.append(raw) or True)
    current = on.get("user-1", chat, item["id"])
    assert current["status"] == "failed" and current["rejection_code"] == "scan_required"
    assert on.list("user-1", chat) == [current]
    assert on.matching_session_ids("user-1", "request") == set()
    for key in ("upload", "same-bytes-new-key"):
        assert on.upload("user-1", chat, item["id"], b"ok\n", idempotency_key=key) == current
    with pytest.raises(ChatAttachmentError, match="尚未准备好"):
        on.download("user-1", chat, item["id"])
    with GatewayDatabase(path).connect() as conn:
        with pytest.raises(ChatAttachmentError) as blocked:
            on.native_inputs_in(conn, "user-1", chat, "input", [item["id"]])
        assert blocked.value.code == "attachment_not_ready"
    assert scans == []
    assert on.retry("user-1", chat, item["id"], idempotency_key="scan")["status"] == "ready"
    assert on.retry("user-1", chat, item["id"], idempotency_key="scan")["status"] == "ready"
    assert scans == [b"ok\n"]
    assert on.matching_session_ids("user-1", "request") == {chat}
    clean = ChatAttachments(path, scanning_enabled=True, scanner=lambda _: pytest.fail("clean must not rescan"))
    assert clean.download("user-1", chat, item["id"])[0] == b"ok\n"


@pytest.mark.parametrize("raw,expected", [(b"ok\n", "ready"), (b"password = hunter2\n", "rejected")])
def test_disabling_after_scanner_failure_retries_with_full_validation(tmp_path, raw, expected):
    path = tmp_path / "gateway.db"
    chat = ChatSessions(path).create("user-1", idempotency_key="create")["id"]
    on = ChatAttachments(path, scanning_enabled=True)
    item = _reserve(on, chat, key="reserve", filename="request.txt", size=len(raw))
    failed = on.upload("user-1", chat, item["id"], raw, idempotency_key="upload")
    assert failed["rejection_code"] == "scanner_unavailable"
    off = ChatAttachments(path, scanner=lambda _: pytest.fail("disabled must not scan"))
    assert off.get("user-1", chat, item["id"])["status"] == "failed"
    retried = off.retry("user-1", chat, item["id"], idempotency_key="retry")
    assert retried["status"] == expected
    if expected == "rejected":
        assert retried["rejection_code"] == "sensitive_content"
    else:
        assert ChatAttachments(path, scanning_enabled=True).get("user-1", chat, item["id"])["rejection_code"] == "scan_required"


def test_malware_rejection_cannot_be_laundered_by_disabling_or_upload_replay(tmp_path):
    path = tmp_path / "gateway.db"
    chat = ChatSessions(path).create("user-1", idempotency_key="create")["id"]
    scans = []
    on = ChatAttachments(path, scanning_enabled=True, scanner=lambda raw: (scans.append(raw), False)[1])
    item = _reserve(on, chat, key="reserve", filename="request.txt", size=4)
    refused = on.upload("user-1", chat, item["id"], b"evil", idempotency_key="upload")
    assert refused["rejection_code"] == "malware_detected"
    off = ChatAttachments(path)
    for raw, key in ((b"evil", "upload"), (b"evil", "same"), (b"safe", "different")):
        assert off.upload("user-1", chat, item["id"], raw, idempotency_key=key) == refused
    with pytest.raises(ChatAttachmentError) as blocked:
        off.retry("user-1", chat, item["id"], idempotency_key="retry")
    assert blocked.value.code == "attachment_not_retryable" and scans == [b"evil"]
    assert not (tmp_path / "chat-attachments" / "quarantine" / item["id"]).exists()


def test_truthy_scanner_response_does_not_masquerade_as_clean(tmp_path):
    path = tmp_path / "gateway.db"
    chat = ChatSessions(path).create("user-1", idempotency_key="create")["id"]
    files = ChatAttachments(path, scanning_enabled=True, scanner=lambda _: "OK")
    item = _reserve(files, chat, key="reserve", filename="request.txt", size=3)
    failed = files.upload("user-1", chat, item["id"], b"ok\n", idempotency_key="upload")
    assert failed["status"] == "failed" and failed["rejection_code"] == "scanner_error"
