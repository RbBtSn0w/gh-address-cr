import hashlib
import unittest

from gh_address_cr.core.publisher import _matching_reply_url, _publisher_never_replied, _read_thread_for_reconciliation


class ReplyProofTests(unittest.TestCase):
    def test_absence_requires_a_checked_boolean_false(self):
        for checked, replied, absent in ((True, False, True), (True, True, False), (False, False, False),
                                         (True, None, False), (True, "no", False)):
            self.assertEqual(_publisher_never_replied({"viewer_reply_checked": checked, "viewer_replied": replied}), absent)

    def test_unavailable_threads_cannot_prove_absence(self):
        class Unavailable:
            def list_threads(self, repo, pr):
                raise RuntimeError("network failure")

        self.assertFalse(_publisher_never_replied(_read_thread_for_reconciliation(Unavailable(), "owner/repo", "1", "T")))

    def test_adoption_requires_current_marked_body_and_authenticated_reply_url(self):
        body = "<!-- current plan -->\nReply."
        digest = hashlib.sha256(body.encode()).hexdigest()
        thread = {"latest_body": body, "latest_author_login": "viewer", "latest_url": "url",
                  "viewer_reply_url": "url", "viewer_reply_checked": True, "viewer_replied": True}
        self.assertEqual(_matching_reply_url(thread, "viewer", digest), "url")
        for change in ({"latest_body": b"not text"}, {"latest_body": {"note": body}},
                       {"latest_body": "<!-- another plan -->\nReply."}, {"latest_body": "Reply."},
                       {"latest_body": "<!-- current plan -->\nEdited reply."},
                       {"latest_author_login": "other"}, {"viewer_reply_url": "older-url"},
                       {"viewer_reply_checked": False}, {"viewer_replied": False}):
            with self.subTest(change=change):
                self.assertIsNone(_matching_reply_url(thread | change, "viewer", digest))
        self.assertIsNone(_matching_reply_url(thread, "viewer", None))
