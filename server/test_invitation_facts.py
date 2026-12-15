from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from . import store as store_module
from .agent import default_message, prepare
from .test_workflow import store


@pytest.mark.parametrize('start,end,expected',[
    ('2026-09-13T16:00:00+00:00','2026-09-13T18:00:00+00:00','09:00 AM to 11:00 AM PDT'),
    ('2026-12-13T16:00:00+00:00','2026-12-13T18:00:00+00:00','08:00 AM to 10:00 AM PST'),
])
def test_invitation_uses_local_clock_and_dst(start,end,expected):
    shift={'start':start,'end':end,'title':'Pantry preparation','location':'Riverbend'}
    assert expected in default_message(shift,'Maya Chen','America/Los_Angeles')


@pytest.mark.parametrize('start,end,expected',[
    ('2027-11-07T08:30:00+00:00','2027-11-07T09:30:00+00:00',
     'Sunday, November 07 from 01:30 AM PDT to 01:30 AM PST'),
    ('2027-01-14T07:30:00+00:00','2027-01-14T09:30:00+00:00',
     'Wednesday, January 13 from 11:30 PM to 01:30 AM PST on Thursday, January 14'),
])
def test_rules_draft_labels_clock_changes_and_overnight_shifts(store,monkeypatch,start,end,expected):
    monkeypatch.setattr(store_module,'utcnow',lambda: datetime.fromisoformat('2026-12-01T00:00:00+00:00'))
    with store.transaction() as state:
        state['shifts'][0].update(start=start,end=end)
        state['volunteers'][0]['availability']=[{'start':start,'end':end}]
    invitation=prepare(store,'s1','rules')['invitation']
    assert expected in invitation['message']
    assert invitation['status']=='draft'
    assert store.read()['invitations']==[invitation]


def test_agent_draft_uses_authoritative_shift_not_model_prose(store,monkeypatch):
    import strands
    class AgentStub:
        def __init__(self,**kwargs): self.tools=kwargs['tools']
        def __call__(self,prompt):
            self.tools[0]()
            self.tools[1]()
            self.tools[2](volunteer_id='v1')
            return 'Invented model prose: 4 PM at an unrelated location.'
    monkeypatch.setattr(strands,'Agent',AgentStub)
    state=store.read()
    shift=next(item for item in state['shifts'] if item['id']=='s1')
    expected_start=datetime.fromisoformat(shift['start']).astimezone(ZoneInfo(state['timezone'])).strftime('%I:%M %p')
    result=prepare(store,'s1','bedrock',model=object())
    assert expected_start in result['invitation']['message']
    assert 'Riverbend Community Pantry' in result['invitation']['message']
    assert 'Invented model prose' not in result['summary']
    assert result['invitation']['status']=='draft'
