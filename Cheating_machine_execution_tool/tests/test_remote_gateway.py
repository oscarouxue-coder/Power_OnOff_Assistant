"""Project-peer request validation, durable inbox and host resource protections."""
from dataclasses import asdict
from pathlib import Path
import tempfile
import unittest
import uuid

from src.models.remote_gateway import RemotePrincipal, validate_request
from src.services.remote_instance_service import RemoteInstanceInbox
from src.services.host_resource_fence import HostResourceFence
from src.services.resource_lease_service import ResourceLeaseService
from src.models.capabilities import CapabilityError
from src.core.project_peer_transport import require_protected_endpoint


PRINCIPAL = RemotePrincipal("feishu", "synthetic-app", "synthetic-corp", "group", "synthetic-chat", "synthetic-user")
SCOPES = [dict(platform=PRINCIPAL.platform, robot=PRINCIPAL.robot, corp=PRINCIPAL.corp,
               chat_type=PRINCIPAL.chat_type, chat=PRINCIPAL.chat, members=[PRINCIPAL.member])]


def peer_request(instance, run, now, message_id, text):
    return dict(version=1, request_id=str(uuid.uuid4()), instance_id=instance, run_id=run,
                created=now, expires=now + 60, message_id=message_id, text=text, principal=asdict(PRINCIPAL))


class PeerInboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = 1000.
        self.instance = str(uuid.uuid4())
        self.run = str(uuid.uuid4())

    def request(self):
        return peer_request(self.instance, self.run, self.now, "msg-1", "fake query")

    def test_inbox_dedup_changed_request_expiry_and_restart(self):
        request = self.request()
        inbox = RemoteInstanceInbox(self.root / "inbox", self.instance, self.run, clock=lambda: self.now)
        try:
            self.assertTrue(inbox.admit(request)[1])
            self.assertFalse(inbox.admit(request)[1])
            with self.assertRaises(ValueError):
                inbox.admit(dict(request, text="changed"))
            inbox.next()
            inbox.associate(request["request_id"], "synthetic-session", 7)
        finally:
            inbox.close()
        inbox = RemoteInstanceInbox(self.root / "inbox", self.instance, self.run, clock=lambda: self.now)
        try:
            self.assertEqual("interrupted", inbox.admit(request)[0]["state"])
            self.assertEqual("synthetic-session", inbox.admit(request)[0]["session_id"])
            self.assertEqual(7, inbox.admit(request)[0]["cursor"])
            self.assertIsNone(inbox.next())
            with self.assertRaises(ValueError):
                inbox.admit(dict(request, request_id=str(uuid.uuid4()), expires=self.now - 1))
        finally:
            inbox.close()

    def test_reject_forged_authority_or_wrong_start(self):
        request = self.request()
        for value in (dict(request, approved=True), dict(request, run_id=str(uuid.uuid4()))):
            with self.assertRaises(ValueError):
                validate_request(value, self.instance, self.run, self.now)

    def test_unprotected_public_or_unspecified_bind_rejected(self):
        for host in ("0.0.0.0", "8.8.8.8", "example.com"):
            with self.assertRaises(ValueError):
                require_protected_endpoint(host, False, True)


class FenceTests(unittest.TestCase):
    def test_unknown_quarantine_survives_new_service_and_requires_original_resolution(self):
        with tempfile.TemporaryDirectory() as directory:
            fence = HostResourceFence(directory)
            first = ResourceLeaseService(fence=fence)
            key = "serial:synthetic-" + uuid.uuid4().hex
            first.acquire("original-job", [key])
            first.release("original-job", uncertain=True)
            second = ResourceLeaseService(fence=fence)
            with self.assertRaises(CapabilityError) as caught:
                second.acquire("new-job", [key])
            self.assertEqual("host_result_unknown", caught.exception.code)
            fence.resolve("different-job")
            with self.assertRaises(CapabilityError):
                second.acquire("new-job", [key])
            fence.resolve("original-job")
            second.acquire("new-job", [key])
            second.release("new-job")
            fence.close()
