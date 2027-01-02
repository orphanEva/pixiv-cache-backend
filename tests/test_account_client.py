import html
import json

import httpx
import pytest

from app.clients.pixiv_web_client import PixivWebClient, _web_identity_from_html
from app.clients.pixivpy_client import PixivPyClient
from app.core.errors import PixivAuthError


class Limiter:
    def __init__(self):
        self.penalties = []
        self.waits = 0
    async def wait(self):
        self.waits += 1
    async def penalize(self, retry_after=None):
        self.penalties.append(retry_after)


def identity_page(user_id='42', token='csrf-one', layout='next'):
    if layout == 'legacy':
        data = {'userData': {'id': user_id}, 'token': token}
        return f'<meta id="meta-global-data" content="{html.escape(json.dumps(data), quote=True)}">'
    if layout == 'vue':
        data = {'pixiv.user.id': user_id, 'pixiv.context.postKey': token}
        return f'<meta id="init-config" content="{html.escape(json.dumps(data), quote=True)}">'
    state = {'userData': {'self': {'id': user_id}}, 'api': {'token': token}}
    data = {'props': {'pageProps': {'serverSerializedPreloadedState': json.dumps(state)}}}
    return '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(data) + '</script>'


@pytest.mark.parametrize('layout', ['legacy', 'vue', 'next'])
def test_identity_and_csrf_from_supported_server_bootstraps(layout):
    assert _web_identity_from_html(identity_page(layout=layout)) == ('42', 'csrf-one')


def test_identity_parser_rejects_other_profile_ids_and_ambiguous_sessions():
    with pytest.raises(PixivAuthError):
        _web_identity_from_html('<a href="/users/42">someone</a>')
    with pytest.raises(PixivAuthError):
        _web_identity_from_html(identity_page('42') + identity_page('99', layout='legacy'))


@pytest.mark.asyncio
async def test_identity_login_redirect_is_auth_failure_without_following_redirect():
    seen = []
    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(302, headers={'Location': 'https://accounts.pixiv.net/login'})
    client = PixivWebClient('PHPSESSID=42_stale', rate_limiter=Limiter(), transport=httpx.MockTransport(handler))
    with pytest.raises(PixivAuthError):
        await client.get_session_identity()
    assert seen == ['/settings/account']


@pytest.mark.asyncio
async def test_cookie_change_invalidates_identity_and_csrf_cache():
    def handler(request):
        account = '42' if request.headers['Cookie'] == 'PHPSESSID=old' else '99'
        return httpx.Response(200, text=identity_page(account, token='token-' + account))
    client = PixivWebClient('PHPSESSID=old', rate_limiter=Limiter(), transport=httpx.MockTransport(handler))
    assert await client.get_session_identity() == {'user_id': '42'}
    client.set_cookie('PHPSESSID=new')
    assert await client.get_session_identity() == {'user_id': '99'}


@pytest.mark.asyncio
async def test_account_identity_force_does_not_force_oauth_refresh(monkeypatch):
    client = PixivPyClient(rate_limiter=Limiter())
    client.api.user_id = 42
    client._next_auth_at = 10**12
    def forbidden(**kwargs):
        pytest.fail('identity checks must not re-login every item')
    monkeypatch.setattr(client.api, 'auth', forbidden)
    client.web = PixivWebClient('PHPSESSID=test', rate_limiter=Limiter(),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=identity_page())))
    assert await client.get_account_identity(force=True) == {
        'user_id': '42', 'app_user_id': '42', 'web_user_id': '42', 'same_account': True}


@pytest.mark.parametrize('method,url,data',[
    ('POST','https://app-api.pixiv.net/v2/illust/bookmark/add',{'illust_id':17}),
    ('POST','https://app-api.pixiv.net/v1/user/follow/add',{'user_id':42}),
    ('DELETE','https://app-api.pixiv.net/v1/illust/bookmark/delete',{}),
    ('POST','https://oauth.secure.pixiv.net/auth/token',{'grant_type':'password','password':'secret'}),
    ('POST','https://example.invalid/auth/token',{'grant_type':'refresh_token','refresh_token':'secret'}),
])
def test_app_transport_denies_mutation_before_network(monkeypatch,method,url,data):
    client=PixivPyClient(rate_limiter=Limiter())
    def forbidden(*args,**kwargs):
        pytest.fail('A prohibited request reached the transport')
    for name in ('post','get','delete'):
        monkeypatch.setattr(client.api.requests,name,forbidden)
    with pytest.raises(PixivAuthError,match='read-only'):
        client.api.requests_call(method,url,data=data)
    assert not hasattr(client,'ensure_bookmarked')
    assert not hasattr(client,'ensure_series_followed')
    client.api.requests.close()


def test_app_transport_permits_token_refresh_only(monkeypatch):
    import requests
    client=PixivPyClient(rate_limiter=Limiter())
    called=[]
    def post(url,**kwargs):
        called.append((url,kwargs['data']['grant_type']))
        response=requests.Response()
        response.status_code=200
        return response
    monkeypatch.setattr(client.api.requests,'post',post)
    response=client.api.requests_call('POST','https://oauth.secure.pixiv.net/auth/token',
                                      data={'grant_type':'refresh_token','refresh_token':'offline-token'})
    assert response.status_code==200
    assert called==[('https://oauth.secure.pixiv.net/auth/token','refresh_token')]
    client.api.requests.close()


@pytest.mark.asyncio
async def test_web_identity_read_never_posts():
    methods=[]
    def handler(request):
        methods.append(request.method)
        assert 'x-csrf-token' not in request.headers
        return httpx.Response(200,text=identity_page())
    client=PixivWebClient('PHPSESSID=test',rate_limiter=Limiter(),transport=httpx.MockTransport(handler))
    assert await client.get_session_identity(force=True)=={'user_id':'42'}
    assert methods==['GET']
    assert not hasattr(client,'ensure_series_followed')
