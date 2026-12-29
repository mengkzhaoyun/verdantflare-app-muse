"""Access Muse orders using the host's service binding, never prompt fields."""
from contextlib import contextmanager
import re

import httpx

from muse_orders import Orders
from muse_project import ProjectMismatch


class ManagedReader:
    """The journal can recover receipts and fetch originals, but cannot submit."""

    def __init__(self, orders):
        self.media = orders.media
        self.recover = orders.recover
        self.by_key = orders.by_key
        self.status = orders.status
        self.result = orders.result
        self.result_with_info = orders.result_with_info


@contextmanager
def _orders(*, origin, token, media, scope):
    """Use a trusted host-configured HTTPS origin or a local loopback process."""
    if not isinstance(origin, str) or not re.fullmatch(
            r"(?:https://[a-zA-Z0-9][a-zA-Z0-9.-]*|http://127[.]0[.]0[.]1)(?::[1-9][0-9]{0,4})?", origin):
        raise ValueError("invalid_muse_origin")
    if media not in ("image", "video") or not isinstance(token, str) or not re.fullmatch(r"[!-~]{32,}", token):
        raise ValueError("invalid_muse_binding")
    url = httpx.URL(origin)
    if url.port and url.port > 65535:
        raise ValueError("invalid_muse_origin")
    headers = {"X-Caller-Id": media + "-mcp", "Authorization": "Bearer " + token,
               "X-Organization-Id": Orders._id(scope.organization_id),
               "X-User-Id": Orders._id(scope.user_id),
               "X-Project-Id": Orders._id(scope.project_id),
               "Accept-Encoding": "identity"}
    with httpx.Client(base_url=url, headers=headers, follow_redirects=False, trust_env=False,
                      timeout=httpx.Timeout(30, connect=5)) as client:
        yield Orders(client, media)


@contextmanager
def managed_reader(*, origin, token, media, scope):
    with _orders(origin=origin, token=token, media=media, scope=scope) as orders:
        yield ManagedReader(orders)


def dispatch_managed(journal, store, *, origin, token, media, scope, account, task, authorize):
    """Host-only handoff. The host checks project write access and its execution
    decision for this exact task. Never accept parameters from an MCP request here.
    """
    def check():
        if authorize(scope, media, account, task) is not True:
            raise ProjectMismatch("project_access_denied")

    check()
    with _orders(origin=origin, token=token, media=media, scope=scope) as orders:
        def submit(client, **args):
            # The journal committed the first attempt. Re-read the domain owner
            # and task immediately before POST. A lost response only permits GET.
            check()
            loaded = journal.load(store, media=media, scope=scope, account=account,
                                  task=task, for_submission=True)
            if loaded.arguments() != args:
                raise ProjectMismatch("conflicting_original_intent")
            if media == "image":
                from src.muse import submit_intent
            else:
                from app.muse import submit_intent
            return submit_intent(client, **args)

        receipt = journal.dispatch(store, orders, submit, scope=scope, account=account, task=task)
        check()
        return receipt
