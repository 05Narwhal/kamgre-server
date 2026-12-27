"""Sends every request that would leave the machine to the replay server, with the address it was meant for.

The test copy's network has only loopback, so this is not what keeps it cut off: it is what lets the server's code
run unchanged and still get answers. Anything that goes around these three libraries simply fails to connect.
"""
import urllib.request
from urllib.parse import urlsplit

HEADER = 'X-Testcopy-Url'
LOCAL = ('127.0.0.1', 'localhost', '::1')


def outside(url: str) -> bool:
    parts = urlsplit(str(url))
    return parts.scheme in ('http', 'https') and parts.hostname not in LOCAL


def install(replay: str):
    _requests(replay.rstrip('/') + '/')
    _urllib(replay.rstrip('/') + '/')
    _httpx(replay.rstrip('/') + '/')


def _requests(replay):
    from requests.adapters import HTTPAdapter
    original = HTTPAdapter.send

    def send(self, request, **kwargs):
        if not outside(request.url):
            return original(self, request, **kwargs)
        rerouted = request.copy()
        rerouted.url = replay
        rerouted.headers.pop('Host', None)
        rerouted.headers[HEADER] = request.url
        kwargs['proxies'] = {}
        response = original(self, rerouted, **kwargs)
        response.url, response.request = request.url, request  # redirects resolve against the real address
        return response

    HTTPAdapter.send = send


def _urllib(replay):
    original = urllib.request.OpenerDirector.open

    def open_(self, fullurl, data=None, *args, **kwargs):
        request = fullurl if isinstance(fullurl, urllib.request.Request) else urllib.request.Request(fullurl)
        if not outside(request.full_url):
            return original(self, fullurl, data, *args, **kwargs)
        address = request.full_url
        rerouted = urllib.request.Request(replay, data=data if data is not None else request.data,
                                          headers=dict(request.header_items()), method=request.get_method())
        rerouted.remove_header('Host')
        rerouted.add_header(HEADER, address)
        response = original(self, rerouted, None, *args, **kwargs)
        response.url = address
        return response

    urllib.request.OpenerDirector.open = open_


def _httpx(replay):
    try:
        import httpx
    except ImportError:
        return

    def reroute(request, body):
        headers = [(k, v) for k, v in request.headers.raw if k.lower() != b'host']
        headers.append((HEADER.encode(), str(request.url).encode()))
        return httpx.Request(request.method, replay, headers=headers, content=body, extensions=request.extensions)

    send, send_async = httpx.HTTPTransport.handle_request, httpx.AsyncHTTPTransport.handle_async_request

    def handle(self, request):
        if outside(request.url):
            request = reroute(request, request.read())
        return send(self, request)

    async def handle_async(self, request):
        if outside(request.url):
            request = reroute(request, await request.aread())
        return await send_async(self, request)

    httpx.HTTPTransport.handle_request = handle
    httpx.AsyncHTTPTransport.handle_async_request = handle_async
