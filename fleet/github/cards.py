CARD_FIELDS = {
    "status": ("Status", "name"),
    "stage": ("Agent state", "name"),
    "step": ("Step", "text"),
    "agent": ("Agent", "text"),
    "area": ("Area", "name"),
}


class CardWriteError(RuntimeError):
    pass


class CardRateLimited(CardWriteError):
    pass


class CardFieldError(ValueError):
    pass


def _data(response):
    if response.status != 200 or not isinstance(response.data, dict) or response.data.get("errors"):
        body = response.data if isinstance(response.data, dict) else {}
        errors = str(body.get("errors") or body.get("message") or "").lower()
        if response.status == 429 or "rate limit" in errors or "rate_limited" in errors:
            reset = str(getattr(response, "headers", {}).get("x-ratelimit-reset"))
            timing = f", retry_at={int(reset)}" if reset.isdecimal() and len(reset) <= 10 else ""
            raise CardRateLimited(f"GitHub GraphQL rate limit reached{timing}")
        raise CardWriteError("GitHub did not confirm the card operation")
    data = response.data.get("data")
    if not isinstance(data, dict):
        raise CardWriteError("GitHub did not return card data")
    return data


class CardWriter:
    def __init__(self, read_field, mutate_graphql):
        self._read = read_field
        self._mutate = mutate_graphql

    def __call__(self, item_id, field, value):
        field_name, value_key = CARD_FIELDS[field]
        data = _data(self._read(item_id, field_name))
        try:
            item = data["node"]
            if not item or item["id"] != item_id or item["isArchived"]:
                raise CardWriteError("GitHub card is no longer available")
            project = item["project"]
            card_field = project["field"]
            if not card_field:
                raise CardFieldError("Card field is missing from the GitHub project")
            expected_type = "TEXT" if value_key == "text" else "SINGLE_SELECT"
            if card_field["dataType"] != expected_type:
                raise CardFieldError("Card field has an unexpected type")
            if field == "status" and value == "Active":
                names = {option["name"].casefold() for option in card_field["options"]}
                if "active" not in names and "in progress" in names:
                    value = "In Progress"
            if value is not None and value_key == "name":
                value = _option(card_field, value)["name"]
            if item["current"] == (None if value is None else {value_key: value}):
                return value
            payload = {"projectId": project["id"], "itemId": item_id, "fieldId": card_field["id"]}
            if value is not None:
                payload["value"] = _field_value(card_field, value_key, value)
        except (KeyError, TypeError) as error:
            raise CardWriteError("GitHub returned invalid card data") from error
        self._apply(item_id, payload)
        return value

    def _apply(self, item_id, payload):
        if "value" in payload:
            mutation, input_type = "updateProjectV2ItemFieldValue", "UpdateProjectV2ItemFieldValueInput"
        else:
            mutation, input_type = "clearProjectV2ItemFieldValue", "ClearProjectV2ItemFieldValueInput"
        query = f"""
        mutation SetCardField($input: {input_type}!) {{
          {mutation}(input: $input) {{ projectV2Item {{ id }} }}
        }}
        """
        data = _data(self._mutate(query, {"input": payload}))
        try:
            receipt = data[mutation]["projectV2Item"]["id"]
        except (KeyError, TypeError):
            receipt = None
        if receipt != item_id:
            raise CardWriteError("GitHub did not confirm the card mutation")


def _option(field, value):
    options = [option for option in field["options"] if option["name"].casefold() == value.casefold()]
    if len(options) != 1:
        names = ", ".join(option["name"] for option in field["options"])
        raise CardFieldError(f"Unknown or ambiguous card field option {value!r}. Valid options: {names}")
    return options[0]


def _field_value(field, key, value):
    if key == "text":
        return {"text": value}
    return {"singleSelectOptionId": _option(field, value)["id"]}


STATUS_FIELD = """
query BoardStatus($owner: String!, $board: Int!) {
  owner: repositoryOwner(login: $owner) {
    ... on ProjectV2Owner { projectV2(number: $board) {
      field(name: "Status") {
        ... on ProjectV2SingleSelectField { id options { id name color description } }
      }
    } }
  }
}
"""
RENAME_STATUS = """
mutation RenameStatus($input: UpdateProjectV2FieldInput!) {
  updateProjectV2Field(input: $input) {
    projectV2Field {
      ... on ProjectV2SingleSelectField { id options { id name color description } }
    }
  }
}
"""


def migrate_status(github, repo, board):
    data = github.graphql(STATUS_FIELD, {"owner": repo.split("/")[0], "board": board})
    try:
        field = data["owner"]["projectV2"]["field"]
        options = field["options"]
        if not field["id"] or not isinstance(options, list):
            raise CardFieldError("Missing Status field or options")
        if any(option["name"].casefold() == "active" for option in options):
            _option(field, "Active")
            return False
        if not any(option["name"].casefold() == "in progress" for option in options):
            raise CardFieldError("Status needs Active or In Progress")
        legacy = _option(field, "In Progress")
        for name in ("Todo", "Blocked", "Waiting", "Held", "Done"):
            _option(field, name)
        ids = {option["id"] for option in options}
        if len(ids) != len(options) or not all(ids) or any(
                not option["color"] or not isinstance(option["description"], str) for option in options):
            raise CardFieldError("Invalid Status option metadata")
    except (AttributeError, KeyError, TypeError) as error:
        raise CardFieldError("Incomplete Status field or option metadata") from error
    renamed = [option | {"name": "Active"} if option is legacy else option for option in options]
    payload = {"fieldId": field["id"], "singleSelectOptions": renamed}
    result = github.graphql(RENAME_STATUS, {"input": payload})
    updated = (result.get("updateProjectV2Field") or {}).get("projectV2Field")
    if updated != {"id": field["id"], "options": renamed}:
        raise CardWriteError("GitHub did not confirm the Status rename with the existing option IDs")
    return True
