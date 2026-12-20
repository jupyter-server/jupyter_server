"""API Handlers for nbconvert."""

import json

from tornado import web

from jupyter_server.auth.decorator import authorized

from ...base.handlers import APIHandler
from ...nbconvert import _run_exporter_lookup

AUTH_RESOURCE = "nbconvert"


class NbconvertRootHandler(APIHandler):
    """The nbconvert root API handler."""

    auth_resource = AUTH_RESOURCE

    @web.authenticated
    @authorized
    async def get(self):
        """Get the list of nbconvert exporters."""
        formats = await _run_exporter_lookup(self._get_formats)
        if formats is None:
            self.log.debug("nbconvert is not installed; no export formats available")
            formats = {}
        self.finish(json.dumps(formats))

    @staticmethod
    def _get_formats():
        try:
            from nbconvert.exporters import base
        except ModuleNotFoundError as e:
            if e.name != "nbconvert":
                raise web.HTTPError(500, "Could not import nbconvert: %s" % e) from e
            return None
        except ImportError as e:
            raise web.HTTPError(500, "Could not import nbconvert: %s" % e) from e
        res = {}
        for exporter_name in base.get_export_names():
            try:
                exporter_class = base.get_exporter(exporter_name)
            except ValueError:
                # I think the only way this will happen is if the entrypoint
                # is uninstalled while this method is running
                continue
            # XXX: According to the docs, it looks like this should be set to None
            # if the exporter shouldn't be exposed to the front-end and a friendly
            # name if it should. However, none of the built-in exports have it defined.
            # if not exporter_class.export_from_notebook:
            #    continue
            res[exporter_name] = {
                "output_mimetype": exporter_class.output_mimetype,
            }

        return res


default_handlers = [
    (r"/api/nbconvert", NbconvertRootHandler),
]
