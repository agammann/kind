from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from threading import Event
import pytest
import boto3
from moto import mock_aws
from fastapi.testclient import TestClient
from .store import Store, WorkflowError, utcnow, iso
from .agent import prepare
from .app import create_app

@pytest.fixture(params=['sqlite','dynamodb'])
def store(tmp_path,request,monkeypatch):
    if request.param=='sqlite':
        yield Store(str(tmp_path/'test.sqlite3'))
        return
    from .cloud_store import DynamoStore
    monkeypatch.setenv('AWS_REGION','us-west-2')
    with mock_aws():
        boto3.client('dynamodb',region_name='us-west-2').create_table(TableName='kind-test',
            KeySchema=[{'AttributeName':'pk','KeyType':'HASH'}],
            AttributeDefinitions=[{'AttributeName':'pk','AttributeType':'S'}],BillingMode='PAY_PER_REQUEST')
        yield DynamoStore('kind-test')

def pending(store,volunteer='v1',shift='s1'):
    inv=store.draft(shift,volunteer,'Please help if you are available.')
    return store.approve(inv['id'],inv['message'])

def track_initial_scan(store, monkeypatch):
    completed, errors = Event(), []
    original = store.scan
    def tracked():
        try:
            return original()
        except Exception as exc:
            errors.append(exc)
            raise
        finally:
            completed.set()
    monkeypatch.setattr(store, 'scan', tracked)
    return completed, errors

def test_real_persistence_and_full_workflow(store):
    result=prepare(store,'s1','rules')
    assert result['invitation']['status']=='draft'
    assert 'token' not in result['invitation']
    assert store.read()['shifts'][0]['assigned']==['v3']
    inv=store.approve(result['invitation']['id'],'Edited, approved message')
    assert store.public_invitation(inv['token'])['message']=='Edited, approved message'
    assert store.respond(inv['token'],'accepted')=={'status':'accepted'}
    reopened=Store(store.path) if hasattr(store,'path') else type(store)(store.table_name)
    assert reopened.read()['shifts'][0]['assigned']==['v3','v1']

def test_save_draft_requires_coordinator_and_valid_review(store):
    draft = store.draft('s1', 'v1', 'Original')
    path = f"/api/invitations/{draft['id']}/draft"
    edit = {'message': 'Revised', 'revision': 0}
    before = store.read()
    with closing(TestClient(create_app(store))) as owner:
        assert owner.post(path, json=edit).status_code == 401
        owner.post('/api/session')
        assert owner.post(path, json=edit, headers={'Origin': 'https://other.example'}).status_code == 403
        for invalid in ({'message': '  '}, {'message': 'x' * 2001}, {'revision': -1}):
            assert owner.post(path, json=edit | invalid).status_code == 422
    assert store.read() == before

def test_keep_draft_persists_only_the_reviewed_invitation(store):
    store.draft('s1', 'v2', 'Same shift')
    store.draft('s2', 'v1', 'Same volunteer')
    maya = prepare(store, 's1', 'rules')['invitation']
    expected = store.read()
    path = f"/api/invitations/{maya['id']}"
    message = 'Hi Maya!\nCan you help at the side entrance?'
    edit = {'message': f'  {message}  ', 'revision': maya['revision']}
    with closing(TestClient(create_app(store))) as owner:
        owner.post('/api/session')
        saved = owner.post(path + '/draft', json=edit)
        assert saved.status_code == 200
        assert saved.json() == maya | {'message': message, 'revision': 1}

    reopened = Store(store.path) if hasattr(store, 'path') else type(store)(store.table_name)
    expected['invitations'][-1] = saved.json()
    assert reopened.read() == expected
    with closing(TestClient(create_app(reopened))) as owner:
        owner.post('/api/session')
        assert owner.get('/api/workspace').json()['invitations'] == expected['invitations']
        for action in ('draft', 'approve'):
            stale = {'message': 'Older review', 'revision': 0}
            assert owner.post(path + '/' + action, json=stale).status_code == 409
        assert reopened.read() == expected
        final = {'message': 'One last edit', 'revision': 1}
        approved = owner.post(path + '/approve', json=final).json()
        assert reopened.public_invitation(approved['token'])['message'] == final['message']
        assert owner.post(path + '/approve', json=final).json() == approved
        assert owner.post(path + '/draft', json=final).status_code == 409
        assert reopened.read()['invitations'][-1] == approved

def test_existing_unversioned_draft_can_be_edited_and_approved(store):
    draft = store.draft('s1', 'v1', 'Original')
    with store.transaction() as state:
        del state['invitations'][0]['revision']
    saved = store.save_draft(draft['id'], 'Edited', 0)
    assert store.save_draft(draft['id'], 'Edited', saved['revision']) == saved
    with pytest.raises(WorkflowError, match='draft changed'):
        store.approve(draft['id'], 'Original')
    approved = store.approve(draft['id'], saved['message'], saved['revision'])
    assert store.public_invitation(approved['token'])['message'] == 'Edited'

def test_save_draft_rechecks_current_status_and_eligibility(store):
    draft = store.draft('s1', 'v1', 'Original')
    with store.transaction() as state:
        state['volunteers'][0]['opted_in'] = False
    with pytest.raises(WorkflowError, match='Not accepting'):
        store.save_draft(draft['id'], 'Edited', 0)
    store.cancel_invitation(draft['id'])
    with pytest.raises(WorkflowError, match='draft'):
        store.save_draft(draft['id'], 'Edited', 0)
    assert store.read()['invitations'] == [draft | {'status': 'cancelled'}]
    store.restart_sample()
    with pytest.raises(WorkflowError) as missing:
        store.save_draft(draft['id'], 'Edited', 0)
    assert missing.value.status == 404
    assert store.read()['invitations'] == []

def test_qualification_optout_and_contact_cap(store):
    candidates=store.candidates('s1')
    assert [v['id'] for v in candidates['eligible']]==['v1','v2']
    for volunteer in ('v4','v5','v6','v3'):
        with pytest.raises(WorkflowError):store.draft('s1',volunteer,'Please help')

def test_approval_rechecks_availability(store):
    inv=store.draft('s1','v1','Hello')
    with store.transaction() as state: state['volunteers'][0]['availability']=[]
    with pytest.raises(WorkflowError):store.approve(inv['id'],'Hello')

def test_decline_gets_next_candidate(store):
    inv=pending(store)
    store.respond(inv['token'],'declined')
    assert prepare(store,'s1','rules')['invitation']['volunteer_id']=='v2'
    assert store.read()['shifts'][0]['assigned']==['v3']

@pytest.mark.parametrize('store', ['sqlite'], indirect=True)
def test_concurrent_acceptance_never_overfills(store):
    a,b=pending(store,'v1'),pending(store,'v2')
    def accept(inv):
        try:return store.respond(inv['token'],'accepted')['status']
        except WorkflowError:return 'closed'
    with ThreadPoolExecutor(2) as pool: results=list(pool.map(accept,[a,b]))
    assert sorted(results)==['accepted','closed']
    assert len(store.read()['shifts'][0]['assigned'])==2

@pytest.mark.parametrize('store', ['dynamodb'], indirect=True)
def test_dynamodb_stale_acceptance_is_rejected(store, monkeypatch):
    # Moto does not support concurrent mutation. Give both requests the same
    # snapshot and exercise the version condition deterministically instead.
    a,b=pending(store,'v1'),pending(store,'v2')
    current_item=store.item
    stale=current_item()
    monkeypatch.setattr(store, 'item', lambda: stale.copy())
    assert store.respond(a['token'], 'accepted')=={'status':'accepted'}
    with pytest.raises(WorkflowError, match='roster changed'):
        store.respond(b['token'], 'accepted')
    monkeypatch.setattr(store, 'item', current_item)
    assert len(store.read()['shifts'][0]['assigned'])==2

def test_repeated_approval_and_acceptance_are_idempotent(store):
    inv=pending(store)
    before=store.read()
    assert store.approve(inv['id'],inv['message'])==inv
    assert store.approve(inv['id'],f"  {inv['message']}  ")==inv
    assert store.read()==before
    store.respond(inv['token'],'accepted')
    store.respond(inv['token'],'accepted')
    assert len(store.read()['shifts'][0]['assigned'])==2

def test_acceptance_rechecks_conflicting_commitments(store):
    inv=pending(store)
    with store.transaction() as state:
        state['shifts'][1].update(start=state['shifts'][0]['start'],end=state['shifts'][0]['end'],assigned=['v1'])
    with pytest.raises(WorkflowError):store.respond(inv['token'],'accepted')

def test_expired_invitation_cannot_assign(store):
    inv=pending(store)
    with store.transaction() as state: state['invitations'][0]['expires_at']=iso(utcnow()-timedelta(minutes=1))
    assert store.public_invitation(inv['token'])['status']=='expired'
    with pytest.raises(WorkflowError):store.respond(inv['token'],'accepted')

def test_cancelled_invitation_is_revoked(store):
    inv=pending(store)
    store.cancel_invitation(inv['id'])
    with pytest.raises(WorkflowError):store.respond(inv['token'],'accepted')

def test_cancellation_reopens_gap_without_reinviting_cancelled_person(store):
    store.cancel_assignment('s3','v2')
    assert store.scan()['open_shifts']==3
    assert 'v2' not in [v['id'] for v in store.candidates('s3')['eligible']]

def test_api_coordinator_boundary_and_public_response(store, monkeypatch):
    scan_done, scan_errors=track_initial_scan(store, monkeypatch)
    app=create_app(store)
    with TestClient(app) as owner:
        assert scan_done.wait(5) and not scan_errors
        # A second cookie jar must not start a second application lifespan.
        with closing(TestClient(app)) as volunteer:
            assert volunteer.get('/api/workspace').status_code==401
            assert volunteer.get('/api/workspace',headers={'Cookie':'kind_coordinator="\\351"'}).status_code==401
            assert owner.post('/api/session').status_code==200
            response=owner.post('/api/shifts/s1/prepare',json={'mode':'rules'})
            assert response.status_code==200, response.text
            inv_id=response.json()['invitation']['id']
            assert volunteer.post(f'/api/invitations/{inv_id}/approve',json={'message':'Hi'}).status_code==401
            inv=owner.post(f'/api/invitations/{inv_id}/approve',json={'message':'Hi'}).json()
            conflict=owner.post(f'/api/invitations/{inv_id}/approve',json={'message':'Meet at the side entrance.'})
            assert conflict.status_code==409
            assert 'already approved' in conflict.json()['detail']
            public=volunteer.get('/api/volunteer/'+inv['token']).json()
            assert public['message']=='Hi' and public['status']=='pending'
            assert 'volunteers' not in public and 'assigned' not in public['shift']
            assert volunteer.post('/api/volunteer/'+inv['token']+'/respond',json={'decision':'accepted'}).status_code==200
            assert owner.get('/api/workspace').json()['shifts'][0]['assigned']==['v3','v1']

def test_cross_site_requests_and_untrusted_hosts_blocked(store):
    with TestClient(create_app(store)) as client:
        assert client.post('/api/session',headers={'Origin':'https://attacker.example'}).status_code==403
        assert client.post('/api/session',headers={'sec-fetch-site':'cross-site'}).status_code==403
        assert client.post('/api/session',headers={'Host':'attacker.example'}).status_code==400

def test_gap_scan_is_not_spammy(store):
    store.scan();before=len(store.read()['activity']);store.scan()
    assert len(store.read()['activity'])==before

def test_live_mode_is_not_faked(store,monkeypatch):
    monkeypatch.delenv('KIND_BEDROCK_MODEL_ID',raising=False)
    with pytest.raises(WorkflowError,match='Live Strands needs'):
        prepare(store,'s1','bedrock')
    assert store.read()['invitations']==[]
