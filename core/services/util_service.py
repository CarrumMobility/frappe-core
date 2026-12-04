import re
from datetime import timedelta

import frappe
from frappe.core.doctype.user.user import update_password as original_update_password
from frappe.utils import get_datetime, getdate, now_datetime
from frappe.utils.data import flt, today

# from core.api.carrum_accounts import fetch_carrum_user_data_using_frappe_username
from core.constants.enums import EnumValues
from core.services import logged_requests as requests

log = frappe.logger(__name__)

def _sync_crm_lead_snapshot_to_event(event_doc, lead_id: str) -> None:
	"""Copy ``crm_lead_name`` and ``preferred_scheme_1`` from CRM Lead onto Event after insert."""
	lead_id = (lead_id or "").strip()
	if not lead_id or not frappe.db.exists("CRM Lead", lead_id):
		return
	row = frappe.db.get_value(
		"CRM Lead",
		lead_id,
		["lead_name", "preferred_scheme_1"],
		as_dict=True,
	)
	if not row:
		return
	ln = (row.get("lead_name") or "").strip()
	ps = (row.get("preferred_scheme_1") or "").strip()
	if ln:
		event_doc.db_set("crm_lead_name", ln, update_modified=False)
	if ps:
		event_doc.db_set("preferred_scheme_1", ps, update_modified=False)


def _set_event_owner_if_given(event_doc, owner: str | None) -> None:
	owner = (owner or "").strip()
	if not owner:
		return
	event_doc.db_set("owner", owner, update_modified=False)


def _finalize_dispose_event(event_doc, lead_id: str, owner: str | None = None) -> None:
	_set_event_owner_if_given(event_doc, owner)
	_sync_crm_lead_snapshot_to_event(event_doc, lead_id)


class UtilService:
    def __init__(self):
        pass

    def crm_lead_event_subject(self,lead_id: str, suffix: str) -> str:
        """Event subject: ``(LEAD_ID) Lead Name: (Suffix)`` — name omitted if missing."""
        lead_name = (frappe.db.get_value("CRM Lead", lead_id, "lead_name") or "").strip()
        if lead_name:
            return f"({lead_id}) {lead_name}: ({suffix})"
        return f"({lead_id}): ({suffix})"

    def create_event_for_callback(
        self,
        lead_id,
        call_session_id: str,
        callback_datetime,
        callback_comments: str,
        remind_before_minutes: int,
        expected_call_duration_minutes: int,
        disposition_status: str | None = None,
        sub_disposition_status: str | None = None,
        disposition_remarks: str | None = None,
        owner: str | None = None,
    ):
        call_at = get_datetime(callback_datetime)
        if not call_at:
            frappe.throw(
                frappe._("Invalid callback date and time"),
                title=frappe._("Callback"),
            )

        remind_m = int(remind_before_minutes or 0)
        duration_m = int(expected_call_duration_minutes or 5)
        if duration_m < 1:
            duration_m = 5

        starts_on = call_at - timedelta(minutes=remind_m)
        ends_on = call_at + timedelta(minutes=duration_m)

        event_doc = frappe.new_doc("Event")

        event_doc.set("subject", self.crm_lead_event_subject(lead_id, "Callback scheduled"))
        event_doc.set("event_category", EnumValues.EventCallbackCategory.CALLBACK)
        event_doc.set("event_type", "Private")
        event_doc.set("status", "Open")
        event_doc.set("starts_on", starts_on)
        event_doc.set("call_at", call_at)
        event_doc.set("ends_on", ends_on)
        event_doc.set("reference_doctype", EnumValues.ReferenceDocType.CRM_LEAD)
        event_doc.set("reference_docname", lead_id)
        event_doc.set("reference_call_session", call_session_id)
        event_doc.set("description", callback_comments)
        event_doc.set("callback_status", EnumValues.EventCallbackStatus.SCHEDULED)

        dr = (
            str(disposition_remarks).strip()
            if disposition_remarks is not None and str(disposition_remarks).strip()
            else ""
        )
        cc = (
            str(callback_comments).strip()
            if callback_comments is not None and str(callback_comments).strip()
            else ""
        )
        ev_rmk = dr or cc
        if ev_rmk:
            event_doc.set("disposition_remarks", ev_rmk)

        ds = (disposition_status or "").strip() if disposition_status is not None else ""
        sub = (
            (sub_disposition_status or "").strip()
            if sub_disposition_status is not None
            else ""
        )
        if ds:
            event_doc.set("disposition_status", ds)
        if sub:
            event_doc.set("sub_disposition_status", sub)

        event_doc.save(ignore_permissions=True)
        _finalize_dispose_event(event_doc, lead_id, owner)

        return event_doc.name


    def create_event_for_visit_date(
        self,
        lead_id,
        scheduled_visit_date,
        disposition_remarks=None,
        call_session_id: str | None= None,
        disposition_status: str | None = None,
        sub_disposition_status: str | None = None,
        owner: str | None = None,
    ):
        """Keep an Event (category Visit Date) in sync with scheduled visit on Call Session."""

        svd = (
            str(scheduled_visit_date).strip()
            if scheduled_visit_date is not None and str(scheduled_visit_date).strip()
            else ""
        )
        lead_id = (lead_id or "").strip()
        if not svd or not lead_id:
            return None

        # Scheduling a visit supersedes open Callback events still marked Scheduled.
        # if frappe.db.has_column("Event", "callback_status"):
        ev_names = frappe.get_all(
            EnumValues.ReferenceDocType.EVENT,
            filters={
                "reference_doctype": EnumValues.ReferenceDocType.CRM_LEAD,
                "reference_docname": lead_id,
                "event_category": EnumValues.EventCallbackCategory.VISIT_DATE,
                "callback_status": EnumValues.EventCallbackStatus.SCHEDULED
            },
            pluck="name",
        )
        for ev_name in ev_names:
            event_doc = frappe.get_doc(EnumValues.ReferenceDocType.EVENT, ev_name)
            event_doc.set("callback_status", EnumValues.EventCallbackStatus.OVERRIDE)
            event_doc.save(ignore_permissions=True)

        visit_dt = get_datetime(svd)
        if not visit_dt:
            frappe.throw(
                frappe._("Invalid scheduled visit date or time"),
                title=frappe._("Visit"),
            )
        # ``YYYY-MM-DD`` only: keep legacy all-day visit window on the calendar.
        t = svd.strip()
        is_date_only = (
            len(t) == 10
            and t[4:5] == "-"
            and t[7:8] == "-"
            and " " not in t
            and "t" not in t.lower()
        )
        if is_date_only:
            visit_d = getdate(svd)
            starts_on = get_datetime(f"{visit_d} 00:00:00")
            ends_on = starts_on + timedelta(days=1) - timedelta(seconds=1)
            call_at = starts_on
        else:
            call_at = visit_dt
            starts_on = visit_dt
            ends_on = visit_dt + timedelta(hours=1)
        remarks = (
            str(disposition_remarks).strip()
            if disposition_remarks is not None and str(disposition_remarks).strip()
            else None
        )
        event_doc = frappe.new_doc(EnumValues.ReferenceDocType.EVENT)
        event_doc.set("subject", self.crm_lead_event_subject(lead_id, "Visit Scheduled"))
        event_doc.set("event_category", EnumValues.EventCallbackCategory.VISIT_DATE)
        event_doc.set("event_type", "Private")
        event_doc.set("status", "Open")
        event_doc.set("starts_on", starts_on)
        event_doc.set("call_at", call_at)
        event_doc.set("ends_on", ends_on)
        event_doc.set("reference_doctype", EnumValues.ReferenceDocType.CRM_LEAD)
        event_doc.set("reference_docname", lead_id)
        event_doc.set("callback_status", EnumValues.EventCallbackStatus.SCHEDULED)

        ds = (disposition_status or "").strip() if disposition_status is not None else ""
        sub = (
            (sub_disposition_status or "").strip()
            if sub_disposition_status is not None
            else ""
        )
        if ds:
            event_doc.set("disposition_status", ds)
        if sub:
            event_doc.set("sub_disposition_status", sub)

        if call_session_id is not None:
            event_doc.set("reference_call_session", call_session_id)
        if remarks:
            event_doc.set("description", remarks)
            event_doc.set("disposition_remarks", remarks)
        event_doc.save(ignore_permissions=True)
        _finalize_dispose_event(event_doc, lead_id, owner)
        print("event_doc: ", event_doc.get("call_at"))
        return event_doc

    def mark_visit_date_events_as_completed(self, lead_id: str):
        """Mark open Visit Date events completed when the lead completes a walk-in."""
        lead_id = (lead_id or "").strip()
        if not lead_id:
            return 0

        event_names = frappe.get_all(
            EnumValues.ReferenceDocType.EVENT,
            filters={
                "reference_doctype": EnumValues.ReferenceDocType.CRM_LEAD,
                "reference_docname": lead_id,
                "event_category": EnumValues.EventCallbackCategory.VISIT_DATE,
                "callback_status": (
                    "in",
                    [
                        EnumValues.EventCallbackStatus.SCHEDULED,
                        EnumValues.EventCallbackStatus.TRIGGERED,
                    ],
                ),
            },
            pluck="name",
        )

        for event_name in event_names or []:
            event_doc = frappe.get_doc(EnumValues.ReferenceDocType.EVENT, event_name)
            event_doc.set("callback_status", EnumValues.EventCallbackStatus.COMPLETED)
            event_doc.save(ignore_permissions=True)

        return len(event_names or [])

    def create_event_for_walkin_completed(
        self,
        lead_id: str,
        *,
        disposition_status: str | None = None,
        sub_disposition_status: str | None = None,
        disposition_remarks: str | None = None,
    ) -> str | None:
        """Record a completed walk-in Visit Date event when no scheduled visit event exists."""
        lead_id = (lead_id or "").strip()
        if not lead_id:
            return None

        now_dt = get_datetime(now_datetime())
        event_doc = frappe.new_doc(EnumValues.ReferenceDocType.EVENT)
        event_doc.set("subject", self.crm_lead_event_subject(lead_id, "Walk-in"))
        event_doc.set("event_category", EnumValues.EventCallbackCategory.VISIT_DATE)
        event_doc.set("event_type", "Private")
        event_doc.set("status", "Completed")
        event_doc.set("starts_on", now_dt)
        event_doc.set("call_at", now_dt)
        event_doc.set("ends_on", now_dt)
        event_doc.set("reference_doctype", EnumValues.ReferenceDocType.CRM_LEAD)
        event_doc.set("reference_docname", lead_id)
        event_doc.set("callback_status", EnumValues.EventCallbackStatus.COMPLETED)

        ds = (disposition_status or "").strip() if disposition_status is not None else ""
        sub = (
            (sub_disposition_status or "").strip()
            if sub_disposition_status is not None
            else ""
        )
        if ds:
            event_doc.set("disposition_status", ds)
        if sub:
            event_doc.set("sub_disposition_status", sub)

        remarks = (
            str(disposition_remarks).strip()
            if disposition_remarks is not None and str(disposition_remarks).strip()
            else ""
        )
        if remarks:
            event_doc.set("description", remarks)
            event_doc.set("disposition_remarks", remarks)

        event_doc.save(ignore_permissions=True)
        _sync_crm_lead_snapshot_to_event(event_doc, lead_id)
        return event_doc.name

    def block_desk_access(self):
        if frappe.session.user == "Administrator":
            return

        if frappe.session.user == "Guest":
            return

        # Only Administrator gets the Frappe desk, whatever the user's roles, desk_access or user type.
        if "Administrator" in frappe.get_roles():
            return

        path = (frappe.request.path or "").strip("/ ")

        # Skip requests that can never be the desk. Some requests can only return data or a file, never the desk page:
        if path.startswith(("api/", "assets/", "files/", "private/files/")):
            return

        # Old desk routes (/app, /apps) only redirect to /desk in Frappe 16.
        if path.startswith("app"):
            frappe.throw(frappe._("Desk access is disabled"), title=frappe._("Permission Error"))

        # Frappe 16 can render the desk on more URLs than /desk: "/" (and /index) is the desk home page
        # for System Users. Resolve the page Frappe is about to render and block it if it is the desk.
        from frappe.website.path_resolver import resolve_path

        endpoint = "desk" if path == "desk" or path.startswith("desk/") else resolve_path(path)
        if endpoint == "desk" or str(endpoint).startswith("desk/"):
            frappe.throw(frappe._("Desk access is disabled"), title=frappe._("Permission Error"))

    def block_password_change(*args, **kwargs):
        user_doc= frappe.get_doc('User', frappe.session.user)
        userRoleDetails = user_doc.roles

        for roleDetail in userRoleDetails:
            roleName = roleDetail.role
            if roleName == EnumValues.Roles.SYSTEM_USER:
                return original_update_password(*args, **kwargs)

        frappe.throw(frappe._("Password change is disabled"), title=frappe._("Permission Error"))

    # Closed primary buckets — once a lead is here it can only move between these.
    CLOSED_PRIMARY_STATUSES = frozenset({"Drop", "Converted"})

    def is_status_change_locked_for_tc_oa(
        self, primary_status: str, new_primary_status: str
    ) -> bool:
        """Return True when the primary-status transition must be **blocked**.

        Rule: a lead in a closed bucket (``Drop`` / ``Converted``) can only move
        between closed buckets. Any other transition is allowed.

        - Open → anything: allowed (returns ``False``).
        - Closed → closed (or unchanged): allowed (returns ``False``).
        - Closed → open (e.g. ``Drop`` → ``Interested``): blocked (returns ``True``).
        """
        cur = (primary_status or "").strip()
        new = (new_primary_status or "").strip()
        if not new or new == cur:
            return False
        if cur in self.CLOSED_PRIMARY_STATUSES and new not in self.CLOSED_PRIMARY_STATUSES:
            return True
        return False

    def un_assign_secondary_lead_from_lead(self, lead_id: str):
        """Clear ``primary_lead`` for all CRM Leads pointing at ``lead_id``."""
        if not lead_id:
            return {"cleared": 0}
        secondary_drivers = frappe.get_all(
            EnumValues.ReferenceDocType.CRM_LEAD,
            filters={"primary_lead": lead_id},
            pluck="name",
        )
        log.info("secondary driver founds: %s", secondary_drivers)
        for secondary_driver_name in secondary_drivers:
            secondary_driver = frappe.get_doc(EnumValues.ReferenceDocType.CRM_LEAD, secondary_driver_name)
            secondary_driver.primary_lead = None
            secondary_driver.save(ignore_permissions=True)

        return {"cleared": len(secondary_drivers), "names": secondary_drivers}

    def raise_driver_return_request(
        self,
        identification_type: str,
        request_reason: str | None = None,
        old_carrum_account_id: str | None = None,
        new_account_id: str | None = None,
        identification_key: str | None = None,
        identification_value: str | None = None,
        request_by: str | None = None
    ):
        """POST to Carrum re-onboarding API (driver return / reactivation / duplicate identity).

        ``field_update`` matches ``POST .../management/reonboarding`` with ``identification_key``
        plus the same key as field value (e.g. ``driving_licence_number``), and ``new_account_id``.
        CRM Lead fieldnames map to API: ``driving_license_number`` → ``driving_licence_number``,
        ``aadhar_no`` → ``aadhar_number``, ``pancard_number`` → ``pancard_number``.
        """
        body: dict = {}
        crm_to_api = {
                "driving_license_number": "driving_licence_number",
                "aadhar_no": "aadhar_number",
                "pancard_number": "pancard_number",
                "driving_licence_number": "driving_licence_number",
                "aadhar_number": "aadhar_number",
                "mobile_no": "phone"
        }
        if identification_type == "reactivation":
            if not old_carrum_account_id:
                frappe.throw(frappe._("oldCarrumAccountId is required"))
            body = {
                "old_account_id": old_carrum_account_id,
                "identification_key": identification_type,
                "request_reason": request_reason or "",
            }
        elif identification_type == "field_update":
            if not new_account_id:
                frappe.throw(frappe._("new_account_id is required"))
            if not identification_value:
                frappe.throw(frappe._("identification_value is required"))
            ik = (identification_key or "").strip()

            api_key = crm_to_api.get(ik)
            if not api_key:
                frappe.throw(
                    frappe._("Unsupported identification_key for re-onboarding: {0}").format(
                        ik or "(empty)"
                    )
                )
            body = {
                "identification_key": api_key,
                "new_account_id": new_account_id,
                api_key: identification_value,
            }
            if request_reason:
                body["request_reason"] = request_reason
        elif identification_type == "new_lead_creation": 
            if not request_reason:
                frappe.throw(frappe._("request_reason is required"))
            body = {
                "identification_key": "phone",
                "request_reason": request_reason,
                "phone": identification_value,
            }
        else:
            frappe.throw(
                frappe._("Invalid identification type: {0}").format(identification_type)
            )

        if not request_by:
            frappe.throw(frappe._("Carrum user id not found for current user"))
        body["request_by"] = request_by

        base = str(frappe.conf.get("old_carrum_base_url") or "").rstrip("/")
        if not base:
            frappe.throw(
                frappe._("Old Carrum base URL is not configured (old_carrum_base_url)")
            )

        url = f"{base}/api/v1/management/reonboarding"
        token = (frappe.conf.get("old_carrum_token") or "").strip()
        if not token:
            frappe.throw(frappe._("Old Carrum token is not configured (old_carrum_token)"))
        auth = token if token.lower().startswith("carrum ") else f"carrum {token}"
        headers = {"Authorization": auth, "Content-Type": "application/json", "Accept": "*/*"}
        response = requests.post(url, headers=headers, json=body, timeout=60)

        try:
            response_data = response.json()
        except ValueError:
            response_data = None

        if not response.ok:
            msg = response.text or str(response.status_code)
            if isinstance(response_data, dict) and response_data.get("message"):
                msg = response_data.get("message")
            frappe.throw(frappe._("Failed to raise driver return request: {0}").format(msg))

        if not response_data:
            frappe.throw(frappe._("Invalid response from driver service"))

        if response_data.get("status") == "success":
            return True

        err = (
            response_data.get("message")
            or response_data.get("error")
            or frappe._("Request was not successful")
        )
        frappe.throw(frappe._("Failed to raise driver return request: {0}").format(err))

    def update_lead_status_to_converted_stages(
        self, lead_id: str, usage: str, wallet_data=None
    ):
        """Move lead forward through payment received -> PSD -> FSD using wallet balances."""
        lead = frappe.get_doc(
            EnumValues.ReferenceDocType.CRM_LEAD,
            lead_id
        )
        current_lead_status = lead.status
        current_lead_primary_status = lead.primary_status

        current_status_row = frappe.get_doc(
            EnumValues.ReferenceDocType.CRM_LEAD_STATUS,
            current_lead_status
        )
        driver_row = frappe.db.get_value(
            EnumValues.ReferenceDocType.CRM_LEAD_STATUS,
            {"is_apply_on_driver_creation": 1},
            ["name", "custom_primary_status", "lead_status"],
            as_dict=True,
        )
        psd_row = frappe.db.get_value(
            EnumValues.ReferenceDocType.CRM_LEAD_STATUS,
            {"is_apply_on_psd_conversion": 1},
            ["name", "custom_primary_status", "lead_status"],
            as_dict=True,
        )
        fsd_row = frappe.db.get_value(
            EnumValues.ReferenceDocType.CRM_LEAD_STATUS,
            {"is_apply_on_fsd_conversion": 1},
            ["name", "custom_primary_status", "lead_status"],
            as_dict=True,
        )

        if wallet_data:
            walletData = wallet_data
        else:
            from core.api.carrum_drivers import _fetch_portal_driver_detail_http

            ok, payload, _ = _fetch_portal_driver_detail_http(lead.name)
            if not ok or not payload:
                frappe.throw(frappe._("Failed to fetch portal driver detail"))
            walletData = (payload.get("results") or {}).get("walletData") or {}

        remainingHubFee = flt((walletData.get("hubFee") or {}).get("remaining"))
        remainingSecurityDeposit = flt(
            (walletData.get("securityDeposit") or {}).get("remaining")
        )
        maxSecurityDeposit = flt(
            (walletData.get("securityDeposit") or {}).get("max")
        )

        def payment_status_logics():
            newStatusToAssign = None
            if remainingHubFee >= 0:
                newStatusToAssign = "Payment Received"

            if remainingHubFee <= 0:
                newStatusToAssign = "PSD"

            if remainingSecurityDeposit <= 0 and maxSecurityDeposit != 0:
                print("fsd")
                newStatusToAssign = "FSD"
            return newStatusToAssign

        newStatusToAssign = None
        if usage == "payment_received":
            if (current_lead_primary_status != "Drop") or (
                current_status_row.get("is_apply_on_vehicle_assignment") != 1
            ):
                newStatusToAssign = payment_status_logics()

        elif usage == "remove_onboarding_drop":
            if current_lead_primary_status == "Drop":
                newStatusToAssign = payment_status_logics()
        elif usage == "to_onboard_status":
            newStatusToAssign = payment_status_logics()

        if not newStatusToAssign:
            return

        status_row = None
        if newStatusToAssign == "PSD":
            status_row = psd_row
        elif newStatusToAssign == "Payment Received":
            status_row = driver_row
        elif newStatusToAssign == "FSD":
            status_row = fsd_row

        if not status_row:
            return

        lead.status = status_row.name
        lead.primary_status = status_row.custom_primary_status
        lead.secondary_status = status_row.lead_status
        lead.save(ignore_permissions=True)


    def get_api_debug_info(self,response):
        return {
            "url": response.url,
            "status_code": response.status_code,
            "text": response.text
        }

    def validate_to_update_lead_status_to_payment_stages(self, lead_status: str ):
        lead_status_doc = frappe.get_doc("CRM Lead Status", lead_status)

        if lead_status_doc.is_apply_on_vehicle_assignment == 1:
            return False
        if lead_status_doc.is_permanent_drop == 1:
            return False
        if lead_status_doc.is_temp_drop == 1:
            return False
        if lead_status_doc.is_recovery_initiated == 1:
            return False
        if lead_status_doc.is_recovery_done == 1:
            return False
        if lead_status_doc.is_maintenance_drop == 1:
            return False
        if lead_status_doc.is_driver_returned == 1:
            return False
        if lead_status_doc.is_onboarding_drop == 1:
            return False
        if lead_status_doc.is_inactive == 1:
            return False
        if lead_status_doc.is_apply_on_merged_lead == 1:
            return False

        return True

def publish_docs() -> dict:
    import os

    docs_folder = os.path.join(frappe.get_app_source_path("core"), "docs")
    if not os.path.isdir(docs_folder):
        frappe.throw(f"Docs folder not found: {docs_folder}")

    mermaid_js = """
(function () {
    const nodes = document.querySelectorAll(".mermaid");
    if (!nodes.length) return;
    const script = document.createElement("script");
    script.src = "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js";
    script.onload = function () {
        mermaid.initialize({ startOnLoad: false, theme: "neutral", securityLevel: "loose" });
        mermaid.run({ nodes });
    };
    document.head.appendChild(script);
})();
""".strip()

    created = updated = 0
    published = []
    _set_test_mode(True)
    try:
        for root, _, files in os.walk(docs_folder):
            for file in files:
                if not file.endswith(".md"):
                    continue

                file_path = os.path.join(root, file)
                relative_path = os.path.relpath(file_path, docs_folder)
                route_path = relative_path[:-3].replace(os.sep, "/")
                route = f"docs/{route_path}"
                with open(file_path, encoding="utf-8") as f:
                    content = f.read()

                content = re.sub(
                    r"```mermaid\s*\n(.*?)```",
                    lambda match: f'<div class="mermaid">\n{match.group(1).strip()}\n</div>',
                    content,
                    flags=re.DOTALL,
                )

                title = next(
                    (line[2:].strip() for line in content.splitlines() if line.startswith("# ")),
                    os.path.basename(file)[:-3].replace("_", " ").replace("-", " ").title(),
                )
                existing = frappe.db.exists("Web Page", {"route": route})
                doc = frappe.get_doc("Web Page", existing) if existing else frappe.new_doc("Web Page")
                doc.update(
                    {
                        "title": title,
                        "route": route,
                        "content_type": "Page Builder",
                        "main_section_md": "",
                        "published": 1,
                        "show_title": 0,
                        "javascript": mermaid_js,
                    }
                )
                doc.set(
                    "page_blocks",
                    [
                        {
                            "web_template": "Markdown",
                            "web_template_values": frappe.as_json(
                                {"content": content, "align": "Left"}
                            ),
                            "add_container": 1,
                            "add_top_padding": 1,
                            "add_bottom_padding": 1,
                        }
                    ],
                )
                doc.save(ignore_permissions=True)

                if existing:
                    updated += 1
                    action = "updated"
                else:
                    created += 1
                    action = "created"

                published.append({"action": action, "route": route, "file": relative_path})

        frappe.db.commit()
    finally:
        _set_test_mode(False)

    return {"created": created, "updated": updated, "published": published}


util_service = UtilService()
blockDeskAccess = util_service.block_desk_access

@frappe.whitelist()
def blockPasswordChange(*args, **kwargs):
    util_service = UtilService()
    return util_service.block_password_change(*args, **kwargs)

def _set_test_mode(enabled):
    """Turn Frappe's test mode on or off on both v15 and v16.

    v16 reads ``frappe.in_test`` (set through ``toggle_test_mode``) and deprecates
    ``frappe.flags.in_test``. v15 has no ``toggle_test_mode`` and only reads the flag.
    """
    try:
        from frappe.tests.utils import toggle_test_mode
    except ImportError:  # Frappe v15
        frappe.flags.in_test = enabled
    else:
        toggle_test_mode(enabled)
