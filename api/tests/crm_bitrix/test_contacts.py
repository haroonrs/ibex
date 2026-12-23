import httpx

from ibex_api.modules.crm_bitrix import export_leads

from .test_leads import body_of, items_response, make_client

LEAD_FIELDS = {
    "ufCrm_NAME": {"type": "string", "title": "First Name"},
    "ufCrm_MAIL": {"type": "string", "title": " Email "},
    "ufCrm_SH_MAIL": {"type": "string", "title": "Shareholder 1 Email"},
    "ufCrm_PHONE": {"type": "string", "title": "Contact"},
    "ufCrm_CHOICE": {"type": "enumeration", "title": "Email"},
    "title": {"type": "string", "title": "Name"},
}


def run(leads, contacts=()):
    calls = []

    def handler(request):
        body = body_of(request)
        calls.append((request.url.path.rsplit("/", 1)[-1], body))
        if request.url.path.endswith("/crm.item.fields"):
            return httpx.Response(200, json={"result": {"fields": LEAD_FIELDS}})
        return items_response(list(leads if body["entityTypeId"] == 1 else contacts))

    with make_client(handler) as client:
        result = export_leads(client, form_id=25, contact_details=True)
    return result, calls


def test_standard_fields_win():
    lead = {"id": 1, "name": "Anand", "lastName": "Nair", "ufCrm_MAIL": "other@example.com",
            "fm": [{"typeId": "PHONE", "value": "+1650"}, {"typeId": "EMAIL", "value": "anairs@example.com"}]}
    result, calls = run([lead])
    assert result["items"][0]["contact"] == {
        "email": "anairs@example.com", "first_name": "Anand", "last_name": "Nair", "phone": "+1650"}
    assert [name for name, _ in calls] == ["crm.item.fields", "crm.item.list"]  # no contact lookup


def test_custom_fields_by_exact_label_and_name_split():
    lead = {"id": 1, "name": None, "lastName": None, "fm": [], "ufCrm_NAME": "Kiran Nagaraja",
            "ufCrm_MAIL": "kiran@example.com", "ufCrm_SH_MAIL": "wrong@example.com", "ufCrm_PHONE": "+91"}
    result, calls = run([lead])
    assert result["items"][0]["contact"] == {
        "email": "kiran@example.com", "first_name": "Kiran", "last_name": "Nagaraja", "phone": "+91"}
    select = calls[1][1]["select"]
    assert {"ufCrm_NAME", "ufCrm_MAIL", "ufCrm_PHONE", "contactId", "email", "phone"} <= set(select)
    assert "ufCrm_SH_MAIL" not in select and "ufCrm_CHOICE" not in select


def test_single_word_name_becomes_last_name():
    result, _ = run([{"id": 1, "ufCrm_NAME": "Mahesh", "ufCrm_MAIL": "m@example.com"}])
    assert result["items"][0]["contact"]["first_name"] is None
    assert result["items"][0]["contact"]["last_name"] == "Mahesh"


def test_falls_back_to_linked_contact():
    lead = {"id": 1, "name": None, "lastName": None, "fm": [], "contactId": 1327}
    contact = {"id": 1327, "name": "Naresh", "lastName": "Guggilla", "email": "naresh@example.com"}
    result, calls = run([lead], [contact])
    assert result["items"][0]["contact"] == {
        "email": "naresh@example.com", "first_name": "Naresh", "last_name": "Guggilla", "phone": None}
    assert calls[2][1]["entityTypeId"] == 3
    assert calls[2][1]["filter"]["@id"] == [1327]


def test_off_by_default():
    def handler(request):
        return items_response([{"id": 1}])

    with make_client(handler) as client:
        result = export_leads(client, form_id=25)
    assert "contact" not in result["items"][0]
