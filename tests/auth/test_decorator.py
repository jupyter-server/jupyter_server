"""Tests for the authorization decorator."""

import pytest
from tornado.web import HTTPError

from jupyter_server.auth.decorator import authorized


class MockAuthorizer:
    """Records every (action, resource) pair it is asked about."""

    def __init__(self, allow=True):
        self.allow = allow
        self.checks = []

    def is_authorized(self, handler, user, action, resource):
        self.checks.append((action, resource))
        return self.allow


class MockRequest:
    def __init__(self, method):
        self.method = method


class MockHandler:
    auth_resource = "unset"

    def __init__(self, authorizer, method="GET"):
        self.authorizer = authorizer
        self.current_user = "user"
        self.request = MockRequest(method)

    @authorized
    async def handle(self):
        return "handled"

    @authorized(action="execute", resource="kernels")
    async def handle_explicit(self):
        return "handled"


class ContentsMockHandler(MockHandler):
    auth_resource = "contents"


class KernelsMockHandler(MockHandler):
    auth_resource = "kernels"


async def test_action_follows_request_method():
    authorizer = MockAuthorizer()
    await ContentsMockHandler(authorizer, "GET").handle()
    await ContentsMockHandler(authorizer, "DELETE").handle()
    assert authorizer.checks == [("read", "contents"), ("write", "contents")]


async def test_resource_follows_handler_class():
    authorizer = MockAuthorizer()
    await ContentsMockHandler(authorizer, "POST").handle()
    await KernelsMockHandler(authorizer, "POST").handle()
    assert authorizer.checks == [("write", "contents"), ("write", "kernels")]


async def test_explicit_action_and_resource_are_used():
    authorizer = MockAuthorizer()
    await ContentsMockHandler(authorizer, "GET").handle_explicit()
    assert authorizer.checks == [("execute", "kernels")]


async def test_denial_message_describes_the_request():
    authorizer = MockAuthorizer(allow=False)
    with pytest.raises(HTTPError) as first:
        await ContentsMockHandler(authorizer, "GET").handle()
    with pytest.raises(HTTPError) as second:
        await KernelsMockHandler(authorizer, "DELETE").handle()
    assert first.value.log_message == "User is not authorized to read on resource: contents."
    assert second.value.log_message == "User is not authorized to write on resource: kernels."
