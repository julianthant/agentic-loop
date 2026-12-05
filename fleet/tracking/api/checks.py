"""Validate reports from the loop and its account checker."""

from math import isfinite

from .state import APIError


def timestamp(value):
    return type(value) in (int, float) and 0 <= value < 2**53 and isfinite(value)


def check_result(kind, body):
    allowed = {"checked_at", "request_id"}
    if kind == "loop":
        allowed |= {"actions", "hosts_down", "next_check_at"}
        if (not isinstance(body.get("actions"), list)
                or any(not isinstance(action, dict) for action in body["actions"])
                or not isinstance(body.get("hosts_down"), list)
                or any(not isinstance(host, str) or not host for host in body["hosts_down"])
                or not timestamp(body.get("next_check_at"))):
            raise APIError(400, "Expected loop actions, hosts down and next check time")
    request = body.get("request_id")
    if (body.keys() - allowed or not timestamp(body.get("checked_at"))
            or request is not None and (type(request) is not int or not 0 < request < 2**63)):
        raise APIError(400, "Expected a check timestamp and optional request ID")
    return body
