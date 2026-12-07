from __future__ import annotations

import re
from typing import TYPE_CHECKING

import frappe
from frappe import _
from frappe.core.doctype.file.file import File as FrappeFile
from frappe.utils import cint
from core.s3_file_storage import (
	file_uses_s3,
	s3_enabled,
	s3_get_bytes,
	s3_head_exists,
	s3_object_key,
)
if TYPE_CHECKING:
	pass

# Multi-file Attach fields (CRM Lead KYC documents) store several URLs comma separated
# (older rows: newline separated). A comma only splits when the next entry starts like a
# file URL, so a URL whose file name contains a comma stays whole. Keep in step with
# crm/frontend/src/utils/attachmentUrls.js.
_ATTACHMENT_SPLIT_RE = re.compile(r"\r?\n|,(?=\s*(?:https?://|/))")


def split_attachment_urls(value: str | None) -> list[str]:
	return [p.strip() for p in _ATTACHMENT_SPLIT_RE.split(value or "") if p.strip()]


class File(FrappeFile):
	def _attachment_parts(self) -> list[frappe._dict]:
		"""One stand-in per URL in file_url, for the S3 helpers (they only read file_url)."""
		return [frappe._dict(file_url=u) for u in split_attachment_urls(self.file_url)]

	def _is_multi_url(self) -> bool:
		return len(split_attachment_urls(self.file_url)) > 1

	def _all_s3_parts_exist(self) -> bool:
		# Parts outside our S3 layout (other hosts) are not checked, as Frappe does for remote URLs.
		return all(s3_head_exists(p) for p in self._attachment_parts() if file_uses_s3(p))

	def set_is_private(self):
		# Frappe derives privacy from a /private file_url; S3 prefix URLs never start with that,
		# so read it from the object key ({site}/private/files/... vs {site}/files/...).
		if file_uses_s3(self):
			self.is_private = cint("/private/files/" in (s3_object_key(self) or ""))
			return
		super().set_is_private()
	def validate_file_path(self):
		if s3_enabled() and file_uses_s3(self):
			return
		super().validate_file_path()

	def validate_file_on_disk(self):
		if s3_enabled() and file_uses_s3(self):
			if not s3_head_exists(self):
			# Frappe's attach_files_to_document makes one File for the whole field value,
			# so a multi-file value arrives here as several URLs: check each one.
			exists = self._all_s3_parts_exist() if self._is_multi_url() else s3_head_exists(self)
			if not exists:
				frappe.throw(_("File {0} does not exist").format(self.file_url), IOError)
			return
		super().validate_file_on_disk()

	def exists_on_disk(self):
		if s3_enabled() and file_uses_s3(self):
			if self._is_multi_url():
				return self._all_s3_parts_exist()
			return s3_head_exists(self)
		return super().exists_on_disk()

	def get_content(self) -> bytes:
		if self.is_folder:
			return super().get_content()
		if self.get("content"):
			return super().get_content()
		if s3_enabled() and file_uses_s3(self):
			if self.file_url:
				self.validate_file_url()
			raw = s3_get_bytes(self)
			self._content = raw
			try:
				self._content = self._content.decode()
			except UnicodeDecodeError:
				pass
			return self._content
		return super().get_content()