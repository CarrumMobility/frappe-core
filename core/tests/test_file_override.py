from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from core.override.file import split_attachment_urls

PREFIX = "https://bucket.example.com"
A = f"{PREFIX}/site/files/WhatsApp Image 2026-10-16 at 2.18.03 PM_deb0cbd18275.jpeg"
B = f"{PREFIX}/site/files/WhatsApp Image 2026-10-16 at 2.18.03 PM (1)_27248f0b5fb0.jpeg"
COMMA_NAME = f"{PREFIX}/site/files/Aadhaar, front.pdf"


class TestSplitAttachmentUrls(FrappeTestCase):
	def test_single(self):
		self.assertEqual(split_attachment_urls(A), [A])

	def test_comma_separated(self):
		self.assertEqual(split_attachment_urls(f"{A},{B}"), [A, B])

	def test_newline_separated(self):
		self.assertEqual(split_attachment_urls(f"{A}\n{B}\r\n"), [A, B])

	def test_comma_in_file_name_stays_whole(self):
		self.assertEqual(split_attachment_urls(f"{COMMA_NAME},{A}"), [COMMA_NAME, A])

	def test_empty(self):
		self.assertEqual(split_attachment_urls(None), [])
		self.assertEqual(split_attachment_urls(""), [])


class TestFileOverrideMultiUrl(FrappeTestCase):
	def _file(self, file_url):
		return frappe.get_doc({"doctype": "File", "file_url": file_url})

	def _patched(self, existing: set[str]):
		def head(doc):
			return doc.file_url in existing

		def uses_s3(doc):
			return (doc.file_url or "").startswith(PREFIX)

		return (
			patch("core.override.file.s3_enabled", return_value=True),
			patch("core.override.file.file_uses_s3", side_effect=uses_s3),
			patch("core.override.file.s3_head_exists", side_effect=head),
		)

	def _validate(self, file_url, existing):
		p1, p2, p3 = self._patched(existing)
		with p1, p2, p3 as head:
			self._file(file_url).validate_file_on_disk()
			return head

	def test_multi_url_passes_when_every_part_exists(self):
		head = self._validate(f"{A},{B}", {A, B})
		self.assertEqual(sorted(c.args[0].file_url for c in head.call_args_list), sorted([A, B]))

	def test_multi_url_fails_when_a_part_is_missing(self):
		with self.assertRaises(OSError):
			self._validate(f"{A},{B}", {A})

	def test_single_url_unchanged(self):
		self._validate(A, {A})
		with self.assertRaises(OSError):
			self._validate(A, set())

	def test_comma_in_file_name_is_one_object(self):
		head = self._validate(COMMA_NAME, {COMMA_NAME})
		self.assertEqual(head.call_count, 1)

	def test_parts_outside_s3_are_not_checked(self):
		other = "https://other-host.example.com/x.jpg"
		head = self._validate(f"{A},{other}", {A})
		self.assertEqual([c.args[0].file_url for c in head.call_args_list], [A])

	def test_exists_on_disk_multi_url(self):
		p1, p2, p3 = self._patched({A, B})
		with p1, p2, p3:
			self.assertTrue(self._file(f"{A},{B}").exists_on_disk())
			self.assertFalse(self._file(f"{A},{B},{PREFIX}/site/files/gone.jpg").exists_on_disk())
