"""List Management API (mailing lists, contacts, segments, fields, merge tags).

Docs: https://www.zoho.com/campaigns/help/developers/list-management.html

Contact payloads (``contactinfo``) are keyed by the field *display name* as
Zoho shows it ("Contact Email", "First Name", "Company Name", ...). Use
:meth:`ListsAPI.contact_fields` to discover the names configured in the org.
"""

from __future__ import annotations

from typing import Any

from .http import ZohoHTTP
from .models import (
    ContactCount,
    ContactCountStatus,
    ContactField,
    CustomFieldResult,
    FieldType,
    ListAdvancedDetails,
    ListContact,
    ListContactStatus,
    ListFilterType,
    ListResult,
    MailingList,
    MergeTagResult,
    SegmentDetails,
    SignupForm,
    SimpleResult,
    SortOrder,
    parse_loose,
)

# Zoho caps the comma-separated ``emailids`` parameter at ten addresses per call.
BULK_EMAIL_BATCH = 10

EMAIL_FIELD = "Contact Email"
FIRST_NAME_FIELD = "First Name"
LAST_NAME_FIELD = "Last Name"


def build_contact_info(
    email: str,
    *,
    first_name: str | None = None,
    last_name: str | None = None,
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble a ``contactinfo`` mapping keyed by Zoho display names."""
    info: dict[str, Any] = {EMAIL_FIELD: email}
    if first_name:
        info[FIRST_NAME_FIELD] = first_name
    if last_name:
        info[LAST_NAME_FIELD] = last_name
    if fields:
        info.update(fields)
    return info


class ListsAPI:
    def __init__(self, http: ZohoHTTP) -> None:
        self._http = http

    # -- mailing lists ------------------------------------------------------

    def all(
        self, *, sort: SortOrder | str = SortOrder.ASC, from_index: int = 1, range_: int = 100
    ) -> list[MailingList]:
        """``getmailinglists``. Scope: contact.READ."""
        payload = self._http.get("getmailinglists", {"sort": sort, "fromindex": from_index, "range": range_})
        return [MailingList.model_validate(item) for item in parse_loose(payload.get("list_of_details")) or []]

    def find_by_name(self, name: str) -> MailingList | None:
        """Convenience: first list whose name matches ``name`` (case-insensitive), paging as needed."""
        wanted = name.strip().lower()
        start = 1
        while True:
            page = self.all(from_index=start, range_=100)
            for item in page:
                if (item.listname or "").strip().lower() == wanted:
                    return item
            if len(page) < 100:
                return None
            start += 100

    def advanced_details(
        self,
        list_key: str,
        *,
        filter_type: ListFilterType | str = ListFilterType.SENT,
        from_index: int = 1,
        range_: int = 20,
    ) -> ListAdvancedDetails:
        """``getlistadvanceddetails`` - stats, device/client breakdown, campaigns sent. Scope: contact.READ."""
        payload = self._http.get(
            "getlistadvanceddetails",
            {"listkey": list_key, "filtertype": filter_type, "fromindex": from_index, "range": range_},
        )
        return ListAdvancedDetails.model_validate(payload)

    def contacts(
        self,
        list_key: str,
        *,
        status: ListContactStatus | str = ListContactStatus.ACTIVE,
        sort: SortOrder | str = SortOrder.ASC,
        from_index: int = 1,
        range_: int = 100,
    ) -> list[ListContact]:
        """``getlistsubscribers`` - one page of contacts in a list. Scope: contact.READ."""
        payload = self._http.get(
            "getlistsubscribers",
            {"listkey": list_key, "status": status, "sort": sort, "fromindex": from_index, "range": range_},
        )
        return [ListContact.model_validate(c) for c in parse_loose(payload.get("list_of_details")) or []]

    def iter_contacts(
        self,
        list_key: str,
        *,
        status: ListContactStatus | str = ListContactStatus.ACTIVE,
        page_size: int = 100,
    ):
        """Generator over *every* contact in a list, paging through ``getlistsubscribers``."""
        start = 1
        while True:
            page = self.contacts(list_key, status=status, from_index=start, range_=page_size)
            yield from page
            if len(page) < page_size:
                return
            start += page_size

    def contact_count(self, list_key: str, *, status: ContactCountStatus | str = ContactCountStatus.ACTIVE) -> int:
        """``listsubscriberscount``. Scope: contact.READ."""
        payload = self._http.get("listsubscriberscount", {"listkey": list_key, "status": status})
        return ContactCount.model_validate(payload).no_of_contacts

    def create(
        self,
        *,
        name: str,
        emails: list[str],
        signup_form: SignupForm | str = SignupForm.PRIVATE,
        description: str | None = None,
    ) -> ListResult:
        """``addlistandcontacts`` - new list seeded with up to 10 emails. Scope: contact.CREATE.

        Zoho requires at least one email to create a list via API. Extra
        emails beyond the first ten are added with :meth:`add_emails`.
        """
        if not emails:
            raise ValueError("Zoho needs at least one email address to create a list")
        first, rest = emails[:BULK_EMAIL_BATCH], emails[BULK_EMAIL_BATCH:]
        result = ListResult.model_validate(
            self._http.post(
                "addlistandcontacts",
                {
                    "listname": name,
                    "signupform": signup_form,
                    "mode": "newlist",
                    "listdescription": description,
                    "emailids": ",".join(first),
                },
            )
        )
        if rest:
            self.add_emails(result.listkey, rest)
        return result

    def update(self, list_key: str, *, name: str, signup_form: SignupForm | str) -> SimpleResult:
        """``updatelistdetails`` - rename and/or toggle signup form. Both fields are mandatory. Scope: contact.UPDATE."""
        payload = self._http.post(
            "updatelistdetails", {"listkey": list_key, "newlistname": name, "signupform": signup_form}
        )
        return SimpleResult.model_validate(payload)

    def delete(self, list_key: str, *, delete_contacts: bool = False) -> SimpleResult:
        """``deletemailinglist``. ``delete_contacts=True`` also removes the contacts from the org. Scope: contact.DELETE."""
        payload = self._http.get(
            "deletemailinglist", {"listkey": list_key, "deletecontacts": "on" if delete_contacts else "off"}
        )
        return SimpleResult.model_validate(payload)

    # -- contacts -----------------------------------------------------------

    def add_emails(self, list_key: str, emails: list[str]) -> list[ListResult]:
        """``addlistsubscribersinbulk`` - add bare email addresses to an existing list. Scope: contact.CREATE.

        Zoho accepts ten per call; longer inputs are chunked automatically and
        one result per chunk is returned.
        """
        results: list[ListResult] = []
        for i in range(0, len(emails), BULK_EMAIL_BATCH):
            chunk = emails[i : i + BULK_EMAIL_BATCH]
            payload = self._http.post("addlistsubscribersinbulk", {"listkey": list_key, "emailids": ",".join(chunk)})
            results.append(ListResult.model_validate(payload))
        return results

    def subscribe(
        self,
        list_key: str,
        email: str,
        *,
        first_name: str | None = None,
        last_name: str | None = None,
        fields: dict[str, Any] | None = None,
        source: str | None = None,
        topic_id: str | None = None,
    ) -> SimpleResult:
        """``json/listsubscribe`` - add or update one contact with field values. Scope: contact.UPDATE.

        On signup-form-enabled (public) lists the contact receives a
        confirmation email first. ``fields`` is keyed by display name, e.g.
        ``{"Company Name": "Acme", "Phone": "+1..."}``.
        """
        payload = self._http.post(
            "json/listsubscribe",
            {
                "listkey": list_key,
                "contactinfo": build_contact_info(email, first_name=first_name, last_name=last_name, fields=fields),
                "source": source,
                "topic_id": topic_id,
            },
        )
        return SimpleResult.model_validate(payload)

    def unsubscribe(self, list_key: str, email: str, *, topic_id: str | None = None) -> SimpleResult:
        """``json/listunsubscribe`` - unsubscribe a contact from one list. Scope: contact.UPDATE."""
        payload = self._http.post(
            "json/listunsubscribe",
            {"listkey": list_key, "contactinfo": {EMAIL_FIELD: email}, "topic_id": topic_id},
        )
        return SimpleResult.model_validate(payload)

    def do_not_mail(self, email: str) -> SimpleResult:
        """``json/contactdonotmail`` - org-wide suppression. Scope: contact.UPDATE."""
        payload = self._http.post("json/contactdonotmail", {"contactinfo": {EMAIL_FIELD: email}})
        return SimpleResult.model_validate(payload)

    # -- segments -----------------------------------------------------------

    def segment_details(self, list_key: str, cvid: str | int) -> SegmentDetails:
        """``getsegmentdetails`` - the filter criteria behind a segment. Scope: contact.READ."""
        payload = self._http.get("getsegmentdetails", {"listkey": list_key, "cvid": cvid})
        return SegmentDetails.model_validate(payload)

    def segment_contacts(self, cvid: str | int) -> list[ListContact]:
        """``getsegmentcontacts``. Scope: contact.READ."""
        payload = self._http.get("getsegmentcontacts", {"cvid": cvid})
        return [ListContact.model_validate(c) for c in parse_loose(payload.get("list_of_details")) or []]

    # -- fields & merge tags ------------------------------------------------

    def contact_fields(self) -> list[ContactField]:
        """``contact/allfields`` - every contact field (standard + custom). Scope: contact.READ."""
        payload = self._http.get("contact/allfields", fmt_param="type")
        return [ContactField.model_validate(f) for f in parse_loose(payload.get("fieldname")) or []]

    def create_custom_field(
        self, name: str, field_type: FieldType | str, *, length: int | None = None
    ) -> CustomFieldResult:
        """``custom/add``. Scope: contact.CREATE."""
        payload = self._http.post(
            "custom/add", {"fieldname": name, "fieldtype": field_type, "fieldlength": length}, fmt_param="type"
        )
        return CustomFieldResult.model_validate(payload)

    def create_merge_tag(
        self,
        *,
        merge_name: str,
        field_name: str,
        field_type: FieldType | str = FieldType.TEXT,
        mail_value: str | None = None,
        social_value: str | None = None,
    ) -> MergeTagResult:
        """``merge/create`` - custom merge tag with default values. Scope: campaign.CREATE.

        Zoho's parameter table and its sample disagree on names; the sample
        (``mergename``/``mailval``/``socialval``) matches what the API echoes
        back, so that is what we send.
        """
        payload = self._http.get(
            "merge/create",
            {
                "mergename": merge_name,
                "fieldname": field_name,
                "tagtype": "custom",
                "fieldtype": field_type,
                "mailval": mail_value,
                "socialval": social_value,
            },
            fmt_param="type",
        )
        return MergeTagResult.model_validate(payload)
