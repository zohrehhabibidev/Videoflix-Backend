"""Retain account POST policies and narrow catalog/activation GET policies."""

import re

from corsheaders.middleware import CorsMiddleware


ACTIVATION_PATH = r"/api/activate/[^/]+/[^/]+/"


class AccountCorsMiddleware(CorsMiddleware):
    def add_response_headers(self, request, response):
        response = super().add_response_headers(request, response)
        if ((re.fullmatch(ACTIVATION_PATH, request.path_info)
             or request.path_info == "/api/video/")
                and "Access-Control-Allow-Methods" in response):
            response["Access-Control-Allow-Methods"] = "GET, OPTIONS"
        return response
