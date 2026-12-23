"""Typed views over Zoho Campaigns responses.

Zoho's JSON is loosely typed: numbers arrive as strings, absent values as the
literal string ``"null"``, and a few fields are Java ``toString()`` output
such as ``"{in=2}"`` or ``"[{sent_time=..., campaign_key=...}]"``. Every model
here derives from :class:`ZohoModel`, which normalises ``"null"`` to ``None``
and keeps unknown keys (``extra="allow"``) so nothing from the API is lost -
``model.model_extra`` holds anything not declared as a field.
"""

from __future__ import annotations

import json
import re
from enum import StrEnum
from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

# ---------------------------------------------------------------------------
# Enumerations used as request parameters
# ---------------------------------------------------------------------------


class SortOrder(StrEnum):
    ASC = "asc"
    DESC = "desc"


class CampaignStatusFilter(StrEnum):
    """``status`` filter for ``recentcampaigns``."""

    ALL = "all"
    DRAFTS = "drafts"
    SCHEDULED = "scheduled"
    IN_PROGRESS = "inprogress"
    SENT = "sent"
    STOPPED = "stopped"
    CANCELED = "canceled"
    TO_BE_REVIEWED = "tobereviewed"
    REVIEWED = "reviewed"
    PAUSED = "paused"
    IN_TESTING = "intesting"


class CampaignType(StrEnum):
    NORMAL = "normal"
    AB_TESTING = "abtesting"


class RecipientAction(StrEnum):
    """``action`` for ``getcampaignrecipientsdata``."""

    SENT = "sentcontacts"
    OPENED = "openedcontacts"
    OPTOUT = "optoutcontacts"
    SPAM = "spamcontacts"
    UNOPENED = "unopenedcontacts"
    CLICKED = "clickedcontacts"
    HARD_BOUNCE = "senthardbounce"
    SOFT_BOUNCE = "sentsoftbounce"
    UNSENT = "unsentcontacts"


class ListContactStatus(StrEnum):
    """``status`` for ``getlistsubscribers``."""

    ACTIVE = "active"
    RECENT = "recent"
    MOST_RECENT = "mostrecent"
    UNSUBSCRIBED = "unsub"
    BOUNCED = "bounce"


class ContactCountStatus(StrEnum):
    """``status`` for ``listsubscriberscount``."""

    ACTIVE = "active"
    UNSUBSCRIBED = "unsub"
    BOUNCED = "bounce"
    SPAM = "spam"


class ListFilterType(StrEnum):
    """``filtertype`` for ``getlistadvanceddetails``."""

    SENT = "sentcampaigns"
    SCHEDULED = "scheduledcampaigns"
    RECENT = "recentcampaigns"


class SignupForm(StrEnum):
    PUBLIC = "public"
    PRIVATE = "private"


class FieldType(StrEnum):
    """Custom field / merge tag data types."""

    TEXT = "Text"
    INTEGER = "Integer"
    PHONE = "Phone"
    DATE = "Date"
    PICKLIST = "Picklist"
    EMAIL = "Email"
    CHECKBOX = "Checkbox"
    LONG_INTEGER = "LongInteger"
    URL = "URL"
    TEXTAREA = "textarea"
    RADIO = "RadioOption"
    MULTISELECT = "Multiselect"
    DATETIME = "DateTime"
    DECIMAL = "Decimal"
    PERCENT = "Percent"


# ---------------------------------------------------------------------------
# Loose-value parsing helpers
# ---------------------------------------------------------------------------

_JAVA_MAP_RE = re.compile(r"^\s*[\[{]")


def parse_loose(value: Any) -> Any:
    """Turn Zoho's stringified maps/lists into Python objects.

    Accepts real JSON, Java ``toString()`` output (``{a=1, b={c=2}}``,
    ``[{x=y}, {x=z}]``) or anything else (returned unchanged). Values inside
    Java maps stay strings; nested braces/brackets recurse.
    """
    if not isinstance(value, str) or not _JAVA_MAP_RE.match(value):
        return value
    try:
        return json.loads(value)
    except ValueError:
        pass
    try:
        parsed, idx = _parse_java(value, 0)
        return parsed if value[idx:].strip() == "" else value
    except (IndexError, ValueError):
        return value


def _parse_java(s: str, i: int) -> tuple[Any, int]:
    while i < len(s) and s[i].isspace():
        i += 1
    if s[i] == "{":
        out: dict[str, Any] = {}
        i += 1
        while True:
            while s[i].isspace():
                i += 1
            if s[i] == "}":
                return out, i + 1
            eq = s.index("=", i)
            key = s[i:eq].strip()
            val, i = _parse_java_value(s, eq + 1, "}")
            out[key] = val
            if s[i] == ",":
                i += 1
    if s[i] == "[":
        items: list[Any] = []
        i += 1
        while True:
            while s[i].isspace():
                i += 1
            if s[i] == "]":
                return items, i + 1
            val, i = _parse_java_value(s, i, "]")
            items.append(val)
            if s[i] == ",":
                i += 1
    raise ValueError("not a java map/list")


def _parse_java_value(s: str, i: int, closer: str) -> tuple[Any, int]:
    while s[i].isspace():
        i += 1
    if s[i] in "{[":
        return _parse_java(s, i)
    end = i
    while s[end] not in ("," + closer):
        end += 1
    raw = s[i:end].strip()
    return (None if raw == "null" else raw), end


# ---------------------------------------------------------------------------
# Base model
# ---------------------------------------------------------------------------


class ZohoModel(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    @model_validator(mode="before")
    @classmethod
    def _null_strings(cls, data: Any) -> Any:
        if isinstance(data, dict):
            return {k: (None if isinstance(v, str) and v.strip().lower() == "null" else v) for k, v in data.items()}
        return data


def _first(value: Any) -> Any:
    """Zoho wraps single objects in a one-element list on some endpoints."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


# ---------------------------------------------------------------------------
# Generic results
# ---------------------------------------------------------------------------


class SimpleResult(ZohoModel):
    """Common shape for mutation endpoints: ``message`` + ``status`` + ``code``."""

    message: str | None = None
    status: str | None = None
    code: str | None = None
    uri: str | None = Field(default=None, validation_alias=AliasChoices("uri", "url"))


# ---------------------------------------------------------------------------
# Campaign models
# ---------------------------------------------------------------------------


class CampaignSummary(ZohoModel):
    """Item in ``recentcampaigns``."""

    campaign_key: str
    campaign_name: str | None = None
    campaign_status: str | None = None
    created_time: int | None = None
    created_date_string: str | None = None
    campaign_preview: str | None = None


class SentCampaignSummary(ZohoModel):
    """Item in ``recentsentcampaigns``."""

    campaign_key: str
    campaign_name: str | None = None
    sent_time: int | None = None
    created_time: int | None = None


class CampaignReportMetrics(ZohoModel):
    """The ``campaign-reports`` block shared by several endpoints."""

    emails_sent_count: int | None = None
    delivered_count: int | None = None
    delivered_percent: float | None = None
    opens_count: int | None = None
    open_percent: float | None = None
    unopened: int | None = None
    unopened_percent: float | None = None
    unique_clicks_count: int | None = None
    unique_clicked_percent: float | None = None
    clicksperopenrate: float | None = None
    forwards_count: int | None = None
    forward_percent: float | None = None
    bounces_count: int | None = None
    bounce_percent: float | None = None
    hardbounce_count: int | None = None
    softbounce_count: int | None = None
    unsub_count: int | None = None
    unsubscribe_percent: float | None = None
    spams_count: int | None = None
    spam_percent: float | None = None
    complaints_count: int | None = None
    complaints_percent: float | None = None
    autoreply_count: int | None = None
    unsent_count: int | None = None
    unsent_percent: float | None = None


class CampaignInfo(ZohoModel):
    """The ``campaign-details`` block."""

    campaign_key: str | None = None
    campaign_name: str | None = None
    email_subject: str | None = None
    email_from: str | None = None
    sender_name: str | None = None
    reply_to: str | None = None
    email_type: str | None = None
    email_options: str | None = None
    sent_time: str | None = None
    created_time: str | None = None


class AssociatedList(ZohoModel):
    listkey: str
    listname: str | None = None
    liststatus: str | None = None
    contactscount: int | None = None


class CampaignDetails(ZohoModel):
    """Response of ``getcampaigndetails`` and ``campaignreports``."""

    campaign_status: str | None = None
    total_contacts_count: int | None = None
    details: CampaignInfo | None = Field(default=None, validation_alias="campaign-details")
    reports: CampaignReportMetrics | None = Field(default=None, validation_alias="campaign-reports")
    reach: dict[str, Any] | None = Field(default=None, validation_alias="campaign-reach")
    by_location: Any = Field(
        default=None, validation_alias=AliasChoices("campaign-by-location", "campaign-by-loaction")
    )
    associated_mailing_lists: list[AssociatedList] = Field(default_factory=list)
    segments_info: Any = None

    @field_validator("details", "reports", "reach", mode="before")
    @classmethod
    def _unwrap_list(cls, v: Any) -> Any:
        return _first(v)

    @field_validator("by_location", "segments_info", mode="before")
    @classmethod
    def _loose(cls, v: Any) -> Any:
        return parse_loose(v)


class RecipientRecord(ZohoModel):
    """Item in ``getcampaignrecipientsdata``."""

    contactid: str | None = None
    contactemailaddress: str | None = None
    contactstatus: str | None = None
    firstname: str | None = None
    lastname: str | None = None
    companyname: str | None = None
    phone: str | None = None
    timezone: str | None = None
    sent_time: int | None = None
    sentdate: str | None = None


class CreateCampaignResult(ZohoModel):
    campaign_key: str = Field(validation_alias=AliasChoices("campaignKey", "campaign_key"))
    message: str | None = None


class SendCampaignResult(ZohoModel):
    campaign_status: str | None = None
    message: str | None = None


class CloneCampaignResult(ZohoModel):
    campaign_status: str | None = None
    details: Any = Field(default=None, validation_alias="campaign-details")

    @field_validator("details", mode="before")
    @classmethod
    def _loose_first(cls, v: Any) -> Any:
        return _first(parse_loose(v))


class CouponDetails(ZohoModel):
    coupon: str | None = None
    couponid: str | None = None
    couponprefix: str | None = None
    campaignname: str | None = None
    recipient: str | None = None
    status: str | None = None
    senton: str | None = None
    expireon: str | None = None
    usedon: str | None = None


# ---------------------------------------------------------------------------
# List / contact models
# ---------------------------------------------------------------------------


class MailingList(ZohoModel):
    """Item in ``getmailinglists``."""

    listkey: str
    listname: str | None = None
    noofcontacts: int | None = None
    noofunsubcnt: int | None = None
    noofbouncecnt: int | None = None
    is_public: bool | None = None
    owner: str | None = None
    zuid: str | None = None
    listunino: str | None = None
    lockstatus: str | None = None
    created_date: int | None = None
    date: str | None = None
    segments: Any = None

    @field_validator("segments", mode="before")
    @classmethod
    def _loose(cls, v: Any) -> Any:
        return parse_loose(v)


class ListContact(ZohoModel):
    """Item in ``getlistsubscribers`` / ``getsegmentcontacts``."""

    contact_email: str | None = None
    firstname: str | None = None
    lastname: str | None = None
    companyname: str | None = None
    phone: str | None = None
    zuid: str | None = None
    added_time: str | None = None


class ContactField(ZohoModel):
    """Item in ``contact/allfields``."""

    field_id: str | None = Field(default=None, validation_alias=AliasChoices("FIELD_ID", "field_id"))
    field_name: str | None = Field(default=None, validation_alias=AliasChoices("FIELD_NAME", "field_name"))
    display_name: str | None = Field(default=None, validation_alias=AliasChoices("DISPLAY_NAME", "display_name"))
    order: int | None = Field(default=None, validation_alias=AliasChoices("no", "order"))


class ListAdvancedDetails(ZohoModel):
    """Response of ``getlistadvanceddetails``; every block is loose-parsed."""

    contact_stats: Any = None
    campaign_details: Any = None
    localsubscribers: Any = None
    email_client: Any = None
    web_client: Any = None
    browser_type: Any = Field(default=None, validation_alias=AliasChoices("brower_type", "browser_type"))
    mobile_devices: Any = None
    tablet_devices: Any = None
    operating_system: Any = None

    @field_validator(
        "contact_stats",
        "campaign_details",
        "localsubscribers",
        "email_client",
        "web_client",
        "browser_type",
        "mobile_devices",
        "tablet_devices",
        "operating_system",
        mode="before",
    )
    @classmethod
    def _loose(cls, v: Any) -> Any:
        return parse_loose(v)


class SegmentDetails(ZohoModel):
    segments_details: Any = None

    @field_validator("segments_details", mode="before")
    @classmethod
    def _loose(cls, v: Any) -> Any:
        return parse_loose(v)


class ListResult(ZohoModel):
    """``addlistandcontacts`` / ``addlistsubscribersinbulk`` response."""

    listkey: str
    listname: str | None = None
    message: str | None = None


class ContactCount(ZohoModel):
    no_of_contacts: int


class CustomFieldResult(ZohoModel):
    fieldname: str | None = None
    fieldtype: str | None = None
    fieldlength: int | None = None
    message: str | None = None


class MergeTagResult(ZohoModel):
    mergename: str | None = None
    fieldname: str | None = None
    fieldtype: str | None = None
    mailval: str | None = None
    socialval: str | None = None
    message: str | None = None
