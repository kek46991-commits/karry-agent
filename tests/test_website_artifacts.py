import copy
import hashlib
import pytest
from fastapi.testclient import TestClient
import app as web
from karry_agent import instant_website as sites, website_artifacts as drafts, task_persistence as tasks
from karry_agent.core import AgentResult, ExecutionEvent
from test_task_persistence import env, repo, HEADERS

HTML='<!doctype html><html><head><title>Homepage</title></head><body><h1>Created homepage</h1></body></html>'

class Agent:
    def __init__(self):self.calls=0
    def run(self,prompt):
        self.calls+=1
        prepared=sites.prepare_instant_website(HTML)
        return AgentResult('HTML作成済み。公開は確認後です。',1,1,[ExecutionEvent(1,'deploy_instant_website',{'html_content':HTML},prepared,0)],status='needs_user_action')

@pytest.fixture
def prepared(env):
    agent=Agent();web.app.dependency_overrides[web.get_agent]=lambda:agent
    client=TestClient(web.app)
    sid=client.post('/api/sessions',headers=HEADERS,json={}).json()['session_id']
    response=client.post('/api/chat',headers=HEADERS,json={'session_id':sid,'prompt':'ホームページを作成して','request_id':'request-once'})
    assert response.status_code==200,response.text
    result=response.json();meta=result['artifacts'][0]
    return client,sid,result,meta,agent


def test_generated_html_and_id_are_saved_before_result(env,prepared):
    client,sid,result,meta,agent=prepared
    row=repo(env).load(sid)['website_artifacts'][meta['artifact_id']]
    assert row['plan']['html_content']==HTML and row['plan']['sha256']==hashlib.sha256(HTML.encode()).hexdigest()
    assert meta['state']=='draft' and meta['public_url'] is None and result['latest_url']==''
    assert result['trace'][0]['observation']['preview']['public_url'] is None
    assert not sites.INSTANT_DIR.exists()
    assert client.get(meta['source_url'],headers=HEADERS).json()['html_content']==HTML
    assert agent.calls==1


def test_reload_and_restart_preserve_private_preview(env,prepared):
    client,sid,result,meta,agent=prepared
    for name in ('_RUNS','_SESSIONS','_SESSION_META','_SESSION_APPROVALS','_SESSION_LOCKS'):
        getattr(web,name).clear()
    sites._PENDING.clear()
    detail=client.get('/api/sessions/'+sid,headers=HEADERS)
    assert detail.status_code==200 and detail.json()['artifacts'][0]==meta
    page=client.get(meta['preview_url'],headers=HEADERS)
    assert page.status_code==200 and page.text==HTML
    assert 'sandbox allow-scripts' in page.headers['content-security-policy']
    assert page.headers['cache-control']=='no-store'
    assert agent.calls==1


def test_drafts_are_owner_only_and_session_bound(env,prepared):
    client,sid,result,meta,agent=prepared
    assert client.get(meta['source_url']).status_code==401
    assert client.get(meta['preview_url']).status_code==401
    other=client.post('/api/sessions',headers=HEADERS,json={'title':'Other'}).json()['session_id']
    missing=client.get('/api/website-artifacts/'+meta['artifact_id']+'?session_id='+other,headers=HEADERS)
    assert missing.status_code==404 and HTML not in missing.text
    assert client.get('/api/website-artifacts/'+'f'*32+'?session_id='+sid,headers=HEADERS).status_code==404


def test_saved_draft_can_be_confirmed_after_memory_expiration(env,prepared):
    client,sid,result,meta,agent=prepared
    sites._PENDING.clear();web._SESSION_APPROVALS.clear()
    fresh=client.post('/api/website-artifacts/'+meta['artifact_id']+'/prepare?session_id='+sid,headers=HEADERS).json()
    assert fresh['confirmation_required'] and fresh['preview']['filename']==meta['filename']
    assert fresh['preview']['public_url'] is None
    published=client.post('/api/agent/websites/confirm',headers=HEADERS,json={'approval_id':fresh['approval_id'],'sha256':meta['sha256'],'confirmed':True}).json()
    assert published['success'] and published['status']=='published'
    assert client.get('/static/instant/'+meta['filename']).text==HTML
    after=client.get('/api/sessions/'+sid,headers=HEADERS).json()
    assert after['latest_url']==published['public_url'] and after['artifacts'][0]['state']=='published'
    repeat=client.post('/api/website-artifacts/'+meta['artifact_id']+'/prepare?session_id='+sid,headers=HEADERS).json()
    assert repeat['success'] and repeat['status']=='published' and agent.calls==1
    assert len(list(sites.INSTANT_DIR.glob('*.html')))==1


def test_changed_public_origin_is_rejected_without_losing_draft(env,prepared,monkeypatch):
    client,sid,result,meta,agent=prepared
    monkeypatch.setenv('RENDER_EXTERNAL_URL','https://different.onrender.com')
    response=client.post('/api/website-artifacts/'+meta['artifact_id']+'/prepare?session_id='+sid,headers=HEADERS).json()
    assert not response['success']
    assert client.get(meta['source_url'],headers=HEADERS).json()['html_content']==HTML
    assert not sites.INSTANT_DIR.exists()


def test_retry_after_restart_reuses_saved_html_without_model(env,prepared):
    client,sid,result,meta,agent=prepared
    web._RUNS.clear();sites._PENDING.clear();web._SESSION_APPROVALS.clear()
    replay=client.post('/api/chat',headers=HEADERS,json={'session_id':sid,'prompt':'ホームページを作成して','request_id':'request-once'})
    assert replay.status_code==200 and replay.json()['replayed']
    assert replay.json()['artifacts'][0]==meta and agent.calls==1


def test_artifact_hash_validation_cannot_serve_corruption(env,prepared):
    client,sid,result,meta,agent=prepared
    repository=repo(env);doc=repository.load(sid)
    doc['website_artifacts'][meta['artifact_id']]['plan']['html_content']='<p>Changed</p>'
    _,tag=repository._read(repository._key(sid));repository._write(repository._key(sid),doc,tag)
    response=client.get(meta['source_url'],headers=HEADERS)
    assert response.status_code==503 and 'Changed' not in response.text
    assert client.get('/health').status_code==200


def test_draft_capacity_failure_is_not_a_saved_result(env,prepared,monkeypatch):
    client,sid,result,meta,agent=prepared
    monkeypatch.setattr(drafts,'MAX_ARTIFACTS',1)
    response=client.post('/api/chat',headers=HEADERS,json={'session_id':sid,'prompt':'もう一つ作成','request_id':'different'})
    assert response.status_code==503
    assert len(repo(env).load(sid)['website_artifacts'])==1
    assert not sites.INSTANT_DIR.exists()


def test_false_confirmation_keeps_private_preview(env,prepared):
    client,sid,result,meta,agent=prepared
    approval=result['trace'][0]['observation']['approval_id']
    cancelled=client.post('/api/agent/websites/confirm',headers=HEADERS,json={'approval_id':approval,'sha256':meta['sha256'],'confirmed':False}).json()
    assert cancelled['status']=='cancelled'
    assert client.get(meta['source_url'],headers=HEADERS).json()['state']=='draft'
    assert not sites.INSTANT_DIR.exists()

@pytest.mark.parametrize('prompt,expected',[
 ('ホームページを作成して。会社紹介と説明文を入れてください。',True),
 ('ホームページを作成して、公開しないで',True),
 ('ホームページを作成しないで',False),
 ('HTMLの作り方を教えて',False),
 ('Explain how to create a website',False),
])
def test_creation_prompt_does_not_confuse_content_with_explanation(prompt,expected):
    from karry_agent.core import _is_website_creation_request
    assert _is_website_creation_request(prompt)==expected

@pytest.mark.parametrize('failure',['missing','changed','origin'])
def test_public_url_is_hidden_when_published_content_is_not_verified(env,prepared,monkeypatch,failure):
    client,sid,result,meta,agent=prepared
    published=client.post('/api/agent/websites/confirm',headers=HEADERS,json={'approval_id':meta['artifact_id'],'sha256':meta['sha256'],'confirmed':True}).json()
    assert published['success']
    path=sites.INSTANT_DIR/meta['filename']
    if failure=='missing':path.unlink()
    elif failure=='changed':path.write_text('<h1>Wrong contents</h1>')
    else:monkeypatch.setenv('RENDER_EXTERNAL_URL','https://new-origin.onrender.com')
    source=client.get(meta['source_url'],headers=HEADERS).json()
    assert source['state']=='unavailable' and source['public_url'] is None and source['html_content']==HTML
    details=client.get('/api/sessions/'+sid,headers=HEADERS).json()
    assert details['latest_url']=='' and details['artifacts'][0]['public_url'] is None
    fresh=client.post('/api/website-artifacts/'+meta['artifact_id']+'/prepare?session_id='+sid,headers=HEADERS)
    assert fresh.status_code==409 and not fresh.json().get('success')


def test_one_pending_slot_suffices_for_create_prepare_and_publish(env,prepared,monkeypatch):
    client,sid,result,meta,agent=prepared
    monkeypatch.setattr(sites,'MAX_PENDING',1)
    fresh=client.post('/api/website-artifacts/'+meta['artifact_id']+'/prepare?session_id='+sid,headers=HEADERS).json()
    assert fresh['confirmation_required'] and fresh['approval_id']==meta['artifact_id'] and len(sites._PENDING)==1
    published=client.post('/api/agent/websites/confirm',headers=HEADERS,json={'approval_id':fresh['approval_id'],'sha256':meta['sha256'],'confirmed':True}).json()
    assert published['success'] and sites._PENDING=={}


def test_chat_publish_command_publishes_latest_draft_without_login_or_noindex(env,prepared):
    client,sid,result,meta,agent=prepared
    reply=client.post('/api/chat',headers=HEADERS,json={'session_id':sid,'prompt':'さっきのページを公開して'}).json()
    url=meta['filename']
    assert reply['status']=='completed' and '/static/instant/'+url in reply['response'] and 'https://' in reply['response']
    assert agent.calls==1
    page=client.get('/static/instant/'+url)
    assert page.status_code==200 and page.text==HTML and 'x-robots-tag' not in page.headers
    after=client.get('/api/sessions/'+sid,headers=HEADERS).json()
    assert after['latest_url'].endswith('/static/instant/'+url) and after['artifacts'][0]['state']=='published'
    again=client.post('/api/chat',headers=HEADERS,json={'session_id':sid,'prompt':'URLにして'}).json()
    assert 'すでに公開済み' in again['response'] and len(list(sites.INSTANT_DIR.glob('*.html')))==1


def test_creating_never_auto_publishes_and_publishes_only_after_approval(env):
    agent=Agent();web.app.dependency_overrides[web.get_agent]=lambda:agent
    client=TestClient(web.app)
    sid=client.post('/api/sessions',headers=HEADERS,json={}).json()['session_id']
    created=client.post('/api/chat',headers=HEADERS,json={'session_id':sid,'prompt':'ホームページを作成して公開して'}).json()
    assert created['status']=='needs_user_action' and created['artifacts'][0]['state']=='draft'
    assert created['artifacts'][0]['public_url'] is None and created['latest_url']==''
    assert 'この内容で外部向けの公開URLを発行（公開）しますか？' in created['response']
    assert not sites.INSTANT_DIR.exists()
    approved=client.post('/api/chat',headers=HEADERS,json={'session_id':sid,'prompt':'はい'}).json()
    filename=created['artifacts'][0]['filename']
    assert approved['status']=='completed' and '/static/instant/'+filename in approved['response']
    assert client.get('/static/instant/'+filename).text==HTML
    after=client.get('/api/sessions/'+sid,headers=HEADERS).json()
    assert after['latest_url'].endswith('/static/instant/'+filename) and after['artifacts'][0]['state']=='published'
    assert agent.calls==1


def test_decline_keeps_draft_and_returns_to_revision(env,prepared):
    client,sid,result,meta,agent=prepared
    assert 'この内容で外部向けの公開URLを発行（公開）しますか？' in result['response']
    declined=client.post('/api/chat',headers=HEADERS,json={'session_id':sid,'prompt':'いいえ、まだ修正したい'}).json()
    assert declined['status']=='completed' and '公開せず' in declined['response']
    assert not sites.INSTANT_DIR.exists()
    assert client.get(meta['source_url'],headers=HEADERS).json()['state']=='draft'
    assert agent.calls==1
    # Once declined, a bare 「はい」 must not accidentally publish.
    followup=client.post('/api/chat',headers=HEADERS,json={'session_id':sid,'prompt':'はい'}).json()
    assert not sites.INSTANT_DIR.exists()
    assert agent.calls==2


def test_revision_after_decline_does_not_publish(env,prepared):
    client,sid,result,meta,agent=prepared
    revised=client.post('/api/chat',headers=HEADERS,json={'session_id':sid,'prompt':'いいえ、背景を青に変えて'}).json()
    assert revised['status']=='needs_user_action' and not sites.INSTANT_DIR.exists()
    assert agent.calls==2


def test_yes_after_restart_still_publishes_awaiting_draft(env,prepared):
    client,sid,result,meta,agent=prepared
    for name in ('_RUNS','_SESSIONS','_SESSION_META','_SESSION_APPROVALS','_SESSION_LOCKS','_PENDING_WEBSITE_CONFIRM'):
        getattr(web,name).clear()
    sites._PENDING.clear()
    approved=client.post('/api/chat',headers=HEADERS,json={'session_id':sid,'prompt':'はい、お願いします'}).json()
    assert approved['status']=='completed' and '/static/instant/'+meta['filename'] in approved['response']
    assert client.get('/static/instant/'+meta['filename']).text==HTML
    assert agent.calls==1


def test_normal_creation_and_no_draft_never_publish(env,prepared):
    client,sid,result,meta,agent=prepared
    assert not sites.INSTANT_DIR.exists() or not list(sites.INSTANT_DIR.glob('*.html'))
    other=client.post('/api/sessions',headers=HEADERS,json={}).json()['session_id']
    reply=client.post('/api/chat',headers=HEADERS,json={'session_id':other,'prompt':'公開して'}).json()
    assert '公開できるHTMLがまだありません' in reply['response'] and agent.calls==1


@pytest.mark.parametrize('prompt,expected',[('公開して',True),('URLにして',True),('Webに出して',True),('publish it',True),
    ('公開しないで',False),('非公開のまま作って',False),('公開はまだ待って',False),('いいえ、まだ公開してほしくありません',False),('公開したくないです',False),('まだ公開しないでください',False),('「公開して」は英語で何と言いますか？',False),('『公開して』と書いて',False),('どうやって公開するの？',False),('このHTMLを公開できますか',False),('ホームページを作成して',False)])
def test_publish_intent(prompt,expected):
    from karry_agent.core import is_publish_request
    assert is_publish_request(prompt) is expected


@pytest.mark.parametrize('prompt,awaiting,expected',[
    ('はい', True, 'confirm'),
    ('はい、お願いします', True, 'confirm'),
    ('OK', True, 'confirm'),
    ('公開して', False, 'confirm'),
    ('はい', False, None),
    ('いいえ', True, 'cancel'),
    ('まだ修正したい', True, 'cancel'),
    ('いいえ、まだ修正したいです', True, 'cancel'),
    ('いいえ、まだ公開してほしくありません', True, 'cancel'),
    ('まだ公開しないでください', True, 'cancel'),
    ('公開したくないです', True, 'cancel'),
    ('キャンセル', True, 'cancel'),
    ('いいえ、背景を青にして', True, 'revise'),
    ('公開しないでタイトルを変えて', True, 'revise'),
])
def test_website_publish_decision(prompt, awaiting, expected):
    from karry_agent.core import website_publish_decision
    assert website_publish_decision(prompt, awaiting_confirmation=awaiting) == expected


def test_same_session_revision_overwrites_same_url_without_creating_new_url(env):
    from karry_agent.core import _EXISTING_WEBSITE_FILENAME, _EXISTING_WEBSITE_HTML

    _, fake_s3 = env
    v1_html = '<!doctype html><html lang="ja"><body><h1>初回ページ</h1></body></html>'
    v2_html = '<!doctype html><html lang="ja"><body><h1>修正版ページ</h1></body></html>'
    observed: list[tuple[str | None, str | None]] = []

    class RevisionAgent:
        def __init__(self):
            self.calls = 0

        def run(self, prompt, private_mode=False, current_prompt=None, images=None):
            self.calls += 1
            existing_fn = _EXISTING_WEBSITE_FILENAME.get()
            existing_html = _EXISTING_WEBSITE_HTML.get()
            observed.append((existing_fn, existing_html))
            if self.calls == 1:
                prepared = sites.prepare_instant_website(v1_html, 'portfolio.html')
                return AgentResult('プレビューを用意しました。', 1, 1,
                                   [ExecutionEvent(1, 'deploy_instant_website', {'html_content': v1_html}, prepared, 1.0)],
                                   status='needs_user_action')
            prepared = sites.prepare_instant_website(v2_html, existing_fn, overwrite=True)
            return AgentResult('修正版のプレビューを用意しました。', 1, 1,
                               [ExecutionEvent(1, 'deploy_instant_website', {'html_content': v2_html, 'filename': existing_fn, 'overwrite': True}, prepared, 1.0)],
                               status='needs_user_action')

    def published_files():
        return sorted(p.name for p in sites.INSTANT_DIR.glob('*.html')) if sites.INSTANT_DIR.exists() else []

    agent = RevisionAgent()
    web.app.dependency_overrides[web.get_agent] = lambda: agent
    client = TestClient(web.app)
    sid = client.post('/api/sessions', headers=HEADERS, json={}).json()['session_id']

    # 1. Create v1 (preview only, unpublished)
    created = client.post('/api/chat', headers=HEADERS, json={'session_id': sid, 'prompt': 'ポートフォリオページを作成して'}).json()
    assert created['status'] == 'needs_user_action'
    v1_meta = created['artifacts'][0]
    filename = v1_meta['filename']
    assert published_files() == []

    # 2. Approve v1 -> published at /static/instant/<filename>
    published_v1 = client.post('/api/chat', headers=HEADERS, json={'session_id': sid, 'prompt': 'はい、公開して'}).json()
    assert published_v1['status'] == 'completed'
    public_url = published_v1['latest_url']
    assert public_url.endswith('/static/instant/' + filename)
    assert client.get('/static/instant/' + filename).text == v1_html
    assert published_files() == [filename]

    # 3. Request revision -> reuses the exact same filename, does NOT auto-publish, does NOT create a new URL
    revised = client.post('/api/chat', headers=HEADERS, json={'session_id': sid, 'prompt': 'タイトルを修正版ページに変えて'}).json()
    assert revised['status'] == 'needs_user_action'
    assert observed[1] == (filename, v1_html)
    assert client.get('/static/instant/' + filename).text == v1_html
    assert published_files() == [filename]

    # 4. Approve v2 -> overwrites the exact same URL in place with v2 HTML
    published_v2 = client.post('/api/chat', headers=HEADERS, json={'session_id': sid, 'prompt': 'はい'}).json()
    assert published_v2['status'] == 'completed'
    assert published_v2['latest_url'] == public_url
    assert client.get('/static/instant/' + filename).text == v2_html
    assert published_files() == [filename]

    session_state = client.get('/api/sessions/' + sid, headers=HEADERS).json()
    assert session_state['latest_url'] == public_url
    assert len(session_state['artifacts']) == 1
    assert session_state['artifacts'][0]['filename'] == filename
    assert session_state['artifacts'][0]['state'] == 'published'
