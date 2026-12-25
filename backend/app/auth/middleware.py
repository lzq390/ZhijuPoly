from __future__ import annotations

import asyncio
from concurrent.futures import Future
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic
import hmac
import logging
import ipaddress
import re
from urllib.parse import urlsplit

import anyio
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.exceptions import HTTPException

from .context import user_context, service_context
from .policy import SIMULATION_CHECKOUT_PATHS, route_policy
from .service import csrf_token

logger = logging.getLogger(__name__)


def _http_entry_origin(raw_headers):
    """Use the actual Host, including a tunnel's port, never forwarded headers."""
    hosts = [value for name, value in raw_headers if name.lower() == b'host']
    if len(hosts) != 1:
        return None
    try:
        host = hosts[0].decode('ascii')
        if not re.fullmatch(r'(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?', host):
            return None
        origin = 'http://' + host
        parsed = urlsplit(origin)
        if not parsed.hostname or parsed.port == 0:
            return None
    except (UnicodeDecodeError, ValueError):
        return None
    return origin.encode('ascii')


@dataclass
class _ReadinessCheck:
    finished: Future[bool] = field(default_factory=Future)
    followers: int = 0


class AuthenticationMiddleware:
    """Runs before routing/body parsing; credentials never come from request data."""
    def __init__(self, app, auth_service):
        self.app, self.auth = app, auth_service
        self._ready = False
        self._readiness_lock = Lock()
        self._readiness_check: _ReadinessCheck | None = None

    async def _ensure_application_ready(self):
        # Only the schema/privilege preflight is shared. Each request resolves its own session and rights.
        # Requests to one ASGI app can run on different threads and event loops.
        # Hold the lock only while joining or publishing a check, never during I/O.
        with self._readiness_lock:
            if self._ready:
                return
            check = self._readiness_check
            leader = check is None
            if leader:
                check = self._readiness_check = _ReadinessCheck()
            else:
                check.followers += 1
        if not leader:
            # Each loop has its own waiter. A cancelled request cannot cancel the shared result.
            if not await asyncio.shield(asyncio.wrap_future(check.finished)):
                raise RuntimeError("Application isolation preflight failed")
            return
        started = monotonic()
        succeeded = False
        try:
            await anyio.to_thread.run_sync(self.auth.assert_application_ready)
            succeeded = True
        finally:
            with self._readiness_lock:
                self._ready = succeeded
                self._readiness_check = None
            check.finished.set_result(succeeded)
            logging.getLogger("uvicorn.error").info("isolation_preflight success=%s followers=%d elapsed_ms=%.1f",
                succeeded, check.followers, (monotonic() - started) * 1000)

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        path, method = scope['path'], scope['method']
        policy = route_policy(path, method)
        if method == 'OPTIONS':
            return await self.app(scope, receive, send)
        if policy == 'payment_webhook':
            # Exact provider endpoints authenticate their raw body cryptographically.
            # They carry no browser session and still pass through drain admission.
            scope.setdefault('state', {})['auth_session'] = None
            scope['state']['auth_token'] = None
            return await self.app(scope, receive, send)
        if policy == 'internal':
            if path.startswith(('/internal/monomer-dft/', '/internal/polymer-md/')):
                token_setting = 'polymer_md_start_authorization_token' if path.startswith('/internal/polymer-md/') else 'monomer_dft_start_authorization_token'
                expected = getattr(scope['app'].state.settings,token_setting,'')
                supplied = Headers(scope=scope).get('authorization','')
                if not expected or not hmac.compare_digest(supplied.encode('utf-8'),('Bearer '+expected).encode('utf-8')):
                    return await JSONResponse({'detail':'内部服务身份未获授权。'},status_code=403)(scope,receive,send)
            else:
                # Other existing maintenance endpoints are direct loopback only.
                peer = (scope.get('client') or ('',0))[0]
                try:
                    local = ipaddress.ip_address(peer).is_loopback
                except ValueError:
                    local = False
                names = {name.lower() for name,_value in scope.get('headers',())}
                forwarded = {b'forwarded',b'x-forwarded-for',b'x-forwarded-host',b'x-forwarded-proto',b'x-real-ip'}
                if not local or names & forwarded:
                    return await JSONResponse({'detail':'内部运维接口仅允许直接 loopback 访问。'},status_code=403)(scope,receive,send)
            with service_context(self.auth.settings):
                return await self.app(scope, receive, send)
        headers = Headers(scope=scope)

        async def reject(status, message, code):
            await JSONResponse({'detail': message, 'code': code}, status_code=status,
                               headers={'Cache-Control': 'private, no-store'})(scope, receive, send)

        trusted_origin = headers.get('origin') in self.auth.settings.allowed_origins
        http_dev = getattr(self.auth.settings, 'dev9001_http', False) is True
        if http_dev:
            from .openscience_dev9001 import dev9001_origins

            if (not dev9001_origins(Request(scope), self.auth.settings)
                    or headers.getlist('sec-fetch-site') not in ([], ['same-origin'], ['none'])
                    or any(len(headers.getlist(name)) > 1 for name in ('x-session-context', 'x-csrf-token'))):
                return await reject(403, '请求来源未获授权。', 'untrusted_origin')
            # Cookies for the same IP are shared across ports. Ignore unrelated
            # cookies and reject ambiguous names instead of picking one value.
            token = None
            for header in headers.getlist('cookie'):
                for part in header.split(';'):
                    name, _, value = part.strip().partition('=')
                    if name.strip() == self.auth.settings.cookie_name:
                        if token is not None or name != name.strip() or not re.fullmatch(r'[a-zA-Z0-9_-]{43}', value):
                            return await reject(400, '请求凭据格式无效。', 'invalid_session_cookie')
                        token = value
        elif (getattr(self.auth.settings, 'production_http_enabled', False)
                or getattr(self.auth.settings, 'development_http_enabled', False)) and path != '/health':
            # Network access remains governed by the ingress firewall. HTTP
            # forwarding can change the browser-facing host/port; bind writes
            # to that actual entry in production and ordinary development.
            raw_headers = scope.get('headers', ())
            entry_origin = _http_entry_origin(raw_headers)
            if entry_origin is None:
                return await reject(403, '请求入口格式无效。', 'invalid_host')
            origins = [value for name, value in raw_headers if name.lower() == b'origin']
            trusted_origin = origins == [entry_origin]
            if method not in {'GET', 'HEAD', 'OPTIONS'} and not trusted_origin:
                return await reject(403, '请求来源未获授权。', 'untrusted_origin')

        if policy == 'public' and method not in {'GET','HEAD','OPTIONS'} and not trusted_origin:
            return await reject(403, '请求来源未获授权。', 'untrusted_origin')
        # Mobile checkout authenticates only its short-lived order capability.
        # Ignore ambient cookies, so preview cannot touch a login session.
        if path in SIMULATION_CHECKOUT_PATHS:
            token = None
        elif not http_dev:
            token = Request(scope).cookies.get(self.auth.settings.cookie_name)
        try:
            session = await anyio.to_thread.run_sync(self.auth.resolve, token)
        except Exception:
            logger.warning('Authentication backend unavailable', exc_info=False)
            return await reject(503, '认证服务暂不可用。', 'authentication_unavailable')
        if policy != 'public':
            if session is None:
                return await reject(401, '请先登录。', 'authentication_required')
            if method not in {'GET','HEAD','OPTIONS'} and not trusted_origin:
                return await reject(403, '请求来源未获授权。', 'untrusted_origin')
            if policy == 'operations':
                return await reject(403, '此操作仅供运维使用。', 'operation_forbidden')
            if policy.startswith('capability:'):
                from .acceptance import entry_matches
                acceptance = getattr(self.auth.settings, 'isolated_acceptance_policy', None)
                if (acceptance is None or not entry_matches(scope, self.auth.settings)
                        or not acceptance.allows(str(session['user_id']), policy.split(':', 1)[1])):
                    return await reject(403, '此操作仅供运维使用。', 'operation_forbidden')
                repository = getattr(scope['app'].state, 'entitlement_repository', None)
                if repository is not None:
                    def member_capability():
                        with user_context(self.auth.identity(session), self.auth.settings):
                            return repository.resolve_access_tier(owner_user_id=str(session['user_id'])) == 'member'
                    try:
                        member = await anyio.to_thread.run_sync(member_capability)
                    except Exception:
                        return await reject(503, 'Acceptance capability readiness unavailable', 'capability_unavailable')
                    if not member:
                        return await reject(403, 'Acceptance capability requires the native member tier', 'capability_forbidden')

            session_context = headers.get('x-session-context')
            # Native PDF viewers and downloads cannot attach application
            # headers. Bind only this authenticated file route to the page's
            # session context; a supplied header always takes precedence.
            if ('x-session-context' not in headers and method in {'GET', 'HEAD'}
                    and re.fullmatch(r'/api/v1/knowledge/literature/[^/]+/files/[^/]+/content', path)):
                contexts = Request(scope).query_params.getlist('session_context')
                session_context = contexts[0] if len(contexts) == 1 else None
            if session_context != str(session['session_id']):
                return await reject(409, '页面身份已变化，请重新确认登录状态。', 'session_context_mismatch')
            if method not in {'GET','HEAD','OPTIONS'} and not hmac.compare_digest(headers.get('x-csrf-token', '').encode('utf-8'), csrf_token(token).encode('ascii')):
                return await reject(403, '会话校验失败。', 'csrf_mismatch')
            if not path.startswith('/api/v1/auth/'):
                if session['must_change_password']:
                    return await reject(403, '请先修改初始密码。', 'password_change_required')
                if not self._ready:
                    try:
                        await self._ensure_application_ready()
                    except Exception:
                        logger.warning('Private API is closed: isolation preflight failed', exc_info=False)
                        return await reject(503, '用户隔离数据库尚未准备好。', 'isolation_not_ready')
        scope.setdefault('state', {})['auth_session'] = session
        scope['state']['auth_token'] = token
        if (path.startswith(('/api/v1/auth/', '/api/v1/structure-library/')) or path in SIMULATION_CHECKOUT_PATHS) and method not in {'GET','HEAD','OPTIONS'}:
            original_receive = receive
            received_bytes = 0
            async def bounded_auth_receive():
                nonlocal received_bytes
                message = await original_receive()
                received_bytes += len(message.get('body',b''))
                limit = (1024 if path in SIMULATION_CHECKOUT_PATHS else
                         2 * 1024 * 1024 if path.startswith('/api/v1/structure-library/') else 8192)
                if received_bytes > limit:
                    raise HTTPException(413,'Request body is too large')
                return message
            receive = bounded_auth_receive
        started = False
        streaming = False
        completed = False
        delivery_revoked = False
        send_lock = anyio.Lock()

        async def private_send(message):
            nonlocal started, streaming, completed
            async with send_lock:
                if delivery_revoked:
                    return
                if message['type'] == 'http.response.start':
                    started = True
                    response_headers = [(k,v) for k,v in message.get('headers', []) if k.lower() != b'cache-control']
                    response_headers += [(b'cache-control', b'private, no-store'), (b'vary', b'Cookie, X-Session-Context')]
                    message['headers'] = response_headers
                    streaming = any(k.lower() == b'content-type' and b'text/event-stream' in v for k,v in response_headers)
                elif message['type'] == 'http.response.body' and not message.get('more_body', False):
                    completed = True
                await send(message)

        async def run():
            # SSE revocation stops delivery, never releases the executor's lease.
            async with anyio.create_task_group() as group:
                async def watch_session():
                    nonlocal delivery_revoked, completed
                    while True:
                        await anyio.sleep(5)
                        if not streaming or completed:
                            continue
                        try:
                            active = await anyio.to_thread.run_sync(self.auth.resolve, token)
                        except Exception:
                            active = None
                        if not active or str(active['session_id']) != str(session['session_id']):
                            delivery_revoked = True
                            async with send_lock:
                                if started and not completed:
                                    await send({'type': 'http.response.body', 'body': b'', 'more_body': False})
                                    completed = True
                            group.cancel_scope.cancel()
                            return
                if session:
                    group.start_soon(watch_session)
                try:
                    await self.app(scope, receive, private_send)
                finally:
                    group.cancel_scope.cancel()

        if session:
            with user_context(self.auth.identity(session), self.auth.settings):
                return await run()
        return await run()
