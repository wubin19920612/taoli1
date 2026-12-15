"""Optional authenticated loopback/bridge HTTP reader, isolated from execution."""
from concurrent.futures import ThreadPoolExecutor
import errno
import re
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from socketserver import TCPServer
import threading
from urllib.parse import parse_qs, urlsplit

from .api_data import JournalView, query_options
from ._parse import strict_object
from .security import REDACTOR, Redactor
from .management import Management, READS, WriteConflict, write_route
from .manual_open import ManualOpenError, ManualOpenService


PORT = 8795
HOSTS = ('127.0.0.1', '172.18.0.1')
ENDPOINTS = {f'/api/v1/{name}': name for name in ('summary', 'positions', 'trades', 'stats', 'remote-positions')}
ENDPOINTS.update({f'/api/v1/{name}': name for name in READS})


def reject_constant(value):
    raise ValueError('nonfinite_json')


def parse_bind(value):
    if value is None:
        return [(host, PORT) for host in HOSTS]
    result = []
    for item in value.split(','):
        host, sep, port = item.strip().partition(':')
        if host not in HOSTS or (sep and port != str(PORT)):
            raise ValueError('invalid_api_bind')
        address = (host, PORT)
        if address not in result:
            result.append(address)
    return result


def _log(logger, kind, **fields):
    if logger:
        try:
            logger(kind, **fields)
        except BaseException:
            pass  # Optional diagnostics must never propagate into execution.


class _BoundedServer(HTTPServer):
    allow_reuse_address = False
    request_queue_size = 8
    timeout = .2

    def __init__(self, *args, **kwargs):
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix='exec-http')
        self.capacity = threading.BoundedSemaphore(8)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        # Apply backpressure before enqueueing sockets in the executor.
        while not self.service.stopped.is_set():
            if self.capacity.acquire(timeout=.05):
                try:
                    self.pool.submit(self._handle, request, client_address)
                except RuntimeError:
                    self.capacity.release()
                    self.shutdown_request(request)
                return
        self.shutdown_request(request)

    def _handle(self, request, address):
        try:
            self.finish_request(request, address)
        except Exception:
            self.handle_error(request, address)
        finally:
            self.capacity.release()
            self.shutdown_request(request)

    def server_close(self):
        super().server_close()
        self.pool.shutdown(wait=False)

    def server_bind(self):
        # HTTPServer.server_bind calls getfqdn (reverse DNS). Bind numeric IPs
        # directly so this read-only service never initiates a DNS/network lookup.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(2)
        return sock, address

    def handle_error(self, request, client_address):
        self.service.log('api_request_failed')  # Never print exception/headers/path.


_Server = _BoundedServer
MANUAL = '/api/v1/manual-open/'
SLOW_READS = frozenset({'universe', 'mappings', 'config/audit'})


class _Handler(BaseHTTPRequestHandler):
    server_version = 'crossex-readonly'
    sys_version = ''

    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        # The stdlib HTML error page reflects untrusted paths and request lines.
        self.reply(code, {'error': 'invalid_request'})

    def reply(self, status, value, *, preencoded=False):
        self.close_connection = True
        # Closing with an unread small body can reset the connection on Windows,
        # losing a 401/403 response. Drain only a bounded, explicitly framed body;
        # the accepted socket retains its two-second timeout.
        if not getattr(self, '_body_read', False):
            lengths = self.headers.get_all('Content-Length', []) if getattr(self, 'headers', None) else []
            if (len(lengths) == 1 and lengths[0].isascii() and lengths[0].isdecimal()
                    and len(lengths[0]) <= 5 and 0 < int(lengths[0]) <= 8193
                    and not self.headers.get('Transfer-Encoding')):
                self._body_read = True
                try:
                    self.rfile.read(int(lengths[0]))
                except OSError:
                    pass
        body = value if preencoded else json.dumps(
            self.server.service.clean(value), ensure_ascii=True,
            separators=(',', ':'), allow_nan=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        if status == 405:
            self.send_header('Allow', 'GET')
        self.end_headers()
        if getattr(self, 'command', None) != 'HEAD':
            self.wfile.write(body)

    def __getattr__(self, name):
        # Even unknown HTTP verbs go through authentication and return 405.
        if name.startswith('do_'):
            return self.dispatch
        raise AttributeError(name)

    def dispatch(self):
        service = self.server.service
        tokens = self.headers.get_all('X-Api-Token', [])
        token = tokens[0] if len(tokens) == 1 else ''
        authenticated = hmac.compare_digest(token.encode('utf-8'), service.token)
        admin = bool(service.admin_token) and hmac.compare_digest(token.encode('utf-8'), service.admin_token)
        if not authenticated and not admin:
            return self.reply(401, {'error': 'unauthorized'})
        if len(self.path) > 2048 or self.headers.get('Transfer-Encoding'):
            return self.reply(400, {'error': 'invalid_request'})
        parsing_body = False
        try:
            url = urlsplit(self.path)
            if url.scheme or url.netloc or url.fragment:
                raise ValueError('invalid_request')
            endpoint = ENDPOINTS.get(url.path)
            route = write_route(self.command, url.path)
            manual = url.path.startswith(MANUAL)
            if manual:
                suffix = url.path[len(MANUAL):]
                if self.command == 'POST' and suffix in ('preflight', 'requests'):
                    route = ('manual-open', suffix)
                elif suffix == 'candidates' or re.fullmatch('requests/[0-9a-f]{32}', suffix):
                    endpoint = suffix
            if self.command != 'GET' and route is None:
                return self.reply(405, {'error': 'method_not_allowed'})
            if route is not None and not admin:
                return self.reply(403, {'error': 'admin_required'})
            if endpoint is None and route is None:
                return self.reply(404, {'error': 'not_found'})
            # Python 3.10 strict parsing rejects an empty query string.
            values = (parse_qs(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=4)
                      if url.query else {})
            if any(len(v) != 1 for v in values.values()):
                raise ValueError('invalid_request')
            query = {k: v[0] for k, v in values.items()}
            if endpoint != 'candidates':
                query_options(endpoint, query)
            parsing_body = True
            lengths = self.headers.get_all('Content-Length', [])
            if len(lengths) > 1:
                raise ValueError('invalid_body')
            length = lengths[0] if lengths else '0'
            if not length.isascii() or not length.isdecimal() or len(length) > 5:
                raise ValueError('invalid_body')
            length = int(length)
            if route is not None:
                if not 0 < length <= 8192 or self.headers.get('Content-Type') != 'application/json':
                    raise ValueError('invalid_body')
                self._body_read = True
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError('invalid_body')
                body = json.loads(raw.decode('utf-8'), object_pairs_hook=strict_object, parse_constant=reject_constant)
                if not isinstance(body, dict):
                    raise ValueError('invalid_body')
            elif length:
                raise ValueError('invalid_body')
        except (ValueError, TypeError, OverflowError, OSError, RecursionError):
            if self.path.startswith(MANUAL) and parsing_body:
                return self.reply(400, {'error': 'invalid_body'})
            return self.reply(400, {'error': 'invalid_query'})
        slot = (service.admin_write_slot if route
                else service.manual_read_slot if manual
                else service.history_read_slot if endpoint in ('trades', 'stats')
                else service.catalog_read_slot if endpoint in SLOW_READS
                else service.monitor_read_slot)
        if not slot.acquire(timeout=1.0 if manual or route else 1.8):
            return self.reply(503, {'error': 'busy' if manual or route else 'temporarily_unavailable'})
        try:
            status = 200
            try:
                if manual:
                    handler = service.manual_open_service
                    if route:
                        def single(name):
                            headers = self.headers.get_all(name, [])
                            return headers[0] if len(headers) == 1 else None
                        bindings = dict(idempotency_key=single('Idempotency-Key'),
                                        actor_scope_hash=single('X-Live-Exec-Actor-Hash'),
                                        session_binding_hash=single('X-Live-Exec-Session-Hash'))
                        if suffix == 'preflight':
                            status, value = 202, handler.start_preflight(body, **bindings)
                        else:
                            status, value = handler.accept_request(body, **bindings)
                    elif endpoint == 'candidates':
                        value = handler.list_candidates(query)
                    else:
                        value = handler.get_status(endpoint.split('/')[1])
                        if value is None:
                            return self.reply(404, {'error': 'request_not_found'})
                elif route is not None:
                    try:
                        value = service.management.write(route, body)
                        if route[0] == 'positions' and route[-1] == 'close':
                            status = 202
                    except WriteConflict as error:
                        return self.reply(409, service.clean(error.response))
                    except KeyError as error:
                        if (route[0] == 'positions' and len(route) == 3 and route[2] == 'close'
                                and error.args == ('pair_not_found',)):
                            return self.reply(404, {'error': 'pair_not_found'})
                        raise
                    except ValueError as error:
                        if route[0]=='external-positions':
                            from .external import REFUSALS
                            if str(error) in REFUSALS:
                                return self.reply(409,{'error':str(error)})
                        if route==('equity','rebaseline'):
                            from .equity import ADMIN_REFUSALS
                            if str(error) in ADMIN_REFUSALS:
                                return self.reply(409,{'error':str(error)})
                        if route[0]=='positions' and len(route)==3 and route[2]=='close':
                            from .engine import MANUAL_CLOSE_REFUSALS
                            if str(error) in MANUAL_CLOSE_REFUSALS:
                                return self.reply(409,{'error':str(error)})
                        return self.reply(400, {'error': 'invalid_update'})
                elif endpoint in READS:
                    value = service.management.get(endpoint)
                else:
                    value = service.view.get(endpoint, query)
                # Serialize once inside the exception boundary: nonfinite/corrupt DB rows
                # and redaction failures must never leak a traceback or a partial body.
                encoded = json.dumps(service.clean(value), ensure_ascii=True,
                                     separators=(',', ':'), allow_nan=False).encode('utf-8')
            except ManualOpenError as error:
                result = dict(error=error.code)
                if error.blocking_codes is not None:
                    result['blocking_codes'] = error.blocking_codes
                return self.reply(error.status, result)
            except BaseException:
                service.log('api_read_failed')
                return self.reply(503, {'error': 'temporarily_unavailable'})
            return self.reply(status, encoded, preencoded=True)
        finally:
            slot.release()


class APIService:
    def __init__(self, config, path, logger, equity_admin=None, external_admin=None, wake_hub=None, close_admin=None,
                 manual_open_service=None):
        self.token = config['CROSSEX_EXEC_API_TOKEN'].encode('utf-8')
        self.admin_token = config.get('CROSSEX_EXEC_ADMIN_TOKEN', '').encode('utf-8')
        if self.admin_token and hmac.compare_digest(self.admin_token, self.token):
            raise ValueError('admin_token_must_differ')
        self.bind = parse_bind(config.get('CROSSEX_EXEC_API_BIND'))
        self.view = JournalView(path, config)
        self.management = Management(path,equity_admin,external_admin,stop_file=self.view.stop_file,
                                     env_mode=config.get('CROSSEX_PHASE3_MODE'), wake_hub=wake_hub, config=config,
                                     close_admin=close_admin)
        self.logger = logger
        self.redactor = Redactor()
        self.redactor.register(*(v for k, v in config.items()
                                 if any(s in k for s in ('KEY', 'SECRET', 'PASSPHRASE', 'TOKEN'))))
        self.monitor_read_slot = threading.BoundedSemaphore(1)
        self.read_slot = self.monitor_read_slot
        self.history_read_slot = threading.BoundedSemaphore(1)
        self.catalog_read_slot = threading.BoundedSemaphore(1)
        self.manual_read_slot = threading.BoundedSemaphore(1)
        self.admin_write_slot = threading.BoundedSemaphore(1)
        self.manual_open_service = manual_open_service or ManualOpenService(
            path, config, stop_file=self.view.stop_file, wake_hub=wake_hub)
        self.stopped, self.ready = threading.Event(), threading.Event()
        self.servers, self.addresses, self.threads = [], [], []
        self.lock = threading.Lock()

    def clean(self, value):
        # Projection fixes all output keys; also redact registered credential/signature
        # values if they ever occur in an otherwise public identifier.
        return self.redactor.clean(REDACTOR.clean(value))

    def log(self, kind, **fields):
        _log(self.logger, kind, **fields)

    def start(self):
        thread = threading.Thread(target=self._start, name='exec-api-start', daemon=True)
        self.threads.append(thread)
        thread.start()

    def _start(self):
        try:
            for address in self.bind:
                if self.stopped.is_set():
                    break
                try:
                    server = _Server(address, _Handler)
                    server.service = self
                except OSError as error:
                    unavailable = error.errno == errno.EADDRNOTAVAIL or getattr(error, 'winerror', None) == 10049
                    self.log('api_bind_unavailable' if unavailable else 'api_bind_failed', host=address[0], port=PORT)
                    continue
                except BaseException:
                    self.log('api_bind_failed', host=address[0], port=PORT)
                    continue
                with self.lock:
                    if self.stopped.is_set():
                        server.server_close()
                        break
                    self.servers.append(server)
                    self.addresses.append(server.server_address)
                    thread = threading.Thread(target=self._serve, args=(server,),
                                              name='exec-api-'+address[0], daemon=True)
                    self.threads.append(thread)
                    thread.start()
                self.log('api_listening', host=address[0], port=PORT)
        except BaseException:
            self.log('api_start_failed')
        finally:
            self.ready.set()

    def _serve(self, server):
        try:
            while not self.stopped.is_set():
                server.handle_request()
        except BaseException:
            if not self.stopped.is_set():
                self.log('api_thread_failed')
        finally:
            server.server_close()

    def close(self):
        # No join/shutdown waiting on API I/O in the trading coordinator.
        try:
            self.stopped.set()
            with self.lock:
                for server in self.servers:
                    try:
                        server.server_close()
                    except BaseException:
                        pass
        except BaseException:
            self.log('api_close_failed')


def start_api(config, path, *, logger=None, equity_admin=None, external_admin=None, wake_hub=None, close_admin=None,
              manual_open_service=None):
    token = config.get('CROSSEX_EXEC_API_TOKEN', '')
    if not token.strip():
        _log(logger, 'api_disabled_no_token')
        return None
    service = None
    try:
        service = APIService(config, path, logger,equity_admin,external_admin, wake_hub, close_admin=close_admin,
                             manual_open_service=manual_open_service)
        service.start()
        return service
    except BaseException:
        if service is not None:
            service.close()
        _log(logger, 'api_start_failed')
        return None
