"""Manual notification preparation; no recipient, transport or implied send."""
import pytest

from test_execution import setup_release, command
from test_planning import workspace


@pytest.mark.parametrize("status,reason",[
    ("delivered",None),("failed","customer_closed"),("skipped","other")])
def test_notification_approval(workspace,status,reason):
    client,ha,hv,hb,first,_,_,release,_,url,route=setup_release(workspace)
    hd={"Authorization":"Bearer "+first}
    arrived=client.post(route+"/events",headers=hd,json=command()).json()
    path=lambda event:url+"/events/"+event["id"]
    assert client.get(path(arrived)+"/notification-preview?language=en",headers=ha).status_code==409
    terminal=client.post(route+"/events",headers=hd,
                         json=command(status,1,"notification-event-002",reason))
    assert terminal.status_code==201,terminal.text
    event=terminal.json()
    preview_url=path(event)+"/notification-preview?language=en"
    endpoint=path(event)+"/notification-draft"
    assert client.get(preview_url,headers=hv).status_code==403
    assert client.get(preview_url,headers=hb).status_code==404
    assert client.get(preview_url,headers=hd).status_code==401
    assert client.get(path(event)+"/notification-preview?language=fr",headers=ha).status_code==422
    preview=client.get(preview_url,headers=ha).json()
    body={key:preview[key] for key in ("language","template_version","message")}
    assert "driver has reported" in body["message"]
    plain=client.get(url+"/progress",headers=ha).json()
    assert "notification_drafts" not in plain
    assert client.post(endpoint,headers=hv,json=body).status_code==403
    assert client.post(endpoint,headers=hb,json=body).status_code==404
    assert client.post(endpoint,headers=hd,json=body).status_code==401
    assert client.post(endpoint,headers=ha,json={**body,"recipient":"someone"}).status_code==422
    assert client.post(endpoint,headers=ha,json={**body,"message":"Modified"}).status_code==409
    assert client.post(endpoint,headers=ha,json={**body,"template_version":2}).status_code==409
    progress=url+"/progress?include_notifications=true"
    assert client.get(progress,headers=ha).json()["notification_drafts"]==[]
    approved=client.post(endpoint,headers=ha,json=body)
    assert approved.status_code==201,approved.text
    draft=approved.json()
    assert draft["message"]==body["message"] and "sent_at" not in draft
    assert client.post(endpoint,headers=ha,json=body).json()==draft
    assert client.post(endpoint,headers=ha,json={**body,"language":"de"}).status_code==409
    assert client.get(preview_url,headers=ha).status_code==409
    assert client.get(progress,headers=hv).json()["notification_drafts"]==[draft]
    assert client.get(progress,headers=hb).status_code==404
    assert client.get(url+"/progress",headers=ha).json()==plain
    assert client.get(url,headers=ha).json()==release
    assert client.post(url+"/cancel",headers=ha,json={"revision":1}).status_code==200
    assert client.post(endpoint,headers=ha,json=body).status_code==409
    assert client.get(progress,headers=ha).json()["notification_drafts"]==[draft]
