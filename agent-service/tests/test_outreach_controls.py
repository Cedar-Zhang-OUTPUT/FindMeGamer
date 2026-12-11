from test_email_sending import sending, headers
from test_outreach import create
from fmg_agent.outreach import pending, process_recipient


def start(client, token, task):
    return client.post('/v1/outreach/tasks/'+task['id']+'/start', headers=headers(token), json={'confirm':True,'revision':task['revision']})


def test_pause_resume_preserves_receipts_and_pending(sending):
    app,client,token,_,_=sending
    task=create(app,client,token).json()['data'];assert start(client,token,task).status_code==200
    ids=pending(app.state.sessions,mailbox_id='ontologyplay');calls=[]
    def deliver(*args):
        calls.append(1);return {'state':'sent','code':None}
    process_recipient(app.state.sessions,ids[0],app.state.settings,deliver)
    path='/v1/outreach/tasks/'+task['id']
    for _ in range(2):
        r=client.post(path+'/pause',headers=headers(token),json={'confirm':True})
        assert r.status_code==200
        data=r.json()['data'];assert data['state']=='paused'
        assert data['stats']['sent']==1 and data['stats']['pending']==1
        assert 'recipients' not in data
    assert pending(app.state.sessions,mailbox_id='ontologyplay')==[]
    process_recipient(app.state.sessions,ids[1],app.state.settings,deliver)
    assert len(calls)==1
    assert start(client,token,task).status_code==200
    for rid in ids:process_recipient(app.state.sessions,rid,app.state.settings,deliver)
    assert len(calls)==2


def test_stop_is_terminal_and_token_scoped(sending):
    app,client,token,other,read=sending
    task=create(app,client,token).json()['data'];assert start(client,token,task).status_code==200
    ids=pending(app.state.sessions,mailbox_id='ontologyplay');path='/v1/outreach/tasks/'+task['id']
    for action in ['pause','stop']:
        assert client.post(path+'/'+action,headers=headers(other),json={'confirm':True}).status_code==404
        assert client.post(path+'/'+action,headers=headers(read),json={'confirm':True}).status_code==403
        assert client.post(path+'/'+action,headers=headers(token),json={'confirm':False}).status_code==422
    for action in ['stop','stop','pause']:
        r=client.post(path+'/'+action,headers=headers(token),json={'confirm':True})
        assert r.json()['data']['state']=='stopped'
    assert start(client,token,task).status_code==409
    assert pending(app.state.sessions,mailbox_id='ontologyplay')==[]
    for rid in ids:
        process_recipient(app.state.sessions,rid,app.state.settings,lambda *a: (_ for _ in ()).throw(AssertionError('must not deliver')))
    assert client.get(path+'?summary=true',headers=headers(token)).json()['data']['stats']['pending']==2


def test_stale_worker_reservation_rechecks_control_state(sending):
    from fmg_agent.email.sending import SendStore
    from fmg_agent.errors import ApiError
    from fmg_agent.outreach import OutreachRecipient
    app,client,token,_,_=sending
    task=create(app,client,token).json()['data'];start(client,token,task)
    rid=pending(app.state.sessions,mailbox_id='ontologyplay')[0]
    with app.state.sessions() as s: preview=s.get(OutreachRecipient,rid).preview_id
    client.post('/v1/outreach/tasks/'+task['id']+'/pause',headers=headers(token),json={'confirm':True})
    import pytest
    with pytest.raises(ApiError) as exc:
        SendStore(app.state.sessions).send(token.id,preview,'outreach:'+rid,app.state.settings,lambda *a: (_ for _ in ()).throw(AssertionError('must not deliver')))
    assert exc.value.code=='outreach_task_paused'


def test_resume_does_not_retry_unknown_and_keeps_sender_hold(sending):
    from fmg_agent.email.safety import SenderSafety
    app,client,token,_,_=sending
    task=create(app,client,token).json()['data'];start(client,token,task)
    ids=pending(app.state.sessions,mailbox_id='ontologyplay');calls=[]
    def unknown(*args):
        calls.append(1);return {'state':'unknown','code':'smtp_confirmation_lost'}
    process_recipient(app.state.sessions,ids[0],app.state.settings,unknown)
    path='/v1/outreach/tasks/'+task['id']
    client.post(path+'/pause',headers=headers(token),json={'confirm':True})
    with app.state.sessions() as s:
        guard=s.get(SenderSafety,app.state.settings.smtp_from.casefold());guard.reason='smtp_auth_failed';s.commit()
    assert start(client,token,task).json()['error']['code']=='email_sender_paused'
    assert client.get(path+'?summary=true',headers=headers(token)).json()['data']['state']=='paused'
    with app.state.sessions() as s:
        s.get(SenderSafety,app.state.settings.smtp_from.casefold()).reason=None;s.commit()
    assert start(client,token,task).status_code==200
    process_recipient(app.state.sessions,ids[0],app.state.settings,unknown)
    assert len(calls)==1
