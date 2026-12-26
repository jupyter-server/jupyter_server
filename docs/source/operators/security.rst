.. _server_security:

Security in the Jupyter Server
==============================

Since access to the Jupyter Server means access to running arbitrary code,
it is important to restrict access to the server.
For this reason, Jupyter Server uses a token-based authentication that is **on by default**.

.. _reporting-security-issues:

Reporting security issues
-------------------------

Do not report security vulnerabilities in public GitHub issues.
Report them privately instead:

- Open a `GitHub Security Advisory <https://github.com/jupyter-server/jupyter_server/security/advisories/new>`_
  for this repository. This is the preferred way.
- Send an email to `security@jupyter.org <mailto:security@jupyter.org>`_ if you cannot
  open an advisory, or you are not sure where to report the issue.

Jupyter does not run a bug bounty program and does not reward vulnerability discovery.
See the `Jupyter security policy <https://jupyter.org/security>`_ for the full
policy and guidelines for good reports.

.. note::

    If you enable a password for your server,
    token authentication is not enabled by default.

When token authentication is enabled, the server uses a token to authenticate requests.
This token can be provided to login to the server in three ways:

- in the ``Authorization`` header, e.g.::

    Authorization: token abcdef...

- In a URL parameter, e.g.::

    https://my-server/tree/?token=abcdef...

- In the password field of the login form that will be shown to you if you are not logged in.

When you start a Jupyter server with token authentication enabled (default),
a token is generated to use for authentication.
This token is logged to the terminal, so that you can copy/paste the URL into your browser::

    [I 11:59:16.597 ServerApp] The Jupyter Server is running at:
    [I 11:59:16.597 ServerApp]
    http://localhost:8888/?token=c8de56fa4deed24899803e93c227592aef6538f93025fe01

    [I 11:59:16.597 ServerApp]
    http://127.0.0.1:8888/?token=c8de56fa4deed24899803e93c227592aef6538f93025fe01

    [I 11:59:16.597 ServerApp]
        To access the server, open this file in a browser:
        file:///Users/username/Library/Jupyter/runtime/jpserver-46320-open.html
    Or copy and paste one of these URLs:
        http://localhost:8888/?token=c8de56fa4deed24899803e93c227592aef6538f93025fe01
        http://127.0.0.1:8888/?token=c8de56fa4deed24899803e93c227592aef6538f93025fe01

Copy either of the HTTP URLs and paste it into your browser to see the server running with a
message - "A Jupyter Server is running." If you are using the file link,
opening it in your browser should automatically redirect you to the Jupyter server launch page,
including the authentication token.  In case it doesn't redirect automatically, you'll
find an HTTP link on the page; clicking this link will take you to the Jupyter server landing page.

At any later time, you can see the tokens and URLs for all of your running servers with :command:`jupyter server list`::

    $ jupyter server list
    Currently running servers:
    http://localhost:8888/?token=abc... :: /home/you/notebooks
    https://0.0.0.0:9999/?token=123... :: /tmp/public
    http://localhost:8889/ :: /tmp/has-password

For servers with token-authentication enabled, the URL in the above listing will include the token,
so you can copy and paste that URL into your browser to login.
If a server has no token (e.g. it has a password or has authentication disabled),
the URL will not include the token argument.
Once you have visited this URL,
a cookie will be set in your browser and you won't need to use the token again,
unless you switch browsers, clear your cookies, or start a Jupyter server on a new port.

Alternatives to token authentication
------------------------------------

If a generated token doesn't work well for you,
you can set a password for your server.
:command:`jupyter server password` will prompt you for a password,
and store the hashed password in your :file:`jupyter_server_config.json`.

It is possible to disable authentication altogether by setting the token and password to empty strings,
but this is **NOT RECOMMENDED**, unless authentication or access restrictions are handled at a different layer in your web application:

.. sourcecode:: python

    c.ServerApp.token = ""
    c.ServerApp.password = ""


Authentication and Authorization
--------------------------------

.. versionadded:: 2.0

There are two steps to deciding whether to allow a given request to be happen.

The first step is "Authentication" (identifying who is making the request).
This is handled by the :class:`jupyter_server.auth.IdentityProvider`.

Whether a given user is allowed to take a specific action is called "Authorization",
and is handled separately, by an :class:`~jupyter_server.auth.Authorizer`.

These two classes may work together,
as the information returned by the IdentityProvider is given to the Authorizer when it makes its decisions.

Authentication always takes precedence because if no user is authenticated,
no authorization checks need to be made,
as all requests requiring *authorization* must first complete *authentication*.

Identity Providers
******************

The :class:`jupyter_server.auth.IdentityProvider` class is responsible for the "authentication" step,
identifying the user making the request,
and constructing information about them.

It principally implements two methods.

.. autoclass:: jupyter_server.auth.IdentityProvider

  .. automethod:: get_user
  .. automethod:: identity_model

The first is :meth:`jupyter_server.auth.IdentityProvider.get_user`.
This method is given a RequestHandler, and is responsible for deciding whether there is an authenticated user making the request.
If the request is authenticated, it should return a :class:`jupyter_server.auth.User` object representing the authenticated user.
It should return None if the request is not authenticated.

The default implementation accepts token or password authentication.

This User object will be available as ``self.current_user`` in any request handler.
Request methods decorated with tornado's ``@web.authenticated`` decorator
will only be allowed if this method returns something.

The User object will be a Python :py:class:`dataclasses.dataclass` - ``jupyter_server.auth.User``:

.. autoclass:: jupyter_server.auth.User

A custom IdentityProvider *may* return a custom subclass.


The next method an identity provider has is :meth:`~jupyter_server.auth.IdentityProvider.identity_model`.
``identity_model(user)`` is responsible for transforming the user object returned from ``.get_user()``
into a standard identity model dictionary,
for use in the ``/api/me`` endpoint.

If your user object is a simple username string or a dict with a ``username`` field,
you may not need to implement this method, as the default implementation will suffice.

Any required fields missing from the dict returned by this method will be filled-out with defaults.
Only ``username`` is strictly required, if that is all the information the identity provider has available.

Missing will be derived according to:

- if ``name`` is missing, use ``username``
- if ``display_name`` is missing, use ``name``

Other required fields will be filled with ``None``.


Identity Model
^^^^^^^^^^^^^^

The identity model is the model accessed at ``/api/me``, and describes the currently authenticated user.

It has the following fields:

username
  (string)
  Unique string identifying the user.
  Must be non-empty.
name
  (string)
  For-humans name of the user.
  May be the same as ``username`` in systems where only usernames are available.
display_name
  (string)
  Alternate rendering of name for display, such as a nickname.
  Often the same as ``name``.
initials
  (string or null)
  Short string of initials.
  Initials should not be derived automatically due to localization issues.
  May be ``null`` if unavailable.
avatar_url
  (string or null)
  URL of an avatar image to be used for the user.
  May be ``null`` if unavailable.
color
  (string or null)
  A CSS color string to use as a preferred color,
  such as for collaboration cursors.
  May be ``null`` if unavailable.


The default implementation of the identity provider is stateless, meaning it doesn't store user information
on the server side. Instead, it utilizes session cookies to generate and store random user information on the
client side.

When a user logs in or authenticates, the server generates a session cookie that is stored on the client side.
This session cookie is used to keep track of the identity model between requests. If the client does not
support session cookies or fails to send the cookie in subsequent requests, the server will treat each request
as coming from a new anonymous user and generate a new set of random user information for each request.

To ensure proper functionality of the identity model and to maintain user context between requests, it's
important for clients to support session cookies and send it in subsequent requests. Failure to do so may
result in the server generating a new anonymous user for each request, leading to loss of user context.

Authorization
*************

Authorization is the second step in allowing an action,
after a user has been *authenticated* by the IdentityProvider.

Authorization in Jupyter Server serves to provide finer grained control of access to its
API resources. With authentication, requests are accepted if the current user is known by
the server. Thus it can restrain access to specific users, but there is no way to give allowed
users more or less permissions. Jupyter Server provides a thin and extensible authorization layer
which checks if the current user is authorized to make a specific request.

.. autoclass:: jupyter_server.auth.Authorizer

  .. automethod:: is_authorized

This is done by calling a ``is_authorized(handler, user, action, resource)`` method before each
request handler. Each request is labeled as either a "read", "write", or "execute" ``action``:

- "read" wraps all ``GET`` and ``HEAD`` requests.
  In general, read permissions grants access to read but not modify anything about the given resource.
- "write" wraps all ``POST``, ``PUT``, ``PATCH``, and ``DELETE`` requests.
  In general, write permissions grants access to modify the given resource.
- "execute" wraps all requests to ZMQ/Websocket channels (terminals and kernels).
  Execute is a special permission that usually corresponds to arbitrary execution,
  such as via a kernel or terminal.
  These permissions should generally be considered sufficient to perform actions equivalent
  to ~all other permissions via other means.

The ``resource`` being accessed refers to the resource name in the Jupyter Server's API endpoints.
In most cases, this is the field after ``/api/``.
For instance, values for ``resource`` in the endpoints provided by the base Jupyter Server package,
and the corresponding permissions:

.. list-table::
   :header-rows: 1

   * - resource
     - read
     - write
     - execute
     - endpoints

   * - *resource name*
     - *what can you do with read permissions?*
     - *what can you do with write permissions?*
     - *what can you do with execute permissions, if anything?*
     - ``/api/...`` *what endpoints are governed by this resource?*

   * - api
     - read server status (last activity, number of kernels, etc.), OpenAPI specification
     -
     -
     - ``/api/status``, ``/api/spec.yaml``
   * - csp
     -
     - report content-security-policy violations
     -
     - ``/api/security/csp-report``
   * - config
     - read frontend configuration, such as for notebook extensions
     - modify frontend configuration
     -
     - ``/api/config``
   * - contents
     - read files
     - modify files (create, modify, delete)
     -
     - ``/api/contents``, ``/view``, ``/files``
   * - kernels
     - list kernels, get status of kernels
     - start, stop, and restart kernels
     - Connect to kernel websockets, send/recv kernel messages.
       **This generally means arbitrary code execution,
       and should usually be considered equivalent to having all other permissions.**
     - ``/api/kernels``
   * - kernelspecs
     - read, list information about available kernels
     -
     -
     - ``/api/kernelspecs``
   * - nbconvert
     - render notebooks to other formats via nbconvert.
       **Note: depending on server-side configuration,
       this *could* involve execution.**
     -
     -
     - ``/api/nbconvert``
   * - server
     -
     - Shutdown the server
     -
     - ``/api/shutdown``
   * - sessions
     - list current sessions (association of documents to kernels)
     - create, modify, and delete existing sessions,
       which includes starting, stopping, and deleting kernels.
     -
     - ``/api/sessions``
   * - terminals
     - list running terminals and their last activity
     - start new terminals, stop running terminals
     - Connect to terminal websockets, execute code in a shell.
       **This generally means arbitrary code execution,
       and should usually be considered equivalent to having all other permissions.**
     - ``/api/terminals``


Extensions may define their own resources.
Extension resources should start with ``extension_name:`` to avoid namespace conflicts.

If ``is_authorized(...)`` returns ``True``, the request is made; otherwise, a
``HTTPError(403)`` (403 means "Forbidden") error is raised, and the request is blocked.

By default, authorization is turned off—i.e. ``is_authorized()`` always returns ``True`` and
all authenticated users are allowed to make all types of requests. To turn-on authorization, pass
a class that inherits from ``Authorizer`` to the ``ServerApp.authorizer_class``
parameter, implementing a ``is_authorized()`` method with your desired authorization logic, as
follows:

.. sourcecode:: python

    from jupyter_server.auth import Authorizer


    class MyAuthorizationManager(Authorizer):
        """Class for authorizing access to resources in the Jupyter Server.

        All authorizers used in Jupyter Server should inherit from
        AuthorizationManager and, at the very minimum, override and implement
        an `is_authorized` method with the following signature.

        The `is_authorized` method is called by the `@authorized` decorator in
        JupyterHandler. If it returns True, the incoming request to the server
        is accepted; if it returns False, the server returns a 403 (Forbidden) error code.
        """

        def is_authorized(
            self, handler: JupyterHandler, user: Any, action: str, resource: str
        ) -> bool:
            """A method to determine if `user` is authorized to perform `action`
            (read, write, or execute) on the `resource` type.

            Parameters
            ------------
            user : usually a dict or string
                A truthy model representing the authenticated user.
                A username string by default,
                but usually a dict when integrating with an auth provider.

            action : str
                the category of action for the current request: read, write, or execute.

            resource : str
                the type of resource (i.e. contents, kernels, files, etc.) the user is requesting.

            Returns True if user authorized to make request; otherwise, returns False.
            """
            return True  # implement your authorization logic here

The ``is_authorized()`` method will automatically be called whenever a handler is decorated with
``@authorized`` (from ``jupyter_server.auth``), similarly to the
``@authenticated`` decorator for authentication (from ``tornado.web``).


Kernel transport encryption
---------------------------

.. versionadded:: 2.20

By default, ZMQ sockets used to communicate with kernels (shell, IOPub, stdin,
control, heartbeat) are bound to TCP ports with no transport-level encryption.
Any process on the same host that can reach those ports can connect and read
messages, including all IOPub output.

`CurveZMQ <https://rfc.zeromq.org/spec/26/>`__ adds elliptic-curve
encryption and authentication directly at the ZMQ transport layer.
When enabled, the ``KernelManager`` generates a keypair, writes the keys into
the kernel's connection file, and configures all sockets as a CurveZMQ server.
Clients must present the correct server public key to connect; unauthenticated
connections are silently dropped before any data is delivered.

.. note::

    CurveZMQ is only available when pyzmq was compiled against a libzmq that
    includes libsodium. You can verify this with::

        python -c "import zmq; print(zmq.has('curve'))"

    If this prints ``False``, the ``transport_encryption`` setting has no
    effect and attempts to set it to ``'auto'`` or ``'required'`` will raise
    a configuration error.

The ``transport_encryption`` setting
*************************************

Transport encryption is controlled by the ``KernelManager.transport_encryption``
traitlet, which accepts three values:

``'disabled'`` (default)
    No CurveZMQ keys are generated. All kernel sockets are unencrypted.

``'auto'``
    Keys are generated **only when the kernelspec declares support** via
    ``metadata.supported_encryption: ['curve']``. Kernelspecs that do not
    declare this field are started without encryption, so the setting is safe
    to enable globally without breaking existing kernels.

``'required'``
    Keys are always generated. Startup fails with a ``RuntimeError`` if the
    kernelspec does not declare ``metadata.supported_encryption: ['curve']``,
    so kernels that have not been updated to handle the connection-file keys
    are never started unencrypted.

.. note::

    ``transport_encryption`` applies to both the ``tcp`` and ``ipc``
    transports. IPC sockets also rely on filesystem permissions for access
    control, but CurveZMQ can be layered on top for defense in depth.

To enable encryption globally for all kernels that support it, add the
following to your :file:`jupyter_server_config.py`:

.. sourcecode:: python

    c.KernelManager.transport_encryption = "auto"

To enforce encryption and prevent unencrypted kernels from starting:

.. sourcecode:: python

    c.KernelManager.transport_encryption = "required"

Kernelspec requirements
***********************

A kernel must declare CurveZMQ support in its :file:`kernel.json` before the
``KernelManager`` will provision keys for it:

.. sourcecode:: json

    {
        "argv": ["python", "-m", "ipykernel_launcher", "-f", "{connection_file}"],
        "display_name": "Python 3",
        "language": "python",
        "metadata": {
            "supported_encryption": ["curve"]
        }
    }

When ``transport_encryption`` is ``'auto'``, kernelspecs without this field are
started normally without encryption. When it is ``'required'``, their startup
is refused.

The kernel itself must read ``curve_publickey`` and ``curve_secretkey`` from
the connection file and apply them to its ZMQ sockets. Kernels based on
ipykernel 7.3 do this automatically when the fields are present.

.. note::

    When updating a previously installed kernel to a version that supports encryption
    you may need to re-install the kernelspec or manually add the ``supported_encryption``
    metadata field. If you subsequently decide to downgrade, you will need to
    remove this field as otherwise the kernel will silently fail to connect.


Security in notebook documents
==============================

As Jupyter Server become more popular for sharing and collaboration,
the potential for malicious people to attempt to exploit the notebook
for their nefarious purposes increases. IPython 2.0 introduced a
security model to prevent execution of untrusted code without explicit
user input.

The problem
-----------

The whole point of Jupyter is arbitrary code execution. We have no
desire to limit what can be done with a notebook, which would negatively
impact its utility.

Unlike other programs, a Jupyter notebook document includes output.
Unlike other documents, that output exists in a context that can execute
code (via Javascript).

The security problem we need to solve is that no code should execute
just because a user has **opened** a notebook that **they did not
write**. Like any other program, once a user decides to execute code in
a notebook, it is considered trusted, and should be allowed to do
anything.

Our security model
------------------

-  Untrusted HTML is always sanitized
-  Untrusted Javascript is never executed
-  HTML and Javascript in Markdown cells are never trusted
-  **Outputs** generated by the user are trusted
-  Any other HTML or Javascript (in Markdown cells, output generated by
   others) is never trusted
-  The central question of trust is "Did the current user do this?"

The details of trust
--------------------

When a notebook is executed and saved, a signature is computed from a
digest of the notebook's contents plus a secret key. This is stored in a
database, writable only by the current user. By default, this is located at::

    ~/.local/share/jupyter/nbsignatures.db  # Linux
    ~/Library/Jupyter/nbsignatures.db       # OS X
    %APPDATA%/jupyter/nbsignatures.db       # Windows

Each signature represents a series of outputs which were produced by code the
current user executed, and are therefore trusted.

When you open a notebook, the server computes its signature, and checks if it's
in the database. If a match is found, HTML and Javascript
output in the notebook will be trusted at load, otherwise it will be
untrusted.

Any output generated during an interactive session is trusted.

Updating trust
**************

A notebook's trust is updated when the notebook is saved. If there are
any untrusted outputs still in the notebook, the notebook will not be
trusted, and no signature will be stored. If all untrusted outputs have
been removed (either via ``Clear Output`` or re-execution), then the
notebook will become trusted.

While trust is updated per output, this is only for the duration of a
single session. A newly loaded notebook file is either trusted or not in its
entirety.

Explicit trust
**************

Sometimes re-executing a notebook to generate trusted output is not an
option, either because dependencies are unavailable, or it would take a
long time. Users can explicitly trust a notebook in two ways:

-  At the command-line, with::

    jupyter trust /path/to/notebook.ipynb

-  After loading the untrusted notebook, with ``File / Trust Notebook``

These two methods simply load the notebook, compute a new signature, and add
that signature to the user's database.

Content-Security-Policy for nbconvert
--------------------------------------

When notebooks are rendered via nbconvert (``/nbconvert/`` endpoints),
the server adds a ``sandbox allow-scripts`` directive to the
``Content-Security-Policy`` header by default. This confines any
JavaScript in the rendered output to a unique origin, preventing it
from interacting with the Jupyter server.

This behavior is controlled by :attr:`~jupyter_server.serverapp.ServerApp.nbconvert_csp_sandbox`:

.. sourcecode:: python

    # jupyter_server_config.py
    c.ServerApp.nbconvert_csp_sandbox = True  # default

Reporting security issues
-------------------------

If you find a security vulnerability in Jupyter, either a failure of the
code to properly implement the model described here, or a failure of the
model itself, please report it to security@jupyter.org.

Affected use cases
------------------

Some use cases that work in Jupyter 1.0 became less convenient in
2.0 as a result of the security changes. We do our best to minimize
these annoyances, but security is always at odds with convenience.

Javascript and CSS in Markdown cells
************************************

While never officially supported, it had become common practice to put
hidden Javascript or CSS styling in Markdown cells, so that they would
not be visible on the page. Since Markdown cells are now sanitized (by
`Google Caja <https://developers.google.com/caja>`__), all Javascript
(including click event handlers, etc.) and CSS will be stripped.

We plan to provide a mechanism for notebook themes, but in the meantime
styling the notebook can only be done via either ``custom.css`` or CSS
in HTML output. The latter only have an effect if the notebook is
trusted, because otherwise the output will be sanitized just like
Markdown.

Collaboration
*************

When collaborating on a notebook, people probably want to see the
outputs produced by their colleagues' most recent executions. Since each
collaborator's key will differ, this will result in each share starting
in an untrusted state. There are three basic approaches to this:

-  re-run notebooks when you get them (not always viable)
-  explicitly trust notebooks via ``jupyter trust`` or the notebook menu
   (annoying, but easy)
-  share a notebook signatures database, and use configuration dedicated to the
   collaboration while working on the project.

To share a signatures database among users, you can configure:

.. code-block:: python

    c.NotebookNotary.data_dir = "/path/to/signature_dir"

to specify a non-default path to the SQLite database (of notebook hashes,
essentially).
